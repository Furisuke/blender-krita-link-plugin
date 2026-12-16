from krita import Extension
from krita import Krita, DockWidget, Notifier, Selection
from threading import Timer, Thread
import os as os
import asyncio
from KritaBlenderLink.uvs_viewer import UvOverlay, get_q_view
from .qt_compat import (
    uic,
    sip,
    QColorDialog,
    QByteArray,
    QTimer,
    Qt,
    QColor,
    Checked,
    Unchecked,
    ShowAlphaChannel,
    HexArgb,
    QCheckBox,
    QHBoxLayout,
    QImage,
    QPainter,
    QPolygonF,
    QPointF,
    Antialiasing,
    NoPen,
    Format_Grayscale8,
    pyqtSignal,
    QSpinBox,
    QLabel,
    QObject,
)
import time
import traceback

from . import connection as connection_module
from .connection import (
    ConnectionManager,
    uv_overlay_request,
    MessageListener,
    change_memory,
    format_message,
)
from .ui.ImageList import ImageList
from .settings import Settings
from .ImageState import ImageState
from .lb import ColorButtonFilter, Debouncer
from .logger import logger

DOCKER_TITLE = "Blender Krita Link"


def select_polygons(document, faces, grow=0):
    """Replace the document's selection with the given UV polygons.

    faces: polygons as lists of [u, v] in image space (0..1, y down), as sent
    by Blender. They are filled into an 8-bit mask that becomes the selection,
    grown by `grow` pixels (padding against seams) when grow > 0.
    """
    if document is None or not faces:
        return
    width, height = document.width(), document.height()
    mask_image = QImage(width, height, Format_Grayscale8)
    mask_image.fill(0)
    painter = QPainter(mask_image)
    painter.setRenderHint(Antialiasing, True)
    painter.setPen(NoPen)
    painter.setBrush(QColor(255, 255, 255))
    for face in faces:
        painter.drawPolygon(
            QPolygonF([QPointF(u * width, v * height) for u, v in face])
        )
    painter.end()

    bytes_per_line = mask_image.bytesPerLine()
    bits = mask_image.constBits()
    bits.setsize(bytes_per_line * height)
    raw = bytes(bits)
    if bytes_per_line != width:  # rows are padded to 4 bytes
        raw = b"".join(
            raw[y * bytes_per_line : y * bytes_per_line + width] for y in range(height)
        )
    selection = Selection()
    selection.setPixelData(QByteArray(raw), 0, 0, width, height)
    if grow > 0:
        selection.grow(grow, grow)
    document.setSelection(selection)

    # Document.setSelection() does not rebuild the selection outline, so the
    # marching ants stay hidden. Inverting twice runs Krita's own selection
    # commands, which do, and leaves the pixels exactly as they were.
    invert = Krita.instance().action("invert_selection")
    if invert is not None:
        invert.trigger()
        document.waitForDone()
        invert.trigger()
        document.waitForDone()


def node_signature(node):
    """Properties of a layer and its children that change the composited image
    without a canvas stroke: order, visibility, opacity, blending mode, alpha
    inheritance."""
    pass_through = getattr(node, "passThroughMode", None)
    return (
        node.name(),
        node.type(),
        node.visible(),
        node.opacity(),
        node.blendingMode(),
        node.inheritAlpha(),
        pass_through() if callable(pass_through) else None,
        tuple(node_signature(child) for child in node.childNodes()),
    )


def linked_signature(linked_images, doc):
    """Signature of what is linked from doc: the linked layers themselves, or
    the whole tree for a document link. None when nothing in doc is linked.
    Watching only linked layers keeps hidden nodes elsewhere (such as the
    reference images layer) from causing sends."""
    signature = []
    for name in sorted(linked_images):
        linked = linked_images[name]
        if linked.get("document") != doc:
            continue
        if linked.get("type") == "layer" and linked.get("layer") is not None:
            signature.append((name, node_signature(linked["layer"])))
        else:
            signature.append((name, node_signature(doc.rootNode())))
    return tuple(signature) if signature else None


class BlenderKritaLinkExtension(Extension):
    def __init__(self, parent):
        super().__init__(parent)

    def setup(self):
        pass

    def createActions(self, window):
        window.createAction("sendImage")
        window.createAction("refreshUVs")
        window.createAction("UVsToggleOnOff")


class BlenderKritaLink(DockWidget):
    # messages arrive on the connection thread; selections must be made on the UI thread
    select_polygons_signal = pyqtSignal(object)
    # runs a callable on the UI thread; emitted from the UI thread it runs at once
    ui_call_signal = pyqtSignal(object)

    listen_to_canvas_change = True
    connection: ConnectionManager | None = None
    advancedRefresh = 0  # 0 1 2 0-off 1-on 2-full

    def __init__(self):
        super().__init__()
        logger.info("Docker init!!!")
        logger.debug("Settings listenCanvas: %s", Settings.getSetting("listenCanvas"))
        self.connection = ConnectionManager()
        self.avc_connected = False
        self.refresh_time = 0
        self.last_doc = None
        ImageState.instance.onImageDataChange.connect(
            lambda x: [change_memory(self.connection), logger.info("image file changed")]
        )
        ImageState.instance.onPixelsChange.connect(
            lambda x: self.on_update_image(x) and logger.debug("drawed smh")
        )
        app_notifier: Notifier = Krita.instance().notifier()

        app_notifier.imageClosed.connect(lambda: logger.info("image Closed"))
        app_notifier.imageCreated.connect(lambda: logger.info("image Created"))

        app_notifier.viewClosed.connect(lambda: logger.info("view closed!!!"))
        app_notifier.viewCreated.connect(lambda x: logger.info("view Created: %s", x))
        app_notifier.windowCreated.connect(lambda: logger.info("window Created"))
        app_notifier.applicationClosing.connect(lambda: logger.info("app closing"))

        self.setWindowTitle("Blender Krita Link")
        self.central_widget = uic.loadUi(
            os.path.join(
                os.path.dirname(os.path.realpath(__file__)), "BlenderKritaLinkUI.ui"
            )
        )
        self.setWidget(self.central_widget)

        self.central_widget.SendOnDrawCheckbox.setCheckState(
            Checked if Settings.getSetting("listenCanvas") else Unchecked
        )
        self.central_widget.SendOnDrawCheckbox.stateChanged.connect(
            self.on_listen_change
        )

        def on_uv_show(state):
            logger.info("uvshow changed %s", state)
            Settings.setSetting("showUVs", state == 2)
            for uo in UvOverlay.INSTANCES_SET:
                if not sip.isdeleted(uo):
                    uo.update()

        self.central_widget.ShowUVCheckbox.setCheckState(
            Checked if Settings.getSetting("showUVs") else Unchecked
        )
        self.central_widget.ShowUVCheckbox.stateChanged.connect(on_uv_show)

        # which UVs to show: from the linked image (default) or Blender's selection
        uv_options_row = QHBoxLayout()
        self.uv_from_image_checkbox = QCheckBox("From linked image")
        self.uv_from_image_checkbox.setToolTip(
            "Show the UVs of every face whose material uses the image linked to this "
            "document, without selecting anything in Blender. Off: faces selected in Blender."
        )
        from_image = Settings.getSetting("uvFromImage")
        self.uv_from_image_checkbox.setCheckState(
            Checked if (from_image is None or from_image) else Unchecked
        )
        self.uv_from_image_checkbox.stateChanged.connect(
            lambda state: self.on_uv_option_change("uvFromImage", state)
        )
        uv_options_row.addWidget(self.uv_from_image_checkbox)

        self.uv_mirror_checkbox = QCheckBox("Mirror UVs")
        self.uv_mirror_checkbox.setToolTip(
            "Also show the UVs that Mirror modifiers create on the mirrored side "
            "(Mirror U/V and their offsets)."
        )
        mirror = Settings.getSetting("uvMirror")
        self.uv_mirror_checkbox.setCheckState(
            Checked if (mirror is None or mirror) else Unchecked
        )
        self.uv_mirror_checkbox.stateChanged.connect(
            lambda state: self.on_uv_option_change("uvMirror", state)
        )
        uv_options_row.addWidget(self.uv_mirror_checkbox)

        # grow the selection made by Select, so fills overlap UV seams a little
        select_row = QHBoxLayout()
        select_row.addWidget(QLabel("Select grow"))
        self.select_grow_spinbox = QSpinBox()
        self.select_grow_spinbox.setRange(0, 64)
        self.select_grow_spinbox.setSuffix(" px")
        self.select_grow_spinbox.setToolTip(
            "Grow the selection made by Select by this many pixels (0: no grow), "
            "so that fills reach a little past the UV borders."
        )
        grow = Settings.getSetting("uvSelectGrow")
        self.select_grow_spinbox.setValue(2 if grow is None else int(grow))
        self.select_grow_spinbox.valueChanged.connect(
            lambda value: Settings.setSetting("uvSelectGrow", int(value))
        )
        select_row.addWidget(self.select_grow_spinbox)
        select_row.addStretch(1)
        self.central_widget.uvs.layout().insertLayout(2, select_row)
        self.uv_options_row = uv_options_row
        self.central_widget.uvs.layout().insertLayout(1, uv_options_row)

        def open_color_dialog():
            color = QColorDialog.getColor(
                initial=QColor(
                    Settings.getSetting("uvColor")
                    if Settings.getSetting("uvColor") is not None
                    else "#000000"
                ),
                options=ShowAlphaChannel,
            )
            UvOverlay.COLOR = color
            self.central_widget.UVColorButton.setStyleSheet(
                f"background-color: {color.name(HexArgb)};border: 2px solid #000000;"
            )
            Settings.setSetting("uvColor", color.name(HexArgb))

        def wheel_handler(delta):
            color = Settings.getSetting("uvColor")
            color = list(QColor(color).getHsv())
            color[2] += delta.y() // 12
            if color[2] < 0:
                color[2] = 0
            if color[2] > 255:
                color[2] = 255

            c = QColor()
            c.setHsv(color[0], color[1], color[2], color[3])
            logger.debug("uvColor wheel handler Hsv: %s", color)
            UvOverlay.COLOR = c
            color = Settings.setSetting("uvColor", c.name(HexArgb))
            self.central_widget.UVColorButton.setStyleSheet(
                f"background-color: {c.name(HexArgb)};border: 2px solid #000000;"
            )

        self.filter = ColorButtonFilter(open_color_dialog, wheel_handler=wheel_handler)
        c = QColor(
            Settings.getSetting("uvColor")
            if Settings.getSetting("uvColor") is not None
            else "#000000"
        )
        self.central_widget.UVColorButton.setStyleSheet(
            f"background-color: {c.name(HexArgb)};border: 2px solid #000000;"
        )

        def on_port_change(text):
            new_port = int(text)
            try:
                logger.debug(
                    "on_port_change details: conn=%s, new=%s, current=%s",
                    ConnectionManager.connection, new_port, ConnectionManager.port
                )
                if new_port != ConnectionManager.port:
                    self.connection.disconnect()
                    logger.info("disconnecting because port changed")
            except Exception as e:
                logger.error("Error in on_port_change: %s\n%s", e, traceback.format_exc())
            finally:
                ConnectionManager.port = new_port
            if ConnectionManager.port > 65531:
                ConnectionManager.port = 65431
            Settings.setSetting("port", ConnectionManager.port)
            logger.info("port changed to: %s", ConnectionManager.port)

        self.central_widget.connection_port.setValue(
            ConnectionManager.port
            if Settings.getSetting("port") is None
            else Settings.getSetting("port")
        )
        self.central_widget.connection_port.textChanged.connect(on_port_change)

        def on_width_change(number):
            Settings.setSetting("uv_width", number)

        self.central_widget.uv_width.setValue(
            1
            if Settings.getSetting("uv_width") is None
            else Settings.getSetting("uv_width")
        )
        self.central_widget.uv_width.valueChanged.connect(on_width_change)

        self.select_uvs_debouncer = Debouncer(self.select_uvs, 0.2)
        self.uv_overlay_debouncer = Debouncer(
            self.get_uv_overlay, 0.2, self.attach_uv_viewer
        )
        # creating debounce for clicking send data too many times in a second
        self.send_pixels_debouncer = Debouncer(self.send_pixels, 0.2)
        connection_module.UV_REFRESH_HOOK = self.refresh_uv_overlay_now
        self.ui_call_signal.connect(self._run_ui_call)
        self.select_polygons_signal.connect(
            lambda faces: select_polygons(
                Krita.instance().activeDocument(), faces, self.select_grow_pixels()
            )
        )

        # self.centralWidget.UVColorButton.clicked.connect(openColorDialog)
        self.central_widget.UVColorButton.installEventFilter(self.filter)

        self.central_widget.ConnectButton.clicked.connect(self.connect_blender)
        self.central_widget.DisconnectButton.clicked.connect(self.connection.disconnect)
        self.central_widget.SendDataButton.clicked.connect(
            self.send_pixels_debouncer.cal
        )
        self.central_widget.RefreshImagesButton.clicked.connect(self.get_image_data)
        self.central_widget.ExportUVButton.clicked.connect(self.uv_to_new_layer)
        self.central_widget.SelectUVIslandsButton.clicked.connect(
            self.select_uvs_debouncer.cal
        )
        self.central_widget.UVOverlayButton.clicked.connect(
            self.uv_overlay_debouncer.cal
        )

        # here is the issue
        ImageList(parent=self.central_widget.ImagesFrame, con_manager=self.connection)
        self.central_widget.ImagesFrame.layout().addWidget(ImageList.instance)

        app_notifier.viewCreated.connect(self.attach_uv_viewer)
        app_notifier.viewCreated.connect(lambda *_: self.attach_layer_model_listener())
        app_notifier.viewCreated.connect(self.attach_shortcuts_listeners)

        logger.debug("central_widget details: %s %s", self.central_widget, self.central_widget.ConnectButton)
        logger.debug(
            "UI file path: %s",
            os.path.join(
                os.path.dirname(os.path.realpath(__file__)), "BlenderKritaLinkUI.ui"
            )
        )

        def image_search_change(text: str):
            logger.debug("search change: %s", text)
            ImageList.instance.update_images_list(ImageList.image_list, text)

        self.central_widget.image_search.textChanged.connect(image_search_change)
        self.last_send_pixels_time = 0
        MessageListener("SELECT_UVS", self.handle_uv_response)
        MessageListener("GET_UV_OVERLAY", self.handle_uv_overlay)
        MessageListener("REFRESH", self.refresh_handle)

        attach_watch = QTimer(self)
        attach_watch.setInterval(300)
        attach_watch.timeout.connect(self.attach_uv_viewer)
        attach_watch.start()

        def watch_disable():
            self.central_widget.DisconnectButton.setEnabled(
                self.connection.connection is not None
            )
            self.central_widget.ConnectButton.setEnabled(
                self.connection.connection is None
            )
            self.central_widget.blender_images.setEnabled(
                self.connection.connection is not None
            )
            self.central_widget.uvs.setEnabled(self.connection.connection is not None)

            doc = Krita.instance().activeDocument()
            link_in_doc = (
                len(
                    [
                        (key, value)
                        for key, value in self.connection.linked_images.items()
                        if value["document"] == doc
                    ]
                )
                > 0
            )
            self.central_widget.SendDataButton.setEnabled(link_in_doc)

        disable_timer = QTimer(self)
        disable_timer.setInterval(100)
        disable_timer.timeout.connect(watch_disable)
        disable_timer.start()

    def refresh_handle(self, message):
        self.refresh_time = 0

    def attach_shortcuts_listeners(self):
        logger.info("onviewcreated, attaching shortcuts listeners...")

        def uv_show_toggle(_):
            toggled_state = not Settings.getSetting("showUVs")
            Settings.setSetting("showUVs", toggled_state)
            self.central_widget.ShowUVCheckbox.setCheckState(Checked if toggled_state else Unchecked)
            for uo in UvOverlay.INSTANCES_SET:
                if not sip.isdeleted(uo):
                    uo.update()

        Krita.instance().action("UVsToggleOnOff").triggered.connect(uv_show_toggle)
        Krita.instance().action("sendImage").triggered.connect(
            self.send_pixels_debouncer.cal
        )
        Krita.instance().action("refreshUVs").triggered.connect(
            self.uv_overlay_debouncer.cal
        )

        Krita.instance().notifier().viewClosed.connect(self.get_image_data)
        Krita.instance().notifier().imageClosed.connect(self.get_image_data)

    def connect_blender(self):
        self.attach_layer_model_listener()
        # both callbacks are called from the connection thread
        self.connection.connect(
            lambda: self.on_ui(self.on_blender_connected),
            lambda: self.on_ui(lambda: (
                self.central_widget.ConnectionStatus.setText(
                    "Status: blender disconnected",
                ),
                UvOverlay.set_polygons([]),
                ImageList.instance.clear_signal.emit(),
            )),
        )
        win = Krita.instance().activeWindow().qwindow()
        if not self.avc_connected:
            win.activeViewChanged.connect(self.active_view_changed)
            logger.info("connected krita to blender active view changed")
        self.avc_connected = True

    def on_blender_connected(self):
        self.central_widget.ConnectionStatus.setText("Status: blender connected")
        Thread(target=self.get_image_data).start()

    def get_image_data(self):
        if self.connection is None or self.connection.connection is None:
            return
        logger.info(
            "get_image_data log: linked_doc=%s inside_docs=%s",
            self.connection.linked_document,
            self.connection.linked_document in Krita.instance().documents(),
        )
        images = asyncio.run(self.connection.request({"type": "GET_IMAGES"}))
        self.on_ui(lambda: self.central_widget.image_search.setText(""))

        ImageList.instance.refresh_signal.emit(images["data"])
        kv = [(key, value) for key, value in self.connection.linked_images.items()]
        for image_name, img in kv:
            if img["document"] not in Krita.instance().documents():
                self.connection.release_memory(image_name)
                del self.connection.linked_images[image_name]
        ImageList.instance.refresh_signal.emit(images["data"])

    def refresh_document(self, doc):
        root_node = doc.rootNode()
        if root_node and len(root_node.childNodes()) > 0:
            root_node.setBlendingMode(root_node.blendingMode())

    def send_pixels(self):
        if self.connection is None:
            return
        doc = Krita.instance().activeDocument()
        image_obj = None

        dupa_list = [
            (key, value)
            for key, value in self.connection.linked_images.items()
            if value["document"] == doc
        ]
        dupa_names = [key for (key, _) in dupa_list]
        logger.debug("linked image names to send: %s", dupa_names)

        for key, value in dupa_list:
            image_obj = value
            linked_doc = image_obj["document"]

            if doc != linked_doc or not linked_doc:
                return
            blender_image = self.connection.get_image(key)
            if blender_image["size"] != [doc.width(), doc.height()]:
                self.connection.remove_link(key)
                return

            if self.advancedRefresh == 1:
                self.refresh_document(doc)
            elif self.advancedRefresh == 2:
                doc.refreshProjection()

        def write_mem():
            depth = Krita.instance().activeDocument().colorDepth()
            for key, value in dupa_list:
                if self.central_widget.send_delay.value() > 0.0:
                    time.sleep(self.central_widget.send_delay.value())
                if value["type"] == "layer":
                    pixelBytes = value["layer"].projectionPixelData(
                        0, 0, doc.width(), doc.height()
                    )
                else:
                    pixelBytes = doc.pixelData(0, 0, doc.width(), doc.height())
                self.connection.write_memory(pixelBytes, value["memoryObject"])

            if self.refresh_time < time.time() - 3:
                self.refresh_time = time.time()
                self.connection.send_message(
                    {
                        "type": "REFRESH",
                        "depth": depth,
                        "requestId": 2137,
                        "data": {
                            "size": [doc.width(), doc.height()],
                            "names": dupa_names,
                        },
                    }
                )

        Thread(target=write_mem).start()

    def attach_layer_model_listener(self):
        """Send on layer property changes too (opacity, visibility, blending
        mode, order...): they happen in the Layers docker, not on the canvas,
        so the canvas event filter never sees them."""
        if not hasattr(self, "_layer_models"):
            self._layer_models = set()
            self._layer_signatures = {}
        window = Krita.instance().activeWindow()
        if window is None:
            return
        layer_box = window.qwindow().findChild(QObject, "KisLayerBox")
        if layer_box is None:
            return
        for obj in layer_box.findChildren(QObject):
            if obj.metaObject().className() != "KisNodeModel" or id(obj) in self._layer_models:
                continue
            self._layer_models.add(id(obj))
            for signal_name in ("dataChanged", "rowsInserted", "rowsRemoved", "rowsMoved", "layoutChanged"):
                getattr(obj, signal_name).connect(lambda *_: self.on_layer_model_change())
            logger.info("listening to layer property changes")

    def on_layer_model_change(self):
        if not Settings.getSetting("listenCanvas"):
            return
        doc = Krita.instance().activeDocument()
        if doc is None:
            return
        try:
            signature = linked_signature(self.connection.linked_images, doc)
        except Exception as e:
            logger.debug("layer signature failed: %s", e)
            return
        key = id(doc)
        previous = self._layer_signatures.get(key)
        self._layer_signatures[key] = signature
        # thumbnails also emit dataChanged while painting; only real property
        # changes (not the first look at a document) trigger a send
        if signature is not None and previous is not None and previous != signature:
            logger.debug("layer properties changed, sending")
            self.on_update_image({"paint": False})

    def on_listen_change(self, checked):
        logger.info("draw Listen changed: %s", checked)
        Settings.setSetting("listenCanvas", checked == 2)

    def on_update_image(self, x):
        logger.debug("listenCanvas: %s", Settings.getSetting("listenCanvas"))
        if not Settings.getSetting("listenCanvas"):
            return
        if x["paint"]:
            self.send_pixels_debouncer.cal()
        else:
            t = Timer(0.25, self.send_pixels_debouncer.cal)
            t.start()

    def canvasChanged(self, canvas):
        logger.debug("something Happened on canvas")

    def active_view_changed(self):
        logger.info("active view changed")
        self.get_image_data()
        self.attach_uv_viewer()
        # another document may be linked to other images
        self.refresh_uv_overlay_now()

    def attach_uv_viewer(self):
        active_window = Krita.instance().activeWindow()
        if active_window is None:
            return
        active_view = active_window.activeView()
        if active_view is None or active_view.window() is None:
            return
        qv = get_q_view(active_view)
        if qv is None:
            return
        overlay = qv.findChild(UvOverlay, "UVOVERLAY")

        if overlay is not None:
            return

        if active_view.document() is None:
            return
        my_overlay = UvOverlay(active_view)
        my_overlay.show()

    def select_uvs(self):
        mirror = Settings.getSetting("uvMirror")
        uvs = asyncio.run(self.connection.request({
            "type": "SELECT_UVS",
            "options": {"mirror": True if mirror is None else bool(mirror)},
        }))
        logger.debug("select_uvs: %s", format_message(uvs))

    def select_grow_pixels(self) -> int:
        try:
            return int(self.select_grow_spinbox.value())
        except Exception:
            return 0

    def on_uv_option_change(self, key, state):
        Settings.setSetting(key, state == Checked or state == 2)
        self.refresh_uv_overlay_now()

    def _run_ui_call(self, fn):
        try:
            fn()
        except Exception as e:
            logger.error("UI call failed: %s\n%s", e, traceback.format_exc())

    def on_ui(self, fn):
        """Qt widgets may only be touched from the UI thread, but connection
        callbacks, message listeners and debouncer timers run on worker
        threads. Walking the widget tree there (findChild) while the UI thread
        changes it crashed Krita on reconnect."""
        self.ui_call_signal.emit(fn)

    def refresh_uv_overlay_now(self):
        # also called from worker threads (link/unlink, debounced sends)
        self.on_ui(self._refresh_uv_overlay_now)

    def _refresh_uv_overlay_now(self):
        self.uv_overlay_debouncer.last_time = 0
        self.uv_overlay_debouncer.cal()

    def get_uv_overlay(self):
        if self.connection is None or self.connection.connection is None:
            return
        asyncio.run(self.connection.request(uv_overlay_request(self.connection)))

    def handle_uv_response(self, message):
        action = Krita.instance().action("select_shapes")
        width_height = [
            Krita.instance().activeDocument().width(),
            Krita.instance().activeDocument().height(),
        ]
        faces = message["data"]
        if action is not None:
            logger.debug("action 'select_shapes' exists, triggering select")
            for g in faces:
                for f in g:
                    f[0] *= width_height[0]
                    f[1] *= width_height[1]
            action.setData(faces)
            action.trigger()
            action.setData([])
        else:
            # the "select_shapes" action comes from the optional C++ plugin
            # (UVSelectionAddition), which is not available on every platform
            # (e.g. macOS). Build the selection with the Python API instead.
            logger.info("'select_shapes' not available, using the Python selection")
            self.select_polygons_signal.emit(faces)

    def uv_to_new_layer(self):
        krita_instance = Krita.instance()
        document = krita_instance.activeDocument()
        if document:
            new_layer = document.createNode("UV_layer", "paintLayer")
            document.rootNode().addChildNode(new_layer, None)
            image = UvOverlay.exportImage(new_layer)

            ptr = image.bits()
            size = image.sizeInBytes() if hasattr(image, "sizeInBytes") else image.byteCount()
            ptr.setsize(size)
            raw_bytes = ptr.asstring() if hasattr(ptr, "asstring") else bytes(ptr)
            new_layer.setPixelData(
                QByteArray(raw_bytes), 0, 0, document.width(), document.height()
            )

            document.refreshProjection()

    def handle_uv_overlay(self, message):
        logger.debug("handle_uv_overlay")
        # message listeners run on the connection thread
        self.on_ui(lambda: self._apply_uv_overlay(message))

    def _apply_uv_overlay(self, message):
        UvOverlay.set_polygons(message["data"])
        for ov in UvOverlay.INSTANCES_SET:
            if not sip.isdeleted(ov):
                ov.update_stuff()

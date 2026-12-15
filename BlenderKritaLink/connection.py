from multiprocessing.connection import Connection, Listener, Client
import hashlib
import os
import secrets
from threading import Thread, Event
from multiprocessing import shared_memory
import bpy
import numpy as np
import traceback
from .image_manager import ImageManager
from .uv_extractor import getUvOverlay
from pprint import pprint
from contextlib import contextmanager
from .logger import logger, configure_logger


@contextmanager
def shared_memory_context(name: str, size: int, destroy: bool, create=bool):
    shm = None
    if size is None:
        shm = shared_memory.SharedMemory(name=name, create=create)
    else:
        shm = shared_memory.SharedMemory(name=name, create=create, size=size)

    try:
        yield shm
    finally:
        if destroy:
            shm.unlink()
        else:
            shm.close()


def shm_name(prefix: str, port, image_name=None) -> str:
    """Shared memory segment name, identical on the Krita and Blender side.

    macOS limits POSIX shared memory names to 31 characters (including the
    leading slash Python adds), so long or non-ASCII image names would fail to
    link. Short ASCII names keep the old format; anything else is hashed.
    """
    raw = prefix + str(port)
    if image_name is not None:
        raw += "_" + str(image_name)
    if len(raw) <= 29 and raw.isascii():
        return raw
    digest = hashlib.sha1(raw.encode("utf-8")).hexdigest()[:16]
    return "bkl" + str(port) + "_" + digest


AUTHKEY_DIR = os.path.join(os.path.expanduser("~"), ".config", "blender-krita-link")


def authkey_path(port) -> str:
    return os.path.join(AUTHKEY_DIR, "authkey-" + str(port))


def create_authkey(port) -> bytes:
    """Create a fresh random auth key for this listener and store it in a file
    only the current user can read. Krita reads it when connecting.

    The connection uses multiprocessing (pickle), so anyone who can connect can
    run code in Blender; a hard-coded key would let any local process do so.
    """
    key = secrets.token_hex(32).encode("ascii")
    os.makedirs(AUTHKEY_DIR, mode=0o700, exist_ok=True)
    try:
        os.chmod(AUTHKEY_DIR, 0o700)
    except OSError:
        pass
    path = authkey_path(port)
    tmp = path + ".tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        os.write(fd, key)
    finally:
        os.close(fd)
    os.replace(tmp, path)
    return key


class KritaConnection:
    PORT = 65431
    PASS: bytes = b""  # random per listener, see create_authkey()
    LINK_INSTANCE = None
    UV_OPTIONS = None  # last UV overlay options sent by Krita
    STATUS: str = "listening"
    CONNECTION = None
    listener = None

    def __init__(self) -> None:
        if not KritaConnection.LINK_INSTANCE:
            KritaConnection.LINK_INSTANCE = self

    def cleanup(self):
        logger.info("cleanup")
        if KritaConnection.CONNECTION is not None:
            logger.info("sending close")
            self.__STOP_SIGNAL.set()

        elif self.listener is not None:
            logger.info("accepting")
            with Client(
                ("localhost", KritaConnection.PORT), authkey=KritaConnection.PASS
            ) as connection:
                self.__STOP_SIGNAL.set()
                connection.send("close")

    def timeout_listener(self):
        if self.listener is not None:
            logger.info("accepting")
            with Client(
                 self.listener.address, authkey=KritaConnection.PASS
            ) as connection:
                connection.send("close")
                self.listener.close()

    def start(self):
        self.__STOP_SIGNAL = Event()
        self.__THREAD = Thread(target=self.krita_listener)
        self.__THREAD.start()
        KritaConnection.CONNECTION: None | Connection = None
        KritaConnection.STATUS = "listening"

    def update_message(self, message: str):
        logger.info("UPDATING MESSAGE: %s", message)
        KritaConnection.STATUS = message

    @staticmethod
    def send_message(message):
        if KritaConnection.CONNECTION is not None:
            KritaConnection.CONNECTION.send(message)
        else:
            logger.warning("no connection available")

    def export_image(self,msg):
        logger.debug("exporting image msg data: %s", msg["data"])
        d = ImageManager.INSTANCE.get_image_from_name(
            msg["data"]["image"]["name"]
        )
        logger.info("hello, successfully got things")
        if d is None:
            return

        lenght = len(d.pixels)
        bdepth = 4
        if msg["data"]["depth"] == "F32":
            bdepth = 4
        elif msg["data"]["depth"] == "F16":
            bdepth = 2
        elif msg["data"]["depth"] == "U16":
            bdepth = 2
        elif msg["data"]["depth"] == "U8":
            bdepth = 1

        logger.info("depth: %s len %s", bdepth, lenght)
        np_arr = np.zeros(lenght, dtype=np.float32)
        d.pixels.foreach_get(np_arr)
        if msg["data"]["depth"][0] == "U":
            np_arr = np.rint(
                np.multiply(np_arr, pow(255, bdepth))
            )
        logger.info(
            "%s %s %s %s %s",
            lenght,
            bdepth,
            lenght * bdepth,
            d.size[0],
            d.size[1] * bdepth * d.size[0],
        )
        with shared_memory_context(
            name=shm_name("blender-krita", KritaConnection.PORT),
            size=lenght * bdepth,
            destroy=False,
            create=False,
        ) as new_shm:
            arr = None
            logger.info("mem created")
            t = None
            match msg["data"]["depth"]:
                case "F32":
                    t = np.float32  # 'f'
                case "F16":
                    t = np.float16  # 'e'
                case "U16":
                    t = np.uint16  # 'H'
                    np_arr = np_arr.astype(t)
                    np_arr = np_arr.reshape(
                        d.size[0] * d.size[1], 4
                    )
                    np_arr[:, [2, 0]] = np_arr[:, [0, 2]]
                    np_arr = np_arr.flatten()
                case "U8":
                    t = np.uint8  # 'B'
                    np_arr = np_arr.astype(t)
                    np_arr = np_arr.reshape(
                        d.size[0] * d.size[1], 4
                    )
                    np_arr[:, [2, 0]] = np_arr[:, [0, 2]]
                    np_arr = np_arr.flatten()

                case _:
                    t = np.float32
            np_arr = np_arr.reshape(
                (d.size[1], d.size[0], 4)
            )
            np_arr = np.flipud(np_arr).flatten()
            arr = np.frombuffer(new_shm.buf, t, lenght)
            np.copyto(arr, np_arr)
            arr = None

    def handle_message(self,msg):
        conn = KritaConnection.CONNECTION
        if not isinstance(msg, object) or "type" not in msg or "requestId" not in msg: 
            return
        type = msg["type"]
        match type:
            case "REFRESH":
                size = msg["data"]["size"]
                pixelsize = int(msg["depth"][1:])//8
                for image in msg["data"]["names"]:
                
                    with shared_memory_context(
                        name=shm_name("krita-blender", KritaConnection.PORT, image),
                        size=size[0]*size[1]*pixelsize*4,
                        destroy=False,
                        create=False,
                    ) as existing_shm:
                        logger.info("refresh initiated %s", len(existing_shm.buf))
                        self.update_message("got The Image")
                        pixels_array = None
                        match msg["depth"]:
                            case "F32":
                                pixels_array = np.frombuffer(
                                    existing_shm.buf, dtype=np.float32, count=size[0]*size[1]*4
                                )
                            case "F16":
                                pixels_array = np.frombuffer(
                                    existing_shm.buf, dtype=np.float16, count=size[0]*size[1]*4
                                )
                            case "U8":
                                pixels_array = np.frombuffer(
                                    existing_shm.buf, dtype=np.uint8, count=size[0]*size[1]*4
                                )
                            case "U16":
                                pixels_array = np.frombuffer(
                                    existing_shm.buf, dtype=np.uint16, count=size[0]*size[1]*4
                                )
                        
                        logger.info("refresh initiated")
                        try:
                            ImageManager.UPDATING_IMAGE.acquire()
                            ImageManager.INSTANCE.update_image(pixels_array,image)
                            pixels_array = None
                        finally:
                            pixels_array = None
                            ImageManager.UPDATING_IMAGE.release()
                        logger.info("refresh complete")
                        self.update_message("connected")
                    conn.send(
                        {
                            "type": "REFRESH",
                            "depth": msg["depth"],
                            "requestId": msg["requestId"],
                            "data": 1,
                        }
                    )

            case "GET_IMAGES":
                data = []
                for image in bpy.data.images:
                    data.append(
                        {
                            "name": image.name,
                            "path": bpy.path.abspath(
                                image.filepath
                            ),
                            "size": [image.size[0], image.size[1]],
                        }
                    )

                logger.debug("GET_IMAGES msg: %s", msg)
                conn.send(
                    {
                        "type": "GET_IMAGES",
                        "data": data,
                        "requestId": msg["requestId"],
                    }
                )
                logger.info("message sent")

            case "REMOVE_LINK":
                ImageManager.INSTANCE.set_image_name(None)
                conn.send(
                    {
                        "type": "REMOVE_LINK",
                        "data": None,
                        "requestId": msg["requestId"],
                    }
                )

            case "SELECT_UVS":
                logger.info("sending UV data: ")
                # selection from Blender's selected faces, never from the image mode
                options = dict(msg.get("options") or {})
                options["source"] = "selection"
                data = getUvOverlay(options)
                conn.send(
                    {
                        "type": "SELECT_UVS",
                        "data": data,
                        "noshow": True,
                        "requestId": msg["requestId"],
                    }
                )

            case "GET_UV_OVERLAY":
                logger.info("getting uv overlay")
                if "options" in msg:
                    KritaConnection.UV_OPTIONS = msg["options"]
                data = getUvOverlay(KritaConnection.UV_OPTIONS)
                conn.send(
                    {
                        "type": "GET_UV_OVERLAY",
                        "data": data,
                        "noshow": True,
                        "requestId": msg["requestId"],
                    }
                )

            case "IMAGE_TO_LAYER":
                logger.info("OMG krita requests blender image")
                self.export_image(msg)
                conn.send(
                    {
                        "type": "IMAGE_TO_LAYER",
                        "data": "",
                        "imageData": "",
                        "requestId": msg["requestId"],
                    }
                )

            case _:
                conn.send(
                    {
                        "type": "nop",
                        "data": None,
                        "requestId": msg["requestId"],
                    }
                )


    def krita_listener(self):
        configure_logger(KritaConnection.PORT)
        self.update_message("listening")
        while not self.__STOP_SIGNAL.isSet():
            KritaConnection.LINK_INSTANCE = self
            address = ("localhost", KritaConnection.PORT)
            self.update_message("listening")
            KritaConnection.PASS = create_authkey(KritaConnection.PORT)
            self.listener = Listener(address, authkey=KritaConnection.PASS)
            listener = self.listener
            conn = listener.accept()
            self.update_message("connected")
            KritaConnection.CONNECTION = conn
            logger.info("connection accepted")
            ImageManager.INSTANCE.set_image_name(None)
            try:
                self.update_message("connected")
                while not self.__STOP_SIGNAL.isSet():
                    pol = conn.poll(0.1)
                    if not pol:
                        continue
                    msg = conn.recv()
                    if conn.closed:
                        break
                    logger.debug("received msg: %s", msg)
                    if msg == "close":
                        logger.info("closed msg received: %s", msg)
                        conn.close()
                        ImageManager.INSTANCE.set_image_name(None)
                        self.update_message("closed")
                        break
                    else:
                        self.handle_message(msg)

            except Exception as e:
                logger.error("Error in listener loop: %s", traceback.format_exc())
                if KritaConnection.CONNECTION is not None:
                    KritaConnection.CONNECTION.close()

            KritaConnection.CONNECTION = None

            listener.close()
            self.listener = None
            if self.__STOP_SIGNAL.is_set():
                KritaConnection.STATUS = "listening"
                listener.close()
                return

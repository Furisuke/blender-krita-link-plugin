# macOS fix (issue #28): multiprocessing.shared_memory registers every segment with
# Python's resource tracker. Inside Krita, sys.executable is the Krita binary, so the
# tracker child process exits immediately and the next write to its pipe kills Krita
# with SIGPIPE. The shared memory here is always unlinked explicitly, so skip the
# tracker for shared_memory segments.
from multiprocessing import resource_tracker as _resource_tracker

_orig_register = _resource_tracker.register
_orig_unregister = _resource_tracker.unregister


def _register(name, rtype):
    if rtype == "shared_memory":
        return None
    return _orig_register(name, rtype)


def _unregister(name, rtype):
    if rtype == "shared_memory":
        return None
    return _orig_unregister(name, rtype)


_resource_tracker.register = _register
_resource_tracker.unregister = _unregister

from krita import DockWidgetFactory, DockWidgetFactoryBase, Krita
# from krita import DockWidgetFactory, DockWidgetFactoryBase, Krita
from .blender_krita_link import BlenderKritaLink, BlenderKritaLinkExtension


DOCKER_ID = "template_docker"
instance = Krita.instance()

extension = BlenderKritaLinkExtension(parent = instance)
instance.addExtension(extension)

dock_widget_factory = DockWidgetFactory(
    DOCKER_ID, DockWidgetFactoryBase.DockPosition.DockRight, BlenderKritaLink
)

instance.addDockWidgetFactory(dock_widget_factory)

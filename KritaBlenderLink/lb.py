import hashlib
import os
import time
from threading import Timer
from .qt_compat import QObject, EvMouseButtonPress, EvWheel
from multiprocessing import shared_memory
from contextlib import contextmanager
from .logger import logger

class Debouncer:
    def __init__(self, fn, time, non_debounced=lambda: None) -> None:
        self.fn = fn
        self.time = time
        self.last_time = 0
        self.finished = True
        self.non_debounced = non_debounced

    def cal(self):
        time_now = time.time()
        logger.debug("Debouncer.cal called: time_now=%s time=%s", time_now, time.time())
        self.non_debounced()
        if time_now - self.last_time > self.time:

            def execute():
                if self.finished:
                    try:
                        self.finished = False
                        self.last_time = time_now
                        self.fn()
                    finally:
                        self.finished = True
                        logger.debug("Debouncer execute finished: time_now=%s time=%s", time_now, time.time())
                    
            if self.finished:
                execute()
                return

            t = Timer(self.time, execute)
            t.start()


class ColorButtonFilter(QObject):
    def __init__(self, function,wheel_handler=None):
        super().__init__()
        self.function = function
        self.wheel_handler = wheel_handler 
    def eventFilter(self, obj, event):
        if event.type() == EvMouseButtonPress:
            if self.function:
                self.function()
            return True
        if event.type() == EvWheel:
            logger.debug("ColorButtonFilter wheel event delta: %s", event.angleDelta())
            if self.wheel_handler:
                self.wheel_handler(event.angleDelta())
        return super().eventFilter(obj, event)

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

def check_shared_memory_exists(name):
    try:
        shm = shared_memory.SharedMemory(name=name)
        shm.close()
        return True
    except FileNotFoundError:
        return False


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


def read_authkey(port) -> bytes:
    """Auth key written by the Blender add-on when it starts listening."""
    with open(authkey_path(port), "rb") as f:
        return f.read().strip()

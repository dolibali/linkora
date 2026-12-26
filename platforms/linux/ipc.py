"""Local Linux peer identity and event-driven file wakeups."""
from contextlib import contextmanager
import ctypes
import os
import select
import socket
import struct


def peer(client):
    return struct.unpack("3i", client.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12))[:2]


@contextmanager
def watch_file(path):
    lib = ctypes.CDLL(None, use_errno=True)
    fd = lib.inotify_init1(os.O_CLOEXEC)
    if fd < 0:
        raise ValueError("watch_unavailable")
    try:
        if lib.inotify_add_watch(fd, os.fsencode(path), 2 | 8 | 1024 | 2048) < 0:
            raise ValueError("watch_unavailable")

        def changed(timeout):
            if not select.select([fd], [], [], timeout)[0]:
                return False
            return bool(os.read(fd, 65536))

        yield changed
    finally:
        os.close(fd)

"""Darwin local socket credentials and vnode change notifications."""
from contextlib import closing, contextmanager
import ctypes
import select


def peer(client):
    # SOL_LOCAL / LOCAL_PEERPID (Darwin sys/un.h). Fail closed on other transports.
    pid = client.getsockopt(0, 2)
    uid, gid = ctypes.c_uint(), ctypes.c_uint()
    if ctypes.CDLL(None).getpeereid(client.fileno(), ctypes.byref(uid), ctypes.byref(gid)):
        raise ValueError("wrong_peer")
    return pid, uid.value


@contextmanager
def watch_file(path):
    with path.open("rb") as handle, closing(select.kqueue()) as queue:
        event = select.kevent(handle.fileno(), filter=select.KQ_FILTER_VNODE,
                              flags=select.KQ_EV_ADD | select.KQ_EV_CLEAR,
                              fflags=select.KQ_NOTE_WRITE | select.KQ_NOTE_DELETE | select.KQ_NOTE_RENAME)
        queue.control([event], 0, 0)
        yield lambda timeout: bool(queue.control([], 1, timeout))

"""One code directory per release, one shared state directory per installation."""
from pathlib import Path
import os

CODE = Path(__file__).resolve().parents[1]
ROOT = CODE
LEASE = ()


def pin(fd):
    global ROOT, LEASE
    if CODE.parent.name != "runtime" or CODE.parent.parent.name != ".state" or not os.path.samefile(fd, CODE / "linkora"):
        raise ValueError("invalid_release")
    os.set_inheritable(fd, False)
    ROOT = CODE.parents[2]
    LEASE = (fd,)

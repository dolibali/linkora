"""Only the host backend knows how to locate desktop applications."""
import os
from pathlib import Path
import shutil
import sys
from typing import NamedTuple

from core.errors import LaunchIssue


class Installation(NamedTuple):
    path: str
    executable: str
    identifier: str
    version: str

    @property
    def binary(self):
        return Path(self.executable).name


def installation(target):
    if sys.platform == "darwin":
        from .macos.apps import locate
        return locate(target)
    raise LaunchIssue("desktop", "unsupported_platform", "Desktop integration currently requires macOS.")


def command(name, variable, bundled, *, prefer_bundle=False):
    """Do not silently ignore a user-specified executable."""
    explicit = os.environ.get(variable)
    path = shutil.which(os.path.expanduser(explicit) if explicit else name)
    if not explicit and (prefer_bundle or not path):
        path = next((str(p) for p in bundled() if p.is_file() and os.access(p, os.X_OK)), path)
    if not path:
        raise LaunchIssue("desktop", name + "_cli_missing", f"Check {variable} or install {name}.")
    return os.path.abspath(path)

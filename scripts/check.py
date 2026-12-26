"""Run the offline checks without client accounts, a network or an active desktop."""
import os
from pathlib import Path
import subprocess
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[1]


def main():
    if sys.platform != "darwin" or sys.version_info < (3, 11):
        raise SystemExit("Full checks require macOS and Python 3.11 or newer.")
    sys.path.insert(0, str(ROOT))
    from adapters.gui import SOURCES

    with tempfile.TemporaryDirectory() as tmp:
        env = {k: v for k, v in os.environ.items() if not k.startswith(("LINKORA_", "GIT_"))}
        env.update(HOME=tmp, PATH=os.path.dirname(sys.executable) + os.pathsep + os.defpath)
        subprocess.run([sys.executable, "-B", "-m", "unittest", "discover", "-s", "tests", "-q"],
                       cwd=ROOT, env=env, check=True)
        swift = ["swiftc", "-parse-as-library", *SOURCES]
        subprocess.run([*swift, "-typecheck"], cwd=ROOT, check=True)
        fixture = Path(tmp) / "controls-fixture"
        subprocess.run([*swift, "-D", "FIXTURE", "tests/control_fixture.swift", "-o", fixture],
                       cwd=ROOT, check=True)
        subprocess.run([fixture], cwd=ROOT, check=True)


if __name__ == "__main__":
    main()

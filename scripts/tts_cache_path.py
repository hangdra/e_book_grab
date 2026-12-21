"""Diagnose Python file access separately from PowerShell directory creation."""
from pathlib import Path
import sys
from tempfile import TemporaryFile


def probe_cache(folder):
    try:
        with TemporaryFile(dir=folder) as probe:
            probe.write(b"1")
            probe.flush()
    except OSError as exc:
        return f"{type(exc).__name__}: {exc}"
    return "OK"


if __name__ == "__main__":
    print(probe_cache(Path(sys.argv[1])))

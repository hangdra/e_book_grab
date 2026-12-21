"""Diagnose Python file access separately from PowerShell directory creation."""
import os
import sys
import uuid
from pathlib import Path


def probe_cache(folder):
    probe_path = Path(folder) / f".write-probe-{os.getpid()}-{uuid.uuid4().hex}.tmp"
    try:
        # TemporaryFile retries PermissionError forever on Windows when
        # os.access reports the directory as writable. Create one uniquely
        # named file so the first error is reported instead of hanging.
        with open(probe_path, "xb") as probe:
            probe.write(b"1")
    except OSError as exc:
        try:
            probe_path.unlink()
        except OSError:
            pass
        return f"{type(exc).__name__}: {exc}"
    try:
        probe_path.unlink()
    except OSError as exc:
        return f"{type(exc).__name__}: {exc}"
    return "OK"


if __name__ == "__main__":
    print(probe_cache(Path(sys.argv[1])))

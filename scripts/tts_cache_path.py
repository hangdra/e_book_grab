"""Select writable GPU compiler directories before importing PyTorch."""
import os
from pathlib import Path
import sys
from tempfile import TemporaryFile


def select_cache(environ):
    candidates = [environ.get("EBOOK_TTS_GPU_CACHE"),
                  Path(environ["EBOOK_TTS_DATA_DIR"]) / "cache_dir"]
    if environ.get("LOCALAPPDATA"):
        candidates.append(Path(environ["LOCALAPPDATA"]) / "EBookTTS" / "GPUCache")
    for root in filter(None, candidates):
        try:
            root = Path(root).resolve()
            for name in ("torchinductor", "triton", "torch_ext", "cuda"):
                folder = root / name
                folder.mkdir(parents=True, exist_ok=True)
                with TemporaryFile(dir=folder) as probe:
                    probe.write(b"1")
                    probe.flush()
            return root
        except OSError as exc:
            print(f"GPU cache unavailable: {exc}", file=sys.stderr)
    raise SystemExit("Set EBOOK_TTS_GPU_CACHE to a writable directory and retry.")


if __name__ == "__main__":
    print(select_cache(os.environ))

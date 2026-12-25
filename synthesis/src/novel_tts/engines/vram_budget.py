"""Common CUDA driver-free memory reservation; no torch dependency."""
import math
import os

MIB = 1024**2

def reserve_percent():
    try:
        value = float(os.environ.get("NOVEL_TTS_VRAM_RESERVE_PERCENT", "15"))
        return max(5., min(50., value)) if math.isfinite(value) else 15.
    except (TypeError, ValueError):
        return 15.

def reserve_bytes(total, minimum_mb=None):
    if minimum_mb is None:
        try:
            minimum_mb = int(os.environ.get("NOVEL_TTS_VRAM_FLOOR_MB", "512"))
        except ValueError:
            minimum_mb = 512
    return max(max(0, int(minimum_mb)), math.ceil(total * reserve_percent() / (100*MIB))) * MIB

def warn_bytes(total, configured_mb=1536):
    return max(reserve_bytes(total) + 256*MIB, configured_mb*MIB)

def official_batch_limit(free, total, per_row, count, workspace=1024*MIB):
    """Dynamic fallback only: budget worst-case KV + temporary activation room."""
    available = free - reserve_bytes(total) - workspace
    per_row = max(1, math.ceil(per_row * 1.35))
    return max(0, min(count, available // per_row))

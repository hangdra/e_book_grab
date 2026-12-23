"""进程内最近 32 个 Qwen 批次，只保留数值。"""
import os
import time
import subprocess
from functools import lru_cache
from collections import deque
from threading import Lock

_rows = deque(maxlen=32)
_lock = Lock()


_counts = dict(parts=0, retried=0, abnormal=0, downgrades=0, reused=0, scan_sec=0., failed_sec=0., pending=0)


FLAGS = ("duration_sort", "incremental_penalty", "graph_metrics", "adaptive_eos", "short_kv", "full_sub", "codec_sort", "codec_trim", "real_eos", "continuous")
_overrides = {}
_reset_at = 0.0


def enabled(key):
    default = "0" if key in {"codec_sort", "real_eos", "continuous"} else "1"
    return _overrides.get(key, os.getenv("NOVEL_TTS_" + key.upper(), default) != "0")


def configure(key, value):
    global _reset_at
    if key not in FLAGS or type(value) is not bool:
        raise ValueError("无效开关")
    with _lock:
        if enabled(key) != value:
            _overrides[key] = value
            _reset_at = time.perf_counter()
            _rows.clear()


def count(**changes):
    with _lock:
        for key, value in changes.items():
            _counts[key] += value


@lru_cache(maxsize=1)
def _gpu_sample(interval):
    fields = "name,utilization.gpu,memory.used,memory.total,power.draw,temperature.gpu"
    device = os.getenv("CUDA_VISIBLE_DEVICES", "0").split(",")[0]
    if not device or device == "-1":
        return None
    try:
        result = subprocess.run(
            ["nvidia-smi", "-i", device, "--query-gpu=" + fields, "--format=csv,noheader,nounits"],
            capture_output=True, text=True, timeout=2, check=True,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        name, *values = result.stdout.strip().split(", ")
        if len(values) != 5:
            return None
        gpu = {"name": name}
        for key, value in zip(("util", "used", "total", "watts", "temp"), values):
            try:
                gpu[key] = float(value)
            except ValueError:
                gpu[key] = None
        return gpu
    except (OSError, ValueError, subprocess.SubprocessError):
        return None


def gpu_sample():
    return _gpu_sample(int(time.monotonic() // 3))


def record(count, elapsed, audio, graph=None, started=None):
    with _lock:
        if started is not None and started < _reset_at:
            return
        _rows.append((time.time(), count, elapsed, audio, graph))


def pending(size):
    with _lock:
        _counts["pending"] = size


def snapshot():
    with _lock:
        rows = list(_rows)
        counts = dict(_counts)
        flags = {key: enabled(key) for key in FLAGS}
    if not rows:
        return {"batches": 0, "counts": counts, "flags": flags}
    graphs = [row[4] for row in rows if row[4]]
    frames = sum(g["frames"] for g in graphs)
    slots = sum(g["frames"] * g["batch"] for g in graphs)
    useful = sum(g["useful"] for g in graphs)
    stages = dict(sample=0., sub=0., assembly=0., talk=0., decode=0., other=0.)
    for _, _, elapsed, _, g in rows:
        if not g:
            continue
        keys = ("sample", "sub", "assembly", "talk")
        measured = sum(g[k] for k in keys)
        if not measured:
            continue
        decode = min(elapsed, g.get("decode_sec", 0))
        loop = min(elapsed - decode, g.get("loop_sec", elapsed))
        for key in keys:
            stages[key] += loop * g[key] / measured
        stages["decode"] += decode
        stages["other"] += elapsed - decode - loop
    total = sum(stages.values())
    audio = sum(r[3] for r in rows)
    stamp, count, elapsed, seconds, last = rows[-1]
    return {
        "singles": sum(row[1] == 1 for row in rows),
        "single_sec": sum(row[2] for row in rows if row[1] == 1),
        "full_batches": sum(bool(g and n >= g["batch"]) for _, n, _, _, g in rows),
        "counts": counts,
        "graph_hits": sum(g.get("replayed", False) for g in graphs),
        "flags": flags,
        "updated": stamp, "batches": len(rows), "graph_batches": len(graphs),
        "count": count, "batch": last["batch"] if last else None,
        "rtf": elapsed / seconds if seconds else None,
        "mean_rtf": sum(r[2] for r in rows) / audio if audio else None,
        "efficiency": useful / slots if slots else None,
        "refilled": sum(g.get("refilled", 0) for g in graphs),
        "codec_skipped": sum(g.get("codec_skipped", 0) for g in graphs),
        "decode_sec": sum(g.get("decode_sec", 0) for g in graphs),
        "full_sub_batches": sum(g.get("full_sub", False) for g in graphs),
        "prefix_share": sum(g.get("prefix_frames", 0) for g in graphs) / frames if frames else None,
        "effective_batch": useful / frames if frames else None,
        "stages": {k: v / total for k, v in stages.items()} if total else {},
        "duration_sort": flags["duration_sort"],
    }

"""Read the latest compatible offline batch benchmark. Never loads torch."""
import json
import math
import os
import time
from functools import lru_cache
from pathlib import Path

SIZES = (16, 24, 32, 40, 48)


def recommend(rows):
    eligible = [r for r in rows if r.get("ok") and r["headroom_mib"] >= 1024
                and math.isfinite(r["seconds"]) and r["seconds"] > 0]
    if not eligible:
        return None
    fastest = min(r["seconds"] for r in eligible)
    # 同一份书稿优先比较总耗时，防止把说话变慢、生成音频变长当作提速。
    return min(r["size"] for r in eligible if r["seconds"] <= fastest * 1.03)


def validate(report, gpu, total_mib):
    stamp = report["measured_at"]
    if not 0 <= time.time() - stamp <= 30 * 86400:
        return None
    rows = report["rows"]
    if not rows or len(rows) > len(SIZES):
        return None
    clean = []
    for row in rows:
        size = row["size"]
        if type(size) is not int or size not in SIZES or any(r["size"] == size for r in clean):
            return None
        if "gpu" not in row and row.get("ok") is False:
            clean.append(dict(size=size, ok=False))
            continue
        if (row["gpu"] != gpu or abs(row["total_mib"] - total_mib) > 256
                or row["clips"] != 192 or type(row["bad"]) is not int
                or not 0 <= row["bad"] <= 192 or len(row["rounds"]) != 2):
            return None
        efficiency = sum(r["efficiency"] for r in row["rounds"]) / 2
        if not (0 < efficiency <= 1 and 0 < row["seconds"] < 3600 and 0 < row["rtf"] < 100
                and 0 < row["peak_mib"] <= total_mib and 0 <= row["headroom_mib"] <= total_mib):
            return None
        clean.append(dict(size=size, ok=row.get("ok") is True and not row["bad"],
                          bad=row["bad"], efficiency=efficiency,
                          **{k: row[k] for k in ("seconds", "rtf", "peak_mib", "headroom_mib")}))
    return dict(measured_at=stamp, recommended=recommend(clean), rows=sorted(clean, key=lambda r: r["size"]))


@lru_cache(maxsize=2)
def latest(gpu, total_mib):
    root = os.getenv("NOVEL_TTS_TUNING_DIR")
    if not root or not gpu or not total_mib or os.getenv("NOVEL_TTS_GRAPH_MAX_FRAMES", "40000") != "40000":
        return None
    best = None
    try:
        for path in Path(root).glob("qwen-batch-*/report.json"):
            try:
                if path.stat().st_size > 65536 or path.resolve().parent.parent != Path(root).resolve():
                    continue
                report = validate(json.loads(path.read_text("utf8")), gpu, total_mib)
                if report and (not best or report["measured_at"] > best["measured_at"]):
                    best = report
            except (OSError, KeyError, TypeError, ValueError, AttributeError, OverflowError, RecursionError):
                continue
    except OSError:
        return None
    return best

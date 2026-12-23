"""Offline Qwen3-TTS batch sweep. One CUDA process per size, no live service changes."""
import argparse
import json
import math
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "synthesis/src"))
from novel_tts.batch_tuning import SIZES, recommend
HEADS = ("清晨，", "夜色渐深，", "天色渐渐暗了下来，", "雨停了。", "他转过身，",
         "“等等！”", "天亮时分，", "小船靠岸后，", "她站在院子里，", "过了一会儿，",
         "远处的路灯一盏接一盏地亮起来。", "雾散了，")
TAILS = ("有人来了。", "她走进院子。", "他站在门外，久久没有说话。", "林间传来一阵清脆的鸟鸣。",
         "风吹过树梢。", "远处传来了钟声。", "街上渐渐热闹起来。", "灯火映在水面上。")


def measure(size):
    import torch
    from novel_tts.config import settings
    from novel_tts.engines import performance
    from novel_tts.engines.qwen3tts import Qwen3TTSEngine
    from novel_tts.services.synth import _batch_order
    from novel_tts.services.quality import check_audio

    if settings.batch_size != size or not torch.cuda.is_available():
        raise RuntimeError("batch mismatch or CUDA unavailable")
    free, total = torch.cuda.mem_get_info()
    engine = Qwen3TTSEngine()
    voice = SimpleNamespace(design={"speaker": "Vivian"})
    texts = [a + b for a in HEADS for b in TAILS]
    jobs = [(texts[i], voice) for i in _batch_order(texts)]
    engine.synthesize_batch(jobs[:size], sampling={"seed": 42})
    torch.cuda.synchronize()
    rounds = []
    bad = 0
    seconds = audio = 0.
    for seed in (42, 43):
        performance._rows.clear()
        started = time.perf_counter()
        for i in range(0, len(jobs), size):
            group = jobs[i:i + size]
            waves = engine.synthesize_batch(group, sampling={"seed": seed})
            if len(waves) != len(group):
                raise RuntimeError("incomplete audio batch")
            for w, (text, _) in zip(waves, group):
                audio += len(w) / 24000
                bad += int(not check_audio(w, 24000, text).ok)
        torch.cuda.synchronize()
        duration = time.perf_counter() - started
        seconds += duration
        stats = performance.snapshot()
        expected = math.ceil(len(jobs) / size)
        if (stats["batches"] != expected or stats["graph_hits"] != expected
                or stats["batch"] != size or stats["counts"]["downgrades"]):
            raise RuntimeError("unexpected batch size, graph fallback or VRAM downgrade")
        rounds.append(dict(seed=seed, seconds=duration, efficiency=stats["efficiency"]))
    peak = torch.cuda.max_memory_reserved()
    return dict(size=size, gpu=torch.cuda.get_device_name(), ok=not bad, bad=bad,
                clips=len(jobs)*len(rounds), seconds=seconds, audio=audio, rtf=seconds/audio,
                peak_mib=peak//2**20, headroom_mib=(free-peak)//2**20, total_mib=total//2**20,
                rounds=rounds)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--sizes", type=int, nargs="+", choices=SIZES, default=SIZES)
    parser.add_argument("--worker", type=int, choices=SIZES, help=argparse.SUPPRESS)
    args = parser.parse_args()
    if (ROOT / "run/server.json").exists():
        raise SystemExit("Service state present. Run offline without the 8111 instance.")
    if args.worker:
        data = Path(tempfile.mkdtemp(prefix="qwen-worker-")).resolve()
        os.environ.update(EBOOK_DATA_DIR=str(data), EBOOK_TTS_DATA_DIR=str(data),
                          NOVEL_TTS_DATA_DIR=str(data), NOVEL_TTS_CACHE_DIR=str(data),
                          HF_HOME=str(data), HF_HUB_OFFLINE="1", TORCHINDUCTOR_CACHE_DIR=str(data),
                          NOVEL_TTS_QWEN_CUSTOM_MODEL=str(ROOT / "data/synthesis/models/qwen3tts-0.6b-custom"),
                          NOVEL_TTS_BATCH_SIZE=str(args.worker), NOVEL_TTS_GRAPH_METRICS="1",
                          NOVEL_TTS_GRAPH_MAX_FRAMES="40000", NOVEL_TTS_GPU_GRAPH="1",
                          NOVEL_TTS_NO_GC="1")
        print("RESULT " + json.dumps(measure(args.worker)), flush=True)
        return
    folder = Path(tempfile.mkdtemp(prefix="qwen-batch-")).resolve()
    print(folder, flush=True)
    rows = []
    for size in dict.fromkeys(args.sizes):
        print(f"Testing {size}", flush=True)
        log = folder / f"{size}.log"
        try:
            with log.open("x", encoding="utf8") as out:
                subprocess.run([sys.executable, "-B", str(Path(__file__).resolve()), "--worker", str(size)],
                               cwd=folder, stdout=out, stderr=subprocess.STDOUT, check=True,
                               env=dict(os.environ, PYTHONUTF8="1"), timeout=600)
            result = next(line for line in log.read_text("utf8").splitlines() if line.startswith("RESULT "))
            row = json.loads(result[7:])
        except (subprocess.SubprocessError, StopIteration, ValueError) as exc:
            row = dict(size=size, ok=False, error=type(exc).__name__)
        rows.append(row)
        print(json.dumps(row), flush=True)
    best = recommend(rows)
    report = dict(rows=rows, recommended=best, measured_at=time.time())
    (folder / "report.json").write_text(json.dumps(report, indent=2), encoding="utf8")
    if best is None:
        raise SystemExit("No safe result")
    print(f"Recommended: start.bat --batch-size {best}")


if __name__ == "__main__":
    main()

"""Non-destructive reference auditions. Never infer echo from room silence."""
import numpy as np

from ..studio.validate import MIN_DURATION, MAX_DURATION, recommend_pcm_windows


def bounds(rate, samples, params):
    start = round(rate * params["start"])
    end = round(rate * params["end"])
    if not (0 <= start < end <= samples):
        raise ValueError("切点超出录音范围")
    if not MIN_DURATION * rate <= end - start <= MAX_DURATION * rate:
        raise ValueError("参考片段需为 2.5–15 秒")
    return start, end


def suggest(x, rate):
    duration = len(x) / rate
    n = rate // 50
    energy = np.sqrt(np.mean(x[:len(x)//n*n].reshape(-1, n)**2, axis=1))
    peaks = [float(np.max(abs(p))) for p in np.array_split(x, min(320, len(x)))]
    windows = []
    if duration >= MIN_DURATION and np.max(energy) > .005:
        # Snap each edge to the middle of a nearby quiet interval >= 120 ms.
        quiet = energy < min(.01, np.percentile(energy, 90)*.1)
        cuts = np.flatnonzero(np.diff(np.r_[False, quiet, False])).reshape(-1, 2)
        points = [0., int(duration*100)/100]
        points += [(a+b)/100 for a, b in cuts if b-a >= 6]
        for w in recommend_pcm_windows(x, rate):
            a = min(points, key=lambda t: abs(t-w["start"]))
            b = min(points, key=lambda t: abs(t-w["end"]))
            if (abs(a-w["start"]) > 1.5 or abs(b-w["end"]) > 1.5
                    or not MIN_DURATION <= b-a <= MAX_DURATION):
                continue
            if not np.any(energy[round(a*50):round(b*50)] >= .005):
                continue
            windows.append(dict(start=float(a),end=float(b)))
        if not windows:
            # Prefer a complete phrase even when the loudest window straddles words.
            points = sorted(set(points))
            spans = [(abs(b-a-8), a, b) for i,a in enumerate(points) for b in points[i+1:]
                     if MIN_DURATION <= b-a <= MAX_DURATION
                     and np.count_nonzero(energy[round(a*50):round(b*50)] >= .005) >= 60]
            windows = [dict(start=float(a),end=float(b)) for _,a,b in sorted(spans)[:3]]
    return dict(windows=windows, duration=duration, peaks=peaks)


def clip(x, rate, params):
    from .evaluate import transcribe
    from .workflow import encode
    start, end = bounds(rate, len(x), params)
    selection = x[start:end]
    m = transcribe(selection, rate, "")
    m.update(start_sample=start, end_sample=end, samples=len(selection), rate=rate,
             peak_dbfs=round(float(20*np.log10(max(abs(selection).max(), 1e-6))), 2),
             echo="未检查", purpose="参考试听")
    if abs(selection).max() >= .999:
        m["verdict"] = "可能削波，请换片段"
    return encode(rate, selection), m

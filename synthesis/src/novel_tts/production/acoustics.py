"""Short mono trial recordings. Tail estimates are prompts for listening, not RT60."""
import numpy as np


def tail(x, rate):
    hop = rate // 50
    n = len(x)//hop
    if n < 100:
        return dict(valid=False, verdict="请试读一句，突然收声后再留一秒")
    power = np.mean(x[:n*hop].reshape(n, hop)**2, axis=1)
    db = 10*np.log10(np.maximum(power, 1e-12))
    speech = float(np.percentile(db, 95))
    floor = float(np.median(db[-8:]))
    end = int(np.flatnonzero(db >= speech-16)[-1])+1
    issues = {}
    if speech < -50:
        issues["volume"] = "录音过轻，请靠近麦克风"
    if np.max(abs(x)) >= .999:
        issues["clipping"] = "可能削波，请降低录音增益"
    if n-end < 40:
        issues["ending"] = f"停声后仅留了 {(n-end)*20} 毫秒，需至少 800 毫秒"
    elif speech-floor < 18:
        issues["noise"] = "人声与末尾底噪相差不足 18 dB"
    if issues:
        return dict(valid=False, issues=issues, verdict="。".join(issues.values()))
    # Ignore isolated clicks. The last pair of active frames bounds the audible tail.
    active = db[end:end+40] > max(floor+8, speech-38)
    pairs = np.flatnonzero(active[:-1] & active[1:])
    decay = int(pairs[-1]+2)*20 if pairs.size else 0
    return dict(valid=True, tail_ms=decay, end_ms=end*20, floor_db=round(floor, 1),
                speech_db=round(speech, 1), tail_db=round(float(10*np.log10(
                    max(power[end+5:end+30].mean(), 1e-12))), 1),
                verdict="疑似长尾，请回听并去混响" if decay >= 260 else "请回听确认是否有回声")


def wpe(x, rate, strength, iterations):
    """Iterative delayed linear prediction in STFT bins. Return a same-length copy."""
    from scipy import signal
    if len(x) < 2*rate or np.max(np.abs(x)) < .001:
        raise ValueError("去混响至少需要两秒有效录音")
    hop = round(rate*.016)
    width = 4*hop
    _, _, spectrum = signal.stft(x, fs=rate, nperseg=width, noverlap=width-hop)
    clean = spectrum.copy()
    taps, delay = 16, 3
    offset = taps+delay-1
    for start in range(0, len(spectrum), 24):
        z = spectrum[start:start+24]
        history = np.lib.stride_tricks.sliding_window_view(z[:, :-delay], taps, axis=1)
        target = z[:, offset:]
        residual = target
        for _ in range(int(iterations)):
            power = abs(residual)**2
            weights = 1 / np.maximum(power, power.max(axis=1, keepdims=True)*.001 + 1e-14)
            adjoint = history.conj().transpose(0, 2, 1)*weights[:, None, :]
            gram = adjoint @ history
            ridge = gram.trace(axis1=1, axis2=2).real * (.001/taps) + 1e-8
            gram += ridge[:, None, None]*np.eye(taps)
            coeff = np.linalg.solve(gram, adjoint @ target[..., None])
            residual = target - (history @ coeff)[..., 0]
        # A predictor can inject late energy into bins that have already gone quiet.
        clean[start:start+24, offset:] = residual * np.minimum(1, abs(target)/(abs(residual)+1e-14))
    _, out = signal.istft(clean, fs=rate, nperseg=width, noverlap=width-hop)
    mixed = (1-strength)*x + strength*out[:len(x)]
    if not np.isfinite(mixed).all():
        raise ValueError("去混响结果无效")
    return mixed / max(1., float(np.max(abs(mixed)))/.999)


def process(x, rate, config):
    from .evaluate import transcribe
    from .workflow import encode
    y = wpe(x, rate, config["strength"], config["iterations"])
    before = transcribe(x, rate, "")
    after = transcribe(y, rate, "")
    from ..services.sense_check import matches
    same = bool(before.get("heard") and after.get("heard") and matches(before["heard"], after["heard"]))
    original = tail(x, rate)
    change = None
    if original["valid"]:
        # Use the same sample interval even when the estimated speech end shifts.
        start = round((original["end_ms"]+100)*rate/1000)
        region = slice(start, start+round(.4*rate))
        change = round(float(10*np.log10((np.mean(y[region]**2)+1e-12)/
                                         (np.mean(x[region]**2)+1e-12))), 2)
    return encode(rate, y), dict(before=original, after=tail(y, rate), tail_change_db=change,
                                 original_text=before.get("heard"), processed_text=after.get("heard"),
                                 consistent=same, samples=len(y))

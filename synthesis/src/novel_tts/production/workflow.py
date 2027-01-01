"""CPU-only processors for short mono PCM experiments."""
import io
import struct
import wave

import numpy as np

VERSION = 1
LIMIT = 9_000_000
REPORTS = {"environment", "transcribe", "speaker", "echo"}
STANDALONE = REPORTS | {"reference", "dereverb", "clone"}
# label, default, minimum, maximum, step
NODES = {
    "environment": ("五秒底噪", {
        "quiet": ("安静上限 dBFS", -50, -80, -30, 1),
        "noisy": ("可用上限 dBFS", -40, -70, -20, 1),
    }),
    "echo": ("回声试读", {}),
    "dereverb": ("WPE 去混响", {
        "strength": ("处理比例", .8, .1, 1, .05),
        "iterations": ("迭代次数", 3, 1, 5, 1),
    }),
    "transcribe": ("SenseVoice 转写与核对", {"expected": ("目标稿（留空只转写）", "", "text")}),
    "reference": ("截取参考片段", {
        "start": ("起点 秒", 0, 0, 45, .01),
        "end": ("终点 秒", 8, 0, 45, .01),
    }),
    "speaker": ("ERes2NetV2 声纹对比", {}),
    "clone": ("Qwen3-TTS Base 克隆", {
        "text": ("输入未录过的短稿，最多 120 字", "", "text"),
        "temperature": ("温度", .9, .1, 1.5, .05),
        "top_k": ("Top K", 50, 1, 100, 1),
        "top_p": ("Top P", 1, .1, 1, .05),
        "repetition_penalty": ("重复惩罚", 1.05, 1, 1.5, .01),
        "seed": ("种子", 42, 0, 2147483647, 1),
    }),
    "warmth": ("低频暖声", {"gain": ("150 Hz 增益 dB", 1, 0, 4, .1)}),
    "effects": ("音效设计", {
        "preset": ("效果", "空谷回响", ["空谷回响", "老式录音机", "水下说话"]),
        "wet": ("湿声比例", .92, 0, 1, .01),
        "seed": ("随机种子", 42, 0, 999999, 1),
        "tail": ("空谷尾长 秒", 2.8, .5, 5, .1),
        "hiss": ("录音机底噪", .003, 0, .03, .001),
        "flutter": ("录音机抖动 ms", .8, 0, 2, .1),
        "cutoff": ("水下低通 Hz（0 关闭）", 700, 0, 4000, 100),
        "bubbles": ("每秒气泡", 3, 0, 12, 1),
        "level": ("气泡音量", .04, 0, .2, .01),
    }),
}


def validate(config):
    if not isinstance(config, dict) or config.keys() - NODES.keys():
        raise ValueError("未知节点")
    result = {}
    for key, (_, specs) in NODES.items():
        item = config.get(key, {})
        if not isinstance(item, dict) or item.keys() - specs.keys() - {"enabled"}:
            raise ValueError("未知参数")
        enabled = item.get("enabled", False)
        if type(enabled) is not bool:
            raise ValueError("开关格式错误")
        result[key] = {"enabled": enabled}
        for name, (_, default, *bounds) in specs.items():
            v = item.get(name, default)
            if bounds == ["text"]:
                ok = isinstance(v, str) and len(v) <= 500
            elif len(bounds) == 1:
                ok = v in bounds[0]
            else:
                lo, hi, step = bounds
                ok = type(v) in (int, float) and lo <= v <= hi and (step != 1 or int(v) == v)
            if not ok:
                raise ValueError(f"{name} 超出范围")
            result[key][name] = v
    if result["environment"]["quiet"] >= result["environment"]["noisy"]:
        raise ValueError("安静上限应低于可用上限")
    return result


def decode(data):
    try:
        with wave.open(io.BytesIO(data)) as w:
            rate, n = w.getframerate(), w.getnframes()
            if (w.getnchannels(), w.getsampwidth()) != (1, 2) or rate not in (
                    16000, 22050, 24000, 32000, 44100, 48000, 96000) or not 0 < n <= 45 * rate:
                raise ValueError
            pcm = w.readframes(n)
            if len(pcm) != n * 2:
                raise ValueError
            return rate, np.frombuffer(pcm, '<i2') / 32768.
    except (wave.Error, EOFError, ValueError, OSError, RuntimeError, OverflowError, struct.error):
        raise ValueError("请上传完整单声道 PCM16 WAV，16–96 kHz 常用采样率，最长 45 秒") from None


def encode(rate, x):
    out = io.BytesIO()
    with wave.open(out, 'wb') as w:
        w.setparams((1, 2, rate, 0, 'NONE', ''))
        w.writeframes(np.rint(x * 32768).clip(-32768, 32767).astype('<i2').tobytes())
    return out.getvalue()


def environment(x, rate, p):
    if len(x) != 5 * rate:
        raise ValueError("房间声必须恰好 5 秒")
    power = (x.reshape(250, -1)**2).mean(axis=1)
    db = 10 * np.log10(np.maximum(power, 1e-12))
    median, high = np.percentile(db, [50, 90])
    peak = 20 * np.log10(max(abs(x).max(), 1e-6))
    if power.min() == 0 or db.max() - median > 20 or peak >= -1:
        verdict = "疑似断流、碰麦或说话，请重测"
    elif high <= p["quiet"]:
        verdict = "安静，可以开始录制"
    elif high <= p["noisy"]:
        verdict = "有点吵，建议重测"
    else:
        verdict = "太吵了，请换环境后重测"
    return dict(verdict=verdict, median=round(float(median), 2), p90=round(float(high), 2),
                peak=round(float(peak), 2), frames=db.round(1).tolist())


def effects(x, rate, p):
    from scipy import signal
    if not p["wet"]:
        return x
    rng = np.random.default_rng(int(p["seed"]))
    t = np.arange(len(x)) / rate

    def filtered(y, freq, kind):
        return signal.sosfilt(signal.butter(3, freq, kind, fs=rate, output='sos'), y)

    if p["preset"] == "空谷回响":
        n = round(rate * p["tail"])
        # Keep the direct voice in the wet path. Distant walls return
        # progressively darker reflections over a diffuse, decaying tail.
        u = np.arange(n) / rate
        diffuse = filtered(rng.normal(size=n), 2600, 'lowpass')
        diffuse *= np.clip((u-.09)/.12, 0, 1) * np.exp(-6*u/p["tail"])
        scale = min(1, p["tail"]/1.85)
        ir = .18 * scale * diffuse / max(np.linalg.norm(diffuse), 1e-12)
        ir[0] = 1
        for delay, gain, cutoff in ((.235,.51,4200), (.421,.34,3100),
                                    (.692,.21,2300), (1.025,.12,1750),
                                    (1.397,.065,1350), (1.76,.032,1000)):
            start = round(rate * delay * scale)
            pulse = np.zeros(round(.012*rate))
            pulse[0] = gain * scale
            ir[start:start+len(pulse)] += filtered(pulse, cutoff, 'lowpass')
        y = signal.fftconvolve(x, ir)
        x = np.pad(x, (0, len(y)-len(x)))
    elif p["preset"] == "老式录音机":
        # Small mono tape recorder: limited bandwidth, soft saturation,
        # slow transport drift and faster flutter across the full signal.
        y = filtered(x, [290, 3350], 'bandpass')
        drive = np.clip(.65 / max(np.sqrt(np.mean(y*y)), 1e-6), 2, 18)
        y = filtered(1.55*np.tanh(drive*y)/drive, 3300, 'lowpass')
        if p["flutter"]:
            drift = np.sin(2*np.pi*.83*t) + .31*np.sin(2*np.pi*5.7*t) + .07*np.sin(2*np.pi*12.3*t)
            y = np.interp(t - .001*p["flutter"]*(1.4+drift), t, y, left=0)
        y += filtered(rng.normal(size=len(t)), [1400, 6000], 'bandpass') * p["hiss"]
    else:
        y = filtered(x, p["cutoff"], 'lowpass') if p["cutoff"] else x
        # Submerged voice with a moving short reflection.
        swell = np.sin(2*np.pi*.72*t) + .32*np.sin(2*np.pi*1.63*t)
        direct = np.interp(t-.003*(1.4+swell), t, y, left=0)
        reflection = np.interp(t-.034+.005*swell, t, y, left=0)
        y = (direct + .32*reflection) * (1.08 + .13*swell)
        for start in rng.integers(len(t), size=round(t.size/rate*p["bubbles"])):
            u = t[:min(len(t)-start, rate//6)]
            envelope = (1-np.exp(-400*u))*np.exp(-31*u)
            y[start:start+len(u)] += (p["level"] * envelope *
                                      np.sin(2*np.pi*u*(rng.uniform(260, 870)+950*u)))
    return x*(1-p["wet"]) + y*p["wet"]


def process(data, steps, config):
    # Match the persisted PCM16 boundary of running each processor separately.
    if len(steps) > 1:
        total = dict(tail_samples=0, attenuation_db=0.)
        for step in steps:
            data, metrics = process(data, [step], config)
            for key in total:
                total[key] += metrics[key]
        return data, total
    rate, x = decode(data)
    if steps == ["environment"]:
        return data, environment(x, rate, config["environment"])
    if steps == ["echo"]:
        from .acoustics import tail
        return data, tail(x, rate)
    if steps == ["dereverb"]:
        from .acoustics import process as dereverb
        return dereverb(x, rate, config["dereverb"])
    if steps == ["transcribe"]:
        from .evaluate import transcribe
        return data, transcribe(x, rate, config["transcribe"]["expected"])
    if steps == ["reference"]:
        from .capture import clip
        return clip(x, rate, config["reference"])
    size = len(x)
    if "warmth" in steps:
        from scipy import signal
        pole = np.exp(-2*np.pi*150/rate)
        low = signal.lfilter([1-pole], [1, -pole], x)
        x += low * (10**(config["warmth"]["gain"]/20)-1)
    if "effects" in steps:
        x = effects(x, rate, config["effects"])
    scale = max(1., float(abs(x).max()) * 32768/32767)
    return encode(rate, x/scale), dict(tail_samples=len(x)-size, attenuation_db=round(20*np.log10(scale), 3))

"""One Qwen3-TTS attempt per selected reference, isolated from public voice caches."""
from contextlib import ExitStack, contextmanager
from functools import lru_cache
import hashlib
import json
import time

import numpy as np

from ..engines import lifecycle, qwen3tts as engine
from ..services.sampling import SamplingParams
from . import workflow

FILES = ("model.safetensors", "config.json", "speech_tokenizer/model.safetensors",
         "speech_tokenizer/config.json", "generation_config.json", "tokenizer_config.json",
         "preprocessor_config.json", "speech_tokenizer/preprocessor_config.json", "vocab.json", "merges.txt")


def identity(custom=False):
    label = "Qwen3-TTS CustomVoice" if custom else "Qwen3-TTS Base"
    root = engine.custom_model_dir() if custom else engine.base_model_dir()
    if not engine._package_ready():
        raise ValueError("缺少 qwen_tts")
    try:
        info = json.loads((root/"config.json").read_text("utf-8"))
        if info.get("tts_model_type") != ("custom_voice" if custom else "base") or not info.get("tts_model_size"):
            raise ValueError(label+" 类型不匹配")
        files = {}
        for name in FILES:
            st = (root/name).stat()
            files[name] = [st.st_size, st.st_mtime_ns]
    except (OSError, json.JSONDecodeError):
        raise ValueError(label+" 文件缺失或配置损坏") from None
    return dict(model=label, size=info["tts_model_size"], files=files)


@lru_cache(maxsize=2)
def digest(root, stamp):
    h = hashlib.sha256()
    for name in FILES:
        with (root/name).open("rb") as stream:
            h.update(name.encode())
            h.update(hashlib.file_digest(stream,"sha256").digest())
    return h.hexdigest()


def settings(config):
    params = {k:v for k,v in config.items() if k not in ("enabled","text")}
    return SamplingParams(**params).validate()


@contextmanager
def admission(cancelled):
    with ExitStack() as stack:
        while True:
            if cancelled():
                raise InterruptedError
            try:
                stack.enter_context(lifecycle.task(production=True))
                break
            except BlockingIOError:
                time.sleep(.25)
        yield


def synthesize(data, transcript, config, stamp, cancelled, voice=None, *, prompt_cache=None):
    custom = bool(voice)
    if identity(custom) != stamp:
        raise RuntimeError("model_changed")
    signature = digest(engine.custom_model_dir() if custom else engine.base_model_dir(),json.dumps(stamp,sort_keys=True))
    params = settings(config)
    text = config["text"].strip()
    with admission(cancelled):
        if identity(custom) != stamp:
            raise RuntimeError("model_changed")
        start = time.perf_counter()
        model = engine.Qwen3TTSEngine()._load("custom" if custom else "base")
        if model.model.tts_model_type != ("custom_voice" if custom else "base") or model.model.tts_model_size != stamp["size"]:
            raise RuntimeError("model_changed")
        if cancelled():
            raise InterruptedError
        with engine._LOCK, engine._no_gc():
            engine._ensure_vram_headroom(engine._env_int("NOVEL_TTS_VRAM_FLOOR_MB",512), context="工作室克隆")
            seeded = engine._apply_seed(params)
            kwargs = dict(text=text, language="Chinese", non_streaming_mode=True,
                          max_new_tokens=engine._max_new_tokens(text), **engine._generation_kwargs(params))
            if custom:
                waves, sr = model.generate_custom_voice(speaker=voice, **kwargs)
            else:
                def create():
                    rate, x = workflow.decode(data)
                    return model.create_voice_clone_prompt(ref_audio=(x.astype("float32"),rate),ref_text=transcript)
                prompt = prompt_cache.get(model,data,transcript,signature,create) if prompt_cache else create()
                waves, sr = model.generate_voice_clone(voice_clone_prompt=prompt, **kwargs)
        elapsed = round((time.perf_counter()-start)*1000)
    if len(waves)!=1 or sr not in (16000,22050,24000,32000,44100,48000,96000):
        raise ValueError("无效模型输出")
    raw = np.asarray(waves[0],dtype="<f4")
    if raw.ndim!=1 or not 0<len(raw)<=45*sr or not np.isfinite(raw).all() or abs(raw).max()<.001:
        raise ValueError("克隆音频长度或电平异常")
    scale = max(1.,float(abs(raw).max())/.999)
    metrics = dict(samples=len(raw), rate=int(sr), elapsed_ms=elapsed, model_sha256=signature,
                   seeded=seeded, sampling=params.as_dict(), device=str(model.device),
                   preview_divisor=scale, attempt=1)
    if not custom and prompt_cache:
        metrics["prompt"] = dict(key=prompt_cache.key, bytes=prompt_cache.size,
                                 reused=prompt_cache.pending is None)
    return workflow.encode(sr,raw/scale),metrics,raw.tobytes()

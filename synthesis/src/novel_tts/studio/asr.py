"""可选的 ASR（faster-whisper）。未安装时优雅降级。

注意：faster-whisper 1.2 + av 19 的 str 路径解码接口有兼容问题，
这里统一先解码为 16 kHz numpy，再传给模型，绕开 av。
"""

from __future__ import annotations

from functools import lru_cache
from pathlib import Path

import numpy as np

from ..platform import audio, paths


@lru_cache(maxsize=1)
def _model():
    try:
        from faster_whisper import WhisperModel  # noqa: PLC0415
    except Exception:
        return None
    try:
        return WhisperModel(
            "small",
            device="cpu",
            compute_type="int8",
            download_root=str(paths.cache_dir() / "hf" / "whisper"),
            local_files_only=True,
        )
    except Exception:
        return None


def available() -> bool:
    return _model() is not None


def _load_16k(path: Path) -> np.ndarray:
    data, sr = audio.load_wav(path)
    if sr == 16000 or data.size == 0:
        return data.astype(np.float32, copy=False)
    try:
        import librosa  # noqa: PLC0415

        return librosa.resample(y=data, orig_sr=sr, target_sr=16000).astype(np.float32)
    except Exception:
        return audio.resample_linear(data, sr, 16000)


def transcribe(path: Path) -> str | None:
    model = _model()
    if model is None:
        return None
    try:
        data = _load_16k(path)
        segments, _info = model.transcribe(data, language="zh", vad_filter=True, beam_size=5)
        return "".join(seg.text for seg in segments).strip()
    except Exception:
        return None

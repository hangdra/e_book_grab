"""Apple Silicon 原生引擎：mlx-audio 跑 Qwen3-TTS。

为什么单独做一层：PyTorch 的 MPS 后端仍是逐帧 Python 调度，M1 上 RTF 经常
3～8（合成比播放慢好几倍）。mlx-audio 把同一套 0.6B 权重转成 MLX/GPU 图，
支持 8bit/6bit/4bit 量化与 streaming，社区实测在 16 GB M1 上 1.7B-8bit 已能
RTF≈1.0；0.6B-8bit 通常还能再快 2～3 倍。

本模块只在 macOS + Apple Silicon + 已安装 `mlx-audio` 时启用，且整体懒加载：
Windows 上 import 本模块不会 import mlx。

用法：
    pip install -U mlx-audio
    NOVEL_TTS_ENGINE=mlx ./start.sh --tts
    # 8 GB M1 Air 请使用 4bit/6bit 量化模型；默认 8bit 建议 16 GB 及以上
    # 低内存未显式指定模型时默认选择 4bit；强制低内存尝试可设
    # NOVEL_TTS_MLX_ALLOW_LOW_MEMORY=1（不保证可用）
    NOVEL_TTS_MLX_CUSTOM_MODEL=mlx-community/Qwen3-TTS-12Hz-0.6B-CustomVoice-4bit
    NOVEL_TTS_MLX_BASE_MODEL=mlx-community/Qwen3-TTS-12Hz-0.6B-Base-4bit
"""

from __future__ import annotations

import gc
import importlib.util
import logging
import os
import platform
import re
import sys
import threading
from typing import Any

import numpy as np

from ..assets import store
from ..assets.model import VoiceAsset
from ..platform import audio
from .base import TTSEngine
from . import lifecycle

logger = logging.getLogger(__name__)

_LOCK = threading.Lock()
_MODELS: dict[str, Any] = {}
_ERROR: str | None = None
_MEMORY_TUNED = False

DEFAULT_CUSTOM = "mlx-community/Qwen3-TTS-12Hz-0.6B-CustomVoice-8bit"
DEFAULT_BASE = "mlx-community/Qwen3-TTS-12Hz-0.6B-Base-8bit"


def _env_int(name: str, default: int) -> int:
    try:
        return int(os.environ.get(name, default))
    except ValueError:
        return default


def _tune_memory(mx) -> None:
    """限制 MLX 的「空闲块缓存」，避免 8 GB 机器上内存只涨不还。

    MLX 默认会把用过的缓冲区留在 allocator cache 里复用；模型权重之外，
    解码激活和音频中间结果也会进这个池子。合成结束后上游会 clear_cache，
    这里再设一个上限，防止长时间运行时池子无界增长。可用
    NOVEL_TTS_MLX_CACHE_MB 调整（0 = 恢复 MLX 默认）。
    """
    global _MEMORY_TUNED
    if _MEMORY_TUNED:
        return
    _MEMORY_TUNED = True
    limit_mb = _env_int("NOVEL_TTS_MLX_CACHE_MB", 256)
    if limit_mb > 0:
        try:
            mx.set_cache_limit(limit_mb * 1024 * 1024)
        except Exception:
            pass


def _release_cache() -> None:
    """每次合成后把 MLX 的空闲缓冲还给系统。"""
    if (os.environ.get("NOVEL_TTS_MLX_CLEAR_CACHE", "1") or "1").strip().lower() in {"0", "false", "no", "off"}:
        return
    try:
        import mlx.core as mx  # noqa: PLC0415

        mx.clear_cache()
    except Exception:
        pass


def _is_apple_silicon() -> bool:
    return sys.platform == "darwin" and platform.machine().lower() in {"arm64", "aarch64"}


def _package_ready() -> bool:
    return importlib.util.find_spec("mlx_audio") is not None


_DEFAULT_MIN_MEMORY_GB = 12.0
_QUANTIZED_MIN_MEMORY_GB = 7.5


def _model_quant_bits(name: str) -> int | None:
    match = re.search(r"(\d+)\s*bit", str(name or ""), re.IGNORECASE)
    if match:
        try:
            return int(match.group(1))
        except ValueError:
            return None
    if re.search(r"(?:^|[^0-9])(?:bf16|fp16)(?:[^0-9]|$)", str(name or ""), re.IGNORECASE):
        return 16
    return None


def _physical_memory_gb() -> float:
    try:
        return os.sysconf("SC_PAGE_SIZE") * os.sysconf("SC_PHYS_PAGES") / (1024 ** 3)
    except (AttributeError, OSError, ValueError):
        pass
    try:
        import subprocess  # noqa: PLC0415

        out = subprocess.check_output(["sysctl", "-n", "hw.memsize"], text=True, timeout=2)
        return int(out.strip()) / (1024 ** 3)
    except Exception:  # noqa: BLE001
        return 0.0


def _minimum_memory_gb() -> float:
    raw = os.environ.get("NOVEL_TTS_MLX_MIN_MEMORY_GB")
    if raw:
        try:
            value = float(raw)
            if value > 0:
                return value
        except ValueError:
            pass
    bits = [_model_quant_bits(model_id("custom")), _model_quant_bits(model_id("base"))]
    if bits and all(bit is not None and bit <= 6 for bit in bits):
        return _QUANTIZED_MIN_MEMORY_GB
    return _DEFAULT_MIN_MEMORY_GB


def _low_memory() -> bool:
    if (os.environ.get("NOVEL_TTS_MLX_ALLOW_LOW_MEMORY") or "").strip().lower() in {"1", "true", "yes", "on"}:
        return False
    total = _physical_memory_gb()
    return total > 0 and total < _minimum_memory_gb()


def model_id(kind: str) -> str:
    env = "NOVEL_TTS_MLX_CUSTOM_MODEL" if kind == "custom" else "NOVEL_TTS_MLX_BASE_MODEL"
    default = DEFAULT_CUSTOM if kind == "custom" else DEFAULT_BASE
    configured = (os.environ.get(env) or "").strip()
    if configured:
        return configured
    total = _physical_memory_gb()
    if total > 0 and total < _DEFAULT_MIN_MEMORY_GB:
        # 8GB 等低内存 Apple Silicon 默认使用量化模型；显式模型变量优先。
        return default.replace("-8bit", "-4bit")
    return default


def _max_new_tokens(text: str) -> int:
    """给自回归生成一个上限，防止偶发的“停不下来”（曾实测生成出 112 s）。"""
    cap = _env_int("NOVEL_TTS_MLX_MAX_NEW_TOKENS", 1024)
    per_char = _env_int("NOVEL_TTS_MLX_TOKENS_PER_CHAR", 12)
    return max(64, min(cap, max(1, len(text)) * max(1, per_char)))


def _batch_audio_ok(text: str, data: np.ndarray, sample_rate: int) -> bool:
    """批生成结果的粗筛：时长远超文本、或响帧里谐波性大面积崩掉就判坏。

    mlx-audio 的 continuous batching 偶尔会产出噪声/重复（同一句单独跑则正常，
    见 .tmp/debug_* 的复现）。这里只做保守判断，命中时上层会改用单句路径重跑，
    避免把明显坏掉的音频写进缓存。判不准时宁可通过。
    """
    if data.size == 0:
        return False
    duration = len(data) / float(sample_rate)
    if duration > max(2.0, len(text) * 0.45) + 3.0:
        return False
    if duration < max(0.25, len(text) * 0.03):
        return False

    x = np.asarray(data, dtype=np.float32)
    if x.ndim > 1:
        x = x.mean(axis=-1)
    peak = float(np.max(np.abs(x))) if x.size else 0.0
    if peak <= 1e-9:
        return False
    x = x / peak
    frame = max(1, int(sample_rate * 0.04))
    hop = max(1, int(sample_rate * 0.01))
    if x.size < frame * 10:
        return True
    nfft = 1 << (2 * frame - 1).bit_length()
    lo = max(1, int(sample_rate / 400))
    hi = min(int(sample_rate / 70), frame - 1)
    if hi <= lo:
        return True
    window = np.hanning(frame).astype(np.float32)
    energies: list[float] = []
    harms: list[float] = []
    for start in range(0, len(x) - frame, hop):
        fr = x[start : start + frame]
        energy = float(np.sqrt(np.mean(fr * fr)))
        if energy < 0.01:
            continue
        spectrum = np.fft.rfft(fr * window, nfft)
        ac = np.fft.irfft(spectrum * np.conj(spectrum), nfft)[:frame]
        ac = ac / (ac[0] + 1e-9)
        energies.append(energy)
        harms.append(float(np.max(ac[lo:hi])))
    if len(harms) < 20:
        return True
    e = np.asarray(energies)
    h = np.asarray(harms)
    loud = h[e >= np.percentile(e, 70)]
    return not (float(np.mean(h)) < 0.45 and float(np.mean(loud < 0.3)) > 0.2)


def available() -> bool:
    return _is_apple_silicon() and _package_ready() and not _low_memory()


def describe() -> dict[str, Any]:
    memory: dict[str, Any] = {}
    total_memory = _physical_memory_gb() if _is_apple_silicon() else 0.0
    try:
        import mlx.core as mx  # noqa: PLC0415

        memory = {
            "active_mb": round(mx.get_active_memory() / 1024 / 1024, 1),
            "peak_mb": round(mx.get_peak_memory() / 1024 / 1024, 1),
            "cache_mb": round(mx.get_cache_memory() / 1024 / 1024, 1),
        }
    except Exception:
        pass
    return {
        "name": "mlx",
        "version": "0.6b",
        "available": available(),
        "backend": "mlx-audio",
        "custom_model": model_id("custom"),
        "base_model": model_id("base"),
        "total_memory_gb": round(total_memory, 1),
        "min_memory_gb": _minimum_memory_gb(),
        "low_memory": bool(_is_apple_silicon() and _low_memory()),
        "error": _ERROR,
        "memory": memory,
    }


class MLXEngine(TTSEngine):
    name = "mlx"

    @property
    def version(self) -> str:
        """缓存键用：换模型精度或修过合成管线后，旧缓存不能继续命中。"""
        return f"0.6b:g2:{model_id('custom')}:{model_id('base')}"

    def available(self) -> bool:
        return available()

    @lifecycle.inspect
    def describe(self) -> dict[str, Any]:
        return describe()

    # ---------------------------------------------------------------- 加载
    def _load(self, kind: str):
        global _ERROR
        with _LOCK:
            if kind in _MODELS:
                return _MODELS[kind]
            lifecycle.resident("mlx", _unload_models)
            # 8 GB Air 同时放两套权重会触发 swap；切音色时主动卸掉另一套。
            for other in list(_MODELS):
                if other != kind:
                    _MODELS.pop(other, None)
                    gc.collect()
                    try:
                        import mlx.core as mx  # noqa: PLC0415

                        mx.clear_cache()
                    except Exception:
                        pass
            try:
                from mlx_audio.tts.utils import load_model  # noqa: PLC0415
            except Exception as exc:  # pragma: no cover
                _ERROR = f"mlx-audio 未安装或导入失败: {exc}"
                raise RuntimeError(_ERROR) from exc
            mid = model_id(kind)
            try:
                model = load_model(mid)
            except Exception as exc:  # pragma: no cover
                _ERROR = f"MLX 模型加载失败({mid}): {exc}"
                raise RuntimeError(_ERROR) from exc
            try:
                import mlx.core as mx  # noqa: PLC0415

                _tune_memory(mx)
            except Exception:
                pass
            _MODELS[kind] = model
            _ERROR = None
            return model

    # ---------------------------------------------------------------- 合成
    def _to_numpy(self, result) -> tuple[np.ndarray, int]:
        arr = getattr(result, "audio", None)
        if arr is None:
            raise RuntimeError("mlx-audio 返回空音频")
        try:
            data = np.asarray(arr, dtype=np.float32)
        except Exception:
            data = np.array(arr, dtype=np.float32)
        if data.ndim > 1:
            data = data.mean(axis=-1)
        sr = int(getattr(result, "sample_rate", 24000) or 24000)
        return np.ascontiguousarray(data, dtype=np.float32), sr

    def _post(self, data: np.ndarray, sr: int, sample_rate: int, speed: float) -> np.ndarray:
        if int(sr) != int(sample_rate):
            data = audio.resample_linear(data, int(sr), int(sample_rate))
        data = audio.normalize_peak(data, target_dbfs=-3.0)
        if abs(speed - 1.0) > 0.02:
            data = audio.time_stretch(data, sample_rate, speed)
        return data

    def _synth_custom(self, text: str, voice: VoiceAsset, speed: float, sample_rate: int) -> np.ndarray:
        model = self._load("custom")
        design = voice.design or {}
        speaker = design.get("speaker") or "Serena"
        instruct = (design.get("instruct") or "").strip() or None
        with _LOCK:
            kwargs: dict[str, Any] = {
                "text": text,
                "speaker": speaker,
                "language": "chinese",
                "max_tokens": _max_new_tokens(text),
            }
            if instruct:
                kwargs["instruct"] = instruct
            try:
                results = list(model.generate_custom_voice(**kwargs))
            except (TypeError, ValueError):
                # 0.6B CustomVoice 不认 instruct / 语言码的版本：逐项降级重试
                kwargs.pop("instruct", None)
                try:
                    results = list(model.generate_custom_voice(**kwargs))
                except (TypeError, ValueError):
                    kwargs["language"] = "auto"
                    results = list(model.generate_custom_voice(**kwargs))
        if not results:
            raise RuntimeError("mlx-audio 返回空音频")
        data, sr = self._to_numpy(results[-1])
        del results
        _release_cache()
        return self._post(data, sr, sample_rate, speed)

    def _synth_clone(self, text: str, voice: VoiceAsset, speed: float, sample_rate: int) -> np.ndarray:
        model = self._load("base")
        ref = store.ref_wav_path(voice)
        if not ref.exists():
            raise FileNotFoundError(f"参考音频缺失: {ref}")
        ref_text = (voice.ref_text or "").strip() or None
        with _LOCK:
            try:
                results = list(
                    model.generate(
                        text=text,
                        ref_audio=str(ref),
                        ref_text=ref_text,
                        lang_code="chinese",
                        speed=speed,
                        max_tokens=_max_new_tokens(text),
                    )
                )
            except (TypeError, ValueError):
                # 不同 mlx-audio 版本对“无参考文本 / 语言码”的接受度不同：
                # 退回 auto + 空参考文本再试一次，仍失败就抛给上层。
                results = list(
                    model.generate(
                        text=text,
                        ref_audio=str(ref),
                        ref_text=ref_text or "",
                        lang_code="auto",
                        speed=speed,
                        max_tokens=_max_new_tokens(text),
                    )
                )
        if not results:
            raise RuntimeError("mlx-audio 返回空音频")
        data, sr = self._to_numpy(results[-1])
        del results
        _release_cache()
        return self._post(data, sr, sample_rate, speed)

    @lifecycle.scoped
    def synthesize(
        self,
        text: str,
        voice: VoiceAsset,
        speed: float = 1.0,
        sample_rate: int = 24000,
        sampling: object = None,
    ) -> np.ndarray:
        # mlx-audio 的采样参数入口与 qwen_tts 不同，当前保持默认；参数快照仍会
        # 写进缓存键与日志，方便识别“同一请求在不同引擎上不可复现”。
        design = voice.design or {}
        if design.get("speaker"):
            return self._synth_custom(text, voice, speed, sample_rate)
        return self._synth_clone(text, voice, speed, sample_rate)

    @lifecycle.scoped
    def synthesize_batch(
        self,
        jobs: list[tuple[str, VoiceAsset]],
        speed: float = 1.0,
        sample_rate: int = 24000,
        sampling: object = None,
    ) -> list[np.ndarray]:
        """一批一次前向。mlx-audio 的 batch_generate 在 M 系上近似线性扩展。

        失败（版本 API 变化 / 显存不够）就逐条回退，不让整条服务挂掉。
        """
        if not jobs:
            return []
        if len(jobs) == 1:
            text, voice = jobs[0]
            return [self.synthesize(text, voice, speed=speed, sample_rate=sample_rate, sampling=sampling)]

        first = jobs[0][1]
        same_voice = all(v.voice_id == first.voice_id for _, v in jobs)
        out: list[np.ndarray] | None = None
        retry: list[int] = []
        if same_voice:
            try:
                design = first.design or {}
                model = self._load("custom" if design.get("speaker") else "base")
                texts = [t for t, _ in jobs]
                batch_max_tokens = max(_max_new_tokens(t) for t in texts)
                with _LOCK:
                    if design.get("speaker"):
                        raw = list(
                            model.batch_generate(
                                texts=texts,
                                voices=[design.get("speaker") or "Serena"] * len(texts),
                                lang_code="chinese",
                                stream=False,
                                max_tokens=batch_max_tokens,
                            )
                        )
                    else:
                        ref = store.ref_wav_path(first)
                        raw = list(
                            model.batch_generate(
                                texts=texts,
                                ref_audio=str(ref),
                                ref_text=(first.ref_text or "").strip() or None,
                                lang_code="chinese",
                                stream=False,
                                max_tokens=batch_max_tokens,
                            )
                        )
                by_idx: dict[int, Any] = {}
                for item in raw:
                    if getattr(item, "is_streaming_chunk", False) and not getattr(item, "is_final_chunk", False):
                        continue
                    by_idx[int(getattr(item, "sequence_idx", 0))] = item
                if len(by_idx) == len(jobs):
                    out = []
                    for i in range(len(jobs)):
                        data, sr = self._to_numpy(by_idx[i])
                        piece = self._post(data, sr, sample_rate, speed)
                        out.append(piece)
                        if not _batch_audio_ok(jobs[i][0], piece, sample_rate):
                            retry.append(i)
                    del raw, by_idx
                    _release_cache()
            except Exception:
                out = None
                retry = []
        if out is not None:
            for i in retry:
                text, voice = jobs[i]
                logger.warning("MLX 批生成结果异常，改用单句重跑: %r", text[:32])
                out[i] = self.synthesize(text, voice, speed=speed, sample_rate=sample_rate, sampling=sampling)
            return out
        return [
            self.synthesize(text, voice, speed=speed, sample_rate=sample_rate, sampling=sampling)
            for text, voice in jobs
        ]

    @lifecycle.scoped
    def warmup(self) -> dict[str, bool]:
        result: dict[str, bool] = {}
        try:
            # 只预热实际会用的那套：8 GB Air 上两套都加载会 swap。
            any_custom = any(
                (v.design or {}).get("speaker") for v in _preset_voices()
            )
            kind = "custom" if any_custom else "base"
            model = self._load(kind)
            result[kind] = True
            try:
                if kind == "custom":
                    list(
                        model.generate_custom_voice(
                            text="你好。",
                            speaker="Serena",
                            language="chinese",
                            max_tokens=64,
                        )
                    )
                else:
                    sample = _first_ref_voice()
                    if sample is not None:
                        list(
                            model.generate(
                                text="你好。",
                                ref_audio=str(store.ref_wav_path(sample)),
                                ref_text=(sample.ref_text or "").strip() or None,
                                lang_code="chinese",
                                max_tokens=64,
                            )
                        )
            except Exception as exc:
                logger.warning("MLX 预热合成失败: %s", exc)
        except Exception as exc:
            logger.warning("MLX 预热加载失败: %s", exc)
            result["mlx"] = False
        return result


def _preset_voices() -> list[VoiceAsset]:
    try:
        from ..services import voices as voice_service  # noqa: PLC0415

        return [v for v in voice_service.list_voices() if (v.design or {}).get("speaker")]
    except Exception:
        return []


def _first_ref_voice() -> VoiceAsset | None:
    try:
        from ..services import voices as voice_service  # noqa: PLC0415

        for voice in voice_service.list_voices():
            if not (voice.design or {}).get("speaker") and store.ref_wav_path(voice).exists():
                return voice
    except Exception:
        pass
    return None



def _unload_models() -> None:
    """Unload unified-memory model weights only when no task scope is active."""
    mx = sys.modules.get("mlx.core")
    with _LOCK:
        if mx is not None:
            mx.synchronize()
        _MODELS.clear()
        gc.collect()
        if mx is not None:
            mx.clear_cache()

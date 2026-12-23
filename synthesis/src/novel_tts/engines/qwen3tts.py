"""Qwen3-TTS 适配器：Base 零样本克隆 + CustomVoice 内置音色。

- Base:         `Qwen/Qwen3-TTS-12Hz-0.6B-Base`（2.34 GB，含 speech tokenizer）
- CustomVoice:  `Qwen/Qwen3-TTS-12Hz-0.6B-CustomVoice`（2.34 GB，9 个内置音色）
- 位置：`data/models/qwen3tts-0.6b-base` / `qwen3tts-0.6b-custom`
- 懒加载；主服务 import 本模块不会 import torch
- 音色路由：
    design.speaker 存在且 CustomVoice 可用 → generate_custom_voice
    否则 → generate_voice_clone（参考音频来自 VoiceAsset）
"""

from __future__ import annotations

import gc
import hashlib
import importlib.util
import logging
import os
import threading
import time
import types
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import numpy as np

from . import performance

from ..assets import store
from ..assets.model import VoiceAsset
from ..platform import audio, paths
from ..services.sampling import SamplingParams
from .base import TTSEngine

logger = logging.getLogger(__name__)

# 模型加载/预热会在内部再次进入锁（_load → _warm_synth），用 RLock 避免自锁。
_LOCK = threading.RLock()
_BASE_MODEL: Any = None
_CUSTOM_MODEL: Any = None
_ERROR: str | None = None
_PROMPTS: dict[tuple, Any] = {}
_PROMPT_CACHE_HITS = 0
_PROMPT_CACHE_MISSES = 0
_LOAD_MS: dict[str, int] = {}
_WARMUP_MS: int = 0
_WARMED: set[str] = set()
_LAST_VRAM_WARN = 0.0


@contextmanager
def _no_gc():
    """解码循环每帧创建上千个临时张量，Python GC 的暂停会白等几个百分点。

    实测（5070 Ti / 3 句批 3）：8.63 s → 8.30 s（+3.9%）。异常路径必须恢复。
    """
    enabled = gc.isenabled()
    if enabled and os.environ.get("NOVEL_TTS_NO_GC", "1") != "0":
        gc.disable()
    try:
        yield
    finally:
        if enabled:
            gc.enable()


def _model_dir(env: str, default_name: str) -> Path:
    value = os.environ.get(env)
    if value:
        return Path(value).expanduser().resolve()
    return paths.models_dir() / default_name


def base_model_dir() -> Path:
    return _model_dir("NOVEL_TTS_QWEN_MODEL", "qwen3tts-0.6b-base")


def custom_model_dir() -> Path:
    return _model_dir("NOVEL_TTS_QWEN_CUSTOM_MODEL", "qwen3tts-0.6b-custom")


def _present(root: Path) -> bool:
    return (root / "config.json").exists() and (root / "model.safetensors").exists()


def _install_cuda_graph(model) -> None:
    """给 talker 装上 CUDA Graph 解码（失败就保持官方路径，绝不阻塞服务）。"""
    try:
        from .qwen3tts_graph import graph_enabled, install  # noqa: PLC0415

        if not graph_enabled():
            return
        install(model.model.talker)
    except Exception:  # noqa: BLE001
        pass


def _env_int(name: str, default: int) -> int:
    try:
        return int(os.environ.get(name, default))
    except ValueError:
        return default


def _codec_frames_budget() -> int:
    """codec 一次最多解码多少「条数 × 最长帧」（12 Hz：1 帧 = 83 ms 音频）。

    官方 `Qwen3TTSTokenizer.decode` 会把整批音频 pad 到批内最长再一次性过
    vocoder。阅读器一块 10 句时，只要其中一句较长，实际就是 10 份最长句
    的激活量：实测（5070 Ti 16 GB，块内 10 句 / 107 s 音频）单次
    `codec.decode` 峰值申请约 10.6 GB，其中约 5.1 GB 是这次调用临时吃掉的。

    按「条数 × 最长帧 ≤ 预算」拆小批即可把峰值压到 1–2 GB；320 帧 ≈ 26 s
    音频，长句逐条解码、短句仍能几条并行。`NOVEL_TTS_CODEC_MAX_FRAMES` 可覆盖。
    """
    return max(1, _env_int("NOVEL_TTS_CODEC_MAX_FRAMES", 320))


def _codes_frames(item) -> int:
    codes = item.get("audio_codes") if isinstance(item, dict) else None
    if codes is None:
        return 1
    for axis in (0, -1):
        try:
            return max(1, int(codes.shape[axis]))
        except Exception:  # noqa: BLE001
            continue
    return 1


def _codec_groups(items: list, budget: int) -> list[list[int]]:
    """按「批内最长句 × 条数 ≤ 预算」分组，返回下标分组（保持原顺序）。"""
    groups: list[list[int]] = []
    cur: list[int] = []
    cur_max = 0
    for index, item in enumerate(items):
        frames = _codes_frames(item)
        longest = max(cur_max, frames)
        if cur and (len(cur) + 1) * longest > budget:
            groups.append(cur)
            cur, longest = [], frames
        cur.append(index)
        cur_max = longest
    if cur:
        groups.append(cur)
    return groups


def _codec_keep(items, count, budget):
    # 保留最后一条真实语料所在的完整解码组，避免改变卷积的批形状。
    for group in _codec_groups(items, budget):
        if group[-1] >= count - 1:
            return group[-1] + 1
    return len(items)


def _codec_plan(items, budget, optimize):
    groups = _codec_groups(items, budget)
    if not optimize or len(groups) < 2:
        return groups
    # 从最长的开始装，优先保留紧张的长句组容量，输出按原下标归位。
    lengths = [_codes_frames(item) for item in items]
    order = sorted(range(len(items)), key=lengths.__getitem__, reverse=True)
    packed = [[order[i] for i in group]
              for group in _codec_groups([items[i] for i in order], budget)]

    def cost(plan):
        return sum(len(group) * max(lengths[i] for i in group) for group in plan)

    return packed if len(packed) <= len(groups) and cost(packed) < cost(groups) else groups


def _install_codec_limit(model) -> None:
    """把整批 codec 解码拆成小批，避免单次请求把显存打满。

    只接管 12 Hz tokenizer 的 `list[dict]` 输入（本项目实际使用的路径）；
    单条输入、25 Hz 带 x-vector 的形态原样透传。
    """
    tok = getattr(getattr(model, "model", None), "speech_tokenizer", None)
    if tok is None or getattr(tok, "_novel_tts_codec_limit", False):
        return
    try:
        model_type = tok.model.get_model_type()
    except Exception:  # noqa: BLE001
        model_type = ""
    if model_type and model_type != "qwen3_tts_tokenizer_12hz":
        return
    budget = _codec_frames_budget()
    original = tok.decode

    def limited_decode(self, encoded, *args, **kwargs):
        items = encoded
        if (
            budget <= 0
            or not isinstance(items, (list, tuple))
            or len(items) < 2
            or not all(isinstance(it, dict) and "audio_codes" in it for it in items)
        ):
            return original(items, *args, **kwargs)
        groups = _codec_plan(items, budget, performance.enabled("codec_sort"))
        if len(groups) <= 1:
            return original(items, *args, **kwargs)
        wavs_by_index: dict[int, Any] = {}
        sample_rate = 0
        for group in groups:
            part = [items[i] for i in group]
            part_wavs, part_sr = original(part, *args, **kwargs)
            sample_rate = part_sr
            for i, wav in zip(group, part_wavs):
                wavs_by_index[i] = wav
        return [wavs_by_index[i] for i in range(len(items))], sample_rate

    tok.decode = types.MethodType(limited_decode, tok)
    tok._novel_tts_codec_limit = True
    tok._novel_tts_codec_budget = budget


def _release_cuda_cache(min_mb: int = 256) -> None:
    """把一次合成「申请过又释放」的临时块还给驱动。

    PyTorch 的 caching allocator 默认把释放的块留在进程里：10 句一块的 codec
    解码峰值约 5 GB，合成完 `allocated` 只剩 5.5 GB，但 `reserved` 会停在
    15 GB，`nvidia-smi` 看到的就是「显存被占满、不释放」。这里只在
    「缓存远大于在用」时清一次，实测耗时 5–9 ms。
    """
    if os.environ.get("NOVEL_TTS_EMPTY_CACHE", "1") == "0":
        return
    try:
        import torch  # noqa: PLC0415

        if not torch.cuda.is_available():
            return
        if torch.cuda.memory_reserved() - torch.cuda.memory_allocated() < min_mb * 1024**2:
            return
        torch.cuda.synchronize()
        torch.cuda.empty_cache()
    except Exception:  # noqa: BLE001
        pass


def base_present() -> bool:
    return _present(base_model_dir())


def custom_present() -> bool:
    return _present(custom_model_dir())


def _package_ready() -> bool:
    return importlib.util.find_spec("qwen_tts") is not None


def custom_available() -> bool:
    return custom_present() and _package_ready()


def _max_new_tokens(text: str) -> int:
    """按字数限制生成长度，防止参考文本失配时无限续写。"""
    return max(96, min(1024, len(text) * 16))


def _talker_of(model):
    return getattr(getattr(model, "model", None), "talker", None)


def _graph_batch_target() -> int:
    try:
        from ..config import settings  # noqa: PLC0415

        return max(1, int(settings.batch_size))
    except Exception:  # noqa: BLE001
        return 32


def _disable_graph(model) -> None:
    """停止使用 CUDA Graph，改走显存安全的官方分片路径。"""
    talker = _talker_of(model)
    if talker is None:
        return
    runner = getattr(talker, "_novel_tts_graph", None)
    if runner is not None:
        runner._disabled = True
    try:
        setattr(talker, "_novel_tts_fast_generate", False)
    except Exception:  # noqa: BLE001
        pass


def vram_info() -> dict[str, Any]:
    """当前显存水位（给系统信息/批处理页面预警用；不加载模型）。"""
    try:
        import torch  # noqa: PLC0415

        if not torch.cuda.is_available():
            return {"available": False}
        free, total = torch.cuda.mem_get_info()
        allocated = int(torch.cuda.memory_allocated())
        reserved = int(torch.cuda.memory_reserved())
        used = int(total - free)
        min_free = _env_int("NOVEL_TTS_VRAM_WARN_FREE_MB", 1536) * 1024**2
        hard_floor = _env_int("NOVEL_TTS_VRAM_FLOOR_MB", 512) * 1024**2
        if free <= hard_floor:
            level = "critical"
        elif free <= min_free:
            level = "warning"
        else:
            level = "ok"
        return {
            "available": True,
            "total_mb": int(total // 1024**2),
            "free_mb": int(free // 1024**2),
            "used_mb": int(used // 1024**2),
            "used_percent": round(used / max(1, total) * 100, 1),
            "torch_allocated_mb": int(allocated // 1024**2),
            "torch_reserved_mb": int(reserved // 1024**2),
            "warn_free_mb": int(min_free // 1024**2),
            "floor_mb": int(hard_floor // 1024**2),
            "level": level,
        }
    except Exception as exc:  # noqa: BLE001
        return {"available": False, "error": str(exc)}


def _ensure_vram_headroom(min_free_mb: int, *, context: str) -> None:
    """空闲显存低于安全线就拒绝继续分配，避免把显存打满后系统级卡死。"""
    global _LAST_VRAM_WARN
    try:
        import torch  # noqa: PLC0415

        if not torch.cuda.is_available():
            return
        free, total = torch.cuda.mem_get_info()
        need = max(0, int(min_free_mb)) * 1024**2
        if free < need:
            _release_cuda_cache()
            free, _total = torch.cuda.mem_get_info()
        if free < need:
            raise MemoryError(
                f"显存不足：{context} 需要至少保留 {need // 1024**2} MiB 空闲，"
                f"当前只有 {free // 1024**2} MiB（总 {total // 1024**2} MiB）。"
                "已中止本次合成以免显存打满卡死；请关闭占用显存的程序后重试。"
            )
        warn = _env_int("NOVEL_TTS_VRAM_WARN_FREE_MB", 1536) * 1024**2
        if free < warn and time.time() - _LAST_VRAM_WARN > 30.0:
            _LAST_VRAM_WARN = time.time()
            logger.warning(
                "显存水位预警（%s）：空闲 %d MiB / 总 %d MiB，低于预警线 %d MiB",
                context,
                free // 1024**2,
                total // 1024**2,
                warn // 1024**2,
            )
    except MemoryError:
        raise
    except Exception:  # noqa: BLE001
        pass


def _graph_runner_active(model) -> bool:
    """当前模型的 talker 是否正走可用的 CUDA Graph 路径。"""
    talker = _talker_of(model)
    if talker is None or not getattr(talker, "_novel_tts_fast_generate", False):
        return False
    runner = getattr(talker, "_novel_tts_graph", None)
    return runner is not None and not getattr(runner, "_disabled", True)


def _official_batch_limit(model, max_new_tokens: int, count: int) -> int:
    """CUDA Graph 不可用时，官方 generate 的动态 KV cache 能承受的最大批。

    官方 HF generate 按 batch×已生成帧数动态申请 KV：批 32、1024 帧约 3.7 GB。
    显存紧张时直接整批走官方路径会把显存打满（WDDM 分页后合成慢几十倍甚至
    看起来卡死）。按当前空闲显存给一个保守上限，必要时拆成小批串行。
    """
    if count <= 1:
        return 1
    try:
        import torch  # noqa: PLC0415

        if not torch.cuda.is_available():
            return count
        talker = _talker_of(model)
        cfg = getattr(getattr(talker, "model", None), "config", None)
        if cfg is None:
            return count
        layers = int(getattr(cfg, "num_hidden_layers", 0) or 0)
        kv_heads = int(getattr(cfg, "num_key_value_heads", 0) or 0)
        head_dim = int(getattr(cfg, "head_dim", 0) or 0)
        if layers <= 0 or kv_heads <= 0 or head_dim <= 0:
            return count
        dtype = next(talker.parameters()).dtype
        elem_bytes = torch.finfo(dtype).bits // 8
        per_row = max(
            1,
            int(max_new_tokens) * layers * kv_heads * head_dim * 2 * elem_bytes,
        )
        free, _total = torch.cuda.mem_get_info()
        floor_mb = _env_int("NOVEL_TTS_VRAM_FLOOR_MB", 512)
        if free < (floor_mb + 128) * 1024**2:
            raise MemoryError(
                f"显存不足：官方解码需要至少 {floor_mb + 128} MiB 空闲，"
                f"当前只有 {free // 1024**2} MiB。已中止，避免显存打满卡死。"
            )
        # 留下 1 GB 给模型临时激活/codec decode，且最多只用剩余空闲的一半
        usable = max(0, int((free - 1024 * 1024**2) * 0.5))
        limit = max(1, usable // per_row)
        return max(1, min(count, limit))
    except MemoryError:
        raise
    except Exception:  # noqa: BLE001
        return count


def _run_chunked_batches(model, count: int, max_tokens_at, call, *, refill=False):
    """调用 call(indices) -> (wavs, sr)，显存不足/图预算不足时自动拆小批。"""
    try:
        from .qwen3tts_graph import GraphBudgetExceeded  # noqa: PLC0415
    except Exception:  # noqa: BLE001
        class GraphBudgetExceeded(Exception):  # type: ignore[no-redef]
            pass

    wavs_all: list = []
    sr_out = 0

    def measured(indices, count, runner=None):
        if runner is not None:
            runner.last_perf = None
        start = time.perf_counter()
        # 仅在持有引擎锁的批次内计时，退出时恢复 tokenizer 原有方法。
        tokenizer = getattr(getattr(model, "model", None), "speech_tokenizer", None)
        decode = getattr(tokenizer, "decode", None)
        decode_sec = 0.0
        skipped = 0
        trim = (count < len(indices) and performance.enabled("codec_trim")
                and getattr(tokenizer, "_novel_tts_codec_limit", False))

        def timed_decode(*args, **kwargs):
            nonlocal decode_sec, skipped
            begin = time.perf_counter()
            # 仅裁掉 run() 追加的尾部补位，保留真实重复文本及克隆参考码。
            if (trim and args and isinstance(args[0], (list, tuple))
                    and len(args[0]) == len(indices)
                    and all(isinstance(item, dict) and "audio_codes" in item for item in args[0])):
                keep = _codec_keep(args[0], count, tokenizer._novel_tts_codec_budget)
                skipped = len(indices) - keep
                args = (args[0][:keep], *args[1:])
            result = decode(*args, **kwargs)
            decode_sec += time.perf_counter() - begin
            return result

        instrument = runner is not None and decode and (trim or performance.enabled("graph_metrics"))
        if instrument:
            local = "decode" in vars(tokenizer)
            tokenizer.decode = timed_decode
        if runner is not None:
            runner.real_count = count if performance.enabled("real_eos") else None
        try:
            part, sr = call(indices)
        finally:
            if runner is not None:
                runner.real_count = None
            if instrument:
                if local:
                    tokenizer.decode = decode
                else:
                    del tokenizer.decode
        try:
            elapsed = time.perf_counter() - start
            graph = getattr(runner, "last_perf", None)
            if graph:
                graph["codec_skipped"] = skipped
                graph["decode_sec"] = decode_sec
                graph["useful"] = sum(graph.pop("lengths")[:count])
            performance.record(count, elapsed, sum(len(w) for w in part[:count]) / sr, graph, started=start)
        except Exception:
            logger.debug("批次性能统计失败", exc_info=True)
        return part, sr

    def run(indices: list[int]) -> None:
        nonlocal sr_out
        if not indices:
            return
        _ensure_vram_headroom(_env_int("NOVEL_TTS_VRAM_FLOOR_MB", 512), context="批量合成")
        max_tokens = max(int(max_tokens_at(i)) for i in indices)
        if _graph_runner_active(model):
            target = _graph_batch_target()
            runner = _talker_of(model)._novel_tts_graph
            if (refill and target > 1 and len(indices) == 2 * target and max_tokens <= 384
                    and runner.backend == "manual" and performance.enabled("incremental_penalty")):
                runner.refill_width = target
                try:
                    # 先调度较长句，缩短最后一批等待。返回时恢复原顺序。
                    part, sr = measured(indices[::-1], len(indices), runner)
                    wavs_all.extend(reversed(part))
                    sr_out = int(sr)
                    return
                except GraphBudgetExceeded:
                    pass
                finally:
                    runner.refill_width = None
            if len(indices) > target:
                for start in range(0, len(indices), target):
                    run(indices[start : start + target])
                return
            padded = list(indices)
            if len(padded) > 1 and len(padded) < target:
                # 固定批形状：2..N 句一律补到 batch_size，只捕获一张图、永不驱逐。
                padded.extend([indices[-1]] * (target - len(padded)))
            try:
                part, sr = measured(padded, len(indices), _talker_of(model)._novel_tts_graph)
            except GraphBudgetExceeded as exc:
                # 不再拆小批去捕获新形状：直接停用图路径，整批改走安全官方分片。
                logger.warning("CUDA Graph 不可用，停用图路径并改用官方分片: %s", exc)
                performance.count(downgrades=1)
                _disable_graph(model)
                run(indices)
                return
            wavs_all.extend(part[: len(indices)])
            if sr:
                sr_out = int(sr)
            return
        if not _graph_runner_active(model):
            limit = _official_batch_limit(model, max_tokens, len(indices))
            if limit < len(indices):
                performance.count(downgrades=1)
                logger.warning(
                    "显存紧张，批 %d 拆为 %d + %d 走官方解码",
                    len(indices),
                    limit,
                    len(indices) - limit,
                )
                run(indices[:limit])
                run(indices[limit:])
                return
        part, sr = measured(indices, len(indices))
        wavs_all.extend(part)
        if sr:
            sr_out = int(sr)

    run(list(range(count)))
    return wavs_all, sr_out


def _sampling(sampling: SamplingParams | dict | None) -> SamplingParams:
    # 请求没带参数时也必须落到“官方推荐值”，绝不交给模型默认值碰运气
    return SamplingParams.coerce(sampling, base=SamplingParams.defaults())


def _generation_kwargs(params: SamplingParams) -> dict[str, Any]:
    """Qwen3-TTS 实际接受的采样参数。

    ``repetition_window`` 是需求侧的诊断字段，但 Qwen3-TTS / transformers 的
    generate 不接受它，-1 的语义就是“全历史重复惩罚”。这里不传，以免 TypeError；
    其他窗口值当前无法生效，明确记录告警。
    """
    if params.repetition_window != -1:
        logger.warning(
            "Qwen3-TTS 不支持 repetition_window=%s，本次按 -1（全历史）执行",
            params.repetition_window,
        )
    return params.generation_kwargs()


def _apply_seed(params: SamplingParams) -> bool:
    """合成前尽可能固定 RNG；返回本次是否按 seed 做了约束。"""
    if params.seed is None:
        logger.warning("本次合成未设置 seed，结果不可复现（采样参数=%s）", params.canonical_json())
        return False
    import torch  # noqa: PLC0415

    seed = int(params.seed)
    torch.manual_seed(seed)
    try:
        if torch.cuda.is_available():
            torch.cuda.manual_seed_all(seed)
    except Exception:  # noqa: BLE001
        pass
    logger.info("Qwen3-TTS sampling=%s seed=%s", params.canonical_json(), seed)
    return True


def _prompt_cache_dir() -> Path:
    return paths.cache_dir() / "voice-prompts"


def _ref_digest(voice: VoiceAsset) -> str:
    ref = store.ref_wav_path(voice)
    try:
        digest = hashlib.sha256()
        with ref.open("rb") as fh:
            for chunk in iter(lambda: fh.read(1024 * 256), b""):
                digest.update(chunk)
        return digest.hexdigest()
    except OSError:
        return str(voice.content_hash or voice.voice_id)


def prompt_cache_key(voice: VoiceAsset) -> str:
    """参考音频内容哈希 + 转录文本 + 模式 + Base 模型路径 → x-vector 缓存键。"""
    ref_text = (voice.ref_text or "").strip()
    raw = "|".join(
        [
            _ref_digest(voice),
            ref_text,
            "xvector-only" if not ref_text else "icl",
            str(base_model_dir()),
        ]
    )
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def prompt_cache_path(voice: VoiceAsset) -> Path:
    key = prompt_cache_key(voice)
    return _prompt_cache_dir() / key[:2] / f"{key}.pt"


def _save_prompt_items(path: Path, items: list) -> None:
    """把 x-vector / ref_code 落盘；失败只影响缓存，不影响本次合成。"""
    try:
        import torch  # noqa: PLC0415

        payload = [
            {
                "ref_code": item.ref_code,
                "ref_spk_embedding": item.ref_spk_embedding,
                "x_vector_only_mode": bool(item.x_vector_only_mode),
                "icl_mode": bool(item.icl_mode),
                "ref_text": item.ref_text,
            }
            for item in items
        ]
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(
            f".{path.name}.{os.getpid()}.{threading.get_ident()}.tmp"
        )
        torch.save(payload, tmp)
        os.replace(tmp, path)
    except Exception as exc:  # noqa: BLE001
        logger.warning("保存 x-vector 缓存失败 %s: %s", path, exc)


def _load_prompt_items(path: Path) -> list | None:
    try:
        import torch  # noqa: PLC0415

        payload = torch.load(path, map_location="cpu", weights_only=False)
        out = []
        for item in payload:
            out.append(
                types.SimpleNamespace(
                    ref_code=item.get("ref_code"),
                    ref_spk_embedding=item.get("ref_spk_embedding"),
                    x_vector_only_mode=bool(item.get("x_vector_only_mode")),
                    icl_mode=bool(item.get("icl_mode")),
                    ref_text=item.get("ref_text"),
                )
            )
        return out or None
    except Exception as exc:  # noqa: BLE001
        logger.warning("读取 x-vector 缓存失败 %s: %s", path, exc)
        return None


def _device(torch) -> str | None:
    """设备选择：显式环境变量 > CUDA > Apple MPS > CPU。

    Windows/Linux 有 CUDA 走 cuda:0；Mac（M 系）走 mps；都没有就留在 CPU。
    `NOVEL_TTS_QWEN_DEVICE=cpu|mps|cuda` 可强制覆盖，方便 Mac 上排查算子兼容性。
    """
    forced = (os.environ.get("NOVEL_TTS_QWEN_DEVICE") or "").strip().lower()
    if forced in {"cpu"}:
        return None
    if forced.startswith("cuda"):
        return forced
    if forced in {"mps", "metal"}:
        return "mps"
    try:
        if torch.cuda.is_available():
            return "cuda:0"
    except Exception:
        pass
    try:
        if getattr(torch.backends, "mps", None) and torch.backends.mps.is_available():
            return "mps"
    except Exception:
        pass
    return None


def _torch_dtype(torch):
    """bf16 在 CUDA 上最快；MPS 用 fp16（bf16 部分算子仍会回落）；CPU 用 fp32。"""
    forced = (os.environ.get("NOVEL_TTS_QWEN_DTYPE") or "").strip().lower()
    if forced in {"bf16", "bfloat16"}:
        return torch.bfloat16
    if forced in {"fp16", "float16", "half"}:
        return torch.float16
    if forced in {"fp32", "float32"}:
        return torch.float32
    device = _device(torch)
    if device and device.startswith("cuda"):
        return torch.bfloat16
    if device == "mps":
        return torch.float16
    return torch.float32


def describe_device() -> dict[str, Any]:
    """给 /api/v1/system/info 与 doctor 用的设备摘要（不加载模型）。"""
    try:
        import torch  # noqa: PLC0415
    except Exception as exc:  # pragma: no cover
        return {"available": False, "error": str(exc)}
    info: dict[str, Any] = {
        "device": _device(torch) or "cpu",
        "dtype": str(_torch_dtype(torch)).replace("torch.", ""),
        "attn": os.environ.get("NOVEL_TTS_ATTN", "sdpa"),
        "torch": torch.__version__,
        "cuda": torch.version.cuda,
        "cuda_available": bool(torch.cuda.is_available()),
    }
    try:
        if torch.cuda.is_available():
            info["gpu"] = torch.cuda.get_device_name(0)
            info["capability"] = list(torch.cuda.get_device_capability(0))
    except Exception:
        pass
    try:
        if getattr(torch.backends, "mps", None) and torch.backends.mps.is_available():
            info["mps"] = True
    except Exception:
        pass
    return info


class Qwen3TTSEngine(TTSEngine):
    name = "qwen3tts"
    version = "0.6b"

    def available(self) -> bool:
        return (base_present() or custom_present()) and _package_ready()

    def describe(self) -> dict[str, Any]:
        info: dict[str, Any] = {
            "name": self.name,
            "version": self.version,
            "available": self.available(),
            "clone_model": str(base_model_dir()),
            "clone_ready": base_present(),
            "custom_model": str(custom_model_dir()),
            "custom_ready": custom_present(),
            # 懒加载：预置/随机音色只加载 CustomVoice；克隆音色用到时才加载 Base。
            "loaded": {
                "base": _BASE_MODEL is not None,
                "custom": _CUSTOM_MODEL is not None,
            },
            "warmed": sorted(_WARMED),
            "preload": (os.environ.get("NOVEL_TTS_PRELOAD") or "auto").strip().lower(),
            "load_ms": dict(_LOAD_MS),
            "warmup_ms": _WARMUP_MS,
            "error": _ERROR,
            "prompt_cache": {
                "hits": _PROMPT_CACHE_HITS,
                "misses": _PROMPT_CACHE_MISSES,
                "dir": str(_prompt_cache_dir()),
            },
        }
        # CUDA Graph 捕获次数/图数量：排障“为什么这次慢了”的关键指标。
        try:
            runner = None
            for model in (_CUSTOM_MODEL, _BASE_MODEL):
                if model is not None:
                    runner = getattr(model.model.talker, "_novel_tts_graph", None)
                    if runner is not None:
                        break
            if runner is not None:
                info["graph"] = {
                    "captures": runner.capture_count,
                    "graphs": len(runner._talker_graphs),
                    "sub_graphs": len(runner._sub_graphs),
                    "max_graphs": runner.max_graphs,
                    "max_frames_total": runner.max_frames_total,
                    "max_bytes": runner.max_graph_bytes,
                    "used_bytes": runner.total_graph_bytes(),
                    "disabled": runner._disabled,
                    "last_error": (runner.last_error or "")[:400] or None,
                }
        except Exception:
            pass
        return info

    def _load(self, kind: str):
        global _BASE_MODEL, _CUSTOM_MODEL, _ERROR
        cached = _BASE_MODEL if kind == "base" else _CUSTOM_MODEL
        if cached is not None:
            return cached
        with _LOCK:
            cached = _BASE_MODEL if kind == "base" else _CUSTOM_MODEL
            if cached is not None:
                return cached
            import time as _time

            t_load = _time.perf_counter()
            try:
                import torch  # noqa: PLC0415
                from qwen_tts import Qwen3TTSModel  # noqa: PLC0415
            except Exception as exc:  # pragma: no cover
                _ERROR = f"qwen-tts 未安装或导入失败: {exc}"
                raise RuntimeError(_ERROR) from exc
            root = base_model_dir() if kind == "base" else custom_model_dir()
            if not _present(root):
                _ERROR = f"模型缺失: {root}"
                raise RuntimeError(_ERROR)
            dtype = _torch_dtype(torch)
            device = _device(torch)
            if device and device.startswith("cuda"):
                _ensure_vram_headroom(
                    _env_int("NOVEL_TTS_VRAM_LOAD_FREE_MB", 4096),
                    context=f"加载模型({kind})",
                )
            # 已知风险：float16 decode 在首个缓存步后 logits 退化为重复 token，
            # 输出非语音噪声。Qwen3-TTS 原生权重是 bfloat16，CUDA 上默认已用
            # bf16；这里对显式 fp16 做保护（确需对照实验可设 ALLOW_FP16=1）。
            if (
                kind == "custom"
                and device
                and device.startswith("cuda")
                and dtype == torch.float16
                and os.environ.get("NOVEL_TTS_ALLOW_FP16", "0") != "1"
            ):
                logger.warning(
                    "CustomVoice 在 CUDA 上不支持 float16 稳定解码（原生 bfloat16），"
                    "已将权重 dtype 提升为 bfloat16；如确需复现缺陷请设 NOVEL_TTS_ALLOW_FP16=1"
                )
                dtype = torch.bfloat16
            kwargs: dict[str, Any] = {
                "dtype": dtype,
                "attn_implementation": os.environ.get("NOVEL_TTS_ATTN", "sdpa"),
            }
            if device:
                kwargs["device_map"] = device
            try:
                model = Qwen3TTSModel.from_pretrained(str(root), **kwargs)
            except Exception as exc:  # pragma: no cover
                _ERROR = f"模型加载失败({kind}): {exc}"
                raise RuntimeError(_ERROR) from exc
            if kind == "base":
                _BASE_MODEL = model
            else:
                _CUSTOM_MODEL = model
            _ERROR = None
            _LOAD_MS[kind] = int(round((_time.perf_counter() - t_load) * 1000))
            _install_cuda_graph(model)
            _install_codec_limit(model)
            if kind not in _WARMED:
                # 按需加载后立刻付掉 codec autotune / 首张图捕获；失败不影响模型可用。
                try:
                    self._warm_synth(kind, model)
                except Exception:  # noqa: BLE001
                    pass
                _WARMED.add(kind)
            return model

    def _prompt(self, voice: VoiceAsset):
        global _PROMPT_CACHE_HITS, _PROMPT_CACHE_MISSES
        model = self._load("base")
        ref_text = (voice.ref_text or "").strip()
        # 参考文本也是 ICL 的一部分：转录错一个字都会让克隆音色漂移，必须进 key。
        key = prompt_cache_key(voice)
        with _LOCK:
            if key in _PROMPTS:
                _PROMPT_CACHE_HITS += 1
                return _PROMPTS[key]
            cache_path = _prompt_cache_dir() / key[:2] / f"{key}.pt"
            if cache_path.exists():
                loaded = _load_prompt_items(cache_path)
                if loaded:
                    _PROMPTS[key] = loaded
                    _PROMPT_CACHE_HITS += 1
                    logger.info("x-vector 磁盘缓存命中: %s", cache_path.name)
                    return loaded
            ref = store.ref_wav_path(voice)
            if not ref.exists():
                raise FileNotFoundError(f"参考音频缺失: {ref}")
            if ref_text:
                items = model.create_voice_clone_prompt(ref_audio=str(ref), ref_text=ref_text)
            else:
                items = model.create_voice_clone_prompt(ref_audio=str(ref), x_vector_only_mode=True)
            _PROMPTS[key] = items
            _PROMPT_CACHE_MISSES += 1
            _save_prompt_items(cache_path, items)
            return items

    def _post(self, data: np.ndarray, sr: int, sample_rate: int, speed: float) -> np.ndarray:
        if int(sr) != int(sample_rate):
            data = audio.resample_linear(data, int(sr), int(sample_rate))
        data = audio.normalize_peak(data, target_dbfs=-3.0)
        if abs(speed - 1.0) > 0.02:
            data = audio.time_stretch(data, sample_rate, speed)
        return data

    def _synth_clone(
        self,
        text: str,
        voice: VoiceAsset,
        speed: float,
        sample_rate: int,
        sampling: SamplingParams | dict | None = None,
    ) -> np.ndarray:
        model = self._load("base")
        prompt = self._prompt(voice)
        params = _sampling(sampling)
        kwargs = _generation_kwargs(params)
        _ensure_vram_headroom(_env_int("NOVEL_TTS_VRAM_FLOOR_MB", 512), context="合成")
        with _LOCK, _no_gc():
            _apply_seed(params)
            wavs, sr = model.generate_voice_clone(
                text=text,
                language="Chinese",
                voice_clone_prompt=prompt,
                non_streaming_mode=True,
                max_new_tokens=_max_new_tokens(text),
                **kwargs,
            )
        _release_cuda_cache()
        if not wavs:
            raise RuntimeError("Qwen3-TTS 返回空音频")
        return self._post(np.asarray(wavs[0], dtype=np.float32), int(sr), sample_rate, speed)

    def _synth_custom(
        self,
        text: str,
        voice: VoiceAsset,
        speed: float,
        sample_rate: int,
        sampling: SamplingParams | dict | None = None,
    ) -> np.ndarray:
        model = self._load("custom")
        design = voice.design or {}
        speaker = design.get("speaker")
        instruct = design.get("instruct") or ""
        params = _sampling(sampling)
        kwargs = _generation_kwargs(params)
        _ensure_vram_headroom(_env_int("NOVEL_TTS_VRAM_FLOOR_MB", 512), context="合成")
        with _LOCK, _no_gc():
            _apply_seed(params)
            wavs, sr = model.generate_custom_voice(
                text=text,
                speaker=speaker,
                language="Chinese",
                instruct=instruct or None,
                non_streaming_mode=True,
                max_new_tokens=_max_new_tokens(text),
                **kwargs,
            )
        _release_cuda_cache()
        if not wavs:
            raise RuntimeError("Qwen3-TTS 返回空音频")
        return self._post(np.asarray(wavs[0], dtype=np.float32), int(sr), sample_rate, speed)

    def synthesize(
        self,
        text: str,
        voice: VoiceAsset,
        speed: float = 1.0,
        sample_rate: int = 24000,
        sampling: SamplingParams | dict | None = None,
    ) -> np.ndarray:
        design = voice.design or {}
        if design.get("speaker") and custom_available():
            return self._synth_custom(text, voice, speed, sample_rate, sampling)
        if base_present():
            return self._synth_clone(text, voice, speed, sample_rate, sampling)
        if custom_available():
            # 没有克隆模型，但有 CustomVoice：用默认 speaker 兜底
            fallback = VoiceAsset(
                voice_id=voice.voice_id,
                name=voice.name,
                source=voice.source,
                attributes=voice.attributes,
                design={**(design or {}), "speaker": design.get("speaker") or "Serena"},
            )
            return self._synth_custom(text, fallback, speed, sample_rate, sampling)
        raise RuntimeError("Qwen3-TTS 模型未就绪")

    def synthesize_batch(
        self,
        jobs: list[tuple[str, VoiceAsset]],
        speed: float = 1.0,
        sample_rate: int = 24000,
        sampling: SamplingParams | dict | None = None,
    ) -> list[np.ndarray]:
        """批量合成：CustomVoice 一次前向生成多条，GPU 利用率远高于串行。"""
        if not jobs:
            return []
        if len(jobs) == 1:
            text, voice = jobs[0]
            started = time.perf_counter()
            wave = self.synthesize(text, voice, speed=speed, sample_rate=sample_rate, sampling=sampling)
            performance.record(1, time.perf_counter() - started, len(wave) / sample_rate, started=started)
            return [wave]

        custom_ok = custom_available() and all((v.design or {}).get("speaker") for _, v in jobs)
        if custom_ok:
            model = self._load("custom")
            texts = [t for t, _ in jobs]
            speakers = [(v.design or {}).get("speaker") for _, v in jobs]
            instructs = [(v.design or {}).get("instruct") or "" for _, v in jobs]
            max_tokens = [_max_new_tokens(t) for t in texts]
            params = _sampling(sampling)
            kwargs = _generation_kwargs(params)

            def _call_custom(indices: list[int]):
                sub_texts = [texts[i] for i in indices]
                sub_speakers = [speakers[i] for i in indices]
                sub_instructs = [instructs[i] for i in indices]
                return model.generate_custom_voice(
                    text=sub_texts,
                    speaker=sub_speakers,
                    language=["Chinese"] * len(sub_texts),
                    instruct=sub_instructs if any(sub_instructs) else None,
                    non_streaming_mode=True,
                    max_new_tokens=max(max_tokens[i] for i in indices),
                    **kwargs,
                )

            _release_cuda_cache()
            with _LOCK, _no_gc():
                _apply_seed(params)
                wavs, sr = _run_chunked_batches(
                    model,
                    len(texts),
                    lambda i: max_tokens[i],
                    _call_custom,
                    refill=performance.enabled("continuous"),
                )
            _release_cuda_cache()
            return [self._post(np.asarray(w, dtype=np.float32), int(sr), sample_rate, speed) for w in wavs]

        base_ok = base_present() and all(not (v.design or {}).get("speaker") for _, v in jobs)
        if base_ok:
            model = self._load("base")
            prompts = []
            for _, voice in jobs:
                prompt = self._prompt(voice)
                prompts.append(prompt[0] if isinstance(prompt, list) else prompt)
            texts = [t for t, _ in jobs]
            max_tokens = [_max_new_tokens(t) for t in texts]
            params = _sampling(sampling)
            kwargs = _generation_kwargs(params)

            def _call_clone(indices: list[int]):
                sub_texts = [texts[i] for i in indices]
                sub_prompts = [prompts[i] for i in indices]
                return model.generate_voice_clone(
                    text=sub_texts,
                    language=["Chinese"] * len(sub_texts),
                    voice_clone_prompt=sub_prompts,
                    non_streaming_mode=True,
                    max_new_tokens=max(max_tokens[i] for i in indices),
                    **kwargs,
                )

            _release_cuda_cache()
            with _LOCK, _no_gc():
                _apply_seed(params)
                wavs, sr = _run_chunked_batches(
                    model,
                    len(texts),
                    lambda i: max_tokens[i],
                    _call_clone,
                )
            _release_cuda_cache()
            return [self._post(np.asarray(w, dtype=np.float32), int(sr), sample_rate, speed) for w in wavs]

        return [
            self.synthesize(text, voice, speed=speed, sample_rate=sample_rate, sampling=sampling)
            for text, voice in jobs
        ]

    def _warm_synth(self, kind: str, model) -> bool:
        """跑一次极短合成，把 codec 首次解码（约 1.7 s 的 kernel autotune）提前付掉。

        不做这一步的话，用户点"开始朗读"的第一句会额外多等近 2 秒。
        另外要按服务实际用的批大小预热：不同 batch 形状的 CUDA kernel 是分别 autotune 的，
        只预热 batch=1，用户第一次批量请求还是会再付一次几秒的编译时间。
        """
        if os.environ.get("NOVEL_TTS_WARMUP_SYNTH", "1") == "0":
            return False
        try:
            from ..config import settings  # noqa: PLC0415

            batch = max(1, int(settings.batch_size))
        except Exception:
            batch = 1
        try:
            # 必须和请求共用同一把锁：CUDA Graph 捕获是设备级状态，若第一句请求
            # 在捕获期间做 tokenizer 的 CPU→CUDA 拷贝，会直接报
            # "Cannot copy between CPU and CUDA tensors during CUDA graph capture"。
            with _LOCK:
                if kind == "custom":
                    speaker = next(iter(model.get_supported_speakers()), "Serena")
                    # 预热 batch=1 与 batch=N：CUDA Graph 按（批大小, cache 长度）分档捕获，
                    # 不预热的话用户第一句要多等一次捕获（约 0.3–1 s）。
                    for n in sorted({1, batch}):
                        model.generate_custom_voice(
                            text=["你好。"] * n,
                            speaker=[speaker] * n,
                            language=["Chinese"] * n,
                            max_new_tokens=24,
                        )
                else:
                    # 克隆模型没有参考音频也能预热解码器：给一段全零 code 即可
                    model.speech_tokenizer.decode([{"audio_codes": np.zeros((8, 16), dtype=np.int64)}])
            return True
        except Exception:
            return False

    def warmup(self, preload: str | None = None) -> dict[str, Any]:
        """按需预热模型。

        `NOVEL_TTS_PRELOAD`（或参数 preload）：
          auto（默认）→ 只预热 CustomVoice；Base 克隆模型等第一次用到克隆音色时才加载；
          custom/base/both/none → 显式指定；不会再把两套模型都塞进显存。
        """
        global _WARMUP_MS
        import time as _time

        t0 = _time.perf_counter()
        result: dict[str, Any] = {}
        mode = (preload if preload is not None else os.environ.get("NOVEL_TTS_PRELOAD") or "auto").strip().lower()
        if mode in {"both", "all"}:
            kinds = ["base", "custom"]
        elif mode in {"base", "custom"}:
            kinds = [mode]
        elif mode in {"none", "off", "0"}:
            kinds = []
        else:  # auto：预置音色是默认用法，先只加载 CustomVoice
            kinds = ["custom"] if custom_present() else (["base"] if base_present() else [])
        for kind in kinds:
            if (kind == "base" and base_present()) or (kind == "custom" and custom_present()):
                try:
                    self._load(kind)
                    result[kind] = True
                    result[f"{kind}_synth"] = kind in _WARMED
                except Exception:
                    result[kind] = False
        _WARMUP_MS = int(round((_time.perf_counter() - t0) * 1000))
        result["warmup_ms"] = _WARMUP_MS
        return result


def clear_cache() -> None:
    _PROMPTS.clear()

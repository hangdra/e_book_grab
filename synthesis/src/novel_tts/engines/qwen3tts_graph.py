"""Qwen3-TTS 解码加速：把"逐帧前向"整体录成 CUDA Graph，绕开 CPU 逐内核发射。

## 为什么要这样做
Qwen3-TTS 是 12 Hz 自回归模型：每 83 ms 音频要跑 1 次 28 层 talker + 15 次 5 层 subtalker，
每次前向都被拆成几百个 CUDA 内核。Windows 上没有 flash-attn / vLLM，解码循环由 Python 驱动：
实测一次合成要发射约 **41.7 万个内核**，`cudaLaunchKernel` 吃掉 3.5 s CPU，GPU 只有 11% 时间在算，
单句 RTF≈1.9（合成比播放慢一倍）。

## 做法
把"1 个 token 的前向"整体录成一张 CUDA Graph（整图一次 launch），每个解码步只做：
    copy 输入 → replay → 取 logits
每帧 CPU 开销从约 9000 次内核发射降到 1 次图发射 + 几次张量拷贝。
实测（5070 Ti，28 层 talker 单步）：38.4 ms → **4.55 ms（8.4×）**。

关键改造：
1. `DynamicCache` → `StaticCache`：KV 缓冲地址/形状固定，才可被图捕获（transformers 的
   `StaticLayer` 内部就是原地 `index_copy_`，且 lazy 初始化用 `torch.zeros`，不会留脏数据）；
2. 模型内部 `create_causal_mask(...)` 每步新建 mask（形状/内容随步变，不可捕获）→ 换成
   **预分配 mask 缓冲**，每步只把新列置为可见；
3. `cache_position` / `position_ids` / 输入 embedding 全部走固定缓冲，每步 `copy_` 进去；
4. 主码在图外采样。子码可在整帧图内采样，使用 PyTorch 默认 CUDA 生成器随 replay 推进随机序列；
5. 图按批大小缓存，一次捕获反复使用；普通（非图）路径仍是回退方案。

## 边界
只接管 `talker.generate(...)`（真正逐帧的部分）。文本/参考音频的 embedding 构造、音色 prompt、
codec 解码仍走官方实现，避免复刻官方预填充逻辑。任何异常都会自动回退官方路径。
"""

from __future__ import annotations

import logging
import os
import time
from typing import Any

import torch

from . import performance, refill_windows
from .vram_budget import reserve_bytes
from transformers.cache_utils import StaticCache
from .graph_tiers import KV_TIERS, LanePositions, planned_prefixes, select_capacity

import qwen_tts.core.models.modeling_qwen3_tts as _qwen

__all__ = [
    "GraphTalker",
    "GraphBudgetExceeded",
    "install",
    "uninstall",
    "graph_enabled",
    "MAX_CACHE_LEN",
]

MAX_CACHE_LEN = int(os.environ.get("NOVEL_TTS_GRAPH_CACHE", "2048"))


class GraphBudgetExceeded(RuntimeError):
    """显存/预算不够再捕获一张图：调用方直接回退官方路径，不要硬捕获。"""


class GraphAdmissionExceeded(GraphBudgetExceeded):
    """A known capacity check rejected this request before real generation."""
    pre_generation_admission = True


class GraphIncompleteError(GraphBudgetExceeded):
    """A generated lane reached the hard limit without a genuine EOS."""
    def __init__(self, indices, limit):
        self.indices = tuple(int(i) for i in indices)
        self.limit = int(limit)
        super().__init__(f"CUDA Graph ended without EOS at {limit} frames; input indices {self.indices}")


class OfficialGenerationIncompleteError(RuntimeError):
    """Official path also reached its hard cap without EOS."""
    def __init__(self, indices, limit):
        self.indices = tuple(int(i) for i in indices)
        self.limit = int(limit)
        super().__init__(f"Official TTS ended without EOS at {limit} frames; input indices {self.indices}")


def default_max_graphs() -> int:
    """保留多少张（批大小, cache 档位）图。

    阅读器会按 2/3/6 句分组，批 12 的长文又用另一档；只留 3 张会互相驱逐，
    下一次请求重新捕获（0.5–2 s，且 empty_cache 会抖）。16 GB 卡留 8 张，
    8 GB 卡留 4 张，单张图的实际 KV 占用见 `MAX_FRAMES_TOTAL` 附近说明。
    """
    raw = (os.environ.get("NOVEL_TTS_GRAPH_MAX_GRAPHS") or "").strip()
    if raw:
        try:
            return max(1, int(raw))
        except ValueError:
            pass
    try:
        if torch.cuda.is_available():
            vram = torch.cuda.get_device_properties(0).total_memory / (1024**3)
            return 8 if vram >= 14 else 4
    except Exception:
        pass
    return 4


def default_max_frames_total() -> int:
    """一张图最多占多少"批×帧"份额。

    批 6 时旧的 6000 预算会刚好卡住；批 8/12 会静默回退官方路径（慢 5～10 倍）。
    这里按显存自动给预算：16 GB 卡放得下批 12 的 768 档（约 1.3 GB KV），
    8 GB 卡仍然保守，避免 OOM。`NOVEL_TTS_GRAPH_MAX_FRAMES` 可强制覆盖。
    """
    raw = (os.environ.get("NOVEL_TTS_GRAPH_MAX_FRAMES") or "").strip()
    if raw:
        try:
            return max(1024, int(raw))
        except ValueError:
            pass
    try:
        if torch.cuda.is_available():
            vram = torch.cuda.get_device_properties(0).total_memory / (1024**3)
            if vram >= 24:
                return 48000
            if vram >= 14:
                return 40000
            if vram >= 10:
                return 24000
            return 12000
    except Exception:
        pass
    return 6000


def default_max_graph_bytes() -> int:
    """所有 CUDA Graph 的 KV + 捕获私有池合计最多占多少字节。

    旧版只限制「张数」（16 GB 卡 8 张），可每张 = 批 × 档位 × 112 KiB/帧：
    批 12 + 768 档一张就约 1 GB，8 张能把 16 GB 卡吃到 OOM。这里改成按字节
    给预算，超出按 LRU 驱逐；`NOVEL_TTS_GRAPH_MAX_BYTES` 可覆盖。
    """
    raw = (os.environ.get("NOVEL_TTS_GRAPH_MAX_BYTES") or "").strip()
    if raw:
        try:
            return max(256 * 1024**2, int(float(raw)))
        except ValueError:
            pass
    try:
        if torch.cuda.is_available():
            total = torch.cuda.get_device_properties(0).total_memory
            if total >= 14 * 1024**3:
                # 只加载一套模型（预置音色不会加载 Base）时，16 GB 卡可以留 5 GB 级
                # 给 batch 32 的 KV 图；Base + CustomVoice 同时常驻时也仍在 16 GB 内。
                return int(min(6.0 * 1024**3, total * 0.34))
            if total >= 10 * 1024**3:
                return int(min(4.0 * 1024**3, total * 0.28))
            return int(max(1.5 * 1024**3, min(4.0 * 1024**3, total * 0.22)))
    except Exception:
        pass
    return int(1.5 * 1024**3)


# ---------------------------------------------------------------- mask 补丁

_ORIG_CREATE_CAUSAL_MASK = _qwen.create_causal_mask
_MASK_HOLDER: dict[str, Any] = {"mask": None}


def _create_causal_mask_proxy(*args, **kwargs):
    """解码步直接返回预分配 mask；其余情况（prefill / 其它模型）走官方实现。"""
    buf = _MASK_HOLDER["mask"]
    if buf is not None:
        return buf
    return _ORIG_CREATE_CAUSAL_MASK(*args, **kwargs)


def _install_mask_patch() -> None:
    if getattr(_qwen.create_causal_mask, "__name__", "") != "_create_causal_mask_proxy":
        _qwen.create_causal_mask = _create_causal_mask_proxy


def _uninstall_mask_patch() -> None:
    _MASK_HOLDER["mask"] = None
    _qwen.create_causal_mask = _ORIG_CREATE_CAUSAL_MASK


# ---------------------------------------------------------------- 采样

def _apply_repetition_penalty(
    x: torch.Tensor,
    history: torch.Tensor | None,
    penalty: float,
) -> torch.Tensor:
    """与 HF RepetitionPenaltyLogitsProcessor 对齐：对已生成 token 的 logits 施加惩罚。

    history: (B, T) 的已生成 code0 token 或 (B, V) 的布尔掩码；同一 token 只惩罚一次。
    """
    if history is None or penalty <= 1.000001:
        return x
    original_shape = x.shape
    if x.dim() == 3:
        x = x.reshape(x.shape[0], -1, x.shape[-1])[:, -1]
    if history.dtype == torch.bool:
        mask = history
    else:
        mask = torch.zeros_like(x, dtype=torch.bool)
        mask.scatter_(1, history, True)
    out = torch.where(mask, torch.where(x > 0, x / penalty, x * penalty), x)
    if len(original_shape) == 3:
        out = out.reshape(original_shape[0], 1, original_shape[-1])
    return out


def _sample(logits: torch.Tensor, do_sample: bool, top_k: float | None, top_p: float | None,
            temperature: float | None, repetition_penalty: float = 1.0,
            history: torch.Tensor | None = None) -> torch.Tensor:
    """logits (B,1,V) → token (B,1)。与 HF 的 top-k/top-p/温度采样语义一致。"""
    batch = logits.shape[0]
    x = logits.reshape(batch, -1, logits.shape[-1])[:, -1] if logits.dim() == 3 else logits
    if not do_sample:
        return x.argmax(dim=-1, keepdim=True)
    x = _apply_repetition_penalty(x, history, float(repetition_penalty or 1.0))
    t = float(temperature if temperature is not None else 1.0)
    if t > 0 and abs(t - 1.0) > 1e-6:
        x = x / t
    k = int(top_k or 0)
    if 0 < k < x.shape[-1]:
        kth = torch.topk(x, k, dim=-1).values[..., -1, None]
        x = x.masked_fill(x < kth, float("-inf"))
    p = float(top_p if top_p is not None else 1.0)
    if 0.0 < p < 1.0:
        sorted_x, order = torch.sort(x, dim=-1, descending=True)
        probs = sorted_x.softmax(dim=-1)
        cum = probs.cumsum(dim=-1)
        remove = (cum - probs) > p            # 与 HF 一致：保留第一个越过 p 的 token
        sorted_x = sorted_x.masked_fill(remove, float("-inf"))
        x = torch.full_like(x, float("-inf")).scatter_(-1, order, sorted_x)
    probs = x.softmax(dim=-1)
    return torch.multinomial(probs, 1)


# ---------------------------------------------------------------- talker 单帧图

class _TalkerCache(StaticCache):
    """写入完整静态缓存。仅捕获短图时限制返回给注意力层的可见长度。"""
    prefix = None
    positions = None

    def update(self, *args, **kwargs):
        if self.positions is not None:
            keys, values, index = args[:3]
            layer = self.layers[index]
            k, v = layer.keys, layer.values
            offsets = self.positions.view(-1, 1, 1, 1).expand_as(keys)
            k.scatter_(2, offsets, keys)
            v.scatter_(2, offsets, values)
        else:
            k, v = super().update(*args, **kwargs)
        if self.prefix is None:
            return k, v
        return k[..., :self.prefix, :], v[..., :self.prefix, :]


_PREFIX = KV_TIERS[0]  # compatibility name for the smallest tier
_EXTRA_GRAPH_RESERVE = 192 * 1024**2


class _TalkerGraph:
    """28 层 talker 的"单帧"前向（含 codec_head），整图一次 launch。"""

    def __init__(self, talker, batch: int, max_len: int, dtype: torch.dtype):
        self.talker = talker
        self.model = talker.model
        cfg = self.model.config
        self.device = next(self.model.parameters()).device
        self.batch, self.max_len = batch, max_len
        self.lane_graphs = {}
        self.prefix_graphs = {}
        self.short_graph = None  # compatibility alias of 256; no separate KV
        self.last_replay_capacity = max_len
        self.cache = _TalkerCache(config=cfg, max_batch_size=batch, max_cache_len=max_len,
                                 device=self.device, dtype=dtype)
        self.cache.early_initialization(batch, cfg.num_key_value_heads, cfg.head_dim, dtype, self.device)
        self.mask = torch.zeros(batch, 1, 1, max_len, dtype=torch.bool, device=self.device)
        self.emb = torch.zeros(batch, 1, cfg.hidden_size, dtype=dtype, device=self.device)
        self.pos = torch.zeros(3, batch, 1, dtype=torch.long, device=self.device)
        self.cpos = torch.zeros(1, dtype=torch.long, device=self.device)
        self.out_hidden = torch.zeros(batch, 1, cfg.hidden_size, dtype=dtype, device=self.device)
        self.out_logits = torch.zeros(batch, 1, cfg.vocab_size, dtype=dtype, device=self.device)
        self.graph: torch.cuda.CUDAGraph | None = None
        self._compiled = None
        self.rope_deltas: torch.Tensor | None = None

    # ---- prefill：官方前向，把 prompt 写进静态 cache ----
    def prefill(self, inputs_embeds: torch.Tensor, attention_mask: torch.Tensor) -> torch.Tensor:
        length = inputs_embeds.shape[1]
        position_ids, rope_deltas = self.talker.get_rope_index(attention_mask)
        delta0 = (1 - attention_mask).sum(dim=-1, keepdim=True)
        self.rope_deltas = (rope_deltas - delta0).to(self.device)
        # 预填充要用官方 mask 逻辑（因果 + 左 padding），不能走静态 mask
        _MASK_HOLDER["mask"] = None
        try:
            out = self.model(
                inputs_embeds=inputs_embeds,
                attention_mask=attention_mask,
                position_ids=position_ids,
                past_key_values=self.cache,
                cache_position=torch.arange(length, device=self.device),
                use_cache=True,
            )
        finally:
            _MASK_HOLDER["mask"] = self.mask
        # 解码 mask：0..L-1 只放开真实 token（左 padding 屏蔽），之后每步放开一列
        self.mask.zero_()
        self.mask[:, 0, 0, :length] = attention_mask.bool()
        return out.last_hidden_state

    def prefill_ready(self, inputs_embeds, attention_mask, scratch=None):
        """Prefill a bounded next pack without touching any live slot or graph buffer."""
        length = inputs_embeds.shape[1]
        cfg = self.model.config
        if scratch is None:
            scratch = _TalkerCache(config=cfg, max_batch_size=self.batch, max_cache_len=length,
                                  device=self.device, dtype=inputs_embeds.dtype)
            scratch.early_initialization(self.batch, cfg.num_key_value_heads, cfg.head_dim,
                                         inputs_embeds.dtype, self.device)
        pos, rope = self.talker.get_rope_index(attention_mask)
        delta = (rope - (1 - attention_mask).sum(dim=-1, keepdim=True)).to(self.device)
        prior_mask = _MASK_HOLDER["mask"]
        _MASK_HOLDER["mask"] = None
        try:
            out = self.model(inputs_embeds=inputs_embeds, attention_mask=attention_mask,
                             position_ids=pos, past_key_values=scratch,
                             cache_position=torch.arange(length, device=self.device), use_cache=True)
        finally:
            _MASK_HOLDER["mask"] = prior_mask
        return scratch, out.last_hidden_state[:, -1:].clone(), delta

    def _run(self) -> None:
        out = self.model(
            inputs_embeds=self.emb,
            attention_mask=None,
            position_ids=self.pos,
            past_key_values=self.cache,
            cache_position=self.cpos,
            use_cache=True,
        )
        hidden = out.last_hidden_state
        self.out_hidden.copy_(hidden)
        self.out_logits.copy_(self.talker.codec_head(hidden))

    def capture(self) -> None:
        try:
            self.graph = self._capture()
        except BaseException:
            # 捕获失败后不能把半成品图留给下一次 replay；调用方会停用图路径
            self.graph = None
            _MASK_HOLDER["mask"] = None
            raise

    def capture_lanes(self, capacities=None):
        # Every captured lane tier must reference the same position buffer, mask
        # and full KV cache. Add tiers only before prefill; never during decoding.
        if not hasattr(self, "positions"):
            self.positions = torch.zeros(self.batch, dtype=torch.long, device=self.device)
        self.cache.positions = self.positions
        try:
            for size in (capacities if capacities is not None else (self.max_len,)):
                if not 0 < size <= self.max_len or size in self.lane_graphs:
                    continue
                self.cache.prefix = size
                self.positions.fill_(size - 1)
                self.lane_graphs[size] = self._capture(size)
        finally:
            self.cache.positions = self.cache.prefix = None
            _MASK_HOLDER["mask"] = None

    def lane_step(self, frame, t, starts, short, *, active=None, max_position=None):
        self.emb.copy_(frame)
        self.positions.copy_(t - starts)
        # Inactive/expired lanes write a safe dummy position, never old t or an
        # out-of-capacity offset. Future refill restores prompt and clears mask.
        if active is not None:
            self.positions.masked_fill_(~active, 0)
        self.pos.copy_((self.rope_deltas + self.positions[:, None]).unsqueeze(0))
        self.mask[:, 0, 0].scatter_(1, self.positions[:, None], True)
        # max_position is a conservative CPU mirror from the refill checkpoint,
        # avoiding a per-frame CUDA .item() synchronization.
        size = select_capacity(t if max_position is None else max_position,
                               self.lane_graphs if short else (), self.max_len)
        self.last_replay_capacity = size
        self.lane_graphs[size].replay()
        return self.out_logits, self.out_hidden

    def capture_prefix(self, size=_PREFIX):
        if not 0 < size < self.max_len or size in self.prefix_graphs:
            return
        self.cache.prefix = size
        try:
            graph = self._capture(size)
            self.prefix_graphs[size] = graph
            if size == _PREFIX:
                self.short_graph = graph
        finally:
            self.cache.prefix = None
            _MASK_HOLDER["mask"] = None

    def _capture(self, size=None):
        size = size or self.max_len
        _install_mask_patch()
        _MASK_HOLDER["mask"] = self.mask[..., :size]
        # 捕获时的写入落在一个"草稿位"（最后一位），随后 prefill 会重写真实位置
        self.cpos.fill_(size - 1)
        self.mask.zero_()
        self.mask[:, 0, 0, size - 1] = True
        self.emb.zero_()
        self.pos.zero_()
        stream = torch.cuda.Stream()
        stream.wait_stream(torch.cuda.current_stream())
        with torch.cuda.stream(stream):
            for _ in range(3):
                self._run()
        torch.cuda.current_stream().wait_stream(stream)
        torch.cuda.synchronize()
        graph = torch.cuda.CUDAGraph()
        with torch.cuda.graph(graph):
            self._run()
        self.mask.zero_()
        return graph

    def step(self, inputs_embeds: torch.Tensor, t: int, short=False) -> tuple[torch.Tensor, torch.Tensor]:
        self.emb.copy_(inputs_embeds)
        if self.rope_deltas is not None:
            self.pos.copy_((self.rope_deltas + t).unsqueeze(0).expand(3, -1, -1))
        self.cpos.fill_(t)
        self.mask[:, 0, 0, t].fill_(True)
        full = getattr(self, "max_len", self.mask.shape[-1])
        prefixes = getattr(self, "prefix_graphs", {})
        if short and not prefixes and getattr(self, "short_graph", None) is not None:
            prefixes = {_PREFIX: self.short_graph}
        capacity = select_capacity(t, prefixes if short else (), full)
        graph = prefixes[capacity] if capacity < full else self.graph
        self.last_replay_capacity = capacity
        assert graph is not None
        graph.replay()
        return self.out_logits, self.out_hidden

    def step_eager(self, inputs_embeds: torch.Tensor, t: int) -> tuple[torch.Tensor, torch.Tensor]:
        """调试用：同样的静态缓冲，但走 eager（不带 graph）。"""
        self.emb.copy_(inputs_embeds)
        if self.rope_deltas is not None:
            self.pos.copy_((self.rope_deltas + t).unsqueeze(0).expand(3, -1, -1))
        self.cpos.fill_(t)
        self.mask[:, 0, 0, t].fill_(True)
        _MASK_HOLDER["mask"] = self.mask
        self._run()
        return self.out_logits, self.out_hidden

    # ---- torch.compile(mode="reduce-overhead") 版本：上游成熟路径 ----
    def _fn(self, emb: torch.Tensor, pos: torch.Tensor, cpos: torch.Tensor):
        out = self.model(
            inputs_embeds=emb,
            attention_mask=None,
            position_ids=pos,
            past_key_values=self.cache,
            cache_position=cpos,
            use_cache=True,
        )
        hidden = out.last_hidden_state
        return hidden, self.talker.codec_head(hidden)

    def build_compiled(self) -> None:
        _install_mask_patch()
        _MASK_HOLDER["mask"] = self.mask
        self.cpos.fill_(self.max_len - 1)
        self.mask.zero_()
        self.mask[:, 0, 0, self.max_len - 1] = True
        self._compiled = torch.compile(self._fn, mode="reduce-overhead", dynamic=False)

    def step_compiled(self, inputs_embeds: torch.Tensor, t: int) -> tuple[torch.Tensor, torch.Tensor]:
        self.cpos.fill_(t)
        self.mask[:, 0, 0, t].fill_(True)
        pos = (self.rope_deltas + t).unsqueeze(0).expand(3, -1, -1)
        torch.compiler.cudagraph_mark_step_begin()
        hidden, logits = self._compiled(inputs_embeds, pos, self.cpos)
        # cudagraph 的输出缓冲下一次 replay 会被覆盖，跨帧要用的那份必须 clone
        return logits, hidden.clone()


# ---------------------------------------------------------------- subtalker 单步图

class _SubtalkerGraph:
    """5 层 code_predictor 的"单步"前向（每帧 15 步）。"""

    def __init__(self, predictor, batch: int, max_len: int, dtype: torch.dtype):
        self.predictor = predictor
        self.model = predictor.model
        cfg = self.model.config
        self.device = next(self.model.parameters()).device
        self.batch, self.max_len = batch, max_len
        self.cache = StaticCache(config=cfg, max_batch_size=batch, max_cache_len=max_len,
                                 device=self.device, dtype=dtype)
        self.cache.early_initialization(batch, cfg.num_key_value_heads, cfg.head_dim, dtype, self.device)
        self.mask = torch.zeros(batch, 1, 1, max_len, dtype=torch.bool, device=self.device)
        self.mask_pre = torch.zeros(batch, 1, 2, max_len, dtype=torch.bool, device=self.device)
        self.emb = torch.zeros(batch, 1, cfg.hidden_size, dtype=dtype, device=self.device)
        self.cpos = torch.zeros(1, dtype=torch.long, device=self.device)
        self.out_hidden = torch.zeros(batch, 1, cfg.hidden_size, dtype=dtype, device=self.device)
        self.graph: torch.cuda.CUDAGraph | None = None
        self._compiled = None

        self.frame_graph = None
        self.frame_key = None
        self.frame_failed = False

    def _frame(self, key):
        groups, *sampling = key
        tables = self.predictor.get_input_embeddings()
        h = self.prefill(torch.cat([self.frame_past, self.frame_first], dim=1))
        codes = [self.frame_code]
        embeddings = [self.frame_first]
        for i in range(groups - 1):
            token = _sample(self.predictor.lm_head[i](h[:, -1:]), *sampling)
            codes.append(token)
            emb = tables[i](token)
            embeddings.append(emb)
            if i < groups - 2:
                # 直接捕获前向，不能在捕获期间嵌套 replay 单步图。
                self.emb.copy_(emb)
                self.cpos.fill_(i + 2)
                self.mask[:, 0, 0, i + 2].fill_(True)
                self._run()
                h = self.out_hidden
        return torch.cat(codes, dim=1), torch.cat(embeddings, dim=1).sum(dim=1, keepdim=True)

    def capture_frame(self, template, key):
        self.frame_past = torch.zeros_like(template)
        self.frame_first = torch.zeros_like(template)
        self.frame_code = torch.zeros((self.batch, 1), dtype=torch.long, device=self.device)
        stream = torch.cuda.Stream(device=self.device)
        stream.wait_stream(torch.cuda.current_stream())
        # 预热会采样，不能改变真实合成的随机数序列。
        with torch.random.fork_rng(devices=[self.device]), torch.cuda.stream(stream):
            for _ in range(2):
                self._frame(key)
            stream.synchronize()
            graph = torch.cuda.CUDAGraph()
            with torch.cuda.graph(graph, stream=stream):
                self.frame_outputs = self._frame(key)
        torch.cuda.current_stream().wait_stream(stream)
        self.frame_graph = graph
        self.frame_key = key

    def replay_frame(self, past, first, code):
        self.frame_past.copy_(past)
        self.frame_first.copy_(first)
        self.frame_code.copy_(code)
        self.frame_graph.replay()
        codes, embedding = self.frame_outputs
        # records 保留整段历史。下一次 replay 会覆盖图的输出缓冲区。
        return codes.clone(), embedding

    def prefill(self, inputs_embeds: torch.Tensor) -> torch.Tensor:
        """2 个 token（上一个 talker hidden + 当前 codec0 embedding）。"""
        self.mask_pre.zero_()
        self.mask_pre[:, 0, 0, 0] = True
        self.mask_pre[:, 0, 1, :2] = True
        out = self.model(
            inputs_embeds=inputs_embeds,
            attention_mask={"full_attention": self.mask_pre},
            position_ids=None,
            past_key_values=self.cache,
            cache_position=torch.arange(inputs_embeds.shape[1], device=self.device),
            use_cache=True,
        )
        self.mask.zero_()
        self.mask[:, 0, 0, :2] = True
        return out.last_hidden_state

    def _run(self) -> None:
        out = self.model(
            inputs_embeds=self.emb,
            attention_mask={"full_attention": self.mask},
            position_ids=None,
            past_key_values=self.cache,
            cache_position=self.cpos,
            use_cache=True,
        )
        self.out_hidden.copy_(out.last_hidden_state)

    def capture(self) -> None:
        try:
            self._capture()
        except BaseException:
            self.graph = None
            raise

    def _capture(self) -> None:
        self.cpos.fill_(self.max_len - 1)
        self.mask.zero_()
        self.mask[:, 0, 0, self.max_len - 1] = True
        self.emb.zero_()
        stream = torch.cuda.Stream()
        stream.wait_stream(torch.cuda.current_stream())
        with torch.cuda.stream(stream):
            for _ in range(3):
                self._run()
        torch.cuda.current_stream().wait_stream(stream)
        torch.cuda.synchronize()
        graph = torch.cuda.CUDAGraph()
        with torch.cuda.graph(graph):
            self._run()
        self.graph = graph
        self.mask.zero_()

    def step(self, inputs_embeds: torch.Tensor, t: int) -> torch.Tensor:
        self.emb.copy_(inputs_embeds)
        self.cpos.fill_(t)
        self.mask[:, 0, 0, t].fill_(True)
        assert self.graph is not None
        self.graph.replay()
        return self.out_hidden

    # ---- torch.compile 版本 ----
    def _fn(self, emb: torch.Tensor, cpos: torch.Tensor):
        out = self.model(
            inputs_embeds=emb,
            attention_mask={"full_attention": self.mask},
            position_ids=None,
            past_key_values=self.cache,
            cache_position=cpos,
            use_cache=True,
        )
        return out.last_hidden_state

    def build_compiled(self) -> None:
        self.cpos.fill_(self.max_len - 1)
        self.mask.zero_()
        self.mask[:, 0, 0, self.max_len - 1] = True
        self._compiled = torch.compile(self._fn, mode="reduce-overhead", dynamic=False)

    def step_compiled(self, inputs_embeds: torch.Tensor, t: int) -> torch.Tensor:
        self.cpos.fill_(t)
        self.mask[:, 0, 0, t].fill_(True)
        torch.compiler.cudagraph_mark_step_begin()
        return self._compiled(inputs_embeds, self.cpos)


# ---------------------------------------------------------------- 结果壳

class _Result:
    """伪装成 HF generate 的返回值：父类只用 `.hidden_states`。"""

    def __init__(self, hidden_states: tuple):
        self.hidden_states = hidden_states


# ---------------------------------------------------------------- 编排

def _refill_eos_interval() -> int:
    try:
        value = int(os.environ.get("NOVEL_TTS_REFILL_EOS_INTERVAL", "4"))
        return value if value in (2, 4, 8) else 4
    except ValueError:
        return 4


def _kv_estimate(lengths, prompt_counts, tier_frames, batch, real_count):
    """Approximate useful context work, not SM or memory-bandwidth utilization."""
    capacity = int(batch) * sum(int(tier) * int(steps) for tier, steps in tier_frames.items())
    slots = int(batch) * sum(int(steps) for steps in tier_frames.values())
    if not slots:
        return dict(kv_context_tokens=0, kv_capacity_tokens=0,
                    kv_valid_audio_frames=0, kv_slot_frames=0)
    pairs = list(zip(lengths[:real_count], prompt_counts[:real_count]))
    useful = sum(int(n) for n, _ in pairs)
    context = sum(int(n) * int(p) + int(n) * (int(n) + 1) // 2 for n, p in pairs)
    return dict(kv_context_tokens=context, kv_capacity_tokens=capacity,
                kv_valid_audio_frames=useful, kv_slot_frames=slots)


class _Refill:
    """A bounded ready pack and explicit sentence ownership per physical lane.

    The remaining queue can span any number of full packs; only one pack has
    prefilled K/V in a separate prompt-sized scratch allocation. The active KV
    stays untouched until a finished lane is replaced.
    """
    def __init__(self, tg, embeds, mask, limit, *, trailing=None, scratch_ready=False, monitor=False):
        self.width = tg.batch if scratch_ready else mask.shape[0]
        self.length = int(mask.shape[1])
        self.limit = limit
        self.total_pending = int(mask.shape[0])
        if self.total_pending < 1:
            raise ValueError("pending queue must contain at least one sentence")
        self.starts = [(i, 0) for i in range(self.width)]
        self.ends = [None] * self.width
        self.incomplete = []
        self.owner = list(range(self.width))
        self.ages = torch.zeros(self.width, dtype=torch.long, device=mask.device)
        self.eos_ends = torch.full_like(self.ages, -1)
        self.lane_positions = LanePositions(self.width, self.length, self.limit)
        self.next = 0
        self.eos_sync_ms = 0.0
        self.eos_finalize_checks = 0
        self.wait_frames = 0
        self.wait_max_frames = 0
        self.ready_start = 0
        self.ready_end = 0
        self.pending_embeds, self.pending_mask = embeds, mask
        self.pending_trailing = trailing
        self.scratch_enabled = scratch_ready
        self.scratch = None
        self.monitor = monitor
        self.prefill_events = []
        self.prefill_wall_ms = 0.0
        self.prefill_count = 0
        self._prepare_next(tg)

    @performance.engine_stage("prefill_ready")
    def _prepare_next(self, tg):
        start = self.next
        end = min(start + self.width, self.total_pending)
        if end <= start:
            return
        embeds = self.pending_embeds[start:end]
        mask = self.pending_mask[start:end]
        # Last ready pack may be ragged. Duplicate its final prompt only for
        # the physical scratch prefill; never assign or return a dummy sentence.
        pad = self.width - (end - start)
        if pad:
            if not self.scratch_enabled:
                raise RuntimeError("ragged ready pack requires isolated scratch")
            embeds = torch.cat((embeds, embeds[-1:].expand(pad, *embeds.shape[1:])), dim=0)
            mask = torch.cat((mask, mask[-1:].expand(pad, *mask.shape[1:])), dim=0)
        self.prefill_count += 1
        tick = time.perf_counter() if self.monitor else None
        event = None
        if self.monitor:
            event = (torch.cuda.Event(enable_timing=True), torch.cuda.Event(enable_timing=True))
            event[0].record()
        if self.scratch_enabled:
            self.scratch, self.hidden, self.delta = tg.prefill_ready(embeds, mask, self.scratch)
            self.sources = [(dst, src[:, :, :self.length])
                            for live, ready in zip(tg.cache.layers, self.scratch.layers)
                            for dst, src in ((live.keys, ready.keys), (live.values, ready.values))]
        else:
            # Compatibility for one pending pack in CPU/mock tests only.
            if start:
                raise RuntimeError("multiple ready packs require isolated scratch prefill")
            self.hidden = tg.prefill(embeds, mask)[:, -1:].clone()
            self.delta = tg.rope_deltas.clone()
            self.sources = [(buf, buf[:, :, :self.length].clone())
                            for layer in tg.cache.layers for buf in (layer.keys, layer.values)]
        self.logits = tg.talker.codec_head(self.hidden)
        if event is not None:
            event[1].record()
            self.prefill_events.append(event)
            self.prefill_wall_ms += (time.perf_counter() - tick) * 1000
        self.mask = mask.bool()
        self.ready_trailing = (self.pending_trailing[start:end]
                               if self.pending_trailing is not None else None)
        self.ready_start, self.ready_end = start, end

    def trailing_for_frame(self, frame, current, pad):
        # Non-streaming currently has one trailing text token; use the correct
        # local generated frame even if future streaming supplies more.
        width = current.shape[1]
        if width <= 0:
            return pad
        local = frame - self.ages
        idx = local.clamp(min=0, max=width-1).view(-1,1,1).expand(-1,1,current.shape[-1])
        value = current.gather(1, idx)
        return torch.where((local < width).view(-1,1,1), value, pad)

    def note_eos(self, eos, frame):
        # The exact EOS frame is one-based. Never accept a dummy token
        # produced during the interval after a lane reached its hard limit.
        valid = (frame > self.ages) & (frame <= self.ages + self.limit)
        self.eos_ends.copy_(torch.where(eos & valid & self.eos_ends.lt(0), frame, self.eos_ends))

    def _close(self, row, frame, eos_end=-1):
        assignment = self.owner[row]
        if self.ends[assignment] is None:
            start = self.starts[assignment][1]
            natural = start < eos_end <= start + self.limit
            self.ends[assignment] = min(eos_end if natural else frame, start + self.limit)
            if not natural:
                self.incomplete.append(assignment)

    def advance(self, tg, frames, finished, logits, hidden, history, current_trailing=None):
        expired = finished | (self.ages + self.limit <= frames)
        # One transfer per checkpoint: EOS end and expiration, without extra synchronization.
        tick = time.perf_counter()
        expired_host, ends_host = torch.stack((expired.long(), self.eos_ends)).tolist()
        self.eos_sync_ms += (time.perf_counter() - tick) * 1000
        for row, done in enumerate(expired_host):
            if done:
                self._close(row, frames, ends_host[row])
        rows = [i for i, done in enumerate(expired_host) if done][:self.total_pending - self.next]
        self.lane_positions.checkpoint(expired_host, rows, frames)
        finished.logical_or_(expired)
        if not rows:
            return self.next == self.total_pending and all(expired_host)
        while rows:
            if self.next == self.ready_end:
                self._prepare_next(tg)
            take = min(len(rows), self.ready_end - self.next)
            selected, rows = rows[:take], rows[take:]
            ids = torch.tensor(selected, device=finished.device)
            offset = self.next - self.ready_start
            src = slice(offset, offset + take)
            for row in selected:
                # Only count idle frames for actual replacements, not the final queue tail.
                wait = frames - self.ends[self.owner[row]]
                self.wait_frames += wait
                self.wait_max_frames = max(self.wait_max_frames, wait)
                self.owner[row] = len(self.starts)
                self.starts.append((row, frames))
                self.ends.append(None)
            self.next += take
            for buf, prefix in self.sources:
                buf[:, :, :self.length].index_copy_(0, ids, prefix[src])
            tg.mask.index_fill_(0, ids, False)
            tg.mask[:, 0, 0, :self.length].index_copy_(0, ids, self.mask[src])
            tg.rope_deltas.index_copy_(0, ids, self.delta[src])
            logits.index_copy_(0, ids, self.logits[src])
            hidden.index_copy_(0, ids, self.hidden[src])
            if current_trailing is not None and self.ready_trailing is not None:
                current_trailing.index_copy_(0, ids, self.ready_trailing[src])
            if history is not None:
                history.index_fill_(0, ids, False)
            finished.index_fill_(0, ids, False)
            self.ages.index_fill_(0, ids, frames)
            self.eos_ends.index_fill_(0, ids, -1)
        return False

    def finalize(self, frames):
        # Successful final checkpoint already closed every sentence; no redundant D2H.
        if any(end is None for end in self.ends):
            tick = time.perf_counter()
            ends = self.eos_ends.tolist()
            self.eos_sync_ms += (time.perf_counter() - tick) * 1000
            self.eos_finalize_checks += 1
            for row, end in enumerate(ends):
                self._close(row, frames, end)
        if self.next != self.total_pending:
            raise RuntimeError("连续补位队列未处理完，不能将部分结果标为成功")

    def collect(self, values, padding):
        stack = torch.stack(values, dim=1)
        return torch.nn.utils.rnn.pad_sequence(
            [stack[row, start:(self.ends[i] if self.ends[i] is not None else start + self.limit)]
             for i, (row, start) in enumerate(self.starts)],
            batch_first=True, padding_value=padding)


class GraphTalker:
    """用 CUDA Graph 接管 talker 的逐帧解码；接口与 `talker.generate(...)` 等价。"""

    #: cache 长度按"够用就好"分档，档越小越省显存、也越接近官方路径的数值
    BUCKETS = (128, 192, 256, 384, 512, 768, 1024, 1536, 2048)
    # 28 层 × 8 KV 头 × 128 dim × 2(K/V) × 2B ≈ 112 KB/帧/条
    def __init__(self, talker, max_cache_len: int = MAX_CACHE_LEN):
        self.talker = talker
        self.backend = _choose_backend()
        self.max_cache_len = int(max_cache_len)
        self.max_frames_total = default_max_frames_total()
        self.max_graphs = default_max_graphs()
        self.dtype = next(talker.parameters()).dtype
        cfg = talker.model.config
        # 每帧每条的 KV 字节数（28 层 × 8 KV 头 × 128 dim × 2(K/V) × bf16 = 112 KiB）
        self.kv_bytes_per_frame = int(
            cfg.num_hidden_layers
            * cfg.num_key_value_heads
            * cfg.head_dim
            * 2
            * (torch.finfo(self.dtype).bits // 8)
        )
        self.max_graph_bytes = default_max_graph_bytes()
        self._talker_graphs: dict[tuple[int, int], _TalkerGraph] = {}
        self._sub_graphs: dict[int, _SubtalkerGraph] = {}
        self._last_used: dict[tuple[int, int], int] = {}
        self._use_tick = 0
        self._disabled = False
        self.last_error: str | None = None
        self.capture_count = 0

    # -- 图管理 --------------------------------------------------------
    def _bucket(self, need: int, batch: int = 1) -> int:
        # 可选：给大 batch 设一个最低 KV 档位（默认关闭），档位越少缓存越省，
        # 但短句也要按更大的 cache 长度算注意力，实测默认关闭最快。
        try:
            large_batch = max(1, int(os.environ.get("NOVEL_TTS_GRAPH_LARGE_BATCH", "16")))
            min_bucket = max(0, int(os.environ.get("NOVEL_TTS_GRAPH_LARGE_BATCH_BUCKET", "0")))
        except ValueError:
            large_batch, min_bucket = 16, 0
        if batch >= large_batch and min_bucket and batch * min_bucket <= self.max_frames_total:
            need = max(need, min_bucket)
        for b in self.BUCKETS:
            if b > self.max_cache_len:
                return 0
            if b >= need:
                if batch * b > self.max_frames_total:
                    return 0
                return b
        return 0

    def graph_bytes(self, batch: int, max_len: int) -> int:
        """一张图的估算占用：KV + 捕获私有池余量。"""
        return batch * max_len * self.kv_bytes_per_frame + 192 * 1024**2

    def _stable_bucket(self, batch: int) -> int:
        """每个批大小固定用一档最大的 cache 长度，不再按句子长短切多个档位。

        同一个 (batch, bucket) 只捕获一次、之后一直复用。这样服务生命周期内
        图的数量极少（引擎只会用 batch=1 与 batch=settings.batch_size 两种），
        不需要驱逐/销毁旧图——实测销毁 CUDA Graph 后再 replay 会触发
        access violation（torch 2.13 / CUDA 13 问题），直接让服务崩溃。
        """
        cap = self.max_frames_total // max(1, int(batch))
        best = 0
        for b in self.BUCKETS:
            if b > self.max_cache_len:
                break
            if b <= cap:
                best = b
        return best

    def total_graph_bytes(self) -> int:
        extra = sum(_EXTRA_GRAPH_RESERVE for sub in self._sub_graphs.values() if sub.frame_graph is not None)
        extra += sum(len(g.lane_graphs) * _EXTRA_GRAPH_RESERVE for g in self._talker_graphs.values())
        return extra + sum(self.graph_bytes(g.batch, g.max_len) +
                   len(getattr(g, "prefix_graphs", {})) * _EXTRA_GRAPH_RESERVE
                   for g in self._talker_graphs.values())

    def _forget(self, key: tuple[int, int]) -> None:
        self._talker_graphs.pop(key, None)
        self._last_used.pop(key, None)
        batch = key[0]
        # 同一批大小的 subtalker 图只有在没有 talker 图再用它时才释放
        if not any(k[0] == batch for k in self._talker_graphs):
            self._sub_graphs.pop(batch, None)

    def _evict_until_room(self, batch: int, bucket: int) -> None:
        """只为新图检查预算/显存；不再驱逐已缓存的图（见 _stable_bucket）。"""
        need = self.graph_bytes(batch, bucket)
        if (
            len(self._talker_graphs) + 1 > self.max_graphs
            or self.total_graph_bytes() + need > self.max_graph_bytes
        ):
            raise GraphAdmissionExceeded(
                f"CUDA Graph 缓存已满（{len(self._talker_graphs)} 张 / "
                f"{self.total_graph_bytes() // 1024**2} MiB），不再驱逐旧图"
            )
        margin = 256 * 1024**2  # 捕获期间的前向临时块
        free, total = torch.cuda.mem_get_info()
        floor = reserve_bytes(total)
        if free < need + margin + floor:
            raise GraphAdmissionExceeded(
                f"显存不足，跳过 CUDA Graph 捕获（需要 {need // 1024**2} MiB，"
                f"空闲 {free // 1024**2} MiB）"
            )

    def _graphs(self, batch: int, need: int) -> tuple[_TalkerGraph, _SubtalkerGraph]:
        if self._disabled:
            raise GraphAdmissionExceeded("CUDA Graph 已停用")
        bucket = self._stable_bucket(batch)
        if bucket == 0:
            raise GraphAdmissionExceeded(f"批 {batch} × {need} 帧超出图预算")
        if need > bucket:
            raise GraphAdmissionExceeded(
                f"批 {batch} 需要 {need} 帧，固定档位 {bucket} 放不下"
            )
        key = (batch, bucket)
        tg = self._talker_graphs.get(key)
        sg = self._sub_graphs.get(batch)
        if tg is not None and sg is not None:
            self._last_used[key] = self._use_tick
            self._use_tick += 1
            return tg, sg

        self._evict_until_room(batch, bucket)
        try:
            if sg is None:
                sg = _SubtalkerGraph(self.talker.code_predictor, batch, 32, self.dtype)
                if self.backend == "inductor":
                    sg.build_compiled()
                else:
                    sg.capture()
                self._sub_graphs[batch] = sg
            tg = _TalkerGraph(self.talker, batch, bucket, self.dtype)
            if self.backend == "inductor":
                tg.build_compiled()
            else:
                tg.capture()
        except BaseException:
            # 半成品图不能留在缓存里；失败的捕获由调用方停用整条图路径
            self._sub_graphs.pop(batch, None)
            raise
        self._talker_graphs[key] = tg
        self._last_used[key] = self._use_tick
        self._use_tick += 1
        self.capture_count += 1
        return tg, sg

    def can_run(self, inputs_embeds: torch.Tensor, max_new_tokens: int) -> bool:
        if self._disabled:
            return False
        bucket = self._stable_bucket(int(inputs_embeds.shape[0]))
        if bucket == 0:
            return False
        need = int(inputs_embeds.shape[1]) + min(int(max_new_tokens), 512) + 4
        return need <= bucket

    # -- 主流程 --------------------------------------------------------
    @torch.no_grad()
    @performance.engine_stage("graph_setup", resume="vendor_extract")
    def generate(self, inputs_embeds, attention_mask, trailing_text_hidden, tts_pad_embed, **kwargs):
        batch = getattr(self, "refill_width", None) or int(inputs_embeds.shape[0])
        max_new = int(kwargs.get("max_new_tokens") or 256)
        length = int(inputs_embeds.shape[1])
        monitor = performance.enabled("graph_metrics")
        metrics_mask = attention_mask if monitor else None
        graph_capture_count = 0
        graph_capture_wall_ms = 0.0
        prior_capture_count = self.capture_count
        capture_tick = time.perf_counter() if monitor else None
        talkers, subs = self._graphs(batch, length + min(max_new, 512) + 4)
        if monitor and self.capture_count != prior_capture_count:
            graph_capture_count += self.capture_count - prior_capture_count
            graph_capture_wall_ms += (time.perf_counter() - capture_tick) * 1000

        def capture_timed(fn, *args):
            nonlocal graph_capture_count, graph_capture_wall_ms
            if not monitor:
                return fn(*args)
            tick = time.perf_counter()
            try:
                return fn(*args)
            finally:
                graph_capture_count += 1
                graph_capture_wall_ms += (time.perf_counter() - tick) * 1000
        # 图容量决定了这一条最多能生成多少帧；正常一句话远到不了（512 帧 = 42 s 音频）
        max_new = max(8, min(max_new, talkers.max_len - length - 2))

        do_sample = bool(kwargs.get("do_sample", True))
        top_k = kwargs.get("top_k", 50)
        top_p = kwargs.get("top_p", 1.0)
        temperature = kwargs.get("temperature", 0.9)
        repetition_penalty = float(kwargs.get("repetition_penalty", 1.05))
        sub_do_sample = bool(kwargs.get("subtalker_dosample", True))
        sub_top_k = kwargs.get("subtalker_top_k", 50)
        sub_top_p = kwargs.get("subtalker_top_p", 1.0)
        sub_temperature = kwargs.get("subtalker_temperature", 0.9)

        dev = talkers.device
        eos_id = int(getattr(self.talker.config, "codec_eos_token_id", 2150))
        n_groups = int(self.talker.config.num_code_groups)
        embed_in = self.talker.get_input_embeddings()
        cp = self.talker.code_predictor
        sub_tables = cp.get_input_embeddings()
        heads = cp.lm_head
        trailing_len = int(trailing_text_hidden.shape[1])
        use_sub = os.environ.get("NOVEL_TTS_GRAPH_SUB", "1") != "0"
        use_graph_talker = os.environ.get("NOVEL_TTS_GRAPH_TALKER", "1") != "0"

        short = (performance.enabled("short_kv") and use_graph_talker
                 and self.backend == "manual" and batch > 1)
        refill_enabled = bool(getattr(self, "refill_width", None))
        prefixes = planned_prefixes(talkers.max_len, length, max_new) if short else ()
        _, total = torch.cuda.mem_get_info()
        floor = reserve_bytes(total)
        # Pending refill prompts are copied once, not once per tier. Reserve room
        # for these clones and the configured safety floor before optional captures.
        refill_reserve = batch * length * self.kv_bytes_per_frame if refill_enabled else 0
        if refill_enabled:
            # A bounded logical window retains generated hidden states until
            # the vendor returns codes/hidden states in source order. Budget
            # the worst case (clones + stack + padded result + vendor concat),
            # not merely the next prompt-sized KV scratch.
            logical = int(inputs_embeds.shape[0])
            packs = (logical + batch - 1) // batch
            bound = packs * (max_new + _refill_eos_interval())
            hidden_bytes = talkers.emb.shape[-1] * talkers.emb.element_size()
            refill_reserve += (2 * batch * bound + 2 * logical * max_new) * hidden_bytes
        def extra_room():
            return (self.total_graph_bytes() + _EXTRA_GRAPH_RESERVE <= self.max_graph_bytes
                    and torch.cuda.mem_get_info()[0] >= _EXTRA_GRAPH_RESERVE + floor + refill_reserve)
        # The full lane graph is mandatory. Capture it before optional sub/tier
        # graphs; all lane graphs share this graph's KV and static buffers.
        if refill_enabled and talkers.max_len not in talkers.lane_graphs:
            if not extra_room():
                raise GraphAdmissionExceeded("连续补位完整图超出预算/显存安全线")
            capture_timed(talkers.capture_lanes, (talkers.max_len,))
        frame_key = (n_groups, sub_do_sample, sub_top_k, sub_top_p, sub_temperature)
        full_sub = (performance.enabled("full_sub") and use_sub and self.backend == "manual"
                    and batch > 1 and n_groups == 16 and not subs.frame_failed)
        if full_sub and subs.frame_graph is None:
            if extra_room():
                _MASK_HOLDER["mask"] = None
                try:
                    capture_timed(subs.capture_frame, talkers.emb, frame_key)
                except Exception:
                    subs.frame_failed = True
                    logging.getLogger(__name__).warning("SubTalker 整帧捕获失败，回退单步图", exc_info=True)
        # 每个批大小只保留一张整帧图，采样参数不符时沿用单步路径。
        full_sub = full_sub and subs.frame_graph is not None and subs.frame_key == frame_key
        # Prioritize the existing full-subtalker optimization over extra prefix graphs.
        # Never capture lazily in the middle of a live KV sequence.
        tier_graphs = talkers.lane_graphs if refill_enabled else talkers.prefix_graphs
        for capacity in prefixes:
            if capacity in tier_graphs:
                continue
            if not extra_room():
                break
            if refill_enabled:
                capture_timed(talkers.capture_lanes, (capacity,))
            else:
                capture_timed(talkers.capture_prefix, capacity)
        if torch.cuda.mem_get_info()[0] < floor + refill_reserve:
            raise GraphAdmissionExceeded("合成预填充超出显存安全线（含补位暂存区）")
        profile = os.environ.get("NOVEL_TTS_GRAPH_PROFILE", "0") == "1"
        acc = {"t_prefill": 0.0, "t_sample0": 0.0, "t_subpre": 0.0, "t_sub": 0.0, "t_asm": 0.0, "t_talk": 0.0, "frames": 0}
        p = (lambda: time.perf_counter()) if profile else None

        if profile:
            torch.cuda.synchronize(); c_pre = p()
        refill = None
        if refill_enabled:
            performance.count(refill_admitted=int(inputs_embeds.shape[0]))
            refill = _Refill(talkers, inputs_embeds[batch:], attention_mask[batch:], max_new,
                             trailing=trailing_text_hidden[batch:], scratch_ready=True, monitor=monitor)
            inputs_embeds, attention_mask = inputs_embeds[:batch], attention_mask[:batch]
            trailing_text_hidden = trailing_text_hidden[:batch].clone()
            hidden_steps = []
        performance.engine_mark("prefill_initial")
        initial_prefill_event = None
        initial_prefill_wall_ms = 0.0
        if monitor:
            initial_tick = time.perf_counter()
            initial_prefill_event = (torch.cuda.Event(enable_timing=True), torch.cuda.Event(enable_timing=True))
            initial_prefill_event[0].record()
        hidden = talkers.prefill(inputs_embeds, attention_mask)[:, -1:]   # (B,1,H)
        logits = self.talker.codec_head(hidden)
        if initial_prefill_event is not None:
            initial_prefill_event[1].record()
            initial_prefill_wall_ms = (time.perf_counter() - initial_tick) * 1000
        if profile:
            torch.cuda.synchronize(); acc["t_prefill"] += p() - c_pre
        past_hidden = hidden
        t = int(inputs_embeds.shape[1])                 # 下一个写入位置

        records: list[tuple] = [((hidden,), None)]      # 与 HF 一致：prefill 步骤 codec_ids=None
        self.last_codes = []
        code0_history: torch.Tensor | None = None
        real_count = getattr(self, "real_count", None) or batch
        finished = torch.zeros(batch, dtype=torch.bool, device=dev)
        active_rows = finished[:real_count]
        incremental = performance.enabled("incremental_penalty")
        penalize = do_sample and repetition_penalty > 1.000001
        adaptive = performance.enabled("adaptive_eos") and batch > 1
        check_interval = 8
        refill_interval = _refill_eos_interval() if refill else 0
        eos_checks = refill_checks = 0
        eos_sync_ms = 0.0
        eos_interval_checks = {}
        samples = []
        sample_tiers = []
        performance.engine_mark("autoregression")
        loop_start = time.perf_counter()
        frames = 0
        trace = getattr(self, "diagnostic_trace", None)
        max_loop_frames = (((1 + (refill.total_pending + batch - 1) // batch)
                            * (max_new + refill_interval)) if refill else max_new)
        all_done = False
        replay_tiers = {}
        tier_switches = tier_downgrades = 0
        previous_capacity = None
        try:
            while frames < max_loop_frames:
                if trace is not None:
                    trace(frames, refill, logits, past_hidden, finished)
                if refill:
                    hidden_steps.append(past_hidden.clone())
                if profile:
                    torch.cuda.synchronize(); c0 = p()
                events = None
                if monitor and frames % 16 == 7:
                    events = [torch.cuda.Event(enable_timing=True) for _ in range(5)]
                    samples.append(events)
                    events[0].record()
                code0 = _sample(
                    logits, do_sample, top_k, top_p, temperature,
                    repetition_penalty=repetition_penalty,
                    history=code0_history,
                )   # (B,1)
                if profile:
                    torch.cuda.synchronize(); c1 = p(); acc["t_sample0"] += c1 - c0
                if events:
                    events[1].record()
                last_id_hidden = embed_in(code0)                              # (B,1,H)

                # ---- subtalker：15 步 ----
                if full_sub:
                    codec_ids, frame_embed = subs.replay_frame(past_hidden, last_id_hidden, code0)
                    if profile:
                        torch.cuda.synchronize(); c3 = p(); acc["t_sub"] += c3 - c1
                elif use_sub:
                    h = subs.prefill(torch.cat([past_hidden, last_id_hidden], dim=1))
                    if profile:
                        torch.cuda.synchronize(); c2 = p(); acc["t_subpre"] += c2 - c1
                    codes = [code0]
                    hidden_list = [last_id_hidden]
                    st = 2
                    sub_step = subs.step_compiled if self.backend == "inductor" else subs.step
                    for g in range(1, n_groups):
                        lg = heads[g - 1](h[:, -1:])
                        tok = _sample(lg, sub_do_sample, sub_top_k, sub_top_p, sub_temperature)
                        codes.append(tok)
                        emb = sub_tables[g - 1](tok)
                        hidden_list.append(emb)
                        if g < n_groups - 1:
                            h = sub_step(emb, st)
                            st += 1
                    codec_ids = torch.cat(codes, dim=1)                   # (B,16)
                    if profile:
                        torch.cuda.synchronize(); c3 = p(); acc["t_sub"] += c3 - c2
                else:
                    # 调试用：退回官方 code_predictor.generate
                    out = cp.generate(
                        inputs_embeds=torch.cat([past_hidden, last_id_hidden], dim=1),
                        max_new_tokens=n_groups - 1,
                        do_sample=sub_do_sample, top_k=sub_top_k, top_p=sub_top_p,
                        temperature=sub_temperature, return_dict_in_generate=True,
                    )
                    codec_ids = torch.cat([code0, out.sequences], dim=1)
                    hidden_list = [last_id_hidden] + [
                        sub_tables[i](out.sequences[..., i:i + 1]) for i in range(n_groups - 1)
                    ]
                    if profile:
                        torch.cuda.synchronize(); c3 = p()

                # ---- 组装这一帧的输入 embedding ----
                if events:
                    events[2].record()
                if not full_sub:
                    frame_embed = torch.cat(hidden_list, dim=1).sum(dim=1, keepdim=True)
                if refill:
                    frame_embed = frame_embed + refill.trailing_for_frame(frames, trailing_text_hidden, tts_pad_embed)
                elif frames < trailing_len:
                    # 用切片而不是标量索引：批>1 时保持 (B,1,H)，避免广播成 (B,B,H)
                    frame_embed = frame_embed + trailing_text_hidden[:, frames:frames + 1]
                else:
                    frame_embed = frame_embed + tts_pad_embed
                if profile:
                    torch.cuda.synchronize(); c4 = p(); acc["t_asm"] += c4 - c3

                # ---- talker 一帧 ----
                if events:
                    events[3].record()
                if refill:
                    active = (~finished) & (frames - refill.ages < refill.limit)
                    logits, past_hidden = talkers.lane_step(
                        frame_embed, t, refill.ages, short, active=active,
                        max_position=refill.lane_positions.max_position(frames))
                elif not use_graph_talker:
                    logits, past_hidden = talkers.step_eager(frame_embed, t)
                elif self.backend == "inductor":
                    logits, past_hidden = talkers.step_compiled(frame_embed, t)
                else:
                    logits, past_hidden = talkers.step(frame_embed, t, short)
                if refill or (use_graph_talker and self.backend == "manual"):
                    capacity = talkers.last_replay_capacity
                    replay_tiers[capacity] = replay_tiers.get(capacity, 0) + 1
                    if previous_capacity is not None and capacity != previous_capacity:
                        tier_switches += 1
                        tier_downgrades += int(capacity < previous_capacity)
                    previous_capacity = capacity
                t += 1
                if profile:
                    torch.cuda.synchronize(); c5 = p(); acc["t_talk"] += c5 - c4
                if events:
                    events[4].record()
                    sample_tiers.append(talkers.last_replay_capacity
                                        if refill or (use_graph_talker and self.backend == "manual") else None)
                if not refill:
                    records.append(((past_hidden,), codec_ids))
                self.last_codes.append(codec_ids.detach())
                if penalize:
                    if incremental:
                        if code0_history is None:
                            code0_history = torch.zeros((batch, logits.shape[-1]), dtype=torch.bool, device=dev)
                        code0_history.scatter_(1, code0, True)
                    else:
                        code0_history = (code0.detach() if code0_history is None else
                                         torch.cat([code0_history, code0.detach()], dim=1))
                eos = code0.view(-1) == eos_id
                if refill:
                    eos = eos & active
                finished |= eos
                frames += 1
                if refill:
                    refill.note_eos(eos, frames)
                # 接近批末再缩短检查间隔，每个检查点只回读一个标量。
                if refill:
                    if frames % refill_interval == 0:
                        eos_checks += 1
                        refill_checks += 1
                        eos_interval_checks[refill_interval] = eos_interval_checks.get(refill_interval, 0) + 1
                        if refill.advance(talkers, frames, finished, logits, past_hidden,
                                          code0_history, trailing_text_hidden):
                            break
                elif frames % check_interval == 0:
                    eos_checks += 1
                    eos_interval_checks[check_interval] = eos_interval_checks.get(check_interval, 0) + 1
                    tick = time.perf_counter()
                    if adaptive:
                        done = int(active_rows.sum().item())
                    else:
                        done = real_count if bool(active_rows.all()) else 0
                    eos_sync_ms += (time.perf_counter() - tick) * 1000
                    if done == real_count:
                        all_done = True
                        break
                    if adaptive and done * 4 >= real_count * 3:
                        check_interval = 2
        finally:
            _MASK_HOLDER["mask"] = None
        performance.engine_mark("graph_result")
        if profile:
            self.timings = {
                k: (v * 1000 / max(1, frames))
                for k, v in acc.items()
                if k != "t_prefill"
            }
            self.timings["frames"] = frames
            self.timings["prefill_ms"] = acc["t_prefill"] * 1000
            self.timings["decode_total_ms"] = sum(
                v for k, v in acc.items() if k != "t_prefill"
            ) * 1000

        if refill:
            refill.finalize(frames)
            if refill.incomplete:
                performance.count(generation_cap_hits=len(refill.incomplete))
                if getattr(self, "_allow_partial_eos", False):
                    self._partial_missing = (tuple(sorted(refill.incomplete)), max_new)
                else:
                    raise GraphIncompleteError(sorted(refill.incomplete), max_new)
            packed = refill.collect(self.last_codes, eos_id)
            states = refill.collect([h.squeeze(1) for h in hidden_steps], 0)
            del hidden_steps
            records = [((states[:, :1],), None)]
            records.extend(((states[:, i:i+1],), packed[:, i-1]) for i in range(1, packed.shape[1]))
            records.append(((states[:, -1:],), packed[:, -1]))
        elif not all_done and not getattr(self, "_warmup_allow_truncation", False):
            # Only at a hard limit (never in the normal finished checkpoint).
            missing = (~active_rows).nonzero().flatten().tolist()
            if missing:
                performance.count(generation_cap_hits=len(missing))
                if getattr(self, "_allow_partial_eos", False):
                    self._partial_missing = (tuple(missing), max_new)
                else:
                    raise GraphIncompleteError(missing, max_new)
        if monitor and frames:
            try:
                # 批末一次回读，同时保证同一流上的计时事件已完成。
                tokens = (packed if refill else torch.stack(self.last_codes, dim=1))[:, :, 0]
                length_tensor = (tokens == eos_id).int().cumsum(1).eq(0).sum(1)
                # Reuse the existing end-of-run transfer; no extra per-frame event
                # or host/GPU synchronization for prompt padding statistics.
                lengths, prompt_counts = torch.stack(
                    (length_tensor, metrics_mask.long().sum(dim=1))).tolist()
                valid_count = len(lengths) if refill else min(real_count, len(lengths))
                kv = _kv_estimate(lengths, prompt_counts, replay_tiers, batch, valid_count)
                self.last_perf = dict(
                    batch=batch, frames=frames, lengths=lengths,
                    refilled=refill.next if refill else 0,
                    refill_logical_count=len(lengths) if refill else 0,
                    refill_prompt_min_tokens=min(prompt_counts) if refill else None,
                    refill_prompt_max_tokens=max(prompt_counts) if refill else None,
                    refill_tail_slot_frames=(sum(max(0, frames - refill.ends[i]) for i in refill.owner)
                                             if refill else 0),
                    eos_checks=eos_checks, refill_checks=refill_checks,
                    eos_sync_ms=eos_sync_ms + (refill.eos_sync_ms if refill else 0.0),
                    eos_interval_checks=eos_interval_checks,
                    refill_eos_interval=refill_interval,
                    eos_finalize_checks=refill.eos_finalize_checks if refill else 0,
                    refill_wait_frames=refill.wait_frames if refill else 0,
                    refill_wait_max_frames=refill.wait_max_frames if refill else 0,
                    full_sub=full_sub,
                    prefix_frames=sum(count for size, count in replay_tiers.items() if size < talkers.max_len),
                    kv_tier_frames=replay_tiers, kv_tier_switches=tier_switches,
                    kv_tier_downgrades=tier_downgrades,
                    loop_sec=time.perf_counter() - loop_start, event_samples=len(samples),
                    replayed=use_graph_talker and self.backend == "manual",
                    kv_real_count_known=bool(refill or getattr(self, "real_count", None) is not None),
                    initial_prefill_gpu_ms=initial_prefill_event[0].elapsed_time(initial_prefill_event[1]),
                    initial_prefill_wall_ms=initial_prefill_wall_ms,
                    ready_prefill_count=refill.prefill_count if refill else 0,
                    ready_prefill_gpu_ms=sum(a.elapsed_time(b) for a,b in refill.prefill_events) if refill else 0.0,
                    ready_prefill_wall_ms=refill.prefill_wall_ms if refill else 0.0,
                    graph_capture_count=graph_capture_count,
                    graph_capture_wall_ms=graph_capture_wall_ms,
                    **kv,
                )
                tier_ms, tier_samples = {}, {}
                talk_samples = [e[3].elapsed_time(e[4]) for e in samples]
                for tier, ms in zip(sample_tiers, talk_samples):
                    if tier is not None:
                        tier_ms[tier] = tier_ms.get(tier, 0.0) + ms
                        tier_samples[tier] = tier_samples.get(tier, 0) + 1
                self.last_perf["kv_tier_talker_ms"] = tier_ms
                self.last_perf["kv_tier_talker_samples"] = tier_samples
                for i, key in enumerate(("sample", "sub", "assembly")):
                    self.last_perf[key] = sum(e[i].elapsed_time(e[i + 1]) for e in samples)
                self.last_perf["talk"] = sum(talk_samples)
            except Exception:
                self.last_perf = None
                logging.getLogger(__name__).debug("CUDA Event 统计失败", exc_info=True)
        return _Result(tuple(records))


# ---------------------------------------------------------------- 安装/卸载

_MARK = "_novel_tts_fast_generate"


_TRITON_OK: bool | None = None


def triton_available() -> bool:
    global _TRITON_OK
    if _TRITON_OK is None:
        try:
            import triton  # noqa: F401, PLC0415

            _TRITON_OK = bool(torch.cuda.is_available())
        except Exception:  # noqa: BLE001
            _TRITON_OK = False
    return _TRITON_OK


def _choose_backend() -> str:
    """解码步的捕获方式。

    - ``manual``（默认）：手写 CUDA Graph。实测最快、最稳，逐帧 ONE graph launch。
    - ``inductor``：``torch.compile(mode="reduce-overhead")``，即 transformers 官方配方
      （需要 Triton，Windows 上装 ``triton-windows`` 即可）。**实测在本模型上更慢**：
      每个（批大小, cache 档位）要重新编译 10–30 s，且 cudagraph 输出缓冲复用容易踩坑。
      保留它主要是为了对照上游实现，需要时用 ``NOVEL_TTS_GRAPH_BACKEND=inductor`` 打开。
    """
    want = (os.environ.get("NOVEL_TTS_GRAPH_BACKEND") or "manual").strip().lower()
    if want == "inductor":
        return "inductor" if triton_available() else "manual"
    return "manual"


def graph_enabled() -> bool:
    if os.environ.get("NOVEL_TTS_GPU_GRAPH", "1") == "0":
        return False
    return torch.cuda.is_available()


def install(talker) -> GraphTalker | None:
    """把 `talker.generate` 换成 CUDA Graph 版本；失败返回 None（保持官方路径）。"""
    if getattr(talker, _MARK, False):
        return getattr(talker, "_novel_tts_graph", None)
    if not graph_enabled():
        return None
    try:
        runner = GraphTalker(talker)
        original = talker.generate

        def fast_generate(inputs_embeds, attention_mask, trailing_text_hidden, tts_pad_embed, **kwargs):
            max_new = int(kwargs.get("max_new_tokens") or 256)

            def checked_original():
                result = original(inputs_embeds=inputs_embeds, attention_mask=attention_mask,
                                  trailing_text_hidden=trailing_text_hidden,
                                  tts_pad_embed=tts_pad_embed, **kwargs)
                # The startup warmup intentionally generates only a few frames,
                # without publishing any audio. Never exempt a real request.
                if getattr(runner, "_warmup_allow_truncation", False):
                    return result
                # Like the vendor decoder, look at the main codec EOS, but reject
                # a cap-terminated sentence instead of sending truncated audio to QC.
                states = getattr(result, "hidden_states", None)
                if states is None:
                    raise RuntimeError("Official TTS generation returned no codec state")
                main_codes = [state[-1][:, 0] for state in states if state[-1] is not None]
                if not main_codes:
                    raise RuntimeError("Official TTS generation returned no codec frames")
                eos_id = int(getattr(talker.config, "codec_eos_token_id", 2150))
                missing = (~torch.stack(main_codes, dim=1).eq(eos_id).any(dim=1)).nonzero().flatten().tolist()
                if missing:
                    performance.count(official_generation_cap_hits=len(missing))
                    if getattr(runner, "_allow_partial_eos", False):
                        runner._partial_missing = (tuple(missing), max_new)
                    else:
                        raise OfficialGenerationIncompleteError(missing, max_new)
                return result

            if runner._disabled:
                return checked_original()
            try:
                width = getattr(runner, "refill_width", None)
                if width:
                    length = int(inputs_embeds.shape[1])
                    free, total = torch.cuda.mem_get_info()
                    if (inputs_embeds.shape[0] <= width
                            or length + min(max_new, 512) + 4 > runner._stable_bucket(width)
                            or free < reserve_bytes(total)):
                        raise GraphAdmissionExceeded("连续补位容量不足")
                elif not runner.can_run(inputs_embeds, max_new):
                    if int(inputs_embeds.shape[0]) > 1 and not runner._disabled:
                        raise GraphBudgetExceeded("批量任务超出 CUDA Graph 容量，将按显存预算分片合成")
                    raise GraphBudgetExceeded("CUDA Graph capacity unavailable; use budgeted official generation")
                return runner.generate(inputs_embeds, attention_mask, trailing_text_hidden,
                                       tts_pad_embed, **kwargs)
            except GraphBudgetExceeded as exc:
                if (isinstance(exc,GraphAdmissionExceeded) and refill_windows.current() is not None
                        and int(inputs_embeds.shape[0])==refill_windows.current().rows):
                    raise
                # 只是"这张图形状不划算/显存不够"，官方路径完全可用，静默回退
                # 但大 batch 的官方 generate 会申请 batch×max_new_tokens 的动态
                # KV cache（32×1024 帧约 3.7 GB），显存紧张时会把整机拖死。
                # 批 > 1 时把异常抛给引擎，让引擎拆成更小的批再走图；
                # 图已停用（或单句）时才直接用官方路径。
                if int(inputs_embeds.shape[0]) > 1 and not runner._disabled:
                    raise
                return checked_original()
            except Exception as exc:  # noqa: BLE001
                import traceback

                runner.last_error = f"{type(exc).__name__}: {exc}\n{traceback.format_exc()}"
                runner._disabled = True  # noqa: SLF001
                _MASK_HOLDER["mask"] = None
                _uninstall_mask_patch()
                setattr(talker, _MARK, False)
                # 捕获失败会把流留在 capture 态：这时再走官方路径只会在
                # `_prepare_special_tokens` 里抛 "Cannot copy ... during CUDA graph
                # capture"，把整个进程的请求都拖成 500。先同步、清缓存，
                # 确认流已退出捕获态才允许回退。
                try:
                    torch.cuda.synchronize()
                except Exception:  # noqa: BLE001
                    pass
                try:
                    capturing = bool(torch.cuda.is_current_stream_capturing())
                except Exception:  # noqa: BLE001
                    capturing = False
                try:
                    torch.cuda.empty_cache()
                except Exception:  # noqa: BLE001
                    pass
                if os.environ.get("NOVEL_TTS_GRAPH_STRICT", "0") == "1":
                    raise
                if capturing:
                    raise RuntimeError(
                        "CUDA Graph 捕获失败且 CUDA 流仍停留在捕获态，图路径已停用；"
                        "请重启服务后重试（通常是显存被其他程序占满）"
                    ) from exc
                if int(inputs_embeds.shape[0]) > 1:
                    # 图已停用：让引擎按显存拆小批后重试（下一步会走官方路径）
                    raise GraphBudgetExceeded(
                        f"CUDA Graph 出错，批 {int(inputs_embeds.shape[0])} 需拆小批重试: {exc}"
                    ) from exc
                return checked_original()

        talker.generate = fast_generate
        setattr(talker, _MARK, True)
        setattr(talker, "_novel_tts_graph", runner)
        return runner
    except Exception:  # noqa: BLE001
        return None


def uninstall(talker) -> None:
    if getattr(talker, _MARK, False):
        setattr(talker, _MARK, False)

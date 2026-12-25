"""进程内最近 32 个 Qwen 批次，只保留数值。"""
import os
import time
import subprocess
import csv
import math
from contextvars import ContextVar
from contextlib import contextmanager
from functools import lru_cache
from collections import deque
from threading import Lock, Thread
from .vram_budget import MIB, reserve_bytes, reserve_percent
from . import engine_observation
from .engine_observation import (profile as engine_profile, stage as engine_stage,
    mark as engine_mark, codec as engine_codec, counter as engine_counter, observed as engine_observed)

_rows = deque(maxlen=32)
_lock = Lock()
_gpu_peak_mib = 0.0
_shared_sample = {}
_shared_last_at = -60.
_shared_pending = False
_gpu_poll_pending = False
_gpu_poll_last_at = -60.
_gpu_observed_at = None
_gpu_raw = None
_pipeline_started = None
_pipeline_finished = None
_pipeline_task = {}
_pipeline_events = deque(maxlen=128)
_pipeline_peak = 0
_pipeline_capacity = None
_pipeline_phases = {}
_pipeline_depth = None
_checkpoint_metrics = {}
_checkpoint_events = deque(maxlen=8192)
_checkpoint_wait_events = deque(maxlen=2048)
_checkpoint_started = None
_qc_metrics = {}
_qc_overlap_started = None
_qc_overlap_ms = 0.

_pipeline_suspended = ContextVar("pipeline_suspended", default=False)
_producer_lane = ContextVar("producer_lane", default="producer")


@contextmanager
def producer_lane(lane):
    """A single asynchronous quality owner uses its own pipeline lane."""
    if lane not in ("producer","qc"):
        raise ValueError("invalid producer lane")
    token=_producer_lane.set(lane)
    try:
        yield
    finally:
        _producer_lane.reset(token)


def _lane(lane):
    return _producer_lane.get() if lane=="producer" else lane


@contextmanager
def suspend_pipeline():
    """Exclude independent live/cache requests from active formal job telemetry."""
    token=_pipeline_suspended.set(True)
    try:
        yield
    finally:
        _pipeline_suspended.reset(token)


def _windows_shared_sample(reference_mib):
    global _shared_pending
    try:
        result = subprocess.run(["typeperf", r"\GPU Adapter Memory(*)\Dedicated Usage",
                                 r"\GPU Adapter Memory(*)\Shared Usage", "-sc", "1", "-si", "1"],
                                capture_output=True, encoding="utf-8", errors="replace", timeout=4, check=True,
                                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        rows = list(csv.reader(result.stdout.splitlines()))
        head = next(i for i,row in enumerate(rows) if row and "PDH-CSV" in row[0])
        names = rows[head][1:]
        vals = rows[head+1][1:]
        adapters = {}
        for name, value in zip(names, vals):
            if "gpu adapter memory(" not in name.lower():
                continue
            adapter, _, counter = name.lower().rpartition("\\")
            adapters.setdefault(adapter, {})[counter] = float(value) / MIB
        candidates = [v for v in adapters.values() if "dedicated usage" in v and "shared usage" in v]
        if not candidates:
            return
        chosen = min(candidates, key=lambda v: abs(v["dedicated usage"]-reference_mib))
        # A mismatched adapter is less useful than omitting this optional counter.
        if abs(chosen["dedicated usage"]-reference_mib) > 2048:
            return
        shared = chosen["shared usage"]
        with _lock:
            _shared_sample.update(shared_mib=shared,
                                  shared_peak_mib=max(shared, _shared_sample.get("shared_peak_mib",0)), shared_sampled_at=time.time())
    except (OSError, ValueError, TypeError, AttributeError, IndexError, StopIteration, subprocess.SubprocessError):
        pass
    finally:
        with _lock:
            _shared_pending = False


_counts = dict(parts=0, retried=0, abnormal=0, downgrades=0, reused=0, reused_inflight=0, reused_history=0, reused_checkpoint=0, scan_sec=0., failed_sec=0., pending=0, refill_requested=0, refill_admitted=0, refill_fallbacks=0, generation_cap_hits=0, official_generation_cap_hits=0, refill_tail_merge_requested=0, refill_tail_merge_windows=0, refill_tail_merge_rows=0, refill_tail_merge_ram_rejected=0, refill_tail_merge_graph_rejected=0)


FLAGS = ("duration_sort", "incremental_penalty", "graph_metrics", "adaptive_eos", "short_kv", "full_sub", "codec_sort", "codec_trim", "real_eos", "continuous")
_overrides = {}
_reset_at = 0.0


def enabled(key):
    default = "0" if key in {"codec_sort", "real_eos", "continuous"} else "1"
    return _overrides.get(key, os.getenv("NOVEL_TTS_" + key.upper(), default) != "0")


def configure(key, value):
    global _reset_at
    if key not in FLAGS or type(value) is not bool:
        raise ValueError("无效开关")
    with _lock:
        if enabled(key) != value:
            _overrides[key] = value
            _reset_at = time.perf_counter()
            _rows.clear()


def count(**changes):
    with _lock:
        for key, value in changes.items():
            _counts[key] += value


@lru_cache(maxsize=1)
def _gpu_sample(interval):
    fields = "name,utilization.gpu,memory.used,memory.total,power.draw,temperature.gpu,utilization.memory,clocks.sm,clocks.mem"
    device = os.getenv("CUDA_VISIBLE_DEVICES", "0").split(",")[0]
    if not device or device == "-1":
        return None
    try:
        result = subprocess.run(
            ["nvidia-smi", "-i", device, "--query-gpu=" + fields, "--format=csv,noheader,nounits"],
            capture_output=True, text=True, timeout=2, check=True,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        name, *values = result.stdout.strip().split(", ")
        if len(values) not in (5, 6, 8):
            return None
        gpu = {"name": name}
        for key, value in zip(("util", "used", "total", "watts", "temp", "memory_controller_util", "sm_clock_mhz", "memory_clock_mhz"), values):
            try:
                gpu[key] = float(value)
            except ValueError:
                gpu[key] = None
        return gpu
    except (OSError, ValueError, subprocess.SubprocessError):
        return None


def _poll_gpu():
    global _gpu_raw, _gpu_observed_at, _gpu_poll_pending
    try:
        raw = _gpu_sample(int(time.monotonic() // 5))
        with _lock:
            _gpu_raw = raw
            _gpu_observed_at = time.time()
    finally:
        with _lock:
            _gpu_poll_pending = False


def gpu_sample():
    global _gpu_peak_mib, _shared_last_at, _shared_pending, _gpu_poll_pending, _gpu_poll_last_at
    launch = False
    with _lock:
        now = time.monotonic()
        if not _gpu_poll_pending and now - _gpu_poll_last_at >= 5:
            _gpu_poll_pending = True
            _gpu_poll_last_at = now
            launch = True
    # Never run a subprocess, wait on it or start WDDM sampling under the
    # metrics lock. First response may have no hardware sample yet.
    if launch:
        Thread(target=_poll_gpu, daemon=True).start()
    with _lock:
        raw = dict(_gpu_raw) if _gpu_raw else None
        stamp = _gpu_observed_at
    if raw is None:
        return dict(available=False, source="unavailable" if stamp else "pending",
                    sampled_at=stamp, util=None, memory_controller_util=None,
                    used=None, total=None, watts=None, temp=None, name="")
    gpu = dict(raw, available=True, source="nvidia-smi", sampled_at=stamp,
               interval_sec=5, advanced_counters_source="unavailable", sm_active=None, tensor_active=None, dram_bandwidth_util=None, memory_controller_source="nvidia-smi" if raw.get("memory_controller_util") is not None else "unavailable")
    if gpu.get("used") is not None and gpu.get("total"):
        with _lock:
            _gpu_peak_mib = max(_gpu_peak_mib, gpu["used"])
            gpu["observed_peak_mib"] = _gpu_peak_mib
        gpu["reserve_mib"] = reserve_bytes(int(gpu["total"] * MIB)) // MIB
        gpu["reserve_percent"] = reserve_percent()
        gpu["free_mib"] = gpu["total"] - gpu["used"]
        launch_shared = False
        if os.name == "nt" and "NVIDIA" in gpu.get("name", "").upper():
            with _lock:
                gpu.update(_shared_sample)
                if not _shared_pending and time.monotonic() - _shared_last_at >= 15:
                    _shared_pending = True
                    _shared_last_at = time.monotonic()
                    launch_shared = True
            gpu["shared_source"] = "wddm_typeperf" if gpu.get("shared_mib") is not None else "unavailable"
            if launch_shared:
                Thread(target=_windows_shared_sample, args=(gpu["used"],), daemon=True).start()
    return gpu


def reset_pipeline():
    """Reset task-level pipeline metrics (call once at task start)."""
    global _pipeline_started, _pipeline_finished, _pipeline_peak, _pipeline_capacity, _pipeline_depth, _checkpoint_started
    global _qc_overlap_started, _qc_overlap_ms
    with _lock:
        engine_observation.reset()
        _pipeline_started = time.perf_counter()
        _pipeline_finished = None
        _pipeline_task.clear()
        _pipeline_events.clear()
        _pipeline_peak = 0
        _pipeline_capacity = None
        _pipeline_depth = None
        _pipeline_phases.clear()
        _checkpoint_metrics.clear()
        _checkpoint_events.clear()
        _checkpoint_wait_events.clear()
        _checkpoint_started=None
        _qc_metrics.clear()
        _qc_overlap_started=None
        _qc_overlap_ms=0.


def finish_pipeline():
    """Freeze task wall time; delayed/non-job events cannot change its totals."""
    global _pipeline_finished
    with _lock:
        if _pipeline_started is not None and _pipeline_finished is None:
            _pipeline_finished = time.perf_counter()
            engine_observation.finish()
            _qc_overlap_locked(_pipeline_finished)


def _qc_overlap_locked(now):
    global _qc_overlap_started, _qc_overlap_ms
    active=(_pipeline_finished is None and _qc_metrics.get("active_windows",0)>0
            and _pipeline_phases.get("producer",("",None))[0]=="engine_infer")
    if active and _qc_overlap_started is None:
        _qc_overlap_started=now
    elif not active and _qc_overlap_started is not None:
        _qc_overlap_ms+=max(0.,(now-_qc_overlap_started)*1000)
        _qc_overlap_started=None


def qc_queue_state(*,pending_windows,pending_parts,pending_pcm_bytes,active_windows,
                   window_limit,pcm_byte_limit,ram_available_mib=None,slow_parts=0,
                   slow_pcm_bytes=0,admitted_windows=0,admitted_parts=0,completed_windows=0,
                   completed_parts=0,failed_windows=0,sync_fallback_windows=0,wait_kind=None,wait_ms=0.,
                   generation_reserved_bytes=0,returned_pcm_bytes=0,generated_rows=0,
                   undelivered_rows=0,failed_window_rows=0,delivery_latency_ms=None):
    """Actual bounded raw PCM ownership and GPU producer waits, not inferred from checkpoint backlog."""
    if _pipeline_suspended.get():
        return
    with _lock:
        if _pipeline_started is None or _pipeline_finished is not None:
            return
        m=_qc_metrics
        m.update(enabled=True,pending_windows=int(pending_windows),pending_parts=int(pending_parts),
                 pending_pcm_bytes=int(pending_pcm_bytes),active_windows=int(active_windows),
                 window_limit=int(window_limit),pcm_byte_limit=int(pcm_byte_limit),
                 ram_available_mib=ram_available_mib,slow_parts=int(slow_parts),slow_pcm_bytes=int(slow_pcm_bytes),
                 generation_reserved_bytes=int(generation_reserved_bytes),returned_pcm_bytes=int(returned_pcm_bytes))
        for key,value in (("peak_windows",pending_windows),("peak_parts",pending_parts),
                          ("peak_pcm_bytes",pending_pcm_bytes),("peak_slow_pcm_bytes",slow_pcm_bytes),
                          ("peak_generation_reserved_bytes",generation_reserved_bytes),
                          ("peak_returned_pcm_bytes",returned_pcm_bytes)):
            m[key]=max(int(value),m.get(key,0))
        for key,val in (("admitted_windows",admitted_windows),("admitted_parts",admitted_parts),
                        ("completed_windows",completed_windows),("completed_parts",completed_parts),
                        ("failed_windows",failed_windows),("sync_fallback_windows",sync_fallback_windows),
                        ("generated_rows",generated_rows),("undelivered_rows",undelivered_rows),
                        ("failed_window_rows",failed_window_rows)):
            m[key]=m.get(key,0)+int(val)
        if wait_kind in ("capacity","drain","slow") and wait_ms>0:
            key=wait_kind+"_wait_ms"
            m[key]=m.get(key,0.)+float(wait_ms)
            m[wait_kind+"_waits"]=m.get(wait_kind+"_waits",0)+1
        if delivery_latency_ms is not None:
            m["delivery_latency_ms"]=m.get("delivery_latency_ms",0.)+float(delivery_latency_ms)
            m["delivery_max_latency_ms"]=max(m.get("delivery_max_latency_ms",0.),float(delivery_latency_ms))
        _qc_combined_peak_locked()
        _qc_overlap_locked(time.perf_counter())


def _qc_combined_peak_locked():
    if not _qc_metrics:
        return
    total=(int(_qc_metrics.get("pending_pcm_bytes",0))+
           int(_qc_metrics.get("slow_pcm_bytes",0))+
           int(_qc_metrics.get("returned_pcm_bytes",0))+
           int(_checkpoint_metrics.get("inflight_pcm_bytes",0)))
    _qc_metrics["combined_pcm_bytes"]=total
    _qc_metrics["peak_combined_pcm_bytes"]=max(total,_qc_metrics.get("peak_combined_pcm_bytes",0))
    reserved=total+int(_qc_metrics.get("generation_reserved_bytes",0))
    _qc_metrics["combined_reserved_bytes"]=reserved
    _qc_metrics["peak_combined_reserved_bytes"]=max(reserved,_qc_metrics.get("peak_combined_reserved_bytes",0))


def _qc_snapshot_locked(now):
    data=dict(_qc_metrics)
    data.setdefault("enabled",False)
    for key in ("pending_windows","pending_parts","pending_pcm_bytes","active_windows","slow_parts",
                "slow_pcm_bytes","peak_windows","peak_parts","peak_pcm_bytes","peak_slow_pcm_bytes",
                "combined_pcm_bytes","peak_combined_pcm_bytes","admitted_windows","admitted_parts",
                "completed_windows","completed_parts","failed_windows","sync_fallback_windows",
                "capacity_wait_ms","drain_wait_ms","slow_wait_ms","capacity_waits","drain_waits","slow_waits",
                "generation_reserved_bytes","returned_pcm_bytes","peak_generation_reserved_bytes",
                "peak_returned_pcm_bytes","combined_reserved_bytes","peak_combined_reserved_bytes",
                "generated_rows","undelivered_rows","failed_window_rows","delivery_latency_ms","delivery_max_latency_ms"):
        data.setdefault(key,0)
    data["gpu_qc_overlap_ms"]=_qc_overlap_ms+(max(0.,(now-_qc_overlap_started)*1000)
                                              if _qc_overlap_started is not None else 0.)
    return data


def set_pipeline_phase(lane, phase, queue_depth=None):
    """Mark a currently executing boundary operation; never call per frame."""
    if _pipeline_suspended.get():
        return
    global _pipeline_depth, _pipeline_peak
    lane=_lane(lane)
    if lane not in ("producer", "writer","qc"):
        raise ValueError("invalid pipeline lane")
    phase = str(phase)[:80]
    if lane=="qc" and phase=="engine_qc":
        phase="quality_delivery"
    depth = max(0, int(queue_depth)) if queue_depth is not None else None
    with _lock:
        if _pipeline_started is None or _pipeline_finished is not None:
            return
        # Repeating the same phase reports time since entry (not last poll).
        current = _pipeline_phases.get(lane)
        if current is None or current[0] != phase:
            _pipeline_phases[lane] = (phase, time.perf_counter())
        if depth is not None:
            _pipeline_depth = depth
            _pipeline_peak = max(_pipeline_peak, depth)
        _qc_overlap_locked(time.perf_counter())


@contextmanager
def pipeline_phase(lane, phase):
    """Show only the actual blocking interval and restore the producer phase."""
    if _pipeline_suspended.get():
        yield
        return
    lane=_lane(lane)
    with _lock:
        previous = _pipeline_phases.get(lane)
    set_pipeline_phase(lane, phase)
    try:
        yield
    finally:
        with _lock:
            current = _pipeline_phases.get(lane)
            if current and current[0] == phase:
                if previous is None:
                    _pipeline_phases.pop(lane, None)
                else:
                    _pipeline_phases[lane] = (previous[0], time.perf_counter())
            _qc_overlap_locked(time.perf_counter())


def _pipeline_add(target, stage, elapsed_ms, items, byte_count):
    row = target.setdefault(stage, dict(calls=0, elapsed_ms=0., items=0, bytes=0))
    row["calls"] += 1
    row["elapsed_ms"] += elapsed_ms
    row["items"] += items
    row["bytes"] += byte_count


def record_pipeline(stage, elapsed_ms, items=0, bytes=0, queue_depth=None, queue_capacity=None):
    """Record one completed workflow operation, not one GPU frame.

    Stage wall times can overlap. Their sums are not the task wall time.
    """
    if _pipeline_suspended.get():
        return
    global _pipeline_started, _pipeline_peak, _pipeline_capacity, _pipeline_depth
    elapsed_ms = float(elapsed_ms)
    if not math.isfinite(elapsed_ms) or elapsed_ms < 0:
        return
    items, byte_count = max(0, int(items)), max(0, int(bytes))
    stage = str(stage)[:80]
    depth = max(0, int(queue_depth)) if queue_depth is not None else None
    capacity = max(0, int(queue_capacity)) if queue_capacity is not None else None
    with _lock:
        if _pipeline_started is None or _pipeline_finished is not None:
            return
        if stage not in _pipeline_task and len(_pipeline_task) >= 63:
            stage = "other"
        _pipeline_add(_pipeline_task, stage, elapsed_ms, items, byte_count)
        _pipeline_events.append((stage, elapsed_ms, items, byte_count, depth, capacity))
        if depth is not None:
            _pipeline_depth = depth
            _pipeline_peak = max(_pipeline_peak, depth)
        if capacity is not None:
            _pipeline_capacity = capacity


def checkpoint_queue_state(*, tasks, parts, pcm_bytes, task_limit, part_limit, pcm_byte_limit,
                           workers, wait_ms=0., oversized=False, error=None,
                           batch_leader_limit=None, staged_leaders=0, ram_available_mib=None,
                           configured_pcm_byte_limit=None,wait_kind="capacity"):
    """Exact retained queue state including completed, unconsumed futures."""
    if _pipeline_suspended.get():
        return
    with _lock:
        if _pipeline_started is None or _pipeline_finished is not None:
            return
        m=_checkpoint_metrics
        m.update(inflight_tasks=int(tasks),inflight_parts=int(parts),inflight_pcm_bytes=int(pcm_bytes),
                 task_limit=int(task_limit),part_limit=int(part_limit),pcm_byte_limit=int(pcm_byte_limit),
                 encoder_workers=int(workers),oversized_single_asset=bool(oversized),
                 codec_batch_leader_limit=batch_leader_limit,staged_leaders=int(staged_leaders),
                 ram_available_mib=ram_available_mib,configured_pcm_byte_limit=configured_pcm_byte_limit)
        m["oversized_single_asset_seen"]=bool(oversized or m.get("oversized_single_asset_seen",False))
        for key,value in (("peak_tasks",tasks),("peak_parts",parts),("peak_pcm_bytes",pcm_bytes)):
            m[key]=max(int(value),m.get(key,0))
        m["producer_wait_ms"]=m.get("producer_wait_ms",0.)+max(0.,float(wait_ms))
        if wait_ms>0:
            key="capacity_wait_ms" if wait_kind=="capacity" else "drain_wait_ms"
            m[key]=m.get(key,0.)+float(wait_ms)
            if wait_kind=="capacity":
                end=time.perf_counter()
                _checkpoint_wait_events.append((end-float(wait_ms)/1000.,end))

        if error:
            m["error"]=str(error)[:300]
            m["failed_tasks"]=m.get("failed_tasks",0)+1
        _qc_combined_peak_locked()


def checkpoint_event(*, produced=0,qc_generated=0,history=0,aliases=0,committed=0,consumed=0,
                     encoded=None,reused_asset=None,inserted_bytes=None,pcm_bytes=0):
    """Count actual occurrence boundaries and codec results, not inferred queue rates."""
    if _pipeline_suspended.get():
        return
    global _checkpoint_started
    with _lock:
        if _pipeline_started is None or _pipeline_finished is not None:
            return
        now=time.perf_counter()
        if _checkpoint_started is None:
            _checkpoint_started=now
        m=_checkpoint_metrics
        for key,value in (("produced_parts",produced),("qc_generated_parts",qc_generated),
                          ("history_parts",history),("alias_parts",aliases),("committed_parts",committed),
                          ("consumed_parts",consumed),("pcm_bytes_enqueued",pcm_bytes)):
            m[key]=m.get(key,0)+int(value)
        for key,value in (("encoded_parts",encoded),("reused_asset_parts",reused_asset),
                          ("encoded_blob_bytes",inserted_bytes)):
            if value is not None:
                m[key]=m.get(key,0)+int(value)
        # Retain exact timestamps only for rate-bearing events.
        if produced or qc_generated or committed:
            _checkpoint_events.append((now,int(produced),int(qc_generated),int(committed)))


def _checkpoint_snapshot_locked(now):
    data=dict(_checkpoint_metrics)
    for key in ("produced_parts","qc_generated_parts","history_parts","alias_parts",
                "committed_parts","consumed_parts","pcm_bytes_enqueued",
                "inflight_tasks","inflight_parts","inflight_pcm_bytes",
                "peak_tasks","peak_parts","peak_pcm_bytes","failed_tasks"):
        data.setdefault(key,0)
    for key in ("encoded_parts","reused_asset_parts","encoded_blob_bytes"):
        data.setdefault(key,None)
    data.setdefault("capacity_wait_ms",0.)
    data.setdefault("drain_wait_ms",0.)
    data["uncommitted_parts"]=max(0,data["produced_parts"]-data["committed_parts"])
    data["durable_not_consumed_parts"]=max(0,data["committed_parts"]-data["consumed_parts"])
    duration=min(10.,max(0.,now-_checkpoint_started)) if _checkpoint_started is not None else 0.
    cutoff=now-duration
    rows=[r for r in _checkpoint_events if r[0]>=cutoff] if duration else []
    # If bounded history overflowed in this window, don't report incomplete throughput as exact.
    exact=not (_checkpoint_events and len(_checkpoint_events)==_checkpoint_events.maxlen
               and _checkpoint_events[0][0]>cutoff)
    wait_exact=not (_checkpoint_wait_events and len(_checkpoint_wait_events)==_checkpoint_wait_events.maxlen
                    and _checkpoint_wait_events[0][1]>cutoff)
    wait_secs=sum(max(0.,min(end,now)-max(start,cutoff))
                  for start,end in _checkpoint_wait_events if end>=cutoff)
    # The checkpoint producer moves to the QC lane when delivery is async.
    # Only one lane owns the checkpoint adapter at a time.
    for lane in ("producer","qc"):
        phase=_pipeline_phases.get(lane)
        if phase and phase[0]=="checkpoint_wait":
            wait_secs+=max(0.,now-max(phase[1],cutoff))
    wait_secs=min(duration,max(0.,wait_secs))
    data.update(window_wait_complete=wait_exact,
                window_wait_ms=wait_secs*1000 if duration and wait_exact else None,
                window_wait_ratio=wait_secs/duration if duration and wait_exact else None)
    data.update(window_sec=duration,throughput_source="actual_events_same_wall_window",
                throughput_complete=bool(exact),
                produced_parts_per_sec=sum(r[1] for r in rows)/duration if duration and exact else None,
                qc_generated_parts_per_sec=sum(r[2] for r in rows)/duration if duration and exact else None,
                committed_parts_per_sec=sum(r[3] for r in rows)/duration if duration and exact else None)
    return data


def _pipeline_snapshot_locked():
    stages = {key: dict(value) for key, value in _pipeline_task.items()}
    events = list(_pipeline_events)
    window = {}
    for stage, elapsed, items, byte_count, _, _ in events:
        _pipeline_add(window, stage, elapsed, items, byte_count)
    now = _pipeline_finished if _pipeline_finished is not None else time.perf_counter()
    phases = {lane:dict(phase=phase, elapsed_ms=max(0.,(now-started)*1000))
              for lane,(phase,started) in _pipeline_phases.items()}
    return dict(stages=stages, window_stages=window, window_events=len(events),
                phases=phases, current_queue_depth=_pipeline_depth,
                checkpoint=_checkpoint_snapshot_locked(now),
                qc=_qc_snapshot_locked(now),
                engine_detail=engine_observation.snapshot(),
                window_capacity=_pipeline_events.maxlen,
                queue_peak=_pipeline_peak, queue_capacity=_pipeline_capacity,
                window_queue_peak=max((r[4] for r in events if r[4] is not None), default=0),
                elapsed_ms=((_pipeline_finished if _pipeline_finished is not None else time.perf_counter())-_pipeline_started)*1000 if _pipeline_started is not None else None,
                active=_pipeline_started is not None and _pipeline_finished is None,
                writer_busy_ms=stages.get("writer_busy", {}).get("elapsed_ms",0),
                producer_blocked_ms=stages.get("producer_blocked", {}).get("elapsed_ms",0),
                parallel=True, source="wall_overlapping_operations",
                producer_blocked_source="enqueue_wall_includes_small_call_overhead")

def record(count, elapsed, audio, graph=None, started=None):
    with _lock:
        if started is not None and started < _reset_at:
            return
        _rows.append((time.time(), count, elapsed, audio, graph))


def pending(size):
    with _lock:
        _counts["pending"] = size


def snapshot():
    with _lock:
        rows = list(_rows)
        counts = dict(_counts)
        flags = {key: enabled(key) for key in FLAGS}
        pipeline = _pipeline_snapshot_locked()
    if not rows:
        return {"batches": 0, "counts": counts, "flags": flags, "pipeline": pipeline,
                "rtf_p50": None, "rtf_p95": None, "rtf_samples": 0}
    graphs = [row[4] for row in rows if row[4]]
    frames = sum(g["frames"] for g in graphs)
    slots = sum(g["frames"] * g["batch"] for g in graphs)
    useful = sum(g["useful"] for g in graphs)
    tier_frames = {}
    eos_intervals = {}
    for graph in graphs:
        for size, count in (graph.get("eos_interval_checks") or {}).items():
            size = str(size)
            eos_intervals[size] = eos_intervals.get(size, 0) + int(count)
        for size, count in (graph.get("kv_tier_frames") or {}).items():
            size = str(size)
            tier_frames[size] = tier_frames.get(size, 0) + int(count)
    stages = dict(sample=0., sub=0., assembly=0., talk=0., decode=0., other=0.)
    for _, _, elapsed, _, g in rows:
        if not g:
            continue
        keys = ("sample", "sub", "assembly", "talk")
        measured = sum(g[k] for k in keys)
        if not measured:
            if g.get("frames",0)==0 and "decode_sec" in g:
                decode=min(elapsed,max(0.,g["decode_sec"]))
                stages["decode"]+=decode
                stages["other"]+=elapsed-decode
            continue
        decode = min(elapsed, g.get("decode_sec", 0))
        loop = min(elapsed - decode, g.get("loop_sec", elapsed))
        for key in keys:
            stages[key] += loop * g[key] / measured
        stages["decode"] += decode
        stages["other"] += elapsed - decode - loop
    total = sum(stages.values())
    # GPU event samples are sparse: never divide by unsampled frames or mix
    # their milliseconds with wall-time estimated stage shares.
    samples = sum(g.get("event_samples",0) for g in graphs)
    sampled_graphs = [g for g in graphs if g.get("event_samples",0) > 0]
    tier_ms, tier_n = {}, {}
    for g in graphs:
        for size, ms in (g.get("kv_tier_talker_ms") or {}).items():
            key = str(size)
            tier_ms[key] = tier_ms.get(key,0.) + float(ms)
        for size, n in (g.get("kv_tier_talker_samples") or {}).items():
            key = str(size)
            tier_n[key] = tier_n.get(key,0) + int(n)
    tier_metrics = {k:dict(ms_per_frame=tier_ms[k]/n if n and k in tier_ms else None,
                           samples=n, coverage=n/tier_frames[k] if tier_frames.get(k) else None)
                    for k,n in tier_n.items()}
    kv_used = sum(g.get("kv_context_tokens",0) for g in graphs)
    kv_capacity = sum(g.get("kv_capacity_tokens",0) for g in graphs)
    kv_estimate = dict(numerator=kv_used,denominator=kv_capacity,
                       ratio=kv_used/kv_capacity if kv_capacity else None,
                       source="estimated_context_capacity_tokens" if kv_capacity else "unavailable")
    decode_sec = decode_audio = 0.
    decode_exact = decode_estimated = 0
    for g in graphs:
        if "decode_sec" not in g:
            continue
        actual = g.get("codec_audio_sec")
        if actual is not None and actual > 0:
            decode_exact += 1
        elif g.get("codec_valid_frames",0) > 0:
            actual = g["codec_valid_frames"] / 12.5
            decode_estimated += 1
        else:
            continue
        decode_audio += actual
        decode_sec += max(0.,g["decode_sec"])
    decode_source = ("mixed_exact_and_estimated_12.5hz" if decode_exact and decode_estimated else
                     "actual_decoded_audio_seconds" if decode_exact else
                     "estimated_codec_frames_12.5hz" if decode_estimated else "unavailable")
    decode_graphs = [g for g in graphs if "decode_sec" in g]
    event_n = sum(g.get("codec_cuda_event_samples",0) for g in decode_graphs)
    event_expected = sum(g.get("codec_cuda_event_expected",0) for g in decode_graphs)
    gpu_complete = bool(decode_graphs and all(
        g.get("codec_audio_sec",0) > 0 and g.get("codec_cuda_event_expected",0)>0
        and g.get("codec_cuda_event_samples",0)==g.get("codec_cuda_event_expected",0)
        and "codec_cuda_ms" in g for g in decode_graphs))
    if decode_exact + decode_estimated < len(decode_graphs) and decode_audio:
        decode_source = "partial_"+decode_source
    real_audio = sum(g.get("codec_real_audio_sec",0) for g in decode_graphs)
    real_complete = bool(decode_graphs and all(g.get("codec_real_audio_sec",0)>0 for g in decode_graphs))
    rtfs = sorted(r[2]/r[3] for r in rows if r[3] > 0 and math.isfinite(r[2]/r[3]))
    def percentile(p):
        if not rtfs:
            return None
        pos = (len(rtfs)-1)*p
        low = int(pos)
        return rtfs[low]+(rtfs[min(low+1,len(rtfs)-1)]-rtfs[low])*(pos-low)
    audio = sum(r[3] for r in rows)
    stamp, count, elapsed, seconds, last = rows[-1]
    return {
        "singles": sum(row[1] == 1 for row in rows),
        "single_sec": sum(row[2] for row in rows if row[1] == 1),
        "full_batches": sum(bool(g and g.get("frames",0)>0 and n >= g["batch"]) for _, n, _, _, g in rows),
        "counts": counts,
        "pipeline": pipeline, "rtf_p50": percentile(.5), "rtf_p95": percentile(.95), "rtf_samples": len(rtfs),
        "graph_hits": sum(g.get("replayed", False) for g in graphs),
        "flags": flags,
        "updated": stamp, "batches": len(rows), "graph_batches": sum(g.get("frames",0)>0 for g in graphs),
        "count": count, "batch": last["batch"] if last else None,
        "rtf": elapsed / seconds if seconds else None,
        "mean_rtf": sum(r[2] for r in rows) / audio if audio else None,
        "efficiency": useful / slots if slots else None,
        "refilled": sum(g.get("refilled", 0) for g in graphs),
        "refill_logical_count": sum(g["refill_logical_count"] for g in graphs
                                    if g.get("refill_logical_count") is not None)
                                if any(g.get("refill_logical_count") is not None for g in graphs) else None,
        "refill_tail_slot_frames": sum(g["refill_tail_slot_frames"] for g in graphs
                                       if g.get("refill_tail_slot_frames") is not None)
                                   if any(g.get("refill_tail_slot_frames") is not None for g in graphs) else None,
        "refill_prompt_min_tokens": min((g["refill_prompt_min_tokens"] for g in graphs
                                         if g.get("refill_prompt_min_tokens") is not None), default=None),
        "refill_prompt_max_tokens": max((g["refill_prompt_max_tokens"] for g in graphs
                                         if g.get("refill_prompt_max_tokens") is not None), default=None),
        "eos_checks": sum(g.get("eos_checks", 0) for g in graphs),
        "refill_checks": sum(g.get("refill_checks", 0) for g in graphs),
        "eos_sync_ms": sum(g.get("eos_sync_ms", 0) for g in graphs),
        "eos_interval_checks": eos_intervals,
        "eos_finalize_checks": sum(g.get("eos_finalize_checks", 0) for g in graphs),
        "refill_wait_frames": sum(g.get("refill_wait_frames", 0) for g in graphs),
        "refill_wait_max_frames": max((g.get("refill_wait_max_frames", 0) for g in graphs), default=0),
        "refill_eos_interval": next((g.get("refill_eos_interval") for g in reversed(graphs) if g.get("refill_eos_interval")), 0),
        "torch_peak_reserved_mib": max((g.get("torch_peak_reserved_mib", 0) for g in graphs), default=0),
        "torch_peak_allocated_mib": max((g.get("torch_peak_allocated_mib", 0) for g in graphs), default=0),
        "codec_skipped": sum(g.get("codec_skipped", 0) for g in graphs),
        "decode_sec": sum(g.get("decode_sec", 0) for g in graphs),
        "codec_batches": sum(g.get("codec_batches", 0) for g in graphs),
        "codec_items": sum(g.get("codec_items", 0) for g in graphs),
        "codec_frame_budget": next((g.get("codec_frame_budget") for g in reversed(graphs) if g.get("codec_frame_budget")), None),
        "codec_valid_frames": sum(g.get("codec_valid_frames", 0) for g in graphs),
        "codec_padded_frames": sum(g.get("codec_padded_frames", 0) for g in graphs),
        "codec_device": next((g.get("codec_device") for g in reversed(graphs) if g.get("codec_device")), ""),
        "codec_cuda_ms": sum(g.get("codec_cuda_ms", 0) for g in graphs),
        "absolute_stage_ms": {key: sum(g.get(key, 0) for g in sampled_graphs)/samples
                              for key in ("talk","sub","sample","assembly")} if samples else {},
        "absolute_stage_coverage": dict(samples=samples, frames=frames,
             sampled_frames=sum(g.get("frames",0) for g in sampled_graphs),
             ratio=samples/frames if frames else None,batches=len(sampled_graphs)),
        "absolute_stage_source": "cuda_event_sampled" if samples else "unavailable",
        "stages_source": "wall_estimate",
        "kv_tier_talker_ms_per_frame": tier_metrics,
        "kv_tier_talker_samples":tier_n,
        "kv_tier_talker_coverage":{k:v["coverage"] for k,v in tier_metrics.items()},
        "kv_capacity_efficiency":kv_estimate,
        "kv_valid_audio_frames":sum(g.get("kv_valid_audio_frames",0) for g in graphs),
        "kv_slot_frames":sum(g.get("kv_slot_frames",0) for g in graphs),
        "decode_rtf":decode_sec/decode_audio if decode_audio else None,
        "decode_audio_sec":decode_audio if decode_audio else None,
        "decode_rtf_source":decode_source,
        "decode_rtf_samples":decode_exact+decode_estimated,
        "decode_rtf_eligible_batches":len(decode_graphs),
        "decoder_gpu_rtf":sum(g["codec_cuda_ms"] for g in decode_graphs)/1000/decode_audio if gpu_complete and decode_audio else None,
        "codec_cuda_event_samples":event_n, "codec_cuda_event_expected":event_expected,
        "real_user_audio_rtf":sum(max(0.,g["decode_sec"]) for g in decode_graphs)/real_audio if real_complete and real_audio else None,
        "codec_real_audio_sec":real_audio if real_complete else None,
        "codec_d2h_bytes":sum(g.get("codec_d2h_bytes",0) for g in graphs) if any("codec_d2h_bytes" in g for g in graphs) else None,
        "codec_d2h_copies":sum(g.get("codec_d2h_copies",0) for g in graphs) if any("codec_d2h_copies" in g for g in graphs) else None,
        "codec_max_batch":max((g.get("codec_max_batch",0) for g in graphs),default=0),
        "codec_d2h_source":"logical_payload_not_pcie",
        **{key:sum(g.get(key,0) for g in graphs) if any(key in g for g in graphs) else None
           for key in ("initial_prefill_gpu_ms","initial_prefill_wall_ms","ready_prefill_count",
                       "ready_prefill_gpu_ms","ready_prefill_wall_ms","graph_capture_count","graph_capture_wall_ms")},
        "full_sub_batches": sum(g.get("full_sub", False) for g in graphs),
        "prefix_share": sum(g.get("prefix_frames", 0) for g in graphs) / frames if frames else None,
        "kv_tier_frames": tier_frames,
        "kv_tier_switches": sum(g.get("kv_tier_switches", 0) for g in graphs),
        "kv_tier_downgrades": sum(g.get("kv_tier_downgrades", 0) for g in graphs),
        "effective_batch": useful / frames if frames else None,
        "stages": {k: v / total for k, v in stages.items()} if total else {},
        "duration_sort": flags["duration_sort"],
    }

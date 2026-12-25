"""Task-local exclusive host timing with a short bounded history; no CUDA work."""
from contextvars import ContextVar
from contextlib import contextmanager
from functools import wraps
from collections import deque
from threading import Lock
from time import perf_counter

_lock = Lock()
_trace = ContextVar("engine_trace", default=None)
_current = None
_recent = deque(maxlen=8)  # only real engine returns
_codec_recent = deque(maxlen=8)  # completed decode deliveries, not API returns
_codec_totals = {"group_sizes": {}}
_codec_completed = 0
_totals = {}
_completed = 0
_unreturned = None
_previous_finish = None
_active = False


def reset():
    global _current, _completed, _previous_finish, _active, _unreturned, _codec_completed
    with _lock:
        _current = None
        _unreturned = None
        _recent.clear()
        _codec_recent.clear()
        _codec_totals.clear()
        _codec_totals["group_sizes"] = {}
        _codec_completed = 0
        _totals.clear()
        _completed = 0
        _previous_finish = None
        _active = True


def finish():
    global _active, _current, _unreturned
    with _lock:
        # A task normally finishes after its engine returns. If the observer
        # stops early, freeze the actually observed closed stages and current
        # dwell without manufacturing a returned engine call.
        if _current is not None:
            _unreturned = _live_snapshot(_current, perf_counter(), "observation_frozen")
            _current = None
        _active = False


def _switch_locked(trace, phase, now):
    if trace["phase"] == phase:
        return
    row = trace["stages"].setdefault(trace["phase"], dict(calls=0, elapsed_ms=0.0))
    row["calls"] += 1  # exclusive host intervals, not kernel count
    row["elapsed_ms"] += max(0.0, (now-trace["phase_at"])*1000)
    trace["phase"], trace["phase_at"] = phase, now


def observed():
    return _trace.get() is not None


def profile(fn):
    """Wrap one formal engine API call. Independent live/cache calls are excluded."""
    @wraps(fn)
    def wrapped(self, jobs, *args, **kwargs):
        from . import performance
        global _current, _previous_finish, _completed
        if not performance.enabled("graph_metrics") or performance._pipeline_suspended.get() or observed():
            return fn(self, jobs, *args, **kwargs)
        with _lock:
            if not _active or _current is not None:
                t = None
            else:
                now = perf_counter()
                t = dict(id=_completed+1, rows=len(jobs), started=now, phase="engine_setup",
                         phase_at=now, stages={}, codec={"group_sizes": {}}, counters={},
                         gap_ms=None if _previous_finish is None else (now-_previous_finish)*1000)
                _current = t
        if t is None:
            return fn(self, jobs, *args, **kwargs)
        token = _trace.set(t)
        status = "error"
        try:
            result = fn(self, jobs, *args, **kwargs)
            status = "ok"
            return result
        finally:
            _trace.reset(token)
            with _lock:
                if _current is t:
                    now=perf_counter()
                    _switch_locked(t, "finished", now)
                    if _active:
                        record=dict(id=t["id"], rows=t["rows"], elapsed_ms=(now-t["started"])*1000,
                                    gap_ms=t["gap_ms"], status=status, stages=t["stages"],
                                    codec=t["codec"], counters=t["counters"])
                        _recent.append(record)
                        for name,row in t["stages"].items():
                            dst=_totals.setdefault(name,dict(calls=0,elapsed_ms=0.0))
                            dst["calls"] += row["calls"]
                            dst["elapsed_ms"] += row["elapsed_ms"]
                        _completed += 1
                        _previous_finish=now
                    _current=None
    return wrapped


def mark(phase):
    t=_trace.get()
    if t is not None:
        with _lock:
            if t is _current:
                _switch_locked(t, phase, perf_counter())


@contextmanager
def stage(phase, resume=None):
    t=_trace.get()
    if t is None:
        yield
        return
    previous=t["phase"]
    mark(phase)
    try:
        yield
    finally:
        mark(resume if resume is not None and previous=="vendor_prepare" else previous)


def counter(name, increment=1):
    t=_trace.get()
    if t is not None:
        with _lock:
            if t is _current:
                t["counters"][name]=t["counters"].get(name,0)+increment


def _add_codec(dst, group_sizes, metrics):
    for size,n in group_sizes.items():
        k=str(size)
        dst["group_sizes"][k]=dst["group_sizes"].get(k,0)+n
    for k,v in metrics.items():
        dst[k]=max(dst.get(k,0),v) if k in ("max_batch","frame_budget") else dst.get(k,0)+v


def _codec_copy(value):
    return dict(value,group_sizes=dict(value.get("group_sizes") or {}))


def codec(group_sizes, **metrics):
    global _codec_completed
    t=_trace.get()
    if t is not None:
        with _lock:
            if t is not _current:
                return
            # The caller already obtained actual decoder measurements after
            # the completed delivery. Copy/aggregate host scalars only; never
            # synchronize CUDA or retain tensor/PCM/event objects here.
            _add_codec(t["codec"], group_sizes, metrics)
            _add_codec(_codec_totals, group_sizes, metrics)
            _codec_completed += 1
            sample=dict(group_sizes={str(s):n for s,n in group_sizes.items()},**metrics)
            _codec_recent.append(dict(id=_codec_completed,call_id=t["id"],
                at_ms=max(0.0,(perf_counter()-t["started"])*1000),codec=sample))


def _live_snapshot(t, now, state="running"):
    return dict(id=t["id"],rows=t["rows"],phase=t["phase"],
                phase_ms=max(0.0,(now-t["phase_at"])*1000),
                elapsed_ms=max(0.0,(now-t["started"])*1000),gap_ms=t["gap_ms"],
                state=state,stages={k:dict(v) for k,v in t["stages"].items()},
                codec=_codec_copy(t["codec"]),counters=dict(t["counters"]))


def _copy_record(t):
    return dict(t,stages={k:dict(v) for k,v in t["stages"].items()},
                codec=_codec_copy(t["codec"]),counters=dict(t["counters"]))


def _add_stage_totals(totals, stages):
    for name,row in stages.items():
        dst=totals.setdefault(name,dict(calls=0,elapsed_ms=0.0))
        dst["calls"]+=row["calls"]
        dst["elapsed_ms"]+=row["elapsed_ms"]


def snapshot():
    with _lock:
        t=_current
        current=_live_snapshot(t,perf_counter()) if t is not None else None
        unreturned=_copy_record(_unreturned) if _unreturned is not None else None
        totals={k:dict(v) for k,v in _totals.items()}
        # Closed intervals in the live call already happened. Include them in
        # the read snapshot, not in persistent _totals; final return merges
        # the entire call exactly once. Open phase dwell is separate.
        for row in (current,unreturned):
            if row is not None:_add_stage_totals(totals,row["stages"])
        recent=[_copy_record(row) for row in _recent]
        codec_recent=[dict(row,codec=_codec_copy(row["codec"])) for row in _codec_recent]
        return dict(available=bool(current or recent or unreturned),source="host_exclusive_wall",
                    stage_totals_scope="completed_intervals_including_current",codec_scope="completed_decode_deliveries",
                    current=current,unreturned=unreturned,last=recent[-1] if recent else None,
                    recent=recent,completed=_completed,totals=totals,
                    codec_recent=codec_recent,codec_completed=_codec_completed,
                    codec_last=codec_recent[-1] if codec_recent else None,
                    codec_totals=_codec_copy(_codec_totals))

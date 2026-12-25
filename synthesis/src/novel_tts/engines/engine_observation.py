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
_recent = deque(maxlen=8)
_totals = {}
_completed = 0
_previous_finish = None
_active = False


def reset():
    global _current, _completed, _previous_finish, _active
    with _lock:
        _current = None
        _recent.clear()
        _totals.clear()
        _completed = 0
        _previous_finish = None
        _active = True


def finish():
    global _active
    with _lock:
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


def codec(group_sizes, **metrics):
    t=_trace.get()
    if t is not None:
        with _lock:
            if t is not _current:
                return
            c=t["codec"]
            for size,n in group_sizes.items():
                k=str(size)
                c["group_sizes"][k]=c["group_sizes"].get(k,0)+n
            for k,v in metrics.items():
                c[k]=max(c.get(k,0),v) if k in ("max_batch","frame_budget") else c.get(k,0)+v


def snapshot():
    with _lock:
        t=_current
        current=None
        if t is not None:
            now=perf_counter()
            current=dict(id=t["id"],rows=t["rows"],phase=t["phase"],
                         phase_ms=max(0.0,(now-t["phase_at"])*1000),
                         elapsed_ms=max(0.0,(now-t["started"])*1000),gap_ms=t["gap_ms"])
        return dict(available=bool(current or _recent),source="host_exclusive_wall",
                    current=current,last=_recent[-1] if _recent else None,
                    recent=list(_recent),completed=_completed,
                    totals={k:dict(v) for k,v in _totals.items()})

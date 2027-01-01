"""Task-scoped model residency; only real model loads arm idle reclamation."""
from __future__ import annotations
import logging
import os
import threading
import time
from contextlib import contextmanager
from functools import wraps

_log = logging.getLogger(__name__)
_lock = threading.RLock()
# Serialize task admission/reservation with service-wide flag changes. Unlike the
# lifecycle lock, this lock is never held across model reclamation or inference.
_configuration_lock = threading.RLock()
_active = 0
_epoch = 0
_timer = None
_callbacks = {}
_releases = 0
_last_release_ms = None
_last_release_at = None
_deadline = None

def _delay():
    try:
        return max(.05, min(3600., float(os.environ.get("NOVEL_TTS_IDLE_SECONDS", "2"))))
    except ValueError:
        return 2.

def enabled():
    return os.environ.get("NOVEL_TTS_AUTO_UNLOAD", "1").strip().lower() not in {"0", "off", "false", "no"}

def resident(name, callback):
    """Register before attempting load, so partial failures reclaim as well."""
    with _lock:
        _callbacks[name] = callback

def _expire(epoch):
    global _timer, _releases, _last_release_ms, _last_release_at, _deadline
    with _lock:
        if epoch != _epoch or _active or not enabled():
            return
        _timer = None
        _deadline = None
        if not _callbacks:
            return
        t0 = time.monotonic()
        for name, callback in tuple(_callbacks.items()):
            try:
                callback()
            except Exception:
                _log.exception("Idle resource release failed: %s", name)
            else:
                _callbacks.pop(name, None)
        _releases += 1
        _last_release_ms = round((time.monotonic()-t0)*1000)
        _last_release_at = time.time()

@contextmanager
def configuration_guard():
    """One short critical section for generation admission and flag edits.

    _active writes also hold this guard. Callers must not take the lifecycle
    lock or any reader job/batch lock while holding the guard.
    """
    with _configuration_lock:
        yield _active


@contextmanager
def task(*, production=False):
    global _active, _epoch, _timer, _deadline
    from ..services import batch_shutdown
    if production:
        from ..services import library
    with _lock:
        with configuration_guard():
            if production:
                library.reserve_production_slot()
            _active += 1
            # Any newly admitted work cancels a completed-batch countdown;
            # nested work belonging to an armed running batch is unaffected.
            if not production:
                batch_shutdown.plan.new_work()
        _epoch += 1
        if _timer is not None:
            _timer.cancel()
            _timer = None
            _deadline = None
    try:
        yield
    finally:
        with _lock:
            with configuration_guard():
                _active -= 1
                if production:
                    library.release_generation_slot()
            if not _active and _callbacks and enabled():
                delay = _delay()
                _deadline = time.monotonic() + delay
                _timer = threading.Timer(delay, _expire, args=(_epoch,))
                _timer.daemon = True
                _timer.start()

def scoped(fn):
    @wraps(fn)
    def wrapped(*args, **kwargs):
        with task():
            return fn(*args, **kwargs)
    return wrapped

def inspect(fn):
    """Serialize short observational snapshots against reclamation; no lease/timer reset."""
    @wraps(fn)
    def wrapped(*args, **kwargs):
        with _lock:
            return fn(*args, **kwargs)
    return wrapped

def info():
    with _lock:
        return dict(auto_unload=enabled(), idle_seconds=_delay(), active_scopes=_active,
                    resident_backends=sorted(_callbacks), release_pending=_timer is not None,
                    releases=_releases, last_release_ms=_last_release_ms,
                    last_release_at=_last_release_at, release_due_in_seconds=(
                        max(0., _deadline-time.monotonic()) if _deadline else None))

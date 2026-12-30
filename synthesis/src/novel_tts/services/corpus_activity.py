"""Nonblocking admission gate for live recipe use and explicit orphan maintenance.

Never put a long-held mutex on the hot path: leases count requests under a
small lock. Explicit maintenance refuses existing leases and blocks new ones
with a retryable conflict until the confirmed transaction is finished.
"""
from contextlib import contextmanager
from functools import wraps
import threading


class Busy(RuntimeError):
    pass


_lock = threading.Lock()
_inflight = 0
_maintenance = False


@contextmanager
def operation():
    global _inflight
    with _lock:
        if _maintenance:
            raise Busy("无关联语料清理中，请稍后重试")
        _inflight += 1
    try:
        yield
    finally:
        with _lock:
            _inflight -= 1


def guarded(fn):
    @wraps(fn)
    def wrapped(*args, **kwargs):
        with operation():
            return fn(*args, **kwargs)
    return wrapped


def active():
    with _lock:
        return bool(_inflight or _maintenance)


@contextmanager
def maintenance():
    global _maintenance
    with _lock:
        if _maintenance or _inflight:
            raise Busy("实时朗读请求或音频下载仍在进行，请稍后重试")
        _maintenance = True
    try:
        yield
    finally:
        with _lock:
            _maintenance = False

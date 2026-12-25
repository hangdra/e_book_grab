"""Shared conservative authorization for joining a small *final* refill remainder.

This is not a wider physical batch and does not relax a configured long-queue
limit for any earlier window or any direct/external engine caller.
"""
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
import os


class StreamUnavailable(RuntimeError):
    """Streaming declined before admitting any row; caller may use old windows."""


@dataclass(frozen=True)
class StreamResult:
    # Admission always follows the supplied jobs order. No internal sorting.
    admitted: int
    emitted: int
    interrupted: bool
    reason: str | None = None


def cross_window_enabled():
    return os.environ.get("NOVEL_TTS_CROSS_WINDOW_REFILL","1").strip().lower() not in {
        "0","off","false","no"}


_force_budget = ContextVar("rolling_full_budget_recovery", default=False)


@contextmanager
def force_full_budget():
    """Use the safe official path for only a capacity-capped failed row."""
    token = _force_budget.set(True)
    try:
        yield
    finally:
        _force_budget.reset(token)


def full_budget_forced():
    return _force_budget.get()


class AdaptiveTailBudgetExceeded(RuntimeError):
    """The enlarged request was declined before generation; retry the old window."""


@dataclass(frozen=True)
class TailPlan:
    rows: int
    batch: int
    base: int


_scope = ContextVar("adaptive_refill_tail", default=None)


def configured_packs():
    try:
        return max(2, min(8, int(os.environ.get("NOVEL_TTS_REFILL_QUEUE_BATCHES", "4"))))
    except ValueError:
        return 4


def candidate(remaining, batch, packs):
    """Only an underfilled final physical batch, at most 160 logical rows."""
    if os.environ.get("NOVEL_TTS_REFILL_TAIL_MERGE", "1").lower() in {"0","off","false","no"}:
        return None
    base=batch*packs
    if batch>1 and 2<=packs<8 and base<remaining<base+batch and remaining<=160:
        return TailPlan(remaining,batch,base)
    return None


def compatible_voices(voices):
    """The expanded window may not introduce another resolved voice style."""
    first=None
    for voice in voices:
        d=getattr(voice,"design",None) or {}
        if not d.get("speaker"):
            return False
        key=(getattr(voice,"voice_id",None),getattr(voice,"content_hash",None),
             d.get("speaker"),d.get("instruct") or "")
        if first is None:first=key
        elif key!=first:return False
    return first is not None


@contextmanager
def approve(plan):
    token=_scope.set(plan)
    try:
        yield
    finally:
        _scope.reset(token)


def current():
    return _scope.get()


def matches(rows,batch,base):
    plan=current()
    return plan is not None and (rows,batch,base)==(plan.rows,plan.batch,plan.base)

"""Process-local, single-flight dashboard snapshots; detailed storage/GC audit stays opt-in."""
from __future__ import annotations

import logging
import sqlite3
import threading
import time
from contextlib import closing
from pathlib import Path

logger = logging.getLogger(__name__)
_COUNTERS = ("packs", "assets", "references", "pending_chunks", "pending_refs", "bytes", "pending_soft_refs")
_SQL = """SELECT (SELECT count(*) FROM packs), (SELECT count(*) FROM assets),
                 (SELECT count(*) FROM refs), (SELECT count(*) FROM pending_chunks),
                 (SELECT count(*) FROM pending_parts), (SELECT coalesce(sum(bytes),0) FROM packs)"""


def read_counts(root: Path) -> dict:
    """One short read-only WAL snapshot. Never creates/opens a writable pool or reads audio."""
    path = root / "pool.sqlite3"
    try:
        path.stat()
    except FileNotFoundError:
        return dict.fromkeys((*_COUNTERS, "db_physical_bytes"), 0)
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=0.25)) as db:
        db.execute("BEGIN")
        # A read-only summary may be the first access to a pre-soft-tail pool.
        # It must not create tables or trigger a write; older pools had no
        # unresolved slow markers. Use the existing covering state index.
        has_soft_table = db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='pending_slow'").fetchone()
        sql = _SQL + (", (SELECT count(*) FROM pending_slow WHERE state='pending')" if has_soft_table else ", 0")
        counts = dict(zip(_COUNTERS, db.execute(sql).fetchone()))
    physical = 0
    for f in (path, Path(str(path) + "-wal")):
        try:
            physical += f.stat().st_size
        except FileNotFoundError:
            pass
    return dict(counts, db_physical_bytes=physical)


class DashboardSnapshot:
    """Return a cached snapshot or explicit unavailability, without delaying a web request.

    A different root never observes the old pool. The last good snapshot survives
    refresh errors. Only one worker is allowed process-wide, including a root switch.
    Writes deliberately do not invalidate hot data on every sentence: the public age
    and bounded TTL describe an as-of sample, not a live transaction counter.
    """
    def __init__(self, reader=read_counts, ttl=30.0, retry=10.0, clock=time.monotonic):
        self._lock = threading.Lock()
        self._reader, self._ttl, self._retry, self._clock = reader, ttl, retry, clock
        self._root = self._running = None
        self._data = self._at = self._wall = None
        self._failed, self._next = False, 0.0

    def get(self, root: Path) -> dict:
        root = Path(root).absolute()
        with self._lock:
            now = self._clock()
            if self._root != root:
                self._root, self._data, self._wall, self._at = root, None, None, None
                self._failed, self._next = False, 0.0
            if self._running is None and now >= self._next:
                self._running = root
                try:
                    threading.Thread(target=self._refresh, args=(root,), daemon=True,
                                     name="pool-dashboard-counts").start()
                except RuntimeError:
                    self._running, self._failed, self._next = None, True, now + self._retry
            age = None if self._at is None else max(0.0, now - self._at)
            return dict(self._data or {}, available=self._data is not None, sampled_at=self._wall,
                        age_sec=age, stale=age is None or age >= self._ttl or self._failed,
                        refreshing=self._running == root, refresh_failed=self._failed)

    def _refresh(self, root: Path) -> None:
        data = None
        try:
            data = self._reader(root)
        except Exception:
            logger.warning("shared pool dashboard counts unavailable", exc_info=True)
        finally:
            with self._lock:
                self._running = None
                if root == self._root:
                    now = self._clock()
                    if data is not None:
                        self._data, self._at, self._wall = data, now, time.time()
                    self._failed = data is None
                    self._next = now + (self._retry if self._failed else self._ttl)


dashboard_snapshot = DashboardSnapshot()

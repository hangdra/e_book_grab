"""Unique compressed-pool space and explicitly confirmed orphan cleanup.

The pool is authoritative for byte ownership. Any non-proven-live reference
(including unknown and historical owners) protects its asset. No BLOB or
book body is read during space inventory; no filesystem corpus is unlinked.
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import secrets
import sqlite3
import stat
import threading
import time
from contextlib import ExitStack, closing, contextmanager
from datetime import datetime, timezone
from pathlib import Path

from . import corpus_activity, corpus_manifest_pins

log = logging.getLogger(__name__)
_HEX = re.compile(r"[0-9a-f]{64}")
_REQUIRED = {"packs", "assets", "refs", "staged", "keys", "pending_chunks", "pending_parts"}
_OPTIONAL = {"pending_slow", "pending_slow_quality", "quality_approvals",
             "quality_regenerations", "sense_checks", "external_shard_pins",
             "imported_asset_proof", "scoped_purge_receipts",
             "reader_coverage_watch_v1", "reader_coverage_meta_v1"}
_TTL = 600.0
_PREVIEW_TTL = 300.0
_AUDIT_LOCK = threading.Lock()


@contextmanager
def _audit(*, background=False):
    # Background refresh may wait for an explicit audit, but a button does
    # not launch a second expensive manifest scan while one is already active.
    if not _AUDIT_LOCK.acquire(blocking=background):
        raise corpus_activity.Busy("语料空间正在核验，请等刷新完成后重新预览")
    try:
        yield
    finally:
        _AUDIT_LOCK.release()


def _iso(timestamp):
    return datetime.fromtimestamp(timestamp, timezone.utc).isoformat()


def _digest(obj):
    return hashlib.sha256(json.dumps(obj, ensure_ascii=False, sort_keys=True,
                                    separators=(",", ":"), default=str).encode("utf-8")).hexdigest()


def _count(db, sql, args=()):
    return int(db.execute(sql, args).fetchone()[0])


def _size(path):
    try:
        return path.stat().st_size
    except FileNotFoundError:
        return 0


def _empty():
    return dict(assets=0, packs=0, bytes=0)


def _zero():
    return dict(total=_empty(), unindexed=_empty(), deletable=dict(**_empty(), live_recipes=0,
                live_refs=0, keys=0, retained_shared_assets=0), protected=_empty(),
                db_file_bytes=0, wal_file_bytes=0)


def _schema(db):
    tables = {r[0] for r in db.execute("SELECT name FROM main.sqlite_master WHERE type='table'")}
    extra = tables - _REQUIRED - _OPTIONAL
    # SQLite's own internal counters are not owners. Unknown application
    # tables are not silently ignored: a future owner table may pin an asset.
    extra = {t for t in extra if not t.startswith("sqlite_")}
    if not _REQUIRED <= tables or extra:
        raise ValueError("语料库结构未完整识别，请升级后重新核验（不会清理）")
    return tables


def _safe_file(path, *, required=False):
    try:
        s=path.lstat()
    except FileNotFoundError:
        if required:raise
        return False
    if (not stat.S_ISREG(s.st_mode) or stat.S_ISLNK(s.st_mode) or
            getattr(s,"st_file_attributes",0)&0x400 or s.st_nlink!=1):
        raise ValueError("语料数据库路径为链接、共享硬链接或异常文件，无法确认安全范围")
    return True


@contextmanager
def _connection(root, *, write=False):
    root = Path(root).resolve()
    path = root / "pool.sqlite3"
    live = root / "live-recipes.sqlite3"
    _safe_file(path,required=True)
    attached=_safe_file(live)
    for base in (path,live):
        for suffix in ("-wal","-shm"):
            _safe_file(Path(str(base)+suffix))
    db = sqlite3.connect(path.as_uri() + ("?mode=rw" if write else "?mode=ro"),
                         uri=True, timeout=.5, isolation_level=None)
    try:
        db.execute("PRAGMA foreign_keys=ON")
        db.execute("PRAGMA temp_store=MEMORY")
        # No ATTACH of a nonexistent file. Read-only refresh never initializes
        # a pool or creates an application DB. TEMP tables hold only IDs.
        if attached:
            db.execute("ATTACH DATABASE ? AS live",
                       (live.as_uri() + ("?mode=rw" if write else "?mode=ro"),))
        db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
        yield db, attached
        if write:
            db.commit()
        else:
            db.rollback()
    except BaseException:
        db.rollback()
        raise
    finally:
        db.close()


def _valid_live(db, attached, tables):
    """Prove exact owner, generation and occurrence identities, not prefix alone.

    Inconsistent/malformed live metadata does not authorize removal. Its
    known parts are protected in addition to the non-released refs.
    """
    db.execute("""CREATE TEMP TABLE release_live(
        key TEXT PRIMARY KEY, owner TEXT NOT NULL, generation TEXT NOT NULL,
        accessed REAL NOT NULL, retiring INTEGER NOT NULL, UNIQUE(owner,generation))""")
    db.execute("CREATE TEMP TABLE uncertain_live(id TEXT PRIMARY KEY)")
    if not attached:
        return
    cols = {r[1] for r in db.execute("PRAGMA live.table_info(live_recipes)")}
    if not {"key", "owner", "generation", "payload", "accessed", "retiring"} <= cols:
        raise ValueError("实时语料索引结构未识别（不会清理）")
    for key, own, gen, raw, accessed, retiring in db.execute(
            """SELECT key,owner,generation,
                CASE WHEN json_valid(payload) THEN json_extract(payload,'$.recipe') END,
                accessed,retiring FROM live.live_recipes"""):
        parts = []
        try:
            recipe = json.loads(raw)
            rows = recipe["parts"]
            if not isinstance(rows, list) or not rows:
                raise ValueError("recipe")
            parts = [x["asset_id"] for x in rows]
            if any(not isinstance(x, str) or not _HEX.fullmatch(x) for x in parts):
                raise ValueError("parts")
            if (not isinstance(key, str) or not _HEX.fullmatch(key) or own != "live-"+key
                    or not isinstance(gen, str) or not _HEX.fullmatch(gen)
                    or recipe.get("version") != 1 or _digest(recipe) != gen
                    or retiring not in (0, 1) or not isinstance(accessed, (int, float))):
                raise ValueError("identity")
            refs = list(db.execute("SELECT position,asset FROM refs WHERE owner=? AND generation=? ORDER BY position",
                                   (own, gen)))
            # Empty metadata left by an interrupted retirement is safe to
            # remove; any partially different occurrence set is not.
            if refs and refs != list(enumerate(parts)):
                raise ValueError("occurrences")
            if "quality_approvals" in tables and db.execute(
                    "SELECT 1 FROM quality_approvals WHERE owner=? AND generation=? LIMIT 1", (own, gen)).fetchone():
                raise ValueError("approval")
            if "sense_checks" in tables and db.execute(
                    "SELECT 1 FROM sense_checks WHERE (owner=? AND generation=?) OR published_owner=? LIMIT 1",
                    (own, gen, own)).fetchone():
                raise ValueError("sense")
            db.execute("INSERT INTO release_live VALUES(?,?,?,?,?)", (key, own, gen, accessed, retiring))
        except (ValueError, KeyError, TypeError, sqlite3.IntegrityError):
            db.executemany("INSERT OR IGNORE INTO uncertain_live VALUES(?)",
                           ((x,) for x in parts if isinstance(x, str)))
    # An inconsistent record may name an asset of a valid live recipe. It
    # remains protected even when the latter's independent ref is released.


def _plan(db, attached, root, manifest_pins=(), *, fingerprint=False):
    tables = _schema(db)
    _valid_live(db, attached, tables)
    # Any non-live or unverified reference protects all book versions. Do not
    # reverse-hash manifest paths, compare raw book content, or rely on the
    # browser's current book listing to decide whether an old owner is valid.
    db.execute("CREATE TEMP TABLE indexed_or_unknown(id TEXT PRIMARY KEY)")
    db.execute("""INSERT OR IGNORE INTO indexed_or_unknown
        SELECT r.asset FROM refs r LEFT JOIN release_live l USING(owner,generation)
        WHERE l.key IS NULL""")
    db.execute("INSERT OR IGNORE INTO indexed_or_unknown SELECT id FROM uncertain_live")
    # Ownerless legacy manifests can still be played by the Reader. File
    # recipe IDs pin assets even when a formal refs row is absent/incomplete.
    db.executemany("INSERT OR IGNORE INTO indexed_or_unknown VALUES(?)",
                   ((asset,) for asset in manifest_pins))
    db.execute("INSERT OR IGNORE INTO indexed_or_unknown SELECT asset FROM staged")
    # Only precisely named live checkpoints are known non-book; even those
    # are durable recovery state and are never removed by this operation.
    db.create_function("known_live_scope", 1,
        lambda s: int(_is_live_scope(root, s)), deterministic=True)
    db.execute("""INSERT OR IGNORE INTO indexed_or_unknown
        SELECT p.asset FROM pending_parts p LEFT JOIN pending_chunks c USING(owner,generation)
        WHERE c.scope IS NULL OR NOT known_live_scope(c.scope)""")
    for table, fields in (("quality_approvals", ("asset",)),
                          ("quality_regenerations", ("expected_asset","result_asset")),
                          ("sense_checks", ("asset",))):
        if table in tables:
            for field in fields:
                db.execute(f"INSERT OR IGNORE INTO indexed_or_unknown SELECT {field} FROM {table} WHERE {field} IS NOT NULL")
    db.execute("CREATE TEMP TABLE protected_pack(id TEXT PRIMARY KEY)")
    if "external_shard_pins" in tables:
        db.execute("INSERT OR IGNORE INTO protected_pack SELECT pack FROM external_shard_pins")
        db.execute("INSERT OR IGNORE INTO indexed_or_unknown SELECT a.id FROM assets a JOIN protected_pack p ON a.pack=p.id")

    db.execute("CREATE TEMP TABLE no_book_assets(id TEXT PRIMARY KEY,pack TEXT NOT NULL)")
    db.execute("""INSERT INTO no_book_assets SELECT a.id,a.pack FROM assets a
                  WHERE NOT EXISTS(SELECT 1 FROM indexed_or_unknown b WHERE b.id=a.id)""")
    db.execute("CREATE TEMP TABLE no_book_packs(id TEXT PRIMARY KEY)")
    db.execute("""INSERT INTO no_book_packs SELECT p.id FROM packs p
        WHERE NOT EXISTS(SELECT 1 FROM protected_pack x WHERE x.id=p.id)
        AND NOT EXISTS(SELECT 1 FROM assets a WHERE a.pack=p.id
             AND NOT EXISTS(SELECT 1 FROM no_book_assets u WHERE u.id=a.id))""")
    db.execute("CREATE TEMP TABLE remove_assets(id TEXT PRIMARY KEY,pack TEXT NOT NULL)")
    db.execute("""INSERT INTO remove_assets SELECT a.id,a.pack FROM no_book_assets a
         WHERE NOT EXISTS(SELECT 1 FROM pending_parts q WHERE q.asset=a.id)""")
    db.execute("CREATE TEMP TABLE remove_packs(id TEXT PRIMARY KEY)")
    db.execute("""INSERT INTO remove_packs SELECT p.id FROM no_book_packs p
        WHERE NOT EXISTS(SELECT 1 FROM assets a WHERE a.pack=p.id
             AND NOT EXISTS(SELECT 1 FROM remove_assets x WHERE x.id=a.id))""")
    total = dict(assets=_count(db,"SELECT count(*) FROM assets"),
                 packs=_count(db,"SELECT count(*) FROM packs"),
                 bytes=_count(db,"SELECT coalesce(sum(bytes),0) FROM packs"))
    def scope(assets, packs):
        return dict(assets=_count(db, f"SELECT count(*) FROM {assets}"),
                    packs=_count(db, f"SELECT count(*) FROM {packs}"),
                    bytes=_count(db, f"SELECT coalesce(sum(p.bytes),0) FROM {packs} x JOIN packs p ON p.id=x.id"))
    unindexed = scope("no_book_assets","no_book_packs")
    removed = scope("remove_assets","remove_packs")
    protected = {k:unindexed[k]-removed[k] for k in ("assets","packs","bytes")}
    counts = dict(**removed,
                  live_recipes=_count(db,"SELECT count(*) FROM release_live"),
                  live_refs=_count(db,"SELECT count(*) FROM release_live l JOIN refs r USING(owner,generation)"),
                  keys=_count(db,"SELECT count(*) FROM keys k JOIN remove_assets a ON a.id=k.asset"),
                  retained_shared_assets=_count(db,"""SELECT count(DISTINCT r.asset) FROM release_live l JOIN refs r USING(owner,generation)
                    WHERE NOT EXISTS(SELECT 1 FROM remove_assets a WHERE a.id=r.asset)"""))
    stats = dict(total=total, unindexed=unindexed, deletable=counts, protected=protected,
                 db_file_bytes=_size(root/"pool.sqlite3"), wal_file_bytes=_size(root/"pool.sqlite3-wal"))
    identity = None
    if fingerprint:
        # Receipt covers precise immutable asset/pack identities, all released
        # refs, live timestamps, and removed reuse keys, not only totals.
        h = hashlib.sha256()
        for sql in (
            "SELECT id,pack FROM remove_assets ORDER BY id",
            "SELECT p.id,p.bytes FROM remove_packs x JOIN packs p USING(id) ORDER BY p.id",
            "SELECT key,owner,generation,accessed,retiring FROM release_live ORDER BY key",
            "SELECT r.owner,r.generation,r.position,r.asset FROM release_live l JOIN refs r USING(owner,generation) ORDER BY r.owner,r.generation,r.position",
            "SELECT k.kind,k.key,k.asset FROM keys k JOIN remove_assets x ON x.id=k.asset ORDER BY k.kind,k.key,k.asset",
        ):
            h.update(sql.encode("ascii"))
            for row in db.execute(sql):
                h.update(json.dumps(row,separators=(",",":"),ensure_ascii=False).encode("utf-8"))
                h.update(b"\n")
        h.update(json.dumps(counts,sort_keys=True).encode("utf-8"))
        identity = h.hexdigest()
    return stats, identity


def _is_live_scope(root, scope):
    if not isinstance(scope,str):
        return False
    # The actual path contract is paths.data_dir()/readaloud/live-pending/key/ordinal.
    prefix = os.path.normcase(str(root.parent/"live-pending"))
    scope = os.path.normcase(scope)
    if not scope.startswith(prefix+os.sep):
        return False
    tail = scope[len(prefix)+1:].split(os.sep)
    return len(tail)==2 and bool(_HEX.fullmatch(tail[0])) and tail[1].isdigit()


def read_counts(root, *, parallel=False, allowed=None):
    root = Path(root).resolve()
    if not (root/"pool.sqlite3").is_file():
        return _zero()
    with _audit(background=True):
        pins=corpus_manifest_pins.collect(root,parallel=parallel,allowed=allowed)
        if allowed is not None and not allowed():
            raise corpus_activity.Busy("出现新的合成任务，自动空间扫描已暂缓")
        with _connection(root) as (db, attached):
            return _plan(db,attached,root,pins)[0]


class Snapshot:
    """One asynchronous metadata snapshot per root, no hot-path counters."""
    def __init__(self, reader=read_counts, ttl=_TTL):
        self.reader, self.ttl = reader, ttl
        self.lock = threading.Lock()
        self.root = self.running = None
        self.data = self.at = None
        self.error = None
        self.invalid = True
        self.retry_after = 0.0
        self.epoch = 0

    def get(self, root, *, force=False, auto_refresh=True, read_options=None):
        root=Path(root).resolve()
        with self.lock:
            if root != self.root:
                self.root=root
                self.data=self.at=self.error=None
                self.invalid=True
                self.retry_after=0.0
                self.epoch+=1
            now=time.time()
            stale=self.invalid or self.at is None or now-self.at>=self.ttl
            if self.running is None and (force or (stale and now>=self.retry_after and auto_refresh)):
                self.running=(root,self.epoch)
                try:
                    threading.Thread(target=self._refresh,args=(*self.running,read_options or {}),
                                     daemon=True,name="corpus-space-snapshot").start()
                except RuntimeError:
                    self.running=None
                    self.error="无法启动语料空间刷新，请稍后重试"
                    self.retry_after=now+30
            state=("refreshing" if self.running and self.running[0]==root else
                   "error" if self.error else "ready" if self.data is not None else "empty")
            return dict(state=state,cached_at=_iso(self.at) if self.at is not None else None,
                        stale=bool(stale or state=="refreshing" or self.error),
                        deferred=bool(stale and not auto_refresh and not force and state!="refreshing"),
                        error=self.error,stats=self.data)

    def invalidate(self,root):
        root=Path(root).resolve()
        with self.lock:
            if self.root==root:
                self.invalid=True
                self.epoch+=1
                self.retry_after=0.0
        return self.get(root,force=True)

    def _refresh(self,root,epoch,options):
        try:
            result=self.reader(root,**options)
        except Exception:
            log.warning("corpus space summary unavailable",exc_info=True)
            result=None
        with self.lock:
            self.running=None
            if root==self.root and epoch==self.epoch:
                if result is None:
                    self.error="语料空间刷新失败；保留上次有效统计，请稍后重试"
                    self.retry_after=time.time()+30
                else:
                    self.data,self.at=result,time.time()
                    self.invalid=False
                    self.error=None
                    self.retry_after=0.0


snapshot=Snapshot()


def automatic_refresh_allowed(lib, windows):
    # Existing prefetched windows suggest active use even between GPU
    # calls. A manual read-only refresh can still be explicitly requested.
    if lib.generation_busy() or corpus_activity.active():
        return False
    from ..engines import lifecycle
    with lifecycle.configuration_guard() as active:
        if active:
            return False
    if not windows.cv.acquire(blocking=False):
        return False
    try:
        # Merely inspecting expired windows does not perform I/O.
        windows._purge(time.monotonic())
        return not windows.windows and not any(t.state=="running" for t in windows.tasks.values())
    finally:
        windows.cv.release()


_previews={}
_preview_lock=threading.Lock()


def _assert_idle(lib,windows):
    if lib.generation_busy() or lib._POOL_MIGRATION_ACTIVE:
        raise corpus_activity.Busy("合成或维护任务仍在运行，请结束后再清理")
    with windows.cv:
        windows._purge(time.monotonic())
        if windows.windows or any(t.state=="running" for t in windows.tasks.values()):
            raise corpus_activity.Busy("实时朗读窗口仍可下载或正在生成，请结束任务，等待最后一次请求约3分钟后再清理")
    if not lib._POOL_AUDIO_READ_LOCK.acquire(blocking=False):
        raise corpus_activity.Busy("语料音频正在使用，请稍后重试")
    try:
        if lib._POOL_AUDIO_LEASES:
            raise corpus_activity.Busy("语料音频正在使用，请稍后重试")
    finally:
        lib._POOL_AUDIO_READ_LOCK.release()


def preview(root,lib,windows):
    root=Path(root).resolve()
    _assert_idle(lib,windows)
    if not (root/"pool.sqlite3").is_file():
        return dict(token=None,expires_at=None,**_zero()["deletable"])
    with _audit():
        # Full enumeration and identity revalidation every time. Unchanged
        # chunks reuse verified ID projections; atomic replacements/new or
        # changed files are parsed. Never trust a browser's displayed counts.
        pins=corpus_manifest_pins.collect(root,parallel=True,
                 allowed=lambda:automatic_refresh_allowed(lib,windows))
        _assert_idle(lib,windows)
        with _connection(root) as (db,attached):
            stats,identity=_plan(db,attached,root,pins,fingerprint=True)
    counts=stats["deletable"]
    if not any(counts[k] for k in ("assets","packs","live_recipes")):
        return dict(token=None,expires_at=None,**counts)
    token=secrets.token_urlsafe(32)
    now=time.time()
    with _preview_lock:
        for key,row in list(_previews.items()):
            if row[2]<now:_previews.pop(key,None)
        while len(_previews)>=16:_previews.pop(next(iter(_previews)))
        _previews[token]=(root,identity,now+_PREVIEW_TTL)
    return dict(token=token,expires_at=_iso(now+_PREVIEW_TTL),**counts)


@contextmanager
def _maintenance(lib,windows):
    # The live gate is independent of the GPU/batch locks. It refuses (not
    # waits behind) live activity; new prefetch/create/decode work retries.
    with corpus_activity.maintenance(), ExitStack() as stack:
        _assert_idle(lib,windows)
        for lock in (lib._BOOK_REGISTRATION_LOCK,lib._POOL_MIGRATION_LOCK,lib._POOL_AUDIO_READ_LOCK):
            if not lock.acquire(blocking=False):
                raise corpus_activity.Busy("书籍或语料任务仍在使用数据库，请稍后重试")
            stack.callback(lock.release)
        if lib._POOL_MIGRATION_ACTIVE or lib._POOL_AUDIO_LEASES or not lib.try_acquire_generation_slot():
            raise corpus_activity.Busy("语料生成、迁移或播放中，请稍后重试")
        stack.callback(lib.release_generation_slot)
        # Admission covers generation and reader/migration operations.
        # Check existing lifecycle scopes conservatively; the guard itself
        # is deliberately NOT held over disk IO.
        from ..engines import lifecycle
        with lifecycle.configuration_guard() as active:
            if active:
                raise corpus_activity.Busy("合成或模型任务仍在运行，请稍后重试")
        from . import live_synth
        if not live_synth._LOCK.acquire(blocking=False):
            raise corpus_activity.Busy("实时语料仍在使用，请稍后重试")
        stack.callback(live_synth._LOCK.release)
        yield


def cleanup(root,lib,windows,token):
    root=Path(root).resolve()
    # Single-use token; any contention, conflict or expiry demands another
    # explicit preview, never an implicit retry of a destructive action.
    with _preview_lock:
        receipt=_previews.pop(token,None)
    if not receipt or receipt[0]!=root or time.time()>receipt[2]:
        raise corpus_activity.Busy("清理预览已过期，请重新预览并确认")
    if not (root/"pool.sqlite3").is_file():
        raise corpus_activity.Busy("语料库已变化，请重新预览")
    with _audit(), _maintenance(lib,windows):
        # The file scan is outside the SQL writer transaction but within both
        # main Reader and worker maintenance gates. The actual deletion plan
        # revalidates all current SQL refs under BEGIN IMMEDIATE.
        pins=corpus_manifest_pins.collect(root,parallel=True)
        with _connection(root,write=True) as (db,attached):
            stats,identity=_plan(db,attached,root,pins,fingerprint=True)
            if identity!=receipt[1]:
                raise corpus_activity.Busy("语料或关联已变化，请重新预览并确认")
            counts=stats["deletable"]
            # Use the pool's existing occurrence-ref + exact asset GC
            # invariant, but only within this confirmed candidate scope.
            # Do NOT call global gc() or VACUUM (unrelated rows, WAL truncation).
            refs=db.execute("""DELETE FROM refs WHERE (owner,generation) IN
                          (SELECT owner,generation FROM release_live)""").rowcount
            # Legacy pools may lack the reverse FK index. Build it only in
            # the confirmed maintenance transaction, never during a refresh.
            db.execute("CREATE INDEX IF NOT EXISTS keys_asset ON keys(asset)")
            keys=db.execute("DELETE FROM keys WHERE asset IN (SELECT id FROM remove_assets)").rowcount
            # Recheck the fundamental ref/pending/staging invariant at the
            # DELETE itself, in the same writer transaction (FKs enabled).
            assets=db.execute("""DELETE FROM assets WHERE id IN (SELECT id FROM remove_assets)
                 AND NOT EXISTS(SELECT 1 FROM refs r WHERE r.asset=assets.id)
                 AND NOT EXISTS(SELECT 1 FROM pending_parts q WHERE q.asset=assets.id)
                 AND NOT EXISTS(SELECT 1 FROM staged s WHERE s.asset=assets.id)""").rowcount
            packs=db.execute("""DELETE FROM packs WHERE id IN (SELECT id FROM remove_packs)
                  AND NOT EXISTS(SELECT 1 FROM assets a WHERE a.pack=packs.id)""").rowcount
            live=0
            if attached:
                live=db.execute("""DELETE FROM live.live_recipes WHERE key IN (SELECT key FROM release_live)""").rowcount
            if (refs,keys,assets,packs,live)!=(counts["live_refs"],counts["keys"],counts["assets"],counts["packs"],counts["live_recipes"]):
                raise RuntimeError("清理范围变化，事务已回滚")
    snapshot.invalidate(root)
    return counts

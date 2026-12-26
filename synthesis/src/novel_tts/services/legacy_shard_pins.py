"""Durable exact pins from direct mounts into the existing compressed pool.

Keep the central BLOB untouched. A pin is owned by one admitted reservation/
binding token, not by a sentence. Commit pins before a mount; release only
after the mount is durably gone. The reverse ordering is never allowed.
"""
from contextlib import closing, contextmanager
import hashlib
from pathlib import Path
import sqlite3
from . import corpus_transfer as tr

TABLE="external_shard_pins"
SCHEMA="""
CREATE TABLE IF NOT EXISTS external_shard_pins(
    owner TEXT NOT NULL, pack TEXT NOT NULL REFERENCES packs(id) ON DELETE RESTRICT,
    PRIMARY KEY(owner,pack));
CREATE INDEX IF NOT EXISTS external_shard_pins_pack ON external_shard_pins(pack,owner);
CREATE TRIGGER IF NOT EXISTS external_shard_pin_protect BEFORE DELETE ON packs
WHEN EXISTS(SELECT 1 FROM external_shard_pins WHERE pack=OLD.id)
BEGIN SELECT RAISE(ABORT,'compressed pack is pinned by an authoritative shard mount'); END;
"""


def present(db):
    return db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",(TABLE,)).fetchone() is not None


def unpinned(db,alias="packs"):
    # alias is private source constant, never input.
    if alias not in {"packs","p","k"}:raise ValueError("invalid pack alias")
    return f" AND NOT EXISTS (SELECT 1 FROM external_shard_pins x WHERE x.pack={alias}.id)" if present(db) else ""


class LegacyPoolPins:
    def __init__(self,pool_path,prefix):
        self.path=Path(pool_path).resolve();self.prefix=prefix
        if not isinstance(prefix,str) or not prefix.startswith("direct:") or not prefix.endswith(":"):raise ValueError("invalid direct mount owner namespace")

    def owner(self,token):
        if not isinstance(token,str) or len(token)!=32 or any(x not in "0123456789abcdef" for x in token):raise ValueError("invalid direct pin reservation")
        return self.prefix+token

    def exists(self):
        return self.path.is_file() and not self.path.is_symlink()

    @contextmanager
    def _read(self):
        if not self.exists():raise FileNotFoundError("legacy pool absent")
        with closing(sqlite3.connect(self.path.as_uri()+"?mode=ro",uri=True,timeout=10)) as db:
            db.row_factory=sqlite3.Row;db.execute("BEGIN");yield db

    @contextmanager
    def _write(self):
        if not self.exists():raise FileNotFoundError("legacy pool absent")
        with closing(sqlite3.connect(self.path,timeout=30,isolation_level=None)) as db:
            db.row_factory=sqlite3.Row;db.execute("PRAGMA foreign_keys=ON");db.execute("PRAGMA synchronous=FULL");db.execute("BEGIN IMMEDIATE")
            try:yield db;db.commit()
            except BaseException:db.rollback();raise

    def metadata(self,ids):
        if not self.exists() or not ids:return {}
        with self._read() as db:return {r["id"]:dict(r) for r in tr._existing_rows(db,"packs",",".join(tr._PACK_FIELDS),ids)}

    @staticmethod
    def _verify(db,meta,*,return_bytes=False):
        r=db.execute("SELECT "+",".join(tr._PACK_FIELDS)+",blob FROM packs WHERE id=?",(meta["id"],)).fetchone()
        if r is None or {k:r[k] for k in tr._PACK_FIELDS}!=meta or len(r["blob"])!=meta["bytes"] or hashlib.sha256(r["blob"]).hexdigest()!=meta["id"]:
            raise ValueError("原中央共享压缩包身份/字节不符")
        if return_bytes:return r["blob"]

    def verify(self,metas):
        if not metas:return
        with self._read() as db:
            for m in metas:self._verify(db,m)

    def pin(self,token,metas):
        if not metas:return
        owner=self.owner(token)
        with self._write() as db:
            # DDL is issued as statements within the same transaction, not
            # executescript (whose implicit commit would create a GC race).
            db.execute("CREATE TABLE IF NOT EXISTS external_shard_pins(owner TEXT NOT NULL,pack TEXT NOT NULL REFERENCES packs(id) ON DELETE RESTRICT,PRIMARY KEY(owner,pack))")
            db.execute("CREATE INDEX IF NOT EXISTS external_shard_pins_pack ON external_shard_pins(pack,owner)")
            db.execute("CREATE TRIGGER IF NOT EXISTS external_shard_pin_protect BEFORE DELETE ON packs WHEN EXISTS(SELECT 1 FROM external_shard_pins WHERE pack=OLD.id) BEGIN SELECT RAISE(ABORT,'compressed pack is pinned by an authoritative shard mount'); END")
            db.execute("CREATE TRIGGER IF NOT EXISTS external_shard_pin_immutable BEFORE UPDATE OF id,blob,rate,count,format,bitrate,bytes ON packs WHEN EXISTS(SELECT 1 FROM external_shard_pins WHERE pack=OLD.id) BEGIN SELECT RAISE(ABORT,'compressed pack is immutable while pinned by a shard mount'); END")
            for m in metas:self._verify(db,m)
            db.executemany("INSERT OR IGNORE INTO external_shard_pins VALUES(?,?)",((owner,m["id"]) for m in metas))

    def pins(self,token):
        if not self.exists():return set()
        owner=self.owner(token)
        with self._read() as db:
            if not present(db):return set()
            return {r[0] for r in db.execute("SELECT pack FROM external_shard_pins WHERE owner=?",(owner,))}

    def read_pack(self,pk,meta):
        with self._read() as db:return self._verify(db,meta,return_bytes=True)

    def release(self,token,keep=(),*,collect=False):
        if not self.exists():return 0
        owner=self.owner(token);keep=set(keep)
        with self._write() as db:
            if not present(db):return 0
            old={r[0] for r in db.execute("SELECT pack FROM external_shard_pins WHERE owner=?",(owner,))}
            removed=old-keep
            db.executemany("DELETE FROM external_shard_pins WHERE owner=? AND pack=?",((owner,pk) for pk in removed))
            if collect:
                # Exact old central pack may have lost its last old asset
                # while pinned. Only explicit mount deletion reclaims it.
                db.executemany("DELETE FROM packs WHERE id=? AND NOT EXISTS(SELECT 1 FROM assets WHERE pack=packs.id) AND NOT EXISTS(SELECT 1 FROM external_shard_pins WHERE pack=packs.id)",((pk,) for pk in removed))
            return len(removed)

    def owned_tokens(self):
        if not self.exists():return set()
        with self._read() as db:
            if not present(db):return set()
            return {r[0][len(self.prefix):] for r in db.execute("SELECT DISTINCT owner FROM external_shard_pins WHERE substr(owner,1,?)=?",(len(self.prefix),self.prefix))}


@contextmanager
def central_guard(root):
    marker=Path(root)/"direct-shards"/".ebook-shard-experiment"
    if not marker.exists():
        yield None;return
    # No dependency on Reader or its state for the normal central-only path.
    from reader_app.mounted_corpus import central_write_guard
    with central_write_guard(root) as predicate:yield predicate


def install_insert_guard(db,predicate):
    if predicate is None:
        # A long-lived v1 connection may have had a guard on a previous
        # transaction; drop only our TEMP trigger, not a business table.
        if db.execute("SELECT 1 FROM sqlite_temp_master WHERE type='trigger' AND name='direct_shard_no_duplicate'").fetchone():
            db.execute("DROP TRIGGER temp.direct_shard_no_duplicate")
        return
    db.create_function("direct_shard_conflict",1,predicate)
    db.execute("CREATE TEMP TRIGGER IF NOT EXISTS direct_shard_no_duplicate BEFORE INSERT ON main.packs WHEN direct_shard_conflict(NEW.id) BEGIN SELECT RAISE(ABORT,'压缩包已位于直属分片或预约中，请使用分片同步，不重复保存'); END")

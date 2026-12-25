"""Persistent dependency versions for the local reader's derived coverage index.

Only metadata changes to *watched* published owners/assets are versioned.
The pool writer does not call Python coverage code; SQLite transactional
triggers also cover another process issuing SQL against the same database.
"""
from __future__ import annotations

import sqlite3
import uuid
from contextlib import closing
from pathlib import Path

MAX_WATCH=500_000
META="reader_coverage_meta_v1"
WATCH="reader_coverage_watch_v1"


def _trigger(name,op,table,where,*,suspect="suspect",present="present",kind="asset"):
    names=where
    condition=f"kind='{kind}' AND ({names})"
    return (f"CREATE TRIGGER reader_cov_v1_{name} AFTER {op} ON {table} "
            f"WHEN EXISTS(SELECT 1 FROM {WATCH} WHERE {condition}) BEGIN "
            f"UPDATE {META} SET epoch=epoch+1 WHERE id=1; "
            f"UPDATE {WATCH} SET revision=(SELECT epoch FROM {META} WHERE id=1),"
            f"suspect={suspect},present={present} WHERE {condition}; END")


# Asset IDs and pack IDs are immutable in normal writers. If a tracked asset
# is explicitly overwritten, or an existing pack's BLOB is replaced, do not
# assume it is still the same audio from size alone. Deletion + normal new
# insertion can be checked against newly published recipe metadata again.
TRIGGERS={
    **{f"refs_{op.lower()}":_trigger(f"refs_{op.lower()}",op,"refs",condition,kind="owner")
       for op,condition in (("INSERT","ident=NEW.owner"),("DELETE","ident=OLD.owner"),
                            ("UPDATE","ident=OLD.owner OR ident=NEW.owner"))},
    "asset_insert":_trigger("asset_insert","INSERT","assets","ident=NEW.id",
                            suspect="CASE WHEN present=1 THEN 1 ELSE 0 END",present="1"),
    "asset_delete":_trigger("asset_delete","DELETE","assets","ident=OLD.id",present="0"),
    "asset_update":_trigger("asset_update","UPDATE","assets","ident=OLD.id OR ident=NEW.id",suspect="1"),
    "pack_insert":_trigger("pack_insert","INSERT","packs","ident IN(SELECT id FROM assets WHERE pack=NEW.id)",suspect="1"),
    "pack_delete":_trigger("pack_delete","DELETE","packs","ident IN(SELECT id FROM assets WHERE pack=OLD.id)"),
    "pack_update":_trigger("pack_update","UPDATE","packs","ident IN(SELECT id FROM assets WHERE pack=OLD.id OR pack=NEW.id)",suspect="1"),
    # Deleted derived watch rows cannot silently remove invalidation coverage.
    "watch_delete":f"CREATE TRIGGER reader_cov_v1_watch_delete AFTER DELETE ON {WATCH} BEGIN UPDATE {META} SET instance=lower(hex(randomblob(16))),epoch=epoch+1 WHERE id=1; END",
}


def _open(path,write=False):
    path=Path(path).resolve()
    if not path.is_file():raise FileNotFoundError(path)
    return sqlite3.connect(path.as_uri()+("?mode=rw" if write else "?mode=ro"),
                           uri=True,timeout=.25 if write else 2)


def _normalize(sql):
    return " ".join(str(sql or "").strip().rstrip(";").split()).casefold()


def _installed(db):
    row=db.execute(f"SELECT instance,epoch FROM {META} WHERE id=1").fetchone()
    observed=dict(db.execute("SELECT name,sql FROM sqlite_master WHERE type='trigger' AND name LIKE 'reader_cov_v1_%'"))
    if not row or any(_normalize(observed.get("reader_cov_v1_"+k))!=_normalize(sql) for k,sql in TRIGGERS.items()):
        raise ValueError("coverage journal missing or altered")
    return str(row[0]),int(row[1])


def _identity(path):
    st=Path(path).stat()
    return (str(Path(path).resolve()),int(st.st_dev),int(st.st_ino))


def watch(path,deps):
    """Register watched dependencies before validation, then return commit token.

    Never initialize a new pool or wait on an active long writer. Cap tracking
    rows; if capacity is reached, untracked variants remain uncached.
    """
    deps=sorted(set((str(k),str(v)) for k,v in deps if v))
    if not deps or len(deps)>MAX_WATCH:return None
    try:
        identity=_identity(path)
        with closing(_open(path,True)) as db:
            db.execute("BEGIN IMMEDIATE")
            db.execute(f"CREATE TABLE IF NOT EXISTS {META}(id INTEGER PRIMARY KEY CHECK(id=1),instance TEXT NOT NULL,epoch INTEGER NOT NULL)")
            db.execute(f"CREATE TABLE IF NOT EXISTS {WATCH}(kind TEXT NOT NULL,ident TEXT NOT NULL,revision INTEGER NOT NULL DEFAULT 0,suspect INTEGER NOT NULL DEFAULT 0,present INTEGER NOT NULL DEFAULT 1,PRIMARY KEY(kind,ident))")
            db.execute(f"CREATE INDEX IF NOT EXISTS reader_cov_v1_changes ON {WATCH}(revision)")
            db.execute(f"INSERT OR IGNORE INTO {META} VALUES(1,?,0)",(uuid.uuid4().hex,))
            installed=dict(db.execute("SELECT name,sql FROM sqlite_master WHERE type='trigger' AND name LIKE 'reader_cov_v1_%'"))
            missing=[]
            for name,sql in TRIGGERS.items():
                key="reader_cov_v1_"+name
                if key in installed:
                    if _normalize(installed[key])!=_normalize(sql):raise ValueError("unexpected coverage journal trigger")
                else:missing.append(sql)
            if missing:
                # Cannot bridge a period with missing triggers. Rotate the
                # authority instance so every earlier cached token fails.
                db.execute(f"UPDATE {META} SET instance=?,epoch=0 WHERE id=1",(uuid.uuid4().hex,))
                db.execute(f"UPDATE {WATCH} SET revision=0")
                for sql in missing:db.execute(sql)
            existing=int(db.execute(f"SELECT COUNT(*) FROM {WATCH}").fetchone()[0])
            if existing+len(deps)>MAX_WATCH:
                # Correct cap even when most dependencies were already watched.
                extra=0
                for start in range(0,len(deps),256):
                    part=deps[start:start+256];values=",".join("(?,?)" for _ in part)
                    found=db.execute(f"WITH wanted(kind,ident) AS (VALUES {values}) SELECT COUNT(*) FROM wanted w JOIN {WATCH} v USING(kind,ident)",[x for pair in part for x in pair]).fetchone()[0]
                    extra+=len(part)-int(found)
                if existing+extra>MAX_WATCH:return None
            db.executemany(f"INSERT OR IGNORE INTO {WATCH}(kind,ident) VALUES(?,?)",deps)
            instance,seq=_installed(db)
            db.commit()
        return dict(db=list(identity),instance=instance,seq=seq)
    except (OSError,sqlite3.Error,ValueError,TypeError):return None


def _changed(db,seq,deps):
    wanted=set(tuple(x) for x in deps)
    return any(tuple(row) in wanted for row in db.execute(f"SELECT kind,ident FROM {WATCH} WHERE revision>?",(int(seq),)))


def current(path,token,deps):
    """Check only committed changed dependency keys, not per-asset queries."""
    try:
        if token["db"]!=list(_identity(path)):return None
        with closing(_open(path)) as db:
            db.execute("BEGIN")
            instance,seq=_installed(db)
            if instance!=token["instance"] or seq<int(token["seq"]):return None
            if seq>int(token["seq"]) and _changed(db,token["seq"],deps):return None
        return dict(token,seq=seq)
    except (OSError,sqlite3.Error,ValueError,KeyError,TypeError):return None


def suspect(path,deps):
    """Only exceptional overwritten immutable assets are scanned from this tiny subset."""
    try:
        wanted=set(tuple(x) for x in deps)
        with closing(_open(path)) as db:
            _installed(db)
            return bool(wanted.intersection(tuple(row) for row in db.execute(f"SELECT kind,ident FROM {WATCH} WHERE suspect=1")))
    except (OSError,sqlite3.Error,ValueError,TypeError):return True


def exact_refs(path,manifests):
    """Verify every published occurrence, not merely existence of any owner row."""
    result=[False]*len(manifests)
    expected={}
    for i,manifest in enumerate(manifests):
        try:
            owner=(str(manifest["pool_owner"]),str(manifest["pool_generation"]))
            parts=manifest["pool"]["parts"]
            expected[i]=(owner,[(pos,row["asset_id"]) for pos,row in enumerate(parts)])
        except (KeyError,ValueError,TypeError):continue
    if not expected:return result
    try:
        with closing(_open(path)) as db:
            db.execute("BEGIN")
            actual={}
            owners=list(dict.fromkeys(x[0] for x in expected.values()))
            for start in range(0,len(owners),128):
                block=owners[start:start+128];values=",".join("(?,?)" for _ in block)
                for owner,generation,position,asset in db.execute(
                    "WITH wanted(owner,generation) AS (VALUES "+values+") "
                    "SELECT r.owner,r.generation,r.position,r.asset FROM refs r JOIN wanted w USING(owner,generation) "
                    "ORDER BY r.owner,r.generation,r.position",[v for pair in block for v in pair]):
                    actual.setdefault((owner,generation),[]).append((position,asset))
            for i,(owner,parts) in expected.items():result[i]=bool(parts and actual.get(owner)==parts)
        return result
    except (OSError,sqlite3.Error,ValueError,TypeError):return result

"""Persistent terminal sentence failures for reader jobs (paged, no audio mutation)."""
from __future__ import annotations

import hashlib
import json
import sqlite3
from contextlib import closing, nullcontext
from datetime import datetime, timezone
from pathlib import Path


def _now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _connect(path: Path, *, create=False):
    if not create and not path.is_file():
        return None
    if create:
        path.parent.mkdir(parents=True, exist_ok=True)
    db=sqlite3.connect(path,timeout=15)
    db.row_factory=sqlite3.Row
    try:
        if create:
            db.execute("PRAGMA journal_mode=WAL")
            db.executescript("""
                CREATE TABLE IF NOT EXISTS failures(
                  id TEXT PRIMARY KEY, book_id TEXT NOT NULL, book_name TEXT,
                  variant_id TEXT NOT NULL, chapter INTEGER NOT NULL, chapter_title TEXT,
                  chunk INTEGER NOT NULL, sentence_index INTEGER NOT NULL, part_index INTEGER,
                  raw_text TEXT, text TEXT, reason TEXT, message TEXT, attempts INTEGER,
                  retry_count INTEGER, failed_path TEXT, task_id TEXT, batch_id TEXT,
                  status TEXT NOT NULL, first_seen TEXT, last_seen TEXT, resolved_at TEXT,
                  detail TEXT, occurrences INTEGER NOT NULL DEFAULT 1,
                  book_revision TEXT, chapter_revision TEXT, sentence_md5 TEXT,
                  resolution TEXT, replacement_book_id TEXT, sync_id TEXT);
                CREATE INDEX IF NOT EXISTS failure_status_idx ON failures(status,last_seen,id);
                CREATE INDEX IF NOT EXISTS failure_book_idx ON failures(book_id,variant_id,chapter,status,sentence_index);
                CREATE INDEX IF NOT EXISTS failure_job_idx ON failures(task_id);
                CREATE INDEX IF NOT EXISTS failure_batch_idx ON failures(batch_id);
                CREATE TABLE IF NOT EXISTS revision_syncs(
                    sync_id TEXT PRIMARY KEY, request TEXT NOT NULL, result TEXT,
                    status TEXT NOT NULL, created_at TEXT NOT NULL, updated_at TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS quality_audio(
                    chain TEXT PRIMARY KEY, attempt INTEGER NOT NULL, seed INTEGER, path TEXT,
                    status TEXT NOT NULL, rate INTEGER NOT NULL, samples INTEGER NOT NULL, saved_at TEXT NOT NULL);
            """)
            columns = {row[1] for row in db.execute("PRAGMA table_info(failures)")}
            for key in ("book_revision","chapter_revision","sentence_md5","resolution","replacement_book_id","sync_id","diagnostic_chain"):
                if key not in columns:
                    db.execute(f"ALTER TABLE failures ADD COLUMN {key} TEXT")
            db.execute("CREATE INDEX IF NOT EXISTS failure_sync_idx ON failures(sync_id)")
            db.commit()
        return db
    except BaseException:
        db.close()
        raise


def record(path: Path, row: dict, *, retry_identity: str | None = None) -> str:
    # The same unresolved sentence/part is updated on repeat attempts, rather
    # than appending unbounded repeated rows to the job's polling JSON.
    stable=[row[k] for k in ("book_id","variant_id","chapter","sentence_index","part_index")]
    stable.extend([row.get("raw_text",""),row.get("text","")])
    ident=hashlib.sha256(json.dumps(stable,ensure_ascii=False,separators=(",",":")).encode("utf8")).hexdigest()
    data=dict(row,id=ident,status="unresolved",first_seen=_now(),last_seen=_now(),resolved_at=None,
              resolution=None,replacement_book_id=None)
    data["detail"]=json.dumps(row.get("detail") or {},ensure_ascii=False,default=str)
    keys=("id","book_id","book_name","variant_id","chapter","chapter_title","chunk",
          "sentence_index","part_index","raw_text","text","reason","message","attempts",
          "retry_count","failed_path","task_id","batch_id","status","first_seen","last_seen","resolved_at","detail",
          "book_revision","chapter_revision","sentence_md5","resolution","replacement_book_id","diagnostic_chain")
    updates=[k for k in keys if k not in ("id","first_seen","replacement_book_id")]
    pending="EXISTS (SELECT 1 FROM revision_syncs s WHERE s.sync_id=failures.sync_id AND s.status='sync_pending')"
    with closing(_connect(path,create=True)) as db, db:
        if retry_identity is not None:
            db.execute("BEGIN IMMEDIATE")
            # Terminal publication and retirement of the actual failed attempt
            # are one transaction. Replaying a completed transfer is a no-op.
            claimed = db.execute("SELECT payload FROM retry_failures WHERE identity=?",(retry_identity,)).fetchone()
            if claimed is None:
                if db.execute("SELECT 1 FROM failures WHERE id=?",(ident,)).fetchone() is not None:
                    return ident
                raise RuntimeError("Deferred failure identity missing")
            actual=json.loads(claimed["payload"])
            data["diagnostic_chain"]=actual.get("diagnostic_chain")
            detail=dict(row.get("detail") or {})
            # Retain exact failed-attempt identity when the pending ledger is
            # promoted; a manually approved terminal clip must prove its provenance.
            detail["approval_identity"]=retry_identity
            if actual.get("approval_context"):detail["approval_context"]=actual["approval_context"]
            if actual.get("audio_capture_status"):detail["audio_capture_status"]=actual["audio_capture_status"]
            # Snapshot exhaustion evidence from the actual durable ledger in
            # the same transaction that retires it. Never infer from a UI
            # reason string or the number of failed callbacks.
            if (actual.get("seeds")==detail.get("seeds")
                    and ", ".join(actual.get("issues") or [])==row.get("reason")
                    and actual.get("engine_error")==detail.get("engine_error")
                    and actual.get("metrics")==json.loads(json.dumps(detail.get("metrics"),default=str))):
                detail["terminal_retry_proof"]={
                    "budget":actual.get("budget"),
                    "sense_failures":actual.get("sense_failures"),
                    "full_budget_recovery_attempts":actual.get("full_budget_recovery_attempts",0),
                    "full_budget_recovery_pending":actual.get("full_budget_recovery_pending",False),
                    "failure_source":actual.get("failure_source"),"engine_name":actual.get("engine_name"),
                    "rescue_required":actual.get("rescue_required",False),"rescue":actual.get("rescue")}
            data["detail"]=json.dumps(detail,ensure_ascii=False,default=str)
        db.execute(f"""INSERT INTO failures({','.join(keys)}) VALUES ({','.join('?' for _ in keys)})
        ON CONFLICT(id) DO UPDATE SET {','.join(k+'=excluded.'+k for k in updates)},occurrences=failures.occurrences+1,
        replacement_book_id=CASE WHEN {pending} THEN failures.replacement_book_id ELSE NULL END,
        sync_id=CASE WHEN {pending} THEN failures.sync_id ELSE NULL END""",
                   tuple(data.get(k) for k in keys))
        if retry_identity is not None:
            db.execute("DELETE FROM retry_failures WHERE identity=?",(retry_identity,))
    return ident


def _has_sync(db):
    return any(r[1]=="sync_id" for r in db.execute("PRAGMA table_info(failures)"))


def _not_sync_pending(db):
    # Synthesis repair of an old edition must not hide a separately confirmed
    # revision migration that still needs to update local references.
    return (" AND NOT EXISTS (SELECT 1 FROM revision_syncs s WHERE s.sync_id=failures.sync_id AND s.status='sync_pending')"
            if _has_sync(db) else "")


def resolve_chunk(path: Path, book_id: str, variant: str, chapter: int, first: int, sentences: list[str], *, generated=None):
    if generated is not None and not generated:return 0
    # Resolve only exact raw sentence occurrences in an actually published
    # successful block, never merely on a retry request. All its parts passed.
    db=_connect(path)
    if db is None:return 0
    with closing(db) as db, db:
        rows=db.execute("""SELECT id,sentence_index,part_index,raw_text FROM failures
          WHERE book_id=? AND variant_id=? AND chapter=? AND status='unresolved'
          AND sentence_index>=? AND sentence_index<?"""+_not_sync_pending(db),(book_id,variant,chapter,first,first+len(sentences))).fetchall()
        ids=[]
        for r in rows:
            i=r["sentence_index"]-first
            if generated is not None and (i,r["part_index"]) not in generated:continue
            if r["raw_text"]==str(sentences[i]):ids.append(r["id"])
        db.executemany("UPDATE failures SET status='resolved',resolved_at=?,resolution='synthesized' WHERE id=? AND status='unresolved'",
                       [(_now(),i) for i in ids])
        return len(ids)


def query(path: Path, *, offset=0, limit=50, status="unresolved", book_id="", task_id="", _connection=None, _exclude_manual=False):
    offset=max(0,int(offset));limit=max(1,min(200,int(limit)))
    if status not in {"unresolved","resolved","all"}:
        raise ValueError("invalid failure status")
    db=_connection if _connection is not None else _connect(path)
    items=[];total=0
    if db is not None:
        where=[];params=[]
        if status!="all":where.append("status=?");params.append(status)
        if _exclude_manual:where.append("coalesce(resolution,'')!='manual_approved'")
        if book_id:where.append("book_id=?");params.append(book_id)
        if task_id:where.append("(task_id=? OR batch_id=?)");params.extend([task_id,task_id])
        clause=" WHERE "+" AND ".join(where) if where else ""
        with (nullcontext(db) if _connection is not None else closing(db)) as db:
            total=int(db.execute("SELECT count(*) FROM failures"+clause,params).fetchone()[0])
            has_sync=_has_sync(db)
            syncs={}
            for result in db.execute("SELECT * FROM failures"+clause+
                                     " ORDER BY last_seen DESC,id LIMIT ? OFFSET ?",[*params,limit,offset]):
                row=dict(result)
                row["detail"]=json.loads(row.get("detail") or "{}")
                sid=row.get("sync_id")
                if has_sync and sid:
                    if sid not in syncs:
                        syncs[sid]=db.execute("SELECT status,result FROM revision_syncs WHERE sync_id=?",(sid,)).fetchone()
                    sync=syncs[sid]
                    if sync:
                        row["sync_status"]=sync["status"]
                        row["sync_detail"]=json.loads(sync["result"] or "{}")
                row["actionable"] = bool(row.get("status") == "unresolved" and row.get("book_revision")
                                         and row.get("chapter_revision") and row.get("raw_text")
                                         and int(row.get("sentence_index") or 0) >= 0)
                items.append(row)
    return dict(items=items,total=total,offset=offset,limit=limit,has_more=offset+len(items)<total)



def fetch(path: Path, ids: list[str]):
    ids=list(dict.fromkeys(ids))
    if not ids or len(ids)>200 or any(not isinstance(i,str) or len(i)!=64 or any(c not in "0123456789abcdef" for c in i) for i in ids):
        raise ValueError("select 1 to 200 valid failure IDs")
    db=_connect(path)
    if db is None:raise FileNotFoundError("failure records not found")
    with closing(db) as db:
        found={r["id"]:dict(r) for r in db.execute("SELECT * FROM failures WHERE id IN ("+",".join("?" for _ in ids)+")",ids)}
    if len(found)!=len(ids):raise ValueError("selected failure record no longer exists")
    return [found[i] for i in ids]


def resolve_ids(path: Path, ids, *, resolution="synthesized", replacement_book_id=None):
    db=_connect(path)
    if db is None:return 0
    with closing(db) as db, db:
        db.executemany("""UPDATE failures SET status='resolved',resolved_at=?,resolution=?,replacement_book_id=?
                         WHERE id=? AND status='unresolved'"""+_not_sync_pending(db),
                       [(_now(),resolution,replacement_book_id,i) for i in ids])


def prepare_sync(path: Path, ids, request: dict):
    key=[request[k] for k in ("old_book_id","old_md5","new_book_id","new_md5","deletions")]
    if request.get("new_file") is None:
        key.extend(("canonical_sql",request.get("work_id")))
    sid=hashlib.sha256(json.dumps(key,sort_keys=True,separators=(",",":")).encode("utf8")).hexdigest()
    stamp=_now()
    with closing(_connect(path,create=True)) as db, db:
        old=db.execute("SELECT request,status FROM revision_syncs WHERE sync_id=?",(sid,)).fetchone()
        if old is None:
            db.execute("INSERT INTO revision_syncs VALUES(?,?,?,?,?,?)",
                       (sid,json.dumps(request,ensure_ascii=False),None,"sync_pending",stamp,stamp))
        else:
            # Idempotence uses the original confirmed request and canonical TXT.
            request=json.loads(old["request"])
        for i in ids:
            row=db.execute("SELECT status,sync_id FROM failures WHERE id=?",(i,)).fetchone()
            if row is None or row["status"]!="unresolved" or (row["sync_id"] and row["sync_id"]!=sid):
                raise ValueError("failure selection changed or has another pending revision")
            db.execute("UPDATE failures SET sync_id=?,replacement_book_id=? WHERE id=?",
                       (sid,request["new_book_id"],i))
    return sid,request


def finish_sync(path: Path,sid,result: dict):
    status="done" if result.get("status")=="done" else "sync_pending"
    stamp=_now()
    with closing(_connect(path,create=True)) as db, db:
        db.execute("UPDATE revision_syncs SET status=?,result=?,updated_at=? WHERE sync_id=?",
                   (status,json.dumps(result,ensure_ascii=False,default=str),stamp,sid))
        if status=="done":
            db.execute("UPDATE failures SET status='resolved',resolution='deleted_in_revision',resolved_at=? WHERE sync_id=? AND status='unresolved'",
                       (stamp,sid))
        return [r["id"] for r in db.execute("SELECT id FROM failures WHERE sync_id=?",(sid,))]


def pending_syncs(path: Path,ids):
    rows=fetch(path,ids)
    output=[]
    seen=set()
    db=_connect(path)
    if db is None:raise FileNotFoundError("pending revision not found")
    with closing(db) as db:
        for row in rows:
            sid=row.get("sync_id")
            if row.get("status")!="unresolved" or not sid:
                raise ValueError("selected failure has no pending local revision")
            if sid in seen:continue
            saved=db.execute("SELECT request,status FROM revision_syncs WHERE sync_id=?",(sid,)).fetchone()
            if saved is None or saved["status"]!="sync_pending":
                raise ValueError("local revision is not pending")
            seen.add(sid)
            output.append((sid,json.loads(saved["request"])))
    return output


class RetryFailures:
    """Only actual failed attempts, not planned work or unverified audio.

    Identity includes the checkpoint's exact scope, config, group and part key.
    A successful checkpoint is authoritative and can clear a stale failure after
    a crash between commit and removal. Terminal failures use the existing list.
    """
    def __init__(self, path):
        self.path = Path(path)
        self.matched = set()
        self.attempted = 0
        self.on_change = None
        self.audio_capture=None
        from . import review_coord
        review_coord.attach(self)
        with closing(_connect(self.path, create=True)) as db, db:
            db.execute("""CREATE TABLE IF NOT EXISTS retry_failures (
                identity TEXT PRIMARY KEY, payload TEXT NOT NULL)""")
            self.rows = {r["identity"]: json.loads(r["payload"])
                         for r in db.execute("SELECT identity,payload FROM retry_failures")}
        self.by_group = {}
        for key in self.rows:
            self.by_group.setdefault(self.group_id(key),set()).add(key)

    def prepare_audio(self,pcm,rate,text,reason,link_count=1):
        if pcm is None:return None,"no_pcm"
        if self.audio_capture is None:
            from .failure_audio import FailureAudioCapture
            self.audio_capture=FailureAudioCapture(self.path)
        return self.audio_capture.prepare(pcm,rate,text,reason,link_count)

    def close_audio_capture(self):
        if self.audio_capture is not None:self.audio_capture.close()

    @staticmethod
    def group_id(key):
        scope,group,*rest = json.loads(key)
        return scope,tuple(group)

    @staticmethod
    def key(scope, group_key, group_hash, config_key, ident, part_key):
        return json.dumps([str(scope), list(group_key), group_hash, config_key,
                           list(ident), part_key], ensure_ascii=False, separators=(",", ":"))

    def get(self, key):
        value = self.rows.get(key)
        if value is not None:
            self.matched.add(key)
        return value

    def select(self, scope_chunks):
        # Actual previously attempted failures in the selected book/chunks;
        # exact config/part identity revalidated when frontend scans each.
        for scope_chunk in scope_chunks:
            self.matched.update(self.by_group.get(scope_chunk,()))

    def revalidate(self, scope, group, valid_keys, *, strict=False):
        unmatched=self.by_group.get((str(scope),tuple(group)),set())-valid_keys
        if strict and unmatched.intersection(self.matched):
            raise RuntimeError("Deferred retry frontend identity changed within the task")
        self.matched.difference_update(unmatched)

    def put_many(self, records):
        with closing(_connect(self.path)) as db, db:
            db.executemany("INSERT OR REPLACE INTO retry_failures VALUES (?,?)",
                           [(k,json.dumps(v,ensure_ascii=False,default=str)) for k,v in records.items()])
        self.rows.update(records)
        self.matched.update(records)
        for key in records:
            self.by_group.setdefault(self.group_id(key),set()).add(key)
        if self.on_change is not None:
            self.on_change()

    def record_rescue_success(self,key,receipt,asset_id,seed):
        """Bounded completion audit: only called after the exact checkpoint commits.

        The original deferred row still exists until its normal retirement;
        a crash between audit and retirement replays this identical receipt.
        """
        if receipt.get("status")!="hard_pass_pending_commit" or receipt.get("seed")!=seed:
            raise ValueError("rescue checkpoint does not match recorded physical attempt")
        payload=dict(receipt,status="hard_pass",asset_id=asset_id)
        with closing(_connect(self.path)) as db, db:
            db.execute("CREATE TABLE IF NOT EXISTS retry_rescue_success(identity TEXT PRIMARY KEY,payload TEXT NOT NULL)")
            db.execute("INSERT OR REPLACE INTO retry_rescue_success VALUES (?,?)",(key,json.dumps(payload,ensure_ascii=False)))

    def remove(self, key):
        if key not in self.rows:
            return
        with closing(_connect(self.path)) as db, db:
            db.execute("DELETE FROM retry_failures WHERE identity=?", (key,))
        self.rows.pop(key, None)
        group = self.group_id(key)
        self.by_group[group].discard(key)
        if not self.by_group[group]:
            self.by_group.pop(group)
        self.matched.discard(key)
        if self.on_change is not None:
            self.on_change()

    def pending(self):
        return len(self.matched)

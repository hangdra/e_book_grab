"""Explicit SQL-authority retirement of redundant derived text only.

No source, corpus manifest, audio, SQLite asset or reference is removed.
The worker has a separate exact ownership check and cannot retire a current ID.
"""
from __future__ import annotations
import http.client,json,re
from uuid import UUID
from .errors import ApiError


def explicit(server,body):
    work=str(body.get("work_id") or "");book=str(body.get("book_id") or "");md5=str(body.get("book_md5") or "")
    try:UUID(work)
    except ValueError as exc:raise ApiError("invalid work_id",400) from exc
    if body.get("confirm") is not True or not re.fullmatch(r"bk_[a-f0-9]{32}",book) or not re.fullmatch(r"[a-f0-9]{32}",md5):
        raise ApiError("explicit confirmation and exact historical identity required",400)
    service=server.service;target=server.local_speech.proxy_target()
    if not target:raise ApiError("local worker unavailable; retry later",409)
    with service._state_lock:
        current=service.canonical_list()
        protected=[str(row.get("book_id") or row.get("tts_book_id")) for row in current]
        if book in protected:raise ApiError("current canonical content cannot be retired",409)
        if any(row.get("work_id")==work and not row.get("complete") for row in current):
            raise ApiError("current canonical work incomplete; cannot verify retirement",409)
        payload=json.dumps(dict(work_id=work,protected_ids=protected,book_id=book,book_md5=md5)).encode("utf8")
        conn=http.client.HTTPConnection(target[0],int(target[1]),timeout=120)
        try:
            conn.request("POST","/api/v1/reader/internal/canonical-retire",body=payload,
                headers={"Content-Type":"application/json","X-Local-Revision-Token":server.local_speech.revision_token})
            response=conn.getresponse();data=json.loads(response.read())
        except (OSError,ValueError,http.client.HTTPException) as exc:raise ApiError(str(exc),503) from exc
        finally:conn.close()
        if response.status!=200:raise ApiError(str(data.get("detail") or "worker retirement failed"),response.status)
        if not data.get("retired"):raise ApiError("historical derived snapshot not proven",409)
        return data


def _reader_plan(server,work,book,digest):
    """Only an exact, empty historical reader view is removable here."""
    import hashlib,sqlite3
    from contextlib import closing
    from pathlib import Path
    shelf=server.library;root=shelf.books_file.parent
    doc=json.loads(shelf.books_file.read_text(encoding="utf8"));ids={book}|({work,"legacy-audio:"+work} if work else set())
    if any(r.get("work_id") in ids or r.get("canonical_ref") in ids or r.get("book_id")==book for r in doc.get("books",[])):
        raise ApiError("current reader reference protects this historical ID",409)
    selected=[]
    for r in doc.get("legacy_audio_views",[]):
        related=r.get("book_id")==book or r.get("tts_book_id")==book or (work and r.get("work_id")==work)
        if not related:continue
        if r.get("book_id")!=book or r.get("book_md5")!=digest or r.get("work_id")!=work or r.get("canonical_ref")!=work:
            raise ApiError("ambiguous historical reader view",409)
        for field in ("book_path","audio_dir"):
            path=shelf.resolve_user_path(r.get(field))
            if path is None and r.get(field):raise ApiError("unverified historical path",409)
            if path is not None and (path.exists() or not path.resolve().is_relative_to(root.resolve())):raise ApiError("historical reader data exists or path cannot be verified",409)
        selected.append(r);ids.add(str(r["id"]));ids.update(map(str,r.get("legacy_ids") or []))
    dbpath=root/"reading.sqlite3"
    if dbpath.exists():
        with closing(sqlite3.connect(dbpath.resolve().as_uri()+"?mode=ro",uri=True)) as db:
            for table in ("shelf_speech","clip_files","shelf_sentence_audio","editions","sections","corrections","edited_positions"):
                columns=[x[1] for x in db.execute("PRAGMA table_info("+table+")")]
                for column in ("book","book_id"):
                    if column in columns and db.execute(f"SELECT 1 FROM {table} WHERE {column} IN (SELECT value FROM json_each(?)) LIMIT 1",(json.dumps(sorted(ids)),)).fetchone():
                        raise ApiError("reader records still reference historical book",409)
    for path in (root/"bookmarks.json",root/"progress.json"):
        if path.exists() and any(key in path.read_text(encoding="utf8") for key in ids):raise ApiError("reader progress/bookmarks still reference historical book",409)
    digest_token=hashlib.sha256(json.dumps(selected,sort_keys=True,separators=(",",":"),ensure_ascii=False).encode()).hexdigest()
    return doc,selected,digest_token


def purge(server,body,preview=False,allow_standalone=False,expected_source_sha=None):
    from reader_app.server import write_json_file
    work=str(body.get("work_id") or "");book=str(body.get("book_id") or "");md5=str(body.get("book_md5") or "")
    try:
        if work or not allow_standalone:UUID(work)
    except ValueError as exc:raise ApiError("invalid work_id",400) from exc
    if not re.fullmatch(r"bk_[a-f0-9]{32}",book) or not re.fullmatch(r"[a-f0-9]{32}",md5):raise ApiError("exact identity required",400)
    if not preview and (body.get("confirm") is not True or not body.get("token") or not body.get("reader_token")):
        raise ApiError("explicit preview confirmation required",400)
    service=server.service;target=server.local_speech.proxy_target()
    if not target:raise ApiError("local worker unavailable",409)
    with server.library.sync_guard,service._state_lock,server.library.lock:
        if server.library._running_sync_jobs_locked() or server.library._queued_sync_jobs_locked():
            raise ApiError("reader synchronization active or queued",409)
        current=service.canonical_list();protected=[str(r.get("book_id") or r.get("tts_book_id")) for r in current]
        if book in protected or any(r.get("work_id")==work and not r.get("complete") for r in current):raise ApiError("current canonical content protected",409)
        doc,views,reader_token=_reader_plan(server,work,book,md5)
        def request_worker(is_preview):
            data=dict(work_id=work,book_id=book,book_md5=md5,protected_ids=protected,token=body.get("token"),confirm=not is_preview)
            conn=http.client.HTTPConnection(target[0],int(target[1]),timeout=600)
            try:
                conn.request("POST","/api/v1/reader/internal/canonical-purge"+("/preview" if is_preview else ""),body=json.dumps(data).encode(),
                    headers={"Content-Type":"application/json","X-Local-Revision-Token":server.local_speech.revision_token})
                response=conn.getresponse();result=json.loads(response.read())
            except (OSError,ValueError,http.client.HTTPException) as exc:raise ApiError(str(exc),503) from exc
            finally:conn.close()
            if response.status!=200:raise ApiError(str(result.get("detail") or "worker purge not completed"),response.status)
            return result
        result=request_worker(True)
        if expected_source_sha and result.get("source_sha256")!=expected_source_sha:raise ApiError("standalone source proof changed; preview again",409)
        if not preview:
            if result.get("token")!=body["token"]:raise ApiError("worker preview changed; confirm again",409)
            if views and reader_token!=body["reader_token"]:raise ApiError("historical reader view changed; preview again",409)
            if views:
                doc["legacy_audio_views"]=[r for r in doc.get("legacy_audio_views",[]) if r not in views]
                write_json_file(server.library.books_file,doc,backup=False);server.library.clips.next_scan=0
            result=request_worker(False)
        result.update(reader_token=reader_token,reader_empty_views=len(views))
        return result

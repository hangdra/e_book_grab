"""Management first paint and bounded local corpus summaries.

Directory reads only current SQL identity headers and revision-verified persisted
chapter summaries. Full source/audio inspection is a separate bounded request;
legacy /state callers retain their complete contract.
"""
from __future__ import annotations

import threading
import time
import sqlite3
from .server import APP_ID, APP_VERSION, Library, ApiError, now_iso, read_json_file, write_json_file

DETAIL_LIMIT=4
_LOCK_CREATION=threading.Lock()


def _row_inputs(shelf,keys=None,*,remember=True):
    """Read the directory + reader metadata without reading book bodies or audio."""
    books_doc=read_json_file(shelf.books_file,{"version":1,"books":[]})
    saved=[b for b in books_doc.get("books",[]) if isinstance(b,dict)]
    wanted=set(keys) if keys is not None else None
    service=getattr(shelf,"canonical_service",None)
    if service is None:
        return books_doc,[(b,None,True) for b in saved if wanted is None or b.get("id") in wanted]
    from ebook_crawler.canonical import directory_headers
    headers=directory_headers(service,keys)
    by_ref={}
    for b in saved:
        ref=b.get("canonical_ref")
        if ref and (ref not in by_ref or ref==b.get("id")):by_ref[ref]=b
    current=[];known=set()
    for snap in headers:
        work=snap["work_id"];known.add(work)
        prior=by_ref.get(work) or {}
        memory=shelf._canonical_rows.get(work) or {}
        exact=(memory.get("revision")==snap.get("revision") and memory.get("book_md5")==snap.get("book_md5") and memory.get("identity"))
        verified=memory["identity"] if exact and snap.get("revision") else shelf._verified_persisted_identity(snap,prior)
        if verified is not None:
            snap=dict(snap,identity=verified)
            # Only verified headers are memoized, enabling old remote/detail
            # paths to avoid parsing every book again on first visit.
            if remember:shelf._remember_snapshot(snap)
        b=shelf._view_row(snap,prior)
        current.append((b,snap,verified is not None or not snap.get("complete")))
    for old in saved:
        # Hidden legacy-audio views are never promoted back to current books.
        if old.get("canonical_ref") or str(old.get("id") or "") in known:continue
        if wanted is None or old.get("id") in wanted:current.append((old,None,True))
    return books_doc,current


def _public(shelf,row,header,identity_ready,progress,*,scan):
    value=Library._book_public(shelf,row,progress,audio_scan=scan,canonical_header=header)
    if header is not None:
        value.update(shelf._canonical_payload(header),canonical_ref=header["work_id"],
                     legacy_ids=row.get("legacy_ids",[]),book_exists=True,book_modified=header.get("updated_at"))
    value["identity_pending"]=not identity_ready
    if not identity_ready and value.get("identity"):
        # Current MD5 may be known even though chapter/sentence counts have not
        # been resolved. Zero is not a valid substitute for missing metrics.
        value["identity"].update(chapters=None,sentences=None,chars=None,stale=False)
    return value


def directory(shelf):
    # Atomic JSON snapshots and one SQL read transaction; no shared writer lock.
    # Header-only requests never populate or mutate the canonical cache.
    book_doc,rows=_row_inputs(shelf,remember=False)
    progress_doc=read_json_file(shelf.progress_file,{"version":1,"items":{}})
    bookmarks_doc=read_json_file(shelf.bookmarks_file,{"version":1,"items":{}})
    services_doc=read_json_file(shelf.services_file,shelf._seed_services())
    settings=read_json_file(shelf.settings_file,shelf._seed_settings())
    progress=progress_doc.get("items") or {}
    by_id={r[0]["id"]:r for r in rows}
    ordered=shelf._ordered_books([r[0] for r in rows],book_doc.get("book_order"))
    public=[_public(shelf,*by_id[r["id"]],progress,scan=False) for r in ordered]
    services=[shelf._service_public(s) for s in services_doc.get("services",[]) if isinstance(s,dict)]
    services.sort(key=lambda s:(not bool(s.get("is_default")),str(s.get("created_at") or "")))
    return dict(app=APP_ID,version=APP_VERSION,server_time=now_iso(),data_dir=str(shelf.dir),directory_only=True,
                books=public,services=services,progress=progress,bookmarks=bookmarks_doc.get("items") or {},settings=settings,
                stats=dict(books=len(public),with_audio=None,audio_checked=0,services=len(services),
                           missing_books=sum(not b.get("book_exists") for b in public)))


def reader_row(shelf,key):
    # Resolve explicit saved reader aliases, never a title or fuzzy hash;
    # currently registered canonical work IDs are the authoritative rows.
    if getattr(shelf,"canonical_service",None) is not None:
        key=shelf._resolve_reader_id(key)
    _,rows=_row_inputs(shelf,[key],remember=False)
    found=next((entry for entry in rows if str(entry[0].get("id"))==str(key)),None)
    if found is None:raise ApiError(404,"书库里没有这本书")
    return found


def book_header(shelf,key):
    row,header,ready=reader_row(shelf,key)
    progress=read_json_file(shelf.progress_file,{"items":{}}).get("items") or {}
    return _public(shelf,row,header,ready,progress,scan=False)


def _confirm_summaries(shelf,headers,result):
    """Persist only changed, exact current derived summaries; nothing in first paint."""
    if not headers:return
    from ebook_crawler.canonical import directory_headers
    # Derived-summary maintenance may wait until a later refresh. Do not
    # hold an otherwise completed statistics response behind a writer.
    if not shelf.lock.acquire(blocking=False):return
    try:
        current={r["work_id"]:r for r in directory_headers(shelf.canonical_service,list(headers))}
        doc=read_json_file(shelf.books_file,{"version":1,"books":[]});books=doc.setdefault("books",[]);changed=False
        for key,header in headers.items():
            # A late writer must not materialize the previous revision or cause
            # the newly resolved stats to masquerade as the current directory.
            if not current.get(key) or current[key].get("revision")!=header.get("revision"):
                for i,item in enumerate(result):
                    if item.get("id")==key:result[i]=dict(id=key,detail_state="stale")
                continue
            candidates=[b for b in books if b.get("canonical_ref")==key]
            prior=candidates[0] if len(candidates)==1 and candidates[0].get("id")==key else None
            if prior is None and (candidates or any(b.get("id")==key for b in books)):
                continue # existing explicit legacy alias migration owns these rows
            if shelf._verified_persisted_identity(header,prior) is not None:continue
            if not header.get("complete") or not header.get("identity"):continue
            saved=shelf._view_row(header,prior)
            if prior is None:books.append(saved)
            else:prior.update(saved)
            changed=True
        if changed:write_json_file(shelf.books_file,doc,backup=False)
    finally:shelf.lock.release()


def details(shelf,keys):
    from ebook_crawler.errors import ApiError as CrawlError
    keys=list(dict.fromkeys(k.strip() for k in keys if k.strip()))
    if not keys or len(keys)>DETAIL_LIMIT or any(len(k)>128 for k in keys):
        raise ApiError(400,f"每次查询1–{DETAIL_LIMIT}本书的朗读统计")
    with _LOCK_CREATION:
        if not hasattr(shelf,"_manage_details_guard"):
            shelf._manage_details_guard=threading.Lock()
        guard=shelf._manage_details_guard
    if not guard.acquire(blocking=False):return dict(books=[],busy=True,retry_after_ms=400)
    try:
        _,rows=_row_inputs(shelf,keys,remember=False)
        progress=read_json_file(shelf.progress_file,{"items":{}}).get("items") or {}
        by_id={r[0]["id"]:r for r in rows};result=[];resolved={};deferred=[]
        started=time.monotonic()
        for offset,key in enumerate(keys):
            if result and time.monotonic()-started>=2.0:
                deferred=keys[offset:];break
            if key not in by_id:
                result.append(dict(id=key,detail_state="stale"));continue
            row,header,identity_ready=by_id[key]
            try:
                # Missing derived summaries are computed for this requested
                # book only, not the entire catalog; no body is sent to UI.
                needs_persist=False
                if header is not None and not identity_ready:
                    from ebook_crawler.canonical import directory_headers,reader_snapshot
                    work=header["work_id"]
                    if header.get("revision"):
                        header=reader_snapshot(shelf.canonical_service,work)
                    else:
                        # A lost authoritative hash needs a real cache commit;
                        # never block the statistics queue on an occupied writer.
                        if not shelf.lock.acquire(blocking=False):
                            raise ApiError(503,"正文身份待确认，写入忙，请稍后刷新")
                        try:header=shelf._canonical_call("canonical_snapshot",work)
                        finally:shelf.lock.release()
                    fresh=directory_headers(shelf.canonical_service,[work])
                    if not fresh or fresh[0].get("revision")!=header.get("revision"):
                        result.append(dict(id=key,detail_state="stale"));continue
                    row=shelf._view_row(header,row);identity_ready=True;needs_persist=True
                    header={k:v for k,v in header.items() if k not in ("text","parsed","chapters","volumes","registered_chapters","split_offsets")}
                # Do not hold the crawler/reader write lock across filesystem
                # traversal, manifest checks or audio interval calculations.
                public=_public(shelf,row,header,identity_ready,progress,scan=True)
                if header is not None:
                    from ebook_crawler.canonical import directory_headers
                    fresh=directory_headers(shelf.canonical_service,[header["work_id"]])
                    if not fresh or fresh[0].get("revision")!=header.get("revision"):
                        result.append(dict(id=key,detail_state="stale"));continue
                public.update(detail_state="ready",audio_checked_at=now_iso())
                result.append(public)
                if header is not None and needs_persist:resolved[key]=header
            except (ApiError,CrawlError,OSError,ValueError,KeyError,TypeError,sqlite3.Error) as exc:
                result.append(dict(id=key,revision=(header or {}).get("revision"),detail_state="error",error=str(exc)[:300]))
        _confirm_summaries(shelf,resolved,result)
        return dict(books=result,busy=False,deferred=deferred)
    finally:guard.release()

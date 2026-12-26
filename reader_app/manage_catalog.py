"""Management first paint and bounded local corpus summaries.

Directory reads only current SQL identity headers and revision-verified persisted
chapter summaries. Full source/audio inspection is a separate bounded request;
legacy /state callers retain their complete contract.
"""
from __future__ import annotations

import threading
import time
import sqlite3
import uuid
from collections import deque,OrderedDict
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


def _public(shelf,row,header,identity_ready,progress,*,scan,cache_only=False,defer_writers=False,stats_out=None,stats_precomputed=None):
    value=Library._book_public(shelf,row,progress,audio_scan=scan,canonical_header=header,audio_cache_only=cache_only,audio_defer_writers=defer_writers,audio_payload_sizes=scan,audio_stats_out=stats_out,audio_allow_partial_sizes=cache_only,audio_precomputed_stats=stats_precomputed)
    if header is not None:
        value.update(shelf._canonical_payload(header),canonical_ref=header["work_id"],
                     legacy_ids=row.get("legacy_ids",[]),book_exists=True,book_modified=header.get("updated_at"))
    value["identity_pending"]=not identity_ready
    if not identity_ready and value.get("identity"):
        # Current MD5 may be known even though chapter/sentence counts have not
        # been resolved. Zero is not a valid substitute for missing metrics.
        value["identity"].update(chapters=None,sentences=None,chars=None,stale=False)
    return value


def _observed_cards(shelf,public,rows):
    from .stats_cache import previous_cards,_CARD_FIELDS
    previous_cards(shelf,public)
    manager=getattr(shelf,"_manage_detail_jobs",None)
    if manager is None:return
    for item in public:
        entry=rows.get(item["id"])
        if not entry:continue
        value=manager.observed(item["id"],_scope(shelf,*entry[:2]))
        if value and value.get("audio_checked_at") and (not item.get("audio_checked_at") or value["audio_checked_at"]>=item["audio_checked_at"]):
            item.update({k:value.get(k) for k in _CARD_FIELDS},audio_checked_at=value["audio_checked_at"],audio_stat="previous",audio_snapshot=value.get("audio_snapshot",False))


def directory(shelf,*,with_audio_snapshot=False):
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
    if with_audio_snapshot:
        _observed_cards(shelf,public,by_id)
        active,writing=active_audio_writers(shelf)
        for item in public:
            if item["id"] in active:
                item.update(audio_stat="waiting",audio_stat_error="本书朗读任务运行中；完成后核验已提交数据")
        # Inform the UI whether to resume prior deferred estimates after the
        # writer releases; no global statistics poll is needed during writes.
    else:active,writing=set(),False
    services=[shelf._service_public(s) for s in services_doc.get("services",[]) if isinstance(s,dict)]
    services.sort(key=lambda s:(not bool(s.get("is_default")),str(s.get("created_at") or "")))
    return dict(app=APP_ID,version=APP_VERSION,server_time=now_iso(),data_dir=str(shelf.dir),directory_only=True,
                books=public,services=services,progress=progress,bookmarks=bookmarks_doc.get("items") or {},settings=settings,
                audio_writing=writing,audio_writing_books=sorted(active),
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


def book_snapshot(shelf,key):
    row,header,ready=reader_row(shelf,key)
    progress=read_json_file(shelf.progress_file,{"items":{}}).get("items") or {}
    public=_public(shelf,row,header,ready,progress,scan=False)
    _observed_cards(shelf,[public],{row["id"]:(row,header,ready)})
    return public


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


def active_audio_writers(shelf):
    """Best-effort small job snapshot; never wait behind a producer lock."""
    lock=getattr(shelf,"sync_guard",None)
    if lock is None:return set(),False
    if not lock.acquire(blocking=False):return set(),True
    try:
        active={str(j.get("book_id")) for j in shelf._running_sync_jobs_locked() if j.get("book_id")}
        return active,bool(active)
    finally:lock.release()


# A management HTTP request must never perform a corpus scan. Two independent
# one-slot workers separate cache-only proofs from slow cold verification. Job
# state survives browser reload/disconnection; verified values survive process
# restart through the existing durable derived index.
MAX_DETAIL_JOBS=512
DETAIL_POLL_LIMIT=64


def _scope(shelf,row,header):
    content=row.get("content") or {}
    source=None
    if header is None:
        path=shelf.resolve_user_path(row.get("book_path"))
        try:
            st=path.stat() if path else None
            if st:source=(st.st_size,st.st_mtime_ns,st.st_ctime_ns)
        except OSError:pass
    return (str(row.get("id")),(header or {}).get("revision") or row.get("revision"),
            (header or {}).get("book_md5") or content.get("book_md5"),
            (header or {}).get("book_id") or content.get("book_id_candidate"),str(shelf.resolve_audio(row) or ""),source)


def _compute_detail(shelf,key,scope,*,cache_only):
    from .stats_cache import CachePending,remember_card
    from ebook_crawler.errors import ApiError as CrawlError
    from ebook_crawler.canonical import directory_headers,reader_snapshot
    _,rows=_row_inputs(shelf,[key],remember=False)
    if not rows:return dict(id=key,detail_state="stale")
    row,header,identity_ready=rows[0]
    if _scope(shelf,row,header)!=scope:return dict(id=key,detail_state="stale")
    active,writing=active_audio_writers(shelf)
    if key in active or writing and not cache_only:
        return dict(id=key,revision=scope[1],detail_state="waiting",error="朗读任务正在写入；完成后核验已提交数据",retry_after_ms=15000)
    progress=read_json_file(shelf.progress_file,{"items":{}}).get("items") or {}
    needs_persist=False
    try:
        if header is not None and not identity_ready:
            if cache_only:raise CachePending("正文摘要待核验")
            work=header["work_id"]
            if header.get("revision"):
                header=reader_snapshot(shelf.canonical_service,work)
            else:
                if not shelf.lock.acquire(blocking=False):raise ApiError(503,"正文身份待确认，写入忙，请稍后刷新")
                try:header=shelf._canonical_call("canonical_snapshot",work)
                finally:shelf.lock.release()
            fresh=directory_headers(shelf.canonical_service,[work])
            if not fresh or fresh[0].get("revision")!=header.get("revision"):
                return dict(id=key,detail_state="stale")
            row=shelf._view_row(header,row);identity_ready=True;needs_persist=True
            header={k:v for k,v in header.items() if k not in ("text","parsed","chapters","volumes","registered_chapters","split_offsets")}
        captured={}
        public=_public(shelf,row,header,identity_ready,progress,scan=True,cache_only=cache_only,defer_writers=True,stats_out=captured)
        if header is not None:
            fresh=directory_headers(shelf.canonical_service,[header["work_id"]])
            if not fresh or fresh[0].get("revision")!=header.get("revision"):
                return dict(id=key,detail_state="stale")
        _,latest=_row_inputs(shelf,[key],remember=False)
        if not latest:return dict(id=key,detail_state="stale")
        new_scope=_scope(shelf,*latest[0][:2])
        if (header is None and new_scope!=scope) or (header is not None and (new_scope[1]!=header.get("revision") or new_scope[4]!=scope[4])):
            return dict(id=key,detail_state="stale")
        public.update(detail_state="ready",audio_checked_at=now_iso(),audio_snapshot=public.get("audio_coverage_known") is True)
        result=[public]
        if needs_persist:_confirm_summaries(shelf,{key:header},result)
        if result[0]["detail_state"]=="ready":
            remember_card(shelf,public)
            public["_local_matrix"]={"map":captured.get("verified_local_map",{}),"known":captured.get("current_known",captured.get("known",False)),
                                     "errors":captured.get("current_errors",captured.get("errors",[])),"historical_keys":captured.get("historical_keys",[]),
                                     "all_scopes_known":captured.get("known",False)}
            if cache_only and captured.get("payload_sizes_pending"):public["_size_pending"]=True
        return result[0]
    except CachePending:
        if cache_only:raise
        return dict(id=key,revision=scope[1],detail_state="waiting",error="朗读语料正在变化；稍后核验",retry_after_ms=15000)
    except (ApiError,CrawlError,OSError,ValueError,KeyError,TypeError,sqlite3.Error) as exc:
        _,writing=active_audio_writers(shelf)
        if writing or getattr(exc,"status",None)==503 or isinstance(exc,sqlite3.OperationalError):
            return dict(id=key,revision=scope[1],detail_state="waiting",error=str(exc)[:220],retry_after_ms=15000)
        return dict(id=key,revision=scope[1],detail_state="error",error=str(exc)[:300])


class _DetailJobs:
    def __init__(self,shelf):
        self.shelf=shelf;self.lock=threading.Lock();self.jobs={};self.local_matrices=OrderedDict()
        self.queues={"fast":deque(),"cold":deque()};self.threads={"fast":None,"cold":None}

    def _enqueue_locked(self,job,lane):
        job.update(state="queued",lane=lane,updated=time.monotonic(),started=None)
        self.queues[lane].append(job)
        if self.threads[lane] is None:
            t=threading.Thread(target=self._run,args=(lane,),name="ebook-manage-stat-"+lane,daemon=True)
            self.threads[lane]=t;t.start()

    def _current_locked(self,job):return self.jobs.get(job["key"]) is job

    def _run(self,lane):
        while True:
            with self.lock:
                q=self.queues[lane]
                job=q.popleft() if q else None
                if job is None:
                    self.threads[lane]=None;return
                if not self._current_locked(job):continue
                job.update(state="running",started=time.monotonic(),updated=time.monotonic())
            try:
                value=_compute_detail(self.shelf,job["key"],job["scope"],cache_only=lane=="fast")
            except Exception as exc:
                from .stats_cache import CachePending
                if isinstance(exc,CachePending) and lane=="fast":
                    active,writing=active_audio_writers(self.shelf)
                    with self.lock:
                        if not self._current_locked(job):continue
                        if not writing:
                            self._enqueue_locked(job,"cold");continue
                    value=dict(id=job["key"],revision=job["scope"][1],detail_state="waiting",error="朗读任务正在写入；结束后核验",retry_after_ms=15000)
                else:
                    # A background exception must become observable, never
                    # leave a permanent running row or terminate all work.
                    from .server import LOG
                    LOG.exception("管理朗读统计后台核验失败: %s",job["key"])
                    value=dict(id=job["key"],revision=job["scope"][1],detail_state="error",error=str(exc)[:300] or type(exc).__name__)
            with self.lock:
                if self._current_locked(job):
                    matrix=value.pop("_local_matrix",None);size_pending=value.pop("_size_pending",False)
                    if matrix is not None:
                        self.local_matrices[job["key"]]=(job["scope"],job["id"],matrix)
                        self.local_matrices.move_to_end(job["key"])
                        while len(self.local_matrices)>24:self.local_matrices.popitem(last=False)
                    job.update(state=value["detail_state"],result=value,updated=time.monotonic())
                    if size_pending and lane=="fast" and value["detail_state"]=="ready":
                        self._enqueue_locked(job,"cold")

    def _public_locked(self,job):
        state=job["state"]
        info=dict(detail_job_id=job["id"],detail_phase=job["lane"],detail_state=state,
                  detail_elapsed_ms=round(((time.monotonic() if state in ("queued","running") else job["updated"])-job["created"])*1000),id=job["key"],revision=job["scope"][1])
        if state in ("queued","running"):
            info.update(retry_after_ms=2500,error=("正在核对缓存" if job["lane"]=="fast" else ("长书语料后台核验中" if state=="running" else "等待后台核验槽位")))
        else:
            info.update(job.get("result") or {})
        return info

    def observed(self,key,scope):
        with self.lock:
            job=self.jobs.get(key)
            if not job or job["scope"]!=scope:return None
            row=job.get("result") or {}
            return dict(row) if row.get("detail_state")=="ready" else None

    def matrix(self,key,scope,job_id):
        with self.lock:
            item=self.local_matrices.get(key)
            if not item or item[0]!=scope:return None,False,None
            self.local_matrices.move_to_end(key)
            job=self.jobs.get(key)
            return item[2],item[1]==job_id,(job or {}).get("result")

    def request(self,rows,keys,*,refresh=False,poll=False):
        now=time.monotonic();active,writing=active_audio_writers(self.shelf);out=[]
        with self.lock:
            for key in keys:
                if key not in rows:
                    self.jobs.pop(key,None);out.append(dict(id=key,detail_state="stale"));continue
                row,header,_=rows[key];scope=_scope(self.shelf,row,header)
                current=self.jobs.get(key)
                if current is not None and current["scope"]!=scope:
                    self.jobs.pop(key,None)
                    for lane in self.queues:self.queues[lane]=deque(j for j in self.queues[lane] if j is not current)
                    current=None
                if key in active:
                    # No proof from a changing folder, even if a previous
                    # result exists. A currently running job will yield in
                    # its deep batches and cannot be duplicated here.
                    out.append(dict(id=key,revision=scope[1],detail_state="waiting",error="本书朗读任务运行中；完成后核验已提交数据",retry_after_ms=15000));continue
                if current and current["state"] in ("queued","running"):
                    out.append(self._public_locked(current));continue
                if current and current["state"]=="waiting":
                    if writing or now-current["updated"]<15 and not refresh:
                        out.append(self._public_locked(current));continue
                    current=None
                elif current and (not refresh or poll):
                    out.append(self._public_locked(current));continue
                if len(self.jobs)>=MAX_DETAIL_JOBS and key not in self.jobs:
                    terminal=[j for j in self.jobs.values() if j["state"] not in ("queued","running")]
                    if terminal:self.jobs.pop(min(terminal,key=lambda j:j["updated"])["key"],None)
                    else:
                        out.append(dict(id=key,revision=scope[1],detail_state="waiting",error="核验队列已满，稍后重试",retry_after_ms=15000));continue
                job=dict(key=key,id=uuid.uuid4().hex,scope=scope,created=now,result=None)
                self.jobs[key]=job;self._enqueue_locked(job,"fast")
                out.append(self._public_locked(job))
        return dict(books=out,busy=False,deferred=[],audio_writing=writing,audio_writing_books=sorted(active),async_details=True)


def details(shelf,keys,*,refresh=False,poll=False):
    keys=list(dict.fromkeys(k.strip() for k in keys if k.strip()))
    limit=DETAIL_POLL_LIMIT if poll else DETAIL_LIMIT
    if not keys or len(keys)>limit or any(len(k)>128 for k in keys):
        raise ApiError(400,f"每次查询1–{limit}本书的朗读统计")
    with _LOCK_CREATION:
        if not hasattr(shelf,"_manage_detail_jobs"):shelf._manage_detail_jobs=_DetailJobs(shelf)
        manager=shelf._manage_detail_jobs
    _,rows=_row_inputs(shelf,keys,remember=False)
    return manager.request({r[0]["id"]:r for r in rows},keys,refresh=refresh,poll=poll)

"""Explicit whole-work removal from the local Reader and canonical workbench.

No name-based search, remote deletion, global GC, or unconfirmed recursive
cleanup. Audio ownership and exact reference release live in book_audio_cleanup.
The preview is a short-lived one-use authorization for one exact current work.
"""
from __future__ import annotations

from collections import OrderedDict
from contextlib import ExitStack, closing, contextmanager
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import sqlite3
import stat
import tempfile
import threading
import time

from .server import ApiError, atomic_write_bytes, write_json_file, is_within
from .manage_catalog import reader_row
from . import stats_cache

_TTL=300
_MD5=re.compile(r"[0-9a-f]{32}")
_READER_TABLES=("edit_candidates","reader_edits","corrections","edited_positions","sections","editions")
_ACCESS_INIT=threading.Lock()


def _audio_admission(shelf):
    with _ACCESS_INIT:
        if not hasattr(shelf,"_book_delete_audio_admission"):
            shelf._book_delete_audio_admission=(threading.Lock(),{},set())
        return shelf._book_delete_audio_admission


@contextmanager
def audio_access(shelf,key):
    """Existing sentence-audio requests cannot publish after book removal."""
    lock,active,deleting=_audio_admission(shelf);key=getattr(shelf,"_resolve_reader_id",str)(key)
    with lock:
        if key in deleting:raise ApiError(409,"这本书正在删除")
        active[key]=active.get(key,0)+1
    try:yield
    finally:
        with lock:
            if active[key]==1:active.pop(key,None)
            else:active[key]-=1


@contextmanager
def _exclude_audio(shelf,ids):
    lock,active,deleting=_audio_admission(shelf);ids=set(ids)
    with lock:
        if any(active.get(x) for x in ids) or deleting&ids:raise ApiError(409,"该书正在读取/合成句子，请关闭播放后再删除")
        deleting.update(ids)
    try:yield
    finally:
        with lock:deleting.difference_update(ids)


def _json(value):return json.dumps(value,ensure_ascii=False,sort_keys=True,separators=(",",":"))
def _digest(value):return hashlib.sha256(_json(value).encode("utf8")).hexdigest()


def _strict_json(path,field):
    # A missing/invalid metadata file is not an empty library.
    try:
        raw=Path(path).read_bytes();value=json.loads(raw)
        if not isinstance(value,dict) or not isinstance(value.get(field),list if field=="books" else dict):
            raise ValueError("不正确的数据结构")
        return value,raw
    except (OSError,ValueError,TypeError) as exc:raise ApiError(409,"书库或阅读状态文件不可核验："+str(exc)) from exc


def _file(path):
    p=Path(path);st=p.lstat()
    if p.is_symlink() or not stat.S_ISREG(st.st_mode) or st.st_nlink!=1:
        raise ApiError(409,"文件为链接或非独占普通文件，无法安全删除："+p.name)
    sig=(st.st_dev,st.st_ino,st.st_size,st.st_mtime_ns,st.st_ctime_ns)
    h=hashlib.sha256()
    with p.open("rb") as f:
        for block in iter(lambda:f.read(1024*1024),b""):h.update(block)
    a=p.lstat()
    if (a.st_dev,a.st_ino,a.st_size,a.st_mtime_ns,a.st_ctime_ns)!=sig:
        raise ApiError(409,"正文关联文件正在改变，请重新预览")
    return dict(path=str(p),stamp=list(sig),sha256=h.hexdigest())


def _under(path,root):
    try:
        p=Path(path);r=Path(root).resolve()
        return p.resolve()!=r and p.resolve().is_relative_to(r) and not p.is_symlink()
    except (OSError,ValueError):return False


def _ids(row,work):
    result={str(row["id"])} if row.get("id") else set()
    result.update(str(x) for x in row.get("legacy_ids") or [] if x)
    for m in row.get("legacy_migrations") or []:
        if isinstance(m,dict) and str(m.get("work_id"))==work and m.get("reader_id"):
            result.add(str(m["reader_id"]))
    return result|{x.removeprefix("legacy-audio:") for x in result}


def _work_context(server,key):
    shelf=server.library;service=server.service
    original,header,ready=reader_row(shelf,key)
    rid=str(original["id"])
    if key!=rid:raise ApiError(409,"请刷新书库并使用当前阅读书籍ID")
    row=original;work=str((header or {}).get("work_id") or rid)
    legacy_info=None;matched_reader_ids=[];cleaning=None;match_kind="canonical_ref"
    # A legacy independent record may bind the only exact content-MD5
    # authority, never a title or a fuzzy/old content match.
    if header is None:
        legacy_info,error=shelf.identity_for_book(original,refresh=True)
        md5=legacy_info.get("book_md5");bid=legacy_info.get("book_id_candidate")
        if error or legacy_info.get("stale") or not _MD5.fullmatch(str(md5 or "")) or not bid:raise ApiError(409,error or "旧独立电子书身份未核验")
        # A lazily invalidated cleaning identity is unknown, not a negative
        # MD5 match. Resolve any complete missing/old-contract header exactly
        # before deciding that the legacy row has no cleaning match.
        from ebook_crawler.canonical import directory_headers
        candidates=directory_headers(service)
        for h in candidates:
            if h.get("complete") and not h.get("book_md5"):
                service.canonical_summary(h["work_id"])
        current_headers=directory_headers(service)
        if any(h.get("complete") and not h.get("book_md5") for h in current_headers):
            raise ApiError(409,"部分清洗库书籍身份尚未核验，不能确认独立阅读书的MD5匹配")
        matches=[str(h["work_id"]) for h in current_headers if h.get("complete") and h.get("book_md5")==md5]
        if len(matches)==1:
            candidate=matches[0];canonical_row,canonical_header,canonical_ready=reader_row(shelf,candidate)
            if canonical_header and canonical_header.get("complete") and canonical_header.get("book_md5")==md5:
                candidate_identity=canonical_header.get("identity") if canonical_ready else None
                if not candidate_identity or not candidate_identity.get("chapters"):
                    candidate_identity=service.canonical_snapshot(candidate).get("identity") or {}
                local_geometry=[(x["index"],x["md5"],x.get("sentences")) for x in legacy_info.get("chapters") or []]
                canonical_geometry=[(x["index"],x["md5"],x.get("sentences")) for x in candidate_identity.get("chapters") or []]
                if local_geometry and local_geometry==canonical_geometry:
                    row,header,ready=canonical_row,dict(canonical_header,identity=candidate_identity),True
                    work=candidate;matched_reader_ids=[rid];match_kind="unique_content_md5"
    if header is not None:
        current=service.canonical_summary(work)
        if not current.get("complete") or not current.get("revision") or not _MD5.fullmatch(str(current.get("book_md5") or "")) or not current.get("book_id"):
            raise ApiError(409,"清洗库当前正文尚未完整核验，不能永久删除")
        if any(header.get(k)!=current.get(k) for k in ("work_id","book_id","book_md5","revision")):
            raise ApiError(409,"书籍版本已变化，请刷新")
        ident=dict(work_id=work,book_id=current["book_id"],book_md5=current["book_md5"],revision=current["revision"])
        raw=service.db.get_book(work)
        if not raw:raise ApiError(409,"未找到该权威清洗书")
        cleaning=dict(work_id=work,book_id=current["book_id"],book_md5=current["book_md5"],
                      revision=current["revision"],name=current.get("name") or raw.get("title") or row.get("name"),
                      matched_by=match_kind,record=raw)
        chapter_identity=header.get("identity") if ready else None
        if not chapter_identity or not chapter_identity.get("chapters"):
            snap=service.canonical_snapshot(work)
            if any(snap.get(k)!=ident[k] for k in ("work_id","book_id","book_md5","revision")):
                raise ApiError(409,"正文版本刚刚变化，请重新预览")
            chapter_identity=snap.get("identity") or {}
        ident["chapters"]=[dict(index=x["index"],md5=x["md5"],sentences=x.get("sentences")) for x in chapter_identity.get("chapters") or []]
        row=dict(row,book_id=ident["book_id"],book_md5=ident["book_md5"],revision=ident["revision"],
                 content=dict(row.get("content") or {},book_md5=ident["book_md5"],chapters=ident["chapters"]))
    else:
        info=legacy_info or {}
        ident=dict(work_id=work,book_id=info["book_id_candidate"],book_md5=info["book_md5"],revision=row.get("revision") or info.get("file_md5") or info["book_md5"],
                   chapters=[dict(index=x["index"],md5=x["md5"],sentences=x.get("sentences")) for x in info.get("chapters") or []])
        row=dict(row,book_id=ident["book_id"],book_md5=ident["book_md5"],revision=ident["revision"],content=info)
    with service.db._connection() as db:
        matches=[str(r["work_id"]) for r in db.execute("SELECT work_id FROM canonical_identity WHERE book_md5=? AND work_id<>?",(ident["book_md5"],work))]
        aliases=[str(r["alias"])[len("reader:"):] for r in db.execute("SELECT alias FROM canonical_aliases WHERE work_id=? AND source='reader' AND alias LIKE 'reader:%'",(work,))] if cleaning else []
    doc,raw_doc=_strict_json(shelf.books_file,"books")
    all_rows=[x for x in [*doc["books"],*(doc.get("legacy_audio_views") or [])] if isinstance(x,dict)]
    owned=[r for r in all_rows if (cleaning is not None and str(r.get("canonical_ref") or "")==work) or
           (str(r.get("id") or "")==rid and (not r.get("canonical_ref") or str(r.get("canonical_ref"))==work))]
    selected={rid,work,*aliases}
    for r in owned:selected.update(_ids(r,work))
    unrelated=[r for r in all_rows if r not in owned]
    for r in unrelated:
        if selected&_ids(r,str(r.get("canonical_ref") or r.get("id") or "")):
            raise ApiError(409,"阅读别名仍被其它书目引用，无法安全删除")
    progress,raw_progress=_strict_json(shelf.progress_file,"items")
    marks,raw_marks=_strict_json(shelf.bookmarks_file,"items")
    keys={"lib:"+x for x in selected}
    raw_docs={str(shelf.books_file):raw_doc,str(shelf.progress_file):raw_progress,str(shelf.bookmarks_file):raw_marks}
    migration_path=shelf.dir/"pool-migration-jobs.json";migration=None;target_jobs={}
    if migration_path.is_file():
        migration,migration_raw=_strict_json(migration_path,"jobs")
        raw_docs[str(migration_path)]=migration_raw
        target_jobs={k:v for k,v in migration["jobs"].items() if str(k) in selected and isinstance(v,dict) and str(v.get("work_id") or k)==str(k)}
        if any(j.get("status") in ("queued","running","paused","stopping") for j in target_jobs.values()):
            raise ApiError(409,"本书语料迁移任务尚未结束")
    return dict(book=row,requested_book=original,request_key=rid,identity=ident,cleaning=cleaning,
                duplicates=len(matches),reader_ids=sorted(selected),matched_reader_ids=matched_reader_ids,
                doc=doc,owned=owned,other=unrelated,progress=progress,marks=marks,keys=keys,
                raw_docs=raw_docs,migration=migration,migration_path=migration_path,target_jobs=target_jobs)


def _private_text_files(server,context):
    shelf=server.library;service=server.service
    paths={};retained=[];cleanup_dirs=set()
    owned=[context["book"],context["requested_book"],*context["owned"]]
    other_paths=set()
    def row_paths(row):
        out=[]
        if row.get("book_path"):out.append((row["book_path"],None))
        for proof in row.get("legacy_migrations") or []:
            if isinstance(proof,dict) and proof.get("path"):
                out.append((proof["path"],proof.get("source_sha256")))
        return out
    for row in context["other"]:
        for value,_ in row_paths(row):
            p=shelf.resolve_user_path(value)
            if p:other_paths.add(str(p))
    authority=(context["cleaning"] or {}).get("work_id") or ""
    with service.db._connection() as db:
        for row in db.execute("SELECT original_file,simplified_file FROM books WHERE id<>?",(authority,)):
            for field in ("original_file","simplified_file"):
                v=row[field]
                if v:
                    p=Path(v);p=p if p.is_absolute() else service.data_dir/p
                    other_paths.add(str(p.resolve()))
    def add_reader(value,sha):
        # The generic path resolver follows symlinks. Validate lexical
        # components first; a linked reader filename never authorizes
        # deleting its target even if the target itself is inside books/.
        p=Path(str(value)).expanduser()
        if not p.is_absolute():p=shelf.dir/p
        if not p.exists() and not p.is_symlink():return
        if shelf.books_dir.is_symlink() or not _under(p,shelf.books_dir):
            retained.append(p.name+"（外部、链接或非本机专属文件）");return
        root=shelf.books_dir.resolve();q=p
        while True:
            if q.is_symlink():
                retained.append(p.name+"（路径含链接，保留目标）");return
            if q.resolve()==root:break
            if q.parent==q:
                retained.append(p.name+"（不能证明专属路径，保留）");return
            q=q.parent
        p=p.resolve()
        if str(p) in other_paths:
            retained.append(p.name+"（其它书引用）");return
        item=_file(p)
        if sha and sha!=item["sha256"]:
            retained.append(p.name+"（历史源文件内容变化）");return
        paths[str(p)]=item
    for row in owned:
        for value,sha in row_paths(row):add_reader(value,sha)
    cleaning=context["cleaning"]
    if cleaning:
        work=cleaning["work_id"];root=service.books_dir.resolve();folder=service.books_dir/work
        if service.books_dir.is_symlink() or not _under(folder,root):raise ApiError(409,"清洗库书籍目录不安全")
        # Cleaning originals/simplified exports and checkpoint files are
        # physically rooted at the stable work ID. Do not follow aliases.
        with service.db._connection() as db:
            for r in db.execute("SELECT id,original_file,simplified_file FROM books WHERE id<>?",(work,)):
                for field in ("original_file","simplified_file"):
                    v=r[field]
                    if v:
                        p=Path(v);p=p if p.is_absolute() else service.data_dir/p
                        if p.resolve().is_relative_to(folder.resolve()):
                            raise ApiError(409,"其他清洗书目仍使用目标书籍目录")
        for field in ("original_file","simplified_file"):
            v=cleaning["record"].get(field)
            if v:
                p=Path(v);p=p if p.is_absolute() else service.data_dir/p
                if p.exists() and not _under(p,folder):
                    retained.append(p.name+"（不属于清洗库该书专属目录）")
        if folder.exists():
            if not folder.is_dir() or folder.is_symlink():raise ApiError(409,"清洗库书籍目录非普通目录")
            for directory,dirs,files in os.walk(folder,followlinks=False):
                base=Path(directory);cleanup_dirs.add(str(base))
                if any((base/n).is_symlink() for n in dirs):raise ApiError(409,"清洗书籍目录内存在链接，禁止整体删除")
                for name in files:
                    p=base/name
                    if str(p.resolve()) in other_paths:raise ApiError(409,"其他阅读书籍仍引用清洗库目标正文")
                    item=_file(p);paths[item["path"]]=item
    # The scope stamp includes every exact title-private file and directory.
    return sorted(paths.values(),key=lambda x:x["path"]),sorted(cleanup_dirs),sorted(set(retained))


def _reader_sql_counts(shelf,context):
    ids=context["reader_ids"];marks=",".join("?" for _ in ids);result={}
    with shelf.connection() as db:
        for table in _READER_TABLES:
            field="id" if table=="editions" else "book"
            result[table]=db.execute(f"SELECT COUNT(*) FROM {table} WHERE {field} IN ({marks})",ids).fetchone()[0]
    return result


def _state_proof(context):
    return _digest([context["identity"],context["request_key"],context["cleaning"],context["duplicates"],
                    context["reader_ids"],context["matched_reader_ids"],context["owned"],
                    {k:context["progress"]["items"][k] for k in context["keys"] if k in context["progress"]["items"]},
                    {k:context["marks"]["items"][k] for k in context["keys"] if k in context["marks"]["items"]},
                    context["target_jobs"]])


def _meta_stamp(server,context,files,dirs,retained,reader_counts):
    return _digest([_state_proof(context),files,dirs,retained,reader_counts])


@contextmanager
def _idle(server,work=None,*,commit=False):
    shelf=server.library
    with ExitStack() as stack:
        locks=[getattr(getattr(server,"canonical_tts_sync",None),"lock",None) if commit else None,
               getattr(getattr(server,"local_speech",None),"lock",None),shelf.sync_guard,server.service._state_lock,shelf.lock]
        used=set()
        for lock in locks:
            if lock is None or id(lock) in used:continue
            if not lock.acquire(timeout=.25):raise ApiError(409,"本机正在处理书籍/合成数据，请稍后重新预览")
            used.add(id(lock));stack.callback(lock.release)
        if shelf._running_sync_jobs_locked() or shelf._queued_sync_jobs_locked():raise ApiError(409,"已有朗读合成/下载/压缩任务，请结束后再删除")
        shelf._check_pool_migration_idle()
        if commit and getattr(server,"audio_migration_gateway",None):
            migration_lock=server.audio_migration_gateway.lock
            if not migration_lock.acquire(timeout=.25):raise ApiError(409,"迁移任务日志正在更新，请稍后再删除")
            stack.callback(migration_lock.release)
        if getattr(server,"local_speech",None) and server.local_speech.state().get("running"):
            raise ApiError(409,"本机朗读工作进程正在运行，停止本机工作进程后再删除")
        if work and server.service.db.active_tasks_for_book(work):raise ApiError(409,"该书有抓取/清洗任务运行或等待，暂不能删除")
        yield


def _build(server,key):
    from . import book_audio_cleanup as audio
    # Brief guard for identity and active-task checks, then expensive
    # inventory is read-only without holding the global writer lock.
    with _idle(server):
        c=_work_context(server,key)
        if c["cleaning"] and server.service.db.active_tasks_for_book(c["identity"]["work_id"]):raise ApiError(409,"该书有清洗/抓取任务，暂不能删除")
    root=Path(server.library.dir)/".book-deletion-staging"
    if root.exists() and (root.is_symlink() or any(root.glob(c["identity"]["work_id"]+"-*"))):
        raise ApiError(409,"发现该书未完成的删除暂存，请先核对整书删除待收尾清单")
    files,dirs,retained=_private_text_files(server,c)
    counts=_reader_sql_counts(server.library,c)
    options={"reader_ids":c["reader_ids"]}
    if c["matched_reader_ids"]:options["matched_reader_ids"]=c["matched_reader_ids"]
    ap=audio.plan(server.library,c["book"],c["identity"],**options)
    meta=_meta_stamp(server,c,files,dirs,retained,counts)
    public=dict(identity={k:v for k,v in c["identity"].items() if k!="chapters"},name=c["requested_book"].get("name"),
                cleaning={k:v for k,v in (c["cleaning"] or {}).items() if k!="record"} or None,
                other_same_md5_retained=c["duplicates"],
                reader_state=dict(progress=sum(k in c["progress"]["items"] for k in c["keys"]),
                                  bookmark_groups=sum(k in c["marks"]["items"] for k in c["keys"]),sql_rows=counts,
                                  completed_migration_jobs=len(c["target_jobs"])),
                text_files=len(files),text_bytes=sum(i["stamp"][2] for i in files),
                retained_external_files=retained,audio=ap["summary"],can_delete=True)
    return dict(context=c,files=files,dirs=dirs,retained=retained,reader_counts=counts,meta_stamp=meta,
                audio=ap,stamp=_digest([meta,ap["stamp"]]),summary=public)


def _drop_records(server,context):
    """One in-process SQLite transaction for canonical and legacy reader text.

    JSON is atomically replaced before commit and restored on transaction
    failure. The audio release is a separate validated transaction; callers
    report any partial failure instead of claiming success.
    """
    shelf=server.library;service=server.service
    ids=context["reader_ids"];variables=",".join("?" for _ in ids);keys=context["keys"]
    doc=dict(context["doc"])
    def keep(r):return not (isinstance(r,dict) and (r in context["owned"] or str(r.get("id")) in ids))
    doc["books"]=[r for r in doc["books"] if keep(r)]
    doc["legacy_audio_views"]=[r for r in doc.get("legacy_audio_views",[]) if keep(r)]
    doc["book_order"]=[v for v in doc.get("book_order",[]) if v not in ids]
    progress=dict(context["progress"],items={k:v for k,v in context["progress"]["items"].items() if k not in keys})
    marks=dict(context["marks"],items={k:v for k,v in context["marks"]["items"].items() if k not in keys})
    changed=[]
    with closing(service.db._connect()) as db:
        db.execute("ATTACH DATABASE ? AS reader",(str(shelf.sqlite),))
        try:
            db.execute("BEGIN IMMEDIATE")
            for table in _READER_TABLES:
                field="id" if table=="editions" else "book"
                db.execute(f"DELETE FROM reader.{table} WHERE {field} IN ({variables})",ids)
            if context["cleaning"]:
                # App writers share the service state lock; also compare
                # authoritative identity and active-task rows inside the
                # SQLite writer transaction to reject external DB races.
                c=context["cleaning"];work=c["work_id"]
                pin=db.execute("SELECT book_md5,revision FROM main.canonical_identity WHERE work_id=?",(work,)).fetchone()
                if not pin or pin["book_md5"]!=c["book_md5"] or pin["revision"]!=c["revision"]:
                    raise ApiError(409,"权威正文在预览后变化，禁止删除新修订")
                if db.execute("SELECT 1 FROM main.tasks WHERE book_id=? AND status IN ('queued','running','paused') LIMIT 1",(work,)).fetchone():
                    raise ApiError(409,"本书已出现新抓取/清洗任务，禁止删除")
                # Existing authority DELETE and FK cascade, in this exact
                # transaction instead of the old broad rmtree route.
                if not service.db.delete_book(work,connection=db):raise ApiError(409,"权威正文已被删除，请刷新")
            documents=[(shelf.books_file,doc),(shelf.progress_file,progress),(shelf.bookmarks_file,marks)]
            if context["target_jobs"]:
                migration=dict(context["migration"],jobs={k:v for k,v in context["migration"]["jobs"].items() if k not in context["target_jobs"]})
                documents.append((context["migration_path"],migration))
            for path,value in documents:
                changed.append(str(path));write_json_file(path,value,backup=False)
            db.commit()
        except BaseException:
            db.rollback()
            for path in reversed(changed):
                atomic_write_bytes(Path(path),context["raw_docs"][path])
            raise


def _invalidate(server,plan):
    shelf=server.library;ids=set(plan["context"]["reader_ids"]);errors=[]
    for key in ids:
        shelf._content_cache.pop(key,None);shelf._canonical_rows.pop(key,None)
        shelf._canonical_migration_errors.discard(key)
    with shelf._remote_scan_lock:
        for key in ids:shelf._remote_status_books.pop(key,None)
        shelf._remote_status_ts=0.0
    manager=getattr(shelf,"_manage_detail_jobs",None)
    if manager:
        with manager.lock:
            for key in ids:
                manager.jobs.pop(key,None);manager.local_matrices.pop(key,None)
    shelf.clips.next_scan=0
    gateway=getattr(server,"audio_migration_gateway",None)
    if gateway:
        for key in plan["context"]["target_jobs"]:
            gateway.jobs.pop(key,None);gateway.active.pop(key,None)
    for jid,j in list(shelf.sync_jobs.items()):
        if str(j.get("book_id")) in ids and j.get("status") not in ("queued","running","paused"):
            shelf.sync_jobs.pop(jid,None)
            if jid in shelf.sync_job_ids:shelf.sync_job_ids.remove(jid)
            if shelf.sync_active_id==jid:shelf.sync_active_id=None
    # Derived card and known variant keys only. No whole-cache/DB removal.
    cachekeys={stats_cache._hash(["manage-card-v1",key]) for key in ids}
    for root in plan["audio"].get("roots",[]):
        root=Path(root).resolve()
        folders={root:"legacy"}
        for item in plan["audio"].get("files",[]):
            parent=Path(item["path"]).parent.resolve()
            if item.get("role")=="index" and parent.is_relative_to(root) and parent!=root:
                rel=parent.relative_to(root).as_posix()
                if rel.startswith("voices/") and len(parent.relative_to(root).parts)==2:folders[parent]=rel
        for folder,voice_key in folders.items():
            for key in ids:cachekeys.add(stats_cache._hash([key,str(folder),voice_key]))
    try:
        path=Path(shelf.dir)/"reader-stat-index.sqlite3"
        if path.is_file():
            with closing(sqlite3.connect(path,timeout=.3)) as db:
                for key in cachekeys:
                    for table in ("stat_entries","pool_size_entries"):
                        db.execute(f"DELETE FROM {table} WHERE cache_key=?",(key,))
                db.commit()
    except (OSError,sqlite3.Error) as exc:errors.append("统计缓存待清理："+str(exc))
    return errors


def _commit(server,plan):
    from . import book_audio_cleanup as audio
    old=plan["context"];work=old["identity"]["work_id"]
    with _idle(server,work if old["cleaning"] else None,commit=True),_exclude_audio(server.library,old["reader_ids"]),audio.auxiliary_guard(server.library):
        fresh=_work_context(server,old["request_key"])
        files,dirs,retained=_private_text_files(server,fresh)
        if _meta_stamp(server,fresh,files,dirs,retained,_reader_sql_counts(server.library,fresh))!=plan["meta_stamp"]:
            raise ApiError(409,"正文或阅读状态在预览后变化，请重新预览")
        # All source files are temporarily staged reversibly on the same
        # filesystem; no unenumerated path is removed.
        root=Path(server.library.dir)/".book-deletion-staging"
        if root.is_symlink():raise ApiError(409,"整书删除暂存路径不安全")
        root.mkdir(exist_ok=True)
        if any(root.glob(work+"-*")):raise ApiError(409,"发现该书以前未完成的删除暂存，需要检查恢复记录")
        stage=Path(tempfile.mkdtemp(prefix=work+"-",dir=root))
        journal=stage/"journal.json";moved=[];committed=False;audio_result=None
        def mark(phase):
            atomic_write_bytes(journal,_json(dict(phase=phase,work_id=work,request_key=fresh["request_key"],
                 reader_ids=fresh["reader_ids"],cleaning_deleted=bool(fresh["cleaning"]),
                 identity={k:v for k,v in fresh["identity"].items() if k!="chapters"},state_proof=_state_proof(fresh),files=files,dirs=dirs)).encode())
        try:
            mark("prepared")
            for i,item in enumerate(files):
                source=Path(item["path"]);dst=stage/str(i)
                if _file(source)!=item:raise ApiError(409,"正文文件在预览后变化")
                os.rename(source,dst);moved.append((source,dst,item))
            audio_result=audio.apply(plan["audio"],auxiliary_held=True)
            if not audio_result.get("ok",True) or audio_result.get("cleanup_pending") or audio_result.get("cleanup_errors"):
                raise ApiError(409,"朗读语料尚有未完成清理，保留电子书登记；请核对后重试",{"partial":True,"audio":audio_result})
            mark("audio_released")
            _drop_records(server,fresh);committed=True
        except BaseException as exc:
            if not committed:
                rollback_errors=[]
                for source,dst,item in reversed(moved):
                    try:
                        if dst.exists() and not source.exists():os.rename(dst,source)
                        elif dst.exists():rollback_errors.append(source.name)
                    except OSError as error:rollback_errors.append(source.name+": "+str(error))
                if not rollback_errors:
                    try:journal.unlink(missing_ok=True);stage.rmdir()
                    except OSError:pass
                if rollback_errors or audio_result is not None:
                    raise ApiError(409,"整书删除未完全完成，已保留可恢复书目/正文；请查看清理结果后重试："+str(exc),
                                   {"partial":True,"audio":audio_result,"restore_errors":rollback_errors}) from exc
            if isinstance(exc,ApiError):raise
            if isinstance(exc,(OSError,ValueError,sqlite3.Error,TypeError,KeyError)):
                raise ApiError(409,"整书删除未完成，已恢复正文："+str(exc)) from exc
            raise
        errors=[];removed=0;removed_bytes=0
        try:mark("committed")
        except OSError as exc:errors.append("完成日志待写入："+str(exc))
        for source,dst,item in moved:
            try:dst.unlink();removed+=1;removed_bytes+=item["stamp"][2]
            except OSError as exc:errors.append(source.name+": "+str(exc))
        for d in sorted(dirs,key=lambda x:len(Path(x).parts),reverse=True):
            try:Path(d).rmdir()
            except OSError:
                # Do not recursively remove unenumerated files.
                if Path(d).exists():errors.append("目录仍有未清理文件："+Path(d).name)
        if not errors:
            try:journal.unlink();stage.rmdir();root.rmdir()
            except OSError:pass
        cleanup_id=stage.name if stage.exists() else None
        errors.extend(_invalidate(server,plan))
        return dict(ok=True,deleted=old["request_key"],cleaning_deleted=bool(old["cleaning"]),cleanup_id=cleanup_id,
                    identity={k:v for k,v in old["identity"].items() if k!="chapters"},
                    audio=audio_result,text_files_deleted=removed,text_bytes_deleted=removed_bytes,
                    retained_external_files=retained,cleanup_pending=bool(errors),cleanup_errors=errors)


def _pending_proof(server,stage):
    """Only previously authorized, committed text staging is retryable."""
    root=Path(server.library.dir)/".book-deletion-staging"
    if root.is_symlink() or stage.parent!=root or stage.is_symlink() or not stage.is_dir():raise ApiError(409,"删除暂存目录不安全")
    path=stage/"journal.json";journal_file=_file(path)
    data=json.loads(path.read_text("utf8"))
    work=str(data.get("work_id") or "");phase=data.get("phase");ids=set(data.get("reader_ids") or [])
    if not work or not stage.name.startswith(work+"-") or not ids or data.get("request_key") not in ids:
        raise ApiError(409,"删除暂存的书籍身份无法核验")
    if phase not in ("committed","audio_released"):raise ApiError(409,"删除提交未确认，原始文件需明确恢复，不能直接清理")
    # Crash between transaction commit and completion marker: do not guess.
    # Both authority and Reader projection must prove the old work is absent.
    if data.get("cleaning_deleted") and server.service.db.get_book(work):
        raise ApiError(409,"权威正文仍存在，不能删除暂存正文")
    doc,_=_strict_json(server.library.books_file,"books")
    if any(isinstance(b,dict) and (b.get("id") in ids or b.get("canonical_ref")==work)
           for b in [*doc["books"],*(doc.get("legacy_audio_views") or [])]):
        raise ApiError(409,"阅读书目仍存在，不能删除暂存正文")
    members=data.get("files")
    if not isinstance(members,list):raise ApiError(409,"删除暂存文件清单损坏")
    expected={"journal.json",*(str(i) for i in range(len(members)))}
    if {p.name for p in stage.iterdir()}-expected:raise ApiError(409,"删除暂存内存在未授权文件")
    remaining=[]
    for i,item in enumerate(members):
        file=stage/str(i)
        if not file.exists():continue
        record=_file(file);before=item["stamp"];after=record["stamp"]
        if after[:4]!=before[:4] or record["sha256"]!=item["sha256"]:
            raise ApiError(409,"暂存正文文件已发生变化，保留并等待人工核验")
        remaining.append(record)
    return dict(work_id=work,cleanup_id=stage.name,identity=data.get("identity"),phase=phase,
                files=remaining,dirs=data.get("dirs") or [],data=data,stage=stage,journal=journal_file,
                stamp=_digest([journal_file,remaining]),can_finalize=True)


def _recover_proof(server,stage):
    """Only restore text staging whose exact *live* work/state still agrees."""
    root=Path(server.library.dir)/".book-deletion-staging"
    if root.is_symlink() or stage.parent!=root or stage.is_symlink() or not stage.is_dir():raise ApiError(409,"删除暂存目录不安全")
    path=stage/"journal.json";journal=_file(path);data=json.loads(path.read_text("utf8"))
    work=str(data.get("work_id") or "")
    if data.get("phase") not in ("prepared","audio_released") or not work or not stage.name.startswith(work+"-"):
        raise ApiError(409,"暂存状态不是可恢复的未提交正文")
    c=_work_context(server,data["request_key"])
    if ({k:v for k,v in c["identity"].items() if k!="chapters"}!=data.get("identity")
            or _state_proof(c)!=data.get("state_proof")):
        raise ApiError(409,"原权威正文或阅读状态已变化，不能恢复暂存")
    shelf=server.library;target=set();other=set()
    for rows,to in (([c["book"],c["requested_book"],*c["owned"]],target),(c["other"],other)):
        for row in rows:
            for val in [row.get("book_path"),*(m.get("path") for m in row.get("legacy_migrations") or [] if isinstance(m,dict))]:
                p=shelf.resolve_user_path(val)
                if p:to.add(str(p))
    auth=(c["cleaning"] or {}).get("work_id") or ""
    with server.service.db._connection() as db:
        for row in db.execute("SELECT original_file,simplified_file FROM books WHERE id<>?",(auth,)):
            for val in (row["original_file"],row["simplified_file"]):
                if val:
                    p=Path(val);p=p if p.is_absolute() else server.service.data_dir/p;other.add(str(p.resolve()))
    members=data.get("files");expected={"journal.json",*(str(i) for i in range(len(members)))}
    if {p.name for p in stage.iterdir()}-expected:raise ApiError(409,"暂存中包含未知文件")
    moves=[]
    for i,item in enumerate(members):
        dest=Path(item["path"]);src=stage/str(i)
        private=server.service.books_dir/work if c["cleaning"] and _under(dest,server.service.books_dir/work) else shelf.books_dir
        if str(dest.resolve()) in other or private==shelf.books_dir and str(dest.resolve()) not in target or not _under(dest,private):
            raise ApiError(409,"正文原路径归属变化，不自动恢复")
        q=dest
        while True:
            if q.is_symlink():raise ApiError(409,"正文原路径出现链接，不自动恢复")
            if q.resolve()==private.resolve():break
            if q.parent==q:raise ApiError(409,"正文原路径无效")
            q=q.parent
        if not dest.parent.is_dir() or (src.exists() and dest.exists()):raise ApiError(409,"正文原路径冲突，不自动覆盖")
        if not src.exists() and not dest.exists():raise ApiError(409,"原文件与暂存均缺失")
        f=_file(src if src.exists() else dest)
        if f["stamp"][:4]!=item["stamp"][:4] or f["sha256"]!=item["sha256"]:raise ApiError(409,"正文暂存原文件身份变更")
        if src.exists():moves.append(dict(file=f,dest=str(dest)))
    return dict(cleanup_id=stage.name,work_id=work,identity=data["identity"],moves=moves,
                stamp=_digest([journal,moves]),can_restore=True)


def pending(server):
    root=Path(server.library.dir)/".book-deletion-staging";out=[]
    if not root.is_dir() or root.is_symlink():return {"pending":[]}
    for stage in sorted(root.iterdir()):
        if not stage.is_dir() or stage.is_symlink():continue
        try:
            p=_pending_proof(server,stage)
            out.append(dict(cleanup_id=p["cleanup_id"],work_id=p["work_id"],identity=p["identity"],
                            can_finalize=True,stamp=p["stamp"],files=len(p["files"]),
                            bytes=sum(f["stamp"][2] for f in p["files"]),reason="正文删除已提交，剩余暂存文件可清理"))
        except (OSError,ValueError,TypeError,KeyError,ApiError) as exc:
            try:
                r=_recover_proof(server,stage)
                out.append(dict(cleanup_id=r["cleanup_id"],work_id=r["work_id"],identity=r["identity"],
                    can_finalize=False,can_restore=True,stamp=r["stamp"],files=len(r["moves"]),
                    bytes=sum(x["file"]["stamp"][2] for x in r["moves"]),
                    reason="原权威正文及阅读状态未改变，可恢复暂存正文后重新预览；不恢复已合法删除的音频"))
            except (OSError,ValueError,TypeError,KeyError,ApiError) as e:
                out.append(dict(cleanup_id=stage.name,can_finalize=False,can_restore=False,reason=str(e)))
    return {"pending":out}


def finalize(server,payload):
    key=payload.get("cleanup_id") if isinstance(payload,dict) else None
    if not isinstance(key,str) or not re.fullmatch(r"[A-Za-z0-9_:-]{2,180}",key) or payload.get("confirm") is not True or not isinstance(payload.get("stamp"),str):
        raise ApiError(400,"请先核验并确认指定暂存收尾")
    stage=Path(server.library.dir)/".book-deletion-staging"/key
    with _idle(server,commit=True):
        if payload.get("action")=="restore":
            proof=_recover_proof(server,stage)
            if proof["stamp"]!=payload["stamp"]:raise ApiError(409,"正文暂存已变化，请重新读取")
            restored=0;errors=[]
            for item in proof["moves"]:
                src=Path(item["file"]["path"]);dest=Path(item["dest"])
                try:
                    if _file(src)!=item["file"] or dest.exists() or dest.is_symlink():raise ValueError("原路径或暂存变化")
                    os.rename(src,dest);restored+=1
                except (OSError,ValueError,ApiError) as exc:errors.append(str(exc))
            if not errors:
                try:(stage/"journal.json").unlink();stage.rmdir()
                except OSError as exc:errors.append(str(exc))
            return dict(ok=True,restored=True,restored_files=restored,cleanup_pending=bool(errors),cleanup_errors=errors)
        proof=_pending_proof(server,stage)
        if proof["stamp"]!=payload["stamp"]:raise ApiError(409,"删除暂存范围已变化，请重新读取")
        errors=[];count=0;nbytes=0
        for item in proof["files"]:
            p=Path(item["path"])
            try:
                if _file(p)!=item:raise ValueError("暂存文件变化")
                p.unlink();count+=1;nbytes+=item["stamp"][2]
            except (OSError,ValueError,ApiError) as exc:errors.append(p.name+": "+str(exc))
        # These are empty, exact cleaning-work folders only. No original
        # source files are touched during post-commit retry.
        private=server.service.books_dir/proof["work_id"]
        for dirname in sorted(proof["dirs"],key=lambda x:len(Path(x).parts),reverse=True):
            d=Path(dirname)
            if d!=private and not _under(d,private):
                errors.append("暂存目录记录范围不安全");continue
            try:d.rmdir()
            except OSError:
                if d.exists():errors.append("原目录仍有文件："+d.name)
        if not errors:
            try:(stage/"journal.json").unlink();stage.rmdir()
            except OSError as exc:errors.append(str(exc))
        return dict(ok=True,removed_files=count,removed_bytes=nbytes,cleanup_pending=bool(errors),cleanup_errors=errors)


class Gateway:
    def __init__(self,server):
        self.server=server;self.tokens=OrderedDict();self.lock=threading.Lock();self.work=threading.Lock();self.expiry=None

    def _expire(self,token):
        with self.lock:self.tokens.pop(token,None)

    def preview(self,key):
        if not self.work.acquire(blocking=False):raise ApiError(409,"正在核对另一整书删除范围，请稍后重试")
        try:
            # Only one pending full proof in memory; don't retain eight huge
            # manifests. The five-minute expiry is measured AFTER the complete
            # preview. Commit rechecks scope/files/SQL by this same proof,
            # avoiding a second expensive complete parse of the entire book.
            with self.lock:
                self.tokens.clear()
                if self.expiry:self.expiry.cancel()
            result=_build(self.server,key);token=secrets.token_urlsafe(32);now=time.monotonic()
            with self.lock:
                self.tokens[token]=(now,key,result)
                self.expiry=threading.Timer(_TTL,self._expire,args=(token,));self.expiry.daemon=True;self.expiry.start()
            return dict(result["summary"],token=token,expires_in=_TTL)
        finally:self.work.release()

    def delete(self,key,payload):
        if not isinstance(payload,dict) or payload.get("confirm") is not True or not isinstance(payload.get("token"),str):
            raise ApiError(400,"必须先预览并明确确认永久删除")
        if not self.work.acquire(blocking=False):raise ApiError(409,"正在核对另一整书删除范围，请稍后")
        try:
            with self.lock:
                approved=self.tokens.pop(payload["token"],None)
                if approved and self.expiry:self.expiry.cancel()
            if approved is None or approved[1]!=key or time.monotonic()-approved[0]>_TTL:raise ApiError(409,"整书删除预览无效或已过期，请重新预览")
            # _commit checks exact book/state/text scope again while holding
            # admission locks; audio.apply checks all files, directory
            # inventories, ownership/SQL rows and shared references atomically.
            return _commit(self.server,approved[2])
        finally:self.work.release()

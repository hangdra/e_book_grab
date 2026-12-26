"""Bounded LAN v2 receive transport and multi-chapter planner.

Old readers/servers keep v1. Only an explicit 404/405 on capability negotiation
selects v1; errors after v2 negotiation never downgrade or publish stale media.
"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from collections import deque
from contextlib import closing
from dataclasses import dataclass
import hashlib
import http.client
import logging
import os
from pathlib import Path
import re
import sqlite3
import shutil
import tempfile
import threading
import time
from urllib.error import HTTPError, URLError
from urllib.parse import quote
from urllib.request import Request

from .server import (ApiError, SyncCancelled, AUDIO_EXTENSIONS, as_int,
                     read_json_file, virtual_chunk, audio_ext_for_format,
                     atomic_write_bytes, _pool_backend)
from .pool_download_pipeline import DownloadAhead
from synthesis.src.novel_tts.platform.net import direct_urlopen

LOG=logging.getLogger(__name__)
FORMAT="reader-pool-transfer-v2"
MAX_BYTES=128*1024*1024
MAX_CHAPTERS=64
MAX_CHUNKS=512
_READ_BYTES=1024*1024
_TOKEN=re.compile(r"[A-Za-z0-9_-]{43}")
_SHA=re.compile(r"[0-9a-f]{64}")
_MD5=re.compile(r"[0-9a-f]{32}")
class _FairGate:
    """FIFO blocking admission; speculative work never jumps queued jobs."""
    def __init__(self,limit):
        self.limit=limit;self.free=limit;self.cv=threading.Condition();self.waiters=deque()
    def acquire(self,allowed,*,speculative=False):
        if speculative:
            with self.cv:
                if self.waiters or not self.free or not allowed():return False
                self.free-=1;return True
        ticket=object()
        with self.cv:self.waiters.append(ticket)
        try:
            while allowed():
                with self.cv:
                    if self.waiters[0] is ticket and self.free:
                        self.waiters.popleft();self.free-=1;self.cv.notify_all();return True
                    self.cv.wait(timeout=.15)
            raise Deferred()
        finally:
            with self.cv:
                if ticket in self.waiters:self.waiters.remove(ticket);self.cv.notify_all()
    def release(self):
        with self.cv:
            if self.free>=self.limit:raise RuntimeError("语料容量槽重复释放")
            self.free+=1;self.cv.notify_all()


# Separate bounded spool, network and parse/ingest permits. Four 128MiB
# anonymous disk spools; two active network requests; two parse/commit jobs.
# Writer retains only its independent bounded submission units.
_SLOTS=_FairGate(4)
_NETWORK=_FairGate(2)
_PARSE=_FairGate(2)
_MIN_DISK_HEADROOM=256*1024*1024


class Deferred(Exception):
    """Paused before network/SQL admission; retry only missing occurrences."""


def _fail(message):
    return ApiError(409,str(message),{"fatal_pool_transfer":True})


def _root(book_id):
    return f"/api/v1/reader/books/{quote(book_id,safe='')}/pool-transfer-v2"


def enabled():
    """Only explicit opt-in enables experimental large-file v2.

    Current controlled A/B did not demonstrate faster end-to-end persistence.
    Default v1 retains its existing per-task FULL SQLite writer.
    """
    value=os.getenv("EBOOK_POOL_TRANSFER_MODE","v1").strip().lower()
    if value not in {"v1","v2"}:raise _fail("EBOOK_POOL_TRANSFER_MODE 只能为 v1 或 v2")
    return value=="v2"


def capabilities(lib,base):
    try:
        d=lib._tts_get_json(base,"/api/v1/reader/pool-transfer-v2/capabilities")
    except ApiError as exc:
        if exc.extra.get("remote_status") in (404,405):return None
        raise _fail("大包语料能力检查失败："+exc.message) from exc
    if (not isinstance(d,dict) or d.get("protocol")!=FORMAT or d.get("range") is not True
            or type(d.get("max_bytes")) is not int or not 1024<=d["max_bytes"]<=MAX_BYTES
            or type(d.get("max_chapters")) is not int or not 1<=d["max_chapters"]<=MAX_CHAPTERS
            or type(d.get("max_chunks")) is not int or not 1<=d["max_chunks"]<=MAX_CHUNKS):
        raise _fail("远端大包能力协议无效，拒绝静默降级")
    return d


def _source(lib,base,rid):
    d=lib._tts_get_json(base,f"/api/v1/reader/books/{quote(rid,safe='')}/chapters",strict=True)
    md5=d.get("book_md5")
    revision=d.get("canonical_revision") or ""
    if (d.get("book_id")!=rid or not isinstance(md5,str) or not _MD5.fullmatch(md5)
            or not isinstance(revision,str) or len(revision)>256 or d.get("retired")):
        raise _fail("远端大包正文身份未核验或已退役")
    rows=d.get("chapters")
    if not isinstance(rows,list):raise _fail("远端章节目录无效")
    chapters={}
    for r in rows:
        if not isinstance(r,dict) or type(r.get("index")) is not int or r["index"] in chapters:
            raise _fail("远端章节目录位置无效")
        chapters[r["index"]]=r
    return dict(book_id=rid,book_md5=md5,revision=revision,chapters=chapters)


def _identity_ok(obj,source,voice):
    if (obj.get("protocol"),obj.get("book_id"),obj.get("book_md5"),obj.get("revision"),obj.get("variant")) != (
        FORMAT,source["book_id"],source["book_md5"],source["revision"],voice):
        raise _fail("远端大包正文、修订或音色已变化")


def _bulk_detail(lib,base,source,voice,tasks):
    chosen=[dict(chapter=ri,md5=md5) for _task,_ci,ri,md5 in tasks]
    payload=dict(voice=voice,book_md5=source["book_md5"],revision=source["revision"],chapters=chosen)
    d=lib._tts_post_json(base,_root(source["book_id"])+"/chapters",payload,timeout=60)
    _identity_ok(d,source,voice)
    details=d.get("details")
    if not isinstance(details,list) or len(details)!=len(chosen):
        raise _fail("远端大包章节清单数量不符")
    for row,want in zip(details,chosen):
        if not isinstance(row,dict) or (row.get("book_id"),row.get("chapter"),row.get("md5"),row.get("variant_id")) != (
            source["book_id"],want["chapter"],want["md5"],voice):
            raise _fail("远端大包章节身份不符")
    return details


@dataclass
class ChapterPlan:
    task: dict
    local: int
    remote: int
    md5: str
    title: str
    candidates: dict
    rows: dict
    recovered: bool=False
    downloaded: int=0
    reported: bool=False

    def row(self):
        chunks=[self.rows[i] for i in sorted(self.rows)]
        return dict(index=self.local,title=self.title,md5=self.md5,remote_index=self.remote,
                    sample=next((str(c.get("sample")) for c in chunks if c.get("sample")),""),chunks=chunks)


def plan_local_chapter(lib,audio,index,chapter_map,task,chapter_index,remote_index,expected_chapter_md5,voice,mode,detail,*,mounted_manifest=None):
    """Same physical/virtual exact-geometry rules as v1 _sync_one_chapter."""
    if (not _MD5.fullmatch(expected_chapter_md5) or detail.get("md5")!=expected_chapter_md5
            or detail.get("variant_id")!=voice or not voice):
        raise _fail("远端章节正文或音色已变化")
    if index.get("variant_id") and index["variant_id"]!=voice:
        raise ApiError(409,"本地语料属于另一音色版本，旧语料已保留")
    remote_chunks=detail.get("chunks")
    if not isinstance(remote_chunks,list):raise _fail("远端块目录无效")
    remote_by_index={}
    end=0
    for r in remote_chunks:
        if (not isinstance(r,dict) or type(r.get("index")) is not int or r["index"]<0
                or r["index"] in remote_by_index or type(r.get("first")) is not int
                or type(r.get("count")) is not int or r["first"]<end or r["count"]<=0):
            raise _fail("远端块目录位置无效")
        end=r["first"]+r["count"];remote_by_index[r["index"]]=r
    ready=[c for c in remote_chunks if c.get("ready") is True]
    if (type(detail.get("chunks_total")) is not int or detail["chunks_total"]!=len(remote_chunks)
            or type(detail.get("chunks_done")) is not int or detail["chunks_done"]!=len(ready)):
        raise _fail("远端块目录计数与实际范围不符")
    if not ready:raise ApiError(422,"服务端这一章还没有可下载的分段")
    existing=chapter_map.get(chapter_index);existing_by_index={}
    if existing:
        if existing.get("md5")!=expected_chapter_md5:
            raise ApiError(409,"本地已有语料的分句身份不同或未知，旧语料已保留；请先迁移或明确清理这一章")
        for c in existing.get("chunks") or []:
            if not isinstance(c,dict):continue
            i=as_int(c.get("index"),-1);r=remote_by_index.get(i)
            if not r or c.get("first")!=r.get("first") or c.get("count")!=r.get("count"):
                raise ApiError(409,"本地章节分块与服务端不一致，旧语料已保留")
            existing_by_index[i]=c
    candidates={};recovered=False
    for r in ready:
        i=r["index"];stem=f"c{chapter_index:04d}-{i:03d}"
        current=existing_by_index.get(i) or {}
        phys=[audio/(stem+ext) for ext in AUDIO_EXTENSIONS if (audio/(stem+ext)).is_file()]
        mp=audio/(stem+".json")
        m=read_json_file(mp,{}) if mp.is_file() else {}
        if mounted_manifest is not None:
            mounted=mounted_manifest(chapter_index,i)
            if mounted:
                if (phys or mp.is_file() or mode=="resync"
                        or mounted.get("source_chapter_md5")!=expected_chapter_md5
                        or mounted.get("source_variant_id")!=voice
                        or (mounted.get("first"),mounted.get("count"))!=(r["first"],r["count"])):
                    raise ApiError(409,"本机分片语料位置/分句/音色不一致或要求重新同步；请明确清理原数据")
                fmt=str(mounted.get("format") or "opus")
                projected=dict(index=i,first=r["first"],count=r["count"],duration_ms=mounted["duration_ms"],
                    bytes=mounted.get("bytes",0),file=stem+audio_ext_for_format(fmt),manifest=mp.name,
                    storage_kind="pool_shard_mount_v1",
                    sample=str((mounted.get("segments") or [{}])[0].get("text",""))[:200])
                if current!=projected:
                    existing_by_index[i]=projected;recovered=True
                continue
            if current.get("storage_kind")=="pool_shard_mount_v1":
                raise ApiError(409,"本机分片登记缺失；请检查语料存储，拒绝覆盖")
        geometry=bool(m and m.get("first")==r["first"] and m.get("count")==r["count"])
        if current and phys:
            name=str(current.get("file") or "");mn=str(current.get("manifest") or "")
            verified=(name in {p.name for p in phys} and mn==mp.name and geometry and
                      (audio/name).stat().st_size>0)
            if mode!="resync" and verified:continue
            raise ApiError(409,"本地旧式实体音频保留：重新同步或缺少可信索引时，请先迁移或明确删除该章")
        if phys:
            raise ApiError(409,"发现无可信索引的旧式本地实体音频，已保留；请先迁移或明确清理该章")
        if geometry and mode!="resync":
            virtual=virtual_chunk(mp,m)
            if virtual is not None and (current or (m.get("source_chapter_md5")==expected_chapter_md5 and m.get("source_variant_id")==voice)):
                if not current:
                    fmt=str(m.get("format") or "opus")
                    existing_by_index[i]=dict(index=i,first=r["first"],count=r["count"],
                        duration_ms=m["duration_ms"],bytes=m.get("bytes",0),
                        file=stem+audio_ext_for_format(fmt),manifest=mp.name,
                        sample=str((m.get("segments") or [{}])[0].get("text",""))[:200])
                    recovered=True
                continue
        if r.get("storage_kind") not in ({"pool_manifest_v1","pool_shard_mount_v1"} if mounted_manifest is not None else {"pool_manifest_v1"}):
            raise ApiError(409,"服务端这一章仍有旧式实体语料；请先在源服务执行 Update 迁移为单句压缩共享池再下载")
        candidates[i]=r
    return ChapterPlan(task,chapter_index,remote_index,expected_chapter_md5,
                       str(detail.get("title") or task.get("title") or ""),candidates,existing_by_index,recovered)


def _selection(plans,max_chunks):
    left=max_chunks;out=[]
    for p in plans:
        ids=list(p.candidates)[:left]
        if ids:
            out.append(dict(chapter=p.remote,md5=p.md5,chunks=ids));left-=len(ids)
        if not left:break
    return out


def _selected(reply,source,voice,requested,cap):
    if not isinstance(reply,dict):raise _fail("远端大包回执无效")
    _identity_ok(reply,source,voice)
    token=reply.get("package_id");size=reply.get("bytes");sha=reply.get("sha256")
    if (not isinstance(token,str) or not _TOKEN.fullmatch(token) or type(size) is not int
            or not 0<size<=cap["max_bytes"] or not isinstance(sha,str) or not _SHA.fullmatch(sha)):
        raise _fail("远端大包回执字节数或SHA无效")
    got=reply.get("selected")
    if not isinstance(got,list) or not got or len(got)>len(requested):
        raise _fail("远端大包选择不符")
    for pos,(row,want) in enumerate(zip(got,requested)):
        if (not isinstance(row,dict) or set(row)!={"chapter","md5","chunks"}
                or (row["chapter"],row["md5"])!=(want["chapter"],want["md5"])
                or not isinstance(row["chunks"],list) or not row["chunks"]
                or any(type(i) is not int for i in row["chunks"])
                or row["chunks"]!=want["chunks"][:len(row["chunks"])]
                or (pos<len(got)-1 and row["chunks"]!=want["chunks"])):
            raise _fail("远端大包返回未请求或非顺序语料块")
    return token,size,sha,got


def _release(base,book_id,token):
    if not isinstance(token,str) or not _TOKEN.fullmatch(token):return
    try:
        with direct_urlopen(Request(base.rstrip("/")+_root(book_id)+"/"+token,method="DELETE"),
                            timeout=3,allow_redirects=False) as r:
            r.read(4096)
        return True
    except (OSError,URLError,HTTPError):
        # Source temp storage has a bounded TTL even if connection is gone.
        return False


@dataclass
class Spool:
    file: object
    token: str
    reply: dict
    base: str
    book_id: str
    closed: bool=False
    remote_released: bool=False

    def close(self):
        if self.closed:return
        self.closed=True
        try:self.file.close()
        finally:
            try:
                if not self.remote_released:_release(self.base,self.book_id,self.token)
            finally:_SLOTS.release()


def _open_package(lib,job_id,base,source,voice,requested,cap,allowed,*,speculative=False):
    """Bounded disk spool and separate network admission, exact Range resume."""
    if not _SLOTS.acquire(allowed,speculative=speculative):return None
    file=None;token=None;owned=True;network=False
    started=time.perf_counter();headers_ms=0.;body_ms=0.;received=0;retries=0
    try:
        if not allowed():raise Deferred()
        # A conservative global cap leaves headroom for the SQLite WAL and
        # avoids consuming the last free space with concurrent anonymous files.
        if shutil.disk_usage(tempfile.gettempdir()).free<_SLOTS.limit*MAX_BYTES+_MIN_DISK_HEADROOM:
            raise _fail("本机暂存磁盘空间不足，已保留已提交语料")
        network=_NETWORK.acquire(allowed,speculative=speculative)
        if not network:return None
        payload=dict(voice=voice,book_md5=source["book_md5"],revision=source["revision"],chapters=requested)
        pre=time.perf_counter()
        for retry in range(4):
            try:
                reply=lib._tts_post_json(base,_root(source["book_id"]),payload,timeout=120)
                break
            except ApiError as exc:
                if exc.extra.get("remote_status")!=503 or retry==3:raise
                if not allowed():raise Deferred()
                time.sleep(.5*(retry+1))
        token=reply.get("package_id") if isinstance(reply,dict) else None
        token,size,sha,_got=_selected(reply,source,voice,requested,cap)
        prepare_ms=(time.perf_counter()-pre)*1000
        file=tempfile.TemporaryFile(mode="w+b")
        digest=hashlib.sha256()
        uri=base.rstrip("/")+_root(source["book_id"])+"/"+token
        etag='"'+sha+'"'
        while received<size:
            if not allowed():raise Deferred()
            offset=received;headers={"Accept":"application/zip"}
            if offset:headers.update({"Range":f"bytes={offset}-","If-Range":etag})
            attempt=time.perf_counter()
            try:
                with direct_urlopen(Request(uri,headers=headers),timeout=20,allow_redirects=False) as resp:
                    headers_ms+=(time.perf_counter()-attempt)*1000
                    response_status=resp.status
                    if (response_status!=(206 if offset else 200)
                            or resp.headers.get("ETag")!=etag
                            or resp.headers.get("X-Pool-Package-SHA256")!=sha
                            or resp.headers.get("Content-Length")!=str(size-offset)
                            or (offset and resp.headers.get("Content-Range")!=f"bytes {offset}-{size-1}/{size}")):
                        raise _fail("语料大包续传响应的身份或字节范围无效")
                    while received<size:
                        if not allowed():raise Deferred()
                        t=time.perf_counter()
                        try:chunk=resp.read(min(_READ_BYTES,size-received))
                        except http.client.IncompleteRead as exc:
                            chunk=exc.partial
                        finally:body_ms+=(time.perf_counter()-t)*1000
                        if not chunk:break
                        if len(chunk)>size-received:raise _fail("远端返回多余语料字节")
                        try:
                            if file.write(chunk)!=len(chunk):raise OSError("short write")
                        except OSError as exc:raise _fail("本机大包暂存写入失败，已保留此前已提交语料") from exc
                        digest.update(chunk);received+=len(chunk)
                if received==size:break
                raise EOFError("语料大包连接提前结束")
            except HTTPError as exc:
                # 410/416 or any other HTTP contract failure is not a reason
                # to silently reprepare a potentially different ZIP or v1.
                if exc.code not in (502,503,504):
                    raise _fail(f"远端语料大包下载失败 HTTP {exc.code}") from exc
                if retries>=3:raise _fail(f"远端语料大包暂时不可用 HTTP {exc.code}") from exc
            except (URLError,OSError,http.client.HTTPException,EOFError) as exc:
                if retries>=3:raise _fail("大包下载连接多次中断；已提交语料保留，请续传") from exc
            retries+=1
            if not allowed():raise Deferred()
            time.sleep(.15*retries)
        if received!=size or digest.hexdigest()!=sha:
            raise _fail("大包整文件 SHA256 校验失败，未写入语料")
        file.seek(0)
        lib._record_pool_transfer(job_id,requests=1,wire_bytes=received,http_wall_ms=(time.perf_counter()-started)*1000,
            http_timed_requests=1,http_headers_wall_ms=headers_ms+prepare_ms,http_body_wall_ms=body_ms,
            http_body_bytes=received,v2_packages=1,v2_prepare_wall_ms=prepare_ms,v2_resume_requests=retries)
        # Transfer is now independently verified. Free source storage before
        # waiting for local SQL; the receiver has an immutable private spool.
        _NETWORK.release();network=False
        released=_release(base,source["book_id"],token)
        spool=Spool(file,token,reply,base,source["book_id"],remote_released=released);file=None;owned=False
        return spool
    except Deferred:
        raise
    except Exception:
        lib._record_pool_transfer(job_id,failed_requests=1,wire_bytes=received,http_wall_ms=(time.perf_counter()-started)*1000)
        raise
    finally:
        if network:_NETWORK.release()
        if file is not None:file.close()
        if owned:
            try:_release(base,source["book_id"],token)
            finally:_SLOTS.release()


def _admission(lib,job_id,book,pinned):
    # Called by the shared pool writer before taking a transaction. The
    # SQLite read-only point lookup does not enter the crawler writer lock.
    if not lib._pool_prefetch_allowed(job_id):return False
    if pinned:
        service=lib.canonical_service
        try:
            with closing(sqlite3.connect(service.db.path.resolve().as_uri()+"?mode=ro",uri=True,timeout=.2)) as db:
                row=db.execute("SELECT book_md5,revision FROM canonical_identity WHERE work_id=?",(book["canonical_ref"],)).fetchone()
        except sqlite3.Error as exc:
            raise _fail("无法核验本地当前正文，暂不写入语料") from exc
        if not row or tuple(row)!=pinned:raise _fail("同步期间本地正文修订发生变化")
    return True


def _pinned(lib,book):
    if not book.get("canonical_ref") or not getattr(lib,"canonical_service",None):return None
    s=lib.canonical_service.canonical_summary(book["canonical_ref"])
    return (s.get("book_md5"),s.get("revision"))


def _wait(lib,job_id):
    if not lib._job_wait_while_paused(job_id):raise SyncCancelled()


def _prefetch(pool,fn):
    return pool.submit(fn)


def execute(lib,job_id,job,book,base,identity,audio,index,chapter_map,tasks,voice,resolve_id,
            *,voice_id="",voice_name="",voice_key="",mode="missing",on_result,on_error):
    """Default v1 policy; explicit v2 only falls back on capability 404/405."""
    if not enabled():
        lib._job_update(job_id,pool_transfer_protocol="v1",pool_transfer_selection="default_measured")
        return False
    cap=capabilities(lib,base)
    if cap is None:
        lib._job_update(job_id,pool_transfer_protocol="v1",pool_transfer_selection="source_404_405")
        return False
    lib._job_update(job_id,pool_transfer_protocol="v2",pool_transfer_selection="explicit_opt_in")
    if not tasks:return True
    # Match Reader's optional module/import environment so the global writer
    # hub and pool backend are shared with existing v1 downloads.
    transfer=lib._pool_transfer_support(job_id,voice or "discover",str(tasks[0].get("md5") or ""))
    data=Path(os.environ.get("NOVEL_TTS_DATA_DIR") or os.environ.get("EBOOK_TTS_DATA_DIR") or lib.dir.parent/"synthesis").expanduser().resolve()
    pool=None
    pinned=_pinned(lib,book)
    def allowed():return _admission(lib,job_id,book,pinned)
    def transport_allowed():return lib._pool_prefetch_allowed(job_id)
    remaining=list(tasks);catalogs={}
    ahead=DownloadAhead(lambda:lib._pool_prefetch_allowed(job_id))
    net=ThreadPoolExecutor(max_workers=1,thread_name_prefix="reader-pool-v2-ahead")
    pending=None
    def save(rid):
        lib._assert_pool_sync_revision(job_id,book)
        if pinned and not _admission_identity(lib,book,pinned):raise _fail("写入语料后正文已变化，旧语料不关联新书")
        start=time.perf_counter()
        lib._save_sync_index(audio,index,chapter_map,book,rid,voice_id=voice_id,
            voice_name=voice_name,voice_key=voice_key,variant_id=voice,book_md5=str(identity.get("book_md5") or ""))
        lib._record_pool_transfer(job_id,index_wall_ms=(time.perf_counter()-start)*1000)
    def publish(plans,rid,receipts):
        by_local={p.local:p for p in plans};changed=set()
        for ci,rows in receipts:
            p=by_local.get(ci)
            if p is None or not isinstance(rows,dict) or any(i not in p.candidates for i in rows):
                raise _fail("本机共享池提交回执位置不符")
            for i,row in rows.items():
                p.rows[i]=row;p.candidates.pop(i);p.downloaded+=1
            if rows:changed.add(ci)
        for ci in changed:
            chapter_map[ci]=by_local[ci].row()
        if changed:save(rid)
        return sum(len(r) for _,r in receipts)
    def report_complete(plans):
        for p in plans:
            if not p.candidates and not p.reported:
                p.reported=True
                if p.rows:on_result(p.task,dict(downloaded_chunks=p.downloaded,skipped=not p.downloaded and not p.recovered and mode!="resync"))
                else:on_error(p.task,ApiError(422,"没有可用的分段"))
    try:
        while remaining:
            _wait(lib,job_id);lib._assert_pool_sync_revision(job_id,book)
            task=remaining[0];rid=resolve_id(task)
            if not rid:
                remaining.pop(0);on_error(task,ApiError(409,"没有找到这一章对应的服务端书籍"));continue
            source=catalogs.get(rid)
            if source is None:source=catalogs[rid]=_source(lib,base,rid)
            group=[];seen_remote=set()
            while remaining and len(group)<cap["max_chapters"]:
                t=remaining[0]
                if resolve_id(t)!=rid:break
                ci=as_int(t.get("index"),-1);ri=as_int(t.get("remote_index"),ci);md5=str(t.get("md5") or "")
                if ci<0 or ri<0 or not _MD5.fullmatch(md5):
                    if group:break
                    remaining.pop(0);on_error(t,ApiError(409,"章节身份无效"));continue
                if ri in seen_remote:break
                row=source["chapters"].get(ri)
                if not row or row.get("md5")!=md5:
                    raise _fail("远端源章节与已选分句合同不一致")
                seen_remote.add(ri);group.append((t,ci,ri,md5));remaining.pop(0)
            if not group:continue
            if not voice:
                ri=group[0][2]
                detail=lib._tts_get_json(base,f"/api/v1/reader/books/{quote(rid,safe='')}/chapters/{ri}",strict=True)
                voice=str(detail.get("variant_id") or "")
                if not voice:raise _fail("远端未提供准确音色版本")
            details=_bulk_detail(lib,base,source,voice,group)
            plans=[];recovered=False
            for (t,ci,ri,md5),detail in zip(group,details):
                try:p=plan_local_chapter(lib,audio,index,chapter_map,t,ci,ri,md5,voice,mode,detail)
                except ApiError as exc:
                    if exc.extra.get("fatal_pool_transfer"):raise
                    on_error(t,exc);continue
                plans.append(p)
                if p.recovered:chapter_map[p.local]=p.row();recovered=True
            if recovered:save(rid)
            report_complete(plans)
            while any(p.candidates for p in plans):
                _wait(lib,job_id)
                request=_selection(plans,cap["max_chunks"])
                spool=None
                lib._job_update(job_id,current={"phase":"download","index":next(p.local for p in plans if p.candidates),
                    "title":next(p.title for p in plans if p.candidates)},
                    message=f"原压缩语料大包 · {len(request)} 章 / {sum(len(c['chunks']) for c in request)} 块")
                if pending is not None:
                    wanted,future=pending;pending=None
                    if wanted!=request:
                        # A previous partial/deferred commit changed the
                        # predicted suffix. Its errors are irrelevant to this
                        # precise new selection; close any speculative spool.
                        if not future.cancel():
                            try:
                                unused=future.result()
                                if unused:unused.close()
                            except Exception:pass
                    else:
                        try:spool=future.result()
                        except Deferred:spool=None
                try:
                    if spool is None:spool=_open_package(lib,job_id,base,source,voice,request,cap,transport_allowed)
                except Deferred:
                    _wait(lib,job_id);continue
                if spool is None:raise _fail("没有收到语料大包")
                prepared=None;parse_slot=False
                try:
                    _wait(lib,job_id);lib._assert_pool_sync_revision(job_id,book)
                    got=spool.reply["selected"]
                    by_remote={p.remote:p for p in plans}
                    chosen={}
                    for ch in got:
                        p=by_remote[ch["chapter"]]
                        chosen[p.remote]=dict(md5=p.md5,expected={i:p.candidates[i] for i in ch["chunks"]},
                                              local_chapter=p.local,folder=audio)
                    # Only after exact selection has been frozen may network
                    # prefetch start for the remaining suffix. If both global
                    # transient slots are busy, speculative admission returns
                    # immediately and the owner uses normal backpressure.
                    accepted={ch["chapter"]:set(ch["chunks"]) for ch in got}
                    following=[];left=cap["max_chunks"]
                    for p in plans:
                        ids=[i for i in p.candidates if i not in accepted.get(p.remote,set())][:left]
                        if ids:following.append(dict(chapter=p.remote,md5=p.md5,chunks=ids));left-=len(ids)
                        if not left:break
                    if following and pending is None and allowed():
                        pending=(following,_prefetch(net,lambda f=following:_open_package(lib,job_id,base,source,voice,f,cap,transport_allowed,speculative=True)))
                    if not _PARSE.acquire(allowed):raise Deferred()
                    parse_slot=True
                    start=time.perf_counter();timings={}
                    try:
                        prepared=transfer.prepare_receive_v2(spool.file,rid,source["book_md5"],voice,source["revision"],
                            chosen,write=atomic_write_bytes,expected_sha256=spool.reply["sha256"])
                        if pool is None:
                            pool,_materialize,_root_path=_pool_backend(create=True,expected_root=data/"readaloud"/"asset-pool")
                        receipts=transfer.receive_prepared(pool,prepared,session=ahead.receiver(lambda:transfer.shared_receiver(pool)),
                                                          allowed=allowed,metrics=timings)
                    except transfer.ReceiveDeferred:
                        continue
                    except transfer.ReceivePartialError as exc:
                        publish(plans,rid,exc.receipts);report_complete(plans)
                        if isinstance(exc.cause,transfer.ReceiveDeferred):continue
                        raise _fail("语料大包部分已提交，剩余失败："+str(exc.cause)) from exc
                    except transfer.TransferError as exc:
                        lib._record_pool_transfer(job_id,failed_persists=1)
                        raise _fail("语料大包未通过核验："+str(exc)) from exc
                    finally:
                        lib._record_pool_transfer(job_id,persist_wall_ms=(time.perf_counter()-start)*1000,**timings)
                    received=publish(plans,rid,receipts)
                    expected=sum(len(c["chunks"]) for c in got)
                    if received!=expected:raise _fail("本机语料大包提交回执不完整，已提交数据保留")
                    lib._record_pool_transfer(job_id,committed_bundles=1,committed_chunks=received,committed_wire_bytes=spool.reply["bytes"])
                    if hasattr(lib,"clips"):lib.clips.next_scan=0
                    report_complete(plans)
                except Deferred:
                    # Release spool/parse slot before waiting for a paused job.
                    continue
                finally:
                    prepared=None
                    if parse_slot:_PARSE.release()
                    spool.close()
        return True
    finally:
        if pending is not None:
            _,future=pending
            if not future.cancel():
                try:
                    extra=future.result()
                    if extra:extra.close()
                except Exception:pass
        net.shutdown(wait=True,cancel_futures=True)
        stats=ahead.close()
        if stats:lib._record_pool_transfer(job_id,**stats)


def _admission_identity(lib,book,pinned):
    service=lib.canonical_service
    with closing(sqlite3.connect(service.db.path.resolve().as_uri()+"?mode=ro",uri=True,timeout=.5)) as db:
        row=db.execute("SELECT book_md5,revision FROM canonical_identity WHERE work_id=?",(book["canonical_ref"],)).fetchone()
    return bool(row and tuple(row)==pinned)

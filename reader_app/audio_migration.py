"""Local-only management gateway for verified legacy TTS pool conversions.

The worker owns transactional audio migration. Never send a destructive pool
request to a configured external speech service, and never infer old corpus
from a directory name alone.
"""
from __future__ import annotations

from collections import Counter
import http.client
import json
from pathlib import Path
import re
import threading
import time
import uuid
from urllib.parse import quote, urlencode

from .server import ApiError, AUDIO_EXTENSIONS, CHUNK_JSON_RE, read_json_file, write_json_file

_ACTIVE={"queued","running","stopping","cancelling"}
_MAX_RESPONSE=8*1024*1024
_ID=re.compile(r"^[A-Za-z0-9_-]{4,128}$")
_MD5=re.compile(r"^[0-9a-f]{32}$")


def _stable_id(value):
    value=str(value or "").lower()
    compact=value.replace("-","")
    return compact if re.fullmatch(r"[0-9a-f]{32}",compact) else value


def _int(value):
    try:return max(0,int(value or 0))
    except (TypeError,ValueError):return 0


class Gateway:
    def __init__(self,server):
        self.server=server
        self.shelf=server.library
        self.lock=threading.RLock()
        self.active={}
        self.journal=self.shelf.dir/"pool-migration-jobs.json"
        loaded=read_json_file(self.journal,{})
        self.jobs=loaded.get("jobs",{}) if isinstance(loaded,dict) else {}
        for job in self.jobs.values():
            if self._running(job):
                job.update(status="interrupted",message="管理服务重新启动；请刷新旧语料状态后继续")
        self.shelf._pool_migration_guard=self.busy

    def _request(self,path,method="GET",body=None,timeout=8):
        target=self.server.local_speech.proxy_target()
        if target is None:
            raise ApiError(503,"本机合成服务未运行；旧语料状态未确认")
        host,port=target
        if host not in ("127.0.0.1","::1"):
            raise ApiError(403,"只允许连接本机回环合成服务")
        conn=http.client.HTTPConnection(host,int(port),timeout=timeout)
        try:
            conn.request(method,path,body=json.dumps(body).encode("utf8") if body is not None else None,
                         headers={"Content-Type":"application/json"} if body is not None else {})
            response=conn.getresponse()
            data=response.read(_MAX_RESPONSE+1)
            if len(data)>_MAX_RESPONSE:raise ApiError(502,"本机旧语料状态响应过大")
            try:result=json.loads(data)
            except (ValueError,TypeError):
                raise ApiError(502,"本机旧语料状态响应无效")
            if response.status>=400:
                detail=result.get("detail") or result.get("error") if isinstance(result,dict) else ""
                raise ApiError(response.status,str(detail or "本机迁移请求失败"))
            if not isinstance(result,dict):raise ApiError(502,"本机迁移状态格式错误")
            return result
        except (OSError,http.client.HTTPException) as exc:
            raise ApiError(503,"无法连接本机合成服务，迁移状态暂不可确认") from exc
        finally:conn.close()

    def _catalogue(self):
        self.shelf.ensure_canonical_views()
        books=read_json_file(self.shelf.books_file,{}).get("books",[])
        authority=self.server.service.canonical_list()
        if isinstance(authority,dict):authority=authority.get("books",[])
        return {str(row["work_id"]):row for row in authority},books

    def _save_jobs(self):
        # Only job metadata, no PCM/text; bounded and no historical backups.
        while len(self.jobs)>64:
            oldest=next((k for k,v in self.jobs.items() if not self._running(v)),None)
            if oldest is None:break
            self.jobs.pop(oldest)
        write_json_file(self.journal,{"jobs":self.jobs},backup=False)

    def _local_scan(self,book):
        """Metadata-only inventory. Local portable chunks not registered in the
        worker are explicitly blocked, and are never mistaken for worker data."""
        root=self.shelf.resolve_audio(book)
        if not root or not root.is_dir():return []
        records=[]
        for folder in [root,*self.shelf._iter_voice_dirs(root)]:
            try:paths=list(folder.iterdir())
            except OSError:continue
            for path in paths:
                if not path.is_file() or path.is_symlink() or path.suffix.lower() not in AUDIO_EXTENSIONS:
                    continue
                manifest_path=path.with_suffix(".json")
                if not CHUNK_JSON_RE.fullmatch(manifest_path.name):
                    continue
                manifest=read_json_file(manifest_path,{})
                if isinstance(manifest,dict) and manifest.get("storage_kind")=="pool_manifest_v1":
                    # Physical materialization beside a virtual recipe is not
                    # a legacy entity and cannot be deleted as part of this plan.
                    continue
                records.append(dict(bytes=path.stat().st_size,format=path.suffix.lower().lstrip("."),
                    reason=("本机阅读下载语料未在合成池注册，暂不能安全迁移" if manifest_path.is_file()
                            else "旧本地音频缺少可验证分句清单，保留原文件")))
        return records

    @staticmethod
    def _aliases(work,book):
        ids={_stable_id(work)}
        for value in book.get("legacy_ids",[]):
            ids.add(_stable_id(value))
        for proof in book.get("legacy_migrations",[]):
            for key in ("reader_id","legacy_work_id"):
                if proof.get(key):ids.add(_stable_id(proof[key]))
        return ids

    @staticmethod
    def _public_target(row):
        return {k:row.get(k) for k in ("book_id","book_md5","work_id","storage_key",
               "legacy_chunks","legacy_bytes","eligible_chunks","blocked_chunks",
               "has_legacy","can_start","active_blocked","blockers","job")}

    def _worker_rows(self):
        payload=self._request("/api/v1/reader/pool-migration")
        rows=payload.get("books")
        if not isinstance(rows,list):raise ApiError(502,"旧语料批量状态格式不正确")
        return [r for r in rows if isinstance(r,dict)],bool(payload.get("active_blocked"))

    @staticmethod
    def _running(job):
        return isinstance(job,dict) and job.get("status") in _ACTIVE

    def _observe(self,rows):
        actual={str(r.get("book_id")):r for r in rows}
        with self.lock:
            for work,data in list(self.active.items()):
                row=actual.get(data["target"])
                # Aggregated metadata can lag a newly submitted job. Clear
                # only a matching acknowledged terminal job, never a missing
                # or older job from the short-lived worker status cache.
                terminal=row.get("job") if row else None
                if isinstance(terminal,dict) and terminal.get("id")==data.get("job_id") and not self._running(terminal):
                    self.active.pop(work,None)

    def busy(self):
        with self.lock:
            if any(self._running(job) for job in self.jobs.values()):return True
            known=bool(self.active)
        if not known:return False
        if self.server.local_speech.proxy_target() is None:
            with self.lock:self.active.clear()
            return False
        try:
            rows,_=self._worker_rows()
            self._observe(rows)
        except ApiError:
            return True
        with self.lock:return bool(self.active)

    def status(self):
        authority,books=self._catalogue()
        local={str(b.get("id")):b for b in books}
        try:
            worker,global_busy=self._worker_rows()
            self._observe(worker)
            available=True; error=""
        except ApiError as exc:
            worker=[];global_busy=False;available=False;error=exc.message
        with self.shelf.sync_guard:
            reader_busy=bool(self.shelf._running_sync_jobs_locked())
        result=[]
        for work,snap in authority.items():
            book=local.get(work,{})
            current=str(snap.get("book_id") or "")
            digest=str(snap.get("book_md5") or "")
            aliases=self._aliases(work,book)
            targets=[];seen=set()
            if snap.get("complete") and _MD5.fullmatch(digest) and current:
                ordered=sorted(worker,key=lambda r:str(r.get("book_id"))!=current)
                for row in ordered:
                    rid=str(row.get("book_id") or "")
                    row_work=_stable_id(row.get("work_id"))
                    if not _ID.fullmatch(rid) or str(row.get("book_md5") or "")!=digest:
                        continue
                    # Current exact content ID may predate work metadata;
                    # historical IDs must additionally prove the stable work.
                    if rid!=current and (not row_work or row_work not in aliases):continue
                    storage=row.get("storage_key") or rid
                    if storage in seen:continue
                    seen.add(storage)
                    targets.append(self._public_target(row))
            local_old=self._local_scan(book) if book else []
            old_count=sum(_int(t["legacy_chunks"]) for t in targets)+len(local_old)
            eligible_targets=[t for t in targets if t.get("can_start") and _int(t.get("eligible_chunks"))]
            selected=(next((t for t in targets if self._running(t.get("job"))),None)
                      or next(iter(eligible_targets),None)
                      or next((t for t in targets if _int(t.get("legacy_chunks")) or t.get("job")),None))
            blockers=[]
            for target in targets:
                for blocker in target.get("blockers") or []:
                    if isinstance(blocker,dict):
                        blockers.append({k:blocker[k] for k in ("variant","chapter","chunk","reason") if k in blocker})
            if local_old:
                labels=Counter(row["reason"] for row in local_old)
                blockers.extend(dict(reason=reason,count=count) for reason,count in labels.items())
            if reader_busy and old_count:
                blockers.append(dict(reason="阅读朗读数据任务运行中，请结束后再转换"))
            result.append(dict(work_id=work,book_id=current,book_md5=digest,old_count=old_count,
                legacy_chunks=old_count,legacy_bytes=sum(_int(t["legacy_bytes"]) for t in targets)+sum(t["bytes"] for t in local_old),
                eligible_chunks=sum(_int(t.get("eligible_chunks")) for t in targets),
                blocked_chunks=sum(_int(t.get("blocked_chunks")) for t in targets)+len(local_old),
                local_old_count=len(local_old),has_legacy=old_count>0,
                eligible=bool(available and not reader_busy and not global_busy and eligible_targets),
                can_start=bool(available and not reader_busy and not global_busy and eligible_targets),
                active_blocked=bool(reader_busy or global_busy or any(t.get("active_blocked") for t in targets)),
                blockers=blockers,job=(selected or {}).get("job"),target_book_id=(selected or {}).get("book_id"),
                targets=targets,worker_available=available))
        # A current content edit does not change the exact approved target of an
        # already-started job; it may still be observed/stopped by its owner.
        with self.lock:
            for row in result:
                aggregate=self.jobs.get(row["work_id"])
                active=self.active.get(row["work_id"])
                if active and not row["job"]:
                    prior=next((r for r in worker if r.get("book_id")==active["target"]),None)
                    if prior:
                        row.update(job=prior.get("job"),target_book_id=prior.get("book_id"),
                                   eligible=False,can_start=False,active_blocked=True)
                if aggregate and (self._running(aggregate) or not self._running(row["job"])):
                    row["job"]=dict(aggregate)
                    if self._running(aggregate):
                        row.update(eligible=False,can_start=False,active_blocked=True)
        return dict(books=result,worker_available=available,error=error)

    def detail(self,work_id):
        row=next((r for r in self.status()["books"] if r["work_id"]==str(work_id)),None)
        if row is None:raise ApiError(404,"当前统一书籍不存在")
        return row

    def _start_target(self,target,digest):
        return self._request("/api/v1/reader/books/"+quote(target,safe="")+"/pool-migration",
                "POST",{"book_md5":digest,"remove_originals":True},timeout=15)

    def _worker_detail(self,target,digest):
        return self._request("/api/v1/reader/books/"+quote(target,safe="")+"/pool-migration?"+
                             urlencode({"book_md5":digest}))

    @staticmethod
    def _counts(worker_job):
        return {k:_int(worker_job.get(k)) for k in
                ("total","processed","converted","verified","removed_files","removed_bytes")}

    def start(self,work_id,payload):
        if payload.get("remove_originals") is not True:
            raise ApiError(400,"必须明确确认验证迁移成功后删除旧音频")
        work_id=str(work_id)
        with self.shelf.sync_guard:
            if self.shelf._running_sync_jobs_locked():
                raise ApiError(409,"已有阅读朗读数据任务运行中")
            if self.busy():
                raise ApiError(409,"已有旧语料转换任务在运行")
            row=self.detail(work_id)
            target_id=str(payload.get("book_id") or "")
            if (str(payload.get("current_book_id") or "")!=row["book_id"]
                    or str(payload.get("book_md5") or "")!=row["book_md5"]):
                raise ApiError(409,"当前书籍版本变化，请重新检查旧语料")
            targets=[t for t in row["targets"] if t.get("can_start") and _int(t.get("eligible_chunks"))]
            if not row["can_start"] or target_id not in {t["book_id"] for t in targets}:
                raise ApiError(409,"此旧语料不能安全转换，请重新预览")
            targets.sort(key=lambda t:t["book_id"]!=target_id)
            queue=[dict(book_id=t["book_id"],eligible_chunks=_int(t["eligible_chunks"])) for t in targets]
            job=dict(id=uuid.uuid4().hex,status="running",work_id=work_id,book_md5=row["book_md5"],
                     current_book_id=row["book_id"],targets=queue,target_total=len(queue),target_done=0,
                     current_target=target_id,total=sum(t["eligible_chunks"] for t in queue),
                     processed=0,converted=0,verified=0,removed_files=0,removed_bytes=0,errors=[],
                     cancel_requested=False,message="准备转换已确认的旧语料")
            with self.lock:
                self.jobs[work_id]=job
                self._save_jobs()
            try:
                result=self._start_target(target_id,row["book_md5"])
                worker_job=result.get("job")
                if not isinstance(worker_job,dict):raise ApiError(502,"合成服务未返回迁移任务")
                with self.lock:
                    self.active[work_id]=dict(target=target_id,digest=row["book_md5"],job_id=worker_job.get("id"))
                thread=threading.Thread(target=self._monitor,args=(work_id,job["id"],worker_job),
                                        daemon=True,name="reader-pool-migration")
                thread.start()
            except Exception as exc:
                with self.lock:
                    job.update(status="failed",message=str(exc))
                    self._save_jobs()
                raise
            row.update(job=dict(job),target_book_id=target_id,eligible=False,can_start=False,active_blocked=True)
            return row

    def _monitor(self,work_id,plan_id,worker_job):
        cumulative={k:0 for k in ("processed","converted","verified","removed_files","removed_bytes")}
        failures=[]
        try:
            with self.lock:
                job=self.jobs[work_id]
                if job["id"]!=plan_id:return
                targets=list(job["targets"]);digest=job["book_md5"]
            for index,target in enumerate(targets):
                rid=target["book_id"]
                if index:
                    with self.shelf.sync_guard:
                        with self.lock:
                            if job.get("cancel_requested"):
                                job.update(status="stopped",message="已停止；未开始的旧语料保留")
                                break
                        current=self.server.service.canonical_snapshot(work_id)
                        if current.get("book_id")!=job["current_book_id"] or current.get("book_md5")!=digest:
                            raise ApiError(409,"书籍版本已变，剩余旧语料未处理")
                        if self.shelf._running_sync_jobs_locked():
                            raise ApiError(409,"阅读数据任务已运行，剩余旧语料未处理")
                        status=self._worker_detail(rid,digest)
                        # A preceding terminal status may briefly precede release
                        # of the worker's mutation lock. Wait only a few seconds;
                        # never compete with a different active generation job.
                        for _ in range(5):
                            if status.get("can_start") or not status.get("active_blocked") or not _int(status.get("eligible_chunks")):
                                break
                            time.sleep(.25)
                            status=self._worker_detail(rid,digest)
                        if not _int(status.get("legacy_chunks")):
                            with self.lock:
                                job["target_done"]+=1
                                job["total"]=max(job["processed"],job["total"]-target["eligible_chunks"])
                            continue
                        if not status.get("can_start"):
                            failures.append(dict(book_id=rid,reason="此份旧语料状态已变，未处理"))
                            continue
                        result=self._start_target(rid,digest)
                        worker_job=result.get("job")
                        if not isinstance(worker_job,dict):raise ApiError(502,"未返回后续迁移任务")
                        with self.lock:
                            self.active[work_id]=dict(target=rid,digest=digest,job_id=worker_job.get("id"))
                with self.lock:job["current_target"]=rid
                stop_sent=False
                while True:
                    counts=self._counts(worker_job)
                    with self.lock:
                        for k in cumulative:job[k]=cumulative[k]+counts[k]
                        job["message"]=str(worker_job.get("message") or "正在校验并转换旧语料")
                        cancel=job.get("cancel_requested")
                    if not self._running(worker_job):break
                    if cancel and not stop_sent:
                        self._request("/api/v1/reader/books/"+quote(rid,safe="")+"/pool-migration/stop",
                                      "POST",{"book_md5":digest})
                        stop_sent=True
                    time.sleep(.75)
                    worker_job=self._worker_detail(rid,digest).get("job")
                    if not isinstance(worker_job,dict):raise ApiError(503,"迁移任务状态丢失，请刷新")
                for k in cumulative:cumulative[k]+=counts[k]
                status=worker_job.get("status")
                for item in worker_job.get("errors") or []:
                    failures.append(dict(book_id=rid,reason=str(item)[:500]))
                if status not in ("done","completed","completed_with_errors"):
                    failures.append(dict(book_id=rid,reason="目标未完整完成："+str(status)))
                    with self.lock:
                        job.update(status="stopped" if job.get("cancel_requested") else "interrupted",
                                   message="转换中断；已验证项保留，其余旧语料保留")
                    break
                if status=="completed_with_errors":
                    failures.append(dict(book_id=rid,reason="未通过验证的旧语料保留"))
                with self.lock:
                    job["target_done"]+=1
                    job["errors"]=failures[-50:]
                    self.active.pop(work_id,None)
                    self._save_jobs()
                    if job.get("cancel_requested"):
                        job.update(status="stopped",message="已停止；其余旧语料保留")
                        break
            with self.lock:
                if job["status"]=="running":
                    job.update(status="completed_with_errors" if failures else "completed",
                               message="部分旧语料保留，请检查错误" if failures else "已完成选中旧语料转换")
                job["errors"]=failures[-50:]
                self.active.pop(work_id,None)
                self._save_jobs()
        except Exception as exc:
            with self.lock:
                job=self.jobs.get(work_id)
                if job and job["id"]==plan_id:
                    failures.append(dict(reason=str(exc)[:500]))
                    job.update(status="interrupted",errors=failures[-50:],message="迁移中断，请重新检查实际旧语料")
                    self._save_jobs()

    def stop(self,work_id,job_id):
        work_id=str(work_id)
        with self.lock:
            job=self.jobs.get(work_id)
            active=self.active.get(work_id)
            if job and self._running(job):
                if str(job["id"])!=str(job_id or ""):raise ApiError(409,"迁移任务已变化，请刷新")
                job.update(cancel_requested=True,status="stopping",message="等待当前安全块完成")
                self._save_jobs()
                return dict(work_id=work_id,target_book_id=job.get("current_target"),job=dict(job))
        # Recovery after management restart: allow stop only of an observed
        # active worker job whose exact stable work/content mapping is proven.
        if active is None:
            row=self.detail(work_id)
            target=next((t for t in row["targets"] if self._running(t.get("job")) and
                         str(t["job"].get("id"))==str(job_id or "")),None)
            if not target:raise ApiError(404,"没有可停止的迁移任务")
            active=dict(target=target["book_id"],digest=target["book_md5"],job_id=job_id)
        if str(active["job_id"])!=str(job_id or ""):raise ApiError(409,"迁移任务已变化，请刷新")
        result=self._request("/api/v1/reader/books/"+quote(active["target"],safe="")+
                      "/pool-migration/stop","POST",{"book_md5":active["digest"]})
        return dict(work_id=work_id,target_book_id=active["target"],job=result.get("job"))

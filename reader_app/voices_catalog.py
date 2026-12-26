"""Progressive local book audio modal; independent local and remote proofs.

The local chapter directory is a current canonical header read. Verified
coverage matrices are produced by the same bounded management statistics job.
A remote service lookup is lazy, independent, and never needed to inspect local
chapters. Closing a browser cannot duplicate or cancel a shared verification.
"""
from __future__ import annotations

import hashlib
import json
import threading
import time
import uuid
from collections import deque

from . import manage_catalog as catalog
from .server import ApiError, as_int, normalize_service_url, LOG

_LOCK=threading.Lock()
_FIELDS=("index","title","md5","chars","sentences","vol","volume_title")


def _context(shelf,key):
    row,header,ready=catalog.reader_row(shelf,key)
    if header is not None:
        identity=header.get("identity") if ready and header.get("complete") else None
    else:
        identity=shelf._cached_identity(row)
        _,sig=shelf._public_book_signature(row)
        if not sig or not identity or int(identity.get("file_size") or -1)!=sig[0]:identity=None
    identity=dict(identity or {})
    if header is not None and identity.get("book_md5") and identity.get("book_md5")==header.get("book_md5"):
        # The raw canonical snapshot and compact SQL header may expose
        # book_id_candidate differently. The content ID itself is authoritative
        # and must not change a geometry token just because a read warmed it.
        identity["book_id_candidate"]=header.get("book_id") or identity.get("book_id_candidate")
    chapters=[{k:x.get(k) for k in _FIELDS} for x in identity.get("chapters") or [] if isinstance(x,dict)]
    public=catalog._public(shelf,row,header,bool(identity),{},scan=False)
    revision=(header or {}).get("revision") or row.get("revision")
    token=hashlib.sha256(json.dumps([row["id"],revision,identity.get("book_md5"),identity.get("book_id_candidate"),chapters],ensure_ascii=False,sort_keys=True,separators=(",",":")).encode()).hexdigest() if identity and chapters else ""
    return row,header,identity,chapters,public,token


def directory(shelf,key):
    row,header,identity,chapters,public,token=_context(shelf,key)
    return dict(book=public,identity={k:v for k,v in identity.items() if k!="chapters"},chapters=chapters,
                directory_only=True,geometry_token=token,directory_pending=not bool(token),
                error="" if token else "当前正文目录待核验")


def _check_token(expected,actual):
    if expected and expected!=actual:raise ApiError(409,"当前电子书版本已变化，请重新读取章节")


def _local_view(public,identity,chapters,matrix,*,known,previous):
    local_map=(matrix or {}).get("map") or {}
    local_voices=[];by_voice={};local_chapters={}
    for key,info in local_map.items():
        voice={**(info.get("voice") or {}),"key":key}
        if not voice.get("voice_id"):voice["voice_id"]=key
        local_voices.append(voice)
        vid=voice["voice_id"]
        group=by_voice.setdefault(vid,dict(voice_id=vid,name=voice.get("voice_name") or vid,source="local",
                                        local=dict(has_data=True,keys=[],chapters=0),server=dict(has_data=False,variants=[],chapters=0,chunks_done=0)))
        group["local"]["keys"].append(key)
        for ix,n in (info.get("chapters") or {}).items():
            if as_int(n,0)<=0:continue
            detail=(info.get("details") or {}).get(ix) or {}
            group["local"]["chapters"]+=1
            local_chapters.setdefault(int(ix),[]).append(dict(**voice,chunks=int(n),bytes=as_int(detail.get("bytes"),0),
                 duration_ms=as_int(detail.get("duration_ms"),0),sample=str(detail.get("sample") or ""),chapter_md5=detail.get("md5"),
                 verified=not previous,covered_sentences=detail.get("covered_sentences"),expected_sentences=detail.get("expected_sentences"),
                 complete=detail.get("complete") is True and not previous))
    out=[]
    for row in chapters:
        ix=as_int(row.get("index"),-1)
        cells=[c for c in local_chapters.get(ix,[]) if not c.get("chapter_md5") or c["chapter_md5"]==row.get("md5")]
        out.append(dict(row,local=cells,voices=[],remote=dict(matched=False),local_stats_known=known and not previous))
    local=dict(voices=local_voices,has_data=bool(local_voices),bytes=public.get("audio_directory_bytes",public.get("audio_size")),
               duration_ms=public.get("audio_duration_ms"),pool_logical_bytes=public.get("audio_pool_logical_bytes"),pool_unique_bytes=public.get("audio_pool_unique_bytes"))
    return dict(book=public,identity={**identity,"chapters":chapters},chapters=out,local=local,local_stats_known=known and not previous,
                local_previous=previous,local_proof_ready=not previous,all_scopes_known=bool((matrix or {}).get("all_scopes_known",known)),
                historical_scope_count=len((matrix or {}).get("historical_keys",[])),
                local_error="；".join((matrix or {}).get("errors",[])[:2]),voices=[],available_voices=list(by_voice.values()),
                remote=dict(available=False,pending=True,book_id=""),registration={},warnings=[],error="")


def local_matrix(shelf,key,geometry="",*,refresh=False):
    row,header,identity,chapters,public,token=_context(shelf,key);_check_token(geometry,token)
    canonical_key=row["id"]
    status=catalog.details(shelf,[canonical_key],refresh=refresh,poll=not refresh)["books"][0]
    manager=shelf._manage_detail_jobs;scope=catalog._scope(shelf,row,header)
    matrix,exact,verified_public=manager.matrix(canonical_key,scope,status.get("detail_job_id"))
    if status.get("detail_state")=="ready" and matrix is None:
        # Memory-bounded modal cache can evict old books; a new cache-only
        # verification just repopulates the existing persisted chapter map.
        status=catalog.details(shelf,[canonical_key],refresh=True)["books"][0]
    if exact and matrix is not None and token and status.get("detail_state") in ("queued","running","ready"):
        result=_local_view(verified_public or public,identity,chapters,matrix,known=matrix["known"],previous=False)
        return dict(result,geometry_token=token,detail_state="ready",detail_job_id=status.get("detail_job_id"),size_only_pending=status.get("detail_state")!="ready")
    # The previous exact same-geometry read can be shown but not authorize
    # deletion or downloads until the current job verifies it again.
    if refresh and matrix is not None and token:
        catalog_snapshot=dict(public);from .stats_cache import previous_cards
        previous_cards(shelf,[catalog_snapshot])
        previous=_local_view(catalog_snapshot,identity,chapters,matrix,known=False,previous=True)
    else:previous=None
    return dict(geometry_token=token,directory=directory(shelf,key) if not geometry else None,previous=previous,
                detail_state=status.get("detail_state","waiting"),detail_job_id=status.get("detail_job_id"),detail_phase=status.get("detail_phase"),
                detail_elapsed_ms=status.get("detail_elapsed_ms"),error=status.get("error") or "本地语料待核验",retry_after_ms=status.get("retry_after_ms",2500))


class _RemoteJobs:
    """One remote worker per library, bounded state and no duplicate scope."""
    def __init__(self,shelf):
        self.shelf=shelf;self.lock=threading.Lock();self.jobs={};self.pending=deque();self.thread=None

    def _run(self):
        while True:
            with self.lock:
                if not self.pending:self.thread=None;return
                j=self.pending.popleft();j["state"]="running"
            try:
                row,header,identity,chapters,public,token=_context(self.shelf,j["key"])
                service=self.shelf._service_snapshot(j["service_id"])
                if token!=j["geometry"] or normalize_service_url(service["url"])!=j["base"]:raise ApiError(409,"书籍或服务发生变化，请刷新")
                data=self.shelf.readaloud_corpora(row["id"],j["service_id"],_modal_context=(row,identity,service,public))
                if _context(self.shelf,j["key"])[-1]!=j["geometry"]:raise ApiError(409,"正文版本已变化，请刷新")
                # A remote unreachable result is explicit terminal status;
                # local matrix remains completely independent.
                state="ready" if (data.get("remote") or {}).get("available") else "error"
                error=data.get("error") or ""
            except Exception as exc:
                state="error";error=str(exc)[:260];data=None
                if not isinstance(exc,ApiError):LOG.exception("管理音色远端核验失败 %s",j["key"])
            with self.lock:j.update(state=state,result=data,error=error,finished=time.monotonic())

    def request(self,scope,key,service_id,base,geometry,refresh):
        with self.lock:
            now=time.monotonic();j=self.jobs.get(scope)
            if j and j["state"] in ("queued","running"):pass
            elif j and not refresh and now-j.get("finished",now)<120:pass
            else:
                if len(self.jobs)>=24 and scope not in self.jobs:
                    old=[(k,v) for k,v in self.jobs.items() if v["state"] not in ("queued","running")]
                    if old:self.jobs.pop(min(old,key=lambda item:item[1].get("finished",0))[0],None)
                    else:return dict(detail_state="waiting",error="其它远端矩阵核验中，请稍后刷新",retry_after_ms=5000)
                j=dict(id=uuid.uuid4().hex,key=key,service_id=service_id,base=base,geometry=geometry,state="queued",started=now,result=None,error="")
                self.jobs[scope]=j;self.pending.append(j)
                if self.thread is None:
                    self.thread=threading.Thread(target=self._run,name="ebook-modal-remote",daemon=True);self.thread.start()
            out=dict(detail_job_id=j["id"],detail_state=j["state"],detail_elapsed_ms=round((j.get("finished",now)-j["started"])*1000),
                     geometry_token=geometry,service_id=service_id,error=j["error"],retry_after_ms=3000)
            if j["state"] in ("ready","error"):out["data"]=j["result"]
            return out


def remote_matrix(shelf,key,geometry="",*,service_id="",refresh=False):
    row,header,identity,chapters,public,token=_context(shelf,key);_check_token(geometry,token)
    if not token:return dict(detail_state="waiting",error="当前正文目录待核验",retry_after_ms=3000)
    try:service=shelf._service_snapshot(service_id);base=normalize_service_url(service["url"])
    except ApiError as exc:return dict(detail_state="error",error=exc.message,geometry_token=token)
    sid=str(service["id"]);scope=(row["id"],token,sid,base)
    with _LOCK:
        if not hasattr(shelf,"_modal_remote_jobs"):shelf._modal_remote_jobs=_RemoteJobs(shelf)
        jobs=shelf._modal_remote_jobs
    return jobs.request(scope,row["id"],sid,base,token,refresh)


def compat_matrix(shelf,key,geometry="",*,service_id="",refresh=False):
    """Legacy combined GET now aliases the same async local/remote jobs.

    Field names remain compatible when ready. Pending counts are explicitly
    unknown; this endpoint never runs the old synchronous corpus scans.
    """
    d=directory(shelf,key);_check_token(geometry,d["geometry_token"])
    token=d["geometry_token"]
    local=local_matrix(shelf,key,token,refresh=refresh)
    remote=remote_matrix(shelf,key,token,service_id=service_id,refresh=refresh) if token else dict(detail_state="waiting",error="当前章节目录待核验")
    ld=local if local.get("detail_state")=="ready" else local.get("previous") or {}
    rd=(remote.get("data") or {}) if remote.get("detail_state")=="ready" else {}
    lm={int(x["index"]):x for x in ld.get("chapters") or []};rm={int(x["index"]):x for x in rd.get("chapters") or []}
    chapters=[]
    for row in d["chapters"]:
        ix=int(row["index"]);l=lm.get(ix);r=rm.get(ix)
        chapters.append(dict(row,local=l.get("local",[]) if l and l.get("md5")==row.get("md5") else [],
                             voices=r.get("voices",[]) if r and r.get("md5")==row.get("md5") else [],
                             remote=r.get("remote",{}) if r and r.get("md5")==row.get("md5") else {"matched":False},
                             local_stats_known=bool(ld.get("local_stats_known")),remote_stats_known=remote.get("detail_state")=="ready"))
    groups={item["voice_id"]:{**item,"local":{"has_data":False,"keys":[],"chapters":0}} for item in rd.get("available_voices") or [] if item.get("voice_id")}
    for v in ld.get("available_voices") or []:
        groups[v["voice_id"]]={**v,**groups.get(v["voice_id"],{}),"local":v["local"]}
    ls=local.get("detail_state");rs=remote.get("detail_state")
    state="ready" if ls==rs=="ready" else "running" if ls in ("queued","running") or rs in ("queued","running") else "error" if "error" in (ls,rs) else "waiting"
    return {**rd,**ld,"book":ld.get("book") or d["book"],"identity":{**d["identity"],"chapters":d["chapters"]},"chapters":chapters,
            "local":ld.get("local") or {"voices":[],"has_data":None,"bytes":None,"duration_ms":None},"voices":rd.get("voices") or [],"available_voices":list(groups.values()),
            "remote":rd.get("remote") or {"available":False,"pending":rs in ("queued","running"),"book_id":""},"registration":rd.get("registration") or {},
            "local_stats_known":bool(ld.get("local_stats_known")),"remote_stats_known":rs=="ready","geometry_token":token,"detail_state":state,"local_state":ls,"remote_state":rs,
            "retry_after_ms":2500,"error":"" if state=="ready" else local.get("error") or remote.get("error") or "语料矩阵正在后台核验"}

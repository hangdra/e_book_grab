"""Explicitly selected direct SQLite shard download, no legacy silent downgrade.

Uses the same Reader chapter identity/local geometry and final compact index
projection as v2. The mounted catalogue owns actual bytes and timeline; no
per-chunk JSON manifests or central per-sentence writes are generated here.
"""
from __future__ import annotations
import time
from pathlib import Path
from urllib.parse import quote
from . import pool_download_v2 as v2
from .pool_shard_transport import ShardClient,FORMAT,ShardTransportError,Deferred
from .server import ApiError,SyncCancelled,as_int,audio_ext_for_format
from synthesis.src.novel_tts.services.corpus_shard_proof import trusted_key


def _bulk(client,source,voice,group):
    chosen=[dict(chapter=ri,md5=md5) for _,_,ri,md5 in group]
    payload=dict(book_md5=source["book_md5"],revision=source["revision"],voice=voice,chapters=chosen)
    d=client._json("/api/v1/reader/books/"+quote(source["book_id"],safe="")+"/pool-shard-v1/chapters",payload,method="POST")
    if (d.get("protocol"),d.get("book_id"),d.get("book_md5"),d.get("revision"),d.get("variant"))!=(FORMAT,source["book_id"],source["book_md5"],source["revision"],voice):
        raise v2._fail("远端分片章节合同已变化")
    rows=d.get("details")
    if not isinstance(rows,list) or len(rows)!=len(group):raise v2._fail("远端分片章节目录缺失")
    for row,want in zip(rows,chosen):
        if (not isinstance(row,dict) or (row.get("book_id"),row.get("chapter"),row.get("md5"),row.get("variant_id"))!=
                (source["book_id"],want["chapter"],want["md5"],voice)):
            raise v2._fail("远端分片章节身份不符")
    return rows


def _projection(manifest,p,i,audio):
    stem=f"c{p.local:04d}-{i:03d}"
    fmt=str(manifest.get("format") or "opus")
    return dict(index=i,first=manifest["first"],count=manifest["count"],duration_ms=manifest["duration_ms"],
                bytes=manifest.get("bytes",0),file=stem+audio_ext_for_format(fmt),manifest=stem+".json",
                storage_kind="pool_shard_mount_v1",
                sample=str((manifest.get("segments") or [{}])[0].get("text",""))[:200])


def execute(lib,job_id,job,book,base,identity,audio,index,chapter_map,tasks,voice,resolve_id,
            *,voice_id="",voice_name="",voice_key="",mode="missing",on_result,on_error):
    from . import mounted_corpus
    if not mounted_corpus.enabled():
        raise v2._fail("SQLite 直接挂载尚未通过本机生产启用门槛")
    key=trusted_key(base)
    client=ShardClient(base,trusted_proof_key=key,require_proof=key is not None)
    cap=client.capabilities()
    legacy=cap is None
    if legacy and key is not None:raise v2._fail("已配置受信源未提供分片认证能力，拒绝旧协议降级")
    if not legacy and cap.get("catalog_preflight") is not True:
        raise v2._fail("远端分片不支持精确预核验目录，请升级源服务")
    lib._job_update(job_id,pool_transfer_protocol="v1" if legacy else "shard",
                    pool_transfer_selection="source_404_405_local_mount" if legacy else "explicit_opt_in")
    if not tasks:return True
    selection_contract=mounted_corpus.s.selection_contract
    ReservationBusy=mounted_corpus.s.ReservationBusy
    ShardDeferred=mounted_corpus.s.ShardDeferred
    store=mounted_corpus.open_catalog(create=True)
    if store is None:raise v2._fail("本机分片目录未就绪")
    client=ShardClient(base,trusted_proof_key=key,owned_spool=store.spool_dir,require_proof=key is not None)
    client.cap=cap
    if legacy:cap=dict(max_chapters=1,max_chunks=16)
    scope=str(Path(audio).resolve())
    pinned=v2._pinned(lib,book)
    local_md5=str(identity.get("book_md5") or "")
    local_id=str(identity.get("book_id_candidate") or job.get("pinned_book_id") or "")
    local_revision=str(pinned[1] if pinned else identity.get("revision") or "")
    if not v2._MD5.fullmatch(local_md5) or not local_id:
        raise v2._fail("本机分片需准确正文和分句身份")
    store.register_scope(scope,local_id,local_revision,local_md5,work_id=str(book.get("canonical_ref") or ""))
    def allowed():return v2._admission(lib,job_id,book,pinned)
    def transport_allowed():return lib._pool_prefetch_allowed(job_id)
    def save(rid):
        lib._assert_pool_sync_revision(job_id,book)
        if pinned and not v2._admission_identity(lib,book,pinned):raise v2._fail("语料已保存，但本机正文已改变")
        t=time.perf_counter()
        lib._save_sync_index(audio,index,chapter_map,book,rid,voice_id=voice_id,
            voice_name=voice_name,voice_key=voice_key,variant_id=voice,book_md5=str(identity.get("book_md5") or ""))
        lib._record_pool_transfer(job_id,index_wall_ms=(time.perf_counter()-t)*1000)
    def report(plans):
        for p in plans:
            if not p.candidates and not p.reported:
                p.reported=True
                if p.rows:on_result(p.task,dict(downloaded_chunks=p.downloaded,skipped=not p.downloaded and not p.recovered))
                else:on_error(p.task,ApiError(422,"没有可用的分段"))
    remaining=list(tasks);sources={}
    while remaining:
        v2._wait(lib,job_id);lib._assert_pool_sync_revision(job_id,book)
        rid=resolve_id(remaining[0])
        if not rid:on_error(remaining.pop(0),ApiError(409,"没有对应的服务端书籍"));continue
        source=sources.get(rid)
        if source is None:source=sources[rid]=v2._source(lib,base,rid)
        if source["book_md5"]!=local_md5:
            raise v2._fail("分片必须与本机整书分句合同完全一致；请先同步正确正文版本")
        group=[];seen=set()
        while remaining and len(group)<cap["max_chapters"]:
            task=remaining[0]
            if resolve_id(task)!=rid:break
            ci=as_int(task.get("index"),-1);ri=as_int(task.get("remote_index"),ci);md5=str(task.get("md5") or "")
            if ci<0 or ri<0 or not v2._MD5.fullmatch(md5):
                if group:break
                on_error(remaining.pop(0),ApiError(409,"章节身份无效"));continue
            if ri in seen:break
            if (source["chapters"].get(ri) or {}).get("md5")!=md5:
                raise v2._fail("远端源章节与已选分句合同不一致")
            seen.add(ri);group.append((task,ci,ri,md5));remaining.pop(0)
        if not group:continue
        if not voice:
            detail=lib._tts_get_json(base,f"/api/v1/reader/books/{quote(rid,safe='')}/chapters/{group[0][2]}",strict=True)
            voice=str(detail.get("variant_id") or "")
            if not voice:raise v2._fail("远端未提供准确音色版本")
        plans=[];recovered=False
        if legacy:
            details=[lib._tts_get_json(base,f"/api/v1/reader/books/{quote(rid,safe='')}/chapters/{ri}?voice={quote(voice,safe='')}",strict=True) for _,_,ri,_ in group]
        else:details=_bulk(client,source,voice,group)
        for (task,ci,ri,md5),detail in zip(group,details):
            try:
                p=v2.plan_local_chapter(lib,audio,index,chapter_map,task,ci,ri,md5,voice,mode,detail,
                    mounted_manifest=lambda ch,ix:store.manifest_at(scope,ch,ix))
            except ApiError as exc:
                if exc.extra.get("fatal_pool_transfer"):raise
                on_error(task,exc);continue
            plans.append(p)
            if p.recovered:chapter_map[p.local]=p.row();recovered=True
        if recovered:save(rid)
        report(plans)
        while any(p.candidates for p in plans):
            v2._wait(lib,job_id);lib._assert_pool_sync_revision(job_id,book)
            requested=v2._selection(plans,cap["max_chunks"])
            base_payload=dict(book_md5=source["book_md5"],revision=source["revision"],voice=voice,chapters=requested)
            lib._job_update(job_id,current=dict(phase="download",index=next(p.local for p in plans if p.candidates),
                title=next(p.title for p in plans if p.candidates)),message=f"SQLite 分片 · {len(requested)} 章")
            # Resolve known exact pack IDs BEFORE the source constructs BLOBs.
            t=time.perf_counter();legacy_doc=legacy_blobs=None;wire_bytes=0
            if legacy:
                from .pool_shard_legacy import receive_v1,adopt_local
                p=next(p for p in plans if p.candidates)
                ids=list(p.candidates)[:cap["max_chunks"]]
                if not allowed():continue
                legacy_doc,legacy_blobs,wire_bytes=receive_v1(lib,base,source,voice,p,ids)
                latest=v2._source(lib,base,rid)
                if (latest["book_md5"],latest["revision"])!=(source["book_md5"],source["revision"]):
                    raise v2._fail("旧源正文或修订在传输期间变化")
                preflight=dict(selected=requested,pack_ids=sorted(legacy_doc["packs"]))
            else:preflight=client.catalog(rid,base_payload)
            selection=preflight["selected"];by_remote={p.remote:p for p in plans}
            chosen={c["chapter"]:dict(md5=c["md5"],local_chapter=by_remote[c["chapter"]].local,
                expected={i:by_remote[c["chapter"]].candidates[i] for i in c["chunks"]}) for c in selection}
            contract=selection_contract(scope,rid,source["book_md5"],source["revision"],voice,chosen)
            lib._record_pool_transfer(job_id,shard_catalog_wall_ms=(time.perf_counter()-t)*1000)
            reservation=None;staged=None;prepared=None;committed=False;attempted_download=False
            try:
                # Concurrent downloads can reserve the same missing SHA. Wait
                # only with cancellation/revision checks, do not duplicate bytes.
                deadline=time.monotonic()+90
                while allowed():
                    try:reservation=store.reserve(contract,preflight["pack_ids"],allowed=allowed);break
                    except ReservationBusy:
                        if time.monotonic()>=deadline:raise v2._fail("共享分片预约长时间被占用，请稍后同步")
                        time.sleep(.15)
                if reservation is None:raise Deferred()
                if legacy:
                    t=time.perf_counter();staged=adopt_local(store,reservation,legacy_doc,legacy_blobs,allowed)
                    if staged is None:raise Deferred()
                    result=store.ingest(staged,allowed=allowed);committed=True
                    lib._record_pool_transfer(job_id,persist_wall_ms=(time.perf_counter()-t)*1000,
                                              requests=1,wire_bytes=wire_bytes,http_body_bytes=wire_bytes)
                else:
                    payload=dict(base_payload,chapters=selection,known_packs=list(reservation.known),
                                 catalog_sha256=preflight["catalog_sha256"])
                    t=time.perf_counter();prepared=client.prepare(rid,payload)
                    if (prepared["selected"]!=selection or set(prepared["pack_ids"])!=set(preflight["pack_ids"])
                            or set(prepared["missing"])!=set(reservation.missing)):
                        raise v2._fail("远端分片和本机预约不一致")
                    lib._record_pool_transfer(job_id,shard_prepare_wall_ms=(time.perf_counter()-t)*1000)
                    t=time.perf_counter()
                    attempted_download=True
                    with client.download(rid,payload,prepared,store.spool_dir,allowed=transport_allowed) as d:
                        lib._record_pool_transfer(job_id,requests=1,wire_bytes=d.bytes,http_wall_ms=(time.perf_counter()-t)*1000,
                            http_timed_requests=1,http_body_bytes=d.bytes,shard_resume_requests=d.resume_requests)
                        if not allowed():raise Deferred()
                        t=time.perf_counter();staged=store.adopt_download(reservation,d,trusted_proof_key=key)
                        result=store.ingest(staged,allowed=allowed);committed=True
                        lib._record_pool_transfer(job_id,persist_wall_ms=(time.perf_counter()-t)*1000)
                got={(ch,ix) for _,ch,ix in result["owners"]}
                expected={(by_remote[c["chapter"]].local,i) for c in selection for i in c["chunks"]}
                if got!=expected:raise v2._fail("本机分片接入回执位置不符")
                for c in selection:
                    p=by_remote[c["chapter"]]
                    for i in c["chunks"]:
                        manifest=store.manifest_at(scope,p.local,i)
                        if not manifest:raise v2._fail("已接入分片缺少时间轴")
                        p.rows[i]=_projection(manifest,p,i,audio);p.candidates.pop(i);p.downloaded+=1
                    chapter_map[p.local]=p.row()
                save(rid)
                lib._record_pool_transfer(job_id,committed_bundles=1,committed_chunks=len(got),committed_wire_bytes=wire_bytes if legacy else prepared["bytes"])
                if hasattr(lib,"clips"):lib.clips.next_scan=0
                report(plans)
            except (Deferred,ShardDeferred):
                continue
            except (ValueError,OSError) as exc:
                raise v2._fail("SQLite 分片接入失败："+str(exc)) from exc
            finally:
                if prepared is not None and not attempted_download:client.release(rid,prepared)
                if reservation is not None and not committed:
                    # Provider only releases this exact reservation, never
                    # deletes a published mount. Its durable journal recovers
                    # interrupted adoption or a committed-but-unprojected mount.
                    store.cancel(reservation)
    return True

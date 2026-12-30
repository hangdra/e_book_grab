"""Durable manual acceptance history and explicitly queued quality replacement."""
from __future__ import annotations
import hashlib,json,re,sqlite3,threading,uuid,logging
from contextlib import ExitStack,closing
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import datetime,timezone
import numpy as np
from . import quality_review as review,quality_issues as qi,pool_corpus,review_coord,quality,synth,identity
from ..assets import store

logger=logging.getLogger(__name__)
_ID=re.compile(r"approved-([0-9a-f]{64})\Z")
_MAX=200

def _now():return datetime.now(timezone.utc).isoformat(timespec="microseconds")
def _token(row,regen):return review._digest([row["token"],row["asset"],regen["nonce"] if regen else None,regen["state"] if regen else None])
def _table(db,name):return db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",(name,)).fetchone() is not None

def _approval(db,id,*,include_sense=False):
    m=_ID.fullmatch(id)
    if not m:raise ValueError("无效人工认可记录")
    row=db.execute("SELECT * FROM quality_approvals WHERE token=?",(m[1],)).fetchone()
    if row is None and include_sense and _table(db,"sense_checks"):
        row=db.execute("SELECT *,1 AS sense FROM sense_checks WHERE token=? AND status='suspect'",(m[1],)).fetchone()
    if row is None:raise FileNotFoundError("复核记录不存在")
    return dict(row)

def _regen(db,token):
    if not _table(db,"quality_regenerations"):return None
    r=db.execute("SELECT * FROM quality_regenerations WHERE token=?",(token,)).fetchone()
    return dict(r) if r else None

def page(lib,rules,offset,limit):
    """Read only bounded metadata; no PCM/BLOB on history polling."""
    with ExitStack() as stack:
        db=qi._db(stack,pool_corpus.root()/"pool.sqlite3","quality_approvals")
        if db is None:return 0,[]
        clause,args=qi._where(rules,"json_extract(q.detail,'$.checkpoint.scope')","json_extract(q.detail,'$.chapter')")
        # Older manual records did not store the checkpoint descriptor. Their
        # history is still visible in all-history; task-specific only when known.
        total=db.execute("SELECT count(*) FROM quality_approvals q WHERE "+clause,args).fetchone()[0]
        if limit<=0:return int(total),[]
        sql="""SELECT q.*,a.count AS samples,k.rate AS rate,
                  CASE WHEN a.count>0 AND a.start>=0 AND a.start+a.count<=k.count AND k.rate>0
                  AND k.bytes BETWEEN 1 AND ? AND k.count<=k.rate*600 AND k.format IN ('opus','wav','flac')
                  THEN 1 ELSE 0 END AS audio_present
                  FROM quality_approvals q LEFT JOIN assets a ON a.id=q.asset LEFT JOIN packs k ON a.pack=k.id
                  WHERE """+clause+" ORDER BY q.approved_at DESC,q.token DESC LIMIT ? OFFSET ?"
        result=[];books={};entries={};busy=lib.generation_busy()
        for raw in db.execute(sql,[qi._MAX_PREVIEW_BYTES,*args,limit,offset]):
            r=dict(raw);d=json.loads(r["detail"]);reg=_regen(db,r["token"])
            status=reg["state"] if reg else "idle"
            recover=status in {"prepared","queued","running"} and not busy
            exposed="failed" if recover else "running" if status=="prepared" else status
            available=bool(r["audio_present"]);id="approved-"+r["token"]
            book=d.get("book_id")
            if book not in books:
                try:books[book]=lib._read_book(book) if book else None
                except (OSError,ValueError):books[book]=None
            meta=books[book]
            current=bool(meta and (not meta.get("md5") or meta["md5"]==d.get("book_revision")))
            can=available and (status not in {"queued","running","prepared"} or recover) and current and bool(d.get("book_revision"))
            why=("独立任务已中断，可选择继续" if recover else
                 "已预约独立重生成" if status=="queued" else "正在重新生成/发布，原引用受保护" if status in {"running","prepared"}
                 else reg.get("error") if reg and status=="failed" else "可勾选在任务末尾重新生成；新音通过质检后才替换" if can
                 else "无可用音频或当前书籍版本/身份不足")
            current_rate=(r["samples"]/r["rate"]/max(1,quality.spoken_units(d.get("text") or "")) if available else None)
            item=dict(id=id,kind="manual_approved",status="manual_approved",label="已标记合格",resolution="manual_approved",
                book_id=d.get("book_id"),book_name=d.get("book_name") or d.get("book_id"),variant_id=d.get("variant_id"),
                chapter=d.get("chapter"),chunk=(d.get("checkpoint") or {}).get("chunk"),sentence_index=d.get("sentence_index"),
                part_index=d.get("part"),raw_text=d.get("raw_text") or d.get("text"),text=d.get("text"),
                reason=d.get("reason"),message="人工确认保留本句；已取消自动重试",attempts=d.get("attempts"),
                detail={"best_rate":current_rate,"original_assessment":d.get("assessment")},
                last_seen=r["approved_at"],resolved_at=r["approved_at"],actionable=False,approve_available=False,approve_reason="已人工确认",
                regenerate_available=can,regenerate_status=exposed,regenerate_reason=why,
                regenerate_token=_token(r,reg) if can else None,audio_available=available,
                audio_note="当前认可语料（重新生成成功才更换）" if available else "历史记录仍保留，音频已不存在",
                audio_url="/api/v1/reader/batch/quality-issues/"+id+"/audio" if available else None)
            if reg and status=="succeeded":item["message"]="已手工认可；定向重新生成已通过并替换"
            qi.display_approved_part(lib,item,d,meta,entries)
            result.append(item)
        return int(total),result

def preview(lib,id):
    with ExitStack() as stack:
        db=qi._db(stack,pool_corpus.root()/"pool.sqlite3","quality_approvals")
        if db is None:raise FileNotFoundError("人工认可语料不存在")
        row=_approval(db,id)
        snap=db.execute("""SELECT a.start,a.count,a.decoded_hash,k.count AS pack_count,k.rate,k.format,k.bytes,k.id,k.blob
                  FROM assets a JOIN packs k ON a.pack=k.id WHERE a.id=? AND a.count>0 AND a.start>=0
                  AND a.start+a.count<=k.count AND k.bytes BETWEEN 1 AND ? AND k.rate>0 AND k.count<=k.rate*600""",
                  (row["asset"],qi._MAX_PREVIEW_BYTES)).fetchone()
    if snap is None:raise FileNotFoundError("历史认可语料已不存在")
    return qi._existing_asset_audio(snap)

def target(lib,row,db):
    """Resolve an exact live occurrence from the approval's pinned revision;
    published and pending paths are mutually exclusive. No global key lookup."""
    d=json.loads(row["detail"]);book=lib.validate_id(d["book_id"]);variant=lib.validate_variant(d["variant_id"])
    meta=lib._read_book(book);entry=lib.variant_entry(book,variant)
    if not meta:raise ValueError("电子书版本已变化")
    ch=d["chapter"];absolute=d["sentence_index"];part=row["part"];size=lib._entry_chunk_sentences(entry,meta)
    chunk,local=divmod(absolute,size);lines=meta["chapters"][str(ch)]["sentences"]
    if local!=row["sentence"] or identity.chapter_md5(lines)!=d["chapter_revision"]:raise ValueError("章节身份已变化")
    group=lines[chunk*size:(chunk+1)*size];gh=lib._hash_sentences(group)
    scope=qi._canonical_path(lib._variant_dir(book,variant)/"partial")
    pos,_,_=review._position(lib,scope,ch,chunk,local,part,gh,book)
    if pos["book_revision"]!=d["book_revision"]:raise ValueError("电子书版本已变化")
    path=lib.chunk_manifest_path(book,variant,ch,chunk)
    m=pool_corpus.read_manifest(path)
    if m and m.get("hash")==gh:
        recipe=m.get("pool") or {};parts=recipe.get("parts") or [];segments=m.get("segments") or []
        cpref=m.get("pending_checkpoint") or {}
        if (not pool_corpus.is_virtual(m) or len(parts)!=len(segments) or
            (cpref.get("owner"),cpref.get("generation"))!=(row["owner"],row["generation"])):
            raise ValueError("已发布块没有对应的精确句级配方")
        matches=[i for i,s in enumerate(segments) if s.get("index")==absolute and s.get("part_index")==part]
        if len(matches)!=1:raise ValueError("已发布句片位置不唯一")
        i=matches[0];p=parts[i]
        if p.get("asset_id")!=row["asset"] or (not row.get("sense") and p.get("reuse_excluded")!="manual_qc"):
            raise ValueError("原音频已变化")
        if row.get("sense"):
            # Use the published input, including pre-batch pronunciation edits.
            # The source sentence is only for alignment and key validation.
            spoken=segments[i].get("n_text") or segments[i].get("text")
            if spoken and spoken!=d["text"]:
                raise ValueError("已发布的朗读文本与自检记录不一致，请重新检测")
        key=p.get("legacy_key") or p.get("key")
        reuse=p.get("legacy_reuse_key") or p.get("reuse_key")
        slot=p.get("variant_slot")
        if row.get("sense") and not d.get("config_key"):
            # Older manifests retain only the checkpoint digest. Recover the
            # candidate signature, then verify the digest and part hashes below.
            d["config_key"]=_model_config(lib,pos,recipe["sample_rate"])[-1]
        cp=dict(owner=row["owner"],generation=row["generation"],scope=scope,chapter=ch,chunk=chunk,
                group_hash=gh,config_key=d["config_key"],rate=recipe["sample_rate"],format=recipe["format"],bitrate=recipe["bitrate"])
        refs=db.execute("SELECT position,asset FROM refs WHERE owner=? AND generation=? ORDER BY position",
                         (m["pool_owner"],m["pool_generation"])).fetchall()
        if [tuple(x) for x in refs]!=[(n,p["asset_id"]) for n,p in enumerate(parts)]:raise ValueError("已发布音频引用不完整")
        pending=None;published=dict(manifest=m,path=path,index=i)
    else:
        if row.get("sense"):raise ValueError("原发布块已变化")
        cp_row=db.execute("SELECT * FROM pending_chunks WHERE owner=? AND generation=?",(row["owner"],row["generation"])).fetchone()
        p=db.execute("SELECT * FROM pending_parts WHERE owner=? AND generation=? AND sentence=? AND part=?",
                     (row["owner"],row["generation"],local,part)).fetchone()
        if cp_row is None or p is None or p["asset"]!=row["asset"]:raise ValueError("认可断点已不存在")
        cp=dict(cp_row);key=p["key"];reuse=p["reuse_key"];slot=p["slot"]
        pending=dict(p);published=None
    if (cp["scope"],cp["chapter"],cp["chunk"],cp["group_hash"],cp["config_key"])!=(scope,ch,chunk,gh,d["config_key"]):
        raise ValueError("原配置或句片身份已变化")
    if pool_corpus.checkpoint_ids(scope,ch,chunk,gh,cp["config_key"],cp["rate"],cp["format"],cp["bitrate"])!=(row["owner"],row["generation"]):
        raise ValueError("原句片版本不匹配")
    plan=review._part_plan(lib,pos,meta,entry,cp["config_key"],key,part,slot,reuse,spoken_text=d["text"])
    if plan["text"]!=d["text"]:raise ValueError("原朗读文本已变化")
    return dict(row=row,detail=d,cp=cp,ident=(local,part),key=key,plan=plan,pos=pos,meta=meta,
                entry=entry,pending=pending,published=published)

def target_for_reference(lib,id):
    with ExitStack() as stack:
        db=qi._db(stack,pool_corpus.root()/"pool.sqlite3","quality_approvals")
        if db is None:raise FileNotFoundError("认可记录不存在")
        t=target(lib,_approval(db,id),db)
        return t["pos"],t["meta"],t["entry"],t["cp"]["config_key"]

def queue(lib,items):
    if not 1<=len(items)<=_MAX:raise ValueError("请选择1至200条人工认可记录")
    pool=pool_corpus.get_pool()
    if pool is None:raise FileNotFoundError("人工认可语料不存在")
    allowed=lib.try_acquire_generation_slot()
    if not allowed and not review_coord.active():raise RuntimeError("非批量合成或维护中，请稍后")
    try:
        unique={x["id"]:x["token"] for x in items}
        with lib._BOOK_REGISTRATION_LOCK,review_coord.gate,closing(pool._checkpoint_connection()) as db:
            waiting=None if allowed else review_coord.reserve_request()
            nonces=[]
            checked=[]
            for id,token in unique.items():
                row=_approval(db,id);reg=_regen(db,row["token"])
                if reg and reg["state"] in {"queued","running","prepared"}:
                    if allowed:
                        if token!=_token(row,reg):raise ValueError("记录已变化，请刷新")
                        nonces.append(reg["nonce"])
                    continue
                if token!=_token(row,reg):raise ValueError("认可音频已变化，请刷新")
                target(lib,row,db)
                checked.append(row)
            with pool._tx() as writer:
                for row in checked:
                    stamp=_now()
                    nonces.append(uuid.uuid4().hex)
                    writer.execute("""INSERT INTO quality_regenerations VALUES(?,?,?,?,?,?,NULL,NULL,NULL,NULL)
                        ON CONFLICT(token) DO UPDATE SET nonce=excluded.nonce,state='queued',
                          expected_asset=excluded.expected_asset,requested_at=excluded.requested_at,updated_at=excluded.updated_at,
                          error=NULL,result_asset=NULL,plan=NULL""",
                        (row["token"],nonces[-1],"queued",row["asset"],stamp,stamp))
            if waiting is not None and nonces:
                waiting.append(("质检",tuple(nonces)))
        if allowed:
            # Transfer ownership to one background worker; no GPU on HTTP thread.
            start_requests(lib,[("质检",tuple(nonces))]);allowed=False
        return dict(queued_count=len(nonces),message="已预约定向重新生成；正在运行的批任务全部正常处理后再执行，合格后才替换原音。")
    finally:
        if allowed:lib.release_generation_slot()


def _model_config(lib,pos,rate):
    voice=store.load(pos["voice_id"])
    job=lib._load_job_file(pos["book_id"],pos["variant_id"]) or {}
    if job and str(job.get("voice_id") or voice.voice_id)!=voice.voice_id:raise ValueError("原音色设置已变化")
    params=synth.SamplingParams.coerce(job.get("sampling"),base=synth.SamplingParams.defaults())
    engine=synth._engine_for(voice,pos["engine"] or job.get("engine"))
    speed=float(pos["speed"])
    inline=synth._uses_inline_markup(engine);quote=synth._uses_quote_dialogue(engine)
    auto=bool(job.get("auto_markup",True) and inline)
    signature=synth.streaming_config_signature(voice,engine,speed,rate,params,auto,inline,quote)
    config=hashlib.sha256(json.dumps(signature,ensure_ascii=False,sort_keys=True,default=str).encode()).hexdigest()[:16]
    return engine,voice,speed,rate,params,config

def _load_model(lib,t):
    engine,voice,speed,rate,params,config=_model_config(lib,t["pos"],t["cp"]["rate"])
    if config!=t["cp"]["config_key"]:
        # Do not regenerate under today's silently different model/sampling.
        raise ValueError("原合成模型/采样配置已变化或没有记录，不能安全重新生成")
    styled=synth._voice_with_emotion(voice,t["plan"]["emotion"])
    return engine,styled,speed,rate,params

def _set_state(pool,token,nonce,state,error=None,*,seed=None):
    with pool._tx() as db:
        db.execute("UPDATE quality_regenerations SET state=?,updated_at=?,error=?,seed=coalesce(?,seed) WHERE token=? AND nonce=?",
                   (state,_now(),error,seed,token,nonce))

def _window_size():
    size=max(1,synth.settings.batch_size)
    if size>1 and synth.performance.enabled("continuous") and synth.performance.enabled("incremental_penalty"):
        return size*synth.refill_windows.configured_packs()
    return size


def _windows(group,engine,inputs):
    """Same padded-character limit and bounded Qwen refill as streaming synthesis."""
    size=max(1,synth.settings.batch_size)
    width=_window_size() if engine.name=="qwen3tts" else size
    order=range(len(group))
    texts=[text for text,_ in inputs]
    budget=synth._padded_budget(engine.name)
    start=0
    while start<len(group):
        count=len(synth._safe_slot(order,start,texts,size,engine.name))
        if count==size and width>size:
            for packs in range(width//size,1,-1):
                end=min(len(group),start+size*packs)
                if end-start<=size:break
                if budget is not None and max(map(len,texts[start:end]))*size>budget:continue
                if synth.refill_windows.compatible_voices(v for _,v in inputs[start:end]):
                    count=end-start
                    break
        yield group[start:start+count],inputs[start:start+count]
        start+=count


def _generate_window(engine,inputs,*,speed,sample_rate,sampling,batch_size,should_stop=None):
    """Use the batch engine's rolling CustomVoice path when it accepts the window."""
    stream=getattr(engine,"synthesize_batch_stream",None)
    options=dict(speed=speed,sample_rate=sample_rate,sampling=sampling,batch_size=batch_size)
    if not synth._wait_for_interactive(should_stop):return [],True
    if (engine.name=="qwen3tts" and stream and len(inputs)>batch_size and sampling.seed is not None
            and synth.refill_windows.cross_window_enabled()):
        # Reserve for the full bounded result window before any decoder allocation.
        budget=synth.quality_pipeline.raw_window_reservation(inputs,sample_rate,speed,engine.name)
        if synth.quality_pipeline.adaptive_tail_ram_ok(budget):
            outputs={}
            reserved=set()
            started=False
            def before_decode(indices):
                nonlocal started
                started=True
                if (reserved or not indices or len(indices)>batch_size or len(set(indices))!=len(indices)
                        or any(i in outputs or not 0<=i<len(inputs) for i in indices)):
                    raise RuntimeError("重合成解码位置异常")
                reserved.update(indices)
                return reserved.clear
            def receive(rows,elapsed_ms):
                if len(rows)>batch_size:raise RuntimeError("重合成返回超过物理批大小")
                for i,pcm,error in rows:
                    if (not 0<=i<len(inputs) or i in outputs or (pcm is None)==(error is None)
                            or (pcm is not None)!=(i in reserved)):
                        raise RuntimeError("重合成返回与录音位置不一致")
                    outputs[i]=(i,None if pcm is None else np.array(pcm,copy=True),error)
                    reserved.discard(i)
                if reserved:raise RuntimeError("重合成返回缺少解码结果")
            try:
                result=stream(inputs,**options,should_stop_admission=should_stop,
                              before_decode=before_decode,on_results=receive)
            except synth.refill_windows.StreamUnavailable:
                if started or outputs:raise RuntimeError("已开始的重合成窗口不能重复生成")
            else:
                if (result.admitted!=result.emitted or not 0<=result.admitted<=len(inputs)
                        or set(outputs)!=set(range(result.admitted)) or reserved
                        or (not result.interrupted and result.admitted!=len(inputs))):
                    raise RuntimeError("重合成窗口未返回完整结果")
                return [outputs[i] for i in range(result.admitted)],result.interrupted
    return synth._generate_isolated(engine,inputs,**options,should_stop=should_stop)


_QC_LABELS = {
    "empty_audio":"空音频", "duration_too_short":"时长过短", "duration_too_long":"时长过长",
    "duration_runaway":"时长异常", "repetition_loop":"重复循环",
    "edge_silence_too_long":"首尾静音过长", "broadband_noise":"噪声过大",
}


def audio_check(pcm, rate, text):
    report=quality.check_audio(pcm,rate,text)
    if not report.ok:
        return report,"、".join(_QC_LABELS.get(k,k) for k in report.issues) or "未通过"
    if synth._slow_rate(pcm,text,rate) is not None:
        return report,"语速过慢"
    return report,""


def _check_window(clips,*,recognizer=None):
    """Keep both verdicts so a reviewer can distinguish speech and audio failures."""
    from . import sense_check
    clips=list(clips)
    decode=recognizer or sense_check.recognize_many
    heard=decode([(i,pcm,rate) for i,pcm,rate,_,speech in clips if speech])
    reports={};issues={}
    for i,pcm,rate,text,check_speech in clips:
        try:
            report,issue=audio_check(pcm,rate,text)
            if issue:issues[i]=issue
            else:reports[i]=report
        except Exception as exc:
            reports[i]=exc
    return reports,heard,issues


def _pipeline(windows,generate,postprocess,*,check=None,reservation=None,stop=lambda:False,next_round=None,disk_room=None):
    """One GPU caller, independent prefetch/check lanes and an ordered writer."""
    from collections import deque
    pending=deque()
    retries=[]
    windows=iter(windows)
    # Disk-backed windows may queue far ahead, but only two can be
    # materialized between recognition and the ordered publisher.
    slots=threading.Semaphore(2)
    def review_packet(packet):
        if disk_room:slots.acquire()
        return check(*packet)
    def publish(future):
        try:return postprocess(*future.result())
        finally:
            if disk_room:slots.release()
    # The writer drains first on exit, while the check lane is still alive.
    with (ThreadPoolExecutor(1,thread_name_prefix="regen-plan") as planner,
          ThreadPoolExecutor(1,thread_name_prefix="regen-check") as reviewer,
          ThreadPoolExecutor(1,thread_name_prefix="regen-write") as writer):
        window=next(windows,None)
        while window is not None and not stop():
            ahead=planner.submit(next,windows,None)
            size=reservation(window) if reservation else 0
            def full():
                if disk_room:return len(pending)>=128 or not disk_room(size)
                return len(pending)>=(4 if reservation else 2) or (
                    reservation and not synth.quality_pipeline.adaptive_tail_ram_ok(
                        size+sum(n for _,n in pending)))
            while pending and (pending[0][0].done() or full()):
                retries.extend(pending.popleft()[0].result())
            if stop():break
            packet=generate(window)
            if check:
                task=writer.submit(publish,reviewer.submit(review_packet,packet))
            else:
                task=writer.submit(postprocess,*packet)
            pending.append((task,size))
            del packet
            window=ahead.result()
            if window is None and next_round and not stop():
                # All first-pass decisions must be known. Successful rows
                # may still be publishing while independent failures retry.
                windows=iter(reviewer.submit(next_round).result())
                window=next(windows,None)
        while pending:
            retries.extend(pending.popleft()[0].result())
    return retries


def _scope(nonces):
    return " AND nonce IN (SELECT value FROM json_each(?))",(json.dumps(nonces),)

def _claim(pool,nonces):
    clause,args=_scope(nonces)
    with pool._tx() as db:
        rows=[dict(r) for r in db.execute("SELECT * FROM quality_regenerations WHERE state='queued'"+clause+" ORDER BY requested_at LIMIT ?",
                                         (*args,max(32,2*_window_size())))]
        if _table(db,"sense_runs"):
            for r in rows:
                limits=db.execute("SELECT attempts,max_attempts,run_id FROM sense_runs WHERE nonce=?",(r["nonce"],)).fetchone()
                if limits:r.update(attempts=limits[0],max_attempts=limits[1],run_id=limits[2])
        for r in rows:db.execute("UPDATE quality_regenerations SET state='running',updated_at=? WHERE token=? AND nonce=? AND state='queued'",
                                 (_now(),r["token"],r["nonce"]))
        return rows

def _manifest_replacement(lib,t,asset,count,prepared,seed,request):
    pub=t["published"];old=pub["manifest"];m=json.loads(json.dumps(old))
    from .part_timing import replace_part
    replace_part(m,pub["index"],asset,count)
    r=m["pool"];parts=r["parts"]
    parts[pub["index"]]["seed"]=seed
    if request.get("correction"):
        i=pub["index"]
        m["sense_config"]=t["cp"]["config_key"]
        m["segments"][i].update(text=t["plan"]["text"],n_text=t["plan"]["text"],corrected=True)
        m["segments"][i]["pronunciation_review"]=request.get("pronunciation_review","")
        for field,value in (("key",t["key"]),("reuse_key",t["plan"]["reuse_key"])):
            parts[i]["legacy_"+field if parts[i].get("legacy_"+field) else field]=value
    m["bytes"]=m["logical_bytes"];m["created_at"]=lib.now_iso();m["reusable_parts"]=[dict(p) for p in parts]
    m["pool_generation"]=review._digest([old["pool_generation"],request["nonce"],r])
    return m

def replacement_spec(t):
    plan=t["plan"]
    return dict(checkpoint=t["cp"],ident=t["ident"],key=t["key"],
                reuse_key=plan["reuse_key"],slot=plan["slot"],replace_existing=True)


def replacement_pcm(pcm,gain):
    peak=float(np.max(np.abs(pcm)))
    return pcm*(.70795/(peak*gain)) if peak*gain>.70795 else pcm


def _replace(lib,pool,req,pcm,seed,report):
    # Revalidate after GPU return. Publication/approval moves are possible
    # since the requested position may have gone from pending to published.
    with lib._BOOK_REGISTRATION_LOCK:
        with closing(pool._checkpoint_connection()) as db:
            row=req.get("correction") or _approval(db,"approved-"+req["token"],include_sense=True)
            if row["asset"]!=req["expected_asset"]:raise ValueError("排队的认可音频已被更新")
            t=target(lib,row,db)
            if req.get("correction"):
                from .pronunciation import retarget
                retarget(t,row["target"])
        cp=t["cp"]
        gain=None
        if t["published"]:
            # Keep other sentences' published gain unchanged; avoid clipping
            # a new louder raw clip under the existing block's gain.
            gain=float(t["published"]["manifest"]["pool"]["gain"])
        spec=replacement_spec(t)
        cached=req.get("encoded")
        if cached and cached[:2]==(spec,gain):
            prepared=cached[2]
        else:
            if gain is not None:pcm=replacement_pcm(pcm,gain)
            prepared=pool._prepare_checkpoint(**spec,pcm=pcm,seed=seed)
            pool._encode_checkpoint_single(prepared)
        asset=prepared["snap"]["id"];samples=len(prepared["raw"])
        with pool._tx() as db:
            if req.get("correction"):
                db.execute("INSERT INTO quality_regenerations VALUES(?,?,?,?,?,?,NULL,NULL,NULL,NULL)",
                           (req["token"],req["nonce"],"running",req["expected_asset"],_now(),_now()))
            q=(row["asset"],) if req.get("correction") else db.execute("SELECT asset FROM sense_checks WHERE token=? AND status='suspect'" if row.get("sense")
                         else "SELECT asset FROM quality_approvals WHERE token=?",(req["token"],)).fetchone()
            reg=db.execute("SELECT state,nonce FROM quality_regenerations WHERE token=?",(req["token"],)).fetchone()
            if q is None or q[0]!=req["expected_asset"] or not reg or tuple(reg)!=("running",req["nonce"]):
                raise ValueError("再生请求已变化")
            pool._insert_checkpoint_asset(db,prepared)
            if t["pending"]:
                args=(cp["owner"],cp["generation"],*t["ident"])
                changed=db.execute("""UPDATE pending_parts SET asset=?,count=?,seed=?,raw_peak=?
                           WHERE owner=? AND generation=? AND sentence=? AND part=? AND asset=?""",
                           (asset,samples,seed,prepared["peak"],*args,req["expected_asset"])).rowcount
                if changed!=1:raise ValueError("认可断点已变化")
                db.execute("UPDATE pending_slow SET state='final',reuse_excluded=1 WHERE owner=? AND generation=? AND sentence=? AND part=?",args)
                db.execute("UPDATE quality_approvals SET asset=? WHERE token=?",(asset,req["token"]))
                db.execute("""UPDATE quality_regenerations SET state='succeeded',updated_at=?,result_asset=?,seed=?,error=NULL
                              WHERE token=? AND nonce=?""",(_now(),asset,seed,req["token"],req["nonce"]))
            else:
                old=t["published"]["manifest"]
                m=_manifest_replacement(lib,t,asset,samples,prepared,seed,req)
                pool._validate(db,m["pool"])
                owner=m["pool_owner"];new=m["pool_generation"]
                for i,p in enumerate(m["pool"]["parts"]):
                    db.execute("INSERT OR IGNORE INTO refs VALUES(?,?,?,?)",(owner,new,i,p["asset_id"]))
                newrefs=db.execute("SELECT position,asset FROM refs WHERE owner=? AND generation=? ORDER BY position",(owner,new)).fetchall()
                if [tuple(x) for x in newrefs]!=[(i,p["asset_id"]) for i,p in enumerate(m["pool"]["parts"])]:
                    raise ValueError("新配方引用校验失败")
                # Pin new refs and durable prepared manifest in one commit.
                # Old published refs survive until atomic manifest/summary update.
                publish_plan=dict(old_generation=old["pool_generation"],manifest=m,book_id=t["pos"]["book_id"],
                    variant=t["pos"]["variant_id"],chapter=cp["chapter"],chunk=cp["chunk"],book_revision=t["detail"]["book_revision"])
                if req.get("correction"):
                    publish_plan["correction"]=row
                db.execute("""UPDATE quality_regenerations SET state='prepared',updated_at=?,result_asset=?,seed=?,plan=?
                              WHERE token=? AND nonce=?""",(_now(),asset,seed,json.dumps(publish_plan,ensure_ascii=False),req["token"],req["nonce"]))
        pool._coverage_changed((cp["scope"],))
        if t["published"]:return _finish_prepared(lib,pool,req["token"])

def _finish_prepared(lib,pool,token):
    """Crash-replay publication. Old generation remains until both JSON
    publications succeed. No change to arbitrary or newer book manifests."""
    with lib._BOOK_REGISTRATION_LOCK,closing(pool._checkpoint_connection()) as db:
        reg=_regen(db,token)
        if not reg or reg["state"]!="prepared":return
        p=json.loads(reg["plan"]);m=p["manifest"]
        row=p.get("correction") or _approval(db,"approved-"+token,include_sense=True)
        book=p["book_id"];variant=p["variant"];ch=p["chapter"];chunk=p["chunk"]
        meta=lib._read_book(book);path=lib.chunk_manifest_path(book,variant,ch,chunk)
        current=pool_corpus.read_manifest(path);new=m["pool_generation"];old=p["old_generation"]
        owner=m["pool_owner"]
        # Restore either original or already-swapped recipe, never a third
        # manifest. For an external edit leave newer publication untouched.
        if (not meta or review._revision(meta)!=p["book_revision"] or
            not current or current.get("pool_owner")!=owner or current.get("hash")!=m["hash"] or
            current.get("pool_generation") not in (old,new)):
            with pool._tx() as writer:
                if not current or current.get("pool_generation")!=new:
                    writer.execute("DELETE FROM refs WHERE owner=? AND generation=?",(owner,new))
                writer.execute("UPDATE quality_regenerations SET state='failed',updated_at=?,error=? WHERE token=? AND nonce=?",
                               (_now(),"书籍或发布块已外部改变，保留原有音频",token,reg["nonce"]))
            return
        if row["asset"]!=reg["expected_asset"]:raise ValueError("原认可资产已变化")
        if owner!=pool_corpus.owner(path) or not pool.validate(m["pool"]):raise ValueError("新配方已失效")
        pins=db.execute("SELECT position,asset FROM refs WHERE owner=? AND generation=? ORDER BY position",(owner,new)).fetchall()
        if [tuple(x) for x in pins]!=[(i,x["asset_id"]) for i,x in enumerate(m["pool"]["parts"])]:
            raise ValueError("待恢复的新配方引用已失效")
        if current["pool_generation"]==old:lib._atomic_write_json(path,m)
        summary=lib._read_summary(book,variant,ch) or {}
        chapter_meta=meta["chapters"][str(ch)]
        if summary.get("hash")!=chapter_meta.get("hash"):
            summary=dict(chapter=ch,title=chapter_meta.get("title",""),hash=chapter_meta.get("hash"),
                         chunk_sentences=lib._entry_chunk_sentences(lib.variant_entry(book,variant),meta),variant_id=variant,chunks={})
        shared={k:m[k] for k in ("storage_kind","pool","pool_owner","pool_generation","logical_bytes","pending_checkpoint","format")}
        summary.setdefault("chunks",{})[str(chunk)]=dict(first=m["first"],count=m["count"],hash=m["hash"],
            duration_ms=m["duration_ms"],bytes=m["bytes"],updated_at=m["created_at"],**shared)
        summary["duration_ms"]=sum(int(v.get("duration_ms",0)) for v in summary["chunks"].values())
        summary["bytes"]=sum(int(v.get("bytes",0)) for v in summary["chunks"].values());summary["updated_at"]=m["created_at"]
        lib._write_summary(book,variant,ch,summary);lib._touch_variant(book,variant)
        with pool._tx() as writer:
            if p.get("correction"):
                changed=1  # No independent SenseVoice or manual approval to move.
            elif row.get("sense"):
                from . import sense_check
                changed=sense_check.mark_replaced(writer,row,reg["result_asset"])
            else:
                changed=writer.execute("UPDATE quality_approvals SET asset=? WHERE token=? AND asset=?",
                    (reg["result_asset"],token,reg["expected_asset"])).rowcount
            if changed!=1:raise ValueError("原认可引用变更，待人工复核")
            from . import audio_changes
            position = next(i for i,s in enumerate(m["segments"])
                            if s["index"]==m["first"]+row["sentence"] and s["part_index"]==row["part"])
            audio_changes.record(writer, p["book_revision"], variant, m, [position])
            writer.execute("""UPDATE quality_regenerations SET state='succeeded',updated_at=?,error=NULL,plan=NULL
                              WHERE token=? AND nonce=? AND state='prepared'""",(_now(),token,reg["nonce"]))
            writer.execute("DELETE FROM refs WHERE owner=? AND generation=?",(owner,old))
        return reg["result_asset"]

_last_windows={}


def _queued_windows(jobs):
    groups={}
    for j in jobs:
        # SenseVoice retries can use a fresh shared seed. Preserve the seed
        # sequence of manual QC approvals and their checkpoint recovery.
        sense=bool(j["t"]["row"].get("sense"))
        key=(j["engine"].name,j["t"]["cp"]["config_key"],j["speed"],j["rate"],sense,
             None if sense else j["seed"])
        groups.setdefault(key,[]).append(j)
    for group in groups.values():
        inputs=[(j["t"]["plan"]["text"],j["voice"]) for j in group]
        for window,inputs in _windows(group,group[0]["engine"],inputs):
            if len(window)>1 and window[0]["t"]["row"].get("sense"):
                seed=uuid.uuid4().int%(2**32)
                for j in window:j["seed"]=seed
            yield window,inputs


def run_pending(lib,should_stop=lambda:False,*,nonces):
    """Recover, claim and publish only the submitted request identities."""
    if not nonces:return
    clause,args=_scope(nonces)
    pool=pool_corpus.get_pool()
    if pool is None:return
    # Reconcile prepared publication even after a crash. A running row whose
    # GPU result was never committed is resumable; no pending old audio lost.
    with pool._tx() as db:
        db.execute("UPDATE quality_regenerations SET state='queued',updated_at=? WHERE state='running'"+clause,(_now(),*args))
        prepared=[r[0] for r in db.execute("SELECT token FROM quality_regenerations WHERE state='prepared'"+clause,args)]
    for token in prepared:
        if should_stop():return
        try:_finish_prepared(lib,pool,token)
        except Exception as exc:
            with pool._tx() as db:db.execute("UPDATE quality_regenerations SET updated_at=?,error=? WHERE token=? AND state='prepared'",(_now(),str(exc)[:300],token))
            logger.exception("人工定向再生发布仍可恢复")
    def generate(window):
        group,inputs=window
        sample=group[0];seed=sample["seed"]
        if should_stop():return group,seed,[],True
        try:
            tracked=[(j["req"]["nonce"],) for j in group if "max_attempts" in j["req"]]
            if tracked:
                for run in {j["req"].get("run_id") for j in group} - {None}:
                    if len(_last_windows)>=32 and run not in _last_windows:
                        _last_windows.pop(next(iter(_last_windows)))
                    _last_windows[run]=len(inputs)
                with pool._tx() as db:
                    db.executemany("UPDATE sense_runs SET attempts=attempts+1 WHERE nonce=?",tracked)
            outcomes,stopped=_generate_window(sample["engine"],inputs,
                speed=sample["speed"],sample_rate=sample["rate"],sampling=replace(sample["params"],seed=seed),
                batch_size=max(1,synth.settings.batch_size),should_stop=should_stop)
        except Exception as exc:
            for j in group:_set_state(pool,j["req"]["token"],j["req"]["nonce"],"failed",str(exc)[:300])
            return [],seed,[],False
        return group,seed,outcomes,stopped

    def postprocess(group,seed,outcomes,stopped):
        retry=[]
        seen=set()
        reports,heard_by_id,issues=_check_window((i,pcm,group[i]["rate"],group[i]["t"]["plan"]["text"],
                                           group[i]["t"]["row"].get("sense"))
                                          for i,pcm,error in outcomes if error is None)
        for i,pcm,error in outcomes:
            j=group[i];seen.add(i);req=j["req"]
            try:
                text=j["t"]["plan"]["text"]
                report=reports.get(i)
                if isinstance(report,Exception):raise report
                if report is not None:
                    accepted=True
                    if j["t"]["row"].get("sense"):
                        from . import sense_check
                        heard=heard_by_id[i]
                        if isinstance(heard,Exception):raise heard
                        accepted=sense_check.matches(text,heard)
                        if not accepted:
                            j["candidate"]=(pcm,j["rate"],seed,heard)
                    if accepted:
                        _replace(lib,pool,req,pcm,seed,report)
                        continue
                j["attempt"]+=1
                limit=req.get("max_attempts",1+max(quality.seed_retries(),quality.slow_retries()))
                if j["attempt"]<limit and not should_stop():
                    _set_state(pool,req["token"],req["nonce"],"running",seed=seed)
                    j["seed"]=None if seed is None else (seed+1)%(2**32);retry.append(j)
                elif should_stop():_set_state(pool,req["token"],req["nonce"],"queued",seed=seed)
                elif "candidate" in j:
                    from . import sense_check
                    sense_check.save_candidate(pool,req,seed,*j["candidate"])
                else:
                    why="音频质检 · "+issues[i] if i in issues else str(error or "未生成录音")
                    _set_state(pool,req["token"],req["nonce"],"failed","重合成失败 · "+why[:180]+"，保留原音频",seed=seed)
            except Exception as exc:
                with closing(pool._checkpoint_connection()) as db:state=_regen(db,req["token"])
                if not state or state["state"]!="prepared":_set_state(pool,req["token"],req["nonce"],"failed",str(exc)[:300],seed=seed)
                else:
                    with pool._tx() as db:db.execute("UPDATE quality_regenerations SET updated_at=?,error=? WHERE token=? AND nonce=? AND state='prepared'",
                          (_now(),str(exc)[:300],req["token"],req["nonce"]))
                    logger.exception("新配方已持久，等待实际发布重放")
        for i,j in enumerate(group):
            if i in seen:continue
            if stopped or should_stop():retry.append(j)
            else:_set_state(pool,j["req"]["token"],j["req"]["nonce"],"failed","引擎未返回完整结果，保留原音")
        return retry

    def prepare(batch):
        jobs=[]
        for req in batch:
            if should_stop():_set_state(pool,req["token"],req["nonce"],"queued");continue
            if "max_attempts" in req and req["attempts"]>=req["max_attempts"]:
                _set_state(pool,req["token"],req["nonce"],"failed","已达重合成次数上限，保留原音")
                continue
            try:
                with lib._BOOK_REGISTRATION_LOCK,closing(pool._checkpoint_connection()) as db:
                    row=_approval(db,"approved-"+req["token"],include_sense=True)
                    if row["asset"]!=req["expected_asset"]:raise ValueError("认可音频已变化")
                    t=target(lib,row,db)
                engine,voice,speed,rate,params=_load_model(lib,t)
                base=t["detail"].get("actual_seed")
                seed=None if base is None else (int(base)+1)%(2**32)
                if req.get("seed") is not None:seed=(int(req["seed"])+1)%(2**32)
                light=dict(plan=t["plan"],cp=t["cp"],row={"sense":row.get("sense")})
                jobs.append(dict(req=req,t=light,engine=engine,voice=voice,speed=speed,rate=rate,params=params,seed=seed,
                                 attempt=req.get("attempts",0)))
            except Exception as exc:_set_state(pool,req["token"],req["nonce"],"failed",str(exc)[:300])
        yield from _queued_windows(jobs)

    while not should_stop():
        batch=_claim(pool,nonces)
        if not batch:return
        def windows():
            width=_window_size()
            for start in range(0,len(batch),width):
                yield from prepare(batch[start:start+width])
        jobs=_pipeline(windows(),generate,postprocess)
        while jobs and not should_stop():
            jobs=_pipeline(_queued_windows(jobs),generate,postprocess)
        for j in jobs:_set_state(pool,j["req"]["token"],j["req"]["nonce"],"queued")

_current=None
_last=None

def _counts(kind,nonces):
    clause,args=_scope(nonces)
    with closing(pool_corpus.get_pool()._checkpoint_connection()) as db:
        states=dict(db.execute("SELECT state,count(*) FROM quality_regenerations WHERE 1"+clause+" GROUP BY state",args))
    passed=states.get("succeeded",0)
    failed=states.get("failed",0)
    return dict(kind=kind,total=len(nonces),done=passed+failed,remaining=len(nonces)-passed-failed,
                passed=passed,failed=failed)

def progress():
    current=_current
    return dict(_counts(*current),running=True) if current else _last

def execute_requests(lib,requests):
    global _current,_last
    for kind,nonces in requests:
        _current=(kind,nonces)
        try:
            run_pending(lib,nonces=nonces)
        except Exception:
            logger.exception("定向重生成失败")
        finally:
            try:
                _last=dict(_counts(kind,nonces),running=False)
            except Exception:
                logger.exception("无法统计重生成进度")
                _last=None
            _current=None

def start_requests(lib,requests):
    def work():
        try:execute_requests(lib,requests)
        finally:lib.release_generation_slot()
    threading.Thread(target=lib._gpu_lifecycle.scoped(work),name="quality-regeneration",daemon=True).start()

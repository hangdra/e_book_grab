"""Durable manual acceptance history and explicitly queued quality replacement."""
from __future__ import annotations
import hashlib,json,re,sqlite3,threading,uuid,logging
from contextlib import ExitStack,closing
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

def _approval(db,id):
    m=_ID.fullmatch(id)
    if not m:raise ValueError("无效人工认可记录")
    row=db.execute("SELECT * FROM quality_approvals WHERE token=?",(m[1],)).fetchone()
    if row is None:raise FileNotFoundError("人工认可记录不存在")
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
            recover=bool(status=="prepared" and reg.get("error") and not busy)
            exposed="failed" if recover else "running" if status=="prepared" else status
            available=bool(r["audio_present"]);id="approved-"+r["token"]
            book=d.get("book_id")
            if book not in books:
                try:books[book]=lib._read_book(book) if book else None
                except (OSError,ValueError):books[book]=None
            meta=books[book]
            current=bool(meta and (not meta.get("md5") or meta["md5"]==d.get("book_revision")))
            can=available and (status not in {"queued","running","prepared"} or recover) and current and bool(d.get("book_revision"))
            why=("新配方已持久，发布待恢复；可选择继续，不会重复生成" if recover else
                 "已加入尾部重新生成队列" if status=="queued" else "正在重新生成/发布，原引用受保护" if status in {"running","prepared"}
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
    if not meta or identity.book_md5(meta["chapters"])!=d["book_revision"]:raise ValueError("电子书版本已变化")
    ch=d["chapter"];absolute=d["sentence_index"];part=row["part"];size=lib._entry_chunk_sentences(entry,meta)
    chunk,local=divmod(absolute,size);lines=meta["chapters"][str(ch)]["sentences"]
    if local!=row["sentence"] or identity.chapter_md5(lines)!=d["chapter_revision"]:raise ValueError("章节身份已变化")
    group=lines[chunk*size:(chunk+1)*size];gh=lib._hash_sentences(group)
    scope=qi._canonical_path(lib._variant_dir(book,variant)/"partial")
    pos,_,_=review._position(lib,scope,ch,chunk,local,part,gh,book)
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
        if p.get("asset_id")!=row["asset"] or p.get("reuse_excluded")!="manual_qc":raise ValueError("原认可音频已变化")
        key=p.get("legacy_key");reuse=p.get("legacy_reuse_key");slot=p.get("variant_slot")
        cp=dict(owner=row["owner"],generation=row["generation"],scope=scope,chapter=ch,chunk=chunk,
                group_hash=gh,config_key=d["config_key"],rate=recipe["sample_rate"],format=recipe["format"],bitrate=recipe["bitrate"])
        refs=db.execute("SELECT position,asset FROM refs WHERE owner=? AND generation=? ORDER BY position",
                         (m["pool_owner"],m["pool_generation"])).fetchall()
        if [tuple(x) for x in refs]!=[(n,p["asset_id"]) for n,p in enumerate(parts)]:raise ValueError("已发布音频引用不完整")
        pending=None;published=dict(manifest=m,path=path,index=i)
    else:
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
    plan=review._part_plan(lib,pos,meta,entry,cp["config_key"],key,part,slot,reuse)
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
            checked=[]
            for id,token in unique.items():
                row=_approval(db,id);reg=_regen(db,row["token"])
                if reg and reg["state"] in {"queued","running","prepared"}:
                    continue # idempotent duplicate scheduling
                if token!=_token(row,reg):raise ValueError("认可音频已变化，请刷新")
                target(lib,row,db)
                checked.append(row)
            with pool._tx() as writer:
                for row in checked:
                    stamp=_now()
                    writer.execute("""INSERT INTO quality_regenerations VALUES(?,?,?,?,?,?,NULL,NULL,NULL,NULL)
                        ON CONFLICT(token) DO UPDATE SET nonce=excluded.nonce,state='queued',
                          expected_asset=excluded.expected_asset,requested_at=excluded.requested_at,updated_at=excluded.updated_at,
                          error=NULL,result_asset=NULL,plan=NULL""",
                        (row["token"],uuid.uuid4().hex,"queued",row["asset"],stamp,stamp))
        if allowed:
            # Transfer ownership to one background worker; no GPU on HTTP thread.
            _start_locked(lib);allowed=False
        return dict(queued_count=len(checked),message="已预约定向重新生成；正在运行的批任务全部正常处理后再执行，合格后才替换原音。")
    finally:
        if allowed:lib.release_generation_slot()


def _load_model(lib,t):
    voice=store.load(t["pos"]["voice_id"])
    job=lib._load_job_file(t["pos"]["book_id"],t["pos"]["variant_id"]) or {}
    if job and str(job.get("voice_id") or voice.voice_id)!=voice.voice_id:raise ValueError("原音色设置已变化")
    params=synth.SamplingParams.coerce(job.get("sampling"),base=synth.SamplingParams.defaults())
    engine=synth._engine_for(voice,t["pos"]["engine"] or job.get("engine"))
    speed=float(t["pos"]["speed"]);rate=t["cp"]["rate"]
    inline=synth._uses_inline_markup(engine);quote=synth._uses_quote_dialogue(engine)
    auto=bool(job.get("auto_markup",True) and inline)
    signature=synth.streaming_config_signature(voice,engine,speed,rate,params,auto,inline,quote)
    config=hashlib.sha256(json.dumps(signature,ensure_ascii=False,sort_keys=True,default=str).encode()).hexdigest()[:16]
    if config!=t["cp"]["config_key"]:
        # Do not regenerate under today's silently different model/sampling.
        raise ValueError("原合成模型/采样配置已变化或没有记录，不能安全重新生成")
    styled=synth._voice_with_emotion(voice,t["plan"]["emotion"])
    return engine,styled,speed,rate,params

def _set_state(pool,token,nonce,state,error=None,*,seed=None):
    with pool._tx() as db:
        db.execute("UPDATE quality_regenerations SET state=?,updated_at=?,error=?,seed=coalesce(?,seed) WHERE token=? AND nonce=?",
                   (state,_now(),error,seed,token,nonce))

def _claim(pool):
    with pool._tx() as db:
        rows=[dict(r) for r in db.execute("SELECT * FROM quality_regenerations WHERE state='queued' ORDER BY requested_at LIMIT 32")]
        for r in rows:db.execute("UPDATE quality_regenerations SET state='running',updated_at=? WHERE token=? AND nonce=? AND state='queued'",
                                 (_now(),r["token"],r["nonce"]))
        return rows

def _manifest_replacement(lib,t,asset,count,prepared,seed,request):
    pub=t["published"];old=pub["manifest"];m=json.loads(json.dumps(old))
    r=m["pool"];parts=r["parts"];i=pub["index"];delta=count-parts[i]["count"]
    parts[i].update(asset_id=asset,count=count)
    for p in parts[i+1:]:p["start"]+=delta
    r["count"]+=delta
    sr=r["sample_rate"];segs=m["segments"];cursor_ms=0;cursor=0
    # Preserve exact inter-part gaps from the existing recipe. Recompute time
    # offsets from sample coordinates just as normal metadata assembly does.
    while cursor<len(parts):
        n=int(segs[cursor]["part_count"])
        if not 1<=n<=len(parts)-cursor or any(segs[k]["index"]!=segs[cursor]["index"] for k in range(cursor,cursor+n)):
            raise ValueError("原块时间轴结构变化")
        start=parts[cursor]["start"]
        for k in range(cursor,cursor+n):
            a=parts[k]["start"]
            end=parts[k+1]["start"] if k+1<cursor+n else a+parts[k]["count"]
            segs[k]["start_ms"]=cursor_ms+round((a-start)*1000/sr)
            segs[k]["duration_ms"]=round((end-start)*1000/sr)-round((a-start)*1000/sr)
        cursor_ms+=round((parts[cursor+n-1]["start"]+parts[cursor+n-1]["count"]-start)*1000/sr)
        cursor+=n
    if parts[0]["start"]!=0 or parts[-1]["start"]+parts[-1]["count"]!=r["count"]:
        raise ValueError("原块不是独立句片的紧凑时间轴")
    m["duration_ms"]=round(r["count"]*1000/sr)
    m["logical_bytes"]=round(r["count"]/sr*(r["bitrate"] or 24000)/8) if r["format"]=="opus" else r["count"]*2+44
    m["bytes"]=m["logical_bytes"];m["created_at"]=lib.now_iso();m["reusable_parts"]=[dict(p) for p in parts]
    m["pool_generation"]=review._digest([old["pool_generation"],request["nonce"],r])
    return m

def _replace(lib,pool,req,pcm,seed,report):
    # Revalidate after GPU return. Publication/approval moves are possible
    # since the requested position may have gone from pending to published.
    with lib._BOOK_REGISTRATION_LOCK:
        with closing(pool._checkpoint_connection()) as db:
            row=_approval(db,"approved-"+req["token"])
            if row["asset"]!=req["expected_asset"]:raise ValueError("排队的认可音频已被更新")
            t=target(lib,row,db)
        cp=t["cp"];plan=t["plan"]
        if t["published"]:
            # Keep other sentences' published gain unchanged; avoid clipping
            # a new louder raw clip under the existing block's gain.
            gain=float(t["published"]["manifest"]["pool"]["gain"])
            peak=float(np.max(np.abs(pcm)))
            if peak*gain>.70795:pcm=pcm*(.70795/(peak*gain))
        prepared=pool._prepare_checkpoint(cp,t["ident"],t["key"],plan["reuse_key"],plan["slot"],pcm,seed,replace_existing=True)
        pool._encode_checkpoint_single(prepared)
        asset=prepared["snap"]["id"];samples=len(prepared["raw"])
        with pool._tx() as db:
            q=db.execute("SELECT asset FROM quality_approvals WHERE token=?",(req["token"],)).fetchone()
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
                db.execute("""UPDATE quality_regenerations SET state='prepared',updated_at=?,result_asset=?,seed=?,plan=?
                              WHERE token=? AND nonce=?""",(_now(),asset,seed,json.dumps(publish_plan,ensure_ascii=False),req["token"],req["nonce"]))
        pool._coverage_changed((cp["scope"],))
        if t["published"]:_finish_prepared(lib,pool,req["token"])

def _finish_prepared(lib,pool,token):
    """Crash-replay publication. Old generation remains until both JSON
    publications succeed. No change to arbitrary or newer book manifests."""
    with lib._BOOK_REGISTRATION_LOCK,closing(pool._checkpoint_connection()) as db:
        reg=_regen(db,token)
        if not reg or reg["state"]!="prepared":return
        row=_approval(db,"approved-"+token);p=json.loads(reg["plan"]);m=p["manifest"]
        book=p["book_id"];variant=p["variant"];ch=p["chapter"];chunk=p["chunk"]
        meta=lib._read_book(book);path=lib.chunk_manifest_path(book,variant,ch,chunk)
        current=pool_corpus.read_manifest(path);new=m["pool_generation"];old=p["old_generation"]
        owner=m["pool_owner"]
        # Restore either original or already-swapped recipe, never a third
        # manifest. For an external edit leave newer publication untouched.
        if (not meta or identity.book_md5(meta["chapters"])!=p["book_revision"] or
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
            changed=writer.execute("UPDATE quality_approvals SET asset=? WHERE token=? AND asset=?",
                (reg["result_asset"],token,reg["expected_asset"])).rowcount
            if changed!=1:raise ValueError("原认可引用变更，待人工复核")
            writer.execute("""UPDATE quality_regenerations SET state='succeeded',updated_at=?,error=NULL,plan=NULL
                              WHERE token=? AND nonce=? AND state='prepared'""",(_now(),token,reg["nonce"]))
            writer.execute("DELETE FROM refs WHERE owner=? AND generation=?",(owner,old))

def run_pending(lib,should_stop=lambda:False):
    """Called only with generation ownership, after all normal batch phases."""
    pool=pool_corpus.get_pool()
    if pool is None:return
    # Reconcile prepared publication even after a crash. A running row whose
    # GPU result was never committed is resumable; no pending old audio lost.
    with pool._tx() as db:
        db.execute("UPDATE quality_regenerations SET state='queued',updated_at=? WHERE state='running'",(_now(),))
        prepared=[r[0] for r in db.execute("SELECT token FROM quality_regenerations WHERE state='prepared'")]
    for token in prepared:
        if should_stop():return
        try:_finish_prepared(lib,pool,token)
        except Exception as exc:
            with pool._tx() as db:db.execute("UPDATE quality_regenerations SET updated_at=?,error=? WHERE token=? AND state='prepared'",(_now(),str(exc)[:300],token))
            logger.exception("人工定向再生发布仍可恢复")
    while not should_stop():
        batch=_claim(pool)
        if not batch:return
        jobs=[]
        for req in batch:
            if should_stop():_set_state(pool,req["token"],req["nonce"],"queued");continue
            try:
                with lib._BOOK_REGISTRATION_LOCK,closing(pool._checkpoint_connection()) as db:
                    row=_approval(db,"approved-"+req["token"])
                    if row["asset"]!=req["expected_asset"]:raise ValueError("认可音频已变化")
                    t=target(lib,row,db)
                engine,voice,speed,rate,params=_load_model(lib,t)
                base=t["detail"].get("actual_seed")
                seed=None if base is None else (int(base)+1)%(2**32)
                if req.get("seed") is not None:seed=(int(req["seed"])+1)%(2**32)
                jobs.append(dict(req=req,t=t,engine=engine,voice=voice,speed=speed,rate=rate,params=params,seed=seed,attempt=0))
            except Exception as exc:_set_state(pool,req["token"],req["nonce"],"failed",str(exc)[:300])
        while jobs and not should_stop():
            groups={}
            for j in jobs:
                key=(j["engine"].name,j["t"]["cp"]["config_key"],j["speed"],j["rate"],j["seed"])
                groups.setdefault(key,[]).append(j)
            jobs=[]
            for group in groups.values():
                if should_stop():jobs.extend(group);continue
                sample=group[0];seed=sample["seed"]
                try:
                    outcomes,stopped=synth._generate_isolated(sample["engine"],[(j["t"]["plan"]["text"],j["voice"]) for j in group],
                        speed=sample["speed"],sample_rate=sample["rate"],sampling=replace(sample["params"],seed=seed),
                        batch_size=max(1,synth.settings.batch_size),should_stop=should_stop)
                except Exception as exc:
                    for j in group:_set_state(pool,j["req"]["token"],j["req"]["nonce"],"failed",str(exc)[:300])
                    continue
                seen=set()
                for i,pcm,error in outcomes:
                    j=group[i];seen.add(i);req=j["req"]
                    try:
                        text=j["t"]["plan"]["text"]
                        report=quality.check_audio(pcm,j["rate"],text) if error is None else None
                        if report is not None and report.ok and synth._slow_rate(pcm,text,j["rate"]) is None:
                            _replace(lib,pool,req,pcm,seed,report)
                            continue
                        j["attempt"]+=1
                        if j["attempt"]<1+max(quality.seed_retries(),quality.slow_retries()) and not should_stop():
                            _set_state(pool,req["token"],req["nonce"],"running",seed=seed)
                            j["seed"]=None if seed is None else (seed+1)%(2**32);jobs.append(j)
                        elif should_stop():_set_state(pool,req["token"],req["nonce"],"queued",seed=seed)
                        else:_set_state(pool,req["token"],req["nonce"],"failed","新音频未通过质检，保留原手工合格音频",seed=seed)
                    except Exception as exc:
                        with closing(pool._checkpoint_connection()) as db:state=_regen(db,req["token"])
                        if not state or state["state"]!="prepared":_set_state(pool,req["token"],req["nonce"],"failed",str(exc)[:300],seed=seed)
                        else:
                            with pool._tx() as db:db.execute("UPDATE quality_regenerations SET updated_at=?,error=? WHERE token=? AND nonce=? AND state='prepared'",
                                  (_now(),str(exc)[:300],req["token"],req["nonce"]))
                            logger.exception("新配方已持久，等待实际发布重放")
                for i,j in enumerate(group):
                    if i in seen:continue
                    if stopped or should_stop():jobs.append(j)
                    else:_set_state(pool,j["req"]["token"],j["req"]["nonce"],"failed","引擎未返回完整结果，保留原音")
                if stopped:
                    for j in jobs:_set_state(pool,j["req"]["token"],j["req"]["nonce"],"queued")
                    return
            if should_stop():break
        for j in jobs:_set_state(pool,j["req"]["token"],j["req"]["nonce"],"queued")

def _start_locked(lib):
    def work():
        try:run_pending(lib)
        except Exception:logger.exception("人工定向再生失败")
        finally:lib.release_generation_slot()
    # Match normal GPU lifecycle, but the generation lock is already held.
    threading.Thread(target=lib._gpu_lifecycle.scoped(work),name="quality-regeneration",daemon=True).start()

def launch_if_queued(lib):
    # Called after normal batch release, closing the tail admission race.
    # An explicitly stopped batch never invokes this helper.
    if not lib.try_acquire_generation_slot():return
    try:
        with ExitStack() as stack:
            db=qi._db(stack,pool_corpus.root()/"pool.sqlite3","quality_regenerations")
            pending=db and db.execute("SELECT 1 FROM quality_regenerations WHERE state IN ('queued','prepared','running') LIMIT 1").fetchone()
        if pending:_start_locked(lib);return
    except BaseException:
        lib.release_generation_slot();raise
    lib.release_generation_slot()


"""Occurrence-scoped manual quality acceptance and on-demand existing references."""
from __future__ import annotations
import hashlib,io,json,random,re,sqlite3,threading,time,uuid
from collections import OrderedDict
from contextlib import ExitStack,closing
from datetime import datetime,timezone
import numpy as np
import soundfile as sf
from ..platform import audio
from . import failure_store,identity,pool_corpus,quality,quality_issues as issues,synth,markup_config,review_coord

_ALLOWED={"duration_too_long","duration_too_short","repetition_loop","edge_silence_too_long","broadband_noise"}
_FIELDS=("owner","generation","scope","chapter","chunk","group_hash","config_key","rate","format","bitrate")
_REFERENCES=OrderedDict()
_REFERENCE_LOCK=threading.Lock()


def _digest(value):
    return hashlib.sha256(json.dumps(value,ensure_ascii=False,sort_keys=True,default=str,
                                      separators=(",",":")).encode("utf8")).hexdigest()


def _diag_exact(db,detail,chain,reasons):
    if not reasons or not set(reasons)<=_ALLOWED or detail.get("engine_error"):
        return None,"未正常完成生成或不是可人工豁免的质检指标"
    seeds=detail.get("seeds") or []
    d=issues._diagnostic(db,chain)
    if not d or d.get("status")!="saved" or not seeds or d["attempt"]!=len(seeds) or d["seed"]!=seeds[-1]:
        return None,"仅可接受与最后一次实际尝试匹配的原始音频；历史缺失或仅有旧尝试音频"
    path=issues._log_wav(d.get("path"))
    if path is None:return None,"没有实际可试听音频"
    geom=db.execute("SELECT rate,samples FROM quality_audio WHERE chain=?",(chain,)).fetchone()
    try:stat=path.stat()
    except OSError:return None,"原始失败音频已不可用"
    if not geom or not 8000<=geom["rate"]<=192000 or not .05*geom["rate"]<=geom["samples"]<=90*geom["rate"]:
        return None,"原始音频为空或超过人工安全上限"
    return dict(d,rate=geom["rate"],samples=geom["samples"],size=stat.st_size,mtime=stat.st_mtime_ns),""


def soft_token(row):
    return _digest([issues._soft_id(row),row["candidate_asset"],row["candidate_seed"],row["attempts"],
                    row["budget"],row["best_rate"]])


def hard_offer(item,db,detail,chain,ledger):
    if not ledger:
        return dict(approve_available=False,approve_reason="历史终态未保存可核对的合成配置与片段身份")
    if item.get("stale") or (item.get("kind")=="terminal" and not item.get("actionable")):
        return dict(approve_available=False,approve_reason="书籍版本或记录已变化")
    reasons=str(item.get("reason") or "").split(", ")
    source,why=_diag_exact(db,detail,chain,reasons)
    if not source:return dict(approve_available=False,approve_reason=why)
    if not detail.get("approval_context"):
        # Old hard pending row needs one exact persisted header. This is only
        # for records with actual matching audio, never ordinary polling rows.
        try:
            scope,g,gh,config,_,_=json.loads(ledger)
            with ExitStack() as stack:
                pdb=issues._db(stack,pool_corpus.root()/"pool.sqlite3","pending_chunks")
                found=pdb.execute("""SELECT 1 FROM pending_chunks WHERE scope=? AND chapter=? AND chunk=?
                       AND group_hash=? AND config_key=? AND rate=? LIMIT 2""",
                     (issues._canonical_path(scope),*g,gh,config,source["rate"])).fetchall() if pdb else []
            if len(found)!=1:return dict(approve_available=False,approve_reason="历史失败记录缺少唯一原始音频配置")
        except (ValueError,TypeError,OSError):return dict(approve_available=False,approve_reason="历史音频配置无法核对")
    return dict(approve_available=True,approve_reason="确认后只保留本句实际失败音频，不加入全局复用",
                approve_token=_digest([item["id"],ledger,source,reasons]))


def soft_offer(item,row):
    if item.get("stale") or not item.get("audio_available"):
        return dict(approve_available=False,approve_reason="没有可验证的当前书籍候选音频")
    return dict(approve_available=True,approve_token=soft_token(row),
                approve_reason="保留本句当前已通过基础质检的候选，不再自动择优")


_revision_cache=threading.local()

def _revision(meta):
    # Compare immutable sentence snapshots, including edits to cached lists.
    # Keep one book per worker, never trust the stored digest alone.
    chapters=meta["chapters"]
    snapshot=tuple((key,tuple(ch.get("sentences") or ())) for key,ch in chapters.items())
    cached=getattr(_revision_cache,"last",None)
    if cached and cached[0]==snapshot:return cached[1]
    digest=identity.book_md5(chapters)
    _revision_cache.last=(snapshot,digest)
    return digest


def _position(lib,scope,chapter,chunk,local,part,group_hash,preferred=""):
    directory=lib.locate(preferred) if preferred else None
    dirs={issues._canonical_path(directory):[preferred]} if directory else issues._directory_map(lib)
    pos=issues._location(lib,scope,chapter,chunk,local,part,group_hash,dirs,{},preferred)
    if pos["stale"] or not pos["book_id"]:raise ValueError("书籍版本或句子位置已变化")
    book=pos["book_id"];variant=pos["variant_id"]
    lib.validate_id(book);lib.validate_variant(variant)
    meta=lib._read_book(book)
    if not meta:raise FileNotFoundError("书籍不存在")
    revision=_revision(meta)
    if meta.get("canonical_ref") and (revision!=meta.get("md5") or
                                       lib._md5_book_id(meta)!=lib._canonical_book_id(book)):
        raise ValueError("书籍正文版本已变化")
    entry=lib.variant_entry(book,variant)
    expected=issues._canonical_path(lib._variant_dir(book,variant)/"partial")
    if expected!=issues._canonical_path(scope):raise ValueError("断点不属于当前书籍音色")
    size=lib._entry_chunk_sentences(entry,meta)
    lines=meta["chapters"][str(chapter)]["sentences"];start=chunk*size;current=lines[start:start+size]
    if not current or lib._hash_sentences(current)!=group_hash or not 0<=local<len(current):
        raise ValueError("当前章节身份不符")
    pos.update(scope=expected,group_hash=group_hash,book_revision=revision,
               chapter_revision=identity.chapter_md5(lines),voice_id=entry.get("voice_id"),speed=entry.get("speed") or 1.,
               engine=entry.get("engine") or "",size=size,local=local)
    return pos,meta,entry


def _part_plan(lib,pos,meta,entry,config,key,part,slot=None,reuse_key=None,spoken_text=None):
    line=pos["raw_text"];index=pos["sentence_index"]
    lines=meta["chapters"][str(pos["chapter"])]["sentences"]
    prepared=synth._prepared_sentences([line])
    if not prepared or len(prepared[0][1])>synth._engine_text_limit():raise ValueError("句子不能按当前规则验证")
    text=prepared[0][1];engine=pos["engine"]
    markup=markup_config.enabled(engine);quote=markup_config.quote_aware(engine)
    modes=((markup,markup,quote),(False,False,False),(False,False,True),(False,True,False),
           (False,True,True),(True,True,False),(True,True,True))
    matches={}
    for auto,inline,dialogue in dict.fromkeys(modes):
        marked=synth.streaming_context_markup(text,lines[index-1] if index else "",
              lines[index+1] if index+1<len(lines) else "") if auto else text
        for legacy in (False,True) if dialogue else (False,):
            unit=synth._unit_from_marked_sentence(marked,split_markup=inline,split_dialogue=dialogue,legacy=legacy)
            if unit is None or not 0<=part<len(unit.parts):continue
            p=unit.parts[part]
            # Only the exact stored input can reproduce both checkpoint hashes below.
            if spoken_text and len(spoken_text)==len(p.text) and spoken_text!=p.text:
                from dataclasses import replace
                p=replace(p,text=spoken_text)
            if len(p.text)>synth._engine_text_limit():continue
            base,spoken=synth.streaming_part_hashes(config,line,p,part)
            for n in range(8) if slot is None else (slot,):
                if not isinstance(n,int) or not 0<=n<8:continue
                k=synth.streaming_variant_key(base,n);r=synth.streaming_reuse_key(spoken,n)
                if k==key and (reuse_key is None or reuse_key==r):
                    matches[(n,r,p.text,len(unit.parts),p.emotion)]=dict(slot=n,reuse_key=r,text=p.text,parts=len(unit.parts),emotion=p.emotion,kind=p.kind)
    if len(matches)!=1:raise ValueError("分句、变体或朗读内容无法唯一核对")
    return next(iter(matches.values()))


def _verify_cp(lib,cp,pos,config):
    if (cp["scope"]!=pos["scope"] or cp["chapter"]!=pos["chapter"] or cp["chunk"]!=pos["chunk"]
        or cp["group_hash"]!=pos["group_hash"] or cp["config_key"]!=config
        or type(cp["rate"]) is not int or not 8000<=cp["rate"]<=192000):
        raise ValueError("音频配置不匹配")
    fmt,bitrate=pool_corpus.checkpoint_profile(cp["format"],cp["bitrate"])
    if (fmt,bitrate)!=(cp["format"],cp["bitrate"]):raise ValueError("音频格式不匹配")
    if pool_corpus.checkpoint_ids(cp["scope"],cp["chapter"],cp["chunk"],cp["group_hash"],config,cp["rate"],fmt,bitrate)!=(cp["owner"],cp["generation"]):
        raise ValueError("断点版本不匹配")
    m=pool_corpus.read_manifest(lib.chunk_manifest_path(pos["book_id"],pos["variant_id"],pos["chapter"],pos["chunk"]))
    if m and m.get("hash")==pos["group_hash"]:
        raise ValueError("该块已经发布，请刷新清单")


def _soft_snapshot(lib,db,issue_id):
    match=issues._SOFT_ID.fullmatch(issue_id)
    if not match:raise FileNotFoundError("无效的候选记录")
    owner,gen,local,part=match.groups();local,part=int(local),int(part)
    row=db.execute("""SELECT c.*,s.sentence,s.part,s.attempts,s.budget,s.best_rate,
                    p.asset AS candidate_asset,p.seed AS candidate_seed
                    FROM pending_slow s JOIN pending_chunks c USING(owner,generation)
                    JOIN pending_parts p USING(owner,generation,sentence,part)
                    WHERE s.owner=? AND s.generation=? AND s.sentence=? AND s.part=? AND s.state='pending'""",
                   (owner,gen,local,part)).fetchone()
    if row is None:raise FileNotFoundError("候选已择优完成或不存在，请刷新")
    cp={k:row[k] for k in _FIELDS}
    pos,meta,entry=_position(lib,cp["scope"],cp["chapter"],cp["chunk"],local,part,cp["group_hash"])
    _verify_cp(lib,cp,pos,cp["config_key"])
    return row,cp,pos,meta,entry


def _hard_snapshot(lib,db,issue_id):
    terminal=not bool(issues._HARD_ID.fullmatch(issue_id))
    if not terminal:
        if db.execute("SELECT 1 FROM sqlite_master WHERE name='retry_failures' AND type='table'").fetchone() is None:
            raise FileNotFoundError("没有待重试记录")
        row=next((r for r in db.execute("SELECT identity,payload FROM retry_failures")
                  if issues._hard_id(r["identity"])==issue_id),None)
        if row is None:raise FileNotFoundError("该失败已处理")
        ledger=row["identity"];detail=json.loads(row["payload"]);chain=detail.get("diagnostic_chain")
        reasons=list(detail.get("issues") or []);expected=_digest(row["payload"]);preferred=""
    else:
        if not issues._HEX64.fullmatch(issue_id):raise ValueError("无效质检ID")
        row=db.execute("SELECT * FROM failures WHERE id=?",(issue_id,)).fetchone()
        if row is None or row["status"]!="unresolved":raise ValueError("该质检记录已解决")
        lib._selected_failure_rows([issue_id])
        detail=json.loads(row["detail"] or "{}");chain=row["diagnostic_chain"]
        ledger=detail.get("approval_identity");reasons=str(row["reason"] or "").split(", ")
        expected=_digest([row["last_seen"],row["detail"],row["diagnostic_chain"],row["reason"],row["status"]])
        preferred=row["book_id"]
    if not ledger:raise ValueError("历史终态未保存确切合成配置，不能安全写入音频")
    source,why=_diag_exact(db,detail,chain,reasons)
    if source is None:raise ValueError(why)
    scope,group,group_hash,config,ident,key=json.loads(ledger);chapter,chunk=map(int,group);local,part=map(int,ident)
    pos,meta,entry=_position(lib,scope,chapter,chunk,local,part,group_hash,preferred)
    if terminal and (row["sentence_index"]!=pos["sentence_index"] or row["part_index"]!=part or row["raw_text"]!=pos["raw_text"]):
        raise ValueError("终态与实际音频位置不一致")
    return dict(terminal=terminal,ledger=ledger,detail=detail,chain=chain,reasons=reasons,source=source,
        expected=expected,pos=pos,meta=meta,entry=entry,config=config,key=key,ident=(local,part),
        token=_digest([issue_id,ledger,source,reasons]))


def _hard_plan(lib,pool,info):
    pos,detail=info["pos"],info["detail"];context=detail.get("approval_context") or {}
    if context:
        cp={k:context["checkpoint"][k] for k in _FIELDS}
        if context["key"]!=info["key"]:raise ValueError("原始输入哈希不一致")
    else:
        with ExitStack() as stack:
            db=issues._db(stack,pool.db_path,"pending_chunks")
            if db is None:raise ValueError("历史记录没有相同配置断点")
            rows=db.execute("""SELECT * FROM pending_chunks WHERE scope=? AND chapter=? AND chunk=?
                              AND group_hash=? AND config_key=? AND rate=? LIMIT 2""",
                          (pos["scope"],pos["chapter"],pos["chunk"],pos["group_hash"],info["config"],info["source"]["rate"])).fetchall()
        if len(rows)!=1:raise ValueError("历史记录缺少唯一原始音频配置，不能安全写入")
        cp={k:rows[0][k] for k in _FIELDS}
    _verify_cp(lib,cp,pos,info["config"])
    if cp["rate"]!=info["source"]["rate"]:raise ValueError("原始音频采样率不一致")
    plan=_part_plan(lib,pos,info["meta"],info["entry"],info["config"],info["key"],info["ident"][1],
                    context.get("slot"),context.get("reuse_key"),context.get("text"))
    if context and context.get("text")!=plan["text"]:raise ValueError("实际朗读文本不一致")
    return cp,plan


def _load_failed(info,plan):
    source=info["source"];path=issues._log_wav(source["path"])
    if path is None:raise FileNotFoundError("原始失败音频不存在")
    st=path.stat()
    if (st.st_size,st.st_mtime_ns)!=(source["size"],source["mtime"]):raise ValueError("失败音频已变化")
    blob,_=issues._read_log(str(path))
    with sf.SoundFile(io.BytesIO(blob)) as file:
        if (file.channels!=1 or file.samplerate!=source["rate"] or len(file)!=source["samples"]
            or not .05*file.samplerate<=len(file)<=90*file.samplerate):
            raise ValueError("原始音频采样参数无效或超过人工安全上限")
        pcm=file.read(dtype="float32")
    if not np.isfinite(pcm).all() or np.max(np.abs(pcm),initial=0)<.001 or np.sqrt(np.mean(pcm**2))<.0005:
        raise ValueError("音频为空、静音或无效，不能标记合格")
    actual=len(pcm)/source["rate"];metrics=info["detail"].get("metrics") or {}
    recorded=issues._num(metrics.get("duration_sec"));units=issues._num(metrics.get("spoken_units"))
    if recorded is not None and abs(actual-recorded)>.004:raise ValueError("已保存音频与实际失败时长不一致")
    if units is not None and units!=quality.spoken_units(plan["text"]):raise ValueError("质检字符数不一致")
    if not quality.spoken_units(plan["text"]):raise ValueError("片段没有可发声字符")
    return pcm,hashlib.sha256(blob).hexdigest()


def _audit(pool,issue_id,token):
    if pool is None:return None
    with ExitStack() as stack:
        db=issues._db(stack,pool.db_path,"quality_approvals")
        if db is None:return None
        row=db.execute("SELECT detail FROM quality_approvals WHERE issue_id=? AND token=?",(issue_id,token)).fetchone()
        return json.loads(row["detail"]) if row else None


def _retire_hard(lib,audit):
    info=audit.get("ledger")
    if not info:return
    # Pool commit is authoritative, retirement of separate ledger replayable.
    # Compare stamp before removing: never clear a new failure or edit event.
    db=failure_store._connect(lib._failure_file())
    if db is None:return
    with closing(db),db:
        db.execute("BEGIN IMMEDIATE")
        if audit["kind"]=="terminal":
            row=db.execute("SELECT * FROM failures WHERE id=?",(audit["issue_id"],)).fetchone()
            if row and _digest([row["last_seen"],row["detail"],row["diagnostic_chain"],row["reason"],row["status"]])==audit["ledger_stamp"]:
                db.execute("UPDATE failures SET status='resolved',resolved_at=?,resolution='manual_approved' WHERE id=? AND status='unresolved' AND sync_id IS NULL",
                           (failure_store._now(),audit["issue_id"]))
        elif db.execute("SELECT 1 FROM sqlite_master WHERE name='retry_failures' AND type='table'").fetchone():
            row=db.execute("SELECT payload FROM retry_failures WHERE identity=?",(info,)).fetchone()
            if row and _digest(row["payload"])==audit["ledger_stamp"]:
                db.execute("DELETE FROM retry_failures WHERE identity=?",(info,))


def approve(lib,issue_id,token):
    if not issues._HEX64.fullmatch(token):raise ValueError("请刷新并确认当前可试听版本")
    # Full-book batches support exact occurrence CAS while the GPU keeps
    # running. Outside this coordinated path, retain the old maintenance lock.
    acquired=lib.try_acquire_generation_slot()
    if not acquired and not review_coord.active():raise RuntimeError("当前维护或非批量合成未进入人工质检协调点，请稍后")
    try:
        with lib._BOOK_REGISTRATION_LOCK:
            pool=pool_corpus.get_pool()
            existing=_audit(pool,issue_id,token)
            if existing:
                try:_retire_hard(lib,existing)
                except sqlite3.Error:return dict(approved=True,already_approved=True,cleanup_pending=True,
                    message="该次音频已手工合格；失败索引暂待续跑自动核对，不重复写入")
                return dict(approved=True,already_approved=True,message="该次音频已手工标记合格；不重复写入")
            soft=bool(issues._SOFT_ID.fullmatch(issue_id))
            if soft:
                if pool is None:raise FileNotFoundError("候选音频不存在")
                with ExitStack() as stack:
                    db=issues._db(stack,pool.db_path,"pending_slow")
                    row,cp,pos,meta,entry=_soft_snapshot(lib,db,issue_id)
                if token!=soft_token(row):raise ValueError("候选音频已变化，请重新试听确认")
                ident=row["sentence"],row["part"]
                prior=pool.checkpoint_get(cp["owner"],cp["generation"],ident)
                if (prior is None or not prior.get("soft_pending") or prior["asset_id"]!=row["candidate_asset"]
                    or prior["seed"]!=row["candidate_seed"] or prior["soft_attempts"]!=row["attempts"]
                    or prior["soft_budget"]!=row["budget"] or prior["soft_best_rate"]!=row["best_rate"]):
                    raise ValueError("候选音频已变化，请重新试听确认")
                if not .05*cp["rate"]<=prior["count"]<=90*cp["rate"]:raise ValueError("候选采样数超过人工安全范围")
                plan=_part_plan(lib,pos,meta,entry,cp["config_key"],prior["key"],ident[1],prior["variant_slot"],prior["reuse_key"])
                pcm=pool.checkpoint_read(cp["owner"],cp["generation"],prior)
                if not len(pcm) or not np.isfinite(pcm).all() or not np.any(np.abs(pcm)>.001):raise ValueError("候选音频无效")
                audit=dict(kind="slow_pending",reason="speech_too_slow",attempts=1+prior["soft_attempts"],
                           actual_seed=prior["seed"],assessment=prior.get("soft_assessment"),
                           rate_sec_per_char=prior["soft_best_rate"],original_asset=prior["asset_id"])
                prepared=None
            else:
                with ExitStack() as stack:
                    db=issues._db(stack,lib._failure_file(),"failures")
                    if db is None:raise FileNotFoundError("失败记录不存在")
                    info=_hard_snapshot(lib,db,issue_id)
                if info["token"]!=token:raise ValueError("原始失败音频已变化，请重新试听确认")
                if pool is None:
                    if not info["detail"].get("approval_context"):raise ValueError("没有确切原始音频配置")
                    pool=pool_corpus.get_pool(create=True)
                pos=info["pos"];ident=info["ident"];cp,plan=_hard_plan(lib,pool,info)
                if pool.checkpoint_get(cp["owner"],cp["generation"],ident) is not None:
                    raise ValueError("本句已有有效断点，不覆盖")
                pcm,wav_hash=_load_failed(info,plan)
                prepared=pool._prepare_checkpoint(cp,ident,info["key"],plan["reuse_key"],plan["slot"],pcm,
                                                 seed=info["source"]["seed"])
                if "result" in prepared:raise ValueError("本句已有有效断点")
                prepared["private_approval"]=True
                pool._encode_checkpoint_single(prepared)
                audit=dict(kind="terminal" if info["terminal"] else "hard_pending",reason=", ".join(info["reasons"]),
                    ledger=info["ledger"],ledger_stamp=info["expected"],actual_seed=info["source"]["seed"],
                    attempts=info["source"]["attempt"],diagnostic_chain=info["chain"],original_wav_sha256=wav_hash,
                    metrics=info["detail"].get("metrics"),original_path=info["source"]["path"])
            stamp=datetime.now(timezone.utc).isoformat(timespec="seconds")
            audit.update(issue_id=issue_id,stamp=stamp,book_id=pos["book_id"],variant_id=pos["variant_id"],
                book_revision=pos["book_revision"],chapter_revision=pos["chapter_revision"],
                chapter=pos["chapter"],sentence_index=pos["sentence_index"],part=ident[1],text=plan["text"],
                samples=len(pcm),sample_rate=cp["rate"],config_key=cp["config_key"],approval="explicit_local_user",
                checkpoint=cp,key=prior["key"] if soft else info["key"],reuse_key=plan["reuse_key"],slot=plan["slot"],
                voice_id=pos["voice_id"],speed=pos["speed"],engine=pos["engine"],raw_text=pos["raw_text"],book_name=pos["book_name"],
                seconds_per_char=len(pcm)/cp["rate"]/max(1,quality.spoken_units(plan["text"])))
            with review_coord.gate:
                if not soft:
                    # Hard-ledger attempt can change while verification and
                    # codec run. Recheck actual source/attempt under the same
                    # short coordination gate as defer_hard/terminal delivery.
                    with ExitStack() as stack:
                        fdb=issues._db(stack,lib._failure_file(),"failures")
                        current=_hard_snapshot(lib,fdb,issue_id)
                        if current["token"]!=token or current["expected"]!=info["expected"]:
                            raise ValueError("实际失败版本已变化，请重新试听")
                result=_commit_approval(pool,cp,ident,issue_id,token,audit,stamp,soft,prior if soft else None,prepared)
                review_coord.publish(cp,ident,result, None if soft else info["ledger"])
                try:_retire_hard(lib,audit)
                except sqlite3.Error:return dict(approved=True,cleanup_pending=True,
                    message="本句音频已手工合格并持久保存；失败索引暂待续跑自动核对")
            return dict(approved=True,already_approved=False,message="本句已手工标记合格，取消后续自动重试。")
    finally:
        if acquired:lib.release_generation_slot()


def _commit_approval(pool,cp,ident,issue_id,token,audit,stamp,soft,prior,prepared):
    with pool._tx() as db:
        args=(cp["owner"],cp["generation"],*ident)
        if soft:
            current=pool._soft_check(db,dict(checkpoint=cp,ident=ident,meta=prior))
            asset=current["asset_id"]
            db.execute("UPDATE pending_slow SET state='final',reuse_excluded=1 WHERE owner=? AND generation=? AND sentence=? AND part=?",args)
        else:
            if db.execute("SELECT 1 FROM pending_parts WHERE owner=? AND generation=? AND sentence=? AND part=?",args).fetchone():
                raise ValueError("本句已有有效断点，不覆盖")
            asset=pool._commit_checkpoint(db,prepared)["asset_id"]
        audit["original_asset"]=asset
        db.execute("INSERT INTO quality_approvals VALUES(?,?,?,?,?,?,?,?,?)",
            (issue_id,token,*args,asset,stamp,json.dumps(audit,ensure_ascii=False,allow_nan=False)))
    pool._coverage_changed((cp["scope"],))
    return asset


def _target(lib,issue_id):
    if issue_id.startswith("approved-"):
        from . import quality_regen
        return quality_regen.target_for_reference(lib,issue_id)
    # References are read-only and may be selected during an active task.
    if issues._SOFT_ID.fullmatch(issue_id):
        with ExitStack() as stack:
            db=issues._db(stack,pool_corpus.root()/"pool.sqlite3","pending_slow")
            if db is None:raise FileNotFoundError("候选不存在")
            row,cp,pos,meta,entry=_soft_snapshot(lib,db,issue_id)
            return pos,meta,entry,cp["config_key"]
    with ExitStack() as stack:
        db=issues._db(stack,lib._failure_file(),"failures")
        if db is None:raise FileNotFoundError("失败记录不存在")
        if issues._HARD_ID.fullmatch(issue_id):
            if db.execute("SELECT 1 FROM sqlite_master WHERE name='retry_failures' AND type='table'").fetchone() is None:
                raise FileNotFoundError("失败记录不存在")
            row=next((r for r in db.execute("SELECT identity FROM retry_failures") if issues._hard_id(r[0])==issue_id),None)
            if row is None:raise FileNotFoundError("失败已处理")
            ledger=row[0]
        else:
            if not issues._HEX64.fullmatch(issue_id):raise ValueError("无效质检记录")
            row=db.execute("SELECT * FROM failures WHERE id=?",(issue_id,)).fetchone()
            if row is None:raise FileNotFoundError("失败不存在")
            detail=json.loads(row["detail"] or "{}");ledger=detail.get("approval_identity")
            if not ledger:
                book=row["book_id"];variant=row["variant_id"];meta=lib._read_book(book)
                entry=lib.variant_entry(book,variant)
                size=lib._entry_chunk_sentences(entry,meta);chunk,local=divmod(row["sentence_index"],size)
                lines=meta["chapters"][str(row["chapter"])]["sentences"];group=lines[chunk*size:(chunk+1)*size]
                if (identity.book_md5(meta["chapters"])!=row["book_revision"] or
                    identity.chapter_md5(lines)!=row["chapter_revision"] or
                    not 0<=local<len(group) or group[local]!=row["raw_text"]):
                    raise ValueError("历史书籍版本已变化")
                pos,meta,entry=_position(lib,str(lib._variant_dir(book,variant)/"partial"),row["chapter"],
                                  chunk,local,row["part_index"] or 0,lib._hash_sentences(group),book)
                return pos,meta,entry,None
        scope,group,group_hash,config,ident,key=json.loads(ledger)
        pos,meta,entry=_position(lib,scope,*map(int,group),*map(int,ident),group_hash)
        return pos,meta,entry,config


def _sample_at(lib,db,book,variant,meta,entry,chapter,absolute,config):
    """Only targeted scoped metadata; no BLOB scans or ORDER BY RANDOM."""
    lines=(meta.get("chapters") or {}).get(str(chapter),{}).get("sentences") or []
    if not 0<=absolute<len(lines):return None
    raw=lines[absolute]
    if quality.spoken_units(raw)<10:return None
    size=lib._entry_chunk_sentences(entry,meta);chunk,local=divmod(absolute,size)
    group=lines[chunk*size:(chunk+1)*size];gh=lib._hash_sentences(group)
    scope=issues._canonical_path(lib._variant_dir(book,variant)/"partial")
    pos=dict(book_id=book,variant_id=variant,chapter=chapter,chunk=chunk,sentence_index=absolute,raw_text=raw,
             scope=scope,group_hash=gh,engine=entry.get("engine") or "",voice_id=entry.get("voice_id"),speed=entry.get("speed") or 1.)
    manifest=pool_corpus.read_manifest(lib.chunk_manifest_path(book,variant,chapter,chunk))
    if manifest and manifest.get("hash")==gh and pool_corpus.is_virtual(manifest):
        recipe=manifest["pool"];segs=manifest.get("segments") or [];parts=recipe.get("parts") or []
        if (manifest.get("voice_id")!=pos["voice_id"] or float(manifest.get("speed") or 1.)!=float(pos["speed"])
             or (pos["engine"] and manifest.get("engine")!=pos["engine"]) or len(segs)!=len(parts)):return None
        selected=[(i,s) for i,s in enumerate(segs) if s.get("index")==absolute]
        if len(selected)!=1:return None
        i,seg=selected[0];p=parts[i]
        if seg.get("part_count")!=1 or seg.get("md5")!=identity.sentence_md5(raw) or p.get("reuse_excluded")=="manual_qc":return None
        if config:
            cp=manifest.get("pending_checkpoint") or {}
            expected=pool_corpus.checkpoint_ids(scope,chapter,chunk,gh,config,recipe["sample_rate"],recipe["format"],recipe["bitrate"])
            if (cp.get("owner"),cp.get("generation"))!=expected:return None
        owner=manifest.get("pool_owner");gen=manifest.get("pool_generation")
        ref=db.execute("SELECT asset FROM refs WHERE owner=? AND generation=? AND position=?",(owner,gen,i)).fetchone()
        if ref is None or ref["asset"]!=p.get("asset_id"):return None
        text=seg.get("n_text") or seg.get("text") or raw
        found=dict(asset=ref["asset"],count=p["count"],rate=recipe["sample_rate"],text=text,source="published",
                   owner=owner,generation=gen,position=i,config=config)
    else:
        args=(scope,chapter,chunk,gh,local)
        sql="""SELECT c.*,p.sentence,p.part,p.key,p.reuse_key,p.slot,p.asset,p.count,
                    s.state AS slow_state
                FROM pending_chunks c JOIN pending_parts p USING(owner,generation)
                LEFT JOIN pending_slow s USING(owner,generation,sentence,part)
                WHERE c.scope=? AND c.chapter=? AND c.chunk=? AND c.group_hash=? AND p.sentence=?
                  AND coalesce(s.state,'final')!='pending'"""
        if config:sql+=" AND c.config_key=?";args+= (config,)
        if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='quality_approvals'").fetchone():
            sql+=" AND NOT EXISTS(SELECT 1 FROM quality_approvals q WHERE q.owner=p.owner AND q.generation=p.generation AND q.sentence=p.sentence AND q.part=p.part AND q.asset=p.asset)"
        rows=db.execute(sql+" LIMIT 8",args).fetchall();found=None
        for r in rows:
            if r["part"]!=0:continue
            if pool_corpus.checkpoint_ids(scope,chapter,chunk,gh,r["config_key"],r["rate"],r["format"],r["bitrate"])!=(r["owner"],r["generation"]):continue
            try:plan=_part_plan(lib,pos,meta,entry,r["config_key"],r["key"],0,r["slot"],r["reuse_key"])
            except ValueError:continue
            if plan["parts"]!=1:continue
            found=dict(asset=r["asset"],count=r["count"],rate=r["rate"],text=plan["text"],source="checkpoint",
                       owner=r["owner"],generation=r["generation"],position=local,config=r["config_key"]);break
        if not found:return None
    info=db.execute("""SELECT a.count,a.start,k.count AS pack_count,k.rate,k.bytes,k.format
        FROM assets a JOIN packs k ON a.pack=k.id WHERE a.id=?""",(found["asset"],)).fetchone()
    if not info or not (info["count"]==found["count"]>0 and info["rate"]==found["rate"]>0
          and info["start"]>=0 and info["start"]+info["count"]<=info["pack_count"]<=info["rate"]*600
          and 1<=info["bytes"]<=issues._MAX_PREVIEW_BYTES and info["format"] in {"opus","wav","flac"}):return None
    units=quality.spoken_units(found["text"]);duration=found["count"]/found["rate"]
    if units<10 or not 0<duration/units<=quality.slow_sec_per_char():return None
    return dict(found,book_id=book,book_name=meta.get("name") or book,variant_id=variant,chapter=chapter,
                sentence_index=absolute,raw_text=raw,spoken_units=units,duration_sec=duration,
                sec_per_char=duration/units,engine=pos["engine"],voice_id=pos["voice_id"],speed=pos["speed"])


def reference(lib,issue_id,exclude=""):
    target,meta,entry,config=_target(lib,issue_id)
    # Do not initialize/migrate an AssetPool merely for a GET.
    path=pool_corpus.root()/"pool.sqlite3"
    rng=random.SystemRandom();book=target["book_id"];variant=target["variant_id"]
    with _REFERENCE_LOCK:
        old=_REFERENCES.get(exclude);previous=old[1] if old else None
    def candidates(b,m,e):
        chapters=[(int(k),len(v.get("sentences") or [])) for k,v in (m.get("chapters") or {}).items() if v.get("sentences")]
        if not chapters:return
        picks=set();eligible=set()
        scope=issues._canonical_path(lib._variant_dir(b,variant)/"partial")
        size=lib._entry_chunk_sentences(e,m)
        picked=rng.sample(chapters,min(7,len(chapters)))
        if b==book:
            n=dict(chapters).get(target["chapter"],0)
            if n:
                picks.update((target["chapter"],i) for i in rng.sample(range(n),min(n,40)))
                picked=[(target["chapter"],n)]+[p for p in picked if p[0]!=target["chapter"]]
        for ch,n in picked:
            picks.update((ch,i) for i in rng.sample(range(n),min(n,12)))
            # Sample actual completed regions too, rather than miss all audio
            # in a very long chapter whose generation has only just begun.
            clause="scope=? AND chapter=?";args=(scope,ch)
            if config:clause+=" AND config_key=?";args+=(config,)
            count=db.execute("SELECT count(*) FROM pending_chunks WHERE "+clause,args).fetchone()[0] if db.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='pending_chunks'").fetchone() else 0
            if count:
                offset=rng.randrange(max(1,count-15))
                heads=db.execute("SELECT chunk FROM pending_chunks WHERE "+clause+" ORDER BY chunk LIMIT 16 OFFSET ?",(*args,offset)).fetchall()
                for h in rng.sample(heads,min(4,len(heads))):
                    lo=max(0,h["chunk"]*size);hi=min(n,lo+size)
                    if hi>lo:eligible.update((ch,i) for i in rng.sample(range(lo,hi),min(4,hi-lo)))
            summary=lib._read_summary(b,variant,ch) or {}
            chunks=list((summary.get("chunks") or {}).values())
            for h in rng.sample(chunks,min(4,len(chunks))):
                try:lo=int(h["first"]);hi=min(n,lo+int(h["count"]))
                except (ValueError,KeyError,TypeError):continue
                if 0<=lo<hi:eligible.update((ch,i) for i in rng.sample(range(lo,hi),min(4,hi-lo)))
        draws=list(eligible|picks);rng.shuffle(draws)
        # Prioritize similar lengths in broad bands, random within each band.
        target_units=quality.spoken_units(target["raw_text"])
        draws.sort(key=lambda x:(x not in eligible,abs(quality.spoken_units(m["chapters"][str(x[0])]["sentences"][x[1]])-target_units)//8))
        for ch,index in draws[:120]:
            if b==book and (ch,index)==(target["chapter"],target["sentence_index"]):continue
            if previous and (b,ch,index)==(previous["book_id"],previous["chapter"],previous["sentence_index"]):continue
            selected=_sample_at(lib,db,b,variant,m,e,ch,index,config)
            if selected:return selected
    with ExitStack() as stack:
        db=issues._db(stack,path,"assets")
        if db is None:raise FileNotFoundError("暂无可用合格语料")
        selected=candidates(book,meta,entry)
        if not selected:
            with lib._INDEX_LOCK:ids=[i for i in (lib._load_index().get("books") or {}) if i!=book]
            for other in rng.sample(ids,min(8,len(ids))):
                try:
                    e=lib.variant_entry(other,variant)
                    if (e.get("voice_id"),float(e.get("speed") or 1.),e.get("engine"))!=(entry.get("voice_id"),float(entry.get("speed") or 1.),entry.get("engine")):continue
                    m=lib._read_book(other)
                    if m and issues._canonical_path(lib._variant_dir(other,variant))!=issues._canonical_path(lib._variant_dir(book,variant)):
                        selected=candidates(other,m,e)
                        if selected:break
                except (OSError,ValueError,KeyError):continue
    if not selected:raise FileNotFoundError("本次未抽到同配置、10字以上且语速合格的已完成句子，可重新抽取")
    token=uuid.uuid4().hex
    with _REFERENCE_LOCK:
        now=time.monotonic();_REFERENCES[token]=(now,selected)
        for k,(stamp,_) in list(_REFERENCES.items()):
            if now-stamp>300:_REFERENCES.pop(k,None)
        while len(_REFERENCES)>256:_REFERENCES.popitem(last=False)
    public={k:selected[k] for k in ("book_id","book_name","chapter","sentence_index","raw_text","text","spoken_units",
                                    "duration_sec","sec_per_char","source","voice_id","speed","engine")}
    public.update(id=token,same_book=selected["book_id"]==book,exact_config=config is not None,
                  audio_url="/api/v1/reader/batch/quality-references/"+token+"/audio")
    return public


def preview_reference(lib,token):
    if not re.fullmatch(r"[0-9a-f]{32}",token):raise FileNotFoundError("试听样本不存在")
    with _REFERENCE_LOCK:row=_REFERENCES.get(token)
    if not row or time.monotonic()-row[0]>300:raise FileNotFoundError("试听样本已过期，请重新抽取")
    saved=row[1];book=saved["book_id"];variant=saved["variant_id"]
    meta=lib._read_book(book)
    if not meta:raise FileNotFoundError("书籍已变化")
    entry=lib.variant_entry(book,variant)
    with ExitStack() as stack:
        db=issues._db(stack,pool_corpus.root()/"pool.sqlite3","assets")
        if db is None:raise FileNotFoundError("语料不存在")
        now=_sample_at(lib,db,book,variant,meta,entry,saved["chapter"],saved["sentence_index"],saved["config"])
        if not now or any(now[k]!=saved[k] for k in ("asset","count","rate","owner","generation","position","raw_text","text")):
            raise FileNotFoundError("试听样本已变更，请重新抽取")
        snap=db.execute("""SELECT a.start,a.count,a.decoded_hash,p.count AS pack_count,p.rate,p.format,p.bytes,p.id,p.blob
                  FROM assets a JOIN packs p ON a.pack=p.id WHERE a.id=?""",(now["asset"],)).fetchone()
    if snap is None:raise FileNotFoundError("语料不存在")
    return issues._existing_asset_audio(snap)


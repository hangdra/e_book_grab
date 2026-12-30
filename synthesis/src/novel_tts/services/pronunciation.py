"""Phrase-specific, length-preserving changes for engine input only."""
import re
import json
import secrets
import time
import base64
import threading
import os
import multiprocessing
import shutil
import tempfile
from concurrent.futures import ThreadPoolExecutor,ProcessPoolExecutor
from . import library
from pathlib import Path
from functools import lru_cache
from dataclasses import replace
from types import SimpleNamespace
from . import quality_regen as regen, synth, identity
from contextlib import closing
from . import sense_check as sc, pool_corpus
from ..frontend.speech import _prepared_sentences

DEFAULTS = {
    "沐猴冠":"沐猴罐", "沐猴而冠":"沐猴而罐", "衣冠楚楚":"衣官楚楚",
    "冠绝":"罐绝", "尉迟":"玉迟",
    "宰相":"宰向",
    "游说":"游税",  "行伍":"航伍", "行家":"航家",
    "银行":"银航", "重逢":"虫逢", "重新":"虫新", "倔强":"倔酱",
}


@lru_cache(maxsize=1)
def external():
    return json.loads(Path(__file__).with_name("tts_polyphone.json").read_text("utf8"))


@lru_cache(maxsize=1)
def external_rules():
    return [(re.compile(r["from"]) if r.get("regex") else r["from"],
             re.sub(r"\$(\d+)",lambda m:"\\g<"+m[1]+">",r["to"]))
            for r in external()["DEFAULT_RULES"]]


_approved_lock=threading.Lock()


def approved_path(book):
    folder=library.locate(library.validate_id(book))
    if folder is None:
        raise ValueError("未找到所选书籍")
    return folder/"pronunciation-approved.json"


def approved(book):
    path=approved_path(book)
    return json.loads(path.read_text("utf8")) if path.exists() else []


def save_approved(lib,book,previous,items):
    allowed={r["from"] for r in external()["DEFAULT_RULES"]}
    items=list(dict.fromkeys(i.strip() for i in items if i.strip()))
    if len(items)>5000 or any(i not in allowed and not re.fullmatch(r"[一-鿿]{2,32}",i) for i in items):
        raise ValueError("合格项应为原词（2 至 32 个汉字）或已有外部规则，每行一条，最多 5000 条")
    with _approved_lock:
        if approved(book)!=previous:
            raise ValueError("其他页面已修改合格列表，请刷新后重试")
        lib._atomic_write_json(approved_path(book),items)
    return items


class Rewriter:
    def __init__(self,rules,book):
        self.rules=rules
        self.approved=set(approved(book)) if book else set()
        sources=[re.escape(i) for i in sorted(self.approved,key=len,reverse=True)
                 if re.fullmatch(r"[一-鿿]+",i)]
        sources.extend("(?:"+src.pattern+")" for src,_ in external_rules()
                       if not isinstance(src,str) and src.pattern in self.approved)
        self.protected=re.compile("|".join(sources)) if sources else None
        self.local=re.compile("|".join(sorted(rules,key=len,reverse=True)))
        self.lookup=re.compile("|".join(re.escape(k) if isinstance(k,str) else "(?:"+k.pattern+")"
                                        for k,_ in external_rules()))

    def search(self,text):
        return self.local.search(text) or self.lookup.search(text)

    def rewrite(self,text,hits=None):
        # Protect explicit local overrides from subsequent upstream rewrites.
        saved=[]
        def protect(m):
            if hits is not None:
                hits.add(m[0])
            saved.append(self.rules[m[0]])
            return chr(0xf0000+len(saved)-1)
        if any(0xf0000<=ord(c)<=0xffffd for c in text):
            raise ValueError("原文含特殊占位字符，请停用纠音后重试")
        def keep(m):
            saved.append(m[0])
            return chr(0xf0000+len(saved)-1)
        if self.protected:
            text=self.protected.sub(keep,text)
        out=self.local.sub(protect,text)
        if self.lookup.search(out):
            for source,target in external_rules():
                name=source if isinstance(source,str) else source.pattern
                if name in self.approved:
                    continue
                new=out.replace(source,target) if isinstance(source,str) else source.sub(target,out)
                if hits is not None and new!=out:
                    hits.add(name)
                out=new
        for i,value in enumerate(saved):
            out=out.replace(chr(0xf0000+i),value)
        return out


def compile_rules(rules,book=None):
    if not rules or len(rules)>500:
        raise ValueError("请提供 1 至 500 条纠音词组")
    for a,b in rules.items():
        if not (2<=len(a)<=32 and len(a)==len(b) and a!=b and
                re.fullmatch(r"[一-鿿]+",a+b)):
            raise ValueError("请使用等长、不同的汉字词组（2 至 32 字）")
        for x,y in zip(a,b):
            if x!=y and sc._reading(x).isdisjoint(sc._reading(y)):
                raise ValueError(f"{x} 与 {y} 没有同调读音")
    return Rewriter(rules,book)


def prepare(contexts,rules,stop):
    changes={}
    count=0
    for ctx in contexts:
        book=ctx["book_id"]
        pattern=compile_rules(rules,book)
        mapping=changes.setdefault(book,{})
        size=ctx["chunk_sentences"]
        for ch,k in ctx["tasks"]:
            if stop.is_set():
                return {},0
            lines=ctx["meta"]["chapters"][str(ch)]["sentences"][k*size:(k+1)*size]
            for raw in lines:
                if not pattern.search(raw):
                    continue
                prepared=_prepared_sentences([raw])
                if prepared:
                    text=prepared[0][1]
                    new=pattern.rewrite(text)
                    if new!=text:
                        mapping[text]=new
                        count+=1
    return changes,count


def verdict(original,target,heard):
    def letters(s):
        return "".join(c for c in s if c.isalnum())
    a,b,h=map(letters,(original,target,heard))
    if len(a)!=len(h) or len(a)!=len(b):
        return "无法对齐，待试听"
    ambiguous=False
    for x,y,z in zip(a,b,h):
        if x==y:
            continue
        allowed=sc._reading(x)&sc._reading(y)
        observed=sc._reading(z)
        if not observed&allowed:
            return "读音不符"
        if observed-allowed or len(allowed)!=1:
            ambiguous=True
    return "多音字待试听" if ambiguous else "目标读音匹配"


_candidates={}


def saved_path(path):
    return path.parent.parent/"pronunciation-confirmed"/path.name


def preserve_chapter(folder, chapter):
    """Keep only manual choices before chapter invalidation archives the old blocks."""
    for path in folder.glob(f"{chapter:06d}-*.json"):
        m=pool_corpus.read_manifest(path)
        if not pool_corpus.is_virtual(m) or m.get("pool_owner")!=pool_corpus.owner(path):
            continue
        dest=saved_path(path)
        chosen=[(s,p) for s,p in zip(m["segments"],m["pool"]["parts"],strict=True) if s.get("corrected")]
        if chosen:
            dest.parent.mkdir(parents=True,exist_ok=True)
            saved={k:m.get(k) for k in ("pool_owner","variant_id","sense_config")}
            saved["segments"]=[s for s,p in chosen]
            saved["choices"]=dict(sample_rate=m["pool"]["sample_rate"],gain=m["pool"]["gain"],
                                  parts=[p for s,p in chosen])
            library._atomic_write_json(dest,saved)
        elif dest.exists():
            library._atomic_write_json(dest,{})


def restore_choices(recipe, segments, prior, config):
    """Overlay verified occurrences after checkpoint validation, before publication."""
    from copy import deepcopy
    from .part_timing import replace_part
    if not prior or prior.get("sense_config")!=config or not config:
        return recipe
    old=prior.get("choices") or prior["pool"]
    if old["sample_rate"]!=recipe["sample_rate"]:return recipe
    def key(s):
        return tuple(s.get(k) for k in ("index","part_index","part_count","sentence_text","raw_text","kind"))
    choices={key(s):(s,p) for s,p in zip(prior["segments"],old["parts"],strict=True)
             if s.get("corrected") and s.get("sentence_text") and s.get("raw_text")}
    if not choices:return recipe
    merged=deepcopy(recipe)
    m=dict(pool=merged,segments=segments)
    for i,seg in enumerate(segments):
        if key(seg) not in choices:continue
        original,part=choices[key(seg)]
        replace_part(m,i,part["asset_id"],part["count"])
        merged["parts"][i]=dict(part,start=merged["parts"][i]["start"])
        seg.update(text=original["text"],n_text=original["n_text"],corrected=True,
                   pronunciation_review=original.get("pronunciation_review",""))
        merged["gain"]=min(merged["gain"],old["gain"])
    return merged


def retarget(t,text):
    plan=t["plan"]
    part=SimpleNamespace(text=text,kind=plan["kind"],emotion=plan["emotion"])
    base,spoken=synth.streaming_part_hashes(t["cp"]["config_key"],t["pos"]["raw_text"],part,t["ident"][1])
    t["key"]=synth.streaming_variant_key(base,plan["slot"])
    plan.update(text=text,reuse_key=synth.streaming_reuse_key(spoken,plan["slot"]))


def regenerate(lib,pool,row,candidate):
    if not lib.try_acquire_generation_slot():
        raise ValueError("合成服务正在工作，请等待任务完成")
    try:
        now=time.monotonic()
        for key in list(_candidates):
            if now-_candidates[key][0]>1800:
                del _candidates[key]
        if candidate:
            saved=_candidates.get(candidate)
            if not saved or saved[1]!=row:
                raise ValueError("候选已失效或原音发生变化，请重新生成")
            _,_,pcm,seed=saved
            req=dict(token=candidate,nonce=candidate,expected_asset=row["asset"],correction=row)
            regen._replace(lib,pool,req,pcm,seed,None)
            with closing(pool._checkpoint_connection()) as db:
                result=regen._regen(db,candidate)
                if result["state"]!="succeeded":
                    raise ValueError("未完成发布，请重新检查")
            del _candidates[candidate]
            return dict(updated=True,asset=result["result_asset"],text=row["target"])
        with lib._BOOK_REGISTRATION_LOCK,closing(pool._checkpoint_connection()) as db:
            t=regen.target(lib,row,db)
        text=row["target"]
        retarget(t,text)
        seed=secrets.randbits(32)
        def generate():
            engine,voice,speed,rate,params=regen._load_model(lib,t)
            results,_=synth._generate_isolated(engine,[(text,voice)],speed=speed,sample_rate=rate,
                sampling=replace(params,seed=seed),batch_size=1)
            _,pcm,error=results[0]
            if error:raise ValueError(str(error))
            return pcm,rate
        pcm,rate=lib._gpu_lifecycle.scoped(generate)()
        issue=regen.audio_check(pcm,rate,text)[1]
        if issue:raise ValueError("新音频质检未通过 · "+issue+"，原音未变")
        try:
            speech=sc.unavailable() or ("整句匹配" if sc.matches(text,sc.recognize(pcm,rate)) else "整句识别不符")
        except Exception as exc:
            speech="识别异常 · "+str(exc)[:120]
        key=secrets.token_hex(32)
        while len(_candidates)>=16:
            del _candidates[next(iter(_candidates))]
        _candidates[key]=(now,row,pcm,seed)
        return dict(candidate=key,seed=seed,text=text,speech=speech,
                    audio=base64.b64encode(sc.audio.to_wav_bytes(pcm,rate)).decode("ascii"))
    finally:
        lib.release_generation_slot()


def inspect(lib,book,voice,rules,position=None,listen=False,redo=False,candidate="",*,batch_target=None,pattern=None):
    lib.validate_id(book)
    lib.validate_variant(voice)
    meta=lib._read_book(book)
    entry=lib._load_voices(book,migrate=False)["voices"].get(voice)
    if not meta or not entry:
        raise ValueError("书籍或音色不存在")
    size=lib._entry_chunk_sentences(entry,meta)
    pattern=pattern or compile_rules(rules,book)
    rows=[]
    chapters=meta["chapters"]
    if position:
        key=str(position[0])
        if key not in chapters:raise ValueError("录音章节已变化，请重新检查")
        chapters={key:chapters[key]}
    for key,ch in chapters.items():
        ci=int(key)
        chunks={}
        indices=[position[1]] if position else range(len(ch["sentences"]))
        for idx in indices:
            if not 0<=idx<len(ch["sentences"]):continue
            line=ch["sentences"][idx]
            if not pattern.search(line):
                continue
            hits=set()
            whole=pattern.rewrite(line,hits)
            if whole==line:
                continue
            k=idx//size
            if k not in chunks:
                path=lib.chunk_manifest_path(book,voice,ci,k)
                m=pool_corpus.read_manifest(path)
                lines=ch["sentences"][k*size:(k+1)*size]
                chunks[k]=m if m and m.get("hash")==lib._hash_sentences(lines) and pool_corpus.is_virtual(m) and m["pool_owner"]==pool_corpus.owner(path) else None
            m=chunks[k]
            found=False
            segments=m["segments"] if m else []
            indices_in_chunk=[position[2]] if position else range(len(segments))
            for i in indices_in_chunk:
                if not 0<=i<len(segments):continue
                seg=segments[i]
                if seg["index"]!=idx:
                    continue
                raw=seg.get("raw_text") or (line if seg.get("part_count",1)==1 else "")
                if not pattern.search(raw):
                    continue
                target=pattern.rewrite(raw,hits)
                if target==raw:
                    continue
                found=True
                asset=m["pool"]["parts"][i]["asset_id"]
                pos=[ci,idx,i,asset]
                if position:
                    if pos!=position:
                        continue
                    pool=pool_corpus.get_pool()
                    if not pool:
                        raise ValueError("共享池不可用")
                    if redo:
                        cp=m.get("pending_checkpoint") or {}
                        if not cp.get("owner") or not cp.get("generation"):
                            raise ValueError("旧录音缺少合成断点，无法安全替换")
                        old=seg.get("n_text") or seg["text"]
                        # Preserve the input normalization used by the original frontend.
                        normalized=_prepared_sentences([target])
                        if not normalized or len(normalized[0][1])!=len(old):
                            raise ValueError("原音分片和替换文本无法对齐，保留原音")
                        detail=dict(book_id=book,variant_id=voice,book_revision=regen.review._revision(meta),
                                    chapter=ci,chapter_revision=identity.chapter_md5(ch["sentences"]),
                                    sentence_index=idx,text=old,config_key=m.get("sense_config"))
                        row=dict(detail=json.dumps(detail),part=seg["part_index"],sentence=idx%size,
                                 asset=asset,owner=cp["owner"],generation=cp["generation"],sense=True,
                                 target=normalized[0][1])
                        if batch_target is not None:
                            if target!=batch_target:
                                raise ValueError("目标已变化，请刷新清单")
                            return row,raw
                        result=regenerate(lib,pool,row,candidate)
                        if candidate:
                            result["position"]=[ci,idx,i,result["asset"]]
                        return result
                    with closing(pool._checkpoint_connection()) as db:
                        pcm,rate=pool._read_asset(db,asset,{},portable=True)
                    if listen:
                        return sc.audio.to_wav_bytes(pcm,rate)
                    heard=sc.recognize(pcm,rate)
                    return dict(heard=heard,result=verdict(raw,target,heard),
                                qc_issue=regen.audio_check(pcm,rate,seg.get("n_text") or seg["text"])[1])
                spoken=seg.get("n_text") or seg.get("text")
                normalized=_prepared_sentences([target]) if seg.get("corrected") else []
                review=seg.get("pronunciation_review","")
                confirmed=bool(normalized and normalized[0][1]==spoken and not review)
                rows.append(dict(ch=ci,index=idx,raw=raw,target=target,spoken=spoken,position=pos,
                                 confirmed=confirmed,review=review,hits=hits))
            if not found and not position:
                rows.append(dict(ch=ci,index=idx,raw=line,target=whole,hits=hits))
    if position:
        raise ValueError("录音或位置已变化，请重新检查")
    return dict(rows=rows)


_runs={}
_run_lock=threading.Condition()


def active_batch():
    with _run_lock:
        return {"job":next((job for job in reversed(_runs) if _runs[job]["running"]),None)}


def control_batch(job,action):
    with _run_lock:
        state=_runs[job]
        if not state["running"] or state["stopping"]:
            raise ValueError("本次任务已结束或正在停止")
        if action not in ("pause","resume","stop"):
            raise ValueError("未知操作")
        state.update(paused=action=="pause",stopping=action=="stop")
        _run_lock.notify_all()
        return batch_status(job)


def batch_status(job):
    with _run_lock:
        state=_runs[job]
        result={k:v for k,v in state.items() if k not in ("errors","updates","locations")}
        if not state["running"]:
            result["errors"]=dict(state["errors"])
            result["updates"]=dict(state["updates"])
            result["locations"]=state["locations"]
        return result


def start_batch(lib,req):
    batches=req if isinstance(req,list) else [req]
    total=sum(len(batch.items) for batch in batches)
    if not 1<=total<=100000 or len(batches)>1000:
        raise ValueError("请选择 1 至 100000 个句片，最多 1000 组书籍与音色")
    seen=set()
    for batch in batches:
        lib.validate_id(batch.book)
        lib.validate_variant(batch.voice)
        compile_rules(batch.rules,batch.book)
        for item in batch.items:
            key=(batch.book,batch.voice,*item[:3])
            if key in seen:raise ValueError("请勿重复提交同一录音")
            seen.add(key)
    pool=pool_corpus.get_pool()
    if not pool:raise ValueError("共享池不可用")
    if not lib.try_acquire_generation_slot():
        raise ValueError("合成服务正在工作，请等待任务完成")
    job=secrets.token_hex(16)
    state=dict(job=job,total=total,done=0,passed=0,failed=0,replaced=0,attempt=0,running=True,errors={},updates={},
               paused=False,stopping=False,stopped=False,locations={},targets=[(b.book,b.voice) for b in batches])
    def process():
        import sqlite3
        offset=0
        compatible={}
        for batch in batches:
            compatible.setdefault((batch.voice,batch.max_attempts),[]).append((offset,batch))
            offset+=len(batch.items)
        requests=[pair for group in compatible.values() for pair in group]
        # Keep the WAL open across per-record commits. No read snapshot or
        # writer transaction survives this SELECT, including while paused.
        with closing(sqlite3.connect(pool.db_path.as_uri()+"?mode=rw",uri=True)) as session:
            session.execute("SELECT 1 FROM sqlite_master LIMIT 1").fetchall()
            _run_batch(lib,pool,requests,state,max(batch.max_attempts for batch in batches))
    def worker():
        try:
            lib._gpu_lifecycle.scoped(process)()
        except Exception as exc:
            with _run_lock:state["error"]=str(exc)[:300]
        finally:
            lib.release_generation_slot()
            with _run_lock:
                state.update(running=False,paused=False,stopped=state["stopping"],stopping=False)
                start=0
                for offset,batch in enumerate(batches):
                    for index,item in enumerate(batch.items,start):
                        if index in state["errors"]:
                            state["locations"][index]=(offset,*item[:3])
                    start+=len(batch.items)
    try:
        with _run_lock:
            while len(_runs)>=8:del _runs[next(iter(_runs))]
            _runs[job]=state
        threading.Thread(target=worker,daemon=True,name="pronunciation-batch").start()
    except Exception:
        lib.release_generation_slot()
        with _run_lock:_runs.pop(job,None)
        raise
    return dict(job=job)


def _recognition_workers():
    # Reserve 3 GiB for inference, queued audio and the OS. Each private
    # int8 session gets a conservative 1 GiB allowance including scratch.
    available=synth.quality_pipeline._available_ram() or 0
    return max(1,min(6,(os.cpu_count() or 1)//3,available//(1024**3)-3))


def _decode_clip(local,clip):
    import numpy as np
    i,pcm,rate=clip
    try:
        if not hasattr(local,"model"):
            import sherpa_onnx
            folder=sc.model_dir()
            local.model=sherpa_onnx.OfflineRecognizer.from_sense_voice(
                model=str(folder/"model.int8.onnx"),tokens=str(folder/"tokens.txt"),
                language="zh",use_itn=True,num_threads=1,provider="cpu")
        stream=local.model.create_stream()
        stream.accept_waveform(int(rate),np.ascontiguousarray(pcm,dtype=np.float32))
        local.model.decode_stream(stream)
        return i,stream.result.text.strip()
    except Exception as exc:
        return i,exc


def _recognize_window(clips,workers,decoders,local,proceed):
    if workers==1 or len(clips)<8:
        return sc.recognize_many(clips)
    # Longest first. Keep each CPU worker fed until the bounded engine
    # window ends, without padding shorter recordings or reordering IDs.
    ordered=sorted(clips,key=lambda c:-len(c[1])/c[2])
    def decode(clip):
        if not proceed():return clip[0],None
        return _decode_clip(local,clip)
    results=dict(decoders.map(decode,ordered))
    failed=[clip for clip in ordered if isinstance(results[clip[0]],Exception)]
    if failed and proceed():
        results.update(sc.recognize_many(failed))
    return results


def _init_recognizer(workers,folder):
    global _decoder_threads,_decoder_local
    os.environ["SENSEVOICE_MODEL_DIR"]=folder
    _decoder_threads=ThreadPoolExecutor(workers,thread_name_prefix="sense-cpu")
    _decoder_local=threading.local()


def _read_clips(path,ids,rate):
    import numpy as np
    with open(path,"rb") as f:
        return [(i,np.load(f,allow_pickle=False),rate) for i in ids]


def _recognize_file(path,ids,rate,workers):
    clips=_read_clips(path,ids,rate)
    results=_recognize_window(clips,workers,_decoder_threads,_decoder_local,lambda:True)
    return {i:RuntimeError(str(v)) if isinstance(v,Exception) else v for i,v in results.items()}


def _run_batch(lib,pool,requests,state,limit):
    import numpy as np
    from itertools import islice
    def finish(index,error=None,update=None):
        with _run_lock:
            if error is not None:state["errors"][index]=str(error)[:300] or "合成失败"
            if update:state["updates"][index]=update
            if error is None or update:state["replaced"]+=1
            state["failed" if error is not None else "passed"]+=1
            state["done"]+=1

    size=max(1,synth.settings.batch_size)
    def proceed():
        with _run_lock:
            _run_lock.wait_for(lambda:not state["paused"] or state["stopping"])
            return not state["stopping"]

    unavailable=sc.unavailable()
    workers=_recognition_workers() if not unavailable and (sc.model_dir()/"model.int8.onnx").is_file() else 1
    separate=not unavailable and (sc.model_dir()/"model.int8.onnx").is_file()
    def room(size):
        return (state.get("queued_bytes",0)+size < 12*1024**3 and
                shutil.disk_usage(tempfile.gettempdir()).free > size+3*1024**3)
    def entries():
        for offset,req in requests:
            pattern=compile_rules(req.rules,req.book)
            for index,item in enumerate(req.items,offset):
                yield index,item,req,pattern

    def windows(jobs):
        groups={}
        for job in jobs:
            groups.setdefault(job[6],[]).append(job)
        for group in groups.values():
            if len(group)>size:
                order=synth._batch_order([j[1]["target"] for j in group])
                group=[group[i] for i in order]
            inputs=[(j[1]["target"],j[3]) for j in group]
            yield from regen._windows(group,group[0][4],inputs)

    def initial_windows():
        width=regen._window_size()
        source=entries()
        while chunk:=list(islice(source,width)):
            jobs=[]
            models={}
            with closing(pool._checkpoint_connection()) as db:
                for index,item,req,pattern in chunk:
                    if state["stopping"]:return
                    try:
                        row,raw=inspect(lib,req.book,req.voice,req.rules,list(item[:4]),redo=True,
                                        batch_target=item[4],pattern=pattern)
                        # The planner only reads. If a simultaneous publication
                        # moved refs, repeat against the committed manifest.
                        # _replace always revalidates under the writer lock.
                        try:
                            t=regen.target(lib,row,db)
                        except (ValueError,OSError,RuntimeError):
                            with lib._BOOK_REGISTRATION_LOCK:
                                t=regen.target(lib,row,db)
                        retarget(t,row["target"])
                        model_key=(req.book,req.voice,t["cp"]["config_key"],t["cp"]["rate"],t["plan"]["emotion"])
                        if model_key not in models:models[model_key]=regen._load_model(lib,t)
                        engine,voice,speed,rate,params=models[model_key]
                        key=(engine.name,t["cp"]["config_key"],speed,rate)
                        gain=float(t["published"]["manifest"]["pool"]["gain"])
                        jobs.append((index,row,raw,voice,engine,params,key,item[4],req.max_attempts,
                                     regen.replacement_spec(t),gain))
                    except Exception as exc:
                        finish(index,exc)
            yield from windows(jobs)

    def reservation(window):
        pending,inputs=window
        engine,_,speed,rate=pending[0][6]
        # PCM, quantized checkpoint and encoded output may coexist.
        return 2*synth.quality_pipeline.raw_window_reservation(inputs,rate,speed,engine)

    def generate(window):
        pending,inputs=window
        if not proceed():return [],{},0,None,attempt,True
        engine,params,(_,_,speed,rate)=pending[0][4:7]
        seed=secrets.randbits(32)
        with _run_lock:
            state.update(attempt=attempt,batch_size=size,window=len(inputs))
        started=time.monotonic()
        try:
            results,_=regen._generate_window(engine,inputs,speed=speed,sample_rate=rate,
                sampling=replace(params,seed=seed),batch_size=size,should_stop=lambda:state["stopping"])
            outputs={i:(pcm,error) for i,pcm,error in results}
        except Exception as exc:
            outputs={i:(None,exc) for i in range(len(pending))}
            return pending,outputs,rate,seed,attempt,True
        with _run_lock:
            state["generated"]=state.get("generated",0)+len(outputs)
            state["engine_seconds"]=state.get("engine_seconds",0)+time.monotonic()-started
        ids=[i for i,(pcm,error) in outputs.items() if error is None and pcm is not None
             and np.size(pcm)>0 and np.isfinite(pcm).all()]
        if not ids or not room(sum(outputs[i][0].nbytes+256 for i in ids)):
            return pending,outputs,rate,seed,attempt,False
        file=tempfile.NamedTemporaryFile(prefix="tts-correction-",delete_on_close=False)
        try:
            for i in ids:np.save(file,outputs[i][0],allow_pickle=False)
            file.flush()
        except Exception:
            with file:pass
            raise
        n=file.tell()
        with _run_lock:
            state["queued_bytes"]=state.get("queued_bytes",0)+n
            state["queued_clips"]=state.get("queued_clips",0)+len(ids)
        return pending,{i:v for i,v in outputs.items() if i not in ids},rate,seed,attempt,False,(file,ids,n)

    def check(pending,outputs,rate,seed,attempt,engine_failed,spooled=None):
        recognized=None
        if spooled:
            file,ids,n=spooled
            try:
                with file:
                    if not proceed():return [],seed
                    if separate:
                        started=time.monotonic()
                        recognized=process.submit(_recognize_file,file.name,ids,rate,workers).result()
                        with _run_lock:
                            elapsed=time.monotonic()-started
                            state["asr_seconds"]=state.get("asr_seconds",0)+elapsed
                            state["check_seconds"]=state.get("check_seconds",0)+elapsed
                    outputs.update((i,(pcm,None)) for i,pcm,_ in _read_clips(file.name,ids,rate))
            finally:
                with _run_lock:
                    state["queued_bytes"]-=n
                    state["queued_clips"]-=len(ids)
        if state["stopping"] or not pending:return [],seed
        started=time.monotonic()
        valid={i for i,(pcm,error) in outputs.items()
               if error is None and pcm is not None and np.size(pcm)>0 and np.isfinite(pcm).all()}
        reports,heard_by_id,issues=regen._check_window(
            ((i,outputs[i][0],rate,pending[i][1]["target"],not unavailable) for i in sorted(valid)),
            recognizer=(lambda clips:recognized) if recognized is not None else None)
        with _run_lock:
            state["checked"]=state.get("checked",0)+len(valid)
        retry=[];publish=[]
        for i,j in enumerate(pending):
            if not proceed():break
            index,row,raw=j[:3]
            try:
                pcm,error=outputs.get(i,(None,"引擎未返回音频"))
                text=row["target"]
                usable=i in valid
                reason="" if usable else (str(error or "") or "引擎未返回有效音频")
                if usable:
                    if isinstance(reports.get(i),Exception):raise reports[i]
                    reason=unavailable
                    if not unavailable:
                        try:
                            heard=heard_by_id[i]
                            if isinstance(heard,Exception):raise heard
                            check=verdict(raw,j[7],heard)
                            if check!="目标读音匹配" or not sc.matches(text,heard):
                                reason=("整句识别不符" if check=="目标读音匹配" else check)+" · 识别："+heard
                        except Exception as exc:
                            reason="识别异常："+str(exc)
                    if reason or i in issues:
                        reason="音频质检 · "+issues.get(i,"通过")+" · "+(reason or "读音匹配")
                if reason:
                    if not engine_failed and attempt<j[8]:
                        retry.append(j)
                        continue
                    if not usable:
                        finish(index,f"未替换 · 已尝试 {attempt} 次 · {reason}")
                        continue
                    reason=f"已替换，待复核 · 已尝试 {attempt} 次 · {reason}"[:300]
                publish.append((j,pcm,reason))
            except Exception as exc:
                finish(index,exc)
        retry_queue.extend(retry)
        with _run_lock:
            state["check_seconds"]=state.get("check_seconds",0)+time.monotonic()-started
        return publish,seed

    def postprocess(publish,seed):
        started=time.monotonic()
        ready=[]
        for start in range(0,len(publish),8):
            if not proceed():break
            group=publish[start:start+8]
            specs=[dict(j[9],pcm=regen.replacement_pcm(pcm,j[10]),seed=seed) for j,pcm,_ in group]
            prepared,errors=pool._prepare_checkpoint_batch(specs)
            for i,(j,pcm,reason) in enumerate(group):
                if errors[i] is not None:finish(j[0],errors[i])
                else:ready.append((j,pcm,reason,prepared[i]))
        with _run_lock:
            state["encode_seconds"]=state.get("encode_seconds",0)+time.monotonic()-started
        started=time.monotonic()
        for j,pcm,reason,prepared in ready:
            if not proceed():break
            index,row=j[:2]
            text=row["target"]
            try:
                token=secrets.token_hex(32)
                asset=regen._replace(lib,pool,dict(token=token,nonce=token,expected_asset=row["asset"],
                                             correction=row,pronunciation_review=reason,
                                             encoded=(j[9],j[10],prepared)),pcm,seed,None)
                if not asset:raise ValueError("发布未确认，请刷新清单")
                if reason:
                    finish(index,reason,dict(asset=asset,spoken=text))
                else:finish(index)
            except Exception as exc:
                finish(index,exc)
        with _run_lock:
            state["publish_seconds"]=state.get("publish_seconds",0)+time.monotonic()-started
        return []

    attempt=1
    retry_queue=[]
    def next_round():
        nonlocal attempt,retry_queue
        if not retry_queue or attempt>=limit or state["stopping"]:return ()
        attempt+=1
        jobs,retry_queue=retry_queue,[]
        return windows(jobs)

    with ProcessPoolExecutor(1,mp_context=multiprocessing.get_context("spawn"),
            initializer=_init_recognizer,initargs=(workers,str(sc.model_dir()))) as process:
        with _run_lock:state["asr_workers"]=workers
        regen._pipeline(initial_windows(),generate,postprocess,check=check,reservation=reservation,
                        stop=lambda:state["stopping"],next_round=next_round,disk_room=room)

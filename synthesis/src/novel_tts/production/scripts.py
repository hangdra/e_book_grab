"""Private script jobs. A line index is stable within one immutable manuscript."""
from contextlib import ExitStack
import json
from collections import deque
import secrets
import hashlib
import tempfile
import wave

from fastapi import HTTPException
import numpy as np

from ..services import quality
from .clone_prompt import ClonePrompt
from . import parent_sentences
from . import casting, corpus, evaluate, pipeline, selection, speaker, store, workflow


sentence_parts = pipeline.sentence_parts


def split(text):
    return pipeline.prepare(text,pipeline.Plan())[0]


def binding(db,pid):
    row = db.execute("SELECT pack FROM script_bindings WHERE project=?", (pid,)).fetchone()
    return row[0] if row else None


def resolve(db,owner,pack):
    row = store.require(db.execute("""SELECT p.project,s.original,s.config FROM voice_packs p
        JOIN projects j ON j.id=p.project JOIN voice_trials t ON t.project=j.id AND t.id=p.trial
        JOIN voice_samples s ON s.id=p.sample AND t.id=s.trial
        JOIN rounds r ON r.id=t.id AND r.project=j.id
        JOIN ballots b ON b.round_id=r.id AND b.token=r.chosen AND b.asset=s.id
        WHERE j.owner=? AND p.id=?""",(owner,pack)).fetchone())
    snap = json.loads(row["config"])
    recipe = snap["recipe"]
    if not recipe.get("voice"):
        source = recipe["source"]
        valid = db.execute("""SELECT 1 FROM takes t JOIN uploads u ON u.asset=t.source
            JOIN assets a ON a.id=t.source AND a.project=t.project
            WHERE t.project=? AND t.source=? AND t.confirmed=1 AND u.authorized=1""",
            (row["project"],source)).fetchone()
        if not valid or not row["original"] or not snap["reference"].get("transcript"):
            raise HTTPException(409,"来源录音已失效，请重新确认或更换声音包")
    snap["pack_project"] = row["project"]
    return snap,row["original"]


def get(db,pid,sid):
    row = dict(store.require(db.execute("SELECT * FROM scripts WHERE id=? AND project=?",(sid,pid)).fetchone()))
    if row["status"] in ("running","pausing") and row["instance"]!=store.INSTANCE:
        row.update(status="interrupted",error="任务中断，可继续未完成遍次")
    for key in ("config","lines"):
        row[key] = json.loads(row[key])
    for line in row["lines"]:
        line["options"] = []
    pending = 0
    row["scheduled"] = []
    for key,index,slot,seed,report,previous,attempt,stored in db.execute(
            """SELECT r.id,line,slot,seed,report,previous,attempt,checkpoint IS NOT NULL
            FROM readings r LEFT JOIN reading_steps a ON a.id=r.id
            WHERE script=? ORDER BY line,slot""",(sid,)):
        meta = dict(id=key,slot=slot,seed=seed,previous=previous,attempt=attempt or 1)
        if report is None:
            pending += 1
            row["scheduled"].append(dict(meta,line=index,stored=bool(stored)))
        else:
            row["lines"][index]["options"].append(dict(json.loads(report),**meta))
    row["pending"] = pending
    row.pop("instance")
    parent_sentences.attach(db,row)
    row["summary"] = pipeline.outcome(row)
    row["edition"] = row["config"].get("edition",row["revision"])
    cut = db.execute("""SELECT asset FROM script_cuts c JOIN assets a ON c.asset=a.id
        WHERE c.script=? AND c.revision=? AND a.project=?""",(sid,row["edition"],pid)).fetchone()
    row["cut"] = cut[0] if cut else None
    row["history"] = [dict(r) for r in db.execute("""SELECT revision,asset FROM script_cuts c
        JOIN assets a ON c.asset=a.id WHERE c.script=? AND a.project=? AND c.revision<>?
        ORDER BY c.revision DESC""",(sid,pid,row["edition"]))]
    return row


def allocate(db,sid,index,count,previous=None,attempt=1):
    seeds = {r[0] for r in db.execute("SELECT seed FROM readings WHERE script=? AND line=?",(sid,index))}
    for _ in range(count):
        seed = secrets.randbelow(2**31)
        while seed in seeds:
            seed = secrets.randbelow(2**31)
        seeds.add(seed)
        key = store.uid()
        db.execute("INSERT INTO readings VALUES(?,?,?,?,?,NULL,NULL)",(key,sid,index,len(seeds),seed))
        db.execute("INSERT INTO reading_steps VALUES(?,?,?,NULL,'[]')",(key,previous,attempt))
    return key,seed


def save_choices(db,job,only=None,*,preserve=False):
    previous = json.loads(db.execute("SELECT lines FROM scripts WHERE id=?",(job["id"],)).fetchone()[0])
    lines = job["lines"]
    config = job["config"]
    scope = parent_sentences.siblings(job,only) if only is not None else range(len(lines))
    constrained = [dict(line,locked=True) if only is not None and (i not in scope or (preserve and line["selected"])) else line
                   for i,line in enumerate(lines)]
    auto = config.get("plan",{}).get("auto_select",True)
    choices = parent_sentences.choose(job,constrained,auto and config["speaker"],auto and config["continuity"])
    config.pop("retry_parent",None)
    for i,(line,(key,cost)) in enumerate(zip(lines,choices)):
        line.pop("options")
        if not constrained[i]["locked"] and i in scope:
            line["selected"] = key
        line["cost"] = cost
    if any(a["selected"]!=b["selected"] for a,b in zip(previous,lines)):
        config["edition"] = job["revision"]+1
    db.execute("""UPDATE scripts SET lines=?,config=?,revision=revision+1,status='ready',error=NULL WHERE id=?""",
               (json.dumps(lines),json.dumps(config),job["id"]))


def check(wav,line,report,embed,vector,order):
    rate,x = workflow.decode(wav)
    for node in order:
        if node=="warmth":
            continue
        report["stage"] = node
        report["steps"].append(node)
        if node=="quality":
            qc = quality.check_audio(x,rate,line["expected"],check_edges=False)
            report["issues"] = qc.issues
            if not qc.ok:
                raise ValueError("音频需复核 · "+", ".join(qc.issues))
        elif node=="verify":
            result = evaluate.transcribe(x,rate,line["expected"])
            report.update(heard=result["heard"],verdict=result["verdict"],differences=result.get("differences",[]))
            if result["verdict"]=="读法一致" and line.get("corrected"):
                from ..services.pronunciation import verdict
                check_word = verdict(line["text"],line["expected"],result["heard"])
                report["pronunciation"] = check_word
                if check_word!="目标读音匹配":
                    report["verdict"] = check_word
                    if check_word=="读音不符":
                        raise ValueError(check_word)
                    report.update(review=True,unverified=True)
            if result["verdict"]!="读法一致":
                raise ValueError(result["verdict"])
        elif node=="continuity":
            report.update(selection.features(rate,x,line["expected"]))
        elif node=="speaker":
            try:
                if vector is None:
                    raise ValueError
                speaker.validate_clip(rate,x)
                report["cosine"] = speaker.score(embed,vector,rate,x)["cosine"]
            except Exception:
                report.update(error="声纹不可评，请手选或重新检查",review=True)
    report["ok"] = True


def evaluate_attempt(wav,meta,line,order,gain,embed,vector):
    report = dict(meta,ok=False,audio=True,steps=["synthesize","archive"],stage="quality")
    if "verify" not in order:
        report.update(unverified=True,verdict="未自动核对，选用前请听认")
    try:
        check(wav,line,report,embed,vector,order)
    except Exception as exc:
        report["error"] = str(exc) if isinstance(exc,ValueError) else "检查异常，请复核"
        report["retryable"] = bool(report.get("issues") or
                                    (report["stage"]=="verify" and report.get("heard")))
    if gain and "warmth" in order:
        report["steps"].append("warmth")
        try:
            wav,_ = workflow.process(wav,["warmth"],{"warmth":{"gain":gain}})
        except Exception:
            report["warning"] = "试听暖声失败，已回退到干声"
    if report["ok"]:
        report["stage"] = "speaker" if report.get("review") else "done"
    return wav,report


def guard_slot(db,pid,sid,owner,pack):
    if db.execute("SELECT status FROM scripts WHERE id=?",(sid,)).fetchone()[0]=="pausing":
        raise ValueError("已暂停")
    if binding(db,pid)!=pack:
        raise ValueError("绑定已撤销")
    resolve(db,owner,pack)


def finish(db,pid,sid):
    job = get(db,pid,sid)
    if job["pending"]:
        raise ValueError("仍有未完成遍次，请继续")
    save_choices(db,job,job["config"].get("only"),preserve=True)
    if job["config"].get("plan",{}).get("auto_cut"):
        current = get(db,pid,sid)
        if current["summary"]["state"]=="complete":
            try:
                dry_cut(db,current)
            except HTTPException as exc:
                db.execute("UPDATE scripts SET error=? WHERE id=?",("干声交接未完成 · "+exc.detail,sid))


def run_slots(pid,sid,owner,stack):
    with store.database() as db:
        job = get(db,pid,sid)
        if job["status"]=="pausing":
            raise ValueError("已暂停")
        snap,ref = resolve(db,owner,job["pack"])
    config = job["config"]
    if config.get("version",1) not in (1,pipeline.VERSION):
        raise ValueError("管道版本不兼容，请保留旧结果并新建任务")
    plan = pipeline.Plan(**config.get("plan",{}))
    pipeline.validate(plan)
    order = [k for k in plan.after if config.get(k,True)]
    recipe = snap["recipe"]
    voice = recipe.get("voice")
    prompt = None if voice else ClonePrompt(snap["pack_project"],recipe["source"])
    stamp = None
    digest = snap["metrics"].get("model_sha256")
    embed = vector = None
    if "speaker" in order:
        try:
            embed = stack.enter_context(speaker.encoder())
            vector = embed(*workflow.decode(ref))
        except Exception:
            vector = None
    pending = deque(job["scheduled"])
    consecutive_errors = 0
    while pending:
        slot = pending.popleft()
        key,index = slot["id"],slot["line"]
        line = job["lines"][index]
        with store.database() as db:
            guard_slot(db,pid,sid,owner,job["pack"])
            if slot["stored"]:
                wav,meta = corpus.dry(db,key)
                if meta["model"]!=digest:
                    raise ValueError("语料与声音包的模型摘要不一致")
        if not slot["stored"]:
            if stamp is None:
                stamp = casting.identity(bool(voice))
                root = casting.engine.custom_model_dir() if voice else casting.engine.base_model_dir()
                if not digest or digest!=casting.digest(root,json.dumps(stamp,sort_keys=True)):
                    raise ValueError("模型摘要缺失或不匹配，旧录音仍可回听")
            settings = dict(snap["settings"],text=line["expected"],seed=slot["seed"])
            try:
                wav,metrics,raw = casting.synthesize(ref,snap["reference"].get("transcript"),
                                                    settings,stamp,lambda:False,voice,prompt_cache=prompt)
            except InterruptedError:
                raise ValueError("推理已中断，保留未完成遍次") from None
            except Exception as exc:
                if str(exc)=="model_changed" or isinstance(exc,(MemoryError,OSError)) or "out of memory" in str(exc).lower():
                    raise ValueError("模型变化或系统资源不足，恢复环境后续跑") from None
                wav = None
                report = dict(ok=False,audio=False,steps=["synthesize"],stage="synthesize",
                              error=str(exc) if isinstance(exc,ValueError) else "合成异常",retryable=True)
            else:
                meta = corpus.archive(key,wav,metrics,raw,digest,prompt)
        if wav:
            wav,report = evaluate_attempt(wav,meta,line,order,recipe["gain"],embed,vector)
        fault = not wav or (report["stage"]=="verify" and not report.get("heard") and not report["ok"])
        consecutive_errors = consecutive_errors+1 if fault else 0
        with store.database() as db:
            if report["ok"] and db.execute("""SELECT 1 FROM readings WHERE script=? AND line=?
                    AND json_extract(report,'$.digest')=? AND json_extract(report,'$.ok')=1""",
                    (sid,index,report["digest"])).fetchone():
                report.update(ok=False,error="重复波形",stage="duplicate",retryable=True)
            corpus.save_report(db,key,wav,report)
            retry = report.get("retryable") and slot["attempt"]<=plan.retries and not config.get("rechecking")
            if retry:
                next_id,seed = allocate(db,sid,index,1,key,slot["attempt"]+1)
                pending.appendleft(dict(id=next_id,line=index,seed=seed,stored=False,attempt=slot["attempt"]+1))
        if consecutive_errors>=3 and pending:
            raise ValueError("连续三遍合成或识别无结果，已暂停，请检查模型或先复核输入")
        if not retry and not report["ok"] and plan.failure=="stop" and pending:
            raise ValueError(f"第 {index+1} 句未通过，已保留记录。继续将处理剩余遍次")
    if config.get("whole_sentences"):
        with store.database() as db:
            current = get(db,pid,sid)
        parent_sentences.verify(current,lambda db:guard_slot(db,pid,sid,owner,job["pack"]))
    with store.database() as db:
        finish(db,pid,sid)


def execute(pid,sid,owner):
    with store.CPU, ExitStack() as stack:
        try:
            run_slots(pid,sid,owner,stack)
        except Exception as exc:
            message = exc.detail if isinstance(exc,HTTPException) else (
                str(exc) if isinstance(exc,ValueError) else "生产中断，请检查模型与本机环境")
            with store.database() as db:
                db.execute("UPDATE scripts SET status='interrupted',error=? WHERE id=?",(message,sid))


def dry_cut(db,job):
    sid,revision = job["id"],job["edition"]
    if not all(l["selected"] for l in job["lines"]):
        raise HTTPException(409,"请先选齐每句")
    parent_sentences.assert_complete(job)
    old = db.execute("""SELECT asset FROM script_cuts c JOIN assets a ON c.asset=a.id
                        WHERE c.script=? AND c.revision=? AND a.project=?""",
                     (sid,revision,job["project"])).fetchone()
    if old:
        return old[0]
    choices = []
    peak = 0.
    rate = total = 0
    for index,line in enumerate(job["lines"]):
        row = db.execute("""SELECT p.rate,p.raw,r.report FROM readings r JOIN reading_pcm p ON r.id=p.id
            WHERE r.script=? AND r.line=? AND r.id=? AND json_extract(r.report,'$.ok')=1""",
            (sid,index,line["selected"])).fetchone()
        if not row or (rate and rate!=row["rate"]):
            raise HTTPException(422,"缺少浮点干声或采样率不一致")
        report = json.loads(row["report"])
        if report.get("pcm_sha256") and corpus.digest(row["raw"])!=report["pcm_sha256"]:
            raise HTTPException(409,"干声摘要不符，请重新补配")
        if report.get("unverified") and not report.get("approval"):
            raise HTTPException(409,"未核对的切片须先听认并签注")
        rate = row["rate"]
        samples = np.frombuffer(row["raw"],dtype="<f4")
        if not len(samples) or not np.isfinite(samples).all():
            raise HTTPException(409,"干声数据无效")
        peak = max(peak,float(abs(samples).max()))
        gap = round(rate*pipeline.pause(line,index)) if job["config"].get("version",1)>=2 else (
            round(rate*(.65 if line["break_before"] else .32)) if index else 0)
        total += gap
        member = next(o for o in line["options"] if o["id"]==line["selected"])
        choices.append(dict(id=line["selected"],start=total,length=len(samples),gap=gap,
                            paragraph=line.get("paragraph"),parent=line.get("parent"),fragment=line.get("fragment"),
                            sentence_check=member.get("whole"),pass_number=member.get("pass_number"),
                            digest=corpus.digest(row["raw"]),text=line["text"]))
        total += len(samples)

    def blocks():
        scale = max(1.,peak/.999)
        for part in choices:
            yield np.zeros(part["gap"],dtype="<f4")
            raw = db.execute("SELECT raw FROM reading_pcm WHERE id=?",(part["id"],)).fetchone()[0]
            x = np.frombuffer(raw,dtype="<f4")
            for start in range(0,len(x),rate*10):
                yield x[start:start+rate*10]/scale

    aid = write_track(db,job["project"],rate,blocks(),expected=total)
    db.execute("INSERT OR REPLACE INTO script_cuts VALUES(?,?,?,?)",(sid,revision,aid,json.dumps(choices)))
    return aid


def write_track(db,pid,rate,blocks,*,expected=None,parent=None):
    """Finalize WAV before publishing. The enclosing transaction owns the asset."""
    with tempfile.SpooledTemporaryFile(max_size=4*1024**2) as stream:
        samples = 0
        with wave.open(stream,"wb") as w:
            w.setparams((1,2,rate,0,"NONE",""))
            for block in blocks:
                if block.ndim!=1 or not np.isfinite(block).all():
                    raise HTTPException(422,"处理结果无效")
                w.writeframesraw(np.rint(block*32768).clip(-32768,32767).astype("<i2").tobytes())
                samples += len(block)
        size = stream.tell()
        if not samples or size!=44+samples*2 or (expected is not None and expected!=samples):
            raise HTTPException(409,"成片采样长度不符")
        stream.seek(0)
        aid = store.uid()
        digest = hashlib.sha256()
        row = db.execute("INSERT INTO assets VALUES(?,?,?,?,?,?,zeroblob(?))",
                         (aid,pid,parent,"",rate,samples,size))
        with db.blobopen("assets","wav",row.lastrowid) as out:
            while chunk:=stream.read(1024**2):
                out.write(chunk)
                digest.update(chunk)
            if out.tell()!=size:
                raise HTTPException(409,"成片写入不完整")
            out.seek(0)
            check = hashlib.sha256()
            while chunk:=out.read(1024**2):
                check.update(chunk)
            if check.digest()!=digest.digest():
                raise HTTPException(409,"成片摘要不符")
        db.execute("UPDATE assets SET digest=? WHERE id=?",(digest.hexdigest(),aid))
        return aid

"""Short WAVs are immutable SQLite blobs. Each completed clip is a checkpoint."""
import hashlib
import json
import sqlite3
import threading
import uuid
from contextlib import ExitStack, contextmanager
import time

from fastapi import HTTPException

from ..platform import paths
from . import prompts, speaker, workflow

INSTANCE = uuid.uuid4().hex
CPU = threading.Lock()


def uid():
    return uuid.uuid4().hex


@contextmanager
def database():
    root = paths.data_dir() / "production"
    root.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(root / "studio.sqlite3", timeout=10)
    db.row_factory = sqlite3.Row
    try:
        with db:
            db.execute("BEGIN IMMEDIATE")
            version = db.execute("pragma user_version").fetchone()[0]
            if version > 2:
                raise HTTPException(409, "工作室数据版本过高")
            if not version:
                db.execute("CREATE TABLE projects(id PRIMARY KEY, owner, name, revision, adopted)")
                db.execute("CREATE TABLE workflows(project, revision, config, PRIMARY KEY(project,revision))")
                db.execute("CREATE TABLE assets(id PRIMARY KEY, project, parent, digest, rate, samples, wav BLOB)")
                db.execute("CREATE TABLE uploads(asset PRIMARY KEY, device, purpose, authorized)")
                db.execute("""CREATE TABLE runs(id PRIMARY KEY, project, request_id, request, snapshot,
                           status, instance, UNIQUE(project,request_id))""")
                db.execute("CREATE TABLE results(run, source, output, metrics, PRIMARY KEY(run,source))")
                db.execute("CREATE TABLE edits(project, revision, run, PRIMARY KEY(project,revision))")
                db.execute("CREATE TABLE prompt_sets(project PRIMARY KEY, version)")
                db.execute("CREATE TABLE takes(project, slot, run UNIQUE, source UNIQUE, confirmed DEFAULT 0)")
                db.execute("CREATE TABLE corrections(run, revision, transcript, reason, PRIMARY KEY(run,revision))")
            if version < 2:
                db.execute("CREATE TABLE rounds(id PRIMARY KEY, project, chosen)")
                db.execute("""CREATE TABLE ballots(round_id, position, token UNIQUE, asset, preview BLOB,
                           loudness, peak, similarity, naturalness, PRIMARY KEY(round_id,position))""")
                db.execute("CREATE TABLE clone_pcm(asset PRIMARY KEY, pcm BLOB, digest)")
                db.execute("CREATE TABLE run_errors(run PRIMARY KEY, code)")
                db.execute("""CREATE TABLE reviews(project,revision,source,action,run,transcript,reason,
                           PRIMARY KEY(project,revision))""")
                db.execute("CREATE INDEX reviews_source ON reviews(project,source,revision)")
                db.execute("pragma user_version=2")
            db.execute("""CREATE TABLE IF NOT EXISTS take_clips(
                source PRIMARY KEY, info, wav BLOB)""")
            db.execute("""CREATE TABLE IF NOT EXISTS trial_marks(
                round_id TEXT NOT NULL, token TEXT NOT NULL, mark TEXT NOT NULL,
                PRIMARY KEY(round_id,token))""")
            db.execute("""CREATE TABLE IF NOT EXISTS clone_prompts(
                project TEXT NOT NULL, source TEXT NOT NULL, cache_key TEXT NOT NULL,
                metadata TEXT NOT NULL, payload BLOB NOT NULL, checksum TEXT NOT NULL,
                PRIMARY KEY(project,source,cache_key))""")
            db.execute("""CREATE TABLE IF NOT EXISTS voice_trials(
                id PRIMARY KEY, project, instance, status, script, recipes, error)""")
            db.execute("""CREATE TABLE IF NOT EXISTS voice_samples(
                id PRIMARY KEY, trial, position, config, original BLOB, wav BLOB, pcm BLOB,
                UNIQUE(trial,position))""")
            db.execute("""CREATE TABLE IF NOT EXISTS voice_packs(
                id PRIMARY KEY, project, name, trial, sample UNIQUE)""")
            db.execute("""CREATE TABLE IF NOT EXISTS voice_names(
                project, voice, name, PRIMARY KEY(project,voice))""")
            db.execute("CREATE TABLE IF NOT EXISTS hidden_voices(project,voice,PRIMARY KEY(project,voice))")
            db.execute("CREATE TABLE IF NOT EXISTS script_bindings(project PRIMARY KEY, pack)")
            db.execute("""CREATE TABLE IF NOT EXISTS scripts(
                id PRIMARY KEY, project, pack, config, lines, status, instance, revision, error)""")
            db.execute("""CREATE TABLE IF NOT EXISTS readings(
                id PRIMARY KEY, script, line, slot, seed, report, wav BLOB,
                UNIQUE(script,line,slot), UNIQUE(script,line,seed))""")
            db.execute("CREATE TABLE IF NOT EXISTS reading_pcm(id PRIMARY KEY, rate, raw BLOB)")
            db.execute("""CREATE TABLE IF NOT EXISTS script_plans(
                script PRIMARY KEY, source, trace, signature, request_id, request_hash, project,
                UNIQUE(project,request_id))""")
            db.execute("""CREATE TABLE IF NOT EXISTS reading_steps(
                id PRIMARY KEY, previous, attempt, checkpoint, history)""")
            db.execute("""CREATE TABLE IF NOT EXISTS sentence_checks(
                id PRIMARY KEY, script, report, history)""")
            db.execute("CREATE INDEX IF NOT EXISTS sentence_script ON sentence_checks(script)")
            db.execute("""CREATE TABLE IF NOT EXISTS script_cuts(
                script, revision, asset UNIQUE, choices, PRIMARY KEY(script,revision))""")
            yield db
    finally:
        db.close()


def require(row):
    if row is None:
        raise HTTPException(404, "找不到对应记录")
    return row


def project(db, pid, owner):
    return require(db.execute("""SELECT p.*, w.config FROM projects p JOIN workflows w
        ON w.project=p.id WHERE p.id=? AND owner=? ORDER BY w.revision DESC LIMIT 1""",
                              (pid, owner)).fetchone())


def check_revision(p, revision):
    if p["revision"] != revision:
        raise HTTPException(409, "项目已更新，请刷新后再操作")


def save(db, pid, data, rate, samples, parent=None):
    aid = uid()
    db.execute("INSERT INTO assets VALUES(?,?,?,?,?,?,?)",
               (aid, pid, parent, hashlib.sha256(data).hexdigest(), rate, samples, data))
    return aid


def asset(db, pid, aid):
    row = require(db.execute("SELECT * FROM assets WHERE id=? AND project=?", (aid, pid)).fetchone())
    if hashlib.sha256(row["wav"]).hexdigest() != row["digest"]:
        raise HTTPException(409, "素材校验失败")
    return row


def derived(db, pid, aid, step):
    return db.execute("""SELECT r.id FROM results x JOIN runs r ON x.run=r.id
        WHERE r.project=? AND x.output=? AND x.source!=x.output AND r.status='succeeded'
        AND json_extract(r.snapshot,'$.steps[0]')=?""", (pid, aid, step)).fetchone()


def is_capture(db, pid, a):
    if a["parent"]:
        return bool(derived(db, pid, a["id"], "dereverb"))
    return bool(db.execute("SELECT 1 FROM uploads WHERE asset=? AND authorized=1 AND purpose!='room'",
                           (a["id"],)).fetchone())


def blocked(db, pid, aid):
    return db.execute("""SELECT 1 FROM reviews v JOIN assets a ON a.id=v.source
        WHERE v.project=? AND v.action='mark_echo'
        AND a.digest=(SELECT digest FROM assets WHERE id=? AND project=?)""", (pid,aid,pid)).fetchone()


def references(db, pid):
    rows = db.execute("""SELECT v.*,x.output FROM reviews v JOIN results x ON x.run=v.run
        WHERE v.project=? AND v.action='set_reference' ORDER BY v.revision DESC""", (pid,))
    result = {}
    for row in rows:
        if row["run"] not in result and not blocked(db,pid,row["source"]):
            result[row["run"]] = dict(row)
    return result


def review(db, pid, body, run):
    if run["status"] != "succeeded" or len(run["results"]) != 1:
        raise HTTPException(409, "请先完成单条检查")
    step = run["snapshot"]["steps"][0]
    item = run["results"][0]
    m = item["metrics"]
    source = item["source"]
    if body.action == "mark_echo":
        if step not in ("echo", "reference", "dereverb"):
            raise HTTPException(422, "需指定试读、去混响或参考片段")
        if step == "dereverb":
            source = item["output"]
    elif body.action == "approve_echo":
        if step == "dereverb":
            source = item["output"]
            if not m["consistent"] or not m["after"]["valid"]:
                raise HTTPException(409, "转写不一致或尾部不足，建议换环境重录")
        elif step != "echo" or not m["valid"] or asset(db,pid,source)["parent"]:
            raise HTTPException(409, "请检查原件，处理副本须从去混响报告复核")
        if blocked(db,pid,source):
            raise HTTPException(409, "已确认有回声，请使用去混响副本或重新录制")
    elif body.action == "set_reference":
        if step != "reference" or not m.get("heard") or m["peak_dbfs"] >= -.01:
            raise HTTPException(409, "参考片段无有效转写或可能削波")
        if not body.transcript.strip() or (body.transcript != m["heard"] and not body.reason.strip()):
            raise HTTPException(422, "需确认片段文字，校订时请填写理由")
        if blocked(db,pid,source) or not db.execute("""SELECT 1 FROM reviews WHERE project=? AND
                source=? AND action='approve_echo'""", (pid,source)).fetchone():
            raise HTTPException(409, "请先对这条原件做回声试读或复核去混响副本")
        asset(db,pid,item["output"])
    else:
        raise HTTPException(422, "未知复核操作")
    db.execute("INSERT INTO reviews VALUES(?,?,?,?,?,?,?)",
               (pid,body.revision+1,source,body.action,body.run,body.transcript.strip(),body.reason.strip()))
    db.execute("UPDATE projects SET revision=revision+1 WHERE id=?", (pid,))
    return {"revision": body.revision+1}


def speaker_plan(db, pid, body):
    if not body.references:
        raise ValueError("请另选同一说话人的对照原件，建议至少两条")
    # Do not compare a take to itself, including processed descendants and reuploads.
    originals = set()
    reserved = {r["source"] for r in references(db,pid).values()}
    reserved = {asset(db,pid,key)["parent"] or key for key in reserved}
    reserved = {asset(db,pid,key)["digest"] for key in reserved}
    for is_reference, ids in ((True, body.references), (False, body.inputs)):
        for aid in ids:
            row = asset(db, pid, aid)
            if is_reference and row["parent"]:
                raise ValueError("声纹对照需使用未处理的录音原件")
            if is_reference and (row["digest"] in reserved or blocked(db,pid,aid)):
                raise ValueError("已作克隆参考或标记回声的录次不可作声纹对照")
            rate, x = workflow.decode(row["wav"])
            speaker.validate_clip(rate, x)
            while row["parent"]:
                row = asset(db, pid, row["parent"])
            meta = require(db.execute("SELECT purpose,authorized FROM uploads WHERE asset=?", (row["id"],)).fetchone())
            if not meta["authorized"] or meta["purpose"] == "room":
                raise ValueError("声纹对比需要已授权的人声")
            rate, pcm = workflow.decode(row["wav"])
            key = (rate, hashlib.sha256(pcm).digest())
            if key in originals:
                raise ValueError("声纹对照与待测音频不能使用同一录次，对照集不能重复")
            if is_reference:
                originals.add(key)
    info = speaker.probe()
    if info["errors"]:
        raise ValueError("；".join(info["errors"]))
    return dict(model=speaker.MODEL, revision=speaker.REVISION, sha256=speaker.SHA256,
                source=speaker.SOURCE_HASHES, references=body.references, dimension=speaker.DIM)


def prompt_set(db, pid):
    version = db.execute("SELECT version FROM prompt_sets WHERE project=?", (pid,)).fetchone()[0]
    try:
        defaults, directions = prompts.defaults(version)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    items, hints = defaults.copy(), {}
    if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='custom_prompts'").fetchone():
        for slot, text, hint in db.execute("SELECT slot, text, hint FROM custom_prompts WHERE project=?", (pid,)):
            items[slot] = text or defaults[slot]
            hints[slot] = hint
    return dict(version=version, items=items, defaults=defaults, hints=hints, directions=directions)


def clone_plan(db, pid, inputs, config):
    from . import casting
    from .evaluate import compare
    text = config["text"].strip()
    if not any(c.isalnum() for c in text) or len(text)>120:
        raise ValueError("请输入 1–120 字未录过的新稿")
    available = {r["output"]:r for r in references(db,pid).values()}
    if any(aid not in available for aid in inputs):
        raise ValueError("只可选择已复核回声和确认转写的参考片段")
    if any(compare(r["transcript"],text)["verdict"]=="读法一致" for r in available.values()):
        raise ValueError("试听稿须与参考文字不同")
    questions = prompt_set(db,pid)
    if any(compare(t,text)["verdict"]=="读法一致" for t in set(questions["items"].values()).union(questions["defaults"].values())):
        raise ValueError("试听稿不可使用采集题库原文")
    casting.settings(config)
    return dict(stamp=casting.identity(), references={a:available[a] for a in inputs})


def plan(db, p, body):
    check_revision(p, body.revision)
    config = workflow.validate(json.loads(p["config"]))
    if getattr(body,"mastering",None) is not None:
        from . import master
        if body.node!="master" or body.scope!="single" or len(body.inputs)!=1 or body.references or body.slot:
            raise ValueError("请选择一个稿件干声版本")
        info = master.plan(db,p["id"],body.inputs[0],body.mastering)
        return dict(version=workflow.VERSION,revision=p["revision"],config=config,steps=["master"],
                    inputs=body.inputs,slot="",master=info,estimated_bytes=info["samples"]*2,
                    inference=0,cache_hits=0)
    steps = [key for key in workflow.NODES if config[key]["enabled"]]
    if body.scope != "all":
        if body.node not in workflow.NODES:
            raise ValueError("请指定处理节点")
        if body.scope == "single":
            steps = [body.node]
        else:
            if body.node not in steps:
                raise ValueError("起始节点未启用")
            steps = steps[steps.index(body.node):]
    from .auditions import RECORDING_CHECKS
    if set(body.recording_disabled) - RECORDING_CHECKS.keys():
        raise ValueError("未知的录音检查项")
    if body.slot:
        questions = prompt_set(db,p["id"])
        if steps != ["transcribe"] or len(body.inputs) != 1 or body.slot not in questions["items"]:
            raise ValueError("套录需单条原件、有效题号及转写节点")
        if db.execute("SELECT 1 FROM takes WHERE source=?", (body.inputs[0],)).fetchone():
            raise ValueError("本录次已关联题目，请为新录次导入新原件")
        config["transcribe"]["expected"] = "" if body.slot.startswith("D") else questions["items"][body.slot]
    report = bool(workflow.REPORTS.intersection(steps))
    if {"transcribe","reference","dereverb"}.intersection(steps):
        from ..services import sense_check
        if sense_check.unavailable():
            raise ValueError("缺少 SenseVoice 模型文件或 sherpa-onnx 依赖")
        if "reference" in steps and len(body.inputs) != 1:
            raise ValueError("请只选择一条参考原件")
        if "transcribe" in steps and config["transcribe"]["expected"].strip() and len(body.inputs) > 1:
            raise ValueError("有目标稿时请仅选择一条录音")
    if not steps or (workflow.STANDALONE.intersection(steps) and len(steps) > 1):
        raise ValueError("请选择处理器，仅暖声与音效可串联")
    if not body.inputs or len(set(body.inputs)) != len(body.inputs):
        raise ValueError("请从项目选择不重复的 WAV 素材")
    if steps[0] in ("echo","dereverb") and len(body.inputs) != 1:
        raise ValueError("回声与去混响请逐条听审")
    if body.references and steps != ["speaker"]:
        raise ValueError("只有声纹对比接受对照录音")
    model = speaker_plan(db, p["id"], body) if steps == ["speaker"] else None
    clone = clone_plan(db,p["id"],body.inputs,config["clone"]) if steps==["clone"] else None
    total = 0
    for aid in body.inputs:
        a = asset(db, p["id"], aid)
        upload = db.execute("SELECT device,purpose FROM uploads WHERE asset=?", (aid,)).fetchone()
        if upload and upload["purpose"] == "room" and "environment" not in steps:
            raise ValueError("独立房间声只能用于底噪检测")
        if "environment" in steps and (not upload or upload["purpose"] == "speech"):
            raise ValueError("请提供独立的房间声原件")
        if body.slot and a["parent"]:
            raise ValueError("套录需未加工的原件")
        if "echo" in steps and not is_capture(db,p["id"],a):
            raise ValueError("试读需要人声原件或去混响副本")
        if "dereverb" in steps:
            if a["parent"] or a["samples"] < a["rate"]*2:
                raise ValueError("去混响需要至少两秒的人声原件")
            speaker.validate_clip(*workflow.decode(a["wav"]))
        if "reference" in steps:
            from .capture import bounds
            if not is_capture(db,p["id"],a):
                raise ValueError("请从人声原件或去混响副本截取参考")
            start, end = bounds(a["rate"], a["samples"], config["reference"])
            total = (end-start)*2 + 44
            continue
        if "environment" in steps and a["samples"] != a["rate"]*5:
            raise ValueError("底噪检测需要恰好五秒的房间声")
        extra = 0
        if "effects" in steps and config["effects"]["wet"] and config["effects"]["preset"] == "空谷回响":
            extra = round(max(.54, config["effects"]["tail"]) * a["rate"])
        if a["samples"] + extra > 45*a["rate"]:
            raise ValueError("含尾音后超过 45 秒，请缩短输入")
        total += (a["samples"] + extra)*2 + 44
    return dict(version=workflow.VERSION, revision=p["revision"], config=config, steps=steps, slot=body.slot, recording_disabled=body.recording_disabled,
                prompt=questions["items"][body.slot] if body.slot else None,
                inputs=body.inputs, speaker=model, clone=clone,
                inference=(2*len(body.inputs) if steps==["dereverb"] else
                           len(body.inputs)+len(body.references) if model or clone or steps[0] in ("transcribe","reference") else 0),
                cache_hits=0, estimated_bytes=0 if report else 45*24000*6*len(body.inputs) if clone else total)


def get_run(db, pid, rid):
    r = require(db.execute("SELECT * FROM runs WHERE project=? AND id=?", (pid, rid)).fetchone())
    status = r["status"]
    if status in ("queued", "running", "cancelling") and r["instance"] != INSTANCE:
        status = "failed"
    results = [dict(source=s, output=o, metrics=json.loads(m)) for s, o, m in
               db.execute("SELECT source,output,metrics FROM results WHERE run=? ORDER BY rowid", (rid,))]
    # Refresh legacy comparisons in memory only, including when confirming a take.
    for item in results:
        metrics = item["metrics"]
        if metrics.get("rule") in (1,2) and metrics.get("differences") and metrics.get("heard"):
            from .evaluate import compare
            metrics.update(compare(metrics["expected"],metrics["heard"]))
    corrections = [dict(item) for item in db.execute(
        "SELECT revision,transcript,reason FROM corrections WHERE run=? ORDER BY revision", (rid,))]
    error = db.execute("SELECT code FROM run_errors WHERE run=?", (rid,)).fetchone()
    return dict(id=rid, status=status, snapshot=json.loads(r["snapshot"]), results=results, corrections=corrections,
                error=error[0] if status=="failed" and error else None)


def scorer(stack, pid, rid, spec):
    if (spec["sha256"] != speaker.SHA256 or spec["source"] != speaker.SOURCE_HASHES
            or speaker.probe()["errors"]):
        raise ValueError("声纹环境已变化，请重新预检")
    embed = stack.enter_context(speaker.encoder())
    vectors = []
    start = time.perf_counter()
    for aid in spec["references"]:
        with database() as db:
            if db.execute("SELECT status FROM runs WHERE id=?", (rid,)).fetchone()[0] != "running":
                raise InterruptedError
            data = asset(db, pid, aid)["wav"]
        vectors.append(embed(*workflow.decode(data)))
    center = speaker.unit(sum(vectors)/len(vectors))
    setup = round((time.perf_counter()-start)*1000)

    def compare(data):
        metrics = speaker.score(embed, center, *workflow.decode(data))
        metrics["reference_ms"] = setup
        return data, metrics
    return compare


def execute(pid, rid):
    # One local worker. Never hold a database transaction during DSP.
    with CPU, ExitStack() as stack:
        try:
            with database() as db:
                if not db.execute("UPDATE runs SET status='running' WHERE id=? AND status='queued'", (rid,)).rowcount:
                    return
                run = get_run(db, pid, rid)
            snap = run["snapshot"]
            done = {item["source"] for item in run["results"]}
            compare = None
            if snap.get("speaker") and len(done) < len(snap["inputs"]):
                compare = scorer(stack, pid, rid, snap["speaker"])
            for aid in snap["inputs"]:
                if aid in done:
                    continue
                if snap.get("master"):
                    from . import master
                    master.render(pid,rid,aid,snap)
                    continue
                with database() as db:
                    if db.execute("SELECT status FROM runs WHERE id=?", (rid,)).fetchone()[0] != "running":
                        break
                    a = asset(db, pid, aid)
                prepared = None
                if compare:
                    data, metrics = compare(a["wav"])
                elif snap.get("clone"):
                    from .casting import synthesize
                    from .clone_prompt import ClonePrompt
                    prompt_cache = ClonePrompt(pid, aid)
                    ref = snap["clone"]["references"][aid]
                    def cancelled():
                        with database() as check:
                            if check.execute("SELECT status FROM runs WHERE id=?", (rid,)).fetchone()[0]!="running":
                                return True
                            if references(check,pid).get(ref["run"]) != ref:
                                raise RuntimeError("reference_changed")
                            return False
                    data, metrics, raw = synthesize(a["wav"],ref["transcript"],snap["config"]["clone"],
                                                    snap["clone"]["stamp"],cancelled, prompt_cache=prompt_cache)
                else:
                    data, metrics = workflow.process(a["wav"], snap["steps"], snap["config"])
                    if snap.get("slot") and metrics.get("heard"):
                        from .auditions import prepare
                        try:
                            prepared, info = prepare(data, snap["config"]["dereverb"], disabled=snap.get("recording_disabled",()))
                            metrics["reference_status"] = "已去混响并提取参考" if info["cleaned"] else "已自动提取参考"
                        except ValueError as exc:
                            metrics["reference_error"] = str(exc)
                with database() as db:
                    if prepared:
                        db.execute("INSERT OR IGNORE INTO take_clips VALUES(?,?,?)",
                                   (aid, json.dumps(info), prepared))
                    if snap.get("clone"):
                        prompt_cache.persist(db)
                        out = save(db,pid,data,metrics["rate"],metrics["samples"],aid)
                        db.execute("INSERT INTO clone_pcm VALUES(?,?,?)",(out,raw,hashlib.sha256(raw).hexdigest()))
                    elif snap["steps"] in (["reference"], ["dereverb"]):
                        out = save(db, pid, data, a["rate"], metrics["samples"], aid)
                    elif data == a["wav"]:
                        out = aid
                    else:
                        out = save(db, pid, data, a["rate"], a["samples"] + metrics["tail_samples"], aid)
                    db.execute("INSERT INTO results VALUES(?,?,?,?)", (rid, aid, out, json.dumps(metrics)))
            status = "succeeded"
        except Exception as exc:
            code = str(exc) if str(exc) in ("shutdown_pending","reference_changed","model_changed") else (
                "memory" if isinstance(exc, MemoryError) or "OutOfMemory" in type(exc).__name__ else "processing")
            status = "failed"
        with database() as db:
            if status=="failed":
                db.execute("INSERT OR REPLACE INTO run_errors VALUES(?,?)",(rid,code))
            db.execute("""UPDATE runs SET status=CASE WHEN status='cancelling' THEN 'cancelled'
                          ELSE ? END WHERE id=?""", (status, rid))

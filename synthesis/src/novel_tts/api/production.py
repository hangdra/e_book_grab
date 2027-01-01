"""Loopback-only voice production API."""
import hashlib
import json
import logging
import os
import re
import secrets
from importlib.util import find_spec
from pathlib import Path
from typing import Literal

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Request, Response
from fastapi.responses import FileResponse, StreamingResponse
from ..production import parent_sentences, master
from pydantic import BaseModel, ConfigDict, Field

from ..production import auditions, blind, corpus, deletion, pipeline, scripts, speaker, store, workflow

PREFIX = "/api/v1/production"
router = APIRouter(include_in_schema=False)
LOCAL = re.compile(r"(?:localhost|127\.0\.0\.1|\[::1\])(?::\d{1,5})?")


def _private_log(record):
    return not (isinstance(record.args, tuple) and len(record.args) >= 3
                and str(record.args[2]).startswith(PREFIX))


logging.getLogger("uvicorn.access").addFilter(_private_log)


async def guard(request, call_next):
    path = request.scope["path"]
    if not path.startswith((PREFIX, "/tts/production")):
        return await call_next(request)
    h = request.headers
    host = h.get("host", "")
    public = host
    if "x-forwarded-host" in h or "x-production-proxy" in h:
        secret = os.getenv("EBOOK_LOCAL_REVISION_TOKEN")
        if not secret or not secrets.compare_digest(h.get("x-production-proxy", "").encode(), secret.encode()):
            return Response(status_code=403)
        public = h.get("x-forwarded-host", "")
    if (os.getenv("NOVEL_TTS_PRODUCTION", "1") == "0" or not request.client
            or request.client.host not in ("127.0.0.1", "::1")
            or not LOCAL.fullmatch(host) or not LOCAL.fullmatch(public)
            or h.get("origin") not in (None, request.scope["scheme"] + "://" + public)
            or h.get("sec-fetch-site") not in (None, "same-origin", "none")):
        return Response(status_code=403)
    limit = workflow.LIMIT if path.endswith("/assets") else (16*1024*1024 if path.endswith(("/scripts","/pipeline","/split","/temporary-book")) else 65536)
    data = bytearray()
    async for part in request.stream():
        if len(data) + len(part) > limit:
            return Response(status_code=413)

        data.extend(part)
    request._body = bytes(data)
    response = await call_next(request)
    response.headers["Cache-Control"] = "no-store"
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["Referrer-Policy"] = "no-referrer"
    return response


def owner(request: Request):
    token = request.headers.get("x-production-session", "")
    if not re.fullmatch("[a-f0-9]{64}", token):
        raise HTTPException(403, "缺少本机工作室凭证")
    return hashlib.sha256(token.encode()).hexdigest()


@router.get("/tts/production")
def page():
    return FileResponse(Path(__file__).with_name("production.html"))


@router.get(PREFIX + "/capabilities")
def capabilities():
    from ..engines.qwen3tts import base_model_dir, custom_model_dir
    from ..services.sense_check import model_dir
    info = speaker.probe()
    return dict(recording_checks=auditions.RECORDING_CHECKS, nodes=workflow.NODES, defaults=workflow.validate({}), scipy=find_spec("scipy") is not None, speaker=info,
                files={"Qwen3-TTS Base": any(base_model_dir().glob("*.safetensors")),
                       "Qwen3-TTS CustomVoice": any(custom_model_dir().glob("*.safetensors")),
                       "SenseVoice": all((model_dir()/f).is_file() for f in ("model.int8.onnx", "tokens.txt")),
                       "ERes2NetV2": info["weights"]})


class Body(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class New(Body):
    name: str = Field(min_length=1, max_length=64)


class Edit(Body):
    revision: int


class PromptEdit(Edit):
    slot: str = Field(pattern=r"^[A-D][1-3]$")
    text: str = Field(min_length=1, max_length=500)
    hint: str = Field(max_length=120)


class DeleteAsset(Edit):
    token: str = Field(min_length=64, max_length=64)


class Workflow(Edit):
    config: dict


class Round(Edit):
    candidates: list[str] = Field(min_length=2,max_length=12)


class Vote(Body):
    field: Literal["similarity","naturalness"]
    value: int = Field(ge=1,le=5)


class Choice(Body):
    token: str


class RecordingOptions(Edit):
    recording_disabled: list[str] = Field(default_factory=list,max_length=7)


class Job(RecordingOptions):
    mastering: master.Settings | None = None
    references: list[str] = Field(default_factory=list, max_length=12)
    slot: str = ""
    request_id: str = Field(min_length=1, max_length=96)
    scope: Literal["single", "from", "all"]
    node: str = ""
    inputs: list[str] = Field(max_length=12)


class Adopt(Edit):
    run: str
    action: Literal["adopt_result", "restore_edit", "confirm_take", "correct_transcript",
                    "accept_take_differences", "mark_echo", "approve_echo", "set_reference"]
    transcript: str = Field(default="", max_length=500)
    reason: str = Field(default="", max_length=200)


PROJECTS = PREFIX + "/projects"
P = PROJECTS + "/{pid}"
R = P + "/rounds/{rid}"


@router.post(P + "/rounds")
def start_round(pid: str, body: Round, session=Depends(owner)):
    with store.database() as db:
        store.check_revision(store.project(db,pid,session),body.revision)
        candidates = blind.prepare(db,pid,body.candidates)
    copies = blind.anonymize(candidates)
    with store.database() as db:
        store.check_revision(store.project(db,pid,session),body.revision)
        rid = store.uid()
        db.execute("INSERT INTO rounds VALUES(?,?,NULL)",(rid,pid))
        for pos,copy in enumerate(copies):
            db.execute("INSERT INTO ballots VALUES(?,?,?,?,?,?,?,NULL,NULL)",(rid,pos,*copy))
        return blind.view(db,pid,rid)


@router.get(R)
def get_round(pid: str,rid: str,session=Depends(owner)):
    with store.database() as db:
        store.project(db,pid,session)
        return blind.view(db,pid,rid)


@router.get(R + "/audio/{token}")
def blind_audio(pid: str,rid: str,token: str,session=Depends(owner)):
    with store.database() as db:
        store.project(db,pid,session)
        row = store.require(db.execute("""SELECT preview FROM ballots b JOIN rounds r ON r.id=b.round_id
            WHERE r.project=? AND r.id=? AND b.token=?""",(pid,rid,token)).fetchone())
        return Response(row[0],media_type="audio/wav")


@router.put(R + "/votes/{token}")
def vote(pid: str,rid: str,token: str,body: Vote,session=Depends(owner)):
    with store.database() as db:
        store.project(db,pid,session)
        return blind.choose_or_vote(db,pid,rid,token,body.field,body.value)


class TrialMark(Body):
    mark: Literal["promoted","rejected","neutral"]


@router.put(R + "/marks/{token}")
def mark_trial(pid: str, rid: str, token: str, body: TrialMark, session=Depends(owner)):
    with store.database() as db:
        store.project(db,pid,session)
        return blind.mark(db,pid,rid,token,body.mark)


@router.post(R + "/choose")
def choose(pid: str,rid: str,body: Choice,session=Depends(owner)):
    with store.database() as db:
        store.project(db,pid,session)
        return blind.choose_or_vote(db,pid,rid,body.token)


@router.post(PROJECTS)
def create(body: New, session=Depends(owner)):
    if not body.name.strip():
        raise HTTPException(422, "请填写项目名")
    pid = store.uid()
    with store.database() as db:
        db.execute("INSERT INTO projects VALUES(?,?,?,0,NULL)", (pid, session, body.name.strip()))
        db.execute("INSERT INTO prompt_sets VALUES(?,1)", (pid,))
        db.execute("INSERT INTO workflows VALUES(?,0,?)", (pid, json.dumps(workflow.validate({}))))
    return {"id": pid}


@router.get(PROJECTS)
def projects(session=Depends(owner)):
    with store.database() as db:
        return [dict(r) for r in db.execute("SELECT id,name FROM projects WHERE owner=? ORDER BY rowid DESC", (session,))]


@router.get(P + "/prompt-set")
def prompt_set(pid: str, session=Depends(owner)):
    with store.database() as db:
        store.project(db, pid, session)
        return store.prompt_set(db, pid)


@router.put(P + "/prompt-set")
def save_prompt(pid: str, body: PromptEdit, session=Depends(owner)):
    with store.database() as db:
        store.check_revision(store.project(db, pid, session), body.revision)
        text = body.text.strip()
        if not any(c.isalnum() for c in text):
            raise HTTPException(422, "请输入题稿或话题内容")
        defaults = store.prompt_set(db, pid)
        if text == defaults["defaults"][body.slot]:
            text = ""
        db.execute("""CREATE TABLE IF NOT EXISTS custom_prompts(
            project TEXT, slot TEXT, text TEXT NOT NULL, hint TEXT NOT NULL, PRIMARY KEY(project,slot))""")
        db.execute("""INSERT INTO custom_prompts VALUES(?,?,?,?)
            ON CONFLICT(project,slot) DO UPDATE SET text=excluded.text,hint=excluded.hint""",
                   (pid,body.slot,text,body.hint.strip()))
        db.execute("UPDATE projects SET revision=revision+1 WHERE id=?", (pid,))
        return dict(revision=body.revision+1, **store.prompt_set(db,pid))


@router.get(P)
@router.get(P + "/workflow")
def detail(pid: str, session=Depends(owner)):
    with store.database() as db:
        p = store.project(db, pid, session)
        assets = db.execute("""SELECT id,rate,samples,parent,device,purpose,c.script,c.revision AS cut
                               FROM assets a LEFT JOIN uploads u ON a.id=u.asset
                               LEFT JOIN script_cuts c ON a.id=c.asset WHERE project=? ORDER BY a.rowid""", (pid,))
        runs = db.execute("SELECT id FROM runs WHERE project=? ORDER BY rowid DESC", (pid,))
        history = [r[0] for r in db.execute("SELECT run FROM edits WHERE project=?", (pid,))]
        confirmed = dict(db.execute("SELECT slot,run FROM takes WHERE project=? AND confirmed=1", (pid,)))
        # Only expose round-level information before the blind vote.
        summaries = {row["id"]: dict(row) for row in db.execute("""
            SELECT r.id, r.chosen IS NOT NULL AS revealed, count(b.token) AS samples,
                   substr(t.script,1,60) AS excerpt
            FROM rounds r LEFT JOIN ballots b ON b.round_id=r.id
            LEFT JOIN voice_trials t ON t.id=r.id AND t.project=r.project
            WHERE r.project=? GROUP BY r.rowid ORDER BY r.rowid DESC""", (pid,))}
        return dict(revision=p["revision"], config=workflow.validate(json.loads(p["config"])), adopted=p["adopted"], history=history,
                    rounds=list(summaries), roundSummaries=summaries,
                    confirmed=confirmed, references=store.references(db,pid),
                    reviews=[dict(row) for row in db.execute(
                        "SELECT source,action,run FROM reviews WHERE project=? ORDER BY revision", (pid,))],
                    assets=[dict(r) for r in assets], runs=[store.get_run(db, pid, r["id"]) for r in runs])


@router.put(P + "/workflow")
def configure(pid: str, body: Workflow, session=Depends(owner)):
    try:
        config = json.dumps(workflow.validate(body.config))
    except ValueError as e:
        raise HTTPException(422, str(e))
    with store.database() as db:
        p = store.project(db, pid, session)
        store.check_revision(p, body.revision)
        if p["config"] != config:
            db.execute("INSERT INTO workflows VALUES(?,?,?)", (pid, body.revision+1, config))
            db.execute("UPDATE projects SET revision=revision+1 WHERE id=?", (pid,))
        return {"revision": store.project(db, pid, session)["revision"]}


@router.post(P + "/assets")
async def upload(pid: str, request: Request, session=Depends(owner)):
    if request.headers.get("x-audio-authorized") != "yes":
        raise HTTPException(403, "请确认录音授权")
    device = request.headers.get("x-capture-device", "")
    purpose = request.headers.get("x-capture-purpose", "import")
    if purpose not in ("import", "room", "speech") or (purpose != "import" and not re.fullmatch("[a-f0-9]{64}", device)):
        raise HTTPException(422, "采集设备或录音用途无效")
    data = await request.body()
    try:
        rate, x = workflow.decode(data)
    except ValueError as e:
        raise HTTPException(422, str(e))
    with store.database() as db:
        store.project(db, pid, session)
        aid = store.save(db, pid, data, rate, len(x))
        db.execute("INSERT INTO uploads VALUES(?,?,?,1)", (aid, device if purpose != "import" else "", purpose))
        return {"id": aid}


@router.post(P + "/assets/{aid}/delete-plan")
def delete_plan(pid: str, aid: str, body: Edit, session=Depends(owner)):
    with store.database() as db:
        p = store.project(db, pid, session)
        store.check_revision(p, body.revision)
        return deletion.remove(db, p, aid)


@router.post(P + "/assets/{aid}/delete")
def delete_asset(pid: str, aid: str, body: DeleteAsset, session=Depends(owner)):
    with store.database() as db:
        p = store.project(db, pid, session)
        store.check_revision(p, body.revision)
        return deletion.remove(db, p, aid, body.token)


@router.get(P + "/assets/{aid}/windows")
def windows(pid: str, aid: str, session=Depends(owner)):
    from ..production.capture import suggest
    with store.database() as db:
        store.project(db, pid, session)
        a = store.asset(db, pid, aid)
        if not store.is_capture(db,pid,a):
            raise HTTPException(422, "请选择人声原件或去混响副本")
    rate, x = workflow.decode(a["wav"])
    return suggest(x, rate)


@router.get(P + "/assets/{aid}")
def download(pid: str, aid: str, request: Request, session=Depends(owner)):
    with store.database() as db:
        store.project(db, pid, session)
        row = store.require(db.execute("SELECT rowid,digest,length(wav) AS size FROM assets WHERE project=? AND id=?",
                                       (pid,aid)).fetchone())
        n = row["size"]
        headers = {"Accept-Ranges": "bytes"}
        start,end,status = 0,n-1,200
        if "range" in request.headers:
            m = re.fullmatch(r"bytes=([0-9]{1,12})-([0-9]{0,12})",request.headers["range"])
            if not m or int(m[1])>=n or (m[2] and int(m[2])<int(m[1])):
                return Response(status_code=416,headers={"Content-Range":f"bytes */{n}"})
            start,end,status = int(m[1]),min(n-1,int(m[2] or n-1)),206
            headers["Content-Range"] = f"bytes {start}-{end}/{n}"
        headers["Content-Length"] = str(end-start+1)
        if n<=4*1024**2:
            data = store.asset(db,pid,aid)["wav"]
            return Response(data[start:end+1],status,headers,"audio/wav")
        # Validate before sending headers. A slow client must not hold the SQLite lock.
        import tempfile
        from starlette.background import BackgroundTask
        stream = tempfile.TemporaryFile()
        try:
            digest = hashlib.sha256()
            with db.blobopen("assets","wav",row["rowid"],readonly=True) as blob:
                while chunk:=blob.read(1024**2):
                    offset = blob.tell()-len(chunk)
                    digest.update(chunk)
                    if offset<=end and blob.tell()>start:
                        stream.write(chunk[max(0,start-offset):end-offset+1])
            if digest.hexdigest()!=row["digest"] or stream.tell()!=end-start+1:
                raise HTTPException(409,"素材校验失败")
            stream.seek(0)
        except BaseException:
            stream.close()
            raise

    def chunks():
        with stream:
            while chunk:=stream.read(256*1024):
                yield chunk
    return StreamingResponse(chunks(),status,headers,"audio/wav",background=BackgroundTask(stream.close))


@router.post(P + "/plan")
@router.post(P + "/runs", status_code=202)
def submit(pid: str, body: Job, request: Request, tasks: BackgroundTasks, session=Depends(owner)):
    commit = request.url.path.endswith("/runs")
    raw = body.model_dump_json()
    with store.database() as db:
        p = store.project(db, pid, session)
        old = db.execute("SELECT id,request FROM runs WHERE project=? AND request_id=?", (pid, body.request_id)).fetchone()
        if commit and old:
            if old["request"] != raw:
                raise HTTPException(409, "请求键已占用")
            return {"run_id": old["id"]}
        try:
            snap = store.plan(db, p, body)
        except ValueError as e:
            raise HTTPException(422, str(e))
        if {"warmth","effects","dereverb","master"}.intersection(snap["steps"]) and not find_spec("scipy"):
            raise HTTPException(422, "缺少 scipy，无法执行音频处理")
        if not commit:
            return snap
        rid = store.uid()
        db.execute("INSERT INTO runs VALUES(?,?,?,?,?,'queued',?)",
                   (rid, pid, body.request_id, raw, json.dumps(snap), store.INSTANCE))
        if body.slot:
            db.execute("INSERT INTO takes(project,slot,run,source) VALUES(?,?,?,?)",
                       (pid, body.slot, rid, body.inputs[0]))
        tasks.add_task(store.execute, pid, rid)
        return {"run_id": rid}


@router.get(P + "/runs/{rid}")
def status(pid: str, rid: str, session=Depends(owner)):
    with store.database() as db:
        store.project(db, pid, session)
        return store.get_run(db, pid, rid)


@router.post(P + "/runs/{rid}/{action}")
def control(pid: str, rid: str, action: Literal["cancel", "resume"], tasks: BackgroundTasks, session=Depends(owner)):
    with store.database() as db:
        store.project(db, pid, session)
        r = store.get_run(db, pid, rid)
        if action == "cancel" and r["status"] in ("queued", "running"):
            state = "cancelled" if r["status"] == "queued" else "cancelling"
        elif action == "resume" and r["status"] in ("cancelled", "failed") and r["snapshot"]["version"] == workflow.VERSION:
            state = "queued"
            tasks.add_task(store.execute, pid, rid)
        else:
            raise HTTPException(409, "当前状态或处理版本不允许此操作")
        db.execute("UPDATE runs SET status=?,instance=? WHERE id=?", (state, store.INSTANCE, rid))
        return {"status": state}


@router.post(P + "/revisions")
def adopt(pid: str, body: Adopt, session=Depends(owner)):
    with store.database() as db:
        store.check_revision(store.project(db, pid, session), body.revision)
        r = store.get_run(db, pid, body.run)
        if body.action in ("mark_echo","approve_echo","set_reference"):
            return store.review(db,pid,body,r)
        if body.action in ("confirm_take", "accept_take_differences", "correct_transcript"):
            from ..production.evaluate import compare
            slot = r["snapshot"]["slot"]
            if not slot or r["status"] != "succeeded":
                raise HTTPException(409, "请先完成本条转写")
            m = r["results"][0]["metrics"]
            if body.action == "correct_transcript":
                if not body.reason.strip() or not body.transcript.strip() or not m.get("heard"):
                    raise HTTPException(422, "需有原始识别、听后校订稿和理由")
                if db.execute("SELECT confirmed FROM takes WHERE run=?", (body.run,)).fetchone()[0]:
                    raise HTTPException(409, "已确认的录次不能就地修改")
                checked = compare(m["expected"], body.transcript)
                if checked["verdict"] not in ("读法一致", "自由转写，未核对"):
                    raise HTTPException(422, "校订结果仍与题目不符，请重录")
                db.execute("INSERT INTO corrections VALUES(?,?,?,?)",
                           (body.run, body.revision+1, body.transcript, body.reason))
                db.execute("UPDATE projects SET revision=revision+1 WHERE id=?", (pid,))
                return {"revision": body.revision+1}
            if r["corrections"]:
                m = compare(m["expected"], r["corrections"][-1]["transcript"])
            accepted = body.action == "accept_take_differences" and m["verdict"] == "请听音复核"
            if not m.get("heard") or (not accepted and m["verdict"] not in ("读法一致", "自由转写，未核对")):
                raise HTTPException(409, "请回听后接受读法差异，或重新录制")
            db.execute("UPDATE takes SET confirmed=(run=?) WHERE project=? AND slot=?", (body.run, pid, slot))
            db.execute("UPDATE projects SET revision=revision+1 WHERE id=?", (pid,))
            return {"revision": body.revision+1}
        if r["status"] != "succeeded" or workflow.STANDALONE.intersection(r["snapshot"]["steps"]):
            raise HTTPException(409, "只能采用已完成的音频处理结果")
        if body.action == "adopt_result":
            store.check_revision(r["snapshot"], body.revision)
        elif not db.execute("SELECT 1 FROM edits WHERE project=? AND run=?", (pid, body.run)).fetchone():
            raise HTTPException(409, "未采用过该版本")
        db.execute("INSERT INTO edits VALUES(?,?,?)", (pid, body.revision+1, body.run))
        db.execute("UPDATE projects SET adopted=?,revision=revision+1 WHERE id=?", (body.run, pid))
        return {"revision": body.revision+1}


@router.post(P+"/takes/{aid}/prepare")
def prepare_take(pid: str, aid: str, body: RecordingOptions, session=Depends(owner)):
    if set(body.recording_disabled) - auditions.RECORDING_CHECKS.keys():
        raise HTTPException(422,"未知的录音检查项")
    with store.CPU:
        with store.database() as db:
            store.check_revision(store.project(db,pid,session),body.revision)
            store.require(db.execute("SELECT 1 FROM takes WHERE project=? AND source=?",(pid,aid)).fetchone())
            if db.execute("SELECT 1 FROM take_clips WHERE source=?",(aid,)).fetchone():
                raise HTTPException(409,"已有参考片段，请刷新")
            data = store.asset(db,pid,aid)["wav"]
            force = bool(store.blocked(db,pid,aid))
        try:
            wav,info = auditions.prepare(data, workflow.validate({})["dereverb"],force,body.recording_disabled)
        except ValueError as exc:
            raise HTTPException(422,str(exc)) from exc
        with store.database() as db:
            store.check_revision(store.project(db,pid,session),body.revision)
            take = store.require(db.execute("SELECT run FROM takes WHERE project=? AND source=?",(pid,aid)).fetchone())
            db.execute("INSERT INTO take_clips VALUES(?,?,?)",(aid,json.dumps(info),wav))
            db.execute("""UPDATE results SET metrics=json_set(json_remove(metrics,'$.reference_error'),
                '$.reference_status','已重新提取参考') WHERE run=? AND source=?""",(take[0],aid))
        return dict(ready=True)


class Trial(Body):
    max_sentences: int = Field(default=5,ge=1,le=120)
    sense_retries: int = Field(default=2,ge=0,le=5)
    book_id: str | None = Field(default=None, min_length=1, max_length=256)
    article: str | None = Field(default=None, min_length=1, max_length=12000)
    mode: Literal["auto","paragraph","sentences"] = "auto"
    threshold: float = Field(default=.70, ge=0, le=1)
    retries: int = Field(default=2, ge=0, le=5)
    disabled: list[str] = Field(default_factory=list, max_length=len(auditions.CHECKS))
    voices: list[str] = Field(default_factory=list, max_length=32)
    previous: str = Field(default="", max_length=32)
    promoted: list[str] | None = Field(default=None, max_length=32)
    text: str = Field(default="", max_length=120)
    variant: bool = False
    temperature: float = Field(default=.75, ge=.1, le=1.5)
    gain: float = Field(default=1., ge=0, le=4)


@router.get(P + "/books")
def corpus_books(pid: str, session=Depends(owner)):
    with store.database() as db:
        store.project(db,pid,session)
    return auditions.books()


class Visibility(Body):
    hidden: bool


@router.put(P + "/builtin/{key}")
def builtin_visibility(pid: str, key: str, body: Visibility, session=Depends(owner)):
    with store.database() as db:
        store.project(db,pid,session)
        if key not in auditions.VOICES:
            raise HTTPException(422,"仅可移除或恢复内置音色")
        if body.hidden:
            db.execute("INSERT OR IGNORE INTO hidden_voices VALUES(?,?)",(pid,key))
        else:
            db.execute("DELETE FROM hidden_voices WHERE project=? AND voice=?",(pid,key))
        return dict(hidden=body.hidden)


@router.get(P + "/voices")
def voices(pid: str, session=Depends(owner)):
    with store.database() as db:
        store.project(db,pid,session)
        counts = blind.history(db,pid)
        pool = auditions.pool(db,pid)
        for key,item in pool.items():
            item.update(blind.stats(counts,key))
        for source,size in db.execute("""SELECT source,SUM(length(payload)) FROM clone_prompts
                WHERE project=? GROUP BY source""",(pid,)):
            if source in pool:
                pool[source]["prompt_bytes"] = size
        packs = _unique_packs(db.execute("""SELECT p.id,p.name,p.trial,p.sample,p.project,s.config
            FROM voice_packs p JOIN voice_samples s ON s.id=p.sample
            WHERE p.project=? ORDER BY p.rowid DESC""",(pid,)))
        latest = db.execute("SELECT id FROM voice_trials WHERE project=? ORDER BY rowid DESC LIMIT 1",(pid,)).fetchone()
        archive = [dict(row) for row in db.execute("""
            SELECT s.id,s.trial,json_extract(s.config,'$.recipe.name') AS name,
                COALESCE(json_extract(s.config,'$.recipe.source'),json_extract(s.config,'$.recipe.voice')) AS voice_id,
                b.token=r.chosen AS winner, m.mark='promoted' AS promoted
            FROM voice_samples s JOIN rounds r ON r.id=s.trial
            JOIN ballots b ON b.round_id=r.id AND b.asset=s.id
            LEFT JOIN trial_marks m ON m.round_id=r.id AND m.token=b.token
            WHERE r.project=? AND r.chosen IS NOT NULL ORDER BY r.rowid DESC,s.position""", (pid,))]
        sample_stats = {}
        for item in archive:
            sample_stats[item["id"]] = blind.stats(counts,item.pop("voice_id"))
            item.update(sample_stats[item["id"]])
        for pack in packs:
            pack.pop("project")
            pack.update(sample_stats[pack.pop("sample")])
        hidden = {key:pool.pop(key) for key, in db.execute(
            "SELECT voice FROM hidden_voices WHERE project=?", (pid,)) if key in auditions.VOICES}
        return dict(checks=auditions.CHECKS, pool=pool, hidden=hidden, packs=packs, archive=archive, latest=latest[0] if latest else None)


@router.put(P + "/voices/{key}")
def rename_voice(pid: str, key: str, body: New, session=Depends(owner)):
    with store.database() as db:
        store.project(db,pid,session)
        store.require(auditions.pool(db,pid).get(key))
        if not body.name.strip():
            raise HTTPException(422,"请填写音色名称")
        db.execute("INSERT OR REPLACE INTO voice_names VALUES(?,?,?)",(pid,key,body.name.strip()))
        return {"name":body.name.strip()}


@router.post(P + "/trials")
def generate_trial(pid: str, body: Trial, tasks: BackgroundTasks, session=Depends(owner)):
    with store.database() as db:
        store.project(db,pid,session)
        rid = auditions.queue(db,pid,body)
    tasks.add_task(auditions.execute,pid,rid)
    return {"id":rid}


@router.get(P + "/trials/{rid}")
def trial_status(pid: str, rid: str, session=Depends(owner)):
    with store.database() as db:
        store.project(db,pid,session)
        row = store.require(db.execute("SELECT * FROM voice_trials WHERE project=? AND id=?",(pid,rid)).fetchone())
        if row["status"]=="running" and row["instance"]!=store.INSTANCE:
            return dict(status="failed",error="服务已中断，请重新生成")
        count = db.execute("SELECT COUNT(*) FROM voice_samples WHERE trial=?", (rid,)).fetchone()[0]
        recipes = json.loads(row["recipes"])
        rejected = [dict(key=r.get("pool_key") or r.get("source") or r.get("voice"),
                         name=r["name"],label=r["rejection"]) for r in recipes if r.get("rejection")]
        count += len(rejected)
        phase = "list"
        if count < len(recipes):
            phase = "builtin" if recipes[count].get("voice") else "recording"
        return dict(status=row["status"],error=row["error"],rejected=rejected,done=count,total=len(recipes),phase=phase)


def _pack_key(project, config):
    snap = json.loads(config)
    recipe, ref = snap["recipe"], snap["reference"]
    # Script and seed are replaced for each manuscript reading.
    return (project, recipe.get("voice"), recipe.get("source"),
            ref.get("digest"), ref.get("transcript"),
            snap["metrics"].get("model_sha256") or json.dumps(snap["model"], sort_keys=True),
            recipe["temperature"], recipe["gain"])


def _unique_packs(rows, bound=None):
    versions = {}
    for row in rows:
        pack = dict(row)
        key = _pack_key(pack["project"], pack.pop("config"))
        ids = versions[key]["members"] if key in versions else []
        ids.append(pack["id"])
        pack["members"] = ids
        if key not in versions or pack["id"] == bound:
            versions[key] = pack
    return list(versions.values())


class PackRemoval(Body):
    members: list[str] = Field(min_length=1)


@router.post(P + "/packs/{pack}/delete")
def delete_pack(pid: str, pack: str, body: PackRemoval, session=Depends(owner)):
    with store.database() as db:
        store.project(db,pid,session)
        row = store.require(db.execute("""SELECT p.project,s.config FROM voice_packs p
            JOIN projects j ON j.id=p.project JOIN voice_samples s ON s.id=p.sample
            WHERE p.id=? AND j.owner=?""",(pack,session)).fetchone())
        key = _pack_key(row["project"],row["config"])
        ids = {r[0] for r in db.execute("""SELECT p.id,s.config FROM voice_packs p
            JOIN voice_samples s ON s.id=p.sample WHERE p.project=?""",(row["project"],))
            if _pack_key(row["project"],r[1]) == key}
        if ids != set(body.members):
            raise HTTPException(409,"声音包已变化，请刷新后重新确认")
        for version in ids:
            if db.execute("SELECT 1 FROM scripts WHERE pack=? LIMIT 1",(version,)).fetchone():
                raise HTTPException(409,"已有稿件使用此版本，需保留声音包以便补配")
            if db.execute("SELECT 1 FROM script_bindings WHERE pack=?",(version,)).fetchone():
                raise HTTPException(409,"请先在使用此声音包的项目中解除绑定")
        db.executemany("DELETE FROM voice_packs WHERE id=?",[(version,) for version in ids])
        return dict(deleted=len(ids))


@router.post(R + "/pack")
def save_pack(pid: str, rid: str, body: New, session=Depends(owner)):
    with store.database() as db:
        store.project(db,pid,session)
        winner = auditions.chosen(db,pid,rid)
        if not body.name.strip():
            raise HTTPException(422,"请填写声音包名称")
        key = _pack_key(pid, winner["config"])
        for saved in db.execute("""SELECT p.id,p.name,s.config FROM voice_packs p
                JOIN voice_samples s ON s.id=p.sample WHERE p.project=? ORDER BY p.rowid DESC""",(pid,)):
            if _pack_key(pid, saved["config"]) == key:
                return dict(id=saved["id"], name=saved["name"], reused=True)
        db.execute("INSERT OR IGNORE INTO voice_packs VALUES(?,?,?,?,?)",
                   (store.uid(),pid,body.name.strip(),rid,winner["id"]))
        return dict(db.execute("SELECT id,name FROM voice_packs WHERE sample=?", (winner["id"],)).fetchone())


class Binding(Body):
    pack: str | None
    previous: str | None


class Draft(Body):
    text: str = Field(max_length=1_000_000)


class Preview(Draft):
    count: int = Field(default=4,ge=1,le=8)
    plan: pipeline.Plan = Field(default_factory=pipeline.Plan)


class Manuscript(Preview):
    pack: str
    signature: str | None = None
    request_id: str | None = Field(default=None,min_length=1,max_length=64)
    speaker: bool = True
    continuity: bool = True
    readings: list[str] | None = None


class ScriptAction(Body):
    revision: int
    action: Literal["pause","resume","redo","pick","unlock","rank","recheck"]
    line: int = Field(default=0,ge=0)
    candidate: str | None = None
    approval: str = Field(default="",max_length=200)


@router.get(P+"/scripts")
def script_library(pid: str,session=Depends(owner)):
    with store.database() as db:
        store.project(db,pid,session)
        bound = scripts.binding(db,pid)
        packs = _unique_packs(db.execute("""SELECT p.id,p.name,j.name AS origin,p.project,s.config,
            json_extract(s.config,'$.recipe.source') AS source,
            json_extract(s.config,'$.recipe.voice') AS builtin FROM voice_packs p
            JOIN projects j ON p.project=j.id JOIN voice_samples s ON s.id=p.sample
            WHERE j.owner=? ORDER BY p.rowid DESC""",(session,)),bound)
        histories = {origin:blind.history(db,origin) for origin in {pack["project"] for pack in packs}}
        for pack in packs:
            pack.update(blind.stats(histories[pack.pop("project")],pack.pop("source") or pack["builtin"]))
        jobs = [dict(r) for r in db.execute("""SELECT id,pack,json_extract(lines,'$[0].text') AS title
            FROM scripts WHERE project=? ORDER BY rowid DESC""",(pid,))]
        return dict(packs=packs,jobs=jobs,pack=bound,
                    pipeline=dict(labels=pipeline.LABELS,defaults=pipeline.Plan().model_dump()))


@router.put(P+"/binding")
def bind_pack(pid: str,body: Binding,session=Depends(owner)):
    with store.database() as db:
        store.project(db,pid,session)
        if scripts.binding(db,pid)!=body.previous:
            raise HTTPException(409,"绑定已改变，请刷新")
        if body.pack is not None:
            scripts.resolve(db,session,body.pack)
        db.execute("INSERT OR REPLACE INTO script_bindings VALUES(?,?)",(pid,body.pack))
        return dict(pack=body.pack)


@router.post(P+"/split")
def split_script(pid: str,body: Draft,session=Depends(owner)):
    with store.database() as db:
        store.project(db,pid,session)
    return scripts.split(body.text)


@router.post(P+"/pipeline")
def preview_script(pid: str,body: Preview,session=Depends(owner)):
    with store.database() as db:
        store.project(db,pid,session)
    return pipeline.preview(body.text,body.plan,body.count)


class TemporaryBook(Preview):
    name: str = Field(min_length=1,max_length=80)
    signature: str
    readings: list[str]


@router.post(P+"/temporary-book")
def temporary_book(pid: str, body: TemporaryBook, session=Depends(owner)):
    from ..services import library
    with store.database() as db:
        store.project(db,pid,session)
    preview = pipeline.preview(body.text,body.plan,body.count)
    if preview["signature"] != body.signature:
        raise HTTPException(409,"分句或纠音规则已变化，请重新预览")
    sentences = [s.strip() for s in body.readings]
    if len(sentences)!=len(preview["lines"]) or any(
            not 0<len(s)<=120 or not any(c.isalnum() for c in s) for s in sentences):
        raise HTTPException(422,"请检查切片和读法")
    # Export only the approved readings. No workspace audio or private pack.
    book_id = "draft_"+secrets.token_hex(16)
    chapters = [dict(index=i//500,title=f"第 {i//500+1} 部分",sentences=sentences[i:i+500])
                for i in range(0,len(sentences),500)]
    name = "【临时视频稿】"+body.name.strip()
    try:
        library.register(book_id,name,chapters,total=len(chapters),origin="视频稿",isolated=True)
    except ValueError as exc:
        raise HTTPException(422,str(exc)) from exc
    return dict(book_id=book_id,name=name)


def require_bound(db,pid,pack,session):
    if scripts.binding(db,pid)!=pack:
        raise HTTPException(409,"请先绑定此声音包版本")
    snap,_ = scripts.resolve(db,session,pack)
    if db.execute("SELECT 1 FROM scripts WHERE project=? AND status IN ('running','pausing') AND instance=?",
                  (pid,store.INSTANCE)).fetchone():
        raise HTTPException(409,"本项目已有稿件正在生成")
    return snap


@router.post(P+"/scripts")
def produce(pid: str,body: Manuscript,tasks: BackgroundTasks,session=Depends(owner)):
    with store.database() as db:
        store.project(db,pid,session)
        request_hash = pipeline.fingerprint(body.model_dump())
        if body.request_id:
            old = db.execute("SELECT script,request_hash FROM script_plans WHERE project=? AND request_id=?",
                             (pid,body.request_id)).fetchone()
            if old:
                if request_hash!=old["request_hash"]:
                    raise HTTPException(409,"同一请求的稿件或参数已改变，请重新预览")
                return dict(id=old["script"],reused=True)
        snap = require_bound(db,pid,body.pack,session)
        preview = pipeline.preview(body.text,body.plan,body.count)
        if body.signature is not None and body.signature!=preview["signature"]:
            raise HTTPException(409,"管道或切片已变化，请重新预览")
        lines = preview["lines"]
        if body.readings is not None:
            maximum = body.plan.limit if "limit" in body.plan.before else 120
            if len(body.readings)!=len(lines) or any(not 0<len(t)<=maximum or not any(c.isalnum() for c in t)
                                                      for t in body.readings):
                raise HTTPException(422,"请检查每句预期读法")
            for line,text in zip(lines,body.readings):
                if text.strip()!=line["expected"]:
                    line["corrected"] = False
                line["expected"] = text.strip()
        config = dict(count=body.count,plan=body.plan.model_dump(),version=pipeline.VERSION,
                      whole_sentences=any(line["fragment"] for line in lines),
                      continuity=body.continuity and "continuity" in body.plan.after,
                      speaker=body.speaker and "speaker" in body.plan.after and not bool(snap["recipe"].get("voice")))
        if body.plan.auto_cut and not (config["speaker"] or config["continuity"]):
            raise HTTPException(422,"此音色没有可用评分项，无法自动送后期")
        config["order"] = [*body.plan.before,"synthesize","archive",
                           *(n for n in body.plan.after if config.get(n,True) and
                             (n!="warmth" or snap["recipe"]["gain"]))]
        sid = store.uid()
        db.execute("INSERT INTO scripts VALUES(?,?,?,?,?,'running',?,0,NULL)",
                   (sid,pid,body.pack,json.dumps(config),json.dumps(lines),store.INSTANCE))
        db.execute("INSERT INTO script_plans VALUES(?,?,?,?,?,?,?)",
                   (sid,body.text,json.dumps(preview["trace"]),preview["signature"],body.request_id,request_hash,pid))
        for i in range(len(lines)):
            scripts.allocate(db,sid,i,body.count)
    tasks.add_task(scripts.execute,pid,sid,session)
    return dict(id=sid)


S = P+"/scripts/{sid}"


@router.get(S+"/corpus")
def script_manifest(pid: str,sid: str,session=Depends(owner)):
    with store.database() as db:
        store.project(db,pid,session)
        return corpus.manifest(db,scripts.get(db,pid,sid))


@router.get(S+"/dry/{key}")
def script_dry(pid: str,sid: str,key: str,session=Depends(owner)):
    with store.database() as db:
        store.project(db,pid,session)
        store.require(db.execute("""SELECT 1 FROM readings r JOIN scripts s ON r.script=s.id
            WHERE s.project=? AND s.id=? AND r.id=?""",(pid,sid,key)).fetchone())
        return Response(corpus.dry(db,key)[0],media_type="audio/wav")


class Cut(Body):
    revision: int


@router.post(S+"/cut")
def cut_script(pid: str,sid: str,body: Cut,session=Depends(owner)):
    with store.database() as db:
        store.project(db,pid,session)
        job = scripts.get(db,pid,sid)
        store.check_revision(job,body.revision)
        return dict(asset=scripts.dry_cut(db,job))


@router.get(S)
def script_status(pid: str,sid: str,session=Depends(owner)):
    with store.database() as db:
        store.project(db,pid,session)
        return scripts.get(db,pid,sid)


@router.get(S+"/audio/{key}")
def script_audio(pid: str,sid: str,key: str,session=Depends(owner)):
    with store.database() as db:
        store.project(db,pid,session)
        wav = store.require(db.execute("""SELECT wav FROM readings r JOIN scripts s ON r.script=s.id
            WHERE s.project=? AND s.id=? AND r.id=? AND wav IS NOT NULL""",(pid,sid,key)).fetchone())[0]
        return Response(wav,media_type="audio/wav")


@router.get(S+"/sentence/{key}")
def sentence_audio(pid: str,sid: str,key: str,session=Depends(owner)):
    with store.database() as db:
        store.project(db,pid,session)
        wav = parent_sentences.listen(db,scripts.get(db,pid,sid),key)
        return Response(wav,media_type="audio/wav")


@router.post(S)
def edit_script(pid: str,sid: str,body: ScriptAction,tasks: BackgroundTasks,session=Depends(owner)):
    with store.database() as db:
        store.project(db,pid,session)
        job = scripts.get(db,pid,sid)
        store.check_revision(job,body.revision)
        if body.action=="pause" and job["status"]=="running":
            db.execute("UPDATE scripts SET status='pausing',revision=revision+1 WHERE id=?",(sid,))
            return dict(id=sid)
        if (job["status"] in ("running","pausing") or body.action=="pause"
                or (job["status"]=="interrupted")!=(body.action=="resume")):
            raise HTTPException(409,"任务状态已改变，请刷新或续跑")
        if body.line>=len(job["lines"]):
            raise HTTPException(422,"句号超出范围")
        line = job["lines"][body.line]
        if body.action in ("resume","redo","recheck"):
            job["config"].setdefault("edition",job["edition"])
            require_bound(db,pid,job["pack"],session)
            if body.action=="redo":
                for index in parent_sentences.siblings(job,body.line):
                    scripts.allocate(db,sid,index,job["config"]["count"])
                job["config"]["only"] = body.line
                job["config"]["rechecking"] = False
            elif body.action=="recheck":
                option = store.require(next((c for c in line["options"] if c["id"]==body.candidate),None))
                if not option["audio"] or line["selected"]==option["id"]:
                    raise HTTPException(422,"只能重检有干声且尚未选用的待复核候选")
                if option.get("whole") and not option["whole_ok"]:
                    job["config"]["retry_parent"] = option["whole"]
                elif not option["ok"] or option.get("review"):
                    corpus.dry(db,option["id"])
                    db.execute("UPDATE readings SET report=NULL WHERE id=?",(option["id"],))
                else:
                    raise HTTPException(422,"此候选无需复检")
                job["config"].update(only=body.line,rechecking=True)
            db.execute("""UPDATE scripts SET status='running',instance=?,revision=revision+1,
                config=?,error=NULL WHERE id=?""",(store.INSTANCE,json.dumps(job["config"]),sid))
            tasks.add_task(scripts.execute,pid,sid,session)
        else:
            if not job["cut"] and not job["summary"]["missing"] and (
                    body.action in ("rank","unlock") or (body.action=="pick" and body.candidate!=line["selected"])):
                # Preserve the last playable edition even if the user never pressed Play.
                scripts.dry_cut(db,job)
            if body.action=="pick":
                parent_sentences.pick(db,job,body.line,body.candidate,body.approval)
            elif body.action=="unlock":
                for index in parent_sentences.siblings(job,body.line):
                    job["lines"][index]["locked"] = False
            scripts.save_choices(db,job,None if body.action=="rank" else body.line)
    return dict(id=sid)

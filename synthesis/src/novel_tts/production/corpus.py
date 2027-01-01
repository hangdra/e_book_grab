"""Private, per-attempt audio checkpoints and audit trail for script jobs."""
import hashlib
import json

import numpy as np
from fastapi import HTTPException

from . import store, workflow


def digest(blob):
    return hashlib.sha256(blob).hexdigest()


def archive(key,wav,metrics,raw,model,prompt):
    rate,x = workflow.decode(wav)
    if rate!=metrics.get("rate") or len(raw)!=4*len(x):
        raise ValueError("模型返回的浮点语料与试听长度或采样率不符")
    samples = np.frombuffer(raw,"<f4")
    divisor = metrics.get("preview_divisor",1)
    if not np.isfinite(samples).all() or not np.isfinite(divisor) or divisor<1 or workflow.encode(rate,samples/divisor)!=wav:
        raise ValueError("原始语料无法还原模型试听，已阻止错误归档")
    if metrics.get("model_sha256",model)!=model:
        raise RuntimeError("model_changed")
    meta = dict(digest=digest(wav),pcm_sha256=digest(raw),metrics=metrics,model=model)
    with store.database() as db:
        db.execute("INSERT OR IGNORE INTO reading_steps VALUES(?,NULL,1,NULL,'[]')",(key,))
        db.execute("INSERT INTO reading_pcm VALUES(?,?,?)",(key,rate,raw))
        db.execute("UPDATE readings SET wav=? WHERE id=?",(wav,key))
        db.execute("UPDATE reading_steps SET checkpoint=? WHERE id=?",(json.dumps(meta),key))
        if prompt:
            prompt.persist(db)
    return meta


def dry(db,key):
    row = store.require(db.execute("""SELECT rate,raw,checkpoint FROM reading_pcm p
        JOIN reading_steps s ON s.id=p.id WHERE p.id=?""",(key,)).fetchone())
    meta = json.loads(row["checkpoint"])
    if digest(row["raw"])!=meta["pcm_sha256"]:
        raise HTTPException(409,"语料摘要不符，已停止复用")
    samples = np.frombuffer(row["raw"],"<f4")
    wav = workflow.encode(row["rate"],samples/meta["metrics"].get("preview_divisor",1))
    if digest(wav)!=meta["digest"]:
        raise HTTPException(409,"无法还原原始试听，请检查语料版本")
    return wav,meta


def save_report(db,key,wav,report):
    db.execute("INSERT OR IGNORE INTO reading_steps VALUES(?,NULL,1,NULL,'[]')",(key,))
    db.execute("UPDATE readings SET report=?,wav=? WHERE id=?",(json.dumps(report),wav,key))
    db.execute("UPDATE reading_steps SET history=json_insert(history,'$[#]',json(?)) WHERE id=?",
               (json.dumps(report),key))


def manifest(db,job):
    plan = store.require(db.execute("SELECT source,trace,signature FROM script_plans WHERE script=?",
                                    (job["id"],)).fetchone())
    audit = {key:json.loads(history) for key,history in db.execute("""SELECT r.id,a.history
        FROM readings r JOIN reading_steps a ON a.id=r.id WHERE r.script=?""",(job["id"],))}
    sentence_audit = {key:json.loads(history) for key,history in db.execute(
        "SELECT id,history FROM sentence_checks WHERE script=?",(job["id"],))}
    return dict(job=job,source=plan["source"],trace=json.loads(plan["trace"]),
                signature=plan["signature"],history=audit,sentence_history=sentence_audit)

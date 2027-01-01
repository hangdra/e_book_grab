"""One selection per natural sentence, with ordered references to private clips."""
import json
from itertools import groupby

import numpy as np
from fastapi import HTTPException

from ..services import sense_check
from . import corpus, evaluate, pipeline, selection, store, workflow


def groups(job):
    """Old manuscripts retain their original per-fragment selection policy."""
    lines = job["lines"]
    def key(i):
        if not job["config"].get("whole_sentences"):
            return i
        return lines[i]["paragraph"], lines[i]["parent"]
    for _,indices in groupby(range(len(lines)),key):
        yield list(indices)


def siblings(job,index):
    return next(indices for indices in groups(job) if index in indices)


def passes(options,selected=None):
    """Root order excludes retries. Follow previous even if callbacks arrived out of order."""
    roots = {}
    chosen = {}
    ordered = sorted(options,key=lambda o:o["slot"])
    for option in ordered:
        if not option["previous"]:
            roots[option["id"]] = len(roots)+1
    latest = dict(roots)
    for option in ordered:
        previous = option["previous"]
        if previous:
            if previous not in latest:
                continue
            latest[option["id"]] = latest[previous]
        number = latest[option["id"]]
        option["pass_number"] = number
        if option["ok"] and (number not in chosen or option["id"]==selected):
            chosen[number] = option
    return chosen


def combinations(job):
    for indices in groups(job):
        if len(indices)==1:
            continue
        lines = [job["lines"][i] for i in indices]
        if [l["fragment"] for l in lines]!=list(range(len(lines))):
            raise HTTPException(409,"父句缺片或序号不连续")
        lanes = [passes(l["options"],l["selected"]) for l in lines]
        for number in sorted(set.intersection(*(set(lane) for lane in lanes))):
            members = [lane[number] for lane in lanes]
            signature = pipeline.fingerprint(dict(script=job["id"],indices=indices,
                reading=[l["expected"] for l in lines],rule=evaluate.READING_RULE,
                clips=[(m["id"],m["pcm_sha256"]) for m in members]))
            yield signature,indices,members


def assemble(db,sid,indices,members):
    parts = []
    rate = length = 0
    for i,member in zip(indices,members,strict=True):
        row = store.require(db.execute("""SELECT rate,raw FROM reading_pcm p JOIN readings r ON p.id=r.id
            WHERE r.script=? AND r.line=? AND r.id=?""",(sid,i,member["id"])).fetchone())
        if rate and rate!=row["rate"]:
            raise ValueError("同一遍的片段采样率不同")
        if corpus.digest(row["raw"])!=member["pcm_sha256"]:
            raise ValueError("片段语料摘要不符")
        rate = row["rate"]
        x = np.frombuffer(row["raw"],"<f4")
        length += len(x)
        if length>rate*120:
            raise ValueError("单个父句超过 120 秒，请按语义换行")
        parts.append(x)
    x = np.concatenate(parts)
    return rate,x/max(1.,float(abs(x).max())/.999)


def check_text(lines,heard):
    text = "".join(l["expected"] for l in lines)
    if not isinstance(heard,str) or not heard.strip():
        return dict(ok=False,error="整句识别无结果，可用原音复检",retry=True)
    result = evaluate.compare(text,heard)
    status = result["verdict"]
    data = dict(ok=status=="读法一致",heard=heard,verdict=status,differences=result["differences"])
    if not data["ok"]:
        data["error"] = "整句核对不符，需补配或复检"
    elif any(l.get("corrected") for l in lines):
        from ..services.pronunciation import verdict
        word = verdict("".join(l["text"] for l in lines),text,heard)
        data["pronunciation"] = word
        if word=="读音不符":
            data.update(ok=False,error="整句纠音不符")
        elif word!="目标读音匹配":
            data.update(unverified=True,verdict=word)
    return data


def verify(job,guard):
    """Persist each bounded group separately. No writes or open transactions during ASR."""
    if not job["config"].get("whole_sentences"):
        return
    sid = job["id"]
    order = job["config"]["plan"]["after"]
    retry = job["config"].get("retry_parent")
    with store.database() as db:
        known = {r[0] for r in db.execute("SELECT id FROM sentence_checks WHERE script=?",(sid,))}
    pending = []
    def flush():
        clips = [(k,x,rate) for k,_,_,_,rate,x in pending if x is not None]
        heard = sense_check.recognize_many(clips) if clips and "verify" in order else {}
        for key,indices,members,result,rate,x in pending:
            lines = [job["lines"][i] for i in indices]
            if x is not None:
                result = (check_text(lines,heard.get(key)) if "verify" in order
                          else dict(ok=True,unverified=True,verdict="需完整听认父句"))
                if result["ok"] and "continuity" in order:
                    try:
                        result.update(selection.features(rate,x,"".join(l["expected"] for l in lines)))
                    except ValueError as exc:
                        result.update(ok=False,error=str(exc))
                result.update(rate=rate,samples=len(x))
            result.update(ids=[m["id"] for m in members],indices=indices,
                          digests=[m["pcm_sha256"] for m in members],
                          pass_number=members[0]["pass_number"],rule=evaluate.READING_RULE)
            with store.database() as db:
                db.execute("""INSERT INTO sentence_checks VALUES(?,?,?,json_array(json(?)))
                    ON CONFLICT(id) DO UPDATE SET report=excluded.report,
                    history=json_insert(history,'$[#]',json(excluded.report))""",
                    (key,sid,json.dumps(result),json.dumps(result)))
        pending.clear()
    seconds = 0
    for key,indices,members in combinations(job):
        if key in known and key!=retry:
            continue
        with store.database() as db:
            guard(db)
            try:
                rate,x = assemble(db,sid,indices,members)
                result = {}
            except ValueError as exc:
                result,rate,x = dict(ok=False,error=str(exc)),0,None
        if pending and x is not None and seconds+len(x)/rate>60:
            flush()
            seconds = 0
        pending.append((key,indices,members,result,rate,x))
        seconds += len(x)/rate if rate else 0
        if len(pending)>=8 or seconds>=60:
            flush()
            seconds = 0
    if pending:
        flush()


def attach(db,job):
    if not job["config"].get("whole_sentences"):
        return
    checks = {key:json.loads(report) for key,report in db.execute(
        "SELECT id,report FROM sentence_checks WHERE script=?",(job["id"],))}
    for indices in groups(job):
        if len(indices)>1:
            for i in indices:
                line = job["lines"][i]
                line["span"] = indices
                for c in line["options"]:
                    c["whole_ok"] = False
    for key,indices,members in combinations(job):
        check = checks.get(key)
        if check:
            manual = bool(check.get("unverified") or any(c.get("unverified") for c in members))
            for c in members:
                if manual and c.get("approval",{}).get("sentence")!=key:
                    c.pop("approval",None)
                c.update(whole=key,whole_ok=check["ok"],whole_verdict=check.get("error") or check.get("verdict"),
                         whole_heard=check.get("heard"),whole_manual=manual)
    job["sentences"] = checks


def bundle(job,index,candidate):
    indices = siblings(job,index)
    item = next((o for o in job["lines"][index]["options"] if o["id"]==candidate and o["ok"]),None)
    if not item or not item.get("whole_ok",True):
        raise HTTPException(422,"请选择同一遍完整且核对通过的候选")
    if len(indices)==1:
        return [(index,item)]
    return [(i,store.require(next((o for o in job["lines"][i]["options"]
                                  if o.get("whole")==item["whole"]),None))) for i in indices]


def choose(job,lines,voice,continuity):
    units,lookup = [],{}
    for indices in groups(job):
        head = lines[indices[0]]
        if len(indices)==1:
            units.append(head)
            continue
        unit = dict(head,question=lines[indices[-1]]["question"],options=[])
        for first in head["options"]:
            if not first.get("whole_ok"):
                continue
            related = bundle(job,indices[0],first["id"])
            members = [m for _,m in related]
            check = job["sentences"][first["whole"]]
            scores = [m.get("cosine") for m in members]
            approved = all(m.get("approval") or not (m.get("unverified") or m.get("whole_manual")) for m in members)
            proxy = dict(check,id=first["id"],unverified=not approved,
                         cosine=None if None in scores else sum(scores)/len(scores))
            unit["options"].append(proxy)
            lookup[first["id"]] = check["ids"]
        units.append(unit)
    result = []
    for indices,(key,cost) in zip(groups(job),selection.choose(units,voice,continuity),strict=True):
        ids = lookup[key] if key and len(indices)>1 else [key]*len(indices)
        result.extend((k,cost if i==0 else None) for i,k in enumerate(ids))
    return result


def assert_complete(job):
    for indices in groups(job):
        if len(indices)>1:
            first = indices[0]
            selected = [job["lines"][i]["selected"] for i in indices]
            members = bundle(job,first,selected[0])
            if selected!=[m["id"] for i,m in members] or any(
                    m.get("whole_manual") and not m.get("approval") for _,m in members):
                raise HTTPException(409,"父句不是同一遍或尚未完整听认")



def pick(db,job,index,candidate,note):
    members = bundle(job,index,candidate)
    for i,member in members:
        if member.get("unverified") or member.get("whole_manual"):
            approval = member.get("approval")
            if not approval or approval.get("sentence")!=member.get("whole"):
                if not note.strip():
                    raise HTTPException(422,"请听完未核对的候选并填写听认说明")
                row = db.execute("SELECT report,wav FROM readings WHERE id=?",(member["id"],)).fetchone()
                report = json.loads(row["report"])
                member["approval"] = report["approval"] = dict(note=note.strip(),revision=job["revision"]+1,
                                                               sentence=member.get("whole"))
                corpus.save_report(db,member["id"],row["wav"],report)
        job["lines"][i].update(selected=member["id"],locked=True)


def listen(db,job,key):
    check = store.require(job.get("sentences",{}).get(key))
    indices = check["indices"]
    members = [store.require(next((o for o in job["lines"][i]["options"]
                                   if o["id"]==mid and o.get("whole")==key),None))
               for i,mid in zip(indices,check["ids"],strict=True)]
    try:
        rate,x = assemble(db,job["id"],indices,members)
    except ValueError as exc:
        raise HTTPException(409,str(exc)) from exc
    return workflow.encode(rate,x)

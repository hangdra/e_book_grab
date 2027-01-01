"""Round-scoped tokens and anonymous listening copies at original gain."""
import secrets

from fastapi import HTTPException

from . import store


def prepare(db, pid, ids):
    if len(set(ids)) != len(ids):
        raise HTTPException(422, "请选择不同的候选")
    candidates = {}
    text = None
    for aid in ids:
        row = store.asset(db,pid,aid)
        origin = store.derived(db,pid,aid,"clone")
        if not origin or row["rate"] != 24000:
            raise HTTPException(422,"请选择 24 kHz 克隆候选")
        run = store.get_run(db,pid,origin[0])
        script = run["snapshot"]["config"]["clone"]["text"].strip()
        if text is not None and text != script:
            raise HTTPException(422,"盲听候选必须使用同一篇短稿")
        text = script
        if row["digest"] in candidates:
            raise HTTPException(422,"候选波形重复")
        candidates[row["digest"]] = (aid,row["wav"])
    return list(candidates.values())


def anonymize(candidates):
    # Keep historical loudness and peak columns empty for unmeasured audio.
    copies = [(secrets.token_hex(24), aid, data, None, None) for aid, data in candidates]
    secrets.SystemRandom().shuffle(copies)
    return copies


def history(db, pid):
    """Count distinct rounds per original recording or built-in speaker, including old choices."""
    rows = db.execute("""SELECT COALESCE(json_extract(s.config,'$.recipe.source'),
            json_extract(s.config,'$.recipe.voice')) AS voice_id,
            COUNT(DISTINCT CASE WHEN m.mark='promoted' THEN r.id END),
            COUNT(DISTINCT CASE WHEN r.chosen=b.token THEN r.id END)
        FROM rounds r JOIN ballots b ON b.round_id=r.id
        JOIN voice_samples s ON s.trial=r.id AND s.id=b.asset
        LEFT JOIN trial_marks m ON m.round_id=r.id AND m.token=b.token
        WHERE r.project=? AND (m.mark='promoted' OR r.chosen=b.token)
        GROUP BY voice_id""",(pid,))
    return {key: dict(promotions=count, wins=wins) for key,count,wins in rows}


def stats(history, key):
    return history.get(key, dict(promotions=0, wins=0))


def mark(db, pid, rid, token, value):
    store.require(db.execute("""SELECT 1 FROM voice_trials t JOIN ballots b ON b.round_id=t.id
        WHERE t.project=? AND t.id=? AND b.token=?""",(pid,rid,token)).fetchone())
    db.execute("""INSERT INTO trial_marks VALUES(?,?,?)
        ON CONFLICT(round_id,token) DO UPDATE SET mark=excluded.mark""",(rid,token,value))
    result = {"mark":value}
    if db.execute("SELECT 1 FROM rounds WHERE id=? AND project=? AND chosen IS NOT NULL",(rid,pid)).fetchone():
        counts = history(db,pid)
        result["history"] = {key: stats(counts,voice) for key,voice in db.execute("""
            SELECT b.token,COALESCE(json_extract(s.config,'$.recipe.source'),json_extract(s.config,'$.recipe.voice'))
            FROM ballots b JOIN voice_samples s ON s.trial=b.round_id AND s.id=b.asset
            WHERE b.round_id=?""",(rid,))}
    return result


def view(db,pid,rid):
    row = store.require(db.execute("SELECT chosen FROM rounds WHERE project=? AND id=?", (pid,rid)).fetchone())
    revealed = row["chosen"] is not None
    items = []
    for token,aid,like,natural in db.execute("""SELECT token,asset,similarity,naturalness FROM ballots
            WHERE round_id=? ORDER BY position""", (rid,)):
        entry = dict(token=token,similarity=like,naturalness=natural)
        if revealed:
            entry["asset"] = aid
        items.append(entry)
    result = dict(id=rid,chosen=row["chosen"],items=items)
    trial = db.execute("SELECT script,recipes FROM voice_trials WHERE id=? AND project=?", (rid,pid)).fetchone()
    if trial:
        import json
        result["script"] = trial[0]
        recipes = json.loads(trial[1])
        result["script_origin"] = recipes[0].get("script_origin")
        result["rejected"] = [dict(label=r["rejection"],name=r["name"] if result["chosen"] else "")
                              for r in recipes if r.get("rejection")]
        marks = dict(db.execute("SELECT token,mark FROM trial_marks WHERE round_id=?", (rid,)))
        for entry in items:
            entry["mark"] = marks.get(entry["token"],"neutral")
        if revealed:
            from .auditions import remaining_pool
            result["remaining"] = remaining_pool(db,pid,rid)
            counts = history(db, pid)
            for entry in items:
                config = db.execute("SELECT config FROM voice_samples WHERE trial=? AND id=?",
                                    (rid,entry["asset"])).fetchone()
                snapshot = json.loads(config[0])
                score = snapshot["metrics"].get("speaker", {})
                recipe = snapshot["recipe"]
                entry.update(stats(counts,recipe.get("source") or recipe.get("voice")))
                info = snapshot["metrics"].get("prompt")
                if info:
                    entry["prompt_bytes"] = info["bytes"]
                    entry["prompt_reused"] = info["reused"]
                entry.update(snapshot["recipe"], cosine=score.get("cosine"),
                             control_count=len(score.get("controls", [])),
                             score_mode=score.get("mode"), attempts=snapshot["metrics"].get("attempt",1),
                             model=snapshot["model"]["model"])
    return result


def choose_or_vote(db,pid,rid,token,field=None,value=None):
    current = view(db,pid,rid)
    if current["chosen"]:
        raise HTTPException(409,"此轮已揭晓")
    if not any(x["token"] == token for x in current["items"]):
        raise HTTPException(404,"无效的试听令牌")
    if field is None:
        db.execute("UPDATE rounds SET chosen=? WHERE id=?", (token,rid))
    elif field=="similarity":
        db.execute("UPDATE ballots SET similarity=? WHERE round_id=? AND token=?", (value,rid,token))
    else:
        db.execute("UPDATE ballots SET naturalness=? WHERE round_id=? AND token=?", (value,rid,token))
    return view(db,pid,rid)

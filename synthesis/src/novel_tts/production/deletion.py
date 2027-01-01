"""Plan and commit one project-scoped asset deletion under store.database()."""
import hashlib
import json

from fastapi import HTTPException

from . import store


def remove(db, project, aid, confirmation=None):
    pid = project["id"]
    children = {}
    assets = set()
    for key, parent in db.execute("SELECT id,parent FROM assets WHERE project=?", (pid,)):
        assets.add(key)
        children.setdefault(parent, []).append(key)
    if aid not in assets:
        raise HTTPException(404, "找不到该项目的素材")
    targets = set()
    pending = [aid]
    while pending:
        key = pending.pop()
        if key not in targets:
            targets.add(key)
            pending.extend(children.get(key, ()))

    # Reports may return their input as output. Never follow an edge upstream.
    dropped = set()
    partial = {}
    results = []
    for row in db.execute("SELECT * FROM runs WHERE project=?", (pid,)):
        rid = row["id"]
        snap = json.loads(row["snapshot"])
        inputs = snap["inputs"]
        references = (snap.get("speaker") or {}).get("references", [])
        pairs = list(db.execute("SELECT source,output FROM results WHERE run=?", (rid,)))
        cut = targets.intersection(inputs)
        cut.update(src for src, out in pairs if out in targets)
        if targets.intersection(references):
            cut.update(inputs)
        if not cut:
            continue
        if row["status"] in ("queued", "running", "cancelling"):
            raise HTTPException(409, "相关任务尚未结束，请先取消或等待完成")
        remaining = [key for key in inputs if key not in cut]
        results.extend((rid, src) for src, _ in pairs if src in cut)
        if not remaining:
            dropped.add(rid)
            continue
        # Preserve other clips in the batch, including their replay metadata.
        request = json.loads(row["request"])
        request["inputs"] = snap["inputs"] = remaining
        if snap.get("clone"):
            refs = snap["clone"]["references"]
            snap["clone"]["references"] = {k: refs[k] for k in remaining}
        partial[rid] = (json.dumps(request), json.dumps(snap))

    rounds = {rid for rid, key in db.execute(
        "SELECT r.id,b.asset FROM rounds r JOIN ballots b ON r.id=b.round_id WHERE r.project=?", (pid,))
        if key in targets}
    affected = dropped.union(partial)
    impact = dict(assets=sorted(targets), runs=sorted(dropped), batches=sorted(partial),
                  results=sorted(results), rounds=sorted(rounds), adopted=project["adopted"] in affected)
    identity = [pid, project["revision"], aid, impact]
    token = hashlib.sha256(json.dumps(identity).encode()).hexdigest()
    if confirmation is None:
        return dict(token=token, assets=len(targets), runs=len(dropped), batches=len(partial),
                    results=len(results), rounds=len(rounds), adopted=impact["adopted"])
    if confirmation != token:
        raise HTTPException(409, "关联数据已变化，请刷新后重新确认删除范围")

    db.executemany("DELETE FROM ballots WHERE round_id=?", [(r,) for r in rounds])
    db.executemany("DELETE FROM rounds WHERE project=? AND id=?", [(pid, r) for r in rounds])
    db.executemany("DELETE FROM results WHERE run=? AND source=?", results)
    db.executemany("UPDATE runs SET request=?,snapshot=? WHERE project=? AND id=?",
                   [(req, snap, pid, rid) for rid, (req, snap) in partial.items()])
    for table in ("corrections", "run_errors", "takes", "reviews", "edits"):
        db.executemany(f"DELETE FROM {table} WHERE run=?", [(rid,) for rid in dropped])
    db.executemany("DELETE FROM runs WHERE project=? AND id=?", [(pid, rid) for rid in dropped])
    for table in ("uploads", "clone_pcm"):
        db.executemany(f"DELETE FROM {table} WHERE asset=?", [(key,) for key in targets])
    db.executemany("DELETE FROM clone_prompts WHERE project=? AND source=?", [(pid,key) for key in targets])
    db.executemany("DELETE FROM take_clips WHERE source=?", [(key,) for key in targets])
    db.executemany("DELETE FROM assets WHERE project=? AND id=?", [(pid, key) for key in targets])
    adopted = None if project["adopted"] in dropped else project["adopted"]
    db.execute("UPDATE projects SET revision=revision+1,adopted=? WHERE id=?", (adopted, pid))
    return dict(deleted=sorted(targets), revision=project["revision"] + 1)

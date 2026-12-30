"""Read-only, fail-closed proof for natural batches with exhausted QC skips.

Ordinary successful batches use the existing completion path. This audit
runs only after an armed batch has naturally returned with QC failures. It
does not decode audio, mutate ledgers, or trust progress percentages.
"""
from __future__ import annotations

from contextlib import closing
import hashlib
import json
import sqlite3

from . import pool_corpus, identity

_QC_ISSUES = frozenset({"empty_audio","duration_too_short","duration_too_long",
                        "duration_runaway","repetition_loop","edge_silence_too_long","broadband_noise"})
_DENIED = "无法确认全部未发布分块均为真实终态质检跳过（或仍有未保存片段），已取消关机计划。"


def _ro(path):
    db=sqlite3.connect(path.resolve().as_uri()+"?mode=ro",uri=True,timeout=.5)
    db.row_factory=sqlite3.Row
    return db


def _valid_exhaustion(row, detail, engine_name=None, batch=None):
    proof=detail.get("terminal_retry_proof") or {}
    budget=proof.get("budget")
    recoveries=proof.get("full_budget_recovery_attempts")
    seeds=detail.get("seeds")
    rescue_required=proof.get("rescue_required",False)
    rescue=proof.get("rescue")
    actual_engine=proof.get("engine_name")
    capped = batch is not None and "qc_retries" in batch
    if capped:
        sense = proof.get("sense_failures")
        # Only a final audio QC failure can prove natural completion.
        if (type(sense) is not int or not 0 <= sense <= (batch["sense_retries"] if batch["sense_after"] else 0)
                or budget != sense + batch["qc_retries"] or rescue_required is not False):
            return False
    if (not isinstance(actual_engine,str) or not actual_engine
            or (engine_name and actual_engine!=engine_name)
            or (not capped and actual_engine=="qwen3tts" and rescue_required is not True)):
        return False
    if (type(budget) is not int or not 0<=budget<=(40 if capped else 10)
            or type(recoveries) is not int or recoveries not in {0,1}
            or proof.get("full_budget_recovery_pending") is not False
            or type(rescue_required) is not bool
            or not isinstance(seeds,list) or len(seeds)!=budget+1+recoveries+int(rescue_required)
            or row["attempts"]!=len(seeds) or row["retry_count"]!=len(seeds)-1):
        return False
    ordinary_seeds=seeds
    if rescue_required:
        if (not isinstance(rescue,dict) or rescue.get("mode")!="isolated_b1"
                or rescue.get("batch_size")!=1 or rescue.get("full_budget") is not True
                or rescue.get("status")!="failed"
                or rescue.get("attempt")!=len(seeds) or rescue.get("prior_seeds")!=seeds[:-1]
                or type(seeds[-1]) is not int or not 0<=seeds[-1]<2**32
                or rescue.get("seed")!=seeds[-1] or seeds[-1] in seeds[:-1]):
            return False
        ordinary_seeds=seeds[:-1]
    elif rescue is not None:
        return False
    # Official same-seed full capacity recovery is one actual trial but not
    # a new-seed budget slot. The final isolated B1 rescue, if required, must
    # also have actually failed before terminal publication.
    if not all(s is None for s in ordinary_seeds):
        if not all(type(s) is int and 0<=s<2**32 for s in ordinary_seeds):
            return False
        diffs=[(b-a)%(2**32) for a,b in zip(ordinary_seeds,ordinary_seeds[1:])]
        if diffs!=([0] if recoveries else [])+[1]*budget:
            return False
    reasons=set(str(row["reason"] or "").split(", "))
    source=proof.get("failure_source")
    error=detail.get("engine_error")
    if reasons=={"generation_cap_no_eos"}:
        metrics=detail.get("metrics") or {}
        return (source=="true_no_eos" and isinstance(error,str) and bool(error)
                and type(metrics.get("generation_limit")) is int and metrics["generation_limit"]>0
                and not metrics.get("graph_capacity_recovery"))
    return bool(reasons and reasons<=_QC_ISSUES and (
        (source=="audio_qc" and error is None) or
        (source=="engine_qc" and isinstance(error,str) and bool(error))))


def _valid_part_plan(detail, size):
    parts=detail.get("terminal_group_parts")
    if not isinstance(parts,list) or not parts:
        return None
    plan={}
    for local,part,key,reuse,slot in parts:
        if (type(local) is not int or not 0<=local<size or type(part) is not int or part<0
                or not isinstance(key,str) or not key or not isinstance(reuse,str)
                or type(slot) is not int or not 0<=slot<8 or (local,part) in plan):
            return None
        plan[local,part]=(key,reuse,slot)
    return plan


def _failed_chunk_plan(ctx,row,detail):
    """Bind a terminal row to the exact pinned chunk, config and part plan."""
    scope,group,group_hash,config,ident,key=json.loads(detail["approval_identity"])
    local,part=ident
    chapter,chunk=row["chapter"],row["chunk"]
    if (type(local) is not int or type(part) is not int or local<0 or part<0
            or group!=[chapter,chunk] or part!=row["part_index"]
            or pool_corpus.checkpoint_scope_path(scope)!=pool_corpus.checkpoint_scope_path(ctx["partial_dir"])):
        return None
    all_lines=ctx["meta"]["chapters"][str(chapter)]["sentences"]
    start=chunk*ctx["chunk_sentences"]
    lines=all_lines[start:start+ctx["chunk_sentences"]]
    if (not 0<=local<len(lines) or row["sentence_index"]!=start+local
            or row["raw_text"]!=lines[local] or row["sentence_md5"]!=identity.sentence_md5(lines[local])
            or row["book_revision"]!=ctx.get("failure_book_revision")
            or row["chapter_revision"]!=identity.chapter_md5(all_lines)
            or hashlib.sha1("\n".join(lines).encode("utf8")).hexdigest()[:16]!=group_hash):
        return None
    context=detail["approval_context"]
    cp=context["checkpoint"]
    expected_scope=pool_corpus.checkpoint_scope_path(scope)
    fmt,bitrate=pool_corpus.checkpoint_profile(ctx["job"]["format"],ctx["job"]["bitrate"])
    if (cp["scope"]!=expected_scope or cp["chapter"]!=chapter or cp["chunk"]!=chunk
            or cp["group_hash"]!=group_hash or cp["config_key"]!=config
            or cp["rate"]!=ctx["job"]["sample_rate"] or (cp["format"],cp["bitrate"])!=(fmt,bitrate)
            or pool_corpus.checkpoint_ids(expected_scope,chapter,chunk,group_hash,config,cp["rate"],fmt,bitrate)
                    !=(cp["owner"],cp["generation"])
            or context["key"]!=key or context["text"][:100]!=row["text"]):
        return None
    plan=_valid_part_plan(detail,len(lines))
    if plan is None or plan.get((local,part))!=(key,context["reuse_key"],context["slot"]):
        return None
    return cp,plan,(local,part)


def verify_qc_skips(batch,contexts,failure_path,pool_path):
    """Return a cancellation reason or None; exceptions also cancel at caller."""
    if (batch.get("retry_phase")!="idle" or batch.get("retry_selected_count")
            or not failure_path.is_file() or not pool_path.is_file()):
        return _DENIED
    by_task={}
    by_scope={}
    expected_ids=set()
    for ctx in contexts:
        job=ctx["job"];task=job["task_id"]
        tasks=set(ctx["tasks"]);published=set(ctx.get("published_chunks",()))
        failed=set(ctx.get("failed_chunks",()));ids=set(ctx.get("_failure_ids",()))
        failures=int(ctx.get("failure_count") or 0)
        if (task in by_task or "retry_selection" in ctx or len(tasks)!=len(ctx["tasks"])
                or len(tasks)!=job["total"] or len(published)!=job["done"]
                or published&failed or published|failed!=tasks
                or len(ids)!=failures or failures!=int(job.get("failure_count") or 0)
                or bool(failed)!=bool(ids) or bool(failed)!=(job["status"]=="completed_with_failures")
                or expected_ids&ids):
            return _DENIED
        scope=pool_corpus.checkpoint_scope_path(ctx["partial_dir"])
        if scope in by_scope:return _DENIED
        by_scope[scope]=tasks
        by_task[task]=ctx
        expected_ids.update(ids)
    if not expected_ids:return _DENIED
    items=batch["items"]
    if len(items)!=len(contexts) or {i["book_id"] for i in items}!={c["book_id"] for c in contexts}:
        return _DENIED
    for item in items:
        job=item["job"];ctx=by_task.get(job["task_id"])
        if (ctx is None or item["book_id"]!=ctx["book_id"] or item["variant_id"]!=ctx["variant"]
                or item["status"]!=ctx["job"]["status"]
                or any(job.get(k)!=ctx["job"].get(k) for k in
                       ("status","total","done","failure_count","finished_at"))):
            return _DENIED

    plans={};observed=set();failed_by_task={}
    with closing(_ro(failure_path)) as db:
        # Indexed by batch_id; all terminal rows must be present, exact and
        # still unresolved. Old failures in other batches are irrelevant.
        for row in db.execute("SELECT * FROM failures WHERE batch_id=?",(batch["id"],)):
            ctx=by_task.get(row["task_id"]);rid=row["id"]
            group=(row["chapter"],row["chunk"])
            if (ctx is None or rid not in ctx.get("_failure_ids",()) or rid in observed
                    or row["status"]!="unresolved" or row["resolution"] or row["sync_id"]
                    or row["book_id"]!=ctx["book_id"] or row["variant_id"]!=ctx["variant"]
                    or group not in ctx.get("failed_chunks",())):
                return _DENIED
            detail=json.loads(row["detail"])
            if not _valid_exhaustion(row,detail,ctx["job"].get("engine"),batch):return _DENIED
            bound=_failed_chunk_plan(ctx,row,detail)
            if bound is None:return _DENIED
            cp,plan,part=bound
            g=(row["task_id"],group)
            if g not in plans:plans[g]=(cp,plan,set())
            old_cp,old_plan,skips=plans[g]
            if cp!=old_cp or plan!=old_plan or part in skips:return _DENIED
            skips.add(part);observed.add(rid)
            failed_by_task.setdefault(row["task_id"],set()).add(group)
        if observed!=expected_ids:return _DENIED
        for task,ctx in by_task.items():
            if failed_by_task.get(task,set())!=set(ctx.get("failed_chunks",())):
                return _DENIED
        # Metadata only, once at conclusion; do not block on unrelated old
        # work, but fail closed if any chosen chunk still has a pending hard row.
        for row in db.execute("SELECT identity FROM retry_failures"):
            scope,group,*rest=json.loads(row["identity"])
            if tuple(group) in by_scope.get(pool_corpus.checkpoint_scope_path(scope),()):
                return "选中任务仍有待硬质检重试记录，已取消关机计划。"
    with closing(_ro(pool_path)) as db:
        for row in db.execute("""SELECT c.scope,c.chapter,c.chunk FROM pending_slow s
            JOIN pending_chunks c USING(owner,generation) WHERE s.state='pending'"""):
            if (row["chapter"],row["chunk"]) in by_scope.get(row["scope"],()):
                return "选中任务仍有待尾部择优记录，已取消关机计划。"
        # In each skipped block, account for EVERY planned occurrence, not
        # merely the failed one. Other parts must reference committed assets
        # with matching keys, profile and sample geometry. No audio BLOB read.
        for cp,plan,skips in plans.values():
            refs=set()
            header=db.execute("SELECT * FROM pending_chunks WHERE owner=? AND generation=?",
                              (cp["owner"],cp["generation"])).fetchone()
            if (header is not None and any(header[k]!=cp[k] for k in cp)
                    or header is None and set(plan)!=skips):
                return _DENIED
            for row in db.execute("""SELECT p.sentence,p.part,p.key,p.reuse_key,p.slot,p.count,
                a.start,a.count AS asset_count,k.count AS pack_count,k.rate,k.format,k.bitrate,k.bytes
                FROM pending_parts p JOIN assets a ON a.id=p.asset JOIN packs k ON k.id=a.pack
                WHERE p.owner=? AND p.generation=?""",(cp["owner"],cp["generation"])):
                ident=(row["sentence"],row["part"])
                if (ident in refs or ident in skips
                        or plan.get(ident)!=(row["key"],row["reuse_key"],row["slot"])
                        or row["count"]!=row["asset_count"] or row["count"]<=0
                        or row["start"]<0 or row["start"]+row["count"]>row["pack_count"]
                        or row["bytes"]<=0 or (row["rate"],row["format"],row["bitrate"])
                              !=(cp["rate"],cp["format"],cp["bitrate"])):
                    return _DENIED
                refs.add(ident)
            if refs|skips!=set(plan):return _DENIED
    return None

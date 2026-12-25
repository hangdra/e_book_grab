"""Read-only, paged view of actual hard failures and durable soft candidates.

A list response never reads PCM/BLOBs, mutates the failure ledger, or starts TTS.
Only an explicit preview request resolves an existing authorized occurrence/log.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import tempfile
from contextlib import ExitStack, closing
from pathlib import Path
from functools import lru_cache

from ..platform import audio, paths
from . import failure_store, pool_corpus, quality
from .asset_pool import _hash_pcm

_KINDS=("manual_approved","slow_pending","hard_pending","terminal")
_HEX64=re.compile(r"[0-9a-f]{64}\Z")
_SOFT_ID=re.compile(r"soft-([0-9a-f]{64})-([0-9a-f]{64})-([0-9]{1,10})-([0-9]{1,10})\Z")
_HARD_ID=re.compile(r"hard-([0-9a-f]{64})\Z")
_MAX_PREVIEW_BYTES=64*1024*1024


def _db(stack,path,table):
    path=Path(path).resolve()
    if not path.is_file():return None
    db=stack.enter_context(closing(sqlite3.connect(path.as_uri()+"?mode=ro",uri=True,timeout=.5)))
    db.row_factory=sqlite3.Row
    db.execute("BEGIN")
    if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",(table,)).fetchone() is None:return None
    return db


def _canonical_path(path):return pool_corpus.checkpoint_scope_path(path)


def _scope_rules(lib,book_id,task_id):
    """None = all scopes; [] = no known selected scope. No book migration."""
    if book_id:lib.validate_id(book_id)
    if not task_id:
        if not book_id:return None
        directory=lib.locate(book_id)
        return [("prefix",_canonical_path(directory/"voices")+os.sep,None)] if directory else []
    with lib._BATCH_LOCK:
        record=lib._batch_record() or {}
        belongs=str(record.get("id") or "")==task_id
        items=[dict(book_id=str(x.get("book_id") or ""),variant=str(x.get("variant_id") or record.get("variant_id") or ""),
                    chapters=list(x.get("chapters") or [])) for x in (record.get("items") or [])
               if isinstance(x,dict) and (belongs or str((x.get("job") or {}).get("task_id") or "")==task_id)]
    rules=[]
    wanted_dir=lib.locate(book_id) if book_id else None
    for item in items:
        directory=lib.locate(item["book_id"])
        if directory is None or (book_id and (wanted_dir is None or _canonical_path(directory)!=_canonical_path(wanted_dir))):continue
        try:variant=lib.validate_variant(item["variant"])
        except ValueError:continue
        chapters=sorted({int(i) for i in item["chapters"] if isinstance(i,int) and i>=0})
        if not chapters:continue
        rules.append(("exact",_canonical_path(directory/"voices"/variant/"partial"),chapters))
    return rules


def _where(rules,scope,chapter):
    if rules is None:return "1",[]
    if not rules:return "0",[]
    # pending_slow stores canonical paths; retry_failures retains the original
    # spelling. Windows case-insensitive paths must match both ledgers.
    scope=f"lower({scope})" if os.name=="nt" else scope
    clauses=[];args=[]
    for mode,value,chapters in rules:
        if mode=="prefix":
            clauses.append(f"substr({scope},1,?)=?");args.extend((len(value),value))
        else:
            clauses.append(f"({scope}=? AND {chapter} IN (SELECT value FROM json_each(?)))")
            args.extend((value,json.dumps(chapters)))
    return "("+" OR ".join(clauses)+")",args


def _directory_map(lib):
    # Index metadata alone; do not read/migrate every book's contents.
    directories={}
    with lib._INDEX_LOCK:
        books=list((lib._load_index().get("books") or {}).items())
    for book_id,entry in books:
        if not isinstance(entry,dict):continue
        raw=Path(str(entry.get("dir") or ""))
        if not raw.name:continue
        if not raw.is_absolute():raw=lib._root()/raw
        try:directories.setdefault(_canonical_path(raw),[]).append(book_id)
        except (OSError,ValueError):continue
    return directories


def _location(lib,scope,chapter,chunk,local,part,group_hash,dirs,cache,preferred=""):
    # Only recover text from a *matching original chunk hash*. If a revision
    # changed, do not invent a chapter/sentence association for an old asset.
    pos=dict(book_id=None,book_name="未登记或已移除书籍",variant_id="",chapter=chapter,
             chapter_title="",chunk=chunk,sentence_index=None,part_index=part,raw_text="",text="",stale=True)
    path=Path(scope)
    if path.name.lower()!="partial" or path.parent.parent.name.lower()!="voices":return pos
    directory=path.parent.parent.parent
    variant=path.parent.name;pos["variant_id"]=variant
    ids=dirs.get(_canonical_path(directory),[])
    if not ids:return pos
    book=preferred if preferred in ids else ids[0]
    key=book,variant
    saved=cache.get(key)
    if saved is None:
        meta=lib._read_book(book) or {}
        # Prefer pinned canonical ID when multiple historical names share a directory.
        pinned=str(meta.get("id") or "")
        if preferred not in ids and pinned in ids:book=pinned
        try:
            voices=json.loads(lib._voices_file(directory).read_text("utf8"))
            entry=(voices.get("voices") or {}).get(variant) or {}
        except (OSError,ValueError,TypeError,AttributeError):entry={}
        saved=(book,meta,lib._entry_chunk_sentences(entry,meta))
        cache[key]=saved
    book,meta,size=saved
    pos.update(book_id=book,book_name=str(meta.get("name") or book))
    if not meta or type(chapter) is not int or type(chunk) is not int or not 1<=size<=100 or chunk<0:return pos
    meta_ch=(meta.get("chapters") or {}).get(str(chapter)) or {}
    pos["chapter_title"]=str(meta_ch.get("title") or "")
    sentences=meta_ch.get("sentences") or []
    first=chunk*size;group=sentences[first:first+size]
    if not group or lib._hash_sentences(group)!=group_hash or not 0<=local<len(group):return pos
    raw=str(group[local]);pos.update(sentence_index=first+local,raw_text=raw,text=raw,stale=False)
    return pos



@lru_cache(maxsize=2048)
def _verified_part(raw,before,after,engine,config,key,part,slot,reuse_key):
    # Exact existing occurrence hashes only. The tiny context is all the
    # original plan consumes; no model, audio read or full-book hashing.
    from . import quality_review
    meta={"chapters":{"0":{"sentences":[before,raw,after]}}}
    pos=dict(raw_text=raw,sentence_index=1,chapter=0,engine=engine)
    try:
        plan=quality_review._part_plan(None,pos,meta,{},config,key,part,slot,reuse_key)
        return plan["text"],int(plan["parts"])
    except (ValueError,TypeError,KeyError,IndexError):
        return None


def _unknown_part(item):
    item.update(part_text=None,part_count=None,part_text_verified=False,preview_scope="unknown")
    return item


def _display_part(item,meta,entry,config,key,slot=None,reuse_key=None):
    _unknown_part(item)
    if item.get("stale") or not isinstance(item.get("part_index"),int):return item
    if not isinstance(config,str) or not 1<=len(config)<=128 or not isinstance(key,str) or not _HEX64.fullmatch(key):return item
    if reuse_key is not None and (not isinstance(reuse_key,str) or not _HEX64.fullmatch(reuse_key)):return item
    if slot is not None and (type(slot) is not int or not 0<=slot<8):return item
    try:
        lines=meta["chapters"][str(item["chapter"])]["sentences"]
        i=item["sentence_index"];part=item["part_index"]
        if type(i) is not int or not 0<=i<len(lines) or lines[i]!=item.get("raw_text") or part<0:return item
        plan=_verified_part(lines[i],lines[i-1] if i else "",lines[i+1] if i+1<len(lines) else "",
                            str(entry.get("engine") or ""),config,key,part,slot,reuse_key)
        if plan is not None:
            text,count=plan
            if 0<=part<count:
                item.update(part_text=text,part_count=count,part_text_verified=True,
                            preview_scope="sentence" if count==1 else "part")
    except (KeyError,TypeError,ValueError,IndexError,AttributeError):pass
    return item


def _display_location(lib,item,cache,config,key,slot=None,reuse_key=None):
    _unknown_part(item)
    if item.get("stale") or not item.get("book_id"):return item
    ident=(item["book_id"],item.get("variant_id"))
    cached=cache.get(ident)
    if cached is None:
        try:cached=(lib._read_book(ident[0]),lib.variant_entry(*ident))
        except (OSError,ValueError,KeyError,TypeError):cached=({}, {})
        cache[ident]=cached
    return _display_part(item,*cached,config,key,slot,reuse_key)


def _display_hard(lib,item,detail,ledger,dirs,locations,plans):
    _unknown_part(item)
    try:
        scope,group,group_hash,config,ident,key=json.loads(ledger)
        chapter,chunk=map(int,group);local,part=map(int,ident)
        pos=_location(lib,scope,chapter,chunk,local,part,group_hash,dirs,locations,item.get("book_id") or "")
        if pos["stale"] or any(pos[k]!=item.get(k) for k in ("book_id","variant_id","chapter","chunk","sentence_index","part_index","raw_text")):return item
        context=detail.get("approval_context") or {}
        if context.get("key",key)!=key:return item
        return _display_location(lib,item,plans,config,key,context.get("slot"),context.get("reuse_key"))
    except (ValueError,TypeError,KeyError,IndexError,AttributeError,OSError):return item


def display_approved_part(lib,item,audit,meta,entries):
    _unknown_part(item)
    # The history row may outlive the book revision. Do not invent a split
    # from a changed chapter even if its old audit still has a text string.
    try:
        cp=audit["checkpoint"];book=item["book_id"];variant=item["variant_id"]
        if not meta or meta.get("md5")!=audit.get("book_revision") or not audit.get("book_revision"):return item
        entry=entries.get((book,variant))
        if entry is None:entry=entries[(book,variant)]=lib.variant_entry(book,variant)
        size=lib._entry_chunk_sentences(entry,meta);chunk,local=divmod(item["sentence_index"],size)
        lines=meta["chapters"][str(item["chapter"])]["sentences"]
        if (cp["chapter"]!=item["chapter"] or cp["chunk"]!=chunk or cp["config_key"]!=audit["config_key"] or
            cp["group_hash"]!=lib._hash_sentences(lines[chunk*size:(chunk+1)*size]) or
            _canonical_path(cp["scope"])!=_canonical_path(lib._variant_dir(book,variant)/"partial")):return item
        return _display_part(item,meta,entry,cp["config_key"],audit["key"],audit.get("slot"),audit.get("reuse_key"))
    except (ValueError,TypeError,KeyError,IndexError,AttributeError,OSError,ZeroDivisionError):return item


def _log_wav(value):
    # The value originates exclusively from a ledger record, never a client
    # path. Restrict to regular WAVs in the exact TTS failure-log directory.
    root=(paths.data_dir()/"logs"/"tts-failed").resolve()
    for candidate in str(value or "").split(" / "):
        if not candidate.strip():continue
        try:
            path=Path(candidate.strip())
            if not path.is_absolute() and path.name==str(path):path=root/path
            path=path.resolve()
            if path.parent!=root or path.suffix.lower()!=".wav":continue
            stat=path.stat()
            if path.is_file() and 44<=stat.st_size<=_MAX_PREVIEW_BYTES:return path
        except (OSError,ValueError):continue
    return None


def _attach_pool(db):
    """Read-only indexed reconciliation of a crash-stale hard ledger row.

    A successful pending ref is authoritative, even if a process died before
    removing its old hard-failure identity from the other database.
    """
    path=(pool_corpus.root()/"pool.sqlite3").resolve()
    if not path.is_file():return ""
    db.execute("ATTACH DATABASE ? AS quality_pool",(path.as_uri()+"?mode=ro",))
    tables={r[0] for r in db.execute("SELECT name FROM quality_pool.sqlite_master WHERE type='table'")}
    if not {"pending_chunks","pending_parts","assets","packs"}.issubset(tables):return ""
    scope="lower(json_extract(retry_failures.identity,'$[0]'))" if os.name=="nt" else "json_extract(retry_failures.identity,'$[0]')"
    return f""" AND NOT EXISTS(SELECT 1 FROM quality_pool.pending_chunks c JOIN quality_pool.pending_parts q USING(owner,generation)
        JOIN quality_pool.assets a ON a.id=q.asset JOIN quality_pool.packs p ON p.id=a.pack
        WHERE c.scope={scope} AND c.chapter=json_extract(retry_failures.identity,'$[1][0]')
          AND c.chunk=json_extract(retry_failures.identity,'$[1][1]') AND c.group_hash=json_extract(retry_failures.identity,'$[2]')
          AND c.config_key=json_extract(retry_failures.identity,'$[3]') AND q.sentence=json_extract(retry_failures.identity,'$[4][0]')
          AND q.part=json_extract(retry_failures.identity,'$[4][1]') AND q.key=json_extract(retry_failures.identity,'$[5]')
          AND a.count=q.count AND a.count>0 AND a.start>=0 AND a.start+a.count<=p.count AND p.bytes>0)"""


def terminal_soft_conflicts(lib,rows):
    """Do not permit an old terminal action to supersede a currently pinned
    valid soft candidate for that same original sentence/revision.
    """
    wanted=[];cache={}
    for row in rows:
        if row.get("status")!="unresolved" or not row.get("book_id") or not row.get("variant_id"):continue
        try:
            book=row["book_id"];variant=lib.validate_variant(row["variant_id"]);key=book,variant
            if key not in cache:
                directory=lib.locate(book);meta=lib._read_book(book) or {}
                if directory is None or not meta:cache[key]=None;continue
                try:entry=(json.loads(lib._voices_file(directory).read_text("utf8")).get("voices") or {}).get(variant) or {}
                except (OSError,ValueError,TypeError,AttributeError):entry={}
                cache[key]=(_canonical_path(directory/"voices"/variant/"partial"),meta,lib._entry_chunk_sentences(entry,meta))
            value=cache[key]
            if value is None:continue
            scope,meta,size=value;ch=int(row["chapter"]);index=int(row["sentence_index"])
            lines=((meta.get("chapters") or {}).get(str(ch)) or {}).get("sentences") or []
            if not 1<=size<=100 or not 0<=index<len(lines) or lines[index]!=row.get("raw_text"):continue
            chunk,local=divmod(index,size);group=lines[chunk*size:(chunk+1)*size]
            wanted.append((row["id"],scope,ch,chunk,lib._hash_sentences(group),local))
        except (KeyError,TypeError,ValueError,OSError):continue
    conflicts=set()
    if not wanted:return conflicts
    with ExitStack() as stack:
        db=_db(stack,pool_corpus.root()/"pool.sqlite3","pending_slow")
        if db is None:return conflicts
        manual=db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='quality_approvals'").fetchone()
        for first in range(0,len(wanted),100):
            block=wanted[first:first+100];sql=",".join("(?,?,?,?,?,?)" for _ in block)
            clause="""EXISTS(SELECT 1 FROM pending_slow s WHERE s.owner=c.owner AND s.generation=c.generation
                       AND s.sentence=w.sentence AND s.state='pending')"""
            if manual:
                clause+=""" OR EXISTS(SELECT 1 FROM quality_approvals q JOIN pending_parts p
                      ON p.owner=q.owner AND p.generation=q.generation AND p.sentence=q.sentence
                      AND p.part=q.part AND p.asset=q.asset
                      WHERE q.owner=c.owner AND q.generation=c.generation AND q.sentence=w.sentence)"""
            conflicts.update(r[0] for r in db.execute(f"""WITH wanted(id,scope,chapter,chunk,group_hash,sentence) AS (VALUES {sql})
              SELECT DISTINCT w.id FROM wanted w JOIN pending_chunks c ON c.scope=w.scope AND c.chapter=w.chapter
                AND c.chunk=w.chunk AND c.group_hash=w.group_hash WHERE ({clause})""",[v for x in block for v in x]))
    return conflicts


def _hard_id(identity):return "hard-"+hashlib.sha256(identity.encode("utf8")).hexdigest()
def _soft_id(row):return f"soft-{row['owner']}-{row['generation']}-{row['sentence']}-{row['part']}"


def _diagnostic(db,chain):
    if db is None or not isinstance(chain,str) or not re.fullmatch(r"[0-9a-f]{32}",chain):return None
    if db.execute("SELECT 1 FROM sqlite_master WHERE name='quality_audio' AND type='table'").fetchone() is None:return None
    row=db.execute("SELECT attempt,seed,path,status FROM quality_audio WHERE chain=?",(chain,)).fetchone()
    return dict(row) if row else None


_CAPTURE_NOTES={"no_pcm":"未返回有效PCM（如未出现EOS），无法试听", "queue_skipped":"诊断内存队列已满，未留存此音频",
    "queued":"真实失败音频待后台保存或尚未完成", "disk_quota":"诊断日志已达到容量上限，未留存",
    "disk_low":"系统磁盘余量不足，未留存", "capture_disabled":"失败诊断音频保存已关闭",
    "invalid_pcm":"原始PCM无效，无法保存可试听音频", "write_failed":"诊断音频保存失败"}


def _failure_audio(db,chain,legacy_path,status):
    meta=_diagnostic(db,chain)
    if meta and _log_wav(meta.get("path")) is not None:
        note=f"第 {meta['attempt']} 次实际硬质检失败音频"+(f"（seed {meta['seed']}）" if meta.get("seed") is not None else "")
        return meta["path"],note,meta["attempt"]
    if _log_wav(legacy_path) is not None:return legacy_path,"已有失败日志音频",None
    if meta:status=meta.get("status") or status
    return None,_CAPTURE_NOTES.get(status,"历史记录未留存失败音频，不能补造"),None


def _with_audio(item,available,note=None,attempt=None):
    item["audio_available"]=bool(available)
    item["audio_note"]=note or ("当前已持久候选音频" if available else "无可试听音频")
    if attempt is not None:item["audio_attempt"]=attempt
    item.pop("diagnostic_chain",None)
    # No client-controlled file path, asset id or activation URL.
    item.pop("failed_path",None)
    item["audio_url"]=("/api/v1/reader/batch/quality-issues/"+item["id"]+"/audio") if available else None
    return item


def _num(value):
    return float(value) if isinstance(value,(int,float)) and not isinstance(value,bool) and -float("inf")<value<float("inf") else None


def _hard_metric_text(metrics,issues=()):
    """Only report recorded actual limits; no guessing historical settings."""
    if not isinstance(metrics,dict):return ""
    duration=_num(metrics.get("duration_sec"));limit=_num(metrics.get("max_allowed_sec"));units=_num(metrics.get("spoken_units"))
    actual=_num(metrics.get("sec_per_char"));minimum=_num(metrics.get("min_sec_per_char"));base=_num(metrics.get("max_sec_per_char"))
    if duration is not None and limit is not None and limit>0 and ("duration_too_long" in issues or not issues):
        text=f"硬质检总时长：实际 {duration:.3f}s / 允许上限 {limit:.3f}s"
        if units and units>0:text+=f"（该句折合 {limit/units:.3f} 秒/字"+(f"，基础上限 {base:.3f} 秒/字" if base is not None else "")+"）"
        if duration>limit:text+=f"，超 {duration-limit:.3f}s（{(duration/limit-1)*100:.1f}%）"
        return text
    if "duration_too_short" in issues and actual is not None and minimum is not None and minimum>0:
        return f"硬质检语速：实际 {actual:.3f} 秒/字 / 下限 {minimum:.3f} 秒/字，低 {max(0.,minimum-actual):.3f} 秒/字"
    if "generation_cap_no_eos" in issues and _num(metrics.get("generation_limit")) is not None:
        cap=metrics["generation_limit"];requested=metrics.get("requested_limit")
        return f"到达 {cap} 帧仍未出现EOS"+(f"（请求上限 {requested} 帧）" if _num(requested) is not None else "")
    return ""


def _hard_pending(row,lib,dirs,cache,preferred,db,plans):
    key=row["identity"];scope,group,group_hash,_config,ident,_part_key=json.loads(key)
    detail=json.loads(row["payload"]);issues=detail.get("issues") or [];seeds=detail.get("seeds") or []
    chapter,chunk=map(int,group);local,part=map(int,ident)
    item=_location(lib,scope,chapter,chunk,local,part,group_hash,dirs,cache,preferred)
    item.update(id=_hard_id(key),kind="hard_pending",label="硬质检不合格",status="pending_retry",actionable=False,
                reason=", ".join(map(str,issues)) or "quality_error",message="已实际失败，等待任务尾部重试",
                attempts=len(seeds),retry_count=max(0,len(seeds)-1),detail={"seeds":seeds,"budget":detail.get("budget"),"metrics":detail.get("metrics") or {}})
    if detail.get("engine_error"):item["message"]+="："+str(detail["engine_error"])
    metric=_hard_metric_text(detail.get("metrics") or {},issues)
    if metric:item["message"]+="；"+metric
    path,note,attempt=_failure_audio(db,detail.get("diagnostic_chain"),detail.get("failed_path"),detail.get("audio_capture_status"))
    item=_with_audio(item,path is not None,note,attempt)
    from . import quality_review
    item.update(quality_review.hard_offer(item,db,detail,detail.get("diagnostic_chain"),key))
    return _display_hard(lib,item,detail,key,dirs,cache,plans)


def _slow_pending(row,lib,dirs,cache,preferred,plans):
    item=_location(lib,row["scope"],row["chapter"],row["chunk"],row["sentence"],row["part"],row["group_hash"],dirs,cache,preferred)
    best=float(row["best_rate"]);attempts=int(row["attempts"])
    try:assessment=json.loads(row["assessment"] or "{}")
    except (KeyError,IndexError,TypeError,ValueError):assessment={}
    if not isinstance(assessment,dict):assessment={}
    recorded=_num(assessment.get("threshold_sec_per_char"));recorded=recorded if recorded and recorded>0 else None
    threshold=recorded if recorded is not None else quality.slow_sec_per_char()
    delta=best-threshold;percentage=delta/threshold*100
    comparison=(f"超出 {delta:.3f} 秒/字（{percentage:.1f}%）" if delta>0 else
                f"未超出（差 {abs(delta):.3f} 秒/字）")
    source="实际择优通过阈值" if recorded is not None else "历史阈值未记录；按当前规则对照阈值"
    duration=_num(assessment.get("duration_sec"));units=_num(assessment.get("spoken_units"))
    basis=(f"{duration:.3f}s÷{units:g}个可发声字" if duration is not None and units and units>0 else "总时长÷可发声字数")
    message=f"候选 {best:.3f} 秒/字；{source} ≤ {threshold:.3f} 秒/字，{comparison}。计算：{basis}。"
    hard=_hard_metric_text(assessment)
    message+="已通过硬质检"+("（"+hard+"）" if hard else "（历史具体上限未记录）")+"；等待任务尾部择优"
    item.update(id=_soft_id(row),kind="slow_pending",label="语速不合格",status="pending_selection",actionable=False,
                reason="speech_too_slow",message=message,attempts=1+attempts,retry_count=attempts,
                detail={"best_rate":best,"budget":row["budget"],"base_seed":row["base_seed"],
                        "threshold_sec_per_char":threshold,"threshold_source":"recorded" if recorded is not None else "current_rule_reference",
                        "delta_sec_per_char":delta,"delta_percent":percentage,"assessment":assessment})
    item=_with_audio(item,bool(row["audio_present"]))
    from . import quality_review
    item.update(quality_review.soft_offer(item,row))
    return _display_location(lib,item,plans,row["config_key"],row["candidate_key"],row["candidate_slot"],row["candidate_reuse_key"])


def list_issues(lib,*,offset=0,limit=50,status="unresolved",book_id="",task_id="",kind="all"):
    if status not in {"unresolved","resolved","all","active_review","manual_approved"}:raise ValueError("invalid quality issue status")
    if kind not in (*_KINDS,"all"):raise ValueError("invalid quality issue kind")
    offset=max(0,int(offset));limit=max(1,min(200,int(limit)))
    rules=_scope_rules(lib,book_id,task_id)
    counts=dict.fromkeys(_KINDS,0);items=[];skip=offset;remaining=limit
    dirs=None;location_cache={};part_plans={}
    def room(kind_name):
        nonlocal skip
        if kind not in ("all",kind_name):return 0
        if skip>=counts[kind_name]:skip-=counts[kind_name];return 0
        return remaining
    from . import quality_regen
    if status in ("active_review","all","manual_approved","resolved"):
        include=kind in ("all","manual_approved")
        n,approved=quality_regen.page(lib,rules,skip,remaining if include else 0)
        counts["manual_approved"]=n
        if include:
            if skip>=n:skip-=n
            else:items.extend(approved);remaining-=len(approved);skip=0
    with ExitStack() as stack:
        fdb=_db(stack,lib._failure_file(),"failures")
        if status not in ("resolved","manual_approved"):
            pdb=_db(stack,pool_corpus.root()/"pool.sqlite3","pending_slow")
            if pdb is not None:
                clause,args=_where(rules,"c.scope","c.chapter")
                common=""" FROM pending_slow s JOIN pending_chunks c ON c.owner=s.owner AND c.generation=s.generation
                  JOIN pending_parts p ON p.owner=s.owner AND p.generation=s.generation AND p.sentence=s.sentence AND p.part=s.part
                  WHERE s.state='pending' AND """+clause
                counts["slow_pending"]=int(pdb.execute("SELECT count(*)"+common,args).fetchone()[0])
                if room("slow_pending"):
                    if dirs is None:dirs=_directory_map(lib)
                    has_assessment=pdb.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='pending_slow_quality'").fetchone()
                    assessment_sql=("(SELECT z.assessment FROM pending_slow_quality z WHERE z.owner=s.owner AND z.generation=s.generation AND z.sentence=s.sentence AND z.part=s.part)" if has_assessment else "NULL")
                    sql="""SELECT s.owner,s.generation,s.sentence,s.part,s.base_seed,s.budget,s.attempts,s.best_rate,
                        p.asset AS candidate_asset,p.seed AS candidate_seed,p.key AS candidate_key,p.slot AS candidate_slot,
                        p.reuse_key AS candidate_reuse_key,c.config_key,c.scope,c.chapter,c.chunk,c.group_hash,EXISTS(SELECT 1 FROM assets a JOIN packs k ON k.id=a.pack
                        WHERE a.id=p.asset AND a.count=p.count AND a.count>0 AND a.start>=0 AND a.start+a.count<=k.count
                        AND k.bytes>0 AND k.bytes<=? AND k.rate>0 AND k.count<=k.rate*600 AND k.format IN ('opus','wav','flac')) AS audio_present, """+assessment_sql+" AS assessment"+common+" ORDER BY s.owner,s.generation,s.sentence,s.part LIMIT ? OFFSET ?"
                    rows=pdb.execute(sql,[_MAX_PREVIEW_BYTES,*args,remaining,skip])
                    for row in rows:items.append(_slow_pending(row,lib,dirs,location_cache,book_id,part_plans));remaining-=1
                    skip=0
            if fdb is not None and fdb.execute("SELECT 1 FROM sqlite_master WHERE name='retry_failures' AND type='table'").fetchone():
                clause,args=_where(rules,"json_extract(identity,'$[0]')","json_extract(identity,'$[1][0]')")
                where=" WHERE "+clause+_attach_pool(fdb)
                counts["hard_pending"]=int(fdb.execute("SELECT count(*) FROM retry_failures"+where,args).fetchone()[0])
                if room("hard_pending"):
                    dirs=_directory_map(lib)
                    rows=fdb.execute("SELECT identity,payload FROM retry_failures"+where+" ORDER BY identity LIMIT ? OFFSET ?",[*args,remaining,skip])
                    for row in rows:items.append(_hard_pending(row,lib,dirs,location_cache,book_id,fdb,part_plans));remaining-=1
                    skip=0
        # The terminal and pending hard ledger share one WAL read snapshot:
        # an atomic terminal promotion cannot be shown twice on this page.
        # Preserve the existing version/action rules and original IDs.
        terminal_page=(failure_store.query(lib._failure_file(),offset=skip if kind in ("all","terminal") else 0,
                        limit=max(1,remaining) if kind in ("all","terminal") else 1,status="unresolved" if status=="active_review" else status,book_id=book_id,
                        task_id=task_id,_connection=fdb,_exclude_manual=True) if fdb is not None and status!="manual_approved" else {"total":0,"items":[]})
        counts["terminal"]=terminal_page["total"]
        if kind in ("all","terminal") and remaining>0:
            terminal_rows=terminal_page["items"][:remaining]
            protected=terminal_soft_conflicts(lib,terminal_rows)
            for row in terminal_rows:
                item=dict(row,kind="terminal",label="最终质检失败")
                metric=_hard_metric_text((row.get("detail") or {}).get("metrics") or {},str(row.get("reason") or "").split(", "))
                if metric:item["message"]=(str(item.get("message") or "")+"；"+metric).lstrip("；")
                if row["id"] in protected:
                    item["actionable"]=False
                    item["message"]=(str(item.get("message") or "")+"；该句已有待尾部择优的有效候选，暂不可手工操作").lstrip("；")
                path,note,attempt=_failure_audio(fdb,row.get("diagnostic_chain"),row.get("failed_path"),(row.get("detail") or {}).get("audio_capture_status"))
                item=_with_audio(item,path is not None,note,attempt)
                from . import quality_review
                detail=row.get("detail") or {}
                item.update(quality_review.hard_offer(item,fdb,detail,row.get("diagnostic_chain"),detail.get("approval_identity")))
                if row.get("resolution")=="manual_approved":
                    item.update(label="手工合格",approve_available=False,approve_reason="该音频已通过人工确认")
                    item.pop("approve_token",None)
                if dirs is None:dirs=_directory_map(lib)
                _display_hard(lib,item,detail,detail.get("approval_identity"),dirs,location_cache,part_plans)
                items.append(item)
    from . import review_coord
    if lib.generation_busy() and not review_coord.active():
        for item in items:
            if item.get("approve_available"):
                item.update(approve_available=False,approve_reason="当前维护或非批量合成，请稍后")
                item.pop("approve_token",None)
    total=sum(counts.values()) if kind=="all" else counts[kind]
    return dict(items=items,total=total,offset=offset,limit=limit,has_more=offset+len(items)<total,
                counts=counts,actions={"retry":True,"delete":True,"sync":True,"regenerate":True})


def _read_log(value):
    path=_log_wav(value)
    if path is None:raise FileNotFoundError("此记录没有可试听的失败音频")
    with path.open("rb") as f:blob=f.read(_MAX_PREVIEW_BYTES+1)
    if len(blob)>_MAX_PREVIEW_BYTES or len(blob)<44 or blob[:4]!=b"RIFF" or blob[8:12]!=b"WAVE":
        raise ValueError("失败音频文件无效")
    return blob,"audio/wav"


def _read_soft(issue_id):
    matched=_SOFT_ID.fullmatch(issue_id)
    if not matched:raise FileNotFoundError("无效的候选记录")
    owner,generation,sentence,part=matched.groups()
    with ExitStack() as stack:
        db=_db(stack,pool_corpus.root()/"pool.sqlite3","pending_slow")
        if db is None:raise FileNotFoundError("候选已不存在")
        row=db.execute("""SELECT a.start,a.count,a.decoded_hash,p.count AS pack_count,p.rate,p.format,p.bytes,p.id,p.blob
            FROM pending_slow s JOIN pending_parts q USING(owner,generation,sentence,part)
            JOIN assets a ON a.id=q.asset JOIN packs p ON p.id=a.pack
            WHERE s.owner=? AND s.generation=? AND s.sentence=? AND s.part=? AND s.state='pending'
            AND a.count=q.count AND a.count>0 AND a.start>=0 AND a.start+a.count<=p.count
            AND p.bytes BETWEEN 1 AND ? AND p.rate>0 AND p.count<=p.rate*600""",
            (owner,generation,int(sentence),int(part),_MAX_PREVIEW_BYTES)).fetchone()
    if row is None:raise FileNotFoundError("候选已定稿、被清理或音频不可用，请刷新清单")
    return _existing_asset_audio(row)


def _existing_asset_audio(row):
    blob=row["blob"];fmt=str(row["format"])
    if fmt not in {"opus","wav","flac"} or len(blob)!=row["bytes"] or hashlib.sha256(blob).hexdigest()!=row["id"]:
        raise ValueError("候选音频校验失败")
    if row["start"]==0 and row["count"]==row["pack_count"]:return blob,audio.media_type_for(fmt)
    # Old imported packs can contain a slice. Decode only this existing pack
    # in system TEMP, verify the slice hash, and return exactly that sentence.
    with tempfile.TemporaryDirectory(prefix="quality-preview-") as td:
        src=Path(td)/("source."+audio.FORMAT_EXT[fmt]);src.write_bytes(blob)
        wav=audio.transcode_to_wav(src,Path(td)/"decoded.wav",row["rate"]) if fmt=="opus" else src
        pcm,rate=audio.load_wav(wav)
        piece=pcm[row["start"]:row["start"]+row["count"]]
        if rate!=row["rate"] or len(pcm)!=row["pack_count"] or len(piece)!=row["count"] or _hash_pcm(piece)!=row["decoded_hash"]:
            raise ValueError("候选片段校验失败")
        return audio.to_wav_bytes(piece,rate),"audio/wav"


def preview_issue(lib,issue_id):
    if issue_id.startswith("approved-"):
        from . import quality_regen
        return quality_regen.preview(lib,issue_id)
    if _SOFT_ID.fullmatch(issue_id):return _read_soft(issue_id)
    hard=_HARD_ID.fullmatch(issue_id)
    if hard:
        with ExitStack() as stack:
            db=_db(stack,lib._failure_file(),"retry_failures")
            if db is None:raise FileNotFoundError("失败记录已不存在")
            ident=next((r[0] for r in db.execute("SELECT identity FROM retry_failures") if _hard_id(r[0])==issue_id),None)
            if ident is None:raise FileNotFoundError("失败记录已处理，请刷新清单")
            row=db.execute("SELECT payload FROM retry_failures WHERE identity=?",(ident,)).fetchone()
            detail=json.loads(row[0]) if row else {}
            value,_,_=_failure_audio(db,detail.get("diagnostic_chain"),detail.get("failed_path"),detail.get("audio_capture_status"))
        return _read_log(value)
    if not _HEX64.fullmatch(issue_id):raise FileNotFoundError("无效的质检记录")
    row=failure_store.fetch(lib._failure_file(),[issue_id])[0]
    with ExitStack() as stack:
        db=_db(stack,lib._failure_file(),"quality_audio")
        value,_,_=_failure_audio(db,row.get("diagnostic_chain"),row.get("failed_path"),None)
    return _read_log(value)

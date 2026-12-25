"""Read-only no-work proof for normal batch requests.

Scope is the existing published-corpus contract: exact pinned book geometry,
variant (voice/speed), and successfully published audio. Export/profile,
sampling and engine changes historically do not overwrite an existing
published variant; the no-work result explicitly retains those settings.
No GPU/model resolution, synthesis, BLOB transfer or persistence.
"""
from contextlib import closing
import hashlib
import json
import math
import os
from pathlib import Path
import sqlite3
import threading

from . import identity, pool_corpus

def response(reason, books=0, chapters=0, chunks=0):
    msg = ("未选择需要合成的书籍或章节，无需合成。" if reason == "empty_selection" else
           "所选书籍及音色版本的朗读语料均已合格发布，无需合成（保留已有音频格式与历史生成参数）。")
    return dict(status="noop",no_op=True,reason=reason,message=msg,book_count=books,
                chapter_count=chapters,published_chunks=chunks,running=False)

def _read_db(path):
    return sqlite3.connect(Path(path).resolve().as_uri()+"?mode=ro", uri=True, timeout=3)

def _table(db,name):
    return db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",(name,)).fetchone()

def _pending(lib, scopes, path):
    """Any matching unresolved, deferred QC, checkpoint or manual work blocks noop."""
    fail=lib._failure_file()
    if fail.is_file():
        with closing(_read_db(fail)) as db:
            db.execute("BEGIN")
            for book,variant,scope,chapters in scopes:
                if _table(db,"failures") and any(ch in chapters for ch, in db.execute(
                    "SELECT chapter FROM failures WHERE book_id=? AND variant_id=? AND status='unresolved'",
                    (book,variant))):return True
                if _table(db,"retry_failures") and any(ch in chapters for ch, in db.execute(
                    "SELECT json_extract(identity,'$[1][0]') FROM retry_failures WHERE json_extract(identity,'$[0]')=?",
                    (scope,))):return True
    if not path.is_file():return False
    with closing(_read_db(path)) as db:
        db.execute("BEGIN")
        for book,variant,scope,chapters in scopes:
            if _table(db,"pending_chunks") and any(ch in chapters for ch, in db.execute(
                "SELECT chapter FROM pending_chunks WHERE scope=?",(scope,))):return True
            if _table(db,"quality_regenerations") and _table(db,"quality_approvals") and any(ch in chapters for ch, in db.execute(
                """SELECT json_extract(a.detail,'$.chapter') FROM quality_regenerations r
                   JOIN quality_approvals a ON a.token=r.token
                   WHERE r.state IN ('queued','running','prepared','failed')
                   AND json_extract(a.detail,'$.book_id')=?
                   AND json_extract(a.detail,'$.variant_id')=?""",(book,variant))):return True
    return False

def _scan_refs(path, candidates):
    """One read snapshot; query owner + position + pack geometry, not PCM/BLOB data."""
    if not candidates:return set()
    if not path.is_file():return {(book,chapter,chunk) for book,chapter,chunk,*_ in candidates}
    missing=set()
    with closing(_read_db(path)) as db:
        db.execute("BEGIN")
        for start in range(0,len(candidates),128):
            block=candidates[start:start+128]
            values=",".join("(?,?)" for _ in block)
            args=[x for _,_,_,owner,generation,_,_ in block for x in (owner,generation)]
            actual={}
            for owner,generation,pos,asset,n,rate,offset,pack_n,bytes_,length,fmt in db.execute(
                "WITH wanted(owner,generation) AS (VALUES "+values+") "
                "SELECT r.owner,r.generation,r.position,r.asset,a.count,p.rate,a.start,p.count,p.bytes,length(p.blob),p.format "
                "FROM wanted w JOIN refs r USING(owner,generation) "
                "LEFT JOIN assets a ON a.id=r.asset LEFT JOIN packs p ON p.id=a.pack",args):
                okay=(type(n) is int and n>0 and type(offset) is int and offset>=0
                      and type(pack_n) is int and offset+n<=pack_n and type(bytes_) is int and bytes_>0 and bytes_==length)
                if okay:actual.setdefault((owner,generation),{})[pos]=(asset,n,rate,fmt)
            for book,chapter,chunk,owner,generation,recipe,_ in block:
                found=actual.get((owner,generation),{})
                parts=recipe["parts"]
                expected=[(p["asset_id"],p["count"],recipe["sample_rate"],recipe["format"]) for p in parts]
                if len(found)!=len(expected) or any(found.get(i)!=p for i,p in enumerate(expected)):
                    missing.add((book,chapter,chunk))
    return missing

# One bounded successful-scope cache. The long-lived read-only probe sees
# SQLite's real external commit token, including same-count replacements.
# No read transaction remains open while idle; no TTL or time-based guess.
_PROBE_LOCK=threading.RLock()
_PROBE=None
_PROBE_ID=None
_PROOF=None

def close_probe():
    global _PROBE,_PROBE_ID,_PROOF
    with _PROBE_LOCK:
        if _PROBE is not None:_PROBE.close()
        _PROBE=_PROBE_ID=_PROOF=None

def _published_refs(path,candidates):
    global _PROBE,_PROBE_ID,_PROOF
    if not candidates or not path.is_file():return _scan_refs(path,candidates)
    # Receipt and manifest stat tokens come from the exact files inspected
    # on this request. Both book geometry and variant are rechecked each time.
    with _PROBE_LOCK:
        stat=path.stat()
        db_id=(str(path.resolve()),stat.st_dev,stat.st_ino)
        if _PROBE_ID!=db_id:
            close_probe()
            _PROBE=sqlite3.connect(path.resolve().as_uri()+"?mode=ro",uri=True,timeout=3,check_same_thread=False)
            _PROBE_ID=db_id
        before=_PROBE.execute("PRAGMA data_version").fetchone()[0]
        key=tuple((book,ch,chunk,owner,generation,stamp) for book,ch,chunk,owner,generation,_,stamp in candidates)
        if _PROOF==(before,key):return set()
        missing=_scan_refs(path,candidates)
        after=_PROBE.execute("PRAGMA data_version").fetchone()[0]
        if before!=after:
            _PROOF=None
            return None  # concurrent change: not a proven complete state
        _PROOF=(before,key) if not missing and len(key)<=65536 else None
        return missing


def _recipe_ok(recipe):
    if (recipe.get("version")!=1 or type(recipe.get("sample_rate")) is not int or recipe["sample_rate"]<=0
            or recipe.get("format") not in {"opus","wav","flac"} or not math.isfinite(float(recipe.get("gain")))
            or float(recipe["gain"])<0 or type(recipe.get("count")) is not int):return False
    end=0
    for part in recipe["parts"]:
        if (not isinstance(part["asset_id"],str) or type(part["count"]) is not int or part["count"]<=0
                or type(part["start"]) is not int or part["start"]<end):return False
        end=part["start"]+part["count"]
    return 0<end<=recipe["count"]

def _verified_manifest(summary, item, path, summary_stat, manifest_stat, book, voice, speed, expected_hash, first, count):
    # The chapter summary is an atomic receipt written *after* the manifest.
    # Existing virtual receipt mirrors the full recipe, so the normal path
    # need not parse every (much larger) per-chunk manifest. External updates
    # newer than the receipt and legacy physical audio require the manifest.
    if pool_corpus.is_virtual(item) and manifest_stat.st_size>0 and manifest_stat.st_mtime_ns<=summary_stat.st_mtime_ns:
        return True
    m=pool_corpus.read_manifest(path)
    if (not m or m.get("hash")!=expected_hash or m.get("first")!=first or m.get("count")!=count
            or (m.get("voice_id") and m["voice_id"]!=voice.voice_id)
            or (m.get("variant_id") and m["variant_id"]!=summary.get("variant_id"))
            or (m.get("speed") is not None and float(m["speed"])!=float(speed))):return False
    if pool_corpus.is_virtual(item):
        return all(m.get(k)==item.get(k) for k in ("pool_owner","pool_generation","pool"))
    return not pool_corpus.is_virtual(m)

def inspect(lib, requests, voice, speed):
    """Return (no-op response or None, proven-broken blocks to repair).
    Never classify shared history/checkpoints as a newly published occurrence.
    """
    variant=lib.variant_id_for(voice.voice_id,speed)
    scopes=[];virtual=[];invalid={};chapter_count=chunks=0
    pool_path=pool_corpus.root()/"pool.sqlite3"
    def broken(book,ch,chunk):
        invalid.setdefault(book,set()).add((ch,chunk))
    for request in requests:
        book=lib.validate_id(request["book_id"])
        meta=lib._read_book(book)
        if meta is None:raise FileNotFoundError(f"未登记的书: {book}")
        if meta.get("retired"):raise ValueError("历史语料没有当前正文，不能开始合成")
        chapter_map=meta.get("chapters") or {}
        selected=request["chapters"] if request["chapters"] is not None else sorted(map(int,chapter_map))
        if any(str(ch) not in chapter_map for ch in selected):
            raise ValueError("章节列表已变化，请刷新后重新选择")
        selected={ch for ch in selected if any(str(s or "").strip() for s in chapter_map[str(ch)].get("sentences",[]))}
        if not selected:continue
        chapter_count+=len(selected)
        if meta.get("canonical_ref") and (lib._md5_book_id(meta)!=book or identity.book_md5(chapter_map)!=meta.get("md5")):
            raise ValueError("规范正文快照与内容ID不一致，拒绝启动任务")
        directory=lib.locate(book)
        if directory is None:return None,invalid
        # Do not auto-migrate legacy voices as a side effect of this proof.
        voice_doc=pool_corpus.read_manifest(lib._voices_file(directory))
        entry=(voice_doc or {}).get("voices",{}).get(variant)
        if (not entry or entry.get("voice_id")!=voice.voice_id or float(entry.get("speed") or 0)!=float(speed)
                or entry.get("variant_id")!=variant):return None,invalid
        size=lib._entry_chunk_sentences(entry,meta)
        folder=(directory/"voices"/variant/"chapters").resolve()
        scope=pool_corpus.checkpoint_scope_path(folder.parent/"partial")
        scopes.append((book,variant,scope,selected))
        if not folder.is_dir():return None,invalid
        # scandir gives fast file metadata on Windows, no audio reads.
        with os.scandir(folder) as files:
            paths={f.name:f for f in files if f.is_file()}
        for chapter in sorted(selected):
            current=chapter_map[str(chapter)]
            summary=lib._read_summary(book,variant,chapter)
            if not summary or summary.get("hash")!=current.get("hash") or summary.get("variant_id")!=variant:
                return None,invalid
            lines=current.get("sentences") or []
            sk=paths.get(f"{chapter:06d}.json")
            if sk is None:return None,invalid
            summary_stat=sk.stat()
            rows=summary.get("chunks") or {}
            for chunk in range(lib._chunk_count(len(lines),size)):
                first=chunk*size;group=lines[first:first+size];gh=lib._hash_sentences(group)
                item=rows.get(str(chunk))
                if not item or item.get("first")!=first or item.get("count")!=len(group) or item.get("hash")!=gh:
                    return None,invalid
                stem=f"{chapter:06d}-{chunk:03d}"
                fp=paths.get(stem+".json")
                if fp is None or fp.stat().st_size<=0:
                    broken(book,chapter,chunk);return None,invalid
                if not _verified_manifest(summary,item,folder/(stem+".json"),summary_stat,fp.stat(),book,voice,speed,gh,first,len(group)):
                    broken(book,chapter,chunk);return None,invalid
                if pool_corpus.is_virtual(item):
                    recipe=item["pool"]
                    if not _recipe_ok(recipe):
                        broken(book,chapter,chunk);return None,invalid
                    owner=hashlib.sha256(os.path.normcase(str(folder/(stem+".json"))).encode("utf-8")).hexdigest()
                    if owner!=item.get("pool_owner") or not isinstance(item.get("pool_generation"),str):
                        # Old relocated/migrated metadata cannot prove current ownership.
                        return None,invalid
                    virtual.append((book,chapter,chunk,owner,item["pool_generation"],recipe,
                        (summary_stat.st_mtime_ns,summary_stat.st_size,summary_stat.st_ino,
                         fp.stat().st_mtime_ns,fp.stat().st_size,fp.stat().st_ino)))
                else:
                    if not any((f:=paths.get(stem+"."+ext)) and f.stat().st_size>0 and
                               (not item.get("bytes") or f.stat().st_size==int(item["bytes"])) for ext in lib._AUDIO_EXT_ORDER):
                        broken(book,chapter,chunk);return None,invalid
                chunks+=1
    if not chapter_count:return response("empty_selection"),invalid
    if _pending(lib,scopes,pool_path):return None,invalid
    missing=_published_refs(pool_path,virtual)
    if missing is None:return None,invalid
    for book,ch,chunk in missing:broken(book,ch,chunk)
    if invalid or _pending(lib,scopes,pool_path):return None,invalid
    return response("already_complete",len(scopes),chapter_count,chunks),invalid

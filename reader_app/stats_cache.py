"""Durable, derived reader audio statistics (never an audio or source store).

A book's current identity and each voice's filesystem metadata fingerprint
select locally persisted interval/size/duration summaries. File contents and
pool recipe rows are examined only on a cache miss or a changed dependency.
External in-place file modifications require the cheap stat fingerprint: an
mtime on a directory alone cannot prove unchanged child contents.
"""
from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import stat
from contextlib import closing
from concurrent.futures import Future,TimeoutError as FutureTimeout
import threading
from pathlib import Path

from . import coverage_journal as journal
from . import server as srv

VERSION=1
MAX_ENTRIES=4096

_FLIGHTS={}
_FLIGHT_LOCK=threading.Lock()


def _json(value):
    return json.dumps(value,ensure_ascii=False,separators=(",",":"),sort_keys=True)


def _hash(value):
    return hashlib.sha256(_json(value).encode("utf8")).hexdigest()


def _stamp(st):
    return (st.st_dev,st.st_ino,st.st_mode,st.st_nlink,st.st_size,st.st_mtime_ns,st.st_ctime_ns)


def folder_snapshot(folder,*,exclude_voices=False):
    """One metadata-only pass. No JSON reads, waveform loads or SQL asset IO."""
    folder=Path(folder);direct=set();size=0;rows=[];safe=not folder.is_symlink()
    try:
        root=folder.stat()
    except FileNotFoundError:return dict(exists=False,names=set(),size=0,signature="absent",safe=True)
    if not stat.S_ISDIR(root.st_mode):
        raise srv.ApiError(409,"朗读目录不是有效文件夹")
    def walk(path,relative):
        nonlocal size,safe
        with os.scandir(path) as entries:
            for entry in entries:
                rel=relative+entry.name
                if exclude_voices and not relative and entry.name==srv.VOICES_DIRNAME:continue
                info=entry.stat(follow_symlinks=False)
                if stat.S_ISLNK(info.st_mode):
                    # Do not traverse or persist ambiguous external directory
                    # aliases; traditional linked files can still be measured.
                    safe=False
                    try:info=entry.stat(follow_symlinks=True)
                    except FileNotFoundError:continue
                rows.append((rel,_stamp(info)))
                if stat.S_ISDIR(info.st_mode):
                    if not entry.is_symlink():walk(entry.path,rel+"/")
                elif stat.S_ISREG(info.st_mode):
                    size+=info.st_size
                    if not relative:direct.add(entry.name)
    try:walk(folder,"")
    except (OSError,ValueError) as exc:raise srv.ApiError(503,"朗读目录正在变化或无法核验："+str(exc)[:160]) from exc
    return dict(exists=True,names=direct,size=size,
                signature=_hash([_stamp(root),sorted(rows)]),safe=safe)


def audio_snapshots(audio):
    if audio is None:return {},False
    root=folder_snapshot(audio,exclude_voices=True)
    if not root["exists"]:return {},False
    variants={"legacy":root}
    voice_root=Path(audio)/srv.VOICES_DIRNAME
    if voice_root.is_dir():
        for path in srv.Library._iter_voice_dirs(audio):
            variants[f"{srv.VOICES_DIRNAME}/{path.name}"]=folder_snapshot(path)
    return variants,True


def _store(shelf):
    path=Path(shelf.dir)/"reader-stat-index.sqlite3"
    db=sqlite3.connect(path,timeout=.3)
    try:
        db.execute("CREATE TABLE IF NOT EXISTS stat_entries (cache_key TEXT PRIMARY KEY,version INTEGER NOT NULL,signature TEXT NOT NULL,value TEXT NOT NULL,pool_token TEXT,dependencies TEXT NOT NULL)")
        db.commit()
        return db
    except BaseException:db.close();raise


def _cached(shelf,key,signature):
    try:
        with closing(_store(shelf)) as db:
            row=db.execute("SELECT value,pool_token,dependencies FROM stat_entries WHERE cache_key=? AND version=? AND signature=?",(key,VERSION,signature)).fetchone()
            if row is None:return None
            value=json.loads(row[0]);token=json.loads(row[1]) if row[1] else None
            deps=json.loads(row[2])
            if not isinstance(value,dict) or not isinstance(deps,list):return None
            if "known" in value and value["known"] is not True:return None
            if token is not None:
                new=journal.current(token["db"][0],token,deps)
                # A different configured pool path must not reuse former
                # references, even if the old DB is still on disk.
                configured=next((p/"pool.sqlite3" for p in srv._reader_pool_roots() if (p/"pool.sqlite3").is_file()),None)
                if new is None or configured is None or str(configured.resolve())!=new["db"][0]:return None
                if new!=token:
                    db.execute("UPDATE stat_entries SET pool_token=? WHERE cache_key=? AND version=? AND signature=? AND pool_token=?",(_json(new),key,VERSION,signature,row[1]))
                    db.commit()
            return value
    except (OSError,sqlite3.Error,KeyError,ValueError,TypeError,AttributeError):return None


def _persist(shelf,key,signature,value,token,deps):
    try:
        with closing(_store(shelf)) as db:
            if db.execute("SELECT 1 FROM stat_entries WHERE cache_key=?",(key,)).fetchone() is None and db.execute("SELECT count(*) FROM stat_entries").fetchone()[0]>=MAX_ENTRIES:return
            db.execute("INSERT INTO stat_entries VALUES(?,?,?,?,?,?) ON CONFLICT(cache_key) DO UPDATE SET version=excluded.version,signature=excluded.signature,value=excluded.value,pool_token=excluded.pool_token,dependencies=excluded.dependencies",
                       (key,VERSION,signature,_json(value),_json(token) if token else None,_json(deps)))
            db.commit()
    except (OSError,sqlite3.Error,ValueError,TypeError):
        # A busy/unavailable derived index never becomes a source-of-truth
        # error; return the newly verified result, retry persistence later.
        pass


def _virtual(folder,names):
    """Return exact currently valid virtual aliases, cache dependencies, proof."""
    candidates=[n for n in sorted(names) if srv.CHUNK_JSON_RE.fullmatch(n) and
                not any(n[:-5]+ext in names for ext in srv.AUDIO_EXTENSIONS)]
    if not candidates:return set(names),None,[],True,""
    try:pool,_,root=srv._pool_backend()
    except (ImportError,OSError,ValueError,TypeError,RuntimeError,sqlite3.Error):
        return set(names),None,[],False,"共享语料池暂不可核验"
    dbpath=Path(root)/"pool.sqlite3";manifests=[];deps=set();valid=set(names);verified=True
    before=srv._pool_stamp(root)
    for name in candidates:
        path=Path(folder)/name
        if not srv.is_within(path,folder):verified=False;continue
        m=srv.read_json_file(path,{})
        if not isinstance(m,dict) or m.get("storage_kind")!="pool_manifest_v1" or not isinstance(m.get("pool"),dict):
            verified=False;continue
        if not m.get("pool_owner") or not m.get("pool_generation"):
            if pool.validate(m["pool"]):valid.update(name[:-5]+ext for ext in srv.AUDIO_EXTENSIONS)
            # Ownerless legacy recipes cannot be watched as exact occurrences.
            verified=False;continue
        try:
            parts=m["pool"]["parts"]
            deps.add(("owner",str(m["pool_owner"])))
            deps.update(("asset",str(part["asset_id"])) for part in parts)
        except (TypeError,KeyError):verified=False;continue
        manifests.append((name,m))
    deps=sorted(deps)
    token=journal.watch(dbpath,deps) if deps else None
    for start in range(0,len(manifests),128):
        rows=manifests[start:start+128]
        both=[m for _,m in rows]
        geometry=pool.validate_manifests(both)
        refs=journal.exact_refs(dbpath,both)
        for (name,m),geo,ref in zip(rows,geometry,refs):
            if geo and ref:valid.update(name[:-5]+ext for ext in srv.AUDIO_EXTENSIONS)
            else:verified=False
    if token is not None:
        fresh=journal.current(dbpath,token,deps)
        if fresh is None or journal.suspect(dbpath,deps):
            verified=False;token=None
            # A recipe whose immutable dependency changed during verification
            # is not proven current. Avoid reporting virtual aliases as ready.
            valid=set(names)
        else:token=fresh
    elif before!=srv._pool_stamp(root):
        # The writer/journal could not be registered and the underlying SQL
        # version changed between independent batch snapshots. Do not claim
        # current coverage from a mixed generation, and never cache it.
        verified=False;valid=set(names)
    # Without a trustworthy journal, computed values describe this one
    # verification only; do not persist them. No fake cache hit on failure.
    return valid,token,deps,verified,("" if verified else "部分共享清单/引用未核验或属于旧存储")


def _singleflight(key,compute):
    with _FLIGHT_LOCK:
        future=_FLIGHTS.get(key)
        leader=future is None
        if leader:future=_FLIGHTS[key]=Future()
    if not leader:
        try:return future.result(timeout=16),True
        except FutureTimeout as exc:raise srv.ApiError(503,"同一语料正在核验，请稍后重试") from exc
    try:
        result=compute();future.set_result(result);return result,False
    except BaseException as exc:future.set_exception(exc);raise
    finally:
        with _FLIGHT_LOCK:_FLIGHTS.pop(key,None)


def _variant(shelf,book,content,audio,key,snapshot):
    folder=shelf._corpus_dir(audio,key)
    identity=_hash([book.get("id"),book.get("revision"),content.get("book_md5"),
                    content.get("book_id_candidate"),content.get("splitter_signature"),
                    [[c.get("index"),c.get("md5"),c.get("sentences")] for c in content.get("chapters") or [] if isinstance(c,dict)]])
    signature=_hash([snapshot["signature"],identity])
    cache_key=_hash([book.get("id"),str(folder.resolve()),key])
    hit=_cached(shelf,cache_key,signature) if snapshot["safe"] else None
    if hit is not None:return hit,True
    def compute():
        # Another caller may have completed this exact validation while we
        # were arriving at the shared per-variant singleflight gate.
        recent=_cached(shelf,cache_key,signature) if snapshot["safe"] else None
        if recent is not None:return recent,True
        return _compute_variant(shelf,book,content,audio,key,snapshot,folder,signature,cache_key),False
    value,shared=_singleflight((str(shelf.dir),cache_key,signature),compute)
    return value[0],shared or value[1]


def _compute_variant(shelf,book,content,audio,key,snapshot,folder,signature,cache_key):
    names=snapshot["names"]
    has_data=("index.json" in names or any(srv.CHUNK_JSON_RE.fullmatch(n) for n in names))
    base=dict(has_data=has_data,has_index="index.json" in names,duration_ms=0,intervals={},
              local_map=None,voice=None,known=True,error="")
    if not has_data:
        if snapshot["safe"]:_persist(shelf,cache_key,signature,base,None,[])
        return base
    if "index.json" in names and not any(srv.CHUNK_JSON_RE.fullmatch(n) for n in names):
        candidate=srv.read_json_file(folder/"index.json",None)
        if isinstance(candidate,dict) and isinstance(candidate.get("chapters"),list) and not candidate["chapters"]:
            base["has_data"]=False
            if snapshot["safe"]:_persist(shelf,cache_key,signature,base,None,[])
            return base
    valid,token,deps,verified,reason=_virtual(folder,names)
    base["known"]=verified;base["error"]=reason
    try:index=shelf._read_corpus_index(book,audio,key,verified_virtual_names=valid)
    except srv.ApiError as exc:
        # A physical old-version corpus exists, but cannot be counted towards
        # the current geometry. Failed/incompatible index is never cached.
        base.update(known=False,error=exc.message)
        return base
    base["voice"]={"key":key,"voice_id":str(index.get("voice_id") or ""),"voice_name":str(index.get("voice_name") or "")}
    chapter_rows=index.get("chapters") or []
    expected=shelf._expected_chapter_sentences(content)
    expected_md5={srv.as_int(c.get("index"),-1):str(c.get("md5") or "") for c in content.get("chapters") or [] if isinstance(c,dict)}
    same_book=bool((content.get("book_md5") and index.get("book_md5")==content["book_md5"]) or
                   (content.get("book_id_candidate") and index.get("book_id")==content["book_id_candidate"]))
    counts={};details={};intervals={}
    for chapter in chapter_rows:
        if not isinstance(chapter,dict):base.update(known=False,error="语料索引章节格式不完整");continue
        ix=srv.as_int(chapter.get("index"),-1)
        if ix<0:base.update(known=False,error="语料索引章节编号不完整");continue
        chunks=[c for c in chapter.get("chunks") or [] if isinstance(c,dict)]
        base["duration_ms"]+=sum(srv.as_int(c.get("duration_ms"),0) for c in chunks)
        stored=str(chapter.get("md5") or "");wanted=expected_md5.get(ix)
        # Old indexes without chapter identity may only count when the exact
        # whole-book identity is verified. Never assign a different chapter.
        aligned=bool(ix in expected and (stored and wanted and stored==wanted or not stored and same_book))
        if chunks and not aligned:
            base.update(known=False,error="本地朗读章节分句身份待核验")
            continue
        available=[c for c in chunks if c.get("file") in valid and c.get("manifest") in valid]
        if len(available)!=len(chunks):
            base.update(known=False,error="部分朗读索引引用文件/共享块未核实")
        if ix not in expected:continue
        counts[str(ix)]=len(available)
        details[str(ix)]=dict(md5=chapter.get("md5"),chunks=len(available),
                bytes=sum(srv.as_int(c.get("bytes"),0) for c in available),
                duration_ms=sum(srv.as_int(c.get("duration_ms"),0) for c in available),
                title=str(chapter.get("title") or ""),sample=str(chapter.get("sample") or ""))
        intervals[str(ix)]=shelf._chapter_covered_intervals(chapter,valid) if aligned else []
    base["intervals"]=intervals
    base["local_map"]=dict(voice=base["voice"],chapters=counts,details=details)
    # Genuine partial generation is known if its published rows all validate.
    # No cache for unreadable/changed files, unverified geometry, or a missing
    # trustworthy dependency journal for virtual audio.
    unchanged=folder_snapshot(folder,exclude_voices=key=="legacy")["signature"]==snapshot["signature"]
    if not unchanged:
        base.update(known=False,error="核验期间朗读目录已变化，稍后重试")
    elif base["known"] and snapshot["safe"] and (not deps or token is not None):
        _persist(shelf,cache_key,signature,base,token,deps)
    return base


def inspect(shelf,book,content,audio=None):
    """One filesystem metadata pass per book; cached per-voice aggregates."""
    if audio is None:audio=shelf.resolve_audio(book)
    if not book.get("canonical_ref") and content and book.get("book_path"):
        path=shelf.resolve_user_path(book["book_path"])
        try:
            st=path.stat() if path is not None else None
            if st is not None and content.get("file_mtime_ns") and (st.st_mtime_ns!=int(content["file_mtime_ns"]) or st.st_size!=int(content.get("file_size",st.st_size))):
                # Previous identity no longer establishes current chapter
                # coverage; byte/duration inventory can still be displayed.
                content=dict(content,book_md5="",book_id_candidate="",chapters=[])
        except (OSError,TypeError,ValueError):pass
    snapshots,exists=audio_snapshots(audio)
    expected=shelf._expected_chapter_sentences(content)
    union={ix:[] for ix in expected};voice_rows={};full_voice=None;maps={};errors=[];hits=misses=0
    data_keys=[];duration=0;has_index=False
    for key,snap in snapshots.items():
        v,hit=_variant(shelf,book,content,audio,key,snap)
        hits+=int(hit);misses+=int(not hit)
        has_index|=bool(v.get("has_index"))
        if not v.get("has_data"):continue
        data_keys.append(key);duration+=v.get("duration_ms",0)
        if not v.get("known"):errors.append(str(v.get("error") or "朗读统计未核验"))
        if v.get("local_map"):
            m=v["local_map"];maps[key]=dict(m,chapters={int(k):n for k,n in m["chapters"].items()},details={int(k):n for k,n in m["details"].items()})
        if not v.get("voice"):continue
        chapter_results={};full=bool(expected and sum(expected.values())>0 and v.get("known"))
        for ix,want in expected.items():
            spans=[tuple(x) for x in v["intervals"].get(str(ix),[])]
            # A fully proved independent voice is sufficient even if
            # another voice is unverified. Never use an unverified variant to
            # complete the union, but don't discard other verified coverage.
            if v.get("known"):union[ix].extend(spans)
            covered=shelf._covered_sentence_count(spans)
            complete=want<=0 or covered>=want
            chapter_results[ix]=dict(expected=want,covered=min(covered,want),complete=complete)
            full=full and complete
        voice_rows[key]=dict(v["voice"],complete=full,chapters=chapter_results)
        if full and full_voice is None:full_voice=v["voice"]
    full_cover=bool(expected and sum(expected.values())>0 and
                    all(want<=0 or shelf._covered_sentence_count(shelf._merge_intervals(union[ix]))>=want for ix,want in expected.items()))
    loose_size=0
    if exists and audio is not None:
        voice_root=Path(audio)/srv.VOICES_DIRNAME
        if voice_root.is_dir():
            for entry in voice_root.iterdir():
                if entry.is_file():
                    try:loose_size+=entry.stat().st_size
                    except OSError:pass
    return dict(exists=exists,size=loose_size+sum(s["size"] for s in snapshots.values()),has_data=bool(data_keys),has_index=has_index,
                legacy_data="legacy" in data_keys,voice_dirs=[k.split("/",1)[1] for k in data_keys if k!="legacy"],
                duration_ms=duration,coverage=dict(full_cover=full_cover,full_voice=full_voice,voices=voice_rows),
                local_map=maps,known=not errors,errors=errors,hits=hits,misses=misses)

def migration_inventory(shelf,book,books,inventory):
    from .local_pool_migration import _root,_deps
    try:root=_root(shelf,book,books)
    except ValueError:return inventory(shelf,book,books)
    if root is None:return dict(old_count=0,eligible=0,bytes=0,blockers=[])
    snapshots,_=audio_snapshots(root)
    # A change in file ownership / hardlink count, variant, manifest, index,
    # or dependency availability is detected before reusing an inventory.
    def signature(rows):return _hash(["migration-inventory-v1",str(root),_deps(),
                                      [(key,v["signature"]) for key,v in sorted(rows.items())]])
    stamp=signature(snapshots);key=_hash(["migration",book.get("id"),str(root)])
    safe=all(x["safe"] for x in snapshots.values())
    hit=_cached(shelf,key,stamp) if safe else None
    if hit is not None:return hit
    def compute():
        recent=_cached(shelf,key,stamp) if safe else None
        if recent is not None:return recent
        value=inventory(shelf,book,books)
        fresh,_=audio_snapshots(root)
        if safe and not value.get("blockers") and signature(fresh)==stamp:
            _persist(shelf,key,stamp,value,None,[])
        return value
    return _singleflight((str(shelf.dir),key,stamp),compute)[0]

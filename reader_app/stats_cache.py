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
import struct
import zlib
from contextlib import closing
from concurrent.futures import Future,TimeoutError as FutureTimeout
import threading
from pathlib import Path

from . import coverage_journal as journal
from . import server as srv

VERSION=1
MAX_ENTRIES=4096
PACK_SIZE_VERSION=1

_FLIGHTS={}
_FLIGHT_LOCK=threading.Lock()


class CachePending(Exception):
    """No current proof without a deep scan; not a statistics error."""


def _read_store(shelf):
    path=Path(shelf.dir)/"reader-stat-index.sqlite3"
    return sqlite3.connect(path.resolve().as_uri()+"?mode=ro",uri=True,timeout=.05)


def _json(value):
    return json.dumps(value,ensure_ascii=False,separators=(",",":"),sort_keys=True)


def _hash(value):
    return hashlib.sha256(_json(value).encode("utf8")).hexdigest()


def _stamp(st):
    return (st.st_dev,st.st_ino,st.st_mode,st.st_nlink,st.st_size,st.st_mtime_ns,st.st_ctime_ns)


def folder_snapshot(folder,*,exclude_voices=False):
    """One metadata-only pass. No JSON reads, waveform loads or SQL asset IO."""
    folder=Path(folder);direct=set();size=0;audio_bytes=0;rows=[];safe=not folder.is_symlink()
    try:
        root=folder.stat()
    except FileNotFoundError:return dict(exists=False,names=set(),size=0,audio_bytes=0,signature="absent",safe=True)
    if not stat.S_ISDIR(root.st_mode):
        raise srv.ApiError(409,"朗读目录不是有效文件夹")
    def walk(path,relative):
        nonlocal size,audio_bytes,safe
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
                    if Path(entry.name).suffix.lower() in srv.AUDIO_EXTENSIONS:audio_bytes+=info.st_size
                    if not relative:direct.add(entry.name)
    try:walk(folder,"")
    except (OSError,ValueError) as exc:raise srv.ApiError(503,"朗读目录正在变化或无法核验："+str(exc)[:160]) from exc
    return dict(exists=True,names=direct,size=size,audio_bytes=audio_bytes,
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
        db.execute("CREATE TABLE IF NOT EXISTS pool_size_entries (cache_key TEXT PRIMARY KEY,version INTEGER NOT NULL,signature TEXT NOT NULL,summary TEXT NOT NULL,pack_records BLOB NOT NULL)")
        db.commit()
        return db
    except BaseException:db.close();raise


def _size_record(raw):
    if raw is None:return None
    meta={k:raw[k] for k in ("unique_bytes","logical_bytes","pack_count","reason")}
    # Compact metadata only: a SHA-256 pack ID and its actual encoded byte
    # length. Keep this separate from frequently read coverage JSON.
    records=bytearray()
    for pack,n in sorted(raw["packs"].items()):
        digest=bytes.fromhex(pack)
        if len(digest)!=32:raise ValueError("invalid pack identity")
        records.extend(digest);records.extend(struct.pack("<Q",n))
    meta["records"]=zlib.compress(records,1)
    return meta


def _safe_size_record(raw):
    try:return _size_record(raw)
    except (ValueError,TypeError,OverflowError,KeyError,struct.error,zlib.error):return None


def _empty_pool_size():return _size_record(dict(packs={},unique_bytes=0,logical_bytes=0,pack_count=0,reason=""))


def _size_entries(db,key,signature,*,need_records=False):
    try:
        row=db.execute("SELECT summary"+(",pack_records" if need_records else "")+" FROM pool_size_entries WHERE cache_key=? AND version=? AND signature=?",(key,PACK_SIZE_VERSION,signature)).fetchone()
        if not row:return None
        value=json.loads(row[0])
        if need_records:value["records"]=row[1]
        if not isinstance(value.get("unique_bytes"),int) or value["unique_bytes"]<0 or not isinstance(value.get("pack_count"),int) or value["pack_count"]<0 or value.get("logical_bytes") is not None and (not isinstance(value["logical_bytes"],int) or value["logical_bytes"]<0):return None
        return value
    except (sqlite3.Error,ValueError,TypeError):return None


def _save_size(db,key,signature,record):
    if record is None:return
    meta={k:v for k,v in record.items() if k!="records"}
    db.execute("INSERT INTO pool_size_entries VALUES(?,?,?,?,?) ON CONFLICT(cache_key) DO UPDATE SET version=excluded.version,signature=excluded.signature,summary=excluded.summary,pack_records=excluded.pack_records",(key,PACK_SIZE_VERSION,signature,_json(meta),record["records"]))


def _backfill_size(shelf,key,signature,record,value_json,token_json):
    try:
        with closing(_store(shelf)) as db:
            db.execute("BEGIN IMMEDIATE")
            # Do not attach dimensions to a newer/recomputed coverage proof.
            row=db.execute("SELECT 1 FROM stat_entries WHERE cache_key=? AND signature=? AND value=? AND pool_token IS ?",(key,signature,value_json,token_json)).fetchone()
            if row:_save_size(db,key,signature,record)
            db.commit()
    except (OSError,sqlite3.Error,ValueError,TypeError):pass


def _virtual_count(snapshot):
    names=snapshot["names"]
    return sum(bool(srv.CHUNK_JSON_RE.fullmatch(n)) and not any(n[:-5]+ext in names for ext in srv.AUDIO_EXTENSIONS) for n in names)


def _cached(shelf,key,signature,*,read_only=False,payload_sizes=False,snapshot=None,yield_check=None,need_records=False,allow_partial_sizes=False):
    try:
        with closing(_read_store(shelf) if read_only else _store(shelf)) as db:
            row=db.execute("SELECT value,pool_token,dependencies FROM stat_entries WHERE cache_key=? AND version=? AND signature=?",(key,VERSION,signature)).fetchone()
            if row is None:return None
            value=json.loads(row[0]);token=json.loads(row[1]) if row[1] else None
            deps=json.loads(row[2]);token_json=row[1]
            if not isinstance(value,dict) or not isinstance(deps,list):return None
            if value.get("historical_scope") is True and value.get("known") is False and token is None and not deps:
                # Only the unchanged index's incompatible identity is cached,
                # never old audio validity, coverage or size.
                return value
            if "known" in value and value["known"] is not True:return None
            if token is not None:
                new=journal.current(token["db"][0],token,deps,timeout=.05 if read_only else 2)
                configured=next((p/"pool.sqlite3" for p in srv._reader_pool_roots() if (p/"pool.sqlite3").is_file()),None)
                if new is None or configured is None or str(configured.resolve())!=new["db"][0]:return None
                if new!=token and not read_only:
                    changed=db.execute("UPDATE stat_entries SET pool_token=? WHERE cache_key=? AND version=? AND signature=? AND pool_token=?",(_json(new),key,VERSION,signature,row[1])).rowcount
                    db.commit()
                    if changed:token_json=_json(new)
                token=new
            if not payload_sizes:return value
            if not deps:
                value["_pool_size"]=_empty_pool_size();return value
            sizes=_size_entries(db,key,signature,need_records=need_records)
            if sizes is not None:
                value["_pool_size"]=sizes;return value
            if read_only:
                if allow_partial_sizes:value["_payload_pending"]=True;return value
                raise CachePending("已核验覆盖，压缩字节待后台补齐")
        # Migration of previously verified coverage cache: use its exact,
        # current owner/asset dependencies, not 20K original manifest reads.
        if token is None or snapshot is None:return value
        owners=sum(1 for kind,_ in deps if kind=="owner")
        raw=journal.payload_sizes(token["db"][0],deps,allow_logical=owners==_virtual_count(snapshot),yield_check=yield_check)
        if journal.current(token["db"][0],token,deps) is None:return None
        record=_safe_size_record(raw)
        if record is not None:
            _backfill_size(shelf,key,signature,record,row[0],token_json)
            value["_pool_size"]=record
        return value
    except (OSError,sqlite3.Error,KeyError,ValueError,TypeError,AttributeError,OverflowError,zlib.error):return None


def _persist(shelf,key,signature,value,token,deps):
    try:
        with closing(_store(shelf)) as db:
            if db.execute("SELECT 1 FROM stat_entries WHERE cache_key=?",(key,)).fetchone() is None and db.execute("SELECT count(*) FROM stat_entries").fetchone()[0]>=MAX_ENTRIES:return
            clean={k:v for k,v in value.items() if k!="_pool_size"}
            db.execute("INSERT INTO stat_entries VALUES(?,?,?,?,?,?) ON CONFLICT(cache_key) DO UPDATE SET version=excluded.version,signature=excluded.signature,value=excluded.value,pool_token=excluded.pool_token,dependencies=excluded.dependencies",
                       (key,VERSION,signature,_json(clean),_json(token) if token else None,_json(deps)))
            # Replace dimensions with the corresponding coverage proof; any
            # later recomputation of this entry invalidates previous sizes.
            db.execute("DELETE FROM pool_size_entries WHERE cache_key=?",(key,))
            if value.get("_pool_size") is not None:_save_size(db,key,signature,value["_pool_size"])
            db.commit()
    except (OSError,sqlite3.Error,ValueError,TypeError):
        # A busy/unavailable derived index never becomes a source-of-truth
        # error; return the newly verified result, retry persistence later.
        pass


_CARD_FIELDS=("audio_exists","audio_has_data","audio_has_index","audio_size","audio_directory_bytes","audio_directory_audio_bytes",
              "audio_pool_logical_bytes","audio_pool_unique_bytes","audio_pool_pack_count","audio_pool_size_reason","audio_duration_ms",
              "audio_voice_count","audio_voice_dirs","audio_full_cover","audio_full_cover_voice",
              "audio_coverage_known","audio_coverage_error","audio_cache_hits","audio_cache_misses")


def _card_scope(book):
    ident=book.get("identity") or {}
    if not book.get("id") or not ident.get("book_md5") or book.get("identity_pending"):
        return None
    if book.get("canonical_ref") and not book.get("revision"):return None
    key=_hash(["manage-card-v1",book["id"]])
    signature=_hash([book.get("revision"),ident.get("book_md5"),book.get("book_id"),
                     book.get("book_size"),book.get("book_modified"),book.get("audio_dir_abs")])
    return key,signature


def remember_card(shelf,book):
    scope=_card_scope(book)
    if scope is None or book.get("audio_coverage_known") is not True:return
    value={k:book.get(k) for k in _CARD_FIELDS}
    value["audio_checked_at"]=book.get("audio_checked_at")
    _persist(shelf,*scope,value,None,[])


def previous_cards(shelf,books):
    """Last verified display values only: no source, pool or directory scan."""
    scopes={scope[0]:(b,scope[1]) for b in books if (scope:=_card_scope(b)) is not None}
    if not scopes:return
    try:
        with closing(_read_store(shelf)) as db:
            keys=list(scopes)
            for start in range(0,len(keys),256):
                part=keys[start:start+256]
                for key,sig,raw in db.execute("SELECT cache_key,signature,value FROM stat_entries WHERE version=? AND cache_key IN("+",".join("?" for _ in part)+")",[VERSION,*part]):
                    b,expected=scopes[key]
                    if sig!=expected:continue
                    value=json.loads(raw)
                    if value.get("audio_coverage_known") is not True or not value.get("audio_checked_at"):continue
                    b.update({k:value.get(k) for k in _CARD_FIELDS},audio_checked_at=value["audio_checked_at"],
                             audio_stat="previous",audio_snapshot=True)
    except (OSError,sqlite3.Error,ValueError,TypeError,AttributeError):return


def _virtual(folder,names,*,yield_check=None,payload_sizes=False):
    """Return exact currently valid virtual aliases, cache dependencies, proof."""
    candidates=[n for n in sorted(names) if srv.CHUNK_JSON_RE.fullmatch(n) and
                not any(n[:-5]+ext in names for ext in srv.AUDIO_EXTENSIONS)]
    if not candidates:return set(names),None,[],True,"",dict(packs={},unique_bytes=0,logical_bytes=0,pack_count=0,reason="") if payload_sizes else None
    try:pool,_,root=srv._pool_backend()
    except (ImportError,OSError,ValueError,TypeError,RuntimeError,sqlite3.Error):
        return set(names),None,[],False,"共享语料池暂不可核验",None
    dbpath=Path(root)/"pool.sqlite3";manifests=[];deps=set();valid=set(names);verified=True
    before=srv._pool_stamp(root)
    for offset,name in enumerate(candidates):
        if yield_check is not None and offset%128==0:yield_check()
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
    if yield_check is not None:yield_check()
    token=journal.watch(dbpath,deps,yield_check=yield_check) if deps else None
    packs={};logical=0;whole=True;size_known=True;owner_pairs=set();logical_known=True
    for start in range(0,len(manifests),128):
        if yield_check is not None:yield_check()
        rows=manifests[start:start+128]
        both=[m for _,m in rows]
        if payload_sizes:geometry,metadata=pool.validate_manifests(both,payload_metadata=True)
        else:geometry=pool.validate_manifests(both);metadata={}
        refs=journal.exact_refs(dbpath,both)
        for (name,m),geo,ref in zip(rows,geometry,refs):
            if not geo or not ref:verified=False;continue
            valid.update(name[:-5]+ext for ext in srv.AUDIO_EXTENSIONS)
            if not payload_sizes:continue
            owner=(str(m["pool_owner"]),str(m["pool_generation"]))
            if owner in owner_pairs:logical_known=False
            owner_pairs.add(owner)
            for part in m["pool"]["parts"]:
                item=metadata.get(str(part["asset_id"]))
                if item is None:size_known=False;continue
                pack,n,full=item
                if not isinstance(pack,str) or len(pack)!=64 or int(n)<=0 or pack in packs and packs[pack]!=int(n):
                    size_known=False;continue
                packs[pack]=int(n);logical+=int(n);whole=whole and full
    if yield_check is not None:yield_check()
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
    size=None
    if payload_sizes and verified and size_known:
        reason="引用代际或出现次数不能精确确认" if not logical_known else "共享整包包含切片，压缩字节无法精确分摊到单句" if not whole else ""
        size=dict(packs=packs,unique_bytes=sum(packs.values()),logical_bytes=logical if logical_known and whole else None,pack_count=len(packs),reason=reason)
    return valid,token,deps,verified,("" if verified else "部分共享清单/引用未核验或属于旧存储"),size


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


def _variant(shelf,book,content,audio,key,snapshot,*,cache_only=False,yield_check=None,payload_sizes=False,need_records=False,allow_partial_sizes=False):
    folder=shelf._corpus_dir(audio,key)
    identity=_hash([book.get("id"),book.get("revision"),content.get("book_md5"),
                    content.get("book_id_candidate"),content.get("splitter_signature"),
                    [[c.get("index"),c.get("md5"),c.get("sentences")] for c in content.get("chapters") or [] if isinstance(c,dict)]])
    if book.get("_edits"):
        profile=getattr(getattr(shelf,"narration",None),"profile","v1")
        identity=_hash(["reader-edit-v2",identity,book["_edits"]["sources"],profile,
                        {ci:p["speed"] for ci,p in book["_edits"]["chapters"].items()}])
    signature=_hash([snapshot["signature"],identity])
    cache_key=_hash([book.get("id"),str(folder.resolve()),key])
    hit=_cached(shelf,cache_key,signature,read_only=cache_only,payload_sizes=payload_sizes,snapshot=snapshot,yield_check=yield_check,need_records=need_records,allow_partial_sizes=allow_partial_sizes) if snapshot["safe"] else None
    if hit is not None:return hit,True
    if cache_only:
        names=snapshot["names"]
        if "index.json" not in names and not any(srv.CHUNK_JSON_RE.fullmatch(n) for n in names):
            # No published data; this is established from the directory alone.
            return dict(has_data=False,has_index=False,duration_ms=0,intervals={},local_map=None,voice=None,known=True,error="",_pool_size=_empty_pool_size() if payload_sizes else None),True
        raise CachePending("朗读语料待核验")
    def compute():
        # Another caller may have completed this exact validation while we
        # were arriving at the shared per-variant singleflight gate.
        recent=_cached(shelf,cache_key,signature,payload_sizes=payload_sizes,snapshot=snapshot,yield_check=yield_check,need_records=need_records,allow_partial_sizes=allow_partial_sizes) if snapshot["safe"] else None
        if recent is not None:return recent,True
        return _compute_variant(shelf,book,content,audio,key,snapshot,folder,signature,cache_key,yield_check=yield_check,payload_sizes=payload_sizes),False
    try:value,shared=_singleflight((str(shelf.dir),cache_key,signature),compute)
    except CachePending:
        # Explicit playback/selected-book access can finish its own proof if
        # a low-priority background verification yielded to an audio writer.
        if yield_check is not None:raise
        value,shared=compute(),False
    return value[0],shared or value[1]


def _compute_variant(shelf,book,content,audio,key,snapshot,folder,signature,cache_key,*,yield_check=None,payload_sizes=False):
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
    if yield_check is not None:yield_check()
    source=None
    if "index.json" in names and content.get("book_md5"):
        candidate=srv.read_json_file(folder/"index.json",None)
        digest=candidate.get("book_md5") if isinstance(candidate,dict) else None
        mismatch=isinstance(digest,str) and srv.re.fullmatch(r"[0-9a-f]{32}",digest) and digest!=content["book_md5"]
        if mismatch:
            from .edit_audio import source_header
            source=source_header(shelf,book,book.get("_edits",{}),folder,candidate)
        if mismatch and not source:
            # A different explicit geometry cannot contribute to current
            # coverage. Do not validate old BLOB refs just to exclude it.
            base.update(known=False,historical_scope=True,error="历史朗读索引属于不同分句版本")
            if snapshot["safe"] and folder_snapshot(folder,exclude_voices=key=="legacy")["signature"]==snapshot["signature"]:
                _persist(shelf,cache_key,signature,base,None,[])
            return base
    valid,token,deps,verified,reason,raw_sizes=_virtual(folder,names,yield_check=yield_check,payload_sizes=payload_sizes)
    if yield_check is not None:yield_check()
    base["known"]=verified;base["error"]=reason
    # Validate against the recorded source contract, without loosening the
    # actual playback, synchronisation or deletion routes' identity checks.
    original=book
    if source:
        original=dict(book,book_md5=source["book_md5"],book_id=source["book_id"],
                      remote_split=source.get("remote_split"),content=dict(book_md5=source["book_md5"],
                      book_id_candidate=source["book_id"]))
    try:index=shelf._read_corpus_index(original,audio,key,verified_virtual_names=valid)
    except srv.ApiError as exc:
        # A physical old-version corpus exists, but cannot be counted towards
        # the current geometry. Failed/incompatible index is never cached.
        base.update(known=False,error=exc.message,historical_scope=exc.extra.get("historical_scope") is True)
        return base
    base["voice"]={"key":key,"voice_id":str(index.get("voice_id") or ""),"voice_name":str(index.get("voice_name") or "")}
    chapter_rows=index.get("chapters") or []
    expected=shelf._expected_chapter_sentences(content)
    expected_md5={srv.as_int(c.get("index"),-1):str(c.get("md5") or "") for c in content.get("chapters") or [] if isinstance(c,dict)}
    same_book=bool((content.get("book_md5") and index.get("book_md5")==content["book_md5"]) or
                   (content.get("book_id_candidate") and index.get("book_id")==content["book_id_candidate"]))
    counts={};details={};intervals={}
    for offset,chapter in enumerate(chapter_rows):
        if yield_check is not None and offset%64==0:yield_check()
        if not isinstance(chapter,dict):base.update(known=False,error="语料索引章节格式不完整");continue
        ix=srv.as_int(chapter.get("index"),-1)
        if ix<0:base.update(known=False,error="语料索引章节编号不完整");continue
        chunks=[c for c in chapter.get("chunks") or [] if isinstance(c,dict)]
        base["duration_ms"]+=sum(srv.as_int(c.get("duration_ms"),0) for c in chunks)
        stored=str(chapter.get("md5") or "");wanted=expected_md5.get(ix)
        # Old indexes without chapter identity may only count when the exact
        # whole-book identity is verified. Never assign a different chapter.
        aligned=bool(ix in expected and (stored and wanted and stored==wanted or not stored and same_book))
        available=[c for c in chunks if c.get("file") in valid and c.get("manifest") in valid]
        projected=None
        retired=chapter.get("retired_audio") and str(ix) in book.get("_edits",{}).get("chapters",{})
        if chunks and not aligned or retired:
            if (source or retired) and wanted and ix in expected:
                from .edit_audio import projected_intervals
                projected=projected_intervals(shelf,book,folder,index,chapter,available,wanted)
            if projected is None:
                base.update(known=False,error="本地朗读章节分句身份待核验")
                continue
            base.setdefault("edit_gaps",{})[str(ix)]=projected[1]
        if len(available)!=len(chunks):
            base.update(known=False,error="部分朗读索引引用文件/共享块未核实")
        if ix not in expected:continue
        counts[str(ix)]=len(available)
        details[str(ix)]=dict(md5=wanted if projected else chapter.get("md5"),chunks=len(available),
                bytes=sum(srv.as_int(c.get("bytes"),0) for c in available),
                duration_ms=sum(srv.as_int(c.get("duration_ms"),0) for c in available),
                title=str(chapter.get("title") or ""),sample=str(chapter.get("sample") or ""))
        intervals[str(ix)]=projected[0] if projected else shelf._chapter_covered_intervals(chapter,valid) if aligned else []
    base["intervals"]=intervals
    base["local_map"]=dict(voice=base["voice"],chapters=counts,details=details)
    # Genuine partial generation is known if its published rows all validate.
    # No cache for unreadable/changed files, unverified geometry, or a missing
    # trustworthy dependency journal for virtual audio.
    if yield_check is not None:yield_check()
    unchanged=folder_snapshot(folder,exclude_voices=key=="legacy")["signature"]==snapshot["signature"]
    if not unchanged:
        base.update(known=False,error="核验期间朗读目录已变化，稍后重试")
    elif base["known"] and snapshot["safe"] and (not deps or token is not None):
        if payload_sizes:
            # Fresh coverage validation already carried pack metadata from
            # its geometry SQL; there is no second owner/pack query here.
            if token is not None and journal.current(token["db"][0],token,deps) is None:
                base.update(known=False,error="压缩包核验期间语料引用已变化")
                return base
            base["_pool_size"]=_safe_size_record(raw_sizes)
        _persist(shelf,cache_key,signature,base,token,deps)
    return base


def inspect(shelf,book,content,audio=None,*,cache_only=False,defer_writers=False,payload_sizes=False,allow_partial_sizes=False):
    """One filesystem metadata pass per book; cached per-voice aggregates."""
    yield_check=None
    if defer_writers and not cache_only:
        def yield_check():
            from .manage_catalog import active_audio_writers
            if active_audio_writers(shelf)[1]:raise CachePending("朗读任务正在写入，暂停后台核验")
        yield_check()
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
    if book.get("canonical_ref"):
        from .edit_audio import current_state
        edits=current_state(shelf,book)
        if edits:book=dict(book,_edits=edits)
    snapshots,exists=audio_snapshots(audio)
    expected=shelf._expected_chapter_sentences(content)
    union={ix:[] for ix in expected};voice_rows={};full_voice=None;maps={};verified_maps={};errors=[];current_errors=[];historical_keys=[];hits=misses=0
    data_keys=[];duration=0;has_index=False;size_records=[];size_missing=False;size_pending=False
    need_records=payload_sizes and sum(any(srv.CHUNK_JSON_RE.fullmatch(n) for n in snap["names"]) or "index.json" in snap["names"] for snap in snapshots.values())>1
    for key,snap in snapshots.items():
        v,hit=_variant(shelf,book,content,audio,key,snap,cache_only=cache_only,yield_check=yield_check,payload_sizes=payload_sizes,need_records=need_records,allow_partial_sizes=allow_partial_sizes)
        if v.get("edit_gaps"):
            from .edit_audio import include_downloads
            v=include_downloads(shelf,book,v)
        hits+=int(hit);misses+=int(not hit)
        has_index|=bool(v.get("has_index"))
        if not v.get("has_data"):continue
        data_keys.append(key);duration+=v.get("duration_ms",0)
        if payload_sizes:
            size_pending|=bool(v.get("_payload_pending"))
            size=v.get("_pool_size")
            if size is None or not v.get("known"):size_missing=True
            else:size_records.append(size)
        if not v.get("known"):
            error=str(v.get("error") or "朗读统计未核验");errors.append(error)
            if v.get("historical_scope"):historical_keys.append(key)
            else:current_errors.append(error)
        if v.get("local_map"):
            m=v["local_map"];maps[key]=dict(m,chapters={int(k):n for k,n in m["chapters"].items()},details={int(k):n for k,n in m["details"].items()})
            if v.get("known"):
                verified_maps[key]=maps[key]
                # Cached variants already contain exact covered intervals.
                # The old and new chunk grid lengths are not comparable.
                for ix,detail in maps[key]["details"].items():
                    want=expected.get(ix)
                    covered=shelf._covered_sentence_count([tuple(x) for x in v["intervals"].get(str(ix),[])])
                    detail.update(expected_sentences=want,covered_sentences=min(covered,want) if want is not None else None,
                                  complete=bool(want is not None and covered>=want))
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
    loose_size=0;loose_audio_bytes=0
    if exists and audio is not None:
        voice_root=Path(audio)/srv.VOICES_DIRNAME
        if voice_root.is_dir():
            for entry in voice_root.iterdir():
                if entry.is_file():
                    try:
                        n=entry.stat().st_size;loose_size+=n
                        if entry.suffix.lower() in srv.AUDIO_EXTENSIONS:loose_audio_bytes+=n
                    except OSError:pass
    size_summary=dict(pool_unique_bytes=None,pool_logical_bytes=None,pool_pack_count=None,pool_size_reason="共享语料压缩字节待核验")
    if payload_sizes and not size_missing:
        try:
            size_records=[r for r in size_records if r["pack_count"]]
            logical=sum(r["logical_bytes"] for r in size_records) if all(r["logical_bytes"] is not None for r in size_records) else None
            if len(size_records)<=1:
                unique=size_records[0]["unique_bytes"] if size_records else 0;count=size_records[0]["pack_count"] if size_records else 0
            else:
                packs={}
                for record in size_records:
                    raw=zlib.decompress(record["records"])
                    if len(raw)!=40*record["pack_count"]:raise ValueError("invalid cached pack dimensions")
                    for offset in range(0,len(raw),40):
                        pack=raw[offset:offset+32];n=struct.unpack_from("<Q",raw,offset+32)[0]
                        if pack in packs and packs[pack]!=n:raise ValueError("pack metadata conflict")
                        packs[pack]=n
                unique=sum(packs.values());count=len(packs)
            reason=next((r["reason"] for r in size_records if r["reason"]),"")
            size_summary=dict(pool_unique_bytes=unique,pool_logical_bytes=logical,pool_pack_count=count,pool_size_reason=reason)
        except (ValueError,TypeError,KeyError,zlib.error,struct.error):pass
    return dict(exists=exists,size=loose_size+sum(s["size"] for s in snapshots.values()),directory_audio_bytes=loose_audio_bytes+sum(s.get("audio_bytes",0) for s in snapshots.values()),**size_summary,has_data=bool(data_keys),has_index=has_index,
                legacy_data="legacy" in data_keys,voice_dirs=[k.split("/",1)[1] for k in data_keys if k!="legacy"],
                duration_ms=duration,coverage=dict(full_cover=full_cover,full_voice=full_voice,voices=voice_rows),
                local_map=maps,verified_local_map=verified_maps,payload_sizes_pending=size_pending,known=not errors,errors=errors,
                current_known=bool(content.get("book_md5")) and not current_errors,current_errors=current_errors,historical_keys=historical_keys,hits=hits,misses=misses)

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

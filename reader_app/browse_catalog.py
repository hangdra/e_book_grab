"""Progressive browse-service book directory and exact published corpus matrix.

Only the selected remote ID is queried. A current local chapter summary is
verified against SQL revision; no whole local catalog audio scan, TTS model,
remote generation or source TXT copy is involved.
"""
from __future__ import annotations

import hashlib
import json
import threading
from urllib.parse import quote

from .server import ApiError, VOICES_DIRNAME, as_int, normalize_service_url, now_iso
from .manage_catalog import _row_inputs

_LOCK_CREATION=threading.Lock()


def _geometry(raw,book_id):
    if str(raw.get("book_id") or "")!=book_id or not isinstance(raw.get("chapters"),list):
        raise ApiError(502,"远端书籍目录身份不一致")
    rows=[];seen=set()
    for item in raw["chapters"]:
        if not isinstance(item,dict):raise ApiError(502,"远端章节目录格式无效")
        index=as_int(item.get("index"),-1)
        if index<0 or index in seen:raise ApiError(502,"远端章节目录位置重复或缺失")
        seen.add(index);rows.append({"index":index,"title":str(item.get("title") or ""),"md5":str(item.get("md5") or ""),
            "chars":item.get("chars"),"sentences":item.get("sentences")})
    rows.sort(key=lambda r:r["index"])
    token=hashlib.sha256(json.dumps([book_id,raw.get("md5"),raw.get("canonical_ref"),raw.get("canonical_revision"),rows],
                                    ensure_ascii=False,separators=(",",":"),sort_keys=True).encode("utf8")).hexdigest()
    return rows,token


def _remote_book(raw,book_id,rows,*,known):
    voices=[];seen=set()
    for item in raw.get("voices") or []:
        if not isinstance(item,dict):continue
        variant=str(item.get("variant_id") or item.get("voice_id") or "legacy")
        if variant in seen:raise ApiError(502,"服务端音色ID重复")
        seen.add(variant)
        identity={"variant_id":variant,"book_id":book_id,"voice_id":str(item.get("voice_id") or ""),
                  "voice_name":str(item.get("voice_name") or ""),"speed":float(item.get("speed") or 1),
                  "updated_at":item.get("updated_at") or "","stats_known":bool(known)}
        if known:
            fields=("total_chapters","done_chapters","chunks_done","chunks_total","bytes","duration_ms")
            for k in (*fields,"ready"):identity[k]=item.get(k)
            identity["stats_known"]=all(type(identity[k]) is int and identity[k]>=0 for k in fields) and isinstance(identity["ready"],bool)
        voices.append(identity)
    return {"book_id":book_id,"name":str(raw.get("name") or ""),"md5":str(raw.get("md5") or ""),
            "file_md5":str(raw.get("file_md5") or ""),"text_md5":str(raw.get("text_md5") or ""),
            "revision":raw.get("canonical_revision"),"total_chapters":len(rows),"default_variant":str(raw.get("default_variant") or ""),
            "storage_dir":str(raw.get("storage_dir") or ""),"voices":voices,"stats_known":bool(known)}


def local_directory(shelf):
    """Current identity headers for list matching; never traverse audio or parse bodies."""
    _,rows=_row_inputs(shelf,remember=False)
    out=[]
    for book,header,ready in rows:
        if header is not None:
            current=header if header.get("complete") else {}
            identity=header.get("identity") or {}
            digest=str(current.get("book_md5") or "")
            book_id=str(current.get("book_id") or "")
            file_md5=current.get("file_md5")
            text_md5=current.get("text_md5")
            chapters=len(identity.get("chapters") or []) if ready and identity else None
            exists=True;stale=False
        else:
            identity=shelf._cached_identity(book)
            digest=str(identity.get("book_md5") or "")
            book_id=str(identity.get("book_id_candidate") or "")
            file_md5=identity.get("file_md5");text_md5=identity.get("text_md5")
            chapters=len(identity.get("chapters") or []) if identity else None
            _,signature=shelf._public_book_signature(book)
            exists=signature is not None
            stale=not bool(identity and signature and int(identity.get("file_size") or -1)==signature[0])
            if stale:digest=book_id="";file_md5=text_md5=None
        audio=shelf.resolve_user_path(str(book.get("audio_dir") or ""))
        out.append(dict(id=book["id"],work_id=book.get("work_id"),name=book.get("name") or "",
                        revision=(header or {}).get("revision") or book.get("revision"),
                        book_exists=exists,book_md5=digest,book_id_candidate=book_id,
                        file_md5=str(file_md5 or ""),text_md5=str(text_md5 or ""),
                        chapters=chapters,identity_cached=bool(ready and identity and not stale),stale=stale,
                        audio_dir_abs=str(audio or ""),audio_has_data=None,audio_voice_count=None))
    return out


def _candidate(shelf,remote,preferred):
    # SQL-current rows only, no book body or audio directory traversal. Existing
    # explicitly selected local candidate can still align partial matching chapters.
    _,rows=_row_inputs(shelf,remember=False)
    if preferred:
        found=next((row for row in rows if str(row[0].get("id"))==preferred),None)
        if found:return found
    rid=remote["book_id"];digest=remote.get("md5")
    exact=[];same=[]
    for row,header,ready in rows:
        entry=header or row
        if (entry.get("book_id") or (row.get("content") or {}).get("book_id_candidate"))==rid:exact.append((row,header,ready))
        elif digest and (entry.get("book_md5") or (row.get("content") or {}).get("book_md5"))==digest:same.append((row,header,ready))
    return exact[0] if len(exact)==1 else same[0] if not exact and len(same)==1 else None


def _identity(shelf,candidate,*,resolve=False):
    if candidate is None:return None,None,None,False,""
    row,header,ready=candidate
    if header is not None:
        if ready and header.get("identity"):
            return row,header,header["identity"],True,""
        if not header.get("complete"):
            return row,header,None,False,"本地书籍正文尚未完整"
        if not resolve:return row,header,None,False,""
        # One selected body, only if its derived current summary is missing.
        snap=shelf._canonical_call("canonical_snapshot",header["work_id"])
        if not snap.get("complete"):return row,snap,None,False,"本地正文尚未完整"
        with shelf.lock:
            from ebook_crawler.canonical import directory_headers
            current=directory_headers(shelf.canonical_service,[snap["work_id"]])
            if not current or current[0].get("revision")!=snap.get("revision"):
                raise ApiError(409,"本地正文修订已变化，请刷新章节目录")
            shelf._remember_snapshot(snap)
        compact={k:v for k,v in snap.items() if k not in ("text","parsed","chapters","volumes")}
        return shelf._view_row(compact,row),compact,compact.get("identity"),True,""
    if not resolve:return row,None,None,False,""
    identity,error=shelf.corpus_identity_for_book(row)
    if error or not identity or identity.get("stale"):
        return row,None,None,False,error or "本地章节身份不可核对"
    return row,None,identity,True,""


def _align(chapters,remote,book,header,identity,known,error):
    by_md5={};by_index={};identity=identity or {}
    for row in identity.get("chapters") or []:
        if not isinstance(row,dict) or row.get("index") is None:continue
        ix=int(row["index"]);by_index[ix]=row
        if row.get("md5"):by_md5.setdefault(str(row["md5"]),[]).append(ix)
    source=bool((remote.get("file_md5") and remote["file_md5"]==identity.get("file_md5")) or
                (remote.get("text_md5") and remote["text_md5"]==identity.get("text_md5")))
    count=0
    for chapter in chapters:
        match=None;ix=chapter["index"];digest=chapter.get("md5");local=by_index.get(ix)
        if known and digest:
            # Repeated chapter texts are only safe to align by the matching
            # exact original index or a single digest candidate.
            if local and digest==local.get("md5"):match=ix
            elif len(by_md5.get(digest,[]))==1:match=by_md5[digest][0]
        chapter.update(local_index=match,mapping_known=bool(known or book is None),local_voices=None,local_stats_known=False)
        count+=match is not None
    if book is None:return None
    return {"book_id":book["id"],"name":book.get("name",""),"book_md5":identity.get("book_md5") or (header or {}).get("book_md5") or "",
            "revision":(header or {}).get("revision"),"aligned":bool(known and remote["md5"] and identity.get("book_md5")==remote["md5"]),
            "chapters_total":len(chapters),"chapters_matched":count if known else None,"mapping_known":known,
            "match_kind":"chapter_md5","source_identity_match":source,
            "local_voices":None,"local_stats_known":False,"error":error}


def _local_cells(shelf,book,chapters,local,identity):
    if not book or not local or not local.get("mapping_known") or local.get("error"):return
    data={};errors=[];audio=shelf.resolve_audio(book)
    identity=identity or {};expected={as_int(ch.get("index"),-1):str(ch.get("md5") or "")
                                     for ch in identity.get("chapters") or [] if isinstance(ch,dict)}
    selected={ch.get("local_index") for ch in chapters if ch.get("local_index") is not None}
    # Read each local voice's index once, not the old readaloud_voices + index
    # pass; do not treat an unreadable index as a confirmed empty voice.
    if audio and audio.is_dir():
        keys=["legacy"] if shelf._legacy_has_data(audio) else []
        keys.extend(f"{VOICES_DIRNAME}/{d.name}" for d in shelf._iter_voice_dirs(audio))
        for key in keys:
            try:index=shelf._read_corpus_index(book,audio,key)
            except (ApiError,OSError,ValueError) as exc:errors.append(str(exc));continue
            voice={"key":key,"voice_id":str(index.get("voice_id") or ""),"voice_name":str(index.get("voice_name") or "")}
            counts={}
            same_book=bool((identity.get("book_md5") and index.get("book_md5")==identity["book_md5"])
                          or (identity.get("book_id_candidate") and index.get("book_id")==identity["book_id_candidate"]))
            for ch in index.get("chapters") or []:
                if not isinstance(ch,dict):continue
                idx=as_int(ch.get("index"),-1)
                if idx not in selected:continue
                n=len([x for x in ch.get("chunks") or [] if isinstance(x,dict)])
                stored=str(ch.get("md5") or "");wanted=expected.get(idx)
                if n and (not wanted or (stored and stored!=wanted) or (not stored and not same_book)):
                    errors.append(f"第{idx+1}章本地语料分句身份待核对")
                    continue
                counts[idx]=n
            data[key]=(voice,counts)
    for chapter in chapters:
        idx=chapter.get("local_index")
        chapter["local_stats_known"]=not errors
        chapter["local_voices"]=[dict(voice,chunks=counts[idx]) for voice,counts in data.values() if idx in counts]
    local["local_voices"]=[dict(voice,chapters=len(counts)) for voice,counts in data.values()]
    local["local_stats_known"]=not errors
    if errors:local["error"]="本地朗读数据读取不完整："+errors[0][:200]


def _transport(shelf,service_id,book_id,flag):
    service=shelf._service_snapshot(service_id);base=normalize_service_url(service.get("url"));rid=quote(book_id,safe="")
    try:raw=shelf._tts_get_json(base,f"/api/v1/reader/books/{rid}/corpus?{flag}=true")
    except ApiError as exc:
        if exc.extra.get("remote_status") in (400,404,422):return service,None
        raise
    return service,raw


def directory(shelf,service_id,book_id,preferred=""):
    service,raw=_transport(shelf,service_id,book_id,"directory_only")
    if not raw or raw.get("directory_only") is not True:return {"legacy":True}
    if raw.get("retired"):raise ApiError(409,"历史正文已退役，请重新选择当前书籍")
    chapters,token=_geometry(raw,book_id);remote=_remote_book(raw,book_id,chapters,known=False)
    book,header,identity,known,error=_identity(shelf,_candidate(shelf,remote,preferred))
    local=_align(chapters,remote,book,header,identity,known,error)
    for row in chapters:row.update(voices=None,stats_known=False)
    return dict(service=shelf._service_public(service),remote_book=remote,chapters=chapters,local=local,
                geometry_token=token,directory_only=True,stats_known=False)


def matrix(shelf,service_id,book_id,preferred,token,expected_local_revision=""):
    if not isinstance(token,str) or len(token)!=64:raise ApiError(400,"缺少有效目录指纹，请刷新目录")
    with _LOCK_CREATION:
        if not hasattr(shelf,"_browse_matrix_guard"):shelf._browse_matrix_guard=threading.Lock()
        guard=shelf._browse_matrix_guard
    if not guard.acquire(blocking=False):return {"busy":True,"retry_after_ms":350}
    try:
        if expected_local_revision and getattr(shelf,"canonical_service",None) is not None:
            from ebook_crawler.canonical import directory_headers
            current=directory_headers(shelf.canonical_service,[preferred])
            if not current or current[0].get("revision")!=expected_local_revision:
                raise ApiError(409,"本地正文修订已变化，请刷新章节目录")
        service,raw=_transport(shelf,service_id,book_id,"published_only")
        if not raw or raw.get("published_only") is not True:return {"legacy":True}
        if raw.get("retired"):raise ApiError(409,"历史正文已退役，请重新选择当前书籍")
        chapters,actual=_geometry(raw,book_id)
        if actual!=token:raise ApiError(409,"远端书籍修订已变化，请刷新章节目录")
        remote=_remote_book(raw,book_id,chapters,known=True)
        candidate=_candidate(shelf,remote,preferred)
        if expected_local_revision and (not candidate or not candidate[1] or candidate[1].get("revision")!=expected_local_revision or candidate[0].get("id")!=preferred):
            raise ApiError(409,"本地正文修订已变化，请刷新章节目录")
        book,header,identity,known,error=_identity(shelf,candidate,resolve=True)
        if expected_local_revision and (not header or header.get("revision")!=expected_local_revision or not book or book["id"]!=preferred):
            raise ApiError(409,"本地正文修订已变化，请刷新章节目录")
        local=_align(chapters,remote,book,header,identity,known,error)
        voices={v["variant_id"]:v for v in remote["voices"]};matrix={}
        for voice in raw.get("voices") or []:
            if not isinstance(voice,dict):continue
            vid=str(voice.get("variant_id") or voice.get("voice_id") or "legacy");cells=voice.get("chapters")
            if not isinstance(cells,dict):raise ApiError(502,"远端音色章节统计不完整")
            matrix[vid]=cells
        for row in chapters:
            cells=[];known_stats=True
            for vid,voice in voices.items():
                info=matrix.get(vid,{}).get(str(row["index"]))
                if (not isinstance(info,dict) or any(type(info.get(k)) is not int or info[k]<0 for k in ("chunks_done","chunks_total","duration_ms","bytes"))
                        or not isinstance(info.get("ready"),bool)):
                    known_stats=False;continue
                cells.append({"variant_id":vid,"voice_id":voice["voice_id"],"voice_name":voice["voice_name"],
                              **{k:info.get(k) for k in ("chunks_done","chunks_total","duration_ms","bytes","ready")}})
            row.update(voices=cells,stats_known=known_stats)
        _local_cells(shelf,book,chapters,local,identity)
        if header is not None:
            from ebook_crawler.canonical import directory_headers
            fresh=directory_headers(shelf.canonical_service,[header["work_id"]])
            if not fresh or fresh[0].get("revision")!=header.get("revision"):
                raise ApiError(409,"本地正文修订已变化，请刷新章节目录")
        known_stats=all(r["stats_known"] for r in chapters) and all(v["stats_known"] for v in remote["voices"])
        return dict(service=shelf._service_public(service),remote_book=remote,chapters=chapters,local=local,
                    geometry_token=token,stats_known=known_stats,observed_at=raw.get("observed_at") or now_iso())
    finally:guard.release()

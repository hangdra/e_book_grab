"""Fast verified current-edition local clip lookup (never a synthesis request)."""
from collections import OrderedDict
from copy import copy
import hashlib
import json
from pathlib import Path
import threading
import sqlite3
from urllib.parse import quote, urlencode

from . import bookid
from .server import ApiError, AUDIO_EXTENSIONS, CHUNK_JSON_RE, _file_stamp, _pool_backend, is_within
from .historical_audio import _pool_refs, _owner, KIND

_LOCK=threading.Lock()
_GEOMETRY=OrderedDict()
_INDEXES=OrderedDict()


def invalidate_old_editions(shelf,key,revision):
    with _LOCK:
        for k in list(_GEOMETRY):
            if k[:2]==(id(shelf),str(key)) and k[2]!=revision:
                del _GEOMETRY[k]


def remember_edition(shelf, key, edition):
    revision=edition.get("revision")
    if not revision:return
    rows={}
    for ci,ch in enumerate(edition.get("chapters") or []):
        lines=ch.get("sentence_lines") or bookid.chapter_sentence_lines(ch)
        sentences=[s for line in lines for s in line]
        rows[ci]=(bookid.chapter_md5(sentences),b"".join(bytes.fromhex(bookid.sentence_md5(s)) for s in sentences),tuple(sentences))
    cache_key=(id(shelf),str(key),revision)
    with _LOCK:
        _GEOMETRY[cache_key]=rows;_GEOMETRY.move_to_end(cache_key)
        # Sentence strings are bounded with their geometry, and reused by the
        # public sentence-audio compatibility route instead of rehashing each
        # complete book. Keep at most two current editions.
        while len(_GEOMETRY)>2:_GEOMETRY.popitem(last=False)


def chapter_geometry(shelf,book,revision,chapter,*,target=False):
    k=(id(shelf),str(book["id"]),revision)
    with _LOCK:rows=_GEOMETRY.get(k)
    if rows is None:
        edition=shelf.edition(book["id"])
        if edition.get("revision")!=revision:raise ApiError(409,"书籍已更新，请重新打开")
        with _LOCK:rows=_GEOMETRY.get(k)
    row=(rows or {}).get(chapter)
    if row is None:raise ApiError(404,"该章不存在")
    if target:return row
    # The canonical cache always contains the target split. Read the
    # published playback overlay separately, including after a batch commit.
    from .edit_audio import load,flat
    with shelf.connection() as db:
        plan=load(db,book["id"],revision)["chapters"].get(str(chapter))
    if plan and plan["pending"]:
        sentences=flat(plan["lines"])
        return bookid.chapter_md5(sentences),b"".join(bytes.fromhex(bookid.sentence_md5(s)) for s in sentences),tuple(sentences)
    return row


def _geometry(shelf,book,revision,chapter,position):
    row=chapter_geometry(shelf,book,revision,chapter)
    if position<0 or position*16>=len(row[1]):raise ApiError(404,"该句不存在")
    return row[0],row[1][position*16:position*16+16].hex()


def _index(folder):
    p=folder/"index.json";stamp=_file_stamp(p)
    if not stamp or p.is_symlink():return None,None
    k=str(p.resolve())
    with _LOCK:
        cached=_INDEXES.get(k)
        if cached and cached[0]==stamp:
            _INDEXES.move_to_end(k);return cached[1],cached[2]
    try:
        index=json.loads(p.read_bytes())
        rows={c["index"]:c for c in index["chapters"] if type(c.get("index")) is int}
        if len(rows)!=len(index["chapters"]) or _file_stamp(p)!=stamp:return None,None
    except (OSError,ValueError,TypeError,KeyError):return None,None
    with _LOCK:
        _INDEXES[k]=(stamp,index,rows);_INDEXES.move_to_end(k)
        while len(_INDEXES)>24:_INDEXES.popitem(last=False)
    return index,rows


def _clip(folder,index,ch,ck,chapter,pos,expected_text_md5,*,pool_check=None):
    filename,manifest=ck.get("file"),ck.get("manifest")
    if (not isinstance(filename,str) or not isinstance(manifest,str) or
        filename!=Path(filename).name or manifest!=Path(manifest).name or "\\" in filename or "\\" in manifest):return None
    ap,mp=folder/filename,folder/manifest
    if (ap.suffix.lower() not in AUDIO_EXTENSIONS or not CHUNK_JSON_RE.fullmatch(mp.name)
        or ap.stem!=mp.stem or ap.is_symlink() or mp.is_symlink() or not is_within(ap,folder)
        or not is_within(mp,folder)):return None
    try:
        m=json.loads(mp.read_bytes())
        if ((m.get("chapter"),m.get("chunk"),m.get("first"),m.get("count"))!=(chapter,ck["index"],ck["first"],ck["count"])
            or m.get("voice_id")!=index.get("voice_id") or
            (index.get("variant_id") and m.get("variant_id")!=index["variant_id"]) or
            (m.get("source_book_id") and m["source_book_id"]!=index.get("book_id")) or
            (m.get("source_chapter_md5") and m["source_chapter_md5"]!=ch.get("md5")) or
            m.get("duration_ms")!=ck.get("duration_ms")):return None
        segments=m["segments"];total=m["duration_ms"];rate=m["sample_rate"];cursor=0;last_index=-1;parts=[]
        if type(total) is not int or total<=0 or type(rate) is not int or rate<=0 or len(segments)!=m.get("segment_count"):return None
        for s in segments:
            i=s["index"];start=s["start_ms"];duration=s["duration_ms"]
            # Blocks may omit unspoken punctuation-only sentences; missing
            # indices are not real audio. Verify ordered non-overlapping time.
            if (type(i) is not int or i<ck["first"] or i>=ck["first"]+ck["count"] or i<last_index or
                type(start) is not int or type(duration) is not int or duration<=0 or start<cursor or start+duration>total):return None
            cursor=start+duration;last_index=i
            if i==pos:parts.append(s)
        if not parts:return None
        text=parts[0].get("sentence_text")
        if not isinstance(text,str) or bookid.sentence_md5(text)!=expected_text_md5:return None
        end=parts[0]["start_ms"]
        for j,s in enumerate(parts):
            if (s.get("sentence_text")!=text or s.get("md5")!=expected_text_md5 or s.get("part_index")!=j
                or s.get("part_count")!=len(parts) or s["start_ms"]!=end):return None
            end=s["start_ms"]+s["duration_ms"]
        if m.get("storage_kind")==KIND:
            recipe=m["pool"]
            if (m.get("pool_owner")!=_owner(mp) or recipe.get("sample_rate")!=rate or
                abs(recipe.get("count",0)*1000/rate-total)>1):return None
            if pool_check is not None:
                pool_check(m)
            else:
                pool,_,_=_pool_backend();_pool_refs(pool,[m])
        elif not ap.is_file() or ap.stat().st_size<=0 or ap.stat().st_size!=ck.get("bytes") or ap.stat().st_size!=m.get("bytes"):
            return None
        return dict(start_ms=parts[0]["start_ms"],end_ms=end,file=filename,text=text,
                    virtual=m.get("storage_kind")==KIND)
    except (OSError,ValueError,TypeError,KeyError,RuntimeError,ImportError,sqlite3.Error):return None


def _current_indexes(shelf,book,header):
    """Read only registered indexes; no corpus scan or global writer lock."""
    if not header.get("complete") or not header.get("book_md5"):return
    try:root=shelf.resolve_audio(book,canonical_header=header)
    except ApiError:return
    if not root or not root.is_dir():return
    for folder in [root,*shelf._iter_voice_dirs(root)]:
        if folder.is_symlink() or not is_within(folder,root):continue
        index,chapters=_index(folder)
        if not index or index.get("book_md5")!=header["book_md5"] or not index.get("book_id") or not index.get("voice_id"):continue
        if header.get("remote_split") and index["book_id"]!=header.get("book_id"):continue
        corpus=folder.relative_to(root).as_posix() if folder!=root else "legacy"
        yield corpus,folder,index,chapters


def _playback_indexes(shelf,book,header):
    """Expose unchanged chapters of a recorded source only to the reader.

    The stored index remains bound to its old book. Changed chapters are
    served by exact sentence lookup, never by their former chunk offsets.
    """
    from .edit_audio import current_state,source_header
    seen=set()
    for entry in _current_indexes(shelf,book,header):
        seen.add(entry[0])
        yield entry
    state=current_state(shelf,book)
    if not state:return
    expected={ch["index"]:ch.get("md5") for ch in (book.get("content") or {}).get("chapters",[])}
    for source in state["sources"]:
        for corpus,folder,index,rows in _current_indexes(shelf,book,source):
            if corpus in seen or not source_header(shelf,book,state,folder,index):continue
            seen.add(corpus)
            aligned={ci:ch for ci,ch in rows.items() if expected.get(ci) and expected[ci]==ch.get("md5")}
            yield corpus,folder,index,aligned


def current_voices(shelf,book,header,*,with_indexes=False):
    from .server import public_readaloud_manifest
    voices=[]
    for corpus,folder,index,chapters in _playback_indexes(shelf,book,header):
        chunks=[ck for ch in chapters.values() for ck in ch.get("chunks") or []]
        meta=dict(key=corpus,voice_id=str(index["voice_id"]),voice_name=str(index.get("voice_name") or ""),
                  legacy=corpus=="legacy",relative_dir="" if corpus=="legacy" else corpus,
                  dir_abs=str(folder),chapters=len(chapters),chunks=len(chunks),
                  bytes=sum(int(ck.get("bytes") or 0) for ck in chunks),has_index=True,source="index")
        if with_indexes:
            # No duplicate sample prose per block or internal asset recipe.
            meta["index"]=dict(book_id=index["book_id"],book_md5=index["book_md5"],voice_id=meta["voice_id"],
                voice_name=meta["voice_name"],voice_key=corpus,legacy=meta["legacy"],_source="index",
                chapters=[dict(index=ci,md5=ch.get("md5"),title=ch.get("title",""),chunks=[
                    {k:ck[k] for k in ("index","first","count","duration_ms","bytes","file","manifest","voice_id","voice_name","storage_kind","format","retired_positions") if k in ck}
                    for ck in ch.get("chunks") or []]) for ci,ch in chapters.items()])
        if index["book_md5"]!=header["book_md5"]:
            meta["source"]="edited"
            if with_indexes:
                meta["index"].update(source_book_id=index["book_id"],source_book_md5=index["book_md5"],
                                     book_id=header["book_id"],book_md5=header["book_md5"],_source="edited")
        voices.append(meta)
    if not voices and not with_indexes:raise ApiError(404,"没有当前分句的本地朗读语料")
    return dict(version=1,book_id=book["id"],name=book.get("name"),audio_dir=str(shelf.resolve_audio(book,canonical_header=header) or ""),
                default=next((v["key"] for v in voices if v["legacy"]),voices[0]["key"] if voices else ""),
                multi=len(voices)>1,voices=voices,stats_source="registered_index")


def current_index(shelf,book,header,voice):
    from .server import public_readaloud_manifest
    for corpus,folder,index,chapters in _current_indexes(shelf,book,header):
        if voice and voice not in (corpus,corpus.removeprefix("voices/")):continue
        # Preserve the compatibility index schema; copy nested values rather
        # than mutating the cached authoritative metadata.
        result=dict(index,name=index.get("name") or book.get("name"),voice_key=corpus,legacy=corpus=="legacy",_source="index")
        result["chapters"]=[dict(ch,voice_id=ch.get("voice_id") or index["voice_id"],
              voice_name=ch.get("voice_name") or index.get("voice_name") or "",
              chunks=[dict(public_readaloud_manifest(ck,keep_kind=True),voice_id=ck.get("voice_id") or index["voice_id"],
                  voice_name=ck.get("voice_name") or index.get("voice_name") or "") for ck in ch.get("chunks") or []])
              for ch in chapters.values()]
        return result
    # A known mismatched legacy index is an identity conflict, not a missing
    # file. Preserve the existing 409 contract for explicit old corpus keys.
    if voice:
        root=shelf.resolve_audio(book,canonical_header=header)
        if root:
            folder=shelf._corpus_dir(root,voice);index,_=_index(folder)
            if index and index.get("book_md5")!=header["book_md5"]:raise ApiError(409,"朗读索引属于不同分句版本，禁止播放")
    raise ApiError(404,"没有当前分句的本地朗读索引")


def lookup(shelf,narration,key,data):
    from .manage_catalog import reader_row
    book,header,_=reader_row(shelf,key)
    revision=data.get("revision")
    if not header or not header.get("complete") or not revision or revision!=header.get("revision"):
        raise ApiError(409,"书籍已更新或尚未完成")
    chapter,pos=data.get("chapter"),data.get("position")
    if type(chapter) is not int or type(pos) is not int or chapter<0 or pos<0:raise ApiError(400,"无效句位置")
    chapter_hash,hashes,parts=chapter_geometry(shelf,book,revision,chapter)
    if pos>=len(parts):raise ApiError(404,"该句不存在")
    if "expected" in data and data["expected"]!=parts[pos]:
        raise ApiError(409,"分句已更新，请重新打开本书")
    return lookup_prepared(shelf,narration,book,header,data,chapter_hash,hashes[pos*16:pos*16+16].hex(),text=parts[pos])


def lookup_prepared(shelf,narration,book,header,data,chapter_hash,text_hash,*,text,strict_voice=False):
    revision=header["revision"];chapter=data["chapter"];pos=data["position"]
    requested=str(data.get("voice") or "");requested_key=str(data.get("corpus") or "")
    candidates=[]
    for corpus,folder,index,chapters in _playback_indexes(shelf,book,header):
        ch=chapters.get(chapter)
        if not ch or ch.get("md5")!=chapter_hash:continue
        voice=str(index["voice_id"])
        if strict_voice and voice!=requested:continue
        candidates.append((0 if requested_key and corpus==requested_key and (not requested or voice==requested) else
                           1 if voice==requested else 2,corpus,folder,index,ch))

    for _,corpus,folder,index,ch in sorted(candidates,key=lambda r:(r[0],r[1])):
        matches=[ck for ck in ch.get("chunks") or [] if type(ck.get("first")) is int and type(ck.get("count")) is int and ck["first"]<=pos<ck["first"]+ck["count"]]
        if len(matches)!=1:continue
        clip=_clip(folder,index,ch,matches[0],chapter,pos,text_hash)
        if clip is None:continue
        # Keep explicitly repaired audio of this exact occurrence above formal
        # audio, when the replacement matches the same voice/synthesis speed.
        speaker=copy(narration);speaker.voice=str(index["voice_id"]);speaker.speed=data.get("speed",1.0)
        if type(speaker.speed) not in (float,int) or not .25<=speaker.speed<=4:raise ApiError(400,"无效语速")
        asset=speaker.key(clip.pop("text"))
        with shelf.connection() as db:
            override=db.execute("SELECT replacement FROM shelf_sentence_audio WHERE book=? AND revision=? AND chapter=? AND position=? AND original_asset=?",
                (book["id"],revision,chapter,pos,asset)).fetchone()
        if override and speaker.path(override[0]).is_file():
            return dict(found=True,key=override[0],voice_id=index["voice_id"],voice_key=corpus,replaced=True)
        return dict(found=True,voice_id=index["voice_id"],voice_name=index.get("voice_name"),voice_key=corpus,
                    start_ms=clip["start_ms"],end_ms=clip["end_ms"],
                    url="/api/library/books/{}/readaloud/{}?{}".format(quote(book["id"],safe=""),quote(clip["file"],safe=""),
                        urlencode({"voice":corpus,"local_revision":revision,"virtual":"1" if clip["virtual"] else "0"})))
    from .edit_audio import lookup as edited_lookup
    return edited_lookup(shelf,narration,book,header,data,text,strict_voice)


def gap(shelf,narration,key,data):
    """Bounded lookahead: never send prefetch beyond the first local occurrence."""
    start,end=data.get("position"),data.get("until")
    if type(start) is not int or type(end) is not int or not 0<=start<end<=start+32:
        raise ApiError(400,"无效预取范围")
    data = dict(data)
    data.pop("expected",None)
    for position in range(start,end):
        if lookup(shelf,narration,key,dict(data,position=position)).get("found"):
            return {"first_local":position,"checked_until":position+1}
    return {"first_local":None,"checked_until":end}


def resolve_current_file(shelf,book,header,filename,corpus):
    """Recheck direct current URL at actual Range time, not a stale old scope."""
    if not isinstance(filename,str) or filename!=Path(filename).name or "\\" in filename:
        raise ApiError(400,"文件名非法")
    match=CHUNK_JSON_RE.fullmatch(Path(filename).with_suffix(".json").name)
    if not match:raise ApiError(404,"不是正式语料块")
    chapter=int(match.group(1));metadata=filename.endswith(".json")
    for key,folder,index,rows in _playback_indexes(shelf,book,header):
        if corpus and corpus not in (key,key.removeprefix("voices/")):continue
        ch=rows.get(chapter)
        if not ch:continue
        matches=[ck for ck in ch.get("chunks") or [] if ck.get("manifest" if metadata else "file")==filename]
        if len(matches)!=1:continue
        ck=matches[0];chapter_hash,_=_geometry(shelf,book,header["revision"],chapter,ck["first"])
        if ch.get("md5")!=chapter_hash:raise ApiError(409,"章节分句已改变")
        mp=folder/str(ck.get("manifest") or "")
        if mp.name!=ck.get("manifest") or mp.stem!=Path(filename).stem or mp.is_symlink() or not is_within(mp,folder):
            raise ApiError(409,"朗读清单位置无效")
        try:m=json.loads(mp.read_bytes())
        except (OSError,ValueError):raise ApiError(409,"朗读清单不存在或不可读取")
        if (m.get("chapter"),m.get("first"),m.get("count"),m.get("voice_id"))!=(chapter,ck["first"],ck["count"],index.get("voice_id")):
            raise ApiError(409,"朗读块位置或音色已改变")
        if metadata:return mp
        return shelf._resolve_readaloud_corpus_file(folder,filename,force_virtual=m.get("storage_kind")==KIND)
    raise ApiError(404,"文件不属于当前已登记语料；历史分句请使用历史朗读入口")

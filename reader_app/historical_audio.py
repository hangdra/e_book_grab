"""Explicit, read-only playback of a book's verified historical sentence geometry."""
from collections import OrderedDict
from contextlib import closing
import hashlib
import json
import os
import sqlite3
import unicodedata
from pathlib import Path
import threading

from . import bookid
from .server import ApiError, _file_stamp, _pool_backend, is_within, read_json_file
from .local_pool_migration import _chapter_plan, _groups, _safe_file, _json, _owner, MD5, KIND
from synthesis.src.novel_tts.services.identity import book_md5

_LIMIT=8
_CACHE=OrderedDict()
_LOCK=threading.Lock()


def _root_folders(shelf,book):
    """Only roots explicitly owned by this stable shelf record; no title search."""
    # reader_row supplies the current canonical snapshot path plus saved roots;
    # never take the whole-library writer lock or read current book prose.
    roots=[shelf.resolve_user_path(book.get("audio_dir"))]
    roots.extend(shelf.resolve_user_path(p) for p in (book.get("previous_audio_dirs") or []))
    # Existing hidden legacy view is eligible only through the same exact SQL
    # canonical_ref, never a same-title or guessed path match.
    for row in read_json_file(shelf.books_file,{}).get("legacy_audio_views",[]):
        if isinstance(row,dict) and book.get("canonical_ref") and row.get("canonical_ref")==book["canonical_ref"]:
            roots.append(shelf.resolve_user_path(row.get("audio_dir")))
    seen=set()
    for root in roots:
        if not root or root.is_symlink() or not root.is_dir() or not is_within(root,shelf.readaloud_dir):continue
        for folder in [root,*shelf._iter_voice_dirs(root)]:
            if folder.is_symlink() or not folder.is_dir() or not is_within(folder,root):continue
            folder=folder.resolve()
            if folder not in seen:
                seen.add(folder);yield folder


def _candidates(shelf,book):
    actual=(book.get("content") or {}).get("book_md5") or book.get("book_md5")
    if not actual:
        raise ApiError(409,"当前书籍身份未核验，不能选择历史朗读")
    from .edit_audio import current_state,source_header
    state=current_state(shelf,book)
    for folder in _root_folders(shelf,book):
        try:
            path=_safe_file(folder,"index.json")
            index=_json(path)
            digest=str(index.get("book_md5") or "")
            bid=str(index.get("book_id") or "")
            variant=str(index.get("variant_id") or "")
            if not MD5.fullmatch(digest) or digest==actual or not bid or not variant or not index.get("chapters"):continue
            if source_header(shelf,book,state,folder,index):continue
            token=hashlib.sha256(json.dumps([book["id"],str(folder),bid,digest,variant],ensure_ascii=False).encode()).hexdigest()
            yield token,folder,index,_file_stamp(path)
        except (OSError,ValueError,TypeError,KeyError):continue


def listing(shelf,book):
    return {"historical":[dict(token=token,book_id=index["book_id"],book_md5=index["book_md5"],
                 voice_id=str(index.get("voice_id") or ""),voice_name=str(index.get("voice_name") or "旧音色"),
                 candidate_chapters=len(index["chapters"]),verified=False)
              for token,folder,index,stamp in _candidates(shelf,book)]}


def _pool_refs(pool,manifests):
    """Strictly compare occurrence refs and asset metadata in bounded read batches."""
    if not manifests:return
    for start in range(0,len(manifests),128):
        batch=manifests[start:start+128]
        if not all(pool.validate_manifests(batch)):raise ValueError("历史压缩语料引用不完整")
        with closing(pool._checkpoint_connection()) as db:
            db.execute("BEGIN")
            for m in batch:
                rows=[tuple(r) for r in db.execute("SELECT position,asset FROM refs WHERE owner=? AND generation=? ORDER BY position",
                                 (m["pool_owner"],m["pool_generation"]))]
                if rows!=[(i,p["asset_id"]) for i,p in enumerate(m["pool"]["parts"])]:raise ValueError("历史压缩语料位置引用有误")


def _check_file(folder,ck,mp,ap,rate,total,m):
    if m.get("storage_kind")==KIND:
        recipe=m.get("pool") or {}
        if (m.get("pool_owner")!=_owner(mp) or not m.get("pool_generation") or
            recipe.get("sample_rate")!=rate or recipe.get("count")!=total):
            raise ValueError("历史压缩语料的采样时间轴或所有权不一致")
        return m
    if not ap.is_file() or ap.is_symlink() or not is_within(ap,folder) or ap.stat().st_size<=0:
        raise ValueError("历史实体音频文件缺失")
    if ap.stat().st_size!=ck.get("bytes") or ap.stat().st_size!=m.get("bytes"):
        raise ValueError("历史实体音频字节数与清单不一致")
    return None


def _prove(folder,index,stamp):
    chapters=[];chunks={};virtual=[]
    rows=sorted(index["chapters"],key=lambda c:c["index"])
    if len(rows)>20000:raise ValueError("历史章节数量超限")
    for ci,ch in enumerate(rows):
        if ch["index"]!=ci:raise ValueError("旧章位置不连续")
        blocks,_=_chapter_plan(folder,index,ch)
        sentences=[]
        for ck,mp,ap,rate,total,groups in blocks:
            if ap.name in chunks:raise ValueError("历史音频名称重复")
            m=_json(mp)
            rate2,total2,groups2=_groups(m,ch,ck,index)
            if (rate2,total2,groups2)!=(rate,total,groups):
                raise ValueError("历史清单在核验期间被更改")
            virtual_m=_check_file(folder,ck,mp,ap,rate,total,m)
            if virtual_m is not None:virtual.append(virtual_m)
            start=len(sentences);texts=[g["text"] for g in groups];sentences.extend(texts)
            chunks[ap.name]=(ci,ck,mp.name,tuple(texts))
        chapters.append(dict(index=ci,title=str(ch.get("title") or f"第{ci+1}章"),md5=ch["md5"],
                             sentences=sentences))
    if not chapters or book_md5({str(ch["index"]):ch for ch in chapters})!=index["book_md5"]:
        raise ValueError("无法重算完整历史书目MD5（旧章不全或文本不同）")
    if virtual:
        pool,_,_=_pool_backend();_pool_refs(pool,virtual)
    if stamp!=_file_stamp(folder/"index.json"):raise ValueError("历史索引刚刚变化，请重新选择")
    return dict(folder=folder,index=index,stamp=stamp,chapters=chapters,chunks=chunks)


def _scope(shelf,book,token,*,refresh=False):
    if not isinstance(token,str) or len(token)!=64:raise ApiError(404,"历史朗读版本不存在")
    key=(id(shelf),book["id"],book.get("revision"),token)
    with _LOCK:
        cached=_CACHE.get(key)
    actual=(book.get("content") or {}).get("book_md5") or book.get("book_md5")
    if (cached and not refresh and actual and cached["index"]["book_md5"]!=actual and
        cached["folder"] in _root_folders(shelf,book) and cached["stamp"]==_file_stamp(cached["folder"]/"index.json")):
        return cached
    candidate=next((row for row in _candidates(shelf,book) if row[0]==token),None)
    if not candidate:raise ApiError(404,"历史朗读版本不存在或已变更")
    _,folder,index,stamp=candidate
    key=(id(shelf),book["id"],book.get("revision"),token)
    with _LOCK:
        cached=_CACHE.get(key)
        if cached and not refresh and cached["stamp"]==stamp:
            _CACHE.move_to_end(key);return cached
    try:proof=_prove(folder,index,stamp)
    except (OSError,ValueError,TypeError,KeyError,ImportError,RuntimeError,sqlite3.Error) as exc:
        raise ApiError(409,"历史朗读版本未通过核验："+str(exc)) from exc
    with _LOCK:
        _CACHE[key]=proof;_CACHE.move_to_end(key)
        while len(_CACHE)>_LIMIT:_CACHE.popitem(last=False)
    return proof


def _normalized(text, *, without_punctuation=False):
    return "".join(c for c in str(text or "") if not c.isspace() and
                   (not without_punctuation or not unicodedata.category(c).startswith("P")))


def _canonical_layout(current, proof):
    """Monotone one-to-one canonical chapter mapping; no guessed headings.

    Canonical hierarchy and source text remain authoritative. Only old sentence
    boundaries / historical punctuation are substituted in displayed segments.
    """
    chapters=current.get("chapters") or [];old=proof["chapters"]
    if len(chapters)!=len(old):raise ValueError("历史章数与当前正文不同，不能安全保持目录")
    result=[];punctuation_changed=[]
    for i,(chapter,legacy) in enumerate(zip(chapters,old)):
        if legacy["index"]!=i or _normalized(chapter["title"])!=_normalized(legacy["title"]):
            raise ValueError(f"历史第{i+1}章标题或顺序与当前目录不同")
        canonical=_normalized(chapter["text"])
        historical=_normalized("".join(legacy["sentences"]))
        if canonical!=historical:
            if _normalized(canonical,without_punctuation=True)!=_normalized(historical,without_punctuation=True):
                raise ValueError(f"历史第{i+1}章正文与当前不同，无法安全配对")
            punctuation_changed.append(i)
        # The verified old sentence must remain one audio unit. For the usual
        # case, regroup into the canonical paragraph structure at the same
        # cumulative body offsets. If a historical sentence crosses a paragraph
        # boundary, keep it intact under its starting paragraph.
        no_p=i in punctuation_changed
        lines=chapter.get("sentence_lines") or bookid.chapter_sentence_lines(chapter)
        norm=lambda text:_normalized(text,without_punctuation=no_p)
        ends=[];n=0
        for line in lines:
            n+=len(norm("".join(line)));ends.append(n)
        grouped=[];cursor=0;line_index=0
        for text in legacy["sentences"]:
            while line_index<len(ends)-1 and cursor>=ends[line_index]:line_index+=1
            while len(grouped)<=line_index:grouped.append([])
            grouped[line_index].append(text);cursor+=len(norm(text))
        result.append(dict(chapter,sentence_lines=[line for line in grouped if line]))
    return result,punctuation_changed


def _layout(shelf,book,proof):
    # Current snapshot (not legacy reconstructed titles) owns the directory.
    expected=book.get("revision")
    canonical=shelf.edition(book["id"])
    revision=canonical.get("revision")
    if not expected or revision!=expected:raise ApiError(409,"当前正文刚刚改变，请重新打开电子书")
    try:chapters,changed=_canonical_layout(canonical,proof)
    except (ValueError,TypeError,KeyError) as exc:raise ApiError(409,str(exc)) from exc
    return canonical,chapters,changed


def edition(shelf,book,token):
    proof=_scope(shelf,book,token,refresh=True);index=proof["index"]
    current,chapters,changed=_layout(shelf,book,proof)
    proof["layout_revision"]=current["revision"]
    return dict(historical=True,token=token,book_id=index["book_id"],book_md5=index["book_md5"],
                voice_id=index.get("voice_id"),voice_name=index.get("voice_name"),chapters=chapters,volumes=current.get("volumes") or [],changes=[],
                revision="",current_revision=current["revision"],current_book_id=current.get("book_id"),
                historical_text_diff=bool(changed),historical_text_diff_chapters=changed,
                index=dict(book_id=index["book_id"],book_md5=index["book_md5"],
                  voice_id=index.get("voice_id"),voice_name=index.get("voice_name"),
                  chapters=[dict(index=c["index"],md5=c["md5"],chunks=[
                    {k:ck[k] for k in ("index","first","count","duration_ms","bytes","file","manifest") if k in ck}
                    for ck in c["chunks"]]) for c in index["chapters"]]))


def _mapped_scope(shelf,book,token,revision):
    if not revision or revision!=book.get("revision"):
        raise ApiError(409,"当前正文已更新，请重新选择历史分句")
    proof=_scope(shelf,book,token)
    # Index changes during Update invalidate the old proof but not the
    # historical token. Recheck canonical chapter layout before resuming.
    if proof.get("layout_revision")!=revision:
        _layout(shelf,book,proof);proof["layout_revision"]=revision
    return proof


def _read_chunk(proof,name):
    row=proof["chunks"].get(name)
    if row is None:raise ApiError(404,"该文件不属于此历史朗读版本")
    ci,ck,manifest_name,texts=row;folder=proof["folder"]
    try:
        mp=_safe_file(folder,manifest_name,manifest=True);ap=_safe_file(folder,name,required=False)
        m=_json(mp);ch=proof["chapters"][ci]
        rate,total,groups=_groups(m,ch,ck,proof["index"])
        if tuple(g["text"] for g in groups)!=texts:raise ValueError("历史原句已变化")
        vm=_check_file(folder,ck,mp,ap,rate,total,m)
        if vm is not None:
            pool,_,_=_pool_backend();_pool_refs(pool,[vm])
        return ci,ck,groups,rate,vm is not None
    except (OSError,ValueError,TypeError,KeyError,RuntimeError,ImportError,sqlite3.Error) as exc:
        raise ApiError(409,"历史朗读数据已变化："+str(exc)) from exc


def sentence(shelf,book,token,chapter,position,revision):
    proof=_mapped_scope(shelf,book,token,revision)
    try:ci=int(chapter);pos=int(position)
    except (TypeError,ValueError):raise ApiError(400,"历史句位置无效")
    if ci<0 or ci>=len(proof["chapters"]) or pos<0 or pos>=len(proof["chapters"][ci]["sentences"]):
        raise ApiError(404,"历史句不存在")
    for name,(ci2,ck,_,_) in proof["chunks"].items():
        if ci2==ci and ck["first"]<=pos<ck["first"]+ck["count"]:
            _,_,groups,rate,_=_read_chunk(proof,name)
            g=groups[pos-ck["first"]]
            from urllib.parse import quote
            return dict(historical=True,start_ms=g["start"]*1000/rate,end_ms=(g["start"]+g["count"])*1000/rate,
                 url=f"/api/library/books/{quote(str(book['id']),safe='')}/readaloud/history/{token}/audio/{quote(name,safe='')}?revision={quote(revision,safe='')}")
    raise ApiError(404,"此历史句没有有效音频")


def audio(shelf,book,token,name,revision):
    proof=_mapped_scope(shelf,book,token,revision);_,_,_,_,virtual=_read_chunk(proof,name)
    return shelf._resolve_readaloud_corpus_file(proof["folder"],name,force_virtual=virtual)

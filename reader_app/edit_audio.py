"""Revision-bound playback overlays for reader corrections and their download queue."""
from copy import copy
from difflib import SequenceMatcher
from collections import Counter, OrderedDict
import json
import re
import threading
import time
from urllib.parse import quote, urlencode
from uuid import uuid4

from ebook_crawler.narration import check_wav, digest
from synthesis.src.novel_tts.platform.net import direct_session

from . import bookid
from .server import ApiError, CHUNK_JSON_RE, _file_stamp, is_within
from .local_occurrence import _clip, _current_indexes, _index
from .manage_catalog import reader_row


def flat(lines):
    return [s for line in lines for s in line]


def preserve(lines, body, data):
    """Keep whole old spans. Only split the gaps between unchanged spans."""
    old = flat(lines)
    action = data.get("action", "replace")
    if action == "chapter":
        a = "".join(old)
        b = "".join(body.splitlines())
        matches = SequenceMatcher(None, a, b, autojunk=False).get_matching_blocks()
        cursor = 0
        keep = []
        for s in old:
            if any(i <= cursor and cursor + len(s) <= i+n for i,_,n in matches):
                keep.append(s)
            cursor += len(s)
    else:
        pos = data["position"]
        keep = old[:pos] + old[pos + (action in ("replace","delete")):]
    # Locate the suffix from the right, so an inserted duplicate never
    # consumes a neighbouring occurrence.
    spans = []
    end = len(body)
    if action != "chapter":
        split = pos + (action == "after")
        for s in reversed(keep[split:]):
            end = body.rfind(s, 0, end)
            if end < 0:
                return bookid.chapter_sentence_lines({"text":body})
            spans.append((end, s))
        keep = keep[:split]
    cursor = 0
    for s in keep:
        start = body.find(s, cursor, end)
        if start >= 0:
            spans.append((start,s))
            cursor = start + len(s)
    result = []
    spans.sort(reverse=True)
    cursor = 0
    for line in body.split("\n"):
        row = []
        last = cursor
        while spans and spans[-1][0]<cursor+len(line):
            start,s = spans.pop()
            if start>=cursor:
                row.extend(bookid.chapter_sentences({"text":body[last:start]}))
                row.append(s)
                last = start+len(s)
        row.extend(bookid.chapter_sentences({"text":body[last:cursor+len(line)]}))
        if row:
            result.append(row)
        cursor += len(line)+1
    return result


def load(db, key, revision):
    row = db.execute("SELECT payload FROM reader_edits WHERE book=? AND revision=?", (key,revision)).fetchone()
    return json.loads(row[0]) if row else {"sources":[], "chapters":{}}


def save(db, key, revision, state):
    db.execute("INSERT OR REPLACE INTO reader_edits VALUES(?,?,?)",
               (key,revision,json.dumps(state,ensure_ascii=False)))


def before_cleaning(shelf,key):
    """Capture registered sources under the shared service lock before SQL invalidation."""
    book,header,_ = reader_row(shelf,key)
    if not header or not header.get("complete"):
        return
    if not header.get("revision"):
        header = shelf._canonical_call("canonical_summary",key)
        book = shelf._view_row(header,book)
    with shelf.connection() as db:
        state = load(db,key,header["revision"])
        repairs = db.execute("""SELECT chapter,position,original_asset,replacement
            FROM shelf_sentence_audio WHERE book=? AND revision=?""",(key,header["revision"])).fetchall()
    if not state["sources"]:
        _recover_sources(shelf,book,state)
    source = shelf._canonical_payload(header)
    if any(idx["book_id"]==source["book_id"] for _,_,idx,_ in _current_indexes(shelf,book,source)):
        if source not in state["sources"]:
            state["sources"].insert(0,source)
    if state["sources"] or state["chapters"] or repairs:
        if not book["content"]["chapters"]:
            book = shelf._view_row(shelf._snapshot_for(book),book)
        texts = {ci:chapter_texts(shelf,book,ci) for ci in {r[0] for r in repairs}}
        return book,source,state,repairs,texts


def _project_sources(shelf,book,state):
    expected = {c["index"]:c for c in book["content"]["chapters"]}
    for source in state["sources"]:
        for _,folder,index,rows in _current_indexes(shelf,book,source):
            if not source_header(shelf,book,state,folder,index):
                continue
            for ci,ch in rows.items():
                if ci not in expected or (ch.get("md5")==expected[ci]["md5"] and not ch.get("retired_audio")):
                    continue
                state["chapters"].setdefault(str(ci),dict(id=uuid4().hex,pending=False,
                    title=expected[ci].get("title",""),voice=index["voice_id"],speed=1,cleaning=True))
    return state


def after_cleaning(shelf,key,bridge):
    prior,source,state,repairs,texts = bridge
    snap = shelf._snapshot_for(prior)
    if not snap.get("complete") or snap["revision"]==source["revision"]:
        return
    book = shelf._view_row(snap,prior)
    old = {ch["index"]:ch["md5"] for ch in prior["content"]["chapters"]}
    unchanged = {str(c["index"]) for c in book["content"]["chapters"] if old.get(c["index"])==c["md5"]}
    state["chapters"] = {ci:p for ci,p in state["chapters"].items() if ci in unchanged}
    _project_sources(shelf,book,state)
    # A repair belongs to a particular occurrence. Only carry an offset
    # change when the old and new chapter each contain one such sentence.
    shifted = {}
    for ci,before in texts.items():
        if str(ci) in unchanged or ci>=len(snap["chapters"]):
            continue
        after = flat(bookid.chapter_sentence_lines(snap["chapters"][ci]))
        counts = Counter(before)
        counts.update(after)
        positions = {t:p for p,t in enumerate(after) if counts[t]==2}
        shifted[ci] = {p:positions[t] for p,t in enumerate(before) if t in positions}
    with shelf.connection() as db:
        for ci,pos,original,replacement in repairs:
            target = pos if str(ci) in unchanged else shifted.get(ci,{}).get(pos)
            if target is not None:
                db.execute("INSERT OR IGNORE INTO shelf_sentence_audio VALUES(?,?,?,?,?,?)",
                           (key,snap["revision"],ci,target,original,replacement))
        save(db,key,snap["revision"],state)


def _recover_sources(shelf,book,state):
    """Read-only compatibility for replacements made before source registration."""
    if not book.get("book_id_contract") or book.get("remote_split") or not book.get("complete"):
        return state
    root = shelf.resolve_audio(book,canonical_header=book)
    if not root or root.is_symlink() or not root.is_dir() or not is_within(root,shelf.readaloud_dir):
        return state
    from .historical_audio_cleanup import _no_other_owners
    for folder in [root,*shelf._iter_voice_dirs(root)]:
        if folder.is_symlink() or not is_within(folder,root):
            continue
        index,rows = _index(folder)
        if not index or not rows or not index.get("voice_id"):
            continue
        digest = index.get("book_md5")
        if digest==book.get("book_md5") or not re.fullmatch("[0-9a-f]{32}",str(digest)):
            continue
        bid = bookid.book_id_from_md5(digest,**book["book_id_contract"])
        if bid!=index.get("book_id"):
            continue
        try:
            _no_other_owners(shelf,book,folder)
        except ValueError:
            continue
        if not book["content"]["chapters"]:
            from ebook_crawler.canonical import reader_snapshot
            snap = reader_snapshot(shelf.canonical_service,book["id"])
            if snap["revision"]!=book["revision"]:
                return state
            book = shelf._view_row(snap,book)
        expected = {c["index"]:c["md5"] for c in book["content"]["chapters"]}
        if not rows.keys()<=expected.keys():
            continue
        # A same-title directory or an unrelated split is never sufficient.
        if not any(ch.get("md5")==expected[ci] for ci,ch in rows.items()):
            for ci,ch in rows.items():
                inputs = candidates([("",folder,index,ch)])
                if inputs and any(match(inputs,ci,t) for t in chapter_texts(shelf,book,ci)):
                    break
            else:
                continue
        source = dict(work_id=book["id"],book_id=bid,book_md5=digest,complete=True)
        if source not in state["sources"]:
            state["sources"].append(source)
    return _project_sources(shelf,book,state) if state["sources"] else state


def current_state(shelf,book):
    """Return registered edits or verified local sources for this revision."""
    if not book.get("canonical_ref") or not book.get("revision") or not hasattr(shelf,"connection"):
        return {}
    with shelf.connection() as db:
        state = load(db,book["id"],book["revision"])
    if not state["sources"]:
        _recover_sources(shelf,book,state)
    return state if state["sources"] else {}


def source_header(shelf,book,state,folder,index):
    for source in state.get("sources",()):
        if (source.get("work_id") != book.get("canonical_ref") or
                source.get("book_md5") != index.get("book_md5") or
                source.get("book_id") != index.get("book_id")):
            continue
        root = shelf.resolve_audio(book,canonical_header=source)
        if root and not folder.is_symlink() and is_within(folder,root):
            return source
    return None


def chapter_texts(shelf,book,ci):
    from .local_occurrence import chapter_geometry
    return chapter_geometry(shelf,book,book["revision"],ci,target=True)[2]


def projected_intervals(shelf,book,folder,index,chapter,available,expected_md5):
    """Reindex only validated old clips. Never grant the old block a new identity."""
    ci = chapter["index"]
    plan = book["_edits"]["chapters"].get(str(ci))
    if not plan:
        return None
    if plan.get("target") is not None:
        texts = flat(plan["target"])
    else:
        texts = chapter_texts(shelf,book,ci)
    if bookid.chapter_md5(texts)!=expected_md5:
        return None
    inputs = candidates([("",folder,index,dict(chapter,chunks=available))])
    spans = []
    gaps = []
    from ebook_crawler.narration import speech_key
    profile = getattr(getattr(shelf,"narration",None),"profile","v1")
    for pos,text in enumerate(texts):
        if match(inputs,ci,text):
            spans.append((pos,pos+1))
        else:
            # Persist only keys, so a warm statistics hit never loads the book text.
            gaps.append((pos,speech_key(profile,index["voice_id"],text,plan["speed"])))
    return shelf._merge_intervals(spans),gaps


def include_downloads(shelf,book,variant):
    """WAVs live outside the pool. Recheck on warm hits without changing SQL byte totals."""
    if not variant.get("edit_gaps") or not variant.get("known") or not hasattr(shelf,"narration"):
        return variant
    spans = dict(variant["intervals"])
    for ci,gaps in variant["edit_gaps"].items():
        plan = book["_edits"]["chapters"][ci]
        if plan["pending"] or plan["voice"]!=variant["voice"]["voice_id"]:
            continue
        extra = [(p,p+1) for p,asset in gaps if shelf.replacement(shelf.narration,book["id"],book["revision"],int(ci),p,asset) or
                 cached_asset(shelf.narration,asset) or
                 shelf.clips.find_compatible(asset,book["id"])]
        spans[ci] = shelf._merge_intervals([tuple(pair) for pair in spans[ci]]+extra)
    return dict(variant,intervals=spans)


def apply_layout(chapter, plan):
    if plan:
        chapter.update(edit_voice=plan["voice"], edit_speed=plan["speed"], edit_pending=plan["pending"])
        chapter["edit_marked"] = plan.get("marked",[])
        if plan["pending"]:
            chapter["sentence_lines"] = plan["lines"]


def record(shelf, db, book, snap, result, state, old_lines, data):
    ci = data["chapter"]
    chapter = result["chapters"][ci]
    source = shelf._canonical_payload(snap)
    indexes = list(_current_indexes(shelf,book,source))
    if indexes and source not in state["sources"]:
        state["sources"].insert(0,source)
    previous = state["chapters"].get(str(ci),{})
    voice = str(data.get("voice") or previous.get("voice") or "")
    available = [str(idx["voice_id"]) for _,_,idx,rows in indexes if ci in rows]
    if not available:
        available = [str(idx["voice_id"]) for _,_,idx,rows in sources(shelf,book,state,ci,voice,False)]
    if available and voice not in available:
        voice = available[0]
    if not voice and hasattr(shelf,"narration"):
        voice = shelf.narration.voice
    speed = data.get("speed",previous.get("speed",1))
    if type(speed) not in (int,float) or not .25 <= speed <= 4:
        speed = 1
    plan = dict(id=uuid4().hex, title=chapter.get("title",""), voice=voice, speed=speed, pending=True,
                lines=preserve(old_lines,chapter["text"],data),
                target=bookid.chapter_sentence_lines(chapter))
    before = flat(previous.get("target",old_lines))
    after = flat(plan["target"])
    unchanged = {i for i,(a,b) in enumerate(zip(before,after)) if a==b}
    if previous.get("id"):
        if (previous["voice"],previous["speed"])==(voice,speed):
            plan["marked"] = [i for i in previous.get("marked",[]) if i in unchanged]
            for pos, in db.execute("SELECT DISTINCT position FROM edit_candidates WHERE plan=?",(previous["id"],)).fetchall():
                if pos in unchanged:
                    db.execute("UPDATE edit_candidates SET plan=? WHERE plan=? AND position=?",
                               (plan["id"],previous["id"],pos))
        db.execute("DELETE FROM edit_candidates WHERE plan=?",(previous["id"],))
    for row in db.execute("""SELECT position,original_asset,replacement FROM shelf_sentence_audio
            WHERE book=? AND revision=? AND chapter=?""",(book["id"],snap["revision"],ci)).fetchall():
        if row[0] in unchanged:
            db.execute("INSERT OR REPLACE INTO shelf_sentence_audio VALUES(?,?,?,?,?,?)",
                       (book["id"],result["revision"],ci,*row))
    # Keep provenance for downloaded single WAVs even after another edit
    # replaces the pending layout. Old indexed clips are also discoverable
    # from their manifests, including edits made before this ledger existed.
    live = set(flat(plan["lines"])+flat(plan["target"]))
    prior = state.setdefault("retired",{})
    for pos,text in enumerate(flat(old_lines)):
        if text in live:
            continue
        row = dict(chapter=ci,position=pos,text=text,voice=previous.get("voice") or voice,
                   speed=previous.get("speed",speed))
        prior[bookid.sentence_md5(text)+"-"+str(ci)] = row
    state["chapters"][str(ci)] = plan
    save(db,book["id"],result["revision"],state)
    response = dict(body=chapter["text"],sentence_lines=plan["target"])
    apply_layout(response,plan)
    return response


_position_cache = OrderedDict()
_position_lock = threading.Lock()


def invalidate_positions(paths):
    with _position_lock:
        for path in paths:
            _position_cache.pop(path,None)


def _positions(path, stamp):
    with _position_lock:
        cached = _position_cache.get(path)
        if cached and cached[0]==stamp:
            _position_cache.move_to_end(path)
            return cached[1]
    try:
        parts = json.loads(path.read_bytes())["segments"]
        rows = {s["sentence_text"]:s["index"] for s in parts if s.get("part_index")==0}
    except (OSError,ValueError,TypeError,KeyError,AttributeError):
        return {}
    with _position_lock:
        if stamp and _file_stamp(path)==stamp:
            _position_cache[path] = (stamp,rows)
            _position_cache.move_to_end(path)
            while len(_position_cache)>256:
                _position_cache.popitem(last=False)
    return rows


def sources(shelf,book,state,ci,voice,strict):
    for header in state["sources"]:
        for corpus,folder,index,rows in _current_indexes(shelf,book,header):
            if ci not in rows or (strict and voice != index["voice_id"]):
                continue
            yield corpus,folder,index,rows[ci]


def candidates(inputs):
    """Build the chapter text map once per queue scan, never decode a whole book."""
    result = {}

    for corpus,folder,index,ch in inputs:
        for ck in ch.get("chunks") or []:
            name = ck.get("manifest")
            if not isinstance(name,str) or not CHUNK_JSON_RE.fullmatch(name):
                continue
            path = folder/name
            if path.is_symlink() or not is_within(path,folder):
                continue
            for text,pos in _positions(path,_file_stamp(path)).items():
                if isinstance(text,str) and type(pos) is int:
                    result.setdefault(text,[]).append((folder,index,ch,ck,pos))
    return result


def match(inputs,ci,text):
    for folder,index,ch,ck,pos in inputs.get(text,()):
        clip = _clip(folder,index,ch,ck,ci,pos,bookid.sentence_md5(text))
        if clip and clip["text"] == text:
            return folder,index,clip


def cached(speaker,text):
    return cached_asset(speaker,speaker.key(text))


def cached_asset(speaker,asset):
    with speaker.db._connection() as db:
        row = db.execute("SELECT byte_count FROM speech_assets WHERE asset=?",(asset,)).fetchone()
    return asset if row and speaker.ready(asset,row[0]) else None


def lookup(shelf,narration,book,header,data,text,strict=False,file=False):
    key,rev,ci = book["id"],header["revision"],data["chapter"]
    with shelf.connection() as db:
        state = load(db,key,rev)
    if not state["sources"]:
        _recover_sources(shelf,book,state)
    plan = state["chapters"].get(str(ci),{})
    if not state["chapters"]:
        return {"found":False}
    voice = data.get("voice") or ""
    if not strict and plan.get("voice") and not (voice and plan.get("cleaning")):
        voice = plan["voice"]
    speaker = copy(narration)
    speaker.voice = voice
    speaker.speed = data.get("speed",1) if strict else plan.get("speed",data.get("speed",1))
    inputs = sorted(sources(shelf,book,state,ci,voice,strict),key=lambda x:x[2]["voice_id"]!=voice)
    if type(speaker.speed) not in (int,float) or not .25<=speaker.speed<=4:
        raise ApiError(400,"无效语速")
    if not file and voice:
        override = shelf.replacement(speaker,key,rev,ci,data["position"],speaker.key(text))
        if override:
            return dict(found=True,key=override,voice_id=voice,replaced=True)
    hit = match(candidates(inputs),ci,text)
    if hit:
        folder,index,clip = hit
        stamp = str(_file_stamp((folder/clip["file"]).with_suffix(".json")))
        if file:
            if data.get("stamp") != stamp:
                raise ApiError(409,"音频片段已变化，请重新播放")
            if data.get("filename") != clip["file"] or data.get("voice") != index["voice_id"]:
                raise ApiError(409,"旧语料已变化")
            return shelf._resolve_readaloud_corpus_file(folder,clip["file"],force_virtual=clip["virtual"])
        query = urlencode(dict(revision=rev,chapter=ci,position=data["position"],voice=index["voice_id"],
                               filename=clip["file"],stamp=stamp,sentence=bookid.sentence_md5(text)))
        return dict(found=True,voice_id=index["voice_id"],voice_name=index.get("voice_name"),
                    start_ms=clip["start_ms"],end_ms=clip["end_ms"],
                    url="/api/library/books/"+quote(key,safe="")+"/edit-clip?"+query)
    if file:
        raise ApiError(404,"旧语料不可用")
    asset = cached(speaker,text) if voice else None
    if asset:
        return dict(found=True,key=asset,voice_id=voice)
    if voice and plan:
        clip = shelf.clips.find_compatible(speaker.key(text),key)
        if clip:
            return dict(clip,found=True,voice_id=voice)
    return dict(found=False,edit_pending=plan.get("pending",False))


def resolve(shelf,narration,key,query):
    from .local_occurrence import chapter_geometry
    book,header,_ = reader_row(shelf,key)
    if not header or header["revision"] != query.get("revision"):
        raise ApiError(409,"书籍已更新")
    try:
        ci,pos = int(query["chapter"]),int(query["position"])
        text = chapter_geometry(shelf,book,header["revision"],ci)[2][pos]
        if pos<0 or bookid.sentence_md5(text)!=query["sentence"]:
            raise ValueError
    except (ValueError,KeyError,IndexError):
        raise ApiError(409,"分句已更新")
    return lookup(shelf,narration,book,header,dict(query,chapter=ci,position=pos),text,True,True)


def missing(shelf,book,header,ci,state,plan,speaker):
    texts = flat(plan["target"]) if plan["pending"] else chapter_texts(shelf,book,ci)
    if not plan["pending"]:
        for pos in plan.get("marked",[]):
            yield dict(position=pos,text=texts[pos])
        return
    inputs = candidates(sources(shelf,book,dict(sources=[header]+state["sources"]),ci,speaker.voice,True))
    with shelf.connection() as db:
        queued = {r[0] for r in db.execute("SELECT DISTINCT position FROM edit_candidates WHERE plan=?",(plan["id"],))}
        approved = {(p,k):v for p,k,v in db.execute("""SELECT position,original_asset,replacement
            FROM shelf_sentence_audio WHERE book=? AND revision=? AND chapter=?""",
            (book["id"],header["revision"],ci))}
    keys = [speaker.key(t) for t in texts]
    sizes = {}
    with speaker.db._connection() as db:
        for i in range(0,len(keys),500):
            group = keys[i:i+500]
            marks = ",".join("?" for _ in group)
            sizes.update(db.execute(f"SELECT asset,byte_count FROM speech_assets WHERE asset IN ({marks})",group))
    for pos,text in enumerate(texts):
        replacement = approved.get((pos,keys[pos]))
        if pos in queued or pos in plan.get("marked",[]):
            yield dict(position=pos,text=text)
        elif replacement and cached_asset(speaker,replacement):
            continue
        elif not speaker.voice or not (speaker.ready(keys[pos],sizes.get(keys[pos])) or match(inputs,ci,text)
                                    or shelf.clips.find_compatible(keys[pos],book["id"])):
            yield dict(position=pos,text=text)


def pending(shelf,narration):
    with shelf.connection() as db:
        rows = list(db.execute("SELECT * FROM reader_edits"))
    for key,rev,payload in rows:
        try:
            book,header,_ = reader_row(shelf,key)
        except ApiError:
            continue
        if not header or header["revision"]!=rev:
            continue
        state = json.loads(payload)
        for chapter,plan in state["chapters"].items():
            if not plan["pending"] and not plan.get("marked"):
                continue
            ci = int(chapter)
            speaker = copy(narration)
            speaker.voice = plan["voice"] or narration.voice
            speaker.speed = plan["speed"]
            yield book,header,ci,state,plan,speaker


def previous_audio(shelf,speaker,book,header,ci,pos,text):
    from .local_occurrence import chapter_geometry, lookup_prepared
    chapter_hash,hashes,parts = chapter_geometry(shelf,book,header["revision"],ci,target=True)
    if pos>=len(parts) or parts[pos]!=text:
        raise ApiError(409,"目标分句已变化")
    data = dict(chapter=ci,position=pos,voice=speaker.voice,speed=speaker.speed)
    return lookup_prepared(shelf,speaker,book,header,data,chapter_hash,
                           hashes[pos*16:pos*16+16].hex(),text=text,strict_voice=True)


def listing(shelf,narration):
    # Never report completion with candidate rows read before the last commit.
    job = dict(getattr(shelf,"edit_job",{}))
    items = []
    for book,header,ci,state,plan,speaker in pending(shelf,narration):
        chapters = (book.get("content") or {}).get("chapters") or []
        title = chapters[ci].get("title") if ci<len(chapters) else ""
        sentences = list(missing(shelf,book,header,ci,state,plan,speaker))
        with shelf.connection() as db:
            versions = {}
            for pos,vid in db.execute("SELECT position,id FROM edit_candidates WHERE plan=? ORDER BY rowid",(plan["id"],)):
                versions.setdefault(pos,[]).append(vid)
        for row in sentences:
            pos = row["position"]
            if pos in versions:
                row["versions"] = versions[pos]
            if pos in versions or pos in plan.get("marked",[]):
                old = previous_audio(shelf,speaker,book,header,ci,pos,row["text"])
                if old.get("found"):
                    row["old"] = old
        items.append(dict(id=plan["id"],book=book["id"],revision=header["revision"],name=book["name"],
                          chapter=ci,title=title or plan["title"],voice=speaker.voice,speed=speaker.speed,
                          sentences=sentences))
    return dict(items=items,services=shelf.list_services(),job=job)


def toggle(shelf,narration,data):
    from .local_occurrence import lookup as local_lookup
    key,ci,pos = data.get("book"),data.get("chapter"),data.get("position")
    speed = data.get("speed",1)
    if (not isinstance(key,str) or not isinstance(data.get("expected"),str)
            or not isinstance(data.get("voice",""),str) or type(speed) not in (int,float) or not .25<=speed<=4):
        raise ApiError(400,"无效的分句或音色")
    hit = local_lookup(shelf,narration,key,data)
    book,header,_ = reader_row(shelf,key)
    key,rev = book["id"],header["revision"]
    with shelf.connection() as db:
        state = load(db,key,rev)
        plan = state["chapters"].setdefault(str(ci),dict(pending=False,manual=True))
        if plan["pending"] and flat(plan["target"])[pos:pos+1]!=[data["expected"]]:
            raise ApiError(409,"请先确认本章改稿，分句切换后再标记")
        marked = plan.setdefault("marked",[])
        if pos in marked:
            marked.remove(pos)
            db.execute("DELETE FROM edit_candidates WHERE plan=? AND position=?",(plan["id"],pos))
            if not marked and plan.get("manual"):
                del state["chapters"][str(ci)]
            added = False
        else:
            voice = hit.get("voice_id") or data.get("voice") or plan.get("voice") or narration.voice
            if marked or plan["pending"]:
                if (voice and plan["voice"] and voice!=plan["voice"]) or speed!=plan["speed"]:
                    raise ApiError(409,"请先完成本章其他音色或语速的待选句")
            else:
                chapters = (book.get("content") or {}).get("chapters") or []
                plan.update(id=uuid4().hex,voice=voice,speed=speed,
                            title=chapters[ci].get("title","") if ci<len(chapters) else "")
            marked.append(pos)
            added = True
        save(db,key,rev,state)
    return dict(added=added)


def confirm(shelf,narration,data):
    key,ci,pos,choice = (data.get(k) for k in ("book","chapter","position","choice"))
    if not isinstance(key,str) or type(ci)!=int or type(pos)!=int or not isinstance(choice,str):
        raise ApiError(400,"无效的确认请求")
    book,header,_ = reader_row(shelf,key)
    if not header or header["revision"]!=data.get("revision"):
        raise ApiError(409,"正文已更新，请刷新")
    rev = header["revision"]
    with shelf.connection() as db:
        state = load(db,key,rev)
        plan = state["chapters"].get(str(ci),{})
        if not plan.get("id") or plan["id"]!=data.get("plan"):
            raise ApiError(409,"待选列表已变化")
        speaker = copy(narration)
        speaker.voice,speaker.speed = plan["voice"],plan["speed"]
        remaining = list(missing(shelf,book,header,ci,state,plan,speaker))
        row = next((r for r in remaining if r["position"]==pos),None)
        if not row and not (pos==-1 and choice=="ready" and not remaining and plan["pending"]):
            raise ApiError(409,"该句已变化，请刷新")
        if choice=="old":
            old = previous_audio(shelf,speaker,book,header,ci,pos,row["text"])
            if not old.get("found") or old!=data.get("old"):
                raise ApiError(409,"原音频已变化，请刷新后试听")
        elif row:
            audio = db.execute("SELECT audio FROM edit_candidates WHERE plan=? AND position=? AND id=?",
                               (plan["id"],pos,choice)).fetchone()
            if not audio:
                raise ApiError(409,"候选已失效")
            plan.pop("manual",None)
            asset = digest("reader-review",choice)
            speaker.publish(asset,audio[0])
            db.execute("INSERT OR IGNORE INTO shelf_speech VALUES(?,?)",(key,asset))
            db.execute("INSERT OR REPLACE INTO shelf_sentence_audio VALUES(?,?,?,?,?,?)",
                       (key,rev,ci,pos,speaker.key(row["text"]),asset))
        if pos in plan.get("marked",[]):
            plan["marked"].remove(pos)
        db.execute("DELETE FROM edit_candidates WHERE plan=? AND position=?",(plan["id"],pos))
        if len(remaining)<=1:
            plan["pending"] = False
            for field in ("lines","target","id","marked","manual"):
                plan.pop(field,None)
        save(db,key,rev,state)
    return dict(confirmed=True)


def windows(sentences):
    batch = []
    size = 0
    for sentence in sentences:
        length = len(sentence["text"])
        if batch and (len(batch)==32 or size+length>8192):
            yield batch
            batch,size = [],0
        batch.append(dict(id=str(sentence["position"]),text=sentence["text"]))
        size += length
    if batch:
        yield batch


def download(speaker,items):
    """Use the reader's batch endpoint, keeping item identifiers local to this window."""
    endpoint = speaker.url+"/api/v1/tts/prefetch"
    params = dict(session_id=uuid4().hex)
    options = dict(allow_redirects=False,timeout=(5,180))
    with direct_session() as client:
        with client.post(endpoint,json=dict(params,items=items,voice_id=speaker.voice,
                         speed=speaker.speed,cache=True,auto_markup=True,
                         sampling_params=dict(seed=uuid4().int % (2**31))),**options) as response:
            if response.status_code in (404,405):
                for item in items:
                    yield int(item["id"]),speaker.fetch_audio(item["text"],force=True,seed=uuid4().int % (2**31))[0]
                return
            if response.status_code!=200:
                raise ApiError(502,f"批量合成返回 HTTP {response.status_code}")
            result = response.json()
        wid = result.get("window_id","")
        if not re.fullmatch("[a-zA-Z0-9_-]{1,128}",wid):
            raise ApiError(502,"合成服务未返回有效批次")
        url = endpoint+"/"+wid
        deadline = time.monotonic()+600
        ready = set()
        while True:
            for item in result.get("items",[]):
                if item.get("status")!="ready" or item["id"] in ready:
                    continue
                if not any(i["id"]==item["id"] for i in items):
                    raise ApiError(502,"合成服务返回未知句号")
                with client.get(url+"/audio",params=dict(params,item_id=item["id"]),stream=True,**options) as response:
                    if response.status_code!=200:
                        raise ApiError(502,f"下载音频返回 HTTP {response.status_code}")
                    audio = speaker.read_audio(response)
                ready.add(item["id"])
                yield int(item["id"]),audio
            if result.get("complete"):
                break
            if result.get("status")=="cancelled" or time.monotonic()>deadline:
                raise ApiError(502,"批次已取消或超时")
            time.sleep(1.2)
            with client.get(url,params=params,**options) as response:
                if response.status_code!=200:
                    raise ApiError(502,f"查询合成进度返回 HTTP {response.status_code}")
                result = response.json()
                if result.get("window_id")!=wid:
                    raise ApiError(502,"批次标识不一致")
        if any(item["id"] not in ready for item in items):
            raise ApiError(502,"部分句子合成失败，已保留成功下载的音频")


def invalidate_books(shelf,books):
    manager = getattr(shelf,"_manage_detail_jobs",None)
    if manager:
        with manager.lock:
            for key in books:
                manager.jobs.pop(key,None)
                manager.local_matrices.pop(key,None)


def run(shelf,narration,ids,url,voice,job):
    from .book_deletion import audio_access
    try:
        selected = []
        unmatched = set(ids)
        plans = {i.partition(":")[0] for i in ids}
        for book,header,ci,state,plan,speaker in pending(shelf,narration):
            pid = plan["id"]
            if pid not in plans:
                continue
            speaker.url = url
            speaker.voice = speaker.voice or voice
            if not speaker.voice:
                raise ApiError(400,"请填写缺省音色 ID")
            rows = []
            for row in missing(shelf,book,header,ci,state,plan,speaker):
                token = pid+":"+str(row["position"])
                if token in ids or pid in ids:
                    rows.append(row)
                    unmatched.discard(token)
                    unmatched.discard(pid)
            if rows:
                selected.append((book["id"],header["revision"],ci,pid,speaker,rows))
        if unmatched:
            raise ApiError(409,"待合成列表已变化，请刷新")
        with shelf.lock:
            shelf.edit_active = {(pid,r["position"]) for _,_,_,pid,_,rows in selected for r in rows}
        for key,rev,ci,pid,speaker,rows in selected:
            with audio_access(shelf,key):
                for items in windows(rows):
                    if reader_row(shelf,key)[1]["revision"]!=rev:
                        raise ApiError(409,"合成期间正文发生变化，请刷新队列")
                    for pos,audio in download(speaker,items):
                        check_wav(audio)
                        with shelf.lock,shelf.connection() as db:
                            state = load(db,key,rev)
                            plan = state["chapters"].get(str(ci),{})
                            if plan.get("id")!=pid or reader_row(shelf,key)[1]["revision"]!=rev:
                                raise ApiError(409,"待合成列表已变化，请刷新")
                            if not plan["voice"]:
                                plan["voice"] = speaker.voice
                                save(db,key,rev,state)
                            db.execute("INSERT INTO edit_candidates VALUES(?,?,?,?,?)",(uuid4().hex,key,pid,pos,audio))
                        with shelf.lock:
                            shelf.edit_active.discard((pid,pos))
                            job["downloaded"] += 1
        job.update(status="completed")
    except Exception as exc:
        job.update(status="failed",error=str(exc) or "批次处理失败")


def start(shelf,narration,data):
    if not isinstance(data,dict):
        raise ApiError(400,"无效的请求")
    with shelf.lock:
        if getattr(shelf,"edit_job",{}).get("status")=="running":
            if data.get("action")!="confirm" or shelf.edit_active is None:
                raise ApiError(409,"已有批次正在合成")
            if type(data.get("position"))!=int or (str(data.get("plan")),data.get("position")) in shelf.edit_active:
                raise ApiError(409,"该句正在合成，请稍后确认")
        if data.get("action")=="toggle":
            return toggle(shelf,narration,data)
        if data.get("action")=="confirm":
            result = confirm(shelf,narration,data)
            invalidate_books(shelf,[data["book"]])
            return result
        service = next((s for s in shelf.list_services() if s["id"]==data.get("service")),None)
        ids = data.get("ids")
        if not service or not isinstance(ids,list) or not ids or not all(isinstance(i,str) for i in ids):
            raise ApiError(400,"请选择已登记服务和待合成章节")
        shelf.edit_active = None
        job = shelf.edit_job = dict(id=uuid4().hex,status="running",downloaded=0)
        threading.Thread(target=run,args=(shelf,narration,set(ids),service["url"].rstrip("/"),
                         str(data.get("voice") or "").strip(),job),daemon=True).start()
        return dict(job=job)

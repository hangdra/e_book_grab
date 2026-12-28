"""Revision-bound playback overlays for reader corrections and their download queue."""
from copy import copy
from difflib import SequenceMatcher
from collections import OrderedDict
import json
import re
import threading
import time
from urllib.parse import quote, urlencode
from uuid import uuid4

from ebook_crawler.narration import MAX_BYTES
from synthesis.src.novel_tts.platform.net import direct_session

from . import bookid
from .server import ApiError, CHUNK_JSON_RE, _file_stamp, is_within
from .local_occurrence import _clip, _current_indexes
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


def current_state(shelf,book):
    """Only an edit recorded against this exact canonical revision can bridge indexes."""
    if not book.get("canonical_ref") or not book.get("revision") or not hasattr(shelf,"connection"):
        return {}
    with shelf.connection() as db:
        state = load(db,book["id"],book["revision"])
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
        extra = [(p,p+1) for p,asset in gaps if cached_asset(shelf.narration,asset) or
                 shelf.clips.find_compatible(asset,book["id"])]
        spans[ci] = shelf._merge_intervals([tuple(pair) for pair in spans[ci]]+extra)
    return dict(variant,intervals=spans)


def apply_layout(chapter, plan):
    if plan:
        chapter.update(edit_voice=plan["voice"], edit_speed=plan["speed"], edit_pending=plan["pending"])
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
    plan = state["chapters"].get(str(ci),{})
    if not state["chapters"]:
        return {"found":False}
    voice = data.get("voice") or ""
    if not strict and plan.get("voice"):
        voice = plan["voice"]
    speaker = copy(narration)
    speaker.voice = voice
    speaker.speed = data.get("speed",1) if strict else plan.get("speed",data.get("speed",1))
    inputs = sorted(sources(shelf,book,state,ci,voice,strict),key=lambda x:x[2]["voice_id"]!=voice)
    if type(speaker.speed) not in (int,float) or not .25<=speaker.speed<=4:
        raise ApiError(400,"无效语速")
    if not file and voice:
        with shelf.connection() as db:
            override = db.execute("""SELECT replacement FROM shelf_sentence_audio
                WHERE book=? AND revision=? AND chapter=? AND position=? AND original_asset=?""",
                (key,rev,ci,data["position"],speaker.key(text))).fetchone()
        if override and speaker.path(override[0]).is_file():
            return dict(found=True,key=override[0],voice_id=voice,replaced=True)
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
    inputs = candidates(sources(shelf,book,dict(sources=[header]+state["sources"]),ci,speaker.voice,True))
    texts = flat(plan["target"])
    keys = [speaker.key(t) for t in texts]
    sizes = {}
    with speaker.db._connection() as db:
        for i in range(0,len(keys),500):
            group = keys[i:i+500]
            marks = ",".join("?" for _ in group)
            sizes.update(db.execute(f"SELECT asset,byte_count FROM speech_assets WHERE asset IN ({marks})",group))
    for pos,text in enumerate(texts):
        if not speaker.voice or not (speaker.ready(keys[pos],sizes.get(keys[pos])) or match(inputs,ci,text)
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
            if not plan["pending"]:
                continue
            ci = int(chapter)
            speaker = copy(narration)
            speaker.voice = plan["voice"] or narration.voice
            speaker.speed = plan["speed"]
            yield book,header,ci,state,plan,speaker


def listing(shelf,narration):
    services = shelf.list_services()
    items = []
    for book,header,ci,state,plan,speaker in pending(shelf,narration):
        chapters = (book.get("content") or {}).get("chapters") or []
        title = chapters[ci].get("title") if ci<len(chapters) else ""
        items.append(dict(id=plan["id"],book=book["id"],name=book["name"],chapter=ci,title=title or plan["title"],
                          voice=speaker.voice,speed=speaker.speed,total=len(flat(plan["target"])),
                          sentences=list(missing(shelf,book,header,ci,state,plan,speaker))))
    return dict(items=items,services=services,job=getattr(shelf,"edit_job",{}))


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
                         speed=speaker.speed,cache=True,auto_markup=True),**options) as response:
            if response.status_code in (404,405):
                for item in items:
                    speaker.render(speaker.key(item["text"]),item["text"])
                    yield item["text"]
                return
            if response.status_code!=200:
                raise ApiError(502,f"批量合成返回 HTTP {response.status_code}")
            result = response.json()
        wid = result.get("window_id","")
        if not re.fullmatch("[a-zA-Z0-9_-]{1,128}",wid):
            raise ApiError(502,"合成服务未返回有效批次")
        url = endpoint+"/"+wid
        deadline = time.monotonic()+600
        while not result.get("complete"):
            if result.get("status")=="cancelled" or time.monotonic()>deadline:
                raise ApiError(502,"批次已取消或超时")
            time.sleep(1.2)
            with client.get(url,params=params,**options) as response:
                if response.status_code!=200:
                    raise ApiError(502,f"查询合成进度返回 HTTP {response.status_code}")
                result = response.json()
                if result.get("window_id")!=wid:
                    raise ApiError(502,"批次标识不一致")
        ready = {i["id"] for i in result["items"] if i["status"]=="ready"}
        for item in items:
            if item["id"] not in ready:
                continue
            with client.get(url+"/audio",params=dict(params,item_id=item["id"]),stream=True,**options) as response:
                if response.status_code!=200:
                    raise ApiError(502,f"下载音频返回 HTTP {response.status_code}")
                if response.headers.get("x-tts-engine")=="mock" and speaker.profile!="mock":
                    raise ApiError(502,"合成服务返回占位音频")
                audio = bytearray()
                for part in response.iter_content(65536):
                    audio.extend(part)
                    if len(audio)>MAX_BYTES:
                        raise ApiError(502,"单句音频过大")
                speaker.publish(speaker.key(item["text"]),audio,response.headers.get("x-tts-cache-key"))
            yield item["text"]
        if any(item["id"] not in ready for item in items):
            raise ApiError(502,"部分句子合成失败，已保留成功下载的音频")


def run(shelf,narration,ids,url,voice,job):
    from .book_deletion import audio_access
    try:
        ready = []
        selected = [entry for entry in pending(shelf,narration) if entry[4]["id"] in ids]
        if len(selected)!=len(ids):
            raise ApiError(409,"待合成列表已变化，请刷新")
        for book,header,ci,state,plan,speaker in selected:
            speaker.url = url
            speaker.voice = speaker.voice or voice
            if not speaker.voice:
                raise ApiError(400,"请填写缺省音色 ID")
            key = book["id"]
            with audio_access(shelf,key):
                for items in windows(missing(shelf,book,header,ci,state,plan,speaker)):
                    if reader_row(shelf,key)[1]["revision"] != header["revision"]:
                        raise ApiError(409,"合成期间正文发生变化，请刷新队列")
                    for text in download(speaker,items):
                        asset = cached(speaker,text)
                        if not asset:
                            raise ApiError(502,"下载未完成")
                        with shelf.connection() as db:
                            db.execute("INSERT OR IGNORE INTO shelf_speech VALUES(?,?)",(key,asset))
                        job["downloaded"] += 1
            ready.append((book,header,ci,plan,speaker))
        # A failed batch leaves every old layout active. Already verified
        # WAVs remain reusable on retry, even after process restart.
        with shelf.lock,shelf.connection() as db:
            for book,header,ci,plan,speaker in ready:
                key,rev = book["id"],header["revision"]
                if reader_row(shelf,key)[1]["revision"] != rev:
                    raise ApiError(409,"正文已变化，请刷新队列")
                state = load(db,key,rev)
                current = state["chapters"][str(ci)]
                if current["id"] != plan["id"] or next(missing(shelf,book,header,ci,state,plan,speaker),None):
                    raise ApiError(409,"分句或本地音频发生变化，请重试")
                state["chapters"][str(ci)] = dict(pending=False,voice=speaker.voice,speed=speaker.speed)
                save(db,key,rev,state)
        books = sorted({row[0]["id"] for row in ready})
        manager = getattr(shelf,"_manage_detail_jobs",None)
        if manager:
            with manager.lock:
                for key in books:
                    manager.jobs.pop(key,None)
                    manager.local_matrices.pop(key,None)
        job.update(books=books,status="completed")
    except Exception as exc:
        job.update(status="failed",error=str(exc) or "批次处理失败")


def start(shelf,narration,data):
    with shelf.lock:
        if getattr(shelf,"edit_job",{}).get("status")=="running":
            raise ApiError(409,"已有批次正在合成")
        service = next((s for s in shelf.list_services() if s["id"]==data.get("service")),None)
        ids = data.get("ids")
        if not service or not isinstance(ids,list) or not ids or not all(isinstance(i,str) for i in ids):
            raise ApiError(400,"请选择已登记服务和待合成章节")
        job = shelf.edit_job = dict(id=uuid4().hex,status="running",downloaded=0)
        threading.Thread(target=run,args=(shelf,narration,set(ids),service["url"].rstrip("/"),
                         str(data.get("voice") or "").strip(),job),daemon=True).start()
        return dict(job=job)

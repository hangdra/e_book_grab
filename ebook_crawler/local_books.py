"""本机共享目录。只从各库登记的 ID 解析正文，列目录不触发导入。"""
import json
import logging
import threading
import time
import uuid
from functools import lru_cache
from pathlib import Path

from .errors import ApiError
from reader_app.server import ApiError as ReaderError


def _reader_entries(server, canonical=None):
    shelf=server.library
    if canonical is None:
        canonical={r["work_id"]:r for r in server.service.canonical_list()}
    with shelf.lock:
        books=json.loads(shelf.books_file.read_text("utf8")).get("books",[])
    for row in books:
        ref=row.get("canonical_ref") or row.get("work_id")
        current=canonical.get(ref)
        if current:
            if current.get("complete"):
                path=shelf.resolve_user_path(row.get("book_path")) or shelf.books_dir/(str(row["id"])+".txt")
                yield row,path,(current.get("size"),current.get("revision_ns"))
            continue
        # Only an old unbound catalogue may need the reader's migration path.
        try:
            current_row=shelf.get_book_raw(row["id"])
        except ReaderError:
            continue
        ref=current_row.get("canonical_ref") or current_row.get("work_id")
        current=canonical.get(ref)
        if current and current.get("complete"):
            path=shelf.resolve_user_path(current_row.get("book_path")) or shelf.books_dir/(str(current_row["id"])+".txt")
            yield current_row,path,(current.get("size"),current.get("revision_ns"))


def _local_catalog(server):
    for row in server.service.db.list_books():
        if row.get("crawled_chapters"):
            yield "clean:" + row["id"], row["title"], None
    for row, path, _sig in _reader_entries(server):
        yield "reader:" + row["id"], row["name"], path


def catalog(server):
    yield from _local_catalog(server)
    root = server.local_speech.directory.resolve()
    index = root / "readaloud/books.json"
    if not index.is_file():
        return
    seen = set()
    for key, row in json.loads(index.read_text("utf8")).get("books", {}).items():
        path = (index.parent / row.get("dir", "") / "book.json").resolve()
        if path.is_relative_to(root) and path.is_file() and path not in seen:
            seen.add(path)
            yield "tts:" + key, row.get("name") or key, path


def _origin_entries(server):
    shelf=server.library
    canonical={row["work_id"]:row for row in server.service.canonical_list()}
    reader_entries=list(_reader_entries(server,canonical))
    for row,path,sig in reader_entries:
        try:
            row=shelf.get_book_raw(row["id"])
        except ReaderError:
            continue
        ref=row.get("canonical_ref") or row.get("work_id")
        current=canonical.get(ref)
        if current and current.get("complete"):
            yield "reader:"+row["id"],path,["canonical",ref,current["revision"]],current["book_md5"]
    for work,current in canonical.items():
        if current.get("complete"):
            yield "clean:"+work,None,["canonical",work,current["revision"]],current["book_md5"]


def _save_origins(path, entries):
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix("." + uuid.uuid4().hex + ".tmp")
        tmp.write_text(json.dumps(entries, ensure_ascii=False), "utf8")
        tmp.replace(path)
    except OSError:
        logging.getLogger(__name__).warning("无法保存书籍来源缓存", exc_info=True)


def _scan_origins(server, publish):
    from reader_app import bookid
    target = server.local_speech.directory / "cache" / "local-origins-v1.json"
    try:
        cache = json.loads(target.read_text("utf8"))
        if not isinstance(cache, dict):
            cache = {}
    except (OSError, ValueError):
        cache = {}
    current, origins, pending = {}, {}, []

    def record(key, signature, digest):
        current[key] = [signature, digest]
        label = "本机阅读库" if key.startswith("reader:") else "本机清洗书库"
        origins.setdefault(digest, set()).add(label)

    for key, path, revision, digest in _origin_entries(server):
        signature = [bookid.MD5_VERSION, bookid.SPLITTER_VERSION, revision]
        old = cache.get(key)
        if (not digest and isinstance(old, list) and len(old) == 2
                and old[0] == signature and isinstance(old[1], str)):
            digest = old[1]
        if digest:
            record(key, signature, digest)
        else:
            pending.append((key, path, signature))

    def snapshot(remaining):
        publish({"origins": {k: sorted(v) for k, v in origins.items()},
                 "book_md5s": {key: value[1] for key, value in current.items()},
                 "remaining": remaining})

    last = time.monotonic()
    if pending:
        snapshot(len(pending))
    # Complete canonical summaries already include the digest. No old TXT or
    # a second parse of the full novel is performed during origin polling.
    if current != cache:
        _save_origins(target, current)
    snapshot(0)


def origins_progress(server, poll=False):
    def publish(state):
        with server.origins_lock:
            server.origins_progress = state

    def run():
        try:
            _scan_origins(server, publish)
        except Exception:
            logging.getLogger(__name__).exception("书籍来源核对失败")
            publish({"origins": {}, "book_md5s": {}, "remaining": 0, "failed": True})

    with server.origins_lock:
        state = server.origins_progress
        if state is not None and (poll or state["remaining"]):
            return state
        server.origins_progress = {"origins": {}, "book_md5s": {}, "remaining": -1}
        worker = threading.Thread(target=run, daemon=True)
        worker.start()
    worker.join(timeout=0.1)
    return server.origins_progress


def local_origins(server):
    state = origins_progress(server)
    while state["remaining"]:
        time.sleep(0.05)
        state = origins_progress(server, poll=True)
    return state["origins"]


@lru_cache(maxsize=256)
def _tts_book_md5(path, size, mtime_ns):
    """Actual registered TTS content fingerprint, not the index/alias ID."""
    from reader_app import bookid
    meta = json.loads(path.read_text("utf8"))
    digest = str(meta.get("md5") or meta.get("book_md5") or "").lower()
    if len(digest) == 32 and all(c in "0123456789abcdef" for c in digest):
        return digest
    chapters = meta.get("chapters") or {}
    if not chapters:
        return ""
    return bookid.book_md5_from_chapter_texts([
        "\n".join(str(value or "").strip() for value in chapters[key].get("sentences", []))
        for key in sorted(chapters, key=int)
    ])


def catalog_rows(server):
    """Join an incremental origin scan with registered TTS fingerprints."""
    state = origins_progress(server)
    hashes = dict(state.get("book_md5s") or {})
    rows = []
    canonical = {row["work_id"]:row for row in server.service.canonical_list()}
    reader_refs={}
    for row, _, _ in _reader_entries(server,canonical):
        try:
            row=server.library.get_book_raw(row["id"])
            reader_refs[row["id"]]=row.get("canonical_ref") or row.get("work_id")
        except ReaderError:
            continue
    current_ids={r.get("book_id") for r in canonical.values() if r.get("book_id")}
    by_id={r.get("book_id"):r for r in canonical.values() if r.get("book_id")}
    for key, name, path in catalog(server):
        digest = hashes.get(key, "")
        if key.startswith("tts:") and path:
            try:
                stat = path.stat()
                digest = _tts_book_md5(path, stat.st_size, stat.st_mtime_ns)
            except (OSError, ValueError, KeyError, TypeError):
                digest = ""
            if digest:
                hashes[key] = digest
        ref = key[6:] if key.startswith("clean:") else reader_refs.get(key[7:]) if key.startswith("reader:") else None
        # Never promote an old splitter's geometry MD5 to the current ID.
        tts_id=key[4:] if key.startswith("tts:") else None
        snap = canonical.get(ref) or (by_id.get(tts_id) if tts_id else None) or {}
        if snap:
            digest = snap.get("book_md5") or ""
            if digest: hashes[key]=digest
        rows.append({"id":key,"title":name,"book_md5":digest,
                     "work_id":snap.get("work_id"),"canonical_ref":snap.get("work_id"),
                     "book_id":snap.get("book_id") or tts_id,
                     "tts_book_id":snap.get("tts_book_id") or tts_id,
                     "complete":snap.get("complete"),"historical":bool(tts_id and tts_id not in current_ids)})
    return {"books": rows, "book_md5s": hashes, "remaining": state.get("remaining", 0)}


def _selected_snapshot(server, key):
    """Resolve registered local aliases; TTS history is never a current book."""
    if not isinstance(key, str):
        raise ApiError("无效书籍ID", 400)
    service = server.service
    if key.startswith("clean:"):
        return service.canonical_snapshot(key[6:])
    if key.startswith("reader:"):
        try:
            row = server.library.get_book_raw(key[7:])
            ref = row.get("canonical_ref")
            if not ref:
                # Lazy legacy registration is implemented by Shelf.
                server.library.book_bytes(row)
                row = server.library.get_book_raw(key[7:])
                ref = row.get("canonical_ref") or row.get("work_id")
            return service.canonical_snapshot(ref)
        except ReaderError as exc:
            raise ApiError(exc.message, exc.status) from exc
    if key.startswith("tts:"):
        try:
            return service.canonical_snapshot(key)
        except ApiError as exc:
            if exc.status_code != 404:
                raise
            # A pre-existing TTS record may have no alias yet. Only resolve by
            # an unambiguous current content identity; never read old text.
            return service.canonical_snapshot(key[4:])
    raise ApiError("本地书籍ID不存在", 404)


def _complete_snapshot(server, key):
    snap = _selected_snapshot(server, key)
    if not snap.get("complete") or not snap.get("text"):
        raise ApiError("书籍章节未齐", 409)
    return snap


def source(server, key):
    snap = _complete_snapshot(server, key)
    return snap.get("title") or snap.get("name"), snap["text"]


def open_book(server, payload):
    key = payload.get("id")
    target = payload.get("target")
    snap = _complete_snapshot(server, key)
    work = snap["work_id"]
    title = snap.get("title") or snap.get("name")
    if target == "clean" and not key.startswith("clean:"):
        book = server.service.db.get_book(work)
        if not book:
            raise ApiError("统一书籍记录不存在", 404)
        return {"ok":True,"book":server.service._public_book(book,None),
                "work_id":work,"book_id":snap["book_id"],"book_md5":snap["book_md5"],
                "reused":True}
    if target == "reader" and not key.startswith("reader:"):
        try:
            result = server.library.link_canonical(work,name=title)
        except ReaderError as exc:
            raise ApiError(exc.message,exc.status) from exc
        row = result.get("book") or result
        return {"id":row["id"],"name":row["name"],"work_id":work,"book_id":snap["book_id"],
                "book_md5":snap["book_md5"],"created":bool(result.get("created",False))}
    if target == "tts" and not key.startswith("tts:"):
        return {"name":title,"text":snap["text"],"origin":key.split(":")[0],
                "canonical_ref":work,"work_id":work,"book_id":snap["book_id"],
                "book_md5":snap["book_md5"],"canonical_revision":snap["revision"]}
    raise ApiError("请选择不同的目标", 400)


def tts_catalog_rows(server):
    """One current SQL directory, joined with the worker's immutable content registrations."""
    import http.client
    worker_rows = []
    available = False
    target = server.local_speech.proxy_target()
    if target:
        conn = http.client.HTTPConnection(target[0],int(target[1]),timeout=20)
        try:
            conn.request("GET","/api/v1/reader/books")
            response = conn.getresponse()
            if response.status == 200:
                data=json.loads(response.read())
                worker_rows = data.get("books") or []
                available = True
        except (OSError,ValueError,http.client.HTTPException):
            pass
        finally:
            conn.close()
    registered = {str(row.get("book_id")):row for row in worker_rows if isinstance(row,dict)}
    books=[]
    current_ids=set()
    for row in server.service.canonical_list():
        cid=row.get("tts_book_id") or row.get("book_id")
        current_ids.add(cid)
        old=registered.get(cid) or {}
        digest=row.get("book_md5") or ""
        matched=bool(old and (old.get("book_md5") or old.get("md5"))==digest
                     and (old.get("canonical_ref") or old.get("work_id"))==row["work_id"]
                     and str(old.get("canonical_revision") or "")==str(row.get("revision") or ""))
        books.append(dict(old if matched else {},**{
            "book_id":cid,"tts_book_id":cid,"book_md5":digest,"md5":digest,
            "work_id":row["work_id"],"canonical_ref":row["work_id"],
            "canonical_revision":row.get("revision"),"name":row.get("title") or row.get("name"),
            "complete":bool(row.get("complete")),"registered":matched if available else None,
            "legacy_registration":bool(old and not matched),
            "total":row.get("total_chapters",old.get("total",0)),"historical":False,
            "sources":row.get("sources",[]),
        }))
    history=[dict(row,historical=True,registered=True) for key,row in registered.items()
             if key not in current_ids]
    return {"books":books,"historical_books":history,"worker_available":available}


def predict_shared(server, payload):
    from synthesis.src.novel_tts.services import book_import
    from .text_tools import predict_book

    if not all(isinstance(k, str) for k in payload["book_ids"]):
        raise ApiError("书籍 ID 无效。", 400)
    results = []
    for key in dict.fromkeys(payload["book_ids"]):
        if ":" not in key:
            response = server.service.text_tools("predict", dict(payload, book_ids=[key]))
            results.extend(response["results"])
            continue
        name, text = source(server, key)
        chapters = book_import.parse_book(text)["chapters"]
        rows = (dict(idx=i, title=row.get("title"), content=row["text"])
                for i, row in enumerate(chapters))
        results.append(dict(book_id=key, name=name, **predict_book(server.service, rows, payload)))
    return {"results": results}

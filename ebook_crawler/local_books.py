"""本机共享目录。只从各库登记的 ID 解析正文，列目录不触发导入。"""
import base64
import json
import logging
import threading
import time
import uuid
from pathlib import Path

from .errors import ApiError


def _reader_entries(server):
    shelf = server.library
    with shelf.lock:
        books = json.loads(shelf.books_file.read_text("utf8")).get("books", [])
    for row in books:
        path = shelf.resolve_user_path(row.get("book_path"))
        if path and path.is_file() and path.suffix.lower() in (".txt", ".text", ".md"):
            yield row, path


def _local_catalog(server):
    for row in server.service.db.list_books():
        if row.get("crawled_chapters"):
            yield "clean:" + row["id"], row["title"], None
    for row, path in _reader_entries(server):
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
    for row, path in _reader_entries(server):
        try:
            stat = path.stat()
        except OSError:
            continue
        sig = [stat.st_size, stat.st_mtime_ns]
        content = server.library._cached_identity(row)
        known = content.get("book_md5") if sig == [
            content.get("file_size"), content.get("file_mtime_ns")] else None
        yield "reader:" + row["id"], path, [str(path), *sig], known
    for key, revision in server.service.db.original_revisions().items():
        yield "clean:" + key, None, revision, None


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
        signature = [bookid.MD5_VERSION, revision]
        old = cache.get(key)
        if (not digest and isinstance(old, list) and len(old) == 2
                and old[0] == signature and isinstance(old[1], str)):
            digest = old[1]
        if digest:
            record(key, signature, digest)
        else:
            pending.append((key, path, signature))

    def snapshot(remaining):
        publish({"origins": {k: sorted(v) for k, v in origins.items()}, "remaining": remaining})

    last = time.monotonic()
    if pending:
        snapshot(len(pending))
    for index, (key, path, signature) in enumerate(pending, 1):
        try:
            text = (bookid.decode_book_bytes(path.read_bytes()) if path else
                    server.service.download_info(key[6:], "original")[0])
            digest = bookid.book_id_for("", bookid.parse_book(text)["chapters"]).removeprefix("bk_")
            record(key, signature, digest)
        except (ApiError, OSError, ValueError):
            logging.getLogger(__name__).warning("无法核对书籍来源 %s", key)
        if index < len(pending) and time.monotonic() - last >= 0.5:
            snapshot(len(pending) - index)
            last = time.monotonic()
        if index % 20 == 0 and index < len(pending):
            _save_origins(target, current)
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
            publish({"origins": {}, "remaining": 0, "failed": True})

    with server.origins_lock:
        state = server.origins_progress
        if state is not None and (poll or state["remaining"]):
            return state
        server.origins_progress = {"origins": {}, "remaining": -1}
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


def source(server, key):
    from synthesis.src.novel_tts.services.book_import import decode_book_text

    for uid, title, path in catalog(server):
        if uid != key:
            continue
        if uid.startswith("clean:"):
            return title, server.service.download_info(uid[6:], "original")[0]
        if uid.startswith("reader:"):
            return title, decode_book_text(path.read_bytes())
        meta = json.loads(path.read_text("utf8"))
        raw = Path((meta.get("source") or {}).get("path") or "").resolve()
        if raw.is_relative_to(server.local_speech.directory.resolve()) and raw.is_file() and raw.suffix.lower() in (".txt", ".md", ".text"):
            return title, decode_book_text(raw.read_bytes())
        chapters = meta.get("chapters", {})
        blocks = []
        for idx in sorted(chapters, key=int):
            chapter = chapters[idx]
            blocks.append(chapter.get("title") or f"第{int(idx)+1}章")
            blocks.extend("    " + text for text in chapter.get("sentences", []))
        return title, "\n".join(blocks)
    raise ApiError("来源书籍不存在，请刷新共享列表。", 404)


def open_book(server, payload):
    key = payload.get("id")
    target = payload.get("target")
    if target == "reader" and isinstance(key, str) and key.startswith("clean:"):
        from reader_app.shelf import publish_cleaned
        return publish_cleaned(server.service, server.library, key[6:], "original")
    title, text = source(server, key)
    if target == "clean" and not key.startswith("clean:"):
        encoded = base64.b64encode(text.encode()).decode()
        return server.service.import_txt_book(title + ".txt", encoded, title=title)
    if target == "reader" and not key.startswith("reader:"):
        return server.library.publish(key, title, text, "本机共享")
    if target == "tts" and not key.startswith("tts:"):
        return {"name": title, "text": text, "origin": key.split(":")[0]}
    raise ApiError("请选择其他书库中的书籍。", 400)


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

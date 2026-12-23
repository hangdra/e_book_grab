"""本机共享目录。只从各库登记的 ID 解析正文，列目录不触发导入。"""
import base64
import json
from pathlib import Path

from .errors import ApiError


def catalog(server):
    for row in server.service.db.list_books():
        if row.get("crawled_chapters"):
            yield "clean:" + row["id"], row["title"], None
    shelf = server.library
    with shelf.lock:
        books = json.loads(shelf.books_file.read_text("utf8")).get("books", [])
    for row in books:
        path = shelf.resolve_user_path(row.get("book_path"))
        if path and path.is_file() and path.suffix.lower() in (".txt", ".text", ".md"):
            yield "reader:" + row["id"], row["name"], path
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
        return {"name": title, "text": text}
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

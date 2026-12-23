"""Push current book contents between two LAN instances."""
import json
import re
import secrets
import time
from ipaddress import IPv4Address, ip_network
from urllib.parse import urlsplit
from uuid import uuid4

import requests

from reader_app import bookid
from reader_app.server import ApiError as ReaderError, read_json_file
from .errors import ApiError
from .database import now_utc

LIMIT = 96 * 1024 * 1024
NETWORKS = tuple(map(ip_network, ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "127.0.0.0/8")))


def destination(raw):
    try:
        raw = str(raw).strip()
        url = urlsplit(raw if "://" in raw else "http://" + raw)
        ip = IPv4Address(url.hostname)
        if (url.scheme == "http" and url.username is None and url.path in ("", "/")
                and not url.query and not url.fragment and url.port != 0
                and any(ip in net for net in NETWORKS)):
            return f"http://{ip}:{url.port or 8111}"
    except (ValueError, TypeError):
        pass
    raise ApiError("请输入局域网 IPv4 地址，例如 192.168.1.20:8111。", 400)


def remote(base, operation, payload):
    body = json.dumps(payload, ensure_ascii=False).encode()
    if len(body) > LIMIT:
        raise ApiError("单本传输数据超过 96 MiB。", 413)
    try:
        with requests.Session() as client:
            client.trust_env = False
            with client.post(base + "/api/sync/" + operation, data=body,
                             headers={"Content-Type": "application/json"},
                             timeout=(5, 120 if operation == "receive" else 8),
                             allow_redirects=False, stream=True) as response:
                result = json.loads(response.raw.read(8192))
                if response.status_code == 200 and isinstance(result, dict) and result.get("protocol") == "books-1":
                    return result
                if isinstance(result, dict) and result.get("error"):
                    raise ApiError(str(result["error"])[:200], 502)
    except (requests.RequestException, ValueError, OSError):
        pass
    raise ApiError("目标未响应或版本不兼容，请检查地址、网络和目标端 --lan 设置。", 502)


def reader_books(shelf):
    return read_json_file(shelf.books_file, {"books": []})["books"]


def catalog(server):
    with server.library.lock:
        books = [dict(kind="reader", id=b["id"], title=b["name"], version="当前正文")
                 for b in reader_books(server.library)]
    for b in server.service.db.list_books():
        ready = b["total_chapters"] and b["crawled_chapters"] == b["total_chapters"]
        books.append(dict(kind="crawler", id=b["id"], title=b["title"],
                          version="简体" if b["simplified_status"] == "done" else "当前正文",
                          blocked="" if ready else "章节未齐"))
    return books


def sections(service, book):
    key = book["id"]
    rows = service.db.get_all_chapters(key, include_content=True)
    if service._book_simplified_ready(book) and service.db.count_simplified_contents(key):
        rows = service._simplified_export_chapters(key, rows)
    if not rows or any(r.get("kind") != "volume" and r.get("content") is None for r in rows):
        raise ApiError("章节未齐，请补齐后再同步。", 409)
    return [dict(kind=r.get("kind") or "chapter", title=r["title"],
                 content=r.get("content") or "", volume_title_override=r.get("volume_title_override"))
            for r in rows]


def export_book(server, kind, key):
    if kind == "reader":
        shelf = server.library
        with shelf.lock:
            book = shelf.get_book_raw(key)
            path = shelf.resolve_user_path(book["book_path"])
            if not path or not path.is_file():
                raise ApiError("找不到电子书文件。", 404)
            return dict(kind=kind, title=book["name"], text=bookid.decode_book_bytes(path.read_bytes()))
    service = server.service
    with service._state_lock:
        book = service.db.get_book(key)
        if kind != "crawler" or not book:
            raise ApiError("书籍不存在。", 404)
        if service.db.active_tasks_for_book(key):
            raise ApiError("请等当前书籍处理完成后重试。", 409)
        return dict(kind=kind, title=book["title"], author=book["author"] or "",
                    chapters=sections(service, book))


def receive(server, data):
    title = data.get("title")
    if not isinstance(title, str) or not title.strip() or len(title) > 300:
        raise ApiError("书名无效。", 400)
    if data.get("kind") == "reader":
        text = data.get("text")
        if not isinstance(text, str) or not text.strip():
            raise ApiError("正文为空。", 400)
        shelf = server.library
        with shelf.lock:
            for book in reader_books(shelf):
                if book["name"] == title:
                    path = shelf.resolve_user_path(book["book_path"])
                    if path and path.is_file() and bookid.decode_book_bytes(path.read_bytes()) == text:
                        return False
            path = shelf.books_dir / ("sync-" + uuid4().hex + ".txt")
            with path.open("xb") as output:
                output.write(text.encode())
            shelf.add_book(dict(name=title, book_path=shelf.store_path(path),
                                audio_dir=shelf.store_path(shelf.dir / "audio" / path.stem)))
            return True

    rows, author = data.get("chapters"), data.get("author")
    if (data.get("kind") != "crawler" or not isinstance(author, str)
            or not isinstance(rows, list) or not rows or len(rows) > 100000):
        raise ApiError("书籍格式无效。", 400)
    for row in rows:
        if (not isinstance(row, dict) or row.get("kind") not in ("chapter", "volume")
                or not isinstance(row.get("title"), str) or not isinstance(row.get("content"), str)
                or not isinstance(row.get("volume_title_override"), (str, type(None)))
                or set(row) != {"kind", "title", "content", "volume_title_override"}):
            raise ApiError("章节格式无效。", 400)
    if not any(r["kind"] == "chapter" and r["content"].strip() for r in rows):
        raise ApiError("没有可同步的章节正文。", 400)
    service = server.service
    with service._state_lock:
        for book in service.db.list_books():
            if (book["title"] == title and (book["author"] or "") == author
                    and book["crawled_chapters"] == book["total_chapters"]
                    and not service.db.active_tasks_for_book(book["id"])):
                if sections(service, book) == rows:
                    return False
        key = uuid4().hex
        url = "upload://" + key
        now = now_utc()
        for index, row in enumerate(rows, 1):
            row.update(idx=index, url=f"{url}/chapters/{index}", crawled_at=now,
                       word_count=len(re.sub(r"\s", "", row["content"])))
        service.db.create_book(book_id=key, source_url=url, directory_url=url, title=title,
                               author=author, status="completed", chapters=rows, complete_snapshot=True)
        return True


def dispatch_sync(handler, path):
    server = handler.server
    if handler.headers.get_content_type() != "application/json" or handler.headers.get("Sec-Fetch-Site") == "cross-site":
        raise ApiError("仅允许 JSON 同步请求。", 403)
    if path == "/api/sync/receive":
        data = handler._read_json(max_bytes=LIMIT)
        if data.get("instance") != server.sync_id:
            raise ApiError("目标实例已改变，请重新握手。", 409)
        return dict(protocol="books-1", created=receive(server, data))
    data = handler._read_json()
    if path == "/api/sync/hello":
        return dict(protocol="books-1", instance=server.sync_id)
    if not handler._is_local_client():
        raise ApiError("请在发送端本机打开书屋。", 403)
    if path == "/api/sync/connect":
        base = destination(data.get("address"))
        instance = remote(base, "hello", {}).get("instance")
        if not isinstance(instance, str) or not re.fullmatch("[a-f0-9]{32}", instance):
            raise ApiError("目标书屋握手失败。", 502)
        if instance == server.sync_id:
            raise ApiError("目标是当前书屋，请选择另一台服务器。", 400)
        token = secrets.token_hex(24)
        server.sync_session = (token, base, instance, time.monotonic() + 3600)
        return dict(token=token, address=base, books=catalog(server))
    if path == "/api/sync/send":
        session = server.sync_session
        if not session or session[0] != data.get("token") or session[3] < time.monotonic():
            raise ApiError("连接已失效，请重新握手。", 409)
        book = export_book(server, data.get("kind"), data.get("id"))
        return remote(session[1], "receive", dict(instance=session[2], **book))
    raise ApiError("同步接口不存在。", 404)

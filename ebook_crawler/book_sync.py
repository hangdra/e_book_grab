"""Push current book contents between two LAN instances."""
import json
import re
import secrets
import time
from ipaddress import IPv4Address, ip_network
from urllib.parse import urlsplit

import requests

from reader_app import bookid
from synthesis.src.novel_tts.services import identity
from reader_app.server import ApiError as ReaderError, read_json_file
from .errors import ApiError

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
    shelf=server.library
    with shelf.lock:
        reader_refs={b.get("canonical_ref") or b.get("work_id"):b for b in reader_books(shelf)}
    books=[]
    for row in server.service.canonical_list():
        work=row["work_id"]
        reader=reader_refs.get(work)
        ready=bool(row.get("complete"))
        books.append(dict(kind="reader" if reader else "crawler",
                          id=reader["id"] if reader else work,
                          title=row.get("title") or row.get("name"),
                          work_id=work,book_id=row.get("book_id"),book_md5=row.get("book_md5"),
                          version="当前原文",blocked="" if ready else "章节未齐"))
    return books


def sections(service, book):
    key = book["id"]
    rows = service.db.get_all_chapters(key, include_content=True)
    if not rows or any(r.get("kind") != "volume" and r.get("content") is None for r in rows):
        raise ApiError("章节未齐，请补齐后再同步。", 409)
    return [dict(kind=r.get("kind") or "chapter", title=r["title"],
                 content=r.get("content") or "", volume_title_override=r.get("volume_title_override"))
            for r in rows]


def export_book(server, kind, key):
    service = server.service
    if kind == "reader":
        shelf = server.library
        with shelf.lock:
            book = shelf.get_book_raw(key)
            try:
                shelf.book_bytes(book)  # ensures legacy reader alias has migrated
                book = shelf.get_book_raw(key)
                snap = service.canonical_snapshot(book.get("canonical_ref") or book.get("work_id"))
            except ReaderError as exc:
                raise ApiError(exc.message, exc.status) from exc
        return dict(kind=kind,title=snap.get("title") or snap.get("name"),
                    text=snap["text"],book_md5=snap["book_md5"],book_id=snap["book_id"],
                    id_version=2,splitter_signature=identity.splitter_signature())
    if kind != "crawler":
        raise ApiError("未知书籍类型",400)
    with service._state_lock:
        book = service.db.get_book(key)
        if not book or service.db.active_tasks_for_book(key):
            raise ApiError("书籍不存在或有未完成任务",409)
        snap=service.canonical_snapshot(key)
        if not snap.get("complete"):
            raise ApiError("章节未齐",409)
        return dict(kind=kind,title=snap.get("title") or snap.get("name"),
                    author=snap.get("author") or "",text=snap["text"],
                    book_md5=snap["book_md5"],book_id=snap["book_id"],
                    id_version=2,splitter_signature=identity.splitter_signature(),
                    chapters=sections(service,book))


def receive(server, data):
    kind=data.get("kind")
    title=data.get("title")
    if kind not in {"reader","crawler"} or not isinstance(title,str) or not title.strip() or len(title)>300:
        raise ApiError("无效书籍信息",400)
    service=server.service
    text=data.get("text")
    author=data.get("author","")
    if not isinstance(author,str):
        raise ApiError("无效作者",400)
    if text is None and kind == "crawler":
        # Legacy LAN packets sent chapter rows only. Preserve their original
        # structure in the canonical render rather than applying preprocessing.
        rows=data.get("chapters")
        if not isinstance(rows,list) or not rows or len(rows)>100000:
            raise ApiError("无效章节列表",400)
        for row in rows:
            if (not isinstance(row,dict) or row.get("kind") not in {"chapter","volume"}
                    or not isinstance(row.get("title"),str) or not isinstance(row.get("content"),str)
                    or not isinstance(row.get("volume_title_override"),(str,type(None)))
                    or set(row)!={"kind","title","content","volume_title_override"}):
                raise ApiError("无效章节格式",400)
        if not any(row["kind"]=="chapter" and row["content"].strip() for row in rows):
            raise ApiError("没有可同步正文",400)
        text=service._render_book_text({"title":title},rows)
    if not isinstance(text,str) or not text.strip():
        raise ApiError("正文为空",400)
    text=text.replace("\r\n","\n").replace("\r","\n")
    content=bookid.parse_book_identity(text)
    digest=content["summary"]["book_md5"]
    current_id=content["book_id"]
    received_digest=data.get("book_md5")
    received_id=data.get("book_id")
    id_version=data.get("id_version")
    if received_digest is not None and received_digest!=digest:
        raise ApiError("同步正文 MD5 校验失败",409)
    if id_version is not None:
        if id_version!=2 or data.get("splitter_signature")!=identity.splitter_signature():
            raise ApiError("同步分句版本不同，请升级并重新发送",409)
        if received_digest!=digest or received_id!=current_id:
            raise ApiError("同步书籍 ID 校验失败",409)
    elif received_id is not None and received_id not in {current_id,"bk_"+digest}:
        # The legacy geometry-only wire ID is verifiable, but it never becomes
        # a current TTS registration or changes the new public book ID.
        raise ApiError("旧同步书籍 ID 无法核验",409)
    snap=service.canonical_import(text,title,source="sync",author=author)
    if snap.get("book_md5")!=digest or snap.get("book_id")!=current_id:
        raise ApiError("同步导入后的正文/分句身份不一致",409)
    if kind=="reader":
        shelf=server.library
        with shelf.lock:
            existing=any((b.get("canonical_ref") or b.get("work_id"))==snap["work_id"]
                         for b in reader_books(shelf))
            if existing:
                return False
            try:
                shelf.link_canonical(snap["work_id"],name=title)
            except ReaderError as exc:
                raise ApiError(exc.message,exc.status) from exc
            return True
    return not bool(snap.get("reused"))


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
    # AdminHandler already applies the same LAN access rule as the sync page.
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

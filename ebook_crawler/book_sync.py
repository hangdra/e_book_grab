"""Compare, push and pull canonical book text between trusted LAN instances."""
import json
import re
import secrets
import time
from ipaddress import IPv4Address, ip_network
from urllib.parse import urlsplit

import requests

from reader_app import bookid
from synthesis.src.novel_tts.services import identity
from synthesis.src.novel_tts.platform.net import direct_session
from reader_app.server import ApiError as ReaderError, read_json_file
from .errors import ApiError

LIMIT = 96 * 1024 * 1024
FEATURE = "bidirectional-catalog-v1"
CATALOG_LIMIT = 12 * 1024 * 1024
MD5 = re.compile(r"[a-f0-9]{32}")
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
        with direct_session() as client:
            with client.post(base + "/api/sync/" + operation, data=body,
                             headers={"Content-Type": "application/json", "Accept-Encoding": "identity"},
                             timeout=(5, 120 if operation in {"receive", "catalog", "export", "owns"} else 8),
                             allow_redirects=False, stream=True) as response:
                limit = {"export": LIMIT, "catalog": CATALOG_LIMIT}.get(operation, 8192) if response.status_code == 200 else 8192
                raw = response.raw.read(limit + 1)
                if len(raw) > limit:
                    raise ApiError("目标服务响应超过同步大小限制。", 413)
                result = json.loads(raw)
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
    # The reader JSON is published atomically. Only canonical SQL current
    # headers are authoritative; no whole-library refresh or writer lock.
    from .canonical import directory_headers,reader_snapshot
    reader_refs={b.get("canonical_ref") or b.get("work_id"):b for b in reader_books(server.library)}
    books=[]
    for row in directory_headers(server.service):
        work=row["work_id"];reader=reader_refs.get(work);ready=bool(row.get("complete"))
        if ready and not row.get("book_md5"):
            row=reader_snapshot(server.service,work)
            ready=bool(row.get("complete") and row.get("book_md5"))
        books.append(dict(kind="reader" if reader else "crawler",
                          id=reader["id"] if reader else work,
                          title=row.get("title") or row.get("name"),
                          work_id=work,book_id=row.get("book_id"),book_md5=row.get("book_md5"),
                          version="当前原文",blocked="" if ready else "章节未齐或身份待核验"))
    return books


def valid_digest(value):
    return isinstance(value, str) and MD5.fullmatch(value) is not None


def owned_digests(books):
    return {b["book_md5"] for b in books if not b.get("blocked") and valid_digest(b.get("book_md5"))}


def compare(source, target):
    """Ownership is directional; only complete, matching book_md5 counts."""
    target_md5 = owned_digests(target)
    rows = [dict(b, owned=not b.get("blocked") and b.get("book_md5") in target_md5) for b in source]
    return sorted(rows, key=lambda b: b["owned"])  # stable: all owned books last


def peer_request(base, instance, op, **args):
    result = remote(base, op, dict(instance=instance, **args))
    if result.get("instance") != instance:
        raise ApiError("目标实例已改变，请重新握手。", 409)
    return result


def compared_catalogs(server, base, instance):
    books = peer_request(base, instance, "catalog").get("books")
    if not isinstance(books, list) or any(not isinstance(b, dict) for b in books):
        raise ApiError("目标书籍目录格式不兼容。", 502)
    peer = []
    for b in books:
        if (b.get("kind") not in ("reader", "crawler") or not isinstance(b.get("id"), str)
                or not isinstance(b.get("title"), str) or not isinstance(b.get("blocked"), str)
                or (not b["blocked"] and not valid_digest(b.get("book_md5")))):
            raise ApiError("目标书籍目录缺少有效的正文身份，请检查目标服务版本。", 502)
        peer.append({k:b.get(k) for k in ("kind", "id", "title", "version", "work_id", "book_id", "book_md5", "blocked")})
    local = catalog(server)
    return dict(books=compare(local, peer), remote_books=compare(peer, local))


def source_row(server, kind, key, expected=None):
    # Never expose a non-catalogued legacy audio or alias via the remote export.
    row = next((b for b in catalog(server) if b["kind"] == kind and b["id"] == key), None)
    if not row or row["blocked"] or not valid_digest(row.get("book_md5")):
        raise ApiError("源书籍已移除或章节未齐，请刷新目录。", 409)
    if expected is not None and row["book_md5"] != expected:
        raise ApiError("握手后源书正文已变更，请刷新目录后重新选择。", 409)
    return row


def snapshot_packet(server, kind, key, expected):
    book = export_book(server, kind, key, include_chapters=False)
    if book.get("book_md5") != expected:
        raise ApiError("读取期间源书正文已变更，请刷新目录。", 409)
    return book


def sections(service, book, *, connection=None):
    key = book["id"]
    rows = service.db.get_all_chapters(key, include_content=True,connection=connection)
    if not rows or any(r.get("kind") != "volume" and r.get("content") is None for r in rows):
        raise ApiError("章节未齐，请补齐后再同步。", 409)
    return [dict(kind=r.get("kind") or "chapter", title=r["title"],
                 content=r.get("content") or "", volume_title_override=r.get("volume_title_override"))
            for r in rows]


def export_book(server, kind, key, *, include_chapters=True):
    """Capture one SQL revision for source bytes, identity and section metadata."""
    from .canonical import _snapshot
    service=server.service
    if kind=="reader":
        from reader_app.manage_catalog import reader_row
        try:book,header,_=reader_row(server.library,key)
        except ReaderError as exc:raise ApiError(exc.message,exc.status) from exc
        if not header:raise ApiError("旧阅读记录尚未完成规范书库迁移",409)
        work=header["work_id"]
    elif kind=="crawler":work=key
    else:raise ApiError("未知书籍类型",400)
    with service.db._connection() as conn:
        conn.execute("BEGIN")
        book=conn.execute("SELECT * FROM books WHERE id=?",(work,)).fetchone()
        if not book:raise ApiError("书籍不存在",409)
        if kind=="crawler" and conn.execute(
                "SELECT 1 FROM tasks WHERE book_id=? AND status IN ('queued','running','paused') LIMIT 1",(work,)).fetchone():
            raise ApiError("书籍有未完成任务",409)
        snap=_snapshot(service,work,conn,persist_identity=False)
        if not snap.get("complete"):raise ApiError("章节未齐",409)
        return dict(kind=kind,title=snap.get("title") or snap.get("name"),
                    author=snap.get("author") or "",text=snap["text"],book_md5=snap["book_md5"],book_id=snap["book_id"],
                    id_version=2,splitter_signature=snap.get("splitter_signature") or identity.splitter_signature(),
                    **({"chapters":sections(service,dict(book),connection=conn)} if kind=="crawler" and include_chapters else {}))


def receive(server, data, *, expected=None):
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
    if expected is not None and digest != expected:
        raise ApiError("传输正文与勾选的书籍 MD5 不符，请刷新目录。", 409)
    # Under the canonical importer's own reentrant lock, check again in case
    # another tab or device acquired the book after the ownership preflight.
    with service._state_lock:
        if expected is not None and any(b.get("complete") and b.get("book_md5") == digest
                                        for b in service.canonical_list()):
            return False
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
    op = path.removeprefix("/api/sync/")
    data = handler._read_json(max_bytes=LIMIT) if op == "receive" else handler._read_json()
    if op == "hello":
        return dict(protocol="books-1", instance=server.sync_id, features=[FEATURE])
    if op in {"catalog", "owns", "export", "receive"}:
        if data.get("instance") != server.sync_id:
            raise ApiError("目标实例已改变，请重新握手。", 409)
        result = dict(protocol="books-1", instance=server.sync_id)
        expected = data.get("expected_md5")
        if op in {"owns", "export"} or "expected_md5" in data:
            if not valid_digest(expected):
                raise ApiError("缺少有效的正文 MD5。", 400)
        if op == "catalog":
            result["books"] = catalog(server)
        elif op == "owns":
            result["owned"] = expected in owned_digests(catalog(server))
        elif op == "export":
            row = source_row(server, data.get("kind"), data.get("id"), expected)
            result["book"] = snapshot_packet(server, row["kind"], row["id"], expected)
        else:
            result["created"] = receive(server, data, expected=expected)
        return result
    # AdminHandler enforces the same LAN access rule as the sync page.
    if op == "connect":
        base = destination(data.get("address"))
        hello = remote(base, "hello", {})
        instance = hello.get("instance")
        if not isinstance(instance, str) or not re.fullmatch("[a-f0-9]{32}", instance):
            raise ApiError("目标书屋握手失败。", 502)
        if instance == server.sync_id:
            raise ApiError("目标是当前书屋，请选择另一台服务器。", 400)
        bidirectional = FEATURE in (hello.get("features") or [])
        if not bidirectional and data.get("bidirectional"):
            raise ApiError("目标版本不支持双向目录比对，请先更新并重启目标服务。", 409)
        # An older caller with an older destination retains its original push-only
        # operation. The new UI explicitly requests comparison and never uses this path.
        catalogs = compared_catalogs(server, base, instance) if bidirectional else dict(books=catalog(server))
        token = secrets.token_hex(24)
        server.sync_session = (token, base, instance, time.monotonic() + 3600, bidirectional)
        return dict(token=token, address=base, **catalogs)
    if op in {"send", "pull", "refresh"}:
        session = server.sync_session
        if not session or session[0] != data.get("token") or session[3] < time.monotonic():
            raise ApiError("连接已失效，请重新握手。", 409)
        _, base, instance, _, bidirectional = session
        if not bidirectional:
            if op != "send":
                raise ApiError("目标版本不支持双向同步，请更新并重新握手。", 409)
            packet = export_book(server, data.get("kind"), data.get("id"))
            return remote(base, "receive", dict(instance=instance, **packet))
        if op == "refresh":
            return compared_catalogs(server, base, instance)
        expected, kind, key = data.get("book_md5"), data.get("kind"), data.get("id")
        if not isinstance(key, str) or kind not in ("reader", "crawler"):
            raise ApiError("无效的源书籍。", 400)
        if (op == "pull" or "book_md5" in data) and not valid_digest(expected):
            raise ApiError("缺少有效的正文 MD5。", 400)
        if op == "send":
            row = source_row(server, kind, key, expected)
            expected = row["book_md5"]  # old sending clients need not send this
            ownership = peer_request(base, instance, "owns", expected_md5=expected)
            if not isinstance(ownership.get("owned"), bool):
                raise ApiError("目标服务未确认书籍状态。", 502)
            if ownership["owned"]:
                return dict(protocol="books-1", created=False)
            packet = snapshot_packet(server, kind, key, expected)
            reply = peer_request(base, instance, "receive", expected_md5=expected, **packet)
            if not isinstance(reply.get("created"), bool):
                raise ApiError("目标服务未确认写入结果，请刷新目录。", 502)
            return reply
        if expected in owned_digests(catalog(server)):
            return dict(protocol="books-1", created=False)
        packet = peer_request(base, instance, "export", kind=kind, id=key, expected_md5=expected).get("book")
        if (not isinstance(packet, dict) or packet.get("kind") != kind or packet.get("id_version") != 2
                or packet.get("book_md5") != expected):
            raise ApiError("目标返回的书籍与所选正文不符。", 502)
        return dict(protocol="books-1", created=receive(server, packet, expected=expected))
    raise ApiError("同步接口不存在。", 404)

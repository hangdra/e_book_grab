"""把书屋和本机合成服务合并在同一个对外端口上。"""
from __future__ import annotations

import http.client
import logging
import re
from urllib.parse import urlsplit

logger = logging.getLogger(__name__)

_API_EXACT_PATHS = {
    "/healthz", "/readyz", "/openapi.json", "/docs", "/docs/", "/redoc", "/redoc/",
    "/api/v1",
}
_API_PREFIXES = ("/api/v1/", "/api/tts/", "/v1/audio/", "/docs/", "/redoc/")
_UI_EXACT_PATHS = {"/tts"}
_UI_PREFIXES = ("/tts/",)
_HOP_BY_HOP = {
    "connection", "keep-alive", "proxy-authenticate", "proxy-authorization",
    "te", "trailer", "trailers", "transfer-encoding", "upgrade",
}
_REQUEST_SKIP = _HOP_BY_HOP | {"host", "content-length", "expect"}
_RESPONSE_SKIP = _HOP_BY_HOP | {"content-length", "server", "date"}


def is_tts_api_path(path: str) -> bool:
    """合成服务的 API 路径；默认允许局域网访问这些路径。"""
    if not path:
        return False
    return path in _API_EXACT_PATHS or path.startswith(_API_PREFIXES)


def is_tts_path(path: str) -> bool:
    """所有需要交给本机合成工作进程处理的路径（含合成工具页面）。"""
    if not path:
        return False
    return is_tts_api_path(path) or path in _UI_EXACT_PATHS or path.startswith(_UI_PREFIXES)


def _read_chunked(stream):
    chunks = []
    while True:
        line = stream.readline(65537)
        if not line:
            raise ValueError("chunked 请求体不完整")
        size_text = line.strip().split(b";", 1)[0]
        try:
            size = int(size_text, 16)
        except ValueError as exc:
            raise ValueError("chunked 长度无效") from exc
        if size == 0:
            while True:
                trailer = stream.readline(65537)
                if trailer in (b"\r\n", b"\n", b""):
                    break
            break
        data = stream.read(size)
        if len(data) != size:
            raise ValueError("chunked 请求体不完整")
        chunks.append(data)
        stream.read(2)
    return b"".join(chunks)


def _read_request_body(handler):
    transfer = (handler.headers.get("Transfer-Encoding") or "").lower()
    if "chunked" in transfer:
        return _read_chunked(handler.rfile)
    raw_length = handler.headers.get("Content-Length")
    if raw_length is None:
        return None
    try:
        length = int(raw_length)
    except ValueError as exc:
        raise ValueError("Content-Length 无效") from exc
    if length <= 0:
        return b""
    data = handler.rfile.read(length)
    if len(data) != length:
        raise ValueError("请求体不完整")
    return data


def proxy_tts_request(handler) -> None:
    """把当前请求原样转发给内部回环端口上的 novel-tts。"""
    path=urlsplit(handler.path).path.rstrip("/")
    if handler.command not in ("GET","HEAD","OPTIONS") and re.fullmatch(
            r"/api/v1/reader/books/[^/]+/pool-migration(?:/stop)?",path):
        # Management gateway is the only public mutation route. It verifies
        # loopback/local Origin, authority book geometry and explicit deletion.
        handler.close_connection=True
        handler._send_api_error(403,"请使用本机书籍管理页面确认旧语料转换")
        return
    if path=="/api/v1/reader/internal/canonical-retire" or path.startswith("/api/v1/reader/internal/canonical-purge"):
        handler.close_connection=True
        handler._send_api_error(403,"internal SQL authority only")
        return
    target = handler.server.local_speech.proxy_target()
    if target is None:
        handler._send_api_error(503, "本机合成服务未启动。请在「书籍管理 → 本机合成」启动服务，或检查 data/synthesis/worker.log。")
        return
    try:
        body = _read_request_body(handler)
    except ValueError as exc:
        handler._send_api_error(400, f"请求体无效：{exc}")
        return

    parts = urlsplit(handler.path)
    target_path = parts.path or "/"
    if parts.query:
        target_path += "?" + parts.query

    headers = {}
    for key, value in handler.headers.items():
        if key.lower() in _REQUEST_SKIP:
            continue
        headers[key] = value
    port = int(target[1])
    headers["Host"] = f"127.0.0.1:{port}"
    headers["X-Forwarded-Host"] = handler.headers.get("Host", "")
    headers["X-Forwarded-Proto"] = "http"
    forwarded = handler.headers.get("X-Forwarded-For")
    client = handler.client_address[0] if handler.client_address else ""
    headers["X-Forwarded-For"] = f"{forwarded}, {client}" if forwarded else client

    conn = http.client.HTTPConnection(target[0], port, timeout=1800)
    started = False
    try:
        conn.request(handler.command, target_path, body=body, headers=headers)
        response = conn.getresponse()
        status = response.status
        no_body = handler.command == "HEAD" or status in (204, 304)
        content_length = None
        buffered = None
        if not no_body:
            raw_length = response.getheader("Content-Length")
            transfer = (response.getheader("Transfer-Encoding") or "").lower()
            if raw_length and "chunked" not in transfer:
                try:
                    content_length = int(raw_length)
                except ValueError:
                    content_length = None
            if content_length is None:
                buffered = response.read()

        started = True
        handler.send_response(status, response.reason)
        for key, value in response.getheaders():
            if key.lower() in _RESPONSE_SKIP:
                continue
            handler.send_header(key, value)
        if not no_body:
            handler.send_header(
                "Content-Length",
                str(content_length if content_length is not None else len(buffered or b"")),
            )
        handler.end_headers()

        if not no_body:
            if content_length is not None:
                remaining = content_length
                while remaining > 0:
                    chunk = response.read(min(65536, remaining))
                    if not chunk:
                        break
                    handler.wfile.write(chunk)
                    remaining -= len(chunk)
                if remaining:
                    handler.close_connection = True
            elif buffered:
                handler.wfile.write(buffered)
        handler.wfile.flush()
    except (OSError, http.client.HTTPException) as exc:
        if not started:
            handler._send_api_error(503, "本机合成服务暂时不可用，请稍后重试。")
        else:
            handler.close_connection = True
        logger.warning("转发本机合成请求失败：%s %s - %s", handler.command, handler.path, exc)
    finally:
        conn.close()

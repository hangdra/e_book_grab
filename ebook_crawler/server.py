from __future__ import annotations

import json
import logging
import mimetypes
import secrets
import re
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, quote, unquote, urlsplit

from .errors import ApiError
from .book_sync import dispatch_sync, ReaderError
from reader_app.worker import LocalSpeech
from reader_app.routes import dispatch_reader
from reader_app.shelf import Shelf, publish_cleaned
from reader_app.tts_proxy import is_tts_api_path, is_tts_path, proxy_tts_request
from .narration import Narration
from .service import LibraryService


logger = logging.getLogger(__name__)

_CONTENT_TYPES = {
    ".html": "text/html; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".js": "text/javascript; charset=utf-8",
    ".svg": "image/svg+xml",
    ".png": "image/png",
    ".ico": "image/x-icon",
    ".json": "application/json; charset=utf-8",
}


class AdminServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, address: tuple[str, int], handler: type[BaseHTTPRequestHandler], service: LibraryService, web_dir: Path) -> None:
        self.service = service
        self.narration = Narration(service.db)
        self.library = Shelf(service.data_dir / "reader", canonical_service=service)
        service.reader_shelf = self.library
        self.library.narration = self.narration
        self.local_speech = LocalSpeech(service.db)
        self.origins_lock = threading.Lock()
        self.origins_progress = None
        self.web_dir = Path(web_dir).resolve()
        self.lan_pages = False
        self.sync_id = secrets.token_hex(16)
        self.sync_session = None
        super().__init__(address, handler)
        self.local_speech.set_public_address(*self.server_address[:2])
        from .canonical_tts import RevisionRegistrationSync
        self.canonical_tts_sync = RevisionRegistrationSync(self)
        self.canonical_tts_sync.start()


    def server_close(self):
        if hasattr(self,"canonical_tts_sync"):
            self.canonical_tts_sync.stop()
        self.local_speech.stop()
        super().server_close()


class AdminHandler(BaseHTTPRequestHandler):
    server: AdminServer
    protocol_version = "HTTP/1.1"
    server_version = "EbookAdmin/1.0"
    sys_version = ""
    timeout = 60

    # ------------------------------------------------------------------ 基础响应
    def _security_headers(self) -> None:
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header(
            "Content-Security-Policy",
            "default-src 'self'; img-src 'self' data:; style-src 'self' 'unsafe-inline'; "
            "script-src 'self'; connect-src 'self'; font-src 'self'; object-src 'none'; "
            "base-uri 'none'; frame-ancestors 'none'; form-action 'self'",
        )

    def _send_json(self, status: int, payload: dict) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        if self.close_connection:
            self.send_header("Connection", "close")
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self._security_headers()
        self.end_headers()
        self.wfile.write(body)

    def _send_empty(self, status: int) -> None:
        self.send_response(status)
        self.send_header("Content-Length", "0")
        self._security_headers()
        self.end_headers()

    def _send_bytes(self, body: bytes, *, status: int = 200, content_type: str, headers: dict[str, str] | None = None) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        if headers:
            for key, value in headers.items():
                self.send_header(key, value)
        self._security_headers()
        self.end_headers()
        self.wfile.write(body)

    def _send_file(self, path: Path, *, download_name: str | None = None) -> None:
        try:
            body = path.read_bytes()
        except OSError as exc:
            raise ApiError(f"读取文件失败：{exc}", 500) from exc
        content_type = _CONTENT_TYPES.get(path.suffix.lower())
        if content_type is None:
            content_type = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
        headers = {"Cache-Control": "no-cache"}
        if download_name:
            fallback = re.sub(r"[^A-Za-z0-9._-]", "_", download_name)
            if not fallback.lower().endswith(".txt"):
                fallback += ".txt"
            headers["Content-Disposition"] = (
                f"attachment; filename=\"{fallback}\"; filename*=UTF-8''{quote(download_name, safe='')}"
            )
        self._send_bytes(body, content_type=content_type, headers=headers)

    def _send_text_download(self, text: str, download_name: str) -> None:
        """下载内容由数据库组装后直接返回，不再经过磁盘上的 TXT 文件。"""
        body = text.encode("utf-8-sig")
        fallback = re.sub(r"[^A-Za-z0-9._-]", "_", download_name)
        if not fallback.lower().endswith(".txt"):
            fallback += ".txt"
        headers = {
            "Cache-Control": "no-cache",
            "Content-Disposition": (
                f"attachment; filename=\"{fallback}\"; "
                f"filename*=UTF-8''{quote(download_name, safe='')}"
            ),
        }
        self._send_bytes(
            body,
            content_type="text/plain; charset=utf-8",
            headers=headers,
        )

    def _send_api_error(self, status: int, message: str) -> None:
        try:
            self._send_json(status, {"error": message})
        except (BrokenPipeError, ConnectionResetError):
            pass

    # ------------------------------------------------------------------ 请求解析
    def _route_path(self) -> str:
        return unquote(urlsplit(self.path).path)

    def _is_local_client(self) -> bool:
        address = self.client_address[0] if self.client_address else ""
        return address in ("127.0.0.1", "::1") or address.startswith("::ffff:127.")

    def _handle_tts_request(self, path: str) -> bool:
        if (
            not self.server.lan_pages
            and not self._is_local_client()
            and not is_tts_api_path(path)
        ):
            # The rejected request body is unread and cannot be reused as a request line.
            self.close_connection = True
            self._send_api_error(
                403,
                "局域网默认只开放合成 API；如需访问书屋页面，请在启动时加 --lan。",
            )
            return True
        if is_tts_path(path):
            proxy_tts_request(self)
            return True
        return False

    def _read_json(self, *, max_bytes: int = 1_000_000) -> dict:
        raw_length = self.headers.get("Content-Length") or "0"
        try:
            length = int(raw_length)
        except ValueError as exc:
            raise ApiError("请求长度无效。", 400) from exc
        if length <= 0:
            return {}
        if length > max_bytes:
            raise ApiError("请求体过大。", 413)
        raw = self.rfile.read(length)
        try:
            payload = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ApiError("请求内容不是有效的 JSON。", 400) from exc
        if not isinstance(payload, dict):
            raise ApiError("请求内容格式不正确。", 400)
        return payload

    # ------------------------------------------------------------------ GET
    def do_GET(self) -> None:  # noqa: N802
        try:
            path = self._route_path()
            if path == "/api/v1/reader/books":
                from .local_books import tts_catalog_rows
                self._send_json(200, tts_catalog_rows(self.server))
                return
            ebook_match=re.fullmatch(r"/api/v1/reader/books/(bk_[0-9a-f]{32})/ebook",path)
            if ebook_match:
                try:
                    snap=self.server.service.canonical_snapshot(ebook_match[1])
                except ApiError as exc:
                    if exc.status_code!=404:
                        raise
                    snap=None
                if snap and snap.get("complete") and snap.get("book_id")==ebook_match[1]:
                    name=(snap.get("title") or "book")+".txt"
                    self._send_bytes(snap["text"].encode("utf-8"),content_type="text/plain; charset=utf-8",
                                     headers={"Content-Disposition":"attachment; filename*=UTF-8''"+quote(name,safe=""),
                                              "Cache-Control":"no-cache"})
                    return
                # An immutable older registration, if present, may still be
                # downloaded through its worker ID. Never serve current text
                # under an old identity.
            if self._handle_tts_request(path):
                return
            if dispatch_reader(self):
                return
            if path in ("/", "/index.html"):
                self._send_file(self.server.web_dir / "index.html")
                return
            if path == "/favicon.ico":
                self._send_empty(204)
                return
            if path.startswith("/static/"):
                self._serve_static(path[len("/static/"):])
                return
            match = re.fullmatch(r"/api/speech/([a-f0-9]{64})", path)
            if match:
                target = self.server.narration.path(match[1])
                if not target.is_file():
                    raise ApiError("本地音频不存在。", 404)
                data = target.read_bytes()
                headers = {"Accept-Ranges": "bytes", "Cache-Control": "private, max-age=86400"}
                interval = re.fullmatch(r"bytes=(\d+)-(\d*)", self.headers.get("Range", ""))
                status = 200
                if interval:
                    start = int(interval[1])
                    end = min(int(interval[2] or len(data)), len(data)-1)
                    if start > end:
                        raise ApiError("音频范围无效。", 416)
                    headers["Content-Range"] = f"bytes {start}-{end}/{len(data)}"
                    data = data[start:end+1]
                    status = 206
                self._send_bytes(data, status=status, content_type="audio/wav", headers=headers)
                return
            if path == "/api/local-books/corpus-data":
                if not self._is_local_client():raise ApiError("local corpus inventory only",403)
                from .corpus_data import inventory,_valid_id
                query=parse_qs(urlsplit(self.path).query)
                try:page=int(query.get("page",[1])[0]);size=int(query.get("page_size",[50])[0])
                except ValueError as exc:raise ApiError("invalid pagination",400) from exc
                if page<1 or not 1<=size<=100:raise ApiError("invalid pagination",400)
                book_id=query.get("book_id",[None])[0]
                if book_id is not None and not _valid_id(book_id):raise ApiError("invalid registered ID",400)
                verify=query.get("verify",["0"])[0] in {"1","true"}
                if verify and not book_id:raise ApiError("exact book_id required for verification",400)
                self._send_json(200,inventory(self.server,page,size,book_id,verify));return
            if path == "/api/local-books/origins":
                if not self._is_local_client():
                    raise ApiError("仅限本机共享。", 403)
                from .local_books import local_origins, origins_progress
                mode = parse_qs(urlsplit(self.path).query).get("mode", [""])[0]
                result = (origins_progress(self.server, mode == "poll")
                          if mode in ("start", "poll") else local_origins(self.server))
                self._send_json(200, result)
                return
            if path == "/api/local-books/registration-sync":
                if not self._is_local_client():
                    raise ApiError("仅限本机共享。", 403)
                from .canonical_tts import pending_states
                self._send_json(200,{"pending":pending_states(self.server.service)})
                return
            if path == "/api/local-books":
                if not self._is_local_client():
                    raise ApiError("仅限本机共享。", 403)
                from .local_books import catalog_rows
                self._send_json(200, catalog_rows(self.server))
                return
            if path == "/api/dashboard":
                self._send_json(200, self.server.service.dashboard())
                return
            if path == "/api/health":
                self._send_json(200, {"status": "ok"})
                return
            if path == "/api/keywords":
                self._send_json(200, self.server.service.keyword_status())
                return
            if path == "/api/sites":
                self._send_json(200, self.server.service.sites())
                return
            if path == "/api/translation/settings":
                self._send_json(200, self.server.service.translation_settings())
                return
            if path == "/api/request-intervals":
                self._send_json(200, self.server.service.request_interval_settings())
                return
            if path == "/api/chapter-settings":
                self._send_json(200, self.server.service.chapter_settings())
                return
            if path == "/api/preprocess-settings":
                self._send_json(200, self.server.service.preprocess_settings())
                return
            if path == "/api/search":
                query = parse_qs(urlsplit(self.path).query)
                site = (query.get("site") or [""])[0]
                keyword = (query.get("q") or query.get("query") or [""])[0]
                page_raw = (query.get("page") or ["1"])[0]
                try:
                    page = int(page_raw)
                except (TypeError, ValueError) as exc:
                    raise ApiError("页码必须是正整数。", 400) from exc
                self._send_json(
                    200, self.server.service.search_books(site, keyword, page)
                )
                return
            if path == "/api/browse/categories":
                self._send_json(200, self.server.service.browse_categories())
                return
            if path == "/api/browse":
                query = parse_qs(urlsplit(self.path).query)
                category = (query.get("category") or [""])[0]
                page_raw = (query.get("page") or ["1"])[0]
                try:
                    page = int(page_raw)
                except (TypeError, ValueError) as exc:
                    raise ApiError("页码必须是正整数。", 400) from exc
                self._send_json(
                    200, self.server.service.browse_page(category, page)
                )
                return
            if path == "/api/rankings/types":
                self._send_json(200, self.server.service.rank_types())
                return
            if path == "/api/rankings":
                query = parse_qs(urlsplit(self.path).query)
                rank_id = (query.get("type") or [""])[0]
                page_raw = (query.get("page") or ["1"])[0]
                try:
                    page = int(page_raw)
                except (TypeError, ValueError) as exc:
                    raise ApiError("页码必须是正整数。", 400) from exc
                self._send_json(
                    200, self.server.service.ranking_page(rank_id, page)
                )
                return

            match = re.fullmatch(r"/api/books/([0-9a-f]+)/download", path)
            if match:
                query = parse_qs(urlsplit(self.path).query)
                fmt = (query.get("format") or ["original"])[0]
                text, download_name = self.server.service.download_info(
                    match.group(1), fmt
                )
                self._send_text_download(text, download_name)
                return

            match = re.fullmatch(r"/api/books/([0-9a-f]+)/chapters", path)
            if match:
                self._send_json(
                    200, self.server.service.chapter_list(match.group(1))
                )
                return

            match = re.fullmatch(r"/api/books/([0-9a-f]+)/chapters/(\d+)", path)
            if match:
                self._send_json(
                    200,
                    self.server.service.chapter_detail(
                        match.group(1), int(match.group(2))
                    ),
                )
                return

            raise ApiError("页面不存在。", 404)
        except ApiError as exc:
            self._send_api_error(exc.status_code, exc.message)
        except (BrokenPipeError, ConnectionResetError):
            return
        except Exception:  # noqa: BLE001
            logger.exception("GET %s 处理失败", self.path)
            self._send_api_error(500, "服务器内部错误，请查看服务端日志。")

    def _serve_static(self, relative: str) -> None:
        relative = relative.replace("\\", "/").lstrip("/")
        static_root = (self.server.web_dir / "static").resolve()
        candidate = (static_root / relative).resolve()
        if candidate != static_root and static_root not in candidate.parents:
            raise ApiError("页面不存在。", 404)
        if not candidate.is_file():
            raise ApiError("静态资源不存在。", 404)
        self._send_file(candidate)

    def _import_tts_txt_via_workbench(self) -> bool:
        """Register TTS from one canonical SQL revision; never trust stale browser text."""
        import http.client
        import hashlib
        from urllib.parse import urlencode
        from reader_app.bookid import decode_book_bytes
        params = parse_qs(urlsplit(self.path).query)
        filename = (params.get("filename") or [""])[0]
        origin = (params.get("origin") or [""])[0]
        ref = (params.get("canonical_ref") or [""])[0]
        expected = (params.get("expected_md5") or [""])[0].lower()
        requested_id = (params.get("expected_book_id") or [""])[0].lower()
        if not ref and not re.search(r"\.(?:txt|text|md)$", filename, re.I):
            return False
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError as exc:
            raise ApiError("请求长度无效", 400) from exc
        if length < 0 or length > 50 * 1024 * 1024:
            self.close_connection = True
            raise ApiError("TXT 不能超过 50 MB", 413)
        raw = self.rfile.read(length) if length else b""
        if len(raw) != length:
            raise ApiError("上传内容不完整", 400)
        service = self.server.service
        if ref:
            if not re.fullmatch(r"[a-f0-9]{32}", expected):
                raise ApiError("缺少或无效的 expected_md5", 400)
            snap = service.canonical_snapshot(ref)
            if (not snap.get("complete") or snap.get("book_md5") != expected
                    or (requested_id and snap.get("book_id") != requested_id)):
                raise ApiError("书籍版本已变化，请刷新并选择当前版本", 409)
        else:
            if not raw:
                raise ApiError("上传 TXT 为空", 400)
            title = (params.get("name") or [None])[0] or Path(filename).stem
            # Old local clients can still submit a canonical export without a
            # ref. It gets a content-verified canonical import, not a second DB.
            snap = service.canonical_import(
                decode_book_bytes(raw), title,
                source="sync" if origin in {"reader", "clean"} else "batch")
        work_id = snap["work_id"]
        expected = snap["book_md5"]
        content_id = snap["tts_book_id"]
        revision = str(snap["revision"])
        title = snap.get("title") or snap.get("name") or filename
        details = dict(workbench_book_id=work_id,workbench_book_md5=expected,
                       workbench_saved=True,workbench_reused=bool(snap.get("reused")),
                       work_id=work_id,canonical_ref=work_id,book_md5=expected,
                       tts_book_id=content_id,canonical_revision=revision)
        from .canonical_tts import register_snapshot
        try:
            payload=register_snapshot(self.server,snap,filename or title+".txt")
        except (OSError, ValueError, http.client.HTTPException, ApiError) as exc:
            self._send_json(exc.status_code if isinstance(exc, ApiError) else 502,
                            dict(details,error="电子书已保存到统一数据库；合成登记未确认：" + str(exc)))
            return True
        payload.update(details)
        self._send_json(200,payload)
        return True

    # ------------------------------------------------------------------ POST
    def do_POST(self) -> None:  # noqa: N802
        try:
            path = self._route_path()
            if path in {"/api/local-books/corpus-data/preview","/api/local-books/corpus-data/delete"}:
                from . import corpus_data
                origin=self.headers.get("Origin")
                if not self._is_local_client() or (origin and urlsplit(origin).hostname not in {"127.0.0.1","localhost","::1"}):raise ApiError("local explicit corpus cleanup only",403)
                operation=corpus_data.preview if path.endswith("/preview") else corpus_data.delete
                self._send_json(200,operation(self.server,self._read_json()));return
            if path in {"/api/local-books/purge/preview","/api/local-books/purge"}:
                from .retirement import purge
                origin=self.headers.get("Origin")
                if not self._is_local_client() or (origin and urlsplit(origin).hostname not in {"127.0.0.1","localhost","::1"}):
                    self.close_connection=True;raise ApiError("local explicit retirement only",403)
                self._send_json(200,purge(self.server,self._read_json(),preview=path.endswith("/preview")))
                return
            if path=="/api/local-books/retire":
                from .retirement import explicit
                origin=self.headers.get("Origin")
                if not self._is_local_client() or (origin and urlsplit(origin).hostname not in {"127.0.0.1","localhost","::1"}):
                    self.close_connection=True;raise ApiError("local explicit retirement only",403)
                self._send_json(200,explicit(self.server,self._read_json()))
                return
            if path == "/api/local-revision/commit":
                import secrets
                from .local_revision import commit
                token = self.headers.get("X-Local-Revision-Token","")
                if not self._is_local_client() or not secrets.compare_digest(token,self.server.local_speech.revision_token):
                    self.close_connection = True
                    raise ApiError("仅允许本机合成进程提交书籍修订。",403)
                try:
                    result = commit(self.server,self._read_json())
                except (ValueError,OSError,TypeError,KeyError) as exc:
                    result = {"status":"sync_pending","error":str(exc)}
                self._send_json(200,result)
                return
            if path == "/api/v1/reader/import" and self._import_tts_txt_via_workbench():
                return
            if self._handle_tts_request(path):
                return
            if path.startswith("/api/sync/"):
                try:
                    self._send_json(200, dispatch_sync(self, path))
                except ReaderError as exc:
                    raise ApiError(exc.message, exc.status) from exc
                return
            if dispatch_reader(self):
                return
            match = re.fullmatch(r"/api/books/([0-9a-f]+)/chapters/(\d+)/speech", path)
            if match:
                payload = self._read_json()
                self._send_json(200, self.server.narration.request(match[1], int(match[2]), payload))
                return
            match = re.fullmatch(r"/api/books/([0-9a-f]+)/publish", path)
            if match:
                payload = self._read_json()
                result = publish_cleaned(self.server.service, self.server.library, match[1],
                                         payload.get("format", "original"))
                self._send_json(200, result)
                return
            if path == "/api/local-books/open":
                payload = self._read_json()
                if not self._is_local_client():
                    raise ApiError("仅限本机共享。", 403)
                from .local_books import open_book
                self._send_json(200, open_book(self.server, payload))
                return
            if path == "/api/library/upload":
                payload = self._read_json(max_bytes=80 * 1024 * 1024)
                result = self.server.service.import_txt_book(
                    payload.get("filename"),
                    payload.get("file_base64"),
                    title=payload.get("title"),
                    author=payload.get("author"),
                )
                self._send_json(201, result)
                return
            if path == "/api/crawl":
                payload = self._read_json()
                if "urls" in payload:
                    result = self.server.service.submit_crawl_batch(
                        payload.get("urls"), payload.get("statuses")
                    )
                    self._send_json(202, result)
                    return
                raw_url = payload.get("url")
                if not isinstance(raw_url, str) or not raw_url.strip():
                    raise ApiError("请输入目录页、作品详情页或排行榜链接。", 400)
                result = self.server.service.submit_crawl(
                    raw_url,
                    title=payload.get("title"),
                    serial_status=payload.get("serial_status"),
                )
                status = 202 if result.get("type") == "queued" else 200
                self._send_json(status, result)
                return

            match = re.fullmatch(r"/api/books/([0-9a-f]+)/simplify", path)
            if match:
                payload = self._read_json()
                force = bool(payload.get("force"))
                result = self.server.service.request_simplify(
                    match.group(1),
                    force=force,
                    provider=payload.get("provider"),
                )
                status = 202 if result.get("type") == "queued" else 200
                self._send_json(status, result)
                return

            match = re.fullmatch(
                r"/api/books/([0-9a-f]+)/serial[-_]?status", path
            )
            if match:
                payload = self._read_json()
                value = payload.get("serial_status", payload.get("status"))
                result = self.server.service.set_serial_status(
                    match.group(1), value
                )
                self._send_json(200, result)
                return

            if path == "/api/keywords":
                payload = self._read_json()
                result = self.server.service.add_keyword(payload.get("keyword"))
                self._send_json(200, result)
                return
            if path == "/api/keywords/settings":
                payload = self._read_json()
                result = self.server.service.set_keyword_download_enabled(
                    payload.get("download_enabled")
                )
                self._send_json(200, result)
                return
            if path == "/api/translation/settings":
                payload = self._read_json()
                result = self.server.service.set_translation_provider(
                    payload.get("default_provider")
                )
                self._send_json(200, result)
                return
            if path == "/api/request-intervals":
                payload = self._read_json()
                result = self.server.service.set_request_intervals(payload)
                self._send_json(200, result)
                return
            if path == "/api/chapter-settings":
                payload = self._read_json()
                result = self.server.service.set_chapter_settings(payload)
                self._send_json(200, result)
                return
            if path == "/api/preprocess-settings":
                payload = self._read_json()
                result = self.server.service.set_preprocess_settings(payload)
                self._send_json(200, result)
                return
            if path in ("/api/text/replacement-history/list", "/api/text/replacement-history/note"):
                if not self._is_local_client():
                    raise ApiError("替换历史仅限本机访问。", 403)
                payload = self._read_json(max_bytes=16384)
                db = self.server.service.db
                if path.endswith("/list"):
                    before = payload.get("before")
                    if before is not None and (type(before) is not int or not 0 < before < 2**63):
                        raise ApiError("历史页游标无效。", 400)
                    self._send_json(200, db.replacement_history_page(before))
                else:
                    rid, note = payload.get("id"), payload.get("note")
                    if type(rid) is not int or not 0 < rid < 2**63 or not isinstance(note, str) or len(note) > 1000:
                        raise ApiError("历史编号无效或备注超过 1000 字。", 400)
                    if not db.update_replacement_note(rid, note):
                        raise ApiError("替换记录不存在。", 404)
                    self._send_json(200, {"saved": True})
                return
            if path == "/api/text/prediction-chapter":
                from .text_tools import prediction_chapter
                payload = self._read_json(max_bytes=8 * 1024 * 1024)
                if ":" in str(payload.get("book_id")) and not self._is_local_client():
                    raise ApiError("仅限本机共享。", 403)
                self._send_json(200, prediction_chapter(self.server, payload))
                return
            if path in ("/api/text/predict", "/api/text/find", "/api/text/replace"):
                payload = self._read_json(max_bytes=8 * 1024 * 1024)
                ids = payload.get("book_ids")
                if path == "/api/text/predict" and isinstance(ids, list) and any(
                    isinstance(key, str) and ":" in key for key in ids
                ):
                    if not self._is_local_client():
                        raise ApiError("仅限本机共享。", 403)
                    from .local_books import predict_shared
                    result = predict_shared(self.server, payload)
                else:
                    result = self.server.service.text_tools(path.rsplit("/", 1)[1], payload)
                self._send_json(200, result)
                return
            if path == "/api/preprocess/clean":
                payload = self._read_json()
                result = self.server.service.clean_books_with_preprocess(payload)
                self._send_json(200, result)
                return
            if path == "/api/keywords/apply":
                self._read_json()
                result = self.server.service.apply_keywords_to_history()
                self._send_json(200, result)
                return

            match = re.fullmatch(r"/api/tasks/([0-9a-f]+)/(pause|resume|stop)", path)
            if match:
                self._read_json()
                action = {
                    "pause": self.server.service.pause_task,
                    "resume": self.server.service.resume_task,
                    "stop": self.server.service.stop_task,
                }[match.group(2)]
                result = action(match.group(1))
                self._send_json(200, result)
                return

            match = re.fullmatch(
                r"/api/books/([0-9a-f]+)/chapters/(\d+)/replace", path
            )
            if match:
                payload = self._read_json(max_bytes=4 * 1024 * 1024)
                title = payload.get("title")
                if title is None:
                    title = payload.get("chapter_title")
                volume_title = payload.get("volume_title")
                if volume_title is None:
                    volume_title = payload.get("volume")
                result = self.server.service.replace_chapter(
                    match.group(1),
                    int(match.group(2)),
                    content=payload.get("content"),
                    file_base64=payload.get("file_base64"),
                    title=title,
                    volume_title=volume_title,
                    expected_revision=payload.get("expected_revision"),
                )
                self._send_json(200, result)
                return

            match = re.fullmatch(
                r"/api/books/([0-9a-f]+)/chapters/(\d+)/insert", path
            )
            if match:
                payload = self._read_json(max_bytes=4 * 1024 * 1024)
                text = payload.get("text")
                if text is None:
                    text = payload.get("content")
                position = payload.get("position")
                if position is None:
                    position = payload.get("where")
                result = self.server.service.insert_chapter(
                    match.group(1),
                    int(match.group(2)),
                    position=position,
                    text=text,
                )
                self._send_json(200, result)
                return

            match = re.fullmatch(r"/api/books/([0-9a-f]+)/resume", path)
            if match:
                self._read_json()
                result = self.server.service.resume_book(match.group(1))
                self._send_json(202, result)
                return

            raise ApiError("页面不存在。", 404)
        except ApiError as exc:
            self._send_api_error(exc.status_code, exc.message)
        except (BrokenPipeError, ConnectionResetError):
            return
        except Exception:  # noqa: BLE001
            logger.exception("POST %s 处理失败", self.path)
            self._send_api_error(500, "服务器内部错误，请查看服务端日志。")

    # ------------------------------------------------------------------ PATCH
    def do_PATCH(self) -> None:  # noqa: N802
        try:
            path = self._route_path()
            if self._handle_tts_request(path):
                return
            if dispatch_reader(self):
                return
            match = re.fullmatch(
                r"/api/books/([0-9a-f]+)/serial[-_]?status", path
            )
            if match:
                payload = self._read_json()
                value = payload.get("serial_status", payload.get("status"))
                result = self.server.service.set_serial_status(
                    match.group(1), value
                )
                self._send_json(200, result)
                return
            raise ApiError("页面不存在。", 404)
        except ApiError as exc:
            self._send_api_error(exc.status_code, exc.message)
        except (BrokenPipeError, ConnectionResetError):
            return
        except Exception:  # noqa: BLE001
            logger.exception("PATCH %s 处理失败", self.path)
            self._send_api_error(500, "服务器内部错误，请查看服务端日志。")

    # ------------------------------------------------------------------ 其他方法
    def do_OPTIONS(self) -> None:  # noqa: N802
        path = self._route_path()
        if self._handle_tts_request(path):
            return
        self._send_empty(204)

    def do_PUT(self) -> None:
        path = self._route_path()
        if self._handle_tts_request(path):
            return
        if not dispatch_reader(self):
            self._send_api_error(404, "页面不存在。")

    def do_DELETE(self) -> None:  # noqa: N802
        try:
            path = self._route_path()
            if self._handle_tts_request(path):
                return
            if dispatch_reader(self):
                return
            match = re.fullmatch(r"/api/books/([0-9a-f]+)", path)
            if match:
                self.server.service.delete_book(match.group(1))
                self._send_json(200, {"ok": True})
                return
            match = re.fullmatch(r"/api/keywords/(\d+)", path)
            if match:
                self._send_json(
                    200, self.server.service.delete_keyword(int(match.group(1)))
                )
                return
            match = re.fullmatch(
                r"/api/books/([0-9a-f]+)/chapters/(\d+)", path
            )
            if match:
                self._send_json(
                    200,
                    self.server.service.delete_chapter(
                        match.group(1), int(match.group(2))
                    ),
                )
                return
            raise ApiError("页面不存在。", 404)
        except ApiError as exc:
            self._send_api_error(exc.status_code, exc.message)
        except (BrokenPipeError, ConnectionResetError):
            return
        except Exception:  # noqa: BLE001
            logger.exception("DELETE %s 处理失败", self.path)
            self._send_api_error(500, "服务器内部错误，请查看服务端日志。")

    # ------------------------------------------------------------------ 日志
    def log_message(self, fmt: str, *args) -> None:  # noqa: A003
        if self.path.startswith("/api/v1/production"):
            return
        # 轮询和静态资源不写访问日志，避免刷屏。
        if self.command == "GET" and (
            self.path.startswith("/api/dashboard")
            or self.path.startswith("/api/health")
            or self.path.startswith("/static/")
            or self.path.startswith("/tts/static/")
            or self.path.startswith("/favicon")
        ):
            return
        logger.info("%s %s - %s", self.address_string(), fmt % args, self.command)

    def log_error(self, fmt: str, *args) -> None:  # noqa: A003
        logger.warning("%s - %s", self.address_string(), fmt % args)


def create_server(
    service: LibraryService,
    *,
    host: str | None = None,
    port: int | None = None,
    web_dir: Path | None = None,
) -> AdminServer:
    bind_host = host if host is not None else service.settings.host
    bind_port = port if port is not None else service.settings.port
    directory = web_dir if web_dir is not None else service.settings.web_dir
    return AdminServer((bind_host, bind_port), AdminHandler, service, Path(directory))

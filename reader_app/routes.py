"""Dispatch reader requests on the existing listener, preserving range/stream handlers."""
import re
from urllib.parse import urlsplit

from .server import Handler
from .shelf import sentence_audio


class ReaderRequest(Handler):
    def __init__(self, request):
        # Share streams and HTTP/1.1 connection state without parsing a second request.
        self.__dict__ = request.__dict__

    def _route(self, method, path, query):
        push = re.fullmatch(r"/api/library/services/([^/]+)/push-ebook", path)
        if method == "POST" and push:
            if self.headers.get_content_type() != "application/json":
                from .server import ApiError
                raise ApiError(415, "请使用 JSON 提交书籍编号")
            return self._send_json(self.library.push_ebook(
                push.group(1), str(self._read_json().get("book_id") or "")))
        if path == "/api/library/local-speech":
            worker = self.server.local_speech
            if method == "GET":
                return self._send_json(worker.state())
            if method == "POST":
                from urllib.parse import urlsplit
                origin = self.headers.get("Origin")
                if (self.client_address[0] not in ("127.0.0.1","::1")
                        or (origin and urlsplit(origin).netloc != self.headers.get("Host"))
                        or self.headers.get_content_type() != "application/json"):
                    from .server import ApiError
                    raise ApiError(403,"请从本机管理页面控制合成服务")
                return self._send_json(worker.control(self._read_json().get("action")))
        match = re.fullmatch(r"/api/library/books/([^/]+)/(edition|heading|sentence|sentence-audio|link-version)", path)
        if match:
            key, action = match.groups()
            if method == "POST" and action == "link-version":
                return self._send_json(self.library.link_version(key,self._read_json().get("parent")))
            if method == "GET" and action == "edition":
                result = self.library.edition(key)
                self.library.mark_opened(key)
                return self._send_json(result)
            if method == "POST" and action == "sentence-audio":
                return self._send_json(sentence_audio(self.library, self.server.narration, key, self._read_json()))
            if method == "POST" and action == "heading":
                return self._send_json(self.library.rename_heading(key, self._read_json()))
            if method == "POST" and action == "sentence":
                return self._send_json(self.library.edit(key, self._read_json()))
        return super()._route(method, path, query)


def dispatch_reader(request):
    path = urlsplit(request.path).path.rstrip("/")
    if path == "/api/library/upload" and not urlsplit(request.path).query:
        return False
    if path.startswith("/api/library/") or path in {
        "/reader", "/ds2V2.html", "/manage", "/manage.html", "/library", "/batch",
        "/batch.html", "/studio", "/sentence-splitter.js", "/pause-settings.js",
        "/chapter-utils.js", "/static/chapter-utils.js", "/static/sentence-splitter.js",
    }:
        ReaderRequest(request)._dispatch(request.command)
        return True
    return False

"""Dispatch reader requests on the existing listener, preserving range/stream handlers."""
import re
from urllib.parse import unquote, urlsplit

from .server import Handler
from .shelf import sentence_audio


class ReaderRequest(Handler):
    def __init__(self, request):
        # Share streams and HTTP/1.1 connection state without parsing a second request.
        self.__dict__ = request.__dict__

    def _route(self, method, path, query):
        if path=="/api/library/retired-audio":
            import sqlite3, wave
            from .server import ApiError
            from .retired_audio import action
            origin=self.headers.get("Origin")
            if (self.client_address[0] not in ("127.0.0.1","::1") or
                    (origin and urlsplit(origin).netloc!=self.headers.get("Host")) or
                    method not in ("GET","POST") or
                    (method=="POST" and self.headers.get_content_type()!="application/json")):
                raise ApiError(403,"请从本机管理页面操作遗弃语料")
            try:
                result=action(self.library,self._read_json() if method=="POST" else None)
            except (OSError,ValueError,TypeError,KeyError,sqlite3.Error,wave.Error,EOFError) as exc:
                raise ApiError(409,"遗弃语料核验或清理失败："+str(exc)) from exc
            return self._send_json(result,cache="no-store")
        candidate=re.fullmatch(r"/api/library/edit-audio/([a-f0-9]{32})",path)
        if method=="GET" and candidate:
            from .server import ApiError
            with self.library.connection() as db:
                row=db.execute("SELECT audio FROM edit_candidates WHERE id=?",(candidate[1],)).fetchone()
            if not row:
                raise ApiError(404,"候选录音已失效")
            return self._send_bytes(row[0],"audio/wav")
        if path=="/api/library/edit-audio":
            from . import edit_audio
            if method=="GET":
                if query.get("status")=="1":
                    return self._send_json(dict(job=getattr(self.library,"edit_job",{})),cache="no-store")
                return self._send_json(edit_audio.listing(self.library,self.server.narration),cache="no-store")
            if method=="POST":
                from .server import ApiError
                if self.headers.get_content_type()!="application/json":
                    raise ApiError(415,"请使用 JSON 提交")
                return self._send_json(edit_audio.start(self.library,self.server.narration,self._read_json()))
        clip=re.fullmatch(r"/api/library/books/([^/]+)/edit-clip",path)
        if method=="GET" and clip:
            from . import edit_audio
            from .server import needs_safari_audio_format
            source=edit_audio.resolve(self.library,self.server.narration,clip.group(1),query)
            if needs_safari_audio_format(self.headers.get("User-Agent") or ""):
                source=self.library.readaloud_audio_for_format(source,"m4a")
            return self._send_range_file(source)
        browse=re.fullmatch(r"/api/library/services/([^/]+)/browse/([^/]+)/(directory|matrix)",path)
        if method=="GET" and browse:
            from . import browse_catalog
            service_id,book_id,kind=browse.groups()
            args=(self.library,unquote(service_id),unquote(book_id),str(query.get("local_book_id") or ""))
            value=(browse_catalog.directory(*args) if kind=="directory" else
                   browse_catalog.matrix(*args,str(query.get("geometry_token") or ""),str(query.get("local_revision") or "")))
            try:return self._send_json(value,cache="no-store")
            except (BrokenPipeError,ConnectionAbortedError,ConnectionResetError):
                self.close_connection=True;return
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
                origin = self.headers.get("Origin")
                if (self.client_address[0] not in ("127.0.0.1","::1")
                        or (origin and urlsplit(origin).netloc != self.headers.get("Host"))
                        or self.headers.get_content_type() != "application/json"):
                    from .server import ApiError
                    raise ApiError(403,"请从本机管理页面控制合成服务")
                return self._send_json(worker.control(self._read_json().get("action")))
        if path in ("/api/library/book-deletion/pending","/api/library/book-deletion/finalize"):
            from .server import ApiError
            from .book_deletion import pending,finalize
            origin=self.headers.get("Origin")
            if (self.client_address[0] not in ("127.0.0.1","::1") or
                (origin and urlsplit(origin).netloc!=self.headers.get("Host")) or
                (method=="POST" and self.headers.get_content_type()!="application/json")):
                raise ApiError(403,"请从本机管理页面确认整书删除收尾")
            if method=="GET" and path.endswith("/pending"):return self._send_json(pending(self.server),cache="no-store")
            if method=="POST" and path.endswith("/finalize"):return self._send_json(finalize(self.server,self._read_json()),cache="no-store")
            raise ApiError(405,"不支持的整书删除收尾操作")
        book_delete=re.fullmatch(r"/api/library/books/([^/]+)/book-delete/(preview|commit)",path)
        if book_delete:
            from .server import ApiError
            from .book_deletion import Gateway
            key,action=book_delete.groups();origin=self.headers.get("Origin")
            if (self.client_address[0] not in ("127.0.0.1","::1") or
                (origin and urlsplit(origin).netloc!=self.headers.get("Host")) or
                (method=="POST" and self.headers.get_content_type()!="application/json")):
                raise ApiError(403,"请从本机管理页面明确确认整书删除")
            guard=self.library.sync_guard
            if not guard.acquire(timeout=.25):raise ApiError(409,"朗读数据正在处理，请稍后")
            try:
                gateway=getattr(self.server,"book_delete_gateway",None)
                if gateway is None:gateway=self.server.book_delete_gateway=Gateway(self.server)
            finally:guard.release()
            key=unquote(key)
            if method=="GET" and action=="preview":return self._send_json(gateway.preview(key),cache="no-store")
            if method=="POST" and action=="commit":return self._send_json(gateway.delete(key,self._read_json()),cache="no-store")
            raise ApiError(405,"不支持的整书删除操作")
        historical_cleanup=re.fullmatch(r"/api/library/books/([^/]+)/historical-audio/(scopes|preview|delete)",path)
        if historical_cleanup:
            from .server import ApiError
            from .historical_audio_cleanup import Gateway
            key,action=historical_cleanup.groups()
            if action in ("preview","delete"):
                origin=self.headers.get("Origin")
                if (self.client_address[0] not in ("127.0.0.1","::1") or
                    (origin and urlsplit(origin).netloc!=self.headers.get("Host")) or
                    (method=="POST" and self.headers.get_content_type()!="application/json")):
                    raise ApiError(403,"请从本机管理页面明确确认历史语料清理")
            # This service-specific instance owns one-time previews, not
            # user data. No shared Reader writer is held on state lookups.
            guard=self.library.sync_guard
            if not guard.acquire(blocking=False):raise ApiError(409,"朗读数据正在处理，请稍后")
            try:
                gateway=getattr(self.server,"historical_cleanup_gateway",None)
                if gateway is None:gateway=self.server.historical_cleanup_gateway=Gateway(self.library)
            finally:guard.release()
            key=unquote(key)
            if method=="GET" and action=="scopes":return self._send_json(gateway.scopes(key),cache="no-store")
            if method=="GET" and action=="preview":return self._send_json(gateway.preview(key,query.get("scope_id")),cache="no-store")
            if method=="POST" and action=="delete":return self._send_json(gateway.delete(key,self._read_json()),cache="no-store")
            raise ApiError(405,"不支持的历史语料清理操作")
        migration = re.fullmatch(r"/api/library/books/([^/]+)/audio-migration(?:/(stop))?", path)
        if path == "/api/library/audio-migration" or migration:
            from .server import ApiError
            from .audio_migration import Gateway
            # The local listener's configured remote TTS services are never
            # used for destructive migration. Even LAN page access is read-only.
            if method in ("POST","DELETE"):
                origin=self.headers.get("Origin")
                if (self.client_address[0] not in ("127.0.0.1","::1")
                    or (origin and urlsplit(origin).netloc!=self.headers.get("Host"))
                    or (method=="POST" and self.headers.get_content_type()!="application/json")):
                    raise ApiError(403,"请从本机管理页面明确确认旧语料转换")
            with self.library.sync_guard:
                gateway=getattr(self.server,"audio_migration_gateway",None)
                if gateway is None:
                    gateway=self.server.audio_migration_gateway=Gateway(self.server)
            if path=="/api/library/audio-migration" and method=="GET":
                return self._send_json(gateway.status())
            if migration:
                key,stop=migration.groups()
                key=self.library._resolve_reader_id(key)
                if method=="GET" and not stop:
                    if str(query.get("preview") or "")=="1":
                        return self._send_json(gateway.preview_local(key,query.get("book_id"),query.get("book_md5")))
                    return self._send_json(gateway.detail(key))
                if method=="POST" and not stop:return self._send_json(gateway.start(key,self._read_json()))
                if method=="DELETE" or (method=="POST" and stop):
                    body=self._read_json() if method=="POST" else {}
                    return self._send_json(gateway.stop(key,body.get("job_id") or query.get("job_id")))
            raise ApiError(405,"不支持的迁移操作")
        match = re.fullmatch(r"/api/library/books/([^/]+)/(edition|heading|sentence|sentence-audio|local-sentence-audio|link-version)", path)
        if match:
            key, action = match.groups()
            if method == "POST" and action == "link-version":
                return self._send_json(self.library.link_version(key,self._read_json().get("parent")))
            if method == "GET" and action == "edition":
                result = self.library.edition(key)
                # Recency bookkeeping is not a prerequisite to returning the
                # already verified edition; send first, then persist recency.
                self._send_json(result)
                self.library.schedule_mark_opened(key)
                return
            if method == "POST" and action == "local-sentence-audio":
                from .local_occurrence import lookup,gap
                data=self._read_json()
                return self._send_json((gap if "until" in data else lookup)(self.library,self.server.narration,key,data),cache="no-store")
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

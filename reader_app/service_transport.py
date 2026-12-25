"""Same-origin Reader transport, only to an explicitly registered TTS service.

This is not an HTTP proxy: no arbitrary target, header forwarding, redirects,
credentials or unbounded body. Remote API requests use http.client directly.
"""
from __future__ import annotations

import http.client
import re
import tempfile
from urllib.parse import urlsplit,unquote

_ID=r"[A-Za-z0-9_-]{1,128}"
_READER=r"/api/v1/reader"
_BOOK=rf"{_READER}/books/{_ID}"
_PREFETCH=rf"/api/v1/tts/prefetch/{_ID}"
_ROUTES={
    "GET":tuple(re.compile(p) for p in (
        r"/healthz",r"/api/v1/voices",r"/api/v1/system/info",
        rf"{_READER}/(?:config|settings|storage|storage/compact|shelf)",
        rf"{_READER}/shelf/{_ID}",
        rf"{_BOOK}/(?:status|estimate|job)",
        rf"{_BOOK}/chapters/[0-9]+(?:/chunks/[0-9]+/(?:audio|manifest))?",
        rf"{_PREFETCH}(?:/audio)?",
    )),
    "POST":tuple(re.compile(p) for p in (
        r"/api/v1/tts",r"/api/v1/tts/prefetch",
        rf"{_READER}/storage/compact",rf"{_BOOK}/job(?:/stop)?",
    )),
    "PUT":tuple(re.compile(p) for p in (rf"{_READER}/settings",_BOOK)),
    "DELETE":tuple(re.compile(p) for p in (_PREFETCH,_BOOK)),
}
_MAX_REQUEST=32*1024*1024
_MAX_JSON=64*1024*1024
_MAX_AUDIO=512*1024*1024
_MAX_ERROR=1024*1024
_BLOCK=128*1024


def service_route(handler,method,path):
    """Return True for the reserved route; use ReaderRequest/Handler errors."""
    hit=re.fullmatch(rf"/api/library/services/({_ID})/direct(/.*)",path)
    if not hit:return False
    from .server import ApiError,normalize_service_url
    service_id,upstream=hit.groups()
    if not any(p.fullmatch(upstream) for p in _ROUTES.get(method,())):
        handler.close_connection=True
        raise ApiError(403,"不允许转发该朗读服务接口")
    origin=handler.headers.get("Origin")
    fetch_site=handler.headers.get("Sec-Fetch-Site","").lower()
    try:
        valid_origin=bool(origin and urlsplit(origin).scheme in ("http","https") and
            urlsplit(origin).netloc.lower()==str(handler.headers.get("Host") or "").lower())
    except ValueError:valid_origin=False
    if fetch_site in ("cross-site","same-site") or (origin and not valid_origin) or (method!="GET" and not valid_origin):
        handler.close_connection=True
        raise ApiError(403,"请从同源阅读页面发起朗读请求")
    try:
        svc=handler.library._service_raw(service_id)
        base=urlsplit(normalize_service_url(svc["url"]))
    except Exception:
        handler.close_connection=True
        raise
    prefix=base.path.rstrip("/")
    if any(seg in (".","..") for seg in unquote(prefix).split("/")):
        handler.close_connection=True
        raise ApiError(400,"朗读服务地址路径无效")
    query=urlsplit(handler.path).query
    if len(query)>8192:
        handler.close_connection=True
        raise ApiError(414,"朗读请求参数过长")
    route=prefix+upstream+("?" + query if query else "")
    if handler.headers.get("Transfer-Encoding"):
        handler.close_connection=True
        raise ApiError(411,"朗读请求需要固定内容长度")
    try:count=int(handler.headers.get("Content-Length") or 0)
    except ValueError:
        handler.close_connection=True;raise ApiError(400,"朗读请求长度无效")
    if count<0 or count>_MAX_REQUEST or (method in ("GET","DELETE") and count):
        handler.close_connection=True;raise ApiError(413,"朗读请求体过大或不支持")
    headers={"Accept":"*/*","Accept-Encoding":"identity","User-Agent":"ebook-library/direct-reader"}
    body=None
    if method in ("POST","PUT"):
        if handler.headers.get_content_type()!="application/json":
            handler.close_connection=True;raise ApiError(415,"朗读请求仅接受JSON")
        body=handler.rfile.read(count)
        if len(body)!=count:
            handler.close_connection=True;raise ApiError(400,"朗读请求体不完整")
        headers["Content-Type"]="application/json"
    audio=upstream.endswith("/audio") or upstream=="/api/v1/tts"
    byte_range=handler.headers.get("Range")
    if byte_range:
        if not audio or not re.fullmatch(r"bytes=(?:[0-9]+-[0-9]*|-[0-9]+)",byte_range) or len(byte_range)>96:
            raise ApiError(416,"不支持该音频范围")
        headers["Range"]=byte_range
    ctor=http.client.HTTPSConnection if base.scheme=="https" else http.client.HTTPConnection
    conn=ctor(base.hostname,base.port,timeout=5 if upstream=="/healthz" else 180)
    spool=None;started=False
    try:
        conn.request(method,route,body=body,headers=headers)
        response=conn.getresponse();status=response.status
        if 300<=status<400:raise ApiError(502,"目标朗读服务返回重定向，已拒绝")
        if not 200<=status<600:raise ApiError(502,"目标朗读服务状态异常")
        typ=(response.getheader("Content-Type") or "application/octet-stream")
        media=typ.split(";",1)[0].strip().lower()
        if media not in {"application/json","application/problem+json","application/octet-stream","text/plain"} and not (
                audio and media in {"audio/wav","audio/x-wav","audio/ogg","audio/opus","audio/mpeg","audio/flac","audio/mp4","audio/webm"}):
            raise ApiError(502,"目标朗读服务返回不支持的内容类型")
        if (response.getheader("Content-Encoding") or "identity").lower()!="identity":
            raise ApiError(502,"目标朗读服务返回未请求的压缩响应")
        max_bytes=_MAX_ERROR if status>=400 else _MAX_AUDIO if audio else _MAX_JSON
        raw_length=response.getheader("Content-Length")
        if status==204:length=0
        elif raw_length is not None:
            try:length=int(raw_length)
            except ValueError:raise ApiError(502,"目标朗读服务返回无效长度")
            if length<0 or length>max_bytes:raise ApiError(502,"目标朗读服务响应超过大小限制")
        else:
            # A lengthless upstream must first be bounded; larger audio is
            # spooled in the system temp directory, not unbounded RAM.
            spool=tempfile.SpooledTemporaryFile(max_size=1024*1024)
            length=0
            while True:
                data=response.read(_BLOCK)
                if not data:break
                length+=len(data)
                if length>max_bytes:raise ApiError(502,"目标朗读服务响应超过大小限制")
                spool.write(data)
            spool.seek(0)
        content_range=response.getheader("Content-Range")
        if status==206:
            span=re.fullmatch(r"bytes ([0-9]+)-([0-9]+)/([0-9]+)",content_range or "")
            if not audio or not span:raise ApiError(502,"目标朗读服务返回无效音频范围")
            first,last,total=map(int,span.groups())
            if not 0<=first<=last<total or length!=last-first+1:
                raise ApiError(502,"目标朗读服务返回不一致的音频范围")
            if byte_range:
                requested_first,requested_last=byte_range[6:].split("-",1)
                if requested_first:
                    if first!=int(requested_first) or (requested_last and last>int(requested_last)):
                        raise ApiError(502,"目标朗读服务返回错误音频位置")
                elif first!=max(0,total-int(requested_last)) or last!=total-1:
                    raise ApiError(502,"目标朗读服务返回错误后缀范围")
        handler.send_response(status);handler._common_headers()
        handler.send_header("Content-Type",media+("; charset=utf-8" if media in {"application/json","application/problem+json","text/plain"} else ""))
        handler.send_header("Content-Length",str(length));handler.send_header("Cache-Control","no-store")
        if audio and (response.getheader("Accept-Ranges") or "").lower()=="bytes":handler.send_header("Accept-Ranges","bytes")
        if audio and content_range and re.fullmatch(r"bytes (?:[0-9]+-[0-9]+|\*)/[0-9]+",content_range):handler.send_header("Content-Range",content_range)
        retry=response.getheader("Retry-After")
        if retry and re.fullmatch(r"[0-9]{1,6}",retry):handler.send_header("Retry-After",retry)
        handler.end_headers();started=True
        stream=spool or response
        remaining=length
        while remaining:
            data=stream.read(min(_BLOCK,remaining))
            if not data:
                handler.close_connection=True;break
            handler.wfile.write(data);remaining-=len(data)
    except (OSError,http.client.HTTPException) as exc:
        if started:handler.close_connection=True
        else:raise ApiError(502,f"连接目标朗读服务失败：{exc}") from exc
    finally:
        if spool is not None:spool.close()
        conn.close()
    return True

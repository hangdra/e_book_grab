"""Isolated SQLite-shard LAN transport experiment; no production integration.

The transport only sees compressed bytes, hashes and exact selection metadata.
It never opens incoming SQLite or changes the Reader database. The separately
validated receiver is responsible for adopting the completed private spool.
"""
from __future__ import annotations
from dataclasses import dataclass
from copy import deepcopy
import hashlib
import http.client
import json
import os
from pathlib import Path
import re
import shutil
import stat
import tempfile
import time
import threading
import weakref
try:
    import fcntl
except ImportError:
    fcntl=None
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlsplit
from urllib.request import Request

from synthesis.src.novel_tts.platform.net import direct_urlopen
from synthesis.src.novel_tts.services import corpus_shard_proof
from .pool_download_v2 import _FairGate, Deferred

FORMAT="reader-pool-shard-v1"
APP_ID=0x45534231
MAX_BYTES=128*1024*1024
MAX_CHAPTERS=64
MAX_CHUNKS=512
MAX_PACKS=4096
MAX_REQUEST=512*1024
MAX_REPLY=8*1024*1024
READ_BYTES=1024*1024
_SHA=re.compile(r"[0-9a-f]{64}")
_MD5=re.compile(r"[0-9a-f]{32}")
_TOKEN=re.compile(r"[A-Za-z0-9_-]{43}")
_SPOOLS=_FairGate(4)
_NETWORK=_FairGate(2)
_ATTESTATIONS=weakref.WeakKeyDictionary()
_ATTESTATION_LOCK=threading.Lock()


def _receipt_fingerprint(receipt):
    return hashlib.sha256(json.dumps(receipt,sort_keys=True,separators=(",",":"),allow_nan=False).encode()).digest()


def _attestation(d):
    return (d.path,d.bytes,d.sha256,d.identity,d.stream_identity,d.guard_fd,_receipt_fingerprint(d.proof))


def is_verified_download(downloaded):
    """Internal, process-local proof of a successful streaming download.

    A caller-constructed/mutated object cannot claim the no-reread path.
    This is not a boundary against compromised arbitrary local Python code.
    The receiver independently verifies HMAC and exact file identity.
    """
    if type(downloaded) is not DownloadedShard or downloaded.closed or downloaded.guard_fd is None:
        return False
    try:
        with _ATTESTATION_LOCK:
            expected=_ATTESTATIONS.get(downloaded)
        if expected is None or expected!=_attestation(downloaded):return False
        fd=os.fstat(downloaded.guard_fd);path=downloaded.path.lstat()
        def stamp(st):return (st.st_size,st.st_dev,st.st_ino,st.st_mtime_ns,st.st_ctime_ns)
        return (stat.S_ISREG(fd.st_mode) and fd.st_nlink==1
                and stamp(fd)==stamp(path)==downloaded.stream_identity)
    except (OSError,ValueError,TypeError):return False


class ShardTransportError(ValueError):
    pass


def _root(book_id):
    return "/api/v1/reader/books/"+quote(book_id,safe="")+"/pool-shard-v1"


def _sha_list(value,limit=MAX_PACKS):
    if not isinstance(value,list) or len(value)>limit or any(not isinstance(x,str) or not _SHA.fullmatch(x) for x in value):
        raise ShardTransportError("分片压缩包SHA目录无效")
    if len(set(value))!=len(value):raise ShardTransportError("分片SHA目录重复")
    return set(value)


def validate_request(payload):
    if not isinstance(payload,dict) or set(payload)-{"book_md5","revision","voice","chapters","known_packs","catalog_sha256"}:
        raise ShardTransportError("分片选择请求无效")
    if (not isinstance(payload.get("book_md5"),str) or not _MD5.fullmatch(payload["book_md5"])
            or not isinstance(payload.get("revision"),str) or len(payload["revision"])>256
            or not isinstance(payload.get("voice"),str) or not 0<len(payload["voice"])<=160):
        raise ShardTransportError("需要准确的书籍MD5/源修订和音色")
    _sha_list(payload.get("known_packs",[]))
    if "catalog_sha256" in payload and (not isinstance(payload["catalog_sha256"],str) or not _SHA.fullmatch(payload["catalog_sha256"])):
        raise ShardTransportError("分片源目录摘要无效")
    rows=payload.get("chapters")
    if not isinstance(rows,list) or not 0<len(rows)<=MAX_CHAPTERS:
        raise ShardTransportError("分片章节请求数量无效")
    total=0;chapters=set()
    for row in rows:
        if (not isinstance(row,dict) or set(row)!={"chapter","md5","chunks"}
                or type(row["chapter"]) is not int or not 0<=row["chapter"]<=1000000000 or row["chapter"] in chapters
                or not isinstance(row["md5"],str) or not _MD5.fullmatch(row["md5"])):
            raise ShardTransportError("分片章节身份无效")
        chapters.add(row["chapter"])
        chunks=row["chunks"]
        if (not isinstance(chunks,list) or not chunks
                or any(type(i) is not int or not 0<=i<=1000000000 for i in chunks) or len(set(chunks))!=len(chunks)):
            raise ShardTransportError("分片块选择无效")
        total+=len(chunks)
    if total>MAX_CHUNKS:raise ShardTransportError("分片块选择数量超限")


def validate_catalog(book_id,payload,reply,cap):
    validate_request(payload)
    if not isinstance(reply,dict) or (reply.get("protocol"),reply.get("book_id"),reply.get("book_md5"),reply.get("revision"),reply.get("variant"))!=(
            FORMAT,book_id,payload["book_md5"],payload["revision"],payload["voice"]):
        raise ShardTransportError("远端分片正文/修订/音色回执不符")
    actual=reply.get("selected");want=payload["chapters"]
    if not isinstance(actual,list) or not actual or len(actual)>len(want):
        raise ShardTransportError("远端分片选择错误")
    for pos,(a,b) in enumerate(zip(actual,want)):
        if (not isinstance(a,dict) or set(a)!={"chapter","md5","chunks"}
                or (a["chapter"],a["md5"])!=(b["chapter"],b["md5"]) or not isinstance(a["chunks"],list)
                or not a["chunks"] or any(type(i) is not int for i in a["chunks"])
                or a["chunks"]!=b["chunks"][:len(a["chunks"])]
                or (pos<len(actual)-1 and a["chunks"]!=b["chunks"])):
            raise ShardTransportError("分片返回不是选中范围的顺序前缀")
    ids=_sha_list(reply.get("pack_ids"),cap["max_packs"])
    if not ids or not isinstance(reply.get("catalog_sha256"),str) or not _SHA.fullmatch(reply["catalog_sha256"]):
        raise ShardTransportError("分片源目录摘要无效")
    if payload.get("catalog_sha256") is not None and reply["catalog_sha256"]!=payload["catalog_sha256"]:
        raise ShardTransportError("分片源目录已变化")
    return ids


def validate_receipt(book_id,payload,reply,cap):
    # Older experimental source receipts may lack catalog_sha256. Keep their
    # strict path intact, but preflight-bound requests must have the real hash.
    if isinstance(reply,dict) and "catalog_sha256" not in reply and "catalog_sha256" not in payload:
        view=dict(reply,catalog_sha256="0"*64)
    else:view=reply
    ids=validate_catalog(book_id,payload,view,cap)
    token=reply.get("package_id");size=reply.get("bytes");sha=reply.get("sha256")
    if (not isinstance(token,str) or not _TOKEN.fullmatch(token) or type(size) is not int
            or not 0<size<=cap["max_bytes"] or not isinstance(sha,str) or not _SHA.fullmatch(sha)):
        raise ShardTransportError("分片大小或签名回执无效")
    missing=_sha_list(reply.get("missing"),cap["max_packs"])
    known=_sha_list(payload.get("known_packs",[]),cap["max_known_packs"])
    if not ids or missing!=ids-known:
        raise ShardTransportError("分片缺失包协商不符")
    return token,size,sha


@dataclass(eq=False)
class DownloadedShard:
    path:Path
    bytes:int
    sha256:str
    resume_requests:int
    identity:tuple
    closed:bool=False
    proof:dict|None=None
    stream_identity:tuple|None=None
    guard_fd:int|None=None

    def __enter__(self):return self
    def __exit__(self,*args):self.close()

    def close(self):
        if self.closed:return
        self.closed=True
        with _ATTESTATION_LOCK:
            _ATTESTATIONS.pop(self,None)
        try:
            try:st=self.path.lstat()
            except FileNotFoundError:return # receiver atomically promoted the file
            if ((st.st_dev,st.st_ino)==self.identity and stat.S_ISREG(st.st_mode)
                    and not self.path.is_symlink()):
                # A verified receiver may have adopted this same inode by
                # exclusive hardlink. Removing OUR exact spool name preserves
                # the receiver's link and never deletes an unrelated inode.
                self.path.unlink()
        finally:
            try:
                if self.guard_fd is not None:
                    os.close(self.guard_fd);self.guard_fd=None
            finally:_SPOOLS.release()


class ShardClient:
    """Explicit experiment client. No implicit downgrade or external redirect."""
    def __init__(self,base,*,trusted_proof_key=None,owned_spool=None,require_proof=False):
        base=str(base).rstrip("/")
        u=urlsplit(base)
        if u.scheme not in ("http","https") or not u.hostname or u.username or u.password or u.query or u.fragment:
            raise ShardTransportError("无效的分片服务地址")
        if trusted_proof_key is not None:corpus_shard_proof.validate_key(trusted_proof_key)
        self._trusted_proof_key=trusted_proof_key
        self._require_proof=bool(require_proof)
        if self._require_proof and trusted_proof_key is None:raise ShardTransportError("mandatory proof needs configured key")
        self._owned_spool=Path(owned_spool).resolve(strict=True) if owned_spool is not None else None
        self.base=base;self.cap=None

    def _verify_proof(self,receipt):
        # Missing/external trust key means no authentication claim; strict
        # receiver still verifies file/schema/BLOBs. Invalid supplied proof
        # under an explicitly configured key must fail closed.
        if self._require_proof and "proof" not in receipt:
            raise ShardTransportError("已配置可信源但未收到认证签名，拒绝静默降级")
        if self._trusted_proof_key is not None and "proof" in receipt:
            corpus_shard_proof.verify_receipt(receipt,self._trusted_proof_key)

    def _json(self,path,payload=None,*,method="GET",timeout=60):
        raw=json.dumps(payload,ensure_ascii=False,separators=(",",":")).encode() if payload is not None else None
        if raw is not None and len(raw)>MAX_REQUEST:
            raise ShardTransportError("分片选择请求过大")
        headers={"Accept":"application/json"}
        if raw is not None:headers["Content-Type"]="application/json"
        with direct_urlopen(Request(self.base+path,data=raw,headers=headers,method=method),timeout=timeout,allow_redirects=False) as r:
            result=r.read(MAX_REPLY+1)
            if len(result)>MAX_REPLY:raise ShardTransportError("分片回执过大")
        value=json.loads(result)
        if not isinstance(value,dict):raise ShardTransportError("分片回执不是对象")
        return value

    def capabilities(self):
        self.cap=None
        try:d=self._json("/api/v1/reader/pool-shard-v1/capabilities")
        except HTTPError as exc:
            code=exc.code;exc.close()
            if code in (404,405):return None
            raise ShardTransportError(f"分片能力检查异常 HTTP {code}") from exc
        if (d.get("protocol")!=FORMAT or d.get("application_id")!=APP_ID or d.get("user_version")!=1
                or d.get("page_size")!=4096 or d.get("range") is not True):
            raise ShardTransportError("远端 SQLite 分片协议不兼容")
        for field,max_value in (("max_bytes",MAX_BYTES),("max_packs",MAX_PACKS),("max_known_packs",MAX_PACKS),
                                ("max_chapters",MAX_CHAPTERS),("max_chunks",MAX_CHUNKS)):
            if type(d.get(field)) is not int or not 1<=d[field]<=max_value:
                raise ShardTransportError("远端 SQLite 分片协议容量不符")
        self.cap=d
        return d

    def catalog(self,book_id,payload):
        if self.cap is None or self.cap.get("catalog_preflight") is not True:
            raise ShardTransportError("远端分片不支持源目录预核验")
        validate_request(payload)
        reply=self._json(_root(book_id)+"/catalog",payload,method="POST",timeout=120)
        validate_catalog(book_id,payload,reply,self.cap)
        return reply

    def prepare(self,book_id,payload):
        if self.cap is None:raise ShardTransportError("必须先确认远端 SQLite 分片能力")
        validate_request(payload)
        reply=None
        try:
            reply=self._json(_root(book_id),payload,method="POST",timeout=120)
            validate_receipt(book_id,payload,reply,self.cap)
            self._verify_proof(reply)
            return reply
        except BaseException:
            if isinstance(reply,dict):self.release(book_id,reply)
            raise

    def release(self,book_id,prepared):
        token=prepared.get("package_id") if isinstance(prepared,dict) else None
        if not isinstance(token,str) or not _TOKEN.fullmatch(token):return False
        try:
            r=self._json(_root(book_id)+"/"+token,method="DELETE",timeout=3)
            return r.get("released") is True
        except HTTPError as exc:
            exc.close();return False
        except (OSError,URLError,ValueError):
            # Source TTL will reclaim temporary package. Nothing else deleted.
            return False

    def download(self,book_id,payload,prepared,spool_dir,*,allowed=lambda:True):
        """Return a closed/fsynced exact file; receiver may atomically move it.

        The experimental spool directory MUST reside in system TEMP. Four
        raw spools/two active networks maximum; file belongs to the caller's
        context until promotion. Same-process connection interruption resumes
        only the remaining exact bytes of the same immutable package.
        """
        if self.cap is None:raise ShardTransportError("必须先确认远端 SQLite 分片能力")
        try:
            prepared=deepcopy(prepared)
            token,size,sha=validate_receipt(book_id,payload,prepared,self.cap)
            self._verify_proof(prepared)
            authenticated=self._trusted_proof_key is not None and "proof" in prepared
        except BaseException:
            self.release(book_id,prepared);raise
        spool=Path(spool_dir).resolve();tmp=Path(tempfile.gettempdir()).resolve()
        if ((self._owned_spool is None and not spool.is_relative_to(tmp))
                or (self._owned_spool is not None and spool!=self._owned_spool)
                or not spool.is_dir() or Path(spool_dir).is_symlink()):
            self.release(book_id,prepared)
            raise ShardTransportError("实验接收暂存必须使用系统临时目录")
        acquired=False;network=False;path=None;owned=True;guard_fd=None
        try:
            acquired=_SPOOLS.acquire(allowed)
            if not allowed():raise Deferred()
            if shutil.disk_usage(spool).free<_SPOOLS.limit*MAX_BYTES+256*1024*1024:
                raise ShardTransportError("本机分片暂存空间不足")
            network=_NETWORK.acquire(allowed)
            fd,name=tempfile.mkstemp(prefix=".incoming-esb1-",suffix=".sqlite3",dir=spool)
            path=Path(name)
            uri=self.base+_root(book_id)+"/"+token
            etag='"'+sha+'"';received=0;retries=0;digest=hashlib.sha256()
            with os.fdopen(fd,"w+b") as f:
                if authenticated and fcntl is not None:
                    fcntl.flock(f.fileno(),fcntl.LOCK_EX|fcntl.LOCK_NB)
                while received<size:
                    if not allowed():raise Deferred()
                    offset=received;hdr={"Accept":"application/vnd.sqlite3"}
                    if offset:hdr.update({"Range":f"bytes={offset}-","If-Range":etag})
                    try:
                        with direct_urlopen(Request(uri,headers=hdr),timeout=20,allow_redirects=False) as r:
                            if (r.status!=(206 if offset else 200) or r.headers.get("ETag")!=etag
                                or r.headers.get("Content-Type","").split(";",1)[0]!="application/vnd.sqlite3"
                                or r.headers.get("X-Pool-Shard-SHA256")!=sha
                                or r.headers.get("Content-Length")!=str(size-offset)
                                or (offset and r.headers.get("Content-Range")!=f"bytes {offset}-{size-1}/{size}")):
                                raise ShardTransportError("SQLite 分片续传响应头不符，不写入目标")
                            while received<size:
                                if not allowed():raise Deferred()
                                try:b=r.read(min(READ_BYTES,size-received))
                                except http.client.IncompleteRead as exc:b=exc.partial
                                if not b:break
                                if len(b)>size-received:raise ShardTransportError("远端分片多余字节")
                                try:
                                    if f.write(b)!=len(b):raise OSError("short write")
                                except OSError as exc:raise ShardTransportError("本机分片暂存写入失败") from exc
                                digest.update(b);received+=len(b)
                        if received==size:break
                        raise EOFError("远端分片连接提前结束")
                    except HTTPError as exc:
                        code=exc.code;exc.close()
                        if code not in (502,503,504) or retries>=3:
                            raise ShardTransportError(f"分片续传失败 HTTP {code}") from exc
                    except (URLError,OSError,http.client.HTTPException,EOFError) as exc:
                        if retries>=3:raise ShardTransportError("分片连接多次中断，请重新准备") from exc
                    retries+=1
                    if not allowed():raise Deferred()
                    time.sleep(.15*retries)
                streamed_sha=digest.hexdigest()
                if received!=size or streamed_sha!=sha:
                    raise ShardTransportError("SQLite 分片整文件 SHA256 不符")
                f.flush();os.fsync(f.fileno())
                st=os.fstat(f.fileno())
                if st.st_size!=size:raise ShardTransportError("本机分片暂存大小不符")
                ident=(st.st_dev,st.st_ino)
                def stamp(st):
                    return (st.st_size,st.st_dev,st.st_ino,st.st_mtime_ns,st.st_ctime_ns)
                stream_identity=stamp(st)
                if authenticated and fcntl is not None:
                    guard_fd=os.dup(f.fileno())
            closed_stat=path.lstat()
            if (stamp(closed_stat)!=stream_identity or closed_stat.st_nlink!=1
                    or not stat.S_ISREG(closed_stat.st_mode)):
                raise ShardTransportError("分片暂存在关闭时发生变化")
            # Source no longer owns local bytes and can free independent
            # network slot/temporary package before receiver adoption.
            _NETWORK.release();network=False
            downloaded=DownloadedShard(path,size,streamed_sha,retries,ident,proof=prepared,stream_identity=stream_identity,guard_fd=guard_fd)
            if authenticated and guard_fd is not None:
                with _ATTESTATION_LOCK:
                    _ATTESTATIONS[downloaded]=_attestation(downloaded)
            owned=False
            return downloaded
        finally:
            try:
                if network:_NETWORK.release()
                self.release(book_id,prepared)
            finally:
                if owned:
                    try:
                        try:
                            if path is not None:path.unlink(missing_ok=True)
                        finally:
                            if guard_fd is not None:os.close(guard_fd)
                    finally:
                        if acquired:_SPOOLS.release()

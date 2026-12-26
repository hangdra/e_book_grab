"""Isolated ESC1 LAN transport; never mounted or selected by production.

Reuse the existing strict JSON/selection contract and FIFO capacity primitives.
Whole-file SHA is accumulated while writing; interrupted reads resume at the
last completely written and hashed offset. Receiver independently validates
and read-only ATTACHes the private file.
"""
from __future__ import annotations
from dataclasses import dataclass
from copy import deepcopy
import hashlib
import http.client
import os
from pathlib import Path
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
from urllib.error import HTTPError,URLError
from urllib.parse import quote
from urllib.request import Request

from . import pool_shard_transport as common
from synthesis.src.novel_tts.services import corpus_central_stage as stage,corpus_shard_proof as auth
from synthesis.src.novel_tts.platform.net import direct_urlopen

_ROOT="/api/v1/reader"
_SUFFIX="/pool-central-stage-v1"
_SPOOLS=common._FairGate(4)
_NETWORK=common._FairGate(2)
_ATTESTED=weakref.WeakKeyDictionary();_LOCK=threading.Lock()


def _stamp(st):return (st.st_dev,st.st_ino,st.st_size,st.st_mtime_ns,st.st_ctime_ns)


def _proof_identity(d):
    return (d.path,d.sha256,d.bytes,d.guard_fd,d.stream_identity,common._receipt_fingerprint(d.receipt))


def is_verified_stage_download(d):
    if type(d) is not StageDownload or d.closed or d.guard_fd is None:return False
    try:
        with _LOCK:expected=_ATTESTED.get(d)
        if expected is None or expected!=_proof_identity(d):return False
        fd=os.fstat(d.guard_fd);path=d.path.lstat()
        return (stat.S_ISREG(fd.st_mode) and fd.st_nlink==1 and _stamp(fd)==_stamp(path)==d.stream_identity)
    except (OSError,ValueError,TypeError):return False
Error=common.ShardTransportError
Deferred=common.Deferred


def _root(b):return _ROOT+"/books/"+quote(b,safe="")+_SUFFIX


def _capability(c):
    if (c.get("protocol"),c.get("application_id"),c.get("user_version"),c.get("page_size"),c.get("catalog_preflight"),c.get("range"))!=(
            stage.FORMAT,stage.APPLICATION_ID,stage.USER_VERSION,stage.PAGE_SIZE,True,True):
        raise Error("ESC1 capability mismatch")
    for k,n in (("max_bytes",stage.MAX_BYTES),("max_chapters",common.MAX_CHAPTERS),("max_chunks",common.MAX_CHUNKS),
                ("max_packs",stage.MAX_PACKS),("max_known_packs",stage.MAX_PACKS)):
        if type(c.get(k)) is not int or not 1<=c[k]<=n:raise Error("ESC1 capability capacity mismatch")
    return c


def _view(r):
    if not isinstance(r,dict) or r.get("protocol")!=stage.FORMAT:raise Error("ESC1 receipt protocol mismatch")
    # Shared verifier checks source identity, selection prefix, full SHA
    # catalogue, sizes and known/missing semantics, independent of wire format.
    return dict(r,protocol=common.FORMAT)


@dataclass(eq=False)
class StageDownload:
    path:Path
    bytes:int
    sha256:str
    receipt:dict
    stream_identity:tuple
    resume_requests:int
    closed:bool=False
    guard_fd:int|None=None

    def __enter__(self):return self
    def __exit__(self,*args):self.close()

    def close(self):
        if self.closed:return
        self.closed=True
        with _LOCK:_ATTESTED.pop(self,None)
        try:
            try:st=self.path.lstat()
            except FileNotFoundError:return
            if stat.S_ISREG(st.st_mode) and (st.st_dev,st.st_ino)==self.stream_identity[:2]:
                self.path.unlink()
        finally:
            try:
                if self.guard_fd is not None:os.close(self.guard_fd);self.guard_fd=None
            finally:_SPOOLS.release()


class CentralStageClient(common.ShardClient):
    def __init__(self,base,*,trusted_key=None):
        super().__init__(base)
        if trusted_key is not None:auth.validate_key(trusted_key)
        self.key=trusted_key

    def capabilities(self):
        self.cap=None
        try:d=self._json(_ROOT+_SUFFIX+"/capabilities")
        except HTTPError as exc:
            code=exc.code;exc.close()
            if code in (404,405) and self.key is None:return None
            raise Error(f"ESC1 capability HTTP {code}; no silent downgrade") from exc
        self.cap=_capability(d);return d

    def catalog(self,b,payload):
        if self.cap is None:raise Error("ESC1 capability unknown")
        d=self._json(_root(b)+"/catalog",payload,method="POST",timeout=120)
        common.validate_catalog(b,payload,_view(d),self.cap)
        return d

    def _receipt(self,b,payload,r):
        token,size,sha=common.validate_receipt(b,payload,_view(r),self.cap)
        if not isinstance(r.get("manifest_sha256"),str) or not common._SHA.fullmatch(r["manifest_sha256"]):
            raise Error("ESC1 manifest SHA invalid")
        if self.key is not None:
            proof=stage.verify_receipt(r,self.key)
            if proof["manifest_sha256"]!=r["manifest_sha256"]:raise Error("ESC1 signature manifest mismatch")
        return token,size,sha

    def prepare(self,b,payload):
        if self.cap is None:raise Error("ESC1 capability unknown")
        common.validate_request(payload)
        receipt=None
        try:
            receipt=self._json(_root(b),payload,method="POST",timeout=120)
            self._receipt(b,payload,receipt)
            return receipt
        except BaseException:
            if receipt is not None:self.release(b,receipt)
            raise

    def release(self,b,r):
        token=r.get("package_id") if isinstance(r,dict) else None
        if not isinstance(token,str) or not common._TOKEN.fullmatch(token):return False
        try:return self._json(_root(b)+"/"+token,method="DELETE",timeout=3).get("released") is True
        except HTTPError as exc:exc.close();return False
        except (OSError,URLError,ValueError):return False

    def download(self,b,payload,receipt,spool_dir,*,allowed=lambda:True):
        if self.cap is None:raise Error("ESC1 capability unknown")
        try:
            receipt=deepcopy(receipt)
            token,size,sha=self._receipt(b,payload,receipt)
        except BaseException:self.release(b,receipt);raise
        spool=Path(spool_dir).resolve()
        if not spool.is_relative_to(Path(tempfile.gettempdir()).resolve()) or not spool.is_dir() or Path(spool_dir).is_symlink():
            self.release(b,receipt);raise Error("ESC1 spool must be dedicated system TEMP")
        acquired=network=success=False;path=None;received=0;retries=0;guard_fd=None
        try:
            acquired=_SPOOLS.acquire(allowed)
            if shutil.disk_usage(spool).free<_SPOOLS.limit*stage.MAX_BYTES+256*1024*1024:raise Error("ESC1 insufficient spool space")
            network=_NETWORK.acquire(allowed)
            fd,name=tempfile.mkstemp(prefix=".incoming-esc1-",suffix=".sqlite3",dir=spool);path=Path(name)
            digest=hashlib.sha256();uri=self.base+_root(b)+"/"+token;etag='"'+sha+'"'
            with os.fdopen(fd,"w+b") as f:
                if self.key is not None and fcntl is not None:fcntl.flock(f.fileno(),fcntl.LOCK_EX|fcntl.LOCK_NB)
                while received<size:
                    if not allowed():raise Deferred()
                    offset=received;headers={"Accept":"application/vnd.sqlite3"}
                    if offset:headers.update(Range=f"bytes={offset}-",**{"If-Range":etag})
                    try:
                        with direct_urlopen(Request(uri,headers=headers),timeout=20,allow_redirects=False) as r:
                            if (r.status!=(206 if offset else 200) or r.headers.get("ETag")!=etag
                                    or r.headers.get("X-Pool-Stage-SHA256")!=sha or
                                    r.headers.get("Content-Type","").split(";",1)[0]!="application/vnd.sqlite3" or
                                    r.headers.get("Content-Length")!=str(size-offset) or
                                    (offset and r.headers.get("Content-Range")!=f"bytes {offset}-{size-1}/{size}")):
                                raise Error("ESC1 Range response mismatch")
                            while received<size:
                                if not allowed():raise Deferred()
                                try:raw=r.read(min(common.READ_BYTES,size-received))
                                except http.client.IncompleteRead as exc:raw=exc.partial
                                if not raw:break
                                if len(raw)>size-received:raise Error("ESC1 excess response bytes")
                                try:
                                    if f.write(raw)!=len(raw):raise OSError("short write")
                                except OSError as exc:raise Error("ESC1 spool write failed") from exc
                                digest.update(raw);received+=len(raw)
                        if received==size:break
                        raise EOFError("ESC1 partial response")
                    except HTTPError as exc:
                        code=exc.code;exc.close()
                        if code not in (502,503,504) or retries>=3:raise Error(f"ESC1 HTTP {code}") from exc
                    except (OSError,URLError,http.client.HTTPException,EOFError) as exc:
                        if retries>=3:raise Error("ESC1 repeated connection interruption") from exc
                    retries+=1;time.sleep(.15*retries)
                actual=digest.hexdigest()
                if received!=size or actual!=sha:raise Error("ESC1 whole-file SHA mismatch")
                f.flush();os.fsync(f.fileno());st=os.fstat(f.fileno())
                stamp=_stamp(st)
                if self.key is not None and fcntl is not None:guard_fd=os.dup(f.fileno())
            st=path.lstat()
            if _stamp(st)!=stamp or st.st_nlink!=1:
                raise Error("ESC1 private spool changed")
            _NETWORK.release();network=False
            downloaded=StageDownload(path,size,actual,receipt,stamp,retries,guard_fd=guard_fd)
            if self.key is not None and guard_fd is not None:
                with _LOCK:_ATTESTED[downloaded]=_proof_identity(downloaded)
            success=True;return downloaded
        finally:
            try:
                if network:_NETWORK.release()
                self.release(b,receipt)
            finally:
                if not success:
                    try:
                        try:
                            if path is not None:path.unlink(missing_ok=True)
                        finally:
                            if guard_fd is not None:os.close(guard_fd)
                    finally:
                        if acquired:_SPOOLS.release()

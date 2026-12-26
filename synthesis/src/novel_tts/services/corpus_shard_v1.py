"""Experimental immutable SQLite corpus shard source.

No main-pool writes or arbitrary SQL exchange. The shard is a self-contained
copy of selected original compressed packs plus an exact manifest. It is not
a full producer database and never contains local owner/generation indexes.
"""
from __future__ import annotations

from contextlib import closing,contextmanager
import hashlib
import os
from pathlib import Path
import secrets
import shutil
import sqlite3
import stat
import tempfile

from . import corpus_transfer as v1, corpus_transfer_v2 as package, corpus_shard_proof as proof

FORMAT="reader-pool-shard-v1"
APPLICATION_ID=0x45534231  # ESB1
USER_VERSION=1
PAGE_SIZE=4096
MAX_BYTES=package.MAX_BYTES
TARGET_BYTES=package.TARGET_BYTES
MAX_META=package.MAX_META
MAX_CHAPTERS=package.MAX_CHAPTERS
MAX_CHUNKS=package.MAX_CHUNKS
MAX_PACKS=4096  # bounded explicit pre-GET reservation catalog
MAX_KNOWN=4096
MAX_REQUEST_BYTES=512*1024
MAX_PACKAGES=4
TTL=package.TTL
DDL_PACKS="""CREATE TABLE packs(
 id TEXT PRIMARY KEY,blob BLOB NOT NULL,rate INTEGER NOT NULL,count INTEGER NOT NULL,
 format TEXT NOT NULL,bitrate INTEGER NOT NULL,bytes INTEGER NOT NULL)"""
DDL_MANIFEST="CREATE TABLE manifest(doc BLOB NOT NULL)"


def capabilities():
    return dict(protocol=FORMAT,application_id=APPLICATION_ID,user_version=USER_VERSION,page_size=PAGE_SIZE,
                max_bytes=MAX_BYTES,target_bytes=TARGET_BYTES,max_meta=MAX_META,max_chapters=MAX_CHAPTERS,
                max_chunks=MAX_CHUNKS,max_packs=MAX_PACKS,max_known_packs=MAX_KNOWN,range=True,ttl=TTL,catalog_preflight=True)


def _request(payload):
    if not isinstance(payload,dict):
        raise v1.TransferError("分片请求必须是对象")
    if set(payload)-{"voice","book_md5","revision","chapters","known_packs","catalog_sha256"}:
        raise v1.TransferError("不支持的分片请求字段")
    request={k:v for k,v in payload.items() if k not in {"known_packs","catalog_sha256"}}
    if "catalog_sha256" in payload:v1._sha(payload["catalog_sha256"])
    voice,md5,revision,chapters=package._request(request)
    known=payload.get("known_packs",[])
    if not isinstance(known,list) or len(known)>MAX_KNOWN:
        raise v1.TransferError("已知压缩包SHA列表超限")
    known=[v1._sha(x) for x in known]
    if len(set(known))!=len(known):
        raise v1.TransferError("已知压缩包SHA重复")
    return voice,md5,revision,chapters,set(known)


def describe(lib,book_id,payload):
    # Same lightweight, exact bounded multi-chapter discovery as v2, but
    # report the independently negotiated shard protocol.
    result=(lib.shard_describe(book_id,payload) if hasattr(lib,"shard_describe") else package.describe(lib,book_id,payload))
    result["protocol"]=FORMAT
    return result


def _page_bytes(n):
    return ((n+PAGE_SIZE-1)//PAGE_SIZE)*PAGE_SIZE


@contextmanager
def _source_snapshot(lib,source):
    if hasattr(lib,"shard_chunk"):
        # Reader provider owns immutable mounted files/central shared refs;
        # the same per-chapter caller lock protects logical source deletion.
        yield None
    else:
        with closing(sqlite3.connect(source.resolve().as_uri()+"?mode=ro",uri=True,timeout=20)) as db:
            db.row_factory=sqlite3.Row;db.execute("BEGIN")
            yield db


def _chunk(lib,db,*args):
    if hasattr(lib,"shard_chunk"):return lib.shard_chunk(*args)
    return package._chunk(lib,db,*args)


def _missing_rows(lib,db,need):
    if hasattr(lib,"shard_packs"):
        rows=lib.shard_packs(need)
        yield from ((pk,rows[pk]) for pk in sorted(need))
    elif hasattr(lib,"shard_pack"):
        for pk in sorted(need):yield pk,lib.shard_pack(pk)
    else:yield from package._rows(db,"packs","id,blob",need)


def _catalog_digest(doc):
    # Missing pack elision changes physical SQLite bytes, never the exact
    # selected published recipes/assets/scope. Bind the latter before build.
    return v1.digest(v1.dumps({k:v for k,v in doc.items() if k!="missing"}))


def describe_catalog(lib,book_id,payload):
    """Read the exact published pack catalog without reading or encoding BLOBs.

    The full-missing conservative bound intentionally chooses a prefix safe
    even if the target currently has no packs. Final build independently
    validates the exact same published geometry/generation digest.
    """
    from . import pool_corpus
    book_id=lib.validate_id(book_id)
    voice,md5,expected_revision,chapters,_known=_request(payload)
    source=pool_corpus.root()/"pool.sqlite3"
    if not hasattr(lib,"shard_chunk") and not source.is_file():raise FileNotFoundError("共享语料池不存在")
    with lib._POOL_AUDIO_READ_LOCK:
        _meta,revision=package._source(lib,book_id,voice,md5,expected_revision)
    doc=dict(protocol=FORMAT,book_id=book_id,book_md5=md5,revision=revision,variant=voice,
             chapters=[],assets={},packs={},missing=[])
    assets,packs=doc["assets"],doc["packs"];selected=[];estimate_meta=2048
    estimated_pages=8*PAGE_SIZE;stop=False
    for ci,digest,ids in chapters:
        chapter=dict(chapter=ci,chapter_md5=digest,chunks=[])
        chosen=dict(chapter=ci,md5=digest,chunks=[])
        with lib._POOL_AUDIO_READ_LOCK:
            current,_=package._source(lib,book_id,voice,md5,revision)
            cm=(current.get("chapters") or {}).get(str(ci)) or {}
            if cm.get("md5")!=digest or not cm.get("sentences"):
                raise v1.TransferError("源章节正文已变化")
            summary=lib._read_summary(book_id,voice,ci)
            candidates={i:(item,first,count) for i,item,first,count in lib._chunk_candidates(cm,summary)}
            with _source_snapshot(lib,source) as db:
                for i in ids:
                    if i not in candidates:raise v1.TransferError("选中的源语料块尚未发布或已更新")
                    item,first,count=candidates[i]
                    public,aa,pp=_chunk(lib,db,book_id,voice,ci,cm,i,item,first,count,assets,packs)
                    predicted_meta=estimate_meta+len(v1.dumps(public))+len(v1.dumps(aa))+len(v1.dumps(pp))+128+len(pp)*72
                    pages=sum(_page_bytes(p["bytes"])+2*PAGE_SIZE for p in pp.values())
                    predicted=estimated_pages+pages+_page_bytes(predicted_meta)+8*PAGE_SIZE
                    fits=predicted_meta<=MAX_META and len(packs)+len(pp)<=MAX_PACKS and predicted<=MAX_BYTES
                    if not fits or ((selected or chosen["chunks"]) and predicted>TARGET_BYTES):
                        if not selected and not chosen["chunks"]:
                            raise v1.TransferError("单个语料块超过安全分片容量")
                        stop=True;break
                    chapter["chunks"].append(public);chosen["chunks"].append(i)
                    assets.update(aa);packs.update(pp);estimate_meta=predicted_meta;estimated_pages+=pages
        if chosen["chunks"]:
            selected.append(chosen);doc["chapters"].append(chapter)
        if stop:break
    with lib._POOL_AUDIO_READ_LOCK:
        package._source(lib,book_id,voice,md5,revision)
    if not selected:raise v1.TransferError("没有可直接传输的语料块")
    return dict(protocol=FORMAT,book_id=book_id,book_md5=md5,revision=revision,variant=voice,
                selected=selected,pack_ids=sorted(packs),catalog_sha256=_catalog_digest(doc))


def export_file(lib,book_id,payload,destination:Path):
    """Build one new SQLite shard on the caller's private temporary path.

    Source locks/SQLite read snapshots are at most per chapter, never held
    during HTTP streaming. Only the new temporary SQLite transaction writes.
    """
    from . import pool_corpus
    book_id=lib.validate_id(book_id)
    voice,md5,expected_revision,chapters,known=_request(payload)
    dest=Path(destination)
    # A caller must supply a fresh regular file created specifically for the
    # experiment; never attach/replace an existing SQLite corpus.
    st=dest.lstat()
    if dest.is_symlink() or not stat.S_ISREG(st.st_mode) or st.st_nlink!=1 or st.st_size!=0:
        raise v1.TransferError("分片构造目标不是新的独占临时文件")
    source=pool_corpus.root()/"pool.sqlite3"
    if source.resolve()==dest.resolve() or (not hasattr(lib,"shard_chunk") and not source.is_file()):
        raise FileNotFoundError("共享语料池不存在或目标不安全")
    with lib._POOL_AUDIO_READ_LOCK:
        meta,revision=package._source(lib,book_id,voice,md5,expected_revision)
        for ci,digest,_ids in chapters:
            cm=(meta.get("chapters") or {}).get(str(ci)) or {}
            if cm.get("md5")!=digest or not cm.get("sentences"):
                raise v1.TransferError("源章节正文或分句已变化，请重新加载")
    doc=dict(protocol=FORMAT,book_id=book_id,book_md5=md5,revision=revision,variant=voice,
             chapters=[],assets={},packs={},missing=[])
    selected=[];missing=set()
    assets,packs=doc["assets"],doc["packs"]
    estimate_meta=2048
    stop=False
    with closing(sqlite3.connect(str(dest))) as out:
        # Only this disposable new file uses relaxed local fsync; its complete
        # size and digest are checked after close, before it can be sent. The
        # receiving registry's durable transactions are independent.
        out.execute(f"PRAGMA page_size={PAGE_SIZE}")
        out.execute(f"PRAGMA application_id={APPLICATION_ID}")
        out.execute(f"PRAGMA user_version={USER_VERSION}")
        if out.execute("PRAGMA journal_mode=DELETE").fetchone()[0].lower()!="delete":
            raise v1.TransferError("无法建立独立 SQLite 分片")
        out.execute("PRAGMA synchronous=OFF")
        out.execute("PRAGMA trusted_schema=OFF")
        out.execute(f"PRAGMA max_page_count={MAX_BYTES//PAGE_SIZE}")
        out.execute(DDL_PACKS);out.execute(DDL_MANIFEST)
        out.commit();out.execute("BEGIN IMMEDIATE")
        try:
            for ci,digest,ids in chapters:
                chapter=dict(chapter=ci,chapter_md5=digest,chunks=[])
                chosen=dict(chapter=ci,md5=digest,chunks=[])
                with lib._POOL_AUDIO_READ_LOCK:
                    current,_=package._source(lib,book_id,voice,md5,revision)
                    cm=(current.get("chapters") or {}).get(str(ci)) or {}
                    if cm.get("md5")!=digest or not cm.get("sentences"):
                        raise v1.TransferError("源章节正文已变化")
                    summary=lib._read_summary(book_id,voice,ci)
                    candidates={i:(item,first,count) for i,item,first,count in lib._chunk_candidates(cm,summary)}
                    with _source_snapshot(lib,source) as db:
                        for i in ids:
                            if i not in candidates:
                                raise v1.TransferError("选中的源语料块尚未发布或已更新")
                            item,first,count=candidates[i]
                            public,aa,pp=_chunk(lib,db,book_id,voice,ci,cm,i,item,first,count,assets,packs)
                            need=set(pp)-known
                            predicted_meta=estimate_meta+len(v1.dumps(public))+len(v1.dumps(aa))+len(v1.dumps(pp))+128+len(need)*72
                            # Actual page_count includes the previous groups.
                            # Conservative space for each new BLOB and index
                            # cell; a separate SQLite hard page limit protects
                            # the package even if page allocation differs.
                            current_size=out.execute("PRAGMA page_count").fetchone()[0]*PAGE_SIZE
                            next_pages=sum(_page_bytes(pp[pid]["bytes"])+2*PAGE_SIZE for pid in need)
                            predicted=current_size+next_pages+_page_bytes(predicted_meta)+8*PAGE_SIZE
                            fits=predicted_meta<=MAX_META and len(packs)+len(pp)<=MAX_PACKS and predicted<=MAX_BYTES
                            if not fits or ((selected or chosen["chunks"]) and predicted>TARGET_BYTES):
                                if not selected and not chosen["chunks"]:
                                    raise v1.TransferError("单个语料块超过安全分片容量")
                                stop=True;break
                            got=set()
                            # SQLite reads BLOB only for exact missing packs,
                            # not for known receiver-owned SHA claims. Omitted
                            # pack metadata is still included in the manifest;
                            # the receiver MUST independently verify its bytes.
                            for row in _missing_rows(lib,db,need):
                                pid,blob=row
                                if pid not in need or pid in got or len(blob)!=pp[pid]["bytes"] or v1.digest(blob)!=pid:
                                    raise v1.TransferError("源压缩包 SHA256 校验失败")
                                p=pp[pid]
                                out.execute("INSERT INTO packs VALUES(?,?,?,?,?,?,?)",
                                            (pid,blob,p["rate"],p["count"],p["format"],p["bitrate"],p["bytes"]))
                                got.add(pid)
                            if got!=need:
                                raise v1.TransferError("源压缩包缺失")
                            missing.update(need)
                            chapter["chunks"].append(public);chosen["chunks"].append(i)
                            assets.update(aa);packs.update(pp);estimate_meta=predicted_meta
                if chosen["chunks"]:
                    selected.append(chosen);doc["chapters"].append(chapter)
                if stop:break
            if not selected:
                raise v1.TransferError("没有可直接传输的语料块")
            with lib._POOL_AUDIO_READ_LOCK:
                package._source(lib,book_id,voice,md5,revision)
            doc["missing"]=sorted(missing)
            catalog_sha=_catalog_digest(doc)
            if payload.get("catalog_sha256") is not None and payload["catalog_sha256"]!=catalog_sha:
                raise v1.TransferError("源发布语料已变更，必须重新核验清单")
            raw=v1.dumps(doc)
            if len(raw)>MAX_META:
                raise v1.TransferError("分片清单过大")
            out.execute("INSERT INTO manifest VALUES(?)",(sqlite3.Binary(raw),))
            # Verify the actual compact output table before signing.
            found={row[0] for row in out.execute("SELECT id FROM packs")}
            if found!=missing:
                raise v1.TransferError("分片实际压缩包目录不一致")
            out.commit()
            # Verify the self-contained physical SQLite structure once on the
            # trusted source, before its immutable file SHA/signature.
            if out.execute("PRAGMA quick_check").fetchall()!=[("ok",)]:
                raise v1.TransferError("SQLite 分片源结构校验失败")
        except BaseException:
            out.rollback();raise
    # Clean close in journal DELETE: no SQLite sidecars travel with a shard.
    for suffix in ("-wal","-shm","-journal"):
        if Path(str(dest)+suffix).exists():
            raise v1.TransferError("分片尚未完整关闭，不能传输")
    closed=dest.lstat()
    stamp=(closed.st_dev,closed.st_ino,closed.st_size,closed.st_mtime_ns,closed.st_ctime_ns)
    size=closed.st_size
    if not 0<size<=MAX_BYTES:
        raise v1.TransferError("分片实际文件大小超过上限")
    digest=hashlib.sha256()
    with dest.open("rb") as f:
        for b in iter(lambda:f.read(package.STREAM_BYTES),b""):
            digest.update(b)
    after=dest.lstat()
    if (after.st_dev,after.st_ino,after.st_size,after.st_mtime_ns,after.st_ctime_ns)!=stamp:
        raise v1.TransferError("分片在签名期间发生变化")
    # The private file identity bridges signing and opening the temporary
    # lease. Never transmit it as protocol metadata.
    return dict(protocol=FORMAT,book_id=book_id,book_md5=md5,revision=revision,variant=voice,
                selected=selected,bytes=size,sha256=digest.hexdigest(),pack_ids=sorted(packs),missing=sorted(missing),catalog_sha256=catalog_sha,
                _private_file_stamp=stamp,_private_manifest_sha256=v1.digest(raw))


def _open_immutable(path,stamp):
    """Drop the completed file's directory entry on POSIX, or use Windows
    delete-on-close, retaining only a private streaming file handle."""
    expected=path.lstat()
    flags=os.O_RDONLY|getattr(os,"O_BINARY",0)|getattr(os,"O_NOINHERIT",0)
    if os.name=="nt":
        flags|=os.O_TEMPORARY
    else:
        flags|=getattr(os,"O_NOFOLLOW",0)
    fd=os.open(path,flags)
    try:
        actual=os.fstat(fd)
        if ((actual.st_dev,actual.st_ino,actual.st_size,actual.st_mtime_ns,actual.st_ctime_ns)!=stamp
                or (expected.st_dev,expected.st_ino)!=(actual.st_dev,actual.st_ino)
                or actual.st_nlink!=1 or not stat.S_ISREG(actual.st_mode)):
            raise v1.TransferError("分片在打开前发生变化")
        if os.name!="nt":
            path.unlink()
        handle=os.fdopen(fd,"rb");fd=None
        return handle
    finally:
        if fd is not None:os.close(fd)


class ShardStore(package.PackageStore):
    """Reuse existing immutable Range/TTL leases, not the ZIP constructor."""
    def __init__(self,*,slots=MAX_PACKAGES,ttl=TTL,clock=package.time.monotonic,proof_key=None):
        super().__init__(slots=slots,ttl=ttl,clock=clock)
        if proof_key is not None:proof.validate_key(proof_key)
        self._proof_key=proof_key

    def prepare(self,lib,book_id,payload):
        _request(payload)
        with self.lock:
            self._reap_locked()
            if self.building+len(self.packages)>=self.slots:
                raise package.PackageBusy("源服务分片暂存已满，请稍后重试")
            # Both opt-in experimental formats may exist at the same time.
            if shutil.disk_usage(tempfile.gettempdir()).free<(self.slots+package.MAX_PACKAGES)*MAX_BYTES+256*1024*1024:
                raise package.PackageBusy("源服务暂存磁盘空间不足")
            self.building+=1
        file=None;path=None
        try:
            # SQLite requires a named path while constructing. Successful
            # builds are immediately opened in anonymous/delete-on-close form.
            fd,name=tempfile.mkstemp(prefix="ebook-shard-esb1-",suffix=".sqlite3")
            os.close(fd);path=Path(name)
            result=export_file(lib,book_id,payload,path)
            manifest_sha=result.pop("_private_manifest_sha256")
            file=_open_immutable(path,result.pop("_private_file_stamp"));path=None
            token=secrets.token_urlsafe(32)
            receipt=dict(result,package_id=token,expires_in=self.ttl)
            if self._proof_key is not None:
                receipt["proof"]=proof.sign_receipt(receipt,manifest_sha,self._proof_key)
            with self.lock:
                self.packages[token]=package._Package(token,file,dict(result),self.clock()+self.ttl)
                file=None;self._schedule_locked()
            return receipt
        finally:
            try:
                if file is not None:file.close()
                if path is not None:path.unlink(missing_ok=True)
            finally:
                with self.lock:self.building-=1


store=ShardStore()

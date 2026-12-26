"""TEMP-only native SQLite transfer staging experiment for the CENTRAL pool.

No persistent source/target schema changes, no production route, no codec.
Unlike ESB1 direct mounting, ESC1 stages native pack, asset and occurrence
rows for verified set-based INSERT SELECT into the existing central database.
"""
from __future__ import annotations
from contextlib import closing
import hashlib
import hmac
import os
from pathlib import Path
import secrets
import shutil
import sqlite3
import stat
import tempfile

from . import corpus_transfer as tr,corpus_transfer_v2 as v2,corpus_shard_v1 as shard,corpus_shard_proof as auth

FORMAT="reader-pool-central-stage-v1"
PROOF_FORMAT="reader-pool-central-stage-proof-v1"
APPLICATION_ID=0x45534331
USER_VERSION=1
PAGE_SIZE=4096
MAX_BYTES=shard.MAX_BYTES
MAX_META=shard.MAX_META
MAX_PACKS=shard.MAX_PACKS
DDL_PACKS="CREATE TABLE packs(id TEXT PRIMARY KEY,blob BLOB NOT NULL,rate INTEGER NOT NULL,count INTEGER NOT NULL,format TEXT NOT NULL,bitrate INTEGER NOT NULL,bytes INTEGER NOT NULL)"
DDL_PACK_META="CREATE TABLE pack_meta(id TEXT PRIMARY KEY,rate INTEGER NOT NULL,count INTEGER NOT NULL,format TEXT NOT NULL,bitrate INTEGER NOT NULL,bytes INTEGER NOT NULL)"
DDL_ASSETS="CREATE TABLE assets(id TEXT PRIMARY KEY,pack TEXT NOT NULL,start INTEGER NOT NULL,count INTEGER NOT NULL,raw_hash TEXT NOT NULL,decoded_hash TEXT NOT NULL,partial_hash TEXT NOT NULL)"
DDL_REFS="CREATE TABLE refs(chapter INTEGER NOT NULL,chunk INTEGER NOT NULL,position INTEGER NOT NULL,asset TEXT NOT NULL,PRIMARY KEY(chapter,chunk,position))"
DDL_MANIFEST="CREATE TABLE manifest(doc BLOB NOT NULL)"
SCHEMA=(DDL_PACKS,DDL_PACK_META,DDL_ASSETS,DDL_REFS,DDL_MANIFEST)
PACK_COLS="id,rate,count,format,bitrate,bytes"
ASSET_COLS="id,pack,start,count,raw_hash,decoded_hash,partial_hash"
_RECEIPT=("book_id","book_md5","revision","variant","selected","pack_ids","missing","catalog_sha256","bytes","sha256","package_id")


def capabilities():
    return dict(shard.capabilities(),protocol=FORMAT,application_id=APPLICATION_ID)


def _proof_payload(receipt,manifest_sha256):
    if receipt.get("protocol")!=FORMAT:raise ValueError("ESC1 protocol mismatch")
    tr._sha(manifest_sha256)
    return dict({k:receipt[k] for k in _RECEIPT},protocol=PROOF_FORMAT,stage_protocol=FORMAT,
                application_id=APPLICATION_ID,user_version=USER_VERSION,page_size=PAGE_SIZE,manifest_sha256=manifest_sha256)


def sign_receipt(receipt,manifest_sha256,key):
    p=_proof_payload(receipt,manifest_sha256)
    return dict(payload=p,hmac_sha256=auth._signature(p,key))


def verify_receipt(receipt,key):
    auth.validate_key(key)
    try:
        proof=receipt["proof"];signature=proof["hmac_sha256"]
        p=_proof_payload(receipt,proof["payload"]["manifest_sha256"])
        if set(proof)!={"payload","hmac_sha256"} or proof["payload"]!=p or not hmac.compare_digest(signature,auth._signature(p,key)):
            raise ValueError("ESC1 receipt authentication failed")
        return p
    except (KeyError,TypeError,AttributeError) as exc:raise ValueError("ESC1 receipt invalid") from exc


def _file_stamp(s):
    return (s.st_dev,s.st_ino,s.st_size,s.st_mtime_ns,s.st_ctime_ns)


def _catalog(doc):
    # Preserve the exact previous source preflight identity. Physical stage
    # protocol and missing-byte elision do not change the verified geometry.
    return shard._catalog_digest(dict(doc,protocol=shard.FORMAT))


def _normalize(doc,known):
    if not isinstance(doc,dict) or not isinstance(doc.get("chapters"),list) or not doc["chapters"]:
        raise tr.TransferError("ESC1 清单无效")
    if doc.get("protocol") not in {FORMAT,shard.FORMAT}:
        raise tr.TransferError("ESC1 清单协议无效")
    if len(doc["chapters"])>shard.MAX_CHAPTERS:raise tr.TransferError("ESC1 章节过多")
    assets={aid:tr._asset_dict(a) for aid,a in doc["assets"].items()}
    packs={pk:tr._pack_dict(p) for pk,p in doc["packs"].items()}
    if not packs or len(packs)>MAX_PACKS or any(k!=v["id"] for k,v in packs.items()) or any(k!=v["id"] for k,v in assets.items()):
        raise tr.TransferError("ESC1 资产/包目录错误")
    chapters=[];selected=[];used_a=set();used_p=set();seen=set();refs=[];chunks_total=0
    for ch in doc["chapters"]:
        chapter=tr._int(ch["chapter"]);digest=ch["chapter_md5"]
        if chapter in seen or not v2._md5(digest):raise tr.TransferError("ESC1 源章节重复或MD5错误")
        seen.add(chapter)
        # The source collector has independently validated original published
        # owner/refs/current chapter contract. Recheck exact recipe and counts,
        # and derive native positional rows without copying source owner paths.
        chunks=[dict(m) for m in ch["chunks"]]
        if not chunks:raise tr.TransferError("ESC1 空分块")
        expected={m["chunk"]:dict(first=m["first"],count=m["count"]) for m in chunks}
        aa,pp=tr._validate_chunks(chunks,assets,packs,chapter,doc["variant"],expected,max_chunks=shard.MAX_CHUNKS)
        if len(expected)!=len(chunks):raise tr.TransferError("ESC1 分块重复")
        used_a.update(aa);used_p.update(pp);chunks_total+=len(chunks)
        for m in chunks:
            refs.extend((chapter,m["chunk"],i,p["asset_id"]) for i,p in enumerate(m["pool"]["parts"]))
        chapters.append(dict(chapter=chapter,chapter_md5=digest,chunks=chunks))
        selected.append(dict(chapter=chapter,md5=digest,chunks=[m["chunk"] for m in chunks]))
    if chunks_total>shard.MAX_CHUNKS or used_a!=set(assets) or used_p!=set(packs):
        raise tr.TransferError("ESC1 目录含无关或缺失资产")
    known=set(known)
    if len(known)>shard.MAX_KNOWN:raise tr.TransferError("ESC1 known目录过大")
    for pk in known:tr._sha(pk)
    missing=set(packs)-known
    full=dict(protocol=shard.FORMAT,book_id=doc["book_id"],book_md5=doc["book_md5"],revision=doc["revision"],
              variant=doc["variant"],chapters=chapters,assets=assets,packs=packs,missing=sorted(missing))
    # Native tables are authoritative for pack/asset metadata; only timeline
    # and source selection remain JSON. Positional refs deliberately duplicate
    # the small ordered recipe to permit a verified SQL-native bulk insert.
    compact={k:v for k,v in full.items() if k not in {"assets","packs"}}
    compact["protocol"]=FORMAT
    raw=tr.dumps(compact)
    if len(raw)>MAX_META:raise tr.TransferError("ESC1 清单超过容量")
    return full,raw,selected,packs,assets,missing,refs


def build_from_doc(doc,destination,*,source_db=None,blobs=None,known=()):
    """Build fresh stage in system TEMP; exactly one source BLOB input.

    source_db: trusted local pool opened mode=ro as origin, native INSERT
    SELECT with precise metadata predicate; no Python result BLOB roundtrip.
    Each actually materialized stage BLOB is SHA checked exactly once before
    the whole-file receipt. blobs: bounded fixture-only map, same verification.
    """
    dest=Path(destination)
    if not dest.resolve().is_relative_to(Path(tempfile.gettempdir()).resolve()):
        raise tr.TransferError("ESC1 实验只允许系统TEMP")
    st=dest.lstat()
    if dest.is_symlink() or not stat.S_ISREG(st.st_mode) or st.st_nlink!=1 or st.st_size!=0:
        raise tr.TransferError("ESC1 目标须为全新专用临时文件")
    if (source_db is None)==(blobs is None):raise tr.TransferError("ESC1 需要且仅可指定一个压缩包来源")
    full,raw,selected,packs,assets,missing,refs=_normalize(doc,known)
    if source_db is not None:
        origin=Path(source_db).resolve(strict=True)
        if not origin.is_file() or origin==dest.resolve():raise tr.TransferError("ESC1 来源路径无效")
    with closing(sqlite3.connect(dest.resolve().as_uri()+"?mode=rw",uri=True,timeout=20)) as db:
        db.execute(f"PRAGMA page_size={PAGE_SIZE}");db.execute(f"PRAGMA application_id={APPLICATION_ID}")
        db.execute(f"PRAGMA user_version={USER_VERSION}");db.execute("PRAGMA trusted_schema=OFF")
        if db.execute("PRAGMA journal_mode=DELETE").fetchone()[0].lower()!="delete":raise tr.TransferError("ESC1 无法创建独立SQLite")
        db.execute("PRAGMA synchronous=OFF");db.execute(f"PRAGMA max_page_count={MAX_BYTES//PAGE_SIZE}")
        for ddl in SCHEMA:db.execute(ddl)
        if source_db is not None:
            db.execute("ATTACH DATABASE ? AS origin",(origin.as_uri()+"?mode=ro",))
        db.create_function("sha256",1,lambda b:hashlib.sha256(b).hexdigest(),deterministic=True)
        try:
            db.executemany("INSERT INTO pack_meta VALUES(?,?,?,?,?,?)",((pk,packs[pk]["rate"],packs[pk]["count"],packs[pk]["format"],packs[pk]["bitrate"],packs[pk]["bytes"]) for pk in sorted(packs)))
            db.executemany("INSERT INTO assets VALUES(?,?,?,?,?,?,?)",(tuple(assets[aid][k] for k in tr._ASSET_FIELDS) for aid in sorted(assets)))
            db.executemany("INSERT INTO refs VALUES(?,?,?,?)",sorted(refs))
            db.execute("INSERT INTO manifest VALUES(?)",(sqlite3.Binary(raw),))
            if source_db is not None:
                db.execute("CREATE TEMP TABLE wanted(id TEXT PRIMARY KEY) WITHOUT ROWID")
                db.executemany("INSERT INTO wanted VALUES(?)",((pk,) for pk in sorted(missing)))
                # Fixed SQL, primary key lookups in trusted origin. The native
                # SELECT copies original BLOBs directly; no Python list of
                # returned BLOBs or duplicate per-pack checksum.
                db.execute("""INSERT INTO main.packs(id,blob,rate,count,format,bitrate,bytes)
                    SELECT p.id,p.blob,p.rate,p.count,p.format,p.bitrate,p.bytes
                    FROM temp.wanted w
                    CROSS JOIN origin.packs p ON p.id=w.id
                    CROSS JOIN main.pack_meta m ON m.id=w.id
                    WHERE p.rate=m.rate AND p.count=m.count AND p.format=m.format
                    AND p.bitrate=m.bitrate AND p.bytes=m.bytes AND length(p.blob)=m.bytes
                    ORDER BY p.id""")
            else:
                for pk in sorted(missing):
                    p=packs[pk]
                    blob=blobs[pk]
                    if not isinstance(blob,bytes) or len(blob)!=p["bytes"]:
                        raise tr.TransferError("ESC1 原始压缩包身份不符")
                    db.execute("INSERT INTO packs VALUES(?,?,?,?,?,?,?)",(pk,blob,p["rate"],p["count"],p["format"],p["bitrate"],p["bytes"]))
            if {r[0] for r in db.execute("SELECT id FROM main.packs")}!=missing:
                raise tr.TransferError("ESC1 来源BLOB缺失/元数据不一致")
            # Verify bytes of the materialized stage, not just the source
            # input. This is the one per-pack SHA proof that the authenticated
            # receiver may reuse after independently validating streamed file SHA.
            if db.execute("SELECT 1 FROM main.packs WHERE length(blob)<>bytes OR sha256(blob)<>id LIMIT 1").fetchone():
                raise tr.TransferError("ESC1 实际分片BLOB SHA不一致")
            db.commit()
            if db.execute("PRAGMA main.quick_check").fetchall()!=[("ok",)]:
                raise tr.TransferError("ESC1 结构校验失败")
        except BaseException:
            db.rollback();raise
    if any(Path(str(dest)+x).exists() for x in ("-wal","-shm","-journal")):
        raise tr.TransferError("ESC1 存在SQLite旁路文件")
    before=_file_stamp(dest.lstat())
    if not 0<before[2]<=MAX_BYTES:raise tr.TransferError("ESC1 文件大小超限")
    h=hashlib.sha256()
    with dest.open("rb") as f:
        for b in iter(lambda:f.read(v2.STREAM_BYTES),b""):h.update(b)
    if _file_stamp(dest.lstat())!=before:raise tr.TransferError("ESC1 文件在摘要时变化")
    return dict(protocol=FORMAT,book_id=full["book_id"],book_md5=full["book_md5"],revision=full["revision"],variant=full["variant"],
        selected=selected,pack_ids=sorted(packs),missing=sorted(missing),catalog_sha256=_catalog(full),
        bytes=before[2],sha256=h.hexdigest(),manifest_sha256=tr.digest(raw),_private_file_stamp=before)


def describe_catalog(lib,book_id,payload):
    return dict(shard.describe_catalog(lib,book_id,payload),protocol=FORMAT)


def _collect(lib,book_id,payload):
    from . import pool_corpus
    voice,md5,revision,chapters,known=shard._request(payload)
    source=pool_corpus.root()/"pool.sqlite3"
    doc=dict(protocol=shard.FORMAT,book_id=book_id,book_md5=md5,variant=voice,revision=revision,chapters=[],assets={},packs={},missing=[])
    with lib._POOL_AUDIO_READ_LOCK:
        _,rev=v2._source(lib,book_id,voice,md5,revision);doc["revision"]=rev
    for ci,digest,ids in chapters:
        with lib._POOL_AUDIO_READ_LOCK:
            meta,_=v2._source(lib,book_id,voice,md5,rev)
            cm=(meta.get("chapters") or {}).get(str(ci)) or {}
            if cm.get("md5")!=digest or not cm.get("sentences"):raise tr.TransferError("源分句版本变化")
            candidates={i:(m,f,n) for i,m,f,n in lib._chunk_candidates(cm,lib._read_summary(book_id,voice,ci))}
            chunks=[]
            with shard._source_snapshot(lib,source) as db:
                for i in ids:
                    if i not in candidates:raise tr.TransferError("源未发布块")
                    m,f,n=candidates[i]
                    public,aa,pp=shard._chunk(lib,db,book_id,voice,ci,cm,i,m,f,n,doc["assets"],doc["packs"])
                    chunks.append(public);doc["assets"].update(aa);doc["packs"].update(pp)
            doc["chapters"].append(dict(chapter=ci,chapter_md5=digest,chunks=chunks))
    with lib._POOL_AUDIO_READ_LOCK:v2._source(lib,book_id,voice,md5,rev)
    if payload.get("catalog_sha256")!=_catalog(doc):
        raise tr.TransferError("ESC1 已发布源目录变化，必须重新核验")
    return doc,source,known


def export_file(lib,book_id,payload,destination):
    # Catalog preflight returns exact selected order and bounds; source stage
    # construction verifies its digest and does not build an ESB1 ZIP/file.
    book_id=lib.validate_id(book_id)
    if not payload.get("catalog_sha256"):
        catalog=describe_catalog(lib,book_id,payload)
        payload=dict(payload,chapters=catalog["selected"],catalog_sha256=catalog["catalog_sha256"])
    doc,source,known=_collect(lib,book_id,payload)
    if hasattr(lib,"shard_packs"):
        result=build_from_doc(doc,destination,blobs=lib.shard_packs(set(doc["packs"])-known),known=known)
    else:
        result=build_from_doc(doc,destination,source_db=source,known=known)
    with lib._POOL_AUDIO_READ_LOCK:v2._source(lib,book_id,doc["variant"],doc["book_md5"],doc["revision"])
    return result


class StageStore(v2.PackageStore):
    """Isolated HTTP lease source; intentionally not mounted in production."""
    def __init__(self,*,proof_key=None,slots=shard.MAX_PACKAGES,ttl=shard.TTL,clock=v2.time.monotonic):
        super().__init__(slots=slots,ttl=ttl,clock=clock)
        if proof_key is not None:auth.validate_key(proof_key)
        self._proof_key=proof_key

    def prepare(self,lib,b,payload):
        shard._request(payload)
        with self.lock:
            self._reap_locked()
            if self.building+len(self.packages)>=self.slots:raise v2.PackageBusy("ESC1 暂存已满")
            if shutil.disk_usage(tempfile.gettempdir()).free<self.slots*MAX_BYTES+256*1024*1024:
                raise v2.PackageBusy("ESC1 暂存磁盘空间不足")
            self.building+=1
        path=None;file=None
        try:
            fd,name=tempfile.mkstemp(prefix="ebook-stage-esc1-",suffix=".sqlite3");os.close(fd);path=Path(name)
            receipt=export_file(lib,b,payload,path)
            file=shard._open_immutable(path,receipt.pop("_private_file_stamp"));path=None
            token=secrets.token_urlsafe(32)
            receipt.update(package_id=token,expires_in=self.ttl)
            if self._proof_key is not None:receipt["proof"]=sign_receipt(receipt,receipt["manifest_sha256"],self._proof_key)
            with self.lock:
                self.packages[token]=v2._Package(token,file,dict(receipt),self.clock()+self.ttl)
                file=None;self._schedule_locked()
            return receipt
        finally:
            try:
                if file:file.close()
                if path:path.unlink(missing_ok=True)
            finally:
                with self.lock:self.building-=1

"""Explicit capability-unsupported v1 wire fallback into the same mount store.

The remote ZIP is already exact compressed audio, NOT decoded or re-encoded.
Only a locally generated immutable ESB1 SQLite file contains the missing
packs. Receiver performs the usual full strict validation (no source HMAC).
Default legacy mode still uses its existing original central writer.
"""
from __future__ import annotations
from contextlib import closing
import hashlib
import os
from pathlib import Path
import sqlite3
import tempfile
from synthesis.src.novel_tts.services import corpus_transfer as tr,corpus_shard_v1 as shard


def receive_v1(lib,base,source,voice,plan,ids):
    from urllib.parse import quote,urlencode
    query=urlencode(dict(voice=voice,chunks=",".join(map(str,ids)),md5=plan.md5))
    path=f"/api/v1/reader/books/{quote(source['book_id'],safe='')}/chapters/{plan.remote}/pool-transfer?{query}"
    data,_headers=lib._tts_get_bytes(base,path,timeout=120,limit=tr.MAX_BUNDLE)
    expected={i:plan.candidates[i] for i in ids}
    chunks,assets,packs,blobs=tr._load_bundle(data,source["book_id"],plan.remote,plan.md5,voice,expected)
    if {m["chunk"] for m in chunks}!=set(ids):raise tr.TransferError("旧源返回分块不完整")
    doc=dict(protocol=shard.FORMAT,book_id=source["book_id"],book_md5=source["book_md5"],
             revision=source["revision"],variant=voice,chapters=[dict(chapter=plan.remote,
             chapter_md5=plan.md5,chunks=chunks)],assets=assets,packs=packs,missing=[])
    return doc,blobs,len(data)


def adopt_local(store,reservation,doc,blobs,allowed):
    """Build only the exact missing compressed packs in a private temp file."""
    if not allowed():return None
    missing=set(reservation.missing)
    if not missing<=blobs.keys():raise tr.TransferError("旧源缺失预约压缩包")
    doc=dict(doc,missing=sorted(missing));raw=tr.dumps(doc)
    if len(raw)>shard.MAX_META or len(doc["packs"])>shard.MAX_PACKS:raise tr.TransferError("旧源清单容量超限")
    fd,name=tempfile.mkstemp(prefix=".incoming-esb1-legacy-",suffix=".sqlite3",dir=store.spool_dir)
    os.close(fd);path=Path(name)
    try:
        with closing(sqlite3.connect(path)) as db:
            db.execute(f"PRAGMA page_size={shard.PAGE_SIZE}")
            db.execute(f"PRAGMA application_id={shard.APPLICATION_ID}")
            db.execute(f"PRAGMA user_version={shard.USER_VERSION}")
            db.execute("PRAGMA journal_mode=DELETE");db.execute("PRAGMA synchronous=OFF")
            db.execute(f"PRAGMA max_page_count={shard.MAX_BYTES//shard.PAGE_SIZE}")
            db.execute(shard.DDL_PACKS);db.execute(shard.DDL_MANIFEST)
            for pk in sorted(missing):
                if not allowed():return None
                p=doc["packs"][pk];b=blobs[pk]
                if len(b)!=p["bytes"] or tr.digest(b)!=pk:raise tr.TransferError("旧源压缩包SHA变化")
                db.execute("INSERT INTO packs VALUES(?,?,?,?,?,?,?)",(pk,b,p["rate"],p["count"],p["format"],p["bitrate"],p["bytes"]))
            db.execute("INSERT INTO manifest VALUES(?)",(sqlite3.Binary(raw),));db.commit()
        if any(Path(str(path)+x).exists() for x in ("-wal","-shm","-journal")):raise tr.TransferError("本机分片未完整关闭")
        h=hashlib.sha256()
        with path.open("r+b") as stream:
            size=os.fstat(stream.fileno()).st_size
            if not 0<size<=shard.MAX_BYTES:raise tr.TransferError("旧源本机分片大小超限")
            for block in iter(lambda:stream.read(1024*1024),b""):
                if not allowed():return None
                h.update(block)
            os.fsync(stream.fileno())
        if not allowed():return None
        return store.adopt(reservation,path,h.hexdigest(),size,allowed=allowed)
    finally:path.unlink(missing_ok=True)

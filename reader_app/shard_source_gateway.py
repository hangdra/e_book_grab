"""Opt-in read-only Reader-to-Reader corpus source on the unified listener.

Only invoked without a local synthesis worker; the worker's current v1/v2
routes and all synthesis mutations are never intercepted. Source capability
does not mean every local old recording supports direct compressed transfer.
"""
from __future__ import annotations
import hashlib
import io
import json
import os
from pathlib import Path
import re
import threading
from urllib.parse import parse_qs,urlsplit
from collections import OrderedDict
from .manage_catalog import reader_row
import zipfile
from .shard_reader_source import ReaderSource
from synthesis.src.novel_tts.services import corpus_shard_v1 as shard,corpus_shard_proof,corpus_transfer as tr,corpus_transfer_v2 as v2

_STORE=None;_LOCK=threading.RLock();_MATRIX_CACHE=OrderedDict()
_BOOK=re.compile(r"/api/v1/reader/books/(bk_[0-9a-f]{32})(?:/(.*))?")


def enabled(server):
    # Mac Reader-only source is a read-only complement to the worker.
    return os.getenv("EBOOK_POOL_SHARD_SOURCE","0").strip()=="1" and server.local_speech.proxy_target() is None


def _store():
    global _STORE
    with _LOCK:
        if _STORE is None:_STORE=shard.ShardStore(proof_key=corpus_shard_proof.source_key())
        return _STORE


def _source(server,b):
    return ReaderSource(server.library,b)


def _body(handler):
    raw=handler.headers.get("Content-Length") or ""
    if handler.headers.get("Transfer-Encoding") or not raw.isdecimal() or len(raw)>9 or int(raw)>shard.MAX_REQUEST_BYTES:
        handler.close_connection=True
        raise tr.TransferError("SQLite 分片选择请求过大或长度无效")
    return handler._read_json(max_bytes=shard.MAX_REQUEST_BYTES)


def _v1(source,ci,voice,md5,ids):
    if (not ids or len(ids)>tr.MAX_CHUNKS or len(ids)!=len(set(ids)) or any(type(i) is not int or i<0 for i in ids)):
        raise tr.TransferError("旧客户端块选择无效")
    cm=source.chapters.get(str(ci))
    if not cm or md5!=cm["md5"]:raise tr.TransferError("源章节分句合同不同")
    with source._POOL_AUDIO_READ_LOCK:
        source._read_book(source.book_id)
        candidates={i:(row,f,n) for i,row,f,n in source._chunk_candidates(cm,source._read_summary(source.book_id,voice,ci))}
        chunks=[];assets={};packs={}
        for i in ids:
            if i not in candidates:raise tr.TransferError("选中的源块未发布")
            row,f,n=candidates[i]
            m,aa,pp=source.shard_chunk(source.book_id,voice,ci,cm,i,row,f,n,assets,packs)
            chunks.append(m);assets.update(aa);packs.update(pp)
        manifest=dict(protocol=tr.FORMAT,book_id=source.book_id,chapter=ci,chapter_md5=md5,
                      variant=voice,chunks=chunks,assets=assets,packs=packs)
        raw=tr.dumps(manifest)
        if len(raw)>tr.MAX_META or len(raw)+sum(p["bytes"] for p in packs.values())>tr.MAX_BUNDLE:
            raise tr.TransferError("旧客户端压缩包容量超限")
        out=io.BytesIO()
        with zipfile.ZipFile(out,"w",compression=zipfile.ZIP_STORED) as z:
            z.writestr(v2._zip_info("manifest.json"),raw)
            raw_packs=source.shard_packs(packs)
            for pk in sorted(packs):
                blob=raw_packs[pk]
                if len(blob)!=packs[pk]["bytes"] or tr.digest(blob)!=pk:raise tr.TransferError("源压缩包摘要变化")
                z.writestr(v2._zip_info("packs/"+pk+".bin"),blob)
        source._read_book(source.book_id)
    data=out.getvalue()
    if len(data)>tr.MAX_BUNDLE:raise tr.TransferError("旧客户端压缩包容量超限")
    return data


def _voices(source):
    return [dict(variant_id=k,voice_id=v["index"].get("voice_id") or k,
                 voice_name=v["index"].get("voice_name") or k,name=v["index"].get("voice_name") or k,
                 default=i==0,speed=1.0,stats_known=False) for i,(k,v) in enumerate(source.voices.items())]


def _matrix(source,*,directory_only=False):
    key=None
    if not directory_only:
        key=(str(source.service.db.path),source.book_id,source.coverage_stamp())
        with _LOCK:
            cached=_MATRIX_CACHE.get(key)
            if cached is not None:_MATRIX_CACHE.move_to_end(key);return cached
    result=source.chapter_directory();result["default_variant"]=next(iter(source.voices))
    rows=result["chapters"];voices=_voices(source)
    if not directory_only:
        for v in voices:
            cells={}
            for row in rows:
                ci=row["index"]
                d=source.chapter_detail(ci,v["variant_id"])
                cells[str(ci)]={k:d[k] for k in ("chunks_done","chunks_total","ready")}
                cells[str(ci)].update(duration_ms=sum(c["duration_ms"] for c in d["chunks"] if c["ready"]),
                                      bytes=sum(c["bytes"] for c in d["chunks"] if c["ready"]))
            v.update(chapters=cells,stats_known=True,total_chapters=len(rows),
                     done_chapters=sum(c["ready"] for c in cells.values()),
                     chunks_done=sum(c["chunks_done"] for c in cells.values()),
                     chunks_total=sum(c["chunks_total"] for c in cells.values()),
                     bytes=sum(c["bytes"] for c in cells.values()),
                     duration_ms=sum(c["duration_ms"] for c in cells.values()))
    result.update(voices=voices,file_md5=source.head.get("file_md5"),text_md5=source.head.get("text_md5"),
                  directory_only=directory_only,active_job=False,reader_source_only=True,
                  total_chapters=len(rows))
    if key is not None:
        if key[-1]!=source.coverage_stamp():raise tr.TransferError("源语料统计期间变化")
        with _LOCK:
            _MATRIX_CACHE[key]=result
            while len(_MATRIX_CACHE)>4:_MATRIX_CACHE.popitem(last=False)
    return result


def _lookup(source):
    m=_matrix(source);voices=m["voices"]
    book=dict(book_id=source.book_id,name=source.head["name"],md5=source.head["book_md5"],
              book_md5=source.head["book_md5"],file_md5=source.head.get("file_md5"),text_md5=source.head.get("text_md5"),
              total_chapters=len(m["chapters"]),variants=len(voices),bytes=sum(v["bytes"] for v in voices))
    rows=[]
    for ch in m["chapters"]:
        cells=[]
        for v in voices:
            c=v["chapters"].get(str(ch["index"]))
            if c and c["chunks_done"]:
                cells.append(dict(c,variant_id=v["variant_id"],voice_id=v["voice_id"],voice_name=v["voice_name"],book_id=source.book_id))
        rows.append(dict(ch,voices=cells))
    return dict(query=dict(md5=source.head["book_md5"],matched_by=["book_md5"]),book=book,books=[book],
                voices=voices,chapters=rows,total_chapters=len(rows))


def catalog_overlay(server,data):
    """Directory only: advertise exact registered source index, never fake ready.

    No full source snapshot or chapter/pack scan happens at catalog listing.
    Per-book source adapter independently checks the chosen voice/geometry.
    """
    if not enabled(server):return data
    for row in data.get("books",[]):
        if not row.get("complete"):continue
        try:
            book=reader_row(server.library,row["work_id"])[0]
            root=server.library.resolve_audio(book)
            if root is None or not root.is_dir() or not root.resolve().is_relative_to(Path(server.library.dir).resolve()):continue
            for fp in server.library._corpus_index_paths(root):
                if fp.is_symlink() or not fp.resolve().is_relative_to(root.resolve()):continue
                idx=json.loads(fp.read_bytes())
                if (idx.get("book_id"),idx.get("book_md5"))==(row["book_id"],row["book_md5"]) and idx.get("chapters") and idx.get("variant_id"):
                    row.update(registered=True,reader_source_only=True,ready=None);break
        except (OSError,ValueError,KeyError,TypeError):continue
    return data


def dispatch(handler,path):
    server=handler.server
    if not enabled(server):return False
    method=handler.command;q=parse_qs(urlsplit(handler.path).query)
    arg=lambda k,d="":q.get(k,[d])[0]
    try:
        if method=="GET" and path=="/api/v1/reader/pool-shard-v1/capabilities":
            handler._send_json(200,shard.capabilities());return True
        if method=="GET" and path=="/api/v1/reader/pool-transfer-v2/capabilities":
            handler._send_json(404,{"detail":"本机阅读源不提供v2大包"});return True
        md5=re.fullmatch(r"/api/v1/reader/by-md5/([0-9a-f]{32})",path)
        if method=="GET" and md5:
            hits=[r for r in server.service.canonical_list() if r.get("book_md5")==md5[1] and (not arg("book_id") or r.get("book_id")==arg("book_id"))]
            if len(hits)!=1:
                handler._send_json(404,{"detail":f"没有匹配这个 md5 的电子书: {md5[1]}"});return True
            try:value=_lookup(_source(server,hits[0]["book_id"]))
            except FileNotFoundError:
                handler._send_json(404,{"detail":f"没有匹配这个 md5 的电子书: {md5[1]}"});return True
            handler._send_json(200,value);return True
        if method=="POST" and path=="/api/v1/reader/by-chapter-md5":
            payload=_body(handler);wanted=payload.get("md5s")
            if not isinstance(wanted,list) or not 0<len(wanted)<=2000 or any(not isinstance(x,str) or not re.fullmatch(r"[0-9a-f]{32}",x) for x in wanted):
                raise tr.TransferError("章节MD5选择无效")
            wanted=list(dict.fromkeys(wanted));want=set(wanted);grouped={}
            rows=[r for r in server.service.canonical_list() if r.get("complete") and r.get("book_id")
                  and (not payload.get("book_id") or r["book_id"]==payload["book_id"])]
            for row in rows:
                try:source=_source(server,row["book_id"])
                except FileNotFoundError:continue
                for ci,cm in source.chapters.items():
                    if cm["md5"] not in want:continue
                    cells=[]
                    for v in _voices(source):
                        d=source.chapter_detail(int(ci),v["variant_id"])
                        if not d["chunks_done"]:continue
                        cells.append(dict(book_id=source.book_id,variant_id=v["variant_id"],voice_name=v["voice_name"],voice_id=v["voice_id"],
                            chunks_done=d["chunks_done"],chunks_total=d["chunks_total"],ready=d["ready"],
                            bytes=sum(c["bytes"] for c in d["chunks"] if c["ready"]),
                            duration_ms=sum(c["duration_ms"] for c in d["chunks"] if c["ready"])))
                    if cells:grouped.setdefault(cm["md5"],[]).append(dict(book_id=source.book_id,name=source.head["name"],
                        book_md5=source.head["book_md5"],chapter_index=int(ci),title=cm["title"],md5=cm["md5"],
                        chars=cm["chars"],sentences=len(cm["sentences"]),voices=cells))
            hits=[r for md5 in wanted for r in grouped.get(md5,[])]
            handler._send_json(200,dict(query=dict(md5s=wanted,book_id=payload.get("book_id") or ""),requested=len(wanted),
                matched=len(grouped),count=len(hits),hits=hits,by_md5=grouped,missing=[x for x in wanted if x not in grouped]));return True
        match=_BOOK.fullmatch(path)
        if not match:return False
        b,tail=match.groups()
        lease_match=re.fullmatch(r"pool-shard-v1/([A-Za-z0-9_-]{43})",tail or "")
        if lease_match and method in {"GET","DELETE"}:
            token=lease_match[1]
            if method=="DELETE":handler._send_json(200,_store().release(b,token));return True
            lease=_store().lease(b,token,handler.headers.get("Range"),handler.headers.get("If-Range"))
            try:
                handler.send_response(lease.status)
                for k,v in lease.headers.items():handler.send_header(k,v)
                handler.send_header("X-Pool-Shard-SHA256",lease.headers["X-Pool-Package-SHA256"])
                handler.send_header("Content-Type","application/vnd.sqlite3");handler.end_headers()
                for block in lease.chunks():handler.wfile.write(block)
            except (BrokenPipeError,ConnectionResetError):handler.close_connection=True
            finally:lease.close()
            return True
        if method=="POST" and tail in {"pool-shard-v1","pool-shard-v1/catalog","pool-shard-v1/chapters"}:
            payload=_body(handler);source=_source(server,b)
            fn={"pool-shard-v1":_store().prepare,"pool-shard-v1/catalog":shard.describe_catalog,
                "pool-shard-v1/chapters":shard.describe}[tail]
            handler._send_json(200,fn(source,b,payload));return True
        if method!="GET":return False
        chapter=re.fullmatch(r"chapters/(\d+)(/pool-transfer)?",tail or "")
        if chapter:
            source=_source(server,b);ci=int(chapter[1]);voice=arg("voice") or next(iter(source.voices))
            if chapter[2]:
                ids=[int(i) for i in arg("chunks").split(",")]
                handler._send_bytes(_v1(source,ci,voice,arg("md5"),ids),content_type="application/zip")
            else:handler._send_json(200,source.chapter_detail(ci,voice))
            return True
        if tail not in (None,"chapters","voices","corpus","status","split-contract","job"):return False
        source=_source(server,b)
        if tail=="chapters":result=source.chapter_directory()
        elif tail=="voices":result=dict(book_id=b,default=next(iter(source.voices)),voices=_voices(source),count=len(source.voices))
        elif tail=="job":result=dict(status="idle",book_id=b)
        elif tail=="split-contract":
            result=dict(version=1,id_version=2,book_id=b,book_md5=source.head["book_md5"],book_id_contract=source.head["book_id_contract"],
                source_sha256=hashlib.sha256(source.snap["text"].encode()).hexdigest(),revision=source.head["revision"],
                work_id=source.head["work_id"],chapters=[{k:c[k] for k in ("index","title","sentences","md5")} for c in source.chapters.values()])
        elif tail=="status":
            voice=arg("voice") or next(iter(source.voices));m=_matrix(source);v=next((v for v in m["voices"] if v["variant_id"]==voice),None)
            if not v:raise FileNotFoundError("音色不存在")
            result=dict(m,variant_id=voice,chapters=[dict(c,**v["chapters"][str(c["index"])]) for c in m["chapters"]])
        else:result=_matrix(source,directory_only=arg("directory_only").lower() in ("1","true"))
        handler._send_json(200,result);return True
    except v2.BadRange as exc:
        handler.send_response(416);handler.send_header("Content-Range",f"bytes */{exc.size}");handler.send_header("Content-Length","0");handler.end_headers()
    except v2.PackageExpired as exc:handler._send_json(410,dict(detail=str(exc)))
    except v2.PackageMissing as exc:handler._send_json(404,dict(detail=str(exc)))
    except v2.PackageBusy as exc:handler._send_json(503,dict(detail=str(exc)))
    except FileNotFoundError as exc:handler._send_json(404,dict(detail=str(exc)))
    except (BrokenPipeError,ConnectionResetError):handler.close_connection=True
    except (ValueError,TypeError,KeyError,OSError) as exc:handler._send_json(409,dict(detail=str(exc)))
    return True

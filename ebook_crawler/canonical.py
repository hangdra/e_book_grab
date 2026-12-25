"""Canonical local book identity, import and revision editing.

Authoritative body: crawler chapter_contents.content. Simplified text is a
derivative export only. All current identities are derived from canonical
rendering and the reader/TTS shared identity algorithm.
"""
from __future__ import annotations

import base64
import hashlib
import re
import uuid
from .book_text import render_book_text
from .database import now_utc, now_utc_precise
from .errors import ApiError
from reader_app import bookid
from synthesis.src.novel_tts.services import identity

ALGORITHM = "book-id-v2:"+identity.splitter_signature()


def _identity(text):
    parsed = bookid.parse_book(text)
    digest = bookid.book_md5_for("", parsed["chapters"])
    revision = hashlib.sha256((ALGORITHM+"\0"+text).encode("utf-8")).hexdigest()
    return digest, revision, parsed


def _complete(book):
    return bool(book["total_chapters"] and book["total_chapters"] == book["crawled_chapters"])


def _snapshot(service, key, conn, *, body=True):
    row = conn.execute("SELECT * FROM books WHERE id=?", (key,)).fetchone()
    if row is None:
        raise ApiError("书籍不存在",404)
    book = dict(row)
    ready = _complete(book)
    cached = conn.execute("SELECT * FROM canonical_identity WHERE work_id=? AND algorithm=?", (key,ALGORITHM)).fetchone()
    parsed = text = identity_summary = None
    file_md5 = text_md5 = size = None
    if body or (ready and cached is None):
        rows = service.db.get_all_chapters(key, connection=conn)
        text = render_book_text(book, rows)
        payload=text.encode("utf-8")
        file_md5=hashlib.md5(payload).hexdigest()
        text_md5=bookid.text_md5(text)
        size=len(payload)
        revision=hashlib.sha256((ALGORITHM+"\0"+text).encode("utf-8")).hexdigest()
        revision=hashlib.sha256((revision+"\0"+book["title"]).encode("utf-8")).hexdigest()
        if body:
            full=bookid.parse_book_identity(text,file_md5)
            identity_summary=full["summary"]
            digest=identity_summary["book_md5"]
            parsed=full["parsed"]
        else:
            parsed=bookid.parse_book(text)
            digest=bookid.book_md5_for("",parsed["chapters"])
        if ready and cached is None:
            conn.execute("INSERT OR REPLACE INTO canonical_identity VALUES(?,?,?,?,?,?,?)",(key,digest,revision,file_md5,text_md5,size,ALGORITHM))
    elif cached is not None:
        digest,revision = cached["book_md5"],cached["revision"]
        file_md5,text_md5,size=cached["file_md5"],cached["text_md5"],cached["size"]
    else:
        digest=revision=None
    # An incomplete source can be previewed but not registered or merged.
    if not ready:
        digest=None
        if not body:
            revision=None
    content_id = bookid.book_id_from_md5(digest) if digest else None
    out = dict(id=key,work_id=key,canonical_row_id=key,book_id=content_id,tts_book_id=content_id,
               book_md5=digest,id_version=2,splitter_signature=identity.splitter_signature(),revision=revision,revision_ns=int(revision[:13],16) if revision else 0,
               file_md5=file_md5,text_md5=text_md5,size=size,title=book["title"],name=book["title"],
               author=book["author"] or "",status=book["status"],ready=ready,complete=ready,
               source_url=book["source_url"],total_chapters=book["total_chapters"],
               crawled_chapters=book["crawled_chapters"])
    out["sources"] = [r[0] for r in conn.execute("SELECT DISTINCT source FROM canonical_aliases WHERE work_id=? ORDER BY source",(key,))]
    if body:
        out.update(text=text,chapters=parsed["chapters"],volumes=parsed["volumes"],parsed=parsed,identity=identity_summary)
    return out


def summary(service, key):
    # Fast path for dashboard polling: use a consistent read transaction.
    # Only cache misses need a writer lock and text hashing.
    with service.db._connection() as conn:
        conn.execute("BEGIN")
        book=conn.execute("SELECT total_chapters,crawled_chapters FROM books WHERE id=?",(key,)).fetchone()
        if book is None:
            raise ApiError("书籍不存在",404)
        if not _complete(book) or conn.execute("SELECT 1 FROM canonical_identity WHERE work_id=? AND algorithm=?",(key,ALGORITHM)).fetchone():
            return _snapshot(service,key,conn,body=False)
    with service.db._connection() as conn:
        conn.execute("BEGIN IMMEDIATE")
        return _snapshot(service,key,conn,body=False)


def list_books(service):
    with service._state_lock:
        return [summary(service,b["id"]) for b in service.db.list_books()]


def resolve(service, reference):
    if not isinstance(reference,str) or not reference:
        raise ApiError("书籍ID无效",400)
    if service.db.get_book(reference):
        return reference
    with service.db._connection() as conn:
        row=conn.execute("SELECT work_id FROM canonical_aliases WHERE alias=?",(reference,)).fetchone()
        if row:
            return row["work_id"]
    if re.fullmatch(r"bk_[0-9a-f]{32}",reference):
        matches=[b["work_id"] for b in list_books(service) if b["complete"] and (b["book_id"]==reference or "bk_"+b["book_md5"]==reference)]
        if len(matches)==1:
            return matches[0]
        if matches:
            raise ApiError("当前内容ID匹配多个旧书目，请先核对稳定书籍ID",409)
    raise ApiError("书籍不存在",404)


def snapshot(service, reference):
    with service._state_lock:
        key=resolve(service,reference)
        with service.db._connection() as conn:
            conn.execute("BEGIN IMMEDIATE")
            return _snapshot(service,key,conn)


def bind_alias(service, alias, reference, source="reader"):
    if not isinstance(alias,str) or not alias or len(alias)>1000 or not isinstance(source,str) or not source:
        raise ApiError("书籍别名无效",400)
    with service._state_lock:
        key=resolve(service,reference)
        with service.db._connection() as conn:
            conn.execute("BEGIN IMMEDIATE")
            old=conn.execute("SELECT work_id FROM canonical_aliases WHERE alias=?",(alias,)).fetchone()
            if old and old["work_id"]!=key:
                raise ApiError("该旧书ID已关联到另一书目，不自动覆盖",409)
            conn.execute("INSERT OR IGNORE INTO canonical_aliases VALUES(?,?,?)",(alias,key,source))
        return key


def _annotate(service,key,alias,source):
    bind_alias(service,"source:"+source+":"+key,key,source)
    if alias:
        bind_alias(service,alias,key,source)


def _find(service, digest):
    matches=[b for b in list_books(service) if b["complete"] and b["book_md5"]==digest]
    if matches:
        # Existing workbench duplicates are not destroyed. Deterministic selection
        # prioritizes a crawler origin and leaves old work IDs available.
        matches.sort(key=lambda b:(str(b["source_url"]).startswith("upload://"),b["work_id"]))
        return matches[0]["work_id"]
    return None


def _rows(parsed, source_url):
    result=[]
    active_vol=None
    for ch in parsed["chapters"]:
        vol=ch.get("vol",-1)
        if vol>=0 and vol!=active_vol:
            volume=parsed["volumes"][vol]
            idx=len(result)+1
            result.append(dict(idx=idx,kind="volume",title=volume["title"],url=f"{source_url}/chapters/{idx}",content="",crawled_at=now_utc(),word_count=0))
        active_vol=vol
        idx=len(result)+1
        body=ch["text"].strip()
        result.append(dict(idx=idx,kind="chapter",title=ch["title"],url=f"{source_url}/chapters/{idx}",content=body,crawled_at=now_utc(),word_count=len(re.sub(r"\s","",body))))
    return result


def import_book(service, text, title, *, source="reader", alias=None, author=""):
    if not isinstance(text,str) or not text.strip() or len(text.encode("utf-8"))>50*1024*1024:
        raise ApiError("请输入非空电子书且不超过50MB",400)
    if source not in {"reader","local","batch","ip","sync","migration","crawler","remote","tts","legacy"}:
        raise ApiError("书籍来源无效",400)
    title=service._clean_upload_field(title,"书名") or "未命名书籍"
    author=service._clean_upload_field(author,"作者")
    text=text.replace("\r\n","\n").replace("\r","\n")
    digest,_,parsed=_identity(text)
    with service._state_lock:
        if alias:
            with service.db._connection() as conn:
                old=conn.execute("SELECT work_id FROM canonical_aliases WHERE alias=?",(alias,)).fetchone()
            if old:
                old_snapshot=snapshot(service,old["work_id"])
                if (old_snapshot["book_md5"]!=digest
                    or [c["title"] for c in old_snapshot["chapters"]] != [c["title"] for c in parsed["chapters"]]
                    or [v["title"] for v in old_snapshot["volumes"]] != [v["title"] for v in parsed["volumes"]]):
                    raise ApiError("该书籍已有不同本地修订，请检查冲突后再同步",409)
                return dict(old_snapshot,reused=True)
        key=_find(service,digest)
        if key:
            saved=snapshot(service,key)
            if source in {"sync","migration","legacy"}:
                existing=saved["parsed"]
                if ([c["title"] for c in existing["chapters"]] != [c["title"] for c in parsed["chapters"]]
                    or [v["title"] for v in existing["volumes"]] != [v["title"] for v in parsed["volumes"]]):
                    raise ApiError("同正文MD5但章节标题/卷名不同，保留原版本，需人工确认关联",409)
            _annotate(service,key,alias,source)
            return dict(saved,reused=True)
        if source not in {"sync","migration","legacy"}:
            # Regular uploads use workbench preprocessing. Its deduplication
            # runs after the canonical clean pipeline.
            saved=service.import_txt_book("book.txt",base64.b64encode(text.encode()).decode(),
                                         title=title,author=author,upload_source="ip" if source in {"batch","ip","tts"} else "local")
            key=saved["book"]["id"]
            _annotate(service,key,alias,source)
            return dict(snapshot(service,key),reused=bool(saved.get("reused")))
        # An already processed or migration document must not run cleanup again.
        key=uuid.uuid4().hex
        url="upload://"+key
        rows=_rows(parsed,url)
        rendered=render_book_text({},rows)
        check,_,rendered_parsed= _identity(rendered)
        if check!=digest or [c["title"] for c in rendered_parsed["chapters"]] != [c["title"] for c in parsed["chapters"]]:
            raise ApiError("正文无法无损迁移到工作台规范章节，请保留原版并检查拆章",409)
        service.db.create_book(book_id=key,source_url=url,directory_url=url,title=title,author=author,
                               status="completed",chapters=rows,complete_snapshot=True)
        _annotate(service,key,alias,source)
        return dict(snapshot(service,key),reused=False)


def commit(service, reference, expected_revision, text):
    if not isinstance(text,str) or not text.strip() or len(text.encode("utf-8"))>50*1024*1024:
        raise ApiError("正文不能为空或超过50MB",400)
    with service._state_lock:
        key=resolve(service,reference)
        current=snapshot(service,key)
        if current["revision"]!=expected_revision:
            raise ApiError("书籍已更新，请重新加载后再修改",409)
        if not current["complete"] or service.db.active_tasks_for_book(key):
            raise ApiError("请先补齐章节，并等待当前任务结束",409)
        _,_,parsed=_identity(text)
        old_ch=current["chapters"]; new_ch=parsed["chapters"]
        old_vol=current["volumes"]; new_vol=parsed["volumes"]
        if len(old_ch)!=len(new_ch) or len(old_vol)!=len(new_vol) or [c["vol"] for c in old_ch]!=[c["vol"] for c in new_ch]:
            raise ApiError("本次正文编辑改变了章节边界，请使用工作台章节管理",409)
        # Keep stable chapter and volume rows (bookmarks, crawled URLs, script
        # records and source metadata). Only actual body/title edits are applied.
        if current["text"]==text:
            return current
        with service.db._connection() as conn:
            conn.execute("BEGIN IMMEDIATE")
            fresh=_snapshot(service,key,conn)
            if fresh["revision"]!=expected_revision:
                raise ApiError("书籍已更新，请重新加载后再修改",409)
            rows=service.db.get_all_chapters(key,connection=conn)
            db_ch=[r for r in rows if r["kind"]=="chapter"]
            db_vol=[r for r in rows if r["kind"]=="volume"]
            if len(db_ch)!=len(new_ch):
                raise ApiError("旧章节结构不一致，请在工作台校正",409)
            if any(not ch["text"].strip() for ch in new_ch):
                raise ApiError("不能清空整章正文",400)
            ts=now_utc_precise()
            for row,old,new in zip(db_ch,old_ch,new_ch):
                if old["title"]!=new["title"]:
                    conn.execute("UPDATE chapters SET title=?,title_updated_at=? WHERE id=?",(new["title"],ts,row["id"]))
                if old["text"]!=new["text"]:
                    body=new["text"].strip()
                    conn.execute("UPDATE chapters SET word_count=?,content_updated_at=? WHERE id=?",(len(re.sub(r"\s","",body)),ts,row["id"]))
                    conn.execute("UPDATE chapter_contents SET content=?,simplified=NULL,simplified_at=NULL WHERE chapter_id=?",(body,row["id"]))
            if any(a["title"]!=b["title"] for a,b in zip(old_vol,new_vol)):
                if len(db_vol)!=len(new_vol) or any(a["title"]!=b["title"] for a,b in zip(db_vol,old_vol)):
                    raise ApiError("旧卷结构不一致，请在工作台校正",409)
                for row,old,new in zip(db_vol,old_vol,new_vol):
                    if old["title"]!=new["title"]:
                        conn.execute("UPDATE volumes SET title=?,title_updated_at=? WHERE id=?",(new["title"],ts,row["id"]))
            # Validate the database-rendered edition before commit; no lost or
            # incorrectly parsed sentences on unusual chapter boundaries.
            service.db._refresh_book_counts(conn,key)
            checked=_snapshot(service,key,conn)
            if (checked["book_md5"]!=_identity(text)[0]
                or [c["title"] for c in checked["chapters"]] != [c["title"] for c in new_ch]
                or [v["title"] for v in checked["volumes"]] != [v["title"] for v in new_vol]):
                raise ApiError("编辑后正文无法保持统一分句内容，请检查章节边界",409)
            conn.execute("UPDATE books SET updated_at=? WHERE id=?",(now_utc(),key))
        service._invalidate_simplified(key)
        return snapshot(service,key)


def rename_title(service, reference, expected_revision, title):
    new=service._clean_upload_field(title,"书名")
    if not new:
        raise ApiError("请输入书名",400)
    with service._state_lock:
        key=resolve(service,reference)
        with service.db._connection() as conn:
            conn.execute("BEGIN IMMEDIATE")
            current=_snapshot(service,key,conn)
            if current["revision"]!=expected_revision:
                raise ApiError("书籍已更新，请重新打开后再修改",409)
            if service.db.active_tasks_for_book(key):
                raise ApiError("请等待当前任务结束",409)
            conn.execute("UPDATE books SET title=?,updated_at=? WHERE id=?",(new,now_utc(),key))
            return _snapshot(service,key,conn)

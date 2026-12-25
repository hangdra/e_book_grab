"""Coordinate a content-addressed revision across verified local references.

Only the crawler main process touches its live LibraryService/Shelf. A durable
journal records the intended local rows and historical paths before publication;
a retry converges rows already on the target ID, never overwrites a third edit.
Remote instances are never contacted.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import http.client
from pathlib import Path

_HEX = re.compile(r"^[0-9a-f]{32}$")


def request_commit(old_book_id, old_md5, new_book_id, new_md5, new_file=None, work_id=None, deletions=None):
    """Worker-side authenticated loopback call; no direct cross-process DB writes."""
    token = os.environ.get("EBOOK_LOCAL_REVISION_TOKEN")
    port = os.environ.get("EBOOK_LOCAL_REVISION_PORT")
    if not token or not port:
        return dict(status="sync_pending", error="本机工作台修订接口未连接；请重启主服务后重试")
    payload = dict(old_book_id=old_book_id,old_md5=old_md5,new_book_id=new_book_id,
                   new_md5=new_md5,new_file=str(new_file) if new_file else None,work_id=work_id,deletions=deletions)
    try:
        conn=http.client.HTTPConnection("127.0.0.1",int(port),timeout=90)
        try:
            conn.request("POST","/api/local-revision/commit",json.dumps(payload).encode("utf8"),
                         {"Content-Type":"application/json","X-Local-Revision-Token":token})
            response=conn.getresponse()
            if response.status!=200:
                raise ValueError("local revision endpoint rejected request")
            result=json.load(response)
        finally:
            conn.close()
        return result if result.get("status") in ("done","sync_pending") else dict(status="sync_pending",error="无效本机修订响应")
    except (OSError,ValueError,TypeError,http.client.HTTPException):
        return dict(status="sync_pending",error="本机修订接口未完成；可安全重试")


def _identity(text):
    from reader_app import bookid
    return bookid.parse_book_identity(text)["summary"]["book_md5"]


def _sentences(chapter):
    from reader_app import bookid
    return bookid.chapter_sentences(chapter)


def _body_without(body, original, target, selected):
    """Remove only specified canonical sentence spans; preserve untouched bytes."""
    if selected is None:
        # Without exact positions, only use an unambiguous subsequence.
        # Compute both extreme embeddings; different choices mean ambiguity.
        left=[]
        cursor=0
        for sentence in target:
            while cursor<len(original) and original[cursor]!=sentence:
                cursor+=1
            if cursor==len(original):
                raise ValueError("新正文不是旧正文的纯删除")
            left.append(cursor); cursor+=1
        right=[]
        cursor=len(original)-1
        for sentence in reversed(target):
            while cursor>=0 and original[cursor]!=sentence:
                cursor-=1
            if cursor<0:
                raise ValueError("新正文不是旧正文的纯删除")
            right.append(cursor); cursor-=1
        if left!=list(reversed(right)):
            raise ValueError("重复句存在多个删除位置，缺少精确句下标")
        selected=set(range(len(original)))-set(left)
    if any(i<0 or i>=len(original) for i in selected) or [x for i,x in enumerate(original) if i not in selected]!=target:
        raise ValueError("原句位置与新正文不匹配")
    spans=[]; cursor=0
    for i,sentence in enumerate(original):
        start=body.find(sentence,cursor)
        if start<0:
            raise ValueError("无法无损定位原句")
        cursor=start+len(sentence)
        if i in selected:
            spans.append((start,cursor))
    for start,end in reversed(spans):
        body=body[:start]+body[end:]
    if _sentences({"text":body})!=target:
        raise ValueError("删除后重新分句与目标正文不一致")
    return body


def _revision_text(old,new_parsed,deletions,new_md5):
    from reader_app.shelf import split_document
    from reader_app import bookid
    _,sections,tail=split_document(old)
    targets=new_parsed["chapters"]
    if len(sections)!=len(targets):
        raise ValueError("章节数量不一致，无法安全同步")
    bodies=[]; pieces=[]
    for (i,title,vol,prefix,body),target in zip(sections,targets):
        selected=deletions.get(i,set()) if deletions is not None else None
        updated=_body_without(body,_sentences({"text":body}),_sentences(target),selected)
        bodies.append(updated); pieces.append(prefix+updated)
    output="".join(pieces)+tail
    if _identity(output)!=new_md5:
        raise ValueError("重新分章后的新 MD5 不匹配")
    return output,bodies


def _canonical_commit(server,payload,old,new,old_id,new_id):
    """One SQL authority. Journal only deletion coordinates & identity; no TXT."""
    from reader_app.shelf import split_document
    from reader_app.server import read_json_file,write_json_file,ApiError as ReaderError
    from .errors import ApiError as CrawlError
    service,shelf=server.service,server.library
    result=dict(status="sync_pending",reader_updated=[],crawler_updated=[],
                old_book_id=old_id,new_book_id=new_id)
    chosen={}
    for item in payload.get("deletions") or []:
        g,i=item.get("chapter"),item.get("sentence")
        if type(g) is not int or type(i) is not int or g<0 or i<0:
            raise ValueError("删除位置无效")
        chosen.setdefault(g,set()).add(i)
    if not chosen:
        raise ValueError("统一书籍删除必须提供精确章节与句位置")
    coordinates=[dict(chapter=g,sentence=i) for g in sorted(chosen) for i in sorted(chosen[g])]
    with service._state_lock,shelf.lock:
        history=Path(service.data_dir)/"local-revisions"/f"{old}-{new}"
        path=history/"canonical-journal.json"
        journal=read_json_file(path,{}) if path.is_file() else None
        try:
            reference=payload.get("work_id") or (journal or {}).get("work_id") or old_id
            snap=service.canonical_snapshot(reference)
            key=snap["work_id"]
            if journal:
                if journal.get("work_id")!=key or journal.get("deletions")!=coordinates or journal.get("old_md5")!=old or journal.get("new_md5")!=new:
                    raise ValueError("已有修订确认范围不一致")
                if journal.get("status")=="done":return journal["result"]
            if snap["book_md5"]==new and journal is None:
                raise ValueError("当前正文已不是被确认的旧版本，缺少可重试记录")
            if snap["book_md5"] not in (old,new) or not snap.get("complete"):
                raise ValueError("权威正文已变化或尚未完整，请重新定位")
            if snap["book_md5"]==old:
                _,sections,tail=split_document(snap["text"])
                if any(g>=len(sections) for g in chosen):
                    raise ValueError("章节位置不存在")
                pieces=[]
                for g,_,_,prefix,body in sections:
                    original=_sentences({"text":body})
                    selected=chosen.get(g,set())
                    if any(i>=len(original) for i in selected):
                        raise ValueError("原句位置不存在")
                    remaining=[sentence for i,sentence in enumerate(original) if i not in selected]
                    pieces.append(prefix+_body_without(body,original,remaining,selected))
                text="".join(pieces)+tail
                if _identity(text)!=new:
                    raise ValueError("删除后的规范正文MD5与确认目标不同")
                if journal is None:
                    journal=dict(work_id=key,old_md5=old,new_md5=new,deletions=coordinates,status="prepared")
                    history.mkdir(parents=True,exist_ok=True)
                    write_json_file(path,journal,backup=False)
                snap=service.canonical_commit(key,snap["revision"],text)
                if snap["book_md5"]!=new:
                    raise ValueError("权威提交内容MD5不一致")
            # Current text is already durable; only state metadata and bookmark
            # anchors need updating. Idempotent marker prevents double shifting.
            shelf.ensure_canonical_views()
            marks=shelf._read_bookmark_store()
            relocated=deleted=0
            changed=False
            for mark in marks.get("items",{}).get("lib:"+key,[]):
                if not isinstance(mark,dict) or mark.get("revision_content_md5")==new:continue
                g,i=mark.get("chapter"),mark.get("sentence")
                if type(g) is not int or type(i) is not int or not 0<=g<len(snap["chapters"]):continue
                original_idx=i
                removed=chosen.get(g,set())
                i-=sum(k<original_idx for k in removed)
                if original_idx in removed:
                    mark["revision_deleted_anchor"]=True
                    deleted+=1
                n=len(_sentences(snap["chapters"][g]))
                i=max(0,min(max(0,n-1),i))
                mark.update(sentence=i,revision_content_md5=new,previous_sentence=original_idx)
                relocated+=int(i!=original_idx);changed=True
            if changed:write_json_file(shelf.bookmarks_file,marks,backup=False)
            result.update(status="done",work_id=key,reader_updated=[key],crawler_updated=[key],
                          bookmarks_relocated=relocated,bookmarks_deleted_anchors=deleted,
                          progress_note="保留阅读章节与比例；正文变更后比例为近似位置")
            journal.update(status="done",result=result)
            write_json_file(path,journal,backup=False)
            with server.origins_lock:server.origins_progress=None
            return result
        except (OSError,ValueError,RuntimeError,KeyError,TypeError,sqlite3.Error,ReaderError,CrawlError) as exc:
            result["error"]=str(exc)
            if journal:
                journal.update(status="pending",result=result)
                write_json_file(path,journal,backup=False)
            return result


def commit(server,payload):
    """Main process. Caller must enforce loopback+worker token before calling."""
    from reader_app import bookid
    from reader_app.server import read_json_file,write_json_file,now_iso,ApiError as ReaderError
    from .errors import ApiError as CrawlError
    from .database import now_utc,now_utc_precise
    from .book_text import render_book_text
    old,new=str(payload.get("old_md5","")),str(payload.get("new_md5",""))
    old_id,new_id=payload.get("old_book_id"),payload.get("new_book_id")
    if not _HEX.fullmatch(old) or not _HEX.fullmatch(new) or old==new:
        raise ValueError("书籍内容地址无效")
    # The old content-only ID is a historical alias, not the current ID
    # algorithm. All current IDs are derived by the shared versioned helper.
    expected_old=bookid.book_id_from_md5(old)
    expected_new=bookid.book_id_from_md5(new)
    if old_id not in {expected_old,"bk_"+old} or new_id not in {expected_new,"bk_"+new}:
        raise ValueError("书籍内容地址与分句规则不一致")
    if getattr(server.library,"canonical_service",None) is not None:
        return _canonical_commit(server,payload,old,new,old_id,expected_new)
    source=Path(str(payload.get("new_file") or "")).resolve()
    tts_root=server.local_speech.directory.resolve()
    if not source.is_relative_to(tts_root) or not source.is_file() or source.suffix.lower()!=".txt":
        raise ValueError("新版本文件不在本机合成书库")
    canonical=bookid.decode_book_bytes(source.read_bytes())
    if _identity(canonical)!=new:
        raise ValueError("新文件 MD5 校验失败")
    parsed=bookid.parse_book(canonical)
    deletions=None
    if payload.get("deletions") is not None:
        deletions={}
        for item in payload["deletions"]:
            g,i=item.get("chapter"),item.get("sentence")
            if type(g) is not int or type(i) is not int or g<0 or i<0 or g>=len(parsed["chapters"]):
                raise ValueError("删除位置无效")
            deletions.setdefault(g,set()).add(i)
    service,shelf=server.service,server.library
    history=Path(service.data_dir)/"local-revisions"/f"{old}-{new}"
    journal_path=history/"journal.json"
    result=dict(status="sync_pending",reader_updated=[],crawler_updated=[],old_book_id=old_id,new_book_id=new_id)
    with service._state_lock,shelf.lock:
        history.mkdir(parents=True,exist_ok=True)
        if journal_path.is_file():
            journal=read_json_file(journal_path,{})
            if journal.get("old_md5")!=old or journal.get("new_md5")!=new:
                raise ValueError("历史修订记录不匹配")
            if journal.get("status")=="done":
                return journal["result"]
        else:
            journal=dict(old_md5=old,new_md5=new,status="prepared",reader=[],crawler=[])
        doc=read_json_file(shelf.books_file,{"books":[]})
        proposed=json.loads(json.dumps(doc))
        # Preflight every exact old content ID before modifying any active row.
        reader_ids={r["id"] for r in journal["reader"]}
        crawler_ids={r["id"] for r in journal["crawler"]}
        reader_changes=[]; crawler_changes=[]
        try:
            for row in proposed.get("books",[]):
                try:
                    old_text=bookid.decode_book_bytes(shelf.book_bytes(row))
                except ReaderError:
                    if row["id"] in reader_ids:
                        raise ValueError("原阅读正文无法读取")
                    continue
                digest=_identity(old_text)
                if row["id"] in reader_ids and digest==new:
                    row["content"]=shelf.book_content_identity(row)
                    result["reader_updated"].append(row["id"]); continue
                if digest!=old:
                    if row["id"] in reader_ids:
                        raise ValueError("阅读库引用已被其他修订更改")
                    continue
                updated,_=_revision_text(old_text,parsed,deletions,new)
                if row["id"] not in reader_ids:
                    journal["reader"].append(dict(id=row["id"]))
                # Store the new text only in the current SQLite edition, after
                # completing preflight on all exact old content references.
                reader_changes.append((row,updated))
            for book in service.db.list_books():
                key=book["id"]
                if not book.get("crawled_chapters"):
                    continue
                rows=service.db.get_all_chapters(key,include_content=True)
                text=render_book_text(book,rows)
                digest=_identity(text)
                if key in crawler_ids and digest==new:
                    result["crawler_updated"].append(key); continue
                if digest!=old:
                    if key in crawler_ids:
                        raise ValueError("清洗库引用已被其他修订更改")
                    continue
                if service.db.active_tasks_for_book(key):
                    raise ValueError("匹配的清洗库图书正在执行任务")
                if book["crawled_chapters"]!=book["total_chapters"]:
                    raise ValueError("清洗库章节不完整")
                updated,bodies=_revision_text(text,parsed,deletions,new)
                normal=[r for r in rows if r.get("kind")!="volume" and r.get("content") is not None]
                if len(normal)!=len(bodies):
                    raise ValueError("清洗库章节无法一一映射")
                # Preserve exact unchanged chapter body; changed parsed body
                # corresponds to rendered indentation, strip only export indent.
                changes=[]
                for idx,(r,body) in enumerate(zip(normal,bodies)):
                    old_body=r["content"]
                    target_lines=_sentences({"text":body})
                    if _sentences({"text":old_body})==target_lines:
                        continue
                    edited=_body_without(old_body,_sentences({"text":old_body}),target_lines,
                                         deletions.get(idx,set()) if deletions is not None else None)
                    changes.append((r["id"],edited))
                    r["content"]=edited
                if _identity(render_book_text(book,rows))!=new:
                    raise ValueError("清洗库预渲染 MD5 不匹配")
                if key not in crawler_ids:
                    journal["crawler"].append(dict(id=key))
                crawler_changes.append((key,changes))
            old_bookmarks=shelf._read_bookmark_store()
            bookmarks=json.loads(json.dumps(old_bookmarks))
            bookmark_changed=False
            relocated=deleted_anchors=0
            for key in dict.fromkeys([row["id"] for row,_ in reader_changes]+result["reader_updated"]):
                for mark in bookmarks.get("items",{}).get("lib:"+str(key),[]):
                    if not isinstance(mark,dict) or mark.get("revision_content_md5")==new:
                        continue
                    g,i=mark.get("chapter"),mark.get("sentence")
                    if type(g) is not int or type(i) is not int or not 0<=g<len(parsed["chapters"]):
                        continue
                    target_len=len(_sentences(parsed["chapters"][g]))
                    original_idx=i
                    if deletions is not None:
                        removed=deletions.get(g,set())
                        i-=sum(k<original_idx for k in removed)
                        if original_idx in removed:
                            mark["revision_deleted_anchor"]=True
                            deleted_anchors+=1
                    else:
                        mark["revision_position_approximate"]=True
                    i=max(0,min(max(0,target_len-1),i))
                    mark.update(sentence=i,revision_content_md5=new,previous_sentence=original_idx)
                    relocated+=int(i!=original_idx)
                    bookmark_changed=True
            result.update(bookmarks_relocated=relocated,bookmarks_deleted_anchors=deleted_anchors,
                          progress_note="阅读进度保留原章节与比例；删除正文后比例为近似位置，非逐句精确映射")
            journal["result"]=result
            write_json_file(journal_path,journal,backup=False)
            # Both locks remain held. SQLite reader current-text transaction
            # encloses crawler transaction, so failures during crawler commit or
            # metadata publication roll the reader back automatically. If the
            # reader commit itself fails after crawler success, journal IDs and
            # old/new MD5 permit idempotent retry; no old full-text snapshots.
            reader_written=False
            bookmarks_written=False
            try:
                with shelf.connection() as reader_db:
                    reader_db.execute("BEGIN IMMEDIATE")
                    with service.db._connection() as conn:
                        conn.execute("BEGIN IMMEDIATE")
                        for key,changes in crawler_changes:
                            for chapter_id,edited in changes:
                                conn.execute("UPDATE chapter_contents SET content=?,simplified=NULL,simplified_at=NULL WHERE chapter_id=?",(edited,chapter_id))
                                conn.execute("UPDATE chapters SET word_count=?,content_updated_at=?,simplified_title=NULL WHERE id=?",
                                             (len(re.sub(r"\s","",edited)),now_utc_precise(),chapter_id))
                            conn.execute("UPDATE chapter_contents SET simplified=NULL,simplified_at=NULL WHERE chapter_id IN (SELECT id FROM chapters WHERE book_id=?)",(key,))
                            conn.execute("UPDATE chapters SET simplified_title=NULL WHERE book_id=?",(key,))
                            conn.execute("DELETE FROM simplified_checkpoints WHERE book_id=?",(key,))
                            conn.execute("""UPDATE books SET updated_at=?,simplified_status='none',
                                    simplified_file=NULL,simplified_error=NULL,simplified_progress=0,
                                    simplified_provider=NULL,original_simplified=0 WHERE id=?""",(now_utc(),key))
                            service.db._refresh_book_counts(conn,key)
                        for row,updated in reader_changes:
                            current=shelf.replace_book_text(row,updated,expected_md5=new,expected_old_md5=old,db=reader_db)
                            row.update(content=shelf._summary(current),updated_at=now_iso())
                        if reader_changes or result["reader_updated"]:
                            write_json_file(shelf.books_file,proposed,backup=False)
                            reader_written=True
                        if bookmark_changed:
                            write_json_file(shelf.bookmarks_file,bookmarks,backup=False)
                            bookmarks_written=True
            except BaseException:
                if bookmarks_written:
                    write_json_file(shelf.bookmarks_file,old_bookmarks,backup=False)
                if reader_written:
                    write_json_file(shelf.books_file,doc,backup=False)
                raise
            for row,_ in reader_changes:
                shelf._content_cache.pop(row["id"],None)
            shelf.clips.next_scan=0
            result["reader_updated"].extend(row["id"] for row,_ in reader_changes)
            result["crawler_updated"].extend(k for k,_ in crawler_changes)
            result["status"]="done"
            journal.update(status="done",result=result)
            write_json_file(journal_path,journal,backup=False)
            with server.origins_lock:
                server.origins_progress=None
            return result
        except (OSError,ValueError,RuntimeError,TypeError,KeyError,sqlite3.Error,ReaderError,CrawlError) as exc:
            result["error"]=str(exc)
            result["journal"]=str(journal_path)
            journal.update(status="pending",result=result)
            write_json_file(journal_path,journal,backup=False)
            return result

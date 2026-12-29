"""Authoritative current reading text in SQLite; TXT is import/export only."""
from contextlib import contextmanager, closing
from hashlib import sha256
from functools import lru_cache
import json
import logging
import time
from pathlib import Path
import sqlite3
from uuid import uuid4

from . import bookid, portable
from .clips import ClipIndex
from .server import ApiError, Library, now_iso, read_json_file, write_json_file, safe_filename, iso_ts

# UTF-8 source budget. Parsed chapters and sentence objects cost extra.
CONTENT_CACHE_SOURCE_BYTES = 32 * 1024 * 1024

SCHEMA = """
CREATE TABLE IF NOT EXISTS reader_edits(
    book TEXT PRIMARY KEY, revision TEXT NOT NULL, payload TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS edit_candidates(
    id TEXT PRIMARY KEY, book TEXT NOT NULL, plan TEXT NOT NULL, position INTEGER NOT NULL,
    audio BLOB NOT NULL
);
CREATE INDEX IF NOT EXISTS edit_by_sentence ON edit_candidates(plan,position);
CREATE TABLE IF NOT EXISTS shelf_speech(
    book TEXT, asset TEXT, PRIMARY KEY(book, asset)
);
CREATE TABLE IF NOT EXISTS shelf_sentence_audio(
    book TEXT, revision TEXT, chapter INTEGER, position INTEGER, original_asset TEXT, replacement TEXT NOT NULL,
    PRIMARY KEY(book, revision, chapter, position, original_asset)
);
CREATE TABLE IF NOT EXISTS editions(
    id TEXT PRIMARY KEY, signature TEXT NOT NULL, revision TEXT NOT NULL,
    volumes TEXT NOT NULL, tail TEXT NOT NULL, source_id TEXT, published_hash TEXT
);
CREATE INDEX IF NOT EXISTS by_source ON editions(source_id, published_hash);
CREATE TABLE IF NOT EXISTS edited_positions(
    book TEXT NOT NULL, chapter INTEGER NOT NULL, position INTEGER NOT NULL,
    PRIMARY KEY(book, chapter, position)
);
CREATE TABLE IF NOT EXISTS sections(
    book TEXT NOT NULL REFERENCES editions(id), seq INTEGER NOT NULL,
    title TEXT NOT NULL, volume INTEGER NOT NULL, prefix TEXT NOT NULL, body TEXT NOT NULL,
    PRIMARY KEY(book, seq)
);
CREATE TABLE IF NOT EXISTS corrections(
    book TEXT NOT NULL, revision TEXT NOT NULL, chapter INTEGER NOT NULL,
    position INTEGER NOT NULL, before_text TEXT NOT NULL, after_text TEXT NOT NULL,
    changed_at TEXT DEFAULT CURRENT_TIMESTAMP, PRIMARY KEY(book,revision)
);
"""


def sha(text):
    return sha256(text.encode("utf-8")).hexdigest()


def signature(path):
    stat = path.stat()
    return json.dumps(["line-offset-v2", path.name, stat.st_size, stat.st_mtime_ns])


def split_document(text):
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    starts = []
    parsed = bookid.parse_book(text, body_starts=starts)
    offsets = [0]
    for line in text.split("\n"):
        offsets.append(min(len(text), offsets[-1] + len(line) + 1))
    rows = []
    cursor = 0
    for seq, chapter in enumerate(parsed["chapters"]):
        body = chapter["text"]
        offset = offsets[starts[seq]]
        if offset < cursor or not text.startswith(body, offset):
            raise ApiError(409, "无法无损定位正文，已保留原文件")
        rows.append((seq, chapter["title"], chapter["vol"], text[cursor:offset], body))
        cursor = offset + len(body)
    return parsed["volumes"], rows, text[cursor:]


def replace_sentence(body, pos, old, new, action="replace",pinned=None):
    if action not in ("replace", "before", "after", "delete", "chapter"):
        raise ApiError(400, "未知的正文编辑操作")
    if not isinstance(new, str) or (new != "" if action == "delete" else not new.strip()):
        raise ApiError(400, "请填写正文，删除请使用删除本句")
    new = new.replace("\r\n", "\n").replace("\r", "\n")
    if action == "chapter":
        return new
    if type(pos) is not int or pos < 0:
        raise ApiError(400, "句子位置无效")
    before = pinned if pinned is not None else bookid.chapter_sentences({"text": body})
    if pos >= len(before) or before[pos] != old:
        raise ApiError(409, "原句已变更，请重新打开章节")
    cursor = 0
    for part in before[:pos+1]:
        start = body.find(part, cursor)
        if start < 0:
            raise ApiError(409, "句子定位失败，未修改正文")
        cursor = start + len(part)
    if action == "before":
        cursor = start
    elif action == "after":
        start = cursor
    return body[:start] + new + body[cursor:]


class Shelf(Library):
    def __init__(self, directory, canonical_service=None):
        super().__init__(directory)
        self.canonical_service=canonical_service
        if canonical_service is not None:
            # Shared RLock establishes one ordering for crawler and reader state.
            self.lock=canonical_service._state_lock
        self._canonical_rows={}
        self._canonical_refreshing=False
        self._canonical_migration_errors=set()
        self.sqlite = self.dir / "reading.sqlite3"
        with self.connection() as db:
            db.executescript(SCHEMA)
            columns={row["name"] for row in db.execute("PRAGMA table_info(editions)")}
            for name, ddl in (
                ("managed", "INTEGER NOT NULL DEFAULT 0"),
                ("content_size", "INTEGER NOT NULL DEFAULT 0"),
                ("content_mtime_ns", "INTEGER NOT NULL DEFAULT 0"),
                ("content_json", "TEXT NOT NULL DEFAULT '{}'"),
            ):
                if name not in columns:
                    db.execute(f"ALTER TABLE editions ADD COLUMN {name} {ddl}")
        self.clips = ClipIndex(self)

    @contextmanager
    def connection(self):
        with closing(sqlite3.connect(self.sqlite, timeout=15)) as db:
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA foreign_keys=ON")
            with db:
                yield db

    def _canonical_call(self, method, *args, **kwargs):
        try:
            return getattr(self.canonical_service,method)(*args,**kwargs)
        except Exception as exc:
            from ebook_crawler.errors import ApiError as CrawlError
            if isinstance(exc,CrawlError):
                raise ApiError(exc.status_code,exc.message) from exc
            raise

    def _canonical_ref(self,book):
        if self.canonical_service is None:
            return None
        return book.get("canonical_ref")

    def _remember_snapshot(self,snap):
        # Retain compact identity metadata, never an entire second in-memory book
        # per canonical row.
        self._canonical_rows[snap["work_id"]]={k:v for k,v in snap.items()
                                              if k not in ("text","parsed","chapters","volumes","registered_chapters","split_offsets")}

    def _snapshot_for(self,book):
        snap=self._canonical_call("canonical_snapshot",self._canonical_ref(book))
        self._remember_snapshot(snap)
        return snap

    def _snapshot_summary(self,snap):
        result=snap.get("identity")
        if isinstance(result,dict):
            summary=dict(result)
        elif isinstance(snap.get("text"),str):
            raw=snap["text"].encode("utf8")
            summary=dict(bookid.book_identity_for(snap["text"],snap.get("title") or snap.get("name") or "",
                                                bookid.md5_hex(raw))["summary"])
        else:
            summary=dict(book_md5=snap.get("book_md5") or "",text_md5=snap.get("text_md5") or "",
                         file_md5=snap.get("file_md5") or "",chapters=snap.get("chapter_summaries") or [],
                         sentences=snap.get("sentences") or 0,chars=snap.get("chars") or 0,
                         md5_version=bookid.MD5_VERSION,splitter_version=bookid.SPLITTER_VERSION)
        if snap.get("book_md5") and summary.get("book_md5") and summary["book_md5"]!=snap["book_md5"]:
            raise ApiError(409,"权威正文内容MD5不一致")
        summary.update(book_md5=snap.get("book_md5") or summary.get("book_md5") or "",
                       book_id_candidate=snap.get("tts_book_id") or snap.get("book_id") or "",
                       file_size=int(snap.get("size") or summary.get("file_size") or
                                     len(str(snap.get("text") or "").encode("utf8"))),
                       file_mtime_ns=int(snap.get("revision_ns") or 0),
                       file_name=safe_filename(str(snap.get("title") or snap.get("name") or "book"))+".txt",
                       updated_at=snap.get("updated_at") or "")
        if not snap.get("complete"):
            summary.update(book_md5="",book_id_candidate="",incomplete=True)
        return summary

    def _canonical_payload(self,snap):
        out={k:snap.get(k) for k in ("work_id","book_id","tts_book_id","book_md5","revision","complete","ready","status","book_id_contract","splitter_signature","remote_split")}
        if not out["complete"]:
            out.update(book_id=None,tts_book_id=None,book_md5=None)
        return out

    @staticmethod
    def _verified_persisted_identity(snap,prior):
        """Reuse a durable derived chapter summary only for the exact SQL revision."""
        content=(prior or {}).get("content") or {}
        contract=snap.get("book_id_contract") or {}
        try:
            current=bool(snap.get("complete") and snap.get("revision") and snap.get("book_md5")
                and prior.get("canonical_ref")==snap.get("work_id")
                and prior.get("revision")==snap["revision"] and prior.get("book_id")==snap["book_id"]
                and prior.get("book_md5")==snap["book_md5"] and content.get("book_md5")==snap["book_md5"]
                and content.get("book_id_candidate")==snap["book_id"]
                and content.get("file_md5")==snap.get("file_md5") and content.get("text_md5")==snap.get("text_md5")
                and int(content.get("file_size"))==int(snap.get("size"))
                and content.get("id_version")==snap.get("id_version")==2
                and content.get("md5_version")==contract.get("md5_version",bookid.MD5_VERSION)
                and content.get("splitter_version")==contract.get("splitter_version",bookid.SPLITTER_VERSION)
                and (not snap.get("remote_split") or content.get("book_id_contract")==contract)
                and content.get("splitter_signature")==snap.get("splitter_signature")
                and isinstance(content.get("chapters"),list) and content.get("chapters")
                and int(content.get("chapter_count"))==len(content["chapters"]))
        except (AttributeError,TypeError,ValueError,KeyError):return None
        return content if current else None

    def _canonical_meta(self,book):
        meta=self._canonical_rows.get(self._canonical_ref(book))
        if meta is None or (meta.get("complete") and not meta.get("identity")):
            return self._snapshot_for(book)
        return meta

    def _view_row(self,snap,prior=None):
        work=str(snap["work_id"])
        name=snap.get("title") or snap.get("name") or (prior or {}).get("name") or work
        row=dict(prior or {})
        old_id=row.get("id")
        aliases=list(row.get("legacy_ids") or [])
        if old_id and old_id!=work and old_id not in aliases:
            aliases.append(old_id)
        row.update(id=work,work_id=work,canonical_ref=work,name=name,
                   legacy_ids=aliases,content=self._snapshot_summary(snap),
                   **{k:v for k,v in self._canonical_payload(snap).items() if k!="work_id"})
        row.setdefault("book_path",self.store_path(self.books_dir/("db-"+safe_filename(work)+".txt")))
        row.setdefault("audio_dir",self.store_path(self.readaloud_dir/(safe_filename(name)+"-"+work[:12]+".readaloud")))
        row.setdefault("created_at",snap.get("created_at") or now_iso())
        row.setdefault("updated_at",snap.get("updated_at") or now_iso())
        row.setdefault("last_opened_at",None)
        row.setdefault("note","")
        return row

    def _migrate_reader_keys(self,moves):
        # Copy new state before removing alias keys. Writes are atomic and
        # idempotent; old browser keys resolve through legacy_ids.
        if not moves:return
        progress=read_json_file(self.progress_file,{"version":1,"items":{}})
        marks=self._read_bookmark_store()
        for old,new,old_revision,new_revision in moves:
            if old==new:continue
            a,b="lib:"+old,"lib:"+new
            items=progress.setdefault("items",{})
            src=items.pop(a,None)
            dest=items.get(b)
            if isinstance(src,dict) and (not isinstance(dest,dict) or iso_ts(src.get("updated_at"))>iso_ts(dest.get("updated_at"))):
                items[b]=dict(src,key=b,book_id=new)
            items=marks.setdefault("items",{})
            src=items.pop(a,None)
            if isinstance(src,list):
                items[b]=self._merge_bookmark_lists(items.get(b),src)
            with self.connection() as db:
                db.execute("INSERT OR IGNORE INTO shelf_speech SELECT ?,asset FROM shelf_speech WHERE book=?",(new,old))
                db.execute("INSERT OR IGNORE INTO edited_positions SELECT ?,chapter,position FROM edited_positions WHERE book=?",(new,old))
                db.execute("INSERT OR IGNORE INTO edited_positions SELECT ?,chapter,position FROM corrections WHERE book=?",(new,old))
                if old_revision and new_revision:
                    db.execute("""INSERT OR IGNORE INTO shelf_sentence_audio
                        SELECT ?,?,chapter,position,original_asset,replacement
                        FROM shelf_sentence_audio WHERE book=? AND revision=?""",(new,new_revision,old,old_revision))
        write_json_file(self.progress_file,progress,backup=False)
        write_json_file(self.bookmarks_file,marks,backup=False)

    def _migration_proof(self,book,raw,snap):
        # Record hashes and source identity only, never another text copy.
        text=raw.decode("utf8")
        local=bookid.parse_book_identity(text)["summary"]
        remote=self._snapshot_summary(snap)
        if (local.get("book_md5")!=remote.get("book_md5") or
            [c.get("md5") for c in local.get("chapters",[])]!=
            [c.get("md5") for c in remote.get("chapters",[])]):
            raise ApiError(409,"旧阅读正文迁移后的章节指纹不同，已保留源数据")
        old_parsed=bookid.parse_book(text)
        new_parsed=snap.get("parsed") or bookid.parse_book(snap["text"])
        if ([c["title"] for c in old_parsed["chapters"]]!=[c["title"] for c in new_parsed["chapters"]] or
            [v["title"] for v in old_parsed["volumes"]]!=[v["title"] for v in new_parsed["volumes"]]):
            raise ApiError(409,"旧阅读正文迁移后的标题不同，已保留源数据")
        row=self._managed_row(book)
        proof=dict(reader_id=book["id"],legacy_work_id=book.get("work_id"),work_id=snap["work_id"],book_md5=local["book_md5"],
                   text_md5=local["text_md5"],chapter_md5s=[c["md5"] for c in local["chapters"]],
                   chapter_titles=[c["title"] for c in old_parsed["chapters"]],
                   volume_titles=[v["title"] for v in old_parsed["volumes"]],
                   revision=row["revision"] if row else None,canonical_revision=snap["revision"],
                   md5_version=bookid.MD5_VERSION,splitter_version=bookid.SPLITTER_VERSION)
        path=self.resolve_user_path(book.get("book_path"))
        if path and path.is_file() and not path.is_symlink() and path.resolve().is_relative_to(self.books_dir.resolve()):
            before=signature(path);source=path.read_bytes()
            if signature(path)==before and bookid.text_md5(bookid.decode_book_bytes(source))==local["text_md5"]:
                proof.update(path=str(path.resolve()),source_sha256=sha256(source).hexdigest(),size=len(source))
        return proof

    def ensure_canonical_views(self):
        """Expose all authority books and map verified legacy reader aliases."""
        if self.canonical_service is None or self._canonical_refreshing:return
        with self.lock:
            self._canonical_refreshing=True
            try:
                rows=self._canonical_call("canonical_list")
                if isinstance(rows,dict):rows=rows.get("books") or []
                prior_meta=self._canonical_rows
                self._canonical_rows={}
                for x in rows:
                    cached=prior_meta.get(str(x["work_id"])) or {}
                    if cached.get("revision")==x.get("revision") and cached.get("identity"):
                        x=dict(x,identity=cached["identity"])
                    self._canonical_rows[str(x["work_id"])]=x
                doc=read_json_file(self.books_file,{"version":1,"books":[]})
                current={}; unresolved=[]; moves=[]
                legacy_audio=list(doc.get("legacy_audio_views") or [])
                for old in doc.get("books",[]):
                    if not isinstance(old,dict):continue
                    ref=old.get("canonical_ref")
                    if ref and ref not in self._canonical_rows:
                        # The canonical book was explicitly removed elsewhere.
                        # Preserve local state/audio as a hidden alias, not as a
                        # second visible independent electronic book.
                        legacy_audio.append(dict(old,id="legacy-audio:"+str(old["id"])))
                        continue
                    if not ref:
                        if old["id"] in self._canonical_migration_errors:
                            unresolved.append(old);continue
                        try:
                            # Prior DB-first/legacy file reader, never a guessed
                            # basename or title match.
                            raw=self.book_bytes(old)
                            snapshot=self._canonical_call("canonical_import",raw.decode("utf8"),
                                      old.get("name") or old["id"],source="migration",alias="reader:"+old["id"])
                            ref=str(snapshot["work_id"])
                            proof=self._migration_proof(old,raw,snapshot)
                            old=dict(old,legacy_migrations=[*(old.get("legacy_migrations") or []),proof])
                            self._remember_snapshot(snapshot)
                        except (ApiError,ValueError,OSError,sqlite3.Error) as exc:
                            old=dict(old,canonical_conflict=str(exc))
                            self._canonical_migration_errors.add(old["id"])
                            unresolved.append(old);continue
                    snap=self._canonical_rows[ref]
                    if snap.get("complete") and not snap.get("identity"):
                        cached=self._verified_persisted_identity(snap,old)
                        snap=dict(snap,identity=cached) if cached is not None else self._canonical_call("canonical_snapshot",ref)
                        self._remember_snapshot(snap)
                    candidate=self._view_row(snap,old)
                    old_id=str(old["id"])
                    if old_id!=ref:
                        prior=self._managed_row(old)
                        old_revision=prior["revision"] if prior is not None else None
                        moves.append((old_id,ref,old_revision,snap.get("revision")))
                    if ref in current:
                        prior=current[ref]
                        prior["legacy_ids"]=list(dict.fromkeys(prior["legacy_ids"]+candidate["legacy_ids"]))
                        prior["legacy_migrations"]=[*(prior.get("legacy_migrations") or []),*(candidate.get("legacy_migrations") or [])]
                        if candidate.get("audio_dir") and candidate["audio_dir"]!=prior.get("audio_dir"):
                            hidden=dict(candidate,id="legacy-audio:"+old_id)
                            if not any(x.get("id")==hidden["id"] for x in legacy_audio):legacy_audio.append(hidden)
                    else:
                        current[ref]=candidate
                for ref,snap in list(self._canonical_rows.items()):
                    if ref not in current:
                        if snap.get("complete") and not snap.get("identity"):
                            snap=self._canonical_call("canonical_snapshot",ref)
                            self._remember_snapshot(snap)
                        current[ref]=self._view_row(snap)
                new_books=[*current.values(),*unresolved]
                if moves:self._migrate_reader_keys(moves)
                aliases={old:new for old,new,_,_ in moves}
                order=[aliases.get(k,k) for k in (doc.get("book_order") or [])]
                out=dict(doc,books=new_books,legacy_audio_views=legacy_audio,
                         book_order=list(dict.fromkeys(order)))
                if out!=doc:
                    write_json_file(self.books_file,out,backup=False)
                    self.clips.next_scan=0
            finally:
                self._canonical_refreshing=False

    def _resolve_reader_id(self,key):
        key=str(key)
        if self.canonical_service is None:return key
        for row in read_json_file(self.books_file,{}).get("books",[]):
            if key==row.get("id") or key in (row.get("legacy_ids") or []):
                return row["id"]
        return key

    def get_book_raw(self,book_id):
        if self.canonical_service is not None:
            if str(book_id).startswith("legacy-audio:"):
                row=next((x for x in read_json_file(self.books_file,{}).get("legacy_audio_views",[])
                          if x.get("id")==book_id),None)
                if row is not None:return dict(row)
            try:
                book=super().get_book_raw(self._resolve_reader_id(book_id))
                if not self._canonical_ref(book) and not self._canonical_refreshing and not book.get("canonical_conflict"):
                    self.ensure_canonical_views()
                    book=super().get_book_raw(self._resolve_reader_id(book_id))
                return book
            except ApiError:
                self.ensure_canonical_views()
                return super().get_book_raw(self._resolve_reader_id(book_id))
        return super().get_book_raw(book_id)

    def get_book_public(self,book_id):
        return super().get_book_public(self._resolve_reader_id(book_id))

    def state(self):
        self.ensure_canonical_views()
        return super().state()

    def _save_book_fields(self,row_id,**fields):
        return super()._save_book_fields(self._resolve_reader_id(row_id),**fields)

    def mark_opened(self,book_id):
        return super().mark_opened(self._resolve_reader_id(book_id))

    def _must_have_reader_write_target(self,key):
        # Keep the common persisted-reader record fast. A canonical-only
        # projection may not have been materialized yet. Neither route may
        # resurrect progress/bookmarks for a deleted work or old alias.
        actual=self._resolve_reader_id(key)
        doc=read_json_file(self.books_file,{})
        if any(isinstance(b,dict) and b.get("id")==actual and (not b.get("canonical_ref") or self.canonical_service.db.get_book(b["canonical_ref"])) for b in doc.get("books",[])):
            return actual
        if self.canonical_service.db.get_book(actual):return actual
        raise ApiError(404,"电子书已删除或不存在，未保存阅读状态")

    def set_progress(self,payload):
        if self.canonical_service is not None:
            with self.lock:
                payload=dict(payload);key=str(payload.get("key") or "")
                bid=str(payload.get("book_id") or "").removeprefix("lib:")
                if key.startswith("lib:"):payload["key"]="lib:"+self._must_have_reader_write_target(key[4:])
                if bid:payload["book_id"]=self._must_have_reader_write_target(bid)
                return super().set_progress(payload)
        return super().set_progress(payload)

    def merge_bookmarks(self,payload):
        if self.canonical_service is not None and isinstance(payload,dict):
            with self.lock:
                key,bid=self._bookmark_key(payload)
                if key.startswith("lib:"):self._must_have_reader_write_target(key[4:])
                if bid:self._must_have_reader_write_target(bid)
                return super().merge_bookmarks(payload)
        return super().merge_bookmarks(payload)

    def delete_progress(self,key):
        key="lib:"+self._resolve_reader_id(key[4:]) if key.startswith("lib:") else key
        return super().delete_progress(key)

    def _bookmark_key(self,payload):
        key,bid=Library._bookmark_key(payload)
        if key.startswith("lib:"):key="lib:"+self._resolve_reader_id(key[4:])
        return key,self._resolve_reader_id(bid) if bid else bid

    def list_bookmarks(self,key=""):
        if not key.startswith("lib:"):return super().list_bookmarks(key)
        requested=key[4:];resolved=self._resolve_reader_id(requested)
        result=super().list_bookmarks("lib:"+resolved)
        if not result.get("bookmarks"):
            # Alias migration commits bookmark JSON before the catalogue JSON.
            # Retry a possibly changed alias, and never report a false empty
            # list during that brief transition (the UI preserves local state).
            again=self._resolve_reader_id(requested)
            if again!=resolved:result=super().list_bookmarks("lib:"+again)
            if not result.get("bookmarks") and self._canonical_refreshing:
                raise ApiError(503,"书库正在同步书签关联，请稍后重试。")
        return result

    def delete_bookmark(self,key,bookmark_id):
        return super().delete_bookmark("lib:"+self._resolve_reader_id(key[4:]) if key.startswith("lib:") else key,bookmark_id)

    def link_canonical(self,work_id,name=None,note=None,alias=None):
        if self.canonical_service is None:raise ApiError(503,"统一书库未连接")
        with self.lock:
            snap=self._canonical_call("canonical_snapshot",work_id)
            ref=str(snap["work_id"])
            doc=read_json_file(self.books_file,{"version":1,"books":[]})
            prior=next((r for r in doc.get("books",[]) if r.get("canonical_ref")==ref),None)
            row=self._view_row(snap,prior)
            if note and not row.get("note"):row["note"]=note
            if alias and alias!=ref and alias not in row["legacy_ids"]:row["legacy_ids"].append(alias)
            if prior is not None:prior.update(row)
            else:doc.setdefault("books",[]).append(row)
            write_json_file(self.books_file,doc,backup=False)
            self._remember_snapshot(snap)
            return {"book":self._book_public(row,{}),"warnings":[],"audio_reused":prior is not None,
                    "added":prior is None}

    @staticmethod
    def _stored_text(db,row):
        rows=db.execute("SELECT prefix,body FROM sections WHERE book=? ORDER BY seq",(row["id"],))
        return "".join(prefix+body for prefix,body in rows)+row["tail"]

    @staticmethod
    def _summary(row):
        return json.loads(row["content_json"])

    def _managed_row(self, book):
        with self.connection() as db:
            return db.execute("SELECT * FROM editions WHERE id=? AND managed=1",(book["id"],)).fetchone()

    def content_storage(self,book):
        if self._canonical_ref(book):return "sqlite"
        return "sqlite" if self._managed_row(book) is not None else "file"

    def _public_book_signature(self,book):
        if self._canonical_ref(book):
            meta=self._snapshot_summary(self._canonical_meta(book))
            return self.resolve_user_path(book.get("book_path")) or self.books_dir/(str(book["id"])+".txt"),(meta["file_size"],meta["file_mtime_ns"])
        row=self._managed_row(book)
        path=self.resolve_user_path(book.get("book_path"))
        if row is not None:
            return path or self.books_dir/(str(book["id"])+".txt"),(row["content_size"],row["content_mtime_ns"])
        return Library._content_signature(self,book)

    def _book_public(self,book,progress_items):
        if self._canonical_ref(book):
            snap=self._canonical_meta(book)
            book=self._view_row(snap,book)
            result=super()._book_public(book,progress_items)
            result.update(self._canonical_payload(snap),canonical_ref=snap["work_id"],
                          legacy_ids=book.get("legacy_ids",[]),book_modified=snap.get("updated_at"),
                          book_exists=True)
            return result
        row=self._managed_row(book)
        if row is not None:
            book=dict(book,content=self._summary(row))
        result=super()._book_public(book,progress_items)
        if self.canonical_service is not None and book.get("canonical_conflict"):
            result.update(ready=False,complete=False,canonical_conflict=book["canonical_conflict"])
        return result

    def _cached_identity(self,book):
        if self._canonical_ref(book):return self._snapshot_summary(self._canonical_meta(book))
        row=self._managed_row(book)
        if row is None:
            # Let the existing identity scan migrate legacy rows even when their
            # JSON summary was already cached by earlier versions.
            return {}
        return Library._cached_identity(dict(book,content=self._summary(row)))

    def _content_signature(self,book):
        if self._canonical_ref(book):
            snap=self._snapshot_for(book)
            meta=self._snapshot_summary(snap)
            return self.resolve_user_path(book.get("book_path")) or self.books_dir/(str(book["id"])+".txt"),(meta["file_size"],meta["file_mtime_ns"])
        with self.lock,self.connection() as db:
            try:
                row=self._index(db,book)
            except ApiError:
                return self.resolve_user_path(book.get("book_path")),None
            return self.resolve_user_path(book.get("book_path")) or self.books_dir/(str(book["id"])+".txt"),(
                row["content_size"],row["content_mtime_ns"])

    def book_bytes(self,book):
        if self._canonical_ref(book):
            return self._snapshot_for(book)["text"].encode("utf8")
        with self.lock,self.connection() as db:
            row=self._index(db,book)
            text=self._stored_text(db,row)
            raw=text.encode("utf8")
            if len(raw)!=row["content_size"] or bookid.md5_hex(raw)!=self._summary(row).get("file_md5"):
                raise ApiError(503,"阅读数据库正文校验失败，未退回旧TXT")
            return raw

    def _content_summary(self,book,text,stamp,filename=None):
        raw=text.encode("utf8")
        built=bookid.book_identity_for(text,str(book.get("name") or ""),bookid.md5_hex(raw))
        summary=dict(built["summary"],identity_version=bookid.MD5_VERSION,
                     file_size=len(raw),file_mtime_ns=stamp,
                     file_name=filename or Path(str(book.get("book_path") or "book.txt")).name,
                     updated_at=now_iso(),book_id_candidate=built["book_id"])
        return summary

    def _write_current(self,db,book,text,revision=None,filename=None):
        text=text.replace("\r\n","\n").replace("\r","\n")
        volumes,sections,tail=split_document(text)
        if "".join(prefix+body for _,_,_,prefix,body in sections)+tail!=text:
            raise ApiError(409,"正文无法完整回拼，未写入阅读数据库")
        prior=db.execute("SELECT * FROM editions WHERE id=?",(book["id"],)).fetchone()
        stamp=max(time.time_ns(),int(prior["content_mtime_ns"] or 0)+1) if prior else time.time_ns()
        revision=revision or uuid4().hex
        summary=self._content_summary(book,text,stamp,filename)
        db.execute("""INSERT INTO editions(id,signature,revision,volumes,tail,source_id,published_hash,
                 managed,content_size,content_mtime_ns,content_json)
            VALUES(?,?,?,?,?,?,?,1,?,?,?)
            ON CONFLICT(id) DO UPDATE SET signature=excluded.signature,revision=excluded.revision,
            volumes=excluded.volumes,tail=excluded.tail,source_id=excluded.source_id,published_hash=excluded.published_hash,
            managed=1,content_size=excluded.content_size,content_mtime_ns=excluded.content_mtime_ns,content_json=excluded.content_json""",
            (book["id"],"sqlite:"+revision,revision,json.dumps(volumes,ensure_ascii=False),tail,
             book.get("source_id"),book.get("published_hash"),summary["file_size"],stamp,
             json.dumps(summary,ensure_ascii=False)))
        db.execute("DELETE FROM sections WHERE book=?",(book["id"],))
        db.executemany("INSERT INTO sections VALUES(?,?,?,?,?,?)",((book["id"],*section) for section in sections))
        return db.execute("SELECT * FROM editions WHERE id=?",(book["id"],)).fetchone()

    def _prepare_new_book(self,entry,prepared=None):
        path=self.resolve_user_path(entry.get("book_path"))
        if prepared is None and (not path or not path.is_file()):
            return
        if prepared is None:
            before=signature(path)
            raw,filename=path.read_bytes(),path.name
            if signature(path)!=before:
                raise ApiError(409,"文件正在更新，请稍后再试")
        else:
            raw,filename=prepared
        text=bookid.decode_book_bytes(raw)
        with self.connection() as db:
            row=self._write_current(db,entry,text,filename=filename)
            entry["content"]=self._summary(row)
            entry["work_id"]=portable.work_id(entry["content"]["book_md5"])

    def add_book(self,payload,*,prepared=None):
        if self.canonical_service is not None:
            path=self.resolve_user_path(payload.get("book_path"))
            if prepared is not None:
                raw,filename=prepared
                return self.import_book_bytes(raw,payload.get("name") or filename,filename=filename,note=payload.get("note"))
            if path and path.is_file():
                return self.import_book_bytes(path.read_bytes(),payload.get("name") or path.stem,
                                              filename=path.name,note=payload.get("note"))
        return super().add_book(payload,prepared=prepared)

    def import_book_bytes(self,raw:bytes,name:str,**payload):
        if not isinstance(raw,bytes) or not raw:
            raise ApiError(400,"电子书正文为空")
        filename=safe_filename(Path(str(payload.pop("filename",None) or name+".txt")).name)
        if self.canonical_service is not None:
            snap=self._canonical_call("canonical_import",bookid.decode_book_bytes(raw),name,
                       source=payload.get("source") or "reader",alias=payload.get("alias"))
            result=self.link_canonical(snap["work_id"],note=payload.get("note"))
            return result
        # A stable catalogue identifier, not a real TXT file. Existing import
        # and UI schemas still receive book_path, but all text reads use SQLite.
        virtual=self.books_dir/(f"db-{uuid4().hex[:16]}-"+filename)
        return self.add_book(dict(payload,name=name,book_path=self.store_path(virtual)),
                             prepared=(raw,filename))

    def _prepare_book_update(self,entry,original,payload):
        if self._canonical_ref(original):
            if ("book_path" in payload and self.resolve_user_path(entry.get("book_path"))!=self.resolve_user_path(original.get("book_path"))):
                raise ApiError(409,"统一书库正文必须通过权威编辑接口修改")
            return
        if "book_path" not in payload or self.resolve_user_path(entry.get("book_path"))==self.resolve_user_path(original.get("book_path")):
            return
        path=self.resolve_user_path(entry.get("book_path"))
        if not path or not path.is_file():
            raise ApiError(404,"新的电子书文件不存在，保留当前数据库正文")
        start=signature(path)
        raw=path.read_bytes()
        if signature(path)!=start:
            raise ApiError(409,"文件正在更新，请稍后再试")
        with self.connection() as db:
            row=self._write_current(db,entry,bookid.decode_book_bytes(raw),filename=path.name)
            entry["content"]=self._summary(row)

    def _import_book_files(self,files_root,books):
        root=(Path(files_root)/"books").resolve()
        if self.canonical_service is not None:
            mapping={}
            seen={}
            for book in list(books):
                raw_path=Path(str(book.get("book_path") or ""))
                path=(Path(files_root)/raw_path).resolve() if not raw_path.is_absolute() else None
                if path and path.is_relative_to(root) and path.is_file() and not path.is_symlink():
                    prior=str(book["id"])
                    raw=path.read_bytes()
                    snap=self._canonical_call("canonical_import",bookid.decode_book_bytes(raw),
                            book.get("name") or path.stem,source="sync")
                    row=self._view_row(snap,book)
                    self._remember_snapshot(snap)
                    mapping[prior]=row["id"]
                    book.clear();book.update(row)
                key=book["id"]
                if key in seen:
                    existing=seen[key]
                    existing["legacy_ids"]=list(dict.fromkeys((existing.get("legacy_ids") or [])+(book.get("legacy_ids") or [])))
                    if existing.get("audio_dir")!=book.get("audio_dir"):
                        # Never silently drop a distinctly referenced corpus.
                        raise ApiError(409,"导入书籍内容重复但语料目录不同，请按本机书目同步语料")
                    books.remove(book)
                else:seen[key]=book
            return mapping
        with self.connection() as db:
            for book in books:
                raw_path=Path(str(book.get("book_path") or ""))
                if raw_path.is_absolute():continue
                path=(Path(files_root)/raw_path).resolve()
                if path.is_relative_to(root) and path.is_file() and not path.is_symlink():
                    raw=path.read_bytes()
                    row=self._write_current(db,book,bookid.decode_book_bytes(raw),filename=path.name)
                    book["content"]=self._summary(row)
                    self._content_cache.pop(book["id"],None)
        return True

    def delete_book(self,book_id):
        with self.lock:
            book=self.get_book_raw(book_id)
            if self.canonical_service is not None:
                raise ApiError(409,"整书删除必须从书库管理先核验正文、新旧语料及清洗库归属，再明确确认")
            result=super().delete_book(book_id)
            with self.connection() as db:
                for table,column in (("shelf_speech","book"),("shelf_sentence_audio","book"),
                                     ("corrections","book"),("edited_positions","book"),
                                     ("clip_files","book"),("sections","book"),("editions","id")):
                    db.execute(f"DELETE FROM {table} WHERE {column}=?",(book_id,))
            return result

    def audit_obsolete_texts(self,extra_referenced_paths=()):
        """Report generated-looking unused files only. Never remove files here."""
        with self.lock:
            refs={self.resolve_user_path(b.get("book_path")) for b in read_json_file(self.books_file,{}).get("books",[])}
            refs.update(Path(p).resolve() for p in extra_referenced_paths)
            rows=[]
            root=self.books_dir.resolve()
            for path in self.books_dir.glob("*.txt"):
                if path.is_symlink() or not path.is_file() or not path.resolve().is_relative_to(root):
                    continue
                if path.name.startswith(("edition-","published-","revision-")):
                    rows.append({"path":str(path.resolve()),"bytes":path.stat().st_size,
                                 "referenced":path.resolve() in refs,"safe_to_delete":False})
            return rows

    def link_version(self, key, parent):
        if self.canonical_service is not None:
            if self._resolve_reader_id(key)==self._resolve_reader_id(parent):return {"work_id":self._resolve_reader_id(key)}
            raise ApiError(409,"不同权威正文不能仅凭相似度合并；请确认版本来源")
        with self.lock:
            base = self.get_book_raw(parent)
            uid = portable.work_id(portable.revision(self,base),base.get("work_id"))
            self._save_book_fields(key,work_id=uid)
            return {"work_id":uid}

    def build_export(self, full=False, ids=None, kind=None):
        self.ensure_canonical_views()
        if ids is not None:ids=[self._resolve_reader_id(x) for x in ids]
        with self.lock:
            return portable.build(self,kind or ("full" if full else "meta"),ids)

    def import_zip(self, zip_path, mode="merge"):
        self.ensure_canonical_views()
        with self.lock:
            result = super().import_zip(zip_path, mode)
            self.clips.next_scan = 0
            return result

    def _index(self, db, book):
        key=book["id"]
        row=db.execute("SELECT * FROM editions WHERE id=?",(key,)).fetchone()
        if row and row["managed"]:
            stored=self._summary(row)
            if (stored.get("md5_version")!=bookid.MD5_VERSION or
                stored.get("splitter_version")!=bookid.SPLITTER_VERSION):
                text=self._stored_text(db,row)
                if len(text.encode("utf8"))!=row["content_size"]:
                    raise ApiError(503,"阅读数据库正文校验失败")
                summary=self._content_summary(book,text,time.time_ns(),stored.get("file_name"))
                if summary["file_md5"]!=stored.get("file_md5"):
                    raise ApiError(503,"阅读数据库正文校验失败")
                # Re-index from the authoritative text after parser upgrades.
                # A changed chapter structure invalidates stale positions.
                _,sections,_=split_document(text)
                old=[tuple(r) for r in db.execute("SELECT seq,title,volume,prefix,body FROM sections WHERE book=? ORDER BY seq",(key,))]
                revision=row["revision"] if old==sections else None
                row=self._write_current(db,book,text,revision=revision,filename=stored.get("file_name"))
            return row
        path=self.resolve_user_path(book.get("book_path"))
        if not path or not path.is_file():
            # Recover a legacy indexed copy only when its full text/content
            # identity proves it is the authoritative current book, not history.
            prior=book.get("content") or {}
            if not row or not prior.get("text_md5") or not prior.get("book_md5"):
                raise ApiError(404,"找不到当前电子书正文")
            text=self._stored_text(db,row)
            summary=self._content_summary(book,text,time.time_ns())
            if any(summary.get(k)!=prior.get(k) for k in ("text_md5","book_md5")):
                raise ApiError(409,"旧数据库正文未能确认属于当前版本，未覆盖原数据")
            return self._write_current(db,book,text,revision=row["revision"])
        sig=signature(path)
        text=bookid.decode_book_bytes(path.read_bytes()).replace("\r\n","\n").replace("\r","\n")
        if signature(path)!=sig:
            raise ApiError(409,"文件正在更新，请稍后再试")
        preserved=row["revision"] if row and row["signature"]==sig and self._stored_text(db,row)==text else sha(text)
        return self._write_current(db,book,text,revision=preserved,filename=path.name)

    def corpus_identity_for_book(self,book,refresh=False):
        """Reuse only a chapter identity whose exact current SQL revision matches.

        The full canonical snapshot reparses every sentence under BEGIN
        IMMEDIATE. A directory/matrix query needs no text or mutation.
        """
        ref=self._canonical_ref(book)
        if not ref or not callable(getattr(self.canonical_service,"canonical_summary",None)):
            return super().corpus_identity_for_book(book,refresh=refresh)
        try:
            current=self._canonical_call("canonical_summary",ref)
        except ApiError:
            return super().corpus_identity_for_book(book,refresh=refresh)
        cached=self._canonical_rows.get(ref) or {}
        candidates=[]
        if cached.get("revision")==current.get("revision"):candidates.append(cached.get("identity"))
        if book.get("revision")==current.get("revision"):candidates.append(book.get("content"))
        if current.get("complete") and current.get("revision"):
            for identity in candidates:
                if (not isinstance(identity,dict) or not isinstance(identity.get("chapters"),list)
                        or not identity["chapters"] or identity.get("book_md5")!=current.get("book_md5")
                        or identity.get("file_md5")!=current.get("file_md5")
                        or identity.get("text_md5")!=current.get("text_md5")
                        or identity.get("md5_version")!=bookid.MD5_VERSION
                        or identity.get("splitter_version")!=bookid.SPLITTER_VERSION):
                    continue
                snap=dict(current,identity=identity)
                self._remember_snapshot(snap)
                return self._snapshot_summary(snap),""
        # Changed/unknown revision or incomplete source: retain old exact
        # identity behavior, never display another edition's text/coverage.
        return super().corpus_identity_for_book(book,refresh=refresh)

    def book_content_identity(self,book,refresh=False):
        if self._canonical_ref(book):return self._snapshot_summary(self._snapshot_for(book))
        with self.lock,self.connection() as db:
            row=self._index(db,book)
            return dict(self._summary(row))

    @staticmethod
    def _content_version(snap):
        # Remote split proofs must still be restored and verified in full.
        if not snap.get("complete") or not snap.get("revision") or snap.get("remote_split"):
            return None
        return tuple(snap.get(k) for k in (
            "work_id", "revision", "book_md5", "file_md5", "text_md5",
            "tts_book_id", "splitter_signature", "size",
        ))

    def _load_content(self,book,refresh=False):
        with self.lock:
            ref=self._canonical_ref(book)
            if ref:
                key=book["id"]
                cached=self._content_cache.get(key)
                if (not refresh and cached and cached.get("canonical_version")
                        and callable(getattr(self.canonical_service,"canonical_summary",None))):
                    current=self._canonical_call("canonical_summary",ref)
                    if self._content_version(current)==cached["canonical_version"]:
                        self._content_cache[key]=self._content_cache.pop(key)
                        return cached
                snap=self._snapshot_for(book)
                summary=self._snapshot_summary(snap)
                sig=(summary["file_size"],summary["file_mtime_ns"])
                # The authoritative snapshot already parsed and fingerprinted the text.
                parsed=snap.get("parsed")
                if snap.get("remote_split"):
                    chapters=snap["registered_chapters"]
                elif parsed is not None and snap.get("identity"):
                    chapters=[dict(index=i,title=c.get("title") or "",sentences=bookid.chapter_sentences(c))
                              for i,c in enumerate(parsed["chapters"])]
                else:
                    built=bookid.book_identity_for(snap["text"],snap.get("title") or book.get("name") or "",
                                                   summary.get("file_md5") or "")
                    parsed,chapters=built["parsed"],built["chapters"]
                result=dict(sig=sig,summary=summary,chapters=chapters,parsed=parsed,
                            book_id=snap["tts_book_id"],text=snap["text"])
                self._content_cache.pop(key,None)
                version=self._content_version(snap)
                if version and summary["file_size"] <= CONTENT_CACHE_SOURCE_BYTES:
                    result["canonical_version"]=version
                    self._content_cache[key]=result
                    while (len(self._content_cache)>8 or
                           sum(v["summary"]["file_size"] for v in self._content_cache.values()) > CONTENT_CACHE_SOURCE_BYTES):
                        self._content_cache.pop(next(iter(self._content_cache)))
                return result
            return super()._load_content(book,refresh=refresh)

    def _after_db_change(self,book,row,**fields):
        self._content_cache.pop(book["id"],None)
        self.clips.next_scan=0
        actual=self._managed_row(book)
        if actual is None or actual["revision"]!=row["revision"]:
            return
        try:
            self._save_book_fields(book["id"],content=self._summary(actual),updated_at=now_iso(),**fields)
        except OSError:
            # JSON metadata is a mirror. The committed SQLite current body and
            # hash remain authoritative and recoverable on the next query.
            logging.getLogger(__name__).warning("Reading catalogue mirror update failed",exc_info=True)

    def replace_book_text(self,book,text,*,expected_md5=None,expected_old_md5=None,db=None):
        """Atomic current edition replacement; callers can own a SQLite transaction."""
        def change(conn):
            row=self._index(conn,book)
            before=self._summary(row)
            if expected_old_md5 is not None and before["book_md5"]!=expected_old_md5:
                raise ApiError(409,"阅读正文版本已改变")
            updated=self._write_current(conn,book,text,filename=before.get("file_name"))
            if expected_md5 is not None and self._summary(updated)["book_md5"]!=expected_md5:
                raise ApiError(409,"阅读修订正文MD5不匹配")
            return updated
        with self.lock:
            if db is not None:
                return change(db)
            with self.connection() as conn:
                updated=change(conn)
            self._after_db_change(book,updated)
            return updated

    def edition(self, key):
        if self.canonical_service is not None:
            from .manage_catalog import reader_row
            book,header,_=reader_row(self,key)
        else:
            book=self.get_book_raw(key);header=None
        if header is not None and self._canonical_ref(book):
            from ebook_crawler.canonical import reader_snapshot
            try:snap=reader_snapshot(self.canonical_service,header["work_id"])
            except Exception as exc:
                from ebook_crawler.errors import ApiError as CrawlError
                if isinstance(exc,CrawlError):raise ApiError(exc.status_code,exc.message) from exc
                raise
            chapters=[dict(c,sentence_lines=c.get("sentence_lines") if snap.get("remote_split") else bookid.chapter_sentence_lines(c)) for c in snap.get("chapters",[])]
            with self.connection() as db:
                changes=[list(x) for x in db.execute("SELECT chapter,position FROM edited_positions WHERE book=?",(book["id"],))]
            edition=dict(self._canonical_payload(snap),chapters=chapters,volumes=snap.get("volumes",[]),changes=changes)
            from .local_occurrence import remember_edition
            remember_edition(self,book["id"],edition)
            from . import edit_audio
            with self.connection() as db:
                plans=edit_audio.load(db,book["id"],snap["revision"])["chapters"]
            for ci,plan in plans.items():
                edit_audio.apply_layout(chapters[int(ci)],plan)
            return edition
        with self.lock, self.connection() as db:
            row = self._index(db, self.get_book_raw(key))
            chapters = [dict(x) for x in db.execute(
                "SELECT title,volume AS vol,body AS text FROM sections WHERE book=? ORDER BY seq", (key,))]
            for chapter in chapters:
                chapter["sentence_lines"] = bookid.chapter_sentence_lines(chapter)
            changes = [list(x) for x in db.execute(
                "SELECT chapter,position FROM corrections WHERE book=? UNION SELECT chapter,position FROM edited_positions WHERE book=?", (key,key))]
            return {"chapters": chapters, "volumes": json.loads(row["volumes"]),
                    "revision": row["revision"], "changes": changes}

    def _commit_canonical(self,book,snapshot,text):
        result=self._canonical_call("canonical_commit",book["canonical_ref"],snapshot["revision"],text)
        self._remember_snapshot(result)
        self._content_cache.pop(book["id"],None)
        self.clips.next_scan=0
        try:
            self._save_book_fields(book["id"],content=self._snapshot_summary(result),revision=result["revision"],
                book_id=result["book_id"],tts_book_id=result["tts_book_id"],
                book_md5=result["book_md5"],remote_split=bool(result.get("remote_split")),updated_at=result.get("updated_at") or now_iso())
        except OSError:
            logging.getLogger(__name__).warning("Canonical reader metadata mirror update failed",exc_info=True)
        return result

    def adopt_remote_split(self,book,remote,*,expected_revision=None):
        """Stable work, exact same raw source; update only pinned geometry and isolate media."""
        from ebook_crawler.canonical import install_split_contract
        from . import split_contract
        if not self._canonical_ref(book):raise ApiError(409,"旧书没有规范SQL来源，不能自动升级分句")
        with self.sync_guard,self.lock:
            if self._running_sync_jobs_locked() or self._queued_sync_jobs_locked():raise ApiError(409,"已有同步任务，暂不能更新分句")
            before=self._snapshot_for(book)
            if expected_revision is not None and before["revision"]!=expected_revision:
                raise ApiError(409,"本地正文或分句版本已经变化，请重新核验")
            try:proof=split_contract.validate(before["text"].encode("utf8"),remote)
            except (ValueError,TypeError,KeyError,UnicodeError) as exc:raise ApiError(409,str(exc)) from exc
            if proof["book_id"]==before["book_id"]:return False
            # Read and plan bookmarks before committing; an unreadable store must not be overwritten.
            marks=self._read_bookmark_store();old_chapters=before["chapters"];old_registered=before.get("registered_chapters")
            from bisect import bisect_right
            changed=False;new_parsed,new_registered=split_contract.restore(before["text"],proof)
            for key in {"lib:"+str(book["id"]),*("lib:"+str(x) for x in book.get("legacy_ids",[]))}:
                records=marks.get("items",{}).get(key)
                if not isinstance(records,list):continue
                for item in records:
                    if not isinstance(item,dict):continue
                    try:
                        chapter=int(item["chapter"]);pos=int(item["sentence"]);body=old_chapters[chapter]["text"]
                        if chapter<0 or pos<0:raise ValueError()
                        old=old_registered[chapter]["sentences"] if old_registered else bookid.chapter_sentences(old_chapters[chapter])
                        if old[pos]!=item.get("text"):raise ValueError()
                        off=split_contract.offsets_for(body,old,complete=False)[pos][0];spans=proof["offsets"][chapter]
                        new_pos=bisect_right([r[0] for r in spans],off)-1
                        if new_pos<0 or not spans[new_pos][0]<=off<spans[new_pos][1]:raise ValueError()
                        item.update(previous_text=item.get("text"),sentence=new_pos,text=new_registered[chapter]["sentences"][new_pos],geometry_book_id=proof["book_id"],source_offset=off,createdAt=now_iso());item.pop("split_migration_unresolved",None)
                    except (ValueError,TypeError,IndexError,KeyError):
                        # Keep the record and chapter, but never silently jump to an unrelated sentence.
                        item.update(split_migration_unresolved=True,geometry_book_id=proof["book_id"],createdAt=now_iso())
                    changed=True
            try:result=install_split_contract(self.canonical_service,book["canonical_ref"],remote,before["revision"])
            except Exception as exc:
                from ebook_crawler.errors import ApiError as CrawlError
                if isinstance(exc,CrawlError):raise ApiError(exc.status_code,exc.message) from exc
                raise
            if not result.get("split_changed"):return False
            previous=book.get("audio_dir");new_audio=self.readaloud_dir/(safe_filename(str(book["id"]))+"-"+result["book_id"]+".readaloud")
            historical=list(book.get("previous_audio_dirs") or [])
            if previous and previous not in historical:historical.append(previous)
            self._remember_snapshot(result);self._content_cache.pop(book["id"],None);self.clips.next_scan=0
            self._save_book_fields(book["id"],content=self._snapshot_summary(result),book_id=result["book_id"],tts_book_id=result["tts_book_id"],book_md5=result["book_md5"],remote_split=True,revision=result["revision"],audio_dir=self.store_path(new_audio),previous_audio_dirs=historical)
            if changed:write_json_file(self.bookmarks_file,marks,backup=False)
            return True

    def resolve_audio(self,book,*,canonical_header=None):
        # Derived from authoritative split state. Read-only callers already
        # holding a consistent SQL header must not reacquire the writer lock.
        if self._canonical_ref(book):
            current=canonical_header if canonical_header is not None else self._canonical_call("canonical_summary",book["canonical_ref"])
            if canonical_header is not None and current.get("work_id")!=book["canonical_ref"]:
                raise ApiError(409,"音频目录书目身份不匹配")
            if current.get("remote_split"):
                return self.readaloud_dir/(safe_filename(str(book["id"]))+"-"+current["book_id"]+".readaloud")
        return super().resolve_audio(book)

    @staticmethod
    def _carry_audio(db,key,old,new,changed=-1):
        db.execute("""INSERT OR REPLACE INTO shelf_sentence_audio
            SELECT book,?,chapter,position,original_asset,replacement FROM shelf_sentence_audio
            WHERE book=? AND revision=? AND chapter<>?""",(new,key,old,changed))

    def replacement(self,speaker,key,revision,chapter,position,asset):
        with self.connection() as db:
            row=db.execute("""SELECT replacement FROM shelf_sentence_audio
                WHERE book=? AND revision=? AND chapter=? AND position=? AND original_asset=?""",
                (key,revision,chapter,position,asset)).fetchone()
        return row[0] if row and speaker.path(row[0]).is_file() else None

    def _canonical_edit(self,book,data):
        with self.lock:
            snap=self._snapshot_for(book)
            if not snap.get("complete") or data.get("revision")!=snap["revision"]:
                raise ApiError(409,"当前书籍未完成或正文版本已变化，请重新打开")
            chapter,pos=data.get("chapter"),data.get("position")
            if type(chapter) is not int or not 0<=chapter<len(snap["chapters"]):
                raise ApiError(400,"章节无效")
            _,rows,tail=split_document(snap["text"])
            target=rows[chapter]
            action=data.get("action","replace")
            if action=="chapter":pos=0
            from . import edit_audio
            with self.connection() as db:
                state=edit_audio.load(db,book["id"],snap["revision"])
            plan=state["chapters"].get(str(chapter))
            old=snap["chapters"][chapter]
            lines=(plan or {}).get("lines") or old.get("sentence_lines") or bookid.chapter_sentence_lines(old)
            # Older API clients may address the authoritative split directly.
            if plan and plan["pending"] and action!="chapter" and type(pos) is int and pos>=0:
                shown=edit_audio.flat(lines)
                if (pos>=len(shown) or shown[pos]!=data.get("old")) and "voice" not in data:
                    lines=plan["target"]
            body=replace_sentence(target[4],pos,data.get("old"),data.get("text"),action,pinned=edit_audio.flat(lines))
            if body==target[4]:
                response=dict(self._canonical_payload(snap),body=body,sentence_lines=lines)
                edit_audio.apply_layout(response,plan)
                return response
            text="".join(prefix+(body if seq==chapter else old) for seq,_,_,prefix,old in rows)+tail
            result=self._commit_canonical(book,snap,text)
            with self.connection() as db:
                db.execute("INSERT OR IGNORE INTO edited_positions VALUES(?,?,?)",(book["id"],chapter,pos))
                self._carry_audio(db,book["id"],snap["revision"],result["revision"],chapter)
                updated=edit_audio.record(self,db,book,snap,result,state,lines,data)
            return dict(self._canonical_payload(result),**updated)

    def _canonical_rename_heading(self,book,data):
        with self.lock:
            snap=self._snapshot_for(book)
            if not snap.get("complete") or data.get("revision")!=snap["revision"]:
                raise ApiError(409,"当前书籍未完成或正文版本已变化，请重新打开")
            chapter,kind,name=data.get("chapter"),data.get("kind"),data.get("text")
            if type(chapter) is not int or not 0<=chapter<len(snap["chapters"]) or kind not in ("chapter","volume"):
                raise ApiError(400,"章节或类型无效")
            if not isinstance(name,str) or not name.strip() or len(name.splitlines())!=1 or len(name)>60:
                raise ApiError(400,"请输入单行标题，最多60字")
            name=" ".join(name.split())
            original=snap["text"]
            headings={}
            parsed=bookid.parse_book(original,headings=headings)
            vol=parsed["chapters"][chapter]["vol"]
            if kind=="volume" and vol<0:raise ApiError(400,"当前章节没有卷")
            target=parsed["volumes"][vol] if kind=="volume" else parsed["chapters"][chapter]
            if target["title"]!=data.get("old"):raise ApiError(409,"标题已变化，请重新打开")
            line=headings.get((kind,vol if kind=="volume" else chapter))
            lines=original.split("\n")
            if line is None:
                if chapter!=0 or vol>=0:raise ApiError(400,"该章没有独立标题行")
                lines.insert(0,name)
            else:lines[line]=lines[line].replace(lines[line].strip(),name,1)
            text="\n".join(lines)
            target["title"]=name
            if kind=="volume" and ("chapter",chapter) not in headings and parsed["chapters"][chapter]["title"]==data["old"]:
                parsed["chapters"][chapter]["title"]=name
            if bookid.parse_book(text)!=parsed:
                raise ApiError(400,"新标题会改变卷章结构，请保留编号前缀")
            result=self._commit_canonical(book,snap,text)
            with self.connection() as db:
                self._carry_audio(db,book["id"],snap["revision"],result["revision"])
                db.execute("UPDATE reader_edits SET revision=? WHERE book=? AND revision=?",
                           (result["revision"],book["id"],snap["revision"]))
            return dict(self._canonical_payload(result),title=result["chapters"][chapter]["title"],
                        volume=result["volumes"][vol]["title"] if vol>=0 else None)

    def update_book(self,book_id,payload):
        with self.lock:
            book=self.get_book_raw(book_id)
            if self._canonical_ref(book):
                snap=self._snapshot_for(book)
                payload=dict(payload)
                title=payload.pop("name",None)
                if title and title!=snap.get("title"):
                    result=self._canonical_call("canonical_rename_title",book["canonical_ref"],snap["revision"],title)
                    self._remember_snapshot(result)
                    self._save_book_fields(book["id"],name=result["title"])
                if "book_path" in payload and self.resolve_user_path(payload["book_path"])!=self.resolve_user_path(book["book_path"]):
                    raise ApiError(409,"统一正文不能改为外部文件路径，请通过权威编辑接口")
                payload.pop("book_path",None)
                return super().update_book(book["id"],payload)
            return super().update_book(book_id,payload)

    def push_ebook(self,service_id,book_id):
        book=self.get_book_raw(book_id)
        if self._canonical_ref(book) and not self._snapshot_for(book).get("complete"):
            raise ApiError(409,"书籍章节未完成，不能提交合成")
        return super().push_ebook(service_id,book["id"])

    def rename_heading(self, key, data):
        book=self.get_book_raw(key)
        if self._canonical_ref(book):return self._canonical_rename_heading(book,data)
        if self.canonical_service is not None:raise ApiError(409,"旧阅读版本未完成统一书库迁移，请先核对")
        chapter, kind = data.get("chapter"), data.get("kind")
        name = data.get("text")
        if type(chapter) is not int or chapter < 0 or kind not in ("chapter", "volume"):
            raise ApiError(400, "章节或卷无效")
        if not isinstance(name, str) or not name.strip() or len(name.splitlines()) != 1 or len(name) > 60:
            raise ApiError(400, "请输入单行标题，最多 60 字")
        name = " ".join(name.split())
        with self.lock, self.connection() as db:
            book = self.get_book_raw(key)
            row = self._index(db, book)
            if data.get("revision") != row["revision"]:
                raise ApiError(409, "书籍已更新，请重新打开后再修改")
            original = self._stored_text(db,row)
            headings = {}
            parsed = bookid.parse_book(original, headings=headings)
            chapters = parsed["chapters"]
            if chapter >= len(chapters):
                raise ApiError(404, "章节不存在")
            vol = chapters[chapter]["vol"]
            if kind == "volume" and vol < 0:
                raise ApiError(400, "当前章节没有卷")
            target = parsed["volumes"][vol] if kind == "volume" else chapters[chapter]
            if target["title"] != data.get("old"):
                raise ApiError(409, "标题已更改，请重新打开")
            line = headings.get((kind, vol if kind == "volume" else chapter))
            lines = original.split("\n")
            if line is None:
                if chapter != 0 or vol >= 0:
                    raise ApiError(400, "卷首没有独立章名，请修改卷名")
                lines.insert(0, name)
            else:
                lines[line] = lines[line].replace(lines[line].strip(), name, 1)
            text = "\n".join(lines)
            # A valid edit must round-trip through the TXT parser without changing any body.
            target["title"] = name
            if kind == "volume" and ("chapter", chapter) not in headings and chapters[chapter]["title"] == data["old"]:
                chapters[chapter]["title"] = name
            if bookid.parse_book(text) != parsed:
                raise ApiError(400, "新标题会改变分章，请保留“第一章”或“第一卷”等前缀并缩短标题")
            uid=book.get("work_id") or portable.work_id(self._summary(row)["book_md5"])
            indexed=self._write_current(db,book,text,filename=self._summary(row).get("file_name"))
            response={"revision":indexed["revision"],"title":chapters[chapter]["title"],
                      "volume":parsed["volumes"][vol]["title"] if vol>=0 else None}
        with self.lock:
            self._after_db_change(book,indexed,work_id=uid)
        return response

    def edit(self, key, data):
        book=self.get_book_raw(key)
        if self._canonical_ref(book):return self._canonical_edit(book,data)
        if self.canonical_service is not None:raise ApiError(409,"旧阅读版本未完成统一书库迁移，请先核对")
        chapter, pos = data.get("chapter"), data.get("position")
        if type(chapter) is not int:
            raise ApiError(400, "章节无效")
        with self.lock, self.connection() as db:
            book = self.get_book_raw(key)
            row = self._index(db, book)
            if data.get("revision") != row["revision"]:
                raise ApiError(409, "书籍已更新，请重新打开后再修改")
            target = db.execute("SELECT body FROM sections WHERE book=? AND seq=?",
                                (key, chapter)).fetchone()
            if not target:
                raise ApiError(404, "章节不存在")
            action = data.get("action", "replace")
            if action == "chapter":
                pos = 0
            body = replace_sentence(target[0], pos, data.get("old"), data.get("text"), action)
            if body == target[0]:
                return {"revision": row["revision"], "body": body,
                        "sentence_lines": bookid.chapter_sentence_lines({"text": body})}
            original_structure=[tuple(r) for r in db.execute("SELECT seq,title,volume,prefix,body FROM sections WHERE book=? ORDER BY seq",(key,))]
            proposed=[(seq,title,vol,prefix,body if seq==chapter else previous)
                      for seq,title,vol,prefix,previous in original_structure]
            text="".join(prefix+part for _,_,_,prefix,part in proposed)+row["tail"]
            volumes,parsed_rows,tail=split_document(text)
            if (any(a[:3]!=b[:3] or (a[0]!=chapter and a[4]!=b[4])
                    for a,b in zip(parsed_rows,proposed))
                    or len(parsed_rows)!=len(proposed) or volumes!=json.loads(row["volumes"])
                    or "".join(p+b for _,_,_,p,b in parsed_rows)+tail!=text):
                raise ApiError(400,"修改改变分章结构，未保存正文")
            revision=uuid4().hex
            stamp=max(time.time_ns(),row["content_mtime_ns"]+1)
            prior=self._summary(row)
            summary=self._content_summary(book,text,stamp,prior.get("file_name"))
            # The parser may move indentation/blank separators into prefixes,
            # while keeping all chapter bodies except the edited one unchanged.
            for current,previous in zip(parsed_rows,original_structure):
                if current!=previous:
                    db.execute("UPDATE sections SET prefix=?,body=? WHERE book=? AND seq=?",
                               (current[3],current[4],key,current[0]))
            body=parsed_rows[chapter][4]
            db.execute("UPDATE editions SET signature=?,revision=?,tail=?,content_size=?,content_mtime_ns=?,content_json=? WHERE id=?",
                       ("sqlite:"+revision,revision,tail,summary["file_size"],stamp,json.dumps(summary,ensure_ascii=False),key))
            db.execute("INSERT OR IGNORE INTO edited_positions VALUES(?,?,?)",(key,chapter,pos))
            updated=db.execute("SELECT * FROM editions WHERE id=?",(key,)).fetchone()
            origin=book.get("work_id") or portable.work_id(prior["book_md5"])
            response={"revision":revision,"body":body,"sentence_lines":bookid.chapter_sentence_lines({"text":body})}
        with self.lock:
            self._after_db_change(book,updated,work_id=origin)
        return response

    def publish(self, source, title, text, edition):
        if self.canonical_service is not None:
            try:
                snap=self._canonical_call("canonical_snapshot",str(source).removeprefix("clean:"))
            except ApiError:
                snap=self._canonical_call("canonical_import",text,title,source="reader")
            result=self.link_canonical(snap["work_id"],note="统一书目 · 阅读库")
            return dict(self._canonical_payload(snap),id=snap["work_id"],created=bool(result.get("added")),name=snap.get("title") or title)
        fingerprint=sha(text)
        with self.lock:
            books=read_json_file(self.books_file,{})["books"]
            for book in books:
                if book.get("source_id")==source and book.get("published_hash")==fingerprint:
                    with self.connection() as db:
                        self._index(db,book)
                    return {"id":book["id"],"created":False,"name":book["name"]}
            if any(b["name"]==title for b in books):
                title+=" · 清洗版 "+fingerprint[:6]
            public=self.import_book_bytes(text.encode("utf8"),title,note="采集台推送 · "+edition)["book"]
            key=public["id"]
            origin=next((b.get("work_id") or portable.work_id(portable.revision(self,b))
                         for b in books if b.get("source_id")==source),None)
            origin=origin or public.get("work_id")
            self._save_book_fields(key,source_id=source,published_hash=fingerprint,work_id=origin)
            with self.connection() as db:
                db.execute("UPDATE editions SET source_id=?,published_hash=? WHERE id=?",(source,fingerprint,key))
            return {"id":key,"created":True,"name":title}


def publish_cleaned(service, shelf, key, fmt):
    from ebook_crawler.errors import ApiError as CrawlError
    book = service.db.get_book(key)
    if not book:
        raise CrawlError("书籍不存在", 404)
    if service.db.active_tasks_for_book(key):
        raise CrawlError("请等当前清洗或抓取任务结束再推送", 409)
    if book["crawled_chapters"] != book["total_chapters"]:
        raise CrawlError("还有未下载的章节，请先补齐", 409)
    text, _ = service.download_info(key, fmt)
    try:
        return shelf.publish(key, book["title"], text, "简体" if fmt == "simplified" else "原版")
    except ApiError as exc:
        raise CrawlError(exc.message, exc.status) from exc

@lru_cache(maxsize=8)
def audio_sentences(body):
    return tuple(bookid.chapter_sentences({"text": body}))


def sentence_audio(shelf,narration,key,data):
    from .book_deletion import audio_access
    with audio_access(shelf,key):
        return _sentence_audio(shelf,narration,key,data)


def _sentence_audio(shelf, narration, key, data):
    """Only the server's registered speech endpoints can receive library text."""
    from copy import copy
    from ebook_crawler.errors import ApiError as SpeechError
    chapter, pos = data.get("chapter"), data.get("position")
    voice = data.get("voice")
    if (type(chapter) is not int or type(pos) is not int or pos < 0
            or not isinstance(voice, str) or not voice.strip()):
        raise ApiError(400, "句子或音色无效")
    # Public compatibility URL now uses exactly the same revision-bound
    # sentence geometry and direct formal lookup as the reader local-first route.
    prepared=None;header=None
    if shelf.canonical_service is not None:
        from .manage_catalog import reader_row
        from .local_occurrence import chapter_geometry
        book,header,_=reader_row(shelf,key);key=book["id"]
        if not header or not header.get("complete"):raise ApiError(409,"书籍章节未完成，不能合成")
        if header.get("revision")!=data.get("revision"):raise ApiError(409,"书籍已更新，请重新打开")
        row={"revision":header["revision"]}
        prepared=chapter_geometry(shelf,book,row["revision"],chapter,target=data.get("prefetch") is True)
        parts=prepared[2]
    else:
        with shelf.lock:
            book=shelf.get_book_raw(key);key=book["id"]
            with shelf.connection() as db:
                row=shelf._index(db,book)
                section=db.execute("SELECT body FROM sections WHERE book=? AND seq=?",(key,chapter)).fetchone()
                parts=audio_sentences(section[0]) if section else []
    if row["revision"]!=data.get("revision"):raise ApiError(409,"书籍已更新，请重新打开")
    if pos>=len(parts):raise ApiError(404,"句子不存在")
    speaker = copy(narration)
    speaker.voice = voice.strip()
    speed = data.get("speed", 1.0)
    if type(speed) not in (int, float) or not 0.25 <= speed <= 4:
        raise ApiError(400, "无效的合成语速")
    speaker.speed = speed
    if data.get("offline"):
        speaker.url=""
    else:
        # This is an atomic configuration read, not a state mutation.
        # Never take the canonical writer lock merely to choose an authorized
        # configured remote endpoint.
        for entry in read_json_file(shelf.services_file,shelf._seed_services()).get("services",[]):
            url=str(entry.get("url") or "").rstrip("/")
            if url and url==data.get("service"):
                speaker.url=url;break
    # A repair is occurrence-scoped; do not overwrite a shared sentence asset.
    if data.get("regenerate") is True:
        import uuid
        from ebook_crawler.narration import digest
        if data.get("offline") or not speaker.url:
            raise ApiError(400, "单句重合成需要在线合成服务")
        text = parts[pos]
        original = speaker.key(text)
        replacement = digest("occurrence-repair", key, row["revision"], chapter, pos, original, uuid.uuid4().hex)
        seed = uuid.uuid4().int % (2**31)
        try:
            speaker.render(replacement, text, force=True, seed=seed)
        except SpeechError as exc:
            raise ApiError(exc.status_code, exc.message) from exc
        with shelf.lock, shelf.connection() as db:
            current_book=shelf.get_book_raw(key)
            current=(shelf._snapshot_for(current_book) if shelf._canonical_ref(current_book)
                     else shelf._index(db,current_book))
            if current["revision"] != data.get("revision"):
                raise ApiError(409, "书籍已更新，请重新选择句子")
            db.execute("INSERT OR IGNORE INTO shelf_speech VALUES(?,?)", (key, replacement))
            db.execute("INSERT OR REPLACE INTO shelf_sentence_audio VALUES(?,?,?,?,?,?)",
                       (key, current["revision"], chapter, pos, original, replacement))
        return {"key": replacement, "replaced": True}
    # Scan cached sentences together, but keep each request to at most one TTS call.
    batch = data.get("prefetch") is True
    requested = False
    for index in range(pos, min(len(parts), pos + 64)):
        text = parts[index]
        asset = speaker.key(text)
        override = shelf.replacement(speaker,key,row["revision"],chapter,index,asset)
        if override:
            if not batch:
                return {"key": override}
            continue
        if prepared is not None:
            from .local_occurrence import lookup_prepared
            hit=lookup_prepared(shelf,narration,book,header,dict(data,position=index),prepared[0],prepared[1][index*16:index*16+16].hex(),text=text,strict_voice=True)
            clip={k:v for k,v in hit.items() if k in ("url","key","start_ms","end_ms")} if hit.get("found") else None
            if clip:clip.setdefault("key",asset)
            else:
                clip=shelf.clips.find_compatible(asset,key,allow_legacy_scan=not batch and not data.get("skip_formal_clip"))
        else:
            # Independent legacy editor keeps its existing clip-cache contract.
            clip=None if data.get("skip_formal_clip") else shelf.clips.find(asset,key)
        if not clip:
            try:
                requested = speaker.render(asset, text)
            except SpeechError as exc:
                raise ApiError(exc.status_code, exc.message) from exc
            with shelf.connection() as db:
                db.execute("INSERT OR IGNORE INTO shelf_speech VALUES(?,?)", (key,asset))
        if not batch:
            return clip or {"key": asset}
        if requested:
            break
    return {"next": index + 1, "total": len(parts), "requested": int(requested)}

"""SQLite reading editions with independent, versioned TXT files for legacy sync."""
from contextlib import contextmanager, closing
from hashlib import sha256
from functools import lru_cache
import json
from pathlib import Path
import sqlite3
from uuid import uuid4

from . import bookid, portable
from .clips import ClipIndex
from .server import ApiError, Library, now_iso, read_json_file

SCHEMA = """
CREATE TABLE IF NOT EXISTS shelf_speech(
    book TEXT, asset TEXT, PRIMARY KEY(book, asset)
);
CREATE TABLE IF NOT EXISTS editions(
    id TEXT PRIMARY KEY, signature TEXT NOT NULL, revision TEXT NOT NULL,
    volumes TEXT NOT NULL, tail TEXT NOT NULL, source_id TEXT, published_hash TEXT
);
CREATE INDEX IF NOT EXISTS by_source ON editions(source_id, published_hash);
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


def replace_sentence(body, pos, old, new, action="replace"):
    if action not in ("replace", "before", "after", "delete", "chapter"):
        raise ApiError(400, "未知的正文编辑操作")
    if not isinstance(new, str) or (new != "" if action == "delete" else not new.strip()):
        raise ApiError(400, "请填写正文，删除请使用删除本句")
    new = new.replace("\r\n", "\n").replace("\r", "\n")
    if action == "chapter":
        return new
    if type(pos) is not int or pos < 0:
        raise ApiError(400, "句子位置无效")
    before = bookid.chapter_sentences({"text": body})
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
    def __init__(self, directory):
        super().__init__(directory)
        self.sqlite = self.dir / "reading.sqlite3"
        with self.connection() as db:
            db.executescript(SCHEMA)
        self.clips = ClipIndex(self)

    @contextmanager
    def connection(self):
        with closing(sqlite3.connect(self.sqlite, timeout=15)) as db:
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA foreign_keys=ON")
            with db:
                yield db

    def add_book(self, payload):
        result = super().add_book(payload)
        key = result["book"]["id"]
        book = self.get_book_raw(key)
        md5 = self._cached_identity(book).get("book_md5")
        if md5:
            uid = portable.work_id(md5)
            self._save_book_fields(key,work_id=uid)
            result["book"]["work_id"] = uid
        return result

    def link_version(self, key, parent):
        with self.lock:
            base = self.get_book_raw(parent)
            uid = portable.work_id(portable.revision(self,base),base.get("work_id"))
            self._save_book_fields(key,work_id=uid)
            return {"work_id":uid}

    def build_export(self, full=False, ids=None, kind=None):
        with self.lock:
            return portable.build(self,kind or ("full" if full else "meta"),ids)

    def import_zip(self, zip_path, mode="merge"):
        with self.lock:
            result = super().import_zip(zip_path, mode)
            self.clips.next_scan = 0
            return result

    def _index(self, db, book):
        key = book["id"]
        path = self.resolve_user_path(book["book_path"])
        if not path or not path.is_file():
            raise ApiError(404, "找不到电子书文件")
        sig = signature(path)
        row = db.execute("SELECT * FROM editions WHERE id=?", (key,)).fetchone()
        if row and row["signature"] == sig:
            return row
        text = bookid.decode_book_bytes(path.read_bytes())
        volumes, sections, tail = split_document(text)
        if signature(path) != sig:
            raise ApiError(409, "文件正在更新，请稍后再试")
        db.execute("""INSERT INTO editions(id,signature,revision,volumes,tail,source_id,published_hash)
            VALUES(?,?,?,?,?,?,?) ON CONFLICT(id) DO UPDATE SET
            signature=excluded.signature,revision=excluded.revision,volumes=excluded.volumes,
            tail=excluded.tail,source_id=excluded.source_id,published_hash=excluded.published_hash""",
            (key, sig, sha(text), json.dumps(volumes, ensure_ascii=False), tail,
             book.get("source_id"), book.get("published_hash")))
        db.execute("DELETE FROM sections WHERE book=?", (key,))
        db.executemany("INSERT INTO sections VALUES(?,?,?,?,?,?)",
                       ((key, *section) for section in sections))
        return db.execute("SELECT * FROM editions WHERE id=?", (key,)).fetchone()

    def edition(self, key):
        with self.lock, self.connection() as db:
            row = self._index(db, self.get_book_raw(key))
            chapters = [dict(x) for x in db.execute(
                "SELECT title,volume AS vol,body AS text FROM sections WHERE book=? ORDER BY seq", (key,))]
            changes = [list(x) for x in db.execute(
                "SELECT DISTINCT chapter,position FROM corrections WHERE book=?", (key,))]
            return {"chapters": chapters, "volumes": json.loads(row["volumes"]),
                    "revision": row["revision"], "changes": changes}

    def rename_heading(self, key, data):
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
            source = self.resolve_user_path(book["book_path"])
            original = bookid.decode_book_bytes(source.read_bytes()).replace("\r\n", "\n").replace("\r", "\n")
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
            if signature(source) != row["signature"]:
                raise ApiError(409, "文件已更新，请重新打开")
            uid = book.get("work_id") or portable.work_id(portable.revision(self, book))
            path = self.books_dir / ("edition-" + uuid4().hex + ".txt")
            with path.open("xb") as handle:
                handle.write(text.encode("utf-8"))
            updated = dict(book, book_path=self.store_path(path))
            indexed = self._index(db, updated)
            self._content_cache.pop(key, None)
            self._save_book_fields(key, book_path=updated["book_path"], work_id=uid,
                                   updated_at=now_iso(), content={})
            return {"revision": indexed["revision"], "title": chapters[chapter]["title"],
                    "volume": parsed["volumes"][vol]["title"] if vol >= 0 else None}

    def edit(self, key, data):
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
                return {"revision": row["revision"], "body": body}
            db.execute("UPDATE sections SET body=? WHERE book=? AND seq=?", (body, key, chapter))
            rows = db.execute("SELECT prefix,body FROM sections WHERE book=? ORDER BY seq", (key,))
            text = "".join(a+b for a, b in rows) + row["tail"]
            # Never replace the original file or write to a registered external path.
            revision = uuid4().hex
            path = self.books_dir / ("edition-" + revision + ".txt")
            with path.open("xb") as handle:
                handle.write(text.encode("utf-8"))
            db.execute("UPDATE editions SET revision=?,signature=? WHERE id=?",
                       (revision, signature(path), key))
            db.execute("INSERT INTO corrections VALUES(?,?,?,?,?,?,CURRENT_TIMESTAMP)",
                       (key, revision, chapter, pos,
                        target[0] if action == "chapter" else data["old"], data["text"]))
            origin = book.get("work_id") or portable.work_id(portable.revision(self, book))
            self._content_cache.pop(key, None)
            self._save_book_fields(key, book_path=self.store_path(path), content={}, work_id=origin,
                                   updated_at=now_iso())
            return {"revision": revision, "body": body}

    def publish(self, source, title, text, edition):
        fingerprint = sha(text)
        with self.lock, self.connection() as db:
            books = read_json_file(self.books_file, {})["books"]
            for book in books:
                if book.get("source_id") == source and book.get("published_hash") == fingerprint:
                    self._index(db, book)
                    return {"id": book["id"], "created": False, "name": book["name"]}
            if any(b["name"] == title for b in books):
                title += " · 清洗版 " + fingerprint[:6]
            path = self.books_dir / ("published-" + uuid4().hex + ".txt")
            with path.open("xb") as handle:
                handle.write(text.encode("utf-8"))
            public = self.add_book({"name": title, "book_path": self.store_path(path),
                                    "note": "采集台推送 · " + edition})["book"]
            key = public["id"]
            origin = next((b.get("work_id") or portable.work_id(portable.revision(self,b))
                           for b in books if b.get("source_id")==source), None)
            origin = origin or portable.work_id(portable.revision(self,self.get_book_raw(key)))
            book = self._save_book_fields(key, source_id=source, published_hash=fingerprint,work_id=origin)
            self._index(db, book)
            return {"id": key, "created": True, "name": title}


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


def sentence_audio(shelf, narration, key, data):
    """Only the server's registered speech endpoints can receive library text."""
    from copy import copy
    from ebook_crawler.errors import ApiError as SpeechError
    chapter, pos = data.get("chapter"), data.get("position")
    voice = data.get("voice")
    if (type(chapter) is not int or type(pos) is not int or pos < 0
            or not isinstance(voice, str) or not voice.strip()):
        raise ApiError(400, "句子或音色无效")
    with shelf.lock, shelf.connection() as db:
        row = shelf._index(db, shelf.get_book_raw(key))
        if row["revision"] != data.get("revision"):
            raise ApiError(409, "书籍已更新，请重新打开")
        section = db.execute("SELECT body FROM sections WHERE book=? AND seq=?", (key, chapter)).fetchone()
        parts = audio_sentences(section[0]) if section else []
        if pos >= len(parts):
            raise ApiError(404, "句子不存在")
    speaker = copy(narration)
    speaker.voice = voice.strip()
    speed = data.get("speed", 1.0)
    if type(speed) not in (int, float) or not 0.25 <= speed <= 4:
        raise ApiError(400, "无效的合成语速")
    speaker.speed = speed
    for entry in shelf.list_services():
        if entry["url"].rstrip("/") == data.get("service"):
            speaker.url = entry["url"].rstrip("/")
            break
    if data.get("offline"):
        speaker.url = ""
    # Scan cached sentences together, but keep each request to at most one TTS call.
    batch = data.get("prefetch") is True
    requested = False
    for index in range(pos, min(len(parts), pos + 64)):
        text = parts[index]
        asset = speaker.key(text)
        clip = shelf.clips.find(asset, key)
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

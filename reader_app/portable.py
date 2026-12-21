"""Portable, selection-scoped archives. Local IDs are not edition fingerprints."""
import json
import os
import re
import tempfile
from pathlib import Path
from uuid import UUID, uuid4, uuid5, NAMESPACE_URL
from zipfile import ZipFile, ZIP_DEFLATED, ZIP_STORED

from . import bookid
from .server import ApiError, read_json_file, safe_filename, new_id, now_iso, AUDIO_EXTENSIONS


def work_id(md5, supplied=None):
    if supplied:
        try:
            return str(UUID(str(supplied)))
        except ValueError:
            raise ApiError(400, "作品 UUID 无效")
    return str(uuid5(NAMESPACE_URL, "urn:novel-tts:book:" + md5))


def revision(shelf, book):
    path = shelf.resolve_user_path(book.get("book_path"))
    if not path or not path.is_file():
        raise ApiError(409, f"缺少《{book.get('name')}》的电子书文件")
    meta = shelf._cached_identity(book)
    if meta and meta.get("file_size") == path.stat().st_size and meta.get("file_mtime_ns") == path.stat().st_mtime_ns:
        return meta["book_md5"]
    return shelf._load_content(book)["summary"]["book_md5"]


def selected_items(doc, ids):
    return {k: v for k, v in doc.get("items", {}).items()
            if k.removeprefix("lib:") in ids}


def build(shelf, kind, ids):
    if kind not in ("meta", "full", "txt"):
        raise ApiError(400, "未知导出格式")
    doc = read_json_file(shelf.books_file, {})
    books = shelf._ordered_books(doc.get("books", []), doc.get("book_order"))
    chosen = set(ids) if ids is not None else {b["id"] for b in books}
    books = [b for b in books if b["id"] in chosen]
    if not books or len(books) != len(chosen):
        raise ApiError(400, "请选择至少一本现有书籍")
    if kind == "txt" and len(books) == 1:
        src = shelf.resolve_user_path(books[0].get("book_path"))
        if not src or not src.is_file():
            raise ApiError(409, "找不到正文文件")
        with tempfile.NamedTemporaryFile(suffix=".txt",delete=False) as tmp:
            tmp.write(bookid.decode_book_bytes(src.read_bytes()).encode("utf-8"))
        return Path(tmp.name), safe_filename(books[0]["name"])+".txt"
    fd, tmp = tempfile.mkstemp(suffix=".zip")
    os.close(fd)
    records, names = [], set()
    with ZipFile(tmp, "w", ZIP_DEFLATED, allowZip64=True) as z:
        def put(name, value):
            z.writestr(name, json.dumps(value, ensure_ascii=False))
        for i, book in enumerate(books, 1):
            src = shelf.resolve_user_path(book.get("book_path"))
            if not src or not src.is_file():
                raise ApiError(409, f"缺少《{book['name']}》的电子书")
            stem = safe_filename(book["name"])[:90]
            name = stem + ".txt"
            n = 1
            while name.casefold() in names:
                n += 1
                name = f"{stem}-{n}.txt"
            names.add(name.casefold())
            text = bookid.decode_book_bytes(src.read_bytes())
            if kind == "txt":
                z.writestr(name, text)
                continue
            md5 = revision(shelf, book)
            key = book["id"]
            row = {k:book[k] for k in ("id","name","note","created_at","updated_at","last_opened_at") if k in book}
            row.update(book_path=f"books/{i}/{name}", audio_dir=f"readaloud/{i}",
                       work_id=work_id(md5, book.get("work_id")), book_md5=md5,
                       text_md5=bookid.text_md5(text))
            records.append(row)
            z.writestr(row["book_path"], text)
            if kind == "full":
                audio = shelf.resolve_audio(book)
                if audio and audio.is_dir():
                    for p in audio.rglob("*"):
                        if (p.is_file() and not p.is_symlink() and p.resolve().is_relative_to(audio.resolve())
                                and p.suffix.lower() in (*AUDIO_EXTENSIONS, ".json")):
                            z.write(p, row["audio_dir"]+"/"+p.relative_to(audio).as_posix(),
                                    compress_type=ZIP_DEFLATED if p.suffix == ".json" else ZIP_STORED)
        if kind != "txt":
            put("export.json", {"version":2,"kind":kind,"exported_at":now_iso()})
            put("library.json", {"version":2,"books":records,"book_order":[b["id"] for b in books]})
            for p in (shelf.progress_file, shelf.bookmarks_file):
                put(p.name, {"version":1,"items":selected_items(read_json_file(p,{}), chosen)})
            for p in (shelf.settings_file, shelf.services_file):
                put(p.name, read_json_file(p, {}))
            if kind == "full" and getattr(shelf, "narration", None):
                write_speech(shelf, z, chosen, put)
    return Path(tmp), f"reading-{kind}-{len(books)}.zip"


def write_speech(shelf, archive, ids, put):
    from ebook_crawler.narration import speech_key
    speaker = shelf.narration
    with speaker.db._connection() as db:
        assets = {r["asset"]:dict(r) for r in db.execute("SELECT * FROM speech_assets")}
    if not assets:
        return
    profiles = {(r["profile"],r["voice"]) for r in assets.values()}
    matched = {}
    with shelf.connection() as db:
        for key in ids:
            for r in db.execute("SELECT asset FROM shelf_speech WHERE book=?", (key,)):
                if r[0] in assets:
                    matched.setdefault(r[0], set()).add(key)
            for chapter in shelf.edition(key)["chapters"]:
                for sentence in bookid.chapter_sentences(chapter):
                    for profile,voice in profiles:
                        asset = speech_key(profile,voice,sentence)
                        if asset in assets:
                            matched.setdefault(asset,set()).add(key)
    rows = []
    for asset, books in matched.items():
        row = assets[asset]
        if speaker.ready(asset,row["byte_count"]):
            archive.write(speaker.path(asset), "speech/"+asset+".wav", compress_type=ZIP_STORED)
            rows.append(dict(row,books=sorted(books)))
    put("speech.json",rows)


def remap_items(doc, ids):
    result = {}
    for k, val in selected_items(doc,ids).items():
        old = k.removeprefix("lib:")
        new = ids[old]
        nk = ("lib:" if k.startswith("lib:") else "") + new
        for item in val if isinstance(val,list) else [val]:
            if isinstance(item,dict):
                if item.get("book_id") == old:
                    item["book_id"] = new
                if item.get("key") == k:
                    item["key"] = nk
        result[nk] = val
    return result


def prepare(shelf, root, doc, mode):
    """Only restore declared files, remapping local identifiers and paths before merge."""
    root = root.resolve()
    current = read_json_file(shelf.books_file,{})["books"]
    existing = {}
    for b in current:
        path = shelf.resolve_user_path(b.get("book_path"))
        if path and path.is_file():
            existing[bookid.text_md5(bookid.decode_book_bytes(path.read_bytes()))] = b
    used = {b["id"] for b in current}
    mapped, output, seen = {}, [], set()
    stage = Path(tempfile.mkdtemp(dir=root))
    def link(src, dst):
        dst.parent.mkdir(parents=True,exist_ok=True)
        if not dst.exists():
            os.link(src,dst)
    verified = {}
    for b in doc["books"]:
        old = b["id"]
        raw = Path(b["book_path"])
        src = (root/raw).resolve()
        if not src.is_relative_to(root/"books") or not src.is_file():
            raise ApiError(400,"导入包缺少电子书正文")
        text = bookid.decode_book_bytes(src.read_bytes())
        digest = bookid.text_md5(text)
        if b.get("text_md5", digest) != digest:
            raise ApiError(400, "电子书标题或正文与清单不一致")
        if digest not in verified:
            verified[digest] = (revision(shelf, existing[digest]) if digest in existing
                                else bookid.parse_book_identity(text)["summary"]["book_md5"])
        md5 = verified[digest]
        if b.get("book_md5") != md5:
            raise ApiError(400,"书籍内容与导出清单不一致")
        source_audio = (root/b["audio_dir"]).resolve()
        if not source_audio.is_relative_to(root/"readaloud"):
            raise ApiError(400,"朗读目录无效")
        if digest in existing:
            target = existing[digest]
        else:
            key = old if re.fullmatch(r"bk_[a-zA-Z0-9_-]+",old) and old not in used else new_id("bk")
            used.add(key)
            token = uuid4().hex
            target = dict(b,id=key,book_path="books/"+token+".txt",audio_dir="readaloud/"+token+".readaloud",
                          work_id=work_id(md5,b.get("work_id")))
            link(src,stage/target["book_path"])
            existing[digest] = target
        mapped[old] = target["id"]
        if target["id"] not in seen:
            output.append(target)
            seen.add(target["id"])
        dest = shelf.resolve_audio(target)
        if source_audio.is_dir() and dest and dest.is_relative_to(shelf.readaloud_dir):
            for f in source_audio.rglob("*"):
                if f.is_file() and f.suffix.lower() in (*AUDIO_EXTENSIONS, ".json"):
                    rel = f.relative_to(source_audio)
                    if not (dest/rel).exists():
                        link(f,stage/dest.relative_to(shelf.dir)/rel)
    return stage, output, mapped


def restore_speech(shelf, root, mapped):
    speaker = getattr(shelf,"narration",None)
    if not speaker:
        return
    from ebook_crawler.narration import check_wav, MAX_BYTES
    for row in read_json_file(root/"speech.json",[]):
        asset = row["asset"]
        books = [mapped[k] for k in row["books"] if k in mapped]
        if not books or not re.fullmatch("[0-9a-f]{64}",asset):
            continue
        path = root/"speech"/(asset+".wav")
        if not path.is_file() or not 0 < path.stat().st_size <= MAX_BYTES:
            raise ApiError(400,"单句音频缺失或过大")
        if not speaker.path(asset).exists():
            from copy import copy
            data = path.read_bytes()
            check_wav(data)
            writer = copy(speaker)
            writer.voice, writer.profile = row["voice"],row["profile"]
            writer.publish(asset,data)
        with shelf.connection() as db:
            db.executemany("INSERT OR IGNORE INTO shelf_speech VALUES(?,?)", ((b,asset) for b in books))


def import_texts(shelf, root):
    added = skipped = 0
    for path in root.glob("*.txt"):
        if shelf.match_uploaded_file(path,path.stem)[0]:
            skipped += 1
            continue
        target = shelf.books_dir / (uuid4().hex + ".txt")
        target.write_bytes(path.read_bytes())
        shelf.add_book({"book_path":shelf.store_path(target),"name":path.stem})
        added += 1
    return {"ok":True,"books_added":added,"books_skipped":skipped,"files_copied":added}


def similar(shelf, book):
    """Suggest a link using chapter overlap and, for similar lengths, sentence overlap."""
    from collections import Counter
    content = shelf._cached_identity(book)
    if not content:
        return None
    def chapters(meta):
        return Counter(x["md5"] for x in meta.get("chapters",[]) if x.get("md5"))
    def sentences(row):
        return Counter(s for c in shelf._load_content(row)["chapters"] for s in c["sentences"])
    current = None
    def score(left,right):
        return sum((left & right).values()) / max(sum(left.values()),sum(right.values()),1)
    ch = chapters(content)
    best = None
    for other in read_json_file(shelf.books_file,{})["books"]:
        if book["id"] == other["id"]:
            continue
        other_meta = shelf._cached_identity(other)
        other_ch = chapters(other_meta)
        value = score(ch,other_ch)
        sizes = (content.get("sentences", 0), other_meta.get("sentences", 0))
        if other_ch and min(sizes) >= .9 * max(sizes) and (value < .9 or len(ch) < 30):
            try:
                if current is None:
                    current = sentences(book)
                value = score(current, sentences(other))
            except ApiError:
                continue
        if value >= .9 and (not best or value > best["score"]):
            best = {"id":other["id"],"name":other["name"],"score":value}
    return best

"""Index existing audio without rewriting or decoding the original files."""
import re
import threading
import time
from itertools import groupby
from urllib.parse import quote

from ebook_crawler.narration import speech_key
from .server import AUDIO_EXTENSIONS, ApiError, read_json_file, virtual_audio_manifest, is_within

SCHEMA = """
CREATE TABLE IF NOT EXISTS clip_files(
 id INTEGER PRIMARY KEY, book TEXT, corpus TEXT, filename TEXT, stamp TEXT,
 UNIQUE(book,corpus,filename)
);
CREATE TABLE IF NOT EXISTS clips(
 file_id INTEGER REFERENCES clip_files(id) ON DELETE CASCADE,
 asset TEXT NOT NULL, start_ms INTEGER NOT NULL, end_ms INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS clip_assets ON clips(asset);
"""


def records(meta):
    voice = meta.get("voice_id")
    # Historical Windows manifests predate explicit model revisions.
    speed = float(meta.get("speed", 1))
    if not voice or meta.get("engine") not in ("qwen3tts", "mock") or not 0.25 <= speed <= 4:
        return
    profile = "mock" if meta["engine"] == "mock" else (meta.get("model_version") or "v1")
    for _, group in groupby(meta["segments"], key=lambda s: s["index"]):
        parts = list(group)
        first = parts[0]
        if len(parts) != int(first.get("part_count", 1)):
            continue
        text = first.get("sentence_text") or (first.get("text") if len(parts) == 1 else "")
        if not text or not text.strip():
            continue
        start = int(first["start_ms"])
        end = start
        for i, part in enumerate(parts):
            t = int(part["start_ms"])
            length = int(part["duration_ms"])
            if (int(part.get("part_index", 0)) != i or t < 0 or length <= 0
                    or t < end - 1 or (part.get("sentence_text") or text) != text):
                break
            end = t + length
        else:
            yield speech_key(profile, voice, text, speed), start, end


def stamp(path):
    b = path.with_suffix(".json").stat()
    if not path.is_file() and virtual_audio_manifest(path):
        return f"pool:1:{b.st_size}:{b.st_mtime_ns}"
    a = path.stat()
    return f"2:{a.st_size}:{a.st_mtime_ns}:{b.st_size}:{b.st_mtime_ns}"


class ClipIndex:
    def __init__(self, shelf):
        self.shelf = shelf
        self.guard = threading.Lock()
        self.next_scan = 0
        with shelf.connection() as db:
            db.executescript(SCHEMA)

    def refresh(self):
        with self.guard:
            if time.monotonic() < self.next_scan:
                return
            doc=read_json_file(self.shelf.books_file,{})
            books=[*(doc.get("books") or []),*(doc.get("legacy_audio_views") or [])]
            with self.shelf.connection() as db:
                old = {(r["book"], r["corpus"], r["filename"]): r
                       for r in db.execute("SELECT * FROM clip_files")}
                for book in books:
                    root = self.shelf.resolve_audio(book)
                    if not root or not root.is_dir():
                        continue
                    for folder in [root, *self.shelf._iter_voice_dirs(root)]:
                        corpus = folder.relative_to(root).as_posix() if folder != root else "legacy"
                        files = {p.name for p in folder.iterdir()}
                        for name in files:
                            if not re.fullmatch(r"c\d+-\d+\.json", name):
                                continue
                            try:
                                names = [name[:-5]+ext for ext in AUDIO_EXTENSIONS if name[:-5]+ext in files]
                                if not names:
                                    expected = name[:-5]+".wav"
                                    if not virtual_audio_manifest(folder/expected):
                                        continue
                                    names = [expected]
                                if len(names) > 1:
                                    ext = read_json_file(folder/name, {}).get("ext", "")
                                    if name[:-5]+"."+ext not in names:
                                        continue
                                    names = [name[:-5]+"."+ext]
                                key = (book["id"], corpus, names[0])
                                sig = stamp(folder/names[0])
                                prev = old.pop(key, None)
                                if prev and prev["stamp"] == sig:
                                    continue
                                if prev:
                                    db.execute("DELETE FROM clip_files WHERE id=?", (prev["id"],))
                                rows = list(records(read_json_file(folder/name, {})))
                                file_id = db.execute("INSERT INTO clip_files(book,corpus,filename,stamp) VALUES(?,?,?,?)",
                                                     (*key, sig)).lastrowid
                                db.executemany("INSERT INTO clips VALUES(?,?,?,?)", ((file_id,*r) for r in rows))
                            except (OSError, ValueError, KeyError, TypeError, AttributeError):
                                continue
                db.executemany("DELETE FROM clip_files WHERE id=?", ((r["id"],) for r in old.values()))
            self.next_scan = time.monotonic() + 60

    def find(self, asset, preferred):
        self.refresh()
        with self.shelf.connection() as db:
            rows = db.execute("""SELECT * FROM clips JOIN clip_files ON file_id=id
                WHERE asset=? ORDER BY book=? DESC, id""", (asset, preferred))
            for row in rows:
                try:
                    book = self.shelf.get_book_raw(row["book"])
                    audio = self.shelf._readaloud_audio_dir(book)
                    corpus = self.shelf._corpus_dir(audio, row["corpus"])
                    # Do not materialize a whole chunk just to return clip coordinates.
                    path = corpus / row["filename"]
                    if not is_within(path, corpus) or stamp(path) != row["stamp"]:
                        continue
                except (ApiError, OSError):
                    continue
                url = "/api/library/books/{}/readaloud/{}?voice={}".format(
                    quote(row["book"], safe=""), row["filename"], quote(row["corpus"], safe=""))
                return dict(key=asset, url=url, start_ms=row["start_ms"], end_ms=row["end_ms"])

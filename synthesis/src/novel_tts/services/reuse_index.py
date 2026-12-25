"""Incremental on-disk index of verified, reusable audio parts.

The SHA256 part key already includes engine/version, voice content, speed, sampling,
actual normalized text and resolved emotion. No matching by book name or position.
The index stores offsets, not another copy of the audio. All candidates are checked
against current manifest/audio file signatures before reuse.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import sqlite3
import uuid
from contextlib import closing
from pathlib import Path

AUDIO_EXTS = (".ogg", ".opus", ".wav", ".m4a", ".mp3", ".flac")
CHUNK = re.compile(r"^\d+-\d+\.json$")
KEY = re.compile(r"^[0-9a-f]{64}$")


def sig(path):
    st = path.stat()
    return st.st_size, st.st_mtime_ns


def archive_root(data_dir):
    return Path(data_dir) / "readaloud" / "reuse-history"


def preserve_chapter(data_dir, sources, chapter):
    """Preserve old files before an existing chapter-invalidation operation.

    Final audio/JSON use hardlinks when supported, copy otherwise. Incomplete
    PCM is copied, not linked, because an existing writer may append to it.
    If copying fails or a file changes while copying, abort the invalidation.
    """
    selected = []
    for variant, folder, partial in sources:
        pattern = f"{chapter:06d}-*.part" if partial else f"{chapter:06d}-*"
        for path in folder.glob(pattern):
            if path.is_file():
                selected.append((variant, partial, path))
    if not selected:
        return
    snap = archive_root(data_dir) / uuid.uuid4().hex
    for variant, partial, path in selected:
        before = sig(path)
        dest = snap / variant / ("partial" if partial else "chapters") / path.name
        dest.parent.mkdir(parents=True, exist_ok=True)
        if partial:
            shutil.copy2(path, dest)
        else:
            try:
                os.link(path, dest)
            except OSError:
                shutil.copy2(path, dest)
        if sig(path) != before or dest.stat().st_size != before[0]:
            raise OSError("历史语料正在变化，已停止覆盖；原始文件仍保留")


class PartIndex:
    def __init__(self, db_path):
        self.path = Path(db_path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(self.path, timeout=5)) as db, db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS manifests (
                  path TEXT PRIMARY KEY, size INTEGER, mtime INTEGER,
                  audio TEXT, audio_size INTEGER, audio_mtime INTEGER, rate INTEGER
                );
                CREATE TABLE IF NOT EXISTS parts (
                  manifest TEXT, part_key TEXT, start INTEGER, count INTEGER, sentence_md5 TEXT,
                  PRIMARY KEY(manifest,part_key)
                );
                CREATE INDEX IF NOT EXISTS part_key_idx ON parts(part_key);
            """)
            if "sentence_md5" not in {row[1] for row in db.execute("PRAGMA table_info(parts)")} :
                db.execute("ALTER TABLE parts ADD COLUMN sentence_md5 TEXT")
                db.execute("DELETE FROM manifests")
                db.execute("DELETE FROM parts")
            db.execute("CREATE INDEX IF NOT EXISTS sentence_md5_idx ON parts(sentence_md5)")
            if "reuse_key" not in {row[1] for row in db.execute("PRAGMA table_info(parts)")}:
                db.execute("ALTER TABLE parts ADD COLUMN reuse_key TEXT")
            db.execute("CREATE INDEX IF NOT EXISTS reuse_key_idx ON parts(reuse_key)")
            # Older indexes collapsed repeated keys in a manifest. Retain the
            # existing lookup table; populate independent occurrence rows when
            # each known manifest is next refreshed.
            db.executescript("""
                CREATE TABLE IF NOT EXISTS occurrences (
                  manifest TEXT NOT NULL, part_key TEXT NOT NULL,
                  start INTEGER NOT NULL, count INTEGER NOT NULL,
                  PRIMARY KEY(manifest,part_key,start,count)
                );
                CREATE INDEX IF NOT EXISTS occurrence_key_idx ON occurrences(part_key);
                CREATE TABLE IF NOT EXISTS occurrence_scans (
                  manifest TEXT PRIMARY KEY
                );
            """)

    def refresh(self, folders, should_stop=None):
        with closing(sqlite3.connect(self.path, timeout=5)) as db, db:
            saved = {r[0]:r[1:] for r in db.execute(
                "SELECT path,size,mtime,audio,audio_size,audio_mtime,rate FROM manifests")}
            scanned = {r[0] for r in db.execute("SELECT manifest FROM occurrence_scans")}
            for manifest, record in saved.items():
                try:
                    valid = sig(Path(manifest)) == record[:2]
                    if valid:
                        valid = sig(Path(record[2])) == record[3:5]
                except OSError:
                    valid = False
                if not valid:
                    db.execute("DELETE FROM parts WHERE manifest=?", (manifest,))
                    db.execute("DELETE FROM occurrences WHERE manifest=?", (manifest,))
                    db.execute("DELETE FROM occurrence_scans WHERE manifest=?", (manifest,))
                    scanned.discard(manifest)
                    db.execute("DELETE FROM manifests WHERE path=?", (manifest,))
            for folder in set(Path(p) for p in folders):
                if not folder.is_dir():
                    continue
                for entry in os.scandir(folder):
                    if should_stop and should_stop():
                        return
                    if not CHUNK.fullmatch(entry.name) or not entry.is_file(follow_symlinks=False):
                        continue
                    path = Path(entry.path).resolve()
                    name = str(path)
                    try:
                        stamp = sig(path)
                        prior = saved.get(name)
                        if prior and name in scanned and stamp == prior[:2]:
                            try:
                                if sig(Path(prior[2])) == prior[3:5]:
                                    continue
                            except OSError:
                                pass
                        meta = json.loads(path.read_text("utf8"))
                        rate = int(meta.get("sample_rate", 0))
                        expected = int(meta.get("bytes", 0))
                        if rate <= 0 or expected <= 0:
                            continue
                        ext = "." + str(meta.get("ext") or "").lstrip(".")
                        exts = [ext] + [e for e in AUDIO_EXTS if e != ext] if ext in AUDIO_EXTS else AUDIO_EXTS
                        src = next((path.with_suffix(e) for e in exts
                                    if path.with_suffix(e).is_file() and path.with_suffix(e).stat().st_size == expected), None)
                        if src is None:
                            continue
                        astamp = sig(src)
                        entries = []
                        segments = meta.get("segments") or []
                        parts = meta.get("reusable_parts") or []
                        for pos, part in enumerate(parts):
                            key = str(part.get("key") or "")
                            sentence_md5 = str(part.get("sentence_md5") or "")
                            if not sentence_md5 and len(segments) == len(parts):
                                sentence_md5 = str(segments[pos].get("md5") or "")
                            if not re.fullmatch(r"[0-9a-f]{32}", sentence_md5):
                                sentence_md5 = None
                            start, count = int(part["start"]), int(part["count"])
                            if KEY.fullmatch(key) and start >= 0 and count > 0:
                                reuse_key = str(part.get("reuse_key") or "")
                                entries.append((name,key,start,count,sentence_md5,
                                                reuse_key if KEY.fullmatch(reuse_key) else None))
                        if not entries or sig(path) != stamp or sig(src) != astamp:
                            continue
                        db.execute("DELETE FROM parts WHERE manifest=?", (name,))
                        db.execute("DELETE FROM occurrences WHERE manifest=?", (name,))
                        db.execute("INSERT OR REPLACE INTO manifests VALUES(?,?,?,?,?,?,?)",
                                   (name,*stamp,str(src),*astamp,rate))
                        db.executemany("INSERT OR REPLACE INTO parts(manifest,part_key,start,count,sentence_md5,reuse_key) VALUES(?,?,?,?,?,?)", entries)
                        db.executemany("INSERT OR IGNORE INTO occurrences VALUES(?,?,?,?)",
                                       [r[:4] for r in entries])
                        db.execute("INSERT OR IGNORE INTO occurrence_scans VALUES(?)", (name,))
                    except (OSError, ValueError, TypeError, KeyError, AttributeError):
                        continue

    def lookup(self, keys, rate, semantic=False):
        column = "reuse_key" if semantic else "part_key"
        result = {}
        if not keys:
            return result
        with closing(sqlite3.connect(self.path, timeout=5)) as db, db:
            for offset in range(0,len(keys),300):
                block=keys[offset:offset+300]
                q=",".join("?" for _ in block)
                for key, manifest, msize, mtime, name, size, stamp, start, count in db.execute(
                    f"SELECT p.{column},m.path,m.size,m.mtime,m.audio,m.audio_size,m.audio_mtime,p.start,p.count "
                    "FROM parts p JOIN manifests m ON p.manifest=m.path "
                    f"WHERE p.{column} IN ({q}) AND m.rate=? ORDER BY m.mtime DESC", (*block,rate)):
                    try:
                        if sig(Path(manifest)) != (msize,mtime) or sig(Path(name)) != (size,stamp):
                            continue
                    except OSError:
                        continue
                    candidates = result.setdefault(key, [])
                    if len(candidates) < 3:
                        candidates.append((Path(name),size,stamp,start,count))
        return result

    def lookup_occurrences(self, keys, rate, limit=16):
        """Return verified exact-key historical occurrences, not bare-text matches.

        Distinct sample ranges survive even if one legacy manifest contains
        several uses of the same part_key. The caller may adopt up to its
        configured variant count; this query does not alter audio or rank by
        waveform similarity.
        """
        result = {}
        keys = list(dict.fromkeys(keys))
        limit = max(0, int(limit))
        if not keys or not limit:
            return result
        with closing(sqlite3.connect(self.path, timeout=5)) as db:
            for offset in range(0, len(keys), 300):
                block = keys[offset:offset+300]
                q = ",".join("?" for _ in block)
                for key, manifest, msize, mtime, name, size, stamp, start, count in db.execute(
                    f"""SELECT p.part_key,m.path,m.size,m.mtime,m.audio,m.audio_size,
                               m.audio_mtime,p.start,p.count
                        FROM occurrences p JOIN manifests m ON p.manifest=m.path
                        WHERE p.part_key IN ({q}) AND m.rate=?
                        ORDER BY p.part_key,m.mtime DESC,m.path,p.start,p.count""", (*block,rate)):
                    candidates = result.get(key)
                    if candidates is not None and len(candidates) >= limit:
                        continue
                    try:
                        if sig(Path(manifest)) != (msize,mtime) or sig(Path(name)) != (size,stamp):
                            continue
                    except OSError:
                        continue
                    candidate = (Path(name),size,stamp,start,count)
                    candidates = result.setdefault(key, [])
                    if candidate not in candidates:
                        candidates.append(candidate)
        return result
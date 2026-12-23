"""Incremental reader. Only the ordered references belong to a chapter."""
from functools import lru_cache
import hashlib
import io
import json
import os
import re
import threading
import uuid
import wave

import requests

from .errors import ApiError

SCHEMA = """
CREATE TABLE IF NOT EXISTS speech_assets (
    asset TEXT PRIMARY KEY, profile TEXT NOT NULL, voice TEXT NOT NULL,
    byte_count INTEGER NOT NULL, remote_key TEXT, created_at TEXT DEFAULT CURRENT_TIMESTAMP
);
CREATE TABLE IF NOT EXISTS reading_marks (
    chapter_id INTEGER REFERENCES chapters(id) ON DELETE CASCADE,
    edition TEXT NOT NULL, sentence TEXT NOT NULL, occurrence INTEGER NOT NULL,
    PRIMARY KEY(chapter_id, edition)
);
"""
END = re.compile(r"""(?:[。！？!?；;…‥]+|(?<!\d)\.+|\.+(?!\d))[”’」』》）"']*""")
MAX_BYTES = 32 * 1024 * 1024


def sentences(body):
    for line_no, line in enumerate(re.split(r"\r\n?|\n", body)):
        start = 0
        for end in [m.end() for m in END.finditer(line)] + [len(line)]:
            part = line[start:end]
            while part:
                size = len(part)
                if size > 160:
                    size = max([m.end() for m in re.finditer(r"[，、,:：\s]", part[:160])] or [160])
                text, part = part[:size].strip(), part[size:]
                if any(ch.isalnum() for ch in text):
                    yield line_no, text
            start = end


def digest(*values):
    return hashlib.sha256(json.dumps(values, ensure_ascii=False).encode()).hexdigest()


def speech_key(profile, voice, text, speed=1.0):
    # Retain keys for WAVs generated before variable synthesis speed was supported.
    if speed != 1:
        return digest("wav-2", profile, voice, float(speed), text.strip())
    return digest("wav-1", profile, voice, text.strip())


def check_wav(data):
    try:
        with wave.open(io.BytesIO(data)) as audio:
            frames = audio.getnframes()
            if (0 < frames <= MAX_BYTES and audio.getframerate() > 0
                    and len(audio.readframes(frames)) == frames * audio.getsampwidth() * audio.getnchannels()):
                return
    except (wave.Error, EOFError, ValueError):
        pass
    raise ApiError("合成服务返回的 WAV 无效或不完整。", 502)


class Narration:
    def __init__(self, db):
        self.db = db
        self.root = db.path.parent / "speech"
        self.url = os.getenv("EBOOK_TTS_URL", "").strip().rstrip("/")
        self.voice = os.getenv("EBOOK_TTS_VOICE", "").strip()
        self.profile = os.getenv("EBOOK_TTS_PROFILE", "v1")
        self.speed = 1.0
        self.lock = threading.Lock()

    def key(self, text):
        return speech_key(self.profile, self.voice, text, self.speed)

    def path(self, key):
        return self.root / key[:2] / (key + ".wav")

    def ready(self, key, size):
        try:
            return size and self.path(key).stat().st_size == size
        except OSError:
            return False

    def publish(self, key, data, remote_key=None):
        check_wav(data)
        target = self.path(key)
        target.parent.mkdir(parents=True, exist_ok=True)
        temp = target.with_suffix("." + uuid.uuid4().hex + ".part")
        temp.write_bytes(data)
        temp.replace(target)
        with self.db._connection() as con:
            con.execute("""INSERT OR REPLACE INTO speech_assets
                (asset, profile, voice, byte_count, remote_key) VALUES(?,?,?,?,?)""",
                (key, self.profile, self.voice, len(data), remote_key))

    def render(self, key, text):
        """Return True only when a request to the speech service was needed."""
        with self.lock:
            with self.db._connection() as con:
                row = con.execute("SELECT byte_count FROM speech_assets WHERE asset=?", (key,)).fetchone()
            if row and self.ready(key, row[0]):
                return False
            if not self.url or not self.voice:
                raise ApiError("请在启动时配置 EBOOK_TTS_URL 和 EBOOK_TTS_VOICE。", 503)
            try:
                with requests.Session() as client:
                    client.trust_env = False
                    with client.post(self.url + "/api/v1/tts", json={
                        "voice_id": self.voice, "text": text, "format": "wav", "cache": True, "speed": self.speed,
                    }, timeout=(5, 180), allow_redirects=False, stream=True) as result:
                        if result.status_code != 200:
                            raise ApiError(f"合成服务返回 HTTP {result.status_code}，请检查音色与服务配置。", 502)
                        if result.headers.get("x-tts-engine") == "mock" and self.profile != "mock":
                            raise ApiError("合成服务返回了占位音频，请检查模型是否已加载。", 502)
                        data = bytearray()
                        for chunk in result.iter_content(65536):
                            data.extend(chunk)
                            if len(data) > MAX_BYTES:
                                raise ApiError("单句音频过大。", 502)
                        self.publish(key, data, result.headers.get("x-tts-cache-key"))
                        return True
            except requests.RequestException as exc:
                raise ApiError("无法连接 Windows 合成服务，请检查网络后重试。", 502) from exc

    def snapshot(self, book, idx, edition):
        if edition not in ("original", "simplified"):
            raise ApiError("版本无效")
        with self.db._connection() as con:
            row = con.execute("""SELECT c.id, CASE WHEN ?='original' THEN cc.content
                WHEN b.simplified_status='done' THEN COALESCE(cc.simplified,
                CASE WHEN b.original_simplified THEN cc.content END) END
                FROM chapters c JOIN books b ON b.id=c.book_id JOIN chapter_contents cc
                ON c.id=cc.chapter_id WHERE c.book_id=? AND c.legacy_idx=?""",
                (edition, book, idx)).fetchone()
        if not row or not row[1]:
            raise ApiError("章节或版本已变更，请重新打开。", 409)
        return row[0], row[1], digest(row[0], edition, row[1], self.profile, self.voice)

    @lru_cache(maxsize=8)
    def sequence(self, body):
        return tuple((line, text, self.key(text)) for line, text in sentences(body))

    def request(self, book, idx, payload):
        edition = payload.get("edition")
        chapter, body, revision = self.snapshot(book, idx, edition)
        if "revision" in payload and payload["revision"] != revision:
            raise ApiError("正文已更新，请重新打开章节。", 409)
        sequence = self.sequence(body)
        if "position" in payload:
            pos = payload["position"]
            if (type(pos) is not int or not 0 <= pos < len(sequence)
                    or payload.get("revision") != revision):
                raise ApiError("句子位置或版本无效。")
            _, text, key = sequence[pos]
            self.render(key, text)
            if self.snapshot(book, idx, edition)[2] != revision:
                raise ApiError("章节已更新，请重新打开。", 409)
            if payload.get("mark") is True:
                occurrence = sum(x[1] == text for x in sequence[:pos])
                with self.db._connection() as con:
                    con.execute("INSERT OR REPLACE INTO reading_marks VALUES(?,?,?,?)",
                                (chapter, edition, digest(text), occurrence))
            return {"key": key}

        items = [{"line": line, "text": text, "key": key} for line, text, key in sequence]
        sizes = {}
        keys = list({item["key"] for item in items})
        with self.db._connection() as con:
            mark = con.execute("SELECT sentence, occurrence FROM reading_marks WHERE chapter_id=? AND edition=?",
                               (chapter, edition)).fetchone()
            for i in range(0, len(keys), 500):
                batch = keys[i:i+500]
                params = ",".join("?" for _ in batch)
                sizes.update(con.execute(f"SELECT asset,byte_count FROM speech_assets WHERE asset IN ({params})", batch))
        matches = []
        for pos, item in enumerate(items):
            key = item["key"]
            item["ready"] = bool(self.ready(key, sizes.get(key)))
            if mark and digest(item["text"]) == mark[0]:
                matches.append(pos)
        return {"body": body, "revision": revision, "items": items, "voice": self.voice,
                "position": matches[mark[1]] if matches and mark[1] < len(matches) else 0}

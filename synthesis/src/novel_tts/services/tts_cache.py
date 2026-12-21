"""句子级内容寻址缓存：规范化文本 MD5 + SQLite 索引 + 原子 WAV 写入。

目录（默认 ``<data>/cache/tts``）::

    audio/<cache_key[:2]>/<cache_key>.wav
    audio/<cache_key[:2]>/<cache_key>.v{old_version}.wav
    index.db

L1 是用户要求的“句子 MD5”（规范化文本）；L2 是实际查找键，包含音色、模型、
采样参数、语言，以及可选的声音配置 / 引擎版本等额外字段（防止同 voice_id
但参考音频或语速不同时误命中）。写入先落同目录临时文件，再 os.replace；
索引在文件就绪后更新，失败时旧条目保持可用。
"""

from __future__ import annotations

import hashlib
import io
import json
import os
import re
import shutil
import sqlite3
import threading
import uuid
import wave
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping

from ..platform import paths
from .sampling import SamplingParams

SCHEMA_VERSION = 1
_AUDIO_DIR = "audio"
_INDEX_FILE = "index.db"
_INVISIBLE = re.compile(
    "[\u0000-\u0008\u000b\u000c\u000e-\u001f\u007f"
    "\u200b-\u200f\u202a-\u202e\u2060\ufeff]"
)
_QUOTES = str.maketrans(
    {
        "“": '"',
        "”": '"',
        "„": '"',
        "‟": '"',
        "«": '"',
        "»": '"',
        "「": '"',
        "」": '"',
        "『": '"',
        "』": '"',
        "＂": '"',
        "‘": "'",
        "’": "'",
        "‚": "'",
        "‛": "'",
        "＇": "'",
    }
)
_WS = re.compile(r"\s+")


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def normalize_sentence_text(text: str) -> str:
    """缓存匹配用文本规范化；前后端必须使用同一规则（见 docs/接口文档）。"""
    out = str(text or "").replace("\r\n", "\n").replace("\r", "\n")
    out = _INVISIBLE.sub("", out)
    out = out.translate(_QUOTES)
    return _WS.sub(" ", out).strip()


def sentence_md5(text: str) -> str:
    """L1：规范化文本的 MD5，作为业务上的“句子摘要”。"""
    return hashlib.md5(normalize_sentence_text(text).encode("utf-8")).hexdigest()


def _canonical_json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _extra_canonical(extra: Mapping[str, Any] | None) -> str:
    if not extra:
        return ""
    return _canonical_json(extra)


def parse_voice_config(voice_config: Mapping[str, Any] | None) -> dict[str, Any]:
    """归一化调用方传入的 voiceConfig，同时兼容少量字段别名。"""
    cfg = dict(voice_config or {})
    voice_id = str(cfg.get("voice_id") or cfg.get("voiceId") or "")
    model_name = str(cfg.get("model_name") or cfg.get("modelName") or cfg.get("model") or "")
    language = str(cfg.get("language") or "Chinese")
    raw_sampling = (
        cfg.get("sampling_params")
        if cfg.get("sampling_params") is not None
        else cfg.get("samplingParams")
        if cfg.get("samplingParams") is not None
        else cfg.get("sampling")
    )
    params = SamplingParams.coerce(raw_sampling, base=SamplingParams.defaults())
    known = {
        "voice_id",
        "voiceId",
        "model_name",
        "modelName",
        "model",
        "language",
        "sampling_params",
        "samplingParams",
        "sampling",
        "extra",
    }
    extra = cfg.get("extra")
    if extra is None:
        extra = {k: v for k, v in cfg.items() if k not in known}
    return {
        "voice_id": voice_id,
        "model_name": model_name,
        "language": language,
        "sampling_params": params,
        "sampling_params_json": params.canonical_json(),
        "extra": dict(extra or {}),
    }


def cache_key(
    sentence_md5_value: str,
    voice_id: str,
    model_name: str,
    sampling_params_canonical: str,
    language: str = "Chinese",
    extra: Mapping[str, Any] | None = None,
) -> str:
    """L2 键 = SHA256(md5 | voice | model | sampling_canonical | language[|extra])。"""
    parts = [
        sentence_md5_value,
        voice_id,
        model_name,
        sampling_params_canonical,
        language,
    ]
    extra_json = _extra_canonical(extra)
    if extra_json:
        parts.append(extra_json)
    return hashlib.sha256("|".join(parts).encode("utf-8")).hexdigest()


def key_for_text(text: str, voice_config: Mapping[str, Any] | None) -> dict[str, Any]:
    cfg = parse_voice_config(voice_config)
    normalized = normalize_sentence_text(text)
    md5_value = hashlib.md5(normalized.encode("utf-8")).hexdigest()
    key = cache_key(
        md5_value,
        cfg["voice_id"],
        cfg["model_name"],
        cfg["sampling_params_json"],
        cfg["language"],
        cfg["extra"],
    )
    return {
        "text_normalized": normalized,
        "sentence_md5": md5_value,
        "cache_key": key,
        "voice_config": cfg,
    }


def _wav_duration_ms(audio_bytes: bytes) -> int:
    try:
        with wave.open(io.BytesIO(audio_bytes), "rb") as wf:
            rate = wf.getframerate()
            frames = wf.getnframes()
            if rate > 0 and frames > 0:
                return int(round(frames / rate * 1000))
    except Exception:  # noqa: BLE001
        pass
    return 0


@dataclass
class CacheHit:
    hit: bool
    cache_key: str = ""
    sentence_md5: str = ""
    audio_path: str = ""
    duration_ms: int = 0
    voice_id: str = ""
    status: str = "miss"
    version: int = 0
    updated_at: str = ""
    segments: list[dict[str, Any]] | None = None
    text_normalized: str = ""

    def to_public(self) -> dict[str, Any]:
        return {
            "hit": self.hit,
            "cacheKey": self.cache_key,
            "sentenceMd5": self.sentence_md5,
            "audioPath": self.audio_path,
            "durationMs": self.duration_ms,
            "voiceId": self.voice_id,
            "status": self.status,
            "version": self.version,
            "updatedAt": self.updated_at,
            "segments": self.segments or [],
            "textNormalized": self.text_normalized,
        }


class TtsCache:
    """SQLite + 内容寻址音频目录；同一实例可被多线程 / 多进程读写。"""

    def __init__(self, root: str | Path | None = None, *, keep_versions: int | None = None):
        self.root = Path(root).expanduser().resolve() if root else default_cache_root()
        self.audio_root = self.root / _AUDIO_DIR
        self.index_path = self.root / _INDEX_FILE
        self.keep_versions = max(
            0,
            int(
                keep_versions
                if keep_versions is not None
                else int(os.environ.get("NOVEL_TTS_CACHE_KEEP_VERSIONS", "3") or 3)
            ),
        )
        self._lock = threading.RLock()
        self.root.mkdir(parents=True, exist_ok=True)
        self.audio_root.mkdir(parents=True, exist_ok=True)
        self._init_db()

    # ---- SQLite ---------------------------------------------------------
    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.index_path, timeout=15.0)
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA synchronous=NORMAL")
            conn.execute("PRAGMA busy_timeout=15000")
        except sqlite3.DatabaseError:
            pass
        return conn

    def _init_db(self) -> None:
        with self._connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS tts_cache (
                    cache_key TEXT PRIMARY KEY,
                    sentence_md5 TEXT NOT NULL,
                    text_normalized TEXT NOT NULL,
                    voice_id TEXT NOT NULL,
                    model_name TEXT NOT NULL,
                    sampling_params_json TEXT NOT NULL,
                    language TEXT NOT NULL,
                    audio_path TEXT NOT NULL,
                    duration_ms INTEGER NOT NULL DEFAULT 0,
                    status TEXT NOT NULL DEFAULT 'ready',
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    version INTEGER NOT NULL DEFAULT 1,
                    segments_json TEXT NOT NULL DEFAULT '[]',
                    voice_config_json TEXT NOT NULL DEFAULT '{}',
                    metadata_json TEXT NOT NULL DEFAULT '{}'
                );
                CREATE INDEX IF NOT EXISTS idx_tts_cache_md5
                    ON tts_cache(sentence_md5);
                CREATE INDEX IF NOT EXISTS idx_tts_cache_voice
                    ON tts_cache(voice_id, sentence_md5);
                CREATE INDEX IF NOT EXISTS idx_tts_cache_status
                    ON tts_cache(status);
                CREATE TABLE IF NOT EXISTS tts_cache_failures (
                    id TEXT PRIMARY KEY,
                    cache_key TEXT NOT NULL,
                    sentence_md5 TEXT NOT NULL,
                    text_normalized TEXT NOT NULL,
                    voice_id TEXT NOT NULL,
                    model_name TEXT NOT NULL,
                    sampling_params_json TEXT NOT NULL,
                    reason TEXT NOT NULL,
                    audio_path TEXT NOT NULL DEFAULT '',
                    metadata_json TEXT NOT NULL DEFAULT '{}',
                    created_at TEXT NOT NULL
                );
                """
            )
            conn.execute(f"PRAGMA user_version={SCHEMA_VERSION}")

    # ---- paths ----------------------------------------------------------
    def _rel_audio(self, key: str) -> str:
        return f"{_AUDIO_DIR}/{key[:2]}/{key}.wav"

    def _abs(self, relative: str) -> Path:
        return (self.root / relative).resolve()

    def _snapshot_rel(self, key: str, version: int) -> str:
        return f"{_AUDIO_DIR}/{key[:2]}/{key}.v{int(version)}.wav"

    def _snapshot_meta_rel(self, key: str, version: int) -> str:
        return f"{_AUDIO_DIR}/{key[:2]}/{key}.v{int(version)}.json"

    # ---- lookup ---------------------------------------------------------
    def _row_to_hit(self, row: sqlite3.Row | None) -> CacheHit:
        if row is None:
            return CacheHit(hit=False)
        try:
            segments = json.loads(row["segments_json"] or "[]")
        except (TypeError, ValueError):
            segments = []
        absolute = self._abs(row["audio_path"])
        status = str(row["status"] or "")
        ready = status == "ready" and absolute.is_file()
        if status == "ready" and not absolute.is_file():
            # 文件被手工删除 / 迁移丢失：标记 stale，避免下次仍当命中
            try:
                with self._connect() as conn:
                    conn.execute(
                        "UPDATE tts_cache SET status='stale', updated_at=? WHERE cache_key=?",
                        (utc_now(), row["cache_key"]),
                    )
            except sqlite3.DatabaseError:
                pass
            status = "stale"
        return CacheHit(
            hit=ready,
            cache_key=row["cache_key"],
            sentence_md5=row["sentence_md5"],
            audio_path=str(absolute) if ready else "",
            duration_ms=int(row["duration_ms"] or 0),
            voice_id=row["voice_id"],
            status=status if not ready else "ready",
            version=int(row["version"] or 0),
            updated_at=row["updated_at"],
            segments=segments,
            text_normalized=row["text_normalized"],
        )

    def get(self, text: str, voice_config: Mapping[str, Any] | None) -> dict[str, Any]:
        """按句子 + 音色配置查找；返回 ``{hit, audioPath, durationMs, cacheKey}``。"""
        info = key_for_text(text, voice_config)
        hit = self.get_by_key(info["cache_key"])
        return hit.to_public()

    def get_by_key(self, key: str) -> CacheHit:
        try:
            with self._connect() as conn:
                row = conn.execute(
                    "SELECT * FROM tts_cache WHERE cache_key=?", (key,)
                ).fetchone()
        except sqlite3.DatabaseError:
            row = None
        return self._row_to_hit(row)

    def entry_by_key(self, key: str) -> dict[str, Any] | None:
        """管理 / 重新生成使用：返回索引行（含相对 audio_path）。"""
        try:
            with self._connect() as conn:
                row = conn.execute(
                    "SELECT * FROM tts_cache WHERE cache_key=?", (key,)
                ).fetchone()
        except sqlite3.DatabaseError:
            return None
        if row is None:
            return None
        out = dict(row)
        try:
            out["segments"] = json.loads(out.pop("segments_json") or "[]")
        except (TypeError, ValueError):
            out["segments"] = []
        for field in ("voice_config_json", "metadata_json", "sampling_params_json"):
            raw = out.get(field)
            try:
                out[field.removesuffix("_json")] = json.loads(raw or "{}")
            except (TypeError, ValueError):
                out[field.removesuffix("_json")] = {}
        out["audio_path_abs"] = str(self._abs(out["audio_path"]))
        return out

    def find(
        self,
        *,
        sentence_md5_value: str | None = None,
        voice_id: str | None = None,
        model_name: str | None = None,
        status: str | None = None,
        text: str | None = None,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        args: list[Any] = []
        if text is not None:
            sentence_md5_value = sentence_md5(text)
        if sentence_md5_value:
            clauses.append("sentence_md5=?")
            args.append(sentence_md5_value)
        if voice_id:
            clauses.append("voice_id=?")
            args.append(voice_id)
        if model_name:
            clauses.append("model_name=?")
            args.append(model_name)
        if status:
            clauses.append("status=?")
            args.append(status)
        where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
        sql = f"SELECT * FROM tts_cache{where} ORDER BY updated_at DESC, version DESC LIMIT ?"
        args.append(max(1, int(limit)))
        try:
            with self._connect() as conn:
                rows = conn.execute(sql, args).fetchall()
        except sqlite3.DatabaseError:
            rows = []
        return [self._admin_row(row) for row in rows]

    def _admin_row(self, row: sqlite3.Row) -> dict[str, Any]:
        out = dict(row)
        try:
            out["segments"] = json.loads(out.pop("segments_json") or "[]")
        except (TypeError, ValueError):
            out["segments"] = []
        for field in ("voice_config_json", "metadata_json", "sampling_params_json"):
            raw = out.get(field)
            try:
                out[field.removesuffix("_json")] = json.loads(raw or "{}")
            except (TypeError, ValueError):
                out[field.removesuffix("_json")] = {}
        out["audio_path_abs"] = str(self._abs(out["audio_path"]))
        return out

    def latest(
        self,
        *,
        sentence_md5_value: str,
        voice_id: str,
        model_name: str | None = None,
        status: str = "ready",
    ) -> dict[str, Any] | None:
        rows = self.find(
            sentence_md5_value=sentence_md5_value,
            voice_id=voice_id,
            model_name=model_name,
            status=status,
            limit=1,
        )
        return rows[0] if rows else None

    # ---- write ----------------------------------------------------------
    def _write_audio(self, key: str, audio_bytes: bytes, old_version: int) -> tuple[str, str | None]:
        rel = self._rel_audio(key)
        target = self._abs(rel)
        target.parent.mkdir(parents=True, exist_ok=True)
        snapshot_rel: str | None = None
        if old_version > 0 and target.exists():
            snapshot_rel = self._snapshot_rel(key, old_version)
            snapshot = self._abs(snapshot_rel)
            try:
                os.replace(target, snapshot)
            except OSError:
                shutil.copy2(target, snapshot)
                target.unlink(missing_ok=True)
        tmp = target.with_name(f".{target.name}.{os.getpid()}.{uuid.uuid4().hex}.tmp")
        try:
            tmp.write_bytes(audio_bytes)
            os.replace(tmp, target)
        finally:
            tmp.unlink(missing_ok=True)
        return rel, snapshot_rel

    def _write_snapshot_meta(self, key: str, version: int, row: Mapping[str, Any]) -> None:
        if version <= 0:
            return
        try:
            payload = {
                "version": int(version),
                "duration_ms": int(row.get("duration_ms") or 0),
                "segments_json": row.get("segments_json")
                or _canonical_json(row.get("segments") or []),
                "sampling_params_json": row.get("sampling_params_json")
                or _canonical_json(row.get("sampling_params") or {}),
                "metadata_json": row.get("metadata_json")
                or _canonical_json(row.get("metadata") or {}),
                "created_at": row.get("created_at") or "",
                "updated_at": row.get("updated_at") or "",
            }
            path = self._abs(self._snapshot_meta_rel(key, version))
            path.write_text(_canonical_json(payload), encoding="utf-8")
        except OSError:
            pass

    def _prune_snapshots(self, key: str, current_version: int) -> None:
        if self.keep_versions < 0:
            return
        directory = self._abs(self._rel_audio(key)).parent
        snapshots: list[tuple[int, Path]] = []
        for path in directory.glob(f"{key}.v*.wav"):
            try:
                ver = int(path.stem.rsplit(".v", 1)[1])
            except (IndexError, ValueError):
                continue
            snapshots.append((ver, path))
        snapshots.sort()
        # 保留最近 keep_versions 个历史版本（当前 canonical 文件不在其中）
        for ver, path in snapshots[: max(0, len(snapshots) - self.keep_versions)]:
            path.unlink(missing_ok=True)
            path.with_suffix(".json").unlink(missing_ok=True)

    def put(
        self,
        text: str,
        voice_config: Mapping[str, Any] | None,
        audio_bytes: bytes,
        metadata: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        """写入 / 原子替换；返回新条目（含 hit=False, version, audioPath）。"""
        info = key_for_text(text, voice_config)
        cfg = info["voice_config"]
        key = info["cache_key"]
        meta = dict(metadata or {})
        segments = meta.pop("segments", None)
        if segments is None:
            segments = []
        duration_ms = int(meta.get("duration_ms") or _wav_duration_ms(audio_bytes))
        now = utc_now()
        with self._lock:
            previous = None
            try:
                with self._connect() as conn:
                    previous = conn.execute(
                        "SELECT * FROM tts_cache WHERE cache_key=?",
                        (key,),
                    ).fetchone()
            except sqlite3.DatabaseError:
                previous = None
            # failed 占位行不是可替换音频；首次成功合成仍从 version=1 开始
            effective = previous if (previous is not None and previous["status"] != "failed") else None
            old_version = int(effective["version"] or 0) if effective is not None else 0
            new_version = old_version + 1 if effective is not None else 1
            rel, snapshot_rel = self._write_audio(key, bytes(audio_bytes), old_version)
            if effective is not None and snapshot_rel:
                self._write_snapshot_meta(key, old_version, dict(effective))
            created_at = effective["created_at"] if effective is not None else now
            try:
                with self._connect() as conn:
                    conn.execute(
                        """
                        INSERT INTO tts_cache (
                            cache_key, sentence_md5, text_normalized, voice_id,
                            model_name, sampling_params_json, language, audio_path,
                            duration_ms, status, created_at, updated_at, version,
                            segments_json, voice_config_json, metadata_json
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'ready', ?, ?, ?, ?, ?, ?)
                        ON CONFLICT(cache_key) DO UPDATE SET
                            sentence_md5=excluded.sentence_md5,
                            text_normalized=excluded.text_normalized,
                            voice_id=excluded.voice_id,
                            model_name=excluded.model_name,
                            sampling_params_json=excluded.sampling_params_json,
                            language=excluded.language,
                            audio_path=excluded.audio_path,
                            duration_ms=excluded.duration_ms,
                            status='ready',
                            updated_at=excluded.updated_at,
                            version=excluded.version,
                            segments_json=excluded.segments_json,
                            voice_config_json=excluded.voice_config_json,
                            metadata_json=excluded.metadata_json
                        """,
                        (
                            key,
                            info["sentence_md5"],
                            info["text_normalized"],
                            cfg["voice_id"],
                            cfg["model_name"],
                            cfg["sampling_params_json"],
                            cfg["language"],
                            rel,
                            duration_ms,
                            now,
                            now,
                            new_version,
                            _canonical_json(segments),
                            _canonical_json(cfg["extra"]),
                            _canonical_json(meta),
                        ),
                    )
            except sqlite3.DatabaseError:
                # 索引更新失败时保留旧版本快照，尽量不破坏已有音频
                raise
            self._prune_snapshots(key, new_version)
            hit = self.get_by_key(key)
            public = hit.to_public()
            public["hit"] = False
            public["replaced"] = effective is not None
            public["oldVersion"] = old_version
            public["createdAt"] = created_at
            if snapshot_rel:
                public["previousAudioPath"] = str(self._abs(snapshot_rel))
            return public

    def versions(self, key: str) -> list[dict[str, Any]]:
        """列出某个 key 当前版本与磁盘上可回滚的历史版本。"""
        entry = self.entry_by_key(key)
        if entry is None:
            return []
        current = int(entry.get("version") or 0)
        rows: list[dict[str, Any]] = [{
            "version": current,
            "current": True,
            "audio_path": entry.get("audio_path"),
            "exists": Path(entry.get("audio_path_abs") or "").is_file(),
        }]
        directory = self._abs(entry.get("audio_path") or "").parent
        for path in sorted(directory.glob(f"{key}.v*.wav")):
            try:
                ver = int(path.stem.rsplit(".v", 1)[1])
            except (IndexError, ValueError):
                continue
            rows.append({
                "version": ver,
                "current": False,
                "audio_path": str(path.relative_to(self.root)).replace("\\", "/"),
                "exists": path.is_file(),
            })
        rows.sort(key=lambda item: int(item["version"]), reverse=True)
        return rows

    def rollback(self, key: str, version: int | None = None) -> dict[str, Any]:
        """把当前音频回滚到某个历史快照；产生新的单调版本号，旧文件不丢。"""
        with self._lock:
            entry = self.entry_by_key(key)
            if entry is None:
                raise FileNotFoundError(f"缓存条目不存在: {key}")
            current = int(entry.get("version") or 0)
            target = int(version) if version is not None else current - 1
            current_abs = self._abs(entry["audio_path"])
            if target == current:
                return {"key": key, "status": "unchanged", "version": current}
            target_abs = self._abs(self._snapshot_rel(key, target))
            if not target_abs.is_file():
                raise FileNotFoundError(f"历史版本不存在: {key} v{target}")
            # 保存当前 canonical 作为一个新的快照，保证回滚本身也可撤销
            if current_abs.is_file():
                current_snapshot = self._abs(self._snapshot_rel(key, current))
                if not current_snapshot.exists():
                    shutil.copy2(current_abs, current_snapshot)
                    self._write_snapshot_meta(key, current, entry)
            # 复制（不是移动）目标快照，历史版本仍可再次使用
            target_bytes = target_abs.read_bytes()
            tmp = current_abs.with_name(
                f".{current_abs.name}.{os.getpid()}.{uuid.uuid4().hex}.tmp"
            )
            try:
                tmp.write_bytes(target_bytes)
                os.replace(tmp, current_abs)
            finally:
                tmp.unlink(missing_ok=True)
            meta_path = self._abs(self._snapshot_meta_rel(key, target))
            meta: dict[str, Any] = {}
            if meta_path.is_file():
                try:
                    meta = json.loads(meta_path.read_text(encoding="utf-8"))
                except (OSError, ValueError):
                    meta = {}
            duration_ms = int(meta.get("duration_ms") or _wav_duration_ms(target_bytes))
            segments_json = meta.get("segments_json") or _canonical_json(entry.get("segments") or [])
            metadata_json = meta.get("metadata_json") or _canonical_json(entry.get("metadata") or {})
            new_version = current + 1
            now = utc_now()
            with self._connect() as conn:
                conn.execute(
                    """
                    UPDATE tts_cache SET
                        audio_path=?, duration_ms=?, version=?, updated_at=?,
                        segments_json=?, metadata_json=?, status='ready'
                    WHERE cache_key=?
                    """,
                    (
                        self._rel_audio(key),
                        duration_ms,
                        new_version,
                        now,
                        segments_json,
                        metadata_json,
                        key,
                    ),
                )
            self._prune_snapshots(key, new_version)
            return {
                "key": key,
                "status": "rolled_back",
                "restored_from": target,
                "old_version": current,
                "new_version": new_version,
                "audio_path": self._rel_audio(key),
                "duration_ms": duration_ms,
                "updated_at": now,
            }

    def delete(self, key: str, *, purge_audio: bool = True, purge_versions: bool = True) -> bool:
        with self._lock:
            try:
                with self._connect() as conn:
                    row = conn.execute(
                        "SELECT audio_path FROM tts_cache WHERE cache_key=?", (key,)
                    ).fetchone()
                    if row is None:
                        return False
                    conn.execute("DELETE FROM tts_cache WHERE cache_key=?", (key,))
            except sqlite3.DatabaseError:
                return False
            if purge_audio:
                target = self._abs(row["audio_path"])
                if purge_versions:
                    for path in target.parent.glob(f"{key}.v*.wav"):
                        path.unlink(missing_ok=True)
                    for path in target.parent.glob(f"{key}.v*.json"):
                        path.unlink(missing_ok=True)
                target.unlink(missing_ok=True)
            return True

    # ---- failures -------------------------------------------------------
    def record_failure(
        self,
        text: str,
        voice_config: Mapping[str, Any] | None,
        reason: str,
        *,
        audio_bytes: bytes | None = None,
        metadata: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        """质检失败记录；不会覆盖同 key 的 ready 条目。"""
        info = key_for_text(text, voice_config)
        cfg = info["voice_config"]
        failure_id = uuid.uuid4().hex
        audio_rel = ""
        if audio_bytes:
            audio_rel = f"failed/{info['cache_key'][:2]}/{failure_id}.wav"
            target = self._abs(audio_rel)
            target.parent.mkdir(parents=True, exist_ok=True)
            tmp = target.with_name(f".{target.name}.tmp")
            tmp.write_bytes(bytes(audio_bytes))
            os.replace(tmp, target)
        now = utc_now()
        try:
            with self._connect() as conn:
                conn.execute(
                    """
                    INSERT INTO tts_cache_failures (
                        id, cache_key, sentence_md5, text_normalized, voice_id,
                        model_name, sampling_params_json, reason, audio_path,
                        metadata_json, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        failure_id,
                        info["cache_key"],
                        info["sentence_md5"],
                        info["text_normalized"],
                        cfg["voice_id"],
                        cfg["model_name"],
                        cfg["sampling_params_json"],
                        str(reason)[:1000],
                        audio_rel,
                        _canonical_json(dict(metadata or {})),
                        now,
                    ),
                )
                # 主索引只记录“没有可用 ready 条目”的失败占位；已有可用音频时
                # 保留旧条目，失败详情仍在上表 / 失败音频文件中。
                existing = conn.execute(
                    "SELECT status FROM tts_cache WHERE cache_key=?",
                    (info["cache_key"],),
                ).fetchone()
                if existing is None or existing["status"] == "failed":
                    conn.execute(
                        """
                        INSERT INTO tts_cache (
                            cache_key, sentence_md5, text_normalized, voice_id,
                            model_name, sampling_params_json, language, audio_path,
                            duration_ms, status, created_at, updated_at, version,
                            segments_json, voice_config_json, metadata_json
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 0, 'failed', ?, ?, 0, '[]', ?, ?)
                        ON CONFLICT(cache_key) DO UPDATE SET
                            audio_path=excluded.audio_path,
                            status='failed',
                            updated_at=excluded.updated_at,
                            metadata_json=excluded.metadata_json
                        """,
                        (
                            info["cache_key"],
                            info["sentence_md5"],
                            info["text_normalized"],
                            cfg["voice_id"],
                            cfg["model_name"],
                            cfg["sampling_params_json"],
                            cfg["language"],
                            audio_rel,
                            now,
                            now,
                            _canonical_json(cfg["extra"]),
                            _canonical_json(dict(metadata or {})),
                        ),
                    )
        except sqlite3.DatabaseError:
            pass
        return {
            "failureId": failure_id,
            "cacheKey": info["cache_key"],
            "sentenceMd5": info["sentence_md5"],
            "audioPath": str(self._abs(audio_rel)) if audio_rel else "",
            "reason": str(reason)[:1000],
            "createdAt": now,
        }

    def failures(self, *, limit: int = 100) -> list[dict[str, Any]]:
        try:
            with self._connect() as conn:
                rows = conn.execute(
                    "SELECT * FROM tts_cache_failures ORDER BY created_at DESC LIMIT ?",
                    (max(1, int(limit)),),
                ).fetchall()
        except sqlite3.DatabaseError:
            return []
        out = []
        for row in rows:
            item = dict(row)
            try:
                item["metadata"] = json.loads(item.pop("metadata_json") or "{}")
            except (TypeError, ValueError):
                item["metadata"] = {}
            out.append(item)
        return out


def default_cache_root() -> Path:
    return paths.data_dir() / "cache" / "tts"


_INSTANCES: dict[str, TtsCache] = {}
_INSTANCES_LOCK = threading.Lock()


def get_cache(root: str | Path | None = None) -> TtsCache:
    """进程级单例（按根目录缓存）；测试可用不同 root 隔离。"""
    raw = str(Path(root).expanduser().resolve()) if root else str(default_cache_root())
    with _INSTANCES_LOCK:
        existing = _INSTANCES.get(raw)
        if existing is None:
            existing = TtsCache(raw)
            _INSTANCES[raw] = existing
        return existing


def clear_singletons() -> None:
    with _INSTANCES_LOCK:
        _INSTANCES.clear()

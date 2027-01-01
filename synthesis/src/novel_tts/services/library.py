"""整本书朗读预生成：书级登记 → 句级分块 → 章级状态 → 可续跑任务。

设计要点
- **书在服务端有源文件时，读音数据直接存到小说同级目录**（`<书名>.readaloud/`），
  换机器/备份/清理都跟着小说走；浏览器拖进来的文件没有真实路径，退回
  `data/readaloud/<book_id>/`。
- **同一本书、同一章可以存多套 AI 音色朗读数据**：每套 = 一个"音色版本"
  （`voice_id + speed`），落在 `<书名>.readaloud/voices/<variant_id>/`，
  各自有 `chapters/`（块音频 + 时间轴）与 `job.json`。`voices.json` 记录
  版本清单和默认版本，`book.json` 只存"书 + 章节文本"，多套音色共用。
  旧版本没有 `voices/` 层级的 `chapters/` 会在第一次访问时原地迁移成默认版本，
  不重合成、不丢进度。
- 粒度是"块"（chunk）：每块默认 10 句。块小，第一块更快生成出来，用户能边生成边听；
  中断后重跑只补缺的块，所以"这次没生成完，下次接着生成"是天然支持的。
- 一本书同一时刻只跑一个任务；全局只允许一个生成任务（GPU 引擎内部本来也是串行）。
- 状态查询只读小 JSON，不碰音频文件内容；页面每 2 秒轮询一次也很轻。
- **需求端下载**：`export_zip()` 把一个音色版本打成自包含 zip（音频 + 逐块时间轴 +
  `manifest.json` + 页面可识别的 `index.json`），可按章节子集、指定转码格式导出。
"""

from __future__ import annotations

from ..engines import lifecycle as _gpu_lifecycle

import hashlib
import copy
from functools import wraps
import io
from collections import Counter
import json
import logging
import math
import os
import queue
import re
import secrets
import shutil
import sys
import threading
import time
import zipfile
from uuid import UUID, uuid4, uuid5, NAMESPACE_URL
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from ..config import settings
from ..engines import performance
from ..platform import audio, paths
from . import book_import, chapter_coverage
from . import estimate as estimate_service
from . import identity
from . import failure_store
from . import markup_config
from . import partials
from . import reuse_index
from . import pool_corpus
from . import synth as synth_service
from . import voices as voice_service
from .sampling import SamplingParams

logger = logging.getLogger(__name__)

_ID_RE = re.compile(r"^[A-Za-z0-9_-]{4,80}$")
_VARIANT_RE = re.compile(r"^[A-Za-z0-9_-]{2,96}$")
_NOVEL_EXTS = {".txt", ".text", ".md"}
_MAX_SENTENCES_PER_REQUEST = 20000
_MAX_CHARS_PER_REQUEST = 2_000_000
_VOICES_FILE = "voices.json"


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def validate_id(value: str) -> str:
    value = (value or "").strip()
    if not _ID_RE.match(value):
        raise ValueError("非法 ID（只允许字母/数字/_/-，4~80 位）")
    return value


def validate_variant(value: str) -> str:
    value = (value or "").strip()
    if not _VARIANT_RE.match(value):
        raise ValueError("非法音色版本 ID（只允许字母/数字/_/-，2~96 位）")
    return value


# --------------------------------------------------------------------------- #
# 本机书架：data/novels，或 NOVEL_TTS_NOVELS_DIR（分号分隔）。
# 测试用小说放在独立目录时，只通过 NOVEL_TTS_NOVELS_DIR 显式指定，
# 不作为默认书架，避免测试书籍进入正常朗读/消费流程。
# --------------------------------------------------------------------------- #
def novel_roots() -> list[Path]:
    roots: list[Path] = []
    raw = os.environ.get("NOVEL_TTS_NOVELS_DIR", "")
    for part in re.split(r"[;\n]", raw):
        part = part.strip()
        if not part:
            continue
        p = Path(part).expanduser()
        if p.is_dir():
            roots.append(p.resolve())
    for default in (paths.data_dir() / "novels",):
        if default.is_dir():
            resolved = default.resolve()
            if resolved not in roots:
                roots.append(resolved)
    return roots


def _novel_id(path: Path) -> str:
    return "nv_" + hashlib.sha1(str(path).encode("utf-8")).hexdigest()[:12]


def list_novels(limit: int = 200) -> list[dict]:
    items: list[dict] = []
    seen: set[str] = set()
    for root in novel_roots():
        try:
            files = sorted(root.rglob("*"))
        except OSError:
            continue
        for p in files:
            if len(items) >= limit:
                break
            try:
                if not p.is_file() or p.suffix.lower() not in _NOVEL_EXTS:
                    continue
                if ".readaloud" in p.parts or p.name.startswith("."):
                    continue
                stat = p.stat()
            except OSError:
                continue
            key = str(p)
            if key in seen:
                continue
            seen.add(key)
            items.append(
                {
                    "id": _novel_id(p),
                    "name": p.stem,
                    "file": p.name,
                    "size": stat.st_size,
                    "modified": datetime.fromtimestamp(stat.st_mtime, timezone.utc).isoformat(
                        timespec="seconds"
                    ),
                    "path": str(p),
                }
            )
    items.sort(key=lambda item: item["modified"], reverse=True)
    return items


def resolve_novel(novel_id: str) -> Path:
    novel_id = (novel_id or "").strip()
    for item in list_novels(limit=2000):
        if item["id"] == novel_id:
            return Path(item["path"])
    raise FileNotFoundError(f"书架里没有这本小说: {novel_id}")


def decode_text_bytes(data: bytes) -> str:
    """与 ebook-library/bookid.decode_book_bytes 保持同一套编码识别规则。"""
    return book_import.decode_book_text(data)


def read_novel(novel_id: str) -> dict:
    path = resolve_novel(novel_id)
    try:
        raw = path.read_bytes()
    except OSError as exc:
        raise FileNotFoundError(f"读取失败: {exc}") from exc
    return {
        "id": _novel_id(path),
        "name": path.stem,
        "file": path.name,
        "path": str(path),
        "size": len(raw),
        "text": decode_text_bytes(raw),
    }


# --------------------------------------------------------------------------- #
# 目录与索引
# --------------------------------------------------------------------------- #
def _root() -> Path:
    return paths.readaloud_dir()


def _index_file() -> Path:
    return _root() / "books.json"


_INDEX_LOCK = threading.RLock()
_INDEX: dict[str, Any] | None = None


def _atomic_write_json(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=1), encoding="utf-8")
    os.replace(tmp, path)


def _load_index() -> dict:
    global _INDEX
    with _INDEX_LOCK:
        if _INDEX is None:
            data: dict = {"books": {}}
            fp = _index_file()
            if fp.exists():
                try:
                    data = json.loads(fp.read_text(encoding="utf-8"))
                except (OSError, ValueError):
                    data = {"books": {}}
            if not isinstance(data, dict) or not isinstance(data.get("books"), dict):
                data = {"books": {}}
            _INDEX = data
        return _INDEX


def _save_index() -> None:
    with _INDEX_LOCK:
        _atomic_write_json(_index_file(), _load_index())


def _storage_dir_for(book_id: str, source_path: Path | None) -> Path:
    if source_path is not None:
        # 小说同级目录：F:\...\昆仑_short.txt → F:\...\昆仑_short.readaloud
        base = Path(str(source_path.with_suffix(""))) if source_path.suffix else source_path
        return base.parent / (base.name + ".readaloud")
    return _root() / book_id


def locate(book_id: str) -> Path | None:
    try:
        book_id = validate_id(book_id)
    except ValueError:
        return None
    entry = _load_index()["books"].get(book_id)
    if not entry:
        return None
    raw = Path(str(entry.get("dir") or ""))
    if not raw.name:
        return None
    if not raw.is_absolute():
        raw = _root() / raw
    return raw


def _register_index(book_id: str, directory: Path, name: str) -> None:
    with _INDEX_LOCK:
        idx = _load_index()
        idx["books"][book_id] = {
            "dir": str(directory),
            "name": name,
            "updated_at": now_iso(),
        }
        _save_index()


_BOOK_LOCK = threading.RLock()
# Serialize registration and job snapshot creation; no lock is held while a
# synthesis task runs. Each canonical content id owns immutable sentence data.
_BOOK_REGISTRATION_LOCK = threading.RLock()

_POOL_MIGRATION_LOCK = threading.RLock()
_POOL_MIGRATION_ACTIVE = False

# Protect actual legacy file consumers from a migration's final swap/unlink.
_POOL_AUDIO_READ_LOCK = threading.RLock()
_POOL_AUDIO_LEASES: dict[str,int] = {}


def _serialize_pool_audio_read(fn):
    @wraps(fn)
    def wrapped(*args,**kwargs):
        with _POOL_AUDIO_READ_LOCK:
            return fn(*args,**kwargs)
    return wrapped


def leased_chunk_audio_file(book_id,chapter,chunk,voice=None,fmt=None):
    """Resolve path and retain it until the HTTP response finishes/cancels."""
    with _POOL_AUDIO_READ_LOCK:
        path,actual=(transcoded_audio_file(book_id,chapter,chunk,fmt,voice) if fmt
                     else chunk_audio_file(book_id,chapter,chunk,voice))
        key=os.path.normcase(str(Path(path).resolve()))
        _POOL_AUDIO_LEASES[key]=_POOL_AUDIO_LEASES.get(key,0)+1
    released=False
    def release():
        nonlocal released
        with _POOL_AUDIO_READ_LOCK:
            if released:return
            released=True
            n=_POOL_AUDIO_LEASES.get(key,0)-1
            if n>0:_POOL_AUDIO_LEASES[key]=n
            else:_POOL_AUDIO_LEASES.pop(key,None)
    return path,actual,release


def has_audio_lease(path):
    with _POOL_AUDIO_READ_LOCK:
        return _POOL_AUDIO_LEASES.get(os.path.normcase(str(Path(path).resolve())),0)>0


def _guard_pool_migration(fn):
    """Reject corpus mutations while the authorized migration owns the slot."""
    @wraps(fn)
    def wrapped(*args, **kwargs):
        with _POOL_MIGRATION_LOCK:
            if _POOL_MIGRATION_ACTIVE:
                raise RuntimeError("旧语料迁移中，请等待完成")
            return fn(*args, **kwargs)
    return wrapped


def begin_pool_migration() -> bool:
    global _POOL_MIGRATION_ACTIVE
    with _BOOK_REGISTRATION_LOCK, _POOL_MIGRATION_LOCK:
        if _POOL_MIGRATION_ACTIVE or not try_acquire_generation_slot():
            return False
        _POOL_MIGRATION_ACTIVE = True
        return True


def end_pool_migration():
    global _POOL_MIGRATION_ACTIVE
    with _POOL_MIGRATION_LOCK:
        if _POOL_MIGRATION_ACTIVE:
            _POOL_MIGRATION_ACTIVE = False
            release_generation_slot()



def _serialize_book_registration(fn):
    @wraps(fn)
    def wrapped(*args, **kwargs):
        with _BOOK_REGISTRATION_LOCK:
            return fn(*args, **kwargs)
    return wrapped

_BOOK_CACHE: dict[str, tuple[tuple[int, int], dict]] = {}


def _read_book(book_id: str) -> dict | None:
    directory = locate(book_id)
    if directory is None:
        return None
    fp = directory / "book.json"
    try:
        stat = fp.stat()
    except OSError:
        return None
    sig = (stat.st_mtime_ns, stat.st_size)
    with _BOOK_LOCK:
        cached = _BOOK_CACHE.get(book_id)
        if cached and cached[0] == sig:
            return cached[1]
    try:
        data = json.loads(fp.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    with _BOOK_LOCK:
        _BOOK_CACHE[book_id] = (sig, data)
    return data


@_serialize_book_registration
def _write_book(book_id: str, meta: dict) -> None:
    directory = locate(book_id)
    if directory is None:
        raise FileNotFoundError(f"未登记的书: {book_id}")
    existing = _read_book(book_id)
    if existing and existing.get("canonical_ref"):
        if (existing.get("canonical_ref") != meta.get("canonical_ref")
                or existing.get("canonical_revision") != meta.get("canonical_revision")):
            # A late legacy status/voice/origin update may have loaded an old
            # object before SQL adoption. It can update non-content fields,
            # but must not erase the currently stored snapshot reference.
            incoming = meta
            meta = dict(existing, **{k:incoming[k] for k in ("voice_id","voice_name","speed")
                                    if k in incoming})
            meta["origins"] = list(dict.fromkeys((existing.get("origins") or [])
                                                + (incoming.get("origins") or [])))
        if ((existing.get("chapters") or {}) != (meta.get("chapters") or {})
                or existing.get("md5") != meta.get("md5")):
            raise ValueError("规范正文快照不可原位改写")
    meta["updated_at"] = now_iso()
    _atomic_write_json(directory / "book.json", meta)
    entry = _load_index()["books"].get(book_id)
    if entry:
        entry["name"] = meta.get("name") or entry.get("name") or ""
        entry["work_id"] = _work_id(meta)
        entry["updated_at"] = meta["updated_at"]
        _save_index()


def _book_dir_key(book_id: str) -> str:
    """同一本实体书的所有别名 book_id 共享同一个目录键。"""
    directory = locate(book_id)
    if directory is None:
        return f"id:{book_id}"
    try:
        return str(directory.resolve())
    except OSError:
        return str(directory)


def _preferred_book_id(book_ids: list[str]) -> str:
    """从同一本实体书的多个别名里挑一个稳定对外的 book_id。

    优先用 book.json 里最早登记的 ``id``，这样页面和批量任务不会因为阅读器
    又登记了一个新的规范 ID 就在旧 ID / 新 ID 之间来回跳。
    """
    ids = [str(book_id) for book_id in book_ids if str(book_id)]
    if not ids:
        return ""
    meta = _read_book(ids[0]) or {}
    primary = str(meta.get("id") or "")
    if primary in ids:
        return primary
    entries = _load_index().get("books") or {}
    return max(
        ids,
        key=lambda book_id: (
            str((entries.get(book_id) or {}).get("updated_at") or ""),
            book_id,
        ),
    )


def _canonical_book_id(book_id: str) -> str:
    """把历史别名 / 阅读器新算出的 ID 归一到同一本实体书的主 book_id。"""
    book_id = validate_id(book_id)
    if locate(book_id) is None:
        return book_id
    key = _book_dir_key(book_id)
    ids = [
        candidate
        for candidate in (_load_index().get("books") or {})
        if _book_dir_key(candidate) == key
    ]
    return _preferred_book_id(ids) or book_id


def _md5_book_id(meta: dict) -> str:
    """Actual pinned content-id, never derive a new one for an old snapshot."""
    meta = meta or {}
    stored = str(meta.get("content_id") or meta.get("id") or "")
    if stored:
        return stored
    value = str(meta.get("md5") or "").strip().lower()
    return identity.book_id_from_md5(value) if identity.is_md5(value) else ""


def _promote_md5_book_id(book_id: str, meta: dict) -> bool:
    """如果该书的整书 md5 别名已经登记，就把主 id 切到 ``bk_<md5>``。

    不主动创建别名，避免把调用方显式指定的 book_id 改掉；客户端按新算法
    登记时会创建 ``bk_<md5>`` 别名，这里负责把主记录切过去。
    """
    # Compatibility only: an old arbitrary alias can prefer an already
    # registered bk_<geometry-md5> in the very same legacy directory. Never
    # rename a pinned v2/historical content id or adopt another rules version.
    old_id = str(meta.get("id") or "")
    digest = str(meta.get("md5") or "")
    if meta.get("canonical_ref") or re.fullmatch(r"bk_[a-f0-9]{32}", old_id) or not identity.is_md5(digest):
        return False
    target = "bk_" + digest.lower()
    if target == old_id:
        return False
    directory = locate(book_id)
    if directory is None:
        return False
    entry = (_load_index().get("books") or {}).get(target)
    if not entry:
        return False
    try:
        same = Path(str(entry.get("dir") or "")).resolve() == directory.resolve()
    except OSError:
        same = False
    if not same:
        return False
    meta["id"] = target
    return True


# --------------------------------------------------------------------------- #
# 内容指纹：电子书 / 章节 / 句子三级 md5（消费端按 md5 关联语料，见 identity.py）
# --------------------------------------------------------------------------- #
_SOURCE_DIGEST_LOCK = threading.RLock()
_SOURCE_DIGESTS: dict[str, tuple[tuple[int, int], dict]] = {}


def _source_digests(path: Path) -> dict | None:
    """源文件 → {file_md5, text_md5, size}，按 (mtime, size) 缓存。"""
    try:
        path = Path(path)
        stat = path.stat()
    except OSError:
        return None
    key = str(path)
    sig = (stat.st_mtime_ns, stat.st_size)
    with _SOURCE_DIGEST_LOCK:
        cached = _SOURCE_DIGESTS.get(key)
        if cached and cached[0] == sig:
            return cached[1]
    try:
        raw = path.read_bytes()
    except OSError:
        return None
    data = {
        "file_md5": hashlib.md5(raw).hexdigest(),
        "text_md5": identity.text_md5(decode_text_bytes(raw)),
        "size": int(stat.st_size),
    }
    with _SOURCE_DIGEST_LOCK:
        _SOURCE_DIGESTS[key] = (sig, data)
    return data


def _apply_identity(meta: dict, source_path: Path | None = None) -> bool:
    """把三级 md5 写进 meta（章节 md5 在章节对象上，书 md5 在书级字段）。"""
    changed = False
    chapters = meta.get("chapters") or {}
    for item in chapters.values():
        if not isinstance(item, dict):
            continue
        md5 = identity.chapter_md5(item.get("sentences") or [])
        if item.get("md5") != md5:
            item["md5"] = md5
            changed = True
    book = identity.book_md5(chapters)
    if meta.get("md5") != book:
        meta["md5"] = book
        changed = True
    if meta.get("md5_algo") != identity.MD5_ALGO or int(meta.get("md5_version") or 0) != identity.MD5_VERSION:
        meta["md5_algo"] = identity.MD5_ALGO
        meta["md5_version"] = identity.MD5_VERSION
        changed = True
    if source_path is not None:
        digests = _source_digests(source_path)
        if digests:
            for field, value in (
                ("file_md5", digests["file_md5"]),
                ("text_md5", digests["text_md5"]),
                ("file_size", digests["size"]),
            ):
                if meta.get(field) != value:
                    meta[field] = value
                    changed = True
    return changed


def _resync_chapters_from_source(
    book_id: str, meta: dict, source_path: Path
) -> bool:
    """按当前 book_import 规则从源 TXT 重建章节（解析规则升级后的自愈）。

    章节句子变了就清掉该章旧音频，章节被合并/删除的旧序号也一并清理；
    只有标题变化时不删音频（章节 md5 只看句子）。
    """
    try:
        raw = source_path.read_bytes()
    except OSError:
        return False
    try:
        parsed = book_import.parse_book(decode_text_bytes(raw))
        chapters = book_import.chapters_for_register(parsed)
    except Exception:
        return False
    if not chapters:
        return False

    old = meta.get("chapters") if isinstance(meta.get("chapters"), dict) else {}
    rebuilt: dict[str, dict] = {}
    stale: list[int] = []
    for item in chapters:
        try:
            index = int(item["index"])
        except (KeyError, TypeError, ValueError):
            continue
        key = str(index)
        sentences = [
            str(sentence or "").strip()
            for sentence in (item.get("sentences") or [])
        ]
        sentences = [sentence for sentence in sentences if sentence]
        new_hash = _hash_sentences(sentences)
        old_item = old.get(key) if isinstance(old.get(key), dict) else None
        if old_item is not None and old_item.get("hash") != new_hash:
            stale.append(index)
        rebuilt[key] = {
            "index": index,
            "title": str(item.get("title") or ""),
            "sentences": sentences,
            "chars": sum(len(sentence) for sentence in sentences),
            "hash": new_hash,
        }
    if not rebuilt:
        return False
    for key in old.keys() - rebuilt.keys():
        try:
            stale.append(int(key))
        except (TypeError, ValueError):
            continue
    for index in stale:
        _purge_chapter_files(book_id, index)
    meta["chapters"] = rebuilt
    meta["total"] = len(rebuilt)
    return True


@_serialize_book_registration
def _validate_canonical_snapshot_header(meta: dict) -> None:
    """Validate the pinned identity contract without reading/hashing正文."""
    digest = str(meta.get("md5") or "")
    pinned_id = str(meta.get("content_id") or meta.get("id") or "")
    contract = meta.get("book_id_contract")
    # Old snapshots retain their own recorded rule versions, not today's defaults.
    if not identity.is_md5(digest) or pinned_id != meta.get("id"):
        raise ValueError("规范正文快照内容ID不一致")
    if isinstance(contract, dict):
        if pinned_id != identity.book_id_from_md5(digest, **contract):
            raise ValueError("规范正文快照分句签名不一致")
    elif pinned_id != "bk_"+digest:
        raise ValueError("旧规范正文快照缺少分句签名")


def _ensure_identity(book_id: str, meta: dict | None = None) -> dict:
    """旧数据第一次被读时补算 md5（只写一次 book.json）。"""
    meta = meta if meta is not None else _read_book(book_id)
    if not meta:
        return {}
    chapters = meta.get("chapters") or {}
    complete = (
        bool(meta.get("md5"))
        and int(meta.get("md5_version") or 0) == identity.MD5_VERSION
        and all(isinstance(item, dict) and item.get("md5") for item in chapters.values())
    )
    source = meta.get("source") or {}
    raw_path = str(source.get("path") or "")
    source_path = Path(raw_path) if raw_path and Path(raw_path).is_file() else None
    # A registered sentence sequence is the immutable geometry of its
    # recordings. Never reparse mutable TXT on status/list reads (a parser
    # version upgrade used to purge affected chapters). A new canonical
    # source revision arrives through import_canonical_text instead.
    if meta.get("canonical_ref"):
        _validate_canonical_snapshot_header(meta)
        return meta
    need_source = source_path is not None and not (meta.get("file_md5") and meta.get("text_md5"))
    if complete and not need_source:
        if _promote_md5_book_id(book_id, meta):
            try:
                _write_book(book_id, meta)
            except OSError:
                pass
        return meta
    # Never overwrite an old content snapshot's source fingerprints with
    # bytes from a mutable source. Fill missing source hashes only if the
    # current source parses to exactly the same chapter/occurrence geometry.
    safe_source = None
    if need_source:
        try:
            parsed = book_import.chapters_for_register(book_import.parse_book(
                decode_text_bytes(source_path.read_bytes())))
            by_index = {str(row["index"]):row["sentences"] for row in parsed}
            if (set(by_index)==set(chapters)
                    and all(by_index[k]==(chapters[k] or {}).get("sentences") for k in chapters)):
                safe_source = source_path
        except (OSError, ValueError, TypeError):
            pass
    changed = _apply_identity(meta, safe_source)
    if _promote_md5_book_id(book_id, meta):
        changed = True
    if changed:
        try:
            _write_book(book_id, meta)
        except OSError:
            pass
    return meta


# --------------------------------------------------------------------------- #
# 音色版本（variant）：同一本书、同一章可以有多套不同音色的朗读数据
# --------------------------------------------------------------------------- #
def variant_id_for(voice_id: str, speed: float = 1.0) -> str:
    """音色 + 语速 → 版本 ID，例如 `v_20261214_b805-s0100`（1.0x）。

    同一个音色同一语速永远落到同一个目录：重跑只补缺块，不会生成第二套重复数据。
    """
    voice_id = (voice_id or "").strip() or "default"
    try:
        speed = float(speed)
    except (TypeError, ValueError):
        speed = 1.0
    speed = min(4.0, max(0.25, speed))
    tag = f"{int(round(speed * 100)):04d}"
    raw = f"{voice_id}-s{tag}"
    safe = re.sub(r"[^A-Za-z0-9_-]+", "-", raw).strip("-_")
    return (safe or "default")[:80]


def _variant_meta(
    voice_id: str,
    voice_name: str,
    speed: float,
    engine: str = "",
    chunk_sentences: int | None = None,
    created_at: str = "",
    updated_at: str = "",
) -> dict:
    vid = variant_id_for(voice_id, speed)
    return {
        "variant_id": vid,
        "voice_id": (voice_id or "").strip(),
        "voice_name": (voice_name or "").strip(),
        "speed": float(speed or 1.0),
        "engine": (engine or "").strip(),
        "chunk_sentences": int(chunk_sentences or _chunk_sentences_default()),
        # 每写一块 +1：派生统计（章/字节/时长）按它失效，比 mtime/秒级时间戳可靠。
        "revision": 0,
        "created_at": created_at or now_iso(),
        "updated_at": updated_at or now_iso(),
        "storage": f"voices/{vid}",
    }


_VOICES_LOCK = threading.RLock()
_VOICES_CACHE: dict[str, tuple[tuple[int, int] | None, dict]] = {}


def _voices_file(directory: Path) -> Path:
    return directory / _VOICES_FILE


def _empty_voices() -> dict:
    return {"version": 2, "default": "", "voices": {}, "updated_at": now_iso()}


def _migrate_legacy(book_id: str, directory: Path) -> dict:
    """旧版 `chapters/`（没有音色层级）→ `voices/<variant>/chapters/`。

    第一次访问时原地 rename，数据量再大也是 O(1)；`job.json` 一起搬进版本目录，
    断点续跑进度不丢。已经存在 `voices/` 子目录但缺 `voices.json` 的（手工拷贝）
    也会被认领成版本。
    """
    data = _empty_voices()
    voices_dir = directory / "voices"
    entries: dict[str, dict] = {}

    legacy_chapters = directory / "chapters"
    if legacy_chapters.is_dir():
        book = _read_book(book_id) or {}
        voice_id = str(book.get("voice_id") or "").strip() or "legacy"
        voice_name = str(book.get("voice_name") or "").strip()
        try:
            speed = float(book.get("speed") or 1.0)
        except (TypeError, ValueError):
            speed = 1.0
        entry = _variant_meta(
            voice_id,
            voice_name,
            speed,
            engine=str(book.get("engine") or ""),
            chunk_sentences=int(book.get("chunk_sentences") or _chunk_sentences_default()),
            created_at=str(book.get("created_at") or ""),
        )
        vid = entry["variant_id"]
        target = voices_dir / vid
        target.mkdir(parents=True, exist_ok=True)
        if not (target / "chapters").exists():
            os.replace(legacy_chapters, target / "chapters")
        else:
            # 极端情况：目标已存在，逐个搬，绝不删已有数据
            for item in legacy_chapters.iterdir():
                dest = target / "chapters" / item.name
                if not dest.exists():
                    os.replace(item, dest)
            shutil.rmtree(legacy_chapters, ignore_errors=True)
        legacy_job = directory / "job.json"
        if legacy_job.exists() and not (target / "job.json").exists():
            try:
                os.replace(legacy_job, target / "job.json")
                # 旧任务文件没有 variant_id：补上，页面按版本查任务才对得上
                raw_job = json.loads((target / "job.json").read_text(encoding="utf-8"))
                if isinstance(raw_job, dict) and not raw_job.get("variant_id"):
                    raw_job["variant_id"] = vid
                    _atomic_write_json(target / "job.json", raw_job)
            except OSError:
                pass
            except (ValueError, TypeError):
                pass
        entries[vid] = entry

    if voices_dir.is_dir():
        for child in sorted(voices_dir.iterdir()):
            if not child.is_dir() or child.name in entries:
                continue
            if not (child / "chapters").is_dir():
                continue
            meta: dict = {}
            try:
                raw = json.loads((child / "meta.json").read_text(encoding="utf-8"))
                if isinstance(raw, dict):
                    meta = raw
            except (OSError, ValueError):
                meta = {}
            entries[child.name] = _variant_meta(
                str(meta.get("voice_id") or "legacy"),
                str(meta.get("voice_name") or ""),
                float(meta.get("speed") or 1.0),
                engine=str(meta.get("engine") or ""),
                chunk_sentences=int(meta.get("chunk_sentences") or 0),
                created_at=str(meta.get("created_at") or ""),
                updated_at=str(meta.get("updated_at") or ""),
            )
            entries[child.name]["variant_id"] = child.name

    data["voices"] = entries
    if entries:
        # 默认版本 = 最近更新的那套
        data["default"] = max(entries, key=lambda k: str(entries[k].get("updated_at") or ""))
        try:
            _atomic_write_json(_voices_file(directory), data)
        except OSError:
            pass
    return data


def _load_voices(book_id: str, *, migrate: bool = True) -> dict:
    with _VOICES_LOCK:
        directory = locate(book_id)
        if directory is None:
            return _empty_voices()
        fp = _voices_file(directory)
        try:
            stat = fp.stat()
            sig: tuple[int, int] | None = (stat.st_mtime_ns, stat.st_size)
        except OSError:
            sig = None
        cached = _VOICES_CACHE.get(book_id)
        if cached and cached[0] == sig:
            return cached[1]
        data: dict | None = None
        if sig is not None:
            try:
                raw = json.loads(fp.read_text(encoding="utf-8"))
                if isinstance(raw, dict) and isinstance(raw.get("voices"), dict):
                    data = raw
            except (OSError, ValueError):
                data = None
        if data is None:
            if not migrate:
                return _empty_voices()
            data = _migrate_legacy(book_id, directory)
            try:
                stat = fp.stat()
                sig = (stat.st_mtime_ns, stat.st_size)
            except OSError:
                sig = None
        data.setdefault("version", 2)
        data.setdefault("default", "")
        data.setdefault("voices", {})
        _VOICES_CACHE[book_id] = (sig, data)
        return data


def _save_voices(book_id: str, data: dict) -> None:
    with _VOICES_LOCK:
        directory = locate(book_id)
        if directory is None:
            return
        data["updated_at"] = now_iso()
        _atomic_write_json(_voices_file(directory), data)
        _VOICES_CACHE.pop(book_id, None)


def _touch_variant(book_id: str, variant: str, **updates: Any) -> None:
    """更新版本条目（主要为了把 updated_at 推新，让派生统计缓存失效）。"""
    with _VOICES_LOCK:
        data = _load_voices(book_id)
        entry = (data.get("voices") or {}).get(variant)
        if entry is None:
            return
        entry.update(updates)
        entry["revision"] = int(entry.get("revision") or 0) + 1
        entry["updated_at"] = now_iso()
        _save_voices(book_id, data)


def resolve_variant(book_id: str, ref: str | None = None, data: dict | None = None) -> str:
    """把外部传的版本/音色引用收敛成版本 ID；没有数据时返回空串。

    接受：版本 ID（`v_...-s0100`）、`voice_id`、音色名、`preset:音色名`、空（默认版本）。
    """
    data = data if data is not None else _load_voices(book_id)
    entries: dict[str, dict] = data.get("voices") or {}
    ref = (ref or "").strip()
    if ref:
        if ref in entries:
            return ref
        wanted = ref
        if ref.startswith("preset:"):
            wanted = ref.split(":", 1)[1].strip()
        matches = [
            key
            for key, entry in entries.items()
            if entry.get("voice_id") == wanted or entry.get("voice_name") == wanted
        ]
        if not matches:
            raise ValueError(f"这本书还没有这个音色的朗读数据: {ref}")
        matches.sort(
            key=lambda key: (
                str(entries[key].get("updated_at") or ""),
                float(entries[key].get("speed") or 1.0),
            ),
            reverse=True,
        )
        return matches[0]
    default = str(data.get("default") or "")
    if default in entries:
        return default
    if entries:
        return max(entries, key=lambda key: str(entries[key].get("updated_at") or ""))
    return ""


def _variant_dir(book_id: str, variant: str) -> Path:
    directory = locate(book_id)
    if directory is None:
        raise FileNotFoundError(f"未登记的书: {book_id}")
    return directory / "voices" / validate_variant(variant)


def variant_entry(book_id: str, variant: str) -> dict:
    data = _load_voices(book_id)
    entry = (data.get("voices") or {}).get(variant)
    if entry is None:
        raise FileNotFoundError(f"没有这个音色版本: {variant}")
    return entry


def _entry_chunk_sentences(entry: dict, meta: dict | None = None) -> int:
    try:
        value = int(entry.get("chunk_sentences") or 0)
    except (TypeError, ValueError):
        value = 0
    if value <= 0 and meta is not None:
        try:
            value = int(meta.get("chunk_sentences") or 0)
        except (TypeError, ValueError):
            value = 0
    return value or _chunk_sentences_default()


# --------------------------------------------------------------------------- #
# 章节 / 块 文件
# --------------------------------------------------------------------------- #
def _chunk_sentences_default() -> int:
    try:
        value = int(os.environ.get("NOVEL_TTS_READER_CHUNK_SENTENCES", "10"))
    except ValueError:
        value = 10
    return max(1, min(100, value))


def chunk_sentences_default() -> int:
    """每块几句（环境变量 NOVEL_TTS_READER_CHUNK_SENTENCES，默认 10）。"""
    return _chunk_sentences_default()


def _hash_sentences(sentences: list[str]) -> str:
    return hashlib.sha1("\n".join(sentences).encode("utf-8")).hexdigest()[:16]


def _chunk_count(sentence_count: int, chunk_sentences: int) -> int:
    if sentence_count <= 0:
        return 0
    return int(math.ceil(sentence_count / max(1, chunk_sentences)))


def _chapters_dir(book_id: str, variant: str) -> Path:
    return _variant_dir(book_id, variant) / "chapters"


_READER_SETTINGS_FILE = "settings.json"
_READER_SETTINGS_LOCK = threading.RLock()
_READER_SETTINGS_CACHE: tuple[tuple[int, int], dict] | None = None


def _reader_settings_path() -> Path:
    return _root() / _READER_SETTINGS_FILE


def _reader_settings_file() -> dict:
    """读 `data/readaloud/settings.json`（页面写入的生成设置，环境变量仍可兜底）。"""
    global _READER_SETTINGS_CACHE
    fp = _reader_settings_path()
    try:
        stat = fp.stat()
        sig = (stat.st_mtime_ns, stat.st_size)
    except OSError:
        return {}
    with _READER_SETTINGS_LOCK:
        if _READER_SETTINGS_CACHE and _READER_SETTINGS_CACHE[0] == sig:
            return dict(_READER_SETTINGS_CACHE[1])
        try:
            data = json.loads(fp.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            data = {}
        if not isinstance(data, dict):
            data = {}
        _READER_SETTINGS_CACHE = (sig, data)
        return dict(data)


def _env_reader_profile() -> dict:
    """环境变量兜底：NOVEL_TTS_READER_FORMAT / NOVEL_TTS_READER_BITRATE。"""
    raw_fmt = (os.environ.get("NOVEL_TTS_READER_FORMAT") or "").strip()
    raw_bitrate = (os.environ.get("NOVEL_TTS_READER_BITRATE") or "").strip()
    fmt = raw_fmt or None
    bitrate: int | None = None
    if raw_bitrate:
        try:
            bitrate = max(0, int(raw_bitrate))
        except ValueError:
            bitrate = None
    try:
        return audio.resolve_profile(fmt, bitrate, default=audio.DEFAULT_READER_PROFILE)
    except ValueError:
        return audio.resolve_profile(profile_id=audio.DEFAULT_READER_PROFILE)


def reader_profile() -> dict:
    """当前生效的朗读数据生成类型（页面设置 > 环境变量 > 默认 Opus 24k）。"""
    stored = _reader_settings_file()
    profile_id = str(stored.get("profile") or "").strip()
    if profile_id:
        found = audio.reader_profile(profile_id)
        if found is not None:
            return found
    if stored.get("format") or stored.get("bitrate") is not None:
        try:
            return audio.resolve_profile(
                str(stored.get("format") or ""),
                stored.get("bitrate"),
                default=audio.DEFAULT_READER_PROFILE,
            )
        except ValueError:
            pass
    return _env_reader_profile()


def reader_settings() -> dict:
    """当前生成设置 + 来源，给页面确认「选了哪种类型」用。"""
    stored = _reader_settings_file()
    profile = reader_profile()
    source = "settings" if stored.get("profile") or stored.get("format") else (
        "env" if os.environ.get("NOVEL_TTS_READER_FORMAT") or os.environ.get("NOVEL_TTS_READER_BITRATE") else "default"
    )
    return {
        "profile": profile["id"],
        "format": profile["format"],
        "bitrate": int(profile.get("bitrate") or 0),
        "label": profile["label"],
        "ext": profile["ext"],
        "source": source,
        "updated_at": str(stored.get("updated_at") or ""),
    }


def update_reader_settings(
    profile_id: str | None = None,
    fmt: str | None = None,
    bitrate: int | None = None,
) -> dict:
    """保存页面选择的生成类型；之后新合成的块按这个格式/码率落盘。"""
    global _READER_SETTINGS_CACHE
    if profile_id:
        profile = audio.resolve_profile(profile_id=profile_id)
    elif fmt or bitrate is not None:
        profile = audio.resolve_profile(fmt, bitrate, default=audio.DEFAULT_READER_PROFILE)
    else:
        profile = reader_profile()
    payload = {
        "profile": profile["id"],
        "format": profile["format"],
        "bitrate": int(profile.get("bitrate") or 0),
        "updated_at": now_iso(),
    }
    with _READER_SETTINGS_LOCK:
        _atomic_write_json(_reader_settings_path(), payload)
        _READER_SETTINGS_CACHE = None
    out = reader_settings()
    out["updated"] = payload
    return out


def reader_format() -> str:
    """预生成音频当前生效的落盘格式（默认 opus）。"""
    return reader_profile()["format"]


def reader_bitrate() -> int:
    """预生成音频当前生效的码率（bps，无损格式为 0）。"""
    return int(reader_profile().get("bitrate") or 0)


def reader_bitrate_for(fmt: str | None = None) -> int:
    """指定格式的转码码率：当前类型用当前码率，其它类型用该格式默认码率。"""
    current = reader_profile()
    if not fmt:
        return int(current.get("bitrate") or 0)
    fmt = audio.normalize_format(fmt)
    if fmt == current["format"]:
        return int(current.get("bitrate") or 0)
    return int(audio.DEFAULT_BITRATE.get(fmt, 0) or 0)


def _chunk_base(book_id: str, variant: str, chapter: int, chunk: int) -> Path:
    return _chapters_dir(book_id, variant) / f"{chapter:06d}-{chunk:03d}"


def chunk_audio_path(
    book_id: str, variant: str, chapter: int, chunk: int, fmt: str | None = None
) -> Path:
    fmt = audio.normalize_format(fmt or reader_format(), default="opus")
    base = _chunk_base(book_id, variant, chapter, chunk)
    return base.with_name(f"{base.name}.{audio.FORMAT_EXT[fmt]}")


#: 找旧数据时的扩展名顺序：先新格式，再历史格式。
_AUDIO_EXT_ORDER = ("ogg", "opus", "mp3", "m4a", "flac", "wav")


def find_chunk_audio(book_id: str, variant: str, chapter: int, chunk: int) -> tuple[Path, str] | None:
    """返回实际存在的块音频及格式（兼容改格式前生成的 .wav 旧数据）。"""
    base = _chunk_base(book_id, variant, chapter, chunk)
    manifest = pool_corpus.read_manifest(chunk_manifest_path(book_id, variant, chapter, chunk))
    if pool_corpus.is_virtual(manifest):
        try:
            return pool_corpus.materialize(manifest)
        except (OSError, ValueError, RuntimeError):
            return None
    for ext in _AUDIO_EXT_ORDER:
        path = base.with_name(f"{base.name}.{ext}")
        try:
            if path.is_file() and path.stat().st_size > 0:
                return path, audio.EXT_FORMAT.get(ext, "wav")
        except OSError:
            continue
    return None


def chunk_manifest_path(book_id: str, variant: str, chapter: int, chunk: int) -> Path:
    return _chapters_dir(book_id, variant) / f"{chapter:06d}-{chunk:03d}.json"


def chapter_summary_path(book_id: str, variant: str, chapter: int) -> Path:
    return _chapters_dir(book_id, variant) / f"{chapter:06d}.json"


_SUMMARY_LOCK = threading.RLock()
_SUMMARY_CACHE: dict[tuple[str, str, int], tuple[tuple[int, int], dict]] = {}


def _read_summary(book_id: str, variant: str, chapter: int) -> dict | None:
    try:
        fp = chapter_summary_path(book_id, variant, chapter)
        stat = fp.stat()
    except OSError:
        return None
    sig = (stat.st_mtime_ns, stat.st_size)
    key = (book_id, variant, chapter)
    with _SUMMARY_LOCK:
        cached = _SUMMARY_CACHE.get(key)
        if cached and cached[0] == sig:
            return cached[1]
    try:
        data = json.loads(fp.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    with _SUMMARY_LOCK:
        _SUMMARY_CACHE[key] = (sig, data)
    return data


def _write_summary(book_id: str, variant: str, chapter: int, summary: dict) -> None:
    _atomic_write_json(chapter_summary_path(book_id, variant, chapter), summary)


def _chapter_sentence_count(meta_chapter):
    if "retired_lengths" in meta_chapter:return len(meta_chapter["retired_lengths"])
    return len(meta_chapter.get("sentences") or [])


def _chunk_candidates(meta_chapter: dict, summary: dict | None):
    """Check exact chapter and block text geometry before checking assets."""
    if not summary or summary.get("hash") != meta_chapter.get("hash"):
        return []
    sentences = meta_chapter.get("sentences") or []
    out=[]
    for raw_index, item in (summary.get("chunks") or {}).items():
        try:
            chunk = int(raw_index)
            first = int(item.get("first", 0))
            count = int(item.get("count", 0))
        except (TypeError, ValueError):
            continue
        if count <= 0 or first < 0 or first + count > _chapter_sentence_count(meta_chapter):
            continue
        expected=(meta_chapter.get("retired_ranges",{}).get(f"{first}:{count}") if "retired_lengths" in meta_chapter else _hash_sentences(sentences[first:first+count]))
        if not expected or item.get("hash") != expected:
            continue
        out.append((chunk,item,first,count))
    return out


def _checked_chunks(candidates,virtual_valid):
    out={}
    for chunk,item,first,count in candidates:
        if pool_corpus.is_virtual(item) and not virtual_valid.get(id(item),False):
            continue
        out[chunk] = {
            "index": chunk,
            "first": first,
            "count": count,
            "duration_ms": int(item.get("duration_ms", 0)),
            "bytes": int(item.get("bytes", 0)),
            "updated_at": item.get("updated_at", ""),
            **({"storage_kind": pool_corpus.KIND, "format": item.get("format", "opus")}
               if pool_corpus.is_virtual(item) else {}),
        }
    return out


def _valid_chunks(meta_chapter: dict, summary: dict | None) -> dict[int, dict]:
    """返回当前文本和实际语料均有效的块（冷校验批处理，不读取音频）。"""
    candidates=_chunk_candidates(meta_chapter,summary)
    virtual=[item for _,item,_,_ in candidates if pool_corpus.is_virtual(item)]
    checked=dict(zip(map(id,virtual),pool_corpus.valid_many(virtual)))
    return _checked_chunks(candidates,checked)


def _raw_sentence_at(sentences: list, index, fallback: str = "") -> str:
    """按全章句子下标取原始（未归一化）句子；越界时退回 fallback。"""
    try:
        position = int(index)
    except (TypeError, ValueError):
        return fallback
    if 0 <= position < len(sentences):
        return str(sentences[position])
    return fallback


def _enrich_manifest(manifest: dict, meta_chapter: dict | None = None) -> dict:
    """补齐/修正旧块 manifest 的句子信息（不改磁盘）。

    旧数据生成时把朗读归一化文本写进了 ``text``、并据此算 ``md5``，与消费端
    按小说原文算的句子 md5 对不上。这里按当前章节原文还原：
    ``text`` = 原始句子，``n_text`` = 旧的朗读归一化文本，``md5`` = 原文句子 md5。
    """
    if not isinstance(manifest, dict):
        return manifest
    sentences = (meta_chapter or {}).get("sentences") or []
    try:
        first = int(manifest.get("first", 0))
        count = int(manifest.get("count", 0))
    except (TypeError, ValueError):
        first, count = 0, 0
    if sentences and count > 0:
        manifest["md5"] = identity.chapter_md5(sentences[first : first + count])
    try:
        segment_version = int(manifest.get("segment_version") or 1)
    except (TypeError, ValueError):
        segment_version = 1
    for seg in manifest.get("segments") or []:
        if not isinstance(seg, dict):
            continue
        raw = seg.get("sentence_text")
        if not isinstance(raw, str) or not raw:
            raw = _raw_sentence_at(
                sentences, seg.get("index"), str(seg.get("sentence_text") or seg.get("text") or "")
            )
        if segment_version >= 2 or seg.get("part_index") is not None:
            # 新格式：text 就是实际送引擎的片段，不能被原句覆盖。
            text = str(seg.get("text") if seg.get("text") is not None else seg.get("n_text") or "")
            seg["text"] = text
            seg["n_text"] = str(seg.get("n_text") if seg.get("n_text") is not None else text)
            seg["sentence_text"] = raw
            seg["md5"] = identity.sentence_md5(raw)
            seg["index"] = int(seg.get("index", 0))
            seg["part_index"] = int(seg.get("part_index", 0))
            if seg.get("part_count") is not None:
                seg["part_count"] = int(seg["part_count"])
        else:
            spoken = str(seg.get("n_text") if seg.get("n_text") is not None else seg.get("text") or "")
            seg["n_text"] = spoken
            seg["text"] = raw
            seg["md5"] = identity.sentence_md5(raw)
    manifest["segment_version"] = segment_version
    if segments := manifest.get("segments"):
        manifest["segment_count"] = len(segments)
    # 旧语料在生成时把句末停顿直接拼进了音频；新语料不再写进音频，只靠
    # segments[].pause_after_ms 告诉消费者该停多久。旧 manifest 没有这个字段，
    # 返回值里补成 True，消费者据此避免对旧音频重复加停顿。
    manifest.setdefault("pause_in_audio", True)
    return manifest


def _chapter_status(
    book_id: str, variant: str, meta: dict, index: int, meta_chapter: dict,
    published_ranges: dict | None = None,
    prevalidated=None,
) -> dict:
    chunk_sentences = int(meta.get("__chunk_sentences") or _chunk_sentences_default())
    sentences = meta_chapter.get("sentences") or []
    total = _chunk_count(_chapter_sentence_count(meta_chapter), chunk_sentences)
    # 还没有任何音色版本时（刚登记），章节行也要照常返回，只是全部未生成：
    # 页面靠这份 rows 判断"哪些章已经登记过"，不能因为没数据就空着。
    if prevalidated is None:
        summary = _read_summary(book_id, variant, index) if variant else None
        valid = _valid_chunks(meta_chapter, summary)
    else:
        summary,valid=prevalidated
    stale = bool(summary) and summary.get("hash") != meta_chapter.get("hash")
    done_rows = [item for c, item in valid.items() if 0 <= c < total]
    done = len(done_rows)
    spans=[]
    for first,last in sorted((int(item["first"]),int(item["first"])+int(item["count"])) for item in done_rows):
        if spans and first<=spans[-1][1]:
            spans[-1]=(spans[-1][0],max(last,spans[-1][1]))
        else:spans.append((first,last))
    if published_ranges is not None:published_ranges[index]=tuple(spans)
    done_sentences=sum(last-first for first,last in spans)
    done_chars=(sum(n for first,last in spans for n in meta_chapter["retired_lengths"][first:last]) if "retired_lengths" in meta_chapter else sum(len(sentence) for first,last in spans for sentence in sentences[first:last]))
    return {
        "index": index,
        "title": meta_chapter.get("title", ""),
        "md5": meta_chapter.get("md5", ""),
        "chars": int(meta_chapter.get("chars", 0)),
        "done_chars": done_chars,
        "sentences": _chapter_sentence_count(meta_chapter),
        "done_sentences": done_sentences,
        "chunks_total": total,
        "chunks_done": min(done, total),
        "ready": total > 0 and done >= total,
        "stale": stale,
        "duration_ms": sum(item["duration_ms"] for c, item in valid.items() if c < total),
        "bytes": sum(item["bytes"] for c, item in valid.items() if c < total),
    }


# --------------------------------------------------------------------------- #
# 任务
# --------------------------------------------------------------------------- #
_JOBS_LOCK = threading.RLock()
_JOBS: dict[str, dict] = {}
_GEN_LOCK = threading.Lock()
_JOB_FILE = "job.json"


def try_acquire_generation_slot() -> bool:
    """给存储压缩等后台维护任务用：和预生成共用同一把锁，避免同时写块文件。"""
    with _gpu_lifecycle.configuration_guard():
        acquired = _GEN_LOCK.acquire(blocking=False)
        if acquired:
            from . import batch_shutdown
            batch_shutdown.plan.new_work()
        return acquired


def reserve_production_slot():
    """Reserve without cancelling shutdown. Caller enters via lifecycle.task."""
    from . import batch_shutdown
    with _gpu_lifecycle.configuration_guard() as active:
        if batch_shutdown.plan.blocks_production():
            raise RuntimeError("shutdown_pending")
        if active or not _GEN_LOCK.acquire(blocking=False):
            raise BlockingIOError("generation_busy")


def generation_slot_reserved() -> bool:
    """The actual reservation spans preparation, generation and writer drain."""
    return _GEN_LOCK.locked()


def release_generation_slot() -> None:
    with _gpu_lifecycle.configuration_guard():
        if _GEN_LOCK.locked():
            try:
                _GEN_LOCK.release()
            except RuntimeError:
                pass


def generation_busy() -> bool:
    with _JOBS_LOCK:
        if any(j.get("status") == "running" for j in _JOBS.values()):
            return True
    return _GEN_LOCK.locked()


def _predict_remaining(container: dict, chars: int) -> dict | None:
    """用音色校准系数预估 `chars` 对应音频时长/时间；信息不足时返回 None。

    `container` 可以是任务 job 或批量 batch，只要带 voice_id/engine/speed/profile。
    """
    if chars <= 0:
        return {"estimated_ms": 0, "estimated_audio_ms": 0}
    voice_id = str(container.get("voice_id") or "").strip()
    if not voice_id:
        return None
    try:
        profile_id = str(container.get("profile") or "").strip()
        fmt = str(container.get("format") or "").strip() or None
        try:
            bitrate = int(container.get("bitrate") or 0)
        except (TypeError, ValueError):
            bitrate = 0
        profile = audio.resolve_profile(fmt, bitrate, profile_id or None)
        return estimate_service.predict(
            voice_id,
            str(container.get("engine") or ""),
            float(container.get("speed") or 1.0),
            profile,
            float(chars),
        )
    except Exception:  # noqa: BLE001 预估失败不阻断状态接口
        return None


def _public_job(job: dict) -> dict:
    # Full terminal failure rows are paged separately, not embedded in polling JSON.
    out = {k: v for k, v in job.items() if k not in {"stop_event", "started_at_ts", "failure_details"}}
    running = job.get("status") == "running"
    out["running"] = running
    synth_done = int(out.get("synth_done") or 0)
    out["chunks_total"] = int(out.get("total") or 0)
    out["chunks_done"] = synth_done
    out["task_chunks_total"] = out["chunks_total"]
    out["task_chunks_done"] = synth_done
    if "pending_chars" in out:
        out["task_chars_total"] = int(out.get("pending_chars") or 0)
    else:
        # 兼容旧任务：没有 pending_chars 时按"总字数减已有字数"估出本次待合成量
        out["task_chars_total"] = max(
            0, int(out.get("total_chars") or 0) - int(out.get("done_chars") or 0)
        )
    out["task_chars_done"] = int(out.get("task_chars_done") or 0)
    if "pending_sentences" in out:
        out["task_sentences_total"] = int(out.get("pending_sentences") or 0)
        out["task_sentences_done"] = int(out.get("task_sentences_done") or 0)
    else:
        out["task_sentences_total"] = None
        out["task_sentences_done"] = None
    if "partial_chunks" in out:
        # 磁盘/内存里已有 .part 中间文件、尚未合并落盘的块数（含只合成了
        # 部分片段或部分句子的块，不要求整块凑齐）。
        out["intermediate_chunks"] = max(0, int(out.get("partial_chunks") or 0))
    else:
        # 兼容旧任务文件：只能退化成“已组装但未写最终文件”的块数
        out["intermediate_chunks"] = max(0, synth_done - int(out.get("done") or 0))
    partial_tracking = bool(out.get("partial_parts_seen"))
    if partial_tracking and "partial_sentences" in out:
        out["intermediate_sentences"] = max(0, int(out.get("partial_sentences") or 0))
    else:
        out["intermediate_sentences"] = max(
            0, int(out.get("task_sentences_done") or 0) - int(out.get("saved_sentences") or 0)
        )
    if partial_tracking and "partial_chars" in out:
        out["intermediate_chars"] = max(0, int(out.get("partial_chars") or 0))
    else:
        out["intermediate_chars"] = max(
            0, out["task_chars_done"] - int(out.get("saved_chars") or 0)
        )
    rtf_audio_ms = int(out.get("rtf_audio_ms") or 0)
    out["rtf"] = (
        round(int(out.get("rtf_synth_ms") or 0) / rtf_audio_ms, 4)
        if rtf_audio_ms > 0
        else None
    )
    started = job.get("started_at_ts")
    if running and started:
        elapsed = max(0.0, time.time() - float(started))
        out["elapsed_sec"] = round(elapsed, 1)
        pending_chars = out["task_chars_total"]
        run_done_chars = out["task_chars_done"]
        rtf_synth_ms = int(out.get("rtf_synth_ms") or 0)
        rtf_audio_ms = int(out.get("rtf_audio_ms") or 0)
        remaining_chars = max(0, pending_chars - run_done_chars)
        eta = None
        # 优先用音色校准/当前任务实测 RTF 推剩余时间，避免刚启动只有一批
        # 片段时用 elapsed/done_chars 外推失真（例如 46 小时）。
        pred = _predict_remaining(out, remaining_chars)
        if pred is not None:
            if remaining_chars <= 0:
                eta = 0.0
            elif rtf_synth_ms > 0 and rtf_audio_ms > 0:
                eta = pred["estimated_audio_ms"] / 1000.0 * (
                    rtf_synth_ms / rtf_audio_ms
                )
            # 还没有当前任务的实测 RTF 时先不显示外推值（等首批片段出来后再算），
            # 避免校准口径与实时 RTF 不一致导致启动瞬间显示十几小时。
        if eta is None and pred is None:
            if pending_chars > 0 and run_done_chars > 0:
                eta = elapsed / run_done_chars * remaining_chars
            if eta is None:
                batch = out.get("batch") or {}
                batch_done = int(batch.get("done") or 0)
                batch_total = int(batch.get("total") or 0)
                if batch_done > 0 and batch_total > batch_done:
                    eta = elapsed / batch_done * (batch_total - batch_done)
        out["eta_sec"] = round(eta, 1) if eta is not None else None
    return out


def _job_path(book_id: str, variant: str) -> Path | None:
    try:
        return _variant_dir(book_id, variant) / _JOB_FILE
    except (FileNotFoundError, ValueError):
        return None


def _save_job(book_id: str, variant: str, job: dict) -> None:
    fp = _job_path(book_id, variant)
    if fp is None:
        return
    try:
        _atomic_write_json(fp, _public_job(job))
    except OSError:
        pass


def _load_job_file(book_id: str, variant: str) -> dict | None:
    fp = _job_path(book_id, variant) if variant else None
    if fp is None:
        return None
    if not fp.exists():
        return None
    try:
        data = json.loads(fp.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if isinstance(data, dict) and data.get("status") == "running":
        data["status"] = "interrupted"
        data["running"] = False
    return data if isinstance(data, dict) else None


def _active_job(book_id: str) -> dict | None:
    """这本书当前内存里的任务（不区分音色版本），没有则 None。"""
    with _JOBS_LOCK:
        job = _JOBS.get(book_id)
        return _public_job(job) if job is not None else None


def active_job() -> dict | None:
    """全局当前正在运行的合成任务（附带书信息），没有则 None。

    页面刷新或重新打开后用它接上进度，并允许停止当前任务。
    """
    with _JOBS_LOCK:
        job = next((j for j in _JOBS.values() if j.get("status") == "running"), None)
        if job is None:
            return None
        out = _public_job(job)
    book_id = str(out.get("book_id") or "")
    if book_id:
        meta = _read_book(book_id)
        if meta:
            out["book_name"] = meta.get("name", "")
    out["profile"] = _job_profile_id(out)
    return out


def _job_profile_id(job: dict) -> str:
    """任务使用的语料类型（新任务直接记录；旧任务用 format + bitrate 反推）。"""
    profile_id = str(job.get("profile") or "").strip()
    if profile_id and audio.reader_profile(profile_id) is not None:
        return profile_id
    fmt = str(job.get("format") or "").strip()
    if fmt:
        try:
            resolved = audio.resolve_profile(
                fmt, job.get("bitrate"), default=audio.DEFAULT_READER_PROFILE
            )
            return str(resolved.get("id") or "")
        except ValueError:
            pass
    return profile_id


def last_task() -> dict | None:
    """最近一次合成任务使用的音色与语料类型（含磁盘上保存的历史任务）。"""
    candidates: list[tuple[str, str, dict, str]] = []
    for book_id in list((_load_index().get("books") or {})):
        try:
            data = _load_voices(book_id)
        except Exception:  # noqa: BLE001
            continue
        try:
            meta = _read_book(book_id) or {}
        except Exception:  # noqa: BLE001
            meta = {}
        book_name = str(meta.get("name") or "")
        for variant in (data.get("voices") or {}):
            try:
                fp = _variant_dir(book_id, variant) / _JOB_FILE
            except (FileNotFoundError, ValueError, OSError):
                continue
            if not fp.is_file():
                continue
            try:
                job = json.loads(fp.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if not isinstance(job, dict):
                continue
            ts = str(
                job.get("updated_at")
                or job.get("started_at")
                or job.get("finished_at")
                or ""
            )
            if ts:
                candidates.append((ts, book_id, job, book_name))
    with _JOBS_LOCK:
        memory_jobs = list(_JOBS.items())
    for book_id, job in memory_jobs:
        if not isinstance(job, dict):
            continue
        ts = str(job.get("updated_at") or job.get("started_at") or "")
        if not ts:
            continue
        try:
            meta = _read_book(book_id) or {}
        except Exception:  # noqa: BLE001
            meta = {}
        candidates.append((ts, book_id, _public_job(job), str(meta.get("name") or "")))
    if not candidates:
        return None
    ts, book_id, job, book_name = max(candidates, key=lambda item: (item[0], item[1]))
    return {
        "book_id": book_id,
        "book_name": book_name or book_id,
        "voice_id": str(job.get("voice_id") or ""),
        "voice_name": str(job.get("voice_name") or ""),
        "variant_id": str(job.get("variant_id") or ""),
        "speed": float(job.get("speed") or 1.0),
        "profile": _job_profile_id(job),
        "format": str(job.get("format") or ""),
        "bitrate": int(job.get("bitrate") or 0),
        "status": str(job.get("status") or ""),
        "updated_at": ts,
    }


def job_state(book_id: str, variant: str | None = None) -> dict | None:
    with _JOBS_LOCK:
        job = _JOBS.get(book_id)
        if job is not None:
            current = str(job.get("variant_id") or "")
            if variant is None or not variant or current == variant:
                return _public_job(job)
    if variant is None:
        variant = resolve_variant(book_id)
    if not variant:
        return None
    loaded = _load_job_file(book_id, variant)
    return _public_job(loaded) if loaded else None


def _stop_event(job: dict) -> threading.Event:
    event = job.get("stop_event")
    if event is None:
        event = threading.Event()
        job["stop_event"] = event
    return event


def stop_job(book_id: str, variant: str | None = None) -> dict | None:
    with _JOBS_LOCK:
        job = _JOBS.get(book_id)
        if job is None or job.get("status") != "running":
            if job is not None:
                return _public_job(job)
            if variant is None:
                variant = resolve_variant(book_id)
            return _load_job_file(book_id, variant) if variant else None
        _stop_event(job).set()
        from . import batch_shutdown
        batch_shutdown.plan.cancel_book_stop(book_id)
        job["stop_requested"] = True
        job["message"] = "已请求停止；等待当前 GPU 调用返回，不再启动下一批。"
        job["updated_at"] = now_iso()
        _save_job(book_id, str(job.get("variant_id") or ""), job)
        return _public_job(job)


def _build_tasks(
    book_id: str, meta: dict, variant: str, order: list[int], overwrite: bool,
    force_pending=None,
) -> tuple[list[tuple[int, int]], int]:
    chunk_sentences = int(meta.get("__chunk_sentences") or _chunk_sentences_default())
    tasks: list[tuple[int, int]] = []
    skipped = 0
    for index in order:
        meta_chapter = (meta.get("chapters") or {}).get(str(index))
        if not meta_chapter:
            continue
        sentences = meta_chapter.get("sentences") or []
        total = _chunk_count(len(sentences), chunk_sentences)
        if total == 0:
            continue
        if overwrite:
            for chunk in range(total):
                tasks.append((index, chunk))
            continue
        valid = _valid_chunks(meta_chapter, _read_summary(book_id, variant, index))
        for chunk in range(total):
            if chunk in valid and (index,chunk) not in (force_pending or ()):
                skipped += 1
            else:
                tasks.append((index, chunk))
    return tasks, skipped


def _with_chunk_sentences(meta: dict, entry: dict) -> dict:
    """给任务/查询用的临时视图：把版本自己的分块句数带上，不改 book.json。"""
    view = dict(meta)
    view["__chunk_sentences"] = _entry_chunk_sentences(entry, meta)
    view["__variant_entry"] = entry
    return view


@_serialize_book_registration
def _prepare_book_job(
    book_id: str,
    chapters: list[int] | None,
    voice: Any,
    speed: float,
    overwrite: bool,
    engine: str | None,
    output_profile: dict,
    retry_rows: list[dict] | None = None,
    force_pending=None,
) -> tuple[dict, dict]:
    """登记一个音色版本并创建任务（假定调用方已持有 `_GEN_LOCK`）。

    返回 ``(job, context)``；context 是给 `_run_contexts()` 用的最小任务上下文。
    单书任务和多书合池任务共用这份准备逻辑，保证 job 字段、断点续跑参数、
    分块句数与路径完全一致。
    """
    book_id = validate_id(book_id)
    meta = _read_book(book_id)
    if meta and meta.get("retired"):raise ValueError("historical corpus only; canonical text retired")
    if meta is None:
        raise FileNotFoundError(f"未登记的书: {book_id}")
    if meta.get("canonical_ref"):
        book_id = _md5_book_id(meta)
        if locate(book_id) is None:
            raise ValueError("规范正文内容ID未登记")

    # Pin geometry and content identity before planning. A subsequent SQL
    # edit receives a different content id; never redirect this context.
    meta = copy.deepcopy(meta)
    pinned_md5 = identity.book_md5(meta.get("chapters") or {})
    if meta.get("canonical_ref") and (pinned_md5 != meta.get("md5")
            or _md5_book_id(meta) != _canonical_book_id(book_id)):
        raise ValueError("规范正文快照与内容ID不一致，拒绝启动任务")

    meta_chapters = meta.get("chapters") or {}
    if chapters:
        try:
            order = [int(i) for i in chapters if str(int(i)) in meta_chapters]
        except (TypeError, ValueError) as exc:
            raise ValueError("chapters 必须是整数列表") from exc
    else:
        order = sorted(int(i) for i in meta_chapters)
    if not order:
        raise ValueError("没有可生成的章节")

    engine_name = (engine or voice.engine_hint or "").strip() or None
    variant = variant_id_for(voice.voice_id, speed)

    data = _load_voices(book_id)
    entry = (data.get("voices") or {}).get(variant)
    if entry is None:
        entry = _variant_meta(
            voice.voice_id,
            voice.name,
            speed,
            engine_name or voice.engine_hint or "",
            meta.get("chunk_sentences"),
        )
    else:
        entry["voice_name"] = voice.name
        if engine_name:
            entry["engine"] = engine_name
    view = _with_chunk_sentences(meta, entry)
    tasks, skipped = _build_tasks(book_id, view, variant, order, overwrite, force_pending)
    chunk_sentences = int(view.get("__chunk_sentences") or _chunk_sentences_default())
    retry_selection = {}
    if retry_rows is not None:
        for row in retry_rows:
            position=int(row["sentence_index"])
            key=(int(row["chapter"]),position//chunk_sentences)
            retry_selection.setdefault(key,[]).append(row)
        pending_set=set(tasks)
        tasks=[]
        for key, selected in sorted(retry_selection.items()):
            if key in pending_set:
                tasks.append(key)
            else:
                # Already-published selected blocks need no engine work. Verify
                # manifest/audio exists rather than trusting a stale summary.
                manifest=pool_corpus.read_manifest(chunk_manifest_path(book_id,variant,*key))
                base = _chunk_base(book_id,variant,*key)
                physical = any((candidate:=base.with_suffix("."+ext)).is_file() and candidate.stat().st_size>0
                               for ext in _AUDIO_EXT_ORDER)
                if manifest and (pool_corpus.valid(manifest) if pool_corpus.is_virtual(manifest) else physical):
                    failure_store.resolve_ids(_failure_file(),[r["id"] for r in selected],resolution="already_published")
                else:
                    tasks.append(key)
        skipped=0
    total_chars = 0
    total_sentences = 0
    for index in order:
        chapter_meta = (meta.get("chapters") or {}).get(str(index)) or {}
        chapter_sentences = chapter_meta.get("sentences") or []
        total_chars += sum(len(sentence) for sentence in chapter_sentences)
        total_sentences += sum(
            1 for sentence in chapter_sentences if str(sentence or "").strip()
        )
    pending_chars = 0
    pending_sentences = 0
    for chapter, chunk in tasks:
        chapter_meta = (meta.get("chapters") or {}).get(str(chapter)) or {}
        sentences = chapter_meta.get("sentences") or []
        first = chunk * chunk_sentences
        chunk_sentences_list = sentences[first : first + chunk_sentences]
        pending_chars += sum(len(sentence) for sentence in chunk_sentences_list)
        pending_sentences += sum(
            1 for sentence in chunk_sentences_list if str(sentence or "").strip()
        )
    # 续跑参数自动沿用：同一个 variant 目录下，只要本次待生成的块有
    # 本地 .part 中间文件，就读取其中记录的合成参数（音色/语速已由
    # variant 目录保证；这里补 engine/采样/自动标注/采样率）。
    # 目录匹配章节块、块内 hash 再由 partials 校验，不会拿错数据。
    partial_dir_for_job = _variant_dir(book_id, variant) / "partial"
    pending_rows=pool_corpus.checkpoint_scope(partial_dir_for_job)
    resume_pool_keys=set()
    task_set=set(tasks)
    for row in pending_rows:
        key=(int(row["chapter"]),int(row["chunk"]))
        if key in task_set:
            resume_pool_keys.add(key)
            continue
    partial_files = [
        part
        for chapter, chunk in tasks
        if (part := partials.part_path(partial_dir_for_job, chapter, chunk)).exists()
    ]
    partial_keys = {
        (chapter, chunk)
        for chapter, chunk in tasks
        if partials.part_path(partial_dir_for_job, chapter, chunk).exists()
    }
    partial_keys.update(resume_pool_keys)
    job_sampling = SamplingParams.defaults()
    job_auto_markup = True
    job_sample_rate = int(settings.sample_rate)
    resume_partial_chunks = len(partial_keys)
    hist_params: dict | None = None
    if partial_files:
        latest = max(partial_files, key=lambda path: path.stat().st_mtime)
        header = partials.read_header(latest)
        candidate = header.get("params") if isinstance(header, dict) else None
        if isinstance(candidate, dict) and str(candidate.get("voice_id") or "") == voice.voice_id:
            hist_params = candidate
        if hist_params is None:
            try:
                prev_job = _load_job_file(book_id, variant)
            except (OSError, ValueError):
                prev_job = None
            if isinstance(prev_job, dict):
                hist_params = {
                    "engine": prev_job.get("engine"),
                    "sampling": prev_job.get("sampling"),
                    "auto_markup": prev_job.get("auto_markup"),
                    "sample_rate": prev_job.get("sample_rate"),
                }
    if hist_params is None and resume_pool_keys:
        try:
            prev_job=_load_job_file(book_id,variant)
        except (OSError,ValueError):
            prev_job=None
        if isinstance(prev_job,dict) and str(prev_job.get("voice_id") or "")==voice.voice_id:
            hist_params={k:prev_job.get(k) for k in ("engine","sampling","auto_markup","sample_rate")}
    if isinstance(hist_params, dict):
        hist_sampling = hist_params.get("sampling")
        if isinstance(hist_sampling, dict):
            try:
                job_sampling = SamplingParams.coerce(
                    hist_sampling, base=SamplingParams.defaults()
                )
            except (TypeError, ValueError):
                pass
        if isinstance(hist_params.get("auto_markup"), bool):
            job_auto_markup = bool(hist_params["auto_markup"])
        try:
            sample_rate_value = int(hist_params.get("sample_rate") or 0)
        except (TypeError, ValueError):
            sample_rate_value = 0
        if sample_rate_value > 0:
            job_sample_rate = sample_rate_value
        hist_engine = str(hist_params.get("engine") or "").strip()
        if engine is None and hist_engine:
            engine_name = hist_engine
            entry["engine"] = hist_engine
    # 引擎不支持 instruct/内联标记时直接关闭自动标注，避免无意义的切分。
    actual_engine_name = synth_service.engine_name_for(voice, engine_name)
    if not markup_config.enabled(actual_engine_name):
        job_auto_markup = False
    job: dict[str, Any] = {
        "task_id": "job-" + uuid4().hex,
        "failure_count": 0,
        "book_id": book_id,
        "book_md5": pinned_md5,
        "work_id": _work_id(meta),
        "canonical_revision": meta.get("canonical_revision"),
        "book_id_contract": meta.get("book_id_contract"),
        "variant_id": variant,
        "status": "running" if tasks else "done",
        "voice_id": voice.voice_id,
        "voice_name": voice.name,
        "engine": engine_name or "",
        "sampling": job_sampling.canonical(),
        "auto_markup": bool(job_auto_markup),
        "sample_rate": int(job_sample_rate),
        "resume_partial_chunks": int(resume_partial_chunks),
        "speed": float(speed),
        "overwrite": bool(overwrite),
        "format": output_profile["format"],
        "ext": output_profile["ext"],
        "bitrate": int(output_profile.get("bitrate") or 0),
        "profile": str(output_profile.get("id") or ""),
        "format_label": output_profile["label"],
        "order": order,
        "total": len(tasks),
        "done": 0,
        "total_chars": total_chars,
        "done_chars": max(0, total_chars - pending_chars),
        "total_sentences": total_sentences,
        "done_sentences": max(0, total_sentences - pending_sentences),
        "pending_chars": pending_chars,
        "pending_sentences": pending_sentences,
        "task_chars_done": 0,
        "task_sentences_done": 0,
        "saved_chars": 0,
        "saved_sentences": 0,
        "synth_done": 0,
        "partial_chunks": len(partial_keys),
        "partial_chars": 0,
        "partial_sentences": 0,
        "partial_parts_seen": False,
        "synth_batches_done": 0,
        "synth_batches_total": 0,
        "qc_failures": 0,
        "rtf_synth_ms": 0,
        "rtf_audio_ms": 0,
        "skipped": skipped,
        "done_chapters": 0,
        "total_chapters": len(order),
        "current": None,
        "message": "" if tasks else "全部章节都已生成，无需处理",
        "started_at": now_iso(),
        "started_at_ts": time.time(),
        "updated_at": now_iso(),
        "stop_event": threading.Event(),
    }
    with _JOBS_LOCK:
        _JOBS[book_id] = job

    data.setdefault("voices", {})[variant] = entry
    data["default"] = variant
    _save_voices(book_id, data)
    _variant_dir(book_id, variant).mkdir(parents=True, exist_ok=True)

    meta["voice_id"] = voice.voice_id
    meta["voice_name"] = voice.name
    meta["speed"] = float(speed)
    meta["chunk_sentences"] = int(meta.get("chunk_sentences") or _chunk_sentences_default())
    try:
        _write_book(book_id, meta)
    except OSError:
        pass
    _save_job(book_id, variant, job)

    # meta was deep-copied at task admission; no second whole-book copy.
    meta_copy = dict(meta)
    context = {
        "book_id": book_id,
        "variant": variant,
        "meta": meta_copy,
        "meta_view": _with_chunk_sentences(meta_copy, {"chunk_sentences": chunk_sentences}),
        "tasks": list(tasks),
        "chunk_sentences": chunk_sentences,
        "job": job,
        "partial_dir": _variant_dir(book_id, variant) / "partial",
        "partial_chunks": set(partial_keys),
        "partial_stats": {},
        "ready_chapters": set(),
        "task_total": len(tasks),
    }
    if retry_rows is not None:
        context["retry_selection"] = retry_selection
        job["retry_selected_count"] = len(retry_rows)
        job["retry_affected_chunks"] = len(retry_selection)
        _save_job(book_id,variant,job)
    return job, context


@_gpu_lifecycle.scoped
def _run_single_job_thread(
    context: dict,
    voice: Any,
    speed: float,
    engine_name: str | None,
    output_profile: dict,
) -> None:
    performance.reset_pipeline()
    try:
        _run_contexts([context], voice, speed, engine_name, output_profile)
    finally:
        performance.finish_pipeline()
        release_generation_slot()


@_serialize_book_registration
def start_job(
    book_id: str,
    chapters: list[int] | None = None,
    voice_id: str | None = None,
    speed: float = 1.0,
    overwrite: bool = False,
    engine: str | None = None,
    profile_id: str | None = None,
    fmt: str | None = None,
    bitrate: int | None = None,
) -> dict:
    book_id = validate_id(book_id)
    meta = _read_book(book_id)
    if meta is None:
        raise FileNotFoundError(f"未登记的书: {book_id}")
    if meta.get("canonical_ref"):
        book_id = _md5_book_id(meta)
        if locate(book_id) is None:
            raise ValueError("规范正文内容ID未登记")

    if profile_id or fmt or bitrate is not None:
        output_profile = audio.resolve_profile(fmt, bitrate, profile_id)
    else:
        output_profile = reader_profile()
    if not pool_corpus.enabled():
        raise ValueError("共享语料池已关闭：持久合成需要共享池断点，不能写入旧 .part")
    pool_corpus.checkpoint_profile(output_profile.get("format"),output_profile.get("bitrate"))

    meta_chapters = meta.get("chapters") or {}
    if chapters:
        try:
            order = [int(i) for i in chapters if str(int(i)) in meta_chapters]
        except (TypeError, ValueError) as exc:
            raise ValueError("chapters 必须是整数列表") from exc
    else:
        order = sorted(int(i) for i in meta_chapters)
    if not order:
        raise ValueError("没有可生成的章节")

    voice = voice_service.resolve(voice_id)  # 找不到音色直接抛 FileNotFoundError
    engine_name = (engine or voice.engine_hint or "").strip() or None
    variant = variant_id_for(voice.voice_id, speed)

    # 显存已经低于硬安全线时不再开始新任务，避免把显存打满后整机卡死。
    if (engine_name or "").lower().startswith("qwen3tts"):
        try:
            from ..engines.qwen3tts import vram_info  # noqa: PLC0415

            info = vram_info()
        except Exception:  # noqa: BLE001
            info = {}
        if info.get("available") and info.get("level") == "critical":
            raise RuntimeError(
                f"显存不足（空闲 {info.get('free_mb')} MiB，安全线 {info.get('floor_mb')} MiB），"
                "请先关闭占用显存的程序或重启服务后再开始合成"
            )

    with _JOBS_LOCK:
        running = _JOBS.get(book_id)
        if running is not None and running.get("status") == "running":
            out = _public_job(running)
            out["already_running"] = True
            return out

        acquired = try_acquire_generation_slot()
        if not acquired:
            with _JOBS_LOCK:
                other = next(
                    (j for j in _JOBS.values() if j.get("status") == "running"), None
                )
            raise RuntimeError(
                f"另一个预生成任务正在运行（{other.get('book_id') if other else '未知'}），先停止它再开始"
            )

        try:
            job, context = _prepare_book_job(
                book_id,
                chapters,
                voice,
                float(speed),
                bool(overwrite),
                engine,
                output_profile,
            )
            if not context["tasks"]:
                release_generation_slot()
                return _public_job(job)

            thread = threading.Thread(
                target=_run_single_job_thread,
                args=(
                    context,
                    voice,
                    float(speed),
                    str(job.get("engine") or "") or None,
                    output_profile,
                ),
                name=f"reader-job-{book_id}-{variant}",
                daemon=True,
            )
            thread.start()
            return _public_job(job)
        except Exception:
            current = _JOBS.get(book_id)
            if current is not None and current.get("status") == "running":
                current["status"] = "error"
                current["message"] = "任务启动失败"
                try:
                    _save_job(book_id, str(current.get("variant_id") or variant), current)
                except OSError:
                    pass
            release_generation_slot()
            raise


# --------------------------------------------------------------------------- #
# 批量任务：一次按顺序合成多本已收录电子书的所选章节
# --------------------------------------------------------------------------- #
_BATCH_LOCK = threading.RLock()
_BATCH: dict[str, Any] | None = None
_BATCH_LOADED = False
_BATCH_STOP: threading.Event | None = None
_LAST_BATCH_ID_MS = 0
_BATCH_FILE = "batch_job.json"
_BATCH_SAVED_KEYS = (
    "pipeline","pipeline_failures",
    "pronounce_rules","pronounce_count",
    "sense_after","sense_retries","qc_retries","sense_failures","sense_stage",
    "id",
    "status",
    "voice_id",
    "voice_name",
    "engine",
    "speed",
    "overwrite",
    "profile",
    "format",
    "ext",
    "bitrate",
    "format_label",
    "variant_id",
    "items",
    "synth_batches_done",
    "synth_batches_total",
    "qc_failures",
    "shared_error",
    "retry_selected_count",
    "retry_affected_chunks",
    "retry_phase","retry_total","retry_pending","retry_attempted",
    "retry_soft_pending","retry_soft_attempted","retry_soft_finalized",
    "current_book_id",
    "message",
    "created_at",
    "started_at",
    "started_at_ts",
    "updated_at",
    "finished_at",
    "elapsed_sec",
)


def _new_batch_id() -> str:
    """Called under _BATCH_LOCK. Preserve the historic numeric public ID.

    Even same-millisecond starts or clock rollback cannot re-use the current
    or any previously issued in-process ID. The actual shutdown plan also
    matches the in-memory batch object and its timer epoch.
    """
    global _LAST_BATCH_ID_MS
    prior = re.fullmatch(r"batch-(\d+)", str((_BATCH or {}).get("id") or ""))
    prior_ms = int(prior.group(1)) if prior else 0
    _LAST_BATCH_ID_MS = max(int(time.time()*1000),prior_ms+1,_LAST_BATCH_ID_MS+1)
    return f"batch-{_LAST_BATCH_ID_MS}"


def _batch_file() -> Path:
    return _root() / _BATCH_FILE


def _batch_persistable(batch: dict) -> dict:
    return {key: batch.get(key) for key in _BATCH_SAVED_KEYS if key in batch}


def _save_batch(batch: dict) -> None:
    try:
        _atomic_write_json(_batch_file(), _batch_persistable(batch))
    except OSError:
        pass


def _merge_chapter_indices(left: list, right: list) -> list[int]:
    out: list[int] = []
    seen: set[int] = set()
    for raw in list(left or []) + list(right or []):
        try:
            value = int(raw)
        except (TypeError, ValueError):
            continue
        if value in seen:
            continue
        seen.add(value)
        out.append(value)
    return out


def _merge_batch_requests(books: list) -> list[dict]:
    """把批量请求里的同一本实体书（不同别名 book_id）合并成一条。

    阅读器用新的规范 book_id 登记后，书库里会同时存在旧 ID 和别名 ID；它们
    指向同一个语料目录，不能当成两本书重复合成。章节取并集，任一方传空
    （表示全选）则合并结果也是全选。
    """
    merged: dict[str, dict] = {}
    order: list[str] = []
    for raw in books:
        if isinstance(raw, dict):
            raw_book_id = raw.get("book_id")
            chapters_raw = raw.get("chapters")
        else:
            raw_book_id = raw
            chapters_raw = None
        book_id = validate_id(str(raw_book_id or ""))
        if chapters_raw is not None and not isinstance(chapters_raw, (list, tuple)):
            raise ValueError("chapters 必须是整数列表")
        chapter_list: list[int] = []
        if chapters_raw:
            try:
                chapter_list = [int(value) for value in chapters_raw]
            except (TypeError, ValueError) as exc:
                raise ValueError("chapters 必须是整数列表") from exc
        canonical = _canonical_book_id(book_id)
        target = merged.get(canonical)
        if target is None:
            merged[canonical] = {
                "book_id": canonical,
                "chapters": list(dict.fromkeys(chapter_list)) if chapter_list else None,
            }
            order.append(canonical)
            continue
        if target["chapters"] is None or not chapter_list:
            target["chapters"] = None
        else:
            target["chapters"] = list(
                dict.fromkeys(target["chapters"] + chapter_list)
            )
    return [merged[book_id] for book_id in order]


def _normalize_batch_items(batch: dict) -> bool:
    """历史 batch_job.json 里同一实体书可能存了两条不同别名，合并成一条。"""
    raw_items = batch.get("items")
    if not isinstance(raw_items, list):
        return False
    merged: dict[str, dict] = {}
    order: list[str] = []
    changed = False
    for raw in raw_items:
        if not isinstance(raw, dict):
            changed = True
            continue
        old_id = str(raw.get("book_id") or "")
        if not old_id:
            changed = True
            continue
        try:
            canonical = _canonical_book_id(old_id)
        except (OSError, ValueError):
            canonical = old_id
        item = raw
        if canonical != old_id:
            item = dict(raw)
            item["book_id"] = canonical
            changed = True
        if canonical not in merged:
            merged[canonical] = item
            order.append(canonical)
            continue
        changed = True
        target = merged[canonical]
        left = target.get("chapters") if isinstance(target.get("chapters"), list) else []
        right = item.get("chapters") if isinstance(item.get("chapters"), list) else []
        merged_chapters = _merge_chapter_indices(left, right)
        if merged_chapters != left:
            target = dict(target)
            target["chapters"] = merged_chapters
            merged[canonical] = target
    current = str(batch.get("current_book_id") or "")
    if current:
        try:
            canonical = _canonical_book_id(current)
        except (OSError, ValueError):
            canonical = current
        if canonical != current:
            batch["current_book_id"] = canonical
            changed = True
    if changed or len(order) != len(raw_items):
        batch["items"] = [merged[book_id] for book_id in order]
        return True
    return False


def _read_batch_file() -> dict | None:
    fp = _batch_file()
    if not fp.exists():
        return None
    try:
        data = json.loads(fp.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    if data.get("status") == "running":
        # 进程重启后线程已不存在：和单书任务一样标成 interrupted，重新开始
        # 时每本书仍按块哈希跳过已完成的块、复用中间片段，只补齐缺的部分。
        data["status"] = "interrupted"
        data["message"] = data.get("message") or "服务重启，批量任务已中断，重新开始会从缺失的块继续"
        data["current_book_id"] = ""
        for item in data.get("items") or []:
            if isinstance(item, dict) and item.get("status") == "running":
                item["status"] = "interrupted"
        data["updated_at"] = now_iso()
    if _normalize_batch_items(data):
        data["updated_at"] = now_iso()
        _save_batch(data)
    return data


def _batch_record() -> dict | None:
    global _BATCH, _BATCH_LOADED
    with _BATCH_LOCK:
        if not _BATCH_LOADED:
            _BATCH = _read_batch_file()
            _BATCH_LOADED = True
        return _BATCH


def _batch_plan_item(
    book_id: str,
    chapters: list[int] | None,
    variant: str,
    overwrite: bool,
    force_pending=None,
) -> dict:
    """登记一本待合成电子书：解析章节、预计算本次待合成的块/字/句数量。"""
    book_id = validate_id(book_id)
    meta = _read_book(book_id)
    if meta is None:
        raise FileNotFoundError(f"未登记的书: {book_id}")
    meta_chapters = meta.get("chapters") or {}
    if chapters:
        try:
            order: list[int] = []
            seen: set[int] = set()
            for value in chapters:
                index = int(value)
                if index in seen or str(index) not in meta_chapters:
                    continue
                seen.add(index)
                order.append(index)
        except (TypeError, ValueError) as exc:
            raise ValueError("chapters 必须是整数列表") from exc
    else:
        order = sorted(int(index) for index in meta_chapters)
    if not order:
        raise ValueError(f"《{meta.get('name') or book_id}》没有可生成的章节")

    data = _load_voices(book_id)
    entry = (data.get("voices") or {}).get(variant) or {}
    view = _with_chunk_sentences(meta, entry)
    tasks, skipped = _build_tasks(book_id, view, variant, order, overwrite, force_pending)
    chunk_sentences = int(view.get("__chunk_sentences") or _chunk_sentences_default())
    pending_chars = 0
    pending_sentences = 0
    for chapter, chunk in tasks:
        chapter_meta = (meta.get("chapters") or {}).get(str(chapter)) or {}
        sentences = chapter_meta.get("sentences") or []
        first = chunk * chunk_sentences
        chunk_sentences_list = sentences[first : first + chunk_sentences]
        pending_chars += sum(len(sentence) for sentence in chunk_sentences_list)
        pending_sentences += sum(
            1 for sentence in chunk_sentences_list if str(sentence or "").strip()
        )
    return {
        "book_id": book_id,
        "name": meta.get("name") or book_id,
        "chapters": order,
        "status": "pending",
        "variant_id": variant,
        "pending_chars": pending_chars,
        "pending_sentences": pending_sentences,
        "pending_chunks": len(tasks),
        "skipped": skipped,
        "job": None,
        "message": "",
    }


def _batch_item_job(batch: dict, item: dict) -> dict | None:
    status = str(item.get("status") or "pending")
    if status == "pending":
        return None
    book_id = str(item.get("book_id") or "")
    variant = str(item.get("variant_id") or batch.get("variant_id") or "")
    if status in {"running", "interrupted"}:
        try:
            live = job_state(book_id, variant or None)
        except (ValueError, FileNotFoundError):
            live = None
        if live is not None:
            return live
    saved = item.get("job")
    return {k:v for k,v in saved.items() if k != "failure_details"} if isinstance(saved, dict) else None


def _public_batch_item(batch: dict, item: dict) -> dict:
    job = _batch_item_job(batch, item)
    status = str(item.get("status") or "pending")
    pending_chars = int(item.get("pending_chars") or 0)
    pending_sentences = int(item.get("pending_sentences") or 0)
    pending_chunks = int(item.get("pending_chunks") or 0)
    done_chars = 0
    done_sentences = 0
    done_chunks = 0
    job_done = bool(job and job.get("status") == "done")
    if status == "done" or job_done:
        done_chars = pending_chars
        done_sentences = pending_sentences
        done_chunks = pending_chunks
    elif job:
        done_chars = min(pending_chars, int(job.get("task_chars_done") or 0))
        done_sentences = min(
            pending_sentences, int(job.get("task_sentences_done") or 0)
        )
        done_chunks = min(pending_chunks, int(job.get("chunks_done") or 0))
    percent = round(done_chars / pending_chars * 100, 1) if pending_chars > 0 else (
        100.0 if status == "done" else 0.0
    )
    out = {
        "book_id": str(item.get("book_id") or ""),
        "name": str(item.get("name") or item.get("book_id") or ""),
        "chapters": list(item.get("chapters") or []),
        "status": status,
        "variant_id": str(item.get("variant_id") or batch.get("variant_id") or ""),
        "pending_chars": pending_chars,
        "pending_sentences": pending_sentences,
        "pending_chunks": pending_chunks,
        "done_chars": done_chars,
        "done_sentences": done_sentences,
        "done_chunks": done_chunks,
        "failure_count": int((job or {}).get("failure_count") or 0),
        "percent": min(percent, round(done_chunks/pending_chunks*100,1)) if status == "completed_with_failures" and pending_chunks else percent,
        "message": str(
            (job or {}).get("message") or item.get("message") or ""
        ),
    }
    if job is not None:
        out["job"] = job
    # Historical batches written before failure attribution repeated one error across books.
    if status == "error" and not (job or {}).get("failure_count"):
        repeated = sum(1 for other in batch.get("items") or []
                       if other.get("status") == "error"
                       and str((other.get("job") or {}).get("message") or other.get("message") or "") == out["message"])
        if repeated > 1:
            out["message"] = "旧版批量失败记录未标明本书的具体失败句；续跑后将显示准确位置。"
    return out


def _public_batch(batch: dict, already_running: bool = False) -> dict:
    with _BATCH_LOCK:
        status = str(batch.get("status") or "idle")
        items_out: list[dict] = []
        live_items: dict[str, dict] = {}
        for raw in batch.get("items") or []:
            if not isinstance(raw, dict):
                continue
            item = _public_batch_item(batch, raw)
            items_out.append(item)
            if item.get("job") is not None:
                live_items[item["book_id"]] = item["job"]

        task_chars_total = sum(item["pending_chars"] for item in items_out)
        task_chars_done = sum(item["done_chars"] for item in items_out)
        task_sentences_total = sum(item["pending_sentences"] for item in items_out)
        task_sentences_done = sum(item["done_sentences"] for item in items_out)
        task_chunks_total = sum(item["pending_chunks"] for item in items_out)
        task_chunks_done = sum(item["done_chunks"] for item in items_out)
        intermediate_chars = 0
        intermediate_sentences = 0
        intermediate_chunks = 0
        synth_batches_done = 0
        synth_batches_total = 0
        skipped = 0
        rtf_synth_ms = 0
        rtf_audio_ms = 0
        resume_partial_chunks = 0
        for job in live_items.values():
            intermediate_chars += int(job.get("intermediate_chars") or 0)
            intermediate_sentences += int(job.get("intermediate_sentences") or 0)
            intermediate_chunks += int(job.get("intermediate_chunks") or 0)
            synth_batches_done += int(job.get("synth_batches_done") or 0)
            synth_batches_total += int(job.get("synth_batches_total") or 0)
            skipped += int(job.get("skipped") or 0)
            rtf_synth_ms += int(job.get("rtf_synth_ms") or 0)
            rtf_audio_ms += int(job.get("rtf_audio_ms") or 0)
            resume_partial_chunks += int(job.get("resume_partial_chunks") or 0)
        if (
            batch.get("synth_batches_done") is not None
            or batch.get("synth_batches_total") is not None
        ):
            # 多书合池时每本书共享同一组全局合成批；任务级计数不能按书相加。
            synth_batches_done = int(batch.get("synth_batches_done") or 0)
            synth_batches_total = int(batch.get("synth_batches_total") or 0)

        current_book_id = str(batch.get("current_book_id") or "")
        current_item = next(
            (
                item
                for item in items_out
                if item["book_id"] == current_book_id and item["status"] == "running"
            ),
            None,
        )
        live_job = live_items.get(current_book_id) if current_item else None
        if live_job is None:
            # 当前书已完成或状态切换瞬间，尽量回退到任意仍在运行的书，
            # 避免顶部进度条/BatchJob.current 在任务进行中突然变成空。
            for item in items_out:
                if item["status"] != "running":
                    continue
                candidate_job = live_items.get(item["book_id"])
                if candidate_job is not None:
                    current_item = item
                    current_book_id = item["book_id"]
                    live_job = candidate_job
                    break
        current = None
        saving = None
        live_batch = None
        if live_job:
            book_label = current_item.get("name") if current_item else ""
            current = live_job.get("current")
            saving = live_job.get("saving")
            live_batch = live_job.get("batch")
            if isinstance(current, dict):
                current = {
                    **current,
                    "book_id": current_book_id,
                    "book_name": book_label,
                }
            if isinstance(saving, dict):
                saving = {
                    **saving,
                    "book_id": current_book_id,
                    "book_name": book_label,
                }
        if not isinstance(saving, dict):
            for item in items_out:
                if item["status"] != "running":
                    continue
                candidate_job = live_items.get(item["book_id"])
                if isinstance(candidate_job, dict) and isinstance(
                    candidate_job.get("saving"), dict
                ):
                    saving = {
                        **candidate_job["saving"],
                        "book_id": item["book_id"],
                        "book_name": item.get("name", ""),
                    }
                    break
        if not isinstance(live_batch, dict):
            for item in items_out:
                if item["status"] != "running":
                    continue
                candidate_job = live_items.get(item["book_id"])
                if isinstance(candidate_job, dict) and isinstance(
                    candidate_job.get("batch"), dict
                ):
                    live_batch = candidate_job["batch"]
                    break

        started_ts = batch.get("started_at_ts")
        elapsed = None
        if status == "running" and started_ts:
            elapsed = max(0.0, time.time() - float(started_ts))
        elif batch.get("elapsed_sec") is not None:
            elapsed = float(batch.get("elapsed_sec") or 0)
        elif started_ts:
            elapsed = max(0.0, time.time() - float(started_ts))
        eta = None
        if status == "running" and elapsed is not None:
            remaining_chars = max(0, task_chars_total - task_chars_done)
            pred = _predict_remaining(batch, remaining_chars)
            if pred is not None:
                if remaining_chars <= 0:
                    eta = 0.0
                elif rtf_synth_ms > 0 and rtf_audio_ms > 0:
                    eta = pred["estimated_audio_ms"] / 1000.0 * (
                        rtf_synth_ms / rtf_audio_ms
                    )
            if eta is None and pred is None:
                if task_chars_total > 0 and task_chars_done > 0:
                    eta = elapsed / task_chars_done * remaining_chars
                elif isinstance(live_batch, dict):
                    batch_done = int(live_batch.get("done") or 0)
                    batch_total = int(live_batch.get("total") or 0)
                    if batch_done > 0 and batch_total > batch_done:
                        eta = elapsed / batch_done * (batch_total - batch_done)
        percent = (
            task_chars_done / task_chars_total * 100
            if task_chars_total > 0
            else (100.0 if status == "done" else 0.0)
        )
        out = {
            "id": str(batch.get("id") or ""),
            "status": status,
            "running": status == "running",
            "voice_id": str(batch.get("voice_id") or ""),
            "voice_name": str(batch.get("voice_name") or ""),
            "engine": str(batch.get("engine") or ""),
            "speed": float(batch.get("speed") or 1.0),
            "overwrite": bool(batch.get("overwrite")),
            "profile": str(batch.get("profile") or ""),
            "format": str(batch.get("format") or ""),
            "bitrate": int(batch.get("bitrate") or 0),
            "format_label": str(batch.get("format_label") or ""),
            "variant_id": str(batch.get("variant_id") or ""),
            "pipeline": batch.get("pipeline"),
            "pipeline_failures": list(batch.get("pipeline_failures",[])),
            "pronounce_rules": batch.get("pronounce_rules"),
            "pronounce_count": batch.get("pronounce_count"),
            "sense_after": bool(batch.get("sense_after")),
            "sense_retries": batch.get("sense_retries",1),
            "qc_retries": batch.get("qc_retries",3),
            "sense_failures": int(batch.get("sense_failures") or 0),
            "sense_stage": batch.get("sense_stage",""),
            "total_books": len(items_out),
            "done_books": sum(1 for item in items_out if item["status"] == "done"),
            "completed_books": sum(item["status"] in {"done", "completed_with_failures"} for item in items_out),
            "failure_count": sum(item["failure_count"] for item in items_out),
            "retry_selected_count": int(batch.get("retry_selected_count") or 0),
            "retry_affected_chunks": int(batch.get("retry_affected_chunks") or 0),
            "retry_total": int(batch.get("retry_total") or 0),
            "retry_phase": str(batch.get("retry_phase") or "idle"),
            "retry_pending": int(batch.get("retry_pending") or 0),
            "retry_attempted": int(batch.get("retry_attempted") or 0),
            "retry_soft_pending": int(batch.get("retry_soft_pending") or 0),
            "retry_soft_attempted": int(batch.get("retry_soft_attempted") or 0),
            "retry_soft_finalized": int(batch.get("retry_soft_finalized") or 0),
            "current_book_id": current_book_id,
            "current_book_name": str((current_item or {}).get("name") or ""),
            "items": items_out,
            "task_chars_total": task_chars_total,
            "task_chars_done": task_chars_done,
            "task_sentences_total": task_sentences_total,
            "task_sentences_done": task_sentences_done,
            "task_chunks_total": task_chunks_total,
            "task_chunks_done": task_chunks_done,
            "chunks_total": task_chunks_total,
            "chunks_done": task_chunks_done,
            "pending_chars": task_chars_total,
            "pending_sentences": task_sentences_total,
            "total_chars": sum(
                int((job or {}).get("total_chars") or 0)
                for job in live_items.values()
            ),
            "done_chars": sum(
                int((job or {}).get("done_chars") or 0)
                for job in live_items.values()
            ),
            "total_sentences": sum(
                int((job or {}).get("total_sentences") or 0)
                for job in live_items.values()
            ),
            "done_sentences": sum(
                int((job or {}).get("done_sentences") or 0)
                for job in live_items.values()
            ),
            "synth_batches_done": synth_batches_done,
            "synth_batches_total": synth_batches_total,
            "qc_failures": int(batch.get("qc_failures") or 0),
            "intermediate_chars": intermediate_chars,
            "intermediate_sentences": intermediate_sentences,
            "intermediate_chunks": intermediate_chunks,
            "rtf_synth_ms": rtf_synth_ms,
            "rtf_audio_ms": rtf_audio_ms,
            "rtf": (
                round(rtf_synth_ms / rtf_audio_ms, 4)
                if rtf_audio_ms > 0
                else None
            ),
            "resume_partial_chunks": resume_partial_chunks,
            "skipped": skipped,
            "percent": min(percent, task_chunks_done/task_chunks_total*100) if status == "completed_with_failures" and task_chunks_total else percent,
            "batch": live_batch,
            "current": current,
            "saving": saving,
            "message": str(batch.get("message") or ""),
            "created_at": str(batch.get("created_at") or ""),
            "started_at": str(batch.get("started_at") or ""),
            "updated_at": str(batch.get("updated_at") or ""),
            "finished_at": str(batch.get("finished_at") or ""),
            "elapsed_sec": round(elapsed, 1) if elapsed is not None else None,
            "eta_sec": round(eta, 1) if eta is not None else None,
        }
        if status == "error" and any(str(item.get("message") or "").startswith("旧版批量失败记录") for item in items_out):
            original = re.sub(r"^《[^》]+》", "", str(batch.get("message") or ""))
            out["message"] = "历史批量失败（旧版未记录准确书籍归属）：" + original
        if already_running:
            out["already_running"] = True
        return out


def batch_state() -> dict | None:
    """返回可恢复的批量任务。保留磁盘历史，跳过已经移除的书籍版本。"""
    with _BATCH_LOCK:
        batch = _batch_record()
        if batch is None:
            return None
        if batch.get("status") != "running":
            # 同名的其他版本可能有不同的章节顺序，不能按书名套用旧选章。
            items = [item for item in batch.get("items") or []
                     if isinstance(item, dict) and _read_book(str(item.get("book_id") or ""))]
            if not items:
                return None
            batch = dict(batch, items=items)
            if not any(item["book_id"] == batch.get("current_book_id") for item in items):
                batch["current_book_id"] = ""
        return _public_batch(batch)


@_gpu_lifecycle.scoped
def _run_batch(
    batch: dict,
    stop_event: threading.Event,
    contexts: list[dict],
    voice: Any,
    speed: float,
    engine_name: str | None,
    output_profile: dict,
) -> None:
    """后台批量任务：所有所选书的待合成块合并成一个全局句池，按句长排序切批。"""
    global _BATCH_STOP
    performance.reset_pipeline()
    shared_retry = None
    status = "done"
    message = ""
    started_ts = float(batch.get("started_at_ts") or time.time())
    item_by_book = {
        str(item.get("book_id") or ""): item
        for item in (batch.get("items") or [])
        if isinstance(item, dict)
    }

    def _sync_item(ctx: dict, final_status: str | None = None) -> None:
        item = item_by_book.get(str(ctx.get("book_id") or ""))
        if item is None:
            return
        job = ctx["job"]
        with _JOBS_LOCK:
            public_job = _public_job(job)
            job_status = str(job.get("status") or "")
            job_message = str(job.get("message") or "")
        with _BATCH_LOCK:
            if final_status is not None:
                item["status"] = final_status
            elif job_status and item.get("status") in {"running", "pending"}:
                item["status"] = job_status
            item["job"] = public_job
            item["message"] = job_message
            item["variant_id"] = str(ctx.get("variant") or item.get("variant_id") or "")
            if (
                batch.get("current_book_id") == item.get("book_id")
                and job_status != "running"
            ):
                nxt = next(
                    (c for c in contexts if c["job"].get("status") == "running"),
                    None,
                )
                batch["current_book_id"] = str(nxt["book_id"]) if nxt else ""
            batch["updated_at"] = now_iso()
            _save_batch(batch)

    try:
        if batch.get("pronounce_rules"):
            from . import pronunciation
            batch["message"]="正在准备本批次纠音规则"
            batch["pronounce_count"]=0
            for ctx in contexts:
                ctx["pronouncer"] = (None if ctx["book_id"].startswith("draft_") else
                                     pronunciation.compile_rules(batch["pronounce_rules"],ctx["book_id"]))
            batch["message"]="正在合成本批次缺失片段"
        with _BATCH_LOCK:
            for ctx in contexts:
                item = item_by_book.get(str(ctx["book_id"]))
                if item is None:
                    continue
                if ctx["tasks"]:
                    item["status"] = "running"
                else:
                    item["status"] = "done"
                    with _JOBS_LOCK:
                        item["job"] = _public_job(ctx["job"])
                    item["message"] = str(ctx["job"].get("message") or "")
                item["variant_id"] = str(ctx["variant"])
                item["pending_chars"] = int(ctx["job"].get("pending_chars") or 0)
                item["pending_sentences"] = int(ctx["job"].get("pending_sentences") or 0)
                item["pending_chunks"] = int(ctx["job"].get("total") or 0)
            first_running = next((c for c in contexts if c["tasks"]), None)
            batch["current_book_id"] = (
                str(first_running["book_id"]) if first_running else ""
            )
            batch["updated_at"] = now_iso()
            _save_batch(batch)

        def _on_context_done(ctx: dict, final_status: str) -> None:
            _sync_item(ctx, final_status)

        # 同一批次里按实际合成配置分组：正常情况全部同组（一个全局句池）；
        # 历史断点沿用了不同采样/引擎参数的少数书才单独成组，参数不混用。
        grouped: dict[tuple, list[dict]] = {}
        order: list[tuple] = []
        for ctx in contexts:
            if not ctx["tasks"]:
                continue
            job = ctx["job"]
            key = (
                str(job.get("engine") or ""),
                json.dumps(
                    job.get("sampling") or {},
                    sort_keys=True,
                    ensure_ascii=False,
                    default=str,
                ),
                bool(job.get("auto_markup", True)),
                int(job.get("sample_rate") or 0),
            )
            if key not in grouped:
                grouped[key] = []
                order.append(key)
            grouped[key].append(ctx)
        # The entire batch has one actual-failure ledger and two phases.
        # Different sampling/engine configurations stay in separate GPU calls.
        if batch.get("pipeline"):
            from .dubbing_pipeline import BatchChecks, Pipeline
            batch["_checks"] = BatchChecks(Pipeline(**batch["pipeline"]),voice,batch["pipeline_failures"])
        shared_retry = (failure_store.RetryFailures(_failure_file())
                        if not any("retry_selection" in c for c in contexts) else None)
        pending_by_config = {}
        if shared_retry is not None:
            from . import review_coord
            review_coord.set_active(shared_retry)

        for key in order:
            if stop_event.is_set():
                break
            group_contexts = grouped[key]
            job0 = group_contexts[0]["job"]
            _run_contexts(
                group_contexts,
                voice,
                float(speed),
                str(job0.get("engine") or "") or None,
                output_profile,
                batch=batch,
                extra_stop_event=stop_event,
                on_context_done=_on_context_done,
                shared_retry=shared_retry,
                phase_limit="first_pass" if shared_retry is not None else None,
                deferred_out=pending_by_config.setdefault(key,[]) if shared_retry is not None else None,
            )
        if shared_retry is not None and not stop_event.is_set():
            batch["retry_total"]=shared_retry.pending()+len(getattr(shared_retry,"soft_pending_ids",()))
            for key in order:
                if stop_event.is_set():
                    break
                pending = pending_by_config.get(key,[])
                if not pending:
                    continue
                group_contexts = [c for c in grouped[key]
                                  if c["job"].get("status") == "running"
                                  and any(c is e[0] for e in pending)]
                allowed={id(c) for c in group_contexts}
                pending=[e for e in pending if id(e[0]) in allowed]
                if not pending:
                    continue
                job0=group_contexts[0]["job"]
                _run_contexts(group_contexts,voice,float(speed),
                    str(job0.get("engine") or "") or None,output_profile,
                    batch=batch,extra_stop_event=stop_event,on_context_done=_on_context_done,
                    shared_retry=shared_retry,phase_limit="retry",deferred_tasks=pending)
        # 停止/异常时还没轮到或没跑完的配置组，统一标记为 stopped。
        for ctx in contexts:
            job = ctx["job"]
            if str(job.get("status") or "") == "running":
                final = "stopped" if stop_event.is_set() else "error"
                with _JOBS_LOCK:
                    job["status"] = final
                    job["message"] = "已停止" if final == "stopped" else "任务未完成"
                    job["current"] = None
                    job.pop("batch", None)
                    job["updated_at"] = now_iso()
                    job["finished_at"] = now_iso()
                    job.pop("stop_event", None)
                    _save_job(ctx["book_id"], ctx["variant"], job)
                _sync_item(ctx, final)

        items = [item for item in (batch.get("items") or []) if isinstance(item, dict)]
        statuses = [str(item.get("status") or "") for item in items]
        if stop_event.is_set():
            status = "stopped"
            message = "已停止"
        elif any(value == "error" for value in statuses):
            status = "error"
            err_item = next(
                (item for item in items if item.get("status") == "error"), {}
            )
            err_message = str(err_item.get("message") or "合成失败")
            err_name = err_item.get("name") or err_item.get("book_id") or ""
            shared_error = batch.get("shared_error")
            message = ("共享任务异常：" + str(shared_error)) if shared_error else (f"《{err_name}》{err_message}" if err_name else err_message)
        elif statuses and all(value in {"done","completed_with_failures"} for value in statuses) and "completed_with_failures" in statuses:
            status = "completed_with_failures"
            count = sum(int((item.get("job") or {}).get("failure_count") or 0) for item in items)
            message = (f"已处理全部任务，{count} 个片段未通过质检；其余语料已保存。" if count
                       else "已处理选中片段；部分分块仍有未选中缺失片段，不标记为完整。")
        elif statuses and all(value == "done" for value in statuses):
            status = "done"
            message = "已全部生成"
        else:
            status = "stopped"
            message = str(batch.get("message") or "已停止")
        with _BATCH_LOCK:
            batch["sense_closed"]=True
        if batch.get("sense_after"):
            batch["sense_stage"]=f"SenseVoice 不通过 {batch['sense_failures']} 次"
    except Exception as exc:  # noqa: BLE001  后台线程必须把失败写回批量任务
        status = "error"
        message = f"{type(exc).__name__}: {exc}"[:500]
        for ctx in contexts:
            job = ctx["job"]
            if str(job.get("status") or "") != "running":
                continue
            with _JOBS_LOCK:
                job["status"] = "error"
                job["message"] = "共享合成任务异常，本书尚未完成；具体原因请看批量任务日志。" if len(contexts) > 1 else message
                job["current"] = None
                job.pop("batch", None)
                job["updated_at"] = now_iso()
                job["finished_at"] = now_iso()
                job.pop("stop_event", None)
                _save_job(ctx["book_id"], ctx["variant"], job)
            _sync_item(ctx, "error")
    finally:
        if shared_retry is not None:
            from . import review_coord
            review_coord.clear_active(shared_retry)
            review_coord.sync(shared_retry)
            shared_retry.close_audio_capture()
        checks = batch.pop("_checks",None)
        if checks:
            checks.close()
        performance.finish_pipeline()
        with _BATCH_LOCK:
            for ctx in contexts:
                item = item_by_book.get(str(ctx["book_id"]))
                if item is None:
                    continue
                job = ctx["job"]
                with _JOBS_LOCK:
                    item["job"] = _public_job(job)
                if item.get("status") in {"running", "pending"}:
                    item["status"] = str(job.get("status") or item.get("status"))
                item["message"] = str(job.get("message") or item.get("message") or "")
            batch["status"] = status
            if shared_retry is not None:
                batch["retry_phase"]="idle"
                batch["retry_pending"]=shared_retry.pending()
                batch["retry_attempted"]=shared_retry.attempted
                batch["retry_soft_pending"]=len(getattr(shared_retry,"soft_pending_ids",()))
                batch["retry_soft_attempted"]=getattr(shared_retry,"soft_attempted",0)
                batch["retry_soft_finalized"]=getattr(shared_retry,"soft_finalized",0)
            if batch.get("pipeline_failures"):
                message += f" · 管道记录 {len(batch['pipeline_failures'])} 项未通过，请复核"
                from . import batch_shutdown
                batch_shutdown.plan.cancel_batch(batch,"管道检查未通过，已取消关机计划")
            batch["message"] = message or str(batch.get("message") or "")
            batch["current_book_id"] = ""
            batch["finished_at"] = now_iso()
            batch["updated_at"] = now_iso()
            try:
                batch["elapsed_sec"] = round(
                    max(0.0, time.time() - started_ts), 1
                )
            except (TypeError, ValueError):
                pass
            _save_batch(batch)
            if _BATCH_STOP is stop_event:
                _BATCH_STOP = None
        # Hand off the generation slot only for separately submitted requests.
        # The batch worker never drains a regeneration queue.
        requests=getattr(shared_retry,"regen_requests",())
        if requests and not stop_event.is_set() and status!="error":
            from . import quality_regen
            try:
                quality_regen.start_requests(sys.modules[__name__],requests)
            except Exception:
                release_generation_slot()
                logger.exception("独立重生成任务启动失败")
        else:
            release_generation_slot()


def _shutdown_batch_eligibility(batch):
    """Called under _BATCH_LOCK then _JOBS_LOCK; never arm from disk history."""
    if (batch is None or batch.get("status") != "running" or _BATCH_STOP is None
            or _BATCH_STOP.is_set() or batch.get("stop_requested") or not generation_slot_reserved()):
        return False, "当前没有可启用关机的运行中批量任务，或任务正在停止。"
    # Per-book stop can be requested independently of the batch stop event.
    # Keep the job lock through configure(), not just this eligibility read.
    for item in batch.get("items") or []:
        job = _JOBS.get(str(item.get("book_id") or "")) or {}
        event = job.get("stop_event")
        if (job.get("stop_requested") or (event is not None and event.is_set())
                or job.get("status") in {"stopped","error"}
                or (job.get("status")=="completed_with_failures" and not int(job.get("failure_count") or 0))):
            return False, "批量任务中已有书籍停止或异常未完成，不能启用完成后关机。"
    return True, "仅自然处理完毕（允许最终质检跳过）且确认语料与失败清单均已保存后关机；停止、异常或缺失数据不关机。"


def batch_shutdown_state() -> dict:
    from . import batch_shutdown

    with _BATCH_LOCK, _JOBS_LOCK:
        batch = _BATCH
        allowed, reason = _shutdown_batch_eligibility(batch)
        view=batch_shutdown.plan.view(batch,allowed,reason)
        view["can_preselect"]=bool(batch_shutdown.supported() and not generation_slot_reserved()
            and not view["armed"] and not (batch and batch.get("status")=="running")
            and view["state"] in ("idle","cancelled","failed"))
        return view


def configure_batch_shutdown(task_id: str, armed: bool) -> dict:
    from . import batch_shutdown

    with _BATCH_LOCK, _JOBS_LOCK:
        batch = _BATCH
        allowed, reason = _shutdown_batch_eligibility(batch)
        return batch_shutdown.plan.configure(batch,task_id,armed,allowed,reason)


def _shutdown_final_reason(batch, stop_event, contexts):
    """Return a reason to fail closed, or None for durable natural success."""
    if _BATCH is not batch:
        return "已启动其他批量任务，取消原关机计划。"
    if stop_event.is_set() or batch.get("stop_requested") or batch.get("status")=="stopped":
        return "合成任务已停止，取消完成后关机。"
    status=batch.get("status")
    if (status not in {"done","completed_with_failures"} or batch.get("shared_error")
            or int(batch.get("retry_pending") or 0) or int(batch.get("retry_soft_pending") or 0)
            or not batch.get("finished_at") or not contexts):
        return "合成任务未自然成功完成或仍有未处理结果，已取消关机计划。"
    items=batch.get("items") or []
    if not items or any(item.get("status") not in {"done","completed_with_failures"} for item in items):
        return "选中书籍尚未全部自然处理完毕，已取消关机计划。"
    if status=="done" and any(item.get("status")!="done" for item in items):
        return "批量与子任务结束状态不一致，已取消关机计划。"
    # Existing save helpers swallow OSError. Read back this exact terminal
    # task and each exact child job; never shut down based only on RAM progress.
    saved=json.loads(_batch_file().read_text(encoding="utf8"))
    if (saved.get("id")!=batch.get("id") or saved.get("status")!=status
            or saved.get("finished_at")!=batch.get("finished_at") or saved.get("items")!=items
            or saved.get("shared_error") or saved.get("stop_requested")):
        return "未确认批量任务最终记录已持久化，已取消关机计划。"
    for ctx in contexts:
        job=ctx["job"]
        persisted=_load_job_file(ctx["book_id"],ctx["variant"])
        child_status=job.get("status")
        count=int(job.get("failure_count") or 0)
        event=job.get("stop_event")
        if (child_status not in {"done","completed_with_failures"} or job.get("stop_requested")
                or (event is not None and event.is_set())
                or (child_status=="done" and (count or job.get("done")!=job.get("total")))
                or (child_status=="completed_with_failures" and (status!="completed_with_failures"
                    or count<=0 or not job.get("finished_at") or "retry_selection" in ctx))
                or not persisted or not job.get("task_id")
                or persisted.get("stop_requested")
                or any(persisted.get(k)!=job.get(k) for k in
                       ("task_id","status","finished_at","done","total","failure_count"))):
            return "未确认全部子任务自然结束并保存，已取消关机计划。"
    if status=="completed_with_failures":
        from . import shutdown_completion
        return shutdown_completion.verify_qc_skips(batch,contexts,_failure_file(),pool_corpus.root()/"pool.sqlite3")
    return None


def _shutdown_tail_reason(batch):
    # Only performed when the user armed the plan, after all work has returned.
    # No BLOBs, no mutation: a queued/unpublished or newly failed manual tail
    # must not be overlooked just because all normal books say done.
    from contextlib import closing
    import sqlite3

    path=pool_corpus.root()/"pool.sqlite3"
    if not path.is_file():
        return "无法确认共享语料池存储，已取消关机计划。"
    with closing(sqlite3.connect(path.resolve().as_uri()+"?mode=ro",uri=True,timeout=.5)) as db:
        if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='quality_regenerations'").fetchone():
            return None
        if db.execute("SELECT 1 FROM quality_regenerations WHERE state IN ('queued','running','prepared') LIMIT 1").fetchone():
            return "仍有待处理或未发布的人工定向再生，已取消关机计划。"
        if not batch.get("started_at"):
            return "无法确认尾部任务范围，已取消关机计划。"
        if db.execute("SELECT 1 FROM quality_regenerations WHERE state='failed' AND updated_at>=? LIMIT 1",
                      (batch["started_at"],)).fetchone():
            return "本次任务期间有人工定向再生失败，已取消关机计划。"
    return None


def _run_batch_worker(batch, stop_event, contexts, voice, speed, engine_name, output_profile):
    """Observe the real worker AFTER its outer GPU lifecycle scope exits."""
    from . import batch_shutdown

    try:
        _run_batch(batch,stop_event,contexts,voice,speed,engine_name,output_profile)
    except BaseException:
        batch_shutdown.plan.cancel_batch(batch,"批量任务异常退出，已取消关机计划。")
        raise
    if batch.get("sense_failed"):
        batch_shutdown.plan.cancel_batch(batch,batch["sense_stage"])
        return
    if not batch_shutdown.plan.is_armed(batch):
        return
    try:
        with _BATCH_LOCK:
            with _gpu_lifecycle.configuration_guard() as active_scopes:
                if active_scopes or generation_slot_reserved():
                    batch_shutdown.plan.cancel_batch(batch,"仍有任务运行或收尾，取消关机计划。")
                    return
                reason=_shutdown_final_reason(batch,stop_event,contexts)
                if reason:
                    batch_shutdown.plan.cancel_batch(batch,reason)
                    return
                reason=_shutdown_tail_reason(batch)
                if reason:
                    batch_shutdown.plan.cancel_batch(batch,reason)
                    return
                skipped=sum(int(ctx["job"].get("failure_count") or 0) for ctx in contexts)
                batch_shutdown.plan.start_countdown(batch,skipped=skipped)
    except Exception:
        logger.exception("无法确认批量任务安全关机条件")
        batch_shutdown.plan.cancel_batch(batch,"无法确认终态或写入是否完成，已取消关机计划。")


def configure_batch_sense(task_id,enabled):
    with _BATCH_LOCK:
        batch=_BATCH
        if not batch or batch["id"]!=task_id or batch["status"]!="running" or batch.get("sense_closed"):
            raise ValueError("当前批次已结束或进入自检阶段")
        if batch["sense_after"] != enabled:
            raise ValueError("分句自检在音频质检前执行，请在开始批量合成前设置")
        return {"sense_after":enabled}


def start_batch_job(
    books: list[dict],
    voice_id: str | None = None,
    speed: float = 1.0,
    overwrite: bool = False,
    engine: str | None = None,
    profile_id: str | None = None,
    fmt: str | None = None,
    bitrate: int | None = None,
    retry_ids: list[str] | None = None,
    sense_after: bool = False,
    pronounce_rules: dict | None = None,
    sense_retries: int = 1,
    qc_retries: int = 3,
    shutdown_after: bool = False,
    pipeline=None,
) -> dict:
    """开始一个多本电子书批量任务。

    所有所选书的待合成块会在同一个全局句池里按句长排序后一起切批合成，
    不再一本书一本书串行执行；每本书仍保留独立的 `job.json`、输出块与
    `.part` 中间文件，按书查询/停止与中断续跑行为不变。
    """
    global _BATCH, _BATCH_LOADED, _BATCH_STOP
    from . import batch_admission
    if not isinstance(books, (list, tuple)):
        raise ValueError("books 必须是书籍列表")
    if retry_ids is None:
        # Omitted/null chapters means whole book; explicitly [] means none.
        books = [b for b in books if not (isinstance(b,dict) and b.get("chapters")==[])]
        if not books:return batch_admission.response("empty_selection")
    elif not books:
        raise ValueError("请至少选择一本电子书")
    if profile_id or fmt or bitrate is not None:
        output_profile = audio.resolve_profile(fmt, bitrate, profile_id)
    else:
        output_profile = reader_profile()
    voice = voice_service.resolve(voice_id)
    engine_name = (engine or voice.engine_hint or "").strip() or None
    variant = variant_id_for(voice.voice_id, float(speed))
    with _BATCH_LOCK:
        existing = _batch_record()
        if existing is not None and existing.get("status") == "running":
            if retry_ids is not None:
                raise RuntimeError("另一个批量合成任务正在运行")
            return _public_batch(existing, already_running=True)
        with _JOBS_LOCK:
            other = next(
                (j for j in _JOBS.values() if j.get("status") == "running"), None
            )
        if other is not None or _GEN_LOCK.locked():
            other_id = other.get("book_id") if other else "未知"
            raise RuntimeError(
                f"另一个预生成任务正在运行（{other_id}），先停止它再开始"
            )
        merged = _merge_batch_requests(books)
        if pipeline is not None:
            pipeline.stages()
            qc_retries = pipeline.engine_retries
            sense_after = "sense" in pipeline.checks
            sense_retries = pipeline.checks["sense"].retries if sense_after else 0
        force_pending = {}
        if retry_ids is None and not overwrite:
            # Serialize this read proof against actual admissions and text
            # revision APIs without taking a generation slot. This also
            # avoids causing an already-armed older shutdown timer to see
            # the read-only preflight as a new task or unfinished generation.
            with _BOOK_REGISTRATION_LOCK, _gpu_lifecycle.configuration_guard() as scopes:
                if not scopes and not _GEN_LOCK.locked():
                    try:
                        result,force_pending = batch_admission.inspect(sys.modules[__name__],merged,voice,float(speed))
                        if result is not None:return result
                    except (OSError,TypeError,KeyError,OverflowError,reuse_index.sqlite3.Error):
                        # Unavailable/unknown metadata must never mean all done.
                        logger.warning("批量合成已发布语料无法快速核验，沿用正常任务路径",exc_info=True)
        if not pool_corpus.enabled():
            raise ValueError("共享语料池已关闭：持久合成需要共享池断点，不能写入旧 .part")
        pool_corpus.checkpoint_profile(output_profile.get("format"),output_profile.get("bitrate"))
        if (engine_name or "").lower().startswith("qwen3tts"):
            try:
                from ..engines.qwen3tts import vram_info  # noqa: PLC0415

                info = vram_info()
            except Exception:  # noqa: BLE001
                info = {}
            if info.get("available") and info.get("level") == "critical":
                raise RuntimeError(
                    f"显存不足（空闲 {info.get('free_mb')} MiB，安全线 {info.get('floor_mb')} MiB），"
                    "请先关闭占用显存的程序或重启服务后再开始合成"
                )
        planned: list[dict] = []
        for request in merged:
            book_id = request["book_id"]
            chapters_raw = request["chapters"]
            planned.append(
                _batch_plan_item(book_id, chapters_raw, variant, bool(overwrite), force_pending.get(book_id))
            )
        if not try_acquire_generation_slot():
            raise RuntimeError("另一个预生成任务正在运行（未知），先停止它再开始")
        prepared_contexts: list[dict] = []
        try:
            retry_groups = {}
            if retry_ids is not None:
                retry_groups, checked = _selected_failure_rows(retry_ids)
                if any(r["variant_id"] != variant for r in checked):
                    raise RuntimeError("所选句子音色版本不同，请分组重试")
            items: list[dict] = []
            for plan_item in planned:
                book_id = str(plan_item.get("book_id") or "")
                job, context = _prepare_book_job(
                    book_id,
                    plan_item.get("chapters"),
                    voice,
                    float(speed),
                    bool(overwrite),
                    engine_name,
                    output_profile,
                    retry_rows=retry_groups[book_id]["rows"] if retry_ids is not None else None,
                    force_pending=force_pending.get(book_id),
                )
                plan_item["variant_id"] = str(context["variant"])
                plan_item["book_md5"] = job["book_md5"]
                plan_item["work_id"] = job["work_id"]
                plan_item["canonical_revision"] = job["canonical_revision"]
                plan_item["pending_chars"] = int(job.get("pending_chars") or 0)
                plan_item["pending_sentences"] = int(job.get("pending_sentences") or 0)
                plan_item["pending_chunks"] = int(job.get("total") or 0)
                plan_item["skipped"] = int(job.get("skipped") or 0)
                plan_item["status"] = "running" if context["tasks"] else "done"
                plan_item["job"] = None if context["tasks"] else _public_job(job)
                plan_item["message"] = str(job.get("message") or "")
                prepared_contexts.append(context)
                items.append(plan_item)
            batch: dict[str, Any] = {
                "id": _new_batch_id(),
                "status": "running",
                "voice_id": voice.voice_id,
                "voice_name": voice.name,
                "engine": engine_name or "",
                "speed": float(speed),
                "overwrite": bool(overwrite),
                "profile": str(output_profile.get("id") or ""),
                "format": output_profile["format"],
                "ext": output_profile["ext"],
                "bitrate": int(output_profile.get("bitrate") or 0),
                "format_label": output_profile["label"],
                "variant_id": variant,
                "pipeline": pipeline.model_dump() if pipeline else None,
                "pipeline_failures": [],
                "sense_after": sense_after,
                "sense_retries": sense_retries,
                "qc_retries": qc_retries,
                "sense_failures": 0,
                "sense_stage": "先核对读音，再做音频质检" if sense_after else "",
                "pronounce_rules": pronounce_rules,
                "items": items,
                "synth_batches_done": 0,
                "synth_batches_total": 0,
                "qc_failures": 0,
                "current_book_id": "",
                "message": "",
                "created_at": now_iso(),
                "started_at": now_iso(),
                "started_at_ts": time.time(),
                "updated_at": now_iso(),
                "finished_at": "",
                "elapsed_sec": None,
            }
            if retry_ids is not None:
                batch["retry_selected_count"] = len(set(retry_ids))
                batch["retry_affected_chunks"] = sum(len(c.get("retry_selection",{})) for c in prepared_contexts)
            first_running = next((c for c in prepared_contexts if c["tasks"]), None)
            batch["current_book_id"] = (
                str(first_running["book_id"]) if first_running else ""
            )
            _BATCH = batch
            _BATCH_LOADED = True
            _save_batch(batch)
            event = threading.Event()
            _BATCH_STOP = event
            from . import batch_shutdown
            batch_shutdown.plan.begin_batch(batch)
            if shutdown_after:
                configure_batch_shutdown(batch["id"],True)
            thread = threading.Thread(
                target=_run_batch_worker,
                args=(
                    batch,
                    event,
                    prepared_contexts,
                    voice,
                    float(speed),
                    engine_name,
                    output_profile,
                ),
                name="reader-batch-job",
                daemon=True,
            )
            thread.start()
            return _public_batch(batch)
        except Exception:
            if "batch" in locals():
                from . import batch_shutdown
                batch_shutdown.plan.cancel_batch(batch,"批量任务启动失败，已取消关机计划。")
            for context in prepared_contexts:
                job = context["job"]
                if str(job.get("status") or "") == "running":
                    with _JOBS_LOCK:
                        job["status"] = "error"
                        job["message"] = "任务启动失败"
                        job["current"] = None
                        job["updated_at"] = now_iso()
                        try:
                            _save_job(context["book_id"], context["variant"], job)
                        except OSError:
                            pass
            release_generation_slot()
            raise


def stop_batch_job() -> dict | None:
    """请求停止批量任务：不再开始下一本，当前书在完成当前块后停止。"""
    with _BATCH_LOCK:
        batch = _batch_record()
        if batch is None:
            return None
        from . import batch_shutdown
        batch_shutdown.plan.cancel_batch(batch,"已请求停止合成，取消完成后关机。")
        if batch.get("status") != "running":
            return _public_batch(batch)
        event = _BATCH_STOP
        if event is not None:
            event.set()
        batch["stop_requested"] = True
        batch["message"] = "已请求停止；等待当前 GPU 调用返回，不再启动下一批。"
        current = str(batch.get("current_book_id") or "")
        batch["updated_at"] = now_iso()
        _save_batch(batch)
    if current:
        try:
            stop_job(current)
        except (ValueError, FileNotFoundError):
            pass
    return batch_state()


def _reader_group_sentences() -> int:
    """一次引擎调用合并多少句（跨块、跨章节）。默认按批大小放大句子池，便于按长度分桶。"""
    raw = (os.environ.get("NOVEL_TTS_READER_GROUP_SENTENCES") or "").strip()
    if raw:
        try:
            return max(1, min(512, int(raw)))
        except ValueError:
            pass
    # 句池按“句子数”填满，不按章节截断：短章节会自动和前后章节合进同一个池，
    # 整池按句长统一排序后再切批，长句不会因为章节边界而单独落进尾批。
    # 默认 6×批大小（批 32 → 192 句/池），与 README / 说明文档保持一致；
    # 池子越大长尾越平、吞吐越高，但首块之后的落盘和停止响应也会相应变慢。
    return max(32, min(256, int(getattr(settings, "batch_size", 6)) * 6))


def _reader_window_chars() -> int:
    """任务级长度排序一次处理多少字符；0 表示整个任务一个窗口（默认）。

    默认整任务排序，片段音频会即时写入临时文件，不占内存；单块未凑齐的片段
    临时落盘，块凑齐后立刻读回组装并删除。`NOVEL_TTS_READER_WINDOW_CHARS`
    设为正数时才按字符切窗（便于限制临界磁盘占用或做分段）。
    """
    raw = (os.environ.get("NOVEL_TTS_READER_WINDOW_CHARS") or "").strip()
    if raw:
        try:
            value = int(raw)
        except ValueError:
            return 0
        if value <= 0:
            return 0
        return max(2000, min(2_000_000, value))
    return 0


def _previous_audio(window, should_stop=None, output_profile=None):
    """Global exact configuration-keyed lookup across all available books/revisions."""
    from functools import lru_cache

    scan_start = time.perf_counter()
    performance.set_pipeline_phase("producer","history_scan")
    with _INDEX_LOCK:
        books = list(_load_index()["books"])
    contexts = {id(row[0]): row[0] for row in window}.values()
    variants = {ctx["variant"] for ctx in contexts}
    current = {Path(ctx["partial_dir"]).resolve() for ctx in contexts if ctx.get("partial_dir")}
    folders, partial_folders = set(), set()
    for old_id in books:
        directory = locate(old_id)
        if directory is None:
            continue
        for variant in variants:
            folder = directory / "voices" / variant
            folders.add(folder / "chapters")
            partial_folders.add(folder / "partial")
        # Migration-era layout (same full part key still validates config).
        folders.add(directory / "chapters")
        partial_folders.add(directory / "partial")
    for folder in reuse_index.archive_root(paths.data_dir()).glob("*/*"):
        if folder.name in variants or folder.name == "legacy":
            folders.add(folder / "chapters")
            partial_folders.add(folder / "partial")

    # Existing incomplete fragments are indexed on disk already. Read only other
    # task folders; current-window partials are handled by open_for_resume.
    partial_hits = {}
    for folder in partial_folders:
        if should_stop and should_stop():
            return None
        if folder.resolve() not in current:
            partials.refresh_index(folder, found=partial_hits)
    try:
        index = reuse_index.PartIndex(paths.data_dir() / "cache" / "reader-sentence-parts.sqlite3")
        index.refresh(folders, should_stop)
    except (OSError, ValueError, reuse_index.sqlite3.Error):
        index = None

    @lru_cache(maxsize=2)
    def decode(path, rate, size, stamp):
        if reuse_index.sig(path) != (size, stamp):
            raise OSError("历史语料已变化")
        try:
            data, sr = audio.load_wav(path)
            if sr == rate:
                return data
        except (ValueError, RuntimeError, OSError):
            pass
        import tempfile
        with tempfile.TemporaryDirectory(dir=paths.tmp_dir()) as folder:
            tmp = audio.transcode_to_wav(path, Path(folder)/"decoded.wav", rate)
            return audio.load_wav(tmp)[0]

    shared_pool = pool_corpus.get_pool()
    pool_fmt, pool_bitrate = (pool_corpus.checkpoint_profile(output_profile.get("format") or reader_format(),output_profile.get("bitrate") or 0)
                              if output_profile is not None else (None,None))
    performance.record_pipeline("scan", (time.perf_counter()-scan_start)*1000, items=len(folders)+len(partial_folders))
    performance.set_pipeline_phase("producer","engine_qc")
    def lookup(requests, rate, semantic=False):
        lookup_start = time.perf_counter()
        performance.set_pipeline_phase("producer","history_lookup")
        requested = len(requests)
        hits = {}
        if shared_pool:
            tick = time.perf_counter()
            try:
                hits.update(shared_pool.lookup(requests, rate, semantic=semantic,fmt=pool_fmt,bitrate=pool_bitrate))
            except (OSError, ValueError, RuntimeError, reuse_index.sqlite3.Error):
                pass
            finally:
                performance.record_pipeline("pool_lookup", (time.perf_counter()-tick)*1000,
                                            items=requested, bytes=sum(pcm.nbytes for pcm in hits.values()))
        requests = [(i, group, key) for i, group, key in requests if i not in hits]
        keys = list({key for _, _, key in requests})
        try:
            available = index.lookup(keys, rate, semantic=semantic) if index is not None else {}
        except (OSError, reuse_index.sqlite3.Error):
            available = {}
        for i, group, key in requests:
            location = partial_hits.get(key)
            if location:
                try:
                    pcm = partials.read_indexed(*location)
                    if pcm is not None:
                        hits[i] = pcm
                        continue
                except (OSError, ValueError):
                    pass
            for path, size, stamp, start, count in available.get(key, []):
                try:
                    data = decode(path, rate, size, stamp)
                    if start >= 0 and count > 0 and start + count <= len(data):
                        hits[i] = data[start:start+count].copy()
                        break
                except (ValueError, RuntimeError, OSError):
                    continue
        performance.record_pipeline("history_lookup", (time.perf_counter()-lookup_start)*1000,
                                    items=requested, bytes=sum(pcm.nbytes for pcm in hits.values()))
        performance.set_pipeline_phase("producer","engine_qc")
        return hits

    def legacy_variants(requests, rate):
        """Fill missing variant slots from distinct, verified legacy recordings.

        The base key is the exact legacy synthesis fingerprint, not naked MD5.
        Differences caused by an older chunk's encoding may count as another
        valid recording; we do not rewrite those old recordings or book files.
        """
        if not requests or index is None or not hasattr(index, "lookup_occurrences"):
            return {}
        try:
            cap = max(1, min(8, int(os.environ.get("NOVEL_TTS_SENTENCE_VARIANTS", "4"))))
        except ValueError:
            cap = 4
        by_key = {}
        for i, group, base, slot in requests:
            if 0 < int(slot) < cap:
                by_key.setdefault(base, []).append((i, group, int(slot)))
        if not by_key:
            return {}
        keys = list(by_key)
        try:
            available = index.lookup_occurrences(keys, rate, limit=24)
        except (OSError, reuse_index.sqlite3.Error):
            return {}
        keys = [base for base in keys if available.get(base)]
        if not keys:
            return {}
        # Account for already filled slots (including pool and exact partial hits)
        # before assigning old candidates to the remaining slots.
        known_requests, known_slots = [], {}
        for base in keys:
            group = by_key[base][0][1]
            for slot in range(cap):
                key = base if slot == 0 else hashlib.sha256(
                    f"{base}:variant:{slot}".encode()).hexdigest()
                token = len(known_requests)
                known_requests.append((token, group, key))
                known_slots[token] = (base, slot)
        known = lookup(known_requests, rate)
        assigned = {}
        def signature(pcm):
            return hashlib.sha256(pcm.astype("float32", copy=False).tobytes()).hexdigest()
        for i, pcm in known.items():
            base, slot = known_slots[i]
            assigned.setdefault(base, {}).setdefault(slot, pcm)
        result = {}
        for base, requests_for_key in by_key.items():
            already = assigned.setdefault(base, {})
            seen = {signature(pcm) for pcm in already.values()}
            pending = sorted({slot for _, _, slot in requests_for_key if slot not in already})
            # Matched legacy records already passed the original synthesis QC.
            for path, size, stamp, start, count in available.get(base, []):
                if not pending:
                    break
                try:
                    data = decode(path, rate, size, stamp)
                    if start < 0 or count <= 0 or start + count > len(data):
                        continue
                    pcm = data[start:start+count].copy()
                    sig = signature(pcm)
                    if sig in seen:
                        continue
                    already[pending.pop(0)] = pcm
                    seen.add(sig)
                except (ValueError, RuntimeError, OSError):
                    continue
            for i, _, slot in requests_for_key:
                if slot in already:
                    result[i] = already[slot].copy()
        return result

    lookup.semantic = lambda requests, rate: lookup(requests, rate, semantic=True)
    lookup.legacy_variants = legacy_variants
    return lookup


def _failure_file() -> Path:
    return paths.data_dir() / "readaloud" / "reader-failures.sqlite3"


def list_failures(*, offset=0, limit=50, status="unresolved", book_id="", task_id="") -> dict:
    page = failure_store.query(_failure_file(), offset=offset, limit=limit,
                               status=status, book_id=book_id, task_id=task_id)
    page["actions"] = {"retry": True, "delete": True, "sync": True}
    return page


_FAILURE_EDIT_LOCK = threading.RLock()
_FAILURE_EDIT_PLANS: dict[str, dict] = {}
_FAILURE_EDIT_TTL = 300


def _selected_failure_rows(ids):
    rows = failure_store.fetch(_failure_file(), ids)
    books = {}
    for row in rows:
        if row.get("status") != "unresolved" or not row.get("book_revision") or not row.get("chapter_revision"):
            raise RuntimeError("失败记录已修复或缺少版本校验信息，请刷新列表")
        if row.get("sync_id"):
            raise RuntimeError("该修订版已创建，请先重试本机引用同步，不要再次生成或删除旧版")
        book = _canonical_book_id(validate_id(row["book_id"]))
        group = books.get(book)
        if group is None:
            meta = _read_book(book)
            if not meta:
                raise RuntimeError("书籍已不存在，请刷新列表")
            chapters = meta.get("chapters") or {}
            revision = identity.book_md5(chapters)
            source = meta.get("source") or {}
            source_path = Path(str(source.get("path") or ""))
            if source.get("path") and source_path.is_file() and meta.get("file_md5"):
                if identity.file_md5(source_path) != meta["file_md5"]:
                    raise RuntimeError("电子书源文件已变化，请先同步最新版本")
            group = books[book] = dict(meta=meta, chapters=chapters, revision=revision, rows=[])
        chapter = group["chapters"].get(str(row["chapter"]))
        position = int(row["sentence_index"])
        sentences = (chapter or {}).get("sentences") or []
        if (row["book_revision"] != group["revision"] or not chapter
                or row["chapter_revision"] != identity.chapter_md5(sentences)
                or not 0 <= position < len(sentences)
                or row.get("raw_text") != sentences[position]
                or row.get("sentence_md5") != identity.sentence_md5(sentences[position])):
            raise RuntimeError("书籍版本或句子位置已变化，拒绝处理旧失败记录")
        group["rows"].append(row)
    # Pending soft candidates are already hard-QC-approved durable audio.
    # An older unresolved terminal record must not delete/retry that sentence
    # merely because the candidate's containing block is not yet published.
    from . import quality_issues
    if quality_issues.terminal_soft_conflicts(sys.modules[__name__],rows):
        raise RuntimeError("所选句子已有待尾部择优的有效候选，请先完成或恢复原合成任务")
    return books, rows


def retry_failures(ids):
    if generation_busy() or _GEN_LOCK.locked():
        raise RuntimeError("合成任务运行中，请先停止")
    books, rows = _selected_failure_rows(ids)
    variant = rows[0]["variant_id"]
    if any(r["variant_id"] != variant for r in rows):
        raise RuntimeError("所选句子音色版本不同，请按同一音色与语速分组重试")
    ref = variant_entry(next(iter(books)), variant)
    voice_id = ref.get("voice_id")
    if not voice_id:
        raise RuntimeError("音色版本已不存在")
    speed = float(ref.get("speed") or 1.0)
    requests = [{"book_id":book,"chapters":sorted({int(r["chapter"]) for r in group["rows"]})}
                for book,group in books.items()]
    batch = start_batch_job(requests,voice_id=voice_id,speed=speed,engine=ref.get("engine") or None,
                            overwrite=False,retry_ids=ids)
    if batch.get("already_running"):
        raise RuntimeError("另一个批量合成任务正在运行")
    return dict(batch,task_id=batch.get("id"),selected_count=len(set(ids)),
                affected_chunks=int(batch.get("retry_affected_chunks") or 0))



def _failure_edit_plan(ids):
    books, rows = _selected_failure_rows(ids)
    plans = []
    for book, group in books.items():
        meta, chapters = group["meta"], group["chapters"]
        if len(chapters) != int(meta.get("total") or len(chapters)):
            raise RuntimeError("仅登记了部分章节，不能创建完整修订版")
        remove = {}
        for row in group["rows"]:
            remove.setdefault(int(row["chapter"]), set()).add(int(row["sentence_index"]))
        expected = []
        blocks = []
        for index, key in enumerate(sorted(chapters,key=lambda k:int(k))):
            if int(key) != index:
                raise RuntimeError("章节编号不连续，不能安全重建")
            chapter = chapters[key]
            title = str(chapter.get("title") or "")
            original = chapter.get("sentences") or []
            sentences = [s for i,s in enumerate(original) if i not in remove.get(index,())]
            if not sentences:
                raise RuntimeError(f"删除后第 {index+1} 章为空，暂不支持以这种方式删除整个章节")
            expected.append(dict(index=index,title=title,sentences=sentences))
            blocks.append("\n".join([title]+["\u3000"+s for s in sentences]))
        text = "\n\n".join(blocks)+"\n"
        reparsed = book_import.chapters_for_register(book_import.parse_book(text))
        # No editorial normalization or adjacent sentence merging is allowed.
        if reparsed != expected:
            raise RuntimeError("修订版重新解析后句子/章节不完全一致，拒绝修改；原文及语料均保留")
        md5 = identity.book_md5({str(r["index"]):r for r in expected})
        if md5 == group["revision"]:
            raise RuntimeError("修订版内容指纹未改变")
        plans.append(dict(book_id=book, book_name=str(meta.get("name") or book),
                          old_md5=group["revision"],new_md5=md5,new_book_id=book_import.book_id_from_md5(md5),
                          deleted_sentences=sum(len(v) for v in remove.values()),raw=text.encode("utf8"),
                          deletions=[{"chapter":ch,"sentence":i} for ch,positions in sorted(remove.items()) for i in sorted(positions)],
                          work_id=_work_id(meta),canonical_ref=meta.get("canonical_ref"),ids=[r["id"] for r in group["rows"]]))
    return plans, rows


def _failure_plan_public(plan):
    return {k:v for k,v in plan.items() if k not in {"raw","work_id","canonical_ref","ids"}}


def preview_failure_delete(ids):
    if generation_busy() or _GEN_LOCK.locked():
        raise RuntimeError("合成任务运行中，请结束后再修改正文")
    plans, rows = _failure_edit_plan(ids)
    signature = [(p["book_id"],p["old_md5"],p["new_md5"]) for p in plans]
    token = secrets.token_urlsafe(32)
    expiry = time.time()+_FAILURE_EDIT_TTL
    with _FAILURE_EDIT_LOCK:
        for key in list(_FAILURE_EDIT_PLANS):
            if _FAILURE_EDIT_PLANS[key]["expiry"] <= time.time():
                _FAILURE_EDIT_PLANS.pop(key,None)
        if len(_FAILURE_EDIT_PLANS)>=64:
            _FAILURE_EDIT_PLANS.pop(next(iter(_FAILURE_EDIT_PLANS)))
        _FAILURE_EDIT_PLANS[token] = dict(ids=sorted(set(ids)),signature=signature,expiry=expiry)
    return dict(token=token,expires_at=datetime.fromtimestamp(expiry,timezone.utc).isoformat(),
                items=[{k:r[k] for k in ("id","book_id","book_name","chapter","chapter_title","sentence_index","raw_text")} for r in rows],
                books=[_failure_plan_public(p) for p in plans],
                message="确认后将删除选中的整句并生成新的修订版书籍，更新本机引用；旧版、原始文件和已有语料保留。")


def _request_local_revision(request):
    try:
        from ebook_crawler.local_revision import request_commit
        result=request_commit(**request)
        if not isinstance(result,dict) or result.get("status") not in {"done","sync_pending"}:
            raise RuntimeError("无效本机修订响应")
        return result
    except (ImportError,OSError,ValueError,RuntimeError,TypeError) as exc:
        return dict(status="sync_pending",error=str(exc))


def _revision_sync_file(plan,imported):
    # Normally import_text_book returns its new canonical local TXT. A matched
    # existing edition may reference an external source; create a verified local
    # canonical copy instead of passing that external path into the coordinator.
    raw_path=str(imported.get("file") or "")
    source=Path(raw_path).resolve() if raw_path else None
    root=paths.data_dir().resolve()
    if source is not None and source.is_relative_to(root) and source.is_file() and source.suffix.lower()==".txt":
        parsed=book_import.chapters_for_register(book_import.parse_book(decode_text_bytes(source.read_bytes())))
        if identity.book_md5({str(r["index"]):r for r in parsed})==plan["new_md5"]:
            return str(source)
    target=root/"novels"/f"revision-{plan['new_md5']}.txt"
    target.parent.mkdir(parents=True,exist_ok=True)
    if target.exists():
        if target.read_bytes()!=plan["raw"]:
            raise RuntimeError("修订版规范TXT路径已存在但内容不符")
    else:
        temp=target.with_name(f".{target.name}.{uuid4().hex}.tmp")
        temp.write_bytes(plan["raw"])
        try:
            os.replace(temp,target)
        finally:
            temp.unlink(missing_ok=True)
    return str(target)


def _perform_revision_sync(sid,request):
    sync=_request_local_revision(request)
    if not isinstance(sync,dict):
        sync={"status":"sync_pending","error":"本机修订接口未返回有效结果"}
    ids=failure_store.finish_sync(_failure_file(),sid,sync)
    status="resolved" if sync.get("status")=="done" else "sync_pending"
    items=[dict(id=i,status=status,replacement_book_id=request["new_book_id"],
                sync_status=sync.get("status"),sync_id=sid) for i in ids]
    return sync,status,items


def retry_failure_sync(ids):
    if not try_acquire_generation_slot():
        raise RuntimeError("合成任务运行中，请结束后再同步本机引用")
    try:
        pending=failure_store.pending_syncs(_failure_file(),ids)
        books=[];items=[]
        for sid,request in pending:
            sync,status,rows=_perform_revision_sync(sid,request)
            books.append(dict(old_book_id=request["old_book_id"],new_book_id=request["new_book_id"],
                              old_md5=request["old_md5"],new_md5=request["new_md5"],status=status,sync=sync,sync_id=sid))
            items.extend(rows)
        done=all(book["status"]=="resolved" for book in books)
        return dict(status="resolved" if done else "sync_pending",items=items,books=books,
                    message="本机引用同步完成，旧版保留。" if done else "部分本机引用尚待同步，可继续重试。")
    finally:
        release_generation_slot()


def apply_failure_delete(ids, token):
    if not try_acquire_generation_slot():
        raise RuntimeError("合成任务运行中，请结束后再修改正文")
    try:
        with _FAILURE_EDIT_LOCK:
            saved = _FAILURE_EDIT_PLANS.pop(str(token or ""),None)
        if not saved or saved["expiry"]<=time.time() or saved["ids"]!=sorted(set(ids)):
            raise RuntimeError("确认已过期或选中内容发生变化，请重新预览")
        plans, rows = _failure_edit_plan(ids)
        if saved["signature"] != [(p["book_id"],p["old_md5"],p["new_md5"]) for p in plans]:
            raise RuntimeError("书籍版本已变化，请重新预览")
        completed = []
        items = []
        # All plans were validated before this loop. The old versions are
        # immutable, so a failed import cannot remove existing user content.
        for plan in plans:
            result = _failure_plan_public(plan)
            try:
                if plan.get("canonical_ref"):
                    new_id=book_import.book_id_from_md5(plan["new_md5"])
                    # SQL coordinator verifies the current source and exact
                    # original positions and commits a CAS revision. New TTS
                    # snapshot is registered on demand via the canonical gateway.
                    request=dict(old_book_id=plan["book_id"],
                                 old_md5=plan["old_md5"],new_book_id=new_id,new_md5=plan["new_md5"],
                                 new_file=None,work_id=plan["canonical_ref"],
                                 deletions=plan["deletions"])
                else:
                    filename = f"{_safe_name(plan['book_name'])}-修订-{plan['new_md5'][:8]}.txt"
                    imported = import_text_book(filename,plan["raw"],name=plan["book_name"],
                                                work_id=plan["work_id"] or None,expected=plan["new_md5"],
                                                origin="质检清理修订版")
                    new_id = str(imported.get("book_id") or "")
                    if not new_id or imported.get("md5")!=plan["new_md5"] or new_id==plan["book_id"]:
                        raise RuntimeError("修订版登记指纹不一致")
                    canonical_new=book_import.book_id_from_md5(plan["new_md5"])
                    if new_id!=canonical_new:
                        directory=locate(new_id)
                        if directory is None:
                            raise RuntimeError("修订版目录不存在")
                        existing=locate(canonical_new)
                        if existing is not None and existing.resolve()!=directory.resolve():
                            raise RuntimeError("修订版内容ID已映射到其他目录")
                        if existing is None:
                            _register_index(canonical_new,directory,plan["book_name"])
                        new_id=canonical_new
                    request=dict(old_book_id=book_import.book_id_from_md5(plan["old_md5"]),
                                 old_md5=plan["old_md5"],new_book_id=new_id,new_md5=plan["new_md5"],
                                 new_file=_revision_sync_file(plan,imported),work_id=plan["work_id"] or None,
                                 deletions=plan["deletions"])
                # Commit intent before loopback RPC. A crash or timeout leaves
                # an idempotent, durable retry plan; never resolve prematurely.
                sid,request=failure_store.prepare_sync(_failure_file(),plan["ids"],request)
                sync,status,rows=_perform_revision_sync(sid,request)
                result.update(status=status,new_book_id=new_id,sync=sync,sync_id=sid)
                items.extend(rows)
            except (OSError,ValueError,RuntimeError) as exc:
                # No rollback deletes any old/new ebook, including a partially
                # registered new edition. Report the exact failed book for retry.
                result.update(status="error",message=str(exc))
                items.extend(dict(id=i,status="error",message=str(exc)) for i in plan["ids"])
            completed.append(result)
        done=all(r["status"]=="resolved" for r in completed)
        pending=any(r["status"]=="sync_pending" for r in completed)
        return dict(status="resolved" if done else ("sync_pending" if pending else "error"),items=items,books=completed,
                    message="已创建修订版并更新本机引用，旧版本与原语料保留。" if done
                    else ("修订版已创建，部分本机引用尚待同步；可重试同步。" if pending
                          else "部分修订版创建失败；未删除任何旧版或原始文件。"))
    finally:
        release_generation_slot()


def _record_group_failure(entry, detail, batch_id=""):
    ctx, chapter, chunk, first, sentences, meta_chapter = entry
    try:
        local = int(detail.get("sentence_index"))
    except (TypeError, ValueError):
        local = -1
    part = detail.get("part_index")
    try:
        part = int(part) if part is not None else None
    except (TypeError, ValueError):
        part = None
    title = str(meta_chapter.get("title") or f"第 {chapter+1} 章")
    raw = str(sentences[local]) if 0 <= local < len(sentences) else str(detail.get("raw_text") or "")
    fragment = str(detail.get("text") or "")
    position = first + local if 0 <= local < len(sentences) else -1
    job = ctx["job"]
    task_id = job.setdefault("task_id", "job-" + uuid4().hex)
    location = f"{title} · 第 {position+1} 句" if position >= 0 else title
    if part is not None:
        location += f" · 片段 {part+1}"
    chapter_revision = identity.chapter_md5(meta_chapter.get("sentences") or sentences)
    if "failure_book_revision" not in ctx:
        current_meta = ctx.get("meta") or {}
        ctx["failure_book_revision"] = identity.book_md5(current_meta.get("chapters") or {})
    row = dict(book_id=ctx["book_id"], book_name=str(ctx.get("meta", {}).get("name") or ctx["book_id"]),
               book_revision=ctx["failure_book_revision"],chapter_revision=chapter_revision,
               sentence_md5=identity.sentence_md5(raw),
               variant_id=str(ctx.get("variant") or job.get("variant_id") or "legacy"), chapter=chapter, chapter_title=title, chunk=chunk,
               sentence_index=position, part_index=part, raw_text=raw, text=fragment,
               reason=str(detail.get("reason") or "quality_error"),
               message=f"{location}：{detail.get('message') or detail.get('reason') or '合成失败'}",
               attempts=int(detail.get("attempts") or 0), retry_count=int(detail.get("retry_count") or 0),
               failed_path=str(detail.get("failed_path") or ""), task_id=task_id, batch_id=batch_id,
               detail={k:v for k,v in detail.items() if k not in {"raw_text","text","message","retry_identity"}})
    retry_identity = detail.get("retry_identity")
    ident = (failure_store.record(_failure_file(),row,retry_identity=retry_identity)
             if retry_identity is not None else failure_store.record(_failure_file(),row))
    # One bounded in-memory preview for compatibility with internal diagnostics;
    # it is deliberately excluded from public jobs and job.json.
    job.setdefault("failure_details", [dict(row,id=ident,sentence=position)])
    ids = ctx.setdefault("_failure_ids", set())
    if ident not in ids:
        ids.add(ident)
        ctx["failure_count"] = int(ctx.get("failure_count") or 0) + 1
    ctx.setdefault("first_failure_message", f"{title} · 第 {position+1} 句：{row['reason']}" if position >= 0 else f"{title}：{row['reason']}")
    ctx.setdefault("failed_chunks", set()).add((chapter, chunk))
    job["failure_count"] = ctx["failure_count"]
    job["message"] = f"发现 {ctx['failure_count']} 个失败片段；继续处理其他语料。"


@_gpu_lifecycle.scoped
def _run_contexts(
    contexts: list[dict],
    voice: Any,
    speed: float,
    engine_name: str | None,
    output_profile: dict,
    *,
    batch: dict | None = None,
    extra_stop_event: threading.Event | None = None,
    on_context_done=None,
    shared_retry=None,
    phase_limit: str | None = None,
    deferred_tasks: list | None = None,
    deferred_out: list | None = None,
) -> None:
    """执行一个或多个电子书任务，所有输出块共享同一个按句长排序的合成句池。

    单书任务传入一个 context；多书批量任务把所有书（同一套引擎/采样参数）的
    待合成块一起传进来：先摊平成最小合成片段，再全局按长度排序切批，因此
    多本书会交错使用同一批 GPU 推理，批次内句长差距比逐本合成更小。
    输出块、manifest、.part 中间文件仍按各自的书/章节/块号落盘，断点续跑
    与消费端接口不变。
    """
    contexts = [ctx for ctx in contexts if ctx.get("tasks")]
    if not contexts:
        return
    job0 = contexts[0]["job"]
    job_sampling = None
    if isinstance(job0.get("sampling"), dict):
        try:
            job_sampling = SamplingParams.coerce(
                job0["sampling"], base=SamplingParams.defaults()
            )
        except (TypeError, ValueError):
            job_sampling = None
    job_auto_markup = bool(job0.get("auto_markup", True))
    job_sample_rate = int(job0.get("sample_rate") or settings.sample_rate)
    # Batch jobs must preserve successful parts and continue after a terminal
    # per-sentence QC failure: only the streaming path can report exact offsets.
    if not pool_corpus.enabled():
        raise RuntimeError("共享池已关闭，拒绝创建旧 raw .part 持久断点")
    fmt,bitrate=pool_corpus.checkpoint_profile(output_profile.get("format") or reader_format(),
                                              output_profile.get("bitrate") or 0)
    def checkpoint_factory(scope,chapter,chunk,group_hash,config_key,sample_rate):
        return pool_corpus.pending_chunk(scope,chapter,chunk,group_hash,config_key,sample_rate,fmt,bitrate)
    use_stream = True
    group_target = _reader_group_sentences()
    window_chars = _reader_window_chars()

    def _record_sense_failure():
        with _BATCH_LOCK:
            batch["sense_failures"] += 1
            batch["sense_stage"] = f"SenseVoice 不通过 {batch['sense_failures']} 次"
            batch["updated_at"] = now_iso()

    def _record_qc_failure(delta: int) -> None:
        count = int(delta or 0)
        if count <= 0:
            return
        if batch is None:
            if len(contexts) != 1:
                return
            with _JOBS_LOCK:
                job = contexts[0]["job"]
                job["qc_failures"] = int(job.get("qc_failures") or 0) + count
                job["updated_at"] = now_iso()
            return
        with _BATCH_LOCK:
            if batch.get("status") != "running":
                return
            batch["qc_failures"] = int(batch.get("qc_failures") or 0) + count
            batch["updated_at"] = now_iso()

    for ctx in contexts:
        ctx.setdefault("ready_chapters", set())
        if "meta_view" not in ctx:
            ctx["meta_view"] = _with_chunk_sentences(
                ctx["meta"], {"chunk_sentences": ctx["chunk_sentences"]}
            )
        ctx["task_total"] = len(ctx["tasks"])

    write_queue: queue.Queue = queue.Queue(maxsize=32)
    def _enqueue(item):
        # Queue wait is measured once per output chunk, never per audio frame.
        tick = time.perf_counter()
        depth = write_queue.qsize()
        performance.set_pipeline_phase("producer","writer_queue_wait",queue_depth=depth)
        write_queue.put(item)
        performance.set_pipeline_phase("producer","engine_qc",queue_depth=write_queue.qsize())
        performance.record_pipeline("producer_blocked", (time.perf_counter()-tick)*1000,
                                    items=1, queue_depth=max(depth,write_queue.qsize()),
                                    queue_capacity=write_queue.maxsize)
    writer_errors: list[BaseException] = []
    writer_failed = threading.Event()

    def _settle_job_done(job: dict) -> None:
        job["done_chars"] = int(job.get("total_chars") or job.get("done_chars") or 0)
        job["done_sentences"] = int(
            job.get("total_sentences") or job.get("done_sentences") or 0
        )
        job["task_chars_done"] = int(job.get("pending_chars") or job.get("task_chars_done") or 0)
        job["task_sentences_done"] = int(
            job.get("pending_sentences") or job.get("task_sentences_done") or 0
        )
        job["saved_chars"] = int(job.get("pending_chars") or job.get("saved_chars") or 0)
        job["saved_sentences"] = int(
            job.get("pending_sentences") or job.get("saved_sentences") or 0
        )
        job["synth_done"] = int(job.get("total") or job.get("synth_done") or 0)
        job["partial_chunks"] = 0
        job["partial_chars"] = 0
        job["partial_sentences"] = 0
        job["status"] = "done"
        job["message"] = "已全部生成"
        job["current"] = None
        job.pop("batch", None)
        job["updated_at"] = now_iso()
        job["finished_at"] = now_iso()
        job.pop("stop_event", None)
        started_ts = job.get("started_at_ts")
        if started_ts:
            try:
                job["elapsed_sec"] = round(
                    max(0.0, time.time() - float(started_ts)), 1
                )
            except (TypeError, ValueError):
                pass

    def _notify_context_done(ctx: dict, final_status: str) -> None:
        if final_status == "done":
            ctx["_notified_done"] = True
        if on_context_done is None:
            return
        try:
            on_context_done(ctx, final_status)
        except Exception:  # noqa: BLE001  批量进度回调失败不能中断合成
            pass

    def _mark_batch_current(book_id: str) -> None:
        if batch is None:
            return
        with _BATCH_LOCK:
            if batch.get("status") == "running" and batch.get("current_book_id") != book_id:
                batch["current_book_id"] = book_id
                batch["updated_at"] = now_iso()

    def _stop_requested() -> bool:
        if extra_stop_event is not None and extra_stop_event.is_set():
            return True
        for ctx in contexts:
            event = ctx["job"].get("stop_event")
            if isinstance(event, threading.Event) and event.is_set():
                return True
        return False

    def _save_worker() -> None:
        while True:
            performance.set_pipeline_phase("writer","waiting_queue",queue_depth=write_queue.qsize())
            item = write_queue.get()
            writer_started = time.perf_counter() if item is not None else None
            try:
                if item is None:
                    return
                if writer_failed.is_set():
                    continue
                ctx, chapter, chunk, first, sentences, meta_chapter, result = item
                job = ctx["job"]
                completed = False
                try:
                    with _JOBS_LOCK:
                        job["saving"] = {
                            "chapter": chapter,
                            "chunk": chunk,
                            "title": meta_chapter.get("title", ""),
                        }
                        job["updated_at"] = now_iso()
                    save_tick = time.perf_counter()
                    performance.set_pipeline_phase("writer","save_chunk",queue_depth=write_queue.qsize())
                    manifest = _save_chunk(
                        ctx["book_id"],
                        ctx["variant"],
                        ctx["meta"],
                        chapter,
                        chunk,
                        first,
                        sentences,
                        result,
                        voice,
                        speed,
                        ctx["chunk_sentences"],
                        output_profile=output_profile,
                        schedule_chunk_check=batch is None,
                    )
                    performance.record_pipeline("save_chunk", (time.perf_counter()-save_tick)*1000,
                                                items=len(sentences), bytes=int(manifest.get("bytes") or 0))
                    timing = getattr(result, "timing", None) or {}
                    performance.record_pipeline("frontend", float(timing.get("frontend_ms") or 0),
                                                items=len(sentences))
                    performance.record_pipeline("assemble", float(timing.get("assemble_ms") or 0),
                                                items=len(sentences))
                    # A prior terminal error is repaired only after the exact original
                    # sentence has a successfully published complete chunk.
                    if "retry_selection" not in ctx:
                        generated=ctx.get("generated_parts",{}).pop((chapter,chunk),set())
                        failure_store.resolve_chunk(_failure_file(),ctx["book_id"],ctx["variant"],chapter,
                                                    first,sentences,generated=generated if batch is not None else None)
                    # 最终块已原子落盘：这一块的中间片段文件不再需要，删掉。
                    partials.discard(ctx["partial_dir"], chapter, chunk)
                    ctx.get("_index_rows", {}).pop(
                        partials.part_path(ctx["partial_dir"], chapter, chunk), None)
                    try:
                        estimate_service.record_manifest(manifest)
                    except Exception:  # noqa: BLE001
                        pass
                    chapter_row = _chapter_status(
                        ctx["book_id"],
                        ctx["variant"],
                        ctx["meta_view"],
                        chapter,
                        meta_chapter,
                    )
                    with _JOBS_LOCK:
                        partial_set = ctx.get("partial_chunks")
                        partial_stats = ctx.get("partial_stats")
                        if isinstance(partial_stats, dict):
                            removed = partial_stats.pop((chapter, chunk), None)
                            if isinstance(removed, dict):
                                job["partial_chars"] = max(
                                    0,
                                    int(job.get("partial_chars") or 0)
                                    - int(removed.get("chars") or 0),
                                )
                                job["partial_sentences"] = max(
                                    0,
                                    int(job.get("partial_sentences") or 0)
                                    - int(removed.get("sentences") or 0),
                                )
                        if isinstance(partial_set, set):
                            partial_set.discard((chapter, chunk))
                            job["partial_chunks"] = len(partial_set)
                        if chapter_row["ready"] and chapter not in ctx["ready_chapters"]:
                            ctx["ready_chapters"].add(chapter)
                            job["done_chapters"] = len(ctx["ready_chapters"])
                        # Receipt only after save/publish, old failure resolution,
                        # checkpoint release and chapter status all succeeded.
                        # Track even before arm: users may enable near the end.
                        if batch is not None:
                            ctx.setdefault("published_chunks",set()).add((chapter,chunk))
                        job["done"] = int(job.get("done", 0)) + 1
                        job["saved_chars"] = int(job.get("saved_chars", 0)) + sum(
                            len(sentence) for sentence in sentences
                        )
                        job["saved_sentences"] = int(job.get("saved_sentences", 0)) + sum(
                            1 for sentence in sentences if str(sentence or "").strip()
                        )
                        job["last_elapsed_ms"] = result.elapsed_ms
                        job["saving"] = None
                        job["updated_at"] = now_iso()
                        completed = (
                            int(job.get("done", 0)) >= int(ctx.get("task_total") or 0)
                            and str(job.get("status") or "") == "running"
                            and not ctx.get("failure_count")
                        )
                        if completed:
                            _settle_job_done(job)
                        _save_job(ctx["book_id"], ctx["variant"], job)
                    if completed:
                        _notify_context_done(ctx, "done")
                except BaseException as exc:  # noqa: BLE001  写盘失败交给主线程报告
                    if not writer_failed.is_set():
                        writer_errors.append(exc)
                        writer_failed.set()
                    with _JOBS_LOCK:
                        job["saving"] = None
            finally:
                if writer_started is not None:
                    performance.record_pipeline("writer_busy", (time.perf_counter()-writer_started)*1000,
                                                items=1, queue_depth=write_queue.qsize(),
                                                queue_capacity=write_queue.maxsize)
                write_queue.task_done()

    writer = threading.Thread(
        target=_save_worker,
        name="reader-save-" + "-".join(ctx["book_id"] for ctx in contexts[:4]),
        daemon=True,
    )
    writer.start()

    def _fail_if_writer_failed() -> None:
        if writer_failed.is_set():
            if writer_errors:
                raise writer_errors[0]
            raise RuntimeError("写入朗读语料失败")

    def _apply_group_progress(ctx: dict, entry: tuple, result) -> None:
        sentences = entry[4]
        sent_count = sum(1 for sentence in sentences if str(sentence or "").strip())
        char_count = sum(len(sentence) for sentence in sentences)
        timing = getattr(result, "timing", None)
        if not isinstance(timing, dict):
            timing = {}
        synth_ms = int(timing.get("engine_ms") or getattr(result, "elapsed_ms", 0) or 0)
        audio_ms = 0
        sample_rate = int(getattr(result, "sample_rate", 0) or 0)
        if sample_rate > 0:
            audio_data = getattr(result, "audio", None)
            audio_samples = len(audio_data) if audio_data is not None else 0
            audio_ms = int(
                round(audio_samples / sample_rate * 1000)
            )
        with _JOBS_LOCK:
            job = ctx["job"]
            job["synth_done"] = int(job.get("synth_done", 0)) + 1
            job["done_sentences"] = min(
                int(job.get("total_sentences") or 0),
                int(job.get("done_sentences") or 0) + sent_count,
            )
            job["done_chars"] = min(
                int(job.get("total_chars") or 0),
                int(job.get("done_chars") or 0) + char_count,
            )
            job["task_sentences_done"] = min(
                int(job.get("pending_sentences") or 0),
                int(job.get("task_sentences_done") or 0) + sent_count,
            )
            job["task_chars_done"] = min(
                int(job.get("pending_chars") or 0),
                int(job.get("task_chars_done") or 0) + char_count,
            )
            job["rtf_synth_ms"] = int(job.get("rtf_synth_ms") or 0) + synth_ms
            job["rtf_audio_ms"] = int(job.get("rtf_audio_ms") or 0) + audio_ms
            job["updated_at"] = now_iso()

    def _update_batches(done_batches: int, total_batches: int, base_job_done: int, base_job_total: int, base_batch_done: int, base_batch_total: int) -> None:
        if len(contexts) == 1:
            ctx = contexts[0]
            with _JOBS_LOCK:
                job = ctx["job"]
                job["synth_batches_done"] = base_job_done + int(done_batches)
                job["synth_batches_total"] = base_job_total + int(total_batches)
                job["updated_at"] = now_iso()
                _save_job(ctx["book_id"], ctx["variant"], job)
        if batch is not None:
            with _BATCH_LOCK:
                if batch.get("status") == "running":
                    batch["synth_batches_done"] = base_batch_done + int(done_batches)
                    batch["synth_batches_total"] = base_batch_total + int(total_batches)
                    batch["updated_at"] = now_iso()

    try:
        # 查历史估算，不为缓存命中任务启动模型或额外推理。
        try:
            estimate_service.ensure_calibration(
                voice,
                engine_name=engine_name,
                speed=speed,
                profile_id=str(output_profile.get("id") or ""),
                allow_probe=False,
            )
        except Exception:  # noqa: BLE001  评估失败不能阻断正常生成
            pass

        flat_tasks: list[tuple[dict, int, int]] = []
        for ctx in contexts:
            for chapter, chunk in ctx["tasks"]:
                flat_tasks.append((ctx, chapter, chunk))
        if deferred_tasks is not None:
            flat_tasks = list(deferred_tasks)
        task_index = 0
        stopped = False
        # Only full-book batch tasks defer actual hard failures. Interactive
        # narration, single jobs, and explicit manual retry keep existing paths.
        deferred = shared_retry if shared_retry is not None else (
                    failure_store.RetryFailures(_failure_file())
                    if batch is not None and not any("retry_selection" in ctx for ctx in contexts)
                    else None)
        retry_phase = "retry" if phase_limit == "retry" else "first_pass"
        next_retry_tasks = []
        def retry_status(phase=None,persist=True):
            if deferred is None:
                return
            from . import review_coord
            review_coord.sync(deferred)
            with _BATCH_LOCK:
                batch["retry_phase"] = phase or retry_phase
                if batch["retry_phase"]=="retry":
                    batch["message"]="正在重生成本批次未通过检查的片段"
                elif batch["retry_phase"]=="first_pass":
                    batch["message"]="正在合成并检查本批次片段"
                batch["retry_pending"] = deferred.pending()
                batch["retry_attempted"] = deferred.attempted
                batch["retry_soft_pending"]=len(getattr(deferred,"soft_pending_ids",()))
                batch["retry_soft_attempted"]=getattr(deferred,"soft_attempted",0)
                batch["retry_soft_finalized"]=getattr(deferred,"soft_finalized",0)
                if persist:
                    _save_batch(batch)
        if deferred is not None:
            # Only memory fields update on actual failure/clear; persist summary
            # at existing window boundaries, keeping storage off the frame loop.
            deferred.on_change = lambda: retry_status(persist=False)
        retry_status()

        while task_index < len(flat_tasks) or (next_retry_tasks and phase_limit != "first_pass"):
            _fail_if_writer_failed()
            if any(locate(ctx["book_id"]) is None for ctx in contexts):
                stopped = True
                break
            if _stop_requested():
                stopped = True
                break

            if task_index >= len(flat_tasks):
                # All new work across all selected books was attempted. Build
                # the next ephemeral retry pass from identities that actually
                # failed (no persisted queue of unattempted sentences).
                flat_tasks = next_retry_tasks
                next_retry_tasks = []
                task_index = 0
                retry_phase = "retry"
                retry_status()

            if use_stream:
                # 整个任务（可跨多本书、多章节）按字符窗口摊平；窗口内所有片段
                # 全局按句长排序切批，块凑齐就回调写盘，内存只保留未凑齐的块。
                window: list[tuple[dict, int, int, int, list[str], dict]] = []
                window_char_count = 0
                retry_window_chars = (min(2_000_000,max(window_chars,window_chars*4))
                                      if retry_phase == "retry" and window_chars>0 else window_chars)
                while task_index < len(flat_tasks) and (
                    retry_window_chars <= 0 or not window or window_char_count < retry_window_chars
                ):
                    ctx, chapter, chunk = flat_tasks[task_index]
                    task_index += 1
                    meta_chapter = (ctx["meta"].get("chapters") or {}).get(str(chapter))
                    if not meta_chapter:
                        continue
                    first = chunk * ctx["chunk_sentences"]
                    sentences = (meta_chapter.get("sentences") or [])[
                        first : first + ctx["chunk_sentences"]
                    ]
                    if not sentences:
                        continue
                    window.append((ctx, chapter, chunk, first, sentences, meta_chapter))
                    window_char_count += sum(len(sentence) for sentence in sentences)
                if not window:
                    continue
                window_contexts: list[dict] = []
                window_chunk_counts: dict[int, int] = {}
                seen_contexts: set[int] = set()
                context_breaks: list[int] = []
                flat_pos = 0
                last_ctx_id: int | None = None
                for entry in window:
                    ctx = entry[0]
                    ctx_id = id(ctx)
                    window_chunk_counts[ctx_id] = window_chunk_counts.get(ctx_id, 0) + 1
                    if ctx_id not in seen_contexts:
                        seen_contexts.add(ctx_id)
                        window_contexts.append(ctx)
                    if last_ctx_id is not None and ctx_id != last_ctx_id:
                        context_breaks.append(flat_pos)
                    flat_pos += sum(
                        1 for sentence in entry[4] if str(sentence or "").strip()
                    )
                    last_ctx_id = ctx_id
                # 每个参与窗口的书都标记当前块（页面能显示正在处理哪本书/哪一块）
                for ctx in window_contexts:
                    first_entry = next(entry for entry in window if entry[0] is ctx)
                    with _JOBS_LOCK:
                        job = ctx["job"]
                        job["current"] = {
                            "chapter": first_entry[1],
                            "chunk": first_entry[2],
                            "title": first_entry[5].get("title", ""),
                        }
                        job["current_title"] = first_entry[5].get("title", "")
                        job["updated_at"] = now_iso()
                        _save_job(ctx["book_id"], ctx["variant"], job)
                _mark_batch_current(window[0][0]["book_id"])
                base_job_done = {id(ctx): int(ctx["job"].get("synth_batches_done") or 0) for ctx in window_contexts}
                base_job_total = {id(ctx): int(ctx["job"].get("synth_batches_total") or 0) for ctx in window_contexts}
                base_batch_done = int(batch.get("synth_batches_done") or 0) if batch is not None else 0
                base_batch_total = int(batch.get("synth_batches_total") or 0) if batch is not None else 0
                first_ctx = window_contexts[0]

                def _window_progress(done_units: int, total_units: int) -> None:
                    with _JOBS_LOCK:
                        for ctx in window_contexts:
                            job = ctx["job"]
                            job["batch"] = {
                                "done": int(done_units),
                                "total": int(total_units),
                                "chunks": window_chunk_counts.get(id(ctx), 0),
                            }
                            job["updated_at"] = now_iso()
                            _save_job(ctx["book_id"], ctx["variant"], job)

                def _on_units(events: list[tuple[int, int, int, int]]) -> None:
                    # 原句（unit）全部片段完成时累计句子数；字数和耗时由更细的
                    # `_on_parts` 按片段实时累计，避免一句被拆成多段时进度长时间不动。
                    aggregated: dict[int, dict] = {}
                    unit_updates: list[tuple[dict, tuple[int, int]]] = []
                    for group_index, chars, audio_ms, synth_ms in events:
                        entry = window[group_index]
                        ctx = entry[0]
                        unit_updates.append((ctx, (entry[1], entry[2])))
                        ctx_id = id(ctx)
                        agg = aggregated.get(ctx_id)
                        if agg is None:
                            agg = {
                                "ctx": ctx,
                                "sentences": 0,
                                "chars": 0,
                                "audio_ms": 0,
                                "synth_ms": 0,
                            }
                            aggregated[ctx_id] = agg
                        agg["sentences"] += 1
                        agg["chars"] += int(chars)
                        agg["audio_ms"] += int(audio_ms)
                        agg["synth_ms"] += int(synth_ms)
                    if not aggregated:
                        return
                    with _JOBS_LOCK:
                        for ctx, key in unit_updates:
                            stats = ctx.setdefault("partial_stats", {}).setdefault(
                                key, {"chars": 0, "sentences": 0}
                            )
                            stats["sentences"] = int(stats.get("sentences") or 0) + 1
                            job = ctx["job"]
                            job["partial_sentences"] = int(
                                job.get("partial_sentences") or 0
                            ) + 1
                        for agg in aggregated.values():
                            ctx = agg["ctx"]
                            job = ctx["job"]
                            job["done_sentences"] = min(
                                int(job.get("total_sentences") or 0),
                                int(job.get("done_sentences") or 0) + agg["sentences"],
                            )
                            job["task_sentences_done"] = min(
                                int(job.get("pending_sentences") or 0),
                                int(job.get("task_sentences_done") or 0)
                                + agg["sentences"],
                            )
                            # 兼容只调用 on_units 的旧实现/测试；真实合成有 on_parts 时不重复计数。
                            if not ctx.get("part_progress_seen"):
                                job["done_chars"] = min(
                                    int(job.get("total_chars") or 0),
                                    int(job.get("done_chars") or 0) + agg["chars"],
                                )
                                job["task_chars_done"] = min(
                                    int(job.get("pending_chars") or 0),
                                    int(job.get("task_chars_done") or 0) + agg["chars"],
                                )
                                job["rtf_synth_ms"] = int(job.get("rtf_synth_ms") or 0) + agg[
                                    "synth_ms"
                                ]
                                job["rtf_audio_ms"] = int(job.get("rtf_audio_ms") or 0) + agg[
                                    "audio_ms"
                                ]
                            job["updated_at"] = now_iso()

                def _on_parts(events: list[tuple[int, int, int, int]]) -> None:
                    # 片段（句内对白/旁白等）完成即累计字数、音频和合成耗时。
                    # 进度按片段字数前进，和实际合成工作量一致，ETA 不再被
                    # “整句还没凑齐”拖得严重偏大。
                    aggregated = {}
                    partial_updates: list[tuple[dict, tuple[int, int], int]] = []
                    for group_index, chars, audio_ms, synth_ms in events:
                        entry = window[group_index]
                        ctx = entry[0]
                        partial_updates.append((ctx, (entry[1], entry[2]), int(chars)))
                        ctx_id = id(ctx)
                        agg = aggregated.get(ctx_id)
                        if agg is None:
                            agg = {
                                "ctx": ctx,
                                "chars": 0,
                                "audio_ms": 0,
                                "synth_ms": 0,
                            }
                            aggregated[ctx_id] = agg
                        agg["chars"] += int(chars)
                        agg["audio_ms"] += int(audio_ms)
                        agg["synth_ms"] += int(synth_ms)
                    if not aggregated:
                        return
                    with _JOBS_LOCK:
                        for ctx, key, chars in partial_updates:
                            ctx.setdefault("partial_chunks", set()).add(key)
                            stats = ctx.setdefault("partial_stats", {}).setdefault(
                                key, {"chars": 0, "sentences": 0}
                            )
                            stats["chars"] = int(stats.get("chars") or 0) + chars
                            job = ctx["job"]
                            job["partial_chars"] = int(job.get("partial_chars") or 0) + chars
                        for agg in aggregated.values():
                            ctx = agg["ctx"]
                            ctx["part_progress_seen"] = True
                            job = ctx["job"]
                            job["partial_parts_seen"] = True
                            partial_set = ctx.get("partial_chunks")
                            if isinstance(partial_set, set):
                                job["partial_chunks"] = len(partial_set)
                            job["done_chars"] = min(
                                int(job.get("total_chars") or 0),
                                int(job.get("done_chars") or 0) + agg["chars"],
                            )
                            job["task_chars_done"] = min(
                                int(job.get("pending_chars") or 0),
                                int(job.get("task_chars_done") or 0) + agg["chars"],
                            )
                            job["rtf_synth_ms"] = int(job.get("rtf_synth_ms") or 0) + agg[
                                "synth_ms"
                            ]
                            job["rtf_audio_ms"] = int(job.get("rtf_audio_ms") or 0) + agg[
                                "audio_ms"
                            ]
                            job["updated_at"] = now_iso()

                def _on_batch_groups(group_indices: list[int]) -> None:
                    if not group_indices:
                        return
                    seen_ctx: set[int] = set()
                    with _JOBS_LOCK:
                        for group_index in group_indices:
                            entry = window[group_index]
                            ctx = entry[0]
                            ctx_id = id(ctx)
                            if ctx_id in seen_ctx:
                                continue
                            seen_ctx.add(ctx_id)
                            job = ctx["job"]
                            job["current"] = {
                                "chapter": entry[1],
                                "chunk": entry[2],
                                "title": entry[5].get("title", ""),
                            }
                            job["current_title"] = entry[5].get("title", "")
                            job["updated_at"] = now_iso()
                    _mark_batch_current(window[group_indices[0]][0]["book_id"])

                def _on_group(group_index: int, result) -> None:
                    entry = window[group_index]
                    ctx = entry[0]
                    with _JOBS_LOCK:
                        # A failed group must never publish an incomplete time axis,
                        # even if a faulty engine subsequently emits an on_group callback.
                        if (entry[1],entry[2]) in ctx.get("failed_chunks", ()):
                            raise RuntimeError("拒绝发布含失败片段的朗读分块")
                        job = ctx["job"]
                        job["synth_done"] = int(job.get("synth_done", 0)) + 1
                        job["updated_at"] = now_iso()
                    _mark_batch_current(ctx["book_id"])
                    _enqueue(
                        (
                            ctx,
                            entry[1],
                            entry[2],
                            entry[3],
                            entry[4],
                            entry[5],
                            result,
                        )
                    )

                def _on_batches(done_batches: int, total_batches: int) -> None:
                    _update_batches(
                        done_batches,
                        total_batches,
                        base_job_done.get(id(first_ctx), 0),
                        base_job_total.get(id(first_ctx), 0),
                        base_batch_done,
                        base_batch_total,
                    )

                def _on_failed_group(group_index: int, detail: dict) -> None:
                    entry = window[group_index]
                    ctx = entry[0]
                    with _JOBS_LOCK:
                        _record_group_failure(entry, detail, str((batch or {}).get("id") or ""))
                        _save_job(ctx["book_id"], ctx["variant"], ctx["job"])

                targeted = any("retry_selection" in entry[0] for entry in window)
                targets = None
                resolution_errors = []
                if targeted:
                    targets = {}
                    for g,entry in enumerate(window):
                        rows=entry[0].get("retry_selection",{}).get((entry[1],entry[2]),[])
                        targets[g]={(int(r["sentence_index"])-entry[3],r.get("part_index")) for r in rows}
                def _on_retry_resolved(group_index,detail):
                    entry = window[group_index]
                    rows=entry[0].get("retry_selection",{}).get((entry[1],entry[2]),[])
                    ids=[]
                    for r in rows:
                        if (r["sentence_index"] != entry[3]+int(detail["sentence_index"])
                                or r["raw_text"] != detail.get("raw_text") or not detail.get("persisted")):
                            continue
                        if r.get("part_index") is None:
                            if detail.get("sentence_complete"): ids.append(r["id"])
                        elif r["part_index"]==detail.get("part_index") and (not r.get("text") or r["text"]==detail.get("text")):
                            ids.append(r["id"])
                    try:
                        failure_store.resolve_ids(_failure_file(),ids)
                    except Exception as exc:
                        resolution_errors.append(exc)

                # Context-sensitive inline markup must not depend on whether
                # adjacent chunks were already cached or omitted from a sparse
                # retry window. Supply the real chapter neighbors in both phases.
                group_contexts = None
                if job_auto_markup and deferred is not None:
                    group_contexts = []
                    for entry in window:
                        chapter_sentences = entry[5].get("sentences") or []
                        start = entry[3]
                        group_contexts.append([
                            (str(chapter_sentences[i-1]) if i else "",
                             str(chapter_sentences[i+1]) if i+1<len(chapter_sentences) else "")
                            for i in range(start,start+len(entry[4]))
                        ])
                performance.set_pipeline_phase("producer","engine_qc",queue_depth=write_queue.qsize())
                def generated(group,sentence,part):
                    ctx,ch,chunk=window[group][:3]
                    positions=ctx.setdefault("generated_parts",{}).setdefault((ch,chunk),set())
                    positions.update(((sentence,part),(sentence,None)))

                def corrected(count):
                    with _BATCH_LOCK:
                        batch["pronounce_count"]+=count

                outcome = synth_service.synthesize_groups_streaming(
                    [entry[4] for entry in window],
                    voice,
                    **(dict(on_generated=generated) if batch is not None and not targeted else {}),
                    **(dict(pronouncers=[entry[0]["pronouncer"] for entry in window],
                            on_corrected=corrected if retry_phase=="first_pass" else None)
                       if batch and batch.get("pronounce_rules") else {}),
                    speed=speed,
                    engine_name=engine_name,
                    sample_rate=job_sample_rate,
                    sampling=job_sampling,
                    auto_markup=job_auto_markup,
                    progress=_window_progress,
                    on_group=_on_group,
                    on_batches=_on_batches,
                    on_units=_on_units,
                    on_parts=_on_parts,
                    on_batch_groups=_on_batch_groups,
                    on_qc_failure=_record_qc_failure,
                    on_failed_group=_on_failed_group,
                    **(dict(retry_targets=targets,on_retry_resolved=_on_retry_resolved) if targeted else {}),
                    **(dict(pipeline_checks=batch["_checks"],
                            pipeline_groups=[(e[0]["book_id"],e[1],e[2],e[3]) for e in window])
                       if batch and batch.get("_checks") else {}),
                    **(dict(retry_failures=deferred,retry_phase=retry_phase,
                            qc_retries=batch.get("qc_retries"),
                            sense_retries=batch.get("sense_retries",1) if batch.get("sense_after") else None,
                            on_sense_failure=_record_sense_failure) if deferred is not None else {}),
                    **(dict(group_contexts=group_contexts) if group_contexts is not None else {}),
                    should_stop=_stop_requested,
                    partial_dir=None,
                    partial_dirs=[entry[0]["partial_dir"] for entry in window],
                    checkpoint_factory=checkpoint_factory,
                    group_keys=[(entry[1], entry[2]) for entry in window],
                    previous_parts=_previous_audio(window, _stop_requested, output_profile=output_profile),
                    index_rows=[entry[0].setdefault("_index_rows", {}) for entry in window],
                    context_breaks=context_breaks,
                )
                if deferred is not None:
                    for g in outcome.get("retry_pending_groups", []):
                        entry=window[g]
                        next_retry_tasks.append((entry[0],entry[1],entry[2]))
                    retry_status()
                if resolution_errors:
                    raise resolution_errors[0]
                if targeted:
                    unmatched=outcome.get("retry_unmatched") or []
                    for mismatch in unmatched:
                        entry=window[int(mismatch["group_index"])]
                        with _JOBS_LOCK:
                            job=entry[0]["job"]
                            job["retry_unmatched_count"]=int(job.get("retry_unmatched_count") or 0)+1
                    # Keep the original failure unresolved when current frontend
                    # part identity no longer matches; do not invent another row.
                with _JOBS_LOCK:
                    for ctx in window_contexts:
                        ctx["job"].pop("batch", None)
                        ctx["job"]["updated_at"] = now_iso()
                        _save_job(ctx["book_id"], ctx["variant"], ctx["job"])
                _fail_if_writer_failed()
                if outcome.get("stopped"):
                    stopped = True
                    break
                continue

            # 非流式（NOVEL_TTS_READER_USE_CACHE=1 的旧路径）：把多本书相邻的
            # 输出块并进一次引擎调用，块文件仍按各自书/章节/块号落盘。
            batch_entries: list[tuple[dict, int, int, int, list[str], dict]] = []
            batch_sentences = 0
            while task_index < len(flat_tasks) and (
                not batch_entries or batch_sentences < group_target
            ):
                ctx, chapter, chunk = flat_tasks[task_index]
                task_index += 1
                meta_chapter = (ctx["meta"].get("chapters") or {}).get(str(chapter))
                if not meta_chapter:
                    continue
                first = chunk * ctx["chunk_sentences"]
                sentences = (meta_chapter.get("sentences") or [])[
                    first : first + ctx["chunk_sentences"]
                ]
                if not sentences:
                    continue
                batch_entries.append((ctx, chapter, chunk, first, sentences, meta_chapter))
                batch_sentences += len(sentences)
            if not batch_entries:
                continue
            batch_contexts: list[dict] = []
            seen_contexts = set()
            context_breaks = []
            flat_pos = 0
            last_ctx_id = None
            for entry in batch_entries:
                ctx = entry[0]
                ctx_id = id(ctx)
                if ctx_id not in seen_contexts:
                    seen_contexts.add(ctx_id)
                    batch_contexts.append(ctx)
                if last_ctx_id is not None and ctx_id != last_ctx_id:
                    context_breaks.append(flat_pos)
                flat_pos += sum(
                    1 for sentence in entry[4] if str(sentence or "").strip()
                )
                last_ctx_id = ctx_id
            for ctx in batch_contexts:
                first_entry = next(entry for entry in batch_entries if entry[0] is ctx)
                with _JOBS_LOCK:
                    job = ctx["job"]
                    job["current"] = {
                        "chapter": first_entry[1],
                        "chunk": first_entry[2],
                        "title": first_entry[5].get("title", ""),
                    }
                    job["current_title"] = first_entry[5].get("title", "")
                    job["updated_at"] = now_iso()
                    _save_job(ctx["book_id"], ctx["variant"], job)
            _mark_batch_current(batch_entries[0][0]["book_id"])

            def _batch_progress(done_units: int, total_units: int) -> None:
                with _JOBS_LOCK:
                    for ctx in batch_contexts:
                        job = ctx["job"]
                        job["batch"] = {
                            "done": int(done_units),
                            "total": int(total_units),
                            "chunks": len(batch_entries),
                        }
                        job["updated_at"] = now_iso()
                        _save_job(ctx["book_id"], ctx["variant"], job)

            results = synth_service.synthesize_groups(
                [entry[4] for entry in batch_entries],
                voice,

                speed=speed,
                engine_name=engine_name,
                sample_rate=job_sample_rate,
                sampling=job_sampling,
                auto_markup=job_auto_markup,
                use_cache=settings.reader_use_cache,
                progress=_batch_progress,
                context_breaks=context_breaks,
                on_qc_failure=_record_qc_failure,
            )
            with _JOBS_LOCK:
                for ctx in batch_contexts:
                    ctx["job"].pop("batch", None)
                    ctx["job"]["updated_at"] = now_iso()
                for entry, result in zip(batch_entries, results):
                    _apply_group_progress(entry[0], entry, result)
                for ctx in batch_contexts:
                    _save_job(ctx["book_id"], ctx["variant"], ctx["job"])
            _fail_if_writer_failed()
            for entry, result in zip(batch_entries, results):
                _fail_if_writer_failed()
                _enqueue(
                    (
                        entry[0],
                        entry[1],
                        entry[2],
                        entry[3],
                        entry[4],
                        entry[5],
                        result,
                    )
                )

        if phase_limit=="first_pass" and deferred_out is not None and not stopped:
            deferred_out.extend(next_retry_tasks)
        status = "stopped" if stopped else "done"
        message = "已停止" if stopped else "已全部生成"
    except Exception as exc:  # noqa: BLE001  任务线程不能把异常吞掉，必须报告给页面
        status = "error"
        message = f"{type(exc).__name__}: {exc}"[:500]
    finally:
        if "deferred" in locals() and deferred is not None and shared_retry is None:deferred.close_audio_capture()
        if "retry_status" in locals():
            try:
                retry_status("idle" if phase_limit is None else None)
            except Exception:
                logger.exception("Failed to persist deferred retry summary")
        drain_started = time.perf_counter()
        performance.set_pipeline_phase("producer","drain",queue_depth=write_queue.qsize())
        write_queue.put(None)
        write_queue.join()
        writer.join(timeout=5.0)
        performance.record_pipeline("writer_drain", (time.perf_counter()-drain_started)*1000)
        for ctx in contexts:
            if "_index_rows" in ctx:
                partials.refresh_index(ctx["partial_dir"], ctx.pop("_index_rows"))
        if writer_failed.is_set() and status != "error":
            err = writer_errors[0] if writer_errors else RuntimeError("写入朗读语料失败")
            status = "error"
            message = f"{type(err).__name__}: {err}"[:500]
        waiting_ids = ({id(e[0]) for e in next_retry_tasks}
                       if status=="done" and phase_limit=="first_pass" else set())
        if status == "done" and deferred is not None:
            # Never mark a whole book complete when no terminal failure
            # explains an unpublished chunk, including frontend mismatch.
            incomplete = [ctx for ctx in contexts
                          if id(ctx) not in waiting_ids and not ctx.get("failure_count")
                          and int(ctx["job"].get("done") or 0)<int(ctx.get("task_total") or 0)]
            if incomplete:
                status="error"
                message="Synthesis ended with an unpublished chunk and no final QC failure"
        if status == "error" and batch is not None:
            with _BATCH_LOCK:
                batch["shared_error"] = message
        with _JOBS_LOCK:
            for ctx in contexts:
                job = ctx["job"]
                job["saving"] = None
                if str(job.get("status") or "") == "done":
                    job["current"] = None
                    job.pop("batch", None)
                    _save_job(ctx["book_id"], ctx["variant"], job)
                    continue
                if id(ctx) in waiting_ids and status == "done":
                    job["current"]=None
                    job.pop("batch",None)
                    job["updated_at"]=now_iso()
                    _save_job(ctx["book_id"],ctx["variant"],job)
                    continue
                own_failures = int(ctx.get("failure_count") or 0)
                targeted_partial = "retry_selection" in ctx and int(job.get("done") or 0)<int(ctx.get("task_total") or 0)
                if status == "done" and not own_failures and not targeted_partial:
                    _settle_job_done(job)
                    _save_job(ctx["book_id"], ctx["variant"], job)
                    continue
                job["status"] = "completed_with_failures" if (own_failures or targeted_partial) and status == "done" else status
                if targeted_partial and status == "done" and not own_failures:
                    job["message"] = "选中片段已处理；部分分块还有未选择或未完成片段，未发布为完整语料。"
                elif own_failures and status != "error":
                    prefix = "已停止；" if status == "stopped" else "已处理完毕；"
                    job["message"] = prefix + f"{own_failures} 个片段失败，详情见质检失败列表。"
                elif own_failures and status == "error":
                    job["message"] = message + f"；已记录 {own_failures} 个失败片段。"
                elif status == "error" and len(contexts) > 1:
                    job["message"] = "共享合成任务中断，当前书尚未完成；未定位到本书的具体失败句。查看批量任务日志。"
                else:
                    job["message"] = message
                job["current"] = None
                job.pop("batch", None)
                job["updated_at"] = now_iso()
                job["finished_at"] = now_iso()
                started_ts = job.get("started_at_ts")
                if started_ts:
                    try:
                        job["elapsed_sec"] = round(
                            max(0.0, time.time() - float(started_ts)), 1
                        )
                    except (TypeError, ValueError):
                        pass
                job.pop("stop_event", None)
                _save_job(ctx["book_id"], ctx["variant"], job)
        for ctx in contexts:
            final_status = str(ctx["job"].get("status") or "")
            if final_status in {"stopped", "error", "completed_with_failures"} or (
                final_status == "done" and not ctx.get("_notified_done")
            ):
                _notify_context_done(ctx, final_status)


def _save_chunk(
    book_id: str,
    variant: str,
    meta: dict,
    chapter: int,
    chunk: int,
    first: int,
    sentences: list[str],
    result,
    voice,
    speed: float,
    chunk_sentences: int,
    output_profile: dict | None = None,
    schedule_chunk_check: bool = True,
) -> dict:
    if locate(book_id) is None:
        raise FileNotFoundError("读音数据目录已删除")
    chunk_sentences = max(1, int(chunk_sentences or _chunk_sentences_default()))
    output_profile = output_profile or reader_profile()
    fmt = audio.normalize_format(output_profile.get("format") or reader_format())
    bitrate = int(output_profile.get("bitrate") or 0)
    path = chunk_audio_path(book_id, variant, chapter, chunk, fmt)
    path.parent.mkdir(parents=True, exist_ok=True)
    manifest_path = chunk_manifest_path(book_id, variant, chapter, chunk)
    prior_manifest = pool_corpus.read_manifest(manifest_path)
    shared = None
    encode_started = time.perf_counter()
    direct = getattr(result,"pool_recipe",None)
    # Validate the checkpoint before overlaying confirmed pronunciation choices.
    # Historical physical data is preserved but the new manifest wins.
    if direct is not None:
        # Metadata-only results are valid only for a pinned durable recipe.
        pcm = result.audio
        count = getattr(result, "sample_count", len(pcm) if pcm is not None else None)
        gain = getattr(result, "pool_gain", None)
        if (getattr(result, "pending_checkpoint", None) is None
                or type(count) is not int or count <= 0
                or (pcm is not None and len(pcm) != count)
                or direct.get("count") != count
                or type(result.sample_rate) is not int or result.sample_rate <= 0
                or direct.get("sample_rate") != result.sample_rate
                or gain is None or not math.isfinite(gain) or gain < 0
                or direct.get("gain") != gain):
            raise ValueError("持久断点最终采样数与时间轴不一致")
    elif result.audio is None:
        raise ValueError("A non-durable chunk requires actual PCM")
    elif not any((path.parent / f"{path.stem}.{ext}").is_file() for ext in _AUDIO_EXT_ORDER):
        tick = time.perf_counter()
        if pool_corpus.enabled() and getattr(result,"pool_pcm",None) is not None:
            performance.set_pipeline_phase("writer","pool_prepare")
        try:
            shared = pool_corpus.prepare(result, manifest_path, fmt, bitrate)
        except (OSError, ValueError, RuntimeError, reuse_index.sqlite3.Error):
            logger.warning("共享语料池发布失败，保留传统音频块格式", exc_info=True)
        if shared:
            performance.record_pipeline("pool_prepare", (time.perf_counter()-tick)*1000,
                                        items=len(getattr(result, "reusable_parts", ())))
    if shared is None and direct is None:
        tick = time.perf_counter()
        performance.set_pipeline_phase("writer","legacy_encode")
        audio.save_encoded(path, result.audio, result.sample_rate, fmt, bitrate)
        performance.record_pipeline("legacy_encode", (time.perf_counter()-tick)*1000,
                                    items=len(sentences),bytes=path.stat().st_size)
        # Only the established physical-chunk path removes older encodings.
        for other in path.parent.glob(f"{path.stem}.*"):
            if other != path and other.suffix.lower().lstrip(".") in _AUDIO_EXT_ORDER:
                try:
                    other.unlink()
                except OSError:
                    pass
    encode_ms = int(round((time.perf_counter() - encode_started) * 1000))

    segments = []
    for position, seg in enumerate(result.segments):
        try:
            local_index = int(seg.index)
        except (TypeError, ValueError):
            local_index = position
        if not 0 <= local_index < len(sentences):
            local_index = position if position < len(sentences) else len(sentences) - 1
        raw_text = str(sentences[local_index]) if 0 <= local_index < len(sentences) else str(seg.text or "")
        sentence_md5 = identity.sentence_md5(raw_text)
        part_infos = list(getattr(seg, "parts", []) or [])
        if part_infos:
            raw_parts = synth_service.raw_part_texts(raw_text, part_infos)
            part_rows = [
                {
                    "text": str(part.text or ""),
                    "raw_text": (
                        raw_parts[idx]
                        if idx < len(raw_parts)
                        else str(part.text or "")
                    ),
                    "start_ms": int(part.start_ms),
                    "duration_ms": int(part.duration_ms),
                    "pause_after_ms": int(part.pause_after_ms),
                    "kind": getattr(part, "kind", None),
                }
                for idx, part in enumerate(part_infos)
            ]
        else:
            part_rows = [
                {
                    "text": str(seg.text or ""),
                    "raw_text": raw_text,
                    "start_ms": 0,
                    "duration_ms": int(seg.duration_ms),
                    "pause_after_ms": int(seg.pause_after_ms),
                    "kind": None,
                }
            ]
        part_count = len(part_rows)
        for part_index, part in enumerate(part_rows):
            # 新格式：segments[] 就是实际送引擎的片段；text 即引擎朗读文本，
            # index/sentence_text/md5 保留原句信息供消费端对齐高亮。
            segments.append(
                {
                    "index": first + local_index,
                    "part_index": part_index,
                    "part_count": part_count,
                    "text": part["text"],
                    "n_text": part["text"],
                    "raw_text": part["raw_text"],
                    "sentence_text": raw_text,
                    "md5": sentence_md5,
                    "start_ms": int(seg.start_ms) + part["start_ms"],
                    "duration_ms": part["duration_ms"],
                    "pause_after_ms": part["pause_after_ms"],
                    "kind": part["kind"],
                }
            )
    if direct is not None:
        from . import pronunciation
        prior=prior_manifest or pool_corpus.read_manifest(pronunciation.saved_path(manifest_path))
        options={}
        if (prior and (pool_corpus.is_virtual(prior) or prior.get("choices"))
                and prior.get("pool_owner")==pool_corpus.owner(manifest_path)
                and prior.get("variant_id")==variant and any(s.get("corrected") for s in prior["segments"])):
            options["restore"]=lambda recipe: pronunciation.restore_choices(
                recipe,segments,prior,result.pending_checkpoint.info["config_key"])
        tick=time.perf_counter()
        shared=pool_corpus.prepare(result,manifest_path,fmt,bitrate,**options)
        if shared is None:
            raise RuntimeError("持久断点未能发布，保留原引用以便续跑")
        count=shared["pool"]["count"]
        performance.record_pipeline("pool_prepare",(time.perf_counter()-tick)*1000,
                                    items=len(getattr(result,"reusable_parts",())))
        encode_ms+=int(round((time.perf_counter()-tick)*1000))
    sample_count = count if direct is not None else len(result.audio)
    duration_ms = int(round(sample_count / result.sample_rate * 1000)) if result.sample_rate else 0
    synth_ms = max(0, int(getattr(result, "elapsed_ms", 0) or 0))
    cached = bool(getattr(result, "cached", False))
    manifest = {
        "chapter": chapter,
        "chunk": chunk,
        "first": first,
        "count": len(sentences),
        # 预估接口按字数算耗时/音频时长/体积；真实块也把真实耗时写进 manifest。
        "chars": sum(len(sentence) for sentence in sentences),
        "synth_ms": synth_ms,
        "encode_ms": encode_ms,
        "elapsed_ms": synth_ms + encode_ms,
        "cached": cached,
        "hash": _hash_sentences(sentences),
        # 块 md5 = md5("\n".join(块内句子))，与 chapter_md5 同一套规则
        "md5": identity.chapter_md5(sentences),
        "duration_ms": duration_ms,
        "sample_rate": result.sample_rate,
        "format": fmt,
        "ext": audio.FORMAT_EXT[fmt],
        "bitrate": bitrate,
        "bytes": shared["logical_bytes"] if shared else path.stat().st_size,
        "engine": result.engine,
        "variant_id": variant,
        "voice_id": voice.voice_id,
        "voice_name": voice.name,
        "speed": float(speed),
        "created_at": now_iso(),
        "pause_in_audio": False,
        "segment_version": 2,
        "segment_count": len(segments),
        "reusable_parts": shared["pool"]["parts"] if direct is not None else getattr(result, "reusable_parts", []),
        "reused_parts": getattr(result, "reused_parts", 0),
        "segments": segments,
    }
    if shared:
        manifest.update(shared)
        if shared.get("pending_checkpoint"):
            manifest["sense_config"] = result.pending_checkpoint.info["config_key"]
    # A newly published generation is pinned before the manifest becomes visible.
    # A crash may leave references for audit, but can never leave a missing asset.
    publish_started = time.perf_counter()
    performance.set_pipeline_phase("writer","manifest_publish")
    if shared and pool_corpus.is_virtual(prior_manifest):
        from . import audio_changes
        audio_changes.republish(meta, variant, prior_manifest, manifest, lambda: _atomic_write_json(manifest_path, manifest))
    else:
        _atomic_write_json(manifest_path, manifest)
    if pool_corpus.is_virtual(prior_manifest) and (not shared or prior_manifest.get("pool_generation")!=shared.get("pool_generation")):
        try:
            pool_corpus.release(prior_manifest, manifest_path)
        except (OSError, ValueError, RuntimeError, reuse_index.sqlite3.Error):
            logger.warning("保留共享语料旧引用，等待安全回收", exc_info=True)

    summary = _read_summary(book_id, variant, chapter) or {}
    chapter_hash = (meta.get("chapters") or {}).get(str(chapter), {}).get("hash")
    if not summary or summary.get("hash") != chapter_hash:
        summary = {
            "chapter": chapter,
            "title": (meta.get("chapters") or {}).get(str(chapter), {}).get("title", ""),
            "hash": chapter_hash,
            "chunk_sentences": chunk_sentences,
            "variant_id": variant,
            "chunks": {},
        }
    summary.setdefault("chunks", {})[str(chunk)] = {
        "first": first,
        "count": len(sentences),
        "hash": manifest["hash"],
        "duration_ms": duration_ms,
        "bytes": manifest["bytes"],
        "updated_at": manifest["created_at"],
        **({**shared, "format": fmt} if shared else {}),
    }
    summary["duration_ms"] = sum(int(v.get("duration_ms", 0)) for v in summary["chunks"].values())
    summary["bytes"] = sum(int(v.get("bytes", 0)) for v in summary["chunks"].values())
    summary["updated_at"] = manifest["created_at"]
    _write_summary(book_id, variant, chapter, summary)
    _touch_variant(book_id, variant)
    # Both atomic manifest and chapter summary are durable. Only now release
    # pending owners; final manifest refs already pin every asset.
    if shared and shared.get("pending_checkpoint"):
        try:
            pool_corpus.release_checkpoint(shared["pending_checkpoint"])
        except (OSError,ValueError,RuntimeError,reuse_index.sqlite3.Error):
            logger.warning("已发布分块的持久断点引用暂留",exc_info=True)
    if shared and schedule_chunk_check:
        try:
            from . import sense_check
            sense_check.on_publish(book_id, variant, chapter, chunk)
        except Exception:
            logger.exception("SenseVoice 自检未调度，已发布语料不受影响")
    performance.record_pipeline("manifest_publish", (time.perf_counter()-publish_started)*1000,
                                items=1)
    return manifest


# --------------------------------------------------------------------------- #
# 对外查询
# --------------------------------------------------------------------------- #
def _purge_chapter_files(book_id: str, chapter: int) -> None:
    """文本变了：删掉该章旧块（含索引）和中间文件——所有音色版本一起删，
    避免留下对不上号的孤儿音频，或让续跑误用旧章节的片段。"""
    data = _load_voices(book_id)
    directory = locate(book_id)
    if directory is not None:
        copies = [("legacy", directory / "chapters", False), ("legacy", directory / "partial", True)]
        for variant in (data.get("voices") or {}):
            variant = validate_variant(variant)
            base = directory / "voices" / variant
            copies += [(variant, base / "chapters", False), (variant, base / "partial", True)]
        reuse_index.preserve_chapter(paths.data_dir(), copies, chapter)
        from . import pronunciation
        for variant,folder,partial in copies:
            if not partial and variant!="legacy":
                pronunciation.preserve_chapter(folder,chapter)
    chapters_dirs: list[Path] = []
    if directory is not None:
        chapters_dirs.append(directory / "chapters")  # 迁移前的旧目录
        for variant in (data.get("voices") or {}):
            chapters_dirs.append(directory / "voices" / variant / "chapters")
    for chapters_dir in chapters_dirs:
        if chapters_dir.is_dir():
            for path in chapters_dir.glob(f"{chapter:06d}-*"):
                try:
                    path.unlink()
                except OSError:
                    pass
    for transcode_dir in _all_transcode_dirs(book_id):
        for path in transcode_dir.glob(f"{chapter:06d}-*"):
            try:
                path.unlink()
            except OSError:
                pass
    partial_dirs: list[Path] = []
    if directory is not None:
        partial_dirs.append(directory / "partial")
        for variant in (data.get("voices") or {}):
            partial_dirs.append(directory / "voices" / variant / "partial")
    for partial_dir in partial_dirs:
        if partial_dir.is_dir():
            for path in partial_dir.glob(f"{chapter:06d}-*.part"):
                try:
                    path.unlink()
                except OSError:
                    pass
            partials.refresh_index(partial_dir)
    for variant in (data.get("voices") or {}):
        with _SUMMARY_LOCK:
            _SUMMARY_CACHE.pop((book_id, variant, chapter), None)
        with _SENTENCE_INDEX_LOCK:
            _SENTENCE_INDEX_CACHE.pop((book_id, variant, chapter), None)
        with _STATS_LOCK:
            _STATS_CACHE.pop((book_id, variant), None)


def _norm_book_name(value: str) -> str:
    return re.sub(r"\s+", " ", str(value or "")).strip()


def _book_ids_related(left: str, right: str) -> bool:
    """同一本电子书的历史登记 ID：内容相同时会追加 ``_<md5前8位>`` 后缀。"""
    left = str(left or "")
    right = str(right or "")
    if not left or not right:
        return False
    return left == right or left.startswith(right + "_") or right.startswith(left + "_")


def _find_book_by_chapters(
    name: str,
    chapters: list[dict],
    *,
    requested_id: str,
    exclude_id: str = "",
    source_path: Path | None = None,
) -> str | None:
    """按已经登记过的章节内容找同一本书，避免外部换 book_id 重复登记一份语料。

    允许分批登记：只要本批章节在该书里都存在且句子 md5 完全一致，并且书名（或
    源文件路径）相同，就认为命中。优先匹配 ID 有后缀关系的旧登记记录，其次才是
    完整内容（章节数一致且整书 md5 相同）的记录。
    """
    if not chapters:
        return None
    wanted_name = _norm_book_name(name)
    best: tuple[tuple[int, int, str], str] | None = None
    for candidate_id in list((_load_index().get("books") or {})):
        if candidate_id == exclude_id or re.fullmatch(r"draft_[a-f0-9]{32}",candidate_id):
            continue
        meta = _read_book(candidate_id)
        if not meta:
            continue
        meta = _ensure_identity(candidate_id, meta)
        candidate_name = _norm_book_name(meta.get("name"))
        source = meta.get("source") if isinstance(meta.get("source"), dict) else {}
        same_source = bool(
            source_path is not None
            and str(source.get("path") or "") == str(source_path)
        )
        if wanted_name and candidate_name and wanted_name != candidate_name and not same_source:
            continue
        if not wanted_name and not same_source:
            continue
        existing = meta.get("chapters") or {}
        if not existing:
            continue
        for item in chapters:
            stored = existing.get(str(item["index"]))
            if not isinstance(stored, dict):
                break
            stored_title = _norm_book_name(stored.get("title"))
            wanted_title = _norm_book_name(item.get("title"))
            if stored_title and wanted_title and stored_title != wanted_title:
                break
            if _hash_sentences(stored.get("sentences") or []) != _hash_sentences(item["sentences"]):
                break
        else:
            related = _book_ids_related(candidate_id, requested_id)
            whole_book = (
                len(existing) == len(chapters)
                and identity.book_md5(
                    {str(item["index"]): {"sentences": item["sentences"]} for item in chapters}
                )
                == str(meta.get("md5") or "").strip().lower()
            )
            if not related and not whole_book:
                continue
            rank = (
                1 if related else 0,
                len(existing),
                str(meta.get("updated_at") or ""),
            )
            if best is None or rank > best[0]:
                best = (rank, candidate_id)
    return best[1] if best else None


def _find_book_by_content_md5(
    book_md5: str, exclude_id: str = ""
) -> str | None:
    """按整书内容 md5 找已登记的同一本书（用于新客户端以 ``bk_<md5>`` 登记时）。"""
    wanted = str(book_md5 or "").strip().lower()
    if not wanted:
        return None
    for candidate_id in list((_load_index().get("books") or {})):
        if candidate_id == exclude_id or re.fullmatch(r"draft_[a-f0-9]{32}",candidate_id):
            continue
        meta = _read_book(candidate_id)
        if not meta:
            continue
        if str(meta.get("md5") or "").strip().lower() == wanted:
            return candidate_id
    return None


@_serialize_book_registration
@_guard_pool_migration
def register(
    book_id: str,
    name: str,
    chapters: list[dict],
    total: int | None = None,
    source_novel_id: str | None = None,
    work_id: str | None = None,
    origin: str = "",
    *, isolated: bool = False,
) -> dict:
    book_id = validate_id(book_id)
    if isolated and (not re.fullmatch(r"draft_[a-f0-9]{32}",book_id) or locate(book_id) is not None):
        raise ValueError("临时稿件 ID 无效或已存在")
    if work_id:
        work_id = str(UUID(work_id))
    cleaned: list[dict] = []
    for item in chapters or []:
        if not isinstance(item, dict):
            raise ValueError("chapters 项必须是对象")
        try:
            index = int(item.get("index", -1))
        except (TypeError, ValueError) as exc:
            raise ValueError("chapter.index 必须是整数") from exc
        if index < 0:
            raise ValueError("chapter.index 不能小于 0")
        sentences = []
        for raw in item.get("sentences") or []:
            text = str(raw or "").strip()
            if text:
                sentences.append(text)
        cleaned.append(
            {
                "index": index,
                "source_text": item.get("source_text"),
                "title": str(item.get("title") or ""),
                "sentences": sentences,
            }
        )
    if not cleaned:
        raise ValueError("chapters 不能为空")
    if not isolated and sum(len(c["sentences"]) for c in cleaned) > _MAX_SENTENCES_PER_REQUEST:
        raise ValueError("单次登记的句子过多，请分批发")
    if sum(sum(len(s) for s in c["sentences"]) for c in cleaned) > _MAX_CHARS_PER_REQUEST:
        raise ValueError("单次登记的字数过多，请分批发")

    source_path: Path | None = None
    source_meta: dict | None = None
    if source_novel_id:
        source_path = resolve_novel(source_novel_id)
        source_meta = {
            "kind": "shelf",
            "novel_id": source_novel_id,
            "path": str(source_path),
            "storage": "sibling",
        }

    directory = locate(book_id)
    is_new = directory is None
    if directory is None:
        matched_id = None
        md5_token = ""
        if book_id.startswith("bk_") and len(book_id) == 35:
            token = book_id[3:].lower()
            if all(ch in "0123456789abcdef" for ch in token):
                md5_token = token
        if md5_token:
            matched_id = _find_book_by_content_md5(md5_token, exclude_id=book_id)
        if not matched_id and not isolated:
            matched_id = _find_book_by_chapters(
                name,
                cleaned,
                requested_id=book_id,
                exclude_id=book_id,
                source_path=source_path,
            )
        if matched_id:
            matched_meta = _read_book(matched_id) or {}
            prior_id = str(matched_meta.get("content_id") or matched_meta.get("id") or matched_id)
            prior_digest = str(matched_meta.get("md5") or "")
            if ((matched_meta.get("canonical_ref") and book_id != prior_id)
                    or (identity.is_md5(prior_digest) and book_id != prior_id
                        and (book_id == identity.book_id_from_md5(prior_digest)
                             or (re.fullmatch(r"bk_[a-f0-9]{32}", prior_id)
                                 and book_id == "bk_"+prior_digest)))):
                # Different public content ids remain separate. Historical
                # audio can be reused through keys but its directory is not an
                # alias of a new splitter-rule revision.
                matched_id = None
        if matched_id:
            # 同一本书换 book_id（常见：阅读器用规范 book_id，服务端曾因冲突加过
            # _<md5> 后缀）时复用原语料目录的别名，不再新建 data/readaloud/<id>。
            directory = locate(matched_id)
        if directory is None:
            directory = _storage_dir_for(book_id, source_path)
            if (directory / "book.json").is_file():
                token = book_id[:40]
                base = directory.with_name(directory.stem + "-" + token + directory.suffix)
                directory, number = base, 1
                while (directory / "book.json").is_file():
                    directory = base.with_name(base.stem + f"-{number}" + base.suffix)
                    number += 1
        _register_index(book_id, directory, name)
    prior = _read_book(book_id)
    if prior and prior.get("canonical_ref"):
        stored = prior.get("chapters") or {}
        if ((total is not None and int(total) != int(prior.get("total") or len(stored)))
                or (work_id and UUID(str(prior["canonical_ref"])) != UUID(work_id))
                or any((stored.get(str(item["index"])) or {}).get("sentences") != item["sentences"]
                       for item in cleaned)):
            raise ValueError("规范正文内容ID不可修改；请先在当前SQL书籍中修订")
        # Legacy registration may confirm the same snapshot but cannot replace
        # its source, canonical ref, registration metadata or chapter geometry.
        return status(book_id) or {}
    if prior:
        # Do not change chapters of a content id that already represents a
        # complete edition. Legacy partial registration remains compatible.
        old_chapters = prior.get("chapters") or {}
        pinned = (len(old_chapters) == int(prior.get("total") or len(old_chapters))
                  and bool(old_chapters)
                  and any(re.fullmatch(r"bk_[a-f0-9]{32}", str(value or ""))
                          for value in (book_id, prior.get("id"), _canonical_book_id(book_id))))
        with _JOBS_LOCK:
            running = any(j.get("status") == "running" and _book_dir_key(k)==_book_dir_key(book_id)
                          for k,j in _JOBS.items())
        changes = any((old_chapters.get(str(item["index"])) or {}).get("sentences") != item["sentences"]
                      for item in cleaned)
        if changes and (pinned or running):
            raise ValueError("已钉住的内容ID/运行任务不可修改；请登记新正文版本")
    directory.mkdir(parents=True, exist_ok=True)
    # 目录刚建好：先把旧版 `chapters/` 迁移成默认音色版本，后面改文本才能一起清。
    _load_voices(book_id)

    meta = _read_book(book_id)
    if meta is None:
        meta = {
            "id": book_id,
            "name": name,
            "total": int(total or 0),
            "chunk_sentences": _chunk_sentences_default(),
            "voice_id": "",
            "voice_name": "",
            "speed": 1.0,
            "created_at": now_iso(),
            "updated_at": now_iso(),
            "source": source_meta if source_meta else {"kind": "local", "storage": "data"},
            "chapters": {},
        }
    if name:
        meta["name"] = name
    if source_meta and not meta.get("source"):
        meta["source"] = source_meta
    merged = meta.setdefault("chapters", {})
    for item in cleaned:
        sentences = item["sentences"]
        key = str(item["index"])
        new_hash = _hash_sentences(sentences)
        old = merged.get(key)
        if old and old.get("hash") != new_hash:
            _purge_chapter_files(book_id, item["index"])
        merged[key] = {
            "index": item["index"],
            "title": item["title"],
            "sentences": sentences,
            "chars": sum(len(s) for s in sentences),
            "hash": new_hash,
        }
        if isinstance(item.get("source_text"), str):
            merged[key]["source_text"] = item["source_text"]
        elif old and old.get("hash") == new_hash and old.get("title") == item["title"] and "source_text" in old:
            merged[key]["source_text"] = old["source_text"]
    meta["total"] = max(int(meta.get("total") or 0), int(total or 0), len(merged))
    meta["chunk_sentences"] = int(meta.get("chunk_sentences") or _chunk_sentences_default())
    # 三级内容指纹：写进 book.json，消费端按 md5 关联/去重
    _apply_identity(meta, source_path)
    if origin and origin not in meta.setdefault("origins", []):
        meta["origins"].append(origin)
    if work_id:
        meta.setdefault("work_id", work_id)
    _promote_md5_book_id(book_id, meta)
    meta["updated_at"] = now_iso()
    _write_book(book_id, meta)
    return status(book_id) or {}


def _safe_novel_filename(filename: str) -> str:
    base = Path(str(filename or "").replace("\\", "/")).name.strip() or "book.txt"
    suffix = Path(base).suffix.lower()
    if suffix not in _NOVEL_EXTS:
        suffix = ".txt"
    stem = re.sub(r"[^\w\u3400-\u9fff .-]+", "_", Path(base).stem).strip(" .") or "book"
    return stem[:80] + suffix


def _find_book_by_signature(
    book_md5: str, file_md5: str = "", text_md5: str = ""
) -> tuple[str, dict, str] | None:
    """在已收录的书里按整本书签名找匹配：book_md5 > file_md5 > text_md5。"""
    wanted = (
        ("md5", "book_md5", str(book_md5 or "").strip().lower()),
        ("file_md5", "file_md5", str(file_md5 or "").strip().lower()),
        ("text_md5", "text_md5", str(text_md5 or "").strip().lower()),
    )
    if not any(value for _field, _matched_by, value in wanted):
        return None
    best_key: tuple[int, str] | None = None
    best: tuple[str, dict, str] | None = None
    for candidate_id in list((_load_index().get("books") or {})):
        if re.fullmatch(r"draft_[a-f0-9]{32}",candidate_id):
            continue
        meta = _read_book(candidate_id)
        if not meta:
            continue
        meta = _ensure_identity(candidate_id, meta)
        for priority, (field, matched_by, value) in enumerate(wanted):
            if not value or str(meta.get(field) or "").strip().lower() != value:
                continue
            # 同一本书命中多个签名时取最强签名；跨书同分时取最近更新的。
            key = (len(wanted) - priority, str(meta.get("updated_at") or ""))
            if best_key is None or key > best_key:
                best_key = key
                best = (candidate_id, meta, matched_by)
            break
    if best is None:
        return None
    candidate_id, meta, matched_by = best
    return _canonical_book_id(candidate_id), meta, matched_by


def _work_id(meta: dict) -> str:
    if re.fullmatch(r"draft_[a-f0-9]{32}",str(meta.get("id"))):
        return ""
    if meta.get("canonical_ref"):
        return meta["canonical_ref"]
    if meta.get("work_id"):
        return meta["work_id"]
    digest = meta.get("md5")
    return str(uuid5(NAMESPACE_URL, "urn:novel-tts:book:" + digest)) if digest else ""


def similar_edition(chapters: list[dict]) -> dict | None:
    """Use sentence multiset overlap as a suggestion only; never alias by similarity."""
    def counts(rows):
        return Counter(x.strip() for row in rows for x in row.get("sentences", []) if x.strip())
    current = counts(chapters)
    total = sum(current.values())
    if not total:
        return None
    best = None
    for key in list(_load_index().get("books", {})):
        other = _read_book(key) or {}
        rows = (other.get("chapters") or {}).values()
        size = sum(len(row.get("sentences", [])) for row in rows)
        if min(size,total) < 0.9 * max(size,total):
            continue
        score = sum((current & counts(rows)).values()) / max(size,total)
        if score >= 0.9 and (not best or score > best["score"]):
            best = {"book_id":key, "name":other.get("name"), "score":score}
    return best


@_serialize_book_registration
def link_edition(book_id: str, parent: str) -> dict:
    key = validate_id(book_id)
    meta = _read_book(key)
    base = _read_book(validate_id(parent))
    if not meta or not base:
        raise ValueError("找不到对应书目")
    if meta.get("canonical_ref"):
        raise ValueError("规范书籍归属由SQL决定，不能在合成库修改")
    meta["work_id"] = base.get("work_id") or str(uuid5(NAMESPACE_URL,"urn:novel-tts:book:" + base["md5"]))
    _write_book(key, meta)
    return {"work_id":meta["work_id"]}


def import_edition_zip(raw: bytes) -> dict:
    """Single-book batch form accepts the reader's metadata archive without extraction."""
    try:
        with zipfile.ZipFile(io.BytesIO(raw)) as z:
            if z.getinfo("library.json").file_size > 8*1024*1024:
                raise ValueError("书目清单过大")
            doc = json.loads(z.read("library.json"))
            if doc.get("version") != 2 or len(doc["books"]) != 1:
                raise ValueError("请在书库勾选一本书，导出元数据 ZIP")
            b = doc["books"][0]
            name = b["book_path"]
            if not name.endswith(".txt") or z.getinfo(name).file_size > 60*1024*1024:
                raise ValueError("无效的正文文件或超过 60 MB")
            text = z.read(name)
            if b.get("text_md5") and identity.text_md5(decode_text_bytes(text)) != b["text_md5"]:
                raise ValueError("电子书标题或正文与导出清单不一致")
            uid = str(UUID(b["work_id"]))
            expected = b["book_md5"]
    except (KeyError, TypeError, AttributeError, zipfile.BadZipFile) as exc:
        raise ValueError("无法读取书库元数据包") from exc
    return import_text_book(Path(name).name, text, name=b.get("name"), work_id=uid,
                            expected=expected, origin="上传 ZIP")


@_serialize_book_registration
def import_canonical_text(filename: str, data: bytes, *, name: str | None,
                          canonical_ref: str, expected_md5: str,
                          canonical_revision: str, expected_book_id: str,
                          content_sha256: str, origin: str = "本机规范书库",
                          metadata_only: bool = False) -> dict:
    """Internal SQL-current snapshot import: derived sentence geometry only.

    The authoritative SQL catalog determines the current revision. This worker
    stores immutable content snapshots and never guesses a current revision
    from arrival order (revision is a SHA256, not a monotonic counter).
    """
    ref = str(canonical_ref or "")
    try:
        UUID(ref)
    except (ValueError, TypeError, AttributeError) as exc:
        raise ValueError("无效的规范书籍 work_id") from exc
    digest = str(expected_md5 or "").lower()
    revision = str(canonical_revision or "").lower()
    proof = str(content_sha256 or "").lower()
    raw = bytes(data or b"")
    if (not identity.is_md5(digest) or not re.fullmatch(r"[a-f0-9]{64}", revision)
            or not re.fullmatch(r"[a-f0-9]{64}", proof)):
        raise ValueError("规范正文指纹或修订号无效")
    # SQL revision includes its parser/metadata identity, while the separate
    # content proof validates the exact UTF-8 payload sent by the gateway.
    if not raw or hashlib.sha256(raw).hexdigest() != proof:
        raise ValueError("规范正文内容SHA256不一致")
    contract = identity.book_id_contract()
    derived_id = identity.book_id_from_md5(digest, **contract)
    if str(expected_book_id or "") != derived_id:
        raise ValueError("规范内容ID或分句规则版本不一致")
    try:
        text = raw.decode("utf-8", errors="strict")
    except UnicodeError as exc:
        raise ValueError("规范正文必须为UTF-8") from exc
    rows = book_import.chapters_for_register(book_import.parse_book(text))
    if not rows or any(int(row["index"]) != i for i,row in enumerate(rows)):
        raise ValueError("规范正文章节为空或编号不连续")
    chapters = {
        str(row["index"]): {
            "index": int(row["index"]), "title": str(row.get("title") or ""),
            "sentences": list(row["sentences"]),
            "chars": sum(len(t) for t in row["sentences"]),
            "hash": _hash_sentences(row["sentences"]),
        } for row in rows
    }
    if identity.book_md5(chapters) != digest:
        raise ValueError("规范正文与当前内容MD5不一致，请检查分句规则")
    book_id = derived_id
    book_name = str(name or Path(str(filename or "")).stem or "未命名").strip() or "未命名"

    def same_geometry(meta):
        if meta.get("retired"):
            return (meta.get("md5")==digest and meta.get("id")==book_id and str(meta.get("canonical_ref"))==ref)
        existing = meta.get("chapters") or {}
        return (set(existing) == set(chapters)
                and all((existing[k] or {}).get("sentences") == chapters[k]["sentences"] for k in chapters))

    direct_dir = locate(book_id)
    meta = _read_book(book_id)
    if direct_dir is not None and (meta is None or not same_geometry(meta)):
        raise ValueError("目标内容ID已登记不同的语料几何，保留旧数据并拒绝覆盖")
    directory = direct_dir
    # No search/adoption by a bare geometry MD5: an old rule version or
    # historic id has its own manifest/job namespace. Existing identical
    # sentence assets remain globally reusable without directory aliasing.
    if directory is None:
        directory = _root() / book_id
        orphan = directory / "book.json"
        if orphan.is_file():
            try:
                prior = json.loads(orphan.read_text(encoding="utf-8"))
            except (OSError, ValueError) as exc:
                raise ValueError("内容目录存在无法验证的旧快照") from exc
            if (not isinstance(prior,dict) or not same_geometry(prior)
                    or str(prior.get("content_id") or prior.get("id") or "") != book_id):
                raise ValueError("内容目录存在不同的旧快照，拒绝覆盖")
            meta = prior
        elif directory.exists() and any(directory.iterdir()):
            raise ValueError("内容目录非空且缺少可验证快照，拒绝覆盖")
    directory.mkdir(parents=True, exist_ok=True)
    reused = meta is not None
    # A duplicate background confirmation must not rewrite an immutable ID.
    # The full geometry/ownership checks above also protect a recovered orphan.
    if (metadata_only and direct_dir is not None and meta and not meta.get("retired")
            and meta.get("canonical_ref")==ref and meta.get("canonical_revision")==revision
            and meta.get("canonical_content_sha256")==proof and meta.get("id_version")==2):
        return dict(book_id=book_id,tts_book_id=book_id,book_md5=digest,canonical_ref=ref,
                    canonical_revision=revision,id_version=2,imported=False,reused=True,matched=True,file="")
    meta = copy.deepcopy(meta) if meta else {
        "created_at": now_iso(), "chunk_sentences": _chunk_sentences_default(),
        "voice_id": "", "voice_name": "", "speed": 1.0,
    }
    if meta.get("canonical_ref") and meta["canonical_ref"] != ref:
        raise ValueError("该规范正文已归属另一 work_id，请核对SQL书目")
    # Preserve existing voice directories, hashes, chunk layout, and prior
    # source metadata for diagnostics, but never use it as mutable authority.
    prior_source = meta.get("source") or {}
    if prior_source and prior_source.get("kind") != "canonical_sql":
        meta.setdefault("legacy_source", prior_source)
    meta.pop("retired",None);meta.pop("retired_at",None);meta.pop("retired_purged",None)
    meta.pop("retained_pending_parts_at_retirement",None);meta.pop("retained_pending_chunks_at_retirement",None)
    meta.update(id=book_id, content_id=book_id, id_version=2, book_id_contract=contract,
                name=book_name, work_id=ref, canonical_ref=ref,
                canonical_revision=revision, canonical_content_sha256=proof,
                chapters=chapters, total=len(chapters),
                source={"kind":"canonical_sql","storage":"derived","work_id":ref},
                file_md5=hashlib.md5(raw).hexdigest(),
                text_md5=identity.text_md5(text), file_size=len(raw),
                updated_at=now_iso())
    if origin and origin not in meta.setdefault("origins", []):
        meta["origins"].append(origin)
    _apply_identity(meta)
    if meta.get("md5") != digest:
        raise ValueError("规范正文身份验证失败")
    # Publish full book.json atomically before the index alias. No partial
    # chapter registration and no permanent TXT copy. A crash before the
    # index commit is recoverable from the identical, complete orphan.
    # A different content ID has its own directory and is safe beside active
    # GPU work. Updating same-ID metadata or reviving a cached ID is deferred
    # until no engine/maintenance holds the generation token. Nonblocking.
    guard=bool(metadata_only and reused)
    if guard and not try_acquire_generation_slot():
        raise ValueError("已有内容ID正在合成或维护，等待空闲再确认修订")
    try:
        _atomic_write_json(directory / "book.json", meta)
        _register_index(book_id, directory, book_name)
    finally:
        if guard:release_generation_slot()
    result = {"id_version":2} if metadata_only else status(book_id) or {}
    result.update(book_id=book_id, tts_book_id=book_id, book_md5=digest,
                  work_id=ref, canonical_ref=ref, canonical_revision=revision,
                  imported=not reused, reused=reused, matched=reused, file="")
    return result


@_serialize_book_registration
@_guard_pool_migration
def import_text_book(
    filename: str,
    data: bytes,
    *,
    name: str | None = None,
    work_id: str | None = None,
    expected: str | None = None,
    origin: str = "上传 TXT",
) -> dict:
    """上传一份 TXT：解析分章；命中已收录书的签名则复用，否则保存并登记。"""
    raw = bytes(data or b"")
    if not raw:
        raise ValueError("TXT 文件内容为空")
    text = book_import.decode_book_text(raw)
    if not text.strip():
        raise ValueError("TXT 文件没有可读文本")
    parsed = book_import.parse_book(text)
    chapters = book_import.chapters_for_register(parsed)
    if not chapters:
        raise ValueError("没有解析出任何章节")
    book_name = str(name or Path(str(filename or "")).stem or "未命名").strip() or "未命名"

    sentences_by_index = {
        str(item["index"]): {"sentences": item["sentences"]} for item in chapters
    }
    content_md5 = identity.book_md5(sentences_by_index)
    if expected and content_md5 != expected:
        raise ValueError("正文与书库版本指纹不符，请检查切句规则")
    book_id = book_import.book_id_from_md5(content_md5)
    raw_md5 = hashlib.md5(raw).hexdigest()
    text_md5 = identity.text_md5(decode_text_bytes(raw))

    # 新上传内容与已收录电子书签名一致：直接按那本书处理，不再重复保存/登记。
    matched = _find_book_by_signature(content_md5, raw_md5, text_md5)
    if matched is not None and (matched[1].get("md5") != content_md5 or matched[0] != book_id):
        # Same TXT/geometry under a historical id is not the same content
        # rule-version namespace. Keep its old timed corpus unchanged.
        # Preserve the existing edition and register the newly parsed one separately.
        work_id = work_id or _work_id(matched[1]) or None
        matched = None
    if matched is not None:
        matched_id, matched_meta, matched_by = matched
        changed = origin not in matched_meta.setdefault("origins", [])
        if changed:
            matched_meta["origins"].append(origin)
        if work_id and not matched_meta.get("work_id"):
            matched_meta["work_id"] = str(UUID(work_id))
            changed = True
        if changed:
            _write_book(matched_id, matched_meta)
        payload = status(matched_id) or {}
        source = matched_meta.get("source")
        source_path = source.get("path") if isinstance(source, dict) else ""
        payload.update(
            {
                "imported": False,
                "reused": True,
                "matched": True,
                "matched_by": matched_by,
                "file": str(source_path or ""),
                "message": (
                    f"上传的电子书与已收录的《{matched_meta.get('name') or matched_id}》"
                    f"签名一致（{matched_by}），按已收录电子书处理"
                ),
            }
        )
        return payload

    novels_dir = paths.data_dir() / "novels"
    novels_dir.mkdir(parents=True, exist_ok=True)
    safe = _safe_novel_filename(filename)
    target = novels_dir / safe
    if target.exists() and target.read_bytes() != raw:
        stem, suffix = target.stem, target.suffix
        counter = 1
        while target.exists() and target.read_bytes() != raw:
            target = novels_dir / f"{stem}-{counter}{suffix}"
            counter += 1
    if not target.exists():
        tmp = target.with_name(f".{target.name}.{os.getpid()}.tmp")
        tmp.write_bytes(raw)
        os.replace(tmp, target)

    # 同一书 ID 但内容不同时不能覆盖旧书（例如同名不同版本）
    existing = _read_book(book_id)
    if existing and existing.get("md5") and existing.get("md5") != content_md5:
        book_id = (book_id + "_" + content_md5[:8])[:80]

    # 整本书可能超过单次登记上限，按服务端限制分批幂等合并。
    batches: list[list[dict]] = []
    current: list[dict] = []
    batch_sentences = 0
    batch_chars = 0
    for chapter in chapters:
        sentences = chapter.get("sentences") or []
        sentence_count = len(sentences)
        char_count = sum(len(text) for text in sentences)
        if (sentence_count > _MAX_SENTENCES_PER_REQUEST
                or char_count > _MAX_CHARS_PER_REQUEST):
            raise ValueError(
                f"章节「{chapter.get('title') or chapter.get('index')}」过大，"
                "请拆分章节后再上传"
            )
        if current and (
            batch_sentences + sentence_count > _MAX_SENTENCES_PER_REQUEST
            or batch_chars + char_count > _MAX_CHARS_PER_REQUEST
        ):
            batches.append(current)
            current = []
            batch_sentences = 0
            batch_chars = 0
        current.append(chapter)
        batch_sentences += sentence_count
        batch_chars += char_count
    if current:
        batches.append(current)

    candidate = None if work_id else similar_edition(chapters)
    status_payload: dict = {}
    for batch in batches:
        status_payload = register(
            book_id,
            book_name,
            batch,
            total=len(chapters),
            source_novel_id=_novel_id(target),
            origin=origin,
            work_id=work_id,
        )
    status_payload["similar"] = candidate
    status_payload["file"] = str(target)
    status_payload["imported"] = True
    status_payload["reused"] = False
    status_payload["matched"] = False
    return status_payload


_STATS_LOCK = threading.RLock()
_STATS_CACHE: dict[tuple[str, str], tuple[tuple[str, str], dict]] = {}


def variant_stats(book_id: str, variant: str, meta: dict | None = None, entry: dict | None = None) -> dict:
    """一个音色版本的章级状态汇总（带缓存：只有版本/书更新后才重算）。"""
    meta = meta if meta is not None else (_read_book(book_id) or {})
    entry = entry if entry is not None else variant_entry(book_id, variant)
    sig = (
        str(entry.get("revision") or ""),
        str(entry.get("chunk_sentences") or ""),
        str(meta.get("updated_at") or ""),
    )
    cache_key = (book_id, variant)
    with _STATS_LOCK:
        cached = _STATS_CACHE.get(cache_key)
        if cached and cached[0] == sig:
            return cached[1]
    view = _with_chunk_sentences(meta, entry)
    rows: list[dict] = []
    published_ranges={}
    # Cold inventory used to open two SQLite connections for each published
    # virtual chunk. Process bounded chapter batches, validate only actual
    # matching candidates in metadata-only SQL groups, and retain one summary.
    pending=[];virtual=[]
    def flush():
        if not pending:return
        checked=dict(zip(map(id,virtual),pool_corpus.valid_many(virtual)))
        for i,ch,summary,candidates in pending:
            rows.append(_chapter_status(book_id,variant,view,i,ch,published_ranges,
                                        (summary,_checked_chunks(candidates,checked))))
        pending.clear();virtual.clear()
    for raw_index in sorted(meta.get("chapters") or {}, key=lambda x: int(x)):
        meta_chapter = meta["chapters"][raw_index]
        try:
            index = int(meta_chapter.get("index", raw_index))
        except (TypeError, ValueError):
            continue
        summary=_read_summary(book_id,variant,index) if variant else None
        candidates=_chunk_candidates(meta_chapter,summary)
        pending.append((index,meta_chapter,summary,candidates))
        virtual.extend(item for _,item,_,_ in candidates if pool_corpus.is_virtual(item))
        if len(pending)>=128 or len(virtual)>=512:flush()
    flush()
    stats = {
        "chapters": rows,
        "published_ranges": published_ranges,
        "total_chapters": len(rows),
        "done_chapters": sum(1 for row in rows if row["ready"]),
        "chunks_done": sum(row["chunks_done"] for row in rows),
        "chunks_total": sum(row["chunks_total"] for row in rows),
        "bytes": sum(row["bytes"] for row in rows),
        "duration_ms": sum(row["duration_ms"] for row in rows),
        "chunk_sentences": int(view.get("__chunk_sentences") or _chunk_sentences_default()),
    }
    with _STATS_LOCK:
        _STATS_CACHE[cache_key] = (sig, stats)
    return stats


def list_variants(book_id: str, meta: dict | None = None, data: dict | None = None) -> list[dict]:
    """这本书所有音色版本（页面用来"换一套音色试听/下载"）。"""
    data = data if data is not None else _load_voices(book_id)
    entries: dict[str, dict] = data.get("voices") or {}
    if not entries:
        return []
    meta = meta if meta is not None else (_read_book(book_id) or {})
    default = str(data.get("default") or "")
    out: list[dict] = []
    for variant, entry in entries.items():
        stats = variant_stats(book_id, variant, meta, entry)
        out.append(
            {
                "variant_id": variant,
                "voice_id": entry.get("voice_id", ""),
                "voice_name": entry.get("voice_name", ""),
                "speed": float(entry.get("speed") or 1.0),
                "engine": entry.get("engine", ""),
                "chunk_sentences": stats["chunk_sentences"],
                "created_at": entry.get("created_at", ""),
                "updated_at": entry.get("updated_at", ""),
                "storage": entry.get("storage", ""),
                "dir": str(_variant_dir(book_id, variant)) if locate(book_id) else "",
                "total_chapters": stats["total_chapters"],
                "done_chapters": stats["done_chapters"],
                "chunks_done": stats["chunks_done"],
                "chunks_total": stats["chunks_total"],
                "bytes": stats["bytes"],
                "duration_ms": stats["duration_ms"],
                "ready": stats["total_chapters"] > 0
                and stats["done_chapters"] >= stats["total_chapters"],
                "default": variant == default,
            }
        )
    out.sort(key=lambda item: str(item.get("updated_at") or ""), reverse=True)
    return out


# --------------------------------------------------------------------------- #
# 按 md5 关联语料：电子书 md5 → 章节 × 音色；章节 md5；句子 md5 匹配
# --------------------------------------------------------------------------- #
def _normalize_md5(value: str, field: str = "md5") -> str:
    value = (value or "").strip().lower()
    if not identity.is_md5(value):
        raise ValueError(f"{field} 必须是 32 位十六进制 md5")
    return value


def _book_hits_by_md5(value: str) -> list[tuple[str, dict, str]]:
    """返回 [(book_id, meta, matched_field)]，跨所有已登记的书。"""
    hits: list[tuple[str, dict, str]] = []
    for book_id in list((_load_index().get("books") or {})):
        meta = _read_book(book_id)
        if not meta:
            continue
        meta = _ensure_identity(book_id, meta)
        if meta.get("md5") == value:
            matched = "book_md5"
        elif meta.get("file_md5") == value:
            matched = "file_md5"
        elif meta.get("text_md5") == value:
            matched = "text_md5"
        else:
            continue
        hits.append((book_id, meta, matched))
    return hits


def _variant_chapter_maps(
    book_id: str, meta: dict, variants: list[dict]
) -> dict[str, dict[int, dict]]:
    data = _load_voices(book_id)
    out: dict[str, dict[int, dict]] = {}
    for variant in variants:
        vid = variant["variant_id"]
        entry = (data.get("voices") or {}).get(vid) or {}
        stats = variant_stats(book_id, vid, meta, entry)
        out[vid] = {int(row["index"]): row for row in stats["chapters"]}
    return out


def _voice_cell(
    book_id: str,
    variant: dict,
    chapter_index: int,
    row: dict,
    md5: str,
) -> dict:
    vid = variant["variant_id"]
    base = f"/api/v1/reader/books/{book_id}/chapters/{chapter_index}"
    return {
        "book_id": book_id,
        "variant_id": vid,
        "voice_id": variant.get("voice_id", ""),
        "voice_name": variant.get("voice_name", ""),
        "speed": float(variant.get("speed") or 1.0),
        "ready": bool(row.get("ready")),
        "chunks_done": int(row.get("chunks_done") or 0),
        "chunks_total": int(row.get("chunks_total") or 0),
        "duration_ms": int(row.get("duration_ms") or 0),
        "bytes": int(row.get("bytes") or 0),
        "audio_url": base + "/chunks/{chunk}/audio?voice=" + vid,
        "manifest_url": base + "/chunks/{chunk}/manifest?voice=" + vid,
        "export_url": (
            f"/api/v1/reader/by-md5/{md5}/export?book_id={book_id}"
            f"&voice={vid}&chapters={chapter_index}"
        ),
    }


def lookup_book_by_md5(value: str, book_id: str | None = None) -> dict:
    """电子书 md5（或文件/文本 md5）→ 书信息 + 全部音色版本 + 章节×音色矩阵。"""
    value = _normalize_md5(value)
    hits = _book_hits_by_md5(value)
    if book_id:
        hits = [hit for hit in hits if hit[0] == book_id]
    if not hits:
        raise FileNotFoundError(f"没有匹配这个 md5 的电子书: {value}")

    book_rows: list[dict] = []
    meta_by_book: dict[str, dict] = {}
    variants_by_book: dict[str, list[dict]] = {}
    maps_by_book: dict[str, dict[str, dict[int, dict]]] = {}
    for bid, meta, _matched in hits:
        variants = list_variants(bid, meta)
        meta_by_book[bid] = meta
        variants_by_book[bid] = variants
        maps_by_book[bid] = _variant_chapter_maps(bid, meta, variants)
        total_bytes = sum(int(v.get("bytes") or 0) for v in variants)
        book_rows.append(
            {
                "book_id": bid,
                "name": meta.get("name", ""),
                "md5": meta.get("md5", ""),
                "file_md5": meta.get("file_md5", ""),
                "text_md5": meta.get("text_md5", ""),
                "total_chapters": len(meta.get("chapters") or {}),
                "variants": len(variants),
                "bytes": total_bytes,
                "duration_ms": sum(int(v.get("duration_ms") or 0) for v in variants),
                "updated_at": meta.get("updated_at", ""),
                "storage_dir": str(locate(bid) or ""),
            }
        )
    # 命中多本书时，把数据量最大的那本当主书（章节顺序与文本一致）
    book_rows.sort(key=lambda row: (row["bytes"], row["updated_at"]), reverse=True)
    primary_id = book_rows[0]["book_id"]
    primary_meta = meta_by_book[primary_id]

    voices: list[dict] = []
    voice_index: dict[str, int] = {}
    for book_row in book_rows:
        bid = book_row["book_id"]
        for variant in variants_by_book[bid]:
            row = {
                **variant,
                "book_id": bid,
                "download_url": (
                    f"/api/v1/reader/by-md5/{value}/export"
                    f"?book_id={bid}&voice={variant['variant_id']}"
                ),
            }
            existing_pos = voice_index.get(str(variant["variant_id"]))
            if existing_pos is None:
                voice_index[str(variant["variant_id"])] = len(voices)
                voices.append(row)
            elif (
                int(row.get("bytes") or 0),
                int(row.get("duration_ms") or 0),
            ) > (
                int(voices[existing_pos].get("bytes") or 0),
                int(voices[existing_pos].get("duration_ms") or 0),
            ):
                voices[existing_pos] = row

    chapters: list[dict] = []
    for raw_index in sorted(primary_meta.get("chapters") or {}, key=lambda x: int(x)):
        meta_chapter = primary_meta["chapters"][raw_index]
        try:
            index = int(meta_chapter.get("index", raw_index))
        except (TypeError, ValueError):
            continue
        cells_by_variant: dict[str, dict] = {}
        for book_row in book_rows:
            bid = book_row["book_id"]
            for variant in variants_by_book[bid]:
                row = maps_by_book[bid][variant["variant_id"]].get(index)
                if not row or int(row.get("chunks_done") or 0) <= 0:
                    continue  # 这一章这套音色还没有音频
                cell = _voice_cell(bid, variant, index, row, value)
                vid = str(variant["variant_id"])
                prev = cells_by_variant.get(vid)
                if prev is None or (
                    int(cell.get("chunks_done") or 0),
                    int(cell.get("bytes") or 0),
                ) > (
                    int(prev.get("chunks_done") or 0),
                    int(prev.get("bytes") or 0),
                ):
                    cells_by_variant[vid] = cell
        cells = list(cells_by_variant.values())
        chapters.append(
            {
                "index": index,
                "title": meta_chapter.get("title", ""),
                "md5": meta_chapter.get("md5", ""),
                "chars": int(meta_chapter.get("chars", 0)),
                "sentences": len(meta_chapter.get("sentences") or []),
                "voices": cells,
            }
        )

    return {
        "query": {
            "md5": value,
            "book_id": book_id or "",
            "matched_by": sorted({hit[2] for hit in hits}),
        },
        "book": book_rows[0],
        "books": book_rows,
        "voices": voices,
        "chapters": chapters,
        "total_chapters": len(chapters),
    }


def lookup_chapter_by_md5(value: str, book_id: str | None = None) -> dict:
    """章节 md5 → 所有含这一章的书 / 音色版本（书 md5 不同也能命中同一章）。"""
    value = _normalize_md5(value, "chapter_md5")
    hits: list[dict] = []
    for bid in list((_load_index().get("books") or {})):
        if book_id and bid != book_id:
            continue
        meta = _read_book(bid)
        if not meta:
            continue
        meta = _ensure_identity(bid, meta)
        chapters = meta.get("chapters") or {}
        for raw_index, meta_chapter in chapters.items():
            if not isinstance(meta_chapter, dict) or meta_chapter.get("md5") != value:
                continue
            try:
                index = int(meta_chapter.get("index", raw_index))
            except (TypeError, ValueError):
                index = int(raw_index)
            variants = list_variants(bid, meta)
            maps = _variant_chapter_maps(bid, meta, variants)
            cells: list[dict] = []
            for variant in variants:
                row = maps[variant["variant_id"]].get(index)
                if not row or int(row.get("chunks_done") or 0) <= 0:
                    continue
                cells.append(_voice_cell(bid, variant, index, row, value))
            hits.append(
                {
                    "book_id": bid,
                    "name": meta.get("name", ""),
                    "book_md5": meta.get("md5", ""),
                    "file_md5": meta.get("file_md5", ""),
                    "text_md5": meta.get("text_md5", ""),
                    "chapter_index": index,
                    "title": meta_chapter.get("title", ""),
                    "md5": value,
                    "chars": int(meta_chapter.get("chars", 0)),
                    "sentences": len(meta_chapter.get("sentences") or []),
                    "voices": cells,
                }
            )
    if not hits:
        raise FileNotFoundError(f"没有匹配这个 md5 的章节: {value}")
    hits.sort(key=lambda item: len(item["voices"]), reverse=True)
    return {"query": {"md5": value, "book_id": book_id or ""}, "hits": hits, "count": len(hits)}


def _book_chapter_md5_index() -> dict[str, list[tuple[str, int]]]:
    """全局 章节 md5 → [(book_id, chapter_index)]（消费端一次传很多章节 md5 时用）。"""
    index: dict[str, list[tuple[str, int]]] = {}
    for bid in list((_load_index().get("books") or {})):
        meta = _read_book(bid)
        if not meta:
            continue
        meta = _ensure_identity(bid, meta)
        for raw_index, meta_chapter in (meta.get("chapters") or {}).items():
            if not isinstance(meta_chapter, dict):
                continue
            md5 = str(meta_chapter.get("md5") or "")
            if not md5:
                continue
            try:
                chapter_index = int(meta_chapter.get("index", raw_index))
            except (TypeError, ValueError):
                try:
                    chapter_index = int(raw_index)
                except (TypeError, ValueError):
                    continue
            index.setdefault(md5, []).append((bid, chapter_index))
    return index


def lookup_chapters_by_md5s(values: list[str], book_id: str | None = None) -> dict:
    """批量章节 md5 查询：一次返回每个章节 md5 命中的书/章/音色。

    与逐个调 `lookup_chapter_by_md5` 等价，但只遍历一遍全局索引，
    消费端（书库 / 阅读器）拿自己的章节 md5 列表就能一次问完。
    """
    wanted: list[str] = []
    seen: set[str] = set()
    for raw in values or []:
        md5 = _normalize_md5(raw, "chapter_md5")
        if md5 not in seen:
            seen.add(md5)
            wanted.append(md5)
    if not wanted:
        raise ValueError("md5s 不能为空")
    if len(wanted) > 2000:
        raise ValueError("单次最多查询 2000 个章节 md5")

    index = _book_chapter_md5_index()
    wanted_set = set(wanted)
    grouped: dict[str, set[int]] = {}
    for md5 in wanted:
        for bid, chapter_index in index.get(md5, []):
            if book_id and bid != book_id:
                continue
            grouped.setdefault(bid, set()).add(chapter_index)

    hits_by_md5: dict[str, list[dict]] = {}
    for bid, indexes in grouped.items():
        meta = _read_book(bid)
        if not meta:
            continue
        meta = _ensure_identity(bid, meta)
        variants = list_variants(bid, meta)
        maps = _variant_chapter_maps(bid, meta, variants) if variants else {}
        for raw_index, meta_chapter in (meta.get("chapters") or {}).items():
            if not isinstance(meta_chapter, dict):
                continue
            hit_md5 = str(meta_chapter.get("md5") or "")
            if hit_md5 not in wanted_set:
                continue
            try:
                chapter_index = int(meta_chapter.get("index", raw_index))
            except (TypeError, ValueError):
                continue
            if chapter_index not in indexes:
                continue
            cells: list[dict] = []
            for variant in variants:
                row = maps[variant["variant_id"]].get(chapter_index)
                if not row or int(row.get("chunks_done") or 0) <= 0:
                    continue
                cells.append(_voice_cell(bid, variant, chapter_index, row, hit_md5))
            hits_by_md5.setdefault(hit_md5, []).append(
                {
                    "book_id": bid,
                    "name": meta.get("name", ""),
                    "book_md5": meta.get("md5", ""),
                    "file_md5": meta.get("file_md5", ""),
                    "text_md5": meta.get("text_md5", ""),
                    "chapter_index": chapter_index,
                    "title": meta_chapter.get("title", ""),
                    "md5": hit_md5,
                    "chars": int(meta_chapter.get("chars", 0)),
                    "sentences": len(meta_chapter.get("sentences") or []),
                    "voices": cells,
                }
            )
    all_hits = [row for md5 in wanted for row in hits_by_md5.get(md5, [])]
    all_hits.sort(key=lambda item: len(item["voices"]), reverse=True)
    return {
        "query": {"md5s": wanted, "book_id": book_id or ""},
        "requested": len(wanted),
        "matched": len(hits_by_md5),
        "count": len(all_hits),
        "hits": all_hits,
        "by_md5": hits_by_md5,
        "missing": [md5 for md5 in wanted if md5 not in hits_by_md5],
    }


def chapters_for_chapter_md5s(book_id: str, values: list[str]) -> dict:
    """把章节 md5 列表收敛成这本书的章节下标（合成任务按 md5 选章时用）。"""
    book_id = validate_id(book_id)
    meta = _read_book(book_id)
    if meta is None:
        raise FileNotFoundError(f"未登记的书: {book_id}")
    meta = _ensure_identity(book_id, meta)
    wanted: list[str] = []
    seen: set[str] = set()
    for raw in values or []:
        md5 = _normalize_md5(raw, "chapter_md5")
        if md5 not in seen:
            seen.add(md5)
            wanted.append(md5)
    if not wanted:
        raise ValueError("chapter_md5s 不能为空")
    by_md5: dict[str, int] = {}
    for raw_index, meta_chapter in (meta.get("chapters") or {}).items():
        if not isinstance(meta_chapter, dict):
            continue
        md5 = str(meta_chapter.get("md5") or "")
        if md5 not in seen or md5 in by_md5:
            continue
        try:
            by_md5[md5] = int(meta_chapter.get("index", raw_index))
        except (TypeError, ValueError):
            continue
    chapters = sorted(by_md5.values())
    return {
        "chapters": chapters,
        "by_md5": by_md5,
        "missing": [md5 for md5 in wanted if md5 not in by_md5],
    }


_SENTENCE_INDEX_LOCK = threading.RLock()
_SENTENCE_INDEX_CACHE: dict[tuple[str, str, int], tuple[tuple[str, int], dict[str, dict]]] = {}


def _chapter_sentence_index(book_id: str, meta: dict, variant: str, chapter: int) -> dict[str, dict]:
    """一章内 句子 md5 → 所在块/时间轴（块 manifest 是唯一事实来源）。"""
    meta_chapter = (meta.get("chapters") or {}).get(str(chapter))
    if not meta_chapter:
        return {}
    summary = _read_summary(book_id, variant, chapter)
    if not summary:
        return {}
    sig = (str(summary.get("updated_at") or ""), len(summary.get("chunks") or {}))
    cache_key = (book_id, variant, chapter)
    with _SENTENCE_INDEX_LOCK:
        cached = _SENTENCE_INDEX_CACHE.get(cache_key)
        if cached and cached[0] == sig:
            return cached[1]
    out: dict[str, dict] = {}
    for chunk in sorted(_valid_chunks(meta_chapter, summary)):
        fp = chunk_manifest_path(book_id, variant, chapter, chunk)
        try:
            manifest = json.loads(fp.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if not isinstance(manifest, dict):
            continue
        sentences = meta_chapter.get("sentences") or []
        try:
            segment_version = int(manifest.get("segment_version") or 1)
        except (TypeError, ValueError):
            segment_version = 1
        for seg in manifest.get("segments") or []:
            if not isinstance(seg, dict):
                continue
            text = seg.get("sentence_text") or _raw_sentence_at(
                sentences, seg.get("index"), str(seg.get("text") or "")
            )
            md5 = identity.sentence_md5(text)
            part_level = segment_version >= 2 or seg.get("part_index") is not None
            if md5 in out:
                if part_level:
                    entry = out[md5]
                    same_part_group = (
                        entry.get("chunk") == chunk
                        and int(entry.get("index", -1)) == int(seg.get("index", -2))
                    )
                    if same_part_group:
                        entry["duration_ms"] = max(
                            0,
                            int(seg.get("start_ms", 0))
                            + int(seg.get("duration_ms", 0))
                            - int(entry.get("start_ms", 0)),
                        )
                        entry["n_text"] = f"{entry.get('n_text', '')}{seg.get('text') or ''}"
                continue
            out[md5] = {
                "md5": md5,
                "text": text,
                "n_text": str(seg.get("n_text") or seg.get("text") or ""),
                "chapter": chapter,
                "chunk": chunk,
                "index": int(seg.get("index", 0)),
                "start_ms": int(seg.get("start_ms", 0)),
                "duration_ms": int(seg.get("duration_ms", 0)),
                "audio_url": (
                    f"/api/v1/reader/books/{book_id}/chapters/{chapter}"
                    f"/chunks/{chunk}/audio?voice={variant}"
                ),
                "manifest_url": (
                    f"/api/v1/reader/books/{book_id}/chapters/{chapter}"
                    f"/chunks/{chunk}/manifest?voice={variant}"
                ),
            }
    with _SENTENCE_INDEX_LOCK:
        _SENTENCE_INDEX_CACHE[cache_key] = (sig, out)
    return out


def match_sentences(
    book_id: str,
    voice: str | None = None,
    texts: list[str] | None = None,
    md5s: list[str] | None = None,
    chapters: list[int] | None = None,
) -> dict:
    """按句子 md5 在指定的音色版本里找已有音频（chunk 边界不同也能对上）。"""
    book_id = validate_id(book_id)
    meta = _read_book(book_id)
    if meta is None:
        raise FileNotFoundError(f"未登记的书: {book_id}")
    meta = _ensure_identity(book_id, meta)
    data = _load_voices(book_id)
    selected = resolve_variant(book_id, voice, data)
    if not selected:
        raise FileNotFoundError("这本书还没有任何音色版本的朗读数据")
    entry = (data.get("voices") or {}).get(selected) or {}

    wanted: list[dict] = []
    seen: set[str] = set()
    for text in texts or []:
        text = str(text or "")
        md5 = identity.sentence_md5(text)
        if md5 in seen:
            continue
        seen.add(md5)
        wanted.append({"md5": md5, "text": text})
    for raw in md5s or []:
        md5 = _normalize_md5(raw, "sentence_md5")
        if md5 in seen:
            continue
        seen.add(md5)
        wanted.append({"md5": md5, "text": ""})
    if not wanted:
        raise ValueError("sentences / md5s 至少给一个")

    meta_chapters = meta.get("chapters") or {}
    if chapters:
        targets = sorted({int(i) for i in chapters if str(int(i)) in meta_chapters})
    else:
        targets = sorted(int(i) for i in meta_chapters)
    remaining = {item["md5"] for item in wanted}
    found: dict[str, dict] = {}
    scanned = 0
    for chapter in targets:
        if not remaining:
            break
        scanned += 1
        index = _chapter_sentence_index(book_id, meta, selected, chapter)
        for md5 in list(remaining):
            hit = index.get(md5)
            if hit:
                found[md5] = hit
                remaining.discard(md5)

    hits = [found[item["md5"]] for item in wanted if item["md5"] in found]
    missing = [item for item in wanted if item["md5"] not in found]
    return {
        "book_id": book_id,
        "book_md5": meta.get("md5", ""),
        "variant": {
            "variant_id": selected,
            "voice_id": entry.get("voice_id", ""),
            "voice_name": entry.get("voice_name", ""),
            "speed": float(entry.get("speed") or 1.0),
        },
        "requested": len(wanted),
        "matched": len(hits),
        "scanned_chapters": scanned,
        "hits": hits,
        "missing": missing,
    }


def chapter_sentence_md5s(
    book_id: str, chapter: int, variant: str | None = None
) -> list[dict]:
    """一章内逐句 md5 + 所在块/时间轴（消费端拿自己的分句结果直接比对）。"""
    book_id = validate_id(book_id)
    meta = _read_book(book_id)
    if meta is None:
        raise FileNotFoundError(f"未登记的书: {book_id}")
    meta = _ensure_identity(book_id, meta)
    if str(chapter) not in (meta.get("chapters") or {}):
        raise FileNotFoundError(f"没有第 {chapter} 章")
    data = _load_voices(book_id)
    selected = resolve_variant(book_id, variant, data)
    if not selected:
        raise FileNotFoundError("这本书还没有任何音色版本的朗读数据")
    return list(_chapter_sentence_index(book_id, meta, selected, chapter).values())


def chapter_catalog(book_id: str) -> dict | None:
    """Pinned text directory only, independent of all voice/corpus state.

    The existing book.json registration is the immutable TTS sentence layout
    derived from canonical SQL (or an old compatible registered book).
    A cold read parses that one snapshot; no sentence iteration, re-splitting,
    legacy identity migration, manifest/checkpoint or audio inspection.
    """
    book_id = validate_id(book_id)
    meta = _read_book(book_id)
    if meta is None:
        return None
    if meta.get("canonical_ref"):
        _validate_canonical_snapshot_header(meta)
    chapters = meta.get("chapters") or {}
    rows = []
    for raw_index in sorted(chapters, key=int):
        item = chapters[raw_index]
        try:
            index = int(item.get("index", raw_index))
        except (TypeError, ValueError):
            continue
        # Keep these fields identical to _chapter_status. len(list) is O(1),
        # and chars/md5 are stored metadata, not recomputed from every sentence.
        rows.append({"index": index, "title": item.get("title", ""),
                     "chars": int(item.get("chars", 0)),
                     "sentences": _chapter_sentence_count(item),
                     "md5": item.get("md5", "")})
    return {
        "book_id": book_id, "tts_book_id": _md5_book_id(meta),
        "name": meta.get("name", ""), "book_md5": meta.get("md5", ""),
        "md5": meta.get("md5", ""), "work_id": _work_id(meta),
        "canonical_ref": meta.get("canonical_ref"),
        "canonical_revision": meta.get("canonical_revision"),
        "id_version":meta.get("id_version"),"retired":bool(meta.get("retired")),
        "total": int(meta.get("total") or len(rows)), "total_chapters": len(rows),
        "chapters": rows, "directory_only": True,
    }


def status(book_id: str, variant: str | None = None, *, include_checkpoints: bool=False,
           profile_id: str | None=None) -> dict | None:
    book_id = validate_id(book_id)
    meta = _read_book(book_id)
    if meta is None:
        return None
    meta = _ensure_identity(book_id, meta)
    directory = locate(book_id)
    data = _load_voices(book_id)
    variants = list_variants(book_id, meta, data)
    try:
        selected = resolve_variant(book_id, variant, data)
    except ValueError:
        # 版本不存在时按"还没有这个音色"处理，页面会退回默认版本
        selected = "" if include_checkpoints and variant else resolve_variant(book_id,None,data)
    entry = (data.get("voices") or {}).get(selected) or {}
    # selected 为空（刚登记、还没生成）也照常算 rows：页面靠它判断"哪些章已登记"。
    stats = variant_stats(book_id, selected, meta, entry)
    rows = stats["chapters"]
    job=job_state(book_id, selected) if selected else None
    coverage_info={}
    if include_checkpoints and not meta.get("retired"):
        profile=audio.resolve_profile(profile_id=profile_id) if profile_id else reader_profile()
        scope=(_variant_dir(book_id,selected)/"partial") if selected else None
        rows=chapter_coverage.augment(rows,meta,entry,job,scope,profile,stats["chunk_sentences"],
                                      stats["published_ranges"],_hash_sentences)
        coverage_info=dict(coverage_variant_id=selected or str(variant or ""),
                           coverage_profile=str(profile.get("id") or ""))
    return {
        "book_id": book_id,"retired":bool(meta.get("retired")),
        "tts_book_id": _md5_book_id(meta),
        "book_md5": meta.get("md5", ""),
        "work_id": _work_id(meta),
        "canonical_ref": meta.get("canonical_ref"),
        "canonical_revision": meta.get("canonical_revision"),
        "id_version": meta.get("id_version"),
        "book_id_contract": meta.get("book_id_contract"),
        "name": meta.get("name", ""),
        "md5": meta.get("md5", ""),
        "file_md5": meta.get("file_md5", ""),
        "text_md5": meta.get("text_md5", ""),
        "md5_version": int(meta.get("md5_version") or 0),
        "total": int(meta.get("total") or len(rows)),
        "storage_dir": str(directory) if directory else "",
        "variant_dir": str(_variant_dir(book_id, selected)) if (directory and selected) else "",
        "source": meta.get("source"),
        "chunk_sentences": stats["chunk_sentences"],
        "variant_id": selected,
        "default_variant": str(data.get("default") or ""),
        "voice_id": entry.get("voice_id", "") or meta.get("voice_id", ""),
        "voice_name": entry.get("voice_name", "") or meta.get("voice_name", ""),
        "speed": float(entry.get("speed") or meta.get("speed") or 1.0),
        "voices": variants,
        "chapters": rows,
        "total_chapters": len(rows),
        "done_chapters": sum(1 for row in rows if row["ready"]),
        "bytes": stats["bytes"],
        "duration_ms": stats["duration_ms"],
        "job": job,
        **coverage_info,
        "active_job": _active_job(book_id),
        "updated_at": meta.get("updated_at", ""),
    }


def chapter_detail(book_id: str, chapter: int, variant: str | None = None) -> dict:
    book_id = validate_id(book_id)
    meta = _read_book(book_id)
    if meta is None:
        raise FileNotFoundError(f"未登记的书: {book_id}")
    meta = _ensure_identity(book_id, meta)
    meta_chapter = (meta.get("chapters") or {}).get(str(chapter))
    if meta_chapter is None:
        raise FileNotFoundError(f"没有第 {chapter} 章")
    data = _load_voices(book_id)
    try:
        selected = resolve_variant(book_id, variant, data)
    except ValueError:
        selected = resolve_variant(book_id, None, data)
    entry = (data.get("voices") or {}).get(selected) or {}
    chunk_sentences = _entry_chunk_sentences(entry, meta)
    sentences = meta_chapter.get("sentences") or []
    total = _chunk_count(_chapter_sentence_count(meta_chapter), chunk_sentences)
    valid = _valid_chunks(meta_chapter, _read_summary(book_id, selected, chapter)) if selected else {}
    chunks = []
    for chunk in range(total):
        first = chunk * chunk_sentences
        count = min(chunk_sentences, _chapter_sentence_count(meta_chapter) - first)
        item = valid.get(chunk)
        chunks.append(
            {
                "index": chunk,
                "first": first,
                "count": count,
                "ready": item is not None,
                "duration_ms": item["duration_ms"] if item else 0,
                "bytes": item["bytes"] if item else 0,
                **({"storage_kind": pool_corpus.KIND, "format": item.get("format", "opus")}
                   if item and item.get("storage_kind") == pool_corpus.KIND else {}),
            }
        )
    return {
        "book_id": book_id,
        "chapter": chapter,
        "title": meta_chapter.get("title", ""),
        "md5": meta_chapter.get("md5", ""),
        "variant_id": selected,
        "voice_id": entry.get("voice_id", ""),
        "voice_name": entry.get("voice_name", ""),
        "speed": float(entry.get("speed") or 1.0),
        "sentences": _chapter_sentence_count(meta_chapter),
        "chunk_sentences": chunk_sentences,
        "chunks_total": total,
        "chunks_done": len([c for c in chunks if c["ready"]]),
        "ready": total > 0 and len([c for c in chunks if c["ready"]]) >= total,
        "chunks": chunks,
    }


def chapter_manifest(book_id: str, chapter: int, chunk: int, variant: str | None = None, fmt: str | None = None) -> dict:
    book_id = validate_id(book_id)
    meta = _read_book(book_id)
    if meta is None:
        raise FileNotFoundError(f"未登记的书: {book_id}")
    meta_chapter = (meta.get("chapters") or {}).get(str(chapter))
    if meta_chapter is None:
        raise FileNotFoundError(f"没有第 {chapter} 章")
    data = _load_voices(book_id)
    try:
        selected = resolve_variant(book_id, variant, data)
    except ValueError:
        selected = resolve_variant(book_id, None, data)
    summary = _read_summary(book_id, selected, chapter) if selected else None
    valid = _valid_chunks(meta_chapter, summary)
    if chunk not in valid:
        raise FileNotFoundError("该块尚未生成")
    fp = chunk_manifest_path(book_id, selected, chapter, chunk)
    try:
        data = json.loads(fp.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise FileNotFoundError("块索引损坏") from exc
    if not isinstance(data, dict):
        raise FileNotFoundError("块索引损坏")
    if pool_corpus.is_virtual(data):
        use_fmt = audio.normalize_format(fmt or "wav")
        bitrate = reader_bitrate_for(use_fmt)
        path, use_fmt = pool_corpus.materialize(data, use_fmt, bitrate)
        data = pool_corpus.public_manifest(data, path, use_fmt, bitrate)
    return _enrich_manifest(data, meta_chapter)


def chunk_audio_file(
    book_id: str, chapter: int, chunk: int, variant: str | None = None
) -> tuple[Path, str]:
    """返回 (音频路径, 格式)。格式按磁盘上实际存在的文件判断，兼容旧 .wav。"""
    book_id = validate_id(book_id)
    meta = _read_book(book_id)
    if meta is None:
        raise FileNotFoundError(f"未登记的书: {book_id}")
    meta_chapter = (meta.get("chapters") or {}).get(str(chapter))
    if meta_chapter is None:
        raise FileNotFoundError(f"没有第 {chapter} 章")
    data = _load_voices(book_id)
    try:
        selected = resolve_variant(book_id, variant, data)
    except ValueError:
        selected = resolve_variant(book_id, None, data)
    if not selected:
        raise FileNotFoundError("这本书还没有任何音色版本的朗读数据")
    if chunk not in _valid_chunks(meta_chapter, _read_summary(book_id, selected, chapter)):
        raise FileNotFoundError("该块尚未生成")
    found = find_chunk_audio(book_id, selected, chapter, chunk)
    if found is None:
        raise FileNotFoundError("该块的音频文件丢失")
    return found


def transcoded_audio_file(
    book_id: str, chapter: int, chunk: int, fmt: str, variant: str | None = None
) -> tuple[Path, str]:
    """按需转码一份给播不了的客户端（如 Safari 要 m4a）。

    结果缓存在 cache 目录里（按音色版本分目录），比源文件旧就重转；
    源文件是 opus 时转一遍约 1/150 实时。
    """
    fmt = audio.normalize_format(fmt)
    # Shared manifests materialize directly in the requested format. Do not
    # create both a WAV cache and another permanent transcode copy.
    selected = resolve_variant(book_id, variant)
    if selected:
        virtual = pool_corpus.read_manifest(chunk_manifest_path(book_id, selected, chapter, chunk))
        if pool_corpus.is_virtual(virtual):
            meta = _read_book(book_id) or {}
            meta_chapter = (meta.get("chapters") or {}).get(str(chapter))
            if not meta_chapter or chunk not in _valid_chunks(meta_chapter, _read_summary(book_id, selected, chapter)):
                raise FileNotFoundError("该共享语料块尚未生成")
            return pool_corpus.materialize(virtual, fmt, reader_bitrate_for(fmt))
    src, src_fmt = chunk_audio_file(book_id, chapter, chunk, variant)
    if fmt == src_fmt:
        return src, src_fmt
    selected = resolve_variant(book_id, variant)
    dst = _transcode_dir(book_id, selected) / f"{chapter:06d}-{chunk:03d}.{audio.FORMAT_EXT[fmt]}"
    try:
        fresh = dst.exists() and dst.stat().st_mtime >= src.stat().st_mtime
    except OSError:
        fresh = False
    if not fresh:
        audio.transcode_file(src, dst, fmt, reader_bitrate_for(fmt))
    return dst, fmt


def _transcode_dir(book_id: str, variant: str) -> Path:
    return paths.cache_dir() / "reader_transcode" / validate_id(book_id) / validate_variant(variant)


def _all_transcode_dirs(book_id: str) -> list[Path]:
    base = paths.cache_dir() / "reader_transcode" / validate_id(book_id)
    out: list[Path] = []
    if base.is_dir():
        out.append(base)  # 旧版缓存：缓存文件直接放在 book_id 下
        for child in base.iterdir():
            if child.is_dir():
                out.append(child)
    return out


# --------------------------------------------------------------------------- #
# 需求端下载：把一个音色版本打成自包含 zip
# --------------------------------------------------------------------------- #
def _safe_name(value: str, fallback: str = "novel") -> str:
    text = re.sub(r"[\\/:*?\"<>|\r\n\t]+", "_", str(value or "")).strip(" ._")
    return text[:60] or fallback


def _cleanup_old_exports(out_dir: Path, max_age_sec: float = 3600.0) -> None:
    """清掉上次没被取走的导出包（FileResponse 正常结束会自己删）。"""
    try:
        entries = list(out_dir.glob("*.zip"))
    except OSError:
        return
    deadline = time.time() - max_age_sec
    for path in entries:
        try:
            if path.stat().st_mtime < deadline:
                path.unlink(missing_ok=True)
        except OSError:
            continue


def _export_chapters(
    book_id: str,
    variant: str,
    meta: dict,
    indices: list[int],
    fmt: str | None,
    include_text: bool,
    pool_export_dir: Path | None = None,
) -> tuple[list[dict], list[tuple[Path | bytes, str, int]], dict]:
    """算出一章一章的导出清单，以及 (源文件, zip 内路径, 压缩方式) 列表。"""
    chapters: list[dict] = []
    files: list[tuple[Path | bytes, str, int]] = []
    totals = {"chapters": 0, "chunks": 0, "duration_ms": 0, "bytes": 0}
    for index in indices:
        meta_chapter = (meta.get("chapters") or {}).get(str(index))
        if not meta_chapter:
            continue
        summary = _read_summary(book_id, variant, index)
        valid = _valid_chunks(meta_chapter, summary)
        sentences = meta_chapter.get("sentences") or []
        chapter_row = {
            "index": index,
            "title": meta_chapter.get("title", ""),
            "md5": meta_chapter.get("md5", ""),
            "chars": int(meta_chapter.get("chars", 0)),
            "sentences": len(sentences),
            "ready": False,
            "duration_ms": 0,
            "bytes": 0,
            "chunks": [],
        }
        if include_text:
            chapter_row["text"] = "\n".join(sentences)
        for chunk in sorted(valid):
            item = valid[chunk]
            manifest_path = chunk_manifest_path(book_id, variant, index, chunk)
            virtual = pool_corpus.read_manifest(manifest_path)
            if pool_corpus.is_virtual(virtual):
                use_fmt = fmt or str(virtual.get("format") or "opus")
                virtual_bitrate = reader_bitrate_for(use_fmt) if fmt else int(virtual.get("bitrate") or reader_bitrate_for(use_fmt))
                audio_path, src_fmt = pool_corpus.materialize(
                    virtual, use_fmt, virtual_bitrate, dest_dir=pool_export_dir)
                src = audio_path
            else:
                found = find_chunk_audio(book_id, variant, index, chunk)
                if found is None:
                    continue
                src, src_fmt = found
                use_fmt = src_fmt
                audio_path = src
            if fmt and fmt != src_fmt:
                use_fmt = fmt
                audio_path = _transcode_dir(book_id, variant) / (
                    f"{index:06d}-{chunk:03d}.{audio.FORMAT_EXT[fmt]}"
                )
                try:
                    fresh = audio_path.exists() and audio_path.stat().st_mtime >= src.stat().st_mtime
                except OSError:
                    fresh = False
                if not fresh:
                    audio.transcode_file(src, audio_path, fmt, reader_bitrate_for(fmt))
            arc_audio = (
                f"chapters/{index:06d}-{chunk:03d}.{audio.FORMAT_EXT[use_fmt]}"
            )
            arc_manifest = f"chapters/{index:06d}-{chunk:03d}.json"
            files.append((audio_path, arc_audio, zipfile.ZIP_STORED))
            # 逐块 JSON 里有引擎片段时间轴（index/sentence_text 可回溯原句），消费者对齐/做字幕都靠它，始终导出。
            manifest_path = chunk_manifest_path(book_id, variant, index, chunk)
            try:
                raw_manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                raw_manifest = None
            if isinstance(raw_manifest, dict):
                if pool_corpus.is_virtual(raw_manifest):
                    raw_manifest = pool_corpus.public_manifest(raw_manifest, audio_path, use_fmt, virtual_bitrate)
                    if use_fmt in ("opus","mp3","m4a"):
                        raw_manifest["export_audio_materialization"] = "lossy_reencode"
                files.append(
                    (
                        json.dumps(
                            _enrich_manifest(raw_manifest, meta_chapter),
                            ensure_ascii=False,
                            indent=1,
                        ).encode("utf-8"),
                        arc_manifest,
                        zipfile.ZIP_DEFLATED,
                    )
                )
            chapter_row["chunks"].append(
                {
                    "index": chunk,
                    "md5": identity.chapter_md5(
                        sentences[item["first"] : item["first"] + item["count"]]
                    ),
                    "first": item["first"],
                    "count": item["count"],
                    "duration_ms": item["duration_ms"],
                    "bytes": audio_path.stat().st_size,
                    "format": use_fmt,
                    "file": arc_audio,
                    "manifest": arc_manifest,
                }
            )
            chapter_row["duration_ms"] += item["duration_ms"]
            chapter_row["bytes"] += audio_path.stat().st_size
        chapter_row["ready"] = bool(chapter_row["chunks"])
        totals["chapters"] += 1
        totals["chunks"] += len(chapter_row["chunks"])
        totals["duration_ms"] += chapter_row["duration_ms"]
        totals["bytes"] += chapter_row["bytes"]
        chapters.append(chapter_row)
    return chapters, files, totals


@_serialize_pool_audio_read
def export_zip(
    book_id: str,
    variant: str | None = None,
    chapters: list[int] | None = None,
    fmt: str | None = None,
    include_text: bool = True,
    chapter_md5s: list[str] | None = None,
) -> tuple[Path, str]:
    """按"音色版本 + 章节子集"导出 zip，返回 (zip 路径, 建议文件名)。

    目录结构（解压即是一份可被阅读器"读本地目录"直接打开的数据）：
        <书名>.readaloud/index.json          页面用的本地索引
        <书名>.readaloud/manifest.json       需求端用的完整清单（音色/时长/片段时间轴）
        <书名>.readaloud/book.json           书的正文 + 三级 md5（消费端可复算校验）
        <书名>.readaloud/README.txt
        <书名>.readaloud/chapters/000001-000.ogg
        <书名>.readaloud/chapters/000001-000.json
    """
    book_id = validate_id(book_id)
    meta = _read_book(book_id)
    if meta and meta.get("retired"):raise ValueError("historical corpus only; canonical text retired")
    if meta is None:
        raise FileNotFoundError(f"未登记的书: {book_id}")
    meta = _ensure_identity(book_id, meta)
    data = _load_voices(book_id)
    selected = resolve_variant(book_id, variant, data)
    if not selected:
        raise FileNotFoundError("这本书还没有任何音色版本的朗读数据")
    entry = (data.get("voices") or {}).get(selected) or {}
    fmt_norm = audio.normalize_format(fmt) if fmt else None

    meta_chapters = meta.get("chapters") or {}
    if chapter_md5s:
        wanted = {str(item or "").strip().lower() for item in chapter_md5s}
        indices = sorted(
            int(raw)
            for raw, item in meta_chapters.items()
            if isinstance(item, dict) and str(item.get("md5") or "").lower() in wanted
        )
    elif chapters:
        indices = sorted({int(i) for i in chapters if str(int(i)) in meta_chapters})
    else:
        indices = sorted(int(i) for i in meta_chapters)
    if not indices:
        raise ValueError("没有可导出的章节")

    stem = _safe_name(meta.get("name") or book_id)
    voice_part = _safe_name(entry.get("voice_name") or entry.get("voice_id") or "voice")
    speed = float(entry.get("speed") or 1.0)
    now = datetime.now()
    # 毫秒级后缀：同一秒内两个请求导出同一版本时不会撞同一个临时文件
    stamp = now.strftime("%Y%m%d-%H%M%S") + f"-{now.microsecond // 1000:03d}"
    filename = f"{stem}-{voice_part}-{speed:g}x-{len(indices)}章-{stamp}.zip"
    out_dir = paths.tmp_dir() / "exports"
    out_dir.mkdir(parents=True, exist_ok=True)
    _cleanup_old_exports(out_dir)
    path = out_dir / _safe_name(filename, "readaloud.zip")

    import tempfile
    # Referenced audio is disposable job-local output, not a second permanent corpus.
    pool_export_dir = tempfile.TemporaryDirectory(prefix="pool-export-", dir=out_dir)
    chapters_rows, files, totals = _export_chapters(
        book_id, selected, meta, indices, fmt_norm, include_text, Path(pool_export_dir.name)
    )
    if not any(row["chunks"] for row in chapters_rows):
        raise FileNotFoundError("这些章节还没有生成朗读数据")

    root = f"{stem}.readaloud"
    exported_at = now_iso()
    manifest = {
        "version": 2,
        "kind": "novel-tts.readaloud",
        "generator": "novel-tts",
        "exported_at": exported_at,
        "book": {
            "book_id": book_id,
            "name": meta.get("name", ""),
            "md5": meta.get("md5", ""),
            "file_md5": meta.get("file_md5", ""),
            "text_md5": meta.get("text_md5", ""),
            "md5_version": int(meta.get("md5_version") or 0),
            "total_chapters": len(meta_chapters),
        },
        "variant": {
            "variant_id": selected,
            "voice_id": entry.get("voice_id", ""),
            "voice_name": entry.get("voice_name", ""),
            "speed": speed,
            "engine": entry.get("engine", ""),
        },
        "audio": {
            "format": fmt_norm or reader_format(),
            "sample_rate": int(settings.sample_rate),
            "chunk_sentences": _entry_chunk_sentences(entry, meta),
            "bitrate": int(reader_bitrate_for(fmt_norm or reader_format())),
        },
        "text_included": bool(include_text),
        "chapters": chapters_rows,
        "totals": totals,
        "md5_scheme": {
            "sentence_md5": "md5(utf-8(sentence.strip()))",
            "chapter_md5": "md5(utf-8('\\n'.join(sentence.strip())))",
            "book_md5": "md5(utf-8('\\n\\n'.join(chapter_text)))",
            "text_md5": "md5(utf-8(normalize(full_text)))",
            "file_md5": "md5(source_file_bytes)",
        },
    }
    index = {
        "version": 1,
        "book_id": book_id,
        "name": meta.get("name", ""),
        "md5": meta.get("md5", ""),
        "book_md5": meta.get("md5", ""),
        "file_md5": meta.get("file_md5", ""),
        "text_md5": meta.get("text_md5", ""),
        "md5_version": int(meta.get("md5_version") or 0),
        "variant_id": selected,
        "voice_id": entry.get("voice_id", ""),
        "voice_name": entry.get("voice_name", ""),
        "speed": speed,
        "created_at": exported_at,
        "chapters": [
            {
                "index": row["index"],
                "title": row["title"],
                "md5": row["md5"],
                "duration_ms": row["duration_ms"],
                "bytes": row["bytes"],
                "chunks": [
                    {
                        "index": chunk["index"],
                        "first": chunk["first"],
                        "count": chunk["count"],
                        "duration_ms": chunk["duration_ms"],
                        "bytes": chunk["bytes"],
                        "file": chunk["file"],
                        "manifest": chunk["manifest"],
                    }
                    for chunk in row["chunks"]
                ],
            }
            for row in chapters_rows
        ],
    }
    readme = "\n".join(
        [
            f"《{meta.get('name', '')}》朗读数据",
            f"音色：{entry.get('voice_name') or entry.get('voice_id') or '未知'}（{speed:g}x）",
            f"版本：{selected}",
            f"电子书 md5：{meta.get('md5', '')}",
            f"文件 md5：{meta.get('file_md5', '') or '（浏览器导入，无源文件）'}",
            f"导出时间：{exported_at}",
            f"章节：{totals['chapters']} 章 / {totals['chunks']} 段",
            f"时长：{totals['duration_ms'] / 1000:.1f} 秒",
            f"体积：{totals['bytes'] / 1024 / 1024:.2f} MB",
            "",
            "manifest.json：完整清单（音色、逐块时长、片段时间轴）",
            "index.json   ：ebook-library 阅读器「读本地目录…」可直接使用",
            "book.json    ：正文 + 章节/句子 md5，可复算校验",
            "chapters/    ：块音频 + 逐块 JSON（segments 是引擎片段时间轴，可回溯原句）",
            "",
            "本文件由 novel-tts 生成，音频为 AI 合成。",
        ]
    )

    book_payload = {
        "version": 1,
        "id": book_id,
        "name": meta.get("name", ""),
        "md5": meta.get("md5", ""),
        "book_md5": meta.get("md5", ""),
        "file_md5": meta.get("file_md5", ""),
        "text_md5": meta.get("text_md5", ""),
        "md5_algo": meta.get("md5_algo", ""),
        "md5_version": int(meta.get("md5_version") or 0),
        "total": int(meta.get("total") or 0),
        "chunk_sentences": int(meta.get("chunk_sentences") or _chunk_sentences_default()),
        "created_at": meta.get("created_at", ""),
        "updated_at": meta.get("updated_at", ""),
        "chapters": {
            str(raw): {
                "index": int(item.get("index", raw)),
                "title": item.get("title", ""),
                "md5": item.get("md5", ""),
                "chars": int(item.get("chars", 0)),
                "sentences": item.get("sentences") or [],
            }
            for raw, item in meta_chapters.items()
            if isinstance(item, dict)
        },
    }

    with zipfile.ZipFile(path, "w", allowZip64=True) as zf:
        for src, arc, mode in files:
            if isinstance(src, (bytes, bytearray)):
                zf.writestr(f"{root}/{arc}", bytes(src), compress_type=mode)
                continue
            try:
                zf.write(src, f"{root}/{arc}", compress_type=mode)
            except OSError:
                continue
        zf.writestr(
            f"{root}/manifest.json",
            json.dumps(manifest, ensure_ascii=False, indent=1),
            compress_type=zipfile.ZIP_DEFLATED,
        )
        zf.writestr(
            f"{root}/index.json",
            json.dumps(index, ensure_ascii=False, indent=1),
            compress_type=zipfile.ZIP_DEFLATED,
        )
        zf.writestr(
            f"{root}/book.json",
            json.dumps(book_payload, ensure_ascii=False, indent=1),
            compress_type=zipfile.ZIP_DEFLATED,
        )
        zf.writestr(
            f"{root}/README.txt",
            readme,
            compress_type=zipfile.ZIP_DEFLATED,
        )
    pool_export_dir.cleanup()
    return path, filename


def ebook_download(book_id: str) -> dict:
    """下载服务端登记的电子书正文。

    优先返回源文件原始字节（保留编码与 ``file_md5``）；没有源文件时按
    ``book.json`` 里的章节 / 句子重建一份可被阅读器重新分章分句的 txt。
    重建文本使用「标题顶格 + 正文缩进」结构，保证重新解析后的章节 / 句子
    指纹与原书一致（``book_md5`` / ``chapter_md5`` 可用于对齐朗读语料）。
    """
    book_id = validate_id(book_id)
    if locate(book_id) is None:
        raise FileNotFoundError(f"未登记的书: {book_id}")
    canonical = _canonical_book_id(book_id)
    meta = _read_book(canonical)
    if meta and meta.get("retired"):raise ValueError("historical corpus only; canonical text retired")
    if meta is None:
        raise FileNotFoundError(f"未登记的书: {book_id}")
    meta = _ensure_identity(canonical, meta)
    name = str(meta.get("name") or "").strip() or canonical

    source = meta.get("source") if isinstance(meta.get("source"), dict) else {}
    source_path = Path(str(source.get("path") or ""))
    if source_path.name and source_path.is_file():
        try:
            raw = source_path.read_bytes()
        except OSError:
            raw = b""
        recorded_file = str(meta.get("file_md5") or "")
        source_matches = bool(raw and recorded_file
                              and hashlib.md5(raw).hexdigest()==recorded_file)
        if raw and not recorded_file:
            try:
                parsed=book_import.chapters_for_register(book_import.parse_book(decode_text_bytes(raw)))
                source_matches=(identity.book_md5({str(r["index"]):r for r in parsed})==meta.get("md5"))
            except (ValueError, TypeError):
                source_matches=False
        if source_matches:
            return {
                "book_id": canonical,
                "name": name,
                "md5": str(meta.get("md5") or ""),
                "file_md5": str(meta.get("file_md5") or ""),
                "text_md5": str(meta.get("text_md5") or ""),
                "source": "source",
                "filename": source_path.name,
                "data": raw,
            }

    chapters = meta.get("chapters") if isinstance(meta.get("chapters"), dict) else {}
    rows = []
    for raw_index, item in chapters.items():
        if not isinstance(item, dict):
            continue
        try:
            index = int(item.get("index", raw_index))
        except (TypeError, ValueError):
            try:
                index = int(raw_index)
            except (TypeError, ValueError):
                index = len(rows)
        rows.append((index, item))
    rows.sort(key=lambda pair: pair[0])
    if (rows and len(rows) == meta.get("total")
            and all(i == index and isinstance(item.get("source_text"), str)
                    for i, (index, item) in enumerate(rows))):
        text = "".join(item["source_text"] for _, item in rows)
        parsed = book_import.chapters_for_register(book_import.parse_book(text))
        if [r["sentences"] for r in parsed] == [item["sentences"] for _, item in rows]:
            return {
                "book_id": canonical, "name": name, "md5": meta.get("md5", ""),
                "file_md5": "", "text_md5": identity.text_md5(text), "source": "registered",
                "filename": f"{_safe_name(name, canonical)}.txt", "data": text.encode("utf-8"),
            }
    blocks: list[str] = []
    for _index, item in rows:
        title = str(item.get("title") or "").strip() or "正文"
        lines = [title]
        for sentence in item.get("sentences") or []:
            text = str(sentence or "").strip()
            if text:
                lines.append("\u3000" + text)
        blocks.append("\n".join(lines))
    if not blocks:
        raise ValueError("这本书没有可下载的正文")
    text = "\n\n".join(blocks) + "\n"
    return {
        "book_id": canonical,
        "name": name,
        "md5": str(meta.get("md5") or ""),
        "file_md5": "",
        "text_md5": "",
        "source": "reconstructed",
        "filename": f"{_safe_name(name, canonical)}.txt",
        "data": text.encode("utf-8"),
    }


@_serialize_book_registration
@_guard_pool_migration
def delete_variant(book_id: str, variant: str) -> None:
    """只删一个音色版本，不动其它版本、不动小说文件。"""
    book_id = validate_id(book_id)
    variant = validate_variant(variant)
    data = _load_voices(book_id)
    if variant not in (data.get("voices") or {}):
        raise FileNotFoundError(f"没有这个音色版本: {variant}")
    with _JOBS_LOCK:
        job = _JOBS.get(book_id)
        if job is not None and job.get("status") == "running" and job.get("variant_id") == variant:
            _stop_event(job).set()
    # 任务线程写完当前块才退出；没退出就删目录，它会把目录重新写回来。
    deadline = time.time() + 2.5
    while time.time() < deadline:
        with _JOBS_LOCK:
            job = _JOBS.get(book_id)
            if not job or job.get("status") != "running" or job.get("variant_id") != variant:
                break
        time.sleep(0.1)
    with _JOBS_LOCK:
        job = _JOBS.get(book_id)
        if job and job.get("status") == "running" and job.get("variant_id") == variant:
            raise RuntimeError("该音色版本正在生成，等当前段合成完再删除")
    removed_pool = pool_corpus.collect_manifests(_variant_dir(book_id, variant) / "chapters")
    shutil.rmtree(_variant_dir(book_id, variant), ignore_errors=True)
    pool_corpus.release_removed(removed_pool)
    shutil.rmtree(_transcode_dir(book_id, variant), ignore_errors=True)
    data = _load_voices(book_id)
    data.get("voices", {}).pop(variant, None)
    if str(data.get("default") or "") == variant:
        remaining = data.get("voices") or {}
        data["default"] = (
            max(remaining, key=lambda k: str(remaining[k].get("updated_at") or ""))
            if remaining
            else ""
        )
    _save_voices(book_id, data)
    with _SUMMARY_LOCK:
        for key in [k for k in _SUMMARY_CACHE if k[0] == book_id and k[1] == variant]:
            _SUMMARY_CACHE.pop(key, None)
    with _SENTENCE_INDEX_LOCK:
        for key in [k for k in _SENTENCE_INDEX_CACHE if k[0] == book_id and k[1] == variant]:
            _SENTENCE_INDEX_CACHE.pop(key, None)
    with _STATS_LOCK:
        _STATS_CACHE.pop((book_id, variant), None)


@_serialize_book_registration
@_guard_pool_migration
def delete_chapter(book_id: str, chapter: int, variant: str | None = None) -> None:
    book_id = validate_id(book_id)
    meta = _read_book(book_id)
    if meta is None:
        raise FileNotFoundError(f"未登记的书: {book_id}")
    if str(chapter) not in (meta.get("chapters") or {}):
        raise FileNotFoundError(f"没有第 {chapter} 章")
    data = _load_voices(book_id)
    selected = resolve_variant(book_id, variant, data)
    if not selected:
        raise FileNotFoundError("这本书还没有任何音色版本的朗读数据")
    entry = (data.get("voices") or {}).get(selected) or {}
    chunk_sentences = _entry_chunk_sentences(entry, meta)
    sentences = meta["chapters"][str(chapter)].get("sentences") or []
    removed_pool = pool_corpus.collect_manifests(_chapters_dir(book_id, selected), f"{chapter:06d}-*.json")
    for chunk in range(_chunk_count(len(sentences), chunk_sentences)):
        base = _chunk_base(book_id, selected, chapter, chunk)
        for path in base.parent.glob(f"{base.name}.*"):
            path.unlink(missing_ok=True)
    for path in _transcode_dir(book_id,selected).glob(f"{chapter:06d}-*"):
        path.unlink(missing_ok=True)
    chapter_summary_path(book_id, selected, chapter).unlink(missing_ok=True)
    pool_corpus.release_removed(removed_pool)
    with _SUMMARY_LOCK:
        _SUMMARY_CACHE.pop((book_id, selected, chapter), None)
    with _SENTENCE_INDEX_LOCK:
        _SENTENCE_INDEX_CACHE.pop((book_id, selected, chapter), None)
    _touch_variant(book_id, selected)


@_serialize_book_registration
@_guard_pool_migration
def delete_collected_book(book_id: str, digest: str) -> list[str]:
    """按列表的整书指纹删除所有别名，只处理合成库管理的文件。"""
    book_id = validate_id(book_id)
    meta = _read_book(book_id)
    if not meta or not re.fullmatch("[a-f0-9]{32}", digest) or meta.get("md5") != digest:
        raise RuntimeError("书籍已变化，请刷新后再删除")
    if (_batch_record() or {}).get("status") == "running":
        raise RuntimeError("请等待批量任务结束")
    base = paths.data_dir().resolve()
    novels = base / "novels"
    ids, files, retained = [], set(), set()
    for key in list(_load_index()["books"]):
        item = _read_book(key) or {}
        source = item.get("source") or {}
        src = Path(source.get("path") or "")
        if item.get("md5") != digest:
            if src.name:
                retained.add(src.resolve())
            continue
        location = locate(key)
        directory = location.resolve()
        if location.is_symlink() or location.absolute() != directory:
            raise ValueError("拒绝删除链接指向的合成目录")
        if directory.parent == novels and directory.name.endswith(".readaloud"):
            if (source.get("kind") == "shelf" and src.parent == novels
                    and src.suffix.lower() in _NOVEL_EXTS and src.is_file()
                    and src.resolve() == src and src.with_suffix(".readaloud") == directory
                    and hashlib.md5(src.read_bytes()).hexdigest() == item.get("file_md5")):
                files.add(src)
        elif directory.parent != base / "readaloud":
            raise ValueError("拒绝删除合成书库以外的目录")
        ids.append(key)
    with _JOBS_LOCK:
        if any((_JOBS.get(key) or {}).get("status") == "running" for key in ids):
            raise RuntimeError("请等待本书合成结束")
    for key in ids:
        delete_book(key, strict=True)
    for path in files - retained:
        path.unlink(missing_ok=True)
    return ids


@_serialize_book_registration
@_guard_pool_migration
def delete_book(book_id: str, *, strict: bool = False) -> None:
    book_id = validate_id(book_id)
    directory = locate(book_id)
    if directory is None:
        raise FileNotFoundError(f"未登记的书: {book_id}")
    resolved = directory.resolve()
    root = _root().resolve()
    safe = resolved.parent == root or resolved.name.endswith(".readaloud")
    if not safe:
        raise ValueError("拒绝删除非读音数据目录")
    with _JOBS_LOCK:
        job = _JOBS.get(book_id)
        if job and job.get("status") == "running":
            if strict:
                raise RuntimeError("请等待本书合成结束")
            _stop_event(job).set()
    # 任务在"当前块"合成完才会退出；没退出就先别删目录，否则线程会把目录写回来
    deadline = time.time() + 2.5
    while time.time() < deadline:
        with _JOBS_LOCK:
            job = _JOBS.get(book_id)
            if not job or job.get("status") != "running":
                break
        time.sleep(0.1)
    with _JOBS_LOCK:
        job = _JOBS.get(book_id)
        if job and job.get("status") == "running":
            raise RuntimeError("生成任务正在停止，等当前段合成完再清除")
    # 同一个语料目录可能被多个 book_id 作为别名共享（外部按规范 book_id 重复登记）。
    # 只有最后一个引用被删时才真正删除目录，避免误删另一条记录仍在用的语料。
    shared = False
    with _INDEX_LOCK:
        for other_id in list((_load_index().get("books") or {})):
            if other_id == book_id:
                continue
            other_dir = locate(other_id)
            try:
                if other_dir is not None and other_dir.resolve() == resolved:
                    shared = True
                    break
            except OSError:
                continue
    if not shared:
        removed_pool = pool_corpus.collect_manifests(resolved / "chapters")
        for folder in (resolved / "voices").glob("*/chapters"):
            removed_pool.extend(pool_corpus.collect_manifests(folder))
        shutil.rmtree(resolved, ignore_errors=not strict)
        pool_corpus.release_removed(removed_pool)
    shutil.rmtree(paths.cache_dir() / "reader_transcode" / book_id, ignore_errors=True)
    with _INDEX_LOCK:
        idx = _load_index()
        idx["books"].pop(book_id, None)
        _save_index()
    with _BOOK_LOCK:
        _BOOK_CACHE.pop(book_id, None)
    with _VOICES_LOCK:
        _VOICES_CACHE.pop(book_id, None)
    with _SUMMARY_LOCK:
        for key in [k for k in _SUMMARY_CACHE if k[0] == book_id]:
            _SUMMARY_CACHE.pop(key, None)
    with _SENTENCE_INDEX_LOCK:
        for key in [k for k in _SENTENCE_INDEX_CACHE if k[0] == book_id]:
            _SENTENCE_INDEX_CACHE.pop(key, None)
    with _STATS_LOCK:
        for key in [k for k in _STATS_CACHE if k[0] == book_id]:
            _STATS_CACHE.pop(key, None)
    with _JOBS_LOCK:
        _JOBS.pop(book_id, None)


# --------------------------------------------------------------------------- #
# 后台「语料管理」：电子书 → AI 音色版本 → 章节（只读汇总 + 多选删除）
# --------------------------------------------------------------------------- #
from . import corpus_inventory

def _corpus_state(book_id,variant,meta,entry,stats):
    if meta.get("retired"):return {} # Original part interpretation unavailable; stored refs retained separately.
    import sys
    return corpus_inventory.state(sys.modules[__name__],book_id,variant,meta,entry,stats)[0]

def _corpus_voice_summary(book_id: str, variant: str, entry: dict, meta: dict) -> dict:
    stats = variant_stats(book_id, variant, meta, entry)
    inventory=_corpus_state(book_id,variant,meta,entry,stats)
    return {
        "total_chars":sum(r["chars"] for r in stats["chapters"]),
        "covered_chars":sum(min(r["chars"],r["done_chars"]+inventory.get(r["index"],{}).get("checkpoint_chars",0)) for r in stats["chapters"]),
        "checkpoint_parts":sum(r["checkpoint_parts"] for r in inventory.values()),
        "checkpoint_soft":sum(r["checkpoint_soft"] for r in inventory.values()),
        "checkpoint_bytes":sum(r["checkpoint_bytes"] for r in inventory.values()),
        "checkpoint_ms":sum(r["checkpoint_ms"] for r in inventory.values()),
        "variant_id": variant,
        "voice_id": entry.get("voice_id", ""),
        "voice_name": entry.get("voice_name", ""),
        "speed": float(entry.get("speed") or 1.0),
        "engine": entry.get("engine", ""),
        "total_chapters": stats["total_chapters"],
        "done_chapters": stats["done_chapters"],
        "chunks_done": stats["chunks_done"],
        "chunks_total": stats["chunks_total"],
        "bytes": stats["bytes"],
        "duration_ms": stats["duration_ms"],
        "created_at": entry.get("created_at", ""),
        "updated_at": entry.get("updated_at", ""),
    }


def _corpus_voice_directory(variant, entry, default):
    return {"variant_id":variant,"voice_id":entry.get("voice_id",""),"voice_name":entry.get("voice_name",""),
            "speed":float(entry.get("speed") or 1.0),"engine":entry.get("engine",""),
            "created_at":entry.get("created_at",""),"updated_at":entry.get("updated_at",""),
            "default":variant==default,"stats_known":False}


def _corpus_book_row(book_id,meta,entries,default,book=None,*,directory_only=False):
    book=book or {}
    voices=[]
    for variant,entry in entries.items():
        if directory_only:summary=_corpus_voice_directory(variant,entry,default)
        else:summary=_corpus_voice_summary(book_id,variant,entry,meta)
        summary["default"]=variant==default
        voices.append(summary)
    voices.sort(key=lambda item:str(item.get("updated_at") or ""),reverse=True)
    voices.sort(key=lambda item:not item.get("default"))
    job=_active_job(book_id)
    directory=book.get("storage_dir") or str(locate(book_id) or "")
    row={"book_id":book_id,"retired":bool(meta.get("retired")),
         "retained_pending_parts_at_retirement":meta.get("retained_pending_parts_at_retirement"),
         "retained_pending_chunks_at_retirement":meta.get("retained_pending_chunks_at_retirement"),"name":book.get("name") or meta.get("name",""),
         "md5":book.get("md5") or meta.get("md5",""),"total":int(meta.get("total") or book.get("total") or 0),
         "storage_dir":directory,"voices":voices,"voice_count":len(voices),
         "deletion_busy":generation_busy(),"generating":bool(job and job.get("status")=="running"),
         "updated_at":book.get("updated_at") or max((str(v.get("updated_at") or "") for v in voices),default=""),
         "stats_known":not directory_only}
    if not directory_only:
        row.update({k:sum(int(v[k]) for v in voices) for k in
                    ("checkpoint_parts","checkpoint_soft","checkpoint_ms","checkpoint_bytes","chunks_done","bytes","duration_ms")})
    return row


def corpus_overview(*,directory_only=False) -> list[dict]:
    """List registered audio versions; directory mode never audits corpus."""
    items=[]
    for book in (list_books(ensure_identity=False) if directory_only else list_books()):
        book_id=book["book_id"]
        meta=_read_book(book_id) or {}
        data=_load_voices(book_id);entries=data.get("voices") or {}
        if entries:
            items.append(_corpus_book_row(book_id,meta,entries,str(data.get("default") or ""),
                                          book,directory_only=directory_only))
    items.sort(key=lambda item:str(item.get("updated_at") or ""),reverse=True)
    return items


def corpus_book_summary(book_id):
    """Exact statistics for ONE book, without its detailed chapter matrix."""
    book_id=validate_id(book_id);meta=_read_book(book_id)
    if meta is None:raise FileNotFoundError(f"未登记的书: {book_id}")
    meta=_ensure_identity(book_id,meta);data=_load_voices(book_id)
    return _corpus_book_row(book_id,meta,data.get("voices") or {},str(data.get("default") or ""))


def corpus_detail(book_id: str, *, directory_only=False, published_only=False) -> dict:
    """后台「语料管理」：一本书的章节列表、AI 音色版本与逐章语料分布。"""
    book_id = validate_id(book_id)
    meta = _read_book(book_id)
    if meta is None:
        raise FileNotFoundError(f"未登记的书: {book_id}")
    if not directory_only:
        meta = _ensure_identity(book_id, meta)
    elif meta.get("canonical_ref"):
        _validate_canonical_snapshot_header(meta)
    directory = locate(book_id)
    data = _load_voices(book_id)
    entries = data.get("voices") or {}
    default = str(data.get("default") or "")
    meta_chapters = meta.get("chapters") or {}
    chapters: list[dict] = []
    for raw_index in sorted(meta_chapters, key=lambda x: int(x)):
        chapter = meta_chapters[raw_index]
        chapters.append(
            {
                "index": int(chapter.get("index", raw_index)),
                "title": chapter.get("title", ""),
                "md5": chapter.get("md5", ""),
                "chars": int(chapter.get("chars", 0)),
                "sentences": _chapter_sentence_count(chapter),
            }
        )
    if directory_only or published_only:
        row=_corpus_book_row(book_id,meta,entries,default,directory_only=True)
        row.update(chapters=chapters,directory_only=bool(directory_only),active_job=_active_job(book_id),
                   canonical_ref=meta.get("canonical_ref"),canonical_revision=meta.get("canonical_revision"),
                   file_md5=meta.get("file_md5",""),text_md5=meta.get("text_md5",""),
                   id_version=meta.get("id_version"),default_variant=default)
        if published_only:
            # Browse/download considers published chunks, unlike /tts/corpus's
            # checkpoint inventory. Keep it strictly metadata-only, and compute
            # each variant once via the revision-keyed published summary cache.
            voices=[]
            for variant,entry in entries.items():
                stat=variant_stats(book_id,variant,meta,entry)
                voice=_corpus_voice_directory(variant,entry,default)
                voice.update({k:stat[k] for k in ("total_chapters","done_chapters","chunks_done","chunks_total","bytes","duration_ms","chunk_sentences")})
                voice.update(stats_known=True,ready=bool(stat["total_chapters"] and stat["done_chapters"]==stat["total_chapters"]),
                             chapters={str(ch["index"]):{k:ch[k] for k in ("chunks_done","chunks_total","duration_ms","bytes","ready")}
                                       for ch in stat["chapters"]})
                voices.append(voice)
            voices.sort(key=lambda voice:(not voice.get("default"),str(voice.get("variant_id"))))
            # Text changes must not be combined with mismatched geometry. The
            # published data is a point-in-time observation, not an ongoing job.
            fresh=_read_book(book_id)
            if not fresh or any(fresh.get(k)!=meta.get(k) for k in ("canonical_ref","canonical_revision","md5","retired")):
                raise ValueError("书籍当前修订已经变化，请刷新目录")
            row.update(voices=voices,stats_known=True,published_only=True,observed_at=now_iso())
        return row
    voices: list[dict] = []
    for variant, entry in entries.items():
        summary = _corpus_voice_summary(book_id, variant, entry, meta)
        stats = variant_stats(book_id, variant, meta, entry)
        inventory=_corpus_state(book_id,variant,meta,entry,stats)
        cells: dict[str, dict] = {}
        for row in stats["chapters"]:
            cp=inventory.get(row["index"],{})
            if int(row.get("chunks_done") or 0) <= 0 and not cp:
                continue
            cells[str(row["index"])] = {
                **cp,
                "done_chars": row["done_chars"],
                "chunks_done": row["chunks_done"],
                "chunks_total": row["chunks_total"],
                "ready": row["ready"],
                "bytes": row["bytes"],
                "duration_ms": row["duration_ms"],
            }
        summary["default"] = variant == default
        summary["chunk_sentences"] = stats["chunk_sentences"]
        summary["chapters"] = cells
        voices.append(summary)
    voices.sort(key=lambda item: str(item.get("updated_at") or ""), reverse=True)
    voices.sort(key=lambda item: not item.get("default"))
    job = _active_job(book_id)
    partial_files, partial_bytes = _partial_stats(directory)
    return {
        "book_id": book_id,
        "name": meta.get("name", ""),
        "md5": meta.get("md5", ""),
        "total": int(meta.get("total") or len(chapters)),
        "storage_dir": str(directory) if directory else "",
        "chapters": chapters,
        "voices": voices,
        "active_job": job,
        "generating": bool(job and job.get("status") == "running"),
        "partial_files": partial_files,
        "deletion_busy":generation_busy(),
        "partial_bytes": partial_bytes,
        "stats_known":True,
    }


def _partial_stats(directory: Path | None) -> tuple[int, int]:
    """本书所有音色版本下未最终落盘的中间文件数量与字节数。"""
    if directory is None:
        return 0, 0
    roots = [directory / "partial"]
    voices_root = directory / "voices"
    if voices_root.is_dir():
        roots.extend(
            child / "partial" for child in voices_root.iterdir() if child.is_dir()
        )
    files = 0
    total = 0
    for root in roots:
        if not root.is_dir():
            continue
        for entry in root.rglob("*"):
            if not entry.is_file():
                continue
            try:
                total += entry.stat().st_size
                files += 1
            except OSError:
                continue
    return files, total


@_serialize_book_registration
@_guard_pool_migration
def delete_partials(book_id: str) -> dict:
    """删除本书所有音色版本下未最终落盘的中间生成数据（`.part` 文件）。"""
    book_id = validate_id(book_id)
    meta = _read_book(book_id)
    if meta is None:
        raise FileNotFoundError(f"未登记的书: {book_id}")
    with _JOBS_LOCK:
        job = _JOBS.get(book_id)
        if job is not None and job.get("status") == "running":
            raise RuntimeError("这本书正在生成朗读语料，先停止任务再删除中间生成数据")
    directory = locate(book_id)
    if directory is None:
        raise FileNotFoundError(f"未登记的书: {book_id}")
    roots = [directory / "partial"]
    voices_root = directory / "voices"
    if voices_root.is_dir():
        roots.extend(
            child / "partial" for child in voices_root.iterdir() if child.is_dir()
        )
    preserved=[row for root in roots for row in pool_corpus.checkpoint_scope(root)]
    deleted_files = 0
    deleted_dirs = 0
    freed_bytes = 0
    for root in roots:
        if not root.is_dir():
            continue
        for entry in root.rglob("*"):
            if not entry.is_file():
                continue
            try:
                freed_bytes += entry.stat().st_size
                deleted_files += 1
            except OSError:
                continue
        try:
            shutil.rmtree(root)
            deleted_dirs += 1
        except OSError as exc:
            raise RuntimeError(f"删除中间生成数据失败: {exc}") from exc
    return {
        "book_id": book_id,
        "deleted_files": deleted_files,
        "deleted_dirs": deleted_dirs,
        "freed_bytes": freed_bytes,
        "pending_chunks_preserved":len(preserved),
        "pending_refs_preserved":sum(int(row.get("refs") or 0) for row in preserved),
    }


@_serialize_book_registration
@_guard_pool_migration
def delete_corpus(
    book_id: str, voices: list[str], chapters: list[int] | None = None
) -> dict:
    if not try_acquire_generation_slot():raise RuntimeError("合成或维护任务正在运行，请在结束后删除语料")
    try:
        with _POOL_AUDIO_READ_LOCK:
            if _POOL_AUDIO_LEASES:raise RuntimeError("有正在下载或试听的块文件，请结束播放后再删除")
            return _delete_corpus_idle(book_id,voices,chapters)
    finally:
        release_generation_slot()

def _delete_corpus_idle(book_id,voices,chapters):
    """后台「语料管理」：删除所选音色版本在所选章节下的朗读语料。

    - ``chapters`` 为 None：删除所选音色版本的整套语料（等同删音色版本）；
    - ``chapters`` 覆盖这本书的全部已登记章节时同样按整套语料删除；
    - 否则只删除这些章节在所选音色下的块文件与汇总。

    返回实际删掉的章节·音色条目数、块数与释放的字节数。
    """
    book_id = validate_id(book_id)
    meta = _read_book(book_id)
    if meta is None:
        raise FileNotFoundError(f"未登记的书: {book_id}")
    wanted: list[str] = []
    for raw in voices or []:
        variant = validate_variant(str(raw))
        if variant not in wanted:
            wanted.append(variant)
    if not wanted:
        raise ValueError("请先勾选要删除的音色")
    data = _load_voices(book_id)
    entries = data.get("voices") or {}
    missing = [variant for variant in wanted if variant not in entries]
    if missing:
        raise FileNotFoundError(f"没有这个音色版本: {', '.join(missing)}")
    book_chapters = {int(index) for index in (meta.get("chapters") or {})}
    selected: set[int] = set()
    if chapters is not None:
        for raw in chapters:
            try:
                index = int(raw)
            except (TypeError, ValueError) as exc:
                raise ValueError(f"非法章节下标: {raw}") from exc
            if index not in book_chapters:
                raise FileNotFoundError(f"没有第 {index} 章")
            selected.add(index)
        if not selected:
            raise ValueError("请先勾选要删除的章节")
    whole_voice = chapters is None or selected >= book_chapters
    directory=locate(book_id)
    if directory is None:raise FileNotFoundError("书籍不存在")
    if any(other!=book_id and locate(other) is not None and locate(other).resolve()==directory.resolve()
           for other in _load_index()["books"]):
        raise RuntimeError("该语料目录有其他书目别名引用，未执行删除")
    variant_set = set(wanted)
    with _JOBS_LOCK:
        job = _JOBS.get(book_id)
        if (
            job is not None
            and job.get("status") == "running"
            and str(job.get("variant_id") or "") in variant_set
        ):
            raise RuntimeError("所选音色正在生成，等当前块合成完再删除")
    stats_by_variant = {
        variant: variant_stats(book_id, variant, meta, entries.get(variant) or {})
        for variant in wanted
    }
    deleted_chapters = 0
    deleted_chunks = 0
    freed_bytes = 0
    for variant in wanted:
        inventory=_corpus_state(book_id,variant,meta,entries[variant],stats_by_variant[variant])
        for row in stats_by_variant[variant]["chapters"]:
            index = int(row["index"])
            if whole_voice or index in selected:
                if int(row.get("chunks_done") or 0) > 0 or index in inventory:
                    deleted_chapters += 1
                    deleted_chunks += int(row.get("chunks_done") or 0)
                    freed_bytes += int(row.get("bytes") or 0)
    # Release exact scopes only; SQL pins from other books/voices/chapters still protect assets.
    released=0
    for variant in wanted:
        released+=corpus_inventory.release_scope(_variant_dir(book_id,variant)/"partial",None if whole_voice else selected)
    if whole_voice:
        for variant in wanted:
            delete_variant(book_id, variant)
    else:
        for variant in wanted:
            for row in stats_by_variant[variant]["chapters"]:
                index = int(row["index"])
                if index in selected and int(row.get("chunks_done") or 0) > 0:
                    delete_chapter(book_id, index, variant)
    return {
        "book_id": book_id,
        "scope": "voices" if whole_voice else "chapters",
        "deleted_variants": wanted if whole_voice else [],
        "deleted_checkpoint_parts":released,
        "deleted_chapters": deleted_chapters,
        "deleted_chunks": deleted_chunks,
        "freed_bytes": freed_bytes,
    }


def _estimate_voice(voice_ref: str | None):
    """预估接口按 voice_id / 音色名取音色；找不到就明确报错，不悄悄换成第一个。"""
    voices = voice_service.list_voices(status="active") or voice_service.list_voices()
    if not voices:
        voice_service.ensure_seed()
        voices = voice_service.list_voices(status="active") or voice_service.list_voices()
    if not voices:
        raise FileNotFoundError("没有任何可用音色")
    ref = str(voice_ref or "").strip()
    if not ref:
        return voices[0]
    if ref.startswith("preset:"):
        wanted = ref.split(":", 1)[1]
        for item in voices:
            if item.name == wanted or item.voice_id == wanted:
                return item
        raise FileNotFoundError(f"找不到预置音色: {wanted}")
    for item in voices:
        if item.voice_id == ref or item.name == ref:
            return item
    raise FileNotFoundError(f"找不到音色: {ref}")


def _estimate_pending(
    stats: dict,
    overwrite: bool,
    chapter_index: int | None = None,
) -> dict:
    rows = stats.get("chapters") or []
    if chapter_index is not None:
        rows = [row for row in rows if int(row.get("index", -1)) == int(chapter_index)]
    total_chars = sum(int(row.get("chars") or 0) for row in rows)
    total_sentences = sum(int(row.get("sentences") or 0) for row in rows)
    total_chunks = sum(int(row.get("chunks_total") or 0) for row in rows)
    done_chars = sum(int(row.get("done_chars") or 0) for row in rows)
    done_sentences = sum(int(row.get("done_sentences") or 0) for row in rows)
    done_chunks = sum(int(row.get("chunks_done") or 0) for row in rows)
    if overwrite:
        return {
            "chars": total_chars,
            "sentences": total_sentences,
            "chunks": total_chunks,
            "chunks_done": 0,
            "chunks_pending": total_chunks,
        }
    return {
        "chars": max(0, total_chars - done_chars),
        "sentences": max(0, total_sentences - done_sentences),
        "chunks": total_chunks,
        "chunks_done": done_chunks,
        "chunks_pending": max(0, total_chunks - done_chunks),
    }


def _estimate_block(chars: int, sentences: int, chunks: int, prediction: dict) -> dict:
    return {
        "chars": int(chars),
        "sentences": int(sentences),
        "chunks": int(chunks),
        "estimated_audio_ms": int(prediction.get("estimated_audio_ms") or 0),
        "estimated_ms": int(prediction.get("estimated_ms") or 0),
        "estimated_bytes": int(prediction.get("estimated_bytes") or 0),
    }


def estimate_book(
    book_id: str,
    voice_id: str | None = None,
    speed: float = 1.0,
    profile_id: str | None = None,
    fmt: str | None = None,
    bitrate: int | None = None,
    chapter: int | None = None,
    overwrite: bool = False,
    engine: str | None = None,
    probe: bool = True,
) -> dict:
    """预估某本书在当前音色/语速/生成类型下的剩余耗时与体积。

    返回 `chapter.pending`（当前章尚未生成部分）与 `book.pending`
    （整本书尚未生成部分）；`overwrite=True` 时按全部重新生成计算。
    """
    book_id = validate_id(book_id)
    meta = _read_book(book_id)
    if meta is None:
        raise FileNotFoundError(f"未登记的书: {book_id}")
    meta = _ensure_identity(book_id, meta)
    voice = _estimate_voice(voice_id)
    speed = min(4.0, max(0.25, float(speed or 1.0)))
    if profile_id or fmt or bitrate is not None:
        profile = audio.resolve_profile(fmt, bitrate, profile_id)
    else:
        profile = reader_profile()
    engine_name = estimate_service.effective_engine_name(voice, engine)

    calibrating = False
    probe_state = "skipped"
    if probe:
        try:
            estimate_service.ensure_calibration(
                voice,
                engine_name=engine_name,
                speed=speed,
                profile_id=str(profile["id"]),
                allow_probe=False,
            )
            state = estimate_service.calibration_state(
                voice.voice_id, engine_name, speed, profile
            )
            if not state.get("timing_calibrated"):
                probe_state = estimate_service.start_probe_async(
                    voice, engine_name, speed, str(profile["id"])
                )
                calibrating = probe_state in {"started", "running"}
            else:
                probe_state = "ready"
        except Exception:  # noqa: BLE001  预估评估失败不阻断接口返回默认估算
            calibrating = False
    else:
        try:
            estimate_service.ensure_calibration(
                voice,
                engine_name=engine_name,
                speed=speed,
                profile_id=str(profile["id"]),
                allow_probe=False,
            )
        except Exception:  # noqa: BLE001
            pass

    data = _load_voices(book_id)
    target_variant = variant_id_for(voice.voice_id, speed)
    entry = (data.get("voices") or {}).get(target_variant) or {}
    stats = variant_stats(book_id, target_variant, meta, entry)
    rows = stats.get("chapters") or []
    total_chars = sum(int(row.get("chars") or 0) for row in rows)
    total_sentences = sum(int(row.get("sentences") or 0) for row in rows)
    total_chunks = sum(int(row.get("chunks_total") or 0) for row in rows)
    done_chunks = sum(int(row.get("chunks_done") or 0) for row in rows)
    if overwrite:
        chapters_pending = sum(1 for row in rows if int(row.get("chunks_total") or 0) > 0)
    else:
        chapters_pending = sum(1 for row in rows if not row.get("ready"))

    book_pending_raw = _estimate_pending(stats, overwrite)
    book_pending_pred = estimate_service.predict(
        voice.voice_id,
        engine_name,
        speed,
        profile,
        book_pending_raw["chars"],
    )
    book_full_pred = estimate_service.predict(
        voice.voice_id, engine_name, speed, profile, total_chars
    )

    chapter_row = None
    if rows:
        if chapter is None:
            chapter_row = rows[0]
        else:
            chapter_row = next(
                (row for row in rows if int(row.get("index", -1)) == int(chapter)), None
            )
            if chapter_row is None:
                raise FileNotFoundError(f"没有第 {chapter} 章")

    chapter_out = None
    if chapter_row is not None:
        chapter_pending_raw = _estimate_pending(stats, overwrite, chapter_row["index"])
        chapter_pending_pred = estimate_service.predict(
            voice.voice_id,
            engine_name,
            speed,
            profile,
            chapter_pending_raw["chars"],
        )
        chapter_full_pred = estimate_service.predict(
            voice.voice_id,
            engine_name,
            speed,
            profile,
            int(chapter_row.get("chars") or 0),
        )
        chapter_out = {
            "index": int(chapter_row["index"]),
            "title": chapter_row.get("title", ""),
            "chars": int(chapter_row.get("chars") or 0),
            "sentences": int(chapter_row.get("sentences") or 0),
            "chunks_total": int(chapter_row.get("chunks_total") or 0),
            "chunks_done": int(chapter_row.get("chunks_done") or 0),
            "chunks_pending": int(chapter_pending_raw["chunks_pending"]),
            "ready": bool(chapter_row.get("ready")),
            "pending": _estimate_block(
                chapter_pending_raw["chars"],
                chapter_pending_raw["sentences"],
                chapter_pending_raw["chunks_pending"],
                chapter_pending_pred,
            ),
            "full": _estimate_block(
                int(chapter_row.get("chars") or 0),
                int(chapter_row.get("sentences") or 0),
                int(chapter_row.get("chunks_total") or 0),
                chapter_full_pred,
            ),
        }

    calibration = estimate_service.calibration_state(
        voice.voice_id, engine_name, speed, profile
    )
    calibration["calibrating"] = bool(calibrating)
    calibration["probe"] = probe_state

    return {
        "book_id": book_id,
        "book_name": meta.get("name", ""),
        "voice": {
            "voice_id": voice.voice_id,
            "voice_name": voice.name,
            "engine": engine_name,
            "speed": float(speed),
        },
        "profile": {
            "id": profile["id"],
            "format": profile["format"],
            "bitrate": int(profile.get("bitrate") or 0),
            "label": profile["label"],
            "ext": profile["ext"],
            "codec": profile.get("codec", ""),
            "percent_of_pcm": profile.get("percent_of_pcm"),
            "bytes_per_hour": int(profile.get("bytes_per_hour") or 0),
            "mb_per_hour": profile.get("mb_per_hour"),
        },
        "overwrite": bool(overwrite),
        "chunk_sentences": int(stats.get("chunk_sentences") or _chunk_sentences_default()),
        "chapter": chapter_out,
        "book": {
            "total_chapters": int(stats.get("total_chapters") or 0),
            "done_chapters": int(stats.get("done_chapters") or 0),
            "chapters_pending": int(chapters_pending),
            "chunks_total": int(total_chunks),
            "chunks_done": int(done_chunks),
            "chunks_pending": int(book_pending_raw["chunks_pending"]),
            "chars": int(total_chars),
            "chars_pending": int(book_pending_raw["chars"]),
            "sentences": int(total_sentences),
            "sentences_pending": int(book_pending_raw["sentences"]),
            "existing_bytes": int(stats.get("bytes") or 0),
            "existing_audio_ms": int(stats.get("duration_ms") or 0),
            "pending": _estimate_block(
                book_pending_raw["chars"],
                book_pending_raw["sentences"],
                book_pending_raw["chunks_pending"],
                book_pending_pred,
            ),
            "full": _estimate_block(
                total_chars,
                total_sentences,
                total_chunks,
                book_full_pred,
            ),
        },
        "calibration": calibration,
        "generated_at": now_iso(),
    }


def list_books(*,ensure_identity=True) -> list[dict]:
    idx = _load_index()
    books = idx.get("books", {}) or {}
    # 先让旧 book.json 完成 md5 / 主 book_id 迁移，再按目录挑选对外 ID，
    # 避免同一次列表请求里还显示迁移前的主 ID。
    if ensure_identity:
        for book_id in list(books):
            meta = _read_book(book_id)
            if meta:
                _ensure_identity(book_id, meta)
    idx = _load_index()
    books = idx.get("books", {}) or {}
    groups: dict[str, list[str]] = {}
    for book_id in books:
        groups.setdefault(_book_dir_key(book_id), []).append(book_id)
    canonical_by_id: dict[str, str] = {}
    for ids in groups.values():
        canonical = _preferred_book_id(ids)
        for book_id in ids:
            canonical_by_id[book_id] = canonical
    items = []
    seen_canonical: set[str] = set()
    for book_id, entry in books.items():
        canonical = canonical_by_id.get(book_id) or book_id
        if canonical in seen_canonical:
            continue
        seen_canonical.add(canonical)
        canonical_entry = books.get(canonical) or entry
        meta = _read_book(canonical) or {}
        if meta and ensure_identity:
            meta = _ensure_identity(canonical, meta)
        data = _load_voices(canonical)
        voices = data.get("voices") or {}
        default = str(data.get("default") or "")
        selected = (voices.get(default) or {}) if default else {}
        items.append(
            {
                "book_id": canonical,"retired":bool(meta.get("retired")),
                "retained_pending_parts_at_retirement":meta.get("retained_pending_parts_at_retirement"),
                "retained_pending_chunks_at_retirement":meta.get("retained_pending_chunks_at_retirement"),
                "tts_book_id": _md5_book_id(meta),
                "book_md5": meta.get("md5", ""),
                "work_id": _work_id(meta),
                "canonical_ref": meta.get("canonical_ref"),
                "canonical_revision": meta.get("canonical_revision"),
                "id_version": meta.get("id_version"),
                "book_id_contract": meta.get("book_id_contract"),
                "name": meta.get("name") or canonical_entry.get("name", ""),
                "origins": list(meta.get("origins") or []),
                "md5": meta.get("md5", ""),
                "file_md5": meta.get("file_md5", ""),
                "text_md5": meta.get("text_md5", ""),
                "total": int(meta.get("total") or 0),
                "storage_dir": canonical_entry.get("dir", ""),
                "voice_id": selected.get("voice_id") or meta.get("voice_id", ""),
                "voice_name": selected.get("voice_name") or meta.get("voice_name", ""),
                "variants": len(voices),
                "variant_id": default,
                "updated_at": canonical_entry.get("updated_at", ""),
            }
        )
    # Legacy arbitrary aliases can be grouped by geometry, but distinct
    # versioned content ids must survive the worker list, even if the same
    # geometry has a larger historical voice corpus. The SQL gateway chooses
    # current; never let historical counts hide a current v2 registration.
    deduped: list[dict] = []
    by_md5: dict[tuple[str,str], int] = {}
    for item in items:
        md5 = str(item.get("md5") or "").strip()
        if not md5:
            deduped.append(item)
            continue
        content_id=str(item.get("book_id") or "")
        key=(md5,content_id if re.fullmatch(r"(?:bk|draft)_[a-f0-9]{32}",content_id) else "")
        pos = by_md5.get(key)
        if pos is None:
            by_md5[key] = len(deduped)
            deduped.append(item)
        else:
            previous = deduped[pos]
            winner = max((previous, item), key=_book_list_rank)
            winner["origins"] = list(dict.fromkeys(previous["origins"] + item["origins"]))
            deduped[pos] = winner
    items = deduped
    items.sort(key=lambda item: item["updated_at"], reverse=True)
    return items


def _book_list_rank(item: dict) -> tuple[int, int, str]:
    """重复内容时选哪一本：优先有音色版本、有默认音色、最近更新。"""
    return (
        int(item.get("variants") or 0),
        1 if item.get("voice_id") else 0,
        str(item.get("updated_at") or ""),
    )

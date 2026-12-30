#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
ebook-library
=============

一个只依赖 Python 标准库的本地书库服务（本机朗读数据压缩可选使用 ffmpeg），为 ``ds2V2.html`` 阅读器提供：

* 静态页面托管（阅读器 + 书库管理页）
* 书籍元数据持久化：电子书路径、对应的朗读数据（.readaloud）路径
* 朗读服务地址列表持久化（可直接在阅读器里选用）
* 阅读进度持久化
* 朗读数据的目录浏览 / 音频流式播放（支持 HTTP Range）
* 同一本书按 AI 音色保存多份朗读语料（``voices/<音色>/``），互不覆盖
* 本机历史朗读数据逐块压缩（Opus / M4A / MP3 / FLAC / WAV，需要 ffmpeg）
* 打开数据文件夹、导出 / 导入 ZIP

数据全部落在 ``data/`` 目录里的 JSON 和普通文件中，直接复制该目录即可迁移、
备份或放进网盘同步。默认只监听 ``127.0.0.1``，不对外暴露。

用法：
    python3 server.py --port 8000
    python3 server.py --host 0.0.0.0 --port 8000   # 局域网访问（注意安全）
"""

from __future__ import annotations

import argparse
import copy
import hashlib
import json
import logging
import mimetypes
import os
import platform
import re
import shutil
import signal
import socket
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unicodedata
import uuid
import webbrowser
import zipfile
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from datetime import datetime, timezone
from functools import lru_cache
from collections import OrderedDict
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs, quote, unquote, urlencode, urlsplit, urlunsplit
from urllib.request import Request

from . import bookid
from .pool_download_pipeline import DownloadAhead
from synthesis.src.novel_tts.platform.net import direct_urlopen

APP_ID = "ebook-library"
APP_VERSION = "1.7.0"
ROOT = Path(__file__).resolve().parent
DEFAULT_PORT = 8000
# 默认监听所有网卡：同一局域网里的手机 / 平板 / 另一台电脑可以直接打开阅读器和管理页。
# 数据没有鉴权，公共网络下请用 --host 127.0.0.1 收回来（见 README「安全说明」）。
DEFAULT_HOST = "0.0.0.0"

MAX_JSON_BODY = 2 * 1024 * 1024            # 2 MB
MAX_UPLOAD_BODY = 200 * 1024 * 1024        # 200 MB，单个 txt
MAX_IMPORT_BODY = 4 * 1024 * 1024 * 1024   # 4 GB，ZIP
MAX_IMPORT_FILES = 30000
MAX_IMPORT_TOTAL = 16 * 1024 * 1024 * 1024  # 解压后最多 16 GB

TEXT_EXTENSIONS = {".txt", ".text", ".md"}
CHUNK_JSON_RE = re.compile(r"^c(\d+)-(\d+)\.json$", re.IGNORECASE)
CHUNK_FILE_RE = re.compile(r"^c(\d+)-(\d+)\.(json|wav|opus|ogg|mp3|m4a|flac)$", re.IGNORECASE)
AUDIO_EXTENSIONS = (".wav", ".opus", ".ogg", ".mp3", ".m4a", ".flac")
AUDIO_MIME_TYPES = {
    ".wav": "audio/wav",
    ".opus": "audio/ogg",
    ".ogg": "audio/ogg",
    ".mp3": "audio/mpeg",
    ".m4a": "audio/mp4",
    ".flac": "audio/flac",
}
AUDIO_FORMAT_EXT = {
    "wav": ".wav",
    "pcm": ".wav",
    "opus": ".opus",
    "ogg": ".ogg",
    "mp3": ".mp3",
    "m4a": ".m4a",
    "aac": ".m4a",
    "flac": ".flac",
}
AUDIO_EXT_FORMAT = {
    ".wav": "wav",
    ".opus": "opus",
    ".ogg": "opus",
    ".mp3": "mp3",
    ".m4a": "m4a",
    ".flac": "flac",
}

# 阅读器句末停顿设置的默认值（与 novel-tts 的默认值保持一致，毫秒）。
# 书库设置只决定阅读器是否使用 manifest 的 pause_after_ms，或用自己的符号表覆盖。
PAUSE_KEYS = (
    "。", "！", "？", "!", "?", "…", "‥", "；", ";",
    "，", ",", "、", "：", ":", ".", "default", "empty",
)
PAUSE_DEFAULTS = {
    "。": 420, "！": 380, "？": 380, "!": 380, "?": 380,
    "…": 600, "‥": 220, "；": 350, ";": 350,
    "，": 180, ",": 180, "、": 180, "：": 180, ":": 180,
    ".": 220, "default": 220, "empty": 200,
}


def normalize_pause_settings(raw) -> dict:
    out = {key: int(PAUSE_DEFAULTS[key]) for key in PAUSE_KEYS}
    if isinstance(raw, dict):
        for key in PAUSE_KEYS:
            if key not in raw:
                continue
            value = raw.get(key)
            if isinstance(value, bool) or value is None:
                continue
            try:
                number = int(value)
            except (TypeError, ValueError):
                continue
            out[key] = max(0, min(10000, number))
    return out


def normalize_reader_settings(raw) -> dict:
    """阅读器设置（目前只有句末停顿）：``pause_source`` + ``pauses`` + ``pause_overrides``。"""
    doc = raw if isinstance(raw, dict) else {}
    source_raw = str(doc.get("pause_source") or "")
    source = source_raw if source_raw in {"server", "custom"} else ""
    pauses = normalize_pause_settings(doc.get("pauses"))
    raw_overrides = doc.get("pause_overrides")
    fallback = source == "custom" or (not source and source_raw == "custom")
    overrides = {}
    for key in PAUSE_KEYS:
        if isinstance(raw_overrides, dict) and key in raw_overrides:
            value = raw_overrides.get(key)
            if isinstance(value, str):
                value = value.strip().lower() not in {"", "0", "false", "off", "server"}
            overrides[key] = bool(value)
        else:
            overrides[key] = fallback
    if not source:
        source = "custom" if any(overrides.values()) else "server"
    return {
        "pause_source": source,
        "pauses": pauses,
        "pause_overrides": overrides,
    }
# 本机朗读数据转码（不重新合成，只把已有音频逐块转成目标格式）。
# args 按语音优先；ffmpeg 输出扩展名跟随 ext，避免 Ogg Opus 被写成 .opus 后部分浏览器不识别。
COMPACT_FORMATS = (
    {
        "format": "opus",
        "label": "Opus (Ogg) · 24 kbps · 体积最小",
        "ext": "ogg",
        "codec": "Opus",
        "bitrate": 24000,
        "args": ("-c:a", "libopus", "-b:a", "24k"),
        "supports_windows": True,
        "supports_macos": False,
        "note": "Chrome / Firefox / Edge 支持；macOS Safari 不支持 Ogg Opus，建议改选 M4A",
    },
    {
        "format": "m4a",
        "label": "AAC / M4A · 32 kbps · Windows / macOS 通用",
        "ext": "m4a",
        "codec": "AAC",
        "bitrate": 32000,
        "args": ("-c:a", "aac", "-b:a", "32k"),
        "supports_windows": True,
        "supports_macos": True,
        "note": "Windows 与 macOS 主流浏览器 / 播放器兼容",
    },
    {
        "format": "mp3",
        "label": "MP3 · 48 kbps · 兼容性好",
        "ext": "mp3",
        "codec": "MP3",
        "bitrate": 48000,
        "args": ("-c:a", "libmp3lame", "-b:a", "48k"),
        "supports_windows": True,
        "supports_macos": True,
        "note": "老旧设备与播放器兼容性最好",
    },
    {
        "format": "flac",
        "label": "FLAC · 无损",
        "ext": "flac",
        "codec": "FLAC",
        "bitrate": 0,
        "args": ("-c:a", "flac", "-compression_level", "5"),
        "supports_windows": True,
        "supports_macos": True,
        "note": "无损压缩，体积仍明显小于 WAV",
    },
    {
        "format": "wav",
        "label": "WAV · 不压缩",
        "ext": "wav",
        "codec": "PCM16",
        "bitrate": 0,
        "args": ("-c:a", "pcm_s16le"),
        "supports_windows": True,
        "supports_macos": True,
        "note": "PCM 无损（最大）；只用于统一成 WAV 格式",
    },
)
COMPACT_FORMAT_MAP = {spec["format"]: spec for spec in COMPACT_FORMATS}
# 格式按“压缩率从高到低”排列：索引越小，体积越小。
# 压缩只能向索引更小的格式进行，避免把已经很小的音频反向转成更高码率。
COMPACT_FORMAT_ORDER = tuple(spec["format"] for spec in COMPACT_FORMATS)


def compact_format_rank(format_name: str) -> int:
    """返回格式的压缩率排名；索引越小体积越小，未知格式返回 -1。"""
    try:
        return COMPACT_FORMAT_ORDER.index(str(format_name or "").strip().lower())
    except ValueError:
        return -1


def compact_can_convert(source_format: str, target_format: str) -> bool:
    """只有源格式明显比目标格式更大（更不压缩）时才允许转码。"""
    source_rank = compact_format_rank(source_format)
    target_rank = compact_format_rank(target_format)
    return source_rank >= 0 and target_rank >= 0 and source_rank > target_rank


VOICES_DIRNAME = "voices"
MAX_SYNC_AUDIO_BYTES = 512 * 1024 * 1024
TTS_META_TIMEOUT = 15
TTS_AUDIO_TIMEOUT = 180
TTS_SYNTH_POLL_SEC = 2.0        # 轮询朗读服务合成任务的间隔
TTS_SYNTH_MAX_WAIT = 24 * 3600  # 单次合成最多等 24 小时（长篇小说整本合成很慢）
TTS_STOP_MAX_WAIT = 300.0       # 停止朗读服务上一轮合成任务的最长等待时间
MAX_CHAPTER_MD5S = 2000         # 批量章节 md5 查询上限（与朗读服务一致）
REMOTE_STATUS_TTL = 60.0        # 管理页"远端是否还有可下载数据"的后台扫描间隔（秒）
SAFE_FILENAME_RE = re.compile(r"[^\w\u4e00-\u9fff()（）【】\[\]·.,，、_+\- ]+", re.UNICODE)
BAD_PATH_CHARS_RE = re.compile(r"[\x00-\x1f<>:\"/\\|?*]+")

LOG = logging.getLogger("ebook-library")


# ---------------------------------------------------------------------------
# 小工具
# ---------------------------------------------------------------------------

def now_iso() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def ts_iso(ts: float | None) -> str | None:
    if not ts:
        return None
    try:
        return datetime.fromtimestamp(float(ts), timezone.utc).astimezone().isoformat(timespec="seconds")
    except (OSError, OverflowError, ValueError):
        return None


def iso_ts(value) -> float:
    if not value:
        return 0.0
    try:
        s = str(value).strip().replace("Z", "+00:00")
        return datetime.fromisoformat(s).timestamp()
    except (TypeError, ValueError):
        return 0.0


def clean_text(value, limit: int = 500) -> str:
    s = str(value or "").replace("\x00", "").strip()
    return s[:limit]


def as_int(value, default: int = 0) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def safe_filename(value: str, fallback: str = "book") -> str:
    """把书名变成安全的文件名 / 目录名（保留中文）。"""
    s = BAD_PATH_CHARS_RE.sub("_", str(value or "").strip())
    s = SAFE_FILENAME_RE.sub("_", s)
    s = re.sub(r"\s+", " ", s).strip(" ._")
    if not s:
        s = fallback
    return s[:80]


def is_within(child: Path, parent: Path) -> bool:
    try:
        child.resolve().relative_to(parent.resolve())
        return True
    except (ValueError, OSError):
        return False


def read_json_file(path: Path, default):
    try:
        with open(path, "r", encoding="utf-8") as fh:
            return json.load(fh)
    except FileNotFoundError:
        return copy.deepcopy(default)
    except (OSError, json.JSONDecodeError) as exc:
        LOG.error("读取 %s 失败：%s", path, exc)
        return copy.deepcopy(default)


def _reader_pool_roots():
    try:
        from novel_tts.platform import paths
    except ImportError:
        from synthesis.src.novel_tts.platform import paths
    default=paths.readaloud_dir()/"asset-pool"
    if os.environ.get("NOVEL_TTS_DATA_DIR"):return (default,)
    configured=Path(os.environ.get("EBOOK_TTS_DATA_DIR") or
        (Path(os.environ.get("EBOOK_DATA_DIR") or ROOT.parent/"data")/"synthesis")).expanduser().resolve()
    standard=configured/"readaloud"/"asset-pool"
    return tuple(dict.fromkeys((standard,default)))


def _pool_backend(create=False, expected_root=None):
    # Reader-only Mac and the optional worker use the same configured pool.
    try:
        from novel_tts.services.asset_pool import AssetPool, materialize_manifest
    except ImportError:
        from synthesis.src.novel_tts.services.asset_pool import AssetPool, materialize_manifest
    roots=_reader_pool_roots()
    if expected_root is not None and roots[0].resolve()!=Path(expected_root).resolve():
        raise ApiError(409,"阅读库与本机共享语料配置目录不一致，拒绝写入其他书库",{"fatal_pool_transfer":True})
    if create and len(roots)>1 and not AssetPool.exists(roots[0]) and AssetPool.exists(roots[1]):
        raise ApiError(409,"检测到旧共享池位置，请先迁移到当前服务配置的数据目录",{"fatal_pool_transfer":True})
    root=roots[0] if create else next((candidate for candidate in roots if AssetPool.exists(candidate)),roots[0])
    if not create and not AssetPool.exists(root):
        raise FileNotFoundError("shared asset pool is unavailable")
    return _open_pool(AssetPool, root), materialize_manifest, root


@lru_cache(maxsize=2)
def _open_pool(pool_type, root: Path):
    return pool_type(root)


def virtual_chunk(path: Path, manifest: dict | None = None) -> dict | None:
    """Validate pool references without materializing an audio file."""
    if not CHUNK_JSON_RE.fullmatch(path.name) or not is_within(path, path.parent):
        return None
    try:
        if manifest is None:
            manifest = read_json_file(path, {})
        if not isinstance(manifest, dict) or manifest.get("storage_kind") != "pool_manifest_v1":
            return None
        recipe = manifest.get("pool")
        if not isinstance(recipe, dict):
            return None
        pool, _materialize, _root = _pool_backend()
        if not pool.validate(recipe):
            return None
        return manifest
    except (ImportError, OSError, ValueError, TypeError, KeyError, RuntimeError, AttributeError, sqlite3.Error):
        return None


# Coverage badges are read frequently by multiple readers. Reuse only an
# unchanged manifest directory and pool database generation; never cache audio
# bytes or use these hints to authorize deletion/actual playback.
_COVERAGE_CACHE=OrderedDict()
_COVERAGE_CACHE_LOCK=threading.Lock()
_COVERAGE_CACHE_LIMIT=64


def _file_stamp(path):
    try:
        st=path.stat()
        return (st.st_dev,st.st_ino,st.st_size,st.st_mtime_ns,st.st_ctime_ns)
    except OSError:return None


def _pool_stamp(root):
    db=_file_stamp(Path(root)/"pool.sqlite3")
    wal=_file_stamp(Path(root)/"pool.sqlite3-wal")
    # Opening a read transaction can create an empty WAL; it is not a new
    # committed generation. A nonempty WAL and DB changes still invalidate.
    return db,wal if wal and wal[2]>0 else None


def _virtual_coverage_names(corpus_dir, candidates):
    """Validate many virtual blocks from bounded SQL metadata batches."""
    if not candidates:return set()
    try:pool,_,root=_pool_backend()
    except (ImportError,OSError,ValueError,TypeError,RuntimeError,sqlite3.Error):return set()
    cache_key=str(corpus_dir.resolve())
    paths=[(name,corpus_dir/name) for name in sorted(candidates)]
    files=tuple((name,_file_stamp(path)) for name,path in paths)
    before=_pool_stamp(root)
    signature=(str(root),before,files)
    with _COVERAGE_CACHE_LOCK:
        saved=_COVERAGE_CACHE.get(cache_key)
        if saved and saved[0]==signature:
            _COVERAGE_CACHE.move_to_end(cache_key)
            return set(saved[2])
    valid=set();group=[]
    def flush():
        if not group:return
        values=pool.validate_manifests([m for _,m in group])
        valid.update(name for (name,_),yes in zip(group,values) if yes)
        group.clear()
    for name,path in paths:
        if not is_within(path,corpus_dir):continue
        manifest=read_json_file(path,{})
        if not isinstance(manifest,dict) or manifest.get("storage_kind")!="pool_manifest_v1" or not isinstance(manifest.get("pool"),dict):continue
        if not manifest.get("pool_owner") or not manifest.get("pool_generation"):
            # Historical ownerless recipes retain their prior read-only
            # validation semantics; current manifests use the bulk ownership
            # and geometry checks and never silently fall back on failure.
            if pool.validate(manifest["pool"]):valid.add(name)
            continue
        group.append((name,manifest))
        if len(group)==128:flush()
    flush()
    # A concurrent edit, deletion or reference change prevents caching a
    # mixed snapshot. False/failed validation also remains retryable.
    if len(valid)==len(paths) and before==_pool_stamp(root) and files==tuple((n,_file_stamp(p)) for n,p in paths):
        with _COVERAGE_CACHE_LOCK:
            _COVERAGE_CACHE[cache_key]=(signature,time.monotonic(),frozenset(valid))
            _COVERAGE_CACHE.move_to_end(cache_key)
            while len(_COVERAGE_CACHE)>_COVERAGE_CACHE_LIMIT:_COVERAGE_CACHE.popitem(last=False)
    return valid


def virtual_audio_manifest(path: Path) -> dict | None:
    if path.suffix.lower() not in AUDIO_EXTENSIONS:
        return None
    return virtual_chunk(path.with_suffix(".json"))


def public_readaloud_manifest(manifest: dict, *, keep_kind: bool = False) -> dict:
    """Only the internal resolver may read recipes/ownership/checkpoint markers."""
    if not isinstance(manifest,dict):
        return manifest
    if not (manifest.get("storage_kind")=="pool_manifest_v1" or
            any(k in manifest for k in ("pool","pool_owner","pool_generation","pending_checkpoint"))):
        return manifest
    result=dict(manifest)
    for key in ("pool","owner","generation","recipe","asset_recipe","pool_owner",
                "pool_generation","logical_bytes","pending_checkpoint"):
        result.pop(key,None)
    if not keep_kind:
        result.pop("storage_kind",None)
    return result


def _owned_pool_manifest(path: Path):
    """Capture a real, path-owned virtual manifest before a destructive operation."""
    if not re.fullmatch(r"(?:c)?\d+-\d+\.json", path.name, re.IGNORECASE):
        return None
    try:
        if path.is_symlink() or not path.is_file():
            return None
        canonical = path.resolve()
        manifest = read_json_file(canonical, {})
        if not isinstance(manifest, dict) or manifest.get("storage_kind") != "pool_manifest_v1":
            return None
        owner = hashlib.sha256(os.path.normcase(str(canonical)).encode("utf-8")).hexdigest()
        if manifest.get("pool_owner") != owner or not isinstance(manifest.get("pool"), dict):
            return None
        if not manifest.get("pool_generation"):
            return None
        return canonical, manifest
    except (OSError, ValueError, TypeError, RuntimeError):
        return None


def _protected_pool_directory(directory: Path, *, recursive: bool = False) -> bool:
    try:
        return any(is_within(directory,pool) or (recursive and is_within(pool,directory))
                   for pool in _reader_pool_roots())
    except (ImportError,OSError,ValueError,RuntimeError):
        return False


def _owned_pool_manifests(directory: Path):
    """Enumerate descendants for whole-directory deletion; never follow linked dirs."""
    if not directory.is_dir() or directory.is_symlink():
        return []
    rows = []
    for folder, dirs, files in os.walk(directory, followlinks=False):
        base = Path(folder)
        if not is_within(base, directory):
            dirs[:] = []
            continue
        dirs[:] = [d for d in dirs if not (base / d).is_symlink()
                   and not getattr(base / d, "is_junction", lambda: False)()]
        for name in files:
            entry = _owned_pool_manifest(base / name)
            if entry and is_within(entry[0], directory):
                rows.append(entry)
    return rows


def _release_removed_pool_manifests(rows):
    # Pass only captured, now-absent canonical paths to shared release logic.
    removed = []
    for path, manifest in rows:
        try:
            path.lstat()
        except FileNotFoundError:
            removed.append((path, manifest))
        except OSError:
            # Inaccessible is not proof of removal.
            continue
    if not removed:
        return
    try:
        # Must release from the same resolved DB used by Reader import and
        # playback, not the worker's default path when its env is absent.
        pool,_materialize,_root=_pool_backend()
        released=0
        for path,m in removed:
            owner=hashlib.sha256(os.path.normcase(str(path.resolve())).encode("utf-8")).hexdigest()
            if m.get("pool_owner")!=owner or not m.get("pool_generation"):continue
            if not path.exists():released+=pool.release(owner,m["pool_generation"])
        if released and os.environ.get("NOVEL_TTS_POOL_GC_ON_DELETE","1")!="0":
            pool.gc(dry_run=False)
    except (ImportError,OSError,ValueError,TypeError,KeyError,RuntimeError,sqlite3.Error):
        LOG.warning("已删除虚拟清单，引用暂留待安全核对",exc_info=True)


def write_json_file(path: Path, data, backup: bool = True) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    if backup and path.exists():
        try:
            shutil.copy2(path, path.with_name(path.name + ".bak"))
        except OSError:
            pass
    tmp = path.with_name(f"{path.name}.tmp-{os.getpid()}-{threading.get_ident()}")
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(data, fh, ensure_ascii=False, indent=2)
        fh.write("\n")
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, path)


def content_disposition(filename: str, inline: bool = False) -> str:
    kind = "inline" if inline else "attachment"
    ascii_name = filename.encode("ascii", "ignore").decode("ascii").strip() or "download"
    ascii_name = ascii_name.replace('"', "_")
    return f'{kind}; filename="{ascii_name}"; filename*=UTF-8\'\'{quote(filename)}'


def normalize_service_url(raw) -> str:
    """规范化朗读服务地址；与阅读器一致：http 不写端口时默认 8111。"""
    s = str(raw or "").strip().strip("`\"'<>").strip()
    if not s:
        raise ApiError(400, "服务地址不能为空")
    if not re.match(r"^[a-z][a-z0-9+.\-]*://", s, re.IGNORECASE):
        s = "http://" + s
    try:
        parsed = urlsplit(s)
    except ValueError as exc:
        raise ApiError(400, f"服务地址格式不对：{exc}") from exc
    scheme = parsed.scheme.lower()
    if scheme not in ("http", "https"):
        raise ApiError(400, "服务地址只支持 http:// 或 https://")
    host = parsed.hostname
    if not host:
        raise ApiError(400, "服务地址缺少主机名")
    try:
        port = parsed.port
    except ValueError as exc:
        raise ApiError(400, f"服务地址端口不对：{exc}") from exc
    if ":" in host and not host.startswith("["):
        host = f"[{host}]"
    netloc = host
    if port is not None:
        netloc += f":{port}"
    elif scheme == "http":
        netloc += ":8111"
    path = parsed.path.rstrip("/")
    return urlunsplit((scheme, netloc, path, "", ""))


def normalize_book_name(value) -> str:
    """同步匹配用：去掉扩展名、空白和常见标点，全角半角统一后比较。"""
    s = str(value or "").strip()
    s = re.sub(r"\.(txt|text|md)$", "", s, flags=re.IGNORECASE)
    s = unicodedata.normalize("NFKC", s).lower()
    s = re.sub(r"[\s\-_·,，.。:：;；!?！？'\"“”‘’()（）\[\]【】《》〈〉<>/\\|]+", "", s)
    return s


def audio_ext_for_format(fmt) -> str:
    key = str(fmt or "").strip().lower().lstrip(".")
    return AUDIO_FORMAT_EXT.get(key, "")


def sniff_audio_ext(data: bytes) -> str:
    """根据文件头猜音频扩展名，服务端没给 x-audio-format 时兜底。"""
    if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WAVE":
        return ".wav"
    if data[:4] == b"OggS":
        return ".ogg"
    if data[:4] == b"fLaC":
        return ".flac"
    if data[:4] == b"ID3" or data[:2] in (b"\xff\xfb", b"\xff\xf3", b"\xff\xf2"):
        return ".mp3"
    if len(data) >= 8 and data[4:8] == b"ftyp":
        return ".m4a"
    return ""


def audio_ext_from_response(data: bytes, fmt, content_type) -> str:
    ext = audio_ext_for_format(fmt)
    if ext:
        return ext
    ctype = str(content_type or "").lower().split(";")[0].strip()
    guessed = {
        "audio/wav": ".wav",
        "audio/x-wav": ".wav",
        "audio/wave": ".wav",
        "audio/ogg": ".ogg",
        "audio/opus": ".opus",
        "audio/mpeg": ".mp3",
        "audio/mp3": ".mp3",
        "audio/mp4": ".m4a",
        "audio/x-m4a": ".m4a",
        "audio/flac": ".flac",
        "audio/x-flac": ".flac",
    }.get(ctype, "")
    return guessed or sniff_audio_ext(data) or ".wav"


def audio_format_from_filename(name) -> str:
    return AUDIO_EXT_FORMAT.get(Path(str(name or "")).suffix.lower(), "")


def needs_safari_audio_format(user_agent) -> bool:
    """是否是需要 M4A 的 Apple WebKit 客户端。

    正常情况阅读器会显式带 ``format=m4a``；这里再按 UA 兜底，让还没刷新的
    iPad / Safari 旧页面也能拿到可准确 seek 的音频，而不是继续播 Ogg Opus。
    """
    ua = str(user_agent or "")
    if not ua:
        return False
    # 所有 iOS / iPadOS 浏览器都使用 WebKit / AVFoundation。
    if any(token in ua for token in ("iPad", "iPhone", "iPod")):
        return True
    # iPadOS 桌面模式下的 Chrome 会伪装成 Macintosh + CriOS。
    if "CriOS" in ua and "Macintosh" in ua:
        return True
    # macOS Safari：有 Safari，且不是 Chromium / Firefox 系。
    if "Safari" in ua and not any(
        token in ua
        for token in ("Chrome", "CriOS", "Chromium", "Edg", "OPR", "FxiOS", "Firefox")
    ):
        return True
    return False


def find_ffmpeg() -> str:
    """找一个可用的 ffmpeg：环境变量 > PATH > imageio-ffmpeg 自带二进制。"""
    for env_name in ("EBOOK_FFMPEG", "FFMPEG_BINARY"):
        value = str(os.environ.get(env_name) or "").strip()
        if value:
            candidate = Path(value).expanduser()
            try:
                if candidate.is_file():
                    return str(candidate)
            except OSError:
                pass
    which = shutil.which("ffmpeg")
    if which:
        return which
    try:
        import imageio_ffmpeg  # type: ignore[import-not-found]
    except Exception:  # noqa: BLE001
        return ""
    try:
        exe = imageio_ffmpeg.get_ffmpeg_exe()
    except Exception:  # noqa: BLE001
        return ""
    try:
        return str(exe) if exe and Path(exe).is_file() else ""
    except OSError:
        return ""


def compact_format_public(spec: dict) -> dict:
    return {
        "format": spec["format"],
        "label": spec["label"],
        "ext": spec["ext"],
        "codec": spec.get("codec") or "",
        "bitrate": int(spec.get("bitrate") or 0),
        "supports_windows": bool(spec.get("supports_windows", True)),
        "supports_macos": bool(spec.get("supports_macos", True)),
        "note": spec.get("note") or "",
    }


def atomic_write_bytes(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.tmp-{os.getpid()}-{threading.get_ident()}")
    try:
        with open(tmp, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    finally:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass


class SyncCancelled(Exception):
    """同步任务被用户取消。"""


def new_id(prefix: str) -> str:
    return f"{prefix}_{uuid.uuid4().hex[:10]}"


class ApiError(Exception):
    def __init__(self, status: int, message: str, extra: dict | None = None):
        super().__init__(message)
        self.status = int(status)
        self.message = str(message)
        self.extra = extra or {}


# ---------------------------------------------------------------------------
# 数据层
# ---------------------------------------------------------------------------

class Library:
    def __init__(self, data_dir: Path):
        self.dir = Path(data_dir).expanduser().resolve()
        self.books_dir = self.dir / "books"
        self.readaloud_dir = self.dir / "readaloud"
        self.backups_dir = self.dir / "backups"
        self.books_file = self.dir / "library.json"
        self.services_file = self.dir / "services.json"
        self.progress_file = self.dir / "progress.json"
        self.bookmarks_file = self.dir / "bookmarks.json"
        self.settings_file = self.dir / "settings.json"
        self.lock = threading.RLock()
        self.sync_guard = threading.RLock()
        self.sync_jobs: dict[str, dict] = {}
        self.sync_job_ids: list[str] = []
        self.sync_active_id: str | None = None
        self._content_cache: dict[str, dict] = {}
        # Safari / iPad 的 WebKit 不能可靠播放 Ogg Opus；请求时把本地语料按需转成 M4A 缓存。
        self._transcode_locks: dict[str, threading.Lock] = {}
        self._transcode_locks_guard = threading.Lock()
        self._reader_html = None
        self._reader_mtime = None
        # 远端服务是否还有本地没有的语料：由后台线程扫描，结果缓存后给管理页用，
        # 这样 /api/library/state 不会被朗读服务的网络请求拖慢。
        self._remote_scan_lock = threading.Lock()
        self._remote_scanning = False
        self._remote_status_books: dict[str, dict] = {}
        self._remote_status_services: list[dict] = []
        self._remote_status_scanned_at = ""
        self._remote_status_ts = 0.0
        self.ensure()

    # ---- 初始化 ---------------------------------------------------------

    def ensure(self) -> None:
        for sub in (self.dir, self.books_dir, self.readaloud_dir, self.backups_dir):
            sub.mkdir(parents=True, exist_ok=True)
        self._ensure_json(self.books_file, {"version": 1, "books": []})
        self._ensure_json(self.services_file, self._seed_services())
        self._ensure_json(self.progress_file, {"version": 1, "items": {}})
        self._ensure_json(self.bookmarks_file, {"version": 1, "items": {}})
        self._ensure_json(self.settings_file, self._seed_settings())
        self._migrate_service_ports()

    def _migrate_service_ports(self) -> None:
        """旧版本默认使用 8787；升级后书屋与合成共用 8111，保留原路径并备份。"""
        doc = read_json_file(self.services_file, self._seed_services())
        changed = 0
        for service in doc.get("services") or []:
            if not isinstance(service, dict):
                continue
            try:
                parsed = urlsplit(str(service.get("url") or ""))
                port = parsed.port
            except ValueError:
                continue
            if port != 8787:
                continue
            host = parsed.hostname or ""
            if ":" in host and not host.startswith("["):
                host = f"[{host}]"
            service["url"] = urlunsplit((parsed.scheme or "http", host + ":8111", parsed.path, "", ""))
            if str(service.get("note") or "") == "novel-tts 默认端口":
                service["note"] = "与书屋共用端口"
            service["updated_at"] = now_iso()
            changed += 1
        if changed:
            try:
                write_json_file(self.services_file, doc)
                LOG.info("已将 %d 个朗读服务地址从 8787 迁移到 8111，原文件备份为 %s.bak", changed, self.services_file)
            except OSError as exc:
                LOG.warning("迁移朗读服务端口失败：%s", exc)

    @staticmethod
    def _seed_settings() -> dict:
        return {
            "version": 1,
            "default_book_dir": "books",
            "default_audio_dir": "readaloud",
            "created_at": now_iso(),
        }

    @staticmethod
    def _seed_services() -> dict:
        return {
            "version": 1,
            "services": [{
                "id": "svc_local",
                "name": "本机朗读服务",
                "url": "http://127.0.0.1:8111",
                "note": "与书屋共用端口",
                "is_default": True,
                "created_at": now_iso(),
                "updated_at": now_iso(),
                "last_used_at": None,
                "last_probe_at": None,
                "last_probe_ok": None,
            }],
        }

    def _ensure_json(self, path: Path, default) -> None:
        if not path.exists():
            write_json_file(path, default, backup=False)

    # ---- 路径 -----------------------------------------------------------

    def resolve_user_path(self, raw) -> Path | None:
        s = str(raw or "").strip()
        if not s:
            return None
        p = Path(os.path.expanduser(s))
        if not p.is_absolute():
            p = self.dir / p
        try:
            return p.resolve()
        except OSError:
            return p.absolute()

    def store_path(self, path: Path) -> str:
        p = Path(path).resolve()
        try:
            rel = p.relative_to(self.dir)
            s = str(rel)
            return s if s != "." else "."
        except ValueError:
            return str(p)

    def default_audio_dir(self, name: str) -> str:
        settings = read_json_file(self.settings_file, self._seed_settings())
        base = clean_text(settings.get("default_audio_dir") or "readaloud", 120).strip("/")
        if not base:
            base = "readaloud"
        return f"{base}/{safe_filename(name)}.readaloud"

    def _unique_audio_dir(self, name: str, used_paths: set[str], *,
                          avoid_existing: bool = False) -> str:
        """给新书/被拆分的书生成一个没有被别的记录占用的朗读目录。"""
        raw = self.default_audio_dir(name)

        def free(value: str) -> bool:
            resolved = self.resolve_user_path(value)
            if resolved is None:
                return False
            if str(resolved) in used_paths:
                return False
            if avoid_existing and resolved.exists():
                return False
            return True

        if free(raw):
            return raw
        if raw.endswith(".readaloud"):
            stem, ext = raw[:-len(".readaloud")], ".readaloud"
        else:
            stem, ext = raw, ""
        for index in range(2, 10000):
            candidate = f"{stem}-{index}{ext}"
            if free(candidate):
                return candidate
        raise ApiError(500, "找不到可用的朗读数据目录名")

    def _detach_shared_audio_dir(self, book_id: str, book_md5: str = "") -> str:
        """同一朗读目录被不同内容的书共用时，把当前书分到新的空目录。

        只改当前书的 *audio_dir*，不移动/删除任何音频文件；原目录留给其它书。
        """
        with self.lock:
            doc = read_json_file(self.books_file, {"version": 1, "books": []})
            books = [row for row in doc.get("books") or [] if isinstance(row, dict)]
            target = next(
                (row for row in books if str(row.get("id") or "") == str(book_id)),
                None,
            )
            if target is None:
                return ""
            audio = self.resolve_audio(target)
            if audio is None:
                return ""
            key = str(audio)
            shared = [
                row for row in books
                if row is not target
                and str(self.resolve_audio(row) or "") == key
            ]
            if not shared:
                return ""
            different = False
            for row in shared:
                other_md5 = str((self._cached_identity(row) or {}).get("book_md5") or "")
                if not book_md5 or not other_md5 or other_md5 != book_md5:
                    different = True
                    break
            if not different:
                return ""
            used = {
                str(self.resolve_audio(row) or "")
                for row in books if row is not target
            }
            new_raw = self._unique_audio_dir(
                str(target.get("name") or "book"), used, avoid_existing=True
            )
            new_abs = self.resolve_user_path(new_raw)
            target["audio_dir"] = self.store_path(new_abs) if new_abs else new_raw
            target["updated_at"] = now_iso()
            write_json_file(self.books_file, doc)
            return (
                "朗读数据目录与其他书籍共用，已自动改用"
                f"「{target['audio_dir']}」"
            )

    def resolve_audio(self, book: dict) -> Path | None:
        return self.resolve_user_path(book.get("audio_dir"))

    # ---- 按内容指纹找回已下载语料目录 ------------------------------------

    @staticmethod
    def _iter_readaloud_dirs(roots, max_depth: int = 4):
        """在已知目录下找 ``*.readaloud``；遇到语料目录本身不再往下钻。"""
        seen: set[str] = set()
        for root in roots or []:
            if not root:
                continue
            root = Path(root)
            if not root.is_dir():
                continue
            if root.name.endswith(".readaloud"):
                key = str(root.resolve())
                if key not in seen:
                    seen.add(key)
                    yield root.resolve()
                continue
            root_depth = len(root.parts)
            for dirpath, dirnames, _filenames in os.walk(root):
                current = Path(dirpath)
                depth = len(current.parts) - root_depth
                keep: list[str] = []
                for name in dirnames:
                    candidate = current / name
                    if name.endswith(".readaloud"):
                        key = str(candidate.resolve())
                        if key not in seen:
                            seen.add(key)
                            yield candidate.resolve()
                        continue
                    if name.startswith(".") or name in {
                        "__pycache__", "node_modules", "books", "backups",
                    }:
                        continue
                    keep.append(name)
                dirnames[:] = keep if depth + 1 < max_depth else []

    @staticmethod
    def _corpus_index_paths(directory: Path) -> list[Path]:
        paths: list[Path] = []
        root_index = directory / "index.json"
        if root_index.is_file():
            paths.append(root_index)
        voices = directory / "voices"
        if voices.is_dir():
            for child in voices.iterdir():
                if not child.is_dir():
                    continue
                index = child / "index.json"
                if index.is_file():
                    paths.append(index)
        return paths

    @staticmethod
    def _audio_content_fingerprints(content: dict) -> dict:
        def low(value) -> str:
            return str(value or "").strip().lower()

        chapters = content.get("chapters") if isinstance(content, dict) else []
        if isinstance(chapters, dict):
            rows = list(chapters.values())
        elif isinstance(chapters, list):
            rows = chapters
        else:
            rows = []
        chapter_map: dict[int, str] = {}
        for row in rows:
            if not isinstance(row, dict):
                continue
            try:
                index = int(row.get("index"))
            except (TypeError, ValueError):
                continue
            md5_value = low(row.get("md5"))
            if md5_value:
                chapter_map[index] = md5_value
        return {
            "book_md5": low(content.get("book_md5") or content.get("md5")),
            "file_md5": low(content.get("file_md5")),
            "text_md5": low(content.get("text_md5")),
            "chapters": chapter_map,
        }

    def _read_corpus_fingerprints(self, directory: Path) -> list[dict]:
        out: list[dict] = []
        for index_path in self._corpus_index_paths(directory):
            data = read_json_file(index_path, {})
            if not isinstance(data, dict):
                continue
            chapters = data.get("chapters")
            chapter_map: dict[int, str] = {}
            if isinstance(chapters, list):
                for row in chapters:
                    if not isinstance(row, dict):
                        continue
                    try:
                        index = int(row.get("index"))
                    except (TypeError, ValueError):
                        continue
                    md5_value = str(row.get("md5") or "").strip().lower()
                    if md5_value:
                        chapter_map[index] = md5_value
            out.append(
                {
                    "book_md5": str(data.get("book_md5") or data.get("md5") or "").strip().lower(),
                    "file_md5": str(data.get("file_md5") or "").strip().lower(),
                    "text_md5": str(data.get("text_md5") or "").strip().lower(),
                    "chapters": chapter_map,
                }
            )
        return out

    @staticmethod
    def _corpus_match_score(fingerprints: list[dict], content: dict) -> int:
        """返回匹配分值；章节指纹必须按下标全部对齐才作为兜底命中。"""
        wanted = Library._audio_content_fingerprints(content)
        best = 0
        for item in fingerprints:
            score = 0
            if wanted["book_md5"] and item.get("book_md5") == wanted["book_md5"]:
                score = 1000
            elif wanted["file_md5"] and item.get("file_md5") == wanted["file_md5"]:
                score = 900
            elif wanted["text_md5"] and item.get("text_md5") == wanted["text_md5"]:
                score = 800
            else:
                saved = item.get("chapters") or {}
                if saved and wanted["chapters"]:
                    if all(wanted["chapters"].get(index) == md5_value for index, md5_value in saved.items()):
                        score = 500
            if score > best:
                best = score
        return best

    def _adopt_matching_audio_dir(self, book: dict, content: dict | None = None) -> bool:
        """书库记录被删除后重传时，按 md5 把仍留在磁盘上的旧语料目录接回来。

        优先使用当前 ``audio_dir``；只有当前目录没有可识别语料时才扫描旧目录。
        这样不会覆盖用户手工指定的朗读数据目录。
        """
        content = content or book.get("content") or {}
        if not isinstance(content, dict) or not content:
            return False
        current = self.resolve_audio(book)
        if current and current.is_dir():
            current_fps = self._read_corpus_fingerprints(current)
            if self._corpus_match_score(current_fps, content) > 0:
                return False

        book_file = self.resolve_user_path(book.get("book_path"))
        roots: list[Path] = [self.dir]
        if book_file and book_file.parent and book_file.parent != self.dir:
            roots.append(book_file.parent)
        other_audio_dirs: set[str] = set()
        try:
            doc = read_json_file(self.books_file, {"version": 1, "books": []})
            for row in doc.get("books") or []:
                if not isinstance(row, dict) or str(row.get("id")) == str(book.get("id")):
                    continue
                path = self.resolve_audio(row)
                if path:
                    other_audio_dirs.add(str(path))
        except Exception:  # noqa: BLE001
            other_audio_dirs = set()
        candidates: list[tuple[int, int, Path]] = []
        for root_index, root in enumerate(roots):
            # 数据目录可以多级，电子书旁边的 .readaloud 只看直接子目录，避免扫整台机器
            max_depth = 4 if root_index == 0 else 1
            for directory in self._iter_readaloud_dirs([root], max_depth=max_depth):
                if current and directory == current:
                    continue
                if str(directory.resolve()) in other_audio_dirs:
                    continue
                fps = self._read_corpus_fingerprints(directory)
                score = self._corpus_match_score(fps, content)
                if score > 0:
                    try:
                        size = self._tree_size(directory)
                    except OSError:
                        size = 0
                    candidates.append((score, size, directory))
        if not candidates:
            return False
        candidates.sort(key=lambda item: (item[0], item[1], str(item[2])), reverse=True)
        chosen = candidates[0][2]
        book["audio_dir"] = self.store_path(chosen)
        return True

    def repair_audio_links(self) -> int:
        """启动后按内容指纹检查一次书库；把仍留在磁盘上的旧语料目录接回记录。"""
        changed = 0
        with self.lock:
            doc = read_json_file(self.books_file, {"version": 1, "books": []})
            for book in doc.get("books") or []:
                if not isinstance(book, dict):
                    continue
                content = book.get("content")
                if not isinstance(content, dict) or not content:
                    content = self._precompute_identity(book)
                if not content:
                    continue
                try:
                    if self._adopt_matching_audio_dir(book, content):
                        changed += 1
                except Exception:  # noqa: BLE001
                    LOG.warning("修复朗读数据目录失败：%s", book.get("name"), exc_info=True)
            if changed:
                write_json_file(self.books_file, doc)
        return changed

    # ---- 书籍 -----------------------------------------------------------

    @staticmethod
    def _tree_size(root: Path) -> int:
        """目录内所有文件的字节数（朗读数据总大小）。"""
        total = 0
        try:
            for dirpath, _dirnames, filenames in os.walk(root):
                for name in filenames:
                    try:
                        total += os.path.getsize(os.path.join(dirpath, name))
                    except OSError:
                        continue
        except OSError:
            pass
        return total

    def _corpus_duration_ms(self, book: dict, audio: Path, keys: list[str]) -> int:
        """语料总时长：累加各 index.json 中分段记录的 duration_ms。"""
        total = 0
        for key in keys:
            try:
                index = self._read_corpus_index(book, audio, key)
            except ApiError:
                continue
            for chapter in index.get("chapters") or []:
                if not isinstance(chapter, dict):
                    continue
                for chunk in chapter.get("chunks") or []:
                    if isinstance(chunk, dict):
                        total += as_int(chunk.get("duration_ms"), 0)
        return total

    @staticmethod
    def _expected_chapter_sentences(content: dict) -> dict[int, int]:
        """从内容指纹里取每章应有多少句；没有内容指纹时返回空字典。"""
        rows = content.get("chapters") if isinstance(content, dict) else []
        if not isinstance(rows, list):
            return {}
        out: dict[int, int] = {}
        for row in rows:
            if not isinstance(row, dict):
                continue
            try:
                chapter_index = int(row.get("index"))
            except (TypeError, ValueError):
                continue
            if chapter_index >= 0:
                out[chapter_index] = max(0, as_int(row.get("sentences"), 0))
        return out

    @staticmethod
    def _corpus_audio_files(corpus_dir: Path) -> set[str]:
        try:
            names = set(os.listdir(corpus_dir))
        except OSError:
            return set()
        candidates=[name for name in names if CHUNK_JSON_RE.fullmatch(name)
                    and not any(name[:-5]+ext in names for ext in AUDIO_EXTENSIONS)]
        for name in _virtual_coverage_names(corpus_dir,candidates):
            names.update(name[:-5]+ext for ext in AUDIO_EXTENSIONS)
        return names

    @staticmethod
    def _merge_intervals(intervals: list[tuple[int, int]]) -> list[tuple[int, int]]:
        if not intervals:
            return []
        ordered = sorted(intervals)
        merged: list[tuple[int, int]] = [ordered[0]]
        for start, end in ordered[1:]:
            last_start, last_end = merged[-1]
            if start > last_end:
                merged.append((start, end))
            elif end > last_end:
                merged[-1] = (last_start, end)
        return merged

    @staticmethod
    def _chapter_covered_intervals(chapter: dict | None,
                                   names: set[str]) -> list[tuple[int, int]]:
        """这一章本地有效音频覆盖的句子区间（分段 first/count 合并后）。

        只有音频文件与分段 manifest 都在目录里时才计入，避免 index.json 残留
        但文件已经被删掉时误报"全书准备完成"。
        """
        if not isinstance(chapter, dict):
            return []
        intervals: list[tuple[int, int]] = []
        chunks = chapter.get("chunks") if isinstance(chapter.get("chunks"), list) else []
        for chunk in chunks:
            if not isinstance(chunk, dict):
                continue
            file_name = str(chunk.get("file") or "")
            manifest_name = str(chunk.get("manifest") or "")
            if (not file_name or not manifest_name
                    or file_name not in names or manifest_name not in names):
                continue
            first = as_int(chunk.get("first"), 0)
            count = as_int(chunk.get("count"), 0)
            if first < 0 or count <= 0:
                continue
            cursor = first
            for missing in sorted(set(chunk.get("retired_positions",[]))):
                if first <= missing < first+count:
                    if cursor<missing:intervals.append((cursor,missing))
                    cursor=missing+1
            if cursor<first+count:intervals.append((cursor,first+count))
        return Library._merge_intervals(intervals)

    @staticmethod
    def _covered_sentence_count(intervals: list[tuple[int, int]]) -> int:
        return sum(end - start for start, end in intervals)

    @classmethod
    def _chapter_covered_sentences(cls, chapter: dict | None, names: set[str]) -> int:
        return cls._covered_sentence_count(
            cls._chapter_covered_intervals(chapter, names)
        )

    def _local_coverage(self, book: dict, content: dict, audio: Path | None,
                        corpus_indexes: dict[str, dict]) -> dict:
        """按音色算本地句级覆盖，返回所有本地音色并集是否覆盖全书。

        "完整"要求内容指纹里的每一章都有对应的本地分段，且分段覆盖的句子数
        不少于该章应有的句子数；不同音色可以分别覆盖不同章节/句子。
        """
        result = {"full_cover": False, "full_voice": None, "voices": {}}
        expected = self._expected_chapter_sentences(content)
        if not audio or not corpus_indexes or not expected or sum(expected.values()) <= 0:
            return result
        chapter_intervals: dict[int, list[tuple[int, int]]] = {
            chapter_index: [] for chapter_index in expected
        }
        for key, index in corpus_indexes.items():
            if not isinstance(index, dict):
                continue
            chapter_map = self._index_chapter_map(index)
            names = self._corpus_audio_files(self._corpus_dir(audio, key))
            chapters: dict[int, dict] = {}
            full = True
            for chapter_index, expected_sentences in expected.items():
                intervals = self._chapter_covered_intervals(
                    chapter_map.get(chapter_index), names
                )
                chapter_intervals[chapter_index].extend(intervals)
                covered = self._covered_sentence_count(intervals)
                complete = True if expected_sentences <= 0 else covered >= expected_sentences
                if not complete:
                    full = False
                chapters[chapter_index] = {
                    "expected": expected_sentences,
                    "covered": min(covered, expected_sentences),
                    "complete": complete,
                }
            voice = {
                "key": key,
                "voice_id": str(index.get("voice_id") or ""),
                "voice_name": str(index.get("voice_name") or ""),
                "complete": full,
                "chapters": chapters,
                    }
            result["voices"][key] = voice
            if full:
                if result["full_voice"] is None:
                    result["full_voice"] = {
                        "key": key,
                        "voice_id": voice["voice_id"],
                        "voice_name": voice["voice_name"],
                    }
        # "每一句话都有本地朗读语料"按所有本地音色的并集计算：不同音色可以
        # 分别覆盖不同章节/句子；只要内容指纹里的每一章都被并集覆盖完整即可。
        if result["voices"]:
            result["full_cover"] = all(
                expected_sentences <= 0
                or self._covered_sentence_count(
                    self._merge_intervals(chapter_intervals[chapter_index])
                ) >= expected_sentences
                for chapter_index, expected_sentences in expected.items()
            )
        return result

    def _local_corpus_indexes(self, book: dict, audio: Path | None) -> dict[str, dict]:
        if not audio or not audio.is_dir():
            return {}
        keys: list[str] = []
        if self._legacy_has_data(audio):
            keys.append("legacy")
        for directory in self._iter_voice_dirs(audio):
            keys.append(f"{VOICES_DIRNAME}/{directory.name}")
        indexes: dict[str, dict] = {}
        for key in keys:
            try:
                indexes[key] = self._read_corpus_index(book, audio, key)
            except ApiError:
                continue
        return indexes

    def _book_public(self, book: dict, progress_items: dict, *, audio_scan=True, canonical_header=None, audio_cache_only=False, audio_defer_writers=False, audio_payload_sizes=False, audio_stats_out=None, audio_allow_partial_sizes=False, audio_precomputed_stats=None) -> dict:
        raw_book = str(book.get("book_path") or "")
        raw_audio = str(book.get("audio_dir") or "")
        book_abs = self.resolve_user_path(raw_book)
        audio_abs = self.resolve_user_path(raw_audio)
        if canonical_header is not None:
            storage="sqlite"
            size=canonical_header.get("size");stamp=canonical_header.get("revision_ns")
            source_sig=(int(size),int(stamp or 0)) if size is not None else None
        else:
            _source, source_sig = self._public_book_signature(book)
            storage = self.content_storage(book)
        book_exists = canonical_header is not None or source_sig is not None
        audio_exists = bool(audio_abs and audio_abs.is_dir()) if audio_scan else None
        book_in_data = storage == "sqlite" or bool(book_abs and is_within(book_abs, self.dir))
        audio_in_data = bool(audio_abs and is_within(audio_abs, self.dir))
        book_size = None
        book_modified = None
        file_name = book_abs.name if book_abs else (Path(raw_book).name if raw_book else "")
        if source_sig is not None:
            book_size, stamp = source_sig
            book_modified = ts_iso(stamp / 1_000_000_000)
            if storage == "sqlite":
                file_name = str((book.get("content") or {}).get("file_name") or file_name)
        has_data,has_index,legacy_data=False,False,False
        audio_size=audio_duration_ms=0;voice_data_dirs=[]
        coverage={"full_cover":False,"full_voice":None,"voices":{}}
        coverage_known=None;coverage_error="";cache_hits=cache_misses=0
        directory_audio_bytes=pool_logical_bytes=pool_unique_bytes=pool_pack_count=None;pool_size_reason=""
        content=book.get("content") if isinstance(book.get("content"),dict) else {}
        if audio_scan:
            from .stats_cache import inspect
            stats=audio_precomputed_stats if audio_precomputed_stats is not None else inspect(self,book,content,audio_abs,cache_only=audio_cache_only,defer_writers=audio_defer_writers,payload_sizes=audio_payload_sizes,allow_partial_sizes=audio_allow_partial_sizes)
            if audio_stats_out is not None:audio_stats_out.update(stats)
            audio_exists=stats["exists"];has_data=stats["has_data"];has_index=stats["has_index"]
            legacy_data=stats["legacy_data"];voice_data_dirs=stats["voice_dirs"]
            audio_size=stats["size"];audio_duration_ms=stats["duration_ms"];coverage=stats["coverage"]
            coverage_known=stats["known"];coverage_error=stats["errors"][0] if stats["errors"] else ""
            cache_hits=stats["hits"];cache_misses=stats["misses"]
            directory_audio_bytes=stats["directory_audio_bytes"];pool_logical_bytes=stats["pool_logical_bytes"];pool_unique_bytes=stats["pool_unique_bytes"];pool_pack_count=stats["pool_pack_count"];pool_size_reason=stats["pool_size_reason"]
        voice_count = (1 if legacy_data else 0) + len(voice_data_dirs)
        bid = str(book.get("id") or "")
        progress = progress_items.get(f"lib:{bid}") if bid else None
        identity = None
        if content:
            same_file = book_size is not None and int(content.get("file_size") or -1) == int(book_size)
            identity = {
                "book_md5": str(content.get("book_md5") or ""),
                "file_md5": str(content.get("file_md5") or ""),
                "text_md5": str(content.get("text_md5") or ""),
                "md5_version": int(content.get("md5_version") or bookid.MD5_VERSION),
                "chapters": len(content.get("chapters") or []),
                "sentences": int(content.get("sentences") or 0),
                "chars": int(content.get("chars") or 0),
                "updated_at": content.get("updated_at") or "",
                "stale": not same_file,
            }
        from .portable import work_id
        uid = book.get("work_id")
        if not uid and identity and identity["book_md5"]:
            uid = work_id(identity["book_md5"])
        return {
            "id": bid,
            "work_id": uid,
            "name": str(book.get("name") or (book_abs.stem if book_abs else "未命名")),
            "book_path": raw_book,
            "book_path_abs": str(book_abs) if book_abs else "",
            "book_exists": book_exists,
            "content_storage": storage,
            "book_size": book_size,
            "book_modified": book_modified,
            "file_name": file_name,
            "audio_dir": raw_audio,
            "audio_dir_abs": str(audio_abs) if audio_abs else "",
            "audio_exists": audio_exists,
            "audio_has_data": has_data if audio_scan else None,
            "audio_has_index": has_index if audio_scan else None,
            # Compatibility: audio_size has always meant directory file
            # lengths, not logical audio bytes or global SQLite allocation.
            "audio_size": audio_size if audio_scan else None,
            "audio_directory_bytes": audio_size if audio_scan else None,
            "audio_directory_audio_bytes":directory_audio_bytes,
            "audio_pool_logical_bytes":pool_logical_bytes,
            "audio_pool_unique_bytes":pool_unique_bytes,
            "audio_pool_pack_count":pool_pack_count,
            "audio_pool_size_reason":pool_size_reason,
            "audio_duration_ms": audio_duration_ms if audio_scan else None,
            "audio_voice_count": voice_count if audio_scan else None,
            "audio_voice_dirs": voice_data_dirs if audio_scan else None,
            "audio_full_cover": bool(coverage.get("full_cover")) if audio_scan else None,
            "audio_full_cover_voice": coverage.get("full_voice"),
            "audio_coverage_known":coverage_known,
            "audio_coverage_error":coverage_error,
            "audio_cache_hits":cache_hits if audio_scan else None,
            "audio_cache_misses":cache_misses if audio_scan else None,
            "audio_stat": "ready" if audio_scan else "pending",
            "audio_remote_downloadable": False,
            "audio_remote_services": [],
            "book_in_data": book_in_data,
            "audio_in_data": audio_in_data,
            "fully_in_data": book_in_data and audio_in_data,
            "note": str(book.get("note") or ""),
            "created_at": book.get("created_at"),
            "updated_at": book.get("updated_at"),
            "last_opened_at": book.get("last_opened_at"),
            "progress": progress if isinstance(progress, dict) else None,
            "identity": identity,
        }

    @staticmethod
    def _book_sort_key(book: dict) -> str:
        return str(book.get("last_opened_at") or book.get("updated_at") or book.get("created_at") or "")

    @classmethod
    def _ordered_books(cls, books: list, saved_order) -> list:
        """按书架拖动保存的顺序排序；没记录过顺序的书保持默认排序并在前面。"""
        default = sorted(books, key=cls._book_sort_key, reverse=True)
        if not isinstance(saved_order, list):
            return default
        positions: dict[str, int] = {}
        for index, value in enumerate(saved_order):
            book_id = str(value or "")
            if book_id and book_id not in positions:
                positions[book_id] = index
        if not positions:
            return default
        saved = [
            book for book in default
            if str(book.get("id") or "") in positions
        ]
        saved.sort(key=lambda book: positions[str(book.get("id") or "")])
        unsaved = [
            book for book in default
            if str(book.get("id") or "") not in positions
        ]
        return unsaved + saved

    def set_book_order(self, payload: dict) -> dict:
        raw_ids = payload.get("ids") if isinstance(payload, dict) else None
        if not isinstance(raw_ids, list):
            raise ApiError(400, "ids 必须是数组")
        with self.lock:
            doc = read_json_file(self.books_file, {"version": 1, "books": []})
            books = [book for book in (doc.get("books") or []) if isinstance(book, dict)]
            known = {str(book.get("id") or "") for book in books if book.get("id")}
            ordered: list[str] = []
            seen: set[str] = set()
            for value in raw_ids:
                book_id = str(value or "")
                if book_id and book_id in known and book_id not in seen:
                    ordered.append(book_id)
                    seen.add(book_id)
            # 没提交的书保持当前顺序追加到最后，避免一次局部提交打乱其它书。
            for book in self._ordered_books(books, doc.get("book_order")):
                book_id = str(book.get("id") or "")
                if book_id and book_id not in seen:
                    ordered.append(book_id)
                    seen.add(book_id)
            doc["book_order"] = ordered
            doc["version"] = doc.get("version") or 1
            write_json_file(self.books_file, doc)
        return {"ok": True, "ids": ordered}

    # ---- 远端朗读服务是否还有本地没有的语料 -----------------------------

    def _remote_status_snapshot_unlocked(self) -> dict:
        return {
            "scanning": bool(self._remote_scanning),
            "scanned_at": self._remote_status_scanned_at,
            "books": copy.deepcopy(self._remote_status_books),
            "services": copy.deepcopy(self._remote_status_services),
        }

    def remote_status_snapshot(self) -> dict:
        with self._remote_scan_lock:
            return self._remote_status_snapshot_unlocked()

    @staticmethod
    def _apply_remote_status(public: dict, book_status: dict) -> dict:
        entry = book_status.get(str(public.get("id") or "")) or {}
        public["audio_remote_downloadable"] = bool(entry.get("downloadable"))
        public["audio_remote_services"] = copy.deepcopy(entry.get("services") or [])
        return public

    def start_remote_status_scan(self, force: bool = False) -> dict:
        """按需启动后台扫描；管理页轮询本方法返回的快照即可，不会阻塞。"""
        with self._remote_scan_lock:
            now = time.time()
            if self._remote_scanning or (
                not force
                and self._remote_status_ts
                and now - self._remote_status_ts < REMOTE_STATUS_TTL
            ):
                return self._remote_status_snapshot_unlocked()
            self._remote_scanning = True
        threading.Thread(
            target=self._remote_status_worker,
            name="ebook-remote-status",
            daemon=True,
        ).start()
        return self.remote_status_snapshot()

    def remote_availability(self, force: bool = False) -> dict:
        return self.start_remote_status_scan(force=force)

    def _remote_status_worker(self) -> None:
        try:
            self._scan_remote_availability()
        except Exception:  # noqa: BLE001
            LOG.warning("扫描远端朗读数据失败", exc_info=True)
            with self._remote_scan_lock:
                self._remote_status_scanned_at = now_iso()
                self._remote_status_ts = time.time()
        finally:
            with self._remote_scan_lock:
                self._remote_scanning = False

    @staticmethod
    def _remote_extra_from_corpora(data: dict, coverage: dict) -> dict | None:
        """对比 readaloud_corpora 的远端/本地矩阵，找出远端有而本地没有的音色章节。"""
        remote = data.get("remote") if isinstance(data.get("remote"), dict) else {}
        if not remote.get("available") or not remote.get("book_id"):
            return None
        voices = (coverage or {}).get("voices") if isinstance(coverage, dict) else {}
        voices = voices if isinstance(voices, dict) else {}
        chapters = data.get("chapters") if isinstance(data.get("chapters"), list) else []
        extra_chapters: set[int] = set()
        extra_cells = 0
        extra_chunks = 0
        extra_voices: set[str] = set()
        for chapter in chapters:
            if not isinstance(chapter, dict):
                continue
            try:
                chapter_index = int(chapter.get("index"))
            except (TypeError, ValueError):
                continue
            local_cells = [
                row for row in (chapter.get("local") or [])
                if isinstance(row, dict)
            ]
            for cell in chapter.get("voices") or []:
                if not isinstance(cell, dict):
                    continue
                chunks_done = as_int(cell.get("chunks_done"), 0)
                if chunks_done <= 0:
                    continue
                voice_id = str(cell.get("voice_id") or "")
                matched = [
                    row for row in local_cells
                    if not voice_id or str(row.get("voice_id") or "") == voice_id
                ]
                local_complete = False
                for row in matched:
                    key = str(row.get("key") or "")
                    info = voices.get(key) if isinstance(voices.get(key), dict) else {}
                    chapter_info = (info.get("chapters") or {}).get(chapter_index)
                    if isinstance(chapter_info, dict):
                        if chapter_info.get("complete"):
                            local_complete = True
                            break
                    elif as_int(row.get("chunks"), 0) >= chunks_done:
                        local_complete = True
                        break
                if local_complete:
                    continue
                extra_chapters.add(chapter_index)
                extra_cells += 1
                extra_chunks += chunks_done
                if voice_id:
                    extra_voices.add(voice_id)
        if not extra_chapters:
            return None
        return {
            "chapters": sorted(extra_chapters),
            "cells": extra_cells,
            "chunks": extra_chunks,
            "voices": sorted(extra_voices),
        }

    def _scan_remote_availability(self) -> None:
        from .manage_catalog import _row_inputs,active_audio_writers
        _,rows=_row_inputs(self,remember=False)
        services_doc=read_json_file(self.services_file, {"version":1,"services":[]})
        services=[copy.deepcopy(s) for s in services_doc.get("services") or [] if isinstance(s,dict)]
        service_rows=[]
        catalogs={}
        for service in services:
            service_id=str(service.get("id") or "")
            if not service_id:continue
            try:base=normalize_service_url(service.get("url"))
            except ApiError:continue
            row=dict(id=service_id,name=str(service.get("name") or service_id),url=base,is_default=bool(service.get("is_default")))
            # Test each service once; never retry an unavailable service for
            # every book. One live catalogue also replaces repeated listing.
            try:
                catalogs[service_id]=(service,self._remote_books(base,audio_only=True))
                row["available"]=True
            except ApiError as exc:
                row.update(available=False,error=str(exc)[:300])
            service_rows.append(row)
        with self._remote_scan_lock:
            self._remote_status_services=service_rows
        results={}
        for book,header,ready in rows:
            book_id=str(book.get("id") or "")
            if not book_id:continue
            entry=dict(downloadable=False,services=[],revision=(header or {}).get("revision") or book.get("revision"),checked=False)
            # A missing derived canonical identity is unknown, not absence
            # of audio. The bounded details task supplies this summary later.
            identity=(header.get("identity") if header is not None and ready else self._cached_identity(book) if header is None else None)
            if identity and catalogs:
                from .stats_cache import inspect,CachePending
                active,writing=active_audio_writers(self)
                try:
                    if book_id in active:raise CachePending("本书朗读任务运行中")
                    stats=inspect(self,book,identity,cache_only=True)
                except (ApiError,OSError,ValueError,CachePending) as exc:
                    stats=dict(coverage={"voices":{}},local_map={},known=False)
                    entry["error"]=str(exc)[:200]
                coverage=stats["coverage"];local_map=stats["local_map"]
                entry["checked"]=stats["known"]
                # Unknown local data cannot establish a remote difference;
                # avoid fetching per-book matrices during active commits.
                for service in (service_rows if stats["known"] else []):
                    pair=catalogs.get(service["id"])
                    if not pair:
                        entry["checked"]=False
                        continue
                    try:
                        data=self.readaloud_corpora(book_id,service_id=service["id"],
                            _scan_context=(book,identity,local_map,pair[0],pair[1]))
                    except (ApiError,OSError,ValueError):
                        entry["checked"]=False
                        continue
                    if not (data.get("remote") or {}).get("available"):
                        entry["checked"]=False
                        continue
                    extra=self._remote_extra_from_corpora(data,coverage) if stats["known"] else None
                    if extra:entry["services"].append(dict(id=service["id"],name=service["name"],url=service["url"],**extra))
            entry["downloadable"]=bool(entry["services"])
            results[book_id]=entry
            # Publish completed books progressively. Do not let the slowest
            # service hide already established positive results for minutes.
            with self._remote_scan_lock:
                self._remote_status_books[book_id]=entry
        with self._remote_scan_lock:
            self._remote_status_books=results
            self._remote_status_services=service_rows
            self._remote_status_scanned_at=now_iso()
            self._remote_status_ts=time.time()

    def state(self) -> dict:
        with self.lock:
            books_doc = read_json_file(self.books_file, {"version": 1, "books": []})
            services_doc = read_json_file(self.services_file, self._seed_services())
            progress_doc = read_json_file(self.progress_file, {"version": 1, "items": {}})
            bookmarks_doc = read_json_file(self.bookmarks_file, {"version": 1, "items": {}})
            settings_doc = read_json_file(self.settings_file, self._seed_settings())
            progress_items = progress_doc.get("items") if isinstance(progress_doc.get("items"), dict) else {}
            raw_books = [b for b in books_doc.get("books", []) if isinstance(b, dict)]
            # 页面一打开就要能看到 md5：先限时补一部分，剩下的由后台线程继续。
            self._prime_identities(raw_books)
            raw_books = self._ordered_books(raw_books, books_doc.get("book_order"))
            books = [self._book_public(b, progress_items) for b in raw_books]
            remote_books = self.remote_status_snapshot().get("books") or {}
            for book in books:
                self._apply_remote_status(book, remote_books)
            services = [self._service_public(s) for s in services_doc.get("services", []) if isinstance(s, dict)]
            services.sort(key=lambda s: (not bool(s.get("is_default")), str(s.get("created_at") or "")))
            return {
                "app": APP_ID,
                "version": APP_VERSION,
                "server_time": now_iso(),
                "data_dir": str(self.dir),
                "books": books,
                "services": services,
                "progress": progress_items,
                "bookmarks": (
                    bookmarks_doc.get("items")
                    if isinstance(bookmarks_doc.get("items"), dict) else {}
                ),
                "settings": settings_doc,
                "stats": {
                    "books": len(books),
                    "with_audio": sum(1 for b in books if b.get("audio_has_data")),
                    "services": len(services),
                    "missing_books": sum(1 for b in books if not b.get("book_exists")),
                },
            }

    def boot(self) -> dict:
        # The reader only needs the current bookshelf, settings and progress;
        # it loads the selected edition/audio separately and must not wait for
        # a complete local audio tree scan or the shared writer lock.
        from .manage_catalog import directory
        st = directory(self)
        services = st["services"]
        default = next((s for s in services if s.get("is_default")), services[0] if services else None)
        return {
            "version": 1,
            "api_base": "/api/library",
            "manage_url": "/manage",
            "data_dir": st["data_dir"],
            "server_time": st["server_time"],
            "local_ips": local_ipv4s(),
            "services": services,
            "defaultService": default.get("url") if default else "",
            "books": st["books"],
            "progress": st["progress"],
            "bookmarks": st["bookmarks"],
            "settings": st["settings"],
        }

    def get_book_raw(self, book_id: str) -> dict:
        with self.lock:
            doc = read_json_file(self.books_file, {"version": 1, "books": []})
            for book in doc.get("books", []):
                if isinstance(book, dict) and str(book.get("id")) == str(book_id):
                    return copy.deepcopy(book)
        raise ApiError(404, "书库里没有这本书")

    def get_book_public(self, book_id: str) -> dict:
        """Exact selected-book public stats for explicit mutation replies.

        HTTP catalogue GET uses a snapshot; internal callers requiring full
        stats still scan at most this book, outside the global writer lock.
        """
        from .manage_catalog import reader_row,_public
        items=read_json_file(self.progress_file,{"items":{}}).get("items") or {}
        try:row,header,ready=reader_row(self,book_id)
        except ApiError:
            row=self.get_book_raw(book_id);header=None;ready=True
        value=_public(self,row,header,ready,items,scan=True)
        return self._apply_remote_status(value,self.remote_status_snapshot().get("books") or {})

    # ---- 内容指纹（电子书 / 章节 / 句子 md5） ---------------------------

    def _save_book_fields(self, row_id: str, **fields) -> dict:
        """只更新书目记录里的指定字段（用于缓存内容 md5 / 服务端 book_id）。"""
        with self.lock:
            doc = read_json_file(self.books_file, {"version": 1, "books": []})
            for book in doc.get("books") or []:
                if isinstance(book, dict) and str(book.get("id")) == str(row_id):
                    book.update(fields)
                    write_json_file(self.books_file, doc)
                    return copy.deepcopy(book)
        raise ApiError(404, "书库里没有这本书")

    def content_storage(self, book: dict) -> str:
        return "file"

    def book_bytes(self, book: dict) -> bytes:
        path = self.resolve_user_path(book.get("book_path"))
        if not path or not path.is_file():
            raise ApiError(404, "电子书文件不存在")
        try:
            return path.read_bytes()
        except OSError as exc:
            raise ApiError(500, f"读取电子书失败：{exc}") from exc

    def has_book_content(self, book: dict) -> bool:
        return self._content_signature(book)[1] is not None

    def _public_book_signature(self, book: dict):
        return self._content_signature(book)

    def _prepare_new_book(self, entry, prepared=None):
        pass

    def _prepare_book_update(self, entry, original, payload):
        pass

    def _import_book_files(self, files_root, books):
        return False

    def import_book_bytes(self, raw: bytes, name: str, **payload):
        target = self._save_downloaded_ebook(name, raw)
        return self.add_book(dict(payload, name=name, book_path=self.store_path(target)))

    def _content_signature(self, book: dict):
        path = self.resolve_user_path(book.get("book_path"))
        if path is None or not path.is_file():
            return path, None
        try:
            stat = path.stat()
        except OSError:
            return path, None
        return path, (int(stat.st_size), int(stat.st_mtime_ns))

    def _load_content(self, book: dict, refresh: bool = False) -> dict:
        """读取电子书并算三级 md5（按文件大小 + mtime 缓存，不重复解析大文件）。"""
        book_id = str(book.get("id") or "")
        path, sig = self._content_signature(book)
        if path is None:
            raise ApiError(400, "这本书还没有登记电子书文件")
        if sig is None:
            raise ApiError(404, "电子书文件不存在，无法计算内容 md5")
        if book_id:
            with self.lock:
                cached = self._content_cache.get(book_id)
            if (
                cached
                and not refresh
                and cached.get("sig") == sig
                and int((cached.get("summary") or {}).get("md5_version") or 0)
                == bookid.MD5_VERSION
                and (cached.get("summary") or {}).get("splitter_version") == bookid.SPLITTER_VERSION
            ):
                return cached
        raw = self.book_bytes(book)
        text = bookid.decode_book_bytes(raw)
        built = bookid.book_identity_for(
            text, str(book.get("name") or ""), bookid.md5_hex(raw)
        )
        summary = dict(built["summary"])
        summary.update(
            {
                "identity_version": bookid.MD5_VERSION,
                "file_size": sig[0],
                "file_mtime_ns": sig[1],
                "file_name": path.name,
                "updated_at": now_iso(),
                "book_id_candidate": built["book_id"],
            }
        )
        payload = {
            "sig": sig,
            "summary": summary,
            "chapters": built["chapters"],
            "parsed": built["parsed"],
            "book_id": built["book_id"],
            "text": text,
        }
        if book_id:
            with self.lock:
                self._content_cache[book_id] = payload
            self._save_book_fields(book_id, content=summary)
        return payload

    def book_content_identity(self, book: dict, refresh: bool = False) -> dict:
        summary = dict(self._load_content(book, refresh=refresh)["summary"])
        token = str(summary.get("book_md5") or "")
        if token:
            summary["book_id_candidate"] = bookid.book_id_from_md5(token)
        return summary

    @staticmethod
    def _cached_identity(book: dict) -> dict:
        content = book.get("content") if isinstance(book.get("content"), dict) else {}
        if (
            content.get("book_md5")
            and (int(content.get("md5_version") or 1) != bookid.MD5_VERSION
                 or content.get("splitter_version") != bookid.SPLITTER_VERSION)
        ):
            return {}
        out = dict(content) if content.get("book_md5") else {}
        token = str(out.get("book_md5") or "")
        if token:
            out["book_id_candidate"] = bookid.book_id_from_md5(token)
        return out

    def _identity_from_corpus(self, book: dict) -> dict:
        """电子书文件不在时，从本地朗读语料（index.json）里恢复内容指纹。"""
        audio = self.resolve_audio(book)
        if audio is None or not audio.is_dir():
            return {}
        keys: list[str] = []
        if self._legacy_has_data(audio):
            keys.append("legacy")
        keys.extend(f"{VOICES_DIRNAME}/{path.name}" for path in self._iter_voice_dirs(audio))
        for key in keys:
            try:
                index = self._read_corpus_index(book, audio, key)
            except ApiError:
                continue
            book_md5 = str(index.get("book_md5") or "")
            if not book_md5:
                continue
            chapters = []
            for row in index.get("chapters") or []:
                if not isinstance(row, dict):
                    continue
                try:
                    chapter_index = int(row.get("index"))
                except (TypeError, ValueError):
                    continue
                chapters.append(
                    {
                        "index": chapter_index,
                        "title": str(row.get("title") or ""),
                        "md5": str(row.get("md5") or ""),
                        "chars": 0,
                        "sentences": 0,
                    }
                )
            if not chapters:
                continue
            return {
                "md5_version": bookid.MD5_VERSION,
                "book_md5": book_md5,
                "file_md5": str(index.get("file_md5") or ""),
                "text_md5": str(index.get("text_md5") or ""),
                "chapters": sorted(chapters, key=lambda row: row["index"]),
                "chapter_count": len(chapters),
                "sentences": 0,
                "chars": 0,
                "book_id_candidate": bookid.book_id_from_md5(book_md5),
                "source": "corpus",
                "cached": True,
                "stale": True,
            }
        return {}

    def identity_for_book(self, book: dict, refresh: bool = False) -> tuple[dict, str]:
        """返回 (内容指纹, 错误说明)；文件暂时不可访问时退回上次缓存的 md5。"""
        try:
            return self.book_content_identity(book, refresh=refresh), ""
        except ApiError as exc:
            prior = book.get("content") if isinstance(book.get("content"), dict) else {}
            cached = self._cached_identity(book) or self._identity_from_corpus(book)
            if not cached and prior.get("book_md5"):
                cached = dict(prior)
            if cached:
                cached["cached"] = True
                cached["stale"] = True
                source = "朗读数据索引" if cached.get("source") == "corpus" else "上次缓存的 md5"
                return cached, f"{exc.message}（使用{source}，请检查电子书路径）"
            return {}, exc.message

    def _precompute_identity(self, book: dict) -> dict:
        """算并缓存一本书的内容 md5（供卡片/接口直接显示）。"""
        try:
            payload = self._load_content(book)
        except ApiError:
            return {}
        except Exception:  # noqa: BLE001
            LOG.warning("计算 %s 的内容 md5 失败", book.get("name"), exc_info=True)
            return {}
        summary = payload.get("summary") or {}
        if summary:
            book["content"] = summary
        return summary

    def start_identity_scan(self) -> None:
        """后台把还没算过 md5 的书补一遍，页面刷新后就能看到。"""
        if getattr(self, "_identity_scan_started", False):
            return
        self._identity_scan_started = True
        threading.Thread(
            target=self._identity_scan, name="ebook-identity-scan", daemon=True
        ).start()

    def _identity_scan(self) -> None:
        try:
            doc = read_json_file(self.books_file, {"version": 1, "books": []})
            for book in doc.get("books") or []:
                if not isinstance(book, dict) or self._cached_identity(book):
                    continue
                try:
                    self._load_content(book)
                except ApiError:
                    continue
                except Exception:  # noqa: BLE001
                    LOG.warning(
                        "后台计算内容 md5 失败：%s", book.get("name"), exc_info=True
                    )
            # 书库记录删过、但旧 .readaloud 还在时，按 md5 接回已有语料目录
            self.repair_audio_links()
        except Exception:  # noqa: BLE001
            LOG.warning("后台内容 md5 扫描失败", exc_info=True)

    def _prime_identities(self, books: list, budget: float = 2.0) -> None:
        """页面加载时同步补一部分（限时），避免等后台扫描才看到 md5。"""
        deadline = time.time() + max(0.0, float(budget))
        for book in books or []:
            if not isinstance(book, dict) or self._cached_identity(book):
                continue
            if time.time() > deadline:
                break
            try:
                summary = self._load_content(book)["summary"]
            except (ApiError, KeyError):
                continue
            except Exception:  # noqa: BLE001
                continue
            book["content"] = summary

    def get_book_identity(self, book_id: str, refresh: bool = False) -> dict:
        book = self.get_book_raw(book_id)
        summary, error = self.identity_for_book(book, refresh=refresh)
        return {
            "book": self.get_book_public(book_id),
            "identity": summary,
            "chapters": summary.get("chapters") or [],
            "book_id_candidate": summary.get("book_id_candidate") or "",
            "error": error,
        }

    def add_book(self, payload: dict, *, prepared=None) -> dict:
        raw_path = clean_text(payload.get("book_path"), 2000)
        if not raw_path:
            raise ApiError(400, "电子书路径不能为空")
        book_abs = self.resolve_user_path(raw_path)
        if not book_abs:
            raise ApiError(400, "电子书路径无效")
        name = clean_text(payload.get("name"), 300) or (book_abs.stem if book_abs else "未命名")
        audio_raw = clean_text(payload.get("audio_dir"), 2000)
        note = clean_text(payload.get("note"), 2000)
        adopted = False
        with self.lock:
            doc = read_json_file(self.books_file, {"version": 1, "books": []})
            books = doc.setdefault("books", [])
            for existing in books:
                if not isinstance(existing, dict):
                    continue
                if self.resolve_user_path(existing.get("book_path")) == book_abs:
                    raise ApiError(
                        409,
                        f"这本书已经在书库里：{existing.get('name') or raw_path}",
                        {"book": self._book_public(existing, {})},
                    )
            explicit_audio = bool(audio_raw)
            if not audio_raw:
                audio_raw = self.default_audio_dir(name)
            audio_abs = self.resolve_user_path(audio_raw)
            used_audio = {
                str(self.resolve_user_path(row.get("audio_dir")) or "")
                for row in books
                if isinstance(row, dict) and self.resolve_user_path(row.get("audio_dir"))
            }
            if audio_abs and str(audio_abs) in used_audio:
                owner = next(
                    (
                        row for row in books
                        if isinstance(row, dict)
                        and str(self.resolve_user_path(row.get("audio_dir")) or "") == str(audio_abs)
                    ),
                    None,
                )
                if explicit_audio:
                    raise ApiError(
                        409,
                        f"朗读数据目录已被《{(owner or {}).get('name') or '另一本书'}》使用，"
                        "请换一个目录",
                    )
                audio_raw = self._unique_audio_dir(name, used_audio)
                audio_abs = self.resolve_user_path(audio_raw)
            created = now_iso()
            entry = {
                "id": new_id("bk"),
                "name": name,
                "book_path": self.store_path(book_abs) if book_abs else raw_path,
                "audio_dir": self.store_path(audio_abs) if audio_abs else audio_raw,
                "note": note,
                "created_at": created,
                "updated_at": created,
                "last_opened_at": None,
            }
            self._prepare_new_book(entry, prepared)
            books.append(entry)
            doc["version"] = doc.get("version") or 1
            write_json_file(self.books_file, doc)
            self._precompute_identity(entry)
            # 记录被删后重新上传：如果旧 .readaloud 还在磁盘上，按内容 md5 接回来
            if self._adopt_matching_audio_dir(entry, entry.get("content")):
                adopted = True
                write_json_file(self.books_file, doc)
            progress_doc = read_json_file(self.progress_file, {"version": 1, "items": {}})
            items = progress_doc.get("items") if isinstance(progress_doc.get("items"), dict) else {}
            public = self._book_public(entry, items)

        warnings = []
        if not public["book_exists"]:
            warnings.append("电子书文件不存在，阅读前请确认路径")
        if public["audio_exists"] and not public["audio_has_data"]:
            warnings.append("朗读数据目录存在，但里面还没有朗读数据")
        return {"book": public, "warnings": warnings, "audio_reused": adopted}

    @staticmethod
    def _identity_match_score(identity: dict, other: dict) -> tuple[int, str]:
        """整本书签名匹配：book_md5 > file_md5 > text_md5。"""
        if not isinstance(identity, dict) or not isinstance(other, dict):
            return 0, ""
        for field, score in (("book_md5", 1000), ("file_md5", 900), ("text_md5", 800)):
            wanted = str(identity.get(field) or "").strip().lower()
            saved = str(other.get(field) or "").strip().lower()
            if wanted and wanted == saved:
                return score, field
        return 0, ""

    def find_matching_book(self, identity: dict) -> tuple[dict | None, str]:
        """按内容签名在书库里找已收录的电子书；返回 (原始书目记录, 匹配字段)。"""
        wanted = identity if isinstance(identity, dict) else {}
        if not any(
            str(wanted.get(field) or "").strip()
            for field in ("book_md5", "file_md5", "text_md5")
        ):
            return None, ""
        with self.lock:
            doc = read_json_file(self.books_file, {"version": 1, "books": []})
            books = [
                copy.deepcopy(book)
                for book in (doc.get("books") or [])
                if isinstance(book, dict)
            ]
        best_key = None
        best_book = None
        best_field = ""
        for book in books:
            # 优先用书目里缓存的签名，避免每次上传都把整库电子书重新解析一遍；
            # 文件大小或 mtime 变了再重算。
            other = self._cached_identity(book)
            if other:
                _path, sig = self._content_signature(book)
                same_file = (
                    sig is None
                    or (
                        other.get("file_size") is not None
                        and int(other.get("file_size") or -1) == int(sig[0])
                        and other.get("file_mtime_ns") is not None
                        and int(other.get("file_mtime_ns") or 0) == int(sig[1])
                    )
                )
                if not same_file:
                    other, _error = self.identity_for_book(book, refresh=True)
            else:
                other, _error = self.identity_for_book(book)
            score, field = self._identity_match_score(wanted, other)
            if not score:
                continue
            exists = self.has_book_content(book)
            stamp = str(
                book.get("last_opened_at")
                or book.get("updated_at")
                or book.get("created_at")
                or ""
            )
            key = (score, 1 if exists else 0, stamp)
            if best_key is None or key > best_key:
                best_key = key
                best_book = book
                best_field = field
        return best_book, best_field

    def match_uploaded_file(self, path: Path, name: str = "") -> tuple[dict | None, str]:
        """读取待上传文件并算出内容签名，再与书库中已有电子书比对。"""
        raw = Path(path).read_bytes()
        text = bookid.decode_book_bytes(raw)
        return self.find_matching_book({"text_md5": bookid.text_md5(text)})

    def update_book(self, book_id: str, payload: dict) -> dict:
        with self.lock:
            doc = read_json_file(self.books_file, {"version": 1, "books": []})
            books = doc.setdefault("books", [])
            target = None
            for book in books:
                if isinstance(book, dict) and str(book.get("id")) == str(book_id):
                    target = book
                    break
            if target is None:
                raise ApiError(404, "书库里没有这本书")

            original = copy.deepcopy(target)
            if "name" in payload:
                name = clean_text(payload.get("name"), 300)
                if name:
                    target["name"] = name
            if "book_path" in payload:
                raw_path = clean_text(payload.get("book_path"), 2000)
                if not raw_path:
                    raise ApiError(400, "电子书路径不能为空")
                book_abs = self.resolve_user_path(raw_path)
                for other in books:
                    if other is target or not isinstance(other, dict):
                        continue
                    if self.resolve_user_path(other.get("book_path")) == book_abs:
                        raise ApiError(409, f"另一条记录已经使用了这个路径：{other.get('name')}")
                target["book_path"] = self.store_path(book_abs) if book_abs else raw_path
            if "audio_dir" in payload:
                audio_raw = clean_text(payload.get("audio_dir"), 2000)
                explicit_audio = bool(audio_raw)
                if not audio_raw:
                    audio_raw = self.default_audio_dir(str(target.get("name") or "book"))
                audio_abs = self.resolve_user_path(audio_raw)
                other_audio = {
                    str(self.resolve_user_path(row.get("audio_dir")) or "")
                    for row in books
                    if row is not target and isinstance(row, dict)
                    and self.resolve_user_path(row.get("audio_dir"))
                }
                if audio_abs and str(audio_abs) in other_audio:
                    if explicit_audio:
                        owner = next(
                            (
                                row for row in books
                                if row is not target and isinstance(row, dict)
                                and str(self.resolve_user_path(row.get("audio_dir")) or "")
                                == str(audio_abs)
                            ),
                            None,
                        )
                        raise ApiError(
                            409,
                            f"朗读数据目录已被《{(owner or {}).get('name') or '另一本书'}》使用，"
                            "请换一个目录",
                        )
                    audio_raw = self._unique_audio_dir(
                        str(target.get("name") or "book"), other_audio
                    )
                    audio_abs = self.resolve_user_path(audio_raw)
                target["audio_dir"] = self.store_path(audio_abs) if audio_abs else audio_raw
            if "note" in payload:
                target["note"] = clean_text(payload.get("note"), 2000)
            target["updated_at"] = now_iso()
            self._prepare_book_update(target, original, payload)
            write_json_file(self.books_file, doc)
            # 换了电子书文件（或书名变了会改 book_id 候选）就重算内容 md5
            if "book_path" in payload or "name" in payload:
                target.pop("content", None)
                with self.lock:
                    self._content_cache.pop(str(target.get("id") or ""), None)
                self._precompute_identity(target)
                if "audio_dir" not in payload and self._adopt_matching_audio_dir(
                    target, target.get("content")
                ):
                    write_json_file(self.books_file, doc)
            progress_doc = read_json_file(self.progress_file, {"version": 1, "items": {}})
            items = progress_doc.get("items") if isinstance(progress_doc.get("items"), dict) else {}
            return {"book": self._book_public(target, items)}

    def delete_book(self, book_id: str) -> dict:
        """删除书籍记录，同时删除它的电子书文件和本地朗读数据目录。"""
        with self.lock:
            doc = read_json_file(self.books_file, {"version": 1, "books": []})
            books = doc.get("books") or []
            target = next((b for b in books if isinstance(b, dict) and str(b.get("id")) == str(book_id)), None)
            if target is None:
                raise ApiError(404, "书库里没有这本书")
            warnings: list[str] = []
            deleted: list[str] = []
            other_books = [b for b in books if isinstance(b, dict) and b is not target]
            other_book_paths = {
                str(self.resolve_user_path(other.get("book_path")) or "")
                for other in other_books
            }
            other_audio_paths = {
                str(self.resolve_user_path(other.get("audio_dir")) or "")
                for other in other_books
            }
            book_path = self.resolve_user_path(target.get("book_path"))
            audio_path = self.resolve_audio(target)

            def _safe_target(path: Path, kind: str) -> bool:
                try:
                    resolved = path.resolve()
                except OSError:
                    resolved = path
                parent = self.books_dir if kind == "电子书" else self.readaloud_dir
                if resolved == parent.resolve() or not is_within(resolved, parent):
                    warnings.append(f"{kind}在阅读库专属目录外，仅解除登记，保留原文件")
                    return False
                # 拒绝删除根目录、用户主目录，以及包含整个数据目录的路径。
                if resolved == Path(resolved.anchor) or resolved == Path.home().resolve():
                    warnings.append(f"拒绝删除{kind}：路径指向根目录或用户主目录")
                    return False
                if is_within(self.dir, resolved):
                    warnings.append(f"拒绝删除{kind}：路径包含整个数据目录")
                    return False
                return True

            if book_path and self.content_storage(target) != "sqlite":
                key = str(book_path)
                if key in other_book_paths:
                    warnings.append("其他书籍记录仍在使用这个电子书文件，未删除文件")
                elif book_path.is_file():
                    if _safe_target(book_path, "电子书"):
                        try:
                            book_path.unlink()
                            deleted.append(key)
                        except OSError as exc:
                            warnings.append(f"删除电子书失败：{exc}")
                elif book_path.exists():
                    warnings.append("电子书路径不是文件，未删除")

            if audio_path:
                key = str(audio_path)
                protected_audio_dirs = {
                    str(self.readaloud_dir.resolve()),
                    str(self.books_dir.resolve()),
                    str(self.backups_dir.resolve()),
                }
                nested_other = any(
                    other and other != key and is_within(Path(other), audio_path)
                    for other in (other_book_paths | other_audio_paths)
                )
                if key in other_audio_paths:
                    warnings.append("其他书籍记录仍在使用这个朗读数据目录，未删除目录")
                elif str(audio_path.resolve()) in protected_audio_dirs or nested_other:
                    warnings.append("朗读数据目录包含其他书籍的文件或整个朗读数据根目录，未删除目录")
                elif _protected_pool_directory(audio_path, recursive=True):
                    warnings.append("朗读数据目录指向或包含全局共享池，保留原文件")
                elif audio_path.is_dir():
                    if _safe_target(audio_path, "朗读数据"):
                        pool_rows = _owned_pool_manifests(audio_path)
                        try:
                            shutil.rmtree(audio_path)
                            deleted.append(key)
                        except OSError as exc:
                            warnings.append(f"删除朗读数据失败：{exc}")
                        finally:
                            # A partially failed rmtree may still have removed individual manifests.
                            _release_removed_pool_manifests(pool_rows)
                elif audio_path.exists():
                    warnings.append("朗读数据路径不是文件夹，未删除目录")

            public = self._book_public(target, {})
            doc["books"] = [b for b in books if b is not target]
            write_json_file(self.books_file, doc)
            progress_doc = read_json_file(self.progress_file, {"version": 1, "items": {}})
            items = progress_doc.get("items")
            if isinstance(items, dict):
                items.pop(f"lib:{book_id}", None)
                write_json_file(self.progress_file, progress_doc, backup=False)
            bookmarks_doc = read_json_file(self.bookmarks_file, {"version": 1, "items": {}})
            bookmark_items = bookmarks_doc.get("items")
            if isinstance(bookmark_items, dict) and bookmark_items.pop(f"lib:{book_id}", None) is not None:
                write_json_file(self.bookmarks_file, bookmarks_doc, backup=False)
            with self.lock:
                self._content_cache.pop(str(book_id), None)
            with self._remote_scan_lock:
                self._remote_status_books.pop(str(book_id), None)
                self._remote_status_ts = 0.0
            return {
                "ok": True,
                "deleted": book_id,
                "book": public,
                "deleted_paths": deleted,
                "warnings": warnings,
            }

    @staticmethod
    def _unique_target(directory: Path, name: str) -> Path:
        directory.mkdir(parents=True, exist_ok=True)
        base = Path(name).name or "item"
        target = directory / base
        if not target.exists():
            return target
        stem, suffix = target.stem, target.suffix
        index = 1
        while True:
            candidate = directory / f"{stem}-{index}{suffix}"
            if not candidate.exists():
                return candidate
            index += 1

    def consolidate_book(self, book_id: str, move_book: bool = True, move_audio: bool = True) -> dict:
        """把电子书和朗读数据移到 data/ 下，并更新书库里的路径。"""
        self._check_pool_migration_idle()
        moved: list[dict] = []
        skipped: list[dict] = []
        warnings: list[str] = []
        with self.lock:
            doc = read_json_file(self.books_file, {"version": 1, "books": []})
            books = doc.get("books") or []
            target = next((b for b in books if isinstance(b, dict) and str(b.get("id")) == str(book_id)), None)
            if target is None:
                raise ApiError(404, "书库里没有这本书")

            changed = False

            if move_book:
                book_path = self.resolve_user_path(target.get("book_path"))
                if self.content_storage(target) == "sqlite":
                    skipped.append({"kind": "book", "reason": "正文已存储在阅读数据库", "path": str(self.dir)})
                elif not book_path or not book_path.is_file():
                    skipped.append({"kind": "book", "reason": "电子书文件不存在",
                                    "path": str(book_path) if book_path else ""})
                elif is_within(book_path, self.dir):
                    skipped.append({"kind": "book", "reason": "已经在项目数据目录内",
                                    "path": str(book_path)})
                else:
                    dest = self._unique_target(self.books_dir, book_path.name)
                    try:
                        shutil.move(str(book_path), str(dest))
                        try:
                            os.chmod(dest, 0o644)
                        except OSError:
                            pass
                        target["book_path"] = self.store_path(dest)
                        changed = True
                        moved.append({"kind": "book", "from": str(book_path), "to": str(dest)})
                    except OSError as exc:
                        warnings.append(f"移动电子书失败：{exc}")

            if move_audio:
                audio_path = self.resolve_audio(target)
                if not audio_path or not audio_path.exists():
                    skipped.append({"kind": "audio", "reason": "朗读数据目录不存在",
                                    "path": str(audio_path) if audio_path else ""})
                elif not audio_path.is_dir():
                    skipped.append({"kind": "audio", "reason": "朗读数据路径不是文件夹",
                                    "path": str(audio_path)})
                elif is_within(audio_path, self.dir):
                    skipped.append({"kind": "audio", "reason": "已经在项目数据目录内",
                                    "path": str(audio_path)})
                elif _protected_pool_directory(audio_path, recursive=True) or _owned_pool_manifests(audio_path):
                    skipped.append({"kind": "audio", "reason": "共享语料路径绑定，暂不可移动；请保留原目录",
                                    "path": str(audio_path)})
                else:
                    name = audio_path.name or (safe_filename(str(target.get("name") or "book")) + ".readaloud")
                    dest = self._unique_target(self.readaloud_dir, name)
                    try:
                        shutil.move(str(audio_path), str(dest))
                        try:
                            os.chmod(dest, 0o755)
                        except OSError:
                            pass
                        target["audio_dir"] = self.store_path(dest)
                        changed = True
                        moved.append({"kind": "audio", "from": str(audio_path), "to": str(dest)})
                    except OSError as exc:
                        warnings.append(f"移动朗读数据失败：{exc}")

            if changed:
                target["updated_at"] = now_iso()
                write_json_file(self.books_file, doc)
                if any(item.get("kind") == "book" for item in moved):
                    target.pop("content", None)
                    with self.lock:
                        self._content_cache.pop(str(target.get("id") or ""), None)
                    self._precompute_identity(target)
            elif not move_book and not move_audio:
                warnings.append("没有选择要移动的内容")

            progress_doc = read_json_file(self.progress_file, {"version": 1, "items": {}})
            items = progress_doc.get("items") if isinstance(progress_doc.get("items"), dict) else {}
            return {
                "ok": True,
                "book": self._book_public(target, items),
                "moved": moved,
                "skipped": skipped,
                "warnings": warnings,
            }

    def schedule_mark_opened(self, book_id: str) -> None:
        """Coalesce reader recency updates without blocking the HTML/edition request."""
        with self.sync_guard:
            pending=getattr(self,"_opened_pending",None)
            if pending is None:pending=self._opened_pending={}
            pending[str(book_id)]=now_iso()
            if getattr(self,"_opened_worker",False):return
            self._opened_worker=True
        def worker():
            while True:
                with self.sync_guard:
                    if not pending:self._opened_worker=False;return
                    key=next(iter(pending));pending.pop(key,None)
                try:self.mark_opened(key)
                except Exception:LOG.warning("记录最近阅读时间失败",exc_info=True)
        threading.Thread(target=worker,name="reader-opened",daemon=True).start()

    def mark_opened(self, book_id: str) -> None:
        with self.lock:
            doc = read_json_file(self.books_file, {"version": 1, "books": []})
            for book in doc.get("books", []):
                if isinstance(book, dict) and str(book.get("id")) == str(book_id):
                    book["last_opened_at"] = now_iso()
                    write_json_file(self.books_file, doc)
                    return

    # ---- 朗读数据 -------------------------------------------------------

    def _readaloud_audio_dir(self, book: dict) -> Path:
        path = self.resolve_audio(book)
        if not path or not path.is_dir():
            raise ApiError(404, "这本书的朗读数据目录不存在或还没创建")
        return path

    # 朗读数据可以按音色分成多个“语料目录”：
    #   <audio_dir>/                       旧版平铺目录，视为一个语料（legacy）
    #   <audio_dir>/voices/<音色目录>/     每个音色一个独立目录，互不覆盖
    # 每个语料目录里的文件格式与旧版一致（index.json + cXXXX-XXX.wav/.json）。

    @staticmethod
    def _legacy_has_data(audio: Path) -> bool:
        index_path = audio / "index.json"
        if index_path.is_file():
            try:
                with open(index_path, "r", encoding="utf-8") as fh:
                    doc = json.load(fh)
                if isinstance(doc, dict) and isinstance(doc.get("chapters"), list) and doc["chapters"]:
                    return True
            except (OSError, json.JSONDecodeError):
                pass
        try:
            for entry in os.scandir(audio):
                if entry.is_file() and CHUNK_JSON_RE.match(entry.name):
                    return True
        except OSError:
            pass
        return False

    @staticmethod
    def _iter_voice_dirs(audio: Path) -> list[Path]:
        root = audio / VOICES_DIRNAME
        try:
            dirs = [Path(entry.path) for entry in os.scandir(root) if entry.is_dir()]
        except OSError:
            return []
        return sorted(dirs, key=lambda path: path.name)

    @staticmethod
    def _corpus_voice(corpus_dir: Path, fallback_name: str = "默认音色") -> tuple[str, str]:
        """读语料目录里记录的音色；优先 index.json，其次第一个分段 manifest。"""
        voice_id = ""
        voice_name = ""
        index_path = corpus_dir / "index.json"
        if index_path.is_file():
            try:
                with open(index_path, "r", encoding="utf-8") as fh:
                    doc = json.load(fh)
                if isinstance(doc, dict):
                    voice_id = str(doc.get("voice_id") or "").strip()
                    voice_name = str(doc.get("voice_name") or "").strip()
            except (OSError, json.JSONDecodeError):
                pass
        if voice_id and voice_name:
            return voice_id, voice_name
        try:
            entries = sorted(
                (entry for entry in os.scandir(corpus_dir)
                 if entry.is_file() and CHUNK_JSON_RE.match(entry.name)),
                key=lambda entry: entry.name,
            )
        except OSError:
            entries = []
        for entry in entries[:50]:
            try:
                with open(entry.path, "r", encoding="utf-8") as fh:
                    manifest = json.load(fh)
            except (OSError, json.JSONDecodeError):
                continue
            if not isinstance(manifest, dict):
                continue
            voice_id = voice_id or str(manifest.get("voice_id") or "").strip()
            voice_name = voice_name or str(manifest.get("voice_name") or "").strip()
            if voice_id and voice_name:
                break
        return voice_id, voice_name or fallback_name

    def _corpus_dir(self, audio: Path, voice_key: str = "") -> Path:
        """把 API 里的 voice_key 解析成语料目录，并做路径穿越检查。"""
        key = str(voice_key or "").strip()
        if not key or key == "legacy":
            return audio
        name = key[len(VOICES_DIRNAME) + 1:] if key.startswith(VOICES_DIRNAME + "/") else key
        if (not name or name in (".", "..") or "/" in name or "\\" in name
                or "\x00" in name or name != Path(name).name):
            raise ApiError(400, "音色目录名不合法")
        path = audio / VOICES_DIRNAME / name
        if not is_within(path, audio / VOICES_DIRNAME):
            raise ApiError(403, "音色目录不在朗读数据目录内")
        return path

    def _default_corpus_key(self, audio: Path) -> str:
        if self._legacy_has_data(audio):
            return "legacy"
        dirs = self._iter_voice_dirs(audio)
        return f"{VOICES_DIRNAME}/{dirs[0].name}" if dirs else ""

    def _scan_corpus_index(self, book: dict, corpus_dir: Path, voice_key: str, *, verified_virtual_names=None) -> dict:
        chapters: dict[int, list[dict]] = {}
        scanned = 0
        try:
            entries = list(os.scandir(corpus_dir))
        except OSError as exc:
            raise ApiError(500, f"无法读取朗读数据目录：{exc}") from exc
        for entry in sorted(entries, key=lambda e: e.name):
            if not entry.is_file():
                continue
            match = CHUNK_JSON_RE.match(entry.name)
            if not match:
                continue
            scanned += 1
            if scanned > 5000:
                break
            base = entry.name[:-5]
            try:
                with open(entry.path, "r", encoding="utf-8") as fh:
                    manifest = json.load(fh)
                if not isinstance(manifest, dict):
                    continue
                chapter = int(manifest.get("chapter", match.group(1)))
                chunk = int(manifest.get("chunk", match.group(2)))
            except (OSError, ValueError, TypeError, json.JSONDecodeError):
                continue
            # 优先按 manifest 里记录的 ext/format 找音频，其次是历史扩展名顺序。
            # 转码时新音频先落盘、旧音频稍后才删；按 manifest 选可以避免把旧 WAV 当成当前音频。
            audio_file = None
            preferred_ext = ""
            raw_ext = str(manifest.get("ext") or "").strip().lower().lstrip(".")
            if raw_ext and ("." + raw_ext) in AUDIO_EXTENSIONS:
                preferred_ext = "." + raw_ext
            elif manifest.get("format"):
                preferred_ext = audio_ext_for_format(manifest.get("format"))
            if preferred_ext:
                candidate = corpus_dir / (base + preferred_ext)
                if candidate.is_file():
                    audio_file = candidate
            if audio_file is None:
                for ext in AUDIO_EXTENSIONS:
                    candidate = corpus_dir / (base + ext)
                    if candidate.is_file():
                        audio_file = candidate
                        break
            virtual = (manifest if verified_virtual_names is not None and
                       any(base+ext in verified_virtual_names for ext in AUDIO_EXTENSIONS)
                       else virtual_chunk(Path(entry.path), manifest) if verified_virtual_names is None else None) if audio_file is None else None
            if audio_file is None and virtual is None:
                continue
            if virtual is not None:
                audio_file = corpus_dir / (base + ".wav")
                audio_size = as_int(manifest.get("bytes"), 0)
            else:
                try:
                    audio_size = audio_file.stat().st_size
                except OSError:
                    audio_size = 0
            sample = ""
            segments = manifest.get("segments")
            if isinstance(segments, list) and segments and isinstance(segments[0], dict):
                sample = str(segments[0].get("text") or "")[:200]
            chapters.setdefault(chapter, []).append({
                "index": chunk,
                "first": as_int(manifest.get("first"), 0),
                "count": as_int(manifest.get("count"), 0),
                "duration_ms": as_int(manifest.get("duration_ms"), 0),
                "bytes": as_int(manifest.get("bytes"), audio_size),
                "file": audio_file.name,
                "manifest": entry.name,
                "sample": sample,
                "voice_id": str(manifest.get("voice_id") or ""),
                "voice_name": str(manifest.get("voice_name") or ""),
            })
        if not chapters:
            raise ApiError(404, "这个音色的朗读数据目录里没有 index.json，也没有可用的分段文件")
        rows = []
        for chapter in sorted(chapters):
            chunks = sorted(chapters[chapter], key=lambda c: c["index"])
            rows.append({
                "index": chapter,
                "title": f"第{chapter + 1}章",
                "sample": chunks[0].get("sample", ""),
                "chunks": chunks,
            })
        voice_id, voice_name = self._corpus_voice(corpus_dir)
        return {
            "version": 1,
            "book_id": None,
            "name": book.get("name"),
            "voice_id": voice_id,
            "voice_name": voice_name,
            "voice_key": voice_key,
            "created_at": now_iso(),
            "source": "scanned",
            "_source": "scanned",
            "chapters": rows,
        }

    def _read_corpus_index(self, book: dict, audio: Path, voice_key: str, *, verified_virtual_names=None) -> dict:
        corpus_dir = self._corpus_dir(audio, voice_key)
        key = voice_key if voice_key else "legacy"
        index_path = corpus_dir / "index.json"
        index = None
        if index_path.is_file():
            try:
                with open(index_path, "r", encoding="utf-8") as fh:
                    loaded = json.load(fh)
                if isinstance(loaded, dict) and isinstance(loaded.get("chapters"), list) \
                        and loaded["chapters"]:
                    index = copy.deepcopy(loaded)
                    index["_source"] = "index"
            except (OSError, json.JSONDecodeError) as exc:
                LOG.warning("index.json 读取失败，改为扫描分段：%s", exc)
        if index is None:
            if not corpus_dir.is_dir():
                raise ApiError(404, "这个音色的朗读数据目录不存在")
            index = self._scan_corpus_index(book, corpus_dir, key, verified_virtual_names=verified_virtual_names)
        expected=(book.get("content") or {}).get("book_md5") or book.get("book_md5")
        stored=index.get("book_md5")
        if expected and stored and stored!=expected:raise ApiError(409,"朗读索引属于不同分句版本，禁止播放",{"historical_scope":bool(re.fullmatch(r"[0-9a-f]{32}",str(stored)))})
        if book.get("remote_split") and expected and (not stored or index.get("book_id")!=(book.get("content",{}).get("book_id_candidate") or book.get("book_id"))):raise ApiError(409,"朗读索引不属于当前分句合同，禁止播放")
        index.setdefault("name", book.get("name"))
        index["voice_key"] = key
        index["legacy"] = key == "legacy"
        voice_id = str(index.get("voice_id") or "").strip()
        voice_name = str(index.get("voice_name") or "").strip()
        if not voice_id or not voice_name:
            detected_id, detected_name = self._corpus_voice(corpus_dir)
            voice_id = voice_id or detected_id
            voice_name = voice_name or detected_name
        index["voice_id"] = voice_id
        index["voice_name"] = voice_name
        for chapter in index.get("chapters") or []:
            if not isinstance(chapter, dict):
                continue
            chapter.setdefault("voice_id", voice_id)
            chapter.setdefault("voice_name", voice_name)
            for chunk in chapter.get("chunks") or []:
                if isinstance(chunk, dict):
                    chunk.setdefault("voice_id", voice_id)
                    chunk.setdefault("voice_name", voice_name)
        return index

    def readaloud_voices(self, book: dict) -> dict:
        """列出这本书本地已有的所有音色语料。"""
        audio = self._readaloud_audio_dir(book)
        keys: list[str] = []
        if self._legacy_has_data(audio):
            keys.append("legacy")
        for directory in self._iter_voice_dirs(audio):
            keys.append(f"{VOICES_DIRNAME}/{directory.name}")
        if not keys:
            raise ApiError(404, "朗读数据目录里还没有任何音色的朗读数据")
        voices = []
        for key in keys:
            try:
                index = self._read_corpus_index(book, audio, key)
            except ApiError:
                continue
            chapters = index.get("chapters") or []
            chunk_count = 0
            byte_count = 0
            for chapter in chapters:
                if not isinstance(chapter, dict):
                    continue
                chunks = chapter.get("chunks") or []
                chunk_count += len(chunks)
                for chunk in chunks:
                    if isinstance(chunk, dict):
                        byte_count += as_int(chunk.get("bytes"), 0)
            corpus_dir = self._corpus_dir(audio, key)
            voices.append({
                "key": key,
                "voice_id": str(index.get("voice_id") or ""),
                "voice_name": str(index.get("voice_name") or ""),
                "legacy": key == "legacy",
                "relative_dir": "" if key == "legacy" else key,
                "dir_abs": str(corpus_dir),
                "chapters": len(chapters),
                "chunks": chunk_count,
                "bytes": byte_count,
                "has_index": (corpus_dir / "index.json").is_file(),
                "source": index.get("_source") or "",
            })
        if not voices:
            raise ApiError(404, "朗读数据目录里还没有任何音色的朗读数据")
        default_key = "legacy" if any(v["key"] == "legacy" for v in voices) else voices[0]["key"]
        return {
            "version": 1,
            "book_id": str(book.get("id") or ""),
            "name": str(book.get("name") or ""),
            "audio_dir": str(audio),
            "default": default_key,
            "multi": len(voices) > 1,
            "voices": voices,
        }

    def readaloud_index(self, book: dict, voice_key: str = "") -> dict:
        audio = self._readaloud_audio_dir(book)
        key = str(voice_key or "").strip() or self._default_corpus_key(audio)
        if not key:
            raise ApiError(404, "朗读数据目录里没有按音色保存的语料")
        index=self._read_corpus_index(book, audio, key)
        for chapter in index.get("chapters") or []:
            if isinstance(chapter,dict) and isinstance(chapter.get("chunks"),list):
                chapter["chunks"]=[public_readaloud_manifest(row,keep_kind=True) if isinstance(row,dict) else row
                                   for row in chapter["chunks"]]
        return index

    def delete_readaloud_data(self, book_id: str, payload: dict) -> dict:
        """删除本地某些音色在指定章节下的朗读数据。

        ``voices`` 可以传本地语料 key（``legacy`` / ``voices/<目录>``）或 ``voice_id``；
        传 ``voice_id`` 时，会删掉该音色在本地的所有语料目录。
        """
        self._check_pool_migration_idle()
        modal_geometry=payload.get("modal_geometry")
        modal_identity=None
        if modal_geometry:
            from .voices_catalog import _context,_check_token
            from .manage_catalog import active_audio_writers
            row,_,modal_identity,_,_,actual=_context(self,book_id);_check_token(str(modal_geometry),actual)
            if active_audio_writers(self)[1]:raise ApiError(409,"朗读任务正在写入，请完成后删除")
            book=row
        else:book = self.get_book_raw(book_id)
        audio = self.resolve_audio(book)
        if audio is None or not audio.is_dir():
            raise ApiError(404, "这本书还没有朗读数据目录")

        raw_chapters = payload.get("chapters")
        if not isinstance(raw_chapters, list) or not raw_chapters:
            raise ApiError(400, "chapters 不能为空")
        chapters: list[int] = []
        for value in raw_chapters:
            try:
                chapter_index = int(value)
            except (TypeError, ValueError):
                continue
            if chapter_index >= 0 and chapter_index not in chapters:
                chapters.append(chapter_index)
        if not chapters:
            raise ApiError(400, "没有有效的章节编号")
        chapters.sort()

        try:
            listing = self.readaloud_voices(book)
        except ApiError as exc:
            raise ApiError(404, exc.message) from exc
        voice_rows = [row for row in (listing.get("voices") or []) if isinstance(row, dict)]
        local_by_key = {str(row.get("key") or ""): row for row in voice_rows}

        raw_voices = payload.get("voices")
        if raw_voices is None:
            raw_voices = payload.get("voice_keys")
        if not isinstance(raw_voices, list) or not raw_voices:
            raise ApiError(400, "voices 不能为空")
        keys: list[str] = []

        def add_key(value: str) -> None:
            if value and value in local_by_key and value not in keys:
                keys.append(value)

        for item in raw_voices:
            if isinstance(item, str):
                add_key(item.strip())
                continue
            if not isinstance(item, dict):
                continue
            key = str(item.get("key") or item.get("voice_key") or "").strip()
            voice_id = str(item.get("voice_id") or "").strip()
            if key:
                add_key(key)
            if voice_id:
                for row in voice_rows:
                    if str(row.get("voice_id") or "") == voice_id:
                        add_key(str(row.get("key") or ""))
        if not keys:
            raise ApiError(400, "没有找到要删除的本地朗读数据")

        modal_indexes={}
        if modal_identity is not None:
            # Do not authorize old-version or unindexed orphan chapter
            # cleanup from a positional UI selection. Validate every selected
            # existing cell before removing even the first file.
            expected={as_int(c.get("index"),-1):str(c.get("md5") or "") for c in modal_identity.get("chapters") or []}
            if any(not expected.get(i) for i in chapters):raise ApiError(409,"所选章节身份已变化，请刷新")
            for key in keys:
                idx=self._read_corpus_index(book,audio,key);same_book=idx.get("book_md5")==modal_identity.get("book_md5")
                found=self._index_chapter_map(idx)
                for i in chapters:
                    ch=found.get(i)
                    if ch is None:continue
                    stored=str(ch.get("md5") or "")
                    if (stored and stored!=expected[i]) or not stored and not same_book:
                        raise ApiError(409,"所选朗读语料不属于当前章节版本，请刷新")
                modal_indexes[key]=idx
            _check_token(str(modal_geometry),_context(self,book_id)[-1])
            if active_audio_writers(self)[1]:raise ApiError(409,"朗读任务正在写入，请完成后删除")
        deleted_chapters = 0
        deleted_files = 0
        freed_bytes = 0
        deleted_voices: list[dict] = []
        for key in keys:
            corpus_dir = self._corpus_dir(audio, key)
            if not corpus_dir.is_dir():
                continue
            try:
                index = modal_indexes[key] if modal_identity is not None else self._read_corpus_index(book, audio, key)
            except ApiError:
                continue
            chapter_map = self._index_chapter_map(index)
            key_chapters = 0
            key_files = 0
            key_freed = 0
            for chapter_index in chapters:
                chapter = chapter_map.get(chapter_index)
                if modal_identity is not None and chapter is None:continue
                removed, freed = self._remove_local_chapter_files(
                    corpus_dir, chapter_index, chapter
                )
                key_files += removed
                key_freed += freed
                if chapter is not None:
                    chapter_map.pop(chapter_index, None)
                    key_chapters += 1
                elif removed:
                    key_chapters += 1
            if key_chapters or key_files:
                index["chapters"] = [chapter_map[i] for i in sorted(chapter_map)]
                index_path = corpus_dir / "index.json"
                if index["chapters"]:
                    index["updated_at"] = now_iso()
                    write_json_file(index_path, index, backup=False)
                else:
                    try:
                        index_path.unlink(missing_ok=True)
                    except OSError:
                        pass
                    if key != "legacy":
                        try:
                            corpus_dir.rmdir()
                        except OSError:
                            pass
            if key_chapters or key_files:
                deleted_chapters += key_chapters
                deleted_files += key_files
                freed_bytes += key_freed
                voice = local_by_key.get(key) or {}
                deleted_voices.append({
                    "key": key,
                    "voice_id": str(voice.get("voice_id") or ""),
                    "voice_name": str(voice.get("voice_name") or ""),
                    "chapters": key_chapters,
                    "files": key_files,
                    "bytes": key_freed,
                })

        return {
            "ok": True,
            "book": self.get_book_public(book_id),
            "deleted": {
                "chapters": deleted_chapters,
                "files": deleted_files,
                "bytes": freed_bytes,
                "voices": deleted_voices,
            },
        }

    def resolve_readaloud_file(self, book: dict, filename: str, voice_key: str = "") -> Path:
        audio = self._readaloud_audio_dir(book)
        key = str(voice_key or "").strip() or self._default_corpus_key(audio)
        corpus_dir = self._corpus_dir(audio, key)
        return self._resolve_readaloud_corpus_file(corpus_dir, filename)

    def _resolve_readaloud_corpus_file(self, corpus_dir: Path, filename: str, *, force_virtual: bool=False) -> Path:
        if not corpus_dir.is_dir():
            raise ApiError(404, "这个音色的朗读数据目录不存在")
        name = str(filename or "")
        if not name or name in (".", "..") or "/" in name or "\\" in name or "\x00" in name:
            raise ApiError(400, "文件名不合法")
        path = (corpus_dir / name).resolve()
        if not is_within(path, corpus_dir):
            raise ApiError(403, "不在朗读数据目录内")
        if force_virtual or not path.is_file():
            manifest = virtual_audio_manifest(path)
            if manifest is None:
                raise ApiError(404, "文件不存在或共享语料不可用")
            try:
                _pool, materialize, root = _pool_backend()
                cache = self.dir / ".cache" / "readaloud-pool"
                key = hashlib.sha256(json.dumps(manifest["pool"], sort_keys=True,
                                                separators=(",", ":")).encode("utf-8")).hexdigest()
                dest = cache / (key + ".wav")
                with self._transcode_lock("shared-pool-materialization"):
                    cache.mkdir(parents=True, exist_ok=True)
                    total = 0
                    now = time.time()
                    old_entries = []
                    for old in cache.glob("*.wav"):
                        if old == dest:
                            continue
                        try:
                            st = old.stat()
                            if now - st.st_mtime > 3600:
                                old.unlink()
                                continue
                            total += st.st_size
                            old_entries.append((st.st_mtime, st.st_size, old))
                        except OSError:
                            pass
                    if not dest.is_file() or dest.stat().st_size <= 44:
                        expected = 128 + int(manifest["pool"]["count"]) * 2
                        limit = 1024**3
                        for mtime, size, old in sorted(old_entries):
                            if total + expected <= limit:
                                break
                            if now - mtime < 60:
                                continue
                            try:
                                old.unlink()
                                total -= size
                            except OSError:
                                pass
                        if total + expected > limit:
                            raise OSError("shared audio temporary cache is full")
                        materialize(manifest, dest, root, fmt="wav",pool=_pool)
                    os.utime(dest, None)
                return dest
            except (ImportError, OSError, ValueError, TypeError, KeyError, RuntimeError, AttributeError, sqlite3.Error) as exc:
                raise ApiError(503, "共享语料无法播放") from exc
        return path

    def readaloud_audio_for_format(self, source: Path, fmt: str = "") -> Path:
        """给需要兼容格式的浏览器返回可播放的朗读音频。

        Safari / iOS 的 WebKit 对 Ogg Opus 的 ``canPlayType`` 会返回 ``probably``，
        实际播放却会失败或在中途停住；书库里旧语料大多是 ``.opus``。这里按需用
        ffmpeg 转成 M4A 并缓存，不改变原始语料和 manifest，阅读器仍按原句时间戳播放。
        """
        fmt = str(fmt or "").strip().lower()
        if fmt in ("aac", "mp4", "m4a"):
            fmt = "m4a"
        if fmt != "m4a":
            raise ApiError(400, "不支持的朗读音频格式")
        ext = source.suffix.lower()
        # M4A / MP3 / WAV 是 Apple 设备可直接播放的格式，不需要转码。
        if ext in (".m4a", ".mp3", ".wav"):
            return source
        if ext not in AUDIO_EXTENSIONS:
            return source
        try:
            source_stat = source.stat()
        except OSError as exc:
            raise ApiError(404, f"源音频文件不存在：{exc}") from exc
        key = hashlib.sha1(
            (fmt + "|" + str(source.resolve())).encode("utf-8")
        ).hexdigest()[:16]
        cache_dir = self.dir / ".cache" / "readaloud-audio"
        try:
            cache_dir.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            raise ApiError(500, f"创建转码缓存目录失败：{exc}") from exc
        output = cache_dir / f"{source.stem}-{key}.{fmt}"
        lock = self._transcode_lock(key)
        with lock:
            if output.is_file():
                try:
                    out_stat = output.stat()
                    if out_stat.st_size > 0 and out_stat.st_mtime_ns >= source_stat.st_mtime_ns:
                        return output
                except OSError:
                    pass
            ffmpeg = find_ffmpeg()
            if not ffmpeg:
                raise ApiError(
                    500,
                    "本机没有找到 ffmpeg，无法为 Safari / iPad 转码朗读音频；"
                    "请安装 ffmpeg，或执行 pip install imageio-ffmpeg",
                )
            tmp = cache_dir / (
                f".{source.stem}-{key}-{os.getpid()}-{threading.get_ident()}.{fmt}"
            )
            cmd = [
                ffmpeg, "-y", "-nostdin", "-hide_banner", "-loglevel", "error",
                "-i", str(source), "-vn",
                "-c:a", "aac", "-b:a", "32k", "-movflags", "+faststart",
                str(tmp),
            ]
            try:
                proc = subprocess.run(
                    cmd,
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    timeout=900,
                    check=False,
                )
                if proc.returncode != 0:
                    lines = [
                        line.strip() for line in (proc.stderr or "").splitlines()
                        if line.strip()
                    ]
                    detail = lines[-1] if lines else f"退出码 {proc.returncode}"
                    raise ApiError(500, f"转码朗读音频失败：{detail}")
                if not tmp.is_file() or tmp.stat().st_size <= 0:
                    raise ApiError(500, "转码朗读音频失败：ffmpeg 没有生成输出文件")
                os.replace(tmp, output)
            except OSError as exc:
                raise ApiError(500, f"转码朗读音频失败：{exc}") from exc
            except subprocess.TimeoutExpired as exc:
                raise ApiError(500, "转码朗读音频超时") from exc
            finally:
                try:
                    tmp.unlink(missing_ok=True)
                except OSError:
                    pass
            return output

    def _transcode_lock(self, key: str) -> threading.Lock:
        with self._transcode_locks_guard:
            lock = self._transcode_locks.get(key)
            if lock is None:
                lock = threading.Lock()
                self._transcode_locks[key] = lock
            return lock

    # ---- 本机历史朗读数据压缩（ffmpeg 逐块转码） ---------------------------

    def _check_pool_migration_idle(self):
        busy=getattr(self,"_pool_migration_guard",None)
        if busy is not None and busy():
            raise ApiError(409,"旧语料SQLite转换任务运行中，请等待它结束")

    def _local_compaction_scan(self, book: dict) -> dict:
        """扫描本地所有语料的实际音频文件，给压缩预览和后台任务共用。"""
        audio = self.resolve_audio(book)
        if audio is None or not audio.is_dir():
            raise ApiError(404, "这本书还没有朗读数据目录")
        keys: list[str] = []
        if self._legacy_has_data(audio):
            keys.append("legacy")
        for directory in self._iter_voice_dirs(audio):
            keys.append(f"{VOICES_DIRNAME}/{directory.name}")
        corpora: dict[str, dict] = {}
        tasks: list[dict] = []
        for key in keys:
            corpus_dir = self._corpus_dir(audio, key)
            try:
                scanned = self._scan_corpus_index(book, corpus_dir, key)
            except ApiError:
                continue
            index_path = corpus_dir / "index.json"
            index_doc = read_json_file(index_path, {}) if index_path.is_file() else {}
            if not isinstance(index_doc, dict):
                index_doc = {}
            corpora[key] = {
                "key": key,
                "dir_abs": str(corpus_dir),
                "index_path": str(index_path),
                "has_index": index_path.is_file(),
                "book_id": str(index_doc.get("book_id") or ""),
                "voice_id": str(scanned.get("voice_id") or index_doc.get("voice_id") or ""),
                "voice_name": str(scanned.get("voice_name") or index_doc.get("voice_name") or ""),
            }
            for chapter in scanned.get("chapters") or []:
                if not isinstance(chapter, dict):
                    continue
                chapter_index = as_int(chapter.get("index"), -1)
                if chapter_index < 0:
                    continue
                title = str(chapter.get("title") or f"第{chapter_index + 1}章")
                for chunk in chapter.get("chunks") or []:
                    if not isinstance(chunk, dict):
                        continue
                    chunk_index = as_int(chunk.get("index"), -1)
                    file_name = str(chunk.get("file") or "")
                    if chunk_index < 0 or not file_name:
                        continue
                    fmt = audio_format_from_filename(file_name)
                    if not fmt:
                        continue
                    try:
                        actual_bytes = (corpus_dir / file_name).stat().st_size
                    except OSError:
                        actual_bytes = as_int(chunk.get("bytes"), 0)
                    tasks.append({
                        "key": key,
                        "corpus_dir": str(corpus_dir),
                        "chapter": chapter_index,
                        "title": title,
                        "chunk": chunk_index,
                        "file": file_name,
                        "manifest": str(chunk.get("manifest") or ""),
                        "bytes": actual_bytes,
                        "duration_ms": as_int(chunk.get("duration_ms"), 0),
                        "first": as_int(chunk.get("first"), 0),
                        "count": as_int(chunk.get("count"), 0),
                        "sample": str(chunk.get("sample") or ""),
                        "voice_id": str(chunk.get("voice_id") or ""),
                        "voice_name": str(chunk.get("voice_name") or ""),
                        "format": fmt,
                    })
        if not tasks:
            raise ApiError(404, "这本书还没有本地朗读数据")
        return {"audio_dir": str(audio), "corpora": corpora, "tasks": tasks}

    def compact_preview(self, book_id: str, format: str = "") -> dict:
        """只看不转：统计本地各格式，并算出转到目标格式需要处理多少块。"""
        book = self.get_book_raw(book_id)
        target = str(format or "").strip().lower() or "opus"
        spec = COMPACT_FORMAT_MAP.get(target)
        if spec is None:
            raise ApiError(400, f"不支持的压缩格式：{target}")
        scan = self._local_compaction_scan(book)
        by_format: dict[str, dict] = {}
        convert_count = convert_bytes = 0
        already_count = already_bytes = 0
        smaller_count = smaller_bytes = 0
        target_rank = compact_format_rank(target)
        convertible = {
            item["format"]: {"files": 0, "bytes": 0} for item in COMPACT_FORMATS
        }
        for task in scan["tasks"]:
            bucket = by_format.setdefault(
                task["format"], {"format": task["format"], "files": 0, "bytes": 0}
            )
            bucket["files"] += 1
            bucket["bytes"] += task["bytes"]
            task_rank = compact_format_rank(task["format"])
            for item in COMPACT_FORMATS:
                if task_rank > compact_format_rank(item["format"]):
                    row = convertible[item["format"]]
                    row["files"] += 1
                    row["bytes"] += task["bytes"]
            if task_rank == target_rank:
                already_count += 1
                already_bytes += task["bytes"]
            elif task_rank > target_rank:
                convert_count += 1
                convert_bytes += task["bytes"]
            else:
                # 已经比目标格式更小：保留原样，绝不反向转成高码率。
                smaller_count += 1
                smaller_bytes += task["bytes"]
        ffmpeg = find_ffmpeg()
        total_files = len(scan["tasks"])
        total_bytes = sum(task["bytes"] for task in scan["tasks"])
        warnings: list[str] = []
        if convert_count and not ffmpeg:
            warnings.append(
                "本机没有找到 ffmpeg：请安装 ffmpeg，或执行 pip install imageio-ffmpeg"
            )
        formats: list[dict] = []
        for item in COMPACT_FORMATS:
            public = compact_format_public(item)
            row = convertible[item["format"]]
            public["convertible"] = row["files"]
            public["convertible_bytes"] = row["bytes"]
            formats.append(public)
        return {
            "book_id": str(book.get("id") or ""),
            "book_name": str(book.get("name") or ""),
            "format": target,
            "formats": formats,
            "target": compact_format_public(spec),
            "local": {
                "files": total_files,
                "bytes": total_bytes,
                "formats": sorted(
                    by_format.values(), key=lambda row: (-row["bytes"], row["format"])
                ),
            },
            "would_convert": convert_count,
            "would_convert_bytes": convert_bytes,
            "already": already_count,
            "already_bytes": already_bytes,
            "would_keep_smaller": smaller_count,
            "would_keep_smaller_bytes": smaller_bytes,
            "noop": convert_count == 0,
            "ffmpeg_available": bool(ffmpeg),
            "ffmpeg_hint": warnings[0] if warnings else "",
            "warnings": warnings,
        }

    def start_local_compact(self, book_id: str, payload: dict) -> dict:
        """创建本机压缩任务；如果所有文件已经符合目标格式则直接返回 noop。"""
        self._check_pool_migration_idle()
        book = self.get_book_raw(book_id)
        target = str(payload.get("format") or "").strip().lower() or "opus"
        preview = self.compact_preview(book_id, target)
        target = preview["format"]
        if preview.get("noop"):
            return {"ok": True, "noop": True, "job": None, "preview": preview}
        if not preview.get("ffmpeg_available"):
            raise ApiError(
                400,
                preview.get("ffmpeg_hint")
                or "本机没有找到 ffmpeg，无法转码；请安装 ffmpeg 或执行 pip install imageio-ffmpeg",
            )
        spec = COMPACT_FORMAT_MAP[target]
        now = now_iso()
        job = {
            "id": new_id("compact"),
            "kind": "compact",
            "book_id": book_id,
            "book_name": str(book.get("name") or ""),
            "format": target,
            "format_label": spec["label"],
            "total": preview["would_convert"],
            "done": 0,
            "failed": 0,
            "skipped": preview["already"],
            "converted_chunks": 0,
            "bytes_before": 0,
            "bytes_after": 0,
            "bytes_saved": 0,
            "status": "running",
            "message": "准备压缩…",
            "current": None,
            "errors": [],
            "warnings": list(preview.get("warnings") or []),
            "created_at": now,
            "updated_at": now,
            "started_at": now,
            "finished_at": None,
            "cancel_requested": False,
            "pause_requested": False,
            "paused": False,
        }
        with self.sync_guard:
            self._check_pool_migration_idle()
            if self._running_sync_jobs_locked():
                raise ApiError(409, "已有朗读数据任务在运行，请等待它完成")
            self.sync_active_id = job["id"]
            self.sync_jobs[job["id"]] = job
            self.sync_job_ids.append(job["id"])
            while len(self.sync_job_ids) > 30:
                old_id = self.sync_job_ids.pop(0)
                self.sync_jobs.pop(old_id, None)

        thread = threading.Thread(
            target=self._run_local_compact,
            args=(job["id"],),
            name=f"local-compact-{job['id']}",
            daemon=True,
        )
        try:
            thread.start()
        except Exception:
            with self.sync_guard:
                if self.sync_active_id == job["id"]:
                    self.sync_active_id = None
                self.sync_jobs.pop(job["id"], None)
                if job["id"] in self.sync_job_ids:
                    self.sync_job_ids.remove(job["id"])
            raise
        return {"ok": True, "noop": False, "job": self._job_public(job)}

    def _compact_transcode_chunk(self, task: dict, spec: dict, ffmpeg: str) -> dict:
        """在线程池里把一个音频块转成目标格式；只写新音频和 manifest，旧文件由主线程收尾删除。"""
        corpus_dir = Path(task["corpus_dir"])
        source = corpus_dir / task["file"]
        manifest_path = corpus_dir / task["manifest"]
        if not source.is_file():
            raise ApiError(404, f"源音频文件不存在：{task['file']}")
        try:
            with open(manifest_path, "r", encoding="utf-8") as fh:
                manifest = json.load(fh)
        except (OSError, json.JSONDecodeError) as exc:
            raise ApiError(500, f"分段索引读取失败：{exc}") from exc
        if not isinstance(manifest, dict):
            raise ApiError(500, "分段索引结构不对")
        ext = spec["ext"]
        stem = source.stem
        final_path = corpus_dir / f"{stem}.{ext}"
        tmp_path = corpus_dir / f".{stem}.compact-{os.getpid()}-{threading.get_ident()}.{ext}"
        cmd = [
            ffmpeg, "-y", "-nostdin", "-hide_banner", "-loglevel", "error",
            "-i", str(source), *spec["args"], str(tmp_path),
        ]
        try:
            try:
                proc = subprocess.run(
                    cmd,
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    timeout=900,
                    check=False,
                )
            except (OSError, subprocess.TimeoutExpired) as exc:
                raise ApiError(500, f"ffmpeg 转码失败：{exc}") from exc
            if proc.returncode != 0:
                lines = [line.strip() for line in (proc.stderr or "").splitlines() if line.strip()]
                detail = lines[-1] if lines else f"退出码 {proc.returncode}"
                raise ApiError(500, f"ffmpeg 转码失败：{detail}")
            if not tmp_path.is_file():
                raise ApiError(500, "ffmpeg 没有生成输出文件")
            size = tmp_path.stat().st_size
            if size <= 0:
                raise ApiError(500, "ffmpeg 输出文件为空")
            os.replace(tmp_path, final_path)
        finally:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass
        manifest["format"] = spec["format"]
        manifest["ext"] = ext
        manifest["bytes"] = size
        manifest["bitrate"] = int(spec.get("bitrate") or 0)
        atomic_write_bytes(
            manifest_path,
            (json.dumps(manifest, ensure_ascii=False) + "\n").encode("utf-8"),
        )
        return {"new_file": final_path.name, "bytes": size}

    def _run_local_compact(self, job_id: str) -> None:
        with self.sync_guard:
            job = self.sync_jobs.get(job_id)
        if job is None:
            return
        success = failed = 0
        cancelled = False
        bytes_before = bytes_after = 0
        status = "done"
        message = ""
        completed: list[dict] = []
        index_states: dict[str, dict] = {}
        scan: dict | None = None
        spec: dict | None = None
        try:
            book = self.get_book_raw(job["book_id"])
            spec = COMPACT_FORMAT_MAP.get(str(job.get("format") or "").lower())
            if spec is None:
                raise ApiError(400, "不支持的压缩格式")
            ffmpeg = find_ffmpeg()
            if not ffmpeg:
                raise ApiError(
                    400,
                    "本机没有找到 ffmpeg，无法转码；请安装 ffmpeg 或执行 pip install imageio-ffmpeg",
                )
            scan = self._local_compaction_scan(book)
            # 只转换比目标格式更大的块；已经更小的块保留原样，不能反向转码。
            tasks = [
                task for task in scan["tasks"]
                if compact_can_convert(task["format"], spec["format"])
            ]

            # 为已有的 index.json 准备内存副本：顺手把文件/字节数对齐到磁盘实际状态，
            # 收尾时只写一次，避免逐块覆盖大索引。没有 index.json 的语料继续走 manifest 扫描。
            for key, corpus in scan["corpora"].items():
                if not corpus.get("has_index"):
                    continue
                index_path = Path(corpus["index_path"])
                existing = read_json_file(index_path, {})
                if not isinstance(existing, dict):
                    existing = {}
                doc = copy.deepcopy(existing)
                if not isinstance(doc.get("chapters"), list):
                    doc["chapters"] = []
                rows_by_chapter: dict[int, dict] = {}
                for row in doc["chapters"]:
                    if isinstance(row, dict) and row.get("index") is not None:
                        rows_by_chapter[as_int(row.get("index"), -1)] = row
                changed = False
                chunk_map: dict[tuple[int, int], dict] = {}
                for task in scan["tasks"]:
                    if task["key"] != key:
                        continue
                    chapter_index = as_int(task["chapter"], -1)
                    if chapter_index < 0:
                        continue
                    row = rows_by_chapter.get(chapter_index)
                    if row is None:
                        row = {
                            "index": chapter_index,
                            "title": str(task.get("title") or f"第{chapter_index + 1}章"),
                            "chunks": [],
                        }
                        doc["chapters"].append(row)
                        rows_by_chapter[chapter_index] = row
                        changed = True
                    chunks = row.get("chunks")
                    if not isinstance(chunks, list):
                        chunks = []
                        row["chunks"] = chunks
                        changed = True
                    chunk_index = as_int(task["chunk"], -1)
                    entry = None
                    for item in chunks:
                        if isinstance(item, dict) and as_int(item.get("index"), -1) == chunk_index:
                            entry = item
                            break
                    if entry is None:
                        entry = {"index": chunk_index}
                        chunks.append(entry)
                        changed = True
                    for field in ("file", "manifest", "bytes", "duration_ms", "first", "count"):
                        value = task.get(field)
                        if entry.get(field) != value:
                            entry[field] = value
                            changed = True
                    if not entry.get("sample") and task.get("sample"):
                        entry["sample"] = task["sample"]
                        changed = True
                    chunk_map[(chapter_index, chunk_index)] = entry
                doc["chapters"].sort(
                    key=lambda r: as_int(r.get("index"), 0) if isinstance(r, dict) else 0
                )
                for row in doc["chapters"]:
                    if isinstance(row, dict) and isinstance(row.get("chunks"), list):
                        row["chunks"].sort(
                            key=lambda c: as_int(c.get("index"), 0) if isinstance(c, dict) else 0
                        )
                index_states[key] = {
                    "path": index_path,
                    "doc": doc,
                    "chunks": chunk_map,
                    "dirty": changed,
                    "write_failed": False,
                }

            if tasks:
                workers = max(1, min(4, (os.cpu_count() or 2) - 1))
                limit = max(workers * 2, 2)
                task_iter = iter(tasks)
                pending: dict = {}
                stop_submitting = False
                with ThreadPoolExecutor(
                    max_workers=workers, thread_name_prefix="ebook-compact"
                ) as pool:
                    while True:
                        if self._job_cancel_requested(job_id):
                            cancelled = True
                            stop_submitting = True
                        if not stop_submitting:
                            while len(pending) < limit:
                                try:
                                    task = next(task_iter)
                                except StopIteration:
                                    break
                                future = pool.submit(
                                    self._compact_transcode_chunk, task, spec, ffmpeg
                                )
                                pending[future] = task
                        if not pending:
                            break
                        done_set, _ = wait(list(pending), return_when=FIRST_COMPLETED)
                        for future in done_set:
                            task = pending.pop(future)
                            chapter_index = as_int(task.get("chapter"), -1)
                            chunk_index = as_int(task.get("chunk"), -1)
                            try:
                                result = future.result()
                            except Exception as exc:  # noqa: BLE001
                                failed += 1
                                self._job_add_error(
                                    job_id,
                                    chapter_index,
                                    str(task.get("title") or ""),
                                    str(getattr(exc, "message", exc)),
                                )
                            else:
                                success += 1
                                bytes_before += as_int(task.get("bytes"), 0)
                                bytes_after += as_int(result.get("bytes"), 0)
                                completed.append(task)
                                state = index_states.get(str(task.get("key") or ""))
                                if state is not None:
                                    entry = state["chunks"].get((chapter_index, chunk_index))
                                    if entry is not None:
                                        entry["file"] = result["new_file"]
                                        entry["bytes"] = as_int(result.get("bytes"), 0)
                                        state["dirty"] = True
                            self._job_update(
                                job_id,
                                done=success + failed,
                                failed=failed,
                                converted_chunks=success,
                                bytes_before=bytes_before,
                                bytes_after=bytes_after,
                                bytes_saved=bytes_before - bytes_after,
                                current={
                                    "index": chapter_index,
                                    "title": str(task.get("title") or ""),
                                    "chunk": chunk_index,
                                    "format": spec["format"],
                                },
                                message=(
                                    f"正在压缩第 {chapter_index + 1} 章 · "
                                    f"第 {chunk_index + 1} 块"
                                ),
                            )
                if cancelled:
                    status = "cancelled"
                    message = "已取消"
                elif failed:
                    if success:
                        status = "done"
                        message = f"部分完成：转换 {success} 块、失败 {failed} 块"
                    else:
                        status = "error"
                        message = f"压缩失败：{failed} 块没有转换成功"
                else:
                    message = f"完成：转换 {success} 块"
            else:
                message = "本地朗读数据已经没有比目标格式更大的块"
        except SyncCancelled:
            status = "cancelled"
            message = "已取消"
        except Exception as exc:  # noqa: BLE001
            LOG.exception("压缩本地朗读数据失败")
            status = "error"
            message = str(getattr(exc, "message", exc))
        finally:
            # 先落 index.json（如果某语料写失败就不删旧音频），再删除已转换块的旧文件。
            if scan is not None:
                for state in index_states.values():
                    if not state.get("dirty"):
                        continue
                    try:
                        state["doc"]["updated_at"] = now_iso()
                        write_json_file(state["path"], state["doc"], backup=False)
                    except OSError as exc:
                        state["write_failed"] = True
                        LOG.warning("写入朗读索引失败 %s：%s", state.get("path"), exc)
                cleanup_allowed: dict[str, bool] = {}
                for key, corpus in scan["corpora"].items():
                    state = index_states.get(key)
                    if not corpus.get("has_index"):
                        cleanup_allowed[key] = True
                    else:
                        cleanup_allowed[key] = bool(
                            state is not None and not state.get("write_failed")
                        )
                if spec is not None:
                    converted_keys = {
                        (
                            str(task.get("key") or ""),
                            as_int(task.get("chapter"), -1),
                            as_int(task.get("chunk"), -1),
                        )
                        for task in completed
                    }
                    for task in scan["tasks"]:
                        key = str(task.get("key") or "")
                        if not cleanup_allowed.get(key, False):
                            continue
                        chapter_index = as_int(task.get("chapter"), -1)
                        chunk_index = as_int(task.get("chunk"), -1)
                        stem = Path(str(task.get("file") or "")).stem
                        if not stem:
                            continue
                        keep = str(task.get("file") or "")
                        if (key, chapter_index, chunk_index) in converted_keys:
                            state = index_states.get(key)
                            if state is not None:
                                entry = state["chunks"].get((chapter_index, chunk_index))
                                if entry is not None:
                                    keep = str(entry.get("file") or keep)
                            keep = f"{stem}.{spec['ext']}"
                        corpus_dir = Path(str(task.get("corpus_dir") or ""))
                        for ext in AUDIO_EXTENSIONS:
                            name = stem + ext
                            if name == keep:
                                continue
                            candidate = corpus_dir / name
                            try:
                                if candidate.is_file():
                                    candidate.unlink()
                            except OSError as exc:
                                LOG.warning("删除旧音频失败 %s：%s", candidate, exc)
            with self.sync_guard:
                target = self.sync_jobs.get(job_id)
                if target is not None:
                    target["done"] = success + failed
                    target["failed"] = failed
                    target["converted_chunks"] = success
                    target["bytes_before"] = bytes_before
                    target["bytes_after"] = bytes_after
                    target["bytes_saved"] = bytes_before - bytes_after
                    target["status"] = status
                    target["message"] = message or ("完成" if status == "done" else status)
                    target["current"] = None
                    target["finished_at"] = now_iso()
                    target["updated_at"] = target["finished_at"]
                if self.sync_active_id == job_id:
                    self.sync_active_id = None

    # ---- 朗读数据同步 ---------------------------------------------------

    def _service_raw(self, service_id: str = "") -> dict:
        """按 id 取朗读服务；没传时用默认服务。"""
        with self.lock:
            return self._service_snapshot(service_id)

    def _service_snapshot(self, service_id: str = "") -> dict:
        """Atomic JSON config snapshot for read-only catalogue/network requests."""
        doc = read_json_file(self.services_file, {"version": 1, "services": []})
        services = [s for s in doc.get("services", []) if isinstance(s, dict)]
        if not services:
            raise ApiError(400, "还没有添加朗读服务，请先在「朗读服务」里添加")
        if service_id:
            for service in services:
                if str(service.get("id")) == str(service_id):
                    return copy.deepcopy(service)
            raise ApiError(404, "没有这个朗读服务")
        service = next((s for s in services if s.get("is_default")), services[0])
        return copy.deepcopy(service)

    @staticmethod
    def _tts_error_detail(raw: bytes) -> str:
        if not raw:
            return ""
        try:
            data = json.loads(raw.decode("utf-8", "replace"))
        except (ValueError, UnicodeError):
            return raw.decode("utf-8", "replace").strip()[:300]
        if isinstance(data, dict):
            detail = data.get("detail") or data.get("error") or data.get("message")
            if isinstance(detail, list):
                return "；".join(str((x or {}).get("msg") or x) for x in detail)[:500]
            return str(detail or "")[:500]
        return str(data)[:300]

    def _tts_bytes(self, base: str, path: str, timeout: int = TTS_META_TIMEOUT,
                   limit: int = 64 * 1024 * 1024, method: str = "GET",
                   payload: dict | bytes | None = None, *, allow_redirects: bool = True) -> tuple[bytes, dict]:
        url = base.rstrip("/") + path
        pool_wire="/pool-transfer?" in path
        strict_pool=pool_wire or "/pool-transfer-v2" in path
        request_started=time.perf_counter() if pool_wire else None
        body = None
        headers = {
            "User-Agent": f"{APP_ID}/{APP_VERSION}",
            "Accept": "*/*",
        }
        if isinstance(payload, bytes):
            body = payload
            headers["Content-Type"] = "application/octet-stream"
        elif payload is not None:
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            headers["Content-Type"] = "application/json"
        try:
            req = Request(url, data=body, headers=headers, method=method)
            # All configured speech services use explicit direct HTTP, not
            # hostname-dependent proxy inference. Exact corpus downloads
            # additionally reject redirects (both LAN and public addresses).
            opened=direct_urlopen(req,timeout=timeout,allow_redirects=allow_redirects and not strict_pool)
            with opened as resp:
                headers_ready=time.perf_counter() if pool_wire else None
                data = resp.read(limit + 1)
                if len(data) > limit:
                    raise ApiError(502, "朗读服务返回的数据超过大小限制")
                headers = {
                    "format": resp.headers.get("x-audio-format"),
                    "content_type": resp.headers.get("content-type"),
                }
                if pool_wire:
                    headers.update(pool_headers_wall_ms=(headers_ready-request_started)*1000,
                                   pool_body_wall_ms=(time.perf_counter()-headers_ready)*1000)
                return data, headers
        except HTTPError as exc:
            detail = self._tts_error_detail(exc.read(4096) if exc.fp else b"")
            message = f"朗读服务返回 HTTP {exc.code}"
            if detail:
                message += f"：{detail}"
            raise ApiError(502, message, {"remote_status": int(exc.code), "remote_detail": detail}) from exc
        except (URLError, TimeoutError, OSError) as exc:
            reason = getattr(exc, "reason", exc)
            raise ApiError(502, f"连接朗读服务失败：{reason}") from exc

    def _tts_get_bytes(self, base: str, path: str, timeout: int = TTS_META_TIMEOUT,
                       limit: int = 64 * 1024 * 1024) -> tuple[bytes, dict]:
        return self._tts_bytes(base, path, timeout=timeout, limit=limit)

    def _tts_get_json(self, base: str, path: str, timeout: int = TTS_META_TIMEOUT, *, strict: bool = False) -> dict:
        if strict:
            data, _ = self._tts_bytes(base, path, timeout=timeout, allow_redirects=False)
        else:
            data, _ = self._tts_get_bytes(base, path, timeout=timeout)
        return self._tts_decode_json(data)

    def _tts_post_json(self, base: str, path: str, payload: dict,
                       timeout: int = TTS_META_TIMEOUT) -> dict:
        data, _ = self._tts_bytes(base, path, timeout=timeout, method="POST", payload=payload)
        return self._tts_decode_json(data)

    @staticmethod
    def _tts_decode_json(data: bytes) -> dict:
        try:
            payload = json.loads(data.decode("utf-8-sig"))
        except (ValueError, UnicodeError) as exc:
            raise ApiError(502, "朗读服务返回的不是有效 JSON") from exc
        if not isinstance(payload, dict):
            raise ApiError(502, "朗读服务返回的 JSON 结构不对")
        return payload

    def _tts_try_json(self, base: str, path: str, timeout: int = TTS_META_TIMEOUT) -> dict | None:
        """GET JSON；朗读服务返回 404 时返回 None（用于按 md5 探测语料）。"""
        try:
            return self._tts_get_json(base, path, timeout=timeout)
        except ApiError as exc:
            if exc.extra.get("remote_status") == 404:
                return None
            raise

    # ---- 朗读服务：按 md5 发现语料 / 登记 / 合成 -------------------------

    @staticmethod
    def _matrix_remote_error(exc: ApiError, method: str, path: str) -> ApiError:
        """Required remote matrix capability, never a local gateway error."""
        status = exc.extra.get("remote_status")
        route = path.split("?", 1)[0]
        if status in (404, 405):
            return ApiError(502, f"远端版本未更新或远端接口不存在（{method} {route} · HTTP {status}），无法核验语料。", exc.extra)
        return ApiError(exc.status, f"远端请求未确认（{method} {route}）：{exc.message}", exc.extra)

    @staticmethod
    def _matrix_missing_field(method: str, path: str, field: str) -> ApiError:
        return ApiError(502, f"远端版本未更新或接口响应不兼容（{method} {path.split('?', 1)[0]} · HTTP 200 缺少有效 {field}），无法核验语料。")

    def _remote_voice_catalog(self, base: str, *, matrix_strict=False) -> list[dict]:
        """服务端音色库（用来提示"可以合成哪些音色"）。"""
        path = "/api/v1/voices"
        try:
            payload = self._tts_get_json(base, path)
        except ApiError as exc:
            if matrix_strict:
                raise self._matrix_remote_error(exc, "GET", path) from exc
            return []
        items = payload.get("voices")
        if not isinstance(items, list):
            if matrix_strict:
                raise self._matrix_missing_field("GET", path, "voices")
            return []
        return [item for item in items if isinstance(item, dict)]

    def _remote_book_by_md5(self, base: str, md5_value: str, book_id: str = "", *, matrix_strict=False) -> dict | None:
        if not md5_value:
            return None
        path = f"/api/v1/reader/by-md5/{quote(md5_value, safe='')}"
        if book_id:
            path += "?" + urlencode({"book_id": book_id})
        if not matrix_strict:
            return self._tts_try_json(base, path)
        try:
            payload = self._tts_get_json(base, path)
        except ApiError as exc:
            # The published route intentionally returns 404 when this exact
            # MD5 has no matching book. That is a valid lookup miss.
            detail = exc.extra.get("remote_detail", "")
            if exc.extra.get("remote_status") == 404 and detail == f"没有匹配这个 md5 的电子书: {md5_value.lower()}":
                return None
            raise self._matrix_remote_error(exc, "GET", path) from exc
        for field,typ in (("book",dict),("voices",list),("chapters",list)):
            if not isinstance(payload.get(field),typ):
                raise self._matrix_missing_field("GET", path, field)
        return payload

    def _remote_chapters_by_md5s(self, base: str, md5s: list[str], book_id: str = "", *, matrix_strict=False) -> dict | None:
        if not md5s:
            return None
        body: dict = {"md5s": list(md5s)[:MAX_CHAPTER_MD5S]}
        if book_id:
            body["book_id"] = book_id
        path = "/api/v1/reader/by-chapter-md5"
        try:
            result = self._tts_post_json(base, path, body, timeout=60)
        except ApiError as exc:
            if matrix_strict:
                raise self._matrix_remote_error(exc, "POST", path) from exc
            raise
        if matrix_strict and not isinstance(result.get("by_md5"),dict):
            raise self._matrix_missing_field("POST",path,"by_md5")
        return result

    def _remote_md5_job(self, base: str, book_md5: str, book_id: str, voice: str) -> dict:
        query = {"book_id": book_id}
        if voice:
            query["voice"] = voice
        path = f"/api/v1/reader/by-md5/{quote(book_md5, safe='')}/job?" + urlencode(query)
        return self._tts_get_json(base, path)

    def _remote_start_md5_job(self, base: str, book_md5: str, payload: dict) -> dict:
        path = f"/api/v1/reader/by-md5/{quote(book_md5, safe='')}/job"
        return self._tts_post_json(base, path, payload, timeout=60)

    def _remote_stop_md5_job(self, base: str, book_md5: str, book_id: str) -> dict:
        path = (
            f"/api/v1/reader/by-md5/{quote(book_md5, safe='')}/job/stop?"
            + urlencode({"book_id": book_id})
        )
        try:
            return self._tts_post_json(base, path, {}, timeout=30)
        except ApiError:
            return {}

    def _remote_stop_synth_and_wait(self, base: str, book_md5: str, book_id: str,
                                    job_id: str = "",
                                    timeout: float = TTS_STOP_MAX_WAIT) -> dict:
        """停止这本书正在跑（或正在停止）的合成任务，并等它真正停下。"""
        try:
            info = self._remote_md5_job(base, book_md5, book_id, "")
        except ApiError:
            info = {}
        status = str((info or {}).get("status") or "")
        active = {"running", "queued", "stopping"}
        if status not in active:
            return info or {}
        self._remote_stop_md5_job(base, book_md5, book_id)
        deadline = time.time() + timeout
        while time.time() < deadline:
            if job_id and self._job_cancel_requested(job_id):
                raise SyncCancelled()
            time.sleep(1.0)
            try:
                info = self._remote_md5_job(base, book_md5, book_id, "")
            except ApiError:
                continue
            status = str((info or {}).get("status") or "")
            if status not in active:
                return info or {}
        raise ApiError(504, "等待朗读服务停止上一轮合成任务超时")

    def _remote_expected_chapter_indices(self, base: str, book_md5: str,
                                         book_id: str,
                                         chapter_md5s: list[str]) -> set[int] | None:
        """按章节 md5 算出这次合成任务在服务端应包含的章节下标集合。"""
        try:
            found = self._remote_book_by_md5(base, book_md5, book_id=book_id)
        except ApiError:
            return None
        if not isinstance(found, dict):
            return None
        by_md5: dict[str, int] = {}
        for row in found.get("chapters") or []:
            if not isinstance(row, dict):
                continue
            md5 = str(row.get("md5") or "")
            index = as_int(row.get("index"), -1)
            if md5 and index >= 0 and md5 not in by_md5:
                by_md5[md5] = index
        expected: set[int] = set()
        for md5 in chapter_md5s:
            index = by_md5.get(str(md5))
            if index is None:
                return None
            expected.add(index)
        return expected

    def _remote_start_synth_when_ready(self, job_id: str, base: str,
                                       book_md5: str, payload: dict,
                                       timeout: float = 60.0) -> dict:
        """发起合成；旧任务线程刚结束还没释放生成锁时短暂重试。"""
        deadline = time.time() + timeout
        while True:
            if job_id and self._job_cancel_requested(job_id):
                raise SyncCancelled()
            try:
                return self._remote_start_md5_job(base, book_md5, payload)
            except ApiError as exc:
                if exc.extra.get("remote_status") != 409 or time.time() >= deadline:
                    raise
            if job_id and not self._job_wait_while_paused(job_id):
                raise SyncCancelled()
            time.sleep(1.0)

    def _remote_voice_estimate_per_chapter(self, base: str, book_id: str,
                                           voice_id: str, speed: float = 1.0,
                                           engine: str = "") -> float | None:
        """朗读服务的估算接口：返回该书当前待生成章节平均每章需要多少秒。"""
        if not book_id or not voice_id:
            return None
        query = {
            "voice_id": voice_id,
            "speed": float(speed or 1.0),
            "probe": "false",
        }
        if engine:
            query["engine"] = engine
        path = (
            f"/api/v1/reader/books/{quote(book_id, safe='')}/estimate?"
            + urlencode(query)
        )
        try:
            data = self._tts_get_json(base, path, timeout=60)
        except ApiError:
            return None
        book = data.get("book") if isinstance(data, dict) else None
        if not isinstance(book, dict):
            return None
        pending = book.get("pending") if isinstance(book.get("pending"), dict) else {}
        chapters_pending = as_int(book.get("chapters_pending"), 0)
        estimated_ms = as_int(pending.get("estimated_ms"), 0)
        if chapters_pending <= 0 or estimated_ms <= 0:
            return None
        return (estimated_ms / chapters_pending) / 1000.0

    def _remote_book_voices(self, base: str, book_id: str) -> list[dict]:
        try:
            payload = self._tts_get_json(
                base, f"/api/v1/reader/books/{quote(book_id, safe='')}/voices"
            )
        except ApiError:
            return []
        items = payload.get("voices")
        return [item for item in items if isinstance(item, dict)] if isinstance(items, list) else []

    def _put_registration(self, base: str, book_id: str, name: str, total: int,
                          chapters: list[dict], work_id=None) -> dict:
        payload = {
            "work_id": work_id,
            "name": name,
            "total": total,
            "chapters": chapters,
        }
        data, _ = self._tts_bytes(
            base,
            f"/api/v1/reader/books/{quote(book_id, safe='')}",
            timeout=120,
            method="PUT",
            payload=payload,
        )
        return self._tts_decode_json(data)

    def _remote_register_book(self, base: str, book_id: str, name: str,
                              chapters: list[dict], work_id=None) -> dict:
        """把本地章节句子登记到朗读服务（按批发送，避免单次请求太大）。"""
        if not chapters:
            raise ApiError(400, "这本书没有可登记的章节")
        total = len(chapters)
        batch: list[dict] = []
        sentences = 0
        chars = 0
        status: dict = {}
        for item in chapters:
            item_sentences = [str(s or "").strip() for s in (item.get("sentences") or [])]
            item_sentences = [s for s in item_sentences if s]
            item_chars = sum(len(s) for s in item_sentences)
            if batch and (sentences + len(item_sentences) > 4000 or chars + item_chars > 1_200_000):
                status = self._put_registration(base, book_id, name, total, batch, work_id)
                batch = []
                sentences = 0
                chars = 0
            try:
                index = int(item.get("index"))
            except (TypeError, ValueError):
                continue
            batch.append(
                {
                    "index": index,
                    "title": str(item.get("title") or ""),
                    "sentences": item_sentences,
                    "source_text": item.get("source_text"),
                }
            )
            sentences += len(item_sentences)
            chars += item_chars
        if batch:
            status = self._put_registration(base, book_id, name, total, batch, work_id)
        return status

    def _local_corpus_map(self, book: dict, *, indexes: dict | None = None,cache_only: bool=False) -> dict:
        """本地已有语料：{voice_key: {voice: {...}, chapters: {chapter_index: chunks}, details: {...}}}。"""
        audio = self.resolve_audio(book)
        out: dict[str, dict] = {}
        if audio is None:
            return out
        if indexes is None:
            from .manage_catalog import reader_row
            from .stats_cache import inspect,CachePending
            try:row,header,ready=reader_row(self,book["id"])
            except ApiError:row,header,ready=book,None,False
            identity=(header or {}).get("identity") if ready and header is not None else self._cached_identity(row)
            if not identity:
                if cache_only:return out
                identity,error=self.corpus_identity_for_book(row)
            if not identity:return out
            try:return inspect(self,dict(row,content=identity),identity,cache_only=cache_only).get("verified_local_map",{})
            except CachePending:return out
        else:
            listing={"voices":[dict(key=key,voice_id=str(idx.get("voice_id") or ""),
                                    voice_name=str(idx.get("voice_name") or ""))
                               for key,idx in indexes.items()]}
        for voice in listing.get("voices") or []:
            if not isinstance(voice, dict):
                continue
            key = str(voice.get("key") or "legacy")
            try:
                index = indexes[key] if indexes is not None else self._read_corpus_index(book, audio, key)
            except ApiError:
                continue
            chapters: dict[int, int] = {}
            details: dict[int, dict] = {}
            for chapter in index.get("chapters") or []:
                if not isinstance(chapter, dict):
                    continue
                try:
                    chapter_index = int(chapter.get("index"))
                except (TypeError, ValueError):
                    continue
                if chapter_index >= 0:
                    chunk_list = [chunk for chunk in (chapter.get("chunks") or [])
                                  if isinstance(chunk, dict)]
                    chapters[chapter_index] = len(chunk_list)
                    details[chapter_index] = {
                        "md5": chapter.get("md5"),
                        "chunks": len(chunk_list),
                        "bytes": sum(as_int(chunk.get("bytes"), 0) for chunk in chunk_list),
                        "duration_ms": sum(
                            as_int(chunk.get("duration_ms"), 0) for chunk in chunk_list
                        ),
                        "title": str(chapter.get("title") or ""),
                        "sample": str(chapter.get("sample") or ""),
                    }
            out[key] = {"voice": voice, "chapters": chapters, "details": details}
        return out

    @staticmethod
    def _remote_variant_public(row: dict) -> dict:
        return {
            "book_id": str(row.get("book_id") or ""),
            "variant_id": str(row.get("variant_id") or ""),
            "voice_id": str(row.get("voice_id") or ""),
            "voice_name": str(row.get("voice_name") or ""),
            "speed": float(row.get("speed") or 1.0),
            "done_chapters": as_int(row.get("done_chapters"), 0),
            "total_chapters": as_int(row.get("total_chapters"), 0),
            "chunks_done": as_int(row.get("chunks_done"), 0),
            "chunks_total": as_int(row.get("chunks_total"), 0),
            "bytes": as_int(row.get("bytes"), 0),
            "duration_ms": as_int(row.get("duration_ms"), 0),
            "ready": bool(row.get("ready")),
            "updated_at": row.get("updated_at") or "",
        }

    @staticmethod
    def _absorb_md5_lookup(doc: dict, variant_rows: dict, chapter_map: dict,
                           remote_book: dict) -> list[str]:
        """把一次 by-md5 查询结果并进"章节 md5 → 音色单元"的合并视图。"""
        book_row = doc.get("book") or {}
        if isinstance(book_row, dict):
            for field in ("book_id", "name", "md5"):
                if book_row.get(field) and not remote_book.get(field):
                    remote_book[field] = book_row[field]
        for row in doc.get("voices") or []:
            if isinstance(row, dict) and row.get("variant_id"):
                variant_rows.setdefault(str(row["variant_id"]), row)
        order: list[str] = []
        for row in doc.get("chapters") or []:
            if not isinstance(row, dict):
                continue
            md5 = str(row.get("md5") or "")
            if not md5:
                continue
            order.append(md5)
            try:
                chapter_index = int(row.get("index"))
            except (TypeError, ValueError):
                chapter_index = 0
            cells: dict[str, dict] = {}
            for cell in row.get("voices") or []:
                if not isinstance(cell, dict) or not cell.get("variant_id"):
                    continue
                cell = dict(cell)
                cell.setdefault("chapter_index", chapter_index)
                cell.setdefault("chapter_md5", md5)
                cells[str(cell["variant_id"])] = cell
            entry = chapter_map.get(md5)
            if entry is None:
                chapter_map[md5] = {
                    "index": chapter_index,
                    "title": str(row.get("title") or ""),
                    "chars": as_int(row.get("chars"), 0),
                    "sentences": as_int(row.get("sentences"), 0),
                    "cells": cells,
                }
            else:
                for vid, cell in cells.items():
                    entry["cells"].setdefault(vid, cell)
        return order

    @staticmethod
    def _absorb_chapter_hits(by_md5: dict, variant_rows: dict, chapter_map: dict) -> None:
        """把 POST /by-chapter-md5 的结果并进合并视图（跨登记记录找回同一章的音色）。"""
        for md5, hits in (by_md5 or {}).items():
            if not isinstance(hits, list):
                continue
            md5 = str(md5 or "")
            if not md5:
                continue
            entry = chapter_map.get(md5)
            for hit in hits:
                if not isinstance(hit, dict):
                    continue
                book_id = str(hit.get("book_id") or "")
                chapter_index = as_int(hit.get("chapter_index"), 0)
                if entry is None:
                    entry = {
                        "index": chapter_index,
                        "title": str(hit.get("title") or ""),
                        "chars": as_int(hit.get("chars"), 0),
                        "sentences": as_int(hit.get("sentences"), 0),
                        "cells": {},
                    }
                    chapter_map[md5] = entry
                for cell in hit.get("voices") or []:
                    if not isinstance(cell, dict) or not cell.get("variant_id"):
                        continue
                    variant_id = str(cell["variant_id"])
                    merged = dict(cell)
                    merged.setdefault("book_id", book_id)
                    merged.setdefault("chapter_index", chapter_index)
                    merged.setdefault("chapter_md5", md5)
                    entry["cells"].setdefault(variant_id, merged)
                    variant_rows.setdefault(
                        variant_id,
                        {
                            "variant_id": variant_id,
                            "voice_id": str(cell.get("voice_id") or ""),
                            "voice_name": str(cell.get("voice_name") or ""),
                            "book_id": book_id,
                            "speed": float(cell.get("speed") or 1.0),
                            "done_chapters": 1,
                            "chapters": 1,
                        },
                    )

    def corpus_identity_for_book(self,book,refresh=False):
        return self.identity_for_book(book,refresh=refresh)

    def readaloud_corpus_directory(self,book_id):
        from .voices_catalog import directory
        return directory(self,book_id)

    def readaloud_corpora(self, book_id: str, service_id: str = "",
                          refresh: bool = False, *, _scan_context=None, _modal_context=None) -> dict:
        """按内容 md5 发现"同一本书在服务端有哪些音色语料"，并和本地语料对齐。

        只读接口：不下载、不合成。管理页的"朗读数据"对话框用它展示 章节 × 音色 矩阵。
        没有朗读服务时仍返回本地语料，只是 remote.available=False。
        """
        service_error=""
        if _modal_context is not None:
            book,identity,service,modal_public=_modal_context
            local_map={};remote_catalog=[];identity_error=""
        elif _scan_context is None:
            # Explicit sync planning needs real current coverage and remote
            # identity, but it need not rebuild all local books or read the
            # same manifest/index twice. The HTTP compatibility route is
            # asynchronous; this internal path retains its exact contract.
            from .manage_catalog import reader_row,_public
            from .stats_cache import inspect
            try:book,header,ready=reader_row(self,book_id)
            except ApiError:book=self.get_book_raw(book_id);header=None;ready=False
            service=None
            try:service=self._service_snapshot(service_id)
            except ApiError as exc:service_error=exc.message
            identity=(header or {}).get("identity") if ready and header is not None else None
            if not identity:identity,identity_error=self.corpus_identity_for_book(book,refresh=refresh)
            else:identity_error=""
            identity=dict(identity or {})
            if header is not None and ready and identity.get("book_md5")==header.get("book_md5"):
                identity.setdefault("book_id_candidate",header.get("book_id"))
            book=dict(book,content=identity)
            stats=inspect(self,book,identity)
            local_map=stats.get("verified_local_map",{})
            public=_public(self,book,header,bool(identity),{},scan=True,stats_precomputed=stats)
            remote_catalog=None
        else:
            book,identity,local_map,service,remote_catalog=_scan_context
            identity_error=""
        base = normalize_service_url(service.get("url")) if service else ""
        local_voices = [info["voice"] for info in local_map.values()]
        local_chapters = [row for row in (identity.get("chapters") or []) if isinstance(row, dict)]
        local_md5s = [str(row.get("md5") or "") for row in local_chapters]
        book_md5 = str(identity.get("book_md5") or "")
        def lookup_book(value,**kwargs):
            if _modal_context is not None:kwargs["matrix_strict"]=True
            return self._remote_book_by_md5(base,value,**kwargs)
        def lookup_chapters(md5s):
            if _modal_context is None:return self._remote_chapters_by_md5s(base,md5s)
            merged={}
            for offset in range(0,len(md5s),MAX_CHAPTER_MD5S):
                part=self._remote_chapters_by_md5s(base,md5s[offset:offset+MAX_CHAPTER_MD5S],matrix_strict=True)
                if not isinstance(part,dict) or not isinstance(part.get("by_md5"),dict):raise ApiError(502,"服务端章节语料返回不完整")
                merged.update(part["by_md5"])
            return {"by_md5":merged}

        payload: dict = {
            "book": modal_public if _modal_context is not None else public if _scan_context is None else {"id":book_id},
            "service": self._service_public(service) if service else {},
            "identity": identity,
            "local": {
                "audio_dir_abs": str(self.resolve_audio(book) or ""),
                "voices": local_voices,
                "has_data": bool(local_voices),
                "bytes": 0,
                "duration_ms": 0,
            },
            "remote": {
                "available": True,
                "matched_by": [],
                "book_id": "",
                "book_md5": "",
                "name": "",
                "aligned": False,
                "chapters": 0,
                "voices": 0,
            },
            "registration": {
                "book_id_candidate": str(identity.get("book_id_candidate") or ""),
                "remote_book_id": "",
                "can_reuse": False,
                "needs_register": True,
            },
            "voices": [],
            "chapters": [],
            "available_voices": [],
            "remote_books": [],
            "warnings": [],
            "error": "",
        }
        payload["local"]["bytes"] = int(payload["book"].get("audio_size") or 0)
        payload["local"]["duration_ms"] = int(payload["book"].get("audio_duration_ms") or 0)
        if identity_error:
            payload["warnings"].append(identity_error)
        if not book_md5:
            payload["error"] = (
                identity_error
                or "无法计算这本书的内容 md5（电子书文件不可访问），请先修正书籍路径"
            )

        if not service:
            payload["remote"]["available"] = False
            if not payload["error"]:
                payload["error"] = service_error or "还没有添加朗读服务"
            payload["warnings"].append("还没有可用的朗读服务，只能查看/管理本地语料。")
        else:
            try:
                payload["remote_books"] = (self._remote_books(base,audio_only=True) if remote_catalog is None else remote_catalog)
            except ApiError as exc:
                payload["remote"]["available"] = False
                if not payload["error"]:
                    payload["error"] = str(exc)
                payload["warnings"].append("朗读服务连接失败，只能查看本地语料。")

        variant_rows: dict[str, dict] = {}
        chapter_map: dict[str, dict] = {}
        remote_book: dict = {}
        matched_by: list[str] = []
        chapter_mode = False
        source_matched = False

        if payload["remote"]["available"] and book_md5:
            found = None
            candidates: list[tuple[str, str]] = []
            cached = book.get("remote_books") if isinstance(book.get("remote_books"), dict) else {}
            cached_info = cached.get(base) if isinstance(cached.get(base), dict) else {}
            if cached_info.get("md5"):
                candidates.append(("remote_book_md5", str(cached_info["md5"])))
            for field in ("book_md5", "file_md5", "text_md5"):
                value = str(identity.get(field) or "")
                if value and (field, value) not in candidates:
                    candidates.append((field, value))
            found_list: list[tuple[str, str, dict]] = []
            for field, value in candidates:
                try:
                    hit = lookup_book(value)
                except ApiError as exc:
                    payload["error"] = str(exc)
                    hit = None
                    break
                if hit:
                    found_list.append((field, value, hit))
            if found_list:
                # 同一本书可能有多个登记记录（book_md5 不同但 file_md5 / text_md5 相同）：
                # 优先选有音色数据的记录，并把其它命中的记录一起并进来。
                found_list.sort(
                    key=lambda item: (
                        1 if (item[2].get("voices") or []) else 0,
                        1 if item[0] == "book_md5" else 0,
                    ),
                    reverse=True,
                )
                matched_field, matched_value, found = found_list[0]
                matched_by = list(found.get("query", {}).get("matched_by") or [matched_field])
            if payload["error"]:
                payload["remote"]["available"] = False
            elif found:
                matched_id = str((found.get("book") or {}).get("book_id") or "")
                remote_md5s = self._absorb_md5_lookup(
                    found, variant_rows, chapter_map, remote_book
                )
                # 同一 md5 可能有多条登记记录（不同客户端各登记过一次）：
                # 把其它记录里同一章的其它音色也并进来，避免"新记录只合成了一章"时看不到旧数据。
                extra_books = [
                    row for row in (found.get("books") or [])
                    if isinstance(row, dict) and str(row.get("book_id") or "") != matched_id
                ]
                for row in extra_books[:5]:
                    try:
                        extra = lookup_book(matched_value, book_id=str(row.get("book_id") or ""))
                    except ApiError:
                        if _modal_context is not None:raise
                        extra = None
                    if extra:
                        self._absorb_md5_lookup(extra, variant_rows, chapter_map, {})
                for field, value, other in found_list[1:]:
                    other_book = other.get("book") if isinstance(other.get("book"), dict) else {}
                    if (
                        str(other_book.get("file_md5") or "") == str(identity.get("file_md5") or "")
                        or str(other_book.get("text_md5") or "") == str(identity.get("text_md5") or "")
                    ):
                        source_matched = True
                    self._absorb_md5_lookup(other, variant_rows, chapter_map, {})
                primary_book = found.get("book") if isinstance(found.get("book"), dict) else {}
                if (
                    str(primary_book.get("file_md5") or "") == str(identity.get("file_md5") or "")
                    or str(primary_book.get("text_md5") or "") == str(identity.get("text_md5") or "")
                ):
                    source_matched = True
                # 有些章的数据可能登记在"另一条记录"里（例如另一版电子书只补了部分章节）：
                # 对这些还没对上音色的章，再按章节 md5 批量找一次。
                covered = {
                    md5 for md5, entry in chapter_map.items() if entry.get("cells")
                }
                missing_md5s = [md5 for md5 in local_md5s if md5 and md5 not in covered]
                if missing_md5s:
                    try:
                        grid = lookup_chapters(missing_md5s)
                    except ApiError:
                        if _modal_context is not None:raise
                        grid = None
                    if grid and isinstance(grid.get("by_md5"), dict):
                        self._absorb_chapter_hits(
                            grid["by_md5"], variant_rows, chapter_map
                        )
                payload["remote"]["aligned"] = (
                    bool(local_md5s) and remote_md5s == local_md5s
                )
                payload["registration"]["can_reuse"] = bool(
                    payload["remote"]["aligned"]
                    and str(remote_book.get("md5") or "") == book_md5
                )
            elif local_md5s:
                # 整本书没命中：退化成"章节 md5"匹配（不同版本/补了序章也能对上）
                try:
                    batch = lookup_chapters(local_md5s)
                except ApiError as exc:
                    payload["error"] = str(exc)
                    payload["remote"]["available"] = False
                    batch = None
                if batch:
                    chapter_mode = True
                    matched_by = ["chapter_md5"]
                    by_md5 = batch.get("by_md5") if isinstance(batch.get("by_md5"), dict) else {}
                    # 按"命中章节数 + 音色数"选一本主书
                    scores: dict[str, list[int]] = {}
                    for md5, hits in by_md5.items():
                        for hit in hits:
                            if not isinstance(hit, dict):
                                continue
                            bid = str(hit.get("book_id") or "")
                            if not bid:
                                continue
                            scores.setdefault(bid, [0, 0])
                            scores[bid][0] += 1
                            scores[bid][1] += len(hit.get("voices") or [])
                    primary = ""
                    if scores:
                        primary = max(scores, key=lambda bid: (scores[bid][0], scores[bid][1]))
                    for md5, hits in by_md5.items():
                        chosen = None
                        for hit in hits:
                            if isinstance(hit, dict) and str(hit.get("book_id") or "") == primary:
                                chosen = hit
                                break
                        if chosen is None and hits and isinstance(hits[0], dict):
                            chosen = hits[0]
                        if chosen is None:
                            continue
                        cells = {}
                        for cell in chosen.get("voices") or []:
                            if not isinstance(cell, dict) or not cell.get("variant_id"):
                                continue
                            cells[str(cell["variant_id"])] = cell
                            variant_rows.setdefault(
                                str(cell["variant_id"]),
                                {
                                    **self._remote_variant_public(cell),
                                    "done_chapters": 1,
                                },
                            )
                        chapter_map[md5] = {
                            "index": as_int(chosen.get("chapter_index"), 0),
                            "title": str(chosen.get("title") or ""),
                            "chars": as_int(chosen.get("chars"), 0),
                            "sentences": as_int(chosen.get("sentences"), 0),
                            "cells": cells,
                        }
                        remote_book.setdefault("book_id", str(chosen.get("book_id") or ""))
                        remote_book.setdefault("name", str(chosen.get("name") or ""))
                        remote_book.setdefault("md5", str(chosen.get("book_md5") or ""))
                    if primary:
                        remote_book["book_id"] = primary
                    payload["remote"]["aligned"] = False

            if remote_book:
                payload["remote"].update(
                    {
                        "book_id": str(remote_book.get("book_id") or ""),
                        "book_md5": str(remote_book.get("md5") or ""),
                        "name": str(remote_book.get("name") or ""),
                        "chapters": len(chapter_map),
                        "voices": len(variant_rows),
                        "matched_by": matched_by,
                    }
                )
                payload["registration"]["remote_book_id"] = payload["remote"]["book_id"]
            else:
                payload["remote"]["matched_by"] = matched_by
                payload["remote"]["chapters"] = 0
                payload["remote"]["voices"] = 0
            if book_md5 and payload["remote"]["book_md5"] and payload["remote"]["book_md5"] != book_md5:
                payload["warnings"].append(
                    "服务端命中的是章节 md5（整本书内容不完全一致），只下载能按章节 md5 对上的章节。"
                )

        # Only a read-only, exact raw-source contract proof can permit a
        # later explicit upgrade. Matching a title or old text MD5 alone is
        # never authority to download by chapter position.
        future_chapters={}
        if (_modal_context is not None and source_matched and payload["remote"]["available"]
                and remote_book.get("book_id") and remote_book.get("md5") != book_md5):
            rid=str(remote_book["book_id"]);upgrade={"available":False,"book_id":rid,"book_md5":str(remote_book.get("md5") or "")}
            try:
                from .split_contract import validate
                if not getattr(self,"_canonical_ref",lambda b:False)(book):raise ValueError("本地书籍暂无规范SQL正文")
                before=self._snapshot_for(book)
                if before["book_md5"]!=book_md5:raise ValueError("本地正文已变化，请刷新")
                contract=self._remote_split_contract(base,rid)
                if contract.get("book_id")!=rid or contract.get("book_md5")!=upgrade["book_md5"]:raise ValueError("远端分句合同与所选书目不一致")
                proof=validate(before["text"].encode("utf8"),contract)
                if int(proof["contract"]["splitter_version"])<as_int(identity.get("splitter_version"),0):
                    raise ValueError("远端分句规则旧于本机，不自动降级；可在远端按本机当前版本合成")
                future_chapters={int(ch["index"]):ch for ch in proof["summary"]["chapters"]}
                upgrade.update(available=True,revision=proof["remote_revision"],source_sha256=proof["source_sha256"],local_revision=before["revision"])
            except ApiError as exc:
                upgrade["reason"]=str(self._matrix_remote_error(exc,"GET",f"/api/v1/reader/books/{quote(rid,safe='')}/split-contract"))
            except (ValueError,KeyError,TypeError,UnicodeError) as exc:upgrade["reason"]=str(exc)
            payload["remote"]["split_upgrade"]=upgrade

        # 章节 = 电子书章节 + 本地语料里出现过的章节（电子书暂时不可访问时也能管理）
        chapter_seeds: dict[int, dict] = {}
        for row in local_chapters:
            try:
                chapter_index = int(row.get("index"))
            except (TypeError, ValueError):
                continue
            if chapter_index >= 0:
                chapter_seeds[chapter_index] = row
        for info in local_map.values():
            for chapter_index, detail in (info.get("details") or {}).items():
                if chapter_index not in chapter_seeds:
                    chapter_seeds[chapter_index] = {
                        "index": chapter_index,
                        "title": str((detail or {}).get("title") or ""),
                        "md5": "",
                        "chars": 0,
                        "sentences": 0,
                    }

        # 逐章对齐 + 每章的音色覆盖
        remote_by_index: dict[int, dict] = {}
        if source_matched:
            for entry in chapter_map.values():
                entry_index = as_int((entry or {}).get("index"), -1)
                if entry_index < 0:
                    continue
                prev = remote_by_index.get(entry_index)
                if prev is None or len((entry or {}).get("cells") or {}) > len(prev.get("cells") or {}):
                    remote_by_index[entry_index] = entry
        chapters_out: list[dict] = []
        for local_index in sorted(chapter_seeds):
            local = chapter_seeds[local_index]
            md5 = str(local.get("md5") or "")
            future=future_chapters.get(local_index)
            target_md5=str(future["md5"]) if future else md5
            remote_entry = chapter_map.get(target_md5)
            cells: list[dict] = []
            local_cells: list[dict] = []
            if remote_entry:
                for variant_id, cell in remote_entry["cells"].items():
                    row = variant_rows.get(variant_id) or {}
                    cells.append(
                        {
                            **self._remote_variant_public({**row, **cell}),
                            "remote_index": as_int(
                                cell.get("chapter_index"), remote_entry["index"]
                            ),
                            "book_id": str(cell.get("book_id") or row.get("book_id") or ""),
                            "chunks_done": as_int(cell.get("chunks_done"), 0),
                            "chunks_total": as_int(cell.get("chunks_total"), 0),
                            "ready": bool(cell.get("ready")),
                            "export_url": str(cell.get("export_url") or ""),
                            "audio_url": str(cell.get("audio_url") or ""),
                        }
                    )
            for key, info in local_map.items():
                chunks = info["chapters"].get(local_index)
                if chunks is None:
                    continue
                voice = info["voice"]
                detail = (info.get("details") or {}).get(local_index) or {}
                if md5 and detail.get("md5") and detail["md5"] != md5:
                    continue
                local_cells.append(
                    {
                        "key": key,
                        "voice_id": str(voice.get("voice_id") or ""),
                        "voice_name": str(voice.get("voice_name") or ""),
                        "chunks": int(chunks),
                        "covered_sentences": detail.get("covered_sentences"),
                        "expected_sentences": detail.get("expected_sentences"),
                        "complete": detail.get("complete") is True,
                        "bytes": as_int(detail.get("bytes"), 0),
                        "duration_ms": as_int(detail.get("duration_ms"), 0),
                        "sample": str(detail.get("sample") or ""),
                    }
                )
            chapters_out.append(
                {
                    "index": local_index,
                    "title": str(local.get("title") or ""),
                    "md5": md5,
                    "chars": as_int(local.get("chars"), 0),
                    "sentences": as_int(local.get("sentences"), 0),
                    "vol": as_int(local.get("vol"), -1),
                    "volume_title": str(local.get("volume_title") or ""),
                    "remote": (
                        {
                            "matched": target_md5==md5,
                            "upgrade_match": bool(future and target_md5!=md5),
                            "target_md5":target_md5,
                            "remote_index": remote_entry["index"],
                            "title": remote_entry["title"],
                        }
                        if remote_entry
                        else {"matched": False,"upgrade_match":bool(future),"target_md5":target_md5,"remote_index":None,"title":""}
                    ),
                    "local": local_cells,
                    "voices": cells,
                }
            )

        if _scan_context is not None:
            payload["chapters"]=chapters_out
            return payload

        # 音色汇总：服务端每条变体 + 本地语料
        voice_rows_out: list[dict] = []
        local_by_voice: dict[str, list[dict]] = {}
        for key, info in local_map.items():
            voice = info["voice"]
            local_by_voice.setdefault(str(voice.get("voice_id") or ""), []).append(voice)
        for variant_id, row in variant_rows.items():
            public = self._remote_variant_public(row)
            matched_chapters = [
                chapter for chapter in chapters_out
                if any(cell.get("variant_id") == variant_id for cell in chapter.get("voices") or [])
            ]
            public["done_chapters"] = max(public["done_chapters"], len(matched_chapters))
            public["local"] = local_by_voice.get(public["voice_id"], [])
            public["downloadable_chapters"] = len(matched_chapters)
            voice_rows_out.append(public)
        voice_rows_out.sort(
            key=lambda row: (row.get("done_chapters") or 0, row.get("updated_at") or ""),
            reverse=True,
        )
        payload["voices"] = voice_rows_out
        payload["chapters"] = chapters_out

        # 音色库：服务端所有音色（含还没生成数据的 → 可提示合成）
        catalog: list[dict] = []
        seen_voice_ids: set[str] = set()
        remote_voices = []
        if payload["remote"]["available"]:
            remote_voices = self._remote_voice_catalog(base, matrix_strict=True) if _modal_context is not None else self._remote_voice_catalog(base)
        for item in remote_voices:
            voice_id = str(item.get("voice_id") or "")
            if not voice_id:
                continue
            seen_voice_ids.add(voice_id)
            variants = [row for row in voice_rows_out if row.get("voice_id") == voice_id]
            local_items = local_by_voice.get(voice_id, [])
            catalog.append(
                {
                    "voice_id": voice_id,
                    "name": str(item.get("name") or ""),
                    "source": str(item.get("source") or ""),
                    "engine_hint": str(item.get("engine_hint") or ""),
                    "server_catalog": True,
                    "status": str(item.get("status") or ""),
                    "attributes": item.get("attributes") or {},
                    "server": {
                        "has_data": bool(variants),
                        "variants": [row["variant_id"] for row in variants],
                        "chapters": sum(int(row.get("downloadable_chapters") or 0) for row in variants),
                        "chunks_done": sum(int(row.get("chunks_done") or 0) for row in variants),
                    },
                    "local": {
                        "has_data": bool(local_items),
                        "keys": [str(voice.get("key") or "") for voice in local_items],
                        "chapters": sum(
                            1
                            for info in local_map.values()
                            if str(info["voice"].get("voice_id") or "") == voice_id
                            for _ in info["chapters"]
                        ),
                    },
                }
            )
        for voice_id, variants in local_by_voice.items():
            if voice_id and voice_id not in seen_voice_ids:
                seen_voice_ids.add(voice_id)
                catalog.append(
                    {
                        "voice_id": voice_id,
                        "name": str(variants[0].get("voice_name") or ""),
                        "source": "local",
                        "engine_hint": "",
                        "status": "",
                        "attributes": {},
                        "server": {"has_data": False, "variants": [], "chapters": 0, "chunks_done": 0},
                        "local": {
                            "has_data": True,
                            "keys": [str(voice.get("key") or "") for voice in variants],
                            "chapters": 0,
                        },
                    }
                )
        payload["available_voices"] = catalog
        if not payload["remote"]["available"] and not payload["error"]:
            payload["error"] = "朗读服务不可用"
        if payload["remote"]["available"] and not payload["remote"]["book_id"] and not payload["error"]:
            payload["error"] = "服务端还没有这本书的朗读数据，可以按音色合成后下载"
        return payload

    # ---- 浏览朗读服务端（只读） -----------------------------------------

    def local_books_brief(self) -> list[dict]:
        """Legacy local-candidate list aliases the exact current header directory."""
        from .browse_catalog import local_directory
        return local_directory(self)

    @staticmethod
    def _browse_download_summary(identity: dict, local_corpora: dict,
                                 remote: dict, remote_file_md5: str = "",
                                 remote_text_md5: str = "") -> dict:
        """统计服务端这本书还有多少语料是本地没有的（章 / 时长 / 大小）。"""
        empty = {
            "downloadable_chapters": 0,
            "downloadable_cells": 0,
            "downloadable_chunks": 0,
            "downloadable_duration_ms": 0,
            "downloadable_bytes": 0,
            "downloadable_voices": [],
        }
        chapters = remote.get("chapters") if isinstance(remote.get("chapters"), list) else []
        voices = remote.get("voices") if isinstance(remote.get("voices"), list) else []
        if not chapters or not voices:
            return empty
        identity = identity if isinstance(identity, dict) else {}
        local_by_md5: dict[str, int] = {}
        local_by_index: dict[int, dict] = {}
        for row in identity.get("chapters") or []:
            if not isinstance(row, dict):
                continue
            idx = as_int(row.get("index"), -1)
            if idx < 0:
                continue
            md5 = str(row.get("md5") or "")
            if md5 and md5 not in local_by_md5:
                local_by_md5[md5] = idx
            if idx not in local_by_index:
                local_by_index[idx] = row
        source_match = bool(
            (remote_file_md5 and remote_file_md5 == str(identity.get("file_md5") or ""))
            or (remote_text_md5 and remote_text_md5 == str(identity.get("text_md5") or ""))
        )
        aligned: dict[int, int | None] = {}
        for chapter in chapters:
            if not isinstance(chapter, dict):
                continue
            idx = as_int(chapter.get("index"), -1)
            if idx < 0:
                continue
            local_index = local_by_md5.get(str(chapter.get("md5") or ""))
            if local_index is None and source_match:
                local_row = local_by_index.get(idx)
                remote_title = str(chapter.get("title") or "").strip()
                local_title = str((local_row or {}).get("title") or "").strip()
                if local_row is not None and (
                    not remote_title or not local_title or remote_title == local_title
                ):
                    local_index = idx
            aligned[idx] = local_index
        if not any(local_index is not None for local_index in aligned.values()):
            # 本地书和这本书完全对不上章节（同名不同内容）：点进去也没法下载。
            return empty
        voice_keys: dict[str, list[str]] = {}
        for key, info in (local_corpora or {}).items():
            if not isinstance(info, dict):
                continue
            voice = info.get("voice") if isinstance(info.get("voice"), dict) else {}
            voice_id = str(voice.get("voice_id") or "")
            voice_keys.setdefault(voice_id, []).append(str(key))
        missing_chapters: set[int] = set()
        missing_voice_ids: set[str] = set()
        cells = chunks = duration_ms = total_bytes = 0
        for voice in voices:
            if not isinstance(voice, dict):
                continue
            voice_id = str(voice.get("voice_id") or "")
            chapter_cells = voice.get("chapters")
            if not isinstance(chapter_cells, dict):
                continue
            keys = voice_keys.get(voice_id, [])
            for raw_index, cell in chapter_cells.items():
                if not isinstance(cell, dict):
                    continue
                chapter_index = as_int(raw_index, -1)
                if chapter_index < 0:
                    continue
                chunks_done = as_int(cell.get("chunks_done"), 0)
                if chunks_done <= 0:
                    continue
                local_index = aligned.get(chapter_index)
                local_chunks = 0
                if local_index is not None:
                    for key in keys:
                        info = (local_corpora or {}).get(key) or {}
                        local_chapters = (
                            info.get("chapters")
                            if isinstance(info.get("chapters"), dict) else {}
                        )
                        local_chunks = max(
                            local_chunks, as_int(local_chapters.get(local_index), 0)
                        )
                if local_chunks >= chunks_done:
                    continue
                missing = chunks_done - local_chunks
                ratio = missing / chunks_done
                missing_chapters.add(chapter_index)
                cells += 1
                chunks += missing
                duration_ms += int(round(as_int(cell.get("duration_ms"), 0) * ratio))
                total_bytes += int(round(as_int(cell.get("bytes"), 0) * ratio))
                if voice_id:
                    missing_voice_ids.add(voice_id)
        if not cells:
            return empty
        return {
            "downloadable_chapters": len(missing_chapters),
            "downloadable_cells": cells,
            "downloadable_chunks": chunks,
            "downloadable_duration_ms": duration_ms,
            "downloadable_bytes": total_bytes,
            "downloadable_voices": sorted(missing_voice_ids),
        }

    def _remote_book_corpus(self, base: str, remote_book_id: str) -> dict:
        """读取服务端一本书所有音色的逐章语料；旧服务端退回默认音色 status。"""
        rid = quote(str(remote_book_id or ""), safe="")
        if not rid:
            return {}
        try:
            data = self._tts_get_json(base, f"/api/v1/reader/books/{rid}/corpus")
            if isinstance(data, dict) and isinstance(data.get("voices"), list):
                return data
        except ApiError:
            pass
        try:
            status = self._tts_get_json(base, f"/api/v1/reader/books/{rid}/status")
        except ApiError:
            return {}
        if not isinstance(status, dict):
            return {}
        chapters = [
            row for row in status.get("chapters") or [] if isinstance(row, dict)
        ]
        if not chapters:
            return {}
        cells: dict[str, dict] = {}
        for row in chapters:
            idx = as_int(row.get("index"), -1)
            if idx < 0:
                continue
            cells[str(idx)] = {
                "chunks_done": as_int(row.get("chunks_done"), 0),
                "chunks_total": as_int(row.get("chunks_total"), 0),
                "ready": bool(row.get("ready")),
                "bytes": as_int(row.get("bytes"), 0),
                "duration_ms": as_int(row.get("duration_ms"), 0),
            }
        return {
            "book_id": str(remote_book_id or ""),
            "name": str(status.get("name") or ""),
            "md5": str(status.get("md5") or ""),
            "chapters": [
                {
                    "index": as_int(row.get("index"), -1),
                    "title": str(row.get("title") or ""),
                    "md5": str(row.get("md5") or ""),
                }
                for row in chapters
            ],
            "voices": [{
                "variant_id": str(status.get("variant_id") or ""),
                "voice_id": str(status.get("voice_id") or ""),
                "voice_name": str(status.get("voice_name") or ""),
                "chapters": cells,
            }],
        }

    def browse_service(self, service_id: str = "", *, directory_only: bool = False) -> dict:
        """朗读服务端有哪些书（按名称给出本地候选，点进去再按 md5 对齐）。"""
        service = self._service_snapshot(service_id) if directory_only else self._service_raw(service_id)
        base = normalize_service_url(service.get("url"))
        payload: dict = {
            "service": self._service_public(service),
            "books": [],
            "local_books": [],
            "directory_only": bool(directory_only),
            "error": "",
        }
        try:
            remote_books = self._remote_books(base)
        except ApiError as exc:
            payload["error"] = str(exc)
            return payload
        if directory_only:
            from .browse_catalog import local_directory
            payload["local_books"]=local_directory(self)
        else:
            payload["local_books"]=self.local_books_brief()
        local = payload["local_books"]
        local_raw={}
        if not directory_only:
            try:
                with self.lock:
                    books_doc=read_json_file(self.books_file, {"version":1,"books":[]})
                local_raw={str(row.get("id")):row for row in books_doc.get("books") or [] if isinstance(row,dict)}
            except Exception:  # noqa: BLE001
                pass
        summary_jobs: list[tuple[dict, dict, dict]] = []
        for book in remote_books:
            name = str(book.get("name") or "").strip()
            key = normalize_book_name(name)
            remote_id = str(book.get("book_id") or "")
            matches = []
            seen_ids: set[str] = set()
            remote_md5 = str(book.get("md5") or "")
            remote_file_md5 = str(book.get("file_md5") or "")
            remote_text_md5 = str(book.get("text_md5") or "")
            for row in local:
                local_name = str(row.get("name") or "").strip()
                reason = ""
                if book.get("work_id") and book["work_id"] == row.get("work_id"):
                    reason = "work_id"
                elif name and local_name == name:
                    reason = "name"
                elif key and normalize_book_name(local_name) == key:
                    reason = "normalized"
                elif remote_id and str(row.get("book_id_candidate") or "") == remote_id:
                    reason = "book_id"
                elif remote_md5 and row.get("book_md5") == remote_md5:
                    reason = "md5"
                elif remote_file_md5 and row.get("file_md5") == remote_file_md5:
                    reason = "file_md5"
                elif remote_text_md5 and row.get("text_md5") == remote_text_md5:
                    reason = "text_md5"
                if reason and row.get("id") not in seen_ids:
                    seen_ids.add(row.get("id"))
                    content_match = bool(
                        (remote_id and str(row.get("book_id_candidate") or "") == remote_id)
                        or (remote_md5 and row.get("book_md5") == remote_md5)
                        or (remote_file_md5 and row.get("file_md5") == remote_file_md5)
                        or (remote_text_md5 and row.get("text_md5") == remote_text_md5)
                    )
                    matches.append({
                        **row,
                        "match_reason": reason,
                        "content_match": content_match,
                    })
            matches.sort(
                key=lambda row: (
                    0 if row.get("content_match") else 1,
                    0 if row.get("match_reason") == "work_id" else 1,
                    0 if row.get("identity_cached") else 1,
                )
            )
            book["local_candidates"] = matches[:5]
            local_match = next(
                (
                    row for row in matches
                    if remote_id
                    and str(row.get("book_id_candidate") or "") == remote_id
                ),
                None,
            )
            local_matched_by = "book_id" if local_match else ""
            if local_match is None:
                local_match = next(
                    (
                        row for row in matches
                        if remote_md5 and row.get("book_md5") == remote_md5
                    ),
                    None,
                )
                if local_match is not None:
                    local_matched_by = "md5"
            book["local_matched"] = bool(local_match)
            book["local_matched_by"] = local_matched_by
            book["local_book_id"] = str((local_match or {}).get("id") or "")
            if directory_only:
                book.update(dict(downloadable_state="pending",downloadable_chapters=None,
                    downloadable_cells=None,downloadable_chunks=None,downloadable_duration_ms=None,
                    downloadable_bytes=None,downloadable_voices=None))
                continue
            book.update({
                "downloadable_chapters": 0,
                "downloadable_cells": 0,
                "downloadable_chunks": 0,
                "downloadable_duration_ms": 0,
                "downloadable_bytes": 0,
                "downloadable_voices": [],
            })
            if matches and (not book.get("canonical") or book.get("registered") is True):
                local_book = local_raw.get(str(matches[0].get("id") or ""))
                if local_book is not None:
                    identity = self._cached_identity(local_book)
                    if not identity:
                        try:
                            identity, _ = self.identity_for_book(local_book)
                        except Exception:  # noqa: BLE001
                            identity = {}
                    if identity:
                        try:
                            corpora = self._local_corpus_map(local_book)
                        except Exception:  # noqa: BLE001
                            corpora = {}
                        summary_jobs.append((book, identity, corpora))

        def summarize(job: tuple[dict, dict, dict]) -> tuple[dict, dict] | None:
            book, identity, corpora = job
            try:
                data = self._remote_book_corpus(
                    base, str(book.get("book_id") or "")
                )
                if not data:
                    return None
                return book, self._browse_download_summary(
                    identity,
                    corpora,
                    data,
                    str(book.get("file_md5") or ""),
                    str(book.get("text_md5") or ""),
                )
            except Exception:  # noqa: BLE001
                LOG.debug(
                    "统计服务端书籍可下载数据失败：%s",
                    book.get("book_id"), exc_info=True,
                )
                return None

        if summary_jobs:
            try:
                with ThreadPoolExecutor(max_workers=min(8, len(summary_jobs))) as pool:
                    for result in pool.map(summarize, summary_jobs):
                        if not result:
                            continue
                        book, summary = result
                        if summary:
                            book.update(summary)
            except Exception:  # noqa: BLE001
                LOG.warning("统计朗读服务端可下载数据失败", exc_info=True)

        remote_books.sort(key=lambda row: (
            0 if as_int(row.get("downloadable_chapters"), 0) > 0 else 1,
            -as_int(row.get("downloadable_chapters"), 0),
            -as_int(row.get("downloadable_bytes"), 0),
        ))
        payload["books"] = remote_books
        return payload

    def reader_options(self, service_id: str = "") -> dict:
        """给"一键批量合成"页面：朗读服务的语料类型（profiles）与可用音色。"""
        service = self._service_raw(service_id)
        base = normalize_service_url(service.get("url"))
        payload = {
            "service": self._service_public(service),
            "settings": {},
            "profiles": [],
            "voices": [],
            "chunk_sentences": 0,
            "error": "",
        }
        try:
            data = self._tts_get_json(base, "/api/v1/reader/config")
        except ApiError as exc:
            payload["error"] = str(exc)
            return payload
        payload["settings"] = (
            data.get("settings") if isinstance(data.get("settings"), dict) else {}
        )
        payload["profiles"] = (
            data.get("profiles") if isinstance(data.get("profiles"), list) else []
        )
        payload["chunk_sentences"] = as_int(data.get("chunk_sentences"), 0)
        payload["voices"] = [
            row for row in self._remote_voice_catalog(base)
            if str(row.get("status") or "") != "draft"
        ]
        return payload

    def synth_stats(self, service_id: str = "", limit: int = 5) -> dict:
        """代理朗读服务的最近 N 条真实合成记录 RTF 统计（缓存命中不计入）。"""
        try:
            want = max(1, min(50, int(limit)))
        except (TypeError, ValueError):
            want = 5
        payload = {
            "limit": want,
            "samples": 0,
            "synth_ms": 0,
            "audio_ms": 0,
            "rtf": None,
            "items": [],
            "error": "",
        }
        try:
            service = self._service_raw(service_id)
            base = normalize_service_url(service.get("url"))
            data = self._tts_get_json(
                base, f"/api/v1/reader/synth-stats?limit={want}"
            )
        except ApiError as exc:
            payload["error"] = str(exc)
            return payload
        payload["samples"] = as_int(data.get("samples"), 0)
        payload["synth_ms"] = as_int(data.get("synth_ms"), 0)
        payload["audio_ms"] = as_int(data.get("audio_ms"), 0)
        rtf = data.get("rtf")
        try:
            rtf = float(rtf) if rtf is not None else None
        except (TypeError, ValueError):
            rtf = None
        if rtf is None and payload["audio_ms"] > 0:
            rtf = round(payload["synth_ms"] / payload["audio_ms"], 4)
        payload["rtf"] = rtf
        items = data.get("items")
        if isinstance(items, list):
            payload["items"] = [
                {
                    "ts": str(item.get("ts") or ""),
                    "elapsed_ms": as_int(item.get("elapsed_ms"), 0),
                    "audio_ms": as_int(item.get("audio_ms"), 0),
                    "voice_id": str(item.get("voice_id") or ""),
                    "engine": str(item.get("engine") or ""),
                    "chars": as_int(item.get("chars"), 0),
                }
                for item in items
                if isinstance(item, dict)
            ]
        return payload

    def _map_local_for_remote(self, local_book_id: str, chapters: list[dict],
                              remote_book_md5: str, remote_file_md5: str = "",
                              remote_text_md5: str = "") -> dict:
        from .manage_catalog import reader_row
        from .browse_catalog import _align,_local_cells
        book,header,ready=reader_row(self,local_book_id)
        identity=(header or {}).get("identity") if header is not None and ready else self._cached_identity(book) if header is None else None
        remote=dict(md5=remote_book_md5,file_md5=remote_file_md5,text_md5=remote_text_md5)
        local=_align(chapters,remote,book,header,identity,bool(identity),"" if identity else "本地章节身份待核对")
        _local_cells(self,book,chapters,local,identity)
        return local

    def browse_remote_book(self, service_id: str, remote_book_id: str,
                           local_book_id: str = "", voice: str = "") -> dict:
        """服务端某本书的音色版本与逐章覆盖；可带上本地书做章节 md5 对齐。"""
        service = self._service_raw(service_id)
        base = normalize_service_url(service.get("url"))
        remote_book_id = str(remote_book_id or "").strip()
        if not remote_book_id:
            raise ApiError(400, "缺少服务端书籍 id")
        rid = quote(remote_book_id, safe="")
        query = f"?voice={quote(voice, safe='')}" if voice else ""
        status = self._tts_get_json(base, f"/api/v1/reader/books/{rid}/status{query}")
        variants = self._remote_book_voices(base, remote_book_id)
        if not variants:
            variants = [row for row in status.get("voices") or [] if isinstance(row, dict)]
        if not variants and (status.get("voice_id") or status.get("voice_name")):
            # 旧版 / 平铺目录的书没有 voices 列表：用 status 里记录的音色当默认版本，
            # 否则对话框里既看不到音色也看不到章节。
            status_chapters = [
                row for row in status.get("chapters") or [] if isinstance(row, dict)
            ]
            variants = [{
                "book_id": remote_book_id,
                "variant_id": str(status.get("variant_id") or ""),
                "voice_id": str(status.get("voice_id") or ""),
                "voice_name": str(status.get("voice_name") or ""),
                "speed": float(status.get("speed") or 1.0),
                "done_chapters": as_int(status.get("done_chapters"), 0),
                "total_chapters": as_int(status.get("total_chapters"), len(status_chapters)),
                "chunks_done": sum(as_int(row.get("chunks_done"), 0) for row in status_chapters),
                "chunks_total": sum(as_int(row.get("chunks_total"), 0) for row in status_chapters),
                "bytes": as_int(status.get("bytes"), 0),
                "duration_ms": as_int(status.get("duration_ms"), 0),
                "ready": False,
                "updated_at": status.get("updated_at") or "",
            }]
        normalized_variants = []
        for row in variants:
            variant_id = str(row.get("variant_id") or "")
            if not variant_id:
                variant_id = str(row.get("voice_id") or "legacy")
            normalized_variants.append({**row, "variant_id": variant_id})
        variants = normalized_variants
        variant_meta = {str(row.get("variant_id") or ""): row for row in variants}

        details: dict[str, dict] = {}
        for row in variants[:12]:
            variant_id = str(row.get("variant_id") or "")
            if not variant_id:
                continue
            status_variant = str(status.get("variant_id") or "")
            legacy_variant = str(status.get("voice_id") or "")
            if variant_id == status_variant or (not status_variant and variant_id == legacy_variant):
                details[variant_id] = status
                continue
            try:
                details[variant_id] = self._tts_get_json(
                    base,
                    f"/api/v1/reader/books/{rid}/status?voice={quote(variant_id, safe='')}",
                )
            except ApiError:
                continue
        if str(status.get("variant_id") or "") and str(status["variant_id"]) not in details:
            details[str(status["variant_id"])] = status

        chapter_rows: dict[int, dict] = {}
        for variant_id, detail in details.items():
            for row in detail.get("chapters") or []:
                if not isinstance(row, dict):
                    continue
                index = as_int(row.get("index"), -1)
                if index < 0:
                    continue
                entry = chapter_rows.setdefault(
                    index,
                    {
                        "index": index,
                        "title": str(row.get("title") or ""),
                        "md5": str(row.get("md5") or ""),
                        "chars": as_int(row.get("chars"), 0),
                        "sentences": as_int(row.get("sentences"), 0),
                        "cells": {},
                    },
                )
                if not entry["title"]:
                    entry["title"] = str(row.get("title") or "")
                entry["cells"][variant_id] = {
                    "variant_id": variant_id,
                    "voice_id": str(
                        (variant_meta.get(variant_id) or {}).get("voice_id")
                        or detail.get("voice_id") or ""
                    ),
                    "voice_name": str(
                        (variant_meta.get(variant_id) or {}).get("voice_name")
                        or detail.get("voice_name") or ""
                    ),
                    "chunks_done": as_int(row.get("chunks_done"), 0),
                    "chunks_total": as_int(row.get("chunks_total"), 0),
                    "duration_ms": as_int(row.get("duration_ms"), 0),
                    "bytes": as_int(row.get("bytes"), 0),
                    "ready": bool(row.get("ready")),
                }
        chapters = []
        for index in sorted(chapter_rows):
            entry = chapter_rows[index]
            cells = sorted(
                entry["cells"].values(),
                key=lambda cell: str(cell.get("voice_name") or cell.get("variant_id")),
            )
            chapters.append(
                {
                    "index": index,
                    "title": entry["title"],
                    "md5": entry["md5"],
                    "chars": entry["chars"],
                    "sentences": entry["sentences"],
                    "voices": cells,
                }
            )

        remote_book = {
            "book_id": remote_book_id,
            "name": str(status.get("name") or ""),
            "md5": str(status.get("md5") or ""),
            "file_md5": str(status.get("file_md5") or ""),
            "text_md5": str(status.get("text_md5") or ""),
            "total_chapters": as_int(status.get("total_chapters"), len(chapters)),
            "default_variant": str(status.get("variant_id") or ""),
            "storage_dir": str(status.get("storage_dir") or ""),
            "voices": sorted(
                (self._remote_variant_public(row) for row in variants),
                key=lambda row: (row.get("done_chapters") or 0, row.get("updated_at") or ""),
                reverse=True,
            ),
        }
        local = None
        if local_book_id:
            try:
                local = self._map_local_for_remote(
                    local_book_id,
                    chapters,
                    remote_book["md5"],
                    remote_book.get("file_md5") or "",
                    remote_book.get("text_md5") or "",
                )
            except ApiError as exc:
                if exc.status != 404:
                    local = {"error": str(exc), "book_id": local_book_id}
                # 404 说明本地记录刚被删除 / 前端还拿着旧 id：
                # 下面按 book_id / 内容 md5 重新匹配，避免一直报错而无法重新下载。
        if local is None:
            matched = self._find_local_book_for_remote(
                remote_book_id, remote_book.get("md5") or ""
            )
            if matched is not None:
                try:
                    local = self._map_local_for_remote(
                        str(matched.get("id") or ""),
                        chapters,
                        remote_book["md5"],
                        remote_book.get("file_md5") or "",
                        remote_book.get("text_md5") or "",
                    )
                except ApiError as exc:
                    if exc.status != 404:
                        local = {
                            "error": str(exc),
                            "book_id": str(matched.get("id") or ""),
                        }
        return {
            "service": self._service_public(service),
            "remote_book": remote_book,
            "chapters": chapters,
            "local": local,
            "local_books": self.local_books_brief(),
        }

    def _find_local_book_for_remote(self, remote_book_id: str,
                                    remote_md5: str = "") -> dict | None:
        """按当前规范 book_id 或整书旧/新内容 md5 找本地已收录的书。"""
        remote_book_id = str(remote_book_id or "").strip()
        remote_md5 = str(remote_md5 or "").strip().lower()
        with self.lock:
            doc = read_json_file(self.books_file, {"version": 1, "books": []})
            books = [
                copy.deepcopy(book)
                for book in (doc.get("books") or [])
                if isinstance(book, dict)
            ]
        fallback = None
        for book in books:
            identity = self._cached_identity(book)
            if not identity:
                try:
                    identity, _error = self.identity_for_book(book)
                except Exception:  # noqa: BLE001
                    identity = {}
            if not identity:
                continue
            candidate = str(identity.get("book_id_candidate") or "")
            if remote_book_id and candidate == remote_book_id:
                return book
            if (
                fallback is None
                and remote_md5
                and str(identity.get("book_md5") or "").strip().lower() == remote_md5
            ):
                fallback = book
        return fallback

    def _save_downloaded_ebook(self, name: str, raw: bytes) -> Path:
        safe = safe_filename(name, "book") + ".txt"
        target = self.books_dir / safe
        counter = 1
        while target.exists():
            try:
                if target.read_bytes() == raw:
                    return target
            except OSError:
                pass
            target = self.books_dir / (
                f"{safe_filename(Path(safe).stem)}-{counter}.txt"
            )
            counter += 1
        atomic_write_bytes(target, raw)
        try:
            os.chmod(target, 0o644)
        except OSError:
            pass
        return target

    def _remote_split_contract(self,base,remote_id):
        return self._tts_get_json(base,f"/api/v1/reader/books/{quote(remote_id,safe='')}/split-contract")

    def _ensure_remote_split(self,book,base,remote_id,status=None,*,expected_upgrade=None):
        """Before download, upgrade only an exact same-source pinned split contract."""
        local,note=self.identity_for_book(book)
        if not local.get("book_md5"):raise ApiError(409,note or "本地书籍正文指纹不可用")
        status=status or self._tts_get_json(base,f"/api/v1/reader/books/{quote(remote_id,safe='')}/status")
        actual=str(status.get("book_md5") or status.get("md5") or "");current_id=str(local.get("book_id_candidate") or "")
        if expected_upgrade is not None and (remote_id!=expected_upgrade.get("book_id") or actual!=expected_upgrade.get("book_md5")):
            raise ApiError(409,"远端分句版本已经变化，请重新核验")
        if actual==local["book_md5"] and (remote_id==current_id or status.get("id_version")!=2):return False
        if not actual:raise ApiError(409,"远端没有可验证的整书分句MD5")
        remote=self._remote_split_contract(base,remote_id)
        if remote.get("book_id")!=remote_id or remote.get("book_md5")!=actual:raise ApiError(409,"远端分句合同与选中书目不一致")
        adopt=getattr(self,"adopt_remote_split",None)
        if not adopt:raise ApiError(409,"本地书库无法保存版本化分句，请更新程序")
        if expected_upgrade is not None:
            if any(remote.get(k)!=expected_upgrade.get(k) for k in ("revision","source_sha256")):
                raise ApiError(409,"远端分句合同已经变化，请重新核验")
            if as_int((remote.get("book_id_contract") or {}).get("splitter_version"),0)<as_int(local.get("splitter_version"),0):
                raise ApiError(409,"远端分句规则旧于本机，不自动降级")
            return adopt(book,remote,expected_revision=expected_upgrade.get("local_revision"))
        return adopt(book,remote)

    def download_all_from_service(self, service_id: str,
                                  remote_book_id: str) -> dict:
        """把朗读服务端的一本书（电子书 + 全部已有朗读数据）下载到本地书库。

        电子书通过朗读服务的 ``GET /api/v1/reader/books/{book_id}/ebook`` 取回；
        本地按 ``book_id`` / 内容 md5 复用已有记录，否则保存到 ``data/books``
        并登记。随后为服务端所有已有数据的音色创建仅下载同步任务（不触发合成），
        没有朗读数据时只下载电子书。
        """
        service = self._service_raw(service_id)
        base = normalize_service_url(service.get("url"))
        remote_book_id = str(remote_book_id or "").strip()
        if not remote_book_id:
            raise ApiError(400, "缺少服务端书籍 id")
        rid = quote(remote_book_id, safe="")
        current=None
        try:
            current=next((row for row in self._remote_books(base)
                          if row["book_id"]==remote_book_id and row.get("canonical") and row.get("complete")),None)
        except ApiError:
            pass
        try:
            # Prefer actual worker status. Catalogue registration summaries
            # can lag a recently completed synthesis; do not suppress its audio.
            status = self._tts_get_json(base, f"/api/v1/reader/books/{rid}/status")
        except ApiError as exc:
            if exc.extra.get("remote_status",exc.status) not in (404,503) or current is None:raise
            # Authority ebook remains available even when the worker is
            # offline. Unknown audio availability is not a positive match.
            status=dict(current,voices=[],audio_unavailable=True)
        remote_name = clean_text(status.get("name"), 300) or remote_book_id
        remote_md5 = str(status.get("md5") or "").strip().lower()

        book = self._find_local_book_for_remote(remote_book_id, remote_md5)
        reused = book is not None
        if book is None:
            raw, _headers = self._tts_get_bytes(
                base,
                f"/api/v1/reader/books/{rid}/ebook",
                timeout=TTS_AUDIO_TIMEOUT,
                limit=MAX_UPLOAD_BODY,
            )
            if not raw:
                raise ApiError(502, "朗读服务返回的电子书内容为空")
            text = bookid.decode_book_bytes(raw)
            built = bookid.book_identity_for(
                text, remote_name, bookid.md5_hex(raw)
            )
            built_md5 = str(built["summary"].get("book_md5") or "")
            if remote_md5 and built_md5 != remote_md5:
                from .split_contract import validate
                try:
                    proof=validate(raw,self._remote_split_contract(base,remote_book_id))
                    if proof["book_id"]!=remote_book_id or proof["summary"]["book_md5"]!=remote_md5:raise ValueError("远端书籍ID不一致")
                except (ValueError,TypeError,KeyError) as exc:raise ApiError(409,str(exc)) from exc
            matched, _matched_by = self.find_matching_book(built["summary"])
            if matched is not None and self.book_bytes(matched)==raw:
                book = matched
                reused = True
            else:
                alias="remote:"+hashlib.sha256((base+"|"+str(status.get("work_id") or remote_book_id)).encode("utf8")).hexdigest()
                added = self.import_book_bytes(raw, remote_name, audio_dir="",source="sync",alias=alias)
                book = self.get_book_raw(str((added.get("book") or {}).get("id") or ""))

        local_book_id = str(book.get("id") or "")
        if not reused and local_book_id and status.get("work_id") and not book.get("canonical_ref"):
            from .portable import work_id
            book = self._save_book_fields(local_book_id,work_id=work_id(remote_md5,status["work_id"]))
        if not local_book_id:
            raise ApiError(500, "下载电子书后没有生成本地书籍记录")
        if not status.get("audio_unavailable") and remote_md5:
            self._ensure_remote_split(book,base,remote_book_id,status)
            book=self.get_book_raw(local_book_id)
        self._remember_remote_book(
            book, base,
            {"book_id": remote_book_id, "md5": remote_md5},
        )
        identity, identity_error = self.identity_for_book(book)
        if remote_md5 and identity.get("book_md5")!=remote_md5:
            raise ApiError(409,"本地当前权威正文与远端书籍MD5不一致")
        if not identity.get("book_md5"):
            raise ApiError(
                400,
                identity_error
                or "电子书已经下载，但无法计算内容 md5（请检查书籍路径）",
            )

        raw_status_voices = status.get("voices")
        if isinstance(raw_status_voices, list):
            variants = [
                row for row in raw_status_voices if isinstance(row, dict)
            ]
        else:
            variants = self._remote_book_voices(base, remote_book_id)
        if not variants and (status.get("voice_id") or status.get("voice_name")):
            variants = [{
                "variant_id": str(status.get("variant_id") or ""),
                "voice_id": str(status.get("voice_id") or ""),
                "voice_name": str(status.get("voice_name") or ""),
                "done_chapters": as_int(status.get("done_chapters"), 0),
                "chunks_done": 0,
            }]
        # 同一音色（voice_id）在服务端可能有多个语速版本；本地语料目录按 voice_id
        # 组织，只同步已生成数据最多的那一版，避免 start_voices_sync 判重报错。
        picked_variants: dict[str, tuple[tuple[int, int, str], dict]] = {}
        for row in variants:
            voice_id = str(row.get("voice_id") or "").strip()
            variant_id = str(row.get("variant_id") or "").strip()
            if not voice_id and not variant_id:
                continue
            if (
                as_int(row.get("done_chapters"), 0) <= 0
                and as_int(row.get("chunks_done"), 0) <= 0
                and not bool(row.get("ready"))
            ):
                continue
            entry = {
                "voice_id": voice_id,
                "variant_id": variant_id,
                "voice_name": str(row.get("voice_name") or ""),
            }
            key = voice_id or variant_id
            score = (
                as_int(row.get("done_chapters"), 0),
                as_int(row.get("chunks_done"), 0),
                str(row.get("updated_at") or ""),
            )
            current = picked_variants.get(key)
            if current is None or score > current[0]:
                picked_variants[key] = (score, entry)
        voices_payload = [item[1] for item in picked_variants.values()]

        job = None
        sync_message = ""
        if voices_payload:
            try:
                started = self.start_voices_sync(local_book_id, {
                    "service_id": str(service.get("id") or service_id),
                    "mode": "missing",
                    "download_only": True,
                    "confirm_synth": False,
                    "remote_book_id": remote_book_id,
                    "voices": voices_payload,
                })
                job = started.get("job")
            except ApiError as exc:
                if exc.status == 400:
                    sync_message = exc.message
                else:
                    raise
        else:
            sync_message = ("朗读服务当前不可用，仅同步电子书" if status.get("audio_unavailable") else
                            "服务端没有已有朗读数据，只下载了电子书")

        message = (
            f"已下载电子书《{remote_name}》"
            + ("（本地已有同内容书籍，已复用）" if reused else "")
        )
        if job:
            message += "，正在下载对应朗读数据"
        elif sync_message:
            message += f"；{sync_message}"
        return {
            "book": self.get_book_public(local_book_id),
            "reused": reused,
            "job": job,
            "voices": voices_payload,
            "remote_book": {
                "book_id": remote_book_id,
                "name": remote_name,
                "md5": remote_md5,
            },
            "local_books": self.local_books_brief(),
            "message": message,
        }

    def push_ebook(self, service_id: str, book_id: str) -> dict:
        base = normalize_service_url(self._service_raw(service_id)["url"])
        book = self.get_book_raw(book_id)
        path, sig = self._content_signature(book)
        if not sig:
            raise ApiError(404, "本地电子书文件不存在")
        if sig[0] > 60 * 1024 * 1024:
            raise ApiError(413, "电子书超过 60 MB")
        # Keep one snapshot and avoid caching entire books during bulk uploads.
        raw = self.book_bytes(book)
        summary = bookid.parse_book_identity(bookid.decode_book_bytes(raw))["summary"]
        endpoint = "/api/v1/reader/ebook-sync/" + summary["book_md5"]
        check = self._tts_get_json(base, endpoint)
        if check.get("exists") is True:
            if check.get("needs_origin"):
                self._tts_bytes(base, endpoint + "?" + urlencode({"name": book["name"]}),
                                method="POST", payload=b"", timeout=30)
            return {"imported": False}
        if check.get("exists") is not False:
            raise ApiError(502, "远端未确认电子书是否存在")
        query = urlencode({"name": book["name"], "work_id": book.get("work_id") or ""})
        data, _ = self._tts_bytes(base, endpoint + "?" + query, method="POST",
                                  payload=raw, timeout=180)
        result = self._tts_decode_json(data)
        if not isinstance(result.get("imported"), bool):
            raise ApiError(502, "远端未确认导入结果")
        return {"imported": result["imported"]}

    def _remote_books(self, base: str, *, audio_only=False) -> list[dict]:
        payload = self._tts_get_json(base, "/api/v1/reader/books")
        books = payload.get("books")
        if not isinstance(books, list):
            raise ApiError(502, "朗读服务没有返回书籍列表（需要 novel-tts 的 /api/v1/reader/books）")
        if audio_only:
            books=[b for b in books if isinstance(b,dict) and ("registered" not in b or b.get("registered") is True)]
            books.extend(b for b in payload.get("historical_books",[]) if isinstance(b,dict))
        out = []
        seen=set()
        for item in books:
            if not isinstance(item, dict):
                continue
            remote_id = str(item.get("book_id") or "").strip()
            if not remote_id or remote_id in seen:
                continue
            seen.add(remote_id)
            out.append({
                "book_id": remote_id,
                "registered":item.get("registered"),
                "canonical":"registered" in item and bool(item.get("work_id")),
                "complete":item.get("complete",True),
                "ready":item.get("ready"),
                "historical":bool(item.get("historical")),
                "work_id": str(item.get("work_id") or ""),
                "name": str(item.get("name") or ""),
                "md5": str(item.get("md5") or item.get("book_md5") or ""),
                "file_md5": str(item.get("file_md5") or ""),
                "text_md5": str(item.get("text_md5") or ""),
                "total": as_int(item.get("total"), 0),
                "storage_dir": str(item.get("storage_dir") or ""),
                "voice_id": str(item.get("voice_id") or ""),
                "updated_at": item.get("updated_at"),
            })
        return out

    @staticmethod
    def _match_remote_book(book: dict, remote_books: list[dict], remote_book_id: str = ""):
        """优先选同一正文，其他版本需要用户明确选择。"""
        if remote_book_id:
            for item in remote_books:
                if str(item.get("book_id")) == str(remote_book_id):
                    return item, {"reason": "manual", "ambiguous": False}
            raise ApiError(404, "服务端没有这本书")
        digest = (book.get("content") or {}).get("book_md5")
        for item in remote_books:
            if digest and item.get("md5") == digest:
                return item, {"reason": "md5", "ambiguous": False}
        uid = book.get("work_id")
        if uid and any(item.get("work_id") == uid for item in remote_books):
            return None, {"reason": "other_version", "ambiguous": True}
        remote_books = [item for item in remote_books if not (digest and item.get("md5"))
                        and not (uid and item.get("work_id"))]
        name = str(book.get("name") or "").strip()
        key = normalize_book_name(name)
        if name:
            exact = [b for b in remote_books if str(b.get("name") or "").strip() == name]
            if exact:
                return exact[0], {"reason": "name", "ambiguous": len(exact) > 1}
        if key:
            same = [b for b in remote_books if normalize_book_name(b.get("name")) == key]
            if same:
                return same[0], {"reason": "normalized", "ambiguous": len(same) > 1}
            contains = [
                b for b in remote_books
                if normalize_book_name(b.get("name"))
                and (key in normalize_book_name(b.get("name")) or normalize_book_name(b.get("name")) in key)
            ]
            if len(contains) == 1:
                return contains[0], {"reason": "contains", "ambiguous": False}
        return None, {"reason": "none", "ambiguous": False}

    def _sync_voice_dir(self, audio: Path, voice_id: str = "", voice_name: str = "",
                        create: bool = False) -> tuple[str, Path, str, str]:
        """决定某个音色应该写入哪个语料目录。

        * 旧版平铺目录里的音色与目标音色相同：继续写平铺目录（兼容旧数据）。
        * 目录里还没有任何数据：第一个音色也写平铺目录。
        * 其它音色：写入 ``voices/<音色目录>``，不会覆盖已有音色。
        """
        voice_id = clean_text(voice_id, 200)
        voice_name = clean_text(voice_name, 200)
        legacy_data = self._legacy_has_data(audio)
        voice_dirs = self._iter_voice_dirs(audio)
        if voice_id:
            if legacy_data:
                legacy_id, legacy_name = self._corpus_voice(audio)
                if legacy_id and legacy_id == voice_id:
                    return "legacy", audio, legacy_id, legacy_name
            for directory in voice_dirs:
                found_id, found_name = self._corpus_voice(directory)
                if found_id and found_id == voice_id:
                    return f"{VOICES_DIRNAME}/{directory.name}", directory, found_id, found_name
        if not legacy_data and not voice_dirs:
            if create:
                audio.mkdir(parents=True, exist_ok=True)
            return "legacy", audio, voice_id, voice_name
        if not voice_id and not voice_name:
            return "legacy", audio, "", ""
        base = safe_filename(voice_id or voice_name, "voice")
        key = f"{VOICES_DIRNAME}/{base}"
        target = audio / VOICES_DIRNAME / base
        if target.exists():
            existing_id, _ = self._corpus_voice(target)
            if existing_id and existing_id != voice_id:
                suffix = uuid.uuid5(uuid.NAMESPACE_URL, voice_id or voice_name).hex[:8]
                base = f"{base}_{suffix}"
                key = f"{VOICES_DIRNAME}/{base}"
                target = audio / VOICES_DIRNAME / base
        if create:
            target.mkdir(parents=True, exist_ok=True)
        return key, target, voice_id, voice_name

    def _read_local_sync_index(self, book: dict, create: bool = False,
                               voice_id: str = "", voice_name: str = "", edition_md5: str = "", variant_id: str = ""):
        """读取目标音色的本地索引。

        返回 ``(index, 是否有 index.json, 目标语料目录, 目录内文件名集合, 语料 key)``。
        """
        audio_root = self.resolve_audio(book)
        if audio_root is None:
            raise ApiError(400, "这本书没有朗读数据目录")
        if audio_root.exists() and not audio_root.is_dir():
            raise ApiError(400, "朗读数据路径不是文件夹")
        if create:
            audio_root.mkdir(parents=True, exist_ok=True)
        voice_key, audio, voice_id, voice_name = self._sync_voice_dir(
            audio_root, voice_id, voice_name, create=create
        )
        index = {
            "version": 1,
            "book_id": None,
            "name": str(book.get("name") or ""),
            "voice_id": voice_id,
            "voice_name": voice_name,
            "voice_key": voice_key,
            "created_at": now_iso(),
            "chapters": [],
        }
        has_index = False
        audio_files: set[str] = set()
        if edition_md5 and voice_id:
            # Never overwrite a previous edition, even when chapter positions coincide.
            def compatible(folder):
                prior=read_json_file(folder/"index.json",{})
                if not prior:
                    # No index and no audio/sidecar: empty native namespace.
                    return not (folder/"index.json").is_file() and not (folder.is_dir() and self._legacy_has_data(folder))
                return (prior.get("book_md5")==edition_md5 and not prior.get("migration_policy")
                        and (not variant_id or prior.get("variant_id")==variant_id))
            if not compatible(audio):
                # Migration creates one chunk per current sentence; different
                # variants/editions may also use separate native grids. Never
                # overwrite their positions under one shared index.
                seed=voice_id+":"+edition_md5
                for candidate in (seed,seed+":"+variant_id):
                    token=hashlib.sha256(candidate.encode()).hexdigest()[:32]
                    voice_key=f"{VOICES_DIRNAME}/edition-{token}"
                    audio=self._corpus_dir(audio_root,voice_key)
                    if compatible(audio):break
                else:raise ApiError(409,"目标朗读目录已有其它分句/音色版本或迁移语料，禁止覆盖")
                index["voice_key"]=voice_key
                if create:audio.mkdir(parents=True,exist_ok=True)
        if audio.is_dir():
            try:
                audio_files = self._corpus_audio_files(audio)
            except OSError:
                audio_files = set()
            try:
                loaded = self._read_corpus_index(book, audio_root, voice_key)
                source = loaded.pop("_source", "")
                has_index = source == "index"
                if isinstance(loaded.get("chapters"), list):
                    index = loaded
                index.setdefault("chapters", [])
            except ApiError:
                pass
        if not isinstance(index.get("chapters"), list):
            index["chapters"] = []
        return index, has_index, audio, audio_files, voice_key

    @staticmethod
    def _index_chapter_map(index: dict) -> dict[int, dict]:
        out: dict[int, dict] = {}
        for chapter in index.get("chapters") or []:
            if not isinstance(chapter, dict):
                continue
            try:
                chapter_index = int(chapter.get("index"))
            except (TypeError, ValueError):
                continue
            if chapter_index >= 0:
                out[chapter_index] = chapter
        return out

    @staticmethod
    def _local_chapter_state(audio: Path, audio_files: set[str], chapter: dict | None) -> dict:
        if not isinstance(chapter, dict):
            return {"exists": False, "ready": False, "chunks_total": 0, "chunks_ready": 0, "bytes": 0}
        chunks = chapter.get("chunks") if isinstance(chapter.get("chunks"), list) else []
        ready = 0
        total = 0
        size = 0
        for chunk in chunks:
            if not isinstance(chunk, dict):
                continue
            total += 1
            file_name = str(chunk.get("file") or "")
            manifest_name = str(chunk.get("manifest") or "")
            file_size = 0
            if bool(file_name) and "/" not in file_name and "\\" not in file_name and file_name in audio_files:
                try:
                    candidate = audio / file_name
                    if candidate.is_file():
                        file_size = int(candidate.stat().st_size)
                except (OSError, ValueError):
                    file_size = 0
            if file_size <= 0 and file_name in audio_files and Path(file_name).name == file_name:
                virtual = virtual_audio_manifest(audio / file_name)
                if virtual is not None:
                    file_size = max(1, as_int(virtual.get("bytes"), 0))
            file_ok = file_size > 0
            manifest_ok = bool(manifest_name) and "/" not in manifest_name \
                and "\\" not in manifest_name and manifest_name in audio_files
            if manifest_ok:
                try:
                    candidate = audio / manifest_name
                    manifest_ok = candidate.is_file() and candidate.stat().st_size > 0
                except OSError:
                    manifest_ok = False
            if file_ok:
                size += file_size
            if file_ok and manifest_ok:
                ready += 1
        return {
            "exists": True,
            "ready": total > 0 and ready == total,
            "chunks_total": total,
            "chunks_ready": ready,
            "bytes": size,
        }

    def sync_preview(self, book_id: str, service_id: str = "", remote_book_id: str = "") -> dict:
        """对比本地与某个朗读服务的章节/分块，给管理页预览。"""
        book = self.get_book_raw(book_id)
        service = self._service_raw(service_id)
        base = normalize_service_url(service.get("url"))
        remote_books = self._remote_books(base,audio_only=True)
        if not remote_book_id:
            identity, _ = self.identity_for_book(book)
            if identity:
                book["content"] = identity
        remote, match = self._match_remote_book(book, remote_books, remote_book_id)
        local_index, has_index, audio, audio_files, voice_key = self._read_local_sync_index(book)
        local_map = self._index_chapter_map(local_index)

        payload = {
            "book": self.get_book_public(book_id),
            "service": self._service_public(service),
            "remote_books": remote_books,
            "match": {
                "remote_book_id": str(remote.get("book_id")) if remote else "",
                "reason": match.get("reason") or "none",
                "ambiguous": bool(match.get("ambiguous")),
            },
            "remote": None,
            "target_voice": {
                "voice_id": "",
                "voice_name": "",
                "key": voice_key,
                "dir_abs": str(audio) if audio else "",
                "legacy": voice_key == "legacy",
            },
            "local_voices": [],
            "local": {
                "audio_dir_abs": str(audio) if audio else "",
                "exists": bool(audio and audio.is_dir()),
                "has_index": has_index,
                "chapters": len(local_map),
                "chunks": sum(
                    len(ch.get("chunks") or []) for ch in local_map.values() if isinstance(ch, dict)
                ),
            },
            "chapters": [],
            "summary": {},
            "warnings": [],
            "error": "",
        }
        try:
            payload["local_voices"] = self.readaloud_voices(book).get("voices") or []
        except ApiError:
            payload["local_voices"] = []
        if not remote:
            payload["error"] = (
                "服务端有同一作品的其他版本，请确认版本后手动选择"
                if match["reason"] == "other_version" else "服务端没有找到匹配的书籍，请手动选择服务端书籍"
                if remote_books else "服务端还没有预生成的朗读数据"
            )
            return payload

        remote_id = str(remote.get("book_id"))
        try:
            status = self._tts_get_json(
                base, f"/api/v1/reader/books/{quote(remote_id, safe='')}/status"
            )
        except ApiError as exc:
            if exc.extra.get("remote_status") == 404:
                payload["remote"] = {
                    "book_id": remote_id,
                    "name": str(remote.get("name") or ""),
                    "total_chapters": as_int(remote.get("total"), 0),
                    "done_chapters": 0,
                    "voice_id": str(remote.get("voice_id") or ""),
                    "voice_name": "",
                    "chunks_total": 0,
                }
                payload["target_voice"] = {
                    "voice_id": str(payload["remote"].get("voice_id") or ""),
                    "voice_name": "",
                    "key": voice_key,
                    "dir_abs": str(audio) if audio else "",
                    "legacy": voice_key == "legacy",
                }
                payload["error"] = "服务端这本书还没有生成朗读数据"
                return payload
            raise

        rows = status.get("chapters") if isinstance(status.get("chapters"), list) else []
        remote_map: dict[int, dict] = {}
        for row in rows:
            if not isinstance(row, dict):
                continue
            try:
                row_index = int(row.get("index"))
            except (TypeError, ValueError):
                continue
            if row_index >= 0:
                remote_map[row_index] = row

        remote_name = str(status.get("name") or remote.get("name") or "")
        remote_total = as_int(status.get("total_chapters"), len(remote_map))
        remote_done = as_int(status.get("done_chapters"), 0)
        payload["remote"] = {
            "book_id": remote_id,
            "book_md5": str(status.get("book_md5") or status.get("md5") or ""),
            "id_version": status.get("id_version"),
            "name": remote_name,
            "total_chapters": remote_total,
            "done_chapters": remote_done,
            "voice_id": str(status.get("voice_id") or remote.get("voice_id") or ""),
            "voice_name": str(status.get("voice_name") or ""),
            "chunk_sentences": as_int(status.get("chunk_sentences"), 0),
            "variant_id":str(status.get("variant_id") or ""),
            "storage_dir": str(status.get("storage_dir") or remote.get("storage_dir") or ""),
            "updated_at": status.get("updated_at") or remote.get("updated_at"),
        }
        if normalize_book_name(remote_name) != normalize_book_name(book.get("name")):
            payload["warnings"].append(
                f"服务端匹配到《{remote_name}》，书名与本地《{book.get('name')}》不完全一致，请确认。"
            )

        target_voice_id = str(payload["remote"].get("voice_id") or "")
        target_voice_name = str(payload["remote"].get("voice_name") or "")
        if target_voice_id or target_voice_name:
            local_index, has_index, audio, audio_files, voice_key = self._read_local_sync_index(
                book, voice_id=target_voice_id, voice_name=target_voice_name
            )
            local_map = self._index_chapter_map(local_index)
            payload["local"] = {
                "audio_dir_abs": str(audio) if audio else "",
                "exists": bool(audio and audio.is_dir()),
                "has_index": has_index,
                "chapters": len(local_map),
                "chunks": sum(
                    len(ch.get("chunks") or []) for ch in local_map.values() if isinstance(ch, dict)
                ),
            }
        payload["target_voice"] = {
            "voice_id": target_voice_id,
            "voice_name": target_voice_name,
            "key": voice_key,
            "dir_abs": str(audio) if audio else "",
            "legacy": voice_key == "legacy",
        }
        other_voices = [
            voice for voice in payload.get("local_voices") or []
            if isinstance(voice, dict) and voice.get("key") != voice_key
            and as_int(voice.get("chapters"), 0) > 0
        ]
        for voice in other_voices:
            payload["warnings"].append(
                "本地还有音色「" + str(voice.get("voice_name") or voice.get("voice_id") or voice.get("key"))
                + "」的 " + str(as_int(voice.get("chapters"), 0)) + " 章数据，"
                "会作为独立音色保留，本次同步不会覆盖它。"
            )

        all_indices = sorted(set(remote_map) | set(local_map))
        chapters = []
        remote_with_data = 0
        sync_default = 0
        resync_default = 0
        missing = 0
        updatable = 0
        local_only = 0
        same = 0
        local_ready = 0
        remote_bytes = 0
        for chapter_index in all_indices:
            row = remote_map.get(chapter_index) or {}
            local_chapter = local_map.get(chapter_index)
            local = self._local_chapter_state(audio, audio_files, local_chapter)
            if local.get("ready"):
                local_ready += 1
            chunks_done = as_int(row.get("chunks_done"), 0)
            chunks_total = as_int(row.get("chunks_total"), 0)
            has_data = chunks_done > 0
            if has_data:
                remote_with_data += 1
                remote_bytes += as_int(row.get("bytes"), 0)
            if has_data:
                if not local.get("exists"):
                    action = "download"
                    missing += 1
                elif (local.get("ready")
                      and local.get("chunks_ready", 0) >= chunks_done
                      and local.get("chunks_total", 0) >= chunks_done):
                    action = "same"
                    same += 1
                else:
                    action = "update"
                    updatable += 1
            elif local.get("exists"):
                action = "local-only"
                local_only += 1
            else:
                action = "unavailable"
            default_checked = action in ("download", "update")
            if has_data:
                resync_default += 1
            if default_checked:
                sync_default += 1
            chapters.append({
                "index": chapter_index,
                "title": str(row.get("title") or (local_chapter or {}).get("title") or ""),
                "remote": {
                    "has_data": has_data,
                    "md5":str(row.get("md5") or ""),
                    "ready": bool(row.get("ready")),
                    "chunks_done": chunks_done,
                    "chunks_total": chunks_total,
                    "duration_ms": as_int(row.get("duration_ms"), 0),
                    "bytes": as_int(row.get("bytes"), 0),
                },
                "local": local,
                "action": action,
                "selectable": has_data,
                "default_checked": default_checked,
            })

        payload["chapters"] = chapters
        payload["summary"] = {
            "remote_chapters": len(remote_map),
            "remote_with_data": remote_with_data,
            "remote_done": remote_done,
            "remote_bytes": remote_bytes,
            "local_chapters": len(local_map),
            "local_ready": local_ready,
            "missing": missing,
            "updatable": updatable,
            "local_only": local_only,
            "same": same,
            "sync_default": sync_default,
            "resync_default": resync_default,
        }
        if not remote_with_data:
            payload["error"] = "服务端这本书还没有生成朗读数据"
        return payload

    @staticmethod
    def _job_needs_synth(job: dict) -> bool:
        """这个任务是否需要在朗读服务端合成新语料。"""
        if not isinstance(job, dict):
            return False
        if "needs_synth" in job:
            return bool(job.get("needs_synth"))
        for state in job.get("voices") or []:
            if isinstance(state, dict) and state.get("synth_chapters"):
                return True
        return False

    def _running_sync_jobs_locked(self) -> list[dict]:
        rows: list[dict] = []
        for job_id in self.sync_job_ids:
            job = self.sync_jobs.get(job_id)
            if isinstance(job, dict) and job.get("status") == "running":
                rows.append(job)
        return rows

    def _running_synth_job_locked(self) -> dict | None:
        for job in self._running_sync_jobs_locked():
            if job.get("kind") == "voices" and self._job_needs_synth(job):
                return job
        return None

    def _queued_sync_jobs_locked(self) -> list[dict]:
        rows: list[dict] = []
        for job_id in self.sync_job_ids:
            job = self.sync_jobs.get(job_id)
            if isinstance(job, dict) and job.get("status") == "queued":
                rows.append(job)
        return rows

    @staticmethod
    def _job_queue_summary(job: dict) -> dict:
        return {
            "id": str(job.get("id") or ""),
            "book_id": str(job.get("book_id") or ""),
            "book_name": str(job.get("book_name") or ""),
            "kind": str(job.get("kind") or ""),
            "status": str(job.get("status") or ""),
            "created_at": job.get("created_at"),
        }

    def _job_public(self, job: dict) -> dict:
        with self.sync_guard:
            out = copy.deepcopy(job)
            if out.get("status") == "queued":
                queued = self._queued_sync_jobs_locked()
                ids = [str(row.get("id") or "") for row in queued]
                job_id = str(out.get("id") or "")
                out["queue_position"] = (ids.index(job_id) + 1) if job_id in ids else 0
                out["queue_total"] = len(queued)
                out["queue"] = [
                    self._job_queue_summary(row) for row in queued
                ]
        if isinstance(out.get("pool_transfer"),dict):out["pool_transfer"].pop("first_monotonic",None)
        total = max(1, as_int(out.get("total"), 0))
        if out.get("kind") == "voices":
            units = min(float(total), float(out.get("done_units") or 0.0))
            out["percent"] = round(min(100.0, 100.0 * units / total), 1)
        else:
            out["percent"] = round(min(100.0, 100.0 * as_int(out.get("done"), 0) / total), 1)
        started_ts = iso_ts(out.get("started_at"))
        end_ts = iso_ts(out.get("finished_at")) if out.get("finished_at") else time.time()
        elapsed = max(0.0, end_ts - started_ts) if started_ts else 0.0
        out["elapsed_sec"] = round(elapsed, 1)
        out["eta_download_sec"] = None
        out["eta_synth_sec"] = None
        out["eta_sec"] = None
        out["eta_download_pending"] = False
        out["eta_synth_pending"] = False
        if out.get("kind") == "voices":
            voices = out.get("voices") or []
            direct_remaining = 0
            for state in voices:
                if not isinstance(state, dict):
                    continue
                for task in state.get("tasks") or []:
                    if not isinstance(task, dict) or task.get("synth"):
                        continue
                    direct_remaining += max(0, as_int(task.get("expected_chunks"), 0))
            downloaded = as_int(out.get("downloaded_chunks"), 0)
            out["eta_download_pending"] = direct_remaining > 0
            if direct_remaining > 0 and downloaded > 0 and elapsed > 0:
                out["eta_download_sec"] = round(
                    direct_remaining * elapsed / downloaded, 1
                )
            synth_eta = 0.0
            has_synth = False
            synth_known = True
            for state in voices:
                if not isinstance(state, dict):
                    continue
                pending = state.get("synth_chapters") or []
                if not pending:
                    continue
                has_synth = True
                synth = (
                    state.get("synth")
                    if isinstance(state.get("synth"), dict) else {}
                )
                eta = None
                if synth.get("active") and str(state.get("phase") or "") == "synth":
                    value = synth.get("eta_sec")
                    if value is not None:
                        eta = float(value)
                if eta is None:
                    per = state.get("synth_estimate_per_chapter_sec")
                    if per is not None:
                        eta = float(per) * len(pending)
                if eta is None:
                    synth_known = False
                    break
                synth_eta += max(0.0, eta)
            out["eta_synth_pending"] = has_synth
            if has_synth and synth_known:
                out["eta_synth_sec"] = round(synth_eta, 1)
            if ((direct_remaining == 0 or out["eta_download_sec"] is not None)
                    and (not has_synth or out["eta_synth_sec"] is not None)):
                total_eta = (
                    float(out["eta_download_sec"] or 0.0)
                    + float(out["eta_synth_sec"] or 0.0)
                )
                if total_eta > 0:
                    out["eta_sec"] = round(total_eta, 1)
        out["paused"] = bool(out.get("paused"))
        out["cancelling"] = bool(out.pop("cancel_requested", False))
        out["pausing"] = (
            bool(out.pop("pause_requested", False)) and not out["paused"]
        )
        return out

    def _job_update(self, job_id: str, **fields) -> None:
        with self.sync_guard:
            job = self.sync_jobs.get(job_id)
            if job is None:
                return
            job.update(fields)
            job["updated_at"] = now_iso()

    def _job_cancel_requested(self, job_id: str) -> bool:
        with self.sync_guard:
            job = self.sync_jobs.get(job_id)
            return bool(job and job.get("cancel_requested"))

    def _stop_active_voice_synth(self, job_id: str, reason: str = "pause") -> None:
        """立即请求朗读服务停止当前正在跑的合成任务。"""
        targets: list[tuple[str, str, str]] = []
        with self.sync_guard:
            job = self.sync_jobs.get(job_id)
            if job is None:
                return
            for state in job.get("voices") or []:
                if not isinstance(state, dict):
                    continue
                synth = state.get("synth")
                if not isinstance(synth, dict) or not synth.get("active"):
                    continue
                if synth.get("pause_stop_sent"):
                    continue
                base = str(synth.get("base") or "")
                book_md5 = str(
                    state.get("synth_book_md5") or synth.get("book_md5") or ""
                )
                book_id = str(
                    state.get("synth_book_id") or synth.get("book_id") or ""
                )
                if not base or not book_md5 or not book_id:
                    continue
                synth["pause_stop_sent"] = True
                if reason == "pause":
                    synth["stopped_for_pause"] = True
                targets.append((base, book_md5, book_id))
        for base, book_md5, book_id in targets:
            try:
                self._remote_stop_md5_job(base, book_md5, book_id)
            except Exception as exc:  # noqa: BLE001
                LOG.debug("停止朗读服务合成任务失败：%s", exc)

    def _job_wait_while_paused(self, job_id: str) -> bool:
        """暂停时阻塞等待；返回 False 表示任务已被取消。"""
        while True:
            stop_synth = False
            with self.sync_guard:
                job = self.sync_jobs.get(job_id)
                if job is None:
                    return False
                if job.get("cancel_requested"):
                    return False
                if not job.get("pause_requested"):
                    if job.get("paused"):
                        job["paused"] = False
                        job["message"] = "已继续"
                        job["updated_at"] = now_iso()
                    return True
                if not job.get("paused"):
                    job["message"] = "正在暂停…"
                    job["updated_at"] = now_iso()
                    stop_synth = True
            if stop_synth:
                self._stop_active_voice_synth(job_id, "pause")
                with self.sync_guard:
                    job = self.sync_jobs.get(job_id)
                    if job is not None and job.get("pause_requested"):
                        job["paused"] = True
                        job["message"] = "已暂停"
                        job["updated_at"] = now_iso()
            time.sleep(0.25)

    def _job_add_error(self, job_id: str, chapter_index: int, title: str, message: str) -> None:
        with self.sync_guard:
            job = self.sync_jobs.get(job_id)
            if job is None:
                return
            errors = job.setdefault("errors", [])
            errors.append({
                "index": chapter_index,
                "title": title,
                "message": str(message),
                "at": now_iso(),
            })
            if len(errors) > 100:
                del errors[:-100]

    def _promote_next_queued_sync_job(self) -> None:
        """当前合成任务结束后，按提交顺序启动下一个排队的合成任务。"""
        job_id = ""
        with self.sync_guard:
            if self._running_synth_job_locked() is not None:
                return
            for queued in self._queued_sync_jobs_locked():
                if queued.get("kind") != "voices":
                    continue
                job_id = str(queued.get("id") or "")
                if not job_id:
                    continue
                now = now_iso()
                queued["status"] = "running"
                queued["message"] = "准备同步…"
                queued["started_at"] = now
                queued["updated_at"] = now
                queued["queue_position"] = 0
                self.sync_active_id = job_id
                break
        if not job_id:
            return
        thread = threading.Thread(
            target=self._run_voices_sync,
            args=(job_id,),
            name=f"voices-sync-{job_id}",
            daemon=True,
        )
        try:
            thread.start()
        except Exception as exc:  # noqa: BLE001
            LOG.exception("启动排队的朗读数据同步任务失败")
            with self.sync_guard:
                failed = self.sync_jobs.get(job_id)
                if failed is not None:
                    failed["status"] = "error"
                    failed["message"] = f"启动失败：{exc}"
                    failed["finished_at"] = now_iso()
                    failed["updated_at"] = failed["finished_at"]
                if self.sync_active_id == job_id:
                    self.sync_active_id = None
            self._promote_next_queued_sync_job()

    def start_readaloud_sync(self, book_id: str, payload: dict) -> dict:
        """创建后台同步任务。mode=missing 补缺；mode=resync 删除后重下。"""
        self._check_pool_migration_idle()
        book = self.get_book_raw(book_id)
        identity_hint, _identity_note = self.identity_for_book(book)
        detach_note = self._detach_shared_audio_dir(
            book_id, str(identity_hint.get("book_md5") or "")
        )
        if detach_note:
            book = self.get_book_raw(book_id)
        mode = "resync" if str(payload.get("mode") or "").lower() == "resync" else "missing"
        service_id = clean_text(payload.get("service_id"), 120)
        remote_book_id = clean_text(payload.get("remote_book_id"), 120)
        preview = self.sync_preview(book_id, service_id, remote_book_id)
        remote = preview.get("remote")
        if not remote:
            raise ApiError(400, preview.get("error") or "没有找到可同步的服务端书籍")
        remote_id = str(remote.get("book_id"))
        base=normalize_service_url(self._service_raw(service_id).get("url"))
        if self._ensure_remote_split(book,base,remote_id):
            book=self.get_book_raw(book_id);preview=self.sync_preview(book_id,service_id,remote_id);remote=preview.get("remote") or {}
        pinned,_=self.identity_for_book(book)
        by_chapter={int(c["index"]):c["md5"] for c in pinned.get("chapters") or []}
        remote_rows = {
            int(row["index"]): row
            for row in preview.get("chapters") or []
            if isinstance(row, dict) and (row.get("remote") or {}).get("has_data")
        }
        if not remote_rows:
            raise ApiError(400, preview.get("error") or "服务端这本书还没有生成朗读数据")

        raw_chapters = payload.get("chapters")
        if raw_chapters is not None and not isinstance(raw_chapters, list):
            raise ApiError(400, "chapters 必须是数组")
        selected: list[int] = []
        if raw_chapters is not None:
            for value in raw_chapters:
                try:
                    chapter_index = int(value)
                except (TypeError, ValueError):
                    continue
                if chapter_index in remote_rows and chapter_index not in selected:
                    selected.append(chapter_index)
            invalid = [
                value for value in raw_chapters
                if str(value).strip() and as_int(value, -1) not in remote_rows
            ]
            if invalid and not selected:
                raise ApiError(400, "所选章节在服务端都没有朗读数据")
            if not selected:
                raise ApiError(400, "没有选中要同步的章节")
        else:
            for chapter_index, row in sorted(remote_rows.items()):
                if mode == "resync" or row.get("default_checked"):
                    selected.append(chapter_index)
        if not selected:
            message = "服务端所有章节都已经在本地了" if mode == "missing" else "没有选中有数据的章节"
            raise ApiError(400, message)

        chapters = []
        for chapter_index in selected:
            row = remote_rows[chapter_index]
            chapters.append({
                "index": chapter_index,
                "title": str(row.get("title") or ""),
                "remote_chunks": as_int((row.get("remote") or {}).get("chunks_done"), 0),
                "md5":by_chapter.get(chapter_index,""),
            })

        service = preview.get("service") or self._service_public(self._service_raw(service_id))
        target_voice = preview.get("target_voice") or {}
        now = now_iso()
        job = {
            "id": new_id("sync"),
            "book_id": book_id,
            "book_name": str(book.get("name") or ""),
            "mode": mode,
            "service_id": str(service.get("id") or service_id),
            "service_name": str(service.get("name") or service.get("url") or ""),
            "remote_book_id": remote_id,
            "remote_book_name": str(remote.get("name") or ""),
            "pinned_book_md5":pinned.get("book_md5"),"pinned_book_id":pinned.get("book_id_candidate"),
            "voice_id": str(target_voice.get("voice_id") or remote.get("voice_id") or ""),
            "voice_name": str(target_voice.get("voice_name") or remote.get("voice_name") or ""),
            "variant_id":str(remote.get("variant_id") or ""),
            "voice_key": str(target_voice.get("key") or ""),
            "voice_dir_abs": str(target_voice.get("dir_abs") or ""),
            "chapters": chapters,
            "total": len(chapters),
            "done": 0,
            "failed": 0,
            "skipped": 0,
            "downloaded_chunks": 0,
            "status": "running",
            "message": "准备同步…",
            "current": None,
            "errors": [],
            "warnings": (
                list(preview.get("warnings") or [])
                + ([detach_note] if detach_note else [])
            ),
            "created_at": now,
            "updated_at": now,
            "started_at": now,
            "finished_at": None,
            "cancel_requested": False,
            "pause_requested": False,
            "paused": False,
        }
        with self.sync_guard:
            self._check_pool_migration_idle()
            if self._running_sync_jobs_locked():
                raise ApiError(409, "已有朗读数据同步任务在运行，请等待它完成")
            self.sync_active_id = job["id"]
            self.sync_jobs[job["id"]] = job
            self.sync_job_ids.append(job["id"])
            while len(self.sync_job_ids) > 30:
                old_id = self.sync_job_ids.pop(0)
                self.sync_jobs.pop(old_id, None)

        thread = threading.Thread(
            target=self._run_readaloud_sync,
            args=(job["id"],),
            name=f"readaloud-sync-{job['id']}",
            daemon=True,
        )
        try:
            thread.start()
        except Exception:
            with self.sync_guard:
                if self.sync_active_id == job["id"]:
                    self.sync_active_id = None
                self.sync_jobs.pop(job["id"], None)
                if job["id"] in self.sync_job_ids:
                    self.sync_job_ids.remove(job["id"])
            raise
        return {"job": self._job_public(job)}

    def get_sync_job(self, book_id: str, job_id: str = "") -> dict:
        with self.sync_guard:
            job = None
            if job_id:
                job = self.sync_jobs.get(job_id)
                if job is None or str(job.get("book_id")) != str(book_id):
                    raise ApiError(404, "没有这个同步任务")
            else:
                for candidate_id in reversed(self.sync_job_ids):
                    candidate = self.sync_jobs.get(candidate_id)
                    if candidate and str(candidate.get("book_id")) == str(book_id):
                        job = candidate
                        break
            if job is None:
                return {"job": None}
            return {"job": self._job_public(job)}

    def get_active_sync_job(self) -> dict:
        """当前正在跑 / 排队中的同步任务（页面刷新后恢复卡片与下载列表用）。"""
        with self.sync_guard:
            running = self._running_sync_jobs_locked()
            queued = self._queued_sync_jobs_locked()
            jobs = running + queued
            primary = running[0] if running else (queued[0] if queued else None)
            return {
                "job": self._job_public(primary) if primary else None,
                "jobs": [self._job_public(job) for job in jobs],
                "queue": [self._job_public(job) for job in queued],
            }

    def cancel_readaloud_sync(self, book_id: str, job_id: str = "") -> dict:
        resolved_id = ""
        with self.sync_guard:
            job = None
            if job_id:
                job = self.sync_jobs.get(job_id)
                if job is None or str(job.get("book_id")) != str(book_id):
                    raise ApiError(404, "没有这个同步任务")
            elif self.sync_active_id:
                candidate = self.sync_jobs.get(self.sync_active_id)
                if candidate and str(candidate.get("book_id")) == str(book_id):
                    job = candidate
            if job is None:
                raise ApiError(404, "没有正在运行的同步任务")
            if job.get("status") == "queued":
                now = now_iso()
                job["status"] = "cancelled"
                job["message"] = "已取消（排队中取消）"
                job["finished_at"] = now
                job["updated_at"] = now
                job["current"] = None
                return {"ok": True, "job": self._job_public(job)}
            if job.get("status") != "running":
                return {"ok": False, "job": self._job_public(job)}
            job["cancel_requested"] = True
            job["message"] = "正在取消…"
            job["updated_at"] = now_iso()
            resolved_id = str(job.get("id") or "")
        if resolved_id:
            # 已确认发给朗读服务的长合成任务也要立刻停止，不等下一轮轮询。
            self._stop_active_voice_synth(resolved_id, "cancel")
        with self.sync_guard:
            job = self.sync_jobs.get(resolved_id) if resolved_id else None
            return {
                "ok": True,
                "job": self._job_public(job) if job else None,
            }

    def pause_readaloud_sync(self, book_id: str, job_id: str = "") -> dict:
        resolved_id = ""
        with self.sync_guard:
            job = None
            if job_id:
                job = self.sync_jobs.get(job_id)
                if job is None or str(job.get("book_id")) != str(book_id):
                    raise ApiError(404, "没有这个同步任务")
            elif self.sync_active_id:
                candidate = self.sync_jobs.get(self.sync_active_id)
                if candidate and str(candidate.get("book_id")) == str(book_id):
                    job = candidate
            if job is None:
                raise ApiError(404, "没有正在运行的同步任务")
            if job.get("status") == "queued":
                return {"ok": False, "job": self._job_public(job)}
            if job.get("status") != "running":
                return {"ok": False, "job": self._job_public(job)}
            if job.get("pause_requested") or job.get("paused"):
                return {"ok": True, "job": self._job_public(job)}
            job["pause_requested"] = True
            job["message"] = "正在暂停…"
            job["updated_at"] = now_iso()
            resolved_id = str(job.get("id") or "")
        if resolved_id:
            self._stop_active_voice_synth(resolved_id, "pause")
        with self.sync_guard:
            job = self.sync_jobs.get(resolved_id) if resolved_id else None
            return {
                "ok": True,
                "job": self._job_public(job) if job else None,
            }

    def resume_readaloud_sync(self, book_id: str, job_id: str = "") -> dict:
        with self.sync_guard:
            job = None
            if job_id:
                job = self.sync_jobs.get(job_id)
                if job is None or str(job.get("book_id")) != str(book_id):
                    raise ApiError(404, "没有这个同步任务")
            elif self.sync_active_id:
                candidate = self.sync_jobs.get(self.sync_active_id)
                if candidate and str(candidate.get("book_id")) == str(book_id):
                    job = candidate
            if job is None:
                raise ApiError(404, "没有正在运行的同步任务")
            if job.get("status") == "queued":
                return {"ok": False, "job": self._job_public(job)}
            if job.get("status") != "running":
                return {"ok": False, "job": self._job_public(job)}
            was_paused = bool(job.get("pause_requested") or job.get("paused"))
            if was_paused:
                job["pause_requested"] = False
                job["paused"] = False
                job["message"] = "正在继续…"
                job["updated_at"] = now_iso()
            return {"ok": True, "job": self._job_public(job)}

    def _save_sync_index(self, audio: Path, index: dict, chapter_map: dict[int, dict],
                         book: dict, remote_id: str, voice_id: str = "",
                         voice_name: str = "", voice_key: str = "",
                         variant_id: str = "", book_md5: str = "",
                         file_md5: str = "", text_md5: str = "") -> None:
        # Chapters are replaced below; copy only the top-level dictionary,
        # never repeatedly deep-copy the entire book's chunk list.
        index = dict(index)
        index["version"] = 1
        index["book_id"] = remote_id or index.get("book_id")
        index["name"] = str(book.get("name") or index.get("name") or "")
        if voice_id:
            index["voice_id"] = voice_id
        if voice_name:
            index["voice_name"] = voice_name
        if variant_id:
            index["variant_id"] = variant_id
        if book_md5:
            index["book_md5"] = book_md5
        if file_md5:
            index["file_md5"] = file_md5
        if text_md5:
            index["text_md5"] = text_md5
        if voice_key:
            index["voice_key"] = voice_key
            index["legacy"] = voice_key == "legacy"
        index.setdefault("created_at", now_iso())
        index["updated_at"] = now_iso()
        index["source"] = "sync"
        index["chapters"] = [chapter_map[key] for key in sorted(chapter_map)]
        atomic_write_bytes(audio / "index.json", (json.dumps(index,ensure_ascii=False,separators=(",",":"))+"\n").encode("utf8"))

    def _remove_local_chapter_files(self, audio: Path, chapter_index: int,
                                    chapter: dict | None) -> tuple[int, int]:
        """删除某一章的音频/分段文件，返回 (删除文件数, 释放字节数)。"""
        if _protected_pool_directory(audio):
            raise ApiError(409, "禁止从阅读库直接删除全局共享池文件")
        names: set[str] = set()
        if isinstance(chapter, dict):
            for chunk in chapter.get("chunks") or []:
                if not isinstance(chunk, dict):
                    continue
                for key in ("file", "manifest"):
                    value = str(chunk.get(key) or "")
                    if value:
                        names.add(value)
        try:
            for name in os.listdir(audio):
                match = CHUNK_FILE_RE.match(name)
                if match and int(match.group(1)) == int(chapter_index):
                    names.add(name)
        except OSError:
            pass
        removed = 0
        freed = 0
        pool_rows = []
        for name in names:
            if not name or "/" in name or "\\" in name or "\x00" in name:
                continue
            path = (audio / name)
            if not is_within(path, audio):
                continue
            try:
                if path.is_file():
                    pool_row = _owned_pool_manifest(path)
                    if pool_row:
                        # A stale/malicious index may name another chapter. Never
                        # remove a real owned pool manifest beyond the requested chapter.
                        match = CHUNK_JSON_RE.fullmatch(path.name)
                        if not match or int(match.group(1)) != int(chapter_index):
                            continue
                    try:
                        size = path.stat().st_size
                    except OSError:
                        size = 0
                    path.unlink()
                    if pool_row:
                        pool_rows.append(pool_row)
                    removed += 1
                    freed += size
            except OSError as exc:
                LOG.warning("删除朗读数据文件失败 %s：%s", path, exc)
        _release_removed_pool_manifests(pool_rows)
        return removed, freed

    def _delete_local_chapter(self, audio: Path, chapter_index: int, chapter: dict | None) -> int:
        return self._remove_local_chapter_files(audio, chapter_index, chapter)[0]

    def _record_pool_transfer(self,job_id,**deltas):
        # One small update per network bundle/commit, never per sentence.
        with self.sync_guard:
            job=self.sync_jobs.get(job_id)
            if job is None:return
            stats=job.setdefault("pool_transfer",{"first_monotonic":time.monotonic()})
            for field,value in deltas.items():stats[field]=stats.get(field,0)+value
            elapsed=max(.001,time.monotonic()-stats["first_monotonic"])
            stats["wall_ms"]=round(elapsed*1000)
            stats["wire_mib_s"]=round(stats.get("wire_bytes",0)/1048576/elapsed,3)
            stats["committed_wire_mib_s"]=round(stats.get("committed_wire_bytes",0)/1048576/elapsed,3)

    def _pool_prefetch_allowed(self,job_id):
        with self.sync_guard:
            job=self.sync_jobs.get(job_id)
            return bool(job and job.get("status")=="running" and not job.get("cancel_requested") and not job.get("pause_requested"))

    def _assert_pool_sync_revision(self,job_id,book):
        if not book or not book.get("canonical_ref") or not getattr(self,"canonical_service",None):return
        with self.sync_guard:
            job=self.sync_jobs.get(job_id) or {}
            pinned=job.get("pinned_book_id")
        if pinned and self.canonical_service.canonical_summary(book["canonical_ref"]).get("book_id")!=pinned:
            raise ApiError(409,"同步期间正文/分句合同已改变",{"fatal_pool_transfer":True})

    @staticmethod
    def _pool_chapter_key(base,remote_id,chapter_index,remote_index,chapter_md5,voice,mode):
        return ("chapter",base,remote_id,chapter_index,remote_index,chapter_md5,voice,mode)

    def _pool_transfer_support(self,job_id,base,voice,chapter_md5):
        """Fail closed on missing dependencies/unsupported version; no codec fallback."""
        if not voice or not chapter_md5:raise ApiError(409,"无法确认音色和分句身份",{"fatal_pool_transfer":True})
        try:
            import soundfile  # noqa: F401 - check Reader playback capability
            try:
                from novel_tts.services import corpus_transfer as transfer
                from novel_tts.platform import audio as codec
                from novel_tts.services.asset_pool import AssetPool  # noqa: F401
            except ImportError:
                from synthesis.src.novel_tts.services import corpus_transfer as transfer
                from synthesis.src.novel_tts.platform import audio as codec
                from synthesis.src.novel_tts.services.asset_pool import AssetPool  # noqa: F401
            if not codec.ffmpeg_available():raise ImportError("FFmpeg unavailable")
        except ImportError:
            raise ApiError(409,"本机缺少共享语料播放依赖，请安装 requirements-pool-reader.txt",{"fatal_pool_transfer":True})
        return transfer

    def _fetch_pool_chunks(self,job_id,base,remote_id,remote_index,chapter_md5,voice,candidates):
        if not candidates:return None
        transfer=self._pool_transfer_support(job_id,base,voice,chapter_md5)
        expected={int(row["index"]):row for row in candidates}
        args=urlencode(dict(voice=voice,md5=chapter_md5,chunks=",".join(map(str,expected))))
        self._record_pool_transfer(job_id)
        started=time.perf_counter()
        try:
            raw,headers=self._tts_get_bytes(base,
                f"/api/v1/reader/books/{quote(remote_id,safe='')}/chapters/{remote_index}/pool-transfer?{args}",
                timeout=TTS_AUDIO_TIMEOUT,limit=transfer.MAX_BUNDLE)
        except ApiError as exc:
            self._record_pool_transfer(job_id,failed_requests=1,http_wall_ms=(time.perf_counter()-started)*1000)
            if exc.extra.get("remote_status") in (404,405):
                raise ApiError(409,"目标朗读服务未支持原压缩语料同步，请升级后再下载",{"fatal_pool_transfer":True}) from exc
            raise
        timings={}
        if isinstance(headers,dict) and "pool_headers_wall_ms" in headers and "pool_body_wall_ms" in headers:
            timings=dict(http_timed_requests=1,http_headers_wall_ms=headers["pool_headers_wall_ms"],
                         http_body_wall_ms=headers["pool_body_wall_ms"],http_body_bytes=len(raw))
        self._record_pool_transfer(job_id,requests=1,wire_bytes=len(raw),http_wall_ms=(time.perf_counter()-started)*1000,**timings)
        return raw

    def _queue_pool_chapter(self,ahead,job_id,base,remote_id,chapter_index,remote_index,chapter_md5,voice,mode,existing):
        if not remote_id or not chapter_md5 or not voice or chapter_index<0 or remote_index<0:return
        key=self._pool_chapter_key(base,remote_id,chapter_index,remote_index,chapter_md5,voice,mode)
        # Predict missing rows from a snapshot; the main thread still repeats
        # all original live local file/manifest checks before accepting bytes.
        known={as_int(row.get("index"),-1) for row in (existing or {}).get("chunks") or [] if isinstance(row,dict)}
        def read():
            query=f"?voice={quote(voice,safe='')}"
            info=self._tts_get_json(base,f"/api/v1/reader/books/{quote(remote_id,safe='')}/chapters/{remote_index}{query}")
            if info.get("md5")!=chapter_md5 or info.get("variant_id")!=voice:return (info,(),None,None)
            ready=[r for r in info.get("chunks") or [] if isinstance(r,dict) and r.get("ready")
                and (mode=="resync" or as_int(r.get("index"),-1) not in known)]
            if not ready or any(r.get("storage_kind")!="pool_manifest_v1" for r in ready):return (info,(),None,None)
            ready=ready[:16];ids=tuple(r["index"] for r in ready)
            if not self._pool_prefetch_allowed(job_id):return (info,(),None,None)
            try:raw=self._fetch_pool_chunks(job_id,base,remote_id,remote_index,chapter_md5,voice,ready)
            except Exception as exc:
                # A predicted request error is relevant only if the owner
                # actually needs this exact batch after fresh local checks.
                return (info,ids,None,exc)
            return (info,ids,raw,None)
        ahead.submit(key,read)

    def _download_pool_chunks(self,job_id,base,audio,remote_id,chapter_index,
                              remote_index,chapter_md5,voice,candidates,*,raw=None,book=None,ahead=None):
        if not candidates:return {}
        if raw is None:raw=self._fetch_pool_chunks(job_id,base,remote_id,remote_index,chapter_md5,voice,candidates)
        if not self._job_wait_while_paused(job_id):raise SyncCancelled()
        self._assert_pool_sync_revision(job_id,book)
        transfer=self._pool_transfer_support(job_id,base,voice,chapter_md5)
        expected={int(row["index"]):row for row in candidates}
        started=time.perf_counter()
        # Do not create a pool or alter references until the remote response
        # has been obtained. Corrupt/version-mismatched packages are errors,
        # not a reason to silently bind the old chapter to new audio.
        data=Path(os.environ.get("NOVEL_TTS_DATA_DIR") or os.environ.get("EBOOK_TTS_DATA_DIR") or self.dir.parent/"synthesis").expanduser().resolve()
        pool,_materialize,_root=_pool_backend(create=True,expected_root=data/"readaloud"/"asset-pool")
        timings={}
        try:
            # The controlled 85 Mbps A/B did not establish an end-to-end
            # improvement from centralizing legacy v1 small packages. Keep
            # the original v1 writer by default; the explicit experiment
            # shares the same bounded v2 writer implementation.
            shared_v1=str(os.environ.get("EBOOK_POOL_V1_SHARED_WRITER") or "").lower() in {"1","true","yes"}
            session=ahead.receiver(lambda:transfer.shared_receiver(pool)) if ahead is not None and shared_v1 else None
            writer=ahead.receiver(transfer.ReceiveWriter) if ahead is not None and not shared_v1 else None
            def admission():
                if not self._pool_prefetch_allowed(job_id):return False
                self._assert_pool_sync_revision(job_id,book)
                return True
            while True:
                try:
                    rows=transfer.receive(pool,raw,remote_id,remote_index,chapter_md5,voice,
                                          expected,chapter_index,audio,atomic_write_bytes,session=session,writer=writer,
                                          allowed=admission if session is not None else None,metrics=timings)
                    break
                except transfer.ReceiveDeferred:
                    # A queued package was paused/cancelled before BEGIN. Only
                    # its job owner may wait for resume; never block the shared
                    # writer or affect other books.
                    if not self._job_wait_while_paused(job_id):raise SyncCancelled()
                    self._assert_pool_sync_revision(job_id,book)
        except SyncCancelled:
            raise
        except transfer.ReceiveWriterError as exc:
            self._record_pool_transfer(job_id,failed_persists=1)
            raise ApiError(409,str(exc),{"fatal_pool_transfer":True}) from exc
        except transfer.TransferError as exc:
            self._record_pool_transfer(job_id,failed_persists=1)
            raise ApiError(409,str(exc)) from exc
        except Exception:
            self._record_pool_transfer(job_id,failed_persists=1)
            raise
        finally:self._record_pool_transfer(job_id,persist_wall_ms=(time.perf_counter()-started)*1000,**timings)
        if rows:
            self._record_pool_transfer(job_id,committed_bundles=1,committed_chunks=len(rows),
                committed_wire_bytes=len(raw))
            if hasattr(self,"clips"):self.clips.next_scan=0
        return rows

    def _sync_one_chapter(self, job_id: str, book: dict, base: str, remote_id: str,
                          audio: Path, index: dict, chapter_map: dict[int, dict],
                          chapter_index: int, title: str, mode: str,
                          voice_id: str = "", voice_name: str = "",
                          voice_key: str = "", voice: str = "",
                          remote_chapter: int | None = None,
                          display_title: str = "", expected_chapter_md5: str = "",
                          ahead: DownloadAhead | None = None, queue_next=None) -> dict:
        remote_index=chapter_index if remote_chapter is None else int(remote_chapter)
        label=display_title or title
        if not expected_chapter_md5:
            raise ApiError(409,"无法核验本地分句身份，请更新书库后重新选择下载",{"fatal_pool_transfer":True})
        if ahead is not None and not self._job_wait_while_paused(job_id):raise SyncCancelled()
        query=f"?voice={quote(voice,safe='')}" if voice else ""
        chapter_key=self._pool_chapter_key(base,remote_id,chapter_index,remote_index,expected_chapter_md5,voice,mode)
        prepared=ahead.take(chapter_key,discard_mismatch=True) if ahead is not None else None
        detail=prepared[0] if prepared else self._tts_get_json(base,f"/api/v1/reader/books/{quote(remote_id,safe='')}/chapters/{remote_index}{query}")
        if detail.get("md5")!=expected_chapter_md5:
            raise ApiError(409,"远端章节正文或分句已变化，请重新核验书籍版本")
        actual_voice=str(detail.get("variant_id") or "")
        if not actual_voice or (voice and voice!=actual_voice):
            raise ApiError(409,"远端音色版本变化或未提供，请重新核验",{"fatal_pool_transfer":True})
        voice=actual_voice
        if index.get("variant_id") and index["variant_id"]!=voice:
            raise ApiError(409,"本地语料属于另一音色版本，旧语料已保留")
        if ahead is not None and not self._job_wait_while_paused(job_id):raise SyncCancelled()
        self._assert_pool_sync_revision(job_id,book)
        ready=[c for c in detail.get("chunks",[]) if isinstance(c,dict) and c.get("ready")]
        remote_chunks=detail.get("chunks") or []
        if not ready:raise ApiError(422,"服务端这一章还没有可下载的分段")
        remote_by_index={as_int(c.get("index"),-1):c for c in remote_chunks}
        existing=chapter_map.get(chapter_index)
        existing_by_index={}
        if existing:
            if existing.get("md5")!=expected_chapter_md5:
                raise ApiError(409,"本地已有语料的分句身份不同或未知，旧语料已保留；请先迁移或明确清理这一章")
            for c in existing.get("chunks") or []:
                if not isinstance(c,dict):continue
                i=as_int(c.get("index"),-1);r=remote_by_index.get(i)
                if not r or c.get("first")!=r.get("first") or c.get("count")!=r.get("count"):
                    raise ApiError(409,"本地章节分块与服务端不一致，旧语料已保留")
                existing_by_index[i]=c
        downloaded=0;recovered=False
        try:
            candidates=[]
            for r in ready:
                i=as_int(r.get("index"),-1)
                if i<0:continue
                stem=f"c{chapter_index:04d}-{i:03d}"
                current=existing_by_index.get(i) or {}
                phys=[audio/(stem+ext) for ext in AUDIO_EXTENSIONS if (audio/(stem+ext)).is_file()]
                manifest_path=audio/(stem+".json")
                m=read_json_file(manifest_path,{}) if manifest_path.is_file() else {}
                geometry=bool(m and m.get("first")==r["first"] and m.get("count")==r["count"])
                if current and phys:
                    name=str(current.get("file") or "")
                    mn=str(current.get("manifest") or "")
                    verified=(name in {p.name for p in phys} and mn==manifest_path.name and
                              geometry and (audio/name).stat().st_size>0)
                    if mode!="resync" and verified:continue
                    raise ApiError(409,"本地旧式实体音频保留：重新同步或缺少可信索引时，请先迁移或明确删除该章")
                if phys:
                    raise ApiError(409,"发现无可信索引的旧式本地实体音频，已保留；请先迁移或明确清理该章")
                if geometry and mode!="resync":
                    virtual=virtual_chunk(manifest_path,m)
                    if virtual is not None and (current or
                            (m.get("source_chapter_md5")==expected_chapter_md5 and m.get("source_variant_id")==voice)):
                        if not current:
                            # Crash recovery: durable manifest and pool refs
                            # may have been published before the index receipt.
                            fmt=str(m.get("format") or "opus")
                            existing_by_index[i]=dict(index=i,first=r["first"],count=r["count"],
                                duration_ms=m["duration_ms"],bytes=m.get("bytes",0),
                                file=stem+audio_ext_for_format(fmt),manifest=manifest_path.name,
                                sample=str((m.get("segments") or [{}])[0].get("text",""))[:200])
                            recovered=True
                        continue
                if r.get("storage_kind")!="pool_manifest_v1":
                    raise ApiError(409,"服务端这一章仍有旧式实体语料；请先在源服务执行 Update 迁移为单句压缩共享池再下载")
                candidates.append(r)
            # No automatic legacy audio/materialize download. Source may
            # return a subset because of the bounded package size. Commit
            # the valid subset first and bisect the missing requests.
            def fetch(batch):
                return self._fetch_pool_chunks(job_id,base,remote_id,remote_index,expected_chapter_md5,voice,batch)
            def bundle_key(batch):
                return ("bundle",chapter_key,tuple(r["index"] for r in batch))
            def download(batch,raw=None,next_read=None):
                nonlocal downloaded
                if not batch:return
                if not self._job_wait_while_paused(job_id):raise SyncCancelled()
                self._job_update(job_id,current={"index":chapter_index,"title":label,"chunk":batch[0]["index"],
                    "chunk_total":len(remote_chunks),"chunks_done":len(existing_by_index)},
                    message=f"{label} · 原压缩语料包 {len(batch)} 块")
                if raw is None:raw=fetch(batch)
                # Only immutable bytes are prefetched. Keep the original
                # transaction+manifest publish owner and check pause/revision.
                if next_read is not None:next_read()
                rows=self._download_pool_chunks(job_id,base,audio,remote_id,chapter_index,
                    remote_index,expected_chapter_md5,voice,batch,raw=raw,book=book,ahead=ahead)
                existing_by_index.update(rows);downloaded+=len(rows)
                raw=None
                remaining=[r for r in batch if r["index"] not in rows]
                if not remaining:return
                if len(batch)==1:
                    raise ApiError(409,"该块不是可直接传输的独立压缩语料，或源索引不完整；请先在源服务执行 Update 迁移或修复语料")
                # Subset retries use the original bisection. The next normal
                # request, if already fetched, stays in the single ahead slot.
                middle=max(1,len(remaining)//2)
                download(remaining[:middle]);download(remaining[middle:])
            batches=[candidates[i:i+16] for i in range(0,len(candidates),16)]
            for pos,batch in enumerate(batches):
                if not self._job_wait_while_paused(job_id):raise SyncCancelled()
                raw=None
                if pos==0 and prepared and prepared[1]==tuple(r["index"] for r in batch):
                    if prepared[3] is not None:raise prepared[3]
                    raw=prepared[2]
                elif ahead is not None:
                    raw=ahead.take(bundle_key(batch))
                if pos==0:prepared=None
                if raw is not None:self._record_pool_transfer(job_id,prefetch_hits=1)
                following=batches[pos+1] if pos+1<len(batches) else None
                next_read=(lambda b=following:ahead.submit(bundle_key(b),lambda:fetch(b))) if following is not None and ahead is not None else queue_next if following is None else None
                download(batch,raw,next_read)
            if not batches and queue_next is not None:queue_next()
        finally:
            # Publish actual successful occurrences even after cancellation or
            # later item failure. A repeated all-complete request does no writes.
            if (downloaded or recovered) and existing_by_index:
                chunks=[existing_by_index[i] for i in sorted(existing_by_index)]
                chapter_map[chapter_index]=dict(index=chapter_index,
                    title=str(detail.get("title") or title or (existing or {}).get("title") or ""),
                    md5=expected_chapter_md5,remote_index=remote_index,
                    sample=next((str(c.get("sample")) for c in chunks if c.get("sample")),""),chunks=chunks)
                started=time.perf_counter()
                self._save_sync_index(audio,index,chapter_map,book,remote_id,voice_id=voice_id,
                                      voice_name=voice_name,voice_key=voice_key,variant_id=voice)
                self._record_pool_transfer(job_id,index_wall_ms=(time.perf_counter()-started)*1000)
        if not existing_by_index:raise ApiError(422,"没有可用的分段")
        return dict(downloaded_chunks=downloaded,skipped=not downloaded and not recovered and mode!="resync")

    def _run_readaloud_sync(self, job_id: str) -> None:
        with self.sync_guard:
            job = self.sync_jobs.get(job_id)
        if job is None:
            return
        done = 0
        failed = 0
        skipped = 0
        downloaded_chunks = 0
        status = "done"
        message = ""
        ahead=DownloadAhead(lambda:self._pool_prefetch_allowed(job_id))
        try:
            book = self.get_book_raw(job["book_id"])
            service = self._service_raw(job["service_id"])
            base = normalize_service_url(service.get("url"))
            remote_id = str(job["remote_book_id"])
            identity,_=self.identity_for_book(book)
            if job.get("pinned_book_md5") and (job["pinned_book_md5"]!=identity.get("book_md5") or job.get("pinned_book_id")!=identity.get("book_id_candidate")):
                raise ApiError(409,"同步期间正文/分句合同已改变")
            index, _, audio, _audio_files, voice_key = self._read_local_sync_index(
                book, create=True,edition_md5=identity.get("book_md5", ""),
                voice_id=str(job.get("voice_id") or ""),
                voice_name=str(job.get("voice_name") or ""),
            )
            chapter_map = self._index_chapter_map(index)
            mode = str(job.get("mode") or "missing")
            identity, _ = self.identity_for_book(book)
            index_book_md5 = str(index.get("book_md5") or "").strip().lower()
            current_book_md5 = str(identity.get("book_md5") or "").strip().lower()
            if (mode != "resync" and index_book_md5 and current_book_md5
                    and index_book_md5 != current_book_md5):
                raise ApiError(
                    409,
                    "这个朗读数据目录属于另一本书或旧版本（内容 md5 不一致），"
                    "请更换朗读数据目录，或先删除本地数据再重新下载",
                )
            voice=str(job.get("variant_id") or "")
            items=job["chapters"]
            from .pool_download_v2 import execute as download_v2
            def v2_result(item,result):
                nonlocal done,skipped,downloaded_chunks
                done+=1;downloaded_chunks+=as_int(result.get("downloaded_chunks"),0)
                if result.get("skipped"):skipped+=1
                self._job_update(job_id,done=done+failed,failed=failed,skipped=skipped,
                                 downloaded_chunks=downloaded_chunks,current=None)
            def v2_error(item,exc):
                nonlocal failed
                failed+=1
                self._job_add_error(job_id,as_int(item.get("index"),-1),str(item.get("title") or ""),str(getattr(exc,"message",exc)))
                self._job_update(job_id,done=done+failed,failed=failed,skipped=skipped,
                                 downloaded_chunks=downloaded_chunks,current=None)
            if download_v2(self,job_id,job,book,base,identity,audio,index,chapter_map,items,voice,
                lambda task:remote_id,voice_id=str(job.get("voice_id") or ""),voice_name=str(job.get("voice_name") or ""),
                voice_key=voice_key,mode=mode,on_result=v2_result,on_error=v2_error):
                items=[]
            for pos,item in enumerate(items):
                if not self._job_wait_while_paused(job_id):
                    status = "cancelled"
                    message = "已取消"
                    break
                chapter_index = as_int(item.get("index"), -1)
                if chapter_index < 0:
                    continue
                title = str(item.get("title") or "")
                if book.get("canonical_ref") and getattr(self,"canonical_service",None):
                    live=self.canonical_service.canonical_summary(book["canonical_ref"])
                    if live.get("book_id")!=job.get("pinned_book_id"):raise ApiError(409,"同步期间正文/分句合同已改变")
                self._job_update(
                    job_id,
                    current={"index": chapter_index, "title": title},
                    message=f"正在同步第 {chapter_index + 1} 章…",
                )
                def queue_next():
                    if pos+1>=len(items):return
                    following=items[pos+1];ci=as_int(following.get("index"),-1)
                    self._queue_pool_chapter(ahead,job_id,base,remote_id,ci,ci,
                        str(following.get("md5") or ""),voice,mode,chapter_map.get(ci))
                try:
                    result = self._sync_one_chapter(
                        job_id, book, base, remote_id, audio, index, chapter_map,
                        chapter_index, title, mode,
                        voice_id=str(job.get("voice_id") or ""),
                        voice_name=str(job.get("voice_name") or ""),
                        voice_key=voice_key,voice=voice,expected_chapter_md5=str(item.get("md5") or ""),ahead=ahead,queue_next=queue_next,
                    )
                except SyncCancelled:
                    status = "cancelled"
                    message = "已取消"
                    break
                except Exception as exc:  # noqa: BLE001
                    if isinstance(exc,ApiError) and exc.extra.get("fatal_pool_transfer"):raise
                    failed += 1
                    LOG.warning("同步第 %s 章失败：%s", chapter_index + 1, exc)
                    self._job_add_error(job_id, chapter_index, title, str(getattr(exc, "message", exc)))
                else:
                    done += 1
                    downloaded_chunks += as_int(result.get("downloaded_chunks"), 0)
                    if result.get("skipped"):
                        skipped += 1
                self._job_update(
                    job_id,
                    done=done + failed,
                    failed=failed,
                    skipped=skipped,
                    downloaded_chunks=downloaded_chunks,
                    current=None,
                )
            if status != "cancelled":
                if failed:
                    status = "done"
                    message = f"完成：成功 {done} 章，失败 {failed} 章，下载 {downloaded_chunks} 块"
                else:
                    message = f"完成：下载 {done - skipped} 章，跳过 {skipped} 章，共 {downloaded_chunks} 块"
        except SyncCancelled:
            status = "cancelled"
            message = "已取消"
        except Exception as exc:  # noqa: BLE001
            LOG.exception("朗读数据同步失败")
            status = "error"
            message = str(getattr(exc, "message", exc))
        finally:
            close_stats=ahead.close()
            if close_stats:self._record_pool_transfer(job_id,**close_stats)
            with self.sync_guard:
                target = self.sync_jobs.get(job_id)
                if target is not None:
                    target["done"] = done + failed
                    target["failed"] = failed
                    target["skipped"] = skipped
                    target["downloaded_chunks"] = downloaded_chunks
                    target["status"] = status
                    target["message"] = message or ("完成" if status == "done" else status)
                    target["current"] = None
                    target["finished_at"] = now_iso()
                    target["updated_at"] = target["finished_at"]
                if self.sync_active_id == job_id:
                    self.sync_active_id = None

    # ---- 多音色语料：按 md5 发现 → 缺数据先合成 → 再下载 ----------------

    def _remember_remote_book(self, book: dict, base: str, info: dict) -> None:
        book_id = str(book.get("id") or "")
        if not book_id:
            return
        current = book.get("remote_books") if isinstance(book.get("remote_books"), dict) else {}
        current[base] = {**info, "updated_at": now_iso()}
        book["remote_books"] = current
        try:
            self._save_book_fields(book_id, remote_books=current)
        except ApiError:
            pass

    def _parse_chapter_selection(self, item: dict, local_chapters: dict[int, dict]) -> list[int]:
        raw = item.get("chapters")
        md5s = item.get("chapter_md5s")
        selected: list[int] = []
        if isinstance(md5s, list) and md5s:
            by_md5 = {str(row.get("md5") or ""): index for index, row in local_chapters.items()}
            for value in md5s:
                index = by_md5.get(str(value or "").strip().lower())
                if index is not None and index not in selected:
                    selected.append(index)
        elif isinstance(raw, list):
            for value in raw:
                try:
                    index = int(value)
                except (TypeError, ValueError):
                    continue
                if index in local_chapters and index not in selected:
                    selected.append(index)
        else:
            # 不传 chapters / chapter_md5s = 全部章节；显式传空数组 = 一章都不要
            selected = sorted(local_chapters)
        return selected

    def _resolve_synth_book(self, job: dict, book: dict, base: str, identity: dict) -> dict:
        """合成前找到（或登记出）服务端那本"同一本书"，返回 {book_id, md5}。"""
        ctx = job.get("synth") if isinstance(job.get("synth"), dict) else {}
        book_md5 = str(identity.get("book_md5") or "")
        local_md5s = [str(row.get("md5") or "") for row in identity.get("chapters") or []]

        # 每次都按内容 md5 重新找服务端那本书：任务中断/恢复后服务端的登记可能
        # 已被删除或换成另一本同内容的书，沿用旧的 ctx.book_id 会把同一本书再登记一遍。
        found = self._remote_book_by_md5(base, book_md5) if book_md5 else None
        if found:
            candidate = found.get("book") or {}
            remote_md5s = [
                str(row.get("md5") or "")
                for row in sorted(
                    found.get("chapters") or [],
                    key=lambda row: as_int((row or {}).get("index"), 0),
                )
                if isinstance(row, dict)
            ]
            exact_id=str(identity.get("book_id_candidate") or "")
            if (candidate.get("book_id") and remote_md5s == local_md5s
                    and str(candidate.get("md5") or "")==book_md5
                    and (not exact_id or candidate["book_id"]==exact_id)):
                result = {
                    "book_id": str(candidate["book_id"]),
                    "md5": str(candidate.get("md5") or book_md5),
                    "registered": False,
                }
                job["synth"] = result
                self._remember_remote_book(book, base, result)
                return result
        elif not book_md5 and ctx.get("book_id") and ctx.get("md5"):
            # 没有内容 md5 时只能沿用已有上下文
            return {"book_id": str(ctx["book_id"]), "md5": str(ctx["md5"])}

        built = self._load_content(book)
        book_id = str(identity.get("book_id_candidate") or built.get("book_id") or "")
        if not book_id:
            raise ApiError(500, "无法为这本书生成服务端 book_id")
        # Preserve the original headings, volume boundaries and paragraph layout
        # for another reader downloading a book registered without a source TXT.
        from .shelf import split_document
        _, sections, tail = split_document(built["text"])
        chapters = [dict(ch, source_text=prefix + body + (tail if seq == len(sections)-1 else ""))
                    for ch, (seq, _, _, prefix, body) in zip(built["chapters"], sections, strict=True)]
        status = self._remote_register_book(
            base, book_id, str(book.get("name") or ""), chapters, work_id=book.get("work_id")
        )
        remote_book_id = str(status.get("book_id") or book_id)
        remote_md5 = str(status.get("md5") or book_md5)
        if remote_md5 != book_md5 or remote_book_id != book_id:
            raise ApiError(409,"远端登记的书籍ID或分句MD5与本机当前版本不一致，禁止合成；请确认远端版本已更新")
        result = {"book_id": remote_book_id, "md5": remote_md5, "registered": True}
        job["synth"] = result
        self._remember_remote_book(book, base, result)
        return result

    def _refresh_progress(self, job: dict) -> None:
        done = failed = skipped = downloaded = 0
        synth_units = 0.0
        for state in job.get("voices") or []:
            done += as_int(state.get("done"), 0)
            failed += as_int(state.get("failed"), 0)
            skipped += as_int(state.get("skipped"), 0)
            downloaded += as_int(state.get("downloaded_chunks"), 0)
            pending = len(state.get("synth_chapters") or [])
            synth_total = as_int(state.get("synth_total"), 0) or pending
            # 已合成（含排队等待下载）但还没下载的章节也计入进度，避免空转。
            synthesized = max(0, synth_total - pending)
            downloaded_synth = as_int(state.get("synth_downloaded"), 0)
            synth_units += max(0, synthesized - downloaded_synth)
        job["done"] = done
        job["failed"] = failed
        job["skipped"] = skipped
        job["downloaded_chunks"] = downloaded
        job["done_units"] = done + failed + synth_units

    @staticmethod
    def _remote_cell_complete(cell: dict | None) -> bool:
        """服务端这一章是否已经合成完整（不只看已完成的块数是否大于 0）。"""
        if not isinstance(cell, dict):
            return False
        done = as_int(cell.get("chunks_done"), 0)
        total = as_int(cell.get("chunks_total"), 0)
        if bool(cell.get("ready")):
            return True
        if total > 0:
            return done >= total
        return done > 0

    @staticmethod
    def _chapter_display_label(index: int, title: str, volume_title: str = "") -> str:
        parts: list[str] = []
        volume_title = str(volume_title or "").strip()
        title = str(title or "").strip()
        if volume_title:
            parts.append(volume_title)
        parts.append(f"第 {int(index) + 1} 章")
        if title:
            parts.append(title)
        return " · ".join(parts)

    def start_voices_sync(self, book_id: str, payload: dict) -> dict:
        """一次同步多个 AI 音色；服务端缺数据的音色先合成再下载。

        body::

            {
              "service_id": "",
              "mode": "missing" | "resync",
              "confirm_synth": false,
              "speed": 1.0,
              "voices": [
                {"voice_id": "v_...", "variant_id": "", "chapters": [0,1], "voice_name": ""}
              ]
            }

        `confirm_synth=false` 且某些音色在服务端没有数据时返回 `409`，
        `detail.needs_synth` 列出需要合成的音色/章节；管理页弹确认后带 `confirm_synth=true` 重试。
        """
        self._check_pool_migration_idle()
        if payload.get("modal_geometry"):
            from .voices_catalog import _context,_check_token
            _check_token(str(payload["modal_geometry"]),_context(self,book_id)[-1])
        book = self.get_book_raw(book_id)
        identity_hint, _identity_note = self.identity_for_book(book)
        detach_note = self._detach_shared_audio_dir(
            book_id, str(identity_hint.get("book_md5") or "")
        )
        if detach_note:
            book = self.get_book_raw(book_id)
        mode = "resync" if str(payload.get("mode") or "").lower() == "resync" else "missing"
        download_only = bool(payload.get("download_only"))
        service_id = clean_text(payload.get("service_id"), 120)
        confirm_synth = bool(payload.get("confirm_synth"))
        engine = clean_text(payload.get("engine"), 60)
        profile = clean_text(payload.get("profile"), 60)
        fmt = clean_text(payload.get("format"), 20).lower()
        try:
            bitrate = max(0, int(payload.get("bitrate") or 0))
        except (TypeError, ValueError):
            bitrate = 0
        try:
            speed = float(payload.get("speed") or 1.0)
        except (TypeError, ValueError):
            speed = 1.0
        speed = min(4.0, max(0.25, speed))
        raw_voices = payload.get("voices")
        if not isinstance(raw_voices, list) or not raw_voices:
            raise ApiError(400, "voices 不能为空")
        if len(raw_voices) > 32:
            raise ApiError(400, "一次最多同步 32 个音色")

        corpora = self.readaloud_corpora(book_id, service_id)
        if not corpora.get("remote", {}).get("available"):
            raise ApiError(502, corpora.get("error") or "朗读服务不可用")
        identity = corpora.get("identity") or {}
        remote_info=corpora.get("remote") or {};base=normalize_service_url(self._service_raw(service_id).get("url"))
        requested_remote=clean_text(payload.get("remote_book_id"),120);candidate=requested_remote or str(remote_info.get("book_id") or "")
        matched=set(remote_info.get("matched_by") or [])
        upgrade=payload.get("remote_upgrade")
        if payload.get("modal_geometry"):
            # A modal may use verified matching chapters without adopting a
            # different edition. Upgrade requires explicit user agreement
            # and the exact contract pinned by the read-only preview.
            if upgrade is not None:
                if not isinstance(upgrade,dict) or payload.get("confirm_upgrade") is not True:
                    raise ApiError(409,"请先确认远端分句升级")
                if not all(isinstance(upgrade.get(k),str) and upgrade[k] for k in ("book_id","book_md5","revision","source_sha256","local_revision")):
                    raise ApiError(409,"远端分句升级证明不完整，请刷新")
                if self._ensure_remote_split(book,base,upgrade["book_id"],expected_upgrade=upgrade):
                    book=self.get_book_raw(book_id);corpora=self.readaloud_corpora(book_id,service_id);identity=corpora.get("identity") or {}
        elif candidate and (requested_remote or matched & {"file_md5","text_md5","book_md5","remote_book_md5"}):
            if self._ensure_remote_split(book,base,candidate):
                book=self.get_book_raw(book_id);corpora=self.readaloud_corpora(book_id,service_id);identity=corpora.get("identity") or {}
        if not identity.get("book_md5") or not identity.get("chapters"):
            raise ApiError(
                400,
                corpora.get("error")
                or "本地电子书内容 md5 不可用，无法按章节对齐；请先修正书籍路径",
            )
        local_chapters = {
            int(row["index"]): row
            for row in identity.get("chapters") or []
            if isinstance(row, dict) and row.get("index") is not None
        }
        remote_by_md5: dict[str, int] = {}
        for row in corpora.get("chapters") or []:
            remote = row.get("remote") or {}
            if remote.get("matched") and row.get("md5"):
                remote_by_md5[str(row["md5"])] = int(remote.get("remote_index"))
        chapter_rows = {
            int(row["index"]): row
            for row in corpora.get("chapters") or []
            if row.get("index") is not None
        }
        variants = {row["variant_id"]: row for row in corpora.get("voices") or []}
        catalog = {row["voice_id"]: row for row in corpora.get("available_voices") or []}
        local_voice_keys: dict[str, set[str]] = {}
        for row in (corpora.get("local") or {}).get("voices") or []:
            if not isinstance(row, dict):
                continue
            key = str(row.get("key") or "")
            voice_id = str(row.get("voice_id") or "")
            if key and voice_id:
                local_voice_keys.setdefault(voice_id, set()).add(key)

        plans: list[dict] = []
        confirm_needed: list[dict] = []
        seen_voice_ids: set[str] = set()
        resync_mode = mode == "resync"
        for item in raw_voices:
            if not isinstance(item, dict):
                continue
            voice_id = clean_text(item.get("voice_id"), 200)
            variant_ref = clean_text(item.get("variant_id"), 200)
            if not voice_id and not variant_ref:
                raise ApiError(400, "每个音色都需要 voice_id 或 variant_id")
            candidates = [
                row for vid, row in variants.items()
                if (variant_ref and vid == variant_ref)
                or (voice_id and row.get("voice_id") == voice_id)
            ]
            chosen = None
            if candidates:
                if variant_ref:
                    chosen = next(
                        (row for row in candidates if row["variant_id"] == variant_ref), None
                    )
                if chosen is None:
                    chosen = sorted(
                        candidates,
                        key=lambda row: (
                            as_int(row.get("downloadable_chapters"), 0),
                            as_int(row.get("chunks_done"), 0),
                            str(row.get("updated_at") or ""),
                        ),
                        reverse=True,
                    )[0]
            effective_voice_id = voice_id or str((chosen or {}).get("voice_id") or "")
            if not effective_voice_id:
                raise ApiError(400, "服务端没有这个音色版本，请同时提供 voice_id")
            if effective_voice_id in seen_voice_ids:
                raise ApiError(400, f"音色「{effective_voice_id}」选重了")
            seen_voice_ids.add(effective_voice_id)
            if payload.get("modal_geometry") and not chosen and not catalog.get(effective_voice_id,{}).get("server_catalog"):
                raise ApiError(409,"所选音色在远端目录中不可用，请刷新音色列表")

            selected = self._parse_chapter_selection(item, local_chapters)
            local_keys = local_voice_keys.get(effective_voice_id, set())
            tasks: list[dict] = []
            synth_chapters: list[int] = []
            for chapter_index in selected:
                row = local_chapters.get(chapter_index) or {}
                md5 = str(row.get("md5") or "")
                remote_index = remote_by_md5.get(md5)
                cell = None
                chapter_row = chapter_rows.get(chapter_index)
                if chosen and chapter_row:
                    cell = next(
                        (
                            candidate
                            for candidate in chapter_row.get("voices") or []
                            if candidate.get("variant_id") == chosen["variant_id"]
                        ),
                        None,
                    )
                cell_remote_index = (
                    as_int(cell.get("remote_index"), -1) if cell else -1
                )
                if cell_remote_index < 0 and remote_index is not None:
                    cell_remote_index = int(remote_index)
                local_complete = False
                for local_cell in (chapter_row or {}).get("local") or []:
                    if not isinstance(local_cell, dict):
                        continue
                    if (str(local_cell.get("voice_id") or "") != effective_voice_id
                            and str(local_cell.get("key") or "") not in local_keys):
                        continue
                    local_complete |= local_cell.get("complete") is True
                chunks_done = as_int(cell.get("chunks_done"), 0) if cell else 0
                chunks_total = as_int(cell.get("chunks_total"), 0) if cell else 0
                if not resync_mode and local_complete:
                    # Verified coverage is in exact current sentence positions,
                    # independent of migration/remote chunk layout.
                    continue
                remote_complete = bool(
                    cell
                    and cell_remote_index >= 0
                    and chunks_done > 0
                    and self._remote_cell_complete(cell)
                )
                # Candidate remote chunk count, not subtracting unrelated local
                # chunk grids. The destination's own verified manifest geometry
                # is checked by the actual download loop before fetching.
                expected_chunks = chunks_done
                if remote_complete:
                    tasks.append(
                        {
                            "index": chapter_index,
                            "remote_index": int(cell_remote_index),
                            "book_id": str(
                                cell.get("book_id")
                                or corpora.get("remote", {}).get("book_id")
                                or ""
                            ),
                            "title": str(row.get("title") or ""),
                            "volume_title": str(row.get("volume_title") or ""),
                            "md5": md5,
                            "chunks_done": chunks_done,
                            "chunks_total": chunks_total,
                            "expected_chunks": expected_chunks,
                        }
                    )
                elif download_only or resync_mode:
                    # 仅下载 / 重新同步：服务端已有一部分音频也照样下载，但不合成缺失章节。
                    if (cell and cell_remote_index >= 0
                            and chunks_done > 0):
                        tasks.append(
                            {
                                "index": chapter_index,
                                "remote_index": int(cell_remote_index),
                                "book_id": str(
                                    cell.get("book_id")
                                    or corpora.get("remote", {}).get("book_id")
                                    or ""
                                ),
                                "title": str(row.get("title") or ""),
                                "volume_title": str(row.get("volume_title") or ""),
                                "md5": md5,
                                "chunks_done": chunks_done,
                                "chunks_total": chunks_total,
                                "expected_chunks": expected_chunks,
                            }
                        )
                else:
                    # 服务端没有数据，或者只合成了部分分块：都还需要合成。
                    synth_chapters.append(chapter_index)

            voice_name = str(
                (chosen or {}).get("voice_name")
                or catalog.get(effective_voice_id, {}).get("name")
                or item.get("voice_name")
                or effective_voice_id
            )
            plan = {
                "voice_id": effective_voice_id,
                "voice_name": voice_name,
                "variant_id": str((chosen or {}).get("variant_id") or variant_ref or ""),
                "speed": speed,
                "status": "pending",
                "phase": "pending",
                "needs_synth": bool(synth_chapters),
                "synth_chapters": sorted(synth_chapters),
                "synth_total": len(synth_chapters),
                "synth_downloaded": 0,
                "tasks": sorted(tasks, key=lambda task: task["index"]),
                "total": len(tasks) + len(synth_chapters),
                "done": 0,
                "failed": 0,
                "skipped": 0,
                "downloaded_chunks": 0,
                "voice_key": "",
                "dir_abs": "",
                "error": "",
                "synth": {},
            }
            if synth_chapters:
                confirm_needed.append(
                    {
                        "voice_id": effective_voice_id,
                        "voice_name": voice_name,
                        "chapters": len(synth_chapters),
                        "chapter_titles": [
                            str((local_chapters.get(index) or {}).get("title") or f"第{index + 1}章")
                            for index in sorted(synth_chapters)[:5]
                        ],
                        "reason": "服务端还没有这个音色的朗读数据",
                    }
                )
            plans.append(plan)

        work_plans = [plan for plan in plans if plan["tasks"] or plan["synth_chapters"]]
        if not work_plans:
            if download_only:
                raise ApiError(
                    400,
                    "所选范围内服务端现有的朗读数据都已经在本地，或服务端还没有数据（仅下载模式不会合成）",
                )
            raise ApiError(400, "所选音色在本地都已经有这些章节的朗读数据")
        if confirm_needed and not confirm_synth:
            raise ApiError(
                409,
                "服务端还没有这些音色的朗读数据，是否现在合成？",
                {
                    "confirm_required": True,
                    "needs_synth": confirm_needed,
                    "total_chapters": sum(item["chapters"] for item in confirm_needed),
                },
            )

        service = corpora.get("service") or self._service_public(self._service_raw(service_id))
        now = now_iso()
        needs_synth = any(plan.get("needs_synth") for plan in plans)
        job = {
            "id": new_id("sync"),
            "kind": "voices",
            "book_id": book_id,
            "book_name": str(book.get("name") or ""),
            "mode": mode,
            "download_only": download_only,
            "speed": speed,
            "engine": engine,
            "profile": profile,
            "format": fmt,
            "bitrate": bitrate,
            "service_id": str(service.get("id") or service_id),
            "service_name": str(service.get("name") or service.get("url") or ""),
            "remote_book_id": str(corpora.get("remote", {}).get("book_id") or ""),
            "remote_book_name": str(corpora.get("remote", {}).get("name") or ""),
            "book_md5": str(identity.get("book_md5") or ""),
            "pinned_book_id":str(identity.get("book_id_candidate") or ""),
            "voices": plans,
            "voice_id": plans[0]["voice_id"],
            "voice_name": plans[0]["voice_name"],
            "voice_key": "",
            "voice_dir_abs": "",
            "total": sum(plan["total"] for plan in plans),
            "done": 0,
            "failed": 0,
            "skipped": 0,
            "downloaded_chunks": 0,
            "done_units": 0.0,
            "needs_synth": needs_synth,
            "status": "running",
            "message": "准备同步…",
            "current": None,
            "errors": [],
            "warnings": (
                list(corpora.get("warnings") or [])
                + ([detach_note] if detach_note else [])
            ),
            "synth": {},
            "created_at": now,
            "updated_at": now,
            "started_at": now,
            "finished_at": None,
            "cancel_requested": False,
            "pause_requested": False,
            "paused": False,
        }
        queued = False
        with self.sync_guard:
            self._check_pool_migration_idle()
            if needs_synth:
                if self._running_synth_job_locked() is not None:
                    # 合成任务一次只跑一个；后提交的需要合成的任务排队等待。
                    queued = True
                    job["status"] = "queued"
                    job["message"] = "排队等待中"
                    job["started_at"] = None
                    job["queued_at"] = now
                else:
                    self.sync_active_id = job["id"]
            self.sync_jobs[job["id"]] = job
            self.sync_job_ids.append(job["id"])
            while len(self.sync_job_ids) > 30:
                removable = None
                for old_id in self.sync_job_ids:
                    old_job = self.sync_jobs.get(old_id)
                    if old_job is None or old_job.get("status") not in ("running", "queued"):
                        removable = old_id
                        break
                if removable is None:
                    break
                self.sync_job_ids.remove(removable)
                self.sync_jobs.pop(removable, None)
            queue_snapshot = [
                self._job_queue_summary(row)
                for row in self._queued_sync_jobs_locked()
            ]

        if not queued:
            thread = threading.Thread(
                target=self._run_voices_sync,
                args=(job["id"],),
                name=f"voices-sync-{job['id']}",
                daemon=True,
            )
            try:
                thread.start()
            except Exception:
                with self.sync_guard:
                    if self.sync_active_id == job["id"]:
                        self.sync_active_id = None
                    self.sync_jobs.pop(job["id"], None)
                    if job["id"] in self.sync_job_ids:
                        self.sync_job_ids.remove(job["id"])
                raise
        return {
            "job": self._job_public(job),
            "needs_synth": confirm_needed,
            "queued": queued,
            "queue": queue_snapshot,
        }

    def _run_voices_sync(self, job_id: str) -> None:
        with self.sync_guard:
            job = self.sync_jobs.get(job_id)
        if job is None:
            return
        status = "done"
        message = ""
        try:
            book = self.get_book_raw(job["book_id"])
            service = self._service_raw(job["service_id"])
            base = normalize_service_url(service.get("url"))
            identity, identity_note = self.identity_for_book(book)
            if job.get("book_md5") and (job["book_md5"]!=identity.get("book_md5") or (job.get("pinned_book_id") and job["pinned_book_id"]!=identity.get("book_id_candidate"))):
                raise ApiError(409,"同步期间正文/分句合同已改变")
            if identity_note:
                with self.sync_guard:
                    target = self.sync_jobs.get(job_id)
                    if target is not None:
                        warnings = target.setdefault("warnings", [])
                        if identity_note not in warnings:
                            warnings.append(identity_note)
            remote_book_id = str(job.get("remote_book_id") or "")
            if remote_book_id:
                for voice_state in job.get("voices") or []:
                    if not voice_state.get("synth_chapters"):
                        continue
                    voice_state["synth_estimate_per_chapter_sec"] = (
                        self._remote_voice_estimate_per_chapter(
                            base,
                            remote_book_id,
                            str(voice_state.get("voice_id") or ""),
                            float(voice_state.get("speed") or 1.0),
                            str(job.get("engine") or ""),
                        )
                    )
            for voice_state in job.get("voices") or []:
                if not self._job_wait_while_paused(job_id):
                    status = "cancelled"
                    message = "已取消"
                    break
                try:
                    self._run_one_voice(job_id, job, book, base, identity, voice_state)
                except SyncCancelled:
                    voice_state["status"] = "cancelled"
                    status = "cancelled"
                    message = "已取消"
                    self._refresh_progress(job)
                    break
                except Exception as exc:  # noqa: BLE001
                    voice_state["status"] = "error"
                    voice_state["error"] = str(getattr(exc, "message", exc))
                    LOG.warning(
                        "同步音色 %s 失败：%s",
                        voice_state.get("voice_name") or voice_state.get("voice_id"), exc,
                    )
                    self._job_add_error(
                        job_id, -1,
                        str(voice_state.get("voice_name") or voice_state.get("voice_id") or ""),
                        voice_state["error"],
                    )
                finally:
                    self._refresh_progress(job)
            success = sum(
                1 for state in job.get("voices") or []
                if state.get("status") in ("done", "partial", "skipped")
            )
            failed = sum(
                1 for state in job.get("voices") or [] if state.get("status") == "error"
            )
            if status != "cancelled":
                if failed and not success:
                    status = "error"
                    message = f"失败：{failed} 个音色没有完成，详情见错误列表"
                elif failed:
                    status = "done"
                    message = (
                        f"部分完成：{success} 个音色成功、{failed} 个失败，"
                        f"共下载 {as_int(job.get('downloaded_chunks'), 0)} 块"
                    )
                else:
                    message = (
                        f"完成：{success} 个音色，"
                        f"共下载 {as_int(job.get('downloaded_chunks'), 0)} 块"
                    )
        except SyncCancelled:
            status = "cancelled"
            message = "已取消"
        except Exception as exc:  # noqa: BLE001
            LOG.exception("多音色朗读数据同步失败")
            status = "error"
            message = str(getattr(exc, "message", exc))
        finally:
            with self.sync_guard:
                target = self.sync_jobs.get(job_id)
                if target is not None:
                    self._refresh_progress(target)
                    target["status"] = status
                    target["message"] = message or ("完成" if status == "done" else status)
                    target["current"] = None
                    target["finished_at"] = now_iso()
                    target["updated_at"] = target["finished_at"]
                if self.sync_active_id == job_id:
                    self.sync_active_id = None
            try:
                self._promote_next_queued_sync_job()
            except Exception:  # noqa: BLE001
                LOG.exception("启动下一个排队的朗读数据同步任务失败")

    def _run_one_voice(self, job_id: str, job: dict, book: dict, base: str,
                       identity: dict, voice_state: dict) -> None:
        voice_state["status"] = "running"
        voice_state["started_at"] = now_iso()
        name = str(voice_state.get("voice_name") or voice_state.get("voice_id") or "")
        # 先把服务端已经有的章节下载下来，不用等缺失章节合成。
        if voice_state.get("tasks"):
            voice_state["phase"] = "download"
            self._job_update(
                job_id,
                message=f"正在下载「{name}」已有章节…",
                current={
                    "phase": "download",
                    "voice_id": voice_state.get("voice_id"),
                    "voice_name": name,
                },
            )
            self._download_voice(job_id, job, book, base, identity, voice_state)
        if not self._job_wait_while_paused(job_id):
            raise SyncCancelled()
        # 再合成缺少的章节；合成过程中持续下载已经完成的新章节。
        if voice_state.get("synth_chapters"):
            voice_state["phase"] = "synth"
            self._job_update(
                job_id,
                message=f"正在合成「{name}」缺失章节…",
                current={
                    "phase": "synth",
                    "voice_id": voice_state.get("voice_id"),
                    "voice_name": name,
                },
            )
            self._synth_voice(job_id, job, book, base, identity, voice_state)
            if voice_state.get("tasks"):
                voice_state["phase"] = "download"
                self._download_voice(job_id, job, book, base, identity, voice_state)
        if voice_state.get("failed") and voice_state.get("done"):
            voice_state["status"] = "partial"
        elif voice_state.get("failed"):
            voice_state["status"] = "error"
        else:
            voice_state["status"] = "done"
        voice_state["finished_at"] = now_iso()
        self._refresh_progress(job)

    @staticmethod
    def _synth_progress_fields(info: dict | None) -> dict:
        """把朗读服务任务的统计字段透传给批量合成页（与朗读服务 /batch 一致）。"""
        info = info if isinstance(info, dict) else {}
        batch = info.get("batch")
        batch = batch if isinstance(batch, dict) else None
        task_chars_total = as_int(info.get("task_chars_total"), -1)
        if task_chars_total < 0:
            task_chars_total = as_int(info.get("pending_chars"), 0)
        task_sentences_total = as_int(info.get("task_sentences_total"), -1)
        if task_sentences_total < 0:
            task_sentences_total = as_int(info.get("pending_sentences"), 0)
        rtf_audio_ms = as_int(info.get("rtf_audio_ms"), 0)
        return {
            "task_chars_done": as_int(info.get("task_chars_done"), 0),
            "task_chars_total": task_chars_total,
            "task_sentences_done": as_int(info.get("task_sentences_done"), 0),
            "task_sentences_total": task_sentences_total,
            "pending_chars": as_int(info.get("pending_chars"), 0),
            "pending_sentences": as_int(info.get("pending_sentences"), 0),
            "total_sentences": as_int(info.get("total_sentences"), 0),
            "done_sentences": as_int(info.get("done_sentences"), 0),
            "batch": (
                {
                    "done": as_int(batch.get("done"), 0),
                    "total": as_int(batch.get("total"), 0),
                    "chunks": as_int(batch.get("chunks"), 0),
                }
                if batch else None
            ),
            "synth_batches_done": as_int(info.get("synth_batches_done"), 0),
            "synth_batches_total": as_int(info.get("synth_batches_total"), 0),
            "intermediate_chars": as_int(info.get("intermediate_chars"), 0),
            "intermediate_sentences": as_int(info.get("intermediate_sentences"), 0),
            "intermediate_chunks": as_int(info.get("intermediate_chunks"), 0),
            "rtf_synth_ms": as_int(info.get("rtf_synth_ms"), 0),
            "rtf_audio_ms": rtf_audio_ms,
            "rtf": (
                round(as_int(info.get("rtf_synth_ms"), 0) / rtf_audio_ms, 4)
                if rtf_audio_ms > 0 else None
            ),
            "saved_chars": as_int(info.get("saved_chars"), 0),
            "saved_sentences": as_int(info.get("saved_sentences"), 0),
        }

    def _synth_voice(self, job_id: str, job: dict, book: dict, base: str,
                     identity: dict, voice_state: dict) -> None:
        context = self._resolve_synth_book(job, book, base, identity)
        synth_md5 = str(context["md5"])
        synth_book_id = str(context["book_id"])
        voice_state["synth_book_id"] = synth_book_id
        voice_state["synth_book_md5"] = synth_md5
        # 新上传/刚登记的书在任务启动时还不知道 remote_book_id，_run_voices_sync
        # 的预估会跳过；登记完成后立刻补一次"每章预计耗时"，给进度页算总时间。
        if not voice_state.get("synth_estimate_per_chapter_sec"):
            estimate = self._remote_voice_estimate_per_chapter(
                base,
                synth_book_id,
                str(voice_state.get("voice_id") or ""),
                float(voice_state.get("speed") or 1.0),
                str(job.get("engine") or ""),
            )
            if estimate:
                voice_state["synth_estimate_per_chapter_sec"] = estimate
        local_chapters = {
            int(row["index"]): row
            for row in identity.get("chapters") or []
            if isinstance(row, dict) and row.get("index") is not None
        }
        remote_to_local: dict[int, int] = {}
        try:
            remote_book = self._remote_book_by_md5(
                base, synth_md5, book_id=synth_book_id
            )
        except ApiError:
            remote_book = None
        if isinstance(remote_book, dict):
            local_by_md5 = {
                str(row.get("md5") or ""): index
                for index, row in local_chapters.items()
            }
            for row in remote_book.get("chapters") or []:
                if not isinstance(row, dict):
                    continue
                remote_index = as_int(row.get("index"), -1)
                local_index = local_by_md5.get(str(row.get("md5") or ""))
                if remote_index >= 0 and local_index is not None:
                    remote_to_local[remote_index] = local_index
        start_attempts = 0
        while True:
            if not self._job_wait_while_paused(job_id):
                raise SyncCancelled()
            pending = list(voice_state.get("synth_chapters") or [])
            if not pending:
                synth = voice_state.get("synth")
                if isinstance(synth, dict):
                    synth["active"] = False
                break
            name = str(voice_state.get("voice_name") or voice_state.get("voice_id") or "")
            self._job_update(
                job_id,
                message=f"正在准备「{name}」的合成任务…",
                current={
                    "phase": "synth",
                    "voice_id": voice_state.get("voice_id"),
                    "voice_name": voice_state.get("voice_name"),
                    "title": "",
                    "chunks_done": 0,
                    "chunks_total": 0,
                },
            )
            # 必须先停掉朗读服务上这本书可能残留/还在停止中的旧任务，并等它真正
            # 停下；否则服务端的 start_job 会直接返回正在运行的旧任务和旧章节列表。
            self._remote_stop_synth_and_wait(
                base, synth_md5, synth_book_id, job_id=job_id
            )
            if not self._job_wait_while_paused(job_id):
                raise SyncCancelled()
            # 旧任务停止期间可能又完成了章节，先把能下载的收下来。
            added = self._refresh_voice_tasks(
                job, base, identity, voice_state, require_ready=True
            )
            if added or voice_state.get("tasks"):
                self._download_voice(job_id, job, book, base, identity, voice_state)
            pending = list(voice_state.get("synth_chapters") or [])
            if not pending:
                synth = voice_state.get("synth")
                if isinstance(synth, dict):
                    synth["active"] = False
                break
            synth_md5s = [
                str((local_chapters.get(index) or {}).get("md5") or "")
                for index in pending
            ]
            synth_md5s = [md5 for md5 in synth_md5s if md5]
            if not synth_md5s:
                raise ApiError(400, "没有可合成的章节")
            started = self._remote_start_synth_when_ready(
                job_id,
                base,
                synth_md5,
                {
                    "book_id": synth_book_id,
                    "voice_id": voice_state.get("voice_id") or "",
                    "chapter_md5s": synth_md5s,
                    "speed": float(voice_state.get("speed") or 1.0),
                    "overwrite": False,
                    **({"engine": job["engine"]} if job.get("engine") else {}),
                    **({"profile": job["profile"]} if job.get("profile") else {}),
                    **({"format": job["format"]} if job.get("format") else {}),
                    **({"bitrate": job["bitrate"]} if job.get("bitrate") else {}),
                },
            )
            job_info = started.get("job") if isinstance(started.get("job"), dict) else {}
            missing_md5s = (
                started.get("missing_chapter_md5s")
                if isinstance(started.get("missing_chapter_md5s"), list) else []
            )
            if missing_md5s:
                self._remote_stop_md5_job(base, synth_md5, synth_book_id)
                self._remote_stop_synth_and_wait(
                    base, synth_md5, synth_book_id, job_id=job_id
                )
                raise ApiError(
                    400,
                    f"朗读服务端缺少 {len(missing_md5s)} 个章节的登记，无法按要求合成",
                )
            expected_count = len({md5 for md5 in synth_md5s if md5})
            reported_count = as_int((job_info or {}).get("total_chapters"), 0)
            reported_order = (
                job_info.get("order")
                if isinstance((job_info or {}).get("order"), list) else None
            )
            started_status = str((job_info or {}).get("status") or "")
            already_running = bool((job_info or {}).get("already_running"))
            count_mismatch = reported_count > 0 and reported_count != expected_count
            order_mismatch = False
            if not already_running and not count_mismatch and reported_order is not None:
                expected_indices = self._remote_expected_chapter_indices(
                    base, synth_md5, synth_book_id, synth_md5s
                )
                if expected_indices is not None:
                    order_mismatch = (
                        {as_int(value, -1) for value in reported_order}
                        != expected_indices
                    )
            stale = (
                already_running
                or count_mismatch
                or order_mismatch
                or started_status in ("stopped", "interrupted", "error")
            )
            if stale:
                LOG.warning(
                    "朗读服务返回了旧合成任务（voice=%s expected=%s got=%s），"
                    "已停止并准备重试",
                    voice_state.get("voice_id"),
                    expected_count,
                    reported_count or (len(reported_order) if reported_order else "?"),
                )
                self._remote_stop_md5_job(base, synth_md5, synth_book_id)
                self._remote_stop_synth_and_wait(
                    base, synth_md5, synth_book_id, job_id=job_id
                )
                start_attempts += 1
                if start_attempts < 2:
                    continue
                raise ApiError(
                    502,
                    "朗读服务仍在运行旧的合成任务（章节列表不一致），已停止，请稍后重试",
                )
            start_attempts = 0
            variant = str((job_info or {}).get("variant_id") or "")
            if not variant:
                for row in self._remote_book_voices(base, synth_book_id):
                    if row.get("voice_id") == voice_state.get("voice_id"):
                        variant = str(row.get("variant_id") or "")
                        break
            if variant:
                voice_state["variant_id"] = variant
            voice_state["synth"] = {
                "status": str((job_info or {}).get("status") or "running"),
                "done": as_int((job_info or {}).get("done"), 0),
                "total": as_int((job_info or {}).get("total"), 0),
                "done_chapters": as_int((job_info or {}).get("done_chapters"), 0),
                "done_chars": as_int((job_info or {}).get("done_chars"), 0),
                "total_chars": as_int((job_info or {}).get("total_chars"), 0),
                "total_chapters": len(synth_md5s),
                "eta_sec": None,
                "message": "",
                "current_chapter": "",
                "current_chapter_index": -1,
                "current_chunk": -1,
                "variant_id": variant,
                "book_id": synth_book_id,
                "base": base,
                "active": True,
                "pause_stop_sent": False,
                "stopped_for_pause": False,
            }
            voice_state["synth"].update(self._synth_progress_fields(job_info or {}))
            deadline = time.time() + TTS_SYNTH_MAX_WAIT
            collect_interval = max(5.0, TTS_SYNTH_POLL_SEC * 3)
            last_collect_at = 0.0
            last_collect = -1
            status = str((job_info or {}).get("status") or "running")
            restart = False
            try:
                while True:
                    if not self._job_wait_while_paused(job_id):
                        self._stop_active_voice_synth(job_id, "cancel")
                        raise SyncCancelled()
                    synth = voice_state.get("synth") or {}
                    if synth.get("stopped_for_pause"):
                        # 暂停时朗读服务已停止；继续后按剩余章节重新发起。
                        synth["stopped_for_pause"] = False
                        restart = True
                        break
                    info = self._remote_md5_job(
                        base, synth_md5, synth_book_id, variant or ""
                    )
                    status = str(info.get("status") or "")
                    done = as_int(info.get("done"), 0)
                    total = as_int(info.get("total"), 0)
                    done_chapters = as_int(info.get("done_chapters"), 0)
                    remote_current = (
                        info.get("current")
                        if isinstance(info.get("current"), dict) else {}
                    )
                    remote_index = as_int(remote_current.get("chapter"), -1)
                    local_index = (
                        remote_to_local.get(remote_index)
                        if remote_index in remote_to_local else None
                    )
                    local_row = (
                        local_chapters.get(local_index)
                        if local_index is not None else None
                    )
                    if local_row is not None:
                        local_title = str(local_row.get("title") or "")
                        if not local_title:
                            local_title = str(
                                remote_current.get("title")
                                or info.get("current_title")
                                or ""
                            )
                        chapter_title = self._chapter_display_label(
                            int(local_index),
                            local_title,
                            str(local_row.get("volume_title") or ""),
                        )
                        chapter_index = int(local_index)
                    else:
                        chapter_title = str(
                            remote_current.get("title")
                            or info.get("current_title")
                            or ""
                        )
                    chapter_index = remote_index
                    chunk_index = as_int(remote_current.get("chunk"), -1)
                    remote_eta = info.get("eta_sec")
                    synth.update(
                        {
                            "status": status,
                            "done": done,
                            "total": total,
                            "done_chapters": done_chapters,
                            "done_chars": as_int(info.get("done_chars"), 0),
                            "total_chars": as_int(info.get("total_chars"), 0),
                            "eta_sec": (
                                float(remote_eta) if remote_eta is not None else None
                            ),
                            "message": str(info.get("message") or ""),
                            "current_chapter": chapter_title,
                            "current_chapter_index": chapter_index,
                            "current_chunk": chunk_index,
                        }
                    )
                    synth.update(self._synth_progress_fields(info))
                    self._refresh_progress(job)
                    self._job_update(
                        job_id,
                        message=(
                            f"正在合成「{voice_state.get('voice_name') or voice_state.get('voice_id')}」"
                            + (f"{chapter_title}：" if chapter_title else "：")
                            + f"{done}/{total} 块"
                        ),
                        current={
                            "phase": "synth",
                            "voice_id": voice_state.get("voice_id"),
                            "voice_name": voice_state.get("voice_name"),
                            "title": chapter_title,
                            "chapter_index": chapter_index,
                            "chunk": chunk_index,
                            "chunks_done": done,
                            "chunks_total": total,
                        },
                    )
                    now = time.time()
                    if (status == "done" or done_chapters != last_collect
                            or now - last_collect_at >= collect_interval):
                        added = self._refresh_voice_tasks(
                            job, base, identity, voice_state,
                            require_ready=(status != "done"),
                        )
                        last_collect = done_chapters
                        last_collect_at = now
                        if added or voice_state.get("tasks"):
                            self._download_voice(
                                job_id, job, book, base, identity, voice_state
                            )
                    if not voice_state.get("synth_chapters"):
                        break
                    if status in ("done", "stopped", "error", "interrupted"):
                        break
                    if time.time() > deadline:
                        self._stop_active_voice_synth(job_id, "cancel")
                        raise ApiError(504, "等待合成超时，已请求服务端停止")
                    time.sleep(TTS_SYNTH_POLL_SEC)
            except BaseException:
                # 任何异常退出都要先停掉已发给朗读服务的合成任务。
                self._stop_active_voice_synth(job_id, "cancel")
                raise
            finally:
                synth = voice_state.get("synth") or {}
                if not restart:
                    synth["active"] = False
            synth = voice_state.get("synth") or {}
            if restart:
                continue
            if status == "done" and voice_state.get("synth_chapters"):
                # 服务端已经结束合成；放宽等待条件，把能下载的章节都补下来。
                self._refresh_voice_tasks(
                    job, base, identity, voice_state, require_ready=False
                )
                if voice_state.get("tasks"):
                    self._download_voice(
                        job_id, job, book, base, identity, voice_state
                    )
            if not voice_state.get("synth_chapters"):
                synth["active"] = False
                synth["status"] = "done"
                break
            if status == "stopped" and synth.get("stopped_for_pause"):
                synth["stopped_for_pause"] = False
                synth["active"] = False
                continue
            synth["active"] = False
            raise ApiError(
                502,
                f"合成未完成（{status}）：{synth.get('message') or ''}".strip(),
            )

    def _refresh_voice_tasks(self, job: dict, base: str, identity: dict,
                             voice_state: dict, require_ready: bool = True) -> int:
        """把已经合成完的待合成章节转成下载任务；返回新加入的数量。"""
        synth_md5 = str(voice_state.get("synth_book_md5") or "")
        if not synth_md5:
            return 0
        found = self._remote_book_by_md5(
            base, synth_md5, book_id=str(voice_state.get("synth_book_id") or "")
        )
        if not found:
            raise ApiError(502, "合成完成后查不到服务端的朗读数据")
        variant = str(voice_state.get("variant_id") or "")
        variants = [row for row in found.get("voices") or [] if isinstance(row, dict)]
        if not variant or not any(row.get("variant_id") == variant for row in variants):
            candidate = next(
                (row for row in variants if row.get("voice_id") == voice_state.get("voice_id")),
                None,
            )
            if candidate:
                variant = str(candidate.get("variant_id") or "")
                voice_state["variant_id"] = variant
        chapter_rows = {
            as_int(row.get("index"), -1): row
            for row in found.get("chapters") or []
            if isinstance(row, dict)
        }
        local_chapters = {
            int(row["index"]): row
            for row in identity.get("chapters") or []
            if isinstance(row, dict) and row.get("index") is not None
        }
        tasks = {int(task["index"]): task for task in voice_state.get("tasks") or []}
        pending = list(voice_state.get("synth_chapters") or [])
        remaining: list[int] = []
        added = 0
        for chapter_index in pending:
            local = local_chapters.get(chapter_index) or {}
            md5 = str(local.get("md5") or "")
            matched = None
            for row in chapter_rows.values():
                if str(row.get("md5") or "") == md5:
                    matched = row
                    break
            if not matched:
                remaining.append(chapter_index)
                continue
            cell = next(
                (
                    candidate
                    for candidate in matched.get("voices") or []
                    if candidate.get("variant_id") == variant
                ),
                None,
            )
            if not cell or as_int(cell.get("chunks_done"), 0) <= 0:
                remaining.append(chapter_index)
                continue
            done_chunks = as_int(cell.get("chunks_done"), 0)
            total_chunks = as_int(cell.get("chunks_total"), 0)
            ready = self._remote_cell_complete(cell)
            if require_ready and not ready:
                remaining.append(chapter_index)
                continue
            if chapter_index in tasks:
                continue
            tasks[chapter_index] = {
                "index": chapter_index,
                "remote_index": as_int(matched.get("index"), chapter_index),
                "book_id": str(voice_state.get("synth_book_id") or ""),
                "title": str(local.get("title") or ""),
                "volume_title": str(local.get("volume_title") or ""),
                "md5": md5,
                "chunks_done": done_chunks,
                "chunks_total": total_chunks,
                "synth": True,
            }
            added += 1
        voice_state["tasks"] = [tasks[index] for index in sorted(tasks)]
        voice_state["synth_chapters"] = remaining
        return added

    def _download_voice(self, job_id: str, job: dict, book: dict, base: str,
                        identity: dict, voice_state: dict) -> None:
        tasks = list(voice_state.get("tasks") or [])
        if not tasks:
            return
        audio_root = self.resolve_audio(book)
        if audio_root is None:
            raise ApiError(400, "这本书没有朗读数据目录")
        index, _has_index, audio, _files, voice_key = self._read_local_sync_index(
            book,
            create=True,
            voice_id=str(voice_state.get("voice_id") or ""),
            voice_name=str(voice_state.get("voice_name") or ""),
            edition_md5=identity.get("book_md5", ""),
            variant_id=str(voice_state.get("variant_id") or ""),
        )
        voice_state["voice_key"] = voice_key
        voice_state["dir_abs"] = str(audio)
        chapter_map = self._index_chapter_map(index)
        mode = str(job.get("mode") or "missing")
        index_book_md5 = str(index.get("book_md5") or "").strip().lower()
        current_book_md5 = str(identity.get("book_md5") or "").strip().lower()
        if (mode != "resync" and index_book_md5 and current_book_md5
                and index_book_md5 != current_book_md5):
            raise ApiError(
                409,
                "这个朗读数据目录属于另一本书或旧版本（内容 md5 不一致），"
                "请更换朗读数据目录，或先删除本地数据再重新下载",
            )
        remaining = list(tasks)
        from .pool_download_v2 import execute as download_v2
        def remote_for(task):
            return str(task.get("book_id") or voice_state.get("synth_book_id") or
                       (job.get("synth") or {}).get("book_id") or job.get("remote_book_id") or "")
        def v2_result(task,result):
            voice_state["done"]=as_int(voice_state.get("done"),0)+1
            voice_state["downloaded_chunks"]=as_int(voice_state.get("downloaded_chunks"),0)+as_int(result.get("downloaded_chunks"),0)
            if result.get("skipped"):voice_state["skipped"]=as_int(voice_state.get("skipped"),0)+1
            if task.get("synth"):voice_state["synth_downloaded"]=as_int(voice_state.get("synth_downloaded"),0)+1
            if task in remaining:remaining.remove(task)
            self._refresh_progress(job)
        def v2_error(task,exc):
            voice_state["failed"]=as_int(voice_state.get("failed"),0)+1
            self._job_add_error(job_id,as_int(task.get("index"),-1),str(task.get("title") or ""),str(getattr(exc,"message",exc)))
            if task in remaining:remaining.remove(task)
            self._refresh_progress(job)
        try:
            if download_v2(self,job_id,job,book,base,identity,audio,index,chapter_map,tasks,
                    str(voice_state.get("variant_id") or ""),remote_for,
                    voice_id=str(voice_state.get("voice_id") or ""),voice_name=str(voice_state.get("voice_name") or ""),
                    voice_key=voice_key,mode=mode,on_result=v2_result,on_error=v2_error):
                return
        finally:
            voice_state["tasks"]=remaining
        ahead=DownloadAhead(lambda:self._pool_prefetch_allowed(job_id))
        try:
            for pos,task in enumerate(tasks):
                if not self._job_wait_while_paused(job_id):
                    raise SyncCancelled()
                if book.get("canonical_ref") and getattr(self,"canonical_service",None):
                    live=self.canonical_service.canonical_summary(book["canonical_ref"])
                    if live.get("book_id")!=job.get("pinned_book_id"):raise ApiError(409,"同步期间正文/分句合同已改变")
                chapter_index = as_int(task.get("index"), -1)
                if chapter_index < 0:
                    if task in remaining:
                        remaining.remove(task)
                    continue
                title = str(task.get("title") or "")
                volume_title = str(task.get("volume_title") or "")
                display_title = self._chapter_display_label(
                    chapter_index, title, volume_title
                )
                # 跨版本时不同章节可能来自不同的服务端登记记录：每个任务自带 book_id。
                remote_id = str(
                    task.get("book_id")
                    or voice_state.get("synth_book_id")
                    or (job.get("synth") or {}).get("book_id")
                    or job.get("remote_book_id")
                    or ""
                )
                if not remote_id:
                    voice_state["failed"] = as_int(voice_state.get("failed"), 0) + 1
                    self._job_add_error(
                        job_id, chapter_index, title, "没有找到这一章对应的服务端书籍"
                    )
                    if task in remaining:
                        remaining.remove(task)
                    self._refresh_progress(job)
                    continue
                self._job_update(
                    job_id,
                    message=(
                        f"正在下载「{voice_state.get('voice_name') or voice_state.get('voice_id')}」"
                        f"{display_title}…"
                    ),
                    current={
                        "phase": "download",
                        "voice_id": voice_state.get("voice_id"),
                        "voice_name": voice_state.get("voice_name"),
                        "index": chapter_index,
                        "title": display_title,
                    },
                )
                def queue_next():
                    if pos+1>=len(tasks):return
                    following=tasks[pos+1];ci=as_int(following.get("index"),-1)
                    rid=str(following.get("book_id") or voice_state.get("synth_book_id") or
                            (job.get("synth") or {}).get("book_id") or job.get("remote_book_id") or "")
                    self._queue_pool_chapter(ahead,job_id,base,rid,ci,as_int(following.get("remote_index"),ci),
                        str(following.get("md5") or ""),str(voice_state.get("variant_id") or ""),mode,chapter_map.get(ci))
                try:
                    result = self._sync_one_chapter(
                        job_id, book, base, remote_id, audio, index, chapter_map,
                        chapter_index, title, mode,
                        voice_id=str(voice_state.get("voice_id") or ""),
                        voice_name=str(voice_state.get("voice_name") or ""),
                        voice_key=voice_key,
                        voice=str(voice_state.get("variant_id") or ""),
                        remote_chapter=as_int(task.get("remote_index"), chapter_index),
                        display_title=display_title,expected_chapter_md5=str(task.get("md5") or ""),ahead=ahead,queue_next=queue_next,
                    )
                except SyncCancelled:
                    raise
                except Exception as exc:  # noqa: BLE001
                    if isinstance(exc,ApiError) and exc.extra.get("fatal_pool_transfer"):raise
                    voice_state["failed"] = as_int(voice_state.get("failed"), 0) + 1
                    self._job_add_error(
                        job_id, chapter_index, title, str(getattr(exc, "message", exc))
                    )
                    if task in remaining:
                        remaining.remove(task)
                    self._refresh_progress(job)
                    continue
                voice_state["done"] = as_int(voice_state.get("done"), 0) + 1
                voice_state["downloaded_chunks"] = (
                    as_int(voice_state.get("downloaded_chunks"), 0)
                    + as_int(result.get("downloaded_chunks"), 0)
                )
                if result.get("skipped"):
                    voice_state["skipped"] = as_int(voice_state.get("skipped"), 0) + 1
                if task.get("synth"):
                    voice_state["synth_downloaded"] = (
                        as_int(voice_state.get("synth_downloaded"), 0) + 1
                    )
                if task in remaining:
                    remaining.remove(task)
                self._refresh_progress(job)
        finally:
            close_stats=ahead.close()
            if close_stats:self._record_pool_transfer(job_id,**close_stats)
            voice_state["tasks"] = remaining
        # 记下本次写入的音色目录，刷新页面后阅读器能直接识别
        if voice_state.get("voice_key"):
            index_remote_id = str(
                voice_state.get("synth_book_id")
                or job.get("remote_book_id")
                or ""
            )
            self._save_sync_index(
                audio, index, chapter_map, book, index_remote_id,
                voice_id=str(voice_state.get("voice_id") or ""),
                voice_name=str(voice_state.get("voice_name") or ""),
                voice_key=str(voice_state.get("voice_key") or ""),
                variant_id=str(voice_state.get("variant_id") or ""),
                book_md5=str(identity.get("book_md5") or ""),
                file_md5=str(identity.get("file_md5") or ""),
                text_md5=str(identity.get("text_md5") or ""),
            )

    # ---- 朗读服务 -------------------------------------------------------

    @staticmethod
    def _service_public(service: dict) -> dict:
        return {
            "id": str(service.get("id") or ""),
            "name": str(service.get("name") or service.get("url") or "朗读服务"),
            "url": str(service.get("url") or ""),
            "note": str(service.get("note") or ""),
            "is_default": bool(service.get("is_default")),
            "created_at": service.get("created_at"),
            "updated_at": service.get("updated_at"),
            "last_used_at": service.get("last_used_at"),
            "last_probe_at": service.get("last_probe_at"),
            "last_probe_ok": service.get("last_probe_ok"),
            "last_probe_status": service.get("last_probe_status"),
        }

    def list_services(self) -> list[dict]:
        with self.lock:
            doc = read_json_file(self.services_file, self._seed_services())
            services = [self._service_public(s) for s in doc.get("services", []) if isinstance(s, dict)]
            services.sort(key=lambda s: (not bool(s.get("is_default")), str(s.get("created_at") or "")))
            return services

    def add_service(self, payload: dict) -> dict:
        url = normalize_service_url(payload.get("url"))
        name = clean_text(payload.get("name"), 200) or url
        note = clean_text(payload.get("note"), 1000)
        want_default = bool(payload.get("is_default"))
        with self.lock:
            doc = read_json_file(self.services_file, {"version": 1, "services": []})
            services = doc.setdefault("services", [])
            for existing in services:
                if isinstance(existing, dict) and normalize_service_url(existing.get("url")) == url:
                    raise ApiError(409, f"这个服务地址已经存在：{existing.get('name')}", {
                        "service": self._service_public(existing)
                    })
            if not services:
                want_default = True
            if want_default:
                for service in services:
                    service["is_default"] = False
            created = now_iso()
            entry = {
                "id": new_id("svc"),
                "name": name,
                "url": url,
                "note": note,
                "is_default": want_default,
                "created_at": created,
                "updated_at": created,
                "last_used_at": None,
                "last_probe_at": None,
                "last_probe_ok": None,
            }
            services.append(entry)
            doc["version"] = doc.get("version") or 1
            write_json_file(self.services_file, doc)
            return {"service": self._service_public(entry)}

    def update_service(self, service_id: str, payload: dict) -> dict:
        with self.lock:
            doc = read_json_file(self.services_file, {"version": 1, "services": []})
            services = doc.setdefault("services", [])
            target = None
            for service in services:
                if isinstance(service, dict) and str(service.get("id")) == str(service_id):
                    target = service
                    break
            if target is None:
                raise ApiError(404, "没有这个朗读服务")
            if "url" in payload:
                url = normalize_service_url(payload.get("url"))
                for other in services:
                    if other is target or not isinstance(other, dict):
                        continue
                    if normalize_service_url(other.get("url")) == url:
                        raise ApiError(409, f"这个地址已被「{other.get('name')}」使用")
                target["url"] = url
            if "name" in payload:
                target["name"] = clean_text(payload.get("name"), 200) or target.get("url")
            if "note" in payload:
                target["note"] = clean_text(payload.get("note"), 1000)
            if "is_default" in payload:
                is_default = bool(payload.get("is_default"))
                if is_default:
                    for service in services:
                        service["is_default"] = service is target
                else:
                    target["is_default"] = False
            target["updated_at"] = now_iso()
            write_json_file(self.services_file, doc)
            return {"service": self._service_public(target)}

    def delete_service(self, service_id: str) -> dict:
        with self.lock:
            doc = read_json_file(self.services_file, {"version": 1, "services": []})
            services = doc.get("services") or []
            target = next((s for s in services if isinstance(s, dict) and str(s.get("id")) == str(service_id)), None)
            if target is None:
                raise ApiError(404, "没有这个朗读服务")
            was_default = bool(target.get("is_default"))
            doc["services"] = [s for s in services if s is not target]
            if was_default and doc["services"]:
                doc["services"][0]["is_default"] = True
            write_json_file(self.services_file, doc)
            return {"ok": True, "deleted": service_id}

    def touch_service(self, payload: dict) -> dict:
        url = normalize_service_url(payload.get("url"))
        name = clean_text(payload.get("name"), 200)
        set_default = bool(payload.get("set_default"))
        with self.lock:
            doc = read_json_file(self.services_file, {"version": 1, "services": []})
            services = doc.setdefault("services", [])
            target = None
            for service in services:
                if isinstance(service, dict) and normalize_service_url(service.get("url")) == url:
                    target = service
                    break
            created = False
            if target is None:
                has_default = any(bool(s.get("is_default")) for s in services if isinstance(s, dict))
                entry = {
                    "id": new_id("svc"),
                    "name": name or url,
                    "url": url,
                    "note": "阅读器自动添加",
                    "is_default": bool(set_default or not has_default),
                    "created_at": now_iso(),
                    "updated_at": now_iso(),
                    "last_used_at": now_iso(),
                    "last_probe_at": None,
                    "last_probe_ok": None,
                }
                services.append(entry)
                target = entry
                created = True
            else:
                target["last_used_at"] = now_iso()
                if name:
                    target["name"] = name
            if set_default:
                for service in services:
                    service["is_default"] = service is target
            write_json_file(self.services_file, doc)
            return {"service": self._service_public(target), "created": created}

    def probe_service(self, service_id: str) -> dict:
        with self.lock:
            doc = read_json_file(self.services_file, {"version": 1, "services": []})
            service = next((s for s in doc.get("services", []) if isinstance(s, dict) and str(s.get("id")) == str(service_id)), None)
            if service is None:
                raise ApiError(404, "没有这个朗读服务")
            url = str(service.get("url") or "").rstrip("/")
        probe_url = url + "/healthz"
        started = time.monotonic()
        result = {
            "url": url,
            "probe_url": probe_url,
            "ok": False,
            "reachable": False,
            "status": None,
            "latency_ms": None,
            "body": "",
            "error": "",
        }
        try:
            req = Request(probe_url, headers={"User-Agent": f"{APP_ID}/{APP_VERSION}", "Accept": "application/json"})
            with direct_urlopen(req, timeout=4) as resp:
                result["status"] = int(getattr(resp, "status", 200))
                result["reachable"] = True
                result["ok"] = 200 <= result["status"] < 300
                try:
                    result["body"] = resp.read(4096).decode("utf-8", "replace")
                except Exception:
                    pass
        except HTTPError as exc:
            result["status"] = int(exc.code)
            result["reachable"] = True
            result["ok"] = False
            result["error"] = f"HTTP {exc.code}"
            try:
                result["body"] = exc.read(2048).decode("utf-8", "replace")
            except Exception:
                pass
        except (URLError, TimeoutError, OSError) as exc:
            result["error"] = str(getattr(exc, "reason", exc))
        result["latency_ms"] = int((time.monotonic() - started) * 1000)
        with self.lock:
            doc = read_json_file(self.services_file, {"version": 1, "services": []})
            for service in doc.get("services", []):
                if isinstance(service, dict) and str(service.get("id")) == str(service_id):
                    service["last_probe_at"] = now_iso()
                    service["last_probe_ok"] = bool(result["ok"])
                    service["last_probe_status"] = result["status"]
                    write_json_file(self.services_file, doc)
                    break
        return result

    # ---- 阅读进度 -------------------------------------------------------

    def set_progress(self, payload: dict) -> dict:
        key = clean_text(payload.get("key"), 500)
        book_id = clean_text(payload.get("book_id"), 120)
        if book_id.startswith("lib:"):
            book_id = book_id[4:]
        if not key and book_id:
            key = f"lib:{book_id}"
        if not key:
            raise ApiError(400, "缺少进度 key")
        try:
            chapter = int(payload.get("chapter") or 0)
        except (TypeError, ValueError):
            chapter = 0
        chapter = max(0, min(chapter, 10_000_000))
        try:
            frac = float(payload.get("frac") or 0)
        except (TypeError, ValueError):
            frac = 0.0
        frac = max(0.0, min(frac, 1.0))
        book_name = clean_text(payload.get("book_name"), 300)
        now = now_iso()
        with self.lock:
            doc = read_json_file(self.progress_file, {"version": 1, "items": {}})
            items = doc.setdefault("items", {})
            old = items.get(key)
            if isinstance(old, dict):
                if (int(old.get("chapter") or 0) == chapter
                        and abs(float(old.get("frac") or 0) - frac) < 0.002
                        and time.time() - iso_ts(old.get("updated_at")) < 1.5):
                    return {"ok": True, "item": old, "skipped": True}
            item = {
                "key": key,
                "book_id": book_id or None,
                "book_name": book_name or None,
                "chapter": chapter,
                "frac": round(frac, 4),
                "updated_at": now,
            }
            items[key] = item
            if len(items) > 3000:
                ordered = sorted(
                    items.items(),
                    key=lambda kv: iso_ts(kv[1].get("updated_at")) if isinstance(kv[1], dict) else 0,
                    reverse=True,
                )[:3000]
                doc["items"] = dict(ordered)
            doc["version"] = doc.get("version") or 1
            write_json_file(self.progress_file, doc, backup=False)
            if book_id:
                self._maybe_touch_book(book_id)
        return {"ok": True, "item": item}

    def _maybe_touch_book(self, book_id: str) -> None:
        doc = read_json_file(self.books_file, {"version": 1, "books": []})
        for book in doc.get("books", []):
            if isinstance(book, dict) and str(book.get("id")) == str(book_id):
                if time.time() - iso_ts(book.get("last_opened_at")) > 60:
                    book["last_opened_at"] = now_iso()
                    write_json_file(self.books_file, doc)
                return

    def list_progress(self) -> dict:
        # Writers fsync a complete temporary JSON and atomically replace the
        # original. GET sees either complete generation without waiting on
        # canonical/import/remote work holding the shared state lock.
        try:
            with self.progress_file.open("r", encoding="utf-8") as fh:
                doc = json.load(fh)
        except FileNotFoundError:
            return {"items": {}}
        except (OSError,ValueError) as exc:
            raise ApiError(503,"阅读进度暂时无法读取，请稍后重试。") from exc
        if not isinstance(doc,dict) or not isinstance(doc.get("items"),dict):
            raise ApiError(503,"阅读进度文件格式无法读取，已保留原文件。")
        return {"items":doc["items"]}

    def delete_progress(self, key: str) -> dict:
        with self.lock:
            doc = read_json_file(self.progress_file, {"version": 1, "items": {}})
            items = doc.get("items")
            if isinstance(items, dict):
                items.pop(key, None)
                write_json_file(self.progress_file, doc, backup=False)
            return {"ok": True, "deleted": key}

    # ---- 书签 -----------------------------------------------------------
    #
    # 书签以前只存在浏览器 localStorage 里：清站点数据、换浏览器 / 设备、
    # 或者某一页拿着旧快照写回，都会把历史书签悄悄覆盖掉。现在书签也写入
    # 服务端 bookmarks.json，并且所有写入都是“按 id 合并”，绝不整表覆盖。

    @staticmethod
    def _bookmark_entry(raw) -> dict | None:
        if not isinstance(raw, dict):
            return None
        rec = dict(raw)
        rid = clean_text(raw.get("id"), 200)
        if not rid:
            seed = "|".join(str(raw.get(k, "")) for k in ("chapter", "sentence", "text"))
            rid = "bm_legacy_" + hashlib.sha1(seed.encode("utf-8")).hexdigest()[:12]
        rec["id"] = rid
        text = raw.get("text")
        rec["text"] = "" if text is None else str(text)
        if "chapterTitle" not in raw:
            rec["chapterTitle"] = str(raw.get("title") or "")
        for field in ("chapter", "sentence"):
            if field in raw:
                try:
                    rec[field] = int(raw.get(field))
                except (TypeError, ValueError):
                    pass
        return rec

    @classmethod
    def _merge_bookmark_lists(cls, *lists) -> list[dict]:
        """按 id 合并多份书签；同一条只取更新时间较新的版本。"""
        by_id: dict[str, dict] = {}
        for items in lists:
            if not isinstance(items, list):
                continue
            for raw in items:
                rec = cls._bookmark_entry(raw)
                if rec is None:
                    continue
                old = by_id.get(rec["id"])
                if old is None:
                    by_id[rec["id"]] = rec
                    continue
                newer, older = (rec, old)
                if iso_ts(rec.get("createdAt")) < iso_ts(old.get("createdAt")):
                    newer, older = old, rec
                merged = dict(older)
                merged.update(newer)
                by_id[rec["id"]] = merged
        return sorted(by_id.values(), key=lambda b: str(b.get("createdAt") or ""))

    @staticmethod
    def _bookmark_key(payload) -> tuple[str, str]:
        payload = payload if isinstance(payload, dict) else {}
        key = clean_text(payload.get("key"), 500)
        book_id = clean_text(payload.get("book_id"), 120)
        if book_id.startswith("lib:"):
            book_id = book_id[4:]
        if not key and book_id:
            key = f"lib:{book_id}"
        if not key:
            raise ApiError(400, "缺少书签 key")
        return key, book_id

    def _read_bookmark_store(self) -> dict:
        # Never mistake an unreadable existing store for an empty library and
        # overwrite it on the next sync. Missing files are the only empty case.
        try:
            with self.bookmarks_file.open("r", encoding="utf-8") as fh:
                doc = json.load(fh)
        except FileNotFoundError:
            return {"version": 1, "items": {}}
        except (OSError, ValueError) as exc:
            raise ApiError(503, "书签文件暂时无法读取，已保留原文件，请稍后重试。") from exc
        if not isinstance(doc, dict) or not isinstance(doc.get("items"), dict):
            raise ApiError(503, "书签文件格式无法读取，已保留原文件。")
        return doc

    def list_bookmarks(self, key: str = "") -> dict:
        # A complete immutable snapshot via os.replace; readers must not queue
        # behind a long-running remote request. All merge/delete writes remain locked.
        doc = self._read_bookmark_store()
        items = doc["items"]
        key = clean_text(key, 500)
        if key:
            raw = items.get(key)
            bookmarks = raw if isinstance(raw, list) else []
            return {"key": key, "bookmarks": bookmarks, "items": {key: bookmarks}}
        return {"items": items}

    def merge_bookmarks(self, payload) -> dict:
        if isinstance(payload, list):
            payload = {"bookmarks": payload}
        if not isinstance(payload, dict):
            raise ApiError(400, "书签数据必须是对象或数组")
        key, book_id = self._bookmark_key(payload)
        incoming = payload.get("bookmarks")
        if not isinstance(incoming, list):
            one = payload.get("bookmark")
            incoming = [one] if isinstance(one, dict) else []
        with self.lock:
            doc = self._read_bookmark_store()
            items = doc.get("items")
            if not isinstance(items, dict):
                items = {}
                doc["items"] = items
            old = items.get(key)
            merged = self._merge_bookmark_lists(old, incoming)
            items[key] = merged
            doc["version"] = doc.get("version") or 1
            write_json_file(self.bookmarks_file, doc, backup=False)
            return {
                "ok": True,
                "key": key,
                "book_id": book_id or None,
                "bookmarks": merged,
                "items": {key: merged},
            }

    def delete_bookmark(self, key: str, bookmark_id: str) -> dict:
        key = clean_text(key, 500)
        bookmark_id = clean_text(bookmark_id, 200)
        if not key or not bookmark_id:
            raise ApiError(400, "缺少书签 key 或 id")
        with self.lock:
            doc = self._read_bookmark_store()
            items = doc.get("items")
            if not isinstance(items, dict):
                items = {}
                doc["items"] = items
            old = items.get(key)
            old_list = old if isinstance(old, list) else []
            remaining = [
                b for b in old_list
                if not (isinstance(b, dict) and str(b.get("id")) == bookmark_id)
            ]
            deleted = len(remaining) != len(old_list)
            if deleted:
                items[key] = remaining
                doc["version"] = doc.get("version") or 1
                write_json_file(self.bookmarks_file, doc, backup=False)
            return {
                "ok": True,
                "deleted": bookmark_id,
                "key": key,
                "removed": deleted,
                "bookmarks": remaining,
                "items": {key: remaining},
            }

    # ---- 设置 -----------------------------------------------------------

    def update_settings(self, payload: dict) -> dict:
        with self.lock:
            doc = read_json_file(self.settings_file, self._seed_settings())
            for key in ("default_book_dir", "default_audio_dir"):
                if key in payload:
                    value = clean_text(payload.get(key), 200).strip("/")
                    if value:
                        doc[key] = value
            if "reader" in payload and isinstance(payload.get("reader"), dict):
                doc["reader"] = normalize_reader_settings(payload["reader"])
            doc["updated_at"] = now_iso()
            write_json_file(self.settings_file, doc)
            return doc

    # ---- 扫描目录 -------------------------------------------------------

    def scan_dir(self, raw_dir: str) -> dict:
        base = self.resolve_user_path(raw_dir)
        if not base or not base.is_dir():
            raise ApiError(400, "目录不存在或不是文件夹")
        existing = set()
        with self.lock:
            doc = read_json_file(self.books_file, {"version": 1, "books": []})
            for book in doc.get("books", []):
                if isinstance(book, dict):
                    p = self.resolve_user_path(book.get("book_path"))
                    if p:
                        existing.add(str(p))

        text_files: list[Path] = []
        readaloud_dirs: list[Path] = []
        skipped_dirs = {".git", ".svn", "node_modules", "__pycache__", ".Trash", "Library"}
        try:
            for root, dirs, files in os.walk(base):
                root_path = Path(root)
                rel = root_path.relative_to(base)
                depth = 0 if str(rel) == "." else len(rel.parts)
                keep = []
                for d in dirs:
                    if d in skipped_dirs or d.startswith("."):
                        continue
                    if d.lower().endswith(".readaloud"):
                        readaloud_dirs.append(root_path / d)
                        continue
                    if depth < 3:
                        keep.append(d)
                dirs[:] = keep
                for name in files:
                    suffix = Path(name).suffix.lower()
                    if suffix in TEXT_EXTENSIONS and not name.startswith("."):
                        text_files.append(root_path / name)
                        if len(text_files) >= 500:
                            break
                if len(text_files) >= 500:
                    break
        except OSError as exc:
            raise ApiError(500, f"扫描目录失败：{exc}") from exc

        audio_set = {str(p.resolve()): p for p in readaloud_dirs}
        candidates = []
        seen = set()
        for book_path in sorted(text_files):
            book_abs = book_path.resolve()
            if str(book_abs) in existing or str(book_abs) in seen:
                continue
            seen.add(str(book_abs))
            stem = book_abs.stem
            sibling = book_abs.parent / f"{stem}.readaloud"
            audio_abs = sibling if sibling.is_dir() else None
            if audio_abs is None and str(sibling) in audio_set:
                audio_abs = audio_set[str(sibling)]
            audio_auto = audio_abs is None
            if audio_abs is not None:
                audio_raw = self.store_path(audio_abs)
            else:
                audio_raw = self.default_audio_dir(stem)
                audio_abs = self.resolve_user_path(audio_raw)
            try:
                size = book_abs.stat().st_size
            except OSError:
                size = None
            candidates.append({
                "name": stem,
                "book_path": self.store_path(book_abs),
                "book_path_abs": str(book_abs),
                "audio_dir": audio_raw,
                "audio_dir_abs": str(audio_abs) if audio_abs else "",
                "audio_auto": audio_auto,
                "book_exists": book_abs.is_file(),
                "audio_exists": bool(audio_abs and audio_abs.is_dir()),
                "audio_has_data": bool(audio_abs and (audio_abs / "index.json").is_file()),
                "size": size,
            })
            if len(candidates) >= 300:
                break
        return {"dir": str(base), "candidates": candidates, "scanned": len(text_files)}

    def import_candidates(self, items: list) -> dict:
        added, skipped, errors = [], [], []
        for item in (items or [])[:300]:
            if not isinstance(item, dict):
                continue
            try:
                audio_dir = item.get("audio_dir") or item.get("audio_dir_abs")
                if item.get("audio_auto"):
                    # 扫描时没有同名 .readaloud 目录：交给 add_book 生成不冲突的默认目录。
                    audio_dir = ""
                result = self.add_book({
                    "name": item.get("name"),
                    "book_path": item.get("book_path") or item.get("book_path_abs"),
                    "audio_dir": audio_dir,
                })
                added.append(result["book"])
            except ApiError as exc:
                if exc.status == 409:
                    skipped.append({"path": item.get("book_path"), "reason": exc.message})
                else:
                    errors.append({"path": item.get("book_path"), "error": exc.message})
            except Exception as exc:  # noqa: BLE001 - 单条失败不应中断批量导入
                errors.append({"path": item.get("book_path"), "error": str(exc)})
        return {"ok": True, "added": added, "skipped": skipped, "errors": errors}

    # ---- 打开文件夹 -----------------------------------------------------

    @staticmethod
    def _launch(cmd: list[str]) -> None:
        if not shutil.which(cmd[0]):
            raise ApiError(500, f"系统里找不到命令：{cmd[0]}")
        kwargs = {"stdout": subprocess.DEVNULL, "stderr": subprocess.DEVNULL}
        if os.name == "posix":
            kwargs["start_new_session"] = True
        try:
            subprocess.Popen(cmd, **kwargs)
        except OSError as exc:
            raise ApiError(500, f"无法打开：{exc}") from exc

    def open_path(self, path: Path, reveal: bool = False) -> None:
        path = Path(path)
        system = platform.system()
        if system == "Darwin":
            cmd = ["open", "-R", str(path)] if (reveal and path.is_file()) else ["open", str(path)]
        elif system == "Windows":
            if reveal and path.is_file():
                cmd = ["explorer", "/select,", str(path)]
            else:
                os.startfile(str(path))  # type: ignore[attr-defined]
                return
        else:
            cmd = ["xdg-open", str(path)]
        self._launch(cmd)

    def open_book_target(self, book_id: str, target: str) -> dict:
        book = self.get_book_raw(book_id)
        target = str(target or "book")
        if target == "book" and self.content_storage(book) == "sqlite":
            folder = Path(tempfile.mkdtemp(prefix="reader-current-export-"))
            path = folder / (safe_filename(str(book.get("name") or "book")) + ".txt")
            path.write_bytes(self.book_bytes(book))
            self.open_path(path, reveal=True)
            return {"ok": True, "path": str(path), "target": "book", "temporary_export": True}
        if target in ("bookdir", "book_dir") and self.content_storage(book) == "sqlite":
            self.open_path(self.dir)
            return {"ok": True, "path": str(self.dir), "target": "bookdir", "content_storage": "sqlite"}
        if target == "book":
            path = self.resolve_user_path(book.get("book_path"))
            if not path or not path.is_file():
                raise ApiError(404, "电子书文件不存在")
            self.open_path(path, reveal=True)
            return {"ok": True, "path": str(path), "target": "book"}
        if target in ("bookdir", "book_dir"):
            path = self.resolve_user_path(book.get("book_path"))
            if not path or not path.parent.is_dir():
                raise ApiError(404, "电子书所在目录不存在")
            self.open_path(path.parent)
            return {"ok": True, "path": str(path.parent), "target": "bookdir"}
        if target in ("audio", "audio_dir", "audiodir"):
            path = self.resolve_audio(book)
            if not path:
                raise ApiError(400, "没有登记朗读数据目录")
            created = False
            if not path.exists():
                try:
                    path.mkdir(parents=True, exist_ok=True)
                    created = True
                except OSError as exc:
                    raise ApiError(500, f"创建朗读数据目录失败：{exc}") from exc
            if not path.is_dir():
                raise ApiError(400, "登记的朗读数据路径不是文件夹")
            self.open_path(path)
            return {"ok": True, "path": str(path), "target": "audio", "created": created}
        raise ApiError(400, "target 只能是 book / bookdir / audio")

    # ---- 导出 / 导入 ----------------------------------------------------

    def build_export(self, full: bool = False) -> tuple[Path, str]:
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        name = f"ebook-library-{stamp}{'-full' if full else ''}.zip"
        fd, tmp_name = tempfile.mkstemp(prefix=".export-", suffix=".zip", dir=str(self.backups_dir))
        os.close(fd)
        tmp_path = Path(tmp_name)
        try:
            with zipfile.ZipFile(tmp_path, "w", zipfile.ZIP_DEFLATED, compresslevel=1) as zf:
                manifest = {
                    "app": APP_ID,
                    "version": APP_VERSION,
                    "exported_at": now_iso(),
                    "full": bool(full),
                    "data_dir": str(self.dir),
                }
                zf.writestr("export.json", json.dumps(manifest, ensure_ascii=False, indent=2))
                zf.writestr(
                    "README.txt",
                    "ebook-library 导出包\n\n"
                    "导入方法：在书库管理页点「导入」，选择这个 ZIP。\n"
                    "元数据包只含 library.json / services.json / progress.json / bookmarks.json / settings.json；\n"
                    "完整包还包含 books/ 与 readaloud/ 里的文件。\n",
                )
                for path in (self.books_file, self.services_file, self.progress_file,
                             self.bookmarks_file, self.settings_file):
                    if path.is_file():
                        zf.write(path, path.name)
                if full:
                    for sub in ("books", "readaloud"):
                        base = self.dir / sub
                        if not base.is_dir():
                            continue
                        for root, dirs, files in os.walk(base, followlinks=False):
                            dirs[:] = [d for d in dirs if d not in (".git", "__pycache__")]
                            for filename in files:
                                if filename.endswith((".tmp", ".bak")):
                                    continue
                                file_path = Path(root) / filename
                                if not file_path.is_file():
                                    continue
                                arc = file_path.relative_to(self.dir).as_posix()
                                try:
                                    zf.write(file_path, arc)
                                except OSError as exc:
                                    LOG.warning("导出时跳过 %s：%s", file_path, exc)
        except Exception:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass
            raise
        return tmp_path, name

    @staticmethod
    def _safe_extract(zf: zipfile.ZipFile, target: Path) -> tuple[int, int]:
        target = target.resolve()
        total = 0
        count = 0
        for info in zf.infolist():
            name = str(info.filename or "").replace("\\", "/")
            if not name or name.endswith("/"):
                continue
            count += 1
            if count > MAX_IMPORT_FILES:
                raise ApiError(400, "ZIP 里文件太多")
            total += int(info.file_size or 0)
            if total > MAX_IMPORT_TOTAL:
                raise ApiError(400, "ZIP 解压后体积超过限制")
            pure = Path(name)
            if (pure.is_absolute() or re.match(r"^[A-Za-z]:", name)
                    or any(part in ("..", "") for part in pure.parts)):
                raise ApiError(400, f"ZIP 包含不安全的路径：{name}")
            dest = (target / pure).resolve()
            if not is_within(dest, target):
                raise ApiError(400, f"ZIP 包含不安全的路径：{name}")
            dest.parent.mkdir(parents=True, exist_ok=True)
            with zf.open(info, "r") as src, open(dest, "wb") as out:
                shutil.copyfileobj(src, out, length=1024 * 1024)
        return count, total

    def _find_import_root(self, base: Path) -> Path | None:
        if (base / "library.json").is_file():
            return base
        for candidate in sorted(base.rglob("library.json")):
            parent = candidate.parent
            if len(parent.relative_to(base).parts) <= 2:
                return parent
        return None

    @staticmethod
    def _normalize_imported_book(raw: dict, used_ids: set[str]) -> dict | None:
        if not isinstance(raw, dict):
            return None
        book_path = clean_text(raw.get("book_path"), 2000)
        if not book_path:
            return None
        bid = clean_text(raw.get("id"), 120)
        if not bid or bid in used_ids:
            bid = new_id("bk")
        used_ids.add(bid)
        name = clean_text(raw.get("name"), 300) or Path(book_path).stem
        audio_dir = clean_text(raw.get("audio_dir"), 2000)
        created = raw.get("created_at") or now_iso()
        return {
            "id": bid,
            "name": name,
            "book_path": book_path,
            "audio_dir": audio_dir,
            "note": clean_text(raw.get("note"), 2000),
            "created_at": created,
            "updated_at": raw.get("updated_at") or created,
            "last_opened_at": raw.get("last_opened_at"),
        }

    @staticmethod
    def _normalize_imported_service(raw: dict, used_ids: set[str]) -> dict | None:
        if not isinstance(raw, dict):
            return None
        try:
            url = normalize_service_url(raw.get("url"))
        except ApiError:
            return None
        sid = clean_text(raw.get("id"), 120)
        if not sid or sid in used_ids:
            sid = new_id("svc")
        used_ids.add(sid)
        created = raw.get("created_at") or now_iso()
        return {
            "id": sid,
            "name": clean_text(raw.get("name"), 200) or url,
            "url": url,
            "note": clean_text(raw.get("note"), 1000),
            "is_default": bool(raw.get("is_default")),
            "created_at": created,
            "updated_at": raw.get("updated_at") or created,
            "last_used_at": raw.get("last_used_at"),
            "last_probe_at": raw.get("last_probe_at"),
            "last_probe_ok": raw.get("last_probe_ok"),
            "last_probe_status": raw.get("last_probe_status"),
        }

    def _copy_import_tree(self, src: Path, dst: Path, overwrite: bool) -> int:
        if not src.is_dir():
            return 0
        copied = 0
        for root, dirs, files in os.walk(src, followlinks=False):
            dirs[:] = [d for d in dirs if d not in (".git", "__pycache__")]
            for filename in files:
                if filename.endswith((".tmp", ".bak")):
                    continue
                src_file = Path(root) / filename
                if not src_file.is_file():
                    continue
                rel = src_file.relative_to(src)
                dest = dst / rel
                if dest.exists() and not overwrite:
                    continue
                try:
                    dest.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(src_file, dest)
                    copied += 1
                except OSError as exc:
                    LOG.warning("导入文件失败 %s：%s", src_file, exc)
        return copied

    def import_zip(self, zip_path: Path, mode: str = "merge") -> dict:
        mode = "replace" if str(mode).lower() == "replace" else "merge"
        try:
            zf = zipfile.ZipFile(zip_path)
        except (zipfile.BadZipFile, OSError) as exc:
            raise ApiError(400, f"不是有效的 ZIP：{exc}") from exc
        extract_dir = Path(tempfile.mkdtemp(prefix=".import-", ))
        try:
            with zf:
                self._safe_extract(zf, extract_dir)
            from . import portable
            root = self._find_import_root(extract_dir)
            if root is None and list(extract_dir.glob("*.txt")):
                return portable.import_texts(self, extract_dir)
            if root is None:
                raise ApiError(400, "ZIP 里没有 library.json，不像是 ebook-library 的导出包")

            imported_books_doc = read_json_file(root / "library.json", {})
            imported_services_doc = read_json_file(root / "services.json", {})
            imported_progress_doc = read_json_file(root / "progress.json", {})
            imported_bookmarks_doc = read_json_file(root / "bookmarks.json", {})
            imported_settings_doc = read_json_file(root / "settings.json", {})

            files_root = root
            portable_package = imported_books_doc.get("version") == 2
            if portable_package:
                files_root, rows, mapping = portable.prepare(self, root, imported_books_doc, mode)
                imported_books_doc["books"] = rows
                imported_progress_doc["items"] = portable.remap_items(imported_progress_doc, mapping)
                imported_bookmarks_doc["items"] = portable.remap_items(imported_bookmarks_doc, mapping)
            imported_books = []
            used_book_ids: set[str] = set()
            for raw in (imported_books_doc.get("books") or []):
                book = self._normalize_imported_book(raw, used_book_ids)
                if book:
                    imported_books.append(raw if portable_package else book)
            if not imported_books:
                raise ApiError(400, "导入包里没有可用的书籍记录")

            imported_services = []
            used_service_ids: set[str] = set()
            for raw in (imported_services_doc.get("services") or []):
                service = self._normalize_imported_service(raw, used_service_ids)
                if service:
                    imported_services.append(service)
            imported_progress = imported_progress_doc.get("items")
            if not isinstance(imported_progress, dict):
                imported_progress = {}
            imported_bookmarks = imported_bookmarks_doc.get("items")
            if not isinstance(imported_bookmarks, dict):
                imported_bookmarks = {}
            imported_settings = imported_settings_doc if isinstance(imported_settings_doc, dict) else {}

            stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
            backup_dir = self.backups_dir / f"import-{stamp}-{uuid.uuid4().hex[:8]}"
            backup_dir.mkdir(parents=True, exist_ok=True)
            for path in (self.books_file, self.services_file, self.progress_file,
                         self.bookmarks_file, self.settings_file):
                if path.is_file():
                    shutil.copy2(path, backup_dir / path.name)

            with self.lock:
                current_books_doc = read_json_file(self.books_file, {"version": 1, "books": []})
                current_services_doc = read_json_file(self.services_file, {"version": 1, "services": []})
                current_progress_doc = read_json_file(self.progress_file, {"version": 1, "items": {}})
                current_bookmarks_doc = read_json_file(self.bookmarks_file, {"version": 1, "items": {}})
                current_settings_doc = read_json_file(self.settings_file, self._seed_settings())

                added_books = 0
                skipped_books = 0
                if mode == "replace":
                    # 只在导入包确实带了对应文件时才替换；避免只导入部分 JSON 时清空其它数据
                    if imported_books_doc.get("books") is not None:
                        current_books_doc["books"] = imported_books
                        added_books = len(imported_books)
                    if imported_services_doc.get("services") is not None:
                        if not any(s.get("is_default") for s in imported_services) and imported_services:
                            imported_services[0]["is_default"] = True
                        current_services_doc["services"] = imported_services
                    if imported_progress_doc.get("items") is not None:
                        current_progress_doc["items"] = imported_progress
                    if isinstance(current_bookmarks_doc.get("items"), dict):
                        merged_bookmarks = dict(current_bookmarks_doc["items"])
                        for key, items in imported_bookmarks.items():
                            if not isinstance(items, list):
                                continue
                            merged_bookmarks[key] = self._merge_bookmark_lists(
                                merged_bookmarks.get(key), items
                            )
                        current_bookmarks_doc["items"] = merged_bookmarks
                    if imported_settings:
                        merged = dict(current_settings_doc)
                        merged.update(imported_settings)
                        current_settings_doc = merged
                else:
                    existing_paths = {
                        str(self.resolve_user_path(b.get("book_path")))
                        for b in current_books_doc.get("books", []) if isinstance(b, dict)
                    }
                    existing_book_ids = {
                        str(b.get("id")) for b in current_books_doc.get("books", []) if isinstance(b, dict)
                    }
                    for book in imported_books:
                        key = str(self.resolve_user_path(book.get("book_path")))
                        if key in existing_paths:
                            skipped_books += 1
                            continue
                        if book["id"] in existing_book_ids:
                            book["id"] = new_id("bk")
                        current_books_doc.setdefault("books", []).append(book)
                        existing_paths.add(key)
                        existing_book_ids.add(book["id"])
                        added_books += 1

                    existing_urls = {
                        normalize_service_url(s.get("url"))
                        for s in current_services_doc.get("services", []) if isinstance(s, dict)
                    }
                    for service in imported_services:
                        if service["url"] in existing_urls:
                            continue
                        if service["id"] in used_service_ids and any(
                            s.get("id") == service["id"] for s in current_services_doc.get("services", [])
                        ):
                            service["id"] = new_id("svc")
                        if not any(s.get("is_default") for s in current_services_doc.get("services", [])):
                            service["is_default"] = True
                        current_services_doc.setdefault("services", []).append(service)
                        existing_urls.add(service["url"])

                    current_items = current_progress_doc.setdefault("items", {})
                    for key, item in imported_progress.items():
                        if not isinstance(item, dict):
                            continue
                        old = current_items.get(key)
                        if not isinstance(old, dict) or iso_ts(item.get("updated_at")) > iso_ts(old.get("updated_at")):
                            current_items[key] = item

                    current_bookmark_items = current_bookmarks_doc.setdefault("items", {})
                    for key, items in imported_bookmarks.items():
                        if not isinstance(items, list):
                            continue
                        current_bookmark_items[key] = self._merge_bookmark_lists(
                            current_bookmark_items.get(key), items
                        )

                    if imported_settings:
                        for key in ("default_book_dir", "default_audio_dir"):
                            if imported_settings.get(key) and not current_settings_doc.get(key):
                                current_settings_doc[key] = imported_settings[key]

                if not any(s.get("is_default") for s in current_services_doc.get("services", [])) and current_services_doc.get("services"):
                    current_services_doc["services"][0]["is_default"] = True

                files_copied = 0
                database_books = self._import_book_files(files_root, current_books_doc["books"])
                if isinstance(database_books,dict):
                    # Portable archive IDs are only transfer aliases. Remap all
                    # progress/bookmark references to the current authority ID.
                    for old,new in database_books.items():
                        if old==new:continue
                        a,b="lib:"+old,"lib:"+new
                        items=current_progress_doc.setdefault("items",{})
                        src=items.pop(a,None);dst=items.get(b)
                        if isinstance(src,dict) and (not isinstance(dst,dict) or iso_ts(src.get("updated_at"))>iso_ts(dst.get("updated_at"))):
                            items[b]=dict(src,key=b,book_id=new)
                        items=current_bookmarks_doc.setdefault("items",{})
                        src=items.pop(a,None)
                        if isinstance(src,list):items[b]=self._merge_bookmark_lists(items.get(b),src)
                    if portable_package:
                        mapping={old:database_books.get(new,new) for old,new in mapping.items()}
                    current_books_doc["book_order"]=[database_books.get(k,k) for k in current_books_doc.get("book_order",[])]
                for sub in (("readaloud",) if database_books is True or isinstance(database_books,dict) else ("books", "readaloud")):
                    files_copied += self._copy_import_tree(files_root / sub, self.dir / sub,
                                                           mode == "replace" and not portable_package)
                if portable_package:
                    portable.restore_speech(self,root,mapping)
                    order = [] if mode == "replace" else current_books_doc.get("book_order", [])
                    current_books_doc["book_order"] = list(dict.fromkeys([*order,*mapping.values()]))
                write_json_file(self.books_file, current_books_doc)
                write_json_file(self.services_file, current_services_doc)
                write_json_file(self.progress_file, current_progress_doc, backup=False)
                write_json_file(self.bookmarks_file, current_bookmarks_doc, backup=False)
                write_json_file(self.settings_file, current_settings_doc)


            return {
                "ok": True,
                "mode": mode,
                "books_added": added_books,
                "books_skipped": skipped_books,
                "services_imported": len(imported_services),
                "progress_imported": len(imported_progress),
                "files_copied": files_copied,
                "backup_dir": str(backup_dir),
            }
        finally:
            shutil.rmtree(extract_dir, ignore_errors=True)

    # ---- 阅读器 HTML ----------------------------------------------------

    def reader_html(self, request_host: str = "") -> bytes:
        reader = ROOT / "ds2V2.html"
        if not reader.is_file():
            raise ApiError(500, "找不到 ds2V2.html")
        mtime = reader.stat().st_mtime
        if self._reader_html is None or self._reader_mtime != mtime:
            self._reader_html = reader.read_text(encoding="utf-8")
            self._reader_mtime = mtime
        boot_data = self.boot()
        # 局域网设备打开阅读器时，不能让它去连"自己"的 127.0.0.1：
        # 把登记成回环地址的朗读服务改成当前访问用的主机名，端口不变。
        host = str(request_host or "").strip()
        host_name = ""
        if host:
            parsed_host = urlsplit("//" + host)
            host_name = parsed_host.hostname or ""
        if host_name and host_name.lower() not in {"127.0.0.1", "localhost", "::1"}:
            rewritten = False
            for service in boot_data.get("services") or []:
                if not isinstance(service, dict):
                    continue
                parsed = urlsplit(str(service.get("url") or ""))
                if (parsed.hostname or "").lower() not in {"127.0.0.1", "localhost", "::1"}:
                    continue
                netloc = host_name if ":" not in host_name else f"[{host_name}]"
                if parsed.port:
                    netloc += f":{parsed.port}"
                elif parsed.scheme == "http":
                    netloc += ":8111"
                service["url"] = urlunsplit((parsed.scheme or "http", netloc, parsed.path, "", ""))
                service["rewritten_for_host"] = True
                rewritten = True
            if rewritten:
                default = next(
                    (s for s in boot_data["services"] if s.get("is_default")),
                    boot_data["services"][0] if boot_data["services"] else None,
                )
                boot_data["defaultService"] = default.get("url") if default else ""
        boot = json.dumps(boot_data, ensure_ascii=False).replace("</", "<\\/")
        script = f'<script>window.__LIBRARY_BOOT__={boot};</script>\n'
        html = self._reader_html
        if "</head>" in html:
            html = html.replace("</head>", script + "</head>", 1)
        else:
            html = script + html
        return html.encode("utf-8")

    def manage_html(self) -> bytes:
        path = ROOT / "web" / "manage.html"
        if not path.is_file():
            raise ApiError(500, "找不到 web/manage.html")
        return path.read_bytes()

    def batch_html(self) -> bytes:
        path = ROOT / "web" / "batch.html"
        if not path.is_file():
            raise ApiError(500, "找不到 web/batch.html")
        return path.read_bytes()


# ---------------------------------------------------------------------------
# HTTP 层
# ---------------------------------------------------------------------------

class AppServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, address, handler, library: Library):
        super().__init__(address, handler)
        self.library = library


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = f"{APP_ID}/{APP_VERSION}"

    # ---- 日志 -----------------------------------------------------------

    def log_message(self, fmt, *args):
        LOG.info("%s - %s", self.address_string(), fmt % args)

    # ---- 请求入口 -------------------------------------------------------

    def do_GET(self):
        self._dispatch("GET")

    def do_POST(self):
        self._dispatch("POST")

    def do_PUT(self):
        self._dispatch("PUT")

    def do_DELETE(self):
        self._dispatch("DELETE")

    def do_OPTIONS(self):
        self._send_empty(HTTPStatus.NO_CONTENT)

    def _dispatch(self, method: str):
        parsed = urlsplit(self.path)
        path = unquote(parsed.path)
        if len(path) > 1:
            path = path.rstrip("/") or "/"
        query = {k: v[-1] for k, v in parse_qs(parsed.query).items()}
        try:
            self._route(method, path, query)
        except ApiError as exc:
            payload = {"error": exc.message}
            payload.update(exc.extra)
            self._send_json(payload, exc.status)
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception as exc:  # noqa: BLE001
            LOG.exception("处理 %s %s 时出错", method, path)
            try:
                self._send_json({"error": f"服务器内部错误：{exc}"}, 500)
            except (BrokenPipeError, ConnectionResetError):
                pass

    @property
    def library(self) -> Library:
        return self.server.library  # type: ignore[attr-defined]

    def _route(self, method: str, path: str, query: dict):
        # Reader browser remote API must go through a saved service's direct,
        # bounded allowlist transport, never through browser proxy selection.
        if path.startswith("/api/library/services/") and "/direct/" in path:
            from .service_transport import service_route
            if service_route(self,method,path):return
        # 页面
        if method == "GET":
            if path in ("/", "/index.html", "/ds2V2.html", "/reader"):
                self._send_bytes(
                    self.library.reader_html(self.headers.get("Host") or ""),
                    "text/html; charset=utf-8",
                )
                return
            if path in ("/manage", "/manage.html", "/library"):
                self._send_bytes(self.library.manage_html(), "text/html; charset=utf-8")
                return
            if path in ("/batch", "/batch.html", "/studio"):
                self._send_bytes(self.library.batch_html(), "text/html; charset=utf-8")
                return
            if path in ("/sentence-splitter.js", "/static/sentence-splitter.js"):
                # 阅读器与后端共用同一份纯函数分句器；独立文件也方便 Node 测试对拍。
                asset = ROOT.parent / "synthesis" / "web" / "sentence-splitter.js"
                if not asset.is_file():
                    raise ApiError(404, "找不到 sentence-splitter.js")
                self._send_bytes(
                    asset.read_bytes(),
                    "application/javascript; charset=utf-8",
                )
                return
            if path in ("/chapter-utils.js", "/static/chapter-utils.js"):
                asset = ROOT / "web" / "chapter-utils.js"
                if not asset.is_file():
                    raise ApiError(404, "找不到 chapter-utils.js")
                self._send_bytes(
                    asset.read_bytes(),
                    "application/javascript; charset=utf-8",
                )
                return
            if path in ("/pause-settings.js", "/static/pause-settings.js"):
                asset = ROOT / "web" / "pause-settings.js"
                if not asset.is_file():
                    raise ApiError(404, "找不到 pause-settings.js")
                self._send_bytes(
                    asset.read_bytes(),
                    "application/javascript; charset=utf-8",
                )
                return
            if path == "/favicon.ico":
                self._send_empty(HTTPStatus.NO_CONTENT)
                return
            if path in ("/api/health", "/api/library/health"):
                host = str(self.server.server_address[0])
                port = int(self.server.server_address[1])
                lan_urls: list[str] = []
                if host in ("0.0.0.0", "::", ""):
                    ip = lan_ip()
                    if ip:
                        lan_urls = [f"http://{ip}:{port}/"]
                self._send_json({
                    "status": "ok",
                    "app": APP_ID,
                    "version": APP_VERSION,
                    "time": now_iso(),
                    "data_dir": str(self.library.dir),
                    "host": host,
                    "port": port,
                    "local_ips": local_ipv4s(),
                    "lan_urls": lan_urls,
                })
                return
            if path == "/api/library/state":
                from .manage_catalog import directory
                self._send_json(directory(self.library,with_audio_snapshot=True),cache="no-store")
                return
            if path == "/api/library/manage-details":
                from .manage_catalog import details
                self._send_json(details(self.library,str(query.get("ids") or "").split(","),refresh=query.get("refresh") in ("1","true"),poll=query.get("poll") in ("1","true")),cache="no-store")
                return
            if path == "/api/library/remote-availability":
                force = str(query.get("refresh") or "").lower() in ("1", "true", "yes")
                self._send_json(
                    self.library.remote_availability(force=force),
                    cache="no-store",
                )
                return
            if path == "/api/library/books":
                if query.get("directory") in ("1","true"):
                    from .manage_catalog import directory
                    self._send_json({"books":directory(self.library)["books"],"directory_only":True})
                else:
                    from .manage_catalog import directory
                    self._send_json({"books":directory(self.library,with_audio_snapshot=True)["books"],"directory_only":True})
                return
            if path == "/api/library/services":
                self._send_json({"services": self.library.list_services()})
                return
            if path == "/api/library/synth-stats":
                self._send_json(
                    self.library.synth_stats(
                        query.get("service_id") or "",
                        query.get("limit") or 5,
                    ),
                    cache="no-store",
                )
                return
            if path == "/api/library/sync/active":
                self._send_json(self.library.get_active_sync_job(), cache="no-store")
                return
            if path == "/api/library/progress":
                self._send_json(self.library.list_progress())
                return
            if path == "/api/library/bookmarks":
                self._send_json(
                    self.library.list_bookmarks(query.get("key") or ""),
                    cache="no-store",
                )
                return
            if path == "/api/library/settings":
                self._send_json(read_json_file(self.library.settings_file, self.library._seed_settings()))
                return
            if path == "/api/library/export":
                full = str(query.get("full") or "").lower() in ("1", "true", "yes")
                ids = query["ids"].split(",") if "ids" in query else None
                tmp, name = self.library.build_export(full=full, ids=ids, kind=query.get("kind"))
                try:
                    self._send_file(tmp, "text/plain; charset=utf-8" if name.endswith(".txt") else "application/zip", download_name=name)
                finally:
                    try:
                        tmp.unlink(missing_ok=True)
                    except OSError:
                        pass
                return

            if path.startswith("/api/library/books/"):
                parts = path[len("/api/library/books/"):].split("/")
                book_id = parts[0]
                rest = parts[1:]
                if not rest:
                    if query.get("directory") in ("1","true"):
                        from .manage_catalog import book_header
                        self._send_json({"book":book_header(self.library,book_id),"directory_only":True})
                    else:
                        from .manage_catalog import book_snapshot
                        self._send_json({"book":book_snapshot(self.library,book_id),"directory_only":True})
                    return
                if rest == ["text"]:
                    book = self.library.get_book_raw(book_id)
                    raw = self.library.book_bytes(book)
                    self.library.mark_opened(book_id)
                    self._send_bytes(raw, "application/octet-stream", cache="no-store")
                    return
                if rest == ["file"]:
                    book = self.library.get_book_raw(book_id)
                    raw = self.library.book_bytes(book)
                    name = safe_filename(str(book.get("name") or "book")) + ".txt"
                    self._send_bytes(raw, "application/octet-stream", download_name=name)
                    return
                if rest == ["readaloud", "sync", "preview"]:
                    self._send_json(self.library.sync_preview(
                        book_id,
                        query.get("service_id") or "",
                        query.get("remote_book_id") or "",
                    ))
                    return
                if rest == ["readaloud", "sync", "status"]:
                    self._send_json(self.library.get_sync_job(
                        book_id, query.get("job_id") or ""
                    ))
                    return
                if rest == ["readaloud", "compact", "preview"]:
                    self._send_json(
                        self.library.compact_preview(
                            unquote(book_id), query.get("format") or ""
                        ),
                        cache="no-store",
                    )
                    return
                if rest == ["identity"]:
                    refresh = str(query.get("refresh") or "").lower() in ("1", "true", "yes")
                    self._send_json(
                        self.library.get_book_identity(book_id, refresh=refresh),
                        cache="no-store",
                    )
                    return
                if rest == ["bookmarks"]:
                    self._send_json(
                        self.library.list_bookmarks(f"lib:{book_id}"),
                        cache="no-store",
                    )
                    return
                if rest == ["readaloud","directory"]:
                    from .voices_catalog import directory
                    self._send_json(directory(self.library,book_id),cache="no-store")
                    return
                if rest in (["readaloud","local-matrix"],["readaloud","remote-matrix"]):
                    from . import voices_catalog
                    refresh=query.get("refresh") in ("1","true")
                    method=voices_catalog.local_matrix if rest[-1]=="local-matrix" else voices_catalog.remote_matrix
                    args=(self.library,book_id,query.get("geometry") or "")
                    opts=dict(refresh=refresh)
                    if rest[-1]=="remote-matrix":opts["service_id"]=query.get("service_id") or ""
                    self._send_json(method(*args,**opts),cache="no-store")
                    return
                if rest in (["readaloud","corpora"],["readaloud","matrix"]):
                    from .voices_catalog import compat_matrix
                    self._send_json(compat_matrix(self.library,book_id,service_id=query.get("service_id") or "",geometry=query.get("geometry") or "",refresh=query.get("refresh") in ("1","true")),cache="no-store")
                    return
                if len(rest)==3 and rest[:2]==["readaloud","cache-clip"]:
                    file_path=self.library.clips.resolve_cache_file(book_id,query.get("voice") or "legacy",rest[2],query.get("asset"))
                    fmt=(query.get("format") or "").strip().lower()
                    if not fmt and needs_safari_audio_format(self.headers.get("User-Agent") or ""):fmt="m4a"
                    if fmt:file_path=self.library.readaloud_audio_for_format(file_path,fmt)
                    self._send_range_file(file_path,cache="no-cache");return
                if rest[:2] == ["readaloud", "history"]:
                    from . import historical_audio
                    from .manage_catalog import reader_row
                    book,header,_ = reader_row(self.library,book_id)
                    if header is not None:book=dict(book,book_md5=header["book_md5"])
                    if len(rest)==2:
                        self._send_json(historical_audio.listing(self.library,book),cache="no-store");return
                    token=rest[2]
                    if len(rest)==4 and rest[3]=="edition":
                        self._send_json(historical_audio.edition(self.library,book,token),cache="no-store");return
                    if len(rest)==4 and rest[3]=="sentence":
                        self._send_json(historical_audio.sentence(self.library,book,token,query.get("chapter"),query.get("position"),query.get("revision")),cache="no-store");return
                    if len(rest)==5 and rest[3]=="audio":
                        file_path=historical_audio.audio(self.library,book,token,rest[4],query.get("revision"))
                        fmt=(query.get("format") or "").strip().lower()
                        if not fmt and needs_safari_audio_format(self.headers.get("User-Agent") or ""):fmt="m4a"
                        if fmt:file_path=self.library.readaloud_audio_for_format(file_path,fmt)
                        self._send_range_file(file_path,cache="no-cache");return
                    raise ApiError(404,"历史朗读接口不存在")
                if rest in (["readaloud","voices"],["readaloud","index.json"]):
                    from .manage_catalog import reader_row
                    from .local_occurrence import current_voices,current_index
                    book,header,_=reader_row(self.library,book_id)
                    if header is not None:
                        result=(current_voices(self.library,book,header,with_indexes=query.get("with_indexes") in ("1","true"))
                                if rest[1]=="voices" else current_index(self.library,book,header,query.get("voice") or ""))
                    else:
                        result=(self.library.readaloud_voices(book) if rest[1]=="voices"
                                else self.library.readaloud_index(book,query.get("voice") or ""))
                    self._send_json(result,cache="no-store");return
                if len(rest)==2 and rest[0]=="readaloud":
                    from .manage_catalog import reader_row
                    book,header,_=reader_row(self.library,book_id)
                    if header is not None:
                        if query.get("local_revision") and header.get("revision")!=query["local_revision"]:
                            raise ApiError(409,"本地语料正文版本已改变")
                        from .local_occurrence import resolve_current_file
                        file_path=resolve_current_file(self.library,book,header,rest[1],query.get("voice") or "")
                    else:file_path=self.library.resolve_readaloud_file(book,rest[1],query.get("voice") or "")
                    if file_path.suffix.lower()==".json" and CHUNK_JSON_RE.fullmatch(file_path.name):
                        raw_manifest=read_json_file(file_path,{})
                        public=public_readaloud_manifest(raw_manifest)
                        if public is not raw_manifest:
                            self._send_json(public,cache="no-cache");return
                    fmt=(query.get("format") or "").strip().lower()
                    if not fmt and needs_safari_audio_format(self.headers.get("User-Agent") or ""):fmt="m4a"
                    if fmt and file_path.suffix.lower() in AUDIO_EXTENSIONS:file_path=self.library.readaloud_audio_for_format(file_path,fmt)
                    self._send_range_file(file_path,cache="no-cache");return
                raise ApiError(404,"接口不存在")

            if path.startswith("/api/library/services/"):
                parts=path[len("/api/library/services/"):].split("/")
                service_id=parts[0]
                rest=parts[1:]
                if rest == ["probe"]:
                    # 兼容用 GET 调用探测
                    self._send_json(self.library.probe_service(service_id))
                    return
                if rest == ["reader", "options"]:
                    self._send_json(
                        self.library.reader_options(service_id), cache="no-store"
                    )
                    return
                if rest == ["browse"]:
                    self._send_json(
                        self.library.browse_service(service_id, directory_only=query.get("details") not in ("1","true")), cache="no-store"
                    )
                    return
                if len(rest) == 2 and rest[0] == "browse":
                    self._send_json(
                        self.library.browse_remote_book(
                            service_id,
                            unquote(rest[1]),
                            local_book_id=query.get("local_book_id") or "",
                            voice=query.get("voice") or "",
                        ),
                        cache="no-store",
                    )
                    return
                if not rest:
                    services = self.library.list_services()
                    service = next((s for s in services if s["id"] == service_id), None)
                    if not service:
                        raise ApiError(404, "没有这个朗读服务")
                    self._send_json({"service": service})
                    return
                raise ApiError(404, "接口不存在")

            raise ApiError(404, "接口不存在")

        # POST
        if method == "POST":
            if path == "/api/library/books":
                payload = self._read_json()
                self._send_json(self.library.add_book(payload), 201)
                return
            if path == "/api/library/books/order":
                payload = self._read_json()
                self._send_json(self.library.set_book_order(payload))
                return
            if path == "/api/library/upload":
                self._handle_upload(query)
                return
            if path == "/api/library/scan":
                payload = self._read_json()
                self._send_json(self.library.scan_dir(payload.get("dir")))
                return
            if path == "/api/library/scan/import":
                payload = self._read_json()
                items = payload.get("items")
                if not isinstance(items, list):
                    raise ApiError(400, "items 必须是数组")
                self._send_json(self.library.import_candidates(items))
                return
            if path == "/api/library/services":
                payload = self._read_json()
                self._send_json(self.library.add_service(payload), 201)
                return
            if path == "/api/library/services/touch":
                payload = self._read_json()
                self._send_json(self.library.touch_service(payload))
                return
            if path.startswith("/api/library/services/") and path.endswith("/probe"):
                service_id = path[len("/api/library/services/"):-len("/probe")].strip("/")
                if self.headers.get("Content-Length") is not None:
                    self._read_json()
                self._send_json(self.library.probe_service(unquote(service_id)))
                return
            if path.startswith("/api/library/services/") and path.endswith("/download-all"):
                tail = path[
                    len("/api/library/services/"):-len("/download-all")
                ].strip("/")
                if "/browse/" not in tail:
                    raise ApiError(404, "接口不存在")
                service_id, remote_book_id = tail.split("/browse/", 1)
                if self.headers.get("Content-Length") is not None:
                    self._read_json()
                self._send_json(
                    self.library.download_all_from_service(
                        unquote(service_id), unquote(remote_book_id)
                    ),
                    202,
                )
                return
            if path == "/api/library/progress":
                payload = self._read_json()
                self._send_json(self.library.set_progress(payload))
                return
            if path == "/api/library/bookmarks":
                payload = self._read_json()
                self._send_json(self.library.merge_bookmarks(payload))
                return
            if path == "/api/library/open-data":
                self.library.open_path(self.library.dir)
                self._send_json({"ok": True, "path": str(self.library.dir)})
                return
            if path == "/api/library/import":
                mode = str(query.get("mode") or "merge")
                tmp = self._receive_to_file(MAX_IMPORT_BODY, Path(tempfile.gettempdir()))
                try:
                    self._send_json(self.library.import_zip(tmp, mode))
                finally:
                    try:
                        tmp.unlink(missing_ok=True)
                    except OSError:
                        pass
                return
            if path.startswith("/api/library/books/") and path.endswith("/open"):
                book_id = path[len("/api/library/books/"):-len("/open")].strip("/")
                payload = self._read_json()
                self._send_json(self.library.open_book_target(unquote(book_id), payload.get("target") or "book"))
                return
            if path.startswith("/api/library/books/") and path.endswith("/consolidate"):
                book_id = path[len("/api/library/books/"):-len("/consolidate")].strip("/")
                payload = self._read_json()
                self._send_json(self.library.consolidate_book(
                    unquote(book_id),
                    bool(payload.get("book", True)),
                    bool(payload.get("audio", True)),
                ))
                return
            if path.startswith("/api/library/books/"):
                tail = path[len("/api/library/books/"):]
                if tail.endswith("/readaloud/delete"):
                    book_id = tail[:-len("/readaloud/delete")].strip("/")
                    payload = self._read_json()
                    self._send_json(self.library.delete_readaloud_data(
                        unquote(book_id), payload
                    ))
                    return
                if tail.endswith("/bookmarks"):
                    book_id = tail[:-len("/bookmarks")].strip("/")
                    payload = self._read_json()
                    if isinstance(payload, list):
                        payload = {"bookmarks": payload}
                    if isinstance(payload, dict):
                        payload = dict(payload)
                        payload["key"] = f"lib:{unquote(book_id)}"
                        payload["book_id"] = unquote(book_id)
                    self._send_json(self.library.merge_bookmarks(payload))
                    return
                if tail.endswith("/readaloud/audio-changes"):
                    from . import audio_updates
                    book_id = unquote(tail[:-len("/readaloud/audio-changes")].strip("/"))
                    self._send_json(audio_updates.handle(self.library, book_id, self._read_json()))
                    return
                if tail.endswith("/readaloud/voices/sync"):
                    book_id = tail[:-len("/readaloud/voices/sync")].strip("/")
                    payload = self._read_json()
                    self._send_json(self.library.start_voices_sync(
                        unquote(book_id), payload
                    ), 202)
                    return
                if tail.endswith("/readaloud/sync/cancel"):
                    book_id = tail[:-len("/readaloud/sync/cancel")].strip("/")
                    payload = self._read_json()
                    self._send_json(self.library.cancel_readaloud_sync(
                        unquote(book_id), str(payload.get("job_id") or "")
                    ))
                    return
                if tail.endswith("/readaloud/sync/pause"):
                    book_id = tail[:-len("/readaloud/sync/pause")].strip("/")
                    payload = self._read_json()
                    self._send_json(self.library.pause_readaloud_sync(
                        unquote(book_id), str(payload.get("job_id") or "")
                    ))
                    return
                if tail.endswith("/readaloud/sync/resume"):
                    book_id = tail[:-len("/readaloud/sync/resume")].strip("/")
                    payload = self._read_json()
                    self._send_json(self.library.resume_readaloud_sync(
                        unquote(book_id), str(payload.get("job_id") or "")
                    ))
                    return
                if tail.endswith("/readaloud/sync"):
                    book_id = tail[:-len("/readaloud/sync")].strip("/")
                    payload = self._read_json()
                    self._send_json(self.library.start_readaloud_sync(
                        unquote(book_id), payload
                    ), 202)
                    return
                if tail.endswith("/readaloud/compact"):
                    book_id = tail[:-len("/readaloud/compact")].strip("/")
                    payload = self._read_json()
                    self._send_json(self.library.start_local_compact(
                        unquote(book_id), payload
                    ), 202)
                    return
            raise ApiError(404, "接口不存在")

        # PUT
        if method == "PUT":
            if path.startswith("/api/library/books/"):
                book_id = path[len("/api/library/books/"):].strip("/")
                if not book_id or "/" in book_id:
                    raise ApiError(404, "接口不存在")
                payload = self._read_json()
                self._send_json(self.library.update_book(unquote(book_id), payload))
                return
            if path.startswith("/api/library/services/"):
                service_id = path[len("/api/library/services/"):].strip("/")
                if not service_id or "/" in service_id:
                    raise ApiError(404, "接口不存在")
                payload = self._read_json()
                self._send_json(self.library.update_service(unquote(service_id), payload))
                return
            if path == "/api/library/settings":
                payload = self._read_json()
                self._send_json(self.library.update_settings(payload))
                return
            raise ApiError(404, "接口不存在")

        # DELETE
        if method == "DELETE":
            if path.startswith("/api/library/books/"):
                book_id = path[len("/api/library/books/"):].strip("/")
                if not book_id or "/" in book_id:
                    raise ApiError(404, "接口不存在")
                self._send_json(self.library.delete_book(unquote(book_id)))
                return
            if path.startswith("/api/library/services/"):
                service_id = path[len("/api/library/services/"):].strip("/")
                if not service_id or "/" in service_id:
                    raise ApiError(404, "接口不存在")
                self._send_json(self.library.delete_service(unquote(service_id)))
                return
            if path.startswith("/api/library/progress/"):
                key = unquote(path[len("/api/library/progress/"):])
                if not key:
                    raise ApiError(404, "接口不存在")
                self._send_json(self.library.delete_progress(key))
                return
            if path.startswith("/api/library/bookmarks/"):
                rest = path[len("/api/library/bookmarks/"):]
                if "/" not in rest:
                    raise ApiError(404, "接口不存在")
                key, bookmark_id = rest.rsplit("/", 1)
                self._send_json(
                    self.library.delete_bookmark(unquote(key), unquote(bookmark_id))
                )
                return
            raise ApiError(404, "接口不存在")

        raise ApiError(405, "不支持的请求方法")

    # ---- 上传 -----------------------------------------------------------

    def _handle_upload(self, query: dict) -> None:
        raw_name = str(query.get("filename") or "").strip()
        if not raw_name:
            raise ApiError(400, "缺少 filename")
        base_name = Path(raw_name.replace("\\", "/")).name
        suffix = Path(base_name).suffix.lower()
        if suffix not in TEXT_EXTENSIONS:
            raise ApiError(400, f"只支持 {'/'.join(sorted(TEXT_EXTENSIONS))} 文本文件")
        safe = safe_filename(Path(base_name).stem) + suffix
        tmp = self._receive_to_file(MAX_UPLOAD_BODY, self.library.books_dir)
        try:
            matched, matched_by = self.library.match_uploaded_file(
                tmp, query.get("name") or Path(safe).stem
            )
            if matched:
                public = self.library.get_book_public(str(matched.get("id") or ""))
                name = public.get("name") or matched.get("name") or matched.get("id") or ""
                self._send_json(
                    {
                        "book": public,
                        "file": public.get("book_path") or "",
                        "added": False,
                        "reused": True,
                        "matched": True,
                        "matched_by": matched_by,
                        "message": (
                            f"上传的电子书与书库中已有的《{name}》签名一致"
                            f"（{matched_by}），按本地电子书处理"
                        ),
                    },
                    200,
                )
                return
            result = self.library.import_book_bytes(tmp.read_bytes(),
                query.get("name") or Path(safe).stem, filename=safe,
                audio_dir=query.get("audio_dir") or "")
            from .portable import similar
            result["similar"] = similar(self.library,self.library.get_book_raw(result["book"]["id"]))
            result["file"] = result["book"].get("book_path") or ""
            self._send_json(result, 201)
        finally:
            try:
                tmp.unlink(missing_ok=True)
            except OSError:
                pass

    # ---- 请求体 ---------------------------------------------------------

    def _content_length(self, limit: int) -> int:
        raw = self.headers.get("Content-Length")
        if raw is None:
            raise ApiError(411, "请求缺少 Content-Length")
        try:
            length = int(raw)
        except ValueError as exc:
            raise ApiError(400, "Content-Length 不合法") from exc
        if length < 0:
            raise ApiError(400, "Content-Length 不合法")
        if length > limit:
            raise ApiError(413, f"请求体过大（上限 {limit // 1024 // 1024} MB）")
        return length

    def _read_json(self) -> dict:
        length = self._content_length(MAX_JSON_BODY)
        if length == 0:
            return {}
        data = self.rfile.read(length)
        if len(data) != length:
            raise ApiError(400, "请求体读取不完整")
        try:
            payload = json.loads(data.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ApiError(400, f"JSON 格式不对：{exc}") from exc
        if not isinstance(payload, dict):
            raise ApiError(400, "请求体必须是 JSON 对象")
        return payload

    def _receive_to_file(self, limit: int, target_dir: Path) -> Path:
        length = self._content_length(limit)
        if length == 0:
            raise ApiError(400, "请求体为空")
        target_dir.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(prefix=".upload-", suffix=".tmp", dir=str(target_dir))
        remaining = length
        try:
            with os.fdopen(fd, "wb") as fh:
                while remaining > 0:
                    chunk = self.rfile.read(min(1024 * 1024, remaining))
                    if not chunk:
                        raise ApiError(400, "请求体读取不完整")
                    fh.write(chunk)
                    remaining -= len(chunk)
        except Exception:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
            raise
        return Path(tmp_name)

    # ---- 响应 -----------------------------------------------------------

    def _send_json(self, payload, status: int = 200, cache: str = "no-store") -> None:
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self._common_headers()
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", cache)
        self.end_headers()
        self.wfile.write(data)

    def _send_bytes(self, data: bytes, content_type: str, status: int = 200, cache: str = "no-store",
                    download_name: str | None = None) -> None:
        self.send_response(status)
        self._common_headers()
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", cache)
        if download_name:
            self.send_header("Content-Disposition", content_disposition(download_name))
        self.end_headers()
        if getattr(self,"command","GET") != "HEAD":
            self.wfile.write(data)

    def _send_empty(self, status: int) -> None:
        self.send_response(status)
        self._common_headers()
        self.send_header("Content-Length", "0")
        self.end_headers()

    def _common_headers(self) -> None:
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")

    def _send_file(
        self,
        path: Path,
        content_type: str = "application/octet-stream",
        download_name: str | None = None,
        cache: str = "no-store",
    ) -> None:
        path = Path(path)
        try:
            stat = path.stat()
        except OSError as exc:
            raise ApiError(404, f"文件不存在：{exc}") from exc
        if not path.is_file():
            raise ApiError(404, "不是文件")
        self.send_response(200)
        self._common_headers()
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(stat.st_size))
        self.send_header("Cache-Control", cache)
        self.send_header("Accept-Ranges", "bytes")
        if download_name:
            self.send_header("Content-Disposition", content_disposition(download_name))
        self.end_headers()
        with open(path, "rb") as fh:
            while True:
                chunk = fh.read(64 * 1024)
                if not chunk:
                    break
                self.wfile.write(chunk)

    def _send_range_file(self, path: Path, cache: str = "no-cache") -> None:
        path = Path(path)
        try:
            stat = path.stat()
        except OSError as exc:
            raise ApiError(404, f"文件不存在：{exc}") from exc
        if not path.is_file():
            raise ApiError(404, "不是文件")
        size = stat.st_size
        ctype = AUDIO_MIME_TYPES.get(path.suffix.lower()) \
            or mimetypes.guess_type(path.name)[0] or "application/octet-stream"
        if path.suffix.lower() == ".json":
            ctype = "application/json; charset=utf-8"
        start, end = 0, size - 1
        partial = False
        range_header = self.headers.get("Range")
        if range_header:
            match = re.match(r"bytes=(\d*)-(\d*)$", range_header.strip())
            if not match or (not match.group(1) and not match.group(2)):
                self.send_response(416)
                self._common_headers()
                self.send_header("Content-Range", f"bytes */{size}")
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            if match.group(1):
                start = int(match.group(1))
                end = int(match.group(2)) if match.group(2) else size - 1
            else:
                length = int(match.group(2))
                start = max(0, size - length)
                end = size - 1
            if start >= size or start > end:
                self.send_response(416)
                self._common_headers()
                self.send_header("Content-Range", f"bytes */{size}")
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            end = min(end, size - 1)
            partial = True
        length = max(0, end - start + 1)
        self.send_response(206 if partial else 200)
        self._common_headers()
        self.send_header("Content-Type", ctype)
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Content-Length", str(length))
        self.send_header("Cache-Control", cache)
        if partial:
            self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
        self.end_headers()
        with open(path, "rb") as fh:
            fh.seek(start)
            remaining = length
            while remaining > 0:
                chunk = fh.read(min(64 * 1024, remaining))
                if not chunk:
                    break
                self.wfile.write(chunk)
                remaining -= len(chunk)


# ---------------------------------------------------------------------------
# 启动
# ---------------------------------------------------------------------------

RUN_DIR = Path(os.environ.get("EBOOK_RUN_DIR", str(ROOT / "run"))).expanduser()
PID_FILE = RUN_DIR / "server.pid"
STATE_FILE = RUN_DIR / "server.json"


def lan_ip() -> str:
    try:
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            sock.connect(("8.8.8.8", 80))
            return sock.getsockname()[0]
        finally:
            sock.close()
    except OSError:
        return ""


def local_ipv4s() -> list[str]:
    """本机全部可用的 IPv4 地址（含回环），供阅读器识别“本机”服务地址。"""
    out: list[str] = []

    def add(value) -> None:
        ip = str(value or "").strip()
        if not ip or ip in out:
            return
        try:
            socket.inet_aton(ip)
        except OSError:
            return
        out.append(ip)

    add(lan_ip())
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            add(info[4][0])
    except OSError:
        pass
    try:
        for info in socket.getaddrinfo("localhost", None, socket.AF_INET):
            add(info[4][0])
    except OSError:
        pass
    return out


def write_runtime_state(host: str, port: int, data_dir: Path) -> None:
    RUN_DIR.mkdir(parents=True, exist_ok=True)
    pid = os.getpid()
    PID_FILE.write_text(str(pid) + "\n", encoding="utf-8")
    STATE_FILE.write_text(json.dumps({
        "pid": pid,
        "host": host,
        "port": port,
        "url": f"http://127.0.0.1:{port}/",
        "data_dir": str(data_dir),
        "started_at": now_iso(),
    }, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def cleanup_runtime_state() -> None:
    try:
        if PID_FILE.is_file() and PID_FILE.read_text(encoding="utf-8").strip() == str(os.getpid()):
            PID_FILE.unlink(missing_ok=True)
        if STATE_FILE.is_file():
            try:
                state = json.loads(STATE_FILE.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                state = {}
            if state.get("pid") == os.getpid():
                STATE_FILE.unlink(missing_ok=True)
    except OSError:
        pass


def parse_args(argv=None):
    parser = argparse.ArgumentParser(description="ebook-library 本地书库服务")
    parser.add_argument("--host", default=os.environ.get("EBOOK_HOST", DEFAULT_HOST),
                        help=f"监听地址（默认 {DEFAULT_HOST}）")
    parser.add_argument("--port", type=int, default=int(os.environ.get("EBOOK_PORT", DEFAULT_PORT)),
                        help=f"监听端口（默认 {DEFAULT_PORT}）")
    parser.add_argument("--data-dir", default=os.environ.get("EBOOK_DATA_DIR", str(ROOT / "data")),
                        help="数据目录（默认 ./data）")
    parser.add_argument("--open", action="store_true", help="启动后自动打开浏览器")
    parser.add_argument("--log-level", default=os.environ.get("EBOOK_LOG_LEVEL", "INFO"),
                        choices=["DEBUG", "INFO", "WARNING", "ERROR"])
    return parser.parse_args(argv)


def main(argv=None) -> int:
    args = parse_args(argv)
    logging.basicConfig(
        level=getattr(logging, args.log_level.upper(), logging.INFO),
        format="%(asctime)s %(levelname)s %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )
    data_dir = Path(args.data_dir).expanduser()
    try:
        library = Library(data_dir)
    except OSError as exc:
        LOG.error("初始化数据目录失败：%s", exc)
        return 2
    # 老数据没有 content 字段：后台补算 md5，管理页刷新就能看到
    library.start_identity_scan()
    # 后台检查远端朗读服务是否还有本地缺少的语料（管理页卡片黄色提示用）
    library.start_remote_status_scan(force=True)

    try:
        httpd = AppServer((args.host, args.port), Handler, library)
    except OSError as exc:
        LOG.error("无法监听 %s:%s：%s", args.host, args.port, exc)
        LOG.error("端口可能被占用，可以用 --port 换一个端口。")
        return 2

    write_runtime_state(args.host, args.port, library.dir)
    shown_host = "127.0.0.1" if args.host in ("0.0.0.0", "::", "") else args.host
    url = f"http://{shown_host}:{args.port}/"
    manage = f"http://{shown_host}:{args.port}/manage"
    LOG.info("书库服务已启动")
    LOG.info("  阅读器：%s", url)
    LOG.info("  书库管理：%s", manage)
    LOG.info("  数据目录：%s", library.dir)
    if args.host in ("0.0.0.0", "::"):
        ip = lan_ip()
        if ip:
            LOG.info("  局域网：http://%s:%s/", ip, args.port)
        LOG.warning("当前监听所有网卡，局域网内其它设备可以访问，请注意数据安全。")

    if args.open:
        threading.Timer(0.6, lambda: webbrowser.open(manage)).start()

    stop_event = threading.Event()

    def _stop(signum, _frame):
        if stop_event.is_set():
            return
        stop_event.set()
        LOG.info("收到信号 %s，正在停止…", signum)
        threading.Thread(target=httpd.shutdown, daemon=True).start()

    signal.signal(signal.SIGTERM, _stop)
    signal.signal(signal.SIGINT, _stop)

    try:
        httpd.serve_forever(poll_interval=0.4)
    finally:
        httpd.server_close()
        cleanup_runtime_state()
        LOG.info("服务已停止")
    return 0


if __name__ == "__main__":
    sys.exit(main())

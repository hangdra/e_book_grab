from __future__ import annotations

import base64
import binascii
import hashlib
import io
import json
import logging
import math
import os
import queue
import re
import shutil
import sqlite3
import tempfile
import threading
import time
import unicodedata
import uuid
import zipfile
from bisect import bisect_left
from dataclasses import asdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, unquote, urljoin, urlsplit

from deal_e_book._numeral import format_number_like, parse_number

from .book_text import (
    BODY_PARAGRAPH_INDENT,
    _effective_volume_title,
    _volume_titles_by_id,
    indent_body_paragraphs,
    render_book_segments,
    render_book_text,
)
from .config import Settings
from .backup_retention import snapshot_directory, write_manifest
from .database import Database, now_utc, now_utc_precise, utc_minus
from .errors import (
    ApiError,
    ChapterNotReadyError,
    FetchError,
    ParseError,
    ProxyUnavailableError,
    TranslationError,
)
from .fetcher import Fetcher
from .parser import (
    BookCategory,
    BookDirectory,
    ChapterRef,
    TextChapter,
    parse_ixdzs_book_page,
    parse_ixdzs_search_page,
    parse_ixdzs_txt,
    parse_uploaded_txt,
    parse_hjwzw_search_results,
    parse_browse_page,
    parse_categories,
    parse_chapter,
    parse_rank_types,
    parse_search_results,
    normalize_serial_status,
    resolve_book_directory,
    _local_heading_kind,
)
from .preprocess import (
    CONTENT_TARGET,
    PREPROCESS_SETTINGS_KEY,
    TITLE_FIELDS,
    TITLE_LEVEL_1_TARGET,
    TITLE_LEVEL_2_TARGET,
    PreprocessError,
    _sync_volume_titles,
    apply_rows_to_text_chapters,
    apply_title_scripts_to_text,
    clean_chapter_content,
    compose_scripts,
    content_lines,
    enabled_script_names,
    loaded_scripts,
    rewrite_rows_for_titles,
    rows_from_text_chapters,
    run_loaded_scripts,
    run_script_on_rows,
    script_target_info,
    serialize_settings,
)
from .rate_limit import (
    DEFAULT_REQUEST_INTERVAL,
    MAX_REQUEST_INTERVAL,
    DomainRateLimiter,
    normalize_domain,
)
from .t2s_converter import (
    is_simplified_text,
    is_simplified_title,
    traditional_to_simplified,
)
from .translator import (
    DEFAULT_TRANSLATION_PROVIDER,
    PROVIDER_BAIDU,
    PROVIDER_BMCX,
    PROVIDER_LOCAL,
    TRANSLATION_PROVIDER_IDS,
    TRANSLATION_PROVIDER_LABELS,
    BaiduTranslator,
    BmcxTranslator,
    FallbackTranslator,
    LocalTranslator,
)
from .urls import (
    build_hjwzw_search_url,
    build_ixdzs_search_url,
    build_paged_url,
    canonical_book_start_url,
    is_host_allowed,
    is_book_source_url,
    is_hjwzw_search_url,
    is_ixdzs_search_url,
    ixdzs_chapter_url,
    normalize_user_url,
    site_key,
)

try:
    from charset_normalizer import from_bytes as _detect_charset_from_bytes
except ImportError:  # pragma: no cover - 依赖缺失时退回常见中文编码
    _detect_charset_from_bytes = None


logger = logging.getLogger(__name__)

_SITE_CATALOG = (
    {
        "id": "b111",
        "name": "云台书屋",
        "home": "http://www.b111.net/",
        "supports_search": False,
        "search_hint": "云台书屋请使用排行榜、分类阅读，或直接粘贴作品链接。",
    },
    {
        "id": "hjwzw",
        "name": "黄金屋中文网",
        "home": "https://tw.hjwzw.com/",
        "supports_search": True,
        "search_hint": "按书名搜索，点击搜索结果中的「下载」开始采集。",
    },
    {
        "id": "ixdzs",
        "name": "爱下电子书",
        "home": "https://ixdzs8.com/",
        "supports_search": True,
        "search_hint": "按书名搜索，点击搜索结果中的「下载」下载 TXT 压缩包并加入书库。",
    },
    {
        "id": "kanunu",
        "name": "努努书坊",
        "home": "https://www.kanunu8.com/",
        "supports_search": False,
        "search_hint": "努努书坊请粘贴作品目录页链接（例如 /book4/9332/index.html）。",
    },
)

_INVALID_FILENAME_RE = re.compile(r'[<>:"/\\|?*\x00-\x1f]')
_CHAPTER_READY_RETRY_DELAY = 1.0
_MAX_MANUAL_CHAPTER_BYTES = 2 * 1024 * 1024
_MAX_UPLOAD_TXT_BYTES = 50 * 1024 * 1024
_LOCAL_UPLOAD_PREFIX = "upload://"
_IP_UPLOAD_PREFIX = "upload://ip/"
_MAX_KEYWORD_LENGTH = 200
_BODY_PARAGRAPH_INDENT = BODY_PARAGRAPH_INDENT
_indent_body_paragraphs = indent_body_paragraphs
_BLOCKING_CHAPTER_STATUSES = {401, 403, 407, 429}
_REQUEST_INTERVAL_DEFAULT_KEY = "request_interval_default"
_REQUEST_INTERVAL_OVERRIDES_KEY = "request_interval_overrides"
_NONCOMPLIANT_THRESHOLD_KEY = "noncompliant_chapter_word_threshold"
# 未设置时用 1000 字作为阈值：明显偏短的请假条 / 公告类章节会被归为不合规章节。
DEFAULT_NONCOMPLIANT_THRESHOLD = 1000
_TRANSLATION_REQUEST_HOSTS = (
    "fanyi.baidu.com",
    "www.baidu.com",
    "hector.baidu.com",
    "fanjianhuzhuan.bmcx.com",
)
_WINDOWS_RESERVED = {
    "CON",
    "PRN",
    "AUX",
    "NUL",
    *(f"COM{i}" for i in range(1, 10)),
    *(f"LPT{i}" for i in range(1, 10)),
}


def _decode_chapter_upload(data: bytes) -> str:
    """识别上传 TXT 的编码；常见中文文本优先自动识别。"""
    # 合法的 UTF-8（无 NUL）最可靠，直接解码。超大文件如果先交给字符集
    # 检测，重复度高的正文偶尔会被误判成单字节编码而乱码。
    if b"\x00" not in data:
        try:
            return data.decode("utf-8")
        except UnicodeDecodeError:
            pass
    if data.startswith((b"\xff\xfe", b"\xfe\xff")):
        try:
            return data.decode("utf-16")
        except UnicodeDecodeError:
            pass
    if _detect_charset_from_bytes is not None:
        try:
            match = _detect_charset_from_bytes(data).best()
        except Exception:  # noqa: BLE001
            match = None
        if match is not None:
            text = str(match)
            if text.strip():
                return text
    for encoding in ("utf-8-sig", "utf-8", "gb18030", "big5hkscs"):
        try:
            return data.decode(encoding)
        except UnicodeDecodeError:
            continue
    return data.decode("utf-8", errors="replace")


def _normalize_manual_chapter_text(text: str) -> str:
    text = (
        text.replace("\ufeff", "")
        .replace("\r\n", "\n")
        .replace("\r", "\n")
        .replace("\x00", "")
    )
    return "\n".join(line.rstrip() for line in text.split("\n")).strip()


_LEGACY_BOOK_HEADER_SEPARATOR = "=" * 60
_LEGACY_BOOK_HEADER_LABELS = (
    "作者",
    "来源",
    "來源",
    "爬取时间",
    "爬取時間",
    "爬取章节",
    "爬取章節",
)


def _strip_legacy_book_header(text: str) -> str:
    """去掉旧版 TXT 开头的书名、作者、来源、爬取时间、爬取章节信息块。

    旧版导出会在正文前写一段固定格式的信息头：第一行是《书名》，随后几行是
    上述信息，再用一整行等号分隔。只有完整匹配这个格式时才移除，避免误伤正文。
    """
    lines = text.splitlines(keepends=True)
    if not lines:
        return text
    first = lines[0].lstrip("\ufeff").strip()
    if not (first.startswith("《") and first.endswith("》")):
        return text
    separator = None
    for index in range(1, min(len(lines), 12)):
        stripped = lines[index].strip()
        if (
            stripped
            and set(stripped) == {"="}
            and len(stripped) >= len(_LEGACY_BOOK_HEADER_SEPARATOR)
        ):
            separator = index
            break
    if separator is None:
        return text
    metadata = "\n".join(line.strip() for line in lines[1:separator])
    if not any(label in metadata for label in _LEGACY_BOOK_HEADER_LABELS):
        return text
    return "".join(lines[separator + 1 :]).lstrip("\r\n")


def _restore_export_indentation(original_text: str, converted_text: str) -> str:
    """转换后按原文的行角色恢复缩进，避免接口吞掉正文行首空格。"""
    original_lines = original_text.splitlines()
    converted_lines = converted_text.splitlines()
    if len(original_lines) != len(converted_lines):
        return converted_text
    lines: list[str] = []
    for original_line, converted_line in zip(original_lines, converted_lines):
        text = converted_line.strip()
        if text and original_line.startswith(_BODY_PARAGRAPH_INDENT):
            lines.append(f"{_BODY_PARAGRAPH_INDENT}{text}")
        else:
            lines.append(text)
    result = "\n".join(lines)
    if converted_text.endswith("\n"):
        result += "\n"
    return result


def _normalize_chapter_heading(text: str) -> str:
    """用于对照原文与简体版章节标题：忽略全半角、大小写和空白差异。"""
    normalized = unicodedata.normalize("NFKC", text or "")
    return re.sub(r"\s+", "", normalized).casefold()


def _chapter_has_body(chapter: dict[str, Any]) -> bool:
    """章节是否有正文；只有元数据行（没有 content 键）时不再读取整章正文。"""
    if "content" in chapter:
        return bool(chapter.get("content"))
    return bool(chapter.get("crawled")) and (
        (chapter.get("kind") or "chapter") != "volume"
    )


def _simplified_heading_kinds(chapters: list[dict[str, Any]]) -> list[bool]:
    """列出导出简体 TXT 时每个顶头标题行是不是真正的章标题。

    简体 TXT 里不仅有章节标题，还有卷标题和手动填写的卷名。只拿
    「有正文的章节数」和顶头行数比较，遇到卷就会误判成结构不一致，
    被迫回退到逐行规范化标题（整本 20MB+，首次打开会明显变慢）。
    """
    kinds: list[bool] = []
    volume_titles_by_id = _volume_titles_by_id(chapters)
    current_heading = ""
    adjacent_volume = ""
    for index, chapter in enumerate(chapters):
        title = (chapter.get("title") or "").strip()
        if (chapter.get("kind") or "chapter") == "volume":
            adjacent_volume = title
            has_downloaded_chapter = False
            for next_chapter in chapters[index + 1 :]:
                if (next_chapter.get("kind") or "chapter") == "volume":
                    break
                if _chapter_has_body(next_chapter):
                    has_downloaded_chapter = True
                    break
            if has_downloaded_chapter and title:
                kinds.append(False)
                current_heading = title
            continue
        if not _chapter_has_body(chapter):
            continue
        effective_volume = _effective_volume_title(
            chapter, volume_titles_by_id, adjacent_volume
        )
        if effective_volume != current_heading:
            if effective_volume:
                kinds.append(False)
            current_heading = effective_volume
        kinds.append(True)
    return kinds


def _replace_blocked_keywords(text: str, keywords: list[str]) -> tuple[str, int]:
    """按字符串原样移除屏蔽词，返回 (结果, 移除次数)。"""
    removed = 0
    for keyword in sorted((item for item in keywords if item), key=len, reverse=True):
        count = text.count(keyword)
        if count:
            removed += count
            text = text.replace(keyword, "")
    return text, removed


class TaskStopped(Exception):
    pass


class TaskPaused(Exception):
    pass


class TaskCancelled(Exception):
    pass


def _chapter_failure_blocks_task(exc: Exception) -> bool:
    """判断章节失败是否必须立即停下任务，而不是按失败章节跳过。"""
    if isinstance(exc, ProxyUnavailableError):
        return True
    return (
        isinstance(exc, FetchError)
        and exc.status_code in _BLOCKING_CHAPTER_STATUSES
    )


def _blocking_chapter_error_message(exc: Exception) -> str:
    text = str(exc).strip() or "章节访问失败。"
    return f"{text}已停止当前任务，未继续尝试后续章节。"


def safe_filename(name: str, *, max_length: int = 80) -> str:
    cleaned = _INVALID_FILENAME_RE.sub("_", name or "")
    cleaned = re.sub(r"\s+", " ", cleaned).strip(" .")
    if not cleaned:
        return "未命名"
    if cleaned.split(".")[0].upper() in _WINDOWS_RESERVED:
        cleaned = "_" + cleaned
    cleaned = cleaned[:max_length].rstrip(" .")
    return cleaned or "未命名"


def _truncate(text: str, limit: int = 500) -> str:
    text = (text or "").strip()
    if len(text) <= limit:
        return text
    return text[: limit - 1] + "…"


def _crawl_paused_message(book: dict[str, Any] | None) -> str:
    """暂停提示保留书名和已爬取数量，继续后也能接上前面的进度。"""
    if not book:
        return "已暂停，可随时继续"
    title = str(book.get("title") or "").strip()
    prefix = f"《{title}》" if title else ""
    total = int(book.get("total_chapters") or 0)
    if total > 0:
        crawled = int(book.get("crawled_chapters") or 0)
        return f"{prefix}已暂停 · 已爬取 {crawled}/{total} 章，可随时继续"
    return f"{prefix}已暂停，可随时继续"


def _validate_interval_seconds(value: Any, label: str = "请求间隔") -> float:
    if isinstance(value, bool) or value is None:
        raise ApiError(f"{label}必须是数字（单位：秒）。", 400)
    try:
        seconds = float(value)
    except (TypeError, ValueError) as exc:
        raise ApiError(f"{label}必须是数字（单位：秒）。", 400) from exc
    if not math.isfinite(seconds) or seconds < 0:
        raise ApiError(f"{label}必须是大于等于 0 的数字（单位：秒）。", 400)
    if seconds > MAX_REQUEST_INTERVAL:
        raise ApiError(f"{label}不能超过 {int(MAX_REQUEST_INTERVAL)} 秒。", 400)
    return seconds


def _validate_positive_int(value: Any, label: str = "不合规章节字数") -> int:
    """校验正整数设置；接受 JSON 整数或纯数字字符串，拒绝布尔值与小数。"""
    if isinstance(value, bool) or value is None:
        raise ApiError(f"{label}必须是正整数。", 400)
    if isinstance(value, int):
        number = value
    elif isinstance(value, float):
        if not math.isfinite(value) or not value.is_integer():
            raise ApiError(f"{label}必须是正整数。", 400)
        number = int(value)
    elif isinstance(value, str) and re.fullmatch(r"[0-9]+", value.strip()):
        number = int(value.strip())
    else:
        raise ApiError(f"{label}必须是正整数。", 400)
    if number <= 0:
        raise ApiError(f"{label}必须是正整数。", 400)
    return number


def _validate_chapter_heading(
    value: Any, label: str, *, allow_empty: bool = False
) -> str:
    """校验阅读修改中提交的卷名 / 章节名。"""
    if not isinstance(value, str):
        raise ApiError(f"{label}不能为空。", 400)
    text = value.replace("\r\n", "\n").replace("\r", "\n").strip()
    if not text and not allow_empty:
        raise ApiError(f"{label}不能为空。", 400)
    if "\n" in text:
        raise ApiError(f"{label}不能包含换行。", 400)
    return text


_INSERT_CHAPTER_NUMBER_RE = re.compile(
    r"^\s*第\s*(?P<num>[0-9０-９零〇一二三四五六七八九十百千万萬两兩"
    r"壹贰貳叁參肆伍陆陸柒捌玖拾佰仟]+)\s*(?P<unit>[章回节節话話])"
)


def _insert_auto_chapter_title(
    anchor_title: str, delta: int, fallback_number: int
) -> str:
    """按 anchor 章节名里的编号 ± delta 生成新章节名。

    没有可解析的「第X章」编号（例如楔子、番外）时，改用页面的章节序号。
    数字样式尽量和原文保持一致：中文数字、全角数字或阿拉伯数字。
    """
    match = _INSERT_CHAPTER_NUMBER_RE.match(anchor_title or "")
    raw = match.group("num") if match else ""
    value = parse_number(raw) if raw else None
    if match is None or value is None:
        return f"第{int(fallback_number) + delta}章"
    return (
        f"第{format_number_like(value + delta, raw)}"
        f"{match.group('unit')}"
    )


def _parse_inserted_chapter_blocks(text: str) -> list[dict[str, Any]]:
    """把粘贴的文本按顺序拆成卷块 / 章节块。

    - 第一行是「第X卷」「第X章」这类标题时，按标题逐段切开；卷标题
      只记录在后面第一个章节块的归属里；
    - 第一行不是标题时，整段都当作没有章节标题的正文，由调用方自动命名；
    - 卷标题后面、下一章标题之前的正文也会成为一章（同样自动命名）。
    """
    lines = text.split("\n")
    first = next((line.strip() for line in lines if line.strip()), "")
    if not first:
        return []
    if _local_heading_kind(first) is None:
        return [{"kind": "chapter", "title": None, "content": text.strip()}]

    blocks: list[dict[str, Any]] = []
    current: dict[str, Any] | None = None
    for raw in lines:
        stripped = raw.strip()
        if stripped:
            kind = _local_heading_kind(stripped)
            if kind == "volume":
                blocks.append({"kind": "volume", "title": stripped})
                current = None
                continue
            if kind == "chapter":
                current = {
                    "kind": "chapter",
                    "title": stripped,
                    "lines": [],
                }
                blocks.append(current)
                continue
        if current is None:
            if stripped and blocks and blocks[-1]["kind"] == "volume":
                current = {
                    "kind": "chapter",
                    "title": None,
                    "lines": [],
                }
                blocks.append(current)
            elif not stripped:
                continue
            else:
                # 理论上到不了这里（第一行必须是标题）；保底把它归进一个新的
                # 无标题章节，避免丢失粘贴的正文。
                current = {"kind": "chapter", "title": None, "lines": []}
                blocks.append(current)
        current["lines"].append(raw.rstrip())

    result: list[dict[str, Any]] = []
    for block in blocks:
        if block["kind"] == "volume":
            result.append(block)
            continue
        content = "\n".join(block.pop("lines", [])).strip()
        if not content:
            title = block.get("title")
            if title:
                raise ApiError(
                    f"粘贴的章节「{title}」没有正文，需要同时包含章节标题和正文。",
                    400,
                )
            continue
        result.append(
            {
                "kind": "chapter",
                "title": block.get("title"),
                "content": content,
            }
        )
    return result


def _local_time_text(value: str | None = None) -> str:
    if value:
        try:
            moment = datetime.fromisoformat(value)
        except ValueError:
            moment = datetime.now(timezone.utc)
    else:
        moment = datetime.now(timezone.utc)
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return moment.astimezone().strftime("%Y-%m-%d %H:%M:%S")


class LibraryService:
    def __init__(
        self,
        settings: Settings,
        *,
        db: Database | None = None,
        fetcher: Fetcher | None = None,
        translator: Any | None = None,
        start_workers: bool = True,
    ) -> None:
        self.settings = settings
        self.data_dir = Path(settings.data_dir)
        self.books_dir = self.data_dir / "books"
        self.books_dir.mkdir(parents=True, exist_ok=True)
        self.preprocess_dir = (
            Path(settings.preprocess_dir)
            if settings.preprocess_dir is not None
            else Path(__file__).resolve().parent.parent / "deal_e_book"
        )
        self.db = db or Database(self.data_dir / "library.sqlite3")
        self.db.recover_interrupted()
        self._request_interval_default, self._request_interval_overrides = (
            self._load_request_interval_settings()
        )
        self._noncompliant_word_threshold = self._load_noncompliant_threshold()
        self.rate_limiter = DomainRateLimiter(
            default_interval=self._request_interval_default,
            intervals=self._request_interval_overrides,
        )
        self.fetcher = fetcher or Fetcher(
            settings.allowed_hosts,
            settings.user_agent,
            connect_timeout=settings.connect_timeout,
            read_timeout=settings.read_timeout,
            retries=settings.request_retries,
            delay=settings.request_delay,
            proxy_url=settings.proxy_url,
            rate_limiter=self.rate_limiter,
        )
        saved_provider = self.db.get_app_setting("translation_provider")
        self._translation_provider = (
            saved_provider
            if saved_provider in TRANSLATION_PROVIDER_IDS
            else DEFAULT_TRANSLATION_PROVIDER
        )
        if translator is not None:
            self.translator = translator
        else:
            self.translator = FallbackTranslator(
                {
                    PROVIDER_BAIDU: BaiduTranslator(
                        chunk_size=settings.translation_chunk_size,
                        delay=settings.translation_delay,
                        proxy_url=settings.proxy_url,
                        user_agent=settings.user_agent,
                        rate_limiter=self.rate_limiter,
                    ),
                    PROVIDER_BMCX: BmcxTranslator(
                        chunk_size=settings.translation_chunk_size,
                        delay=settings.translation_delay,
                        proxy_url=settings.proxy_url,
                        user_agent=settings.user_agent,
                        rate_limiter=self.rate_limiter,
                    ),
                    PROVIDER_LOCAL: LocalTranslator(
                        chunk_size=settings.translation_chunk_size,
                    ),
                },
                primary=self._translation_provider,
                chunk_size=settings.translation_chunk_size,
                delay=settings.translation_delay,
            )
        self._attach_rate_limiter(self.translator)
        self._stop_event = threading.Event()
        # 整本下载完成后自动判断繁简并开始翻译；测试里可以单独关闭。
        self.auto_translate_on_complete = True
        self._crawl_queue: queue.Queue[str | None] = queue.Queue()
        self._convert_queue: queue.Queue[str | None] = queue.Queue()
        self._state_lock = threading.RLock()
        # 每个爬取任务本次运行中最近几章完成的时间（time.monotonic），
        # 用于按最近 10 章的平均耗时估算剩余时间；暂停/继续或重试会重新计时。
        self._recent_chapter_finish: dict[str, list[float]] = {}
        self._threads: list[threading.Thread] = []
        self._shutdown_started = False
        self._browse_lock = threading.Lock()
        self._browse_categories_cache: tuple[float, list[BookCategory], str] | None = None
        self._browse_categories_ttl = 300.0
        self._rank_lock = threading.Lock()
        self._rank_types_cache: tuple[float, list[BookCategory], str] | None = None
        self._rank_types_ttl = 300.0
        # 老版本的简体正文只在整本 TXT 里。升级到分表结构后，把已有的
        # 简体文件逐章回填到 chapter_contents；原文本来就是简体的书
        # （original_simplified）不重复存一份。
        self._backfill_simplified_contents()
        if start_workers:
            self._start_workers()

    # ------------------------------------------------------------------ 请求间隔
    def _load_request_interval_settings(self) -> tuple[float, dict[str, float]]:
        default = float(self.settings.request_interval)
        if not math.isfinite(default) or default < 0:
            default = 0.0
        default = min(default, MAX_REQUEST_INTERVAL)
        raw_default = self.db.get_app_setting(_REQUEST_INTERVAL_DEFAULT_KEY)
        if raw_default is not None:
            try:
                parsed_default = float(raw_default)
            except (TypeError, ValueError):
                parsed_default = None
            if (
                parsed_default is not None
                and math.isfinite(parsed_default)
                and 0 <= parsed_default <= MAX_REQUEST_INTERVAL
            ):
                default = parsed_default
            else:
                logger.warning("数据库中的默认请求间隔设置无效，改用 %.2f 秒。", default)

        overrides: dict[str, float] = {}
        raw_overrides = self.db.get_app_setting(_REQUEST_INTERVAL_OVERRIDES_KEY)
        if raw_overrides:
            try:
                parsed = json.loads(raw_overrides)
            except (TypeError, ValueError):
                parsed = None
            if isinstance(parsed, dict):
                for raw_domain, raw_seconds in parsed.items():
                    domain = normalize_domain(raw_domain)
                    if not domain:
                        continue
                    try:
                        seconds = float(raw_seconds)
                    except (TypeError, ValueError):
                        continue
                    if not math.isfinite(seconds) or seconds < 0:
                        continue
                    overrides[domain] = min(seconds, MAX_REQUEST_INTERVAL)
            else:
                logger.warning("数据库中的域名请求间隔设置无效，已忽略。")
        return default, overrides

    def _attach_rate_limiter(self, translator: Any) -> None:
        providers = (
            list(translator.providers.values())
            if isinstance(translator, FallbackTranslator)
            else [translator]
        )
        for provider in providers:
            if (
                isinstance(provider, (BaiduTranslator, BmcxTranslator))
                and provider.rate_limiter is None
            ):
                provider.rate_limiter = self.rate_limiter

    def _translator_for_provider(self, provider: str) -> Any:
        """按这本书选定的接口选择转换器，不修改全局默认翻译设置。"""
        translator = self.translator
        if (
            isinstance(translator, FallbackTranslator)
            and provider in translator.providers
            and provider != translator.primary
        ):
            return translator.with_primary(provider)
        return translator

    def request_interval_settings(self) -> dict[str, Any]:
        with self._state_lock:
            default = self._request_interval_default
            overrides = dict(self._request_interval_overrides)
        known_hosts: list[str] = []
        for raw_host in (*self.settings.allowed_hosts, *_TRANSLATION_REQUEST_HOSTS):
            host = normalize_domain(raw_host)
            if host and host not in known_hosts:
                known_hosts.append(host)
        ordered = list(known_hosts)
        for host in sorted(overrides):
            if host not in known_hosts:
                ordered.append(host)
        return {
            "default_seconds": default,
            "domains": [
                {
                    "domain": host,
                    "seconds": overrides.get(host, default),
                    "override": host in overrides,
                    "known": host in known_hosts,
                }
                for host in ordered
            ],
        }

    def set_request_intervals(self, payload: Any) -> dict[str, Any]:
        if not isinstance(payload, dict):
            raise ApiError("请求内容格式不正确。", 400)
        with self._state_lock:
            default = self._request_interval_default
            if "default_seconds" in payload:
                default = _validate_interval_seconds(
                    payload.get("default_seconds"), "默认请求间隔"
                )
            overrides = dict(self._request_interval_overrides)
            raw_overrides = payload.get("overrides")
            if raw_overrides is None:
                raw_overrides = payload.get("domains")
            if raw_overrides is None:
                raw_overrides = payload.get("intervals")
            if raw_overrides is not None:
                overrides = self._parse_request_interval_overrides(raw_overrides)
            self.db.set_app_setting(
                _REQUEST_INTERVAL_DEFAULT_KEY, json.dumps(default)
            )
            self.db.set_app_setting(
                _REQUEST_INTERVAL_OVERRIDES_KEY,
                json.dumps(overrides, ensure_ascii=False, sort_keys=True),
            )
            self._request_interval_default = default
            self._request_interval_overrides = overrides
            self.rate_limiter.update(
                default_interval=default,
                intervals=overrides,
            )
            logger.info(
                "请求间隔已更新：默认 %.2f 秒，%d 个域名单独设置",
                default,
                len(overrides),
            )
            return self.request_interval_settings()

    @staticmethod
    def _parse_request_interval_overrides(raw: Any) -> dict[str, float]:
        pairs: list[tuple[Any, Any]] = []
        if isinstance(raw, dict):
            pairs = list(raw.items())
        elif isinstance(raw, list):
            for item in raw:
                if not isinstance(item, dict):
                    raise ApiError("域名规则格式不正确。", 400)
                pairs.append(
                    (
                        item.get("domain"),
                        item.get("seconds", item.get("interval")),
                    )
                )
        else:
            raise ApiError("域名规则格式不正确。", 400)
        overrides: dict[str, float] = {}
        for raw_domain, raw_seconds in pairs:
            domain = normalize_domain(raw_domain)
            if not domain:
                raise ApiError(f"域名格式不正确：{raw_domain!r}", 400)
            if domain in overrides:
                raise ApiError(f"域名重复：{domain}", 400)
            overrides[domain] = _validate_interval_seconds(
                raw_seconds, f"域名 {domain} 的请求间隔"
            )
        return overrides

    # ------------------------------------------------------------------ 不合规章节阈值
    def _load_noncompliant_threshold(self) -> int:
        raw_value = self.db.get_app_setting(_NONCOMPLIANT_THRESHOLD_KEY)
        if raw_value is None:
            return DEFAULT_NONCOMPLIANT_THRESHOLD
        try:
            return _validate_positive_int(raw_value)
        except ApiError:
            logger.warning(
                "数据库中的不合规章节字数设置无效，改用 %d 字。",
                DEFAULT_NONCOMPLIANT_THRESHOLD,
            )
            return DEFAULT_NONCOMPLIANT_THRESHOLD

    def chapter_settings(self) -> dict[str, Any]:
        with self._state_lock:
            threshold = self._noncompliant_word_threshold
        return {"noncompliant_word_threshold": threshold}

    def set_chapter_settings(self, payload: Any) -> dict[str, Any]:
        if not isinstance(payload, dict):
            raise ApiError("请求内容格式不正确。", 400)
        raw_value = payload.get("noncompliant_word_threshold")
        if raw_value is None:
            raw_value = payload.get("threshold")
        if raw_value is None:
            raise ApiError("请输入不合规章节字数（正整数）。", 400)
        threshold = _validate_positive_int(raw_value)
        with self._state_lock:
            self.db.set_app_setting(
                _NONCOMPLIANT_THRESHOLD_KEY, str(threshold)
            )
            self._noncompliant_word_threshold = threshold
            logger.info("不合规章节字数阈值已更新：%d 字", threshold)
            return self.chapter_settings()

    # ------------------------------------------------------------------ 预处理脚本
    def preprocess_settings(self) -> dict[str, Any]:
        """列出预处理脚本及说明，顺序和勾选状态从数据库读取。"""
        raw = self.db.get_app_setting(PREPROCESS_SETTINGS_KEY)
        scripts = compose_scripts(self.preprocess_dir, raw)
        usage = self.db.get_preprocess_script_usage()
        for item in scripts:
            stat = usage.get(item["name"], {})
            item["last_used_at"] = str(stat.get("last_used_at") or "")
            item["usage_count"] = int(stat.get("usage_count") or 0)
        # 左侧「全部脚本」按最近使用排序：最近使用过的在前，时间相同再按
        # 使用次数从多到少；没用过或都没记录时按文件名排。
        usage_order = sorted(item["name"] for item in scripts)
        usage_order.sort(
            key=lambda name: (
                str(usage.get(name, {}).get("last_used_at") or ""),
                int(usage.get(name, {}).get("usage_count") or 0),
            ),
            reverse=True,
        )
        return {
            "directory_name": self.preprocess_dir.name,
            "scripts": scripts,
            "usage_order": usage_order,
        }

    def set_preprocess_settings(self, payload: Any) -> dict[str, Any]:
        """保存预处理脚本的顺序和勾选状态（未传的脚本保持原状态排在后面）。"""
        if not isinstance(payload, dict):
            raise ApiError("请求内容格式不正确。", 400)
        raw_scripts = payload.get("scripts")
        if not isinstance(raw_scripts, list):
            raise ApiError("请求内容格式不正确：缺少 scripts 列表。", 400)

        current = self.preprocess_settings()["scripts"]
        current_names = [item["name"] for item in current]
        known = set(current_names)
        current_enabled = {
            item["name"] for item in current if item.get("enabled")
        }

        provided: list[tuple[str, bool]] = []
        seen: set[str] = set()
        for item in raw_scripts:
            if not isinstance(item, dict):
                raise ApiError("预处理脚本列表格式不正确。", 400)
            name = item.get("name")
            enabled = item.get("enabled")
            if not isinstance(name, str) or not name:
                raise ApiError("预处理脚本名称格式不正确。", 400)
            if name not in known:
                raise ApiError(f"预处理脚本不存在：{name}", 400)
            if name in seen:
                raise ApiError(f"预处理脚本重复：{name}", 400)
            if not isinstance(enabled, bool):
                raise ApiError(f"预处理脚本「{name}」的勾选状态格式不正确。", 400)
            seen.add(name)
            provided.append((name, enabled))

        order = [name for name, _enabled in provided] + [
            name for name in current_names if name not in seen
        ]
        enabled_names = [name for name, enabled in provided if enabled] + [
            name
            for name in current_names
            if name not in seen and name in current_enabled
        ]
        with self._state_lock:
            self.db.set_app_setting(
                PREPROCESS_SETTINGS_KEY, serialize_settings(order, enabled_names)
            )
        logger.info(
            "预处理脚本设置已更新：启用 %d 个，共 %d 个脚本",
            len(enabled_names),
            len(order),
        )
        return self.preprocess_settings()

    def _preprocess_plan(self) -> list[str]:
        """读取设置，按保存顺序返回所有已勾选的预处理脚本名。"""
        raw = self.db.get_app_setting(PREPROCESS_SETTINGS_KEY)
        return enabled_script_names(self.preprocess_dir, raw)

    def _preprocess_title_text(
        self, text: str, names: list[str]
    ) -> tuple[str, int]:
        """解析 TXT 之前：只运行旧的字符串协议标题脚本（负责拆粘连标题等）。"""
        if not names:
            return text, 0
        legacy_title_names: list[str] = []
        with loaded_scripts(self.preprocess_dir, names) as scripts:
            for name, script in scripts:
                fields, legacy = script_target_info(script)
                if legacy and fields == list(TITLE_FIELDS):
                    legacy_title_names.append(name)
        if not legacy_title_names:
            return text, 0
        return apply_title_scripts_to_text(
            text, self.preprocess_dir, legacy_title_names
        )

    def _preprocess_chapter_contents(
        self, chapters: list[TextChapter], names: list[str]
    ) -> int:
        """解析之后：对内存里的章节运行其余脚本（新协议 + 旧正文协议）。

        新的结构化脚本拿到的是「卷 / 章 / 正文」数据，章与正文 1:1；
        旧的正文脚本仍然逐章接收正文行。返回累计修改的行数。
        """
        if not names:
            return 0
        deferred: list[tuple[str, Any]] = []
        with loaded_scripts(self.preprocess_dir, names) as scripts:
            for name, script in scripts:
                fields, legacy = script_target_info(script)
                if legacy and fields == list(TITLE_FIELDS):
                    continue  # 已经在解析之前对文本执行过
                deferred.append((name, script))
        if not deferred:
            return 0
        rows = rows_from_text_chapters(chapters)
        changed_total = 0
        for name, script in deferred:
            rows, changed = run_script_on_rows(name, script, rows)
            changed_total += changed
        apply_rows_to_text_chapters(chapters, rows)
        return changed_total

    def _record_preprocessed_book_runs(
        self,
        book_id: str,
        names: list[str],
        *,
        content_indexes: set[int] | None = None,
    ) -> None:
        """记为「这些脚本已经在这本书 / 这些章节上执行过」。

        上传 TXT / 爱下整本 TXT 在拆章前就执行了标题脚本，拆章后又直接对
        内存里的章节执行了正文脚本。写入书库后把执行时间记进脚本执行记录，
        用户随后再点「清洗所选电子书」时这些脚本就会被跳过、不重复清洗。
        ``content_indexes`` 是这次真正应用过正文脚本的章节 idx（None 表示
        所有有正文的章节）。
        """
        if not names:
            return
        title_names: list[str] = []
        content_names: list[str] = []
        with loaded_scripts(self.preprocess_dir, names) as scripts:
            for name, script in scripts:
                fields, _legacy = script_target_info(script)
                if set(fields) & set(TITLE_FIELDS):
                    title_names.append(name)
                if CONTENT_TARGET in fields:
                    content_names.append(name)
        if not title_names and not content_names:
            return
        ts = now_utc_precise()
        if title_names:
            self.db.save_title_script_runs(
                book_id, {name: ts for name in title_names}
            )
        if content_names:
            allowed = (
                {int(index) for index in content_indexes}
                if content_indexes is not None
                else None
            )
            rows = self.db.get_all_chapters(book_id, include_content=True)
            runs: list[tuple[int, str, str]] = []
            for row in rows:
                if (row.get("kind") or "chapter") == "volume":
                    continue
                if allowed is not None and int(row["idx"]) not in allowed:
                    continue
                if not str(row.get("content") or "").strip():
                    continue
                for name in content_names:
                    runs.append((int(row["id"]), name, ts))
            self.db.save_content_script_runs(runs)

    def text_tools(self, action: str, payload: dict) -> dict:
        from .text_tools import run

        if action == "replace":
            with self._state_lock:
                return run(self, action, payload)
        return run(self, action, payload)

    def clean_books_with_preprocess(self, payload: Any) -> dict[str, Any]:
        """用当前勾选的预处理脚本清洗选中的电子书（卷 / 章 / 正文）。

        新协议（get_target 返回列表）脚本按作用域一次拿到整本书的数据：
        只清洗卷时一卷一条数据，否则一章一条数据（卷标题按章重复，章节与
        正文 1:1），do_clean 必须返回同数量的数据。旧协议的标题脚本仍按整本
        书标题调用、正文脚本仍逐章调用。
        每章正文 / 章节名 / 卷名分别记录最后修改时间，每个脚本也记录最后
        执行时间；脚本执行时间比对应修改时间新就跳过（已是最新结果）。
        """
        if not isinstance(payload, dict):
            raise ApiError("请求内容格式不正确。", 400)
        raw_ids = payload.get("book_ids")
        if not isinstance(raw_ids, list) or not raw_ids:
            raise ApiError("请先勾选要清洗的电子书。", 400)
        book_ids: list[str] = []
        for raw in raw_ids:
            if not isinstance(raw, str) or not raw.strip():
                raise ApiError("电子书 ID 格式不正确。", 400)
            if raw not in book_ids:
                book_ids.append(raw)
        try:
            plan = self._preprocess_plan()
        except PreprocessError as exc:
            raise ApiError(f"预处理脚本无法使用：{exc}", 400) from exc
        if not plan:
            raise ApiError(
                "请先在「设置 → 预处理脚本」中勾选至少一个脚本。", 400
            )

        with self._state_lock:
            books: list[dict[str, Any]] = []
            for book_id in book_ids:
                book = self.db.get_book(book_id)
                if not book:
                    raise ApiError(f"电子书不存在：{book_id}", 404)
                books.append(book)

            results: list[dict[str, Any]] = []
            errors: list[dict[str, Any]] = []
            prepared: list[dict[str, Any]] = []
            pending_runs: list[dict[str, Any]] = []
            try:
                with loaded_scripts(self.preprocess_dir, plan) as loaded:
                    script_infos = []
                    for name, script in loaded:
                        fields, legacy = script_target_info(script)
                        script_infos.append((name, script, fields, legacy))
                    for book in books:
                        book_id = str(book["id"])
                        book_title = str(book.get("title") or "")
                        active = self.db.active_tasks_for_book(book_id)
                        if active:
                            kind = active[0]["kind"]
                            label = "爬取" if kind == "crawl" else "简体转换"
                            errors.append(
                                {
                                    "book_id": book_id,
                                    "title": book_title,
                                    "error": (
                                        f"这本书有{label}任务正在进行中，"
                                        "暂时不能清洗。"
                                    ),
                                }
                            )
                            continue
                        original_rows = self.db.get_all_chapters(
                            book_id, include_content=True
                        )
                        rows = [dict(row) for row in original_rows]
                        title_runs = self.db.get_title_script_runs(book_id)
                        content_runs = self.db.get_content_script_runs(book_id)
                        summary = {
                            "book_id": book_id,
                            "title": book_title,
                            "changed_lines": 0,
                            "title_changed_lines": 0,
                            "content_changed_lines": 0,
                            "scripts": list(plan),
                            "executed_scripts": [],
                            "skipped_scripts": [],
                            "skipped_title_scripts": [],
                            "skipped_content_script_runs": 0,
                        }
                        results.append(summary)
                        if not rows:
                            continue
                        old_signature = [
                            (
                                row.get("idx"),
                                row.get("title"),
                                row.get("kind"),
                                row.get("content"),
                                row.get("word_count"),
                                row.get("volume_title_override"),
                            )
                            for row in rows
                        ]
                        title_changed = 0
                        content_changed = 0
                        executed_scripts: list[str] = []
                        executed_title_names: list[str] = []
                        content_run_updates: list[tuple[int, str, str]] = []
                        legacy_content_pairs: list[tuple[int, str]] = []
                        structured_content_pairs: list[tuple[int, str]] = []
                        for name, script, fields, legacy in script_infos:
                            fields_set = set(fields)
                            is_legacy_title = legacy and fields == list(TITLE_FIELDS)
                            is_legacy_content = legacy and fields == [CONTENT_TARGET]
                            if is_legacy_title:
                                # 旧的 "title" 协议：整本书卷 / 章标题按顺序一次传入。
                                last_run = title_runs.get(name)
                                latest_title_update = max(
                                    (
                                        str(row.get("title_updated_at") or "")
                                        for row in rows
                                    ),
                                    default="",
                                )
                                if (
                                    last_run
                                    and latest_title_update
                                    and last_run > latest_title_update
                                ):
                                    summary["skipped_title_scripts"].append(name)
                                    continue
                                titles = [
                                    str(row.get("title") or "") for row in rows
                                ]
                                new_titles, changed = run_loaded_scripts(
                                    [(name, script)], titles
                                )
                                title_changed += changed
                                if new_titles != titles:
                                    rows = rewrite_rows_for_titles(
                                        rows,
                                        new_titles,
                                        book_id=book_id,
                                        changed_at=now_utc_precise(),
                                    )
                                    _sync_volume_titles(rows)
                                if name not in executed_scripts:
                                    executed_scripts.append(name)
                                if name not in executed_title_names:
                                    executed_title_names.append(name)
                                continue
                            if is_legacy_content:
                                # 旧的 "content" 协议：逐章传入正文行，逐章跳过。
                                for row in rows:
                                    if (row.get("kind") or "chapter") == "volume":
                                        continue
                                    content = row.get("content")
                                    if not content or not content.strip():
                                        continue
                                    lines = content_lines(content)
                                    if not lines:
                                        continue
                                    chapter_id = int(row["id"])
                                    chapter_runs = content_runs.get(chapter_id, {})
                                    last_run = chapter_runs.get(name)
                                    updated_at = str(
                                        row.get("content_updated_at") or ""
                                    )
                                    if (
                                        last_run
                                        and updated_at
                                        and last_run > updated_at
                                    ):
                                        summary[
                                            "skipped_content_script_runs"
                                        ] += 1
                                        continue
                                    cleaned, changed = run_loaded_scripts(
                                        [(name, script)], lines
                                    )
                                    content_changed += changed
                                    new_content = "\n\n".join(cleaned)
                                    if new_content != content:
                                        row["content"] = new_content
                                        row["word_count"] = len(
                                            re.sub(r"\s", "", new_content)
                                        )
                                        row["content_updated_at"] = (
                                            now_utc_precise()
                                        )
                                    if name not in executed_scripts:
                                        executed_scripts.append(name)
                                    legacy_content_pairs.append(
                                        (chapter_id, name)
                                    )
                                continue

                            # ---- 新协议（get_target 返回字段列表）：整本书一次调用
                            touches_title = bool(fields_set & set(TITLE_FIELDS))
                            touches_content = CONTENT_TARGET in fields_set
                            skip = True
                            if touches_title:
                                relevant: list[str] = []
                                if TITLE_LEVEL_1_TARGET in fields_set:
                                    relevant += [
                                        str(row.get("title_updated_at") or "")
                                        for row in rows
                                        if (row.get("kind") or "chapter")
                                        == "volume"
                                    ]
                                if TITLE_LEVEL_2_TARGET in fields_set:
                                    relevant += [
                                        str(row.get("title_updated_at") or "")
                                        for row in rows
                                        if (row.get("kind") or "chapter")
                                        != "volume"
                                    ]
                                if relevant:
                                    latest = max(relevant, default="")
                                    last_run = title_runs.get(name)
                                    if not (
                                        last_run and latest and last_run > latest
                                    ):
                                        skip = False
                            content_chapters = [
                                row
                                for row in rows
                                if (row.get("kind") or "chapter") != "volume"
                                and str(row.get("content") or "").strip()
                            ]
                            if touches_content:
                                fresh = all(
                                    (
                                        content_runs.get(int(row["id"]), {}).get(
                                            name
                                        )
                                        or ""
                                    )
                                    and str(row.get("content_updated_at") or "")
                                    and content_runs.get(
                                        int(row["id"]), {}
                                    ).get(name, "")
                                    > str(row.get("content_updated_at") or "")
                                    for row in content_chapters
                                )
                                if not fresh:
                                    skip = False
                            if skip:
                                if touches_title:
                                    summary["skipped_title_scripts"].append(name)
                                if touches_content:
                                    summary[
                                        "skipped_content_script_runs"
                                    ] += len(content_chapters)
                                continue
                            rows, changed = run_script_on_rows(
                                name,
                                script,
                                rows,
                                book_id=book_id,
                                changed_at=now_utc_precise(),
                            )
                            if touches_content and not touches_title:
                                content_changed += changed
                            else:
                                title_changed += changed
                            if name not in executed_scripts:
                                executed_scripts.append(name)
                            if (
                                touches_title
                                and name not in executed_title_names
                            ):
                                executed_title_names.append(name)
                            if touches_content:
                                for row in rows:
                                    if (row.get("kind") or "chapter") == "volume":
                                        continue
                                    if not str(row.get("content") or "").strip():
                                        continue
                                    if row.get("id") is not None:
                                        structured_content_pairs.append(
                                            (int(row["id"]), name)
                                        )

                        # 统一在全部脚本跑完后记执行时间，避免同一轮里后面的脚本
                        # 改了标题 / 正文又让前面的脚本下一次重跑。
                        title_run_updates: dict[str, str] = {}
                        if executed_title_names:
                            finished_at = now_utc_precise()
                            title_run_updates = {
                                name: finished_at
                                for name in executed_title_names
                            }
                        all_content_pairs = [
                            *legacy_content_pairs,
                            *structured_content_pairs,
                        ]
                        if all_content_pairs:
                            finished_at = now_utc_precise()
                            content_run_updates.extend(
                                (chapter_id, name, finished_at)
                                for chapter_id, name in all_content_pairs
                            )
                        new_signature = [
                            (
                                row.get("idx"),
                                row.get("title"),
                                row.get("kind"),
                                row.get("content"),
                                row.get("word_count"),
                                row.get("volume_title_override"),
                            )
                            for row in rows
                        ]
                        summary["title_changed_lines"] = title_changed
                        summary["content_changed_lines"] = content_changed
                        summary["changed_lines"] = title_changed + content_changed
                        summary["executed_scripts"] = executed_scripts
                        summary["skipped_scripts"] = [
                            name for name in plan if name not in executed_scripts
                        ]
                        if new_signature != old_signature:
                            prepared.append(
                                {"book": book, "rows": rows, "summary": summary}
                            )
                        if title_run_updates or content_run_updates:
                            pending_runs.append(
                                {
                                    "book_id": book_id,
                                    "title_runs": title_run_updates,
                                    "content_runs": content_run_updates,
                                }
                            )
            except PreprocessError as exc:
                raise ApiError(f"预处理脚本执行失败：{exc}", 400) from exc

            backup_dir: Path | None = None
            requeue_after_clean: list[tuple[str, str | None, dict[str, Any]]] = []
            if prepared:
                backup_dir = self._backup_before_preprocess(
                    [item["book"] for item in prepared]
                )
                for item in prepared:
                    book = item["book"]
                    book_id = str(book["id"])
                    book_title = str(book.get("title") or "")
                    before = self.db.get_book(book_id) or book
                    # 清洗前已经生成过译文版简体：原文改完后旧译文失效，但
                    # 不应让用户看到「转为简体」再手工点一次，清洗结束后
                    # 会自动用同一个翻译接口重新生成。
                    had_translated_simplified = (
                        self._book_simplified_ready(before)
                        and not int(before.get("original_simplified") or 0)
                    )
                    previous_provider = before.get("simplified_provider")
                    self.db.replace_chapters(book_id, item["rows"])
                    simplified_invalidated = self._invalidate_simplified(book_id)
                    pending = self.db.get_pending_chapters(book_id)
                    after = self.db.get_book(book_id) or before
                    if pending and after.get("status") == "completed":
                        self.db.update_book(
                            book_id,
                            status="partial",
                            error=_truncate(
                                f"还有 {len(pending)} 章未获取，"
                                "可点击「继续爬取」或使用「补救」补充。"
                            ),
                            completed_at=None,
                        )
                    elif (
                        not pending
                        and after.get("status") in ("partial", "failed")
                        and int(after.get("crawled_chapters") or 0) > 0
                    ):
                        self.db.update_book(
                            book_id,
                            status="completed",
                            error=None,
                            completed_at=after.get("completed_at") or now_utc(),
                        )
                    item["summary"]["simplified_invalidated"] = simplified_invalidated
                    if simplified_invalidated and had_translated_simplified:
                        requeue_after_clean.append(
                            (book_id, previous_provider, item["summary"])
                        )
                logger.info(
                    "预处理清洗完成：%d 本书，共修改 %d 行文本",
                    len(prepared),
                    sum(int(item["summary"]["changed_lines"]) for item in prepared),
                )
            # 执行记录要等 replace_chapters（会沿用 id 接回旧记录）之后再写，
            # 没有改动、只跑了脚本的书也要记下「脚本最后执行时间」。
            for item in pending_runs:
                self.db.save_title_script_runs(
                    str(item["book_id"]), item["title_runs"]
                )
                self.db.save_content_script_runs(item["content_runs"])
            requeued = 0
            if self.auto_translate_on_complete:
                for book_id, previous_provider, summary in requeue_after_clean:
                    try:
                        outcome = self.request_simplify(
                            book_id,
                            provider=(
                                previous_provider
                                if previous_provider in TRANSLATION_PROVIDER_IDS
                                else None
                            ),
                        )
                    except ApiError as exc:
                        logger.warning(
                            "预处理清洗后无法自动重新转换简体：%s %s",
                            book_id,
                            exc.message,
                        )
                        continue
                    if outcome.get("type") == "queued":
                        summary["simplified_requeued"] = True
                        summary["simplified_requeue_task"] = outcome["task"]["id"]
                        requeued += 1
            if requeued:
                logger.info(
                    "预处理清洗后已自动重新开始简体转换：%d 本", requeued
                )
            return {
                "ok": True,
                "results": results,
                "errors": errors,
                "simplified_requeued": requeued,
                "backup_dir": (
                    backup_dir.relative_to(self.data_dir).as_posix()
                    if backup_dir is not None
                    else None
                ),
            }

    def _backup_before_preprocess(
        self, books: list[dict[str, Any]]
    ) -> Path | None:
        """清洗真实书库前备份数据库和受影响书籍的 TXT。"""
        if not books:
            return None
        try:
            with snapshot_directory(self.data_dir / "backups" / "preprocess") as backup_dir:
                source = sqlite3.connect(str(self.db.path), timeout=15.0)
                destination = sqlite3.connect(str(backup_dir / "library.sqlite3"))
                try:
                    source.backup(destination)
                finally:
                    destination.close()
                    source.close()
                copied: list[str] = []
                for book in books:
                    book_id = str(book["id"])
                    relative_files: list[str] = []
                    for key in ("original_file", "simplified_file"):
                        relative = book.get(key)
                        if relative and str(relative) not in relative_files:
                            relative_files.append(str(relative))
                    for name in (
                        ".simplified.partial.txt",
                        ".simplified.checkpoint.json",
                    ):
                        relative_files.append(f"books/{book_id}/{name}")
                    for relative in relative_files:
                        try:
                            source_path = self._abs_path(relative)
                        except ApiError:
                            continue
                        if not source_path.is_file():
                            continue
                        destination_path = backup_dir / relative
                        destination_root = backup_dir.resolve()
                        if destination_root not in destination_path.resolve().parents:
                            continue
                        destination_path.parent.mkdir(parents=True, exist_ok=True)
                        shutil.copy2(source_path, destination_path)
                        copied.append(relative)
                manifest = {
                    "created_at": datetime.now().isoformat(timespec="seconds"),
                    "source_data_dir": str(self.data_dir),
                    "books": [
                        {"id": str(book["id"]), "title": book.get("title") or ""}
                        for book in books
                    ],
                    "files": sorted(set(copied)),
                    "restore": (
                        "先停止服务，再把本目录的 library.sqlite3 和 books/ 覆盖回数据目录。"
                        "覆盖前请备份当前数据。"
                    ),
                }
                write_manifest(backup_dir, manifest)
            logger.info("预处理清洗前已备份：%s", backup_dir)
            return backup_dir
        except Exception as exc:  # noqa: BLE001
            logger.exception("预处理清洗前备份失败")
            raise ApiError(
                f"清洗前备份书库失败，已取消本次清洗：{exc}", 500
            ) from exc

    # ------------------------------------------------------------------ 生命周期
    def _start_workers(self) -> None:
        for index in range(max(1, self.settings.crawl_workers)):
            thread = threading.Thread(
                target=self._crawl_worker,
                name=f"ebook-crawl-{index + 1}",
                daemon=True,
            )
            thread.start()
            self._threads.append(thread)
        convert_thread = threading.Thread(
            target=self._convert_worker,
            name="ebook-convert",
            daemon=True,
        )
        convert_thread.start()
        self._threads.append(convert_thread)

    def shutdown(self, wait: bool = True, timeout: float = 5.0) -> None:
        with self._state_lock:
            if not self._shutdown_started:
                self._shutdown_started = True
                self._stop_event.set()
                for _ in range(max(1, self.settings.crawl_workers)):
                    self._crawl_queue.put(None)
                self._convert_queue.put(None)
            threads = list(self._threads)
        if wait:
            for thread in threads:
                thread.join(timeout=timeout)

    def _crawl_worker(self) -> None:
        while not self._stop_event.is_set():
            try:
                task_id = self._crawl_queue.get(timeout=0.5)
            except queue.Empty:
                continue
            if task_id is None:
                self._crawl_queue.task_done()
                return
            try:
                self._run_crawl_task(task_id)
            except Exception:  # pragma: no cover - 最外层兜底
                logger.exception("爬取任务 %s 发生未捕获异常", task_id)
            finally:
                self._crawl_queue.task_done()

    def _convert_worker(self) -> None:
        while not self._stop_event.is_set():
            try:
                task_id = self._convert_queue.get(timeout=0.5)
            except queue.Empty:
                continue
            if task_id is None:
                self._convert_queue.task_done()
                return
            try:
                self._run_convert_task(task_id)
            except Exception:  # pragma: no cover - 最外层兜底
                logger.exception("转换任务 %s 发生未捕获异常", task_id)
            finally:
                self._convert_queue.task_done()

    # ------------------------------------------------------------------ 任务控制
    def _task_control(self, task_id: str) -> None:
        """在安全点检查任务状态，暂停/停止/服务关闭时抛出对应异常。"""
        if self._stop_event.is_set():
            raise TaskStopped()
        task = self.db.get_task(task_id)
        if task is None:
            raise TaskCancelled()
        if task["status"] == "paused":
            raise TaskPaused()
        if task["status"] == "cancelled":
            raise TaskCancelled()

    def _wait_task_control(self, task_id: str, seconds: float) -> None:
        """可被暂停、停止或服务关闭打断的等待。"""
        deadline = time.monotonic() + max(0.0, seconds)
        while True:
            self._task_control(task_id)
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return
            self._stop_event.wait(min(0.1, remaining))

    # ------------------------------------------------------------------ 路径工具
    def _abs_path(self, relative: str) -> Path:
        path = (self.data_dir / relative).resolve()
        data_root = self.data_dir.resolve()
        if path != data_root and data_root not in path.parents:
            raise ApiError("文件路径不合法", 400)
        return path

    # ------------------------------------------------------------------ 文本生成
    def _render_book_segments(
        self, chapters: list[dict[str, Any]]
    ) -> list[tuple[dict[str, Any], str]]:
        """按章节切分导出文本，返回 (章节, 该章节负责的文本段)。

        各段直接拼接后必须和 ``_render_book_text`` 的整本输出完全一致，
        这样简体转换才能以章节为断点保存进度，并在中断后从下一章继续。
        """
        return render_book_segments(chapters)

    def _render_book_text(
        self, book: dict[str, Any], chapters: list[dict[str, Any]]
    ) -> str:
        """生成正文 TXT：只写章节标题和正文，不写书名、来源等信息头。

        原先写在 TXT 开头的书名、作者、来源、爬取时间、爬取章节，现在只在
        电子书库的「查看」弹窗里展示。
        """
        return render_book_text(book, chapters)

    def _simplified_export_chapters(
        self, book_id: str, chapters: list[dict[str, Any]]
    ) -> list[dict[str, Any]]:
        """把数据库里的逐章简体正文组装成和原文导出同结构的章节行。

        标题用和章节列表相同的繁转简规则生成；没有简体正文的章节会把
        content 置空，交给 render_book_text 跳过。
        """
        stored = self.db.get_simplified_contents(book_id)
        rows: list[dict[str, Any]] = []
        for chapter in chapters:
            row = dict(chapter)
            row["title"] = (
                str(chapter.get("simplified_title") or "").strip()
                or traditional_to_simplified(
                    str(chapter.get("title") or "")
                )
            )
            if chapter.get("volume_title_override") is not None:
                row["volume_title_override"] = traditional_to_simplified(
                    str(chapter.get("volume_title_override") or "")
                )
            if (chapter.get("kind") or "chapter") == "volume":
                rows.append(row)
                continue
            if chapter.get("content") is None:
                row["content"] = None
            else:
                row["content"] = stored.get(int(chapter["idx"]))
            rows.append(row)
        return rows

    def _invalidate_simplified(self, book_id: str) -> bool:
        """编辑正文后让旧的简体缓存失效，返回是否确实清掉了一份简体版。

        原文本身就是简体的书（original_simplified=1）没有单独存简体正文：
        改完正文后重新判断一次，若仍是简体就恢复「已就绪」，否则用户会
        看到一个不该出现的「转为简体」按钮。
        """
        book = self.db.get_book(book_id)
        if not book:
            return False
        invalidated = book.get("simplified_status") not in (None, "none")
        was_original_simplified = bool(book.get("original_simplified"))
        self.db.clear_simplified_contents(book_id)
        self._clear_simplified_checkpoint(book_id)
        if (
            book.get("simplified_status") != "none"
            or book.get("simplified_file")
            or book.get("simplified_error")
            or book.get("simplified_progress")
            or book.get("simplified_provider")
        ):
            self.db.update_book(
                book_id,
                simplified_status="none",
                simplified_file=None,
                simplified_error=None,
                simplified_progress=0,
                simplified_provider=None,
            )
        if was_original_simplified:
            if self._book_original_is_simplified(book_id):
                self._mark_original_simplified(book_id)
                return False
            self.db.update_book(book_id, original_simplified=0)
        return invalidated

    # ------------------------------------------------------------------ 队列任务
    def _enqueue_crawl_locked(
        self,
        *,
        source_url: str,
        book_id: str | None = None,
        title: str | None = None,
        serial_status: str | None = None,
        message: str = "等待解析目录",
    ) -> dict[str, Any]:
        task = self.db.create_task(
            "crawl",
            book_id=book_id,
            source_url=source_url,
            title=title,
            serial_status=serial_status,
            message=message,
        )
        self._crawl_queue.put(task["id"])
        return task

    def _queue_resume_locked(self, book: dict[str, Any]) -> dict[str, Any]:
        title = str(book.get("title") or "").strip()
        prefix = f"《{title}》" if title else ""
        action = "准备检查更新" if book.get("status") == "completed" else "准备继续爬取"
        message = f"{prefix}{action}"
        return self._enqueue_crawl_locked(
            source_url=book.get("source_url") or book.get("directory_url") or "",
            book_id=book["id"],
            message=message,
        )

    def _queue_book_locked(
        self,
        normalized_url: str,
        *,
        title: str | None = None,
        serial_status: Any = None,
    ) -> dict[str, Any]:
        target_url = canonical_book_start_url(normalized_url)
        hint = normalize_serial_status(serial_status)
        existing = self.db.find_book_by_source(target_url) or self.db.find_book_by_directory(
            target_url
        )
        if existing:
            active = self.db.active_tasks_for_book(existing["id"])
            if active:
                raise ApiError(
                    f"《{existing['title']}》已有任务正在进行中，请等待完成后再试。", 409
                )
            if hint and existing.get("serial_status") in (None, "", "unknown"):
                self.db.update_book(existing["id"], serial_status=hint)
            task = self._queue_resume_locked(existing)
            return {
                "type": "queued",
                "task": task,
                "resumed": True,
                "update_check": existing["status"] == "completed",
            }

        active = self.db.active_tasks_for_source(target_url)
        if active:
            raise ApiError("这个链接已有任务正在进行中，请等待完成。", 409)
        task = self._enqueue_crawl_locked(
            source_url=target_url, title=title, serial_status=hint or None
        )
        return {"type": "queued", "task": task, "resumed": False, "update_check": False}

    def _merge_directory_chapters(
        self, book: dict[str, Any], directory: BookDirectory
    ) -> int:
        """把目录里新增的章节追加到本地，绝不覆盖已有章节。"""
        existing = self.db.get_all_chapters(book["id"], include_content=False)
        existing_urls = {str(row.get("url") or "") for row in existing}
        existing_volume_titles = {
            str(row.get("title") or "")
            for row in existing
            if (row.get("kind") or "chapter") == "volume"
        }
        used_indexes = {int(row["idx"]) for row in existing}
        next_index = max(used_indexes, default=0) + 1
        additions: list[dict[str, Any]] = []
        for chapter in directory.chapters:
            kind = getattr(chapter, "kind", "chapter") or "chapter"
            if kind == "volume":
                title = str(chapter.title or "").strip()
                if not title or title in existing_volume_titles:
                    continue
                idx = int(chapter.index)
                if idx <= 0 or idx in used_indexes:
                    idx = next_index
                next_index = max(next_index, idx + 1)
                additions.append(
                    {
                        "idx": idx,
                        "title": title,
                        "url": "",
                        "kind": "volume",
                    }
                )
                existing_volume_titles.add(title)
                used_indexes.add(idx)
                continue
            url = str(chapter.url or "")
            if not url or url in existing_urls:
                continue
            idx = int(chapter.index)
            if idx <= 0 or idx in used_indexes:
                idx = next_index
            next_index = max(next_index, idx + 1)
            additions.append(
                {
                    "idx": idx,
                    "title": chapter.title,
                    "url": url,
                    "kind": kind,
                }
            )
            existing_urls.add(url)
            used_indexes.add(idx)
        if not additions:
            return 0
        return self.db.add_chapters(book["id"], additions)

    def _prepare_existing_book_update(
        self, book: dict[str, Any], directory: BookDirectory
    ) -> tuple[dict[str, Any], int, int]:
        with self._state_lock:
            current = self.db.get_book(book["id"]) or book
            added = self._merge_directory_chapters(current, directory)
            changes: dict[str, Any] = {}
            if not current.get("author") and directory.author:
                changes["author"] = directory.author
            if not current.get("title") and directory.title:
                changes["title"] = directory.title
            if not current.get("intro") and directory.intro:
                changes["intro"] = directory.intro
            if not current.get("published_at") and directory.published_at:
                changes["published_at"] = directory.published_at
            serial_status = normalize_serial_status(directory.serial_status)
            if serial_status and current.get("serial_status") != serial_status:
                changes["serial_status"] = serial_status
            if added and current.get("status") == "completed":
                changes.update(status="partial", error=None, completed_at=None)
            if changes:
                self.db.update_book(current["id"], **changes)
            if added:
                self._invalidate_simplified(current["id"])
            current = self.db.get_book(current["id"]) or current
            pending_count = len(self.db.get_pending_chapters(current["id"]))
            return current, added, pending_count

    def _resume_existing_book(
        self, task_id: str, book: dict[str, Any], directory: BookDirectory
    ) -> None:
        current, added, pending_count = self._prepare_existing_book_update(
            book, directory
        )
        if pending_count == 0:
            if current.get("status") == "completed":
                if current.get("error"):
                    self.db.update_book(current["id"], error=None)
                message = f"《{current['title']}》没有发现新章节，本地书库已是最新。"
                self.db.finish_task(task_id, status="completed", message=message)
                logger.info(message)
                # 旧书第一次检查更新时补做繁简判断 / 自动翻译。
                self._after_crawl_completed(current["id"])
            else:
                self._finalize_crawl(task_id, current["id"], [])
            return
        if added:
            self.db.update_task(
                task_id,
                message=f"《{current['title']}》发现 {added} 个新章节，准备继续爬取",
            )
        self._crawl_book(task_id, current)

    # ------------------------------------------------------------------ 爱下电子书
    @staticmethod
    def _decode_ixdzs_txt(data: bytes) -> str:
        for encoding in ("utf-8-sig", "utf-8", "gb18030", "gbk"):
            try:
                return data.decode(encoding)
            except UnicodeDecodeError:
                continue
        return data.decode("gb18030", errors="replace")

    @classmethod
    def _unpack_ixdzs_zip(cls, content: bytes) -> tuple[str, str]:
        """解开爱下电子书的 TXT 压缩包，返回 (文本, 压缩包内文件名)。"""
        try:
            archive = zipfile.ZipFile(io.BytesIO(content))
        except zipfile.BadZipFile as exc:
            raise ParseError("下载到的 TXT 压缩包无法打开。") from exc
        with archive:
            members = [
                info
                for info in archive.infolist()
                if not info.is_dir() and not info.filename.startswith("__MACOSX")
            ]
            if not members:
                raise ParseError("TXT 压缩包里没有任何文件。")
            members.sort(
                key=lambda info: (
                    not info.filename.lower().endswith(".txt"),
                    info.filename,
                )
            )
            info = members[0]
            data = archive.read(info)
        return cls._decode_ixdzs_txt(data), info.filename

    def _read_ixdzs_book(
        self, read_url: str
    ) -> tuple[Any, str, str, str]:
        """读取作品页里的 TXT 下载按钮，下载并解开压缩包里的 TXT 原文。"""
        fetched = self.fetcher.get(read_url, referer="https://ixdzs8.com/")
        info = parse_ixdzs_book_page(fetched.text, fetched.url)
        if not info.download_url:
            raise ParseError("作品页里没有找到 TXT 下载按钮。")
        archive = self._download_ixdzs_archive(
            info.download_url, referer=fetched.url
        )
        text, filename = self._unpack_ixdzs_zip(archive.content)
        return info, fetched.url, text, filename

    def _download_ixdzs_archive(self, download_url: str, *, referer: str):
        """下载 TXT 压缩包。

        爱下电子书的 ``/down?id=...&type=zip`` 不直接返回文件，而是返回
        302 并在 ``Location`` 响应头里给出 ``down*.ixdzs8.com`` 上的 ZIP
        地址。这里显式读取 ``Location`` 后再请求，避免依赖 HTTP 客户端
        自动跟随重定向（不同客户端对跨域名跳转的处理并不一致）。
        """
        current_url = download_url
        max_hops = 5
        for _ in range(max_hops + 1):
            result = self.fetcher.get_bytes(
                current_url, referer=referer, follow_redirects=False
            )
            if result.status_code not in (301, 302, 303, 307, 308):
                return result
            location = (result.location or "").strip()
            if not location:
                raise FetchError(
                    f"下载地址返回 HTTP {result.status_code}，"
                    "但响应头里没有 Location。"
                )
            target = urljoin(result.url or current_url, location)
            if target == current_url:
                raise FetchError("下载地址发生了重定向循环。")
            current_url = target
        raise FetchError("下载地址重定向次数过多。")

    def _ixdzs_structure_matches(
        self, book_id: str, chapters: list[TextChapter]
    ) -> bool:
        """判断已存书库里的卷 / 章结构和这次解析出来的是否一致。"""
        rows = self.db.get_all_chapters(book_id, include_content=False)
        if len(rows) != len(chapters):
            return False
        for row, chapter in zip(rows, chapters):
            if int(row["idx"]) != int(chapter.index):
                return False
            if (row.get("kind") or "chapter") != chapter.kind:
                return False
            if str(row.get("title") or "").strip() != chapter.title.strip():
                return False
        return True

    def _rebuild_ixdzs_chapters(
        self,
        book_id: str,
        chapters: list[TextChapter],
        chapter_urls: list[str],
        *,
        keyword_applied: bool,
        keywords: list[str],
    ) -> dict[str, Any]:
        """旧版结构（没有卷 / 章区分）重新整理成新结构，尽量保留已有正文。"""
        old_rows = self.db.get_all_chapters(book_id, include_content=True)
        by_key: dict[tuple[str, str], list[dict[str, Any]]] = {}
        by_title: dict[str, list[dict[str, Any]]] = {}
        for row in old_rows:
            title = str(row.get("title") or "").strip()
            by_key.setdefault(
                ((row.get("kind") or "chapter"), title), []
            ).append(row)
            by_title.setdefault(title, []).append(row)

        now = now_utc()
        rows: list[dict[str, Any]] = []
        for chapter, url in zip(chapters, chapter_urls):
            content = chapter.content
            crawled_at: str | None = None
            volume_override = None
            if chapter.kind == "volume":
                content = ""
            else:
                title = chapter.title.strip()
                candidates = by_key.get(("chapter", title)) or by_title.get(
                    title
                ) or []
                old = candidates.pop(0) if candidates else None
                if old is not None and old.get("content"):
                    content = str(old["content"])
                    crawled_at = old.get("crawled_at")
                if old is not None:
                    volume_override = old.get("volume_title_override")
            if keyword_applied:
                content, _removed = _replace_blocked_keywords(content, keywords)
            word_count = len(re.sub(r"\s", "", content))
            rows.append(
                {
                    "idx": int(chapter.index),
                    "title": chapter.title,
                    "url": url,
                    "kind": chapter.kind,
                    "content": content,
                    "word_count": word_count,
                    "crawled_at": crawled_at or now,
                    "volume_title_override": volume_override,
                }
            )
        self.db.replace_chapters(book_id, rows)
        if keyword_applied:
            for row in rows:
                self.db.mark_chapter_keyword_applied(book_id, row["idx"])
            self.db.mark_book_keyword_applied(book_id)
        return self.db.get_book(book_id) or {}

    def _run_ixdzs_crawl_task(
        self,
        task_id: str,
        book: dict[str, Any] | None,
        source_url: str,
        *,
        serial_hint: str = "",
    ) -> None:
        """爱下电子书整本下载：作品页 → TXT 压缩包 → 按缩进拆章保存。"""
        book_id: str | None = book["id"] if book else None
        read_url = canonical_book_start_url(
            source_url
            or (book or {}).get("directory_url")
            or (book or {}).get("source_url")
            or ""
        )
        if not read_url:
            self.db.finish_task(
                task_id,
                status="failed",
                message="任务无法开始",
                error="缺少作品页链接。",
            )
            return
        try:
            title = str((book or {}).get("title") or "")
            self.db.update_task(
                task_id,
                message=(
                    f"《{title}》正在读取作品页和 TXT 下载地址…"
                    if title
                    else "正在读取爱下电子书作品页和 TXT 下载地址…"
                ),
            )
            self._task_control(task_id)
            info, final_read_url, text, filename = self._read_ixdzs_book(read_url)
            self._task_control(task_id)
            serial_status = (
                normalize_serial_status(info.status) or serial_hint
            )

            directory_url = canonical_book_start_url(final_read_url) or read_url
            with self._state_lock:
                if book_id is None:
                    existing = self.db.find_book_by_directory(directory_url)
                    if existing:
                        book = existing
                        book_id = existing["id"]
                        self.db.update_task(task_id, book_id=book_id)
                if book_id is not None:
                    others = [
                        item
                        for item in self.db.active_tasks_for_book(book_id)
                        if item["id"] != task_id
                    ]
                    if others:
                        self.db.finish_task(
                            task_id,
                            status="failed",
                            message="任务无法开始",
                            error="这本书已有其他任务在运行。",
                        )
                        return
                    if self.db.get_book(book_id) is None:
                        self.db.finish_task(
                            task_id,
                            status="failed",
                            message="任务失败",
                            error="书籍记录不存在。",
                        )
                        return

            # 先把屏蔽词跑在整本 TXT 上，再按卷 / 章拆分（屏蔽词可能去掉
            # 标题里的广告，从而让本来不顶头的章节标题变成可识别的标题行）。
            if book_id is not None:
                keywords, keyword_enabled = self.db.keyword_filter_context(book_id)
            else:
                keywords = self.db.list_keyword_strings()
                keyword_enabled = bool(keywords) and self.db.get_keyword_download_enabled()
            if keyword_enabled and keywords:
                text, removed = _replace_blocked_keywords(text, keywords)
                if removed:
                    logger.info(
                        "爱下电子书 TXT 应用屏蔽词，共移除 %d 处", removed
                    )
            try:
                plan = self._preprocess_plan()
                text, preprocess_title_changed = self._preprocess_title_text(
                    text, plan
                )
            except PreprocessError as exc:
                raise ParseError(f"预处理脚本执行失败：{exc}") from exc
            preprocess_applied = list(plan)
            if preprocess_applied:
                logger.info(
                    "爱下电子书 TXT 已按顺序应用预处理脚本：%s",
                    "、".join(preprocess_applied),
                )
            self._task_control(task_id)
            chapters = parse_ixdzs_txt(text)
            try:
                preprocess_content_changed = self._preprocess_chapter_contents(
                    chapters, plan
                )
            except PreprocessError as exc:
                raise ParseError(f"预处理脚本执行失败：{exc}") from exc
            if preprocess_applied:
                logger.info(
                    "爱下电子书 TXT 预处理共修改 %d 行文本",
                    preprocess_title_changed + preprocess_content_changed,
                )
            keyword_applied = bool(keyword_enabled and keywords)
            chapter_urls = [
                ixdzs_chapter_url(directory_url, chapter.index)
                for chapter in chapters
            ]

            rebuilt = False
            with self._state_lock:
                if book_id is not None:
                    current_book = self.db.get_book(book_id)
                    if current_book is None:
                        self.db.finish_task(
                            task_id,
                            status="failed",
                            message="任务失败",
                            error="书籍记录不存在。",
                        )
                        return
                    if not self._ixdzs_structure_matches(book_id, chapters):
                        # 旧版只按缩进拆章，没有卷 / 章概念；检测到结构变了就
                        # 按新的卷章结构重建章节（正文尽量按标题复用已有内容）。
                        rebuilt = True
                        current = self._rebuild_ixdzs_chapters(
                            book_id,
                            chapters,
                            chapter_urls,
                            keyword_applied=keyword_applied,
                            keywords=keywords,
                        )
                    else:
                        directory = BookDirectory(
                            title=info.title or Path(filename).stem,
                            author=info.author,
                            directory_url=directory_url,
                            chapters=[
                                ChapterRef(
                                    index=chapter.index,
                                    title=chapter.title,
                                    url=chapter_url,
                                    kind=chapter.kind,
                                )
                                for chapter, chapter_url in zip(
                                    chapters, chapter_urls
                                )
                            ],
                            source_url=directory_url,
                            serial_status=serial_status,
                        )
                        current, _added, _pending_count = (
                            self._prepare_existing_book_update(
                                current_book, directory
                            )
                        )
                else:
                    book_id = uuid.uuid4().hex
                    title = (
                        info.title
                        or Path(filename).stem
                        or "未命名书籍"
                    )
                    current = self.db.create_book(
                        book_id=book_id,
                        source_url=directory_url,
                        directory_url=directory_url,
                        title=title,
                        author=info.author or "",
                        status="crawling",
                        serial_status=serial_status or "unknown",
                        chapters=[
                            {
                                "index": chapter.index,
                                "title": chapter.title,
                                "url": chapter_url,
                                "kind": chapter.kind,
                            }
                            for chapter, chapter_url in zip(chapters, chapter_urls)
                        ],
                    )
                    self.db.update_task(
                        task_id,
                        book_id=book_id,
                        title=title,
                        message=f"《{title}》已解析 {len(chapters)} 章，正在写入书库…",
                    )

            if book_id and serial_status:
                self.db.update_book(book_id, serial_status=serial_status)

            if rebuilt:
                self._invalidate_simplified(book_id)
                self._finalize_crawl(task_id, book_id, [])
                return

            pending = self.db.get_pending_chapters(book_id)
            if not pending:
                if current.get("status") == "completed":
                    message = (
                        f"《{current['title']}》没有发现新章节，本地书库已是最新。"
                    )
                    self.db.finish_task(task_id, status="completed", message=message)
                    logger.info(message)
                    self._after_crawl_completed(book_id)
                else:
                    self._finalize_crawl(task_id, book_id, [])
                return

            content_by_url = {
                chapter_url: chapter
                for chapter, chapter_url in zip(chapters, chapter_urls)
            }
            total = max(1, int(current.get("total_chapters") or len(pending)))
            failures: list[tuple[dict[str, Any], str]] = []
            saved_indexes: list[int] = []
            for row in pending:
                self._task_control(task_id)
                chapter = content_by_url.get(row["url"])
                if chapter is None:
                    failures.append((row, "压缩包里没有找到这一章"))
                    continue
                with self._state_lock:
                    content = chapter.content
                    word_count = len(re.sub(r"\s", "", content))
                    crawled, _words = self.db.save_chapter(
                        book_id,
                        int(row["idx"]),
                        title=chapter.title,
                        content=content,
                        word_count=word_count,
                        keyword_applied=keyword_applied,
                    )
                saved_indexes.append(int(row["idx"]))
                self.db.update_task(
                    task_id,
                    progress=min(1.0, crawled / total),
                    message=f"《{current['title']}》已保存 {crawled}/{total} 章"
                    + (f"，{len(failures)} 章失败" if failures else ""),
                )
            self._task_control(task_id)
            # 这份 TXT 的标题 / 正文脚本已经执行过了：只给这次真正保存了正文
            # 的章节（以及整本书的标题脚本）记最后执行时间，下次清洗跳过。
            self._record_preprocessed_book_runs(
                book_id,
                plan,
                content_indexes=set(saved_indexes),
            )
            self._finalize_crawl(task_id, book_id, failures)
        except TaskPaused:
            self._handle_crawl_paused(task_id, book_id)
        except TaskCancelled:
            self._handle_crawl_cancelled(task_id, book_id)
        except TaskStopped:
            self._handle_crawl_failure(
                task_id,
                book_id,
                "服务已停止，任务已中断，可点击「继续爬取」。",
            )
        except (FetchError, ParseError) as exc:
            self._handle_crawl_failure(task_id, book_id, str(exc))
        except ApiError as exc:
            self.db.finish_task(
                task_id,
                status="failed",
                message="任务无法开始",
                error=exc.message,
            )
        except Exception as exc:  # noqa: BLE001 - 后台线程必须兜底并回写状态
            logger.exception("爬取任务 %s 异常", task_id)
            self._handle_crawl_failure(task_id, book_id, f"任务执行异常：{exc}")

    # ------------------------------------------------------------------ 后台爬取
    def _run_crawl_task(self, task_id: str) -> None:
        task = self.db.get_task(task_id)
        if not task or task["kind"] != "crawl":
            return
        book_id: str | None = task.get("book_id")
        if not self.db.claim_task(
            task_id, "正在解析书籍目录" if not book_id else "准备继续爬取"
        ):
            # 排队时被暂停、停止，或同一任务被重复入队时，只允许领取一次。
            return
        with self._state_lock:
            self._recent_chapter_finish[task_id] = []
        serial_hint = normalize_serial_status(task.get("serial_status") or "")
        try:
            if self._stop_event.is_set():
                raise TaskStopped()
            self._task_control(task_id)

            if book_id:
                book = self.db.get_book(book_id)
                if not book:
                    self.db.finish_task(task_id, status="failed", message="任务失败", error="书籍记录不存在。")
                    return
                others = [
                    item
                    for item in self.db.active_tasks_for_book(book_id)
                    if item["id"] != task_id
                ]
                if others:
                    self.db.finish_task(
                        task_id,
                        status="failed",
                        message="任务无法开始",
                        error="这本书已有其他任务在运行。",
                    )
                    return
                if (
                    site_key(
                        book.get("directory_url") or book.get("source_url") or ""
                    )
                    == "ixdzs"
                ):
                    self._run_ixdzs_crawl_task(
                        task_id,
                        book,
                        book.get("source_url") or "",
                        serial_hint=serial_hint,
                    )
                    return
                directory = resolve_book_directory(
                    self.fetcher,
                    book.get("directory_url") or book.get("source_url") or "",
                )
                if not directory.serial_status and serial_hint:
                    directory.serial_status = serial_hint
                self._task_control(task_id)
                self._resume_existing_book(task_id, book, directory)
                return

            source_url = task.get("source_url") or ""
            if site_key(source_url) == "ixdzs":
                self._run_ixdzs_crawl_task(
                    task_id, None, source_url, serial_hint=serial_hint
                )
                return
            directory = resolve_book_directory(self.fetcher, source_url)
            if not directory.serial_status and serial_hint:
                directory.serial_status = serial_hint
            self._task_control(task_id)

            existing_found = False
            with self._state_lock:
                existing = self.db.find_book_by_directory(directory.directory_url)
                if existing:
                    existing_found = True
                    self.db.update_task(task_id, book_id=existing["id"])
                    others = [
                        item
                        for item in self.db.active_tasks_for_book(existing["id"])
                        if item["id"] != task_id
                    ]
                    if others:
                        self.db.finish_task(
                            task_id,
                            status="failed",
                            message="任务无法开始",
                            error="这本书已有其他任务在运行。",
                        )
                        return
                    changes: dict[str, Any] = {}
                    if not existing.get("author") and directory.author:
                        changes["author"] = directory.author
                    if not existing.get("title") and directory.title:
                        changes["title"] = directory.title
                    if not existing.get("intro") and directory.intro:
                        changes["intro"] = directory.intro
                    if not existing.get("published_at") and directory.published_at:
                        changes["published_at"] = directory.published_at
                    if changes:
                        self.db.update_book(existing["id"], **changes)
                    book = self.db.get_book(existing["id"])
                    assert book is not None
                    book_id = book["id"]
                else:
                    book_id = uuid.uuid4().hex
                    title = directory.title or "未命名书籍"
                    book = self.db.create_book(
                        book_id=book_id,
                        source_url=source_url,
                        directory_url=directory.directory_url,
                        title=title,
                        author=directory.author or "",
                        status="crawling",
                        serial_status=(
                            normalize_serial_status(directory.serial_status)
                            or serial_hint
                            or "unknown"
                        ),
                        intro=directory.intro,
                        published_at=directory.published_at,
                        chapters=[
                            {
                                "index": chapter.index,
                                "title": chapter.title,
                                "url": chapter.url,
                                "kind": getattr(chapter, "kind", "chapter")
                                or "chapter",
                            }
                            for chapter in directory.chapters
                        ],
                    )
                    chapter_count = sum(
                        1
                        for chapter in directory.chapters
                        if (getattr(chapter, "kind", "chapter") or "chapter")
                        != "volume"
                    )
                    self.db.update_task(
                        task_id,
                        book_id=book_id,
                        title=title,
                        message=f"《{title}》目录解析完成，共 {chapter_count} 章",
                    )
            if existing_found:
                self._resume_existing_book(task_id, book, directory)
            else:
                self._crawl_book(task_id, book)
        except TaskPaused:
            self._handle_crawl_paused(task_id, book_id)
        except TaskCancelled:
            self._handle_crawl_cancelled(task_id, book_id)
        except TaskStopped:
            self._handle_crawl_failure(task_id, book_id, "服务已停止，任务已中断，可点击「继续爬取」。")
        except (FetchError, ParseError) as exc:
            self._handle_crawl_failure(task_id, book_id, str(exc))
        except ApiError as exc:
            self.db.finish_task(task_id, status="failed", message="任务无法开始", error=exc.message)
        except Exception as exc:  # noqa: BLE001 - 后台线程必须兜底并回写状态
            logger.exception("爬取任务 %s 异常", task_id)
            self._handle_crawl_failure(task_id, book_id, f"任务执行异常：{exc}")
        finally:
            with self._state_lock:
                self._recent_chapter_finish.pop(task_id, None)

    def _record_chapter_finish(self, task_id: str) -> None:
        """记录本次运行中一章完成的时间，只保留最近 11 个用于计算 10 个间隔。"""
        finished_at = time.monotonic()
        with self._state_lock:
            samples = self._recent_chapter_finish.setdefault(task_id, [])
            samples.append(finished_at)
            del samples[:-11]

    def _estimate_crawl_eta(
        self, task: dict[str, Any], book: dict[str, Any] | None
    ) -> int | None:
        """根据最近 10 章的耗时估算剩余秒数，没有足够样本时返回 None。"""
        if task.get("kind") != "crawl" or task.get("status") != "running" or not book:
            return None
        total = int(book.get("total_chapters") or 0)
        crawled = int(book.get("crawled_chapters") or 0)
        remaining = total - crawled
        if remaining <= 0:
            return None
        with self._state_lock:
            samples = list(self._recent_chapter_finish.get(str(task["id"]), ()))
        recent = samples[-11:]
        gaps = [
            later - earlier
            for earlier, later in zip(recent, recent[1:])
            if later > earlier
        ]
        if not gaps:
            return None
        average = sum(gaps) / len(gaps)
        return int(round(average * remaining))

    def _crawl_book(self, task_id: str, book: dict[str, Any]) -> None:
        book_id = book["id"]
        with self._state_lock:
            others = [
                item
                for item in self.db.active_tasks_for_book(book_id)
                if item["id"] != task_id
            ]
            if others:
                self.db.finish_task(
                    task_id,
                    status="failed",
                    message="任务无法开始",
                    error="这本书已有其他任务在运行。",
                )
                return
            pending_rows = self.db.get_pending_chapters(book_id)
            if pending_rows:
                self._invalidate_simplified(book_id)
                self.db.update_book(book_id, status="crawling", error=None)
        if not pending_rows:
            self._finalize_crawl(task_id, book_id, [])
            return

        pending_by_url = {row["url"]: row for row in pending_rows}
        current_url = pending_rows[0]["url"]
        failures: list[tuple[dict[str, Any], str]] = []
        total = max(1, int(book.get("total_chapters") or len(pending_rows)))
        logger.info("开始爬取《%s》，待爬 %d 章", book["title"], len(pending_rows))

        while pending_by_url:
            self._task_control(task_id)
            row = pending_by_url.pop(current_url, None)
            if row is None:
                current_url = min(pending_by_url, key=lambda url: pending_by_url[url]["idx"])
                continue

            fresh_book = self.db.get_book(book_id) or book
            crawled_before = int(fresh_book.get("crawled_chapters") or 0)
            total = max(1, int(fresh_book.get("total_chapters") or total))
            short_title = _truncate(row["title"], 42)
            failed_note = f"，累计失败 {len(failures)} 章" if failures else ""
            self.db.update_task(
                task_id,
                progress=min(1.0, crawled_before / total),
                message=(
                    f"《{book['title']}》已爬取 {crawled_before}/{total} 章"
                    f" · 正在获取目录第 {int(row['idx'])} 条：{short_title}{failed_note}"
                ),
            )
            try:
                page = None
                attempts = max(1, int(self.settings.request_retries) + 1)
                for attempt in range(attempts):
                    try:
                        result = self.fetcher.get(
                            row["url"], referer=book.get("directory_url")
                        )
                        page = parse_chapter(
                            result.text,
                            result.url,
                            book_title=book["title"],
                            fallback_title=row["title"],
                        )
                        break
                    except ChapterNotReadyError:
                        self._task_control(task_id)
                        if attempt + 1 >= attempts:
                            raise
                        delay = _CHAPTER_READY_RETRY_DELAY * (attempt + 1)
                        logger.info(
                            "章节正文尚未就绪，%.1f 秒后重试（%d/%d）：%s",
                            delay,
                            attempt + 1,
                            attempts - 1,
                            row["url"],
                        )
                        self.db.update_task(
                            task_id,
                            message=(
                                f"《{book['title']}》目录第 {int(row['idx'])} 条加载较慢，"
                                f"重试 {attempt + 1}/{attempts - 1}："
                                f"{short_title}"
                            ),
                        )
                        self._wait_task_control(task_id, delay)
            except (FetchError, ParseError) as exc:
                self._task_control(task_id)
                if _chapter_failure_blocks_task(exc):
                    logger.warning(
                        "章节访问失败，停止当前任务（不再跳过后续章节）：%s %s",
                        row["url"],
                        exc,
                    )
                    raise FetchError(
                        _blocking_chapter_error_message(exc),
                        status_code=getattr(exc, "status_code", None),
                    ) from exc
                logger.warning("章节爬取失败，跳过本章：%s %s", row["url"], exc)
                failures.append((row, str(exc)))
                if not pending_by_url:
                    break
                current_url = min(pending_by_url, key=lambda url: pending_by_url[url]["idx"])
                continue
            self._task_control(task_id)

            with self._state_lock:
                keywords, keyword_enabled = self.db.keyword_filter_context(book_id)
                content = page.content
                keyword_filtered = False
                if keyword_enabled:
                    content, _removed = _replace_blocked_keywords(
                        content, keywords
                    )
                    keyword_filtered = True
                word_count = len(re.sub(r"\s", "", content))
                crawled, words = self.db.save_chapter(
                    book_id,
                    int(row["idx"]),
                    title=page.title,
                    content=content,
                    word_count=word_count,
                    keyword_applied=keyword_filtered,
                )
            progress = min(1.0, crawled / total)
            self.db.update_task(
                task_id,
                progress=progress,
                message=f"《{book['title']}》已爬取 {crawled}/{total} 章"
                + (f"，{len(failures)} 章失败" if failures else ""),
            )
            self._record_chapter_finish(task_id)
            logger.debug(
                "已保存《%s》第 %s 章，累计 %d/%d 章，%d 字",
                book["title"],
                row["idx"],
                crawled,
                total,
                words,
            )
            if page.next_url and page.next_url in pending_by_url:
                current_url = page.next_url
            elif pending_by_url:
                current_url = min(pending_by_url, key=lambda url: pending_by_url[url]["idx"])

        self._task_control(task_id)
        self._finalize_crawl(task_id, book_id, failures)

    def _finalize_crawl(
        self,
        task_id: str,
        book_id: str,
        failures: list[tuple[dict[str, Any], str]],
    ) -> None:
        book = self.db.get_book(book_id)
        if not book:
            self.db.finish_task(task_id, status="failed", message="任务失败", error="书籍记录不存在。")
            return
        remaining = self.db.get_pending_chapters(book_id)
        crawled = int(book.get("crawled_chapters") or 0)
        total = int(book.get("total_chapters") or 0)
        progress = min(1.0, crawled / total) if total else 1.0

        if remaining:
            first_row = remaining[0]
            detail = ""
            if failures:
                detail = f"（例如「{failures[0][0]['title']}」：{_truncate(failures[0][1], 160)}）"
            error = _truncate(
                f"有 {len(remaining)} 章未能爬取{detail}，可点击「继续爬取」补齐。"
            )
            if crawled > 0:
                self.db.update_book(
                    book_id,
                    status="partial",
                    error=error,
                    crawled_chapters=crawled,
                    word_count=int(book.get("word_count") or 0),
                )
                message = (
                    f"《{book['title']}》已爬取 {crawled}/{total} 章，"
                    f"仍有 {len(remaining)} 章失败"
                )
            else:
                self.db.update_book(
                    book_id,
                    status="failed",
                    error=error,
                )
                message = f"《{book['title']}》所有章节均爬取失败"
            self.db.update_task(
                task_id,
                progress=progress,
                message=message,
            )
            self.db.finish_task(task_id, status="failed", message=message, error=error)
            logger.warning("《%s》部分完成：%s", book["title"], error)
            return

        completed_at = book.get("completed_at") or now_utc()
        self.db.update_book(
            book_id,
            status="completed",
            error=None,
            crawled_chapters=total,
            completed_at=completed_at,
        )
        message = f"《{book['title']}》爬取完成，共 {total} 章"
        self.db.update_task(task_id, progress=1.0, message=message)
        # 切换到自动转换时，不允许正文替换或书库快照误认为该书已空闲。
        with self._state_lock:
            self.db.finish_task(task_id, status="completed", message=message)
            logger.info(message)
            self._after_crawl_completed(book_id)

    def _book_original_is_simplified(self, book_id: str) -> bool:
        """判断整本原文是否已是简体。

        按正文（含章节标题）抽样看「转换后改动占比」。不能要求每个标题
        逐字不变：tw2sp 词库会把「乾蓝珠」「支援」「九宫天乾符」这类
        专名 / 用词改写（乾→干、支援→支持），逐字一致会把整本简体书
        误判成繁体；只看少量标题也容易被这些个例带偏。
        """
        book = self.db.get_book(book_id)
        if not book:
            return False
        chapters = self.db.get_all_chapters(book_id, include_content=True)
        text = self._render_book_text(book, chapters)
        return bool(text.strip()) and is_simplified_text(text)

    def _mark_original_simplified(self, book_id: str) -> None:
        """把原文已是简体的书标记为「简体已就绪」（不再存一份简体正文）。"""
        self._clear_simplified_checkpoint(book_id)
        self.db.clear_simplified_contents(book_id)
        self.db.update_book(
            book_id,
            original_simplified=1,
            simplified_status="done",
            simplified_file=None,
            simplified_error=None,
            simplified_progress=1.0,
            simplified_provider=None,
        )
        book = self.db.get_book(book_id) or {}
        logger.info("《%s》原文已是简体，已跳过翻译", book.get("title") or book_id)

    def _after_crawl_completed(self, book_id: str) -> None:
        """整本下载完成后：判断原文是否已是简体，非简体则自动开始翻译。"""
        if not self.auto_translate_on_complete:
            return
        book = self.db.get_book(book_id)
        if not book:
            return
        already_simplified = self._book_original_is_simplified(book_id)
        if already_simplified:
            # 已经生成过简体版（例如原文识别为简体后又切换过翻译引擎）时
            # 保留现有版本，不要用原文覆盖翻译结果。
            existing_simplified = bool(
                book.get("simplified_status") == "done"
                and (
                    int(book.get("original_simplified") or 0)
                    or self.db.count_simplified_contents(book_id) > 0
                )
            )
            if existing_simplified:
                if not book.get("original_simplified"):
                    self.db.update_book(book_id, original_simplified=1)
                return
            # 原文本身就是简体：跳过翻译，阅读/下载时直接用数据库里的原文。
            self._mark_original_simplified(book_id)
            return
        self.db.update_book(book_id, original_simplified=0)
        try:
            self.request_simplify(book_id)
        except ApiError as exc:
            # 没有可转换正文或已有其他任务时保持现状，不把爬取结果判为失败。
            logger.warning("无法自动开始简体翻译：%s %s", book_id, exc.message)

    def _handle_crawl_failure(self, task_id: str, book_id: str | None, message: str) -> None:
        error = _truncate(message or "任务失败")
        if book_id:
            book = self.db.get_book(book_id)
            if book and book["status"] != "completed":
                remaining = self.db.get_pending_chapters(book_id)
                crawled = int(book.get("crawled_chapters") or 0)
                total = int(book.get("total_chapters") or 0)
                if remaining:
                    status = "partial" if crawled > 0 else "failed"
                elif total > 0 and crawled >= total:
                    status = "completed"
                else:
                    status = "failed"
                self.db.update_book(book_id, status=status, error=error)
            elif book:
                # 已完成的书检查更新失败时保留完成状态，只记录错误供页面提示。
                self.db.update_book(book_id, error=error)
        self.db.finish_task(
            task_id,
            status="failed",
            message="任务中断" if "服务已停止" in error or "中断" in error else "任务失败",
            error=error,
        )

    def _settle_crawl_after_cancel(self, book_id: str, error: str) -> None:
        book = self.db.get_book(book_id)
        if not book or book["status"] == "completed":
            return
        remaining = self.db.get_pending_chapters(book_id)
        crawled = int(book.get("crawled_chapters") or 0)
        total = int(book.get("total_chapters") or 0)
        if remaining:
            status = "partial" if crawled > 0 else "failed"
        elif total > 0 and crawled >= total:
            status = "completed"
        else:
            status = "failed"
        self.db.update_book(
            book_id,
            status=status,
            error=None if status == "completed" else error,
        )

    def _handle_crawl_paused(self, task_id: str, book_id: str | None) -> None:
        task = self.db.get_task(task_id)
        if not task or task["status"] != "paused":
            return
        book = self.db.get_book(book_id) if book_id else None
        self.db.update_task(task_id, message=_crawl_paused_message(book))
        if book:
            if book.get("status") in ("crawling", "paused"):
                self.db.update_book(book_id, status="paused")
        logger.info("爬取任务 %s 已暂停", task_id)

    def _handle_crawl_cancelled(self, task_id: str, book_id: str | None) -> None:
        task = self.db.get_task(task_id)
        if not task or task["status"] != "cancelled":
            return
        error = _truncate("任务已停止，未完成章节可点击「继续爬取」补齐。")
        if book_id:
            self._settle_crawl_after_cancel(book_id, error)
        self.db.finish_task(task_id, status="cancelled", message="已停止", error=error)
        logger.info("爬取任务 %s 已停止", task_id)

    # ------------------------------------------------------------------ 后台转换
    def _clear_simplified_checkpoint(self, book_id: str) -> None:
        self.db.clear_simplified_checkpoint(book_id)

    def _load_simplified_checkpoint(
        self,
        book_id: str,
        source_digest: str,
        source_chars: int,
        segment_count: int,
    ) -> dict[str, Any] | None:
        """读取与当前原文匹配的数据库分章转换断点。"""
        meta = self.db.get_simplified_checkpoint(book_id)
        if not meta:
            return None
        if (
            meta.get("source_digest") != source_digest
            or meta.get("source_chars") != source_chars
            or meta.get("segment_count") != segment_count
        ):
            return None
        partial = str(meta.get("partial_text") or "")
        next_segment = meta.get("next_segment")
        converted_chars = meta.get("converted_chars")
        if (
            type(next_segment) is not int
            or not 0 <= next_segment <= segment_count
            or type(converted_chars) is not int
            or converted_chars < 0
        ):
            return None
        if converted_chars < len(partial):
            # 上次在「写入分篇内容」之后、「更新断点元数据」之前异常退出：
            # 以已经提交的元数据为准截掉多写的尾巴，再重转这一篇。
            logger.warning("简体转换断点存在未提交的多余内容，已截断：%s", book_id)
            partial = partial[:converted_chars]
            self.db.truncate_simplified_checkpoint_text(book_id, converted_chars)
        elif converted_chars > len(partial):
            return None
        return {
            "next_segment": next_segment,
            "partial": partial,
            "provider_chars": dict(meta.get("provider_chars") or {}),
        }

    def _save_simplified_checkpoint(
        self,
        book_id: str,
        *,
        source_digest: str,
        source_chars: int,
        segment_count: int,
        next_segment: int,
        converted_chars: int,
        provider_chars: dict[str, int],
        partial_text: str | None = None,
    ) -> None:
        self.db.save_simplified_checkpoint(
            book_id,
            source_digest=source_digest,
            source_chars=source_chars,
            segment_count=segment_count,
            next_segment=next_segment,
            converted_chars=converted_chars,
            provider_chars=provider_chars,
            partial_text=partial_text,
        )

    def _append_simplified_partial(self, book_id: str, text: str) -> None:
        self.db.append_simplified_checkpoint_text(book_id, text)

    def _run_convert_task(self, task_id: str) -> None:
        task = self.db.get_task(task_id)
        if not task or task["kind"] != "convert":
            return
        if not self.db.claim_task(task_id, "正在准备转换"):
            return
        book_id = task.get("book_id")
        book = self.db.get_book(book_id) if book_id else None
        if not book:
            self.db.finish_task(task_id, status="failed", message="转换失败", error="书籍记录不存在。")
            return
        book_prefix = f"《{book['title']}》"
        requested_provider = book.get("simplified_provider") or self._translation_provider
        if requested_provider not in TRANSLATION_PROVIDER_IDS:
            requested_provider = self._translation_provider
        translator = self._translator_for_provider(requested_provider)
        try:
            self._task_control(task_id)
            others = [
                item
                for item in self.db.active_tasks_for_book(book_id)
                if item["id"] != task_id
            ]
            if others:
                self._handle_convert_failure(
                    task_id,
                    book_id,
                    "这本书有爬取或其他任务正在进行，请稍后再试。",
                )
                return

            chapters = self.db.get_all_chapters(book_id, include_content=True)
            original_text = self._render_book_text(book, chapters)
            if not original_text.strip():
                raise TranslationError("还没有可以转换的正文内容，请先完成爬取。")

            self.db.update_book(
                book_id,
                simplified_status="converting",
                simplified_error=None,
            )

            segments = self._render_book_segments(chapters)
            if not segments or "".join(text for _, text in segments) != original_text:
                # 正常情况下各段拼回后与原文完全一致；万一无法对齐章节边界，
                # 退回整本转换，至少保证不会错位拼接。
                logger.warning("简体转换无法按章节对齐原文，本次按整本转换：%s", book_id)
                self._clear_simplified_checkpoint(book_id)
                segments = [(chapters[0] if chapters else {}, original_text)]

            total_chars = len(original_text)
            source_digest = hashlib.sha256(original_text.encode("utf-8")).hexdigest()
            checkpoint = self._load_simplified_checkpoint(
                book_id, source_digest, total_chars, len(segments)
            )
            if checkpoint is None:
                self._clear_simplified_checkpoint(book_id)
                next_segment = 0
                converted_chars = 0
                provider_chars: dict[str, int] = {}
                converted_parts: list[str] = []
                self._save_simplified_checkpoint(
                    book_id,
                    source_digest=source_digest,
                    source_chars=total_chars,
                    segment_count=len(segments),
                    next_segment=0,
                    converted_chars=0,
                    provider_chars=provider_chars,
                    partial_text="",
                )
            else:
                next_segment = checkpoint["next_segment"]
                partial = checkpoint["partial"]
                converted_chars = len(partial)
                provider_chars = dict(checkpoint["provider_chars"])
                converted_parts = [partial] if partial else []

            completed_original_chars = sum(
                len(text) for _, text in segments[:next_segment]
            )
            state = {"last_time": 0.0, "last_ratio": -1.0}

            def report_progress(done_chars: int, *, force: bool = False) -> None:
                ratio = (
                    1.0
                    if total_chars <= 0
                    else min(1.0, max(0.0, done_chars) / total_chars)
                )
                now = time.monotonic()
                if (
                    not force
                    and ratio < 1.0
                    and now - state["last_time"] < 0.4
                    and ratio - state["last_ratio"] < 0.02
                ):
                    return
                state["last_time"] = now
                state["last_ratio"] = ratio
                percent = int(ratio * 100)
                self.db.update_task(
                    task_id,
                    progress=ratio,
                    message=f"{book_prefix}正在转换 {percent}%",
                )
                self.db.update_book(book_id, simplified_progress=ratio)

            report_progress(completed_original_chars, force=True)

            for index in range(next_segment, len(segments)):
                self._task_control(task_id)
                segment_text = segments[index][1]
                base_done = completed_original_chars

                def on_progress(done: int, total: int) -> None:
                    report_progress(base_done + min(done, total))
                    if done < total:
                        self._task_control(task_id)

                converted_segment = translator.convert(
                    segment_text, "简", progress_callback=on_progress
                )
                if (
                    not isinstance(converted_segment, str)
                    or not converted_segment.strip()
                ):
                    raise TranslationError("转换服务返回了空内容。")
                # 先持久化刚完成的这一章，再响应暂停/停止，保证断点不丢。
                self._append_simplified_partial(book_id, converted_segment)
                converted_parts.append(converted_segment)
                converted_chars += len(converted_segment)
                next_segment = index + 1
                completed_original_chars += len(segment_text)
                used_here = getattr(translator, "last_used_provider", None)
                if not used_here:
                    used_here = (
                        translator.primary
                        if isinstance(translator, FallbackTranslator)
                        else requested_provider
                    )
                provider_chars[used_here] = (
                    provider_chars.get(used_here, 0) + len(segment_text)
                )
                self._save_simplified_checkpoint(
                    book_id,
                    source_digest=source_digest,
                    source_chars=total_chars,
                    segment_count=len(segments),
                    next_segment=next_segment,
                    converted_chars=converted_chars,
                    provider_chars=provider_chars,
                )
                report_progress(completed_original_chars, force=True)
                if (
                    isinstance(translator, FallbackTranslator)
                    and used_here != translator.primary
                ):
                    # 同一个转换任务内延续接口回退顺序，避免每章都重新尝试
                    # 刚才已经失败的接口。
                    translator = translator.with_primary(used_here)
                self._task_control(task_id)

            converted = "".join(converted_parts)
            self._task_control(task_id)
            if not isinstance(converted, str) or not converted.strip():
                raise TranslationError("转换服务返回了空内容。")
            converted = _restore_export_indentation(original_text, converted)
            simplified_blocks, simplified_titles = (
                self._split_simplified_chapters_and_titles(converted, chapters)
            )
            if not simplified_blocks:
                raise TranslationError("简体转换结果无法按章节保存，请重试。")
            saved = self.db.save_simplified_contents(book_id, simplified_blocks)
            if saved <= 0:
                raise TranslationError("简体转换结果保存到书库失败，请重试。")
            self.db.save_simplified_titles(book_id, simplified_titles)
            self._clear_simplified_checkpoint(book_id)
            used_provider = (
                max(provider_chars, key=lambda name: provider_chars[name])
                if provider_chars
                else requested_provider
            )
            with self._state_lock:
                self.db.update_book(
                    book_id,
                    simplified_status="done",
                    simplified_file=None,
                    simplified_error=None,
                    simplified_progress=1.0,
                    simplified_provider=used_provider,
                )
                message = f"《{book['title']}》简体版转换完成"
                self.db.update_task(task_id, progress=1.0, message=message)
                self.db.finish_task(task_id, status="completed", message=message)
            logger.info(message)
        except TaskPaused:
            self._handle_convert_paused(task_id, book_id)
        except TaskCancelled:
            self._handle_convert_cancelled(task_id, book_id)
        except TaskStopped:
            self._handle_convert_failure(
                task_id,
                book_id,
                "服务已停止，转换任务已中断，已完成的章节会保留，请点击「重试转换」继续。",
            )
        except TranslationError as exc:
            self._handle_convert_failure(task_id, book_id, str(exc))
        except Exception as exc:  # noqa: BLE001
            logger.exception("转换任务 %s 异常", task_id)
            self._handle_convert_failure(task_id, book_id, f"转换异常：{exc}")

    def _handle_convert_failure(self, task_id: str, book_id: str | None, message: str) -> None:
        error = _truncate(message or "转换失败")
        with self._state_lock:
            if book_id:
                self.db.update_book(
                    book_id,
                    simplified_status="failed",
                    simplified_error=error,
                )
            self.db.finish_task(task_id, status="failed", message="转换失败", error=error)

    def _handle_convert_paused(self, task_id: str, book_id: str | None) -> None:
        task = self.db.get_task(task_id)
        if not task or task["status"] != "paused":
            return
        book = self.db.get_book(book_id) if book_id else None
        message = (
            f"《{book['title']}》转换已暂停，可随时继续"
            if book
            else "转换已暂停，可随时继续"
        )
        self.db.update_task(task_id, message=message)
        if book:
            if book.get("simplified_status") in ("converting", "paused"):
                self.db.update_book(book_id, simplified_status="paused")
        logger.info("转换任务 %s 已暂停", task_id)

    def _handle_convert_cancelled(self, task_id: str, book_id: str | None) -> None:
        task = self.db.get_task(task_id)
        if not task or task["status"] != "cancelled":
            return
        error = _truncate(
            "转换已停止，已完成的章节会保留，可点击「重试转换」从下一章继续。"
        )
        if book_id:
            self.db.update_book(
                book_id,
                simplified_status="failed",
                simplified_error=error,
            )
        self.db.finish_task(task_id, status="cancelled", message="已停止", error=error)
        logger.info("转换任务 %s 已停止", task_id)

    # ------------------------------------------------------------------ 分类浏览
    def _store_browse_categories(
        self, categories: list[BookCategory], source_url: str
    ) -> None:
        with self._browse_lock:
            self._browse_categories_cache = (time.time(), categories, source_url)

    def _load_browse_categories(self, *, refresh: bool = False) -> tuple[list[BookCategory], str]:
        with self._browse_lock:
            cache = self._browse_categories_cache
        if cache and not refresh and time.time() - cache[0] < self._browse_categories_ttl:
            return cache[1], cache[2]

        try:
            page = self.fetcher.get(self.settings.browse_url)
        except FetchError as exc:
            raise ApiError(f"加载分类失败：{exc.message}", 502) from exc
        categories = parse_categories(page.text, page.url)
        if not categories:
            raise ApiError(
                "没有从分类页中找到分类列表，页面结构可能发生了变化。", 422
            )
        self._store_browse_categories(categories, page.url)
        return categories, page.url

    def browse_categories(self, *, refresh: bool = False) -> dict[str, Any]:
        categories, source_url = self._load_browse_categories(refresh=refresh)
        return {
            "categories": [asdict(category) for category in categories],
            "source_url": source_url,
        }

    def browse_page(self, category_id: str, page: int = 1) -> dict[str, Any]:
        """读取某个分类的指定页书籍信息。"""
        try:
            page_number = int(page)
        except (TypeError, ValueError) as exc:
            raise ApiError("页码必须是正整数。", 400) from exc
        if page_number < 1:
            raise ApiError("页码必须是正整数。", 400)
        category_value = (category_id or "").strip()
        if not category_value:
            raise ApiError("请选择一个分类。", 400)

        categories, _ = self._load_browse_categories()
        category = next((item for item in categories if item.id == category_value), None)
        if category is None:
            raise ApiError("分类不存在，请刷新分类列表后重试。", 404)

        page_url = build_paged_url(category.url, page_number)
        try:
            fetched = self.fetcher.get(page_url)
        except FetchError as exc:
            if exc.status_code == 404:
                raise ApiError("这个分类没有这一页，请检查页码。", 404) from exc
            raise ApiError(exc.message, 502) from exc
        parsed = parse_browse_page(fetched.text, fetched.url)
        if page_number > parsed.total_pages:
            raise ApiError(f"页码超出范围，这个分类共 {parsed.total_pages} 页。", 422)
        return {
            "category": asdict(category),
            "page": parsed.page,
            "total_pages": parsed.total_pages,
            "books": [asdict(book) for book in parsed.books],
            "source_url": fetched.url,
        }

    def _store_rank_types(
        self, rankings: list[BookCategory], source_url: str
    ) -> None:
        with self._rank_lock:
            self._rank_types_cache = (time.time(), rankings, source_url)

    def _load_rank_types(
        self, *, refresh: bool = False
    ) -> tuple[list[BookCategory], str]:
        with self._rank_lock:
            cache = self._rank_types_cache
        if cache and not refresh and time.time() - cache[0] < self._rank_types_ttl:
            return cache[1], cache[2]

        try:
            page = self.fetcher.get(self.settings.rank_url)
        except FetchError as exc:
            raise ApiError(f"加载排行榜失败：{exc.message}", 502) from exc
        rankings = parse_rank_types(page.text, page.url)
        if not rankings:
            raise ApiError(
                "没有从排行榜页面中找到排行榜列表，页面结构可能发生了变化。", 422
            )
        self._store_rank_types(rankings, page.url)
        return rankings, page.url

    def rank_types(self, *, refresh: bool = False) -> dict[str, Any]:
        rankings, source_url = self._load_rank_types(refresh=refresh)
        return {
            "rankings": [asdict(ranking) for ranking in rankings],
            "source_url": source_url,
        }

    def ranking_page(self, rank_id: str, page: int = 1) -> dict[str, Any]:
        """读取某个排行榜的指定页书籍信息。"""
        try:
            page_number = int(page)
        except (TypeError, ValueError) as exc:
            raise ApiError("页码必须是正整数。", 400) from exc
        if page_number < 1:
            raise ApiError("页码必须是正整数。", 400)
        rank_value = (rank_id or "").strip()
        if not rank_value:
            raise ApiError("请选择一个排行榜。", 400)

        rankings, _ = self._load_rank_types()
        ranking = next((item for item in rankings if item.id == rank_value), None)
        if ranking is None:
            raise ApiError("排行榜不存在，请刷新排行榜列表后重试。", 404)

        page_url = build_paged_url(ranking.url, page_number)
        try:
            fetched = self.fetcher.get(page_url)
        except FetchError as exc:
            if exc.status_code == 404:
                raise ApiError("这个排行榜没有这一页，请检查页码。", 404) from exc
            raise ApiError(exc.message, 502) from exc
        parsed = parse_browse_page(fetched.text, fetched.url)
        if page_number > parsed.total_pages:
            raise ApiError(
                f"页码超出范围，这个排行榜共 {parsed.total_pages} 页。", 422
            )
        return {
            "ranking": asdict(ranking),
            "page": parsed.page,
            "total_pages": parsed.total_pages,
            "books": [asdict(book) for book in parsed.books],
            "source_url": fetched.url,
        }

    # ------------------------------------------------------------------ 站点搜索
    def sites(self) -> dict[str, Any]:
        """返回后台可选择的站点列表。"""
        return {"sites": [dict(site) for site in _SITE_CATALOG]}

    @staticmethod
    def _search_payload(
        books: list[Any],
        *,
        query: str,
        source_url: str,
        site: str = "hjwzw",
        page: int = 1,
        total_pages: int = 1,
        has_next: bool = False,
    ) -> dict[str, Any]:
        site_name = "爱下电子书" if site == "ixdzs" else "黄金屋中文网"
        if books:
            message = f"在{site_name}找到 {len(books)} 本小说，请点击「下载」开始采集。"
            if page > 1:
                message = f"第 {page} 页在{site_name}找到 {len(books)} 本小说。"
        elif page > 1:
            message = "这一页没有更多小说了。"
        else:
            message = "没有找到匹配的小说，请换一个关键词。"
        return {
            "type": "search",
            "site": site,
            "query": query,
            "source_url": source_url,
            "page": page,
            "total_pages": total_pages,
            "has_next": bool(has_next),
            "books": [
                {
                    "title": book.title,
                    "url": book.url,
                    "intro": book.intro,
                    "author": getattr(book, "author", ""),
                    "word_count": getattr(book, "word_count", ""),
                    "status": getattr(book, "status", ""),
                }
                for book in books
            ],
            "message": message,
        }

    def search_books(self, site: Any, query: Any, page: Any = 1) -> dict[str, Any]:
        """在指定站点按书名搜索：黄金屋中文网、爱下电子书。"""
        site_id = str(site or "").strip().lower()
        if site_id in ("ixdzs8", "ixdzs8.com", "aixia", "ixdzs", "爱下电子书"):
            site_id = "ixdzs"
        if not site_id:
            raise ApiError("请选择要搜索的站点。", 400)
        if site_id == "b111":
            raise ApiError(
                "云台书屋暂不支持按书名搜索，请使用排行榜、分类阅读或粘贴作品链接。",
                400,
            )
        if site_id not in ("hjwzw", "ixdzs"):
            raise ApiError("不支持的站点。", 400)
        if not isinstance(query, str):
            raise ApiError("请输入要搜索的书名。", 400)
        keyword = query.strip()
        if not keyword:
            raise ApiError("请输入要搜索的书名。", 400)
        if len(keyword) > 100:
            raise ApiError("书名关键词过长，请精简后重试。", 400)
        try:
            page_number = int(page)
        except (TypeError, ValueError) as exc:
            raise ApiError("页码必须是正整数。", 400) from exc
        if page_number < 1:
            raise ApiError("页码必须是正整数。", 400)
        if site_id == "ixdzs":
            search_url = build_ixdzs_search_url(keyword, page_number)
            if not is_host_allowed(
                urlsplit(search_url).hostname, self.settings.allowed_hosts
            ):
                raise ApiError(
                    "当前配置不允许访问爱下电子书（ixdzs8.com），请检查 EBOOK_ALLOWED_HOSTS。",
                    400,
                )
            try:
                fetched = self.fetcher.get(
                    search_url, referer="https://ixdzs8.com/"
                )
            except FetchError as exc:
                raise ApiError(f"搜索失败：{exc.message}", 502) from exc
            parsed = parse_ixdzs_search_page(fetched.text, fetched.url)
            return self._search_payload(
                parsed.books,
                query=keyword,
                source_url=fetched.url,
                site="ixdzs",
                page=parsed.page or page_number,
                total_pages=parsed.total_pages,
                has_next=parsed.has_next,
            )
        if not is_host_allowed("tw.hjwzw.com", self.settings.allowed_hosts):
            raise ApiError(
                "当前配置不允许访问黄金屋中文网（tw.hjwzw.com），请检查 EBOOK_ALLOWED_HOSTS。",
                400,
            )
        search_url = build_hjwzw_search_url(keyword)
        try:
            fetched = self.fetcher.get(search_url, referer="https://tw.hjwzw.com/")
        except FetchError as exc:
            raise ApiError(f"搜索失败：{exc.message}", 502) from exc
        books = parse_hjwzw_search_results(fetched.text, fetched.url)
        return self._search_payload(
            books, query=keyword, source_url=fetched.url
        )

    def _browse_start_payload(self, html: str, url: str) -> dict[str, Any] | None:
        """如果粘贴的是分类列表页，返回浏览数据，而不是只取第一页做简单选择。"""
        parsed = parse_browse_page(html, url)
        if not parsed.category_id or not parsed.categories:
            return None
        category = next(
            (item for item in parsed.categories if item.id == parsed.category_id), None
        )
        if category is None:
            return None
        self._store_browse_categories(parsed.categories, url)
        return {
            "type": "browse",
            "source_url": url,
            "categories": [asdict(item) for item in parsed.categories],
            "category": asdict(category),
            "page": parsed.page,
            "total_pages": parsed.total_pages,
            "books": [asdict(book) for book in parsed.books],
        }

    # ------------------------------------------------------------------ 屏蔽关键词
    def keyword_status(self) -> dict[str, Any]:
        with self._state_lock:
            counts = self.db.keyword_application_counts()
            return {
                "keywords": self.db.list_keywords(),
                "download_enabled": self.db.get_keyword_download_enabled(),
                "applied_books": counts["applied_books"],
                "applied_chapters": counts["applied_chapters"],
            }

    def add_keyword(self, raw_keyword: Any) -> dict[str, Any]:
        if not isinstance(raw_keyword, str):
            raise ApiError("关键词必须是字符串。", 400)
        keyword = raw_keyword.strip()
        if not keyword:
            raise ApiError("关键词不能为空。", 400)
        if len(keyword) > _MAX_KEYWORD_LENGTH:
            raise ApiError(f"关键词最多 {_MAX_KEYWORD_LENGTH} 个字符。", 400)
        with self._state_lock:
            if self.db.find_keyword(keyword):
                raise ApiError("这个关键词已经在列表里了。", 409)
            added = self.db.add_keyword(keyword)
            result = self.keyword_status()
            result["added"] = added
            return result

    def delete_keyword(self, keyword_id: int) -> dict[str, Any]:
        try:
            target_id = int(keyword_id)
        except (TypeError, ValueError) as exc:
            raise ApiError("关键词不存在。", 404) from exc
        with self._state_lock:
            if not self.db.delete_keyword(target_id):
                raise ApiError("关键词不存在。", 404)
            return self.keyword_status()

    def set_keyword_download_enabled(self, enabled: Any) -> dict[str, Any]:
        if not isinstance(enabled, bool):
            raise ApiError("下载开关必须是布尔值。", 400)
        with self._state_lock:
            self.db.set_keyword_download_enabled(enabled)
            return self.keyword_status()

    def apply_keywords_to_history(self) -> dict[str, Any]:
        """把当前关键词套用到尚未处理过的历史章节，并记录处理结果。"""
        with self._state_lock:
            keywords = self.db.list_keyword_strings()
            if not keywords:
                raise ApiError("请先添加要屏蔽的关键词。", 400)
            if self.db.list_active_tasks():
                raise ApiError(
                    "当前有爬取或转换任务正在进行中，请等待任务结束后再套用到历史书籍。",
                    409,
                )

            processed_books = 0
            processed_chapters = 0
            changed_books = 0
            changed_chapters = 0
            simplified_invalidated = 0
            text_errors = 0
            for book in self.db.list_books():
                book_id = book["id"]
                chapters = self.db.get_all_chapters(
                    book_id, include_content=True
                )
                applied_indexes = self.db.get_applied_keyword_chapter_indexes(
                    book_id
                )
                pending = [
                    chapter
                    for chapter in chapters
                    if chapter.get("content") is not None
                    and int(chapter["idx"]) not in applied_indexes
                ]
                if not pending:
                    continue

                changes: list[tuple[int, str, int]] = []
                processed_indexes: list[int] = []
                for chapter in pending:
                    idx = int(chapter["idx"])
                    text = chapter.get("content") or ""
                    filtered, _removed = _replace_blocked_keywords(
                        text, keywords
                    )
                    processed_indexes.append(idx)
                    if filtered != text:
                        changes.append(
                            (
                                idx,
                                filtered,
                                len(re.sub(r"\s", "", filtered)),
                            )
                        )
                if not processed_indexes:
                    continue

                self.db.save_keyword_filter_results(
                    book_id, changes, processed_indexes
                )
                processed_books += 1
                processed_chapters += len(processed_indexes)
                if not changes:
                    continue

                changed_books += 1
                changed_chapters += len(changes)
                if self._invalidate_simplified(book_id):
                    simplified_invalidated += 1

            result = self.keyword_status()
            result.update(
                {
                    "processed_books": processed_books,
                    "processed_chapters": processed_chapters,
                    "changed_books": changed_books,
                    "changed_chapters": changed_chapters,
                    "simplified_invalidated": simplified_invalidated,
                    "text_errors": text_errors,
                }
            )
            return result

    # ------------------------------------------------------------------ API 操作
    def submit_crawl(
        self, raw_url: str, *, title: str | None = None, serial_status: Any = None
    ) -> dict[str, Any]:
        task_title = ""
        if isinstance(title, str):
            task_title = re.sub(r"[\x00-\x1f\x7f]+", " ", title).strip()[:120]
        try:
            normalized = normalize_user_url(raw_url, self.settings.allowed_hosts)
        except ValueError as exc:
            raise ApiError(str(exc), 400) from exc

        if is_book_source_url(normalized):
            with self._state_lock:
                return self._queue_book_locked(
                    normalized,
                    title=task_title or None,
                    serial_status=serial_status,
                )

        if is_hjwzw_search_url(normalized):
            keyword = unquote(urlsplit(normalized).path)
            keyword = keyword[len("/List"):].strip("/").strip()
            if not keyword:
                raise ApiError("搜索链接缺少书名关键词，请粘贴完整的搜索链接。", 400)
            try:
                page = self.fetcher.get(
                    normalized, referer="https://tw.hjwzw.com/"
                )
            except FetchError as exc:
                raise ApiError(f"搜索失败：{exc.message}", 502) from exc
            books = parse_hjwzw_search_results(page.text, page.url)
            return self._search_payload(
                books, query=keyword, source_url=page.url
            )

        if is_ixdzs_search_url(normalized):
            query = parse_qs(urlsplit(normalized).query)
            keyword = (query.get("q") or [""])[0].strip()
            if not keyword:
                raise ApiError(
                    "搜索链接缺少书名关键词，请粘贴完整的搜索链接。", 400
                )
            raw_page = (query.get("page") or ["1"])[0]
            try:
                page_number = int(raw_page)
            except (TypeError, ValueError) as exc:
                raise ApiError("页码必须是正整数。", 400) from exc
            try:
                page = self.fetcher.get(
                    normalized, referer="https://ixdzs8.com/"
                )
            except FetchError as exc:
                raise ApiError(f"搜索失败：{exc.message}", 502) from exc
            parsed = parse_ixdzs_search_page(page.text, page.url)
            return self._search_payload(
                parsed.books,
                query=keyword,
                source_url=page.url,
                site="ixdzs",
                page=parsed.page or page_number,
                total_pages=parsed.total_pages,
                has_next=parsed.has_next,
            )

        try:
            page = self.fetcher.get(normalized)
        except FetchError as exc:
            raise ApiError(exc.message, 502) from exc
        browse = self._browse_start_payload(page.text, page.url)
        if browse is not None:
            return browse
        books = parse_search_results(page.text, page.url)
        if not books:
            raise ApiError(
                "这个页面里没有找到可爬取的小说。请粘贴目录页、作品详情页，或包含作品列表的排行榜页面。",
                422,
            )
        return {
            "type": "selection",
            "source_url": page.url,
            "books": [{"title": book.title, "url": book.url} for book in books],
            "message": f"在排行榜中找到 {len(books)} 本小说，请选择要爬取的书籍。",
        }

    def submit_crawl_batch(
        self, urls: list[str], statuses: Any = None
    ) -> dict[str, Any]:
        if not isinstance(urls, list) or not urls:
            raise ApiError("请至少选择一本书。", 400)
        if len(urls) > 100:
            raise ApiError("一次最多加入 100 本书。", 400)
        queued: list[dict[str, Any]] = []
        errors: list[dict[str, str]] = []
        seen: set[str] = set()
        hints: dict[str, str] = {}
        if isinstance(statuses, dict):
            for key, value in statuses.items():
                if isinstance(key, str) and isinstance(value, str):
                    hints[key] = value
        with self._state_lock:
            for raw_url in urls:
                if not isinstance(raw_url, str):
                    errors.append({"url": "", "message": "链接格式不正确"})
                    continue
                try:
                    normalized = normalize_user_url(raw_url, self.settings.allowed_hosts)
                except ValueError as exc:
                    errors.append({"url": raw_url[:300], "message": str(exc)})
                    continue
                target = canonical_book_start_url(normalized)
                if not is_book_source_url(target):
                    errors.append({"url": normalized[:300], "message": "不是作品页面链接"})
                    continue
                if target in seen:
                    continue
                seen.add(target)
                hint = (
                    hints.get(raw_url)
                    or hints.get(normalized)
                    or hints.get(target)
                    or ""
                )
                try:
                    result = self._queue_book_locked(target, serial_status=hint)
                    queued.append(result)
                except ApiError as exc:
                    errors.append({"url": target[:300], "message": exc.message})
        if not queued:
            first_error = errors[0]["message"] if errors else "没有可加入的任务"
            raise ApiError(
                f"没有加入任何任务：{first_error}"
                + (f"（另有 {len(errors) - 1} 个问题）" if len(errors) > 1 else ""),
                409,
            )
        return {
            "type": "queued",
            "tasks": [item["task"] for item in queued],
            "resumed": any(item.get("resumed") for item in queued),
            "errors": errors,
        }

    def request_simplify(
        self,
        book_id: str,
        *,
        force: bool = False,
        provider: Any = None,
    ) -> dict[str, Any]:
        if provider is not None and (
            not isinstance(provider, str) or provider not in TRANSLATION_PROVIDER_IDS
        ):
            raise ApiError("未知的翻译接口。", 400)
        with self._state_lock:
            book = self.db.get_book(book_id)
            if not book:
                raise ApiError("这本书不存在。", 404)
            active = self.db.active_tasks_for_book(book_id)
            if active:
                kinds = {item["kind"] for item in active}
                if "crawl" in kinds:
                    raise ApiError("这本书正在爬取中，请等待爬取完成后再转换。", 409)
                raise ApiError("这本书正在转换中，请等待当前转换完成。", 409)
            if int(book.get("crawled_chapters") or 0) <= 0:
                raise ApiError("这本书还没有可转换的正文内容。", 409)
            if book.get("simplified_status") == "done" and not force:
                return {"type": "already_done", "book_id": book_id}
            target_provider = provider or self._translation_provider
            task = self.db.create_task(
                "convert", book_id=book_id, source_url=book.get("source_url"), message="等待转换"
            )
            self.db.update_book(
                book_id,
                simplified_status="converting",
                simplified_error=None,
                simplified_provider=target_provider,
            )
            self._convert_queue.put(task["id"])
            return {"type": "queued", "task": task}

    def set_serial_status(self, book_id: str, serial_status: Any) -> dict[str, Any]:
        """手动修改连载状态并持久化；未知可改为连载中或已完结。"""
        value = normalize_serial_status(serial_status)
        if value not in ("unknown", "ongoing", "completed"):
            raise ApiError(
                "连载状态只能是「连载中」「已完结」或「未知」。", 400
            )
        with self._state_lock:
            book = self.db.get_book(book_id)
            if not book:
                raise ApiError("这本书不存在。", 404)
            self.db.update_book(book_id, serial_status=value)
            updated = self.db.get_book(book_id)
            active = self.db.active_tasks_for_book(book_id)
        assert updated is not None
        return {
            "ok": True,
            "book": self._public_book(updated, active[0] if active else None),
        }

    def resume_book(self, book_id: str) -> dict[str, Any]:
        with self._state_lock:
            book = self.db.get_book(book_id)
            if not book:
                raise ApiError("这本书不存在。", 404)
            active = self.db.active_tasks_for_book(book_id)
            if active:
                raise ApiError("这本书已有任务正在进行中，请稍候。", 409)
            if int(book.get("total_chapters") or 0) <= 0:
                raise ApiError("这本书没有章节记录，无法继续爬取。", 409)
            if self._is_local_upload_book(book):
                raise ApiError("本地上传的电子书没有网络目录，无法继续爬取或检查更新。", 409)
            task = self._queue_resume_locked(book)
            return {
                "type": "queued",
                "task": task,
                "update_check": book["status"] == "completed",
            }

    # ------------------------------------------------------------------ 任务暂停 / 继续 / 停止
    def pause_task(self, task_id: str) -> dict[str, Any]:
        with self._state_lock:
            task = self.db.get_task(task_id)
            if not task:
                raise ApiError("任务不存在。", 404)
            status = task["status"]
            if status == "paused":
                return {"ok": True, "task": self._public_task(task)}
            if status not in ("queued", "running"):
                raise ApiError("任务已结束，无法暂停。", 409)
            book_id = task.get("book_id")
            book = self.db.get_book(book_id) if book_id else None
            if status == "queued":
                message = (
                    _crawl_paused_message(book)
                    if task["kind"] == "crawl"
                    else (
                        f"《{book['title']}》转换已暂停，可随时继续"
                        if book
                        else "已暂停，可随时继续"
                    )
                )
            else:
                message = "正在暂停，等待当前请求结束…"
            self.db.update_task(task_id, status="paused", message=message)
            if book:
                if task["kind"] == "convert" and book.get("simplified_status") == "converting":
                    self.db.update_book(book_id, simplified_status="paused")
                elif task["kind"] == "crawl" and book.get("status") == "crawling":
                    self.db.update_book(book_id, status="paused")
            refreshed = self.db.get_task(task_id) or task
            return {"ok": True, "task": self._public_task(refreshed)}

    def resume_task(self, task_id: str) -> dict[str, Any]:
        with self._state_lock:
            task = self.db.get_task(task_id)
            if not task:
                raise ApiError("任务不存在。", 404)
            if task["status"] != "paused":
                raise ApiError("只有已暂停的任务可以继续。", 409)
            book_id = task.get("book_id")
            book = self.db.get_book(book_id) if book_id else None
            title = str(book.get("title") or "").strip() if book else ""
            prefix = f"《{title}》" if title else ""
            if task["kind"] == "crawl":
                self.db.update_task(
                    task_id,
                    status="queued",
                    message=f"{prefix}准备继续爬取",
                    error=None,
                )
                if book and book.get("status") == "paused":
                    self.db.update_book(book_id, status="crawling", error=None)
            else:
                self.db.update_task(
                    task_id,
                    status="queued",
                    message=f"{prefix}准备继续转换",
                    error=None,
                )
                if book and book.get("simplified_status") == "paused":
                    self.db.update_book(
                        book_id,
                        simplified_status="converting",
                        simplified_error=None,
                    )
            # 先取回「已排队」的状态再唤醒工作线程，避免工作线程抢先领取后
            # 让接口误报任务已经在运行。
            refreshed = self.db.get_task(task_id) or task
            if task["kind"] == "crawl":
                self._crawl_queue.put(task_id)
            else:
                self._convert_queue.put(task_id)
            return {"ok": True, "task": self._public_task(refreshed)}

    def stop_task(self, task_id: str) -> dict[str, Any]:
        with self._state_lock:
            task = self.db.get_task(task_id)
            if not task:
                raise ApiError("任务不存在。", 404)
            status = task["status"]
            if status == "cancelled":
                return {"ok": True, "task": self._public_task(task)}
            if status not in ("queued", "running", "paused"):
                raise ApiError("任务已结束，无法停止。", 409)
            self.db.update_task(task_id, status="cancelled", message="正在停止…", error=None)
            finish_now = status != "running"
        if finish_now:
            if task["kind"] == "crawl":
                self._handle_crawl_cancelled(task_id, task.get("book_id"))
            else:
                self._handle_convert_cancelled(task_id, task.get("book_id"))
        refreshed = self.db.get_task(task_id) or task
        return {"ok": True, "task": self._public_task(refreshed)}

    def delete_book(self, book_id: str) -> None:
        with self._state_lock:
            book = self.db.get_book(book_id)
            if not book:
                raise ApiError("这本书不存在。", 404)
            active = self.db.active_tasks_for_book(book_id)
            if active:
                raise ApiError("这本书有任务正在进行中，暂时不能删除。", 409)
            book_dir = self.books_dir / book_id
            try:
                resolved_dir = book_dir.resolve()
                books_root = self.books_dir.resolve()
                if books_root in resolved_dir.parents:
                    shutil.rmtree(resolved_dir, ignore_errors=True)
            except OSError:
                logger.warning("删除书籍文件失败：%s", book_dir)
            self.db.delete_book(book_id)

    def _book_simplified_ready(self, book: dict[str, Any]) -> bool:
        """简体版是否已生成并已存入数据库。"""
        if book.get("simplified_status") != "done":
            return False
        if int(book.get("original_simplified") or 0):
            return True
        return self.db.count_simplified_contents(str(book["id"])) > 0

    def chapter_list(self, book_id: str) -> dict[str, Any]:
        book = self.db.get_book(book_id)
        if not book:
            raise ApiError("这本书不存在。", 404)
        with self._state_lock:
            threshold = self._noncompliant_word_threshold
        rows = self.db.get_all_chapters(book_id, include_content=False)
        volume_titles = self._chapter_volume_titles(rows)
        simplified_ready = self._book_simplified_ready(book)
        chapters: list[dict[str, Any]] = []
        for row in rows:
            title = row.get("title") or ""
            volume_title = volume_titles.get(int(row["idx"]), "")
            # 简体版已就绪时只做一次繁转简：既得到简体标题，也能用它判断
            # 原标题是否已经是简体，避免几千章各转换两遍。
            if simplified_ready:
                simplified_title = traditional_to_simplified(title)
                simplified_volume_title = (
                    traditional_to_simplified(volume_title)
                    if volume_title
                    else None
                )
            else:
                simplified_title = None
                simplified_volume_title = None
            chapters.append(
                {
                    "idx": int(row["idx"]),
                    "title": title,
                    "is_simplified": (
                        simplified_title == title
                        if simplified_ready
                        else is_simplified_title(title)
                    ),
                    "url": row.get("url") or "",
                    "kind": row.get("kind") or "chapter",
                    "volume_title": volume_title,
                    "crawled": bool(row.get("crawled")),
                    "word_count": int(row.get("word_count") or 0),
                    "crawled_at": row.get("crawled_at"),
                    "simplified_title": simplified_title,
                    "simplified_volume_title": simplified_volume_title,
                }
            )
        for chapter in chapters:
            chapter["noncompliant"] = bool(
                chapter["crawled"]
                and chapter["kind"] != "volume"
                and chapter["word_count"] < threshold
            )
        # 卷条目只是分组标题，不占章节序号。序号按真正的章节连续编号；
        # idx 仍然是数据库里的定位号，接口调用、更换正文等继续使用 idx。
        ordinal = 0
        for chapter in chapters:
            if chapter["kind"] == "volume":
                chapter["ordinal"] = None
                continue
            ordinal += 1
            chapter["ordinal"] = ordinal
        # 卷条目只是目录结构，不单独作为章节列在「章节管理」里。
        # 计数也只统计真正的章节，避免和隐藏卷之后的列表数量对不上。
        chapter_rows = [
            chapter for chapter in chapters if chapter["kind"] != "volume"
        ]
        downloaded_count = sum(1 for chapter in chapter_rows if chapter["crawled"])
        noncompliant_count = sum(
            1 for chapter in chapter_rows if chapter["noncompliant"]
        )
        active = self.db.active_tasks_for_book(book_id)
        return {
            "book": self._public_book(book, active[0] if active else None),
            "last_listened": self.db.last_listened(book_id),
            "failed_count": sum(
                1 for chapter in chapter_rows if not chapter["crawled"]
            ),
            "downloaded_count": downloaded_count,
            "noncompliant_count": noncompliant_count,
            "noncompliant_word_threshold": threshold,
            "chapters": chapters,
        }

    def chapter_detail(self, book_id: str, idx: int) -> dict[str, Any]:
        """读取本地书库里某一章的正文，供章节管理里的「阅读」使用。"""
        book = self.db.get_book(book_id)
        if not book:
            raise ApiError("这本书不存在。", 404)
        chapter = self.db.get_chapter(book_id, idx, include_content=True)
        if not chapter:
            raise ApiError("章节不存在。", 404)
        if not chapter.get("crawled") or chapter.get("content") is None:
            raise ApiError("这一章还没有下载正文，暂时无法阅读。", 409)
        with self._state_lock:
            threshold = self._noncompliant_word_threshold

        # 只需要全部章节的元数据来算卷名和上一章 / 下一章；不要为了读一章
        # 就把整本书（可能 20MB 以上）的全部正文都读进内存。
        rows = self.db.get_all_chapters(book_id, include_content=False)
        volume_titles = self._chapter_volume_titles(rows)
        ordinal = 0
        for row in rows:
            row["volume_title"] = volume_titles.get(int(row["idx"]), "")
            if (row.get("kind") or "chapter") == "volume":
                continue
            ordinal += 1
            row["ordinal"] = ordinal
        # 卷条目没有正文，上一章 / 下一章只在真正的章节之间跳转。
        downloaded = [
            row
            for row in rows
            if row.get("crawled")
            and (row.get("kind") or "chapter") != "volume"
        ]
        position = next(
            (i for i, row in enumerate(downloaded) if int(row["idx"]) == idx),
            None,
        )
        prev_row = (
            downloaded[position - 1]
            if position is not None and position > 0
            else None
        )
        next_row = (
            downloaded[position + 1]
            if position is not None and position + 1 < len(downloaded)
            else None
        )
        simplified_available, simplified_content = self._chapter_simplified_text(
            book, idx
        )
        # 之前给每一章都做了繁转简标题（几千次转换），但响应里只有上一章 /
        # 下一章会用到标题，只转换真正需要的几章。
        for row in (prev_row, next_row):
            if row is None:
                continue
            if simplified_available:
                row["simplified_title"] = traditional_to_simplified(
                    str(row.get("title") or "")
                )
                row["simplified_volume_title"] = (
                    traditional_to_simplified(
                        str(row.get("volume_title") or "")
                    )
                    if row.get("volume_title")
                    else None
                )
            else:
                row["simplified_title"] = None
                row["simplified_volume_title"] = None
        return {
            "book": self._public_book(book, None),
            "chapter": {
                "idx": int(chapter["idx"]),
                "ordinal": next(
                    (
                        int(row.get("ordinal") or 0)
                        for row in rows
                        if int(row["idx"]) == idx
                    ),
                    0,
                ),
                "title": chapter.get("title") or "",
                "is_simplified": is_simplified_title(
                    str(chapter.get("title") or "")
                ),
                "volume_title": volume_titles.get(int(chapter["idx"]), ""),
                "simplified_title": (
                    traditional_to_simplified(
                        str(chapter.get("title") or "")
                    )
                    if simplified_available
                    else None
                ),
                "simplified_volume_title": (
                    traditional_to_simplified(
                        str(volume_titles.get(int(chapter["idx"]), ""))
                    )
                    if simplified_available
                    and volume_titles.get(int(chapter["idx"]))
                    else None
                ),
                "content": chapter.get("content") or "",
                "word_count": int(chapter.get("word_count") or 0),
                "crawled_at": chapter.get("crawled_at"),
                "url": chapter.get("url") or "",
                "noncompliant": bool(
                    (chapter.get("kind") or "chapter") != "volume"
                    and int(chapter.get("word_count") or 0) < threshold
                ),
                "simplified_available": simplified_available,
                "simplified_content": (
                    simplified_content if simplified_available else None
                ),
            },
            "prev": self._chapter_ref(prev_row),
            "next": self._chapter_ref(next_row),
            "downloaded_count": len(downloaded),
            "downloaded_position": (
                position + 1 if position is not None else None
            ),
        }

    def _chapter_simplified_text(
        self,
        book: dict[str, Any],
        idx: int,
    ) -> tuple[bool, str]:
        """从数据库取这一章的简体正文；没有可用简体版时返回 (False, "")。"""
        if book.get("simplified_status") != "done":
            return False, ""
        stored = self.db.get_chapter_simplified_content(book["id"], idx)
        if stored is not None:
            return True, stored
        if not int(book.get("original_simplified") or 0):
            return False, ""
        # 原文本身就是简体时，简体版直接用数据库里的原文正文。
        chapter = self.db.get_chapter(book["id"], idx, include_content=True)
        if not chapter or chapter.get("content") is None:
            return False, ""
        return True, str(chapter.get("content") or "")

    def _backfill_simplified_contents(self) -> None:
        """把已有整本简体 TXT 的逐章正文回填到数据库（只做未回填的书）。"""
        for book in self.db.list_books():
            book_id = str(book["id"])
            if book.get("simplified_status") != "done":
                continue
            if int(book.get("original_simplified") or 0):
                continue
            if self.db.count_simplified_contents(book_id) > 0:
                continue
            relative = book.get("simplified_file")
            if not relative:
                continue
            try:
                path = self._abs_path(str(relative))
                text = path.read_text(encoding="utf-8-sig")
            except (OSError, UnicodeDecodeError, ApiError) as exc:
                logger.warning("回填简体正文失败：%s %s", book_id, exc)
                continue
            chapters = self.db.get_all_chapters(book_id, include_content=False)
            blocks, titles = self._split_simplified_chapters_and_titles(
                text, chapters
            )
            if blocks:
                self.db.save_simplified_contents(book_id, blocks)
                self.db.save_simplified_titles(book_id, titles)

    def _split_simplified_chapters(
        self, text: str, chapters: list[dict[str, Any]]
    ) -> dict[int, str]:
        blocks, _titles = self._split_simplified_chapters_and_titles(text, chapters)
        return blocks

    def _split_simplified_chapters_and_titles(
        self, text: str, chapters: list[dict[str, Any]]
    ) -> tuple[dict[int, str], dict[int, str]]:
        """把整本简体 TXT 拆回逐章正文。

        _render_book_text 导出的章节标题不缩进，正文行缩进 4 个空格。正常情况
        按这个结构切分；如果转换接口改动了行数（缩进恢复会失效），再退回到按
        原文/简体标题顺序查找。找不到的章节不会出现在结果里。返回
        (逐章正文, 翻译后的章节标题)。
        """
        available = [chapter for chapter in chapters if _chapter_has_body(chapter)]
        if not available:
            return {}, {}
        cleaned = _strip_legacy_book_header(text)
        lines = cleaned.replace("\r\n", "\n").replace("\r", "\n").split("\n")
        headings = [
            index
            for index, line in enumerate(lines)
            if line.strip() and not line[:1].isspace()
        ]
        positions: list[int] | None = None
        heading_kinds = _simplified_heading_kinds(chapters)
        if len(headings) == len(heading_kinds):
            positions = [
                position
                for position, is_chapter in zip(headings, heading_kinds)
                if is_chapter
            ]
            # 正文结束位置是下一个顶头标题（可能是卷标题），不只是下一章。
            next_heading = {
                position: headings[index + 1]
                if index + 1 < len(headings)
                else len(lines)
                for index, position in enumerate(headings)
            }
            block_ends = [next_heading[position] for position in positions]
        else:
            # 转换接口改动了行数时，按标题查找。先一次性建好「规范化标题 →
            # 行号列表」的索引，避免每一章都要从头扫描整本简体 TXT。
            line_indexes: dict[str, list[int]] = {}
            for index, line in enumerate(lines):
                if not line.strip():
                    continue
                normalized = _normalize_chapter_heading(line)
                if normalized:
                    line_indexes.setdefault(normalized, []).append(index)
            positions = []
            cursor = 0
            for chapter in available:
                title = (chapter.get("title") or "").strip() or f"第{chapter['idx']}章"
                targets = {
                    _normalize_chapter_heading(title),
                    _normalize_chapter_heading(traditional_to_simplified(title)),
                }
                targets.discard("")
                found = None
                for target in targets:
                    indexes = line_indexes.get(target)
                    if not indexes:
                        continue
                    at = bisect_left(indexes, cursor)
                    if at < len(indexes) and (
                        found is None or indexes[at] < found
                    ):
                        found = indexes[at]
                if found is None:
                    return {}, {}
                positions.append(found)
                cursor = found + 1
            block_ends = positions[1:] + [len(lines)]

        titles: dict[int, str] = {
            int(chapter["idx"]): lines[position].strip()
            for chapter, position in zip(available, positions)
        }
        blocks: dict[int, str] = {}
        for order, chapter in enumerate(available):
            start = positions[order] + 1
            end = block_ends[order]
            body_lines = [line.strip() for line in lines[start:end]]
            while body_lines and not body_lines[0]:
                body_lines.pop(0)
            while body_lines and not body_lines[-1]:
                body_lines.pop()
            blocks[int(chapter["idx"])] = "\n".join(body_lines)
        return blocks, titles

    @staticmethod
    def _chapter_ref(row: dict[str, Any] | None) -> dict[str, Any] | None:
        if not row:
            return None
        return {
            "idx": int(row["idx"]),
            "ordinal": row.get("ordinal"),
            "title": row.get("title") or "",
            "is_simplified": is_simplified_title(str(row.get("title") or "")),
            "volume_title": row.get("volume_title") or "",
            "simplified_title": row.get("simplified_title") or None,
            "simplified_volume_title": (
                row.get("simplified_volume_title") or None
            ),
        }

    @staticmethod
    def _chapter_volume_titles(
        chapters: list[dict[str, Any]],
    ) -> dict[int, str]:
        """返回每个章节的有效卷标题。

        分表后章节通过 volume_id 指向所属卷（卷名称可以重复、章节也可以
        和卷同名）；没有 volume_id 的旧形状数据才退回按目录顺序取前面
        最近的卷条目。没有卷条目的书可以在章节上保存单独的卷名覆盖
        （volume_title_override）。
        """
        titles: dict[int, str] = {}
        volume_titles_by_id = _volume_titles_by_id(chapters)
        current = ""
        for chapter in chapters:
            if (chapter.get("kind") or "chapter") == "volume":
                current = str(chapter.get("title") or "").strip()
                continue
            title = _effective_volume_title(
                chapter, volume_titles_by_id, current
            )
            if title:
                titles[int(chapter["idx"])] = title
        return titles

    @staticmethod
    def _chapter_volume_row(
        chapters: list[dict[str, Any]], idx: int
    ) -> dict[str, Any] | None:
        """返回这个章节所属的卷条目。优先按章节的 volume_id 关系查找。"""
        target = next(
            (
                chapter
                for chapter in chapters
                if (chapter.get("kind") or "chapter") != "volume"
                and int(chapter["idx"]) == idx
            ),
            None,
        )
        if target is not None and "volume_id" in target:
            volume_id = target.get("volume_id")
            if volume_id is None:
                return None
            for chapter in chapters:
                if (chapter.get("kind") or "chapter") != "volume":
                    continue
                if chapter.get("id") is None:
                    continue
                if int(chapter["id"]) == int(volume_id):
                    return chapter
            return None
        # 旧形状数据没有 volume_id：退回按目录顺序找前面最近的卷条目。
        current: dict[str, Any] | None = None
        for chapter in chapters:
            if int(chapter["idx"]) >= idx:
                break
            if (chapter.get("kind") or "chapter") == "volume":
                current = chapter
        return current

    def _manual_chapter_text(self, content: Any, file_base64: Any) -> str:
        if isinstance(file_base64, str) and file_base64.strip():
            compact = re.sub(r"\s+", "", file_base64)
            try:
                raw = base64.b64decode(compact, validate=True)
            except (binascii.Error, ValueError) as exc:
                raise ApiError("上传文件读取失败，请重新选择 TXT 文件。", 400) from exc
            if len(raw) > _MAX_MANUAL_CHAPTER_BYTES:
                raise ApiError(
                    f"章节内容过大，最多支持 {_MAX_MANUAL_CHAPTER_BYTES // (1024 * 1024)} MB。",
                    400,
                )
            text = _decode_chapter_upload(raw)
        elif isinstance(content, str):
            if len(content.encode("utf-8")) > _MAX_MANUAL_CHAPTER_BYTES:
                raise ApiError(
                    f"章节内容过大，最多支持 {_MAX_MANUAL_CHAPTER_BYTES // (1024 * 1024)} MB。",
                    400,
                )
            text = content
        else:
            raise ApiError("请粘贴章节正文，或上传 TXT 文件。", 400)
        text = _normalize_manual_chapter_text(text)
        if not text:
            raise ApiError("章节正文不能为空。", 400)
        return text

    def replace_chapter(
        self,
        book_id: str,
        idx: int,
        *,
        content: Any = None,
        file_base64: Any = None,
        title: Any = None,
        volume_title: Any = None,
        expected_revision: Any = None,
    ) -> dict[str, Any]:
        with self._state_lock:
            book = self.db.get_book(book_id)
            if not book:
                raise ApiError("这本书不存在。", 404)
            active = self.db.active_tasks_for_book(book_id)
            if active:
                kind = active[0]["kind"]
                label = "爬取" if kind == "crawl" else "简体转换"
                raise ApiError(
                    f"这本书有{label}任务正在进行中，暂时不能替换章节。", 409
                )
            if expected_revision is not None:
                from .canonical import summary
                if not isinstance(expected_revision, str) or summary(self, book_id)["revision"] != expected_revision:
                    raise ApiError("书籍已在其他页面修改，请重新加载章节后再保存。", 409)
            chapter = self.db.get_chapter(book_id, idx)
            if not chapter:
                raise ApiError("章节不存在。", 404)
            if (chapter.get("kind") or "chapter") == "volume":
                raise ApiError("卷标题不能在这里修改。", 400)
            new_title = (
                _validate_chapter_heading(title, "章节名")
                if title is not None
                else (chapter.get("title") or f"第{idx}章")
            )
            volume_idx: int | None = None
            new_volume_title: str | None = None
            volume_override = False
            if volume_title is not None:
                rows = self.db.get_all_chapters(book_id, include_content=False)
                volume_row = self._chapter_volume_row(rows, idx)
                new_volume_title = _validate_chapter_heading(
                    volume_title, "卷名", allow_empty=True
                )
                if volume_row is not None:
                    volume_idx = int(volume_row["idx"])
                else:
                    volume_override = True
            has_content = content is not None or (
                isinstance(file_base64, str) and bool(file_base64.strip())
            )
            if not has_content and title is None and volume_title is None:
                raise ApiError("请填写要保存的章节正文、章节名或卷名。", 400)
            keyword_filtered = False
            keyword_replacements = 0
            if has_content:
                text = self._manual_chapter_text(content, file_base64)
                keywords = self.db.list_keyword_strings()
                if keywords:
                    text, keyword_replacements = _replace_blocked_keywords(
                        text, keywords
                    )
                    text = text.strip()
                    keyword_filtered = True
                word_count = len(re.sub(r"\s", "", text))
            else:
                text = ""
                word_count = int(chapter.get("word_count") or 0)
            if has_content:
                crawled, _words = self.db.save_chapter(
                    book_id,
                    idx,
                    title=new_title,
                    content=text,
                    word_count=word_count,
                    keyword_applied=keyword_filtered,
                )
            else:
                if new_title != (chapter.get("title") or ""):
                    self.db.update_chapter_title(book_id, idx, new_title)
                crawled = int(
                    (self.db.get_book(book_id) or book).get(
                        "crawled_chapters"
                    )
                    or 0
                )
            if new_volume_title is not None and volume_idx is not None:
                self.db.update_chapter_title(
                    book_id, volume_idx, new_volume_title
                )
            elif new_volume_title is not None and volume_override:
                # 没有卷条目的书允许给这一章单独设置 / 清除卷名。
                self.db.update_chapter_volume_override(
                    book_id, idx, new_volume_title or None
                )
            simplified_invalidated = self._invalidate_simplified(book_id)

            remaining = self.db.get_pending_chapters(book_id)
            if remaining:
                status = "partial" if crawled > 0 else "failed"
                error = _truncate(
                    f"还有 {len(remaining)} 章未获取，可点击「继续爬取」或使用「补救」补充。"
                )
                completed_at = None
            else:
                status = "completed"
                error = None
                completed_at = book.get("completed_at") or now_utc()
            self.db.update_book(
                book_id,
                status=status,
                error=error,
                completed_at=completed_at,
            )
            updated = self.db.get_book(book_id) or book
            refreshed = self.db.get_chapter(book_id, idx) or chapter
            volume_titles = self._chapter_volume_titles(
                self.db.get_all_chapters(book_id, include_content=False)
            )
            chapter_crawled = bool(refreshed.get("crawled"))
            logger.info(
                "手动替换章节：《%s》第 %s 章（%d 字，共 %d/%d 章）",
                book.get("title") or "",
                idx,
                word_count,
                crawled,
                int(book.get("total_chapters") or 0),
            )
            return {
                "ok": True,
                "book": self._public_book(updated, None),
                "chapter": {
                    "idx": idx,
                    "title": refreshed.get("title") or "",
                    "volume_title": volume_titles.get(idx, ""),
                    "crawled": chapter_crawled,
                    "word_count": int(refreshed.get("word_count") or word_count),
                    "crawled_at": refreshed.get("crawled_at"),
                    "noncompliant": chapter_crawled
                    and word_count < self._noncompliant_word_threshold,
                },
                "failed_count": len(remaining),
                "downloaded_count": crawled,
                "simplified_invalidated": simplified_invalidated,
                "keyword_filtered": keyword_filtered,
                "keyword_replacements": keyword_replacements,
            }

    def insert_chapter(
        self,
        book_id: str,
        idx: int,
        *,
        position: Any = None,
        text: Any = None,
    ) -> dict[str, Any]:
        """在某一章之前 / 之后插入粘贴的章节（卷 + 章 + 正文）。

        粘贴文本第一行是「第X卷」「第X章」等标题时按标题拆开；完全没有章节
        标题时把整段当正文，并按锚点章节的编号 ±1 自动命名。粘贴里有卷标题
        时以卷标题为准（复用同名卷或新建卷），没有卷标题时继承锚点章节的卷。
        """
        with self._state_lock:
            book = self.db.get_book(book_id)
            if not book:
                raise ApiError("这本书不存在。", 404)
            active = self.db.active_tasks_for_book(book_id)
            if active:
                kind = active[0]["kind"]
                label = "爬取" if kind == "crawl" else "简体转换"
                raise ApiError(
                    f"这本书有{label}任务正在进行中，暂时不能插入章节。", 409
                )
            chapter = self.db.get_chapter(book_id, idx)
            if not chapter:
                raise ApiError("章节不存在。", 404)
            if (chapter.get("kind") or "chapter") == "volume":
                raise ApiError("卷标题不能作为插入位置。", 400)
            raw_position = (
                position.strip().lower() if isinstance(position, str) else ""
            )
            if raw_position in ("before", "prev", "前", "之前"):
                place = "before"
            elif raw_position in ("after", "next", "后", "之后"):
                place = "after"
            else:
                raise ApiError("请选择在此章之前还是之后插入。", 400)
            if not isinstance(text, str):
                raise ApiError("请粘贴包含章节标题和正文的内容。", 400)
            if len(text.encode("utf-8")) > _MAX_MANUAL_CHAPTER_BYTES:
                raise ApiError(
                    f"粘贴内容过大，最多支持 "
                    f"{_MAX_MANUAL_CHAPTER_BYTES // (1024 * 1024)} MB。",
                    400,
                )
            normalized_text = _normalize_manual_chapter_text(text)
            if not normalized_text:
                raise ApiError("请粘贴包含章节标题和正文的内容。", 400)
            blocks = _parse_inserted_chapter_blocks(normalized_text)
            chapter_blocks = [
                block for block in blocks if block.get("kind") == "chapter"
            ]
            if not chapter_blocks:
                raise ApiError(
                    "粘贴内容需要同时包含章节标题和正文。", 400
                )

            rows = self.db.get_all_chapters(book_id, include_content=False)
            volume_titles = self._chapter_volume_titles(rows)
            anchor_effective_volume = volume_titles.get(idx, "")
            anchor_ordinal = 0
            anchor_row: dict[str, Any] | None = None
            for row in rows:
                if (row.get("kind") or "chapter") != "volume":
                    anchor_ordinal += 1
                if int(row["idx"]) == idx and (
                    (row.get("kind") or "chapter") != "volume"
                ):
                    anchor_row = row
                    break
            if anchor_row is None:
                anchor_row = rows[0] if rows else {}
            anchor_volume_id = anchor_row.get("volume_id")
            anchor_override = anchor_row.get("volume_title_override")

            # 粘贴文本完全没有章节标题时，按锚点章节的编号 ±1 自动命名。
            # 若有多段无标题正文，之前插入时按从远到近编号，之后插入时递增。
            untitled = [
                block for block in chapter_blocks if not block.get("title")
            ]
            for offset, block in enumerate(untitled):
                if place == "before":
                    delta = -(len(untitled) - offset)
                else:
                    delta = offset + 1
                block["title"] = _insert_auto_chapter_title(
                    str(chapter.get("title") or ""),
                    delta,
                    anchor_ordinal,
                )

            volumes_by_title: dict[str, list[dict[str, Any]]] = {}
            for row in rows:
                if (row.get("kind") or "chapter") == "volume":
                    title = str(row.get("title") or "").strip()
                    if title:
                        volumes_by_title.setdefault(title, []).append(row)

            keywords = self.db.list_keyword_strings()
            keyword_filtered = False
            keyword_replacements = 0
            created_volume_keys: dict[str, str] = {}
            entries: list[dict[str, Any]] = []
            pasted_volume: str | None = None
            for block in blocks:
                if block.get("kind") == "volume":
                    pasted_volume = str(block.get("title") or "").strip()
                    continue
                content = str(block.get("content") or "")
                if keywords:
                    content, removed = _replace_blocked_keywords(
                        content, keywords
                    )
                    content = content.strip()
                    keyword_filtered = True
                    keyword_replacements += removed
                effective_volume = (
                    pasted_volume
                    if pasted_volume is not None
                    else anchor_effective_volume
                )
                entry: dict[str, Any] = {
                    "kind": "chapter",
                    "title": block.get("title") or "",
                    "content": content,
                    "url": f"insert://{book_id}/{uuid.uuid4().hex}",
                    "word_count": len(re.sub(r"\s", "", content)),
                    "crawled_at": now_utc(),
                    "volume_title_override": None,
                }
                if effective_volume:
                    if (
                        effective_volume == anchor_effective_volume
                        and anchor_override is not None
                    ):
                        entry["volume_title_override"] = effective_volume
                    elif (
                        effective_volume == anchor_effective_volume
                        and anchor_volume_id is not None
                    ):
                        entry["volume_id"] = int(anchor_volume_id)
                    else:
                        candidates = volumes_by_title.get(effective_volume) or []
                        if candidates:
                            nearest = min(
                                candidates,
                                key=lambda row: abs(int(row["idx"]) - idx),
                            )
                            entry["volume_id"] = int(nearest["id"])
                        else:
                            key = created_volume_keys.get(effective_volume)
                            if key is None:
                                key = f"insert-volume-{uuid.uuid4().hex}"
                                created_volume_keys[effective_volume] = key
                                entries.append(
                                    {
                                        "kind": "volume",
                                        "title": effective_volume,
                                        "key": key,
                                    }
                                )
                            entry["volume_key"] = key
                entries.append(entry)

            inserted = self.db.insert_chapter_entries(
                book_id, idx, place, entries
            )
            if keyword_filtered and inserted:
                for item in inserted:
                    self.db.mark_chapter_keyword_applied(
                        book_id, int(item["idx"])
                    )
                self.db.mark_book_keyword_applied(book_id)
            simplified_invalidated = self._invalidate_simplified(book_id)

            remaining = self.db.get_pending_chapters(book_id)
            crawled = int(
                (self.db.get_book(book_id) or book).get("crawled_chapters")
                or 0
            )
            if remaining:
                status = "partial" if crawled > 0 else "failed"
                error = _truncate(
                    f"还有 {len(remaining)} 章未获取，"
                    "可点击「继续爬取」或使用「补救」补充。"
                )
                completed_at = None
            else:
                status = "completed"
                error = None
                completed_at = book.get("completed_at") or now_utc()
            self.db.update_book(
                book_id,
                status=status,
                error=error,
                completed_at=completed_at,
            )
            updated = self.db.get_book(book_id) or book
            all_rows = self.db.get_all_chapters(book_id, include_content=False)
            volume_titles_after = self._chapter_volume_titles(all_rows)
            ordinal_by_idx: dict[int, int] = {}
            ordinal = 0
            for row in all_rows:
                if (row.get("kind") or "chapter") == "volume":
                    continue
                ordinal += 1
                ordinal_by_idx[int(row["idx"])] = ordinal
            row_by_idx = {
                int(row["idx"]): row
                for row in all_rows
                if (row.get("kind") or "chapter") != "volume"
            }
            inserted_refs = []
            for item in inserted:
                row = row_by_idx.get(int(item["idx"]), {})
                inserted_refs.append(
                    {
                        "idx": int(item["idx"]),
                        "ordinal": ordinal_by_idx.get(int(item["idx"])),
                        "title": str(row.get("title") or item.get("title") or ""),
                        "volume_title": volume_titles_after.get(
                            int(item["idx"]), ""
                        ),
                        "word_count": int(row.get("word_count") or 0),
                        "crawled": bool(row.get("crawled")),
                        "crawled_at": row.get("crawled_at"),
                    }
                )
            logger.info(
                "插入章节：《%s》在第 %s 章%s插入 %d 章",
                book.get("title") or "",
                idx,
                "之前" if place == "before" else "之后",
                len(inserted_refs),
            )
            return {
                "ok": True,
                "book": self._public_book(updated, None),
                "position": place,
                "inserted": inserted_refs,
                "failed_count": len(remaining),
                "downloaded_count": crawled,
                "word_count": int(updated.get("word_count") or 0),
                "simplified_invalidated": simplified_invalidated,
                "keyword_filtered": keyword_filtered,
                "keyword_replacements": keyword_replacements,
            }

    def delete_chapter(self, book_id: str, idx: int) -> dict[str, Any]:
        """真正删除一章：章节记录、正文和后面的清洗记录一起删掉。

        删除后不再把这一章留在「失败章节」里，目录按顺序重新编号。被删章节
        原位置及之后的正文脚本执行记录、整本书的标题脚本执行记录会清空，
        下次清洗会重新执行（例如 renumber_chapters 要对后面的章节重新编号）。
        """
        with self._state_lock:
            book = self.db.get_book(book_id)
            if not book:
                raise ApiError("这本书不存在。", 404)
            active = self.db.active_tasks_for_book(book_id)
            if active:
                kind = active[0]["kind"]
                label = "爬取" if kind == "crawl" else "简体转换"
                raise ApiError(
                    f"这本书有{label}任务正在进行中，暂时不能删除章节。", 409
                )
            chapter = self.db.get_chapter(book_id, idx)
            if not chapter:
                raise ApiError("章节不存在。", 404)
            if (chapter.get("kind") or "chapter") == "volume":
                raise ApiError("卷标题不能单独删除。", 400)
            result = self.db.delete_chapter(book_id, idx)
            if result is None:
                raise ApiError("章节不存在。", 404)
            simplified_invalidated = self._invalidate_simplified(book_id)

            remaining = self.db.get_pending_chapters(book_id)
            updated = self.db.get_book(book_id) or book
            crawled = int(updated.get("crawled_chapters") or 0)
            if remaining:
                status = "partial" if crawled > 0 else "failed"
                error = _truncate(
                    f"还有 {len(remaining)} 章未获取，"
                    "可点击「继续爬取」或使用「补救」补充。"
                )
                completed_at = None
            else:
                status = "completed"
                error = None
                completed_at = updated.get("completed_at") or now_utc()
            self.db.update_book(
                book_id,
                status=status,
                error=error,
                completed_at=completed_at,
            )
            updated = self.db.get_book(book_id) or updated
            rows = self.db.get_all_chapters(book_id, include_content=False)
            noncompliant_count = sum(
                1
                for row in rows
                if row.get("crawled")
                and (row.get("kind") or "chapter") != "volume"
                and int(row.get("word_count") or 0)
                < self._noncompliant_word_threshold
            )
            deleted = result["chapter"]
            logger.info(
                "删除章节：《%s》第 %s 章《%s》（共 %d/%d 章）",
                book.get("title") or "",
                idx,
                deleted.get("title") or "",
                crawled,
                int(updated.get("total_chapters") or 0),
            )
            return {
                "ok": True,
                "book": self._public_book(updated, None),
                "deleted": deleted,
                "failed_count": len(remaining),
                "downloaded_count": crawled,
                "noncompliant_count": noncompliant_count,
                "word_count": int(updated.get("word_count") or 0),
                "simplified_invalidated": simplified_invalidated,
            }

    # ------------------------------------------------------------------ 本地上传整本 TXT
    @staticmethod
    def _is_local_upload_book(book: dict[str, Any]) -> bool:
        return str(book.get("source_url") or "").startswith(_LOCAL_UPLOAD_PREFIX)

    @staticmethod
    def _clean_upload_field(value: Any, label: str, *, max_length: int = 120) -> str:
        if value is None:
            return ""
        if not isinstance(value, str):
            raise ApiError(f"{label}格式不正确。", 400)
        text = re.sub(r"\s+", " ", value).strip()
        if len(text) > max_length:
            raise ApiError(f"{label}不能超过 {max_length} 个字符。", 400)
        return text

    def canonical_list(self):
        from .canonical import list_books
        return list_books(self)

    def canonical_snapshot(self, reference):
        from .canonical import snapshot
        return snapshot(self, reference)

    def canonical_summary(self, reference):
        """Fresh authoritative revision/identity header without text rendering."""
        from .canonical import resolve, summary
        with self._state_lock:
            return summary(self,resolve(self,reference))

    def canonical_import(self, text, title, *, source="reader", alias=None, author=""):
        from .canonical import import_book
        return import_book(self, text, title, source=source, alias=alias, author=author)

    def canonical_bind_alias(self, alias, work_id, source="reader"):
        from .canonical import bind_alias
        return bind_alias(self, alias, work_id, source)

    def canonical_rename_title(self, reference, expected_revision, title):
        from .canonical import rename_title
        return rename_title(self, reference, expected_revision, title)

    def canonical_commit(self, reference, expected_revision, text):
        from .canonical import commit
        return commit(self, reference, expected_revision, text)

    def import_txt_book(
        self,
        filename: Any,
        file_base64: Any,
        *,
        title: Any = None,
        author: Any = None,
        upload_source: str = "local",
    ) -> dict[str, Any]:
        """把用户上传的整本 TXT 拆章后加入书库，并按爬取完成后的流程自动转简体。"""
        if not isinstance(filename, str) or not filename.strip():
            raise ApiError("请选择要上传的 TXT 文件。", 400)
        display_name = filename.replace("\\", "/").rsplit("/", 1)[-1].strip()
        if not display_name.lower().endswith(".txt"):
            raise ApiError("只能上传 TXT 文本文件。", 400)
        if not isinstance(file_base64, str) or not file_base64.strip():
            raise ApiError("请选择要上传的 TXT 文件。", 400)
        compact = re.sub(r"\s+", "", file_base64)
        try:
            raw = base64.b64decode(compact, validate=True)
        except (binascii.Error, ValueError) as exc:
            raise ApiError("上传文件读取失败，请重新选择 TXT 文件。", 400) from exc
        if not raw:
            raise ApiError("上传的 TXT 文件是空的。", 400)
        if len(raw) > _MAX_UPLOAD_TXT_BYTES:
            raise ApiError(
                f"文件过大，单个 TXT 文件不能超过 {_MAX_UPLOAD_TXT_BYTES // (1024 * 1024)} MB。",
                400,
            )
        text = _normalize_manual_chapter_text(_decode_chapter_upload(raw))
        if not text:
            raise ApiError("TXT 文件中没有可用的正文内容。", 400)
        try:
            plan = self._preprocess_plan()
            text, preprocess_title_changed = self._preprocess_title_text(
                text, plan
            )
        except PreprocessError as exc:
            raise ApiError(f"预处理脚本执行失败：{exc}", 400) from exc
        if not text.strip():
            raise ApiError("预处理后 TXT 文件中没有可用的正文内容。", 400)

        book_title = (
            self._clean_upload_field(title, "书名")
            or Path(display_name).stem.strip()
            or "未命名书籍"
        )
        book_author = self._clean_upload_field(author, "作者")
        try:
            chapters = parse_uploaded_txt(text)
        except ParseError as exc:
            raise ApiError(str(exc) or "TXT 文件中没有可用的正文内容。", 400) from exc
        if not chapters:
            raise ApiError("TXT 文件中没有可用的正文内容。", 400)
        try:
            preprocess_content_changed = self._preprocess_chapter_contents(
                chapters, plan
            )
        except PreprocessError as exc:
            raise ApiError(f"预处理脚本执行失败：{exc}", 400) from exc
        preprocess_applied = list(plan)
        preprocess_changed = preprocess_title_changed + preprocess_content_changed

        with self._state_lock:
            book_id = uuid.uuid4().hex
            ip_upload = upload_source == "ip"
            upload_url = f"{_IP_UPLOAD_PREFIX if ip_upload else _LOCAL_UPLOAD_PREFIX}{book_id}"
            now = now_utc()
            rows: list[dict[str, Any]] = []
            for chapter in chapters:
                kind = chapter.kind or "chapter"
                content = "" if kind == "volume" else (chapter.content or "").strip()
                rows.append(
                    {
                        "idx": int(chapter.index),
                        "title": chapter.title,
                        "url": f"{upload_url}/chapters/{chapter.index}",
                        "kind": kind,
                        "content": content,
                        "word_count": len(re.sub(r"\s", "", content)),
                        "crawled_at": now,
                    }
                )
            # Same canonical workbench/preprocessed text, not raw input bytes.
            # Compare likely candidates under the import lock before creating
            # another workbench entry; repeated TTS registration is idempotent.
            from reader_app import bookid
            def digest(value):
                return bookid.book_md5_for("", bookid.parse_book(value)["chapters"])
            canonical = self._render_book_text({"title": book_title}, rows)
            canonical_md5 = digest(canonical)
            words = sum(row["word_count"] for row in rows)
            for candidate in self.db.list_books():
                if not candidate.get("crawled_chapters") or candidate.get("status") != "completed":
                    continue
                try:
                    from .canonical import summary
                    existing = summary(self, candidate["id"])
                except ApiError:
                    continue
                if existing["book_md5"] != canonical_md5:
                    continue
                # Preserve a crawler book's original source. For a previous
                # manual upload record the now-observed upload channel without
                # changing chapter URLs or the original directory identity.
                if ip_upload and self._is_local_upload_book(candidate) and not str(candidate.get("source_url") or "").startswith(_IP_UPLOAD_PREFIX):
                    self.db.update_book(candidate["id"], source_url=f"{_IP_UPLOAD_PREFIX}{candidate['id']}")
                    candidate = self.db.get_book(candidate["id"]) or candidate
                active = self.db.active_tasks_for_book(candidate["id"])
                return {"ok": True, "book": self._public_book(candidate, active[0] if active else None),
                        "chapter_count": int(candidate.get("total_chapters") or 0), "reused": True,
                        "book_md5": canonical_md5, "preprocess_scripts": preprocess_applied,
                        "preprocess_changed_lines": preprocess_changed}
            self.db.create_book(
                book_id=book_id,
                source_url=upload_url,
                directory_url=upload_url,
                title=book_title,
                author=book_author,
                status="crawling",
                serial_status="unknown",
                chapters=[
                    {
                        "index": row["idx"],
                        "title": row["title"],
                        "url": row["url"],
                        "kind": row["kind"],
                    }
                    for row in rows
                ],
            )
            try:
                self.db.replace_chapters(book_id, rows)
                self.db.update_book(
                    book_id,
                    status="completed",
                    error=None,
                    completed_at=now_utc(),
                )
                self._record_preprocessed_book_runs(book_id, plan)
            except Exception as exc:  # noqa: BLE001
                logger.exception("添加本地 TXT 电子书失败：%s", book_id)
                self.db.delete_book(book_id)
                shutil.rmtree(self.books_dir / book_id, ignore_errors=True)
                raise ApiError(f"写入书库失败：{exc}", 500) from exc
            try:
                self._after_crawl_completed(book_id)
            except Exception:  # noqa: BLE001 - 自动转简体失败不影响已入库的书
                logger.exception("上传电子书后自动转简体失败：%s", book_id)
            updated = self.db.get_book(book_id) or {}
            active = self.db.active_tasks_for_book(book_id)
            public = self._public_book(updated, active[0] if active else None)
        logger.info(
            "上传 TXT 电子书《%s》（%s）：%d 条章节记录", book_title, book_id, len(rows)
        )
        return {
            "ok": True,
            "book": public,
            "chapter_count": len(rows),
            "preprocess_scripts": preprocess_applied,
            "preprocess_changed_lines": preprocess_changed,
            "book_md5": canonical_md5, "reused": False,
        }

    def download_info(self, book_id: str, fmt: str) -> tuple[str, str]:
        """用数据库里的章节信息组装要下载的整本 TXT，返回 (正文, 文件名)。"""
        book = self.db.get_book(book_id)
        if not book:
            raise ApiError("这本书不存在。", 404)
        filename_base = safe_filename(str(book.get("title") or "未命名书籍"))
        if fmt == "original":
            if int(book.get("crawled_chapters") or 0) <= 0:
                raise ApiError("这本书还没有可下载的正文。", 409)
            chapters = self.db.get_all_chapters(book_id, include_content=True)
            text = self._render_book_text(book, chapters)
            if not text.strip():
                raise ApiError("这本书还没有可下载的正文。", 409)
            return text, f"{filename_base}.txt"
        if fmt == "simplified":
            if not self._book_simplified_ready(book):
                raise ApiError("这本书还没有简体版本，请先点击「转为简体」。", 409)
            chapters = self.db.get_all_chapters(book_id, include_content=True)
            if (
                int(book.get("original_simplified") or 0)
                and self.db.count_simplified_contents(book_id) <= 0
            ):
                # 原文已是简体时数据库里不会再存一份简体正文。
                text = self._render_book_text(book, chapters)
            else:
                rows = self._simplified_export_chapters(book_id, chapters)
                text = self._render_book_text(book, rows)
            if not text.strip():
                raise ApiError("这本书还没有可下载的简体正文。", 409)
            return text, f"{filename_base}_简体.txt"
        raise ApiError("不支持的下载格式。", 400)

    # ------------------------------------------------------------------ 查询
    def _public_book(
        self, book: dict[str, Any], active_task: dict[str, Any] | None
    ) -> dict[str, Any]:
        has_simplified = self._book_simplified_ready(book)
        from .canonical import summary
        identity = summary(self, book["id"])
        return {
            "id": book["id"],
            "work_id": identity["work_id"],
            "book_id": identity["book_id"],
            "book_md5": identity["book_md5"],
            "tts_book_id": identity["tts_book_id"],
            "revision": identity["revision"],
            "ready": identity["ready"],
            "complete": identity["complete"],
            "title": book["title"],
            "author": book.get("author") or "",
            "intro": book.get("intro") or "",
            "published_at": book.get("published_at") or "",
            "status": book["status"],
            "total_chapters": int(book.get("total_chapters") or 0),
            "crawled_chapters": int(book.get("crawled_chapters") or 0),
            "word_count": int(book.get("word_count") or 0),
            "source_url": book.get("source_url") or "",
            "directory_url": book.get("directory_url") or "",
            "is_local_upload": self._is_local_upload_book(book),
            "upload_source": ("IP上传" if str(book.get("source_url") or "").startswith(_IP_UPLOAD_PREFIX)
                              else "本地上传" if self._is_local_upload_book(book) else ""),
            "simplified_status": book.get("simplified_status") or "none",
            "simplified_error": book.get("simplified_error"),
            "simplified_progress": float(book.get("simplified_progress") or 0),
            "simplified_provider": book.get("simplified_provider"),
            "original_simplified": bool(book.get("original_simplified")),
            "serial_status": book.get("serial_status") or "unknown",
            "error": book.get("error"),
            "created_at": book["created_at"],
            "updated_at": book["updated_at"],
            "completed_at": book.get("completed_at"),
            "last_crawled_at": self.db.get_last_crawled_at(book["id"]),
            "has_original": int(book.get("crawled_chapters") or 0) > 0,
            "has_simplified": has_simplified,
            "active_task_kind": active_task["kind"] if active_task else None,
            "active_task_status": active_task["status"] if active_task else None,
            "active_task_id": active_task["id"] if active_task else None,
        }

    def _public_task(self, task: dict[str, Any]) -> dict[str, Any]:
        book_title = ""
        book = None
        book_id = task.get("book_id")
        if book_id:
            book = self.db.get_book(book_id)
            if book:
                book_title = str(book.get("title") or "")
        if not book_title:
            # 搜索页已经知道书名时先记在任务上，排队阶段也能显示《书名》。
            book_title = str(task.get("title") or "")
        return {
            "id": task["id"],
            "kind": task["kind"],
            "status": task["status"],
            "book_id": task.get("book_id"),
            "book_title": book_title,
            "source_url": task.get("source_url"),
            "progress": float(task.get("progress") or 0),
            "message": task.get("message") or "",
            "error": task.get("error"),
            "created_at": task["created_at"],
            "updated_at": task["updated_at"],
            "finished_at": task.get("finished_at"),
            "eta_seconds": self._estimate_crawl_eta(task, book),
        }

    def _unresolved_notices(
        self, books: list[dict[str, Any]], active_tasks: list[dict[str, Any]]
    ) -> list[dict[str, Any]]:
        recent = self.db.list_recent_tasks(200)
        newest_by_source: dict[str, dict[str, Any]] = {}
        for task in recent:
            source = task.get("source_url")
            if source and source not in newest_by_source:
                newest_by_source[source] = task
        sources_with_books = {
            book.get("source_url") for book in books if book.get("source_url")
        } | {book.get("directory_url") for book in books if book.get("directory_url")}
        active_sources = {task.get("source_url") for task in active_tasks if task.get("source_url")}
        notices: list[dict[str, Any]] = []
        for task in self.db.list_failed_tasks_since(utc_minus(hours=24), limit=50):
            if task.get("book_id"):
                # 已经生成书籍的任务失败会在书籍卡片中显示，不再重复提醒。
                continue
            source = task.get("source_url") or ""
            if not source or source in active_sources or source in sources_with_books:
                continue
            newest = newest_by_source.get(source)
            if newest and newest["id"] != task["id"] and newest["created_at"] > task["created_at"]:
                continue
            notices.append(self._public_task(task))
            if len(notices) >= 5:
                break
        return notices

    def dashboard(self) -> dict[str, Any]:
        # 后台先写完书籍状态再结束任务。先取任务，避免把旧的 converting
        # 和更新后的空任务列表拼在一起。
        with self._state_lock:
            active_tasks = self.db.list_active_tasks()
            books = self.db.list_books()
        active_by_book: dict[str, dict[str, Any]] = {}
        for task in active_tasks:
            book_id = task.get("book_id")
            if book_id and book_id not in active_by_book:
                active_by_book[book_id] = task

        public_books = [
            self._public_book(book, active_by_book.get(book["id"])) for book in books
        ]
        tasks = [self._public_task(task) for task in active_tasks]
        tasks.extend(self._unresolved_notices(books, active_tasks))
        return {
            "books": public_books,
            "tasks": tasks,
            "stats": self.db.stats(),
            "translation": self.translation_settings(),
            "request_intervals": self.request_interval_settings(),
            "chapter_settings": self.chapter_settings(),
            "server_time": now_utc(),
        }

    # ------------------------------------------------------------------ 翻译接口设置
    def translation_settings(self) -> dict[str, Any]:
        return {
            "default_provider": self._translation_provider,
            "providers": [
                {"id": provider_id, "label": TRANSLATION_PROVIDER_LABELS[provider_id]}
                for provider_id in TRANSLATION_PROVIDER_IDS
            ],
        }

    def set_translation_provider(self, provider: Any) -> dict[str, Any]:
        if not isinstance(provider, str) or provider not in TRANSLATION_PROVIDER_IDS:
            raise ApiError("未知的翻译接口。", 400)
        with self._state_lock:
            self.db.set_app_setting("translation_provider", provider)
            self._translation_provider = provider
            if isinstance(self.translator, FallbackTranslator):
                self.translator.primary = provider
            return self.translation_settings()

from __future__ import annotations

import base64
import binascii
import json
import logging
import math
import os
import queue
import re
import shutil
import tempfile
import threading
import time
import uuid
from dataclasses import asdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlsplit

from .config import Settings
from .database import Database, now_utc, utc_minus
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
    parse_hjwzw_search_results,
    parse_browse_page,
    parse_categories,
    parse_chapter,
    parse_rank_types,
    parse_search_results,
    resolve_book_directory,
)
from .rate_limit import (
    DEFAULT_REQUEST_INTERVAL,
    MAX_REQUEST_INTERVAL,
    DomainRateLimiter,
    normalize_domain,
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
    build_paged_url,
    canonical_book_start_url,
    is_host_allowed,
    is_book_source_url,
    is_hjwzw_search_url,
    normalize_user_url,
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
)

_INVALID_FILENAME_RE = re.compile(r'[<>:"/\\|?*\x00-\x1f]')
_CHAPTER_READY_RETRY_DELAY = 1.0
_MAX_MANUAL_CHAPTER_BYTES = 2 * 1024 * 1024
_MAX_KEYWORD_LENGTH = 200
_BLOCKING_CHAPTER_STATUSES = {401, 403, 407, 429}
_REQUEST_INTERVAL_DEFAULT_KEY = "request_interval_default"
_REQUEST_INTERVAL_OVERRIDES_KEY = "request_interval_overrides"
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
        self.db = db or Database(self.data_dir / "library.sqlite3")
        self.db.recover_interrupted()
        self._request_interval_default, self._request_interval_overrides = (
            self._load_request_interval_settings()
        )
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
        self._crawl_queue: queue.Queue[str | None] = queue.Queue()
        self._convert_queue: queue.Queue[str | None] = queue.Queue()
        self._state_lock = threading.RLock()
        self._threads: list[threading.Thread] = []
        self._shutdown_started = False
        self._browse_lock = threading.Lock()
        self._browse_categories_cache: tuple[float, list[BookCategory], str] | None = None
        self._browse_categories_ttl = 300.0
        self._rank_lock = threading.Lock()
        self._rank_types_cache: tuple[float, list[BookCategory], str] | None = None
        self._rank_types_ttl = 300.0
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

    def _rel_path(self, path: Path) -> str:
        return path.resolve().relative_to(self.data_dir.resolve()).as_posix()

    @staticmethod
    def _simplified_name(original_relative: str) -> str:
        path = Path(original_relative)
        return str(path.with_name(f"{path.stem}_简体{path.suffix}").as_posix())

    def _new_original_relative(self, book_id: str, title: str) -> str:
        return f"books/{book_id}/{safe_filename(title)}.txt"

    @staticmethod
    def _atomic_write(path: Path, text: str) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, temp_name = tempfile.mkstemp(
            prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent)
        )
        temp_path = Path(temp_name)
        try:
            with os.fdopen(fd, "w", encoding="utf-8-sig", newline="\n") as handle:
                handle.write(text)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temp_path, path)
        except Exception:
            try:
                temp_path.unlink(missing_ok=True)
            except OSError:
                pass
            raise

    # ------------------------------------------------------------------ 文本生成
    def _render_book_text(self, book: dict[str, Any], chapters: list[dict[str, Any]]) -> str:
        available = [chapter for chapter in chapters if chapter.get("content")]
        now_text = _local_time_text()
        lines: list[str] = [f"《{book['title']}》"]
        if book.get("author"):
            lines.append(f"作者：{book['author']}")
        lines.append(f"来源：{book.get('source_url') or book.get('directory_url') or ''}")
        lines.append(f"爬取时间：{now_text}")
        lines.append(
            f"爬取章节：{book.get('crawled_chapters', 0)}/{book.get('total_chapters', 0)}"
        )
        lines.append("=" * 60)
        lines.append("")
        for chapter in available:
            title = (chapter.get("title") or "").strip() or f"第{chapter['idx']}章"
            content = (chapter.get("content") or "").strip()
            lines.append(title)
            lines.append("")
            lines.append(content)
            lines.append("")
        return "\n".join(lines).rstrip() + "\n"

    def _write_book_txt(self, book_id: str) -> str | None:
        book = self.db.get_book(book_id)
        if not book:
            return None
        chapters = self.db.get_all_chapters(book_id, include_content=True)
        if not any(chapter.get("content") for chapter in chapters):
            return None
        relative = book.get("original_file") or self._new_original_relative(book_id, book["title"])
        text = self._render_book_text(book, chapters)
        self._atomic_write(self._abs_path(relative), text)
        if relative != book.get("original_file"):
            self.db.update_book(book_id, original_file=relative)
        return relative

    def _invalidate_simplified(self, book_id: str) -> None:
        book = self.db.get_book(book_id)
        if not book:
            return
        if book.get("simplified_file"):
            try:
                self._abs_path(book["simplified_file"]).unlink(missing_ok=True)
            except (OSError, ApiError):
                logger.warning("无法删除旧的简体文件：%s", book.get("simplified_file"))
        if (
            book.get("simplified_status") != "none"
            or book.get("simplified_file")
            or book.get("simplified_error")
            or book.get("simplified_progress")
        ):
            self.db.update_book(
                book_id,
                simplified_status="none",
                simplified_file=None,
                simplified_error=None,
                simplified_progress=0,
            )

    # ------------------------------------------------------------------ 队列任务
    def _enqueue_crawl_locked(
        self,
        *,
        source_url: str,
        book_id: str | None = None,
        message: str = "等待解析目录",
    ) -> dict[str, Any]:
        task = self.db.create_task(
            "crawl", book_id=book_id, source_url=source_url, message=message
        )
        self._crawl_queue.put(task["id"])
        return task

    def _queue_resume_locked(self, book: dict[str, Any]) -> dict[str, Any]:
        message = "准备检查更新" if book.get("status") == "completed" else "准备继续爬取"
        return self._enqueue_crawl_locked(
            source_url=book.get("source_url") or book.get("directory_url") or "",
            book_id=book["id"],
            message=message,
        )

    def _queue_book_locked(self, normalized_url: str) -> dict[str, Any]:
        target_url = canonical_book_start_url(normalized_url)
        existing = self.db.find_book_by_source(target_url) or self.db.find_book_by_directory(
            target_url
        )
        if existing:
            active = self.db.active_tasks_for_book(existing["id"])
            if active:
                raise ApiError(
                    f"《{existing['title']}》已有任务正在进行中，请等待完成后再试。", 409
                )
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
        task = self._enqueue_crawl_locked(source_url=target_url)
        return {"type": "queued", "task": task, "resumed": False, "update_check": False}

    def _merge_directory_chapters(
        self, book: dict[str, Any], directory: BookDirectory
    ) -> int:
        """把目录里新增的章节追加到本地，绝不覆盖已有章节。"""
        existing = self.db.get_all_chapters(book["id"], include_content=False)
        existing_urls = {str(row.get("url") or "") for row in existing}
        used_indexes = {int(row["idx"]) for row in existing}
        next_index = max(used_indexes, default=0) + 1
        additions: list[dict[str, Any]] = []
        for chapter in directory.chapters:
            url = str(chapter.url or "")
            if not url or url in existing_urls:
                continue
            idx = int(chapter.index)
            if idx <= 0 or idx in used_indexes:
                idx = next_index
            next_index = max(next_index, idx + 1)
            additions.append(
                {"idx": idx, "title": chapter.title, "url": url}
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
            else:
                self._finalize_crawl(task_id, current["id"], [])
            return
        if added:
            self.db.update_task(
                task_id,
                message=f"发现 {added} 个新章节，准备继续爬取",
            )
        self._crawl_book(task_id, current)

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
                directory = resolve_book_directory(
                    self.fetcher,
                    book.get("directory_url") or book.get("source_url") or "",
                )
                self._task_control(task_id)
                self._resume_existing_book(task_id, book, directory)
                return

            source_url = task.get("source_url") or ""
            directory = resolve_book_directory(self.fetcher, source_url)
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
                    if changes:
                        self.db.update_book(existing["id"], **changes)
                    book = self.db.get_book(existing["id"])
                    assert book is not None
                    book_id = book["id"]
                else:
                    book_id = uuid.uuid4().hex
                    title = directory.title or "未命名书籍"
                    original_relative = self._new_original_relative(book_id, title)
                    book = self.db.create_book(
                        book_id=book_id,
                        source_url=source_url,
                        directory_url=directory.directory_url,
                        title=title,
                        author=directory.author or "",
                        status="crawling",
                        original_file=original_relative,
                        chapters=[
                            {"index": chapter.index, "title": chapter.title, "url": chapter.url}
                            for chapter in directory.chapters
                        ],
                    )
                    self.db.update_task(
                        task_id,
                        book_id=book_id,
                        message=f"目录解析完成，共 {len(directory.chapters)} 章",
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
            failed_note = f"（已失败 {len(failures)} 章）" if failures else ""
            self.db.update_task(
                task_id,
                progress=min(1.0, crawled_before / total),
                message=f"正在爬取 {min(crawled_before + 1, total)}/{total} 章：{short_title}{failed_note}",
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
                                f"章节加载较慢，重试 {attempt + 1}/{attempts - 1}："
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
                message=f"已爬取 {crawled}/{total} 章"
                + (f"，{len(failures)} 章失败" if failures else ""),
            )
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
        original_relative: str | None = None
        try:
            original_relative = self._write_book_txt(book_id)
        except Exception as exc:  # noqa: BLE001
            logger.exception("生成 TXT 失败：%s", book_id)
            self._handle_crawl_failure(task_id, book_id, f"生成 TXT 文件失败：{exc}")
            return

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
                    original_file=original_relative,
                    crawled_chapters=crawled,
                    word_count=int(book.get("word_count") or 0),
                )
                message = f"已爬取 {crawled}/{total} 章，仍有 {len(remaining)} 章失败"
            else:
                self.db.update_book(
                    book_id,
                    status="failed",
                    error=error,
                    original_file=original_relative,
                )
                message = "所有章节均爬取失败"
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
            original_file=original_relative,
            crawled_chapters=total,
            completed_at=completed_at,
        )
        message = f"《{book['title']}》爬取完成，共 {total} 章"
        self.db.update_task(task_id, progress=1.0, message=message)
        self.db.finish_task(task_id, status="completed", message=message)
        logger.info(message)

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
                try:
                    self._write_book_txt(book_id)
                except Exception:  # noqa: BLE001
                    logger.exception("异常处理时生成 TXT 失败：%s", book_id)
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
        try:
            self._write_book_txt(book_id)
        except Exception:  # noqa: BLE001
            logger.exception("停止任务时生成 TXT 失败：%s", book_id)
        self.db.update_book(
            book_id,
            status=status,
            error=None if status == "completed" else error,
        )

    def _handle_crawl_paused(self, task_id: str, book_id: str | None) -> None:
        task = self.db.get_task(task_id)
        if not task or task["status"] != "paused":
            return
        self.db.update_task(task_id, message="已暂停，可随时继续")
        if book_id:
            book = self.db.get_book(book_id)
            if book and book.get("status") in ("crawling", "paused"):
                self.db.update_book(book_id, status="paused")
                try:
                    self._write_book_txt(book_id)
                except Exception:  # noqa: BLE001
                    logger.exception("暂停任务时生成 TXT 失败：%s", book_id)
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

            original_relative = self._write_book_txt(book_id)
            if not original_relative:
                raise TranslationError("还没有可以转换的正文内容，请先完成爬取。")
            original_path = self._abs_path(original_relative)
            try:
                original_text = original_path.read_text(encoding="utf-8-sig")
            except OSError as exc:
                raise TranslationError(f"读取原文文件失败：{exc}") from exc
            if not original_text.strip():
                raise TranslationError("原文内容为空，无法转换。")

            simplified_relative = (
                book.get("simplified_file")
                or self._simplified_name(original_relative)
            )
            self.db.update_book(
                book_id,
                simplified_status="converting",
                simplified_error=None,
                simplified_progress=0,
            )

            state = {"last_time": 0.0, "last_ratio": -1.0}

            def on_progress(done: int, total: int) -> None:
                self._task_control(task_id)
                ratio = 1.0 if total <= 0 else min(1.0, done / total)
                now = time.monotonic()
                if (
                    done < total
                    and now - state["last_time"] < 0.4
                    and ratio - state["last_ratio"] < 0.02
                ):
                    return
                state["last_time"] = now
                state["last_ratio"] = ratio
                percent = int(ratio * 100)
                self.db.update_task(
                    task_id, progress=ratio, message=f"正在转换 {percent}%"
                )
                self.db.update_book(book_id, simplified_progress=ratio)

            converted = self.translator.convert(
                original_text, "简", progress_callback=on_progress
            )
            self._task_control(task_id)
            if not isinstance(converted, str) or not converted.strip():
                raise TranslationError("转换服务返回了空内容。")
            self._atomic_write(self._abs_path(simplified_relative), converted)
            self.db.update_book(
                book_id,
                simplified_status="done",
                simplified_file=simplified_relative,
                simplified_error=None,
                simplified_progress=1.0,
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
            self._handle_convert_failure(task_id, book_id, "服务已停止，转换任务已中断，请重试。")
        except TranslationError as exc:
            self._handle_convert_failure(task_id, book_id, str(exc))
        except Exception as exc:  # noqa: BLE001
            logger.exception("转换任务 %s 异常", task_id)
            self._handle_convert_failure(task_id, book_id, f"转换异常：{exc}")

    def _handle_convert_failure(self, task_id: str, book_id: str | None, message: str) -> None:
        error = _truncate(message or "转换失败")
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
        self.db.update_task(task_id, message="转换已暂停，可随时继续")
        if book_id:
            book = self.db.get_book(book_id)
            if book and book.get("simplified_status") in ("converting", "paused"):
                self.db.update_book(book_id, simplified_status="paused")
        logger.info("转换任务 %s 已暂停", task_id)

    def _handle_convert_cancelled(self, task_id: str, book_id: str | None) -> None:
        task = self.db.get_task(task_id)
        if not task or task["status"] != "cancelled":
            return
        error = _truncate("转换已停止，可点击「重试转换」重新开始。")
        if book_id:
            self.db.update_book(
                book_id,
                simplified_status="failed",
                simplified_error=error,
                simplified_progress=0,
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
        books: list[Any], *, query: str, source_url: str
    ) -> dict[str, Any]:
        message = (
            f"在黄金屋中文网找到 {len(books)} 本小说，请点击「下载」开始采集。"
            if books
            else "没有找到匹配的小说，请换一个关键词。"
        )
        return {
            "type": "search",
            "site": "hjwzw",
            "query": query,
            "source_url": source_url,
            "books": [
                {"title": book.title, "url": book.url, "intro": book.intro}
                for book in books
            ],
            "message": message,
        }

    def search_books(self, site: Any, query: Any) -> dict[str, Any]:
        """在指定站点按书名搜索。目前仅黄金屋中文网支持。"""
        site_id = str(site or "").strip().lower()
        if not site_id:
            raise ApiError("请选择要搜索的站点。", 400)
        if site_id == "b111":
            raise ApiError(
                "云台书屋暂不支持按书名搜索，请使用排行榜、分类阅读或粘贴作品链接。",
                400,
            )
        if site_id != "hjwzw":
            raise ApiError("不支持的站点。", 400)
        if not isinstance(query, str):
            raise ApiError("请输入要搜索的书名。", 400)
        keyword = query.strip()
        if not keyword:
            raise ApiError("请输入要搜索的书名。", 400)
        if len(keyword) > 100:
            raise ApiError("书名关键词过长，请精简后重试。", 400)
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
                had_simplified = bool(
                    book.get("simplified_file")
                    or book.get("simplified_status") not in (None, "none")
                )
                self._invalidate_simplified(book_id)
                if had_simplified:
                    simplified_invalidated += 1
                try:
                    self._write_book_txt(book_id)
                except Exception:  # noqa: BLE001
                    logger.exception(
                        "套用屏蔽词后重新生成 TXT 失败：%s", book_id
                    )
                    text_errors += 1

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
    def submit_crawl(self, raw_url: str) -> dict[str, Any]:
        try:
            normalized = normalize_user_url(raw_url, self.settings.allowed_hosts)
        except ValueError as exc:
            raise ApiError(str(exc), 400) from exc

        if is_book_source_url(normalized):
            with self._state_lock:
                return self._queue_book_locked(normalized)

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

    def submit_crawl_batch(self, urls: list[str]) -> dict[str, Any]:
        if not isinstance(urls, list) or not urls:
            raise ApiError("请至少选择一本书。", 400)
        if len(urls) > 100:
            raise ApiError("一次最多加入 100 本书。", 400)
        queued: list[dict[str, Any]] = []
        errors: list[dict[str, str]] = []
        seen: set[str] = set()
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
                try:
                    result = self._queue_book_locked(target)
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

    def request_simplify(self, book_id: str, *, force: bool = False) -> dict[str, Any]:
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
            task = self.db.create_task(
                "convert", book_id=book_id, source_url=book.get("source_url"), message="等待转换"
            )
            self.db.update_book(
                book_id,
                simplified_status="converting",
                simplified_progress=0,
                simplified_error=None,
            )
            self._convert_queue.put(task["id"])
            return {"type": "queued", "task": task}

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
            message = (
                "已暂停，可随时继续"
                if status == "queued"
                else "正在暂停，等待当前请求结束…"
            )
            self.db.update_task(task_id, status="paused", message=message)
            book_id = task.get("book_id")
            if book_id:
                book = self.db.get_book(book_id)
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
            if task["kind"] == "crawl":
                self.db.update_task(
                    task_id,
                    status="queued",
                    message="准备继续爬取",
                    error=None,
                )
                if book_id:
                    book = self.db.get_book(book_id)
                    if book and book.get("status") == "paused":
                        self.db.update_book(book_id, status="crawling", error=None)
            else:
                self.db.update_task(
                    task_id,
                    status="queued",
                    message="准备继续转换",
                    error=None,
                    progress=0,
                )
                if book_id:
                    book = self.db.get_book(book_id)
                    if book and book.get("simplified_status") == "paused":
                        self.db.update_book(
                            book_id,
                            simplified_status="converting",
                            simplified_error=None,
                            simplified_progress=0,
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

    def chapter_list(self, book_id: str) -> dict[str, Any]:
        book = self.db.get_book(book_id)
        if not book:
            raise ApiError("这本书不存在。", 404)
        rows = self.db.get_all_chapters(book_id, include_content=False)
        chapters = [
            {
                "idx": int(row["idx"]),
                "title": row.get("title") or "",
                "url": row.get("url") or "",
                "crawled": bool(row.get("crawled")),
                "word_count": int(row.get("word_count") or 0),
                "crawled_at": row.get("crawled_at"),
            }
            for row in rows
        ]
        downloaded_count = sum(1 for chapter in chapters if chapter["crawled"])
        active = self.db.active_tasks_for_book(book_id)
        return {
            "book": self._public_book(book, active[0] if active else None),
            "failed_count": len(chapters) - downloaded_count,
            "downloaded_count": downloaded_count,
            "chapters": chapters,
        }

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
            chapter = self.db.get_chapter(book_id, idx)
            if not chapter:
                raise ApiError("章节不存在。", 404)
            text = self._manual_chapter_text(content, file_base64)
            keywords = self.db.list_keyword_strings()
            keyword_filtered = False
            keyword_replacements = 0
            if keywords:
                text, keyword_replacements = _replace_blocked_keywords(
                    text, keywords
                )
                text = text.strip()
                keyword_filtered = True
            word_count = len(re.sub(r"\s", "", text))
            simplified_invalidated = bool(
                book.get("simplified_file")
                or book.get("simplified_status") not in (None, "none")
            )
            crawled, _words = self.db.save_chapter(
                book_id,
                idx,
                title=chapter.get("title") or f"第{idx}章",
                content=text,
                word_count=word_count,
                keyword_applied=keyword_filtered,
            )
            self._invalidate_simplified(book_id)
            try:
                self._write_book_txt(book_id)
            except Exception as exc:  # noqa: BLE001
                logger.exception("手动替换章节后重新生成 TXT 失败：%s", book_id)
                raise ApiError(
                    f"章节已保存，但重新生成 TXT 失败：{exc}", 500
                ) from exc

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
                    "crawled": True,
                    "word_count": int(refreshed.get("word_count") or word_count),
                    "crawled_at": refreshed.get("crawled_at"),
                },
                "failed_count": len(remaining),
                "downloaded_count": crawled,
                "simplified_invalidated": simplified_invalidated,
                "keyword_filtered": keyword_filtered,
                "keyword_replacements": keyword_replacements,
            }

    def download_info(self, book_id: str, fmt: str) -> tuple[Path, str]:
        book = self.db.get_book(book_id)
        if not book:
            raise ApiError("这本书不存在。", 404)
        if fmt == "original":
            if int(book.get("crawled_chapters") or 0) <= 0:
                raise ApiError("这本书还没有可下载的正文。", 409)
            try:
                relative = self._write_book_txt(book_id)
            except OSError as exc:
                raise ApiError(f"生成 TXT 文件失败：{exc}", 500) from exc
            if not relative:
                raise ApiError("这本书还没有可下载的正文。", 409)
            path = self._abs_path(relative)
            return path, path.name
        if fmt == "simplified":
            if book.get("simplified_status") != "done" or not book.get("simplified_file"):
                raise ApiError("这本书还没有简体版本，请先点击「转为简体」。", 409)
            path = self._abs_path(book["simplified_file"])
            if not path.exists():
                raise ApiError("简体文件不存在，请重新转换。", 404)
            return path, path.name
        raise ApiError("不支持的下载格式。", 400)

    # ------------------------------------------------------------------ 查询
    def _public_book(
        self, book: dict[str, Any], active_task: dict[str, Any] | None
    ) -> dict[str, Any]:
        simplified_file = book.get("simplified_file")
        has_simplified = bool(
            book.get("simplified_status") == "done"
            and simplified_file
            and (self.data_dir / simplified_file).is_file()
        )
        return {
            "id": book["id"],
            "title": book["title"],
            "author": book.get("author") or "",
            "status": book["status"],
            "total_chapters": int(book.get("total_chapters") or 0),
            "crawled_chapters": int(book.get("crawled_chapters") or 0),
            "word_count": int(book.get("word_count") or 0),
            "source_url": book.get("source_url") or "",
            "directory_url": book.get("directory_url") or "",
            "simplified_status": book.get("simplified_status") or "none",
            "simplified_error": book.get("simplified_error"),
            "simplified_progress": float(book.get("simplified_progress") or 0),
            "error": book.get("error"),
            "created_at": book["created_at"],
            "updated_at": book["updated_at"],
            "completed_at": book.get("completed_at"),
            "has_original": int(book.get("crawled_chapters") or 0) > 0,
            "has_simplified": has_simplified,
            "active_task_kind": active_task["kind"] if active_task else None,
            "active_task_status": active_task["status"] if active_task else None,
            "active_task_id": active_task["id"] if active_task else None,
        }

    @staticmethod
    def _public_task(task: dict[str, Any]) -> dict[str, Any]:
        return {
            "id": task["id"],
            "kind": task["kind"],
            "status": task["status"],
            "book_id": task.get("book_id"),
            "source_url": task.get("source_url"),
            "progress": float(task.get("progress") or 0),
            "message": task.get("message") or "",
            "error": task.get("error"),
            "created_at": task["created_at"],
            "updated_at": task["updated_at"],
            "finished_at": task.get("finished_at"),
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
        books = self.db.list_books()
        active_tasks = self.db.list_active_tasks()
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

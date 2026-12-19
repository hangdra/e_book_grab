from __future__ import annotations

import math
import re
import threading
import time
from collections.abc import Callable, Mapping
from urllib.parse import urlsplit


DEFAULT_REQUEST_INTERVAL = 3.0
MAX_REQUEST_INTERVAL = 24 * 60 * 60.0

_DOMAIN_RE = re.compile(
    r"^(?=.{1,253}$)[a-z0-9](?:[a-z0-9_-]{0,61}[a-z0-9])?"
    r"(?:\.[a-z0-9](?:[a-z0-9_-]{0,61}[a-z0-9])?)*$"
)


def normalize_domain(value: object) -> str | None:
    """把用户输入的域名/网址整理为小写主机名，无法识别时返回 None。"""
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text:
        return None
    if "://" in text:
        try:
            host = urlsplit(text).hostname or ""
        except ValueError:
            return None
    else:
        candidate = text.split("/", 1)[0].split("?", 1)[0].split("#", 1)[0]
        if "@" in candidate:
            candidate = candidate.rsplit("@", 1)[1]
        if candidate.startswith("["):
            return None
        candidate = candidate.split(":", 1)[0]
        host = candidate
    host = host.strip().rstrip(".")
    if host.startswith("*."):
        host = host[2:]
    if not host:
        return None
    try:
        host = host.encode("idna").decode("ascii")
    except UnicodeError:
        return None
    host = host.lower()
    if not _DOMAIN_RE.fullmatch(host):
        return None
    return host


def extract_hostname(url: str) -> str | None:
    try:
        host = urlsplit(url).hostname
    except ValueError:
        return None
    if not host:
        return None
    return host.lower().rstrip(".")


def coerce_interval(value: object, default: float = 0.0) -> float:
    """把设置值转为安全的非负秒数；非法值回退到 default。"""
    if isinstance(value, bool):
        return default
    try:
        seconds = float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return default
    if not math.isfinite(seconds) or seconds < 0:
        return default
    return min(seconds, MAX_REQUEST_INTERVAL)


class DomainRateLimiter:
    """线程安全的按域名请求间隔限制器（最小间隔按请求开始时间计算）。

    每次真正发出请求前调用 ``wait(url)``。它会原子地预留下一个可用时间点，
    然后在锁外等待，所以多个爬取线程、翻译调用共享同一个实例时也不会在同一
    域名上连续并发请求。
    """

    def __init__(
        self,
        *,
        default_interval: float = DEFAULT_REQUEST_INTERVAL,
        intervals: Mapping[str, float] | None = None,
        clock: Callable[[], float] | None = None,
        sleep: Callable[[float], None] | None = None,
    ) -> None:
        self._lock = threading.Lock()
        self._clock = clock or time.monotonic
        self._sleep = sleep or time.sleep
        self._default_interval = coerce_interval(
            default_interval, DEFAULT_REQUEST_INTERVAL
        )
        self._intervals: dict[str, float] = self._normalize(intervals)
        self._next_allowed: dict[str, float] = {}

    @staticmethod
    def _normalize(intervals: Mapping[str, float] | None) -> dict[str, float]:
        result: dict[str, float] = {}
        if not isinstance(intervals, Mapping):
            return result
        for raw_domain, raw_seconds in intervals.items():
            domain = normalize_domain(raw_domain)
            if not domain:
                continue
            result[domain] = coerce_interval(raw_seconds)
        return result

    @property
    def default_interval(self) -> float:
        with self._lock:
            return self._default_interval

    def intervals_copy(self) -> dict[str, float]:
        with self._lock:
            return dict(self._intervals)

    def update(
        self,
        *,
        default_interval: float | None = None,
        intervals: Mapping[str, float] | None = None,
    ) -> None:
        """热更新规则；已排队的等待不会超过新间隔太多。"""
        with self._lock:
            if default_interval is not None:
                self._default_interval = coerce_interval(
                    default_interval, self._default_interval
                )
            if intervals is not None:
                self._intervals = self._normalize(intervals)
            now = self._clock()
            for host in list(self._next_allowed):
                interval = self._resolve_locked(host)
                if interval <= 0:
                    del self._next_allowed[host]
                elif self._next_allowed[host] > now + interval:
                    self._next_allowed[host] = now + interval

    def _resolve_locked(self, host: str) -> float:
        seconds = self._intervals.get(host)
        if seconds is not None:
            return seconds
        labels = host.split(".")
        for index in range(1, len(labels)):
            seconds = self._intervals.get(".".join(labels[index:]))
            if seconds is not None:
                return seconds
        return self._default_interval

    def interval_for(self, target: str) -> float:
        """查询某个域名（或 URL）当前生效的间隔秒数。"""
        host = extract_hostname(target) if "://" in target else normalize_domain(target)
        if not host:
            with self._lock:
                return self._default_interval
        with self._lock:
            return self._resolve_locked(host)

    def wait(self, target: str) -> float:
        """为一次网络请求预约时间并等待；返回实际等待的秒数。"""
        host = extract_hostname(target)
        if not host:
            return 0.0
        with self._lock:
            interval = self._resolve_locked(host)
            if interval <= 0:
                return 0.0
            now = self._clock()
            start_at = max(now, self._next_allowed.get(host, 0.0))
            self._next_allowed[host] = start_at + interval
        delay = start_at - now
        while delay > 0:
            self._sleep(delay)
            delay = start_at - self._clock()
        return max(0.0, start_at - now)

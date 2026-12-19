from __future__ import annotations

import logging
import re
import threading
import time
from dataclasses import dataclass
from urllib.parse import urljoin, urlsplit

import requests

from .errors import FetchError, ProxyUnavailableError
from .rate_limit import DomainRateLimiter
from .urls import is_host_allowed, strip_fragment


logger = logging.getLogger(__name__)

_HEADER_CHARSET_RE = re.compile(r"charset\s*=\s*[\"']?\s*([A-Za-z0-9_.-]+)", re.IGNORECASE)
_META_CHARSET_RE = re.compile(
    rb"<meta[^>]+charset\s*=\s*[\"']?\s*([A-Za-z0-9_.-]+)", re.IGNORECASE
)

_ENCODING_ALIASES = {
    "gb2312": "gb18030",
    "gbk": "gb18030",
    "gb18030": "gb18030",
    "x-gbk": "gb18030",
    "big5": "big5hkscs",
    "big5-hkscs": "big5hkscs",
    "big5hkscs": "big5hkscs",
    "utf8": "utf-8",
    "utf-8": "utf-8",
}


@dataclass(frozen=True)
class FetchResult:
    url: str
    text: str
    status_code: int
    encoding: str


def _normalize_encoding(name: str | None) -> str | None:
    if not name:
        return None
    cleaned = name.strip().strip("\"'").lower()
    mapped = _ENCODING_ALIASES.get(cleaned, cleaned)
    try:
        "".encode(mapped)
    except LookupError:
        return None
    return mapped


def decode_html(data: bytes, content_type: str | None = None) -> tuple[str, str]:
    """按响应头、meta、常见中文编码的顺序解码，返回 (文本, 实际编码)。"""
    candidates: list[str] = []
    if content_type:
        match = _HEADER_CHARSET_RE.search(content_type)
        if match:
            candidates.append(match.group(1))
    meta_match = _META_CHARSET_RE.search(data[:8192])
    if meta_match:
        try:
            candidates.append(meta_match.group(1).decode("ascii", "ignore"))
        except Exception:  # pragma: no cover - 防御性处理
            pass
    candidates.extend(["utf-8", "gb18030", "big5hkscs"])

    seen: set[str] = set()
    for raw_name in candidates:
        encoding = _normalize_encoding(raw_name)
        if not encoding or encoding in seen:
            continue
        seen.add(encoding)
        try:
            return data.decode(encoding), encoding
        except (UnicodeDecodeError, LookupError):
            continue
    return data.decode("utf-8", errors="replace"), "utf-8"


def _http_error_message(status_code: int) -> str:
    if status_code == 403:
        return "目标站点拒绝访问（HTTP 403）。请确认链接能在浏览器中打开，并检查代理是否可用。"
    if status_code == 404:
        return "页面不存在（HTTP 404），请检查链接是否完整。"
    if status_code == 429:
        return "目标站点请求过于频繁（HTTP 429），请稍后再试。"
    if status_code >= 500:
        return f"目标站点暂时不可用（HTTP {status_code}），请稍后重试。"
    return f"目标站点返回错误（HTTP {status_code}）。"


class Fetcher:
    """带超时、重试、中文编码识别和可选代理的 HTTP 抓取器。"""

    def __init__(
        self,
        allowed_hosts: tuple[str, ...] | list[str],
        user_agent: str,
        *,
        connect_timeout: float = 10.0,
        read_timeout: float = 30.0,
        retries: int = 2,
        retry_backoff: float = 0.8,
        delay: float = 0.35,
        proxy_url: str | None = None,
        proxy_retry_cooldown: float = 30.0,
        allow_http_fallback: bool = True,
        rate_limiter: DomainRateLimiter | None = None,
    ) -> None:
        self.allowed_hosts = tuple(allowed_hosts)
        self.user_agent = user_agent
        self.timeout = (connect_timeout, read_timeout)
        self.retries = max(0, retries)
        self.retry_backoff = max(0.0, retry_backoff)
        self.delay = max(0.0, delay)
        self.proxy_url = proxy_url
        self.proxy_retry_cooldown = max(0.0, proxy_retry_cooldown)
        self.allow_http_fallback = allow_http_fallback
        self.rate_limiter = rate_limiter
        self._local = threading.local()

    # ---------- 会话与限速 ----------
    def _session(self) -> requests.Session:
        session = getattr(self._local, "session", None)
        if session is None:
            session = requests.Session()
            # 不读取系统代理环境变量，代理只由配置决定，便于测试与排查。
            session.trust_env = False
            session.headers.update(
                {
                    "User-Agent": self.user_agent,
                    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
                    "Accept-Language": "zh-CN,zh;q=0.9,zh-TW;q=0.8,en;q=0.6",
                    "Accept-Encoding": "gzip, deflate",
                    "Connection": "keep-alive",
                }
            )
            self._register_redirect_throttle(session)
            self._local.session = session
        elif self.rate_limiter is not None and not getattr(
            self._local, "redirect_throttle_registered", False
        ):
            self._register_redirect_throttle(session)
        return session

    def _register_redirect_throttle(self, session: requests.Session) -> None:
        """让 requests 自动跟随重定向时，每一跳也遵守域名间隔。"""
        if self.rate_limiter is None:
            return
        hooks = getattr(session, "hooks", None)
        if isinstance(hooks, dict):
            hooks.setdefault("response", []).append(self._throttle_redirect)
            self._local.redirect_throttle_registered = True

    def _throttle_redirect(self, response, *args, **kwargs):
        try:
            if self.rate_limiter is not None and getattr(response, "is_redirect", False):
                location = response.headers.get("Location")
                if location:
                    self.rate_limiter.wait(urljoin(response.url, location))
        except Exception:  # noqa: BLE001 - 限速失败不应影响正常抓取
            logger.debug("重定向请求间隔处理失败", exc_info=True)
        return response

    def _throttle(self, url: str | None = None) -> None:
        if self.rate_limiter is not None and url:
            self.rate_limiter.wait(url)
        if self.delay <= 0:
            return
        next_allowed = getattr(self._local, "next_allowed", 0.0)
        wait = next_allowed - time.monotonic()
        if wait > 0:
            time.sleep(wait)

    def _mark_request_done(self) -> None:
        self._local.next_allowed = time.monotonic() + self.delay

    def _proxies(self) -> dict[str, str] | None:
        if not self.proxy_url:
            return None
        return {"http": self.proxy_url, "https": self.proxy_url}

    # ---------- 校验 ----------
    def is_allowed_url(self, url: str) -> bool:
        try:
            from urllib.parse import urlsplit

            parts = urlsplit(url)
            return (
                parts.scheme.lower() in ("http", "https")
                and bool(parts.hostname)
                and is_host_allowed(parts.hostname, self.allowed_hosts)
            )
        except Exception:
            return False

    def _validate_url(self, url: str) -> None:
        if not self.is_allowed_url(url):
            allowed = "、".join(self.allowed_hosts)
            raise FetchError(f"不支持的链接域名，仅允许：{allowed}")

    def _sleep_backoff(self, attempt: int, retry_after: str | None = None) -> None:
        wait = self.retry_backoff * (2**attempt)
        if retry_after:
            try:
                wait = max(wait, min(float(retry_after), 10.0))
            except ValueError:
                pass
        if wait > 0:
            time.sleep(wait)

    # ---------- 请求 ----------
    def get(self, url: str, *, referer: str | None = None, retries: int | None = None) -> FetchResult:
        """抓取 HTML 页面。代理失败时等待后重试一次；403/404 不重试。"""
        url = strip_fragment(url)
        self._validate_url(url)
        max_attempts = (self.retries if retries is None else max(0, retries)) + 1
        attempts_left = max_attempts
        current_url = url
        downgraded = False
        last_error = ""
        proxy_retried = False

        while attempts_left > 0:
            proxies = self._proxies()
            headers: dict[str, str] = {}
            if referer:
                headers["Referer"] = referer
            self._throttle(current_url)
            response: requests.Response | None = None
            try:
                response = self._session().get(
                    current_url,
                    headers=headers,
                    proxies=proxies or {},
                    timeout=self.timeout,
                    allow_redirects=True,
                )
            except requests.exceptions.ProxyError as exc:
                last_error = str(exc)
                if proxy_retried:
                    raise ProxyUnavailableError(
                        f"代理 {self.proxy_url} 不可用（{last_error}），"
                        f"等待 {self.proxy_retry_cooldown:g} 秒重试后仍然失败。"
                    ) from exc
                proxy_retried = True
                logger.warning(
                    "代理 %s 不可用（%s），等待 %g 秒后重试。",
                    self.proxy_url,
                    last_error,
                    self.proxy_retry_cooldown,
                )
                if self.proxy_retry_cooldown > 0:
                    time.sleep(self.proxy_retry_cooldown)
                continue
            except (requests.exceptions.SSLError, requests.exceptions.ConnectionError) as exc:
                last_error = str(exc)
                if (
                    self.allow_http_fallback
                    and current_url.lower().startswith("https://")
                    and not downgraded
                ):
                    current_url = "http://" + current_url[len("https://"):]
                    downgraded = True
                    logger.info("HTTPS 访问失败，尝试降级为 HTTP：%s", current_url)
                    continue
                attempts_left -= 1
                if attempts_left <= 0:
                    raise FetchError(f"网络连接失败：{last_error}") from exc
                self._sleep_backoff(max_attempts - attempts_left - 1)
                continue
            except requests.exceptions.Timeout as exc:
                last_error = str(exc)
                attempts_left -= 1
                if attempts_left <= 0:
                    raise FetchError("请求超时，请检查网络或代理后重试。") from exc
                self._sleep_backoff(max_attempts - attempts_left - 1)
                continue
            except requests.exceptions.RequestException as exc:
                last_error = str(exc)
                attempts_left -= 1
                if attempts_left <= 0:
                    raise FetchError(f"请求失败：{last_error}") from exc
                self._sleep_backoff(max_attempts - attempts_left - 1)
                continue
            finally:
                self._mark_request_done()

            if response is None:  # pragma: no cover - 上面的异常分支都会 continue 或 raise
                attempts_left -= 1
                continue
            final_url = strip_fragment(response.url)
            if not self.is_allowed_url(final_url):
                raise FetchError("目标页面重定向到了不受支持的域名。")

            status = response.status_code
            if status == 429 or status >= 500:
                attempts_left -= 1
                if attempts_left <= 0:
                    raise FetchError(_http_error_message(status), status_code=status)
                self._sleep_backoff(
                    max_attempts - attempts_left - 1, response.headers.get("Retry-After")
                )
                continue
            if status >= 400:
                raise FetchError(_http_error_message(status), status_code=status)

            text, encoding = decode_html(response.content, response.headers.get("Content-Type"))
            return FetchResult(url=final_url, text=text, status_code=status, encoding=encoding)

        raise FetchError(f"网络连接失败：{last_error or '未知错误'}")

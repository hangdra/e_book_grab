from __future__ import annotations

import logging
import re
import threading
import time
from dataclasses import dataclass
from urllib.parse import urljoin, urlsplit

import requests

try:  # HTTP/2 只在抓取强制要求 HTTP/2 的站点（爱下电子书）时使用。
    import httpx
except ImportError:  # pragma: no cover - 缺依赖时退回 requests
    httpx = None  # type: ignore[assignment]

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


@dataclass(frozen=True)
class FetchBytes:
    url: str
    content: bytes
    status_code: int
    content_type: str = ""
    location: str = ""


_COOKIE_CHALLENGE_SIZE_LIMIT = 20000


def _to_base36(value: int) -> str:
    alphabet = "0123456789abcdefghijklmnopqrstuvwxyz"
    digits: list[str] = []
    if value <= 0:
        return "0"
    while value:
        value, remainder = divmod(value, 36)
        digits.append(alphabet[remainder])
    return "".join(reversed(digits))


def solve_cookie_challenge(content: bytes) -> tuple[str, str] | None:
    """识别爱下电子书的 JS Cookie 校验页，返回需要设置的 (Cookie 名, 值)。

    站点对作品页会先返回一段 ``document.cookie=...; location.reload()`` 的
    小页面；把里面的 36 进制种子算出来并写回 Cookie 后，再次请求就能拿到
    正常页面。没有这类校验页时返回 None。
    """
    if len(content) > _COOKIE_CHALLENGE_SIZE_LIMIT:
        return None
    if b"document.cookie" not in content or b".toString(36)" not in content:
        return None
    text = content.decode("utf-8", errors="ignore")
    cookie_match = re.search(
        r'document\.cookie\s*=\s*"([A-Za-z0-9_]+)=([^"]*)"\s*\+\s*"_"\s*\+\s*s',
        text,
    )
    seed_match = re.search(
        r"var\s+s\s*=\s*\((\d+)\)\s*\.toString\(36\)\s*\+\s*"
        r"\((\d+)\)\s*\.toString\(36\)",
        text,
    )
    if not cookie_match or not seed_match:
        return None
    name = cookie_match.group(1)
    prefix = cookie_match.group(2)
    seed = _to_base36(int(seed_match.group(1))) + _to_base36(int(seed_match.group(2)))
    return name, f"{prefix}_{seed}"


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
        http2_hosts: tuple[str, ...] | list[str] = ("ixdzs8.com",),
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
        self.http2_hosts = tuple(http2_hosts)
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

    # ---------- HTTP/2 ----------
    def _use_http2(self, url: str) -> bool:
        """爱下电子书会拒绝 HTTP/1.1 请求，这些域名改走 HTTP/2 客户端。"""
        if httpx is None or not self.http2_hosts:
            return False
        host = (urlsplit(url).hostname or "").lower().rstrip(".")
        for candidate in self.http2_hosts:
            allowed = candidate.strip().lower().rstrip(".")
            if allowed and (host == allowed or host.endswith("." + allowed)):
                return True
        return False

    def _http2_client(self):
        client = getattr(self._local, "http2_client", None)
        if client is None:
            client = httpx.Client(
                http2=True,
                follow_redirects=True,
                timeout=httpx.Timeout(
                    connect=self.timeout[0],
                    read=self.timeout[1],
                    write=self.timeout[1],
                    pool=self.timeout[0],
                ),
                proxy=self.proxy_url,
                trust_env=False,
            )
            client.headers.update(
                {
                    "User-Agent": self.user_agent,
                    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
                    "Accept-Language": "zh-CN,zh;q=0.9,zh-TW;q=0.8,en;q=0.6",
                }
            )
            self._local.http2_client = client
        return client

    def _http2_get(
        self, url: str, headers: dict[str, str], *, follow_redirects: bool = True
    ):
        try:
            return self._http2_client().get(
                url, headers=headers, follow_redirects=follow_redirects
            )
        except httpx.ProxyError as exc:
            raise requests.exceptions.ProxyError(str(exc)) from exc
        except httpx.ConnectError as exc:
            if self.proxy_url:
                raise requests.exceptions.ProxyError(str(exc)) from exc
            raise requests.exceptions.ConnectionError(str(exc)) from exc
        except httpx.TimeoutException as exc:
            raise requests.exceptions.Timeout(str(exc)) from exc
        except httpx.HTTPError as exc:
            raise requests.exceptions.RequestException(str(exc)) from exc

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
        response = self._get_response(url, referer=referer, retries=retries)
        text, encoding = decode_html(
            response.content, response.headers.get("Content-Type")
        )
        return FetchResult(
            url=strip_fragment(str(response.url)),
            text=text,
            status_code=response.status_code,
            encoding=encoding,
        )

    def get_bytes(
        self,
        url: str,
        *,
        referer: str | None = None,
        retries: int | None = None,
        follow_redirects: bool = True,
    ) -> FetchBytes:
        """抓取二进制内容（例如爱下电子书的 TXT 压缩包），不按 HTML 解码。"""
        response = self._get_response(
            url,
            referer=referer,
            retries=retries,
            follow_redirects=follow_redirects,
        )
        return FetchBytes(
            url=strip_fragment(str(response.url)),
            content=response.content,
            status_code=response.status_code,
            content_type=response.headers.get("Content-Type") or "",
            location=response.headers.get("Location") or "",
        )

    def _get_response(
        self,
        url: str,
        *,
        referer: str | None = None,
        retries: int | None = None,
        follow_redirects: bool = True,
    ):
        url = strip_fragment(url)
        self._validate_url(url)
        max_attempts = (self.retries if retries is None else max(0, retries)) + 1
        attempts_left = max_attempts
        current_url = url
        downgraded = False
        last_error = ""
        proxy_retried = False
        challenge_count = 0

        while attempts_left > 0:
            proxies = self._proxies()
            headers: dict[str, str] = {}
            if referer:
                headers["Referer"] = referer
            self._throttle(current_url)
            response: requests.Response | None = None
            try:
                if self._use_http2(current_url):
                    response = self._http2_get(
                        current_url,
                        headers,
                        follow_redirects=follow_redirects,
                    )
                else:
                    response = self._session().get(
                        current_url,
                        headers=headers,
                        proxies=proxies or {},
                        timeout=self.timeout,
                        allow_redirects=follow_redirects,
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
            final_url = strip_fragment(str(response.url))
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

            challenge = solve_cookie_challenge(response.content)
            if challenge is not None and challenge_count < 2:
                name, value = challenge
                host = urlsplit(final_url).hostname or ""
                if self._use_http2(final_url):
                    self._http2_client().cookies.set(
                        name, value, domain=host, path="/"
                    )
                else:
                    self._session().cookies.set(
                        name, value, domain=host, path="/"
                    )
                challenge_count += 1
                logger.info(
                    "遇到站点 JS Cookie 校验，已设置 %s 后重试：%s", name, final_url
                )
                continue
            return response

        raise FetchError(f"网络连接失败：{last_error or '未知错误'}")

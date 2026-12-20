from __future__ import annotations

import logging
import re
import threading
import time
import uuid
from collections.abc import Callable

import requests

from .errors import TranslationError
from .rate_limit import DomainRateLimiter
from .t2s_converter import traditional_to_simplified


logger = logging.getLogger(__name__)

BMCX_ENDPOINT = (
    "https://fanjianhuzhuan.bmcx.com/web_system/bmcx_com_www/"
    "system/file/fanjianhuzhuan/post/"
)
BAIDU_ENDPOINT = "https://fanyi.baidu.com/transapi"
_BAIDU_WARMUP_URLS = (
    "https://www.baidu.com/",
    "https://hector.baidu.com/a.js",
    "https://fanyi.baidu.com/",
)
_BAIDU_WARMUP_COOKIES = {
    "APPGUIDE_10_0_2": "1",
    "REALTIME_TRANS_SWITCH": "1",
    "FANYI_WORD_SWITCH": "1",
    "HISTORY_SWITCH": "1",
    "SOUND_SPD_SWITCH": "1",
    "SOUND_PREFER_SWITCH": "1",
}

PROVIDER_BAIDU = "baidu"
PROVIDER_BMCX = "bmcx"
PROVIDER_LOCAL = "local"
DEFAULT_TRANSLATION_PROVIDER = PROVIDER_BAIDU
TRANSLATION_PROVIDERS = (
    (PROVIDER_BAIDU, "百度翻译"),
    (PROVIDER_BMCX, "便民查询"),
    (PROVIDER_LOCAL, "本地简繁"),
)
TRANSLATION_PROVIDER_LABELS = dict(TRANSLATION_PROVIDERS)
TRANSLATION_PROVIDER_IDS = tuple(provider_id for provider_id, _ in TRANSLATION_PROVIDERS)

_CJK_RE = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff]")
_ERROR_MARKERS = (
    "请求超时",
    "正在处理中，请稍候",
    "系统繁忙",
    "访问过于频繁",
    "接口调用",
)


def split_text(text: str, max_chars: int) -> list[str]:
    """按行切分并保留全部原始字符；拼回后必须与输入完全一致。"""
    if max_chars < 1:
        raise ValueError("max_chars 必须大于 0")
    if not text:
        return []
    chunks: list[str] = []
    buffer: list[str] = []
    buffer_len = 0

    def flush() -> None:
        nonlocal buffer, buffer_len
        if buffer:
            chunks.append("".join(buffer))
            buffer = []
            buffer_len = 0

    for line in text.splitlines(keepends=True):
        if len(line) > max_chars:
            flush()
            for start in range(0, len(line), max_chars):
                chunks.append(line[start : start + max_chars])
            continue
        if buffer_len + len(line) > max_chars:
            flush()
        buffer.append(line)
        buffer_len += len(line)
    flush()
    return chunks


class BmcxTranslator:
    """调用便民查询网「简繁互转」接口，把繁体文本转换为简体。"""

    def __init__(
        self,
        *,
        chunk_size: int = 2000,
        delay: float = 0.05,
        proxy_url: str | None = None,
        user_agent: str = "Mozilla/5.0",
        timeout: tuple[float, float] = (10.0, 60.0),
        retries: int = 2,
        rate_limiter: DomainRateLimiter | None = None,
    ) -> None:
        if chunk_size < 1:
            raise ValueError("chunk_size 必须大于 0")
        self.chunk_size = chunk_size
        self.delay = max(0.0, delay)
        self.proxy_url = proxy_url
        self.user_agent = user_agent
        self.timeout = timeout
        self.retries = max(0, retries)
        self.rate_limiter = rate_limiter
        self._local = threading.local()
        self._state_lock = threading.Lock()
        self._proxy_broken = False

    def _session(self) -> requests.Session:
        session = getattr(self._local, "session", None)
        if session is None:
            session = requests.Session()
            session.trust_env = False
            session.headers.update(
                {
                    "User-Agent": self.user_agent,
                    "Accept": "*/*",
                    "Accept-Language": "zh-CN,zh;q=0.9",
                    "Origin": "https://fanjianhuzhuan.bmcx.com",
                    "Referer": "https://fanjianhuzhuan.bmcx.com/",
                }
            )
            self._local.session = session
        return session

    def _proxies(self) -> dict[str, str] | None:
        if not self.proxy_url:
            return None
        with self._state_lock:
            broken = self._proxy_broken
        if broken:
            return None
        return {"http": self.proxy_url, "https": self.proxy_url}

    def _throttle(self, url: str) -> None:
        if self.rate_limiter is not None:
            self.rate_limiter.wait(url)

    def _disable_proxy(self, reason: str) -> None:
        with self._state_lock:
            if self._proxy_broken:
                return
            self._proxy_broken = True
        logger.warning("简繁转换代理不可用（%s），改为直连转换服务。", reason)

    def _post_chunk(self, chunk: str, target: str) -> str:
        url = f"{BMCX_ENDPOINT}?nocache={time.time_ns()}{uuid.uuid4().hex[:6]}"
        data = {"post_target": target, "post_neirong": chunk}
        attempts = self.retries + 1
        last_error = ""
        attempt_index = 0

        while attempt_index < attempts:
            attempt_index += 1
            proxies = self._proxies()
            session = self._session()
            self._throttle(url)
            try:
                response = session.post(
                    url,
                    data=data,
                    proxies=proxies or {},
                    timeout=self.timeout,
                )
            except requests.exceptions.ProxyError as exc:
                self._disable_proxy(str(exc))
                # 代理故障不消耗重试次数。
                attempts += 1
                last_error = str(exc)
                continue
            except requests.exceptions.Timeout as exc:
                last_error = str(exc)
                if attempt_index >= attempts:
                    break
                time.sleep(0.8 * attempt_index)
                continue
            except requests.exceptions.RequestException as exc:
                last_error = str(exc)
                if attempt_index >= attempts:
                    break
                time.sleep(0.8 * attempt_index)
                continue

            if response.status_code == 429 or response.status_code >= 500:
                last_error = f"HTTP {response.status_code}"
                if attempt_index >= attempts:
                    break
                time.sleep(0.8 * attempt_index)
                continue
            if response.status_code >= 400:
                raise TranslationError(
                    f"简繁转换服务返回错误（HTTP {response.status_code}），请稍后重试。"
                )
            return self._decode_response(response)

        raise TranslationError(f"调用简繁转换服务失败：{last_error or '网络异常'}")

    def _decode_response(self, response: requests.Response) -> str:
        try:
            result = response.content.decode("utf-8")
        except UnicodeDecodeError:
            result = response.content.decode("utf-8", errors="replace")
        if result.startswith("\ufeff"):
            result = result[1:]
        stripped = result.strip()
        if not stripped:
            raise TranslationError("简繁转换服务返回了空内容。")
        lowered = stripped[:200].lower()
        if lowered.startswith("<!doctype") or lowered.startswith("<html"):
            raise TranslationError("简繁转换服务返回了网页而不是转换结果。")
        if any(marker in stripped for marker in _ERROR_MARKERS) and len(stripped) < 300:
            raise TranslationError(f"简繁转换服务提示：{stripped}")
        return result

    def _convert_chunk(self, chunk: str, target: str) -> str:
        if not _CJK_RE.search(chunk):
            return chunk
        result = self._post_chunk(chunk, target)
        # 转换正常情况下是逐字映射，长度应保持一致。长度异常通常意味着接口报错或响应被截断。
        if result != chunk and len(result) != len(chunk):
            # 允许少量空白差异；差异过大则不写入半成品。
            if abs(len(result) - len(chunk)) > max(8, len(chunk) // 20):
                raise TranslationError(
                    "简繁转换服务返回的内容长度异常，可能被截断，请稍后重试。"
                )
        return result

    def convert(
        self,
        text: str,
        target: str = "简",
        *,
        progress_callback: Callable[[int, int], None] | None = None,
    ) -> str:
        total = len(text)
        if not text:
            return ""
        chunks = split_text(text, self.chunk_size)
        output: list[str] = []
        done = 0
        for index, chunk in enumerate(chunks):
            converted = self._convert_chunk(chunk, target)
            output.append(converted)
            done += len(chunk)
            if progress_callback is not None:
                progress_callback(min(done, total), total)
            if self.delay > 0 and index < len(chunks) - 1:
                time.sleep(self.delay)
        return "".join(output)


class _BaiduResponseError(TranslationError):
    """百度翻译接口返回了业务错误（例如匿名请求触发的 1022 风控）。"""

    def __init__(self, message: str, code: object = None) -> None:
        super().__init__(message)
        self.code = code


class BaiduTranslator:
    """调用百度翻译网页接口，把繁体文本转换为简体。"""

    def __init__(
        self,
        *,
        chunk_size: int = 2000,
        delay: float = 0.05,
        proxy_url: str | None = None,
        user_agent: str = "Mozilla/5.0",
        timeout: tuple[float, float] = (10.0, 60.0),
        retries: int = 2,
        rate_limiter: DomainRateLimiter | None = None,
    ) -> None:
        if chunk_size < 1:
            raise ValueError("chunk_size 必须大于 0")
        self.chunk_size = chunk_size
        self.delay = max(0.0, delay)
        self.proxy_url = proxy_url
        self.user_agent = user_agent
        self.timeout = timeout
        self.retries = max(0, retries)
        self.rate_limiter = rate_limiter
        self._local = threading.local()
        self._state_lock = threading.Lock()
        self._proxy_broken = False

    def _proxies(self) -> dict[str, str] | None:
        if not self.proxy_url:
            return None
        with self._state_lock:
            broken = self._proxy_broken
        if broken:
            return None
        return {"http": self.proxy_url, "https": self.proxy_url}

    def _throttle(self, url: str) -> None:
        if self.rate_limiter is not None:
            self.rate_limiter.wait(url)

    def _disable_proxy(self, reason: str) -> None:
        with self._state_lock:
            if self._proxy_broken:
                return
            self._proxy_broken = True
        logger.warning("百度翻译代理不可用（%s），改为直连翻译服务。", reason)

    def _session(self) -> requests.Session:
        session = getattr(self._local, "session", None)
        if session is None:
            session = requests.Session()
            session.trust_env = False
            session.headers.update(
                {
                    "User-Agent": self.user_agent,
                    "Accept": "application/json, text/plain, */*",
                    "Accept-Language": "zh-CN,zh;q=0.9",
                    "Referer": "https://fanyi.baidu.com/",
                    "Origin": "https://fanyi.baidu.com",
                }
            )
            self._warmup(session)
            self._local.session = session
        return session

    def _warmup(self, session: requests.Session) -> None:
        """先访问百度首页拿到 BAIDUID 等 Cookie，接口才不容易返回 1022。"""
        for url in _BAIDU_WARMUP_URLS:
            self._throttle(url)
            try:
                session.get(url, proxies=self._proxies() or {}, timeout=self.timeout)
            except requests.exceptions.ProxyError as exc:
                self._disable_proxy(str(exc))
                self._throttle(url)
                try:
                    session.get(url, timeout=self.timeout)
                except requests.exceptions.RequestException as retry_exc:
                    logger.debug("百度翻译预热 %s 失败：%s", url, retry_exc)
            except requests.exceptions.RequestException as exc:
                logger.debug("百度翻译预热 %s 失败：%s", url, exc)
        session.cookies.update(_BAIDU_WARMUP_COOKIES)

    def _reset_session(self) -> None:
        session = getattr(self._local, "session", None)
        if session is not None:
            try:
                session.close()
            except Exception:  # noqa: BLE001 - 关闭失败不影响重试
                pass
        self._local.session = None

    def _decode_response(self, response: requests.Response, chunk: str) -> str:
        try:
            payload = response.json()
        except ValueError as exc:
            raise _BaiduResponseError("百度翻译返回了无法解析的内容。") from exc
        if not isinstance(payload, dict):
            raise _BaiduResponseError("百度翻译返回的数据格式不正确。")
        code = payload.get("errno") or payload.get("error")
        if code:
            message = payload.get("errmsg") or payload.get("errShowMsg") or "未知错误"
            raise _BaiduResponseError(f"百度翻译接口提示：{message}（{code}）", code)
        status = payload.get("status")
        if status not in (None, 0, "0"):
            raise _BaiduResponseError(f"百度翻译接口返回状态异常（{status}）。", status)
        data = payload.get("data")
        if not isinstance(data, list) or not data:
            raise _BaiduResponseError("百度翻译返回了空内容。")
        return self._merge_segments(chunk, data)

    @staticmethod
    def _merge_segments(chunk: str, data: list) -> str:
        """把按行/句分段返回的译文拼回原文结构，保留原有的空行与空白。"""
        segments: list[tuple[str, str]] = []
        for item in data:
            if not isinstance(item, dict):
                continue
            dst = item.get("dst")
            if not isinstance(dst, str):
                continue
            src = item.get("src")
            if not isinstance(src, str):
                src = ""
            segments.append((src, dst))
        if not segments:
            raise _BaiduResponseError("百度翻译返回了空内容。")

        merged: list[str] = []
        cursor = 0
        matched = True
        for src, dst in segments:
            if not src:
                merged.append(dst)
                continue
            index = chunk.find(src, cursor)
            if index < 0:
                matched = False
                break
            merged.append(chunk[cursor:index])
            merged.append(dst)
            cursor = index + len(src)
        if matched:
            merged.append(chunk[cursor:])
            result = "".join(merged)
            if result.strip():
                return result

        # 个别情况下百度会规整空白导致 src 无法逐段定位；退回到逐段拼接，
        # 至少保住已经翻译出的内容，不让整本书因为空行匹配失败而中断。
        fallback = "\n".join(dst for _, dst in segments)
        if not fallback.strip():
            raise _BaiduResponseError("百度翻译返回了空内容。")
        return fallback

    def _post_chunk(self, chunk: str) -> str:
        payload = {
            "from": "cht",
            "to": "zh",
            "query": chunk,
            "source": "txt",
        }
        attempts = self.retries + 1
        attempt_index = 0
        last_error = ""

        while attempt_index < attempts:
            attempt_index += 1
            session = self._session()
            proxies = self._proxies()
            self._throttle(BAIDU_ENDPOINT)
            try:
                response = session.post(
                    BAIDU_ENDPOINT,
                    data=payload,
                    proxies=proxies or {},
                    timeout=self.timeout,
                )
            except requests.exceptions.ProxyError as exc:
                self._disable_proxy(str(exc))
                self._reset_session()
                # 代理故障不消耗重试次数。
                attempts += 1
                last_error = str(exc)
                continue
            except requests.exceptions.RequestException as exc:
                last_error = str(exc)
                if attempt_index >= attempts:
                    break
                time.sleep(0.8 * attempt_index)
                continue

            if response.status_code == 429 or response.status_code >= 500:
                last_error = f"HTTP {response.status_code}"
                if attempt_index >= attempts:
                    break
                time.sleep(0.8 * attempt_index)
                continue
            if response.status_code >= 400:
                raise TranslationError(
                    f"百度翻译服务返回错误（HTTP {response.status_code}），请稍后重试。"
                )
            try:
                return self._decode_response(response, chunk)
            except _BaiduResponseError as exc:
                last_error = str(exc)
                # 1022 之类的风控通常与 Cookie 有关，换一套 Cookie 再试。
                self._reset_session()
                if attempt_index >= attempts:
                    break
                time.sleep(0.8 * attempt_index)
                continue

        raise TranslationError(f"调用百度翻译服务失败：{last_error or '网络异常'}")

    def _convert_chunk(self, chunk: str) -> str:
        if not _CJK_RE.search(chunk):
            return chunk
        return self._post_chunk(chunk)

    def convert(
        self,
        text: str,
        target: str = "简",
        *,
        progress_callback: Callable[[int, int], None] | None = None,
    ) -> str:
        total = len(text)
        if not text:
            return ""
        chunks = split_text(text, self.chunk_size)
        output: list[str] = []
        done = 0
        for index, chunk in enumerate(chunks):
            output.append(self._convert_chunk(chunk))
            done += len(chunk)
            if progress_callback is not None:
                progress_callback(min(done, total), total)
            if self.delay > 0 and index < len(chunks) - 1:
                time.sleep(self.delay)
        return "".join(output)


class FallbackTranslator:
    """按「默认接口 → 其他接口」的顺序逐个分块转换，失败时自动切换。"""

    def __init__(
        self,
        providers: dict[str, object],
        *,
        primary: str = DEFAULT_TRANSLATION_PROVIDER,
        chunk_size: int = 2000,
        delay: float = 0.05,
    ) -> None:
        if chunk_size < 1:
            raise ValueError("chunk_size 必须大于 0")
        if primary not in providers:
            raise ValueError(f"未知的默认翻译接口：{primary!r}")
        self.providers = providers
        self.primary = primary
        self.chunk_size = chunk_size
        self.delay = max(0.0, delay)
        # 最近一次 convert() 中实际转换字符数最多的接口，供书库记录「原转换方式」。
        self.last_used_provider: str | None = None

    def with_primary(self, provider: str) -> "FallbackTranslator":
        """返回一个以指定接口为优先的转换器，不改动当前的默认接口。"""
        if provider not in self.providers:
            raise ValueError(f"未知的默认翻译接口：{provider!r}")
        return FallbackTranslator(
            self.providers,
            primary=provider,
            chunk_size=self.chunk_size,
            delay=self.delay,
        )

    def _order(self, primary: str) -> list[str]:
        order = [primary]
        order.extend(name for name in self.providers if name != primary)
        return order

    def convert(
        self,
        text: str,
        target: str = "简",
        *,
        progress_callback: Callable[[int, int], None] | None = None,
    ) -> str:
        self.last_used_provider = None
        total = len(text)
        if not text:
            return ""
        chunks = split_text(text, self.chunk_size)
        # 以本次转换开始时的默认接口为准，转换中途修改设置不影响当前任务。
        order = self._order(self.primary)
        output: list[str] = []
        done = 0
        used_chars: dict[str, int] = {}
        for index, chunk in enumerate(chunks):
            if not _CJK_RE.search(chunk):
                output.append(chunk)
            else:
                errors: list[str] = []
                converted: str | None = None
                for name in list(order):
                    provider = self.providers[name]
                    try:
                        candidate = provider.convert(chunk, target)
                    except TranslationError as exc:
                        errors.append(f"{TRANSLATION_PROVIDER_LABELS.get(name, name)}：{exc}")
                        logger.warning(
                            "翻译接口 %s 转换失败，尝试下一个接口：%s", name, exc
                        )
                        # 本段失败的接口后移，后续分块不再优先重试它。
                        if name in order:
                            order.remove(name)
                            order.append(name)
                        continue
                    if not isinstance(candidate, str) or not candidate.strip():
                        errors.append(
                            f"{TRANSLATION_PROVIDER_LABELS.get(name, name)}：返回了空内容"
                        )
                        if name in order:
                            order.remove(name)
                            order.append(name)
                        continue
                    converted = candidate
                    used_chars[name] = used_chars.get(name, 0) + len(chunk)
                    break
                if converted is None:
                    raise TranslationError(
                        "所有翻译接口都转换失败。" + ("；".join(errors) if errors else "")
                    )
                output.append(converted)
            done += len(chunk)
            if progress_callback is not None:
                progress_callback(min(done, total), total)
            if self.delay > 0 and index < len(chunks) - 1:
                time.sleep(self.delay)
        self.last_used_provider = (
            max(used_chars, key=lambda name: used_chars[name]) if used_chars else None
        )
        return "".join(output)


class LocalTranslator:
    """使用内置 OpenCC 词库离线转换（台湾正体 → 大陆简体词组）。"""

    def __init__(self, *, chunk_size: int = 2000, delay: float = 0.0) -> None:
        if chunk_size < 1:
            raise ValueError("chunk_size 必须大于 0")
        self.chunk_size = chunk_size
        self.delay = max(0.0, delay)

    def convert(
        self,
        text: str,
        target: str = "简",
        *,
        progress_callback: Callable[[int, int], None] | None = None,
    ) -> str:
        total = len(text)
        if not text:
            return ""
        chunks = split_text(text, self.chunk_size)
        output: list[str] = []
        done = 0
        for index, chunk in enumerate(chunks):
            output.append(traditional_to_simplified(chunk))
            done += len(chunk)
            if progress_callback is not None:
                progress_callback(min(done, total), total)
            if self.delay > 0 and index < len(chunks) - 1:
                time.sleep(self.delay)
        return "".join(output)


class EchoTranslator:
    """测试和离线演示用的空转换器：原样返回文本。"""

    def convert(
        self,
        text: str,
        target: str = "简",
        *,
        progress_callback: Callable[[int, int], None] | None = None,
    ) -> str:
        if progress_callback is not None:
            progress_callback(len(text), len(text))
        return text

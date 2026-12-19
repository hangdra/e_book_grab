from __future__ import annotations

import logging
import re
import threading
import time
import uuid
from collections.abc import Callable

import requests

from .errors import TranslationError


logger = logging.getLogger(__name__)

BMCX_ENDPOINT = (
    "https://fanjianhuzhuan.bmcx.com/web_system/bmcx_com_www/"
    "system/file/fanjianhuzhuan/post/"
)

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
    ) -> None:
        if chunk_size < 1:
            raise ValueError("chunk_size 必须大于 0")
        self.chunk_size = chunk_size
        self.delay = max(0.0, delay)
        self.proxy_url = proxy_url
        self.user_agent = user_agent
        self.timeout = timeout
        self.retries = max(0, retries)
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
            try:
                response = self._session().post(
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

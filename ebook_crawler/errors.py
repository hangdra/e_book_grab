from __future__ import annotations


class ApiError(Exception):
    """可直接返回给前端的业务错误。"""

    def __init__(self, message: str, status_code: int = 400) -> None:
        super().__init__(message)
        self.message = message
        self.status_code = status_code


class FetchError(Exception):
    """网络请求失败。"""

    def __init__(self, message: str, status_code: int | None = None) -> None:
        super().__init__(message)
        self.message = message
        self.status_code = status_code


class ProxyUnavailableError(FetchError):
    """代理连接失败，等待后重试仍不可用。"""


class ParseError(Exception):
    """页面结构解析失败。"""


class ChapterNotReadyError(ParseError):
    """章节页还没有出现「下一頁」导航，正文很可能尚未加载完整。"""


class TranslationError(Exception):
    """简繁转换接口调用失败。"""

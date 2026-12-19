from __future__ import annotations

import unittest
from unittest.mock import patch

import requests

from ebook_crawler.errors import ProxyUnavailableError
from ebook_crawler.fetcher import Fetcher


class _Response:
    def __init__(self, status_code: int, url: str) -> None:
        self.status_code = status_code
        self.url = url
        self.content = b"<html><body>ok</body></html>"
        self.headers = {"Content-Type": "text/html; charset=utf-8"}


class _FakeSession:
    def __init__(self, proxy_failures: int = 0) -> None:
        self.calls: list[bool] = []
        self.proxy_failures = proxy_failures

    def get(self, url, *, headers=None, proxies=None, timeout=None, allow_redirects=True):
        used_proxy = bool(proxies)
        self.calls.append(used_proxy)
        if used_proxy and self.proxy_failures > 0:
            self.proxy_failures -= 1
            raise requests.exceptions.ProxyError("proxy down")
        return _Response(200 if used_proxy else 403, url)


def _make_fetcher(session: _FakeSession, *, cooldown: float = 30.0) -> Fetcher:
    fetcher = Fetcher(
        ("example.com",),
        "test-agent",
        retries=0,
        delay=0.0,
        proxy_url="http://127.0.0.1:1080",
        proxy_retry_cooldown=cooldown,
    )
    fetcher._session = lambda: session
    return fetcher


class ProxyRetryTests(unittest.TestCase):
    def test_default_proxy_retry_wait_is_30_seconds(self) -> None:
        fetcher = _make_fetcher(_FakeSession())
        self.assertEqual(fetcher.proxy_retry_cooldown, 30.0)

    def test_proxy_failure_waits_then_retries_without_direct_fallback(self) -> None:
        session = _FakeSession(proxy_failures=1)
        fetcher = _make_fetcher(session, cooldown=0.05)
        with patch("ebook_crawler.fetcher.time.sleep") as sleep_mock:
            result = fetcher.get("http://example.com/chapter")
        self.assertEqual(result.status_code, 200)
        # 两请求都走代理；代理失败时绝不能再悄悄改直连。
        self.assertEqual(session.calls, [True, True])
        self.assertIn(0.05, [call.args[0] for call in sleep_mock.call_args_list])

    def test_proxy_failure_after_retry_raises_proxy_unavailable(self) -> None:
        session = _FakeSession(proxy_failures=2)
        fetcher = _make_fetcher(session, cooldown=0.05)
        with patch("ebook_crawler.fetcher.time.sleep"), self.assertRaises(
            ProxyUnavailableError
        ) as context:
            fetcher.get("http://example.com/chapter")
        self.assertIn("代理", str(context.exception))
        self.assertIn("重试后仍然失败", str(context.exception))
        self.assertEqual(session.calls, [True, True])


if __name__ == "__main__":
    unittest.main()

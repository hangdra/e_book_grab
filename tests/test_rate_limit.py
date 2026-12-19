from __future__ import annotations

import threading
import time
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

import requests

from ebook_crawler.config import Settings
from ebook_crawler.errors import ApiError
from ebook_crawler.fetcher import Fetcher
from ebook_crawler.rate_limit import (
    DEFAULT_REQUEST_INTERVAL,
    DomainRateLimiter,
    normalize_domain,
)
from ebook_crawler.server import create_server
from ebook_crawler.service import LibraryService
from ebook_crawler.translator import (
    BAIDU_ENDPOINT,
    BMCX_ENDPOINT,
    BaiduTranslator,
    BmcxTranslator,
)


PROJECT_ROOT = Path(__file__).resolve().parent.parent
WEB_DIR = PROJECT_ROOT / "web"


class _FakeClock:
    def __init__(self) -> None:
        self.now = 0.0
        self.sleeps: list[float] = []

    def clock(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds


class DomainRateLimiterTests(unittest.TestCase):
    def test_default_interval_is_three_seconds(self) -> None:
        clock = _FakeClock()
        limiter = DomainRateLimiter(clock=clock.clock, sleep=clock.sleep)
        self.assertEqual(DEFAULT_REQUEST_INTERVAL, 3.0)
        self.assertEqual(limiter.default_interval, 3.0)
        self.assertEqual(limiter.interval_for("https://example.com/a"), 3.0)

    def test_same_domain_requests_are_spaced_by_default_interval(self) -> None:
        clock = _FakeClock()
        limiter = DomainRateLimiter(clock=clock.clock, sleep=clock.sleep)
        self.assertEqual(limiter.wait("https://example.com/a"), 0.0)
        clock.now = 0.5
        waited = limiter.wait("https://example.com/b")
        self.assertAlmostEqual(waited, 2.5)
        self.assertEqual(clock.sleeps, [2.5])
        self.assertEqual(clock.now, 3.0)

    def test_domains_have_independent_intervals(self) -> None:
        clock = _FakeClock()
        limiter = DomainRateLimiter(
            default_interval=3.0,
            intervals={"tw.hjwzw.com": 5.0, "fanyi.baidu.com": 0.5},
            clock=clock.clock,
            sleep=clock.sleep,
        )
        limiter.wait("https://tw.hjwzw.com/book/1")
        limiter.wait("https://tw.hjwzw.com/book/2")
        self.assertAlmostEqual(clock.now, 5.0)
        limiter.wait("https://fanyi.baidu.com/transapi")
        limiter.wait("https://fanyi.baidu.com/transapi")
        self.assertAlmostEqual(clock.now, 5.5)
        limiter.wait("https://unconfigured.example.com/a")
        limiter.wait("https://unconfigured.example.com/b")
        self.assertAlmostEqual(clock.now, 8.5)

    def test_parent_domain_rule_applies_to_subdomains(self) -> None:
        limiter = DomainRateLimiter(
            default_interval=3.0, intervals={"baidu.com": 2.0}
        )
        self.assertEqual(limiter.interval_for("https://fanyi.baidu.com/x"), 2.0)
        self.assertEqual(limiter.interval_for("https://baidu.com/"), 2.0)
        self.assertEqual(limiter.interval_for("https://notbaidu.com/"), 3.0)

    def test_update_applies_without_restart(self) -> None:
        clock = _FakeClock()
        limiter = DomainRateLimiter(clock=clock.clock, sleep=clock.sleep)
        limiter.update(
            default_interval=4.0,
            intervals={"tw.hjwzw.com": 1.5},
        )
        self.assertEqual(limiter.default_interval, 4.0)
        self.assertEqual(limiter.interval_for("https://tw.hjwzw.com/"), 1.5)
        self.assertEqual(limiter.interval_for("https://example.com/"), 4.0)
        limiter.update(default_interval=0.0, intervals={})
        self.assertEqual(limiter.wait("https://example.com/"), 0.0)
        self.assertEqual(limiter.wait("https://example.com/"), 0.0)

    def test_concurrent_waiters_do_not_burst_same_domain(self) -> None:
        limiter = DomainRateLimiter(default_interval=0.08)
        barrier = threading.Barrier(3)
        starts: list[float] = []
        lock = threading.Lock()

        def worker() -> None:
            barrier.wait()
            limiter.wait("https://example.com/chapter")
            with lock:
                starts.append(time.monotonic())

        threads = [threading.Thread(target=worker) for _ in range(3)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=5)

        self.assertEqual(len(starts), 3)
        ordered = sorted(starts)
        self.assertGreaterEqual(ordered[1] - ordered[0], 0.05)
        self.assertGreaterEqual(ordered[2] - ordered[1], 0.05)


class DomainNormalizationTests(unittest.TestCase):
    def test_normalizes_urls_and_domains(self) -> None:
        self.assertEqual(normalize_domain(" TW.HJWZW.com "), "tw.hjwzw.com")
        self.assertEqual(
            normalize_domain("https://TW.HJWZW.com/Book/1?x=1#top"),
            "tw.hjwzw.com",
        )
        self.assertEqual(normalize_domain("tw.hjwzw.com:8080/path"), "tw.hjwzw.com")
        self.assertEqual(normalize_domain("*.example.com"), "example.com")

    def test_rejects_invalid_domains(self) -> None:
        for value in ("", "   ", "not a domain", "http://", "..", None, 123):
            self.assertIsNone(normalize_domain(value), value)


class _FakeResponse:
    def __init__(
        self,
        *,
        status_code: int = 200,
        url: str = "http://127.0.0.1/page",
        content: bytes = b"<html>ok</html>",
        payload: dict | None = None,
    ) -> None:
        self.status_code = status_code
        self.url = url
        self.content = content
        self.headers = {"Content-Type": "text/html; charset=utf-8"}
        self._payload = payload

    def json(self) -> dict:
        if self._payload is None:
            raise ValueError("no JSON payload")
        return self._payload


class _RecordingLimiter:
    def __init__(self) -> None:
        self.calls: list[str] = []

    def wait(self, target: str) -> float:
        self.calls.append(target)
        return 0.0


class _FakeHttpSession:
    def __init__(self) -> None:
        self.get_times: list[float] = []
        self.post_times: list[float] = []
        self.cookies = requests.cookies.RequestsCookieJar()

    def get(self, url, **kwargs):
        self.get_times.append(time.monotonic())
        return _FakeResponse(url=url)

    def post(self, url, **kwargs):
        self.post_times.append(time.monotonic())
        return _FakeResponse(
            url=url,
            content=b'{"data":[{"src":"\xe6\xbc\xa2\xe5\xad\x97","dst":"\xe6\xb1\x89\xe5\xad\x97"}]}',
            payload={"data": [{"src": "漢字", "dst": "汉字"}]},
        )


class RequestThrottleIntegrationTests(unittest.TestCase):
    def test_fetcher_uses_shared_domain_limiter(self) -> None:
        limiter = _RecordingLimiter()
        fetcher = Fetcher(
            ("example.com",),
            "test-agent",
            retries=0,
            delay=0.0,
            rate_limiter=limiter,
        )
        session = _FakeHttpSession()
        fetcher._session = lambda: session
        fetcher.get("http://example.com/one")
        fetcher.get("http://example.com/two")
        self.assertEqual(limiter.calls, ["http://example.com/one", "http://example.com/two"])

    def test_fetcher_really_spaces_requests_through_limiter(self) -> None:
        limiter = DomainRateLimiter(default_interval=0.12)
        fetcher = Fetcher(
            ("example.com",),
            "test-agent",
            retries=0,
            delay=0.0,
            rate_limiter=limiter,
        )
        session = _FakeHttpSession()
        fetcher._session = lambda: session
        fetcher.get("http://example.com/one")
        fetcher.get("http://example.com/two")
        self.assertEqual(len(session.get_times), 2)
        self.assertGreaterEqual(session.get_times[1] - session.get_times[0], 0.09)

    def test_baidu_translator_throttles_warmup_and_translate_requests(self) -> None:
        limiter = _RecordingLimiter()
        translator = BaiduTranslator(chunk_size=100, retries=0, delay=0, rate_limiter=limiter)
        session = _FakeHttpSession()
        translator._session = lambda: session
        translator._post_chunk("漢字")
        self.assertEqual(limiter.calls, [BAIDU_ENDPOINT])

        limiter.calls.clear()
        translator._warmup(session)
        self.assertEqual(len(limiter.calls), 3)
        self.assertTrue(all(call.startswith("https://") for call in limiter.calls))

    def test_bmcx_translator_throttles_translate_requests(self) -> None:
        limiter = _RecordingLimiter()
        translator = BmcxTranslator(retries=0, delay=0, rate_limiter=limiter)
        session = _FakeHttpSession()
        session.post = lambda url, **kwargs: _FakeResponse(url=url, content="汉字".encode("utf-8"))
        translator._session = lambda: session
        translator._post_chunk("漢字", "简")
        self.assertEqual(len(limiter.calls), 1)
        self.assertTrue(limiter.calls[0].startswith(BMCX_ENDPOINT))


class RequestIntervalServiceTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tempdir = TemporaryDirectory()
        self.addCleanup(self.tempdir.cleanup)
        self.data_dir = Path(self.tempdir.name) / "data"
        self.services: list[LibraryService] = []

    def tearDown(self) -> None:
        for service in self.services:
            service.shutdown(wait=True, timeout=5)

    def _settings(self, **overrides) -> Settings:
        values = dict(
            data_dir=self.data_dir,
            web_dir=WEB_DIR,
            host="127.0.0.1",
            port=8111,
            allowed_hosts=("www.b111.net", "b111.net", "tw.hjwzw.com", "127.0.0.1"),
            crawl_workers=1,
            request_delay=0.0,
            request_interval=3.0,
            connect_timeout=5.0,
            read_timeout=10.0,
            request_retries=0,
            proxy_url=None,
            translation_chunk_size=500,
            translation_delay=0.0,
        )
        values.update(overrides)
        return Settings(**values)

    def _service(self, settings: Settings | None = None) -> LibraryService:
        service = LibraryService(settings or self._settings(), start_workers=False)
        self.services.append(service)
        return service

    def test_default_settings_report_three_seconds_and_known_domains(self) -> None:
        service = self._service()
        data = service.request_interval_settings()
        self.assertEqual(data["default_seconds"], 3.0)
        domains = {item["domain"]: item for item in data["domains"]}
        self.assertIn("tw.hjwzw.com", domains)
        self.assertIn("www.b111.net", domains)
        self.assertIn("fanyi.baidu.com", domains)
        self.assertIn("fanjianhuzhuan.bmcx.com", domains)
        self.assertEqual(domains["tw.hjwzw.com"]["seconds"], 3.0)
        self.assertFalse(domains["tw.hjwzw.com"]["override"])
        self.assertEqual(service.rate_limiter.interval_for("https://unknown.test/"), 3.0)

    def test_overrides_and_default_are_persisted_across_restart(self) -> None:
        service = self._service()
        saved = service.set_request_intervals(
            {
                "default_seconds": 4.5,
                "overrides": {
                    "tw.hjwzw.com": 6,
                    "fanyi.baidu.com": 1.5,
                    "custom.example": 9,
                },
            }
        )
        self.assertEqual(saved["default_seconds"], 4.5)
        domains = {item["domain"]: item for item in saved["domains"]}
        self.assertEqual(domains["tw.hjwzw.com"]["seconds"], 6.0)
        self.assertTrue(domains["tw.hjwzw.com"]["override"])
        self.assertEqual(domains["custom.example"]["seconds"], 9.0)
        self.assertFalse(domains["custom.example"]["known"])
        self.assertEqual(service.rate_limiter.interval_for("https://tw.hjwzw.com/"), 6.0)
        self.assertEqual(service.rate_limiter.interval_for("https://www.b111.net/"), 4.5)

        restarted = self._service()
        reloaded = restarted.request_interval_settings()
        self.assertEqual(reloaded["default_seconds"], 4.5)
        domains = {item["domain"]: item for item in reloaded["domains"]}
        self.assertEqual(domains["tw.hjwzw.com"]["seconds"], 6.0)
        self.assertEqual(domains["custom.example"]["seconds"], 9.0)
        self.assertEqual(restarted.rate_limiter.interval_for("https://fanyi.baidu.com/"), 1.5)
        self.assertEqual(restarted.rate_limiter.interval_for("https://unlisted.example/"), 4.5)

    def test_accepts_domain_list_form(self) -> None:
        service = self._service()
        saved = service.set_request_intervals(
            {
                "default_seconds": 2,
                "domains": [
                    {"domain": "https://TW.HJWZW.com/book/1", "seconds": 7},
                    {"domain": "example.com", "interval": 0},
                ],
            }
        )
        domains = {item["domain"]: item for item in saved["domains"]}
        self.assertEqual(domains["tw.hjwzw.com"]["seconds"], 7.0)
        self.assertEqual(domains["example.com"]["seconds"], 0.0)

    def test_invalid_values_are_rejected_without_changing_settings(self) -> None:
        service = self._service()
        for payload in (
            {"default_seconds": -1},
            {"default_seconds": "not-a-number"},
            {"default_seconds": True},
            {"default_seconds": 100000},
            {"default_seconds": 3, "overrides": {"": 5}},
            {"default_seconds": 3, "overrides": {"invalid domain": 5}},
            {"default_seconds": 3, "overrides": {"example.com": -0.5}},
            {"default_seconds": 3, "overrides": {"example.com": "abc"}},
            {"default_seconds": 3, "overrides": [{"seconds": 2}]},
            {"default_seconds": 3, "overrides": [{"domain": "a.com"}, {"domain": "a.com"}]},
            "not-a-dict",
        ):
            with self.assertRaises(ApiError) as context:
                service.set_request_intervals(payload)
            self.assertEqual(context.exception.status_code, 400)
        self.assertEqual(service.request_interval_settings()["default_seconds"], 3.0)
        self.assertEqual(service._request_interval_overrides, {})

    def test_http_api_round_trip(self) -> None:
        service = self._service()
        server = create_server(service, host="127.0.0.1", port=0, web_dir=WEB_DIR)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        base = f"http://127.0.0.1:{server.server_address[1]}"
        try:
            response = requests.get(f"{base}/api/request-intervals", timeout=5)
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.json()["default_seconds"], 3.0)

            response = requests.post(
                f"{base}/api/request-intervals",
                json={"default_seconds": 5, "overrides": {"tw.hjwzw.com": 8}},
                timeout=5,
            )
            self.assertEqual(response.status_code, 200)
            payload = response.json()
            self.assertEqual(payload["default_seconds"], 5.0)
            domains = {item["domain"]: item for item in payload["domains"]}
            self.assertEqual(domains["tw.hjwzw.com"]["seconds"], 8.0)

            bad = requests.post(
                f"{base}/api/request-intervals",
                json={"default_seconds": -5},
                timeout=5,
            )
            self.assertEqual(bad.status_code, 400)
            self.assertIn("error", bad.json())

            dashboard = requests.get(f"{base}/api/dashboard", timeout=5).json()
            self.assertEqual(dashboard["request_intervals"]["default_seconds"], 5.0)
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=5)

    def test_saved_interval_actually_slows_the_shared_fetcher(self) -> None:
        service = self._service(self._settings(request_interval=0.0))
        service.set_request_intervals(
            {"default_seconds": 0.0, "overrides": {"127.0.0.1": 0.15}}
        )
        session = _FakeHttpSession()
        service.fetcher._session = lambda: session
        # _FakeHttpSession.get accepts keyword args; retries are disabled for this test.
        first = service.fetcher.get("http://127.0.0.1/one")
        second = service.fetcher.get("http://127.0.0.1/two")
        self.assertEqual(first.status_code, 200)
        self.assertEqual(second.status_code, 200)
        self.assertGreaterEqual(session.get_times[1] - session.get_times[0], 0.11)


if __name__ == "__main__":
    unittest.main()

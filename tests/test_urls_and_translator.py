from __future__ import annotations

import unittest
from unittest import mock

from ebook_crawler.errors import TranslationError
from ebook_crawler.translator import (
    BaiduTranslator,
    FallbackTranslator,
    LocalTranslator,
    split_text,
)


class FakeResponse:
    def __init__(self, payload, status_code=200):
        self.payload = payload
        self.status_code = status_code

    def json(self):
        if isinstance(self.payload, Exception):
            raise self.payload
        return self.payload


class FakeSession:
    def __init__(self, responses):
        self.responses = list(responses)
        self.posts = []

    def post(self, url, *, data=None, **kwargs):
        self.posts.append((url, data, kwargs))
        return self.responses.pop(0)

    def close(self):
        pass


class StubProvider:
    def __init__(self, result="简", errors=0):
        self.result = result
        self.errors = errors
        self.calls = []

    def convert(self, text, target="简", *, progress_callback=None):
        self.calls.append(text)
        if self.errors:
            self.errors -= 1
            raise TranslationError("接口不可用")
        return text.translate(str.maketrans("繁體測試", "繁体测试"))


class TranslatorUtilityTests(unittest.TestCase):
    def test_split_round_trip(self) -> None:
        text = "第一段。\n\n" + ("長段落" * 400) + "\n" + "沒有換行的長行" * 200 + "結尾"
        chunks = split_text(text, 500)
        self.assertGreater(len(chunks), 3)
        self.assertTrue(all(len(chunk) <= 500 for chunk in chunks))
        self.assertEqual("".join(chunks), text)

    def test_split_empty(self) -> None:
        self.assertEqual(split_text("", 100), [])


class BaiduTranslatorTests(unittest.TestCase):
    @staticmethod
    def _payload(text: str, translated: str) -> dict:
        return {
            "data": [{"src": text, "dst": translated}],
            "from": "cht",
            "status": 0,
            "to": "zh",
            "type": 2,
        }

    def test_request_uses_cht_to_zh_and_source_txt(self) -> None:
        session = FakeSession([FakeResponse(self._payload("繁體測試", "繁体测试"))])
        translator = BaiduTranslator(chunk_size=100, retries=0, delay=0)
        translator._session = lambda: session

        self.assertEqual(translator.convert("繁體測試"), "繁体测试")
        self.assertEqual(len(session.posts), 1)
        url, data, _ = session.posts[0]
        self.assertEqual(url, "https://fanyi.baidu.com/transapi")
        self.assertEqual(data["from"], "cht")
        self.assertEqual(data["to"], "zh")
        self.assertEqual(data["source"], "txt")
        self.assertEqual(data["query"], "繁體測試")

    def test_merge_segments_preserves_newlines_and_blank_lines(self) -> None:
        chunk = "第一行，繁體。\n第二行，測試。\n\n第三行 English 123。\n"
        data = [
            {"src": "第一行，繁體。", "dst": "第一行，繁体。"},
            {"src": "第二行，測試。", "dst": "第二行，测试。"},
            {"src": "第三行 English 123。", "dst": "第三行English 123。"},
        ]
        merged = BaiduTranslator._merge_segments(chunk, data)
        self.assertEqual(
            merged,
            "第一行，繁体。\n第二行，测试。\n\n第三行English 123。\n",
        )

    def test_merge_segments_handles_repeated_lines(self) -> None:
        chunk = "測試\n測試\n"
        data = [
            {"src": "測試", "dst": "测试"},
            {"src": "測試", "dst": "测试"},
        ]
        self.assertEqual(BaiduTranslator._merge_segments(chunk, data), "测试\n测试\n")

    def test_error_payload_raises_translation_error(self) -> None:
        translator = BaiduTranslator(retries=0, delay=0)
        response = FakeResponse(
            {"errno": 1022, "errmsg": "访问出现异常，请刷新后重试！"}
        )
        with self.assertRaises(TranslationError) as ctx:
            translator._decode_response(response, "繁體")
        self.assertIn("1022", str(ctx.exception))

    def test_retry_after_risk_control_error(self) -> None:
        ok = FakeResponse(self._payload("繁體", "繁体"))
        session = FakeSession(
            [FakeResponse({"errno": 1022, "errmsg": "访问出现异常"}), ok]
        )
        translator = BaiduTranslator(retries=1, delay=0)
        translator._session = lambda: session
        with mock.patch("ebook_crawler.translator.time.sleep"):
            self.assertEqual(translator.convert("繁體"), "繁体")
        self.assertEqual(len(session.posts), 2)

    def test_all_attempts_failing_raise_translation_error(self) -> None:
        session = FakeSession(
            [
                FakeResponse({"errno": 1022, "errmsg": "访问出现异常"}),
                FakeResponse({"errno": 1022, "errmsg": "访问出现异常"}),
            ]
        )
        translator = BaiduTranslator(retries=1, delay=0)
        translator._session = lambda: session
        with mock.patch("ebook_crawler.translator.time.sleep"):
            with self.assertRaises(TranslationError):
                translator.convert("繁體")


class FallbackTranslatorTests(unittest.TestCase):
    def test_primary_success_does_not_call_fallback(self) -> None:
        primary = StubProvider()
        fallback = StubProvider()
        translator = FallbackTranslator(
            {"baidu": primary, "bmcx": fallback}, primary="baidu", delay=0
        )
        self.assertEqual(translator.convert("繁體測試"), "繁体测试")
        self.assertEqual(len(primary.calls), 1)
        self.assertEqual(fallback.calls, [])

    def test_primary_failure_falls_back_to_other_provider(self) -> None:
        primary = StubProvider(errors=1)
        fallback = StubProvider()
        translator = FallbackTranslator(
            {"baidu": primary, "bmcx": fallback}, primary="baidu", chunk_size=100, delay=0
        )
        self.assertEqual(translator.convert("繁體測試"), "繁体测试")
        self.assertEqual(len(primary.calls), 1)
        self.assertEqual(len(fallback.calls), 1)

    def test_failed_primary_is_demoted_for_remaining_chunks(self) -> None:
        primary = StubProvider(errors=1)
        fallback = StubProvider()
        translator = FallbackTranslator(
            {"baidu": primary, "bmcx": fallback}, primary="baidu", chunk_size=3, delay=0
        )
        text = "繁體\n測試\n繁體\n"
        self.assertEqual(translator.convert(text), "繁体\n测试\n繁体\n")
        self.assertEqual(len(primary.calls), 1)
        self.assertEqual(len(fallback.calls), 3)

    def test_all_providers_failing_reports_each_interface(self) -> None:
        translator = FallbackTranslator(
            {
                "baidu": StubProvider(errors=1),
                "bmcx": StubProvider(errors=1),
            },
            primary="baidu",
            delay=0,
        )
        with self.assertRaises(TranslationError) as ctx:
            translator.convert("繁體")
        self.assertIn("百度翻译", str(ctx.exception))
        self.assertIn("便民查询", str(ctx.exception))

    def test_progress_callback_reports_full_text(self) -> None:
        translator = FallbackTranslator(
            {"baidu": StubProvider(), "bmcx": StubProvider()}, delay=0
        )
        calls = []
        translator.convert(
            "繁體測試", progress_callback=lambda done, total: calls.append((done, total))
        )
        self.assertEqual(calls[-1], (4, 4))

    def test_records_provider_that_converted_the_text(self) -> None:
        translator = FallbackTranslator(
            {"baidu": StubProvider(errors=1), "bmcx": StubProvider()},
            primary="baidu",
            delay=0,
        )
        translator.convert("繁體測試")
        self.assertEqual(translator.last_used_provider, "bmcx")
        self.assertEqual(translator.primary, "baidu")

    def test_with_primary_returns_selector_without_changing_default(self) -> None:
        baidu = StubProvider()
        bmcx = StubProvider()
        translator = FallbackTranslator(
            {"baidu": baidu, "bmcx": bmcx}, primary="baidu", delay=0
        )
        selected = translator.with_primary("bmcx")
        self.assertIsNot(selected, translator)
        self.assertEqual(selected.primary, "bmcx")
        self.assertEqual(translator.primary, "baidu")
        self.assertEqual(selected.convert("繁體測試"), "繁体测试")
        self.assertEqual(baidu.calls, [])
        self.assertEqual(len(bmcx.calls), 1)


class LocalTranslatorTests(unittest.TestCase):
    def test_converts_traditional_to_simplified(self) -> None:
        translator = LocalTranslator()
        self.assertEqual(
            translator.convert("第一行，繁體。\n第二行，測試。"),
            "第一行，繁体。\n第二行，测试。",
        )

    def test_keeps_ascii_and_unknown_characters(self) -> None:
        text = "Hello, 123!\n繁體ABC測試。\n\n結尾。"
        self.assertEqual(
            LocalTranslator().convert(text),
            "Hello, 123!\n繁体ABC测试。\n\n结尾。",
        )

    def test_duplicate_traditional_character_uses_regular_simplified_form(self) -> None:
        self.assertEqual(LocalTranslator().convert("絳絛"), "绛绦")

    def test_chunked_conversion_reports_full_progress(self) -> None:
        calls: list[tuple[int, int]] = []
        result = LocalTranslator(chunk_size=3).convert(
            "繁體測試繁體", progress_callback=lambda done, total: calls.append((done, total))
        )
        self.assertEqual(result, "繁体测试繁体")
        self.assertEqual(calls[-1], (6, 6))


if __name__ == "__main__":
    unittest.main()

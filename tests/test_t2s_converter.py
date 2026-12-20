from __future__ import annotations

import json
import unittest
from pathlib import Path

from ebook_crawler.t2s_converter import (
    DATA_DIR,
    OPENCC_DATA_VERSION,
    TraditionalToSimplifiedConverter,
    is_simplified_text,
    is_simplified_title,
    traditional_to_simplified,
)
from ebook_crawler.translator import LocalTranslator


CASES_PATH = Path(__file__).resolve().with_name("opencc_tw2sp_cases.json")


class OpenCCConverterTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.converter = TraditionalToSimplifiedConverter()

    def test_official_opencc_tw2sp_cases(self) -> None:
        # 随 opencc-data 1.4.2 一起发布的 tw2sp 官方测试用例。
        cases = json.loads(CASES_PATH.read_text(encoding="utf-8"))
        self.assertEqual(len(cases), 54)
        for case in cases:
            with self.subTest(input=case["input"]):
                self.assertEqual(
                    self.converter.convert(case["input"]), case["expected"]
                )

    def test_phrase_disambiguation(self) -> None:
        pairs = {
            "乾隆": "乾隆",
            "乾隆年間": "乾隆年间",
            "乾坤": "乾坤",
            "乾杯": "干杯",
            "葡萄乾": "葡萄干",
            "頭髮": "头发",
            "發現": "发现",
            "後來": "后来",
            "裡面": "里面",
            "瞭解": "了解",
            "藉口": "借口",
            "慰藉": "慰藉",
            "著名": "著名",
            "著作": "著作",
            "看著": "看着",
            "睡著": "睡着",
            "複雜": "复杂",
            "複習": "复习",
            "鬥爭": "斗争",
            "麵條": "面条",
        }
        for source, expected in pairs.items():
            with self.subTest(source=source):
                self.assertEqual(self.converter.convert(source), expected)

    def test_taiwan_terms_and_variants(self) -> None:
        self.assertEqual(self.converter.convert("滑鼠"), "鼠标")
        self.assertEqual(self.converter.convert("矽"), "硅")
        self.assertEqual(self.converter.convert("計程車"), "出租车")
        self.assertEqual(
            self.converter.convert("網際網路 快閃記憶體"),
            "互联网 闪存",
        )

    def test_normalizes_cjk_compatibility_ideographs(self) -> None:
        self.assertEqual(traditional_to_simplified("\uf900\uf901\uf902"), "岂更车")

    def test_empty_and_ascii_text_are_unchanged(self) -> None:
        self.assertEqual(traditional_to_simplified(""), "")
        self.assertEqual(
            traditional_to_simplified("Linux 123, hello!\n\n--"),
            "Linux 123, hello!\n\n--",
        )

    def test_default_converter_is_loaded_from_bundled_dictionary(self) -> None:
        self.assertEqual(OPENCC_DATA_VERSION, "1.4.2")
        character_lines = [
            line
            for line in (DATA_DIR / "TSCharacters.txt")
            .read_text(encoding="utf-8")
            .splitlines()
            if line and not line.startswith("#")
        ]
        self.assertGreater(len(character_lines), 4000)
        phrase_lines = [
            line
            for line in (DATA_DIR / "TSPhrases.txt")
            .read_text(encoding="utf-8")
            .splitlines()
            if line and not line.startswith("#")
        ]
        self.assertGreater(len(phrase_lines), 400)
        self.assertTrue((DATA_DIR / "LICENSE").is_file())


class LocalTranslatorOpenCCTests(unittest.TestCase):
    def test_local_translator_uses_phrase_aware_conversion(self) -> None:
        translator = LocalTranslator()
        self.assertEqual(
            translator.convert("乾隆 乾坤 乾杯 瞭解 著名 看著 滑鼠"),
            "乾隆 乾坤 干杯 了解 著名 看着 鼠标",
        )

    def test_local_translator_preserves_progress_behaviour(self) -> None:
        calls: list[tuple[int, int]] = []
        translator = LocalTranslator(chunk_size=4)
        result = translator.convert(
            "乾隆年間，瞭解。\n繁體測試。",
            progress_callback=lambda done, total: calls.append((done, total)),
        )
        self.assertEqual(result, "乾隆年间，了解。\n繁体测试。")
        self.assertEqual(calls[-1], (14, 14))


class SimplifiedDetectionTests(unittest.TestCase):
    def test_detects_simplified_and_traditional_text(self) -> None:
        simplified = (
            "这是已经完全简体的中文正文，窗外下着雨，他翻开书页，"
            "故事从这里开始。"
        )
        traditional = (
            "這是已經完全繁體的正文，窗外下著雨，他翻開書頁，"
            "故事從這裡開始。"
        )
        self.assertTrue(is_simplified_text(simplified * 10))
        self.assertFalse(is_simplified_text(traditional * 10))

    def test_short_or_non_chinese_text_is_treated_as_simplified(self) -> None:
        self.assertTrue(is_simplified_text(""))
        self.assertTrue(is_simplified_text("hello, 123!"))
        self.assertFalse(is_simplified_text("測試"))
        self.assertTrue(is_simplified_text("测试"))

    def test_detection_is_not_fooled_by_length_changing_phrase_rewrites(self) -> None:
        # tw2sp 会把「使用者」改成「用户」（少一个字）、把「多工」改成
        # 「多任務」（多一个字）。旧实现按位置 zip 比较，后面的字会全体
        # 错位，简体正文被误判成繁体。
        base = (
            "这是已经完全简体的中文正文，窗外下着雨，他翻开书页，"
            "故事从这里开始。"
        ) * 10
        for extra in ("使用者", "从众多工具中选出了一个比较重的小铁锤"):
            text = base + extra
            with self.subTest(extra=extra):
                self.assertNotEqual(
                    len(text), len(traditional_to_simplified(text))
                )
                self.assertTrue(is_simplified_text(text))

    def test_title_check_uses_builtin_engine(self) -> None:
        self.assertTrue(is_simplified_title("第一章 开始"))
        self.assertTrue(is_simplified_title("楔子一"))
        self.assertFalse(is_simplified_title("第一章 初見"))
        self.assertFalse(is_simplified_title("第一章 星空中的青銅巨棺"))
        self.assertTrue(is_simplified_title(""))


if __name__ == "__main__":
    unittest.main()

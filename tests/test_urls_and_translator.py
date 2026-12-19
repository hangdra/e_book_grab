from __future__ import annotations

import unittest

from ebook_crawler.translator import split_text


class TranslatorUtilityTests(unittest.TestCase):
    def test_split_round_trip(self) -> None:
        text = "第一段。\n\n" + ("長段落" * 400) + "\n" + "沒有換行的長行" * 200 + "結尾"
        chunks = split_text(text, 500)
        self.assertGreater(len(chunks), 3)
        self.assertTrue(all(len(chunk) <= 500 for chunk in chunks))
        self.assertEqual("".join(chunks), text)

    def test_split_empty(self) -> None:
        self.assertEqual(split_text("", 100), [])


if __name__ == "__main__":
    unittest.main()

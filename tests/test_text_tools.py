import base64
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from ebook_crawler.config import Settings
from ebook_crawler.errors import ApiError
from ebook_crawler.service import LibraryService
from synthesis.src.novel_tts.frontend.speech import predict, _unit_from_marked_sentence


class TextToolsTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.service = LibraryService(Settings(data_dir=self.root, web_dir=self.root), start_workers=False)
        self.service.auto_translate_on_complete = False
        self.addCleanup(self.service.shutdown)
        self.ids = []
        for title in ("春山", "秋水"):
            text = "第一章 风起\n" + title + "神『色』如常，『甲』又来。\n第二章 雨落\n脸『色』如常。"
            payload = base64.b64encode(text.encode()).decode()
            self.ids.append(self.service.import_txt_book(title + ".txt", payload)["book"]["id"])

    def test_prediction_edit_is_scoped(self):
        from types import SimpleNamespace
        from ebook_crawler.text_tools import prediction_chapter
        server = SimpleNamespace(service=self.service)
        key = self.ids[0]
        result = self.service.text_tools("predict", dict(book_ids=[key], minimum=1, maximum=200))
        sample = result["results"][0]["groups"][0]["samples"][0]
        data = dict(book_id=key, chapter=sample["chapter"], revision=sample["revision"])
        original = prediction_chapter(server, data)["content"]
        other = next(row for row in self.service.db.get_all_chapters(key)
                     if row["idx"] != sample["chapter"] and row.get("content"))
        with self.assertRaises(ApiError):
            prediction_chapter(server, dict(data, chapter=other["idx"], content="误改"))
        prediction_chapter(server, dict(data, content=original + "修订。"))
        with self.assertRaises(ApiError):
            prediction_chapter(server, dict(data, content="过期提交"))
        rows = {r["idx"]: r["content"] for r in self.service.db.get_all_chapters(key)}
        self.assertTrue(rows[data["chapter"]].endswith("修订。"))
        self.assertEqual(rows[other["idx"]], other["content"])

    def test_preview(self):
        results = self.service.text_tools("predict", dict(book_ids=self.ids, minimum=1, maximum=200))
        self.assertEqual(len(results["results"]), 2)
        for book in results["results"]:
            self.assertGreater(book["count"], 0)
            self.assertEqual(book["count"], book["total"])
        result = predict([(0, "春", ["前面五个字。", "“啊！”", "后面五个字。"] * 110)], 1, 1)
        self.assertEqual(result["count"], 110)
        self.assertEqual(len(result["samples"]), 100)
        self.assertEqual(result["samples"][0]["before"], "面五个字。")
        self.assertEqual(result["samples"][0]["after"], "后面五个字")
        with self.assertRaises(ValueError):
            predict([], 3, 1)

    def test_literal_and_confirmed_regex(self):
        find = dict(book_ids=self.ids, pattern="『色』", replacement="色")
        books = self.service.text_tools("find", find)["results"]
        self.assertEqual([b["count"] for b in books], [2, 2])
        request = dict(book_ids=self.ids[:1], mode="regex", pattern=r"『([^\r\n])』", replacement=r"\1")
        hit = self.service.text_tools("find", request)["results"][0]
        self.assertEqual(hit["count"], 3)
        with self.assertRaises(ApiError):
            self.service.text_tools("replace", dict(request, revision=hit["revision"]))
        apply = dict(request, revision=hit["revision"], confirm=True)
        with self.assertRaises(ApiError):
            self.service.text_tools("replace", dict(apply, replacement="其他"))
        changed = self.service.text_tools("replace", apply)["results"][0]
        self.assertTrue((self.root / changed["backup_dir"] / "library.sqlite3").exists())
        original = self.service.download_info(self.ids[0], "original")[0]
        self.assertIn("神色如常，甲又来", original)
        self.assertIn("『色』", self.service.download_info(self.ids[1], "original")[0])
        with self.assertRaises(ApiError):
            self.service.text_tools("replace", apply)
        for bad in ("(", ".*?", ""):
            with self.assertRaises(ApiError):
                self.service.text_tools("find", dict(request, pattern=bad))

    def test_quoted_character(self):
        text = "韩立神『色』平静的说道。"
        unit = _unit_from_marked_sentence(text, split_dialogue=True)
        self.assertEqual([p.text for p in unit.parts], [text])
        old = _unit_from_marked_sentence(text, split_dialogue=True, legacy=True)
        self.assertIn("『色』", [p.text for p in old.parts])
        unit = _unit_from_marked_sentence("他喊道：『走！』", split_dialogue=True)
        self.assertTrue(any(p.kind == "dialogue" for p in unit.parts))

    def test_match_bounds_and_no_empty_replacement(self):
        with self.assertRaises(ApiError):
            self.service.text_tools("predict", dict(book_ids=self.ids, minimum=-1, maximum=4))
        request = dict(book_ids=self.ids[:1], pattern="(?s).+", mode="regex", replacement="")
        hit = self.service.text_tools("find", request)["results"][0]
        with self.assertRaises(ApiError):
            self.service.text_tools("replace", dict(request, revision=hit["revision"], confirm=True))
        self.assertIn("神『色』", self.service.download_info(self.ids[0], "original")[0])

    def test_random_samples_are_grouped_and_ordered(self):
        from unittest.mock import patch
        with patch("synthesis.src.novel_tts.frontend.speech.random.randrange", return_value=0):
            result = predict([(i, str(i), ["一。", "二二。"]) for i in range(123)], 1, 7)
        self.assertEqual(result["count"], 246)
        self.assertEqual([g["length"] for g in result["groups"]], [1, 2])
        for group in result["groups"]:
            self.assertEqual(group["count"], 123)
            self.assertEqual([s["chapter"] for s in group["samples"]], [*range(1, 100), 122])

    def test_shared_local_catalog(self):
        import json
        from ebook_crawler.server import create_server
        from ebook_crawler.local_books import catalog, open_book, source
        server = create_server(self.service, host="127.0.0.1", port=0)
        self.addCleanup(server.server_close)
        root = self.root / "synthesis"
        server.local_speech.directory = root
        folder = root / "readaloud/demo"
        folder.mkdir(parents=True)
        (folder / "book.json").write_text(json.dumps({"chapters": {"0": {
            "title": "第一章 清晨", "sentences": ["天亮了。"]}}}), "utf8")
        (folder.parent / "books.json").write_text(json.dumps({"books": {
            "demo": {"dir": "demo", "name": "晨光"}, "alias": {"dir": "demo"}}}), "utf8")
        self.assertEqual(len(list(catalog(server))), 3)
        self.assertIn("天亮了", source(server, "tts:demo")[1])
        item = open_book(server, dict(id="tts:demo", target="reader"))
        self.assertIn("天亮了", open_book(server, dict(id="reader:" + item["id"], target="tts"))["text"])
        with self.assertRaises(ApiError):
            source(server, "../unregistered")

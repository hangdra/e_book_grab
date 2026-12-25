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
        updated = prediction_chapter(server, dict(data, content="好。", minimum=2, maximum=200))
        self.assertEqual(updated["after"]["count"], 0)
        with self.assertRaises(ApiError):
            prediction_chapter(server, dict(data, content="过期提交"))
        rows = {r["idx"]: r["content"] for r in self.service.db.get_all_chapters(key)}
        self.assertEqual(rows[data["chapter"]], "好。")
        self.assertEqual(rows[other["idx"]], other["content"])

    def test_preview(self):
        results = self.service.text_tools("predict", dict(book_ids=self.ids, minimum=1, maximum=200))
        self.assertEqual(len(results["results"]), 2)
        for book in results["results"]:
            self.assertGreater(book["count"], 0)
            self.assertEqual(book["count"], book["total"])
        result = predict([(0, "春", ["前面五个字。", "“啊！”", "后面五个字。"] * 110)], 1, 1)
        self.assertEqual(result["count"], 110)
        self.assertEqual(len(result["samples"]), 110)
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

    def test_find_link_edits_only_matching_chapter(self):
        from types import SimpleNamespace
        from ebook_crawler.text_tools import prediction_chapter
        server = SimpleNamespace(service=self.service)
        key = self.ids[0]
        first, second = self.service.db.get_all_chapters(key)
        body = "🌱花开。花开。"
        self.service.replace_chapter(key, first["idx"], content=body)
        query = dict(book_ids=[key], mode="regex", pattern="花开", replacement="春来")
        hit = self.service.text_tools("find", query)["results"][0]
        self.assertEqual([s["offset"] for s in hit["samples"]], [1, 4])
        sample = hit["samples"][1]
        target = dict(book_id=key, chapter=sample["chapter"], revision=sample["revision"])
        self.assertEqual(prediction_chapter(server, target)["content"], body)
        prediction_chapter(server, dict(target, content="🌱花开。花落。"))
        with self.assertRaises(ApiError):
            prediction_chapter(server, dict(target, content="过期修改"))
        with self.assertRaises(ApiError):
            self.service.text_tools("replace", dict(query, revision=hit["revision"], confirm=True))
        fresh = self.service.text_tools("find", query)["results"][0]
        self.assertEqual(fresh["count"], 1)
        self.service.text_tools("replace", dict(query, selected=[0], revision=fresh["revision"], confirm=True))
        rows = self.service.db.get_all_chapters(key)
        self.assertEqual(rows[0]["content"], "🌱春来。花落。")
        self.assertEqual(rows[1]["content"], second["content"])

    def test_limited_preview_and_explicit_replace_all(self):
        for key in self.ids:
            first, second = self.service.db.get_all_chapters(key)
            self.service.replace_chapter(key, first["idx"], content="甲！？" * 100)
            self.service.replace_chapter(key, second["idx"], content="乙！？")
        query = dict(book_ids=self.ids, mode="regex", pattern=r"[^\w\s]{2}",
                     replacement="/1", limit_preview=True)
        hits = self.service.text_tools("find", query)["results"]
        for hit in hits:
            self.assertEqual((hit["count"], len(hit["samples"]), hit["changed"]), (101, 100, 2))
        for hit, all_matches in zip(hits, [False, True]):
            key = hit["book_id"]
            request = dict(query, book_ids=[key], revision=hit["revision"], confirm=True)
            with self.assertRaises(ApiError):
                self.service.text_tools("replace", request)
            with self.assertRaises(ApiError):
                self.service.text_tools("replace", dict(request, selected=[100]))
            request.update(dict(replace_all=True) if all_matches else dict(selected=[99]))
            self.service.text_tools("replace", request)
            first, second = self.service.db.get_all_chapters(key)
            self.assertEqual(first["content"].count("/1"), 100 if all_matches else 1)
            self.assertEqual(second["content"], "乙/1" if all_matches else "乙！？")

    def test_multiline_and_selection(self):
        key = self.ids[0]
        chapter = self.service.db.get_all_chapters(key)[0]
        text = "\n".join(f"第{i}处。网" for i in range(8))
        self.service.replace_chapter(key, chapter["idx"], content=text)
        query = dict(book_ids=[key], mode="regex", pattern=r"(^|[^\u4e00-\u9fffA-Za-z0-9])网$", replacement=r"\1")
        found = self.service.text_tools("find", query)["results"][0]
        self.assertEqual(len(found["samples"]), 8)
        apply = dict(query, revision=found["revision"], confirm=True)
        with self.assertRaises(ApiError):
            self.service.text_tools("replace", dict(apply, selected=[]))
        self.service.text_tools("replace", dict(apply, selected=[0, 6]))
        saved = self.service.db.get_chapter(key, chapter["idx"], include_content=True)
        self.assertEqual(saved["content"], text.replace("0处。网", "0处。").replace("6处。网", "6处。"))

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

    def test_all_matches_are_grouped_and_ordered(self):
        result = predict([(i, str(i), ["一。", "二二。"]) for i in range(123)], 1, 7)
        self.assertEqual(result["count"], 246)
        self.assertEqual([g["length"] for g in result["groups"]], [1, 2])
        for group in result["groups"]:
            self.assertEqual(group["count"], 123)
            self.assertEqual([s["chapter"] for s in group["samples"]], list(range(123)))

    def test_shared_local_catalog(self):
        import json
        from ebook_crawler.server import create_server
        from ebook_crawler.local_books import catalog, catalog_rows, local_origins, open_book, source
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
        from reader_app import bookid
        original = source(server, "clean:" + self.ids[0])[1]
        digest = bookid.parse_book_identity(original)["summary"]["book_md5"]
        self.assertEqual(local_origins(server)[digest], ["本机清洗书库"])
        rows = {row["id"]:row for row in catalog_rows(server)["books"]}
        self.assertEqual(rows["clean:" + self.ids[0]]["book_md5"], digest)
        self.assertEqual(rows["tts:demo"]["book_md5"], bookid.md5_text("天亮了。"))
        ref=server.library.link_canonical(self.ids[0])["book"]["id"]
        self.assertCountEqual(local_origins(server)[digest], ["本机清洗书库", "本机阅读库"])
        rows = catalog_rows(server)["books"]
        self.assertTrue(any(r["id"].startswith("reader:") and r["book_md5"] == digest for r in rows))
        from unittest.mock import patch
        restarted = create_server(self.service, host="127.0.0.1", port=0)
        self.addCleanup(restarted.server_close)
        restarted.local_speech.directory = root
        with patch.object(bookid, "parse_book", wraps=bookid.parse_book) as parse:
            self.assertCountEqual(local_origins(restarted)[digest], ["本机清洗书库", "本机阅读库"])
            parse.assert_not_called()
            chapter = next(c for c in self.service.db.get_all_chapters(self.ids[0]) if c.get("content"))
            self.service.db.save_chapter(self.ids[0], chapter["idx"], title=chapter["title"],
                                         content="新正文。", word_count=4)
            updated=local_origins(restarted)
            self.assertNotIn(digest,updated)
            changed=next(r for r in self.service.canonical_list() if r["work_id"]==self.ids[0])
            self.assertCountEqual(updated[changed["book_md5"]], ["本机清洗书库", "本机阅读库"])
            self.assertEqual(parse.call_count,1)
            local_origins(restarted)
            self.assertEqual(parse.call_count,1)
        self.assertEqual(source(server,"reader:"+ref)[1],source(server,"clean:"+self.ids[0])[1])
        # An unattached legacy TTS snapshot stays historical; its sentence
        # metadata is not sufficient to silently author a new canonical book.
        self.assertTrue(next(r for r in catalog_rows(server)["books"] if r["id"]=="tts:demo")["historical"])
        with self.assertRaises(ApiError):
            source(server,"tts:demo")
        with self.assertRaises(ApiError):
            open_book(server,dict(id="tts:demo",target="reader"))
        with self.assertRaises(ApiError):
            source(server, "../unregistered")

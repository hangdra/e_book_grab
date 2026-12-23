import base64
from unittest.mock import patch

from tests.test_service import ApiTestBase
from tests.test_narration import sample


class ReaderShelfTests(ApiTestBase):
    def test_publish_and_correct(self):
        self.service.auto_translate_on_complete = False
        text = "第一章 春日\n　　春风来了。春风来了。春天到了！\n第二章 夜晚\n　　月亮升起来了。"
        uploaded = self.post("/api/library/upload", {
            "filename": "春天.txt", "file_base64": base64.b64encode(text.encode()).decode()})
        self.assertTrue(uploaded.ok, uploaded.text)
        key = uploaded.json()["book"]["id"]
        publish_url = "/api/books/" + key + "/publish"
        created = self.post(publish_url)
        self.assertTrue(created.ok, created.text)
        book = created.json()["id"]
        path = "/api/library/books/" + book
        old = self.get(path+"/edition").json()
        self.assertIn("revision", old, old)
        self.assertEqual(len(old["chapters"]), 2)
        patch_data = dict(revision=old["revision"], chapter=0, position=1,
                          old="春风来了。", text="春风又来了。")
        for invalid in ("", "  ", None):
            self.assertEqual(self.post(path+"/sentence", dict(patch_data,text=invalid)).status_code, 400)
        result = self.post(path+"/sentence", patch_data)
        self.assertTrue(result.ok, result.text)
        self.assertEqual(self.post(path+"/sentence", patch_data).status_code, 409)
        self.assertFalse(self.post(publish_url).json()["created"])
        current = self.get(path+"/edition").json()
        self.assertIn("春风来了。春风又来了。春天到了！", current["chapters"][0]["text"])
        self.assertIn("春风又来了。", self.get(path+"/text").content.decode())
        self.assertNotIn("春风又来了。", self.service.download_info(key, "original")[0])
        self.assertEqual(old["chapters"][1], current["chapters"][1])
        self.assertEqual(current["changes"], [[0, 1]])
        self.admin_server.narration.url = "http://windows"
        with patch("ebook_crawler.narration.requests.Session") as session:
            post = session.return_value.__enter__.return_value.post
            response = post.return_value.__enter__.return_value
            response.status_code = 200
            response.iter_content.return_value = [sample()]
            response.headers = {}
            audio = dict(chapter=0, position=1, revision=current["revision"], voice="v")
            result = self.post(path+"/sentence-audio", audio)
            self.assertTrue(result.ok, result.text)
            self.assertEqual(post.call_args.kwargs["json"]["text"], "春风又来了。")
            self.assertTrue(self.post(path+"/sentence-audio", dict(audio,offline=True)).ok)
            self.assertEqual(post.call_count, 1)

    def test_edit_body_and_resplit(self):
        from reader_app.bookid import chapter_sentences
        text = "第一章 开始\n生命是世间最伟大的奇迹。下一句。\n第二章 结束\n保留。"
        key = self.post("/api/library/upload", {
            "filename": "正文.txt", "file_base64": base64.b64encode(text.encode()).decode()
        }).json()["book"]["id"]
        path = "/api/library/books/" + self.post("/api/books/" + key + "/publish").json()["id"]
        edition = self.get(path + "/edition").json()
        other = edition["chapters"][1]

        def edit(action, position, value, expected):
            current = self.get(path + "/edition").json()
            old = chapter_sentences(current["chapters"][0])[position]
            result = self.post(path + "/sentence", dict(chapter=0, position=position,
                revision=current["revision"], old=old, action=action, text=value))
            self.assertTrue(result.ok, result.text)
            saved = self.get(path + "/edition").json()
            self.assertEqual(chapter_sentences(saved["chapters"][0]), expected)
            self.assertEqual(saved["chapters"][1], other)

        first = "生命是世间最伟大的奇迹。"
        def generate(expected):
            current = self.get(path + "/edition").json()
            payload = dict(chapter=0, position=0, revision=current["revision"],
                           voice="v", speed=1, prefetch=True)
            with patch("ebook_crawler.narration.requests.Session") as session:
                post = session.return_value.__enter__.return_value.post
                response = post.return_value.__enter__.return_value
                response.status_code = 200
                response.headers = {}
                response.iter_content.return_value = [sample()]
                while True:
                    result = self.post(path + "/sentence-audio", payload)
                    self.assertTrue(result.ok, result.text)
                    progress = result.json()
                    self.assertGreater(progress["next"], payload["position"])
                    payload["position"] = progress["next"]
                    if progress["next"] == progress["total"]:
                        break
                self.assertEqual([call.kwargs["json"]["text"] for call in post.call_args_list], expected)

        self.admin_server.narration.url = "http://windows"
        generate([first, "下一句。"])
        edit("replace", 0, first + "111", [first, "111下一句。"])
        generate(["111下一句。"])
        edit("before", 1, "插入。", [first, "插入。", "111下一句。"])
        generate(["插入。"])
        edit("after", 1, "再来。", [first, "插入。", "再来。", "111下一句。"])
        generate(["再来。"])
        edit("delete", 1, "", [first, "再来。", "111下一句。"])
        generate([])
        edit("chapter", 0, "　　整章\n重写。完成！", ["整章", "重写。", "完成！"])
        self.assertIn("　　整章\n重写。完成！", self.get(path + "/text").content.decode())

    def test_legacy_routes(self):
        for path, marker in (("/", "抓取与清洗"), ("/reader", "fixSentence"),
                             ("/manage.html", "批量合成"), ("/batch", "合成"),
                             ("/sentence-splitter.js", "splitTextToSegments")):
            page = self.get(path)
            self.assertTrue(page.ok, page.text[:80])
            self.assertIn(marker, page.text)
        result = self.session.post(self.base_url+"/api/library/upload?filename=demo.txt",
                                   data="春天到了。".encode(), timeout=10)
        self.assertTrue(result.ok, result.text)
        self.assertEqual(len(self.get("/api/library/books").json()["books"]), 1)
        self.assertEqual(len(self.dashboard()["books"]), 0)

    def test_restore_sentence_and_reuse_across_books(self):
        import json
        shelf = self.admin_server.library
        book = shelf.publish("b", "旧书", "第一章 春\n　　春天到了。再见！", "原版")["id"]
        root = shelf.resolve_audio(shelf.get_book_raw(book))
        root.mkdir(exist_ok=True)
        (root/"c0000-001.wav").write_bytes(sample())
        (root/"c0000-001.json").write_text(json.dumps(dict(
            engine="qwen3tts", voice_id="voice", speed=1, segments=[
                dict(index=0, part_index=i, part_count=2, sentence_text="春天到了。",
                     start_ms=10+i*40, duration_ms=40) for i in range(2)])))
        path = "/api/library/books/" + book
        revision = shelf.edition(book)["revision"]
        for old, new in [("春天到了。", "下雨了。"), ("下雨了。", "春天到了。")]:
            revision = self.post(path+"/sentence", dict(
                chapter=0, position=0, revision=revision, old=old, text=new)).json()["revision"]
        audio = dict(chapter=0, position=0, revision=revision, voice="voice", offline=True)
        result = self.post(path+"/sentence-audio", audio).json()
        self.assertEqual((result["start_ms"], result["end_ms"]), (10, 90))
        self.assertEqual(self.get(result["url"]).content, sample())
        other = shelf.publish("c", "新书", "第一章 春\n　　再见！春天到了。", "原版")["id"]
        url = "/api/library/books/"+other+"/sentence-audio"
        audio.update(position=1, revision=shelf.edition(other)["revision"])
        self.assertEqual(self.post(url,audio).json(), result)
        self.assertEqual(self.post(url,dict(audio,voice="another")).status_code,503)
        self.assertEqual(self.post(url,dict(audio,speed=1.25)).status_code,503)
        self.admin_server.narration.profile = "v2"
        self.assertEqual(self.post(url,audio).status_code,503)

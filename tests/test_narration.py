import io
import json
from pathlib import Path
from ebook_crawler.import_speech import import_corpus
import wave
from unittest.mock import patch

from tests.test_service import ApiTestBase
from ebook_crawler.narration import sentences


def sample():
    data = io.BytesIO()
    with wave.open(data, "wb") as w:
        w.setparams((1, 2, 16000, 0, "NONE", ""))
        w.writeframes(bytes(3200))
    return data.getvalue()


class NarrationTests(ApiTestBase):
    def test_incremental(self):
        self._restart_environment(auto_translate=False)
        self.post("/api/crawl", {"url": f"{self.book_url}/book/1001.html"})
        book = self.wait_for_book()
        url = f"/api/books/{book['id']}/chapters/1"
        speech = self.admin_server.narration
        speech.url = "http://windows"
        speech.voice = "reader"

        def plan():
            result = self.post(url + "/speech", {"edition": "original"})
            self.assertEqual(result.status_code, 200, result.text)
            return result.json()

        def render(current, i):
            return self.post(url + "/speech", {"edition": "original",
                "revision": current["revision"], "position": i, "mark": True})

        with patch("ebook_crawler.narration.requests.Session") as session:
            post = session.return_value.__enter__.return_value.post
            response = post.return_value.__enter__.return_value
            response.status_code = 200
            response.iter_content.return_value = [sample()]
            response.headers = {}
            self.assertTrue(self.post(url+"/replace", {"content": "甲。乙。甲。丙。"}).ok)
            old = plan()
            for i in range(4):
                self.assertTrue(render(old, i).ok)
            self.assertEqual(post.call_count, 3)
            self.assertTrue(self.post(url+"/replace", {"content": "甲。甲。丙。"}).ok)
            self.assertEqual(render(old, 0).status_code, 409)
            current = plan()
            self.assertEqual(current["position"], 2)
            self.assertTrue(all(x["ready"] for x in current["items"]))
            self.assertTrue(self.post(url+"/replace", {"content": "甲。丁。丙。"}).ok)
            changed = plan()
            self.assertEqual([x["ready"] for x in changed["items"]], [True, False, True])
            for i in range(3):
                self.assertTrue(render(changed, i).ok)
            self.assertEqual(post.call_count, 4)
            key = changed["items"][1]["key"]
            audio = self.get("/api/speech/"+key, headers={"Range": "bytes=0-3"})
            self.assertEqual(audio.content, b"RIFF")
            self.assertEqual(audio.status_code, 206)

            inserted = self.post(url+"/insert", {"position": "before", "text": "新章。甲。"})
            self.assertTrue(inserted.ok, inserted.text)
            shifted = self.post(url[:-1]+"2/speech", {"edition": "original"}).json()
            self.assertEqual(shifted["revision"], changed["revision"])
            self.assertTrue(all(x["ready"] for x in shifted["items"]))
            self.assertEqual(self.service.db.last_listened(book["id"])["idx"], 2)
            new = plan()
            self.assertEqual([x["ready"] for x in new["items"]], [False, True])
            response.iter_content.return_value = [b"bad audio"]
            self.assertEqual(render(new, 0).status_code, 502)
            self.assertFalse(plan()["items"][0]["ready"])
            response.iter_content.return_value = [sample()]
            self.assertTrue(render(new, 0).ok)
            self.assertTrue(self.delete(url).ok)
            self.assertEqual(plan()["revision"], changed["revision"])
            self.assertEqual(self.service.db.last_listened(book["id"])["idx"], 1)

    def test_import(self):
        directory = Path(self.tempdir.name)
        speech = self.admin_server.narration
        speech.voice = "voice"
        (directory / "c0001-001.wav").write_bytes(sample())
        meta = {"voice_id": "voice", "segments": [
            {"text": "甲。", "start_ms": 0, "duration_ms": 50},
            {"text": "乙。", "start_ms": 50, "duration_ms": 50}]}
        (directory / "c0001-001.json").write_text(json.dumps(meta))
        self.assertEqual(import_corpus(directory, "voice")["可提取"], 2)
        self.assertFalse(speech.path(speech.key("甲。")).exists())
        self.assertEqual(import_corpus(directory, "voice", speech)["已导入"], 2)
        self.assertEqual(import_corpus(directory, "voice", speech)["已有文件"], 2)
        with wave.open(str(speech.path(speech.key("乙。")))) as clip:
            self.assertEqual(clip.getnframes(), 800)

    def test_split(self):
        self.assertEqual(list(sentences("他说：“3.14！”走吧。\n新行")),
                         [(0, "他说：“3.14！”"), (0, "走吧。"), (1, "新行")])

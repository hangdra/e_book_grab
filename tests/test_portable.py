import io
import json
from pathlib import Path
from zipfile import ZipFile
from unittest.mock import patch

from tests.test_service import ApiTestBase
from tests.test_narration import sample
from reader_app.shelf import Shelf
from reader_app.portable import work_id, similar
from ebook_crawler.database import Database
from ebook_crawler.narration import Narration


class TransferTests(ApiTestBase):
    def test_selection_and_reimport(self):
        s = self.admin_server.library
        key = s.publish("a","春日","第一章 春\n　　春风来了。春天到了。","原版")["id"]
        other = s.publish("b","秋日","第一章 秋\n　　开始了。","原版")["id"]
        b = s.get_book_raw(key)
        uid = b["work_id"]
        # Stable authority ID no longer changes when the content MD5 changes.
        self.assertEqual(uid,key)
        s.edit(key,dict(chapter=0,position=0,revision=s.edition(key)["revision"],old="春风来了。",text="春雨来了。"))
        audio = s.resolve_audio(b)
        audio.mkdir(exist_ok=True)
        (audio/"c0000-001.wav").write_bytes(sample())
        s.narration.voice="v"
        asset = s.narration.key("春雨来了。")
        s.narration.publish(asset,sample())
        s.progress_file.write_text(json.dumps({"items":{"lib:"+key:{"chapter":0},"lib:"+other:{"chapter":1}}}))
        dest = Shelf(Path(self.tempdir.name)/"dest")
        dest.narration = Narration(Database(dest.dir/"test.sqlite3"))
        def fetch(kind,ids=key):
            res = self.get("/api/library/export?kind="+kind+"&ids="+ids)
            self.assertEqual(res.status_code,200,res.content[:200])
            return res.content
        self.assertIn("春雨来了。",fetch("txt").decode())
        with ZipFile(io.BytesIO(fetch("txt",key+","+other))) as z:
            self.assertEqual(set(z.namelist()),{"春日.txt","秋日.txt"})
        for kind in ("meta","full"):
            path = dest.dir/(kind+".zip")
            path.write_bytes(fetch(kind))
            with ZipFile(path) as z:
                doc = json.loads(z.read("library.json"))
                self.assertEqual(len(doc["books"]),1)
                self.assertEqual(doc["books"][0]["work_id"],uid)
                self.assertIn(doc["books"][0]["book_path"],z.namelist())
                self.assertEqual(list(json.loads(z.read("progress.json"))["items"]),["lib:"+key])
                self.assertEqual(any(n.endswith(".wav") for n in z.namelist()),kind=="full")
            self.assertEqual(dest.import_zip(path)["books_added"], int(kind=="meta"))
            self.assertEqual(dest.import_zip(path)["books_skipped"],1)
            self.assertEqual(dest.get_book_raw(key)["work_id"],uid)
        self.assertEqual(dest.narration.path(asset).read_bytes(),sample())
        self.assertEqual((dest.resolve_audio(dest.get_book_raw(key))/"c0000-001.wav").read_bytes(), sample())
        self.assertEqual(len(dest.state()["books"]),1)
        self.assertIn("春雨来了。",dest.edition(key)["chapters"][0]["text"])

    def test_block_prevents_model(self):
        url = "/api/library/local-speech"
        self.assertFalse(self.get(url).json()["running"])
        with patch("reader_app.worker.subprocess.Popen") as spawn:
            self.assertTrue(self.post(url,{"action":"block"}).json()["blocked"])
            self.assertEqual(self.post(url,{"action":"start"}).status_code,409)
            spawn.assert_not_called()
            self.assertFalse(self.post(url,{"action":"allow"}).json()["blocked"])

    def test_similarity(self):
        shelf = self.admin_server.library
        original = "第一章 序\n　　" + "".join(f"第{i}句话。" for i in range(100))
        key = shelf.publish("x","春",original,"原版")["id"]
        new = shelf.publish("y","春2",original.replace("第5句话。","新句子。"),"原版")["id"]
        candidate = similar(shelf,shelf.get_book_raw(new))
        self.assertEqual(candidate["id"],key)
        self.assertAlmostEqual(candidate["score"],.99)
        from reader_app.server import ApiError
        # Similarity is only a prompt, not permission to merge distinct SQL bodies.
        with self.assertRaises(ApiError):shelf.link_version(new,key)

    def test_version_titles_and_sentence_offset(self):
        shelf = self.admin_server.library
        ids = [shelf.publish("one", "季节"+title, "第一章 "+title+"\n"+body, "原版")["id"]
               for title,body in (("春天","春天"),("春日","春日来了。"))]
        dest = Shelf(Path(self.tempdir.name)/"dest")
        for kind in ("meta", "txt"):
            path = dest.dir/(kind+".zip")
            path.write_bytes(self.get("/api/library/export?kind="+kind).content)
            self.assertEqual(dest.import_zip(path)["books_added"], 2 if kind=="meta" else 0)
            self.assertEqual(dest.import_zip(path)["books_skipped"], 2)
        for key, title in zip(ids, ("春天", "春日")):
            self.assertEqual(dest.edition(key)["chapters"][0]["title"], "第一章 "+title)
        key = ids[0]
        shelf.edit(key,dict(chapter=0, position=0, revision=shelf.edition(key)["revision"],
                            old="春天", text="夏天"))
        from reader_app.bookid import parse_book, chapter_sentences
        parsed=parse_book(self.get("/api/library/export?kind=txt&ids="+key).content.decode())
        self.assertEqual(parsed["chapters"][0]["title"],"第一章 春天")
        self.assertEqual(chapter_sentences(parsed["chapters"][0]),["夏天"])

    def test_external_files_retained(self):
        shelf = self.admin_server.library
        root = Path(self.tempdir.name)
        source = root/"outside.txt"
        audio = root/"external.readaloud"
        audio.mkdir()
        source.write_text("第一章 春\n春天来了。")
        key = shelf.add_book(dict(book_path=str(source), audio_dir=str(audio), name="春"))["book"]["id"]
        from reader_app.server import ApiError
        with self.assertRaises(ApiError):shelf.delete_book(key)
        self.assertTrue(source.is_file())
        self.assertTrue(audio.is_dir())

    def test_sync_prioritizes_edition_over_name(self):
        shelf = self.admin_server.library
        local = {"name":"春","work_id":"same","content":{"book_md5":"new"}}
        old = {"name":"春","work_id":"same","md5":"old","book_id":"old"}
        new = {"name":"春日","work_id":"same","md5":"new","book_id":"new"}
        self.assertEqual(shelf._match_remote_book(local,[old,new])[0], new)
        self.assertIsNone(shelf._match_remote_book(local,[old])[0])
        self.assertEqual(shelf._match_remote_book(local,[old],"old")[0], old)

    def test_rename_heading_keeps_body_and_work(self):
        shelf = self.admin_server.library
        text = "第一卷 春\n第一章 春\n　　春风来了。\n第二章 春\n　　春雨来了。"
        key = shelf.publish("src", "四季", text, "原版")["id"]
        before = shelf.get_book_raw(key)
        url = "/api/library/books/" + key + "/heading"
        for kind, old, new in [("chapter", "第二章 春", "第二章 雨"), ("volume","第一卷 春","第一卷 花")]:
            data = dict(kind=kind, chapter=1, revision=shelf.edition(key)["revision"], old=old, text=new)
            self.assertEqual(self.post(url,dict(data,text="错误\n换行")).status_code,400)
            response = self.post(url,data)
            self.assertTrue(response.ok,response.text)
            self.assertEqual(self.post(url,data).status_code,409)
            text = text.replace(old,new)
        from reader_app.bookid import parse_book,chapter_sentences
        expected=parse_book(text)
        actual=parse_book(self.get("/api/library/export?kind=txt&ids="+key).content.decode())
        self.assertEqual(actual["volumes"],expected["volumes"])
        self.assertEqual([c["title"] for c in actual["chapters"]],[c["title"] for c in expected["chapters"]])
        self.assertEqual([chapter_sentences(c) for c in actual["chapters"]],
                         [chapter_sentences(c) for c in expected["chapters"]])
        self.assertEqual(before["work_id"],shelf.get_book_raw(key)["work_id"])
        self.assertEqual(before["content"]["book_md5"],shelf._load_content(shelf.get_book_raw(key))["summary"]["book_md5"])
        self.assertEqual(shelf.edition(key)["changes"],[])

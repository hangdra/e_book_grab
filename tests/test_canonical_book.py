from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch
import base64

from ebook_crawler.config import Settings
from ebook_crawler.service import LibraryService
from ebook_crawler.errors import ApiError
from reader_app.bookid import book_id_for, parse_book


class CanonicalBookTests(TestCase):
    def setUp(self):
        self.root=Path(self.enterContext(TemporaryDirectory()))
        self.service=LibraryService(Settings(data_dir=self.root,web_dir=self.root),start_workers=False)
        self.service.auto_translate_on_complete=False
        self.addCleanup(self.service.shutdown)

    def test_audio_update_guard_uses_current_header(self):
        import json
        from reader_app import audio_updates as u
        from reader_app.shelf import Shelf

        svc=self.service
        snap=svc.canonical_import("第一章 山中\n    甲说。乙答。","测试")
        key=snap["work_id"]
        shelf=Shelf(self.root/"reader",canonical_service=svc)
        folder=shelf.resolve_audio(shelf.get_book_raw(key))
        folder.mkdir(parents=True,exist_ok=True)
        index=dict(book_id="test",variant_id="v",book_md5=snap["book_md5"],chapters=[])
        (folder/"index.json").write_bytes(json.dumps(index).encode())
        args=dict(service_id="fixture",voice_key=u.tr.owner_for(folder))
        with patch.object(shelf,"_service_raw",return_value=dict(url="http://127.0.0.1:32101")), \
             patch.object(u.srv,"_pool_backend",return_value=(None,)), \
             patch.object(svc,"canonical_snapshot",side_effect=AssertionError("unexpected full book parse")):
            review=u.Review(shelf,key,args)
            self.assertEqual(review.current,snap["book_md5"])
            with shelf.lock:review.guard()
        svc.canonical_commit(key,snap["revision"],snap["text"].replace("乙答","乙说"))
        with shelf.lock,self.assertRaises(u.srv.ApiError):
            review.guard()

    def test_reader_content_checks_revision_before_loading_body(self):
        from reader_app.shelf import Shelf

        svc=self.service
        snap=svc.canonical_import("第一章 风起\n    甲说。乙答。","测试",source="reader")
        shelf=Shelf(self.root/"reader",canonical_service=svc)
        book=shelf.get_book_raw(snap["work_id"])
        with patch.object(svc,"canonical_snapshot",wraps=svc.canonical_snapshot) as load:
            from reader_app import bookid
            with patch.object(bookid,"parse_book_identity",wraps=bookid.parse_book_identity) as parse:
                original=shelf._load_content(book,refresh=True)
                self.assertEqual(parse.call_count,1)
            self.assertEqual(original["chapters"],bookid.parse_book_identity(original["text"])["chapters"])
            self.assertIs(shelf._load_content(book),original)
            self.assertEqual(load.call_count,1)
            changed=svc.canonical_commit(snap["work_id"],snap["revision"],snap["text"].replace("乙答","乙说"))
            self.assertEqual(shelf._load_content(book)["text"],changed["text"])
            self.assertEqual(load.call_count,2)
            with patch("reader_app.shelf.CONTENT_CACHE_SOURCE_BYTES",1):
                self.assertEqual(shelf._load_content(book,refresh=True)["text"],changed["text"])
                self.assertNotIn(book["id"],shelf._content_cache)

    def test_same_text_from_all_channels_and_edit(self):
        svc=self.service
        text="第一章 风起\n    甲说。乙答。\n\n第二章 雨落\n    丙问。丁答。\n"
        first=svc.canonical_import(text,"测试",source="sync",alias="remote:a:book")
        for source in ["reader","batch","migration"]:
            same=svc.canonical_import(first["text"],"另一个显示名",source=source,alias=source+":old")
            self.assertEqual(same["work_id"],first["work_id"])
            self.assertEqual(same["book_id"],first["book_id"])
            self.assertTrue(same["reused"])
        self.assertEqual(len(svc.db.list_books()),1)
        stable=first["work_id"]
        edited=svc.canonical_commit("reader:old",first["revision"],first["text"].replace("乙答。","乙说。"))
        self.assertEqual(edited["work_id"],stable)
        self.assertNotEqual(first["book_md5"],edited["book_md5"])
        self.assertNotEqual(first["book_id"],edited["book_id"])
        self.assertEqual(svc.canonical_snapshot("remote:a:book")["revision"],edited["revision"])
        self.assertEqual(svc.canonical_snapshot(edited["book_id"])["work_id"],stable)
        with self.assertRaises(ApiError):
            svc.canonical_commit(stable,first["revision"],first["text"])
        with self.assertRaises(ApiError):
            svc.replace_chapter(stable,1,content="过期修改",expected_revision=first["revision"])
        req=dict(book_ids=[stable],pattern="甲说。",replacement="甲问。")
        row=svc.text_tools("find",req)["results"][0]
        svc.text_tools("replace",dict(req,confirm=True,revision=row["revision"]))
        final=svc.canonical_snapshot(stable)
        self.assertNotEqual(final["book_md5"],edited["book_md5"])
        self.assertEqual(final["book_id"],book_id_for("",parse_book(final["text"])["chapters"]))
        self.assertEqual(len(svc.canonical_list()),1)
        with patch("ebook_crawler.canonical._identity",side_effect=AssertionError("cached list should not hash")):
            self.assertEqual(svc.canonical_list()[0]["book_md5"],final["book_md5"])

    def test_workbench_import_and_legacy_conflict(self):
        svc=self.service
        text="第一章 风起\n    甲说。乙答。"
        arg=base64.b64encode(text.encode()).decode()
        a=svc.import_txt_book("a.txt",arg)
        b=svc.import_txt_book("b.txt",arg)
        self.assertEqual(a["book"]["id"],b["book"]["id"])
        one=svc.canonical_snapshot(a["book"]["id"])
        with self.assertRaises(ApiError):
            svc.canonical_import(one["text"].replace("风起","雨落"),"测试",source="migration")
        # A verified remote alias must not overwrite an independently changed book.
        svc.canonical_bind_alias("remote:x",one["work_id"],"sync")
        with self.assertRaises(ApiError):
            svc.canonical_import(one["text"].replace("乙答。","其他。"),"测试",source="sync",alias="remote:x")

    def test_preserve_stable_chapter_rows_and_headings(self):
        svc=self.service
        text="第一卷 旧卷\n第一章 旧名\n    甲说。乙答。\n\n第二章 雨落\n    丙问。丁答。\n"
        first=svc.canonical_import(text,"测试",source="sync")
        old_rows=svc.db.get_all_chapters(first["work_id"])
        changed=svc.canonical_commit(first["work_id"],first["revision"],first["text"].replace("旧卷","新卷").replace("旧名","新名"))
        self.assertEqual(first["book_id"],changed["book_id"])
        self.assertNotEqual(first["revision"],changed["revision"])
        self.assertIn("新名",changed["text"])
        self.assertIn("新卷",changed["text"])
        self.assertEqual([r["id"] for r in old_rows],[r["id"] for r in svc.db.get_all_chapters(first["work_id"])])


    def test_rule_version_changes_public_id_not_geometry(self):
        from synthesis.src.novel_tts.services import identity,book_import
        from reader_app import bookid
        text="第一章 风起\n    甲说。乙答。"
        chapters=bookid.parse_book(text)["chapters"]
        digest=bookid.book_md5_for("",chapters)
        current=bookid.book_id_for("",chapters)
        self.assertEqual(digest,book_import.book_md5_for("",chapters))
        self.assertEqual(current,book_import.book_id_for("",chapters))
        self.assertNotEqual(current,"bk_"+digest)
        self.assertNotEqual(current,identity.book_id_from_md5(digest,splitter_version=bookid.SPLITTER_VERSION+1))
        self.assertNotEqual(current,identity.book_id_from_md5(digest,max_segment_chars=161))
        self.assertEqual(bookid.parse_book_identity(text)["summary"]["book_md5"],digest)

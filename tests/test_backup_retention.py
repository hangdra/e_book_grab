import concurrent.futures
import json
from pathlib import Path
from contextlib import closing
import sqlite3
from tempfile import TemporaryDirectory
import threading
import unittest
from unittest.mock import patch

from ebook_crawler.backup_retention import snapshot_directory, write_manifest
from ebook_crawler.chapter_cleaner import run_chapter_cleaning
from ebook_crawler.errors import ApiError
from tests import test_text_tools, test_chapter_cleaner


class ServiceBackupRetentionTests(test_text_tools.TextToolsTests):
    def test_latest_replace_snapshot_and_failure(self):
        def apply(book, old, new):
            req = dict(book_ids=[book], pattern=old, replacement=new)
            hit = self.service.text_tools("find", req)["results"][0]
            result = self.service.text_tools("replace", dict(req, confirm=True, revision=hit["revision"]))["results"][0]
            return self.root / result["backup_dir"]
        first = apply(self.ids[0], "『色』", "色")
        # A manifest-write failure cannot remove the previous backup.
        with patch("ebook_crawler.service.write_manifest", side_effect=OSError("test failure")):
            with self.assertRaises(ApiError):
                apply(self.ids[1], "『色』", "色")
        self.assertTrue((first / "manifest.json").is_file())
        self.assertIn("『色』", self.service.download_info(self.ids[1], "original")[0])
        second = apply(self.ids[1], "『色』", "色")
        self.assertFalse(first.exists())
        self.assertTrue((second / "manifest.json").is_file())
        # A failed incomplete directory is left untouched.
        self.assertEqual(len([p for p in second.parent.iterdir() if p.is_dir()]), 2)
        with closing(sqlite3.connect(second / "library.sqlite3")) as db:
            self.assertEqual(db.execute("PRAGMA quick_check").fetchone()[0], "ok")


class CLIRetentionTests(test_chapter_cleaner._BookFixture):
    def test_cli_latest_only(self):
        self.add_book("a"*32, "测试", [(1,"第一章 测试","第一章 测试\n\n正文。")])
        first = run_chapter_cleaning(self.data_dir).backup_dir
        self.assertTrue(first.is_dir())
        self.db.save_chapter_cleaning_results("a"*32, [(1,"第一章 测试\n\n新正文。",10)])
        second = run_chapter_cleaning(self.data_dir).backup_dir
        self.assertFalse(first.exists())
        self.assertTrue(second.is_dir())
        with closing(sqlite3.connect(second / "library.sqlite3")) as db:
            self.assertEqual(db.execute("PRAGMA quick_check").fetchone()[0],"ok")


class RetentionSafetyTests(unittest.TestCase):
    def test_concurrent_and_unlisted_files(self):
        with TemporaryDirectory() as root:
            root = Path(root).resolve()
            base = root / "backups" / "preprocess"
            def snapshot():
                with snapshot_directory(base) as path:
                    with closing(sqlite3.connect(path / "library.sqlite3")) as db:
                        db.execute("CREATE TABLE t(a)")
                        db.commit()
                    write_manifest(path, {"created_at":"2026-01-01T00:00:00","source_data_dir":str(root),"books":[],"files":[]})
                return path
            unusual = snapshot()
            (unusual / "manual-note.txt").write_text("keep",encoding="utf8")
            sibling = root/"backups"/"unrelated"
            sibling.mkdir()
            outside = sibling/"data.txt"
            outside.write_text("keep",encoding="utf8")
            with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
                paths = list(pool.map(lambda _:snapshot(), range(2)))
            self.assertEqual(sum(p.exists() for p in paths), 1)
            self.assertEqual((unusual/"manual-note.txt").read_text(),"keep")
            self.assertEqual(outside.read_text(),"keep")

import tempfile
import unittest
import json
from pathlib import Path
from unittest.mock import patch
from ebook_crawler.config import Settings
from ebook_crawler.service import LibraryService
from reader_app.shelf import Shelf
from scripts.reader_storage_audit import audit,execute_temp_plan


class ReaderStorageAuditTest(unittest.TestCase):
    def test_proven_migration_and_unknown_references(self):
        with tempfile.TemporaryDirectory(prefix="reader-audit-") as tmp:
            root=Path(tmp)
            service=LibraryService(Settings(data_dir=root,web_dir=root),start_workers=False)
            try:
                legacy=Shelf(root/"reader")
                text="第一章 开始\n    测试甲。测试乙。\n"
                source=legacy.books_dir/"edition-0123456789abcdef0123456789abcdef.txt"
                source.write_text(text,encoding="utf8")
                legacy_id=legacy.add_book({"name":"测试","book_path":str(source)})["book"]["id"]
                legacy.merge_bookmarks(dict(book_id=legacy_id,bookmarks=[dict(id="m",chapter=0,sentence=1,text="测试乙。")]))
                shelf=Shelf(root/"reader",canonical_service=service)
                shelf.ensure_canonical_views()
                state=shelf.state()
                self.assertEqual(len(state["books"]),1)
                current=state["books"][0]
                self.assertNotEqual(current["id"],legacy_id)
                self.assertEqual(shelf.list_bookmarks("lib:"+current["id"])["bookmarks"][0]["id"],"m")
                # Unknown task references must block a generated-looking orphan.
                unknown=legacy.books_dir/"edition-fedcba9876543210fedcba9876543210.txt"
                unknown.write_text("别的内容。",encoding="utf8")
                user=legacy.books_dir/"manual-token.txt";user.write_text("用户原文件。",encoding="utf8")
                (root/"active-job.json").write_text(json.dumps({"source_path":str(unknown)}),encoding="utf8")
                first=audit(root)
                unknown_row=next(x for x in first["files"] if x["path"]==str(unknown))
                self.assertFalse(unknown_row["eligible"])
                self.assertTrue(unknown_row["references"])
                # Deliberately erase only a fixture's generated metadata backup
                # in the isolated test temp tree, to observe verified cleanup.
                bak=legacy.books_file.with_suffix(".json.bak")
                if bak.exists():bak.unlink()
                plan=audit(root)
                proven=next(x for x in plan["files"] if x["path"]==str(source))
                self.assertTrue(proven["verified_migration"],plan)
                self.assertTrue(proven["eligible"],plan)
                self.assertFalse(next(x for x in plan["files"] if x["path"]==str(user))["eligible"])
                removed=execute_temp_plan(plan)
                self.assertIn(str(source),removed["files"])
                self.assertIn(legacy_id,removed["legacy_editions"])
                self.assertFalse(source.exists())
                self.assertTrue(unknown.exists())
                self.assertTrue(user.exists())
                self.assertEqual(shelf.get_book_raw(legacy_id)["id"],current["id"])
                self.assertIn("测试乙。",shelf.book_bytes(shelf.get_book_raw(current["id"])).decode("utf8"))
            finally:service.shutdown()


if __name__=="__main__":
    unittest.main()

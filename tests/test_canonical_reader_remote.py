import tempfile
import threading
import unittest
from pathlib import Path
from ebook_crawler.config import Settings
from ebook_crawler.service import LibraryService
from ebook_crawler.server import AdminServer,AdminHandler
from reader_app.shelf import Shelf


class CanonicalReaderRemoteTests(unittest.TestCase):
    def test_ebook_only_sync_without_worker(self):
        with tempfile.TemporaryDirectory(prefix="canonical-reader-remote-") as tmp:
            root=Path(tmp)
            remote=LibraryService(Settings(data_dir=root/"remote",web_dir=root),start_workers=False)
            local=LibraryService(Settings(data_dir=root/"local",web_dir=root),start_workers=False)
            server=AdminServer(("127.0.0.1",0),AdminHandler,remote,root/"remote")
            thread=threading.Thread(target=server.serve_forever,daemon=True)
            thread.start()
            try:
                snap=remote.canonical_import("第一章 春\n    春风到了。测试句。\n","远程书",source="migration")
                shelf=Shelf(root/"local"/"reader",canonical_service=local)
                service=shelf.add_service({"name":"远程","url":f"http://127.0.0.1:{server.server_address[1]}"})["service"]
                result=shelf.download_all_from_service(service["id"],snap["book_id"])
                self.assertIsNone(result["job"],result)
                self.assertEqual(result["voices"],[])
                book=result["book"]
                actual=local.canonical_snapshot(book["id"])
                self.assertEqual(actual["book_md5"],snap["book_md5"])
                self.assertEqual(actual["book_id"],snap["book_id"])
                self.assertEqual(len(local.canonical_list()),1)
                self.assertEqual(list(shelf.books_dir.glob("*.txt")),[])
                again=shelf.download_all_from_service(service["id"],snap["book_id"])
                self.assertTrue(again["reused"])
                self.assertEqual(again["book"]["id"],book["id"])
                self.assertEqual(len(local.canonical_list()),1)
            finally:
                server.shutdown();server.server_close();thread.join(timeout=2)
                remote.shutdown();local.shutdown()

if __name__=="__main__":unittest.main()

import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from reader_app.server import ApiError
from reader_app.shelf import Shelf


class BookmarkStoreTests(unittest.TestCase):
    def test_unreadable_never_overwritten(self):
        with TemporaryDirectory() as root:
            shelf = Shelf(Path(root))
            mark = {"id":"a", "chapter":0, "sentence":0, "text":"test"}
            key = "lib:test"
            shelf.merge_bookmarks(dict(key=key, bookmarks=[mark]))
            saved = shelf.bookmarks_file.read_bytes()
            for broken in (b"{", b"null", b'{"items":[]}', b"\xff"):
                shelf.bookmarks_file.write_bytes(broken)
                for operation in (lambda: shelf.list_bookmarks(key),
                                  lambda: shelf.merge_bookmarks(dict(key=key, bookmarks=[mark])),
                                  lambda: shelf.delete_bookmark(key,"a")):
                    with self.assertRaises(ApiError) as failure:
                        operation()
                    self.assertEqual(failure.exception.status,503)
                    self.assertEqual(shelf.bookmarks_file.read_bytes(),broken)
            shelf.bookmarks_file.write_bytes(saved)
            self.assertEqual(shelf.list_bookmarks(key)["bookmarks"][0]["id"],"a")

    def test_more_than_3000_books_are_not_evicted(self):
        with TemporaryDirectory() as root:
            shelf = Shelf(Path(root))
            items = {f"lib:{i}":[] for i in range(3000)}
            items["lib:0"] = [{"id":"saved","chapter":0, "sentence":0, "text":"test"}]
            shelf.bookmarks_file.write_text(json.dumps({"version":1,"items":items}),encoding="utf-8")
            shelf.merge_bookmarks(dict(key="lib:new", bookmarks=[{"id":"new","text":"test"}]))
            self.assertEqual(shelf.list_bookmarks("lib:0")["bookmarks"][0]["id"],"saved")
            self.assertEqual(len(shelf.list_bookmarks()["items"]),3001)

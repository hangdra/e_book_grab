import base64
import json
import threading
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.request import Request, urlopen
from urllib.error import HTTPError

from ebook_crawler.config import Settings
from ebook_crawler.database import Database
from ebook_crawler.server import create_server
from ebook_crawler.service import LibraryService


class ReplacementHistoryTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        web = Path(__file__).resolve().parents[1] / "web"
        self.service = LibraryService(Settings(data_dir=self.root, web_dir=web), start_workers=False)
        self.service.auto_translate_on_complete = False
        self.addCleanup(self.service.shutdown)
        server = create_server(self.service, host="127.0.0.1", port=0, web_dir=web)
        self.addCleanup(server.server_close)
        t = threading.Thread(target=server.serve_forever, daemon=True)
        t.start()
        self.addCleanup(t.join)
        self.addCleanup(server.shutdown)
        self.base = "http://127.0.0.1:" + str(server.server_port)
        self.ids = []
        for title in ["甲书", "乙书"]:
            txt = ("第一章 山\n原文『甲』和值。"+title).encode()
            self.ids.append(self.service.import_txt_book(title+".txt", base64.b64encode(txt).decode())["book"]["id"])

    def post(self, name, data):
        req = Request(self.base+"/api/text/"+name, json.dumps(data).encode(), {"Content-Type":"application/json"})
        with urlopen(req, timeout=10) as res:
            return json.load(res)

    def test_confirmed_history_only_round_trip(self):
        history = lambda: self.post("replacement-history/list", {})["items"]
        def use(rule, book, apply):
            data = dict(rule, book_ids=[book])
            found = self.post("find", data)["results"][0]
            if apply:
                self.post("replace", dict(data, revision=found["revision"], confirm=True))
        a = dict(mode="regex", pattern="『(甲)』", replacement=r"\1")
        b = dict(mode="literal", pattern="值", replacement="")
        use(a, self.ids[0], False)
        self.assertEqual(history(), [])
        with self.assertRaises(HTTPError):
            self.post("replace", dict(a, book_ids=self.ids[:1], confirm=True, revision="stale"))
        self.assertEqual(history(), [])
        use(a, self.ids[0], True)
        rid = history()[0]["id"]
        self.post("replacement-history/note",dict(id=rid,note="<说明>"))
        use(b, self.ids[0], True)
        self.assertEqual([x["mode"] for x in history()], ["literal","regex"])
        use(a, self.ids[1], True)
        self.assertEqual([(x["id"], x["note"]) for x in history()][:1], [(rid,"<说明>")])
        self.assertEqual(len(history()),2)
        use(b, self.ids[0], True)
        rows = Database(self.service.db.path).replacement_history_page()["items"]
        self.assertEqual(rows,history())
        self.assertEqual([x["replacement"] for x in rows],[r"\1",""])
        with self.assertRaises(HTTPError):
            self.post("replacement-history/note",dict(id=rid,note="x"*1001))

    def test_pages(self):
        db = self.service.db
        with db._connection() as conn:
            conn.executemany("INSERT INTO replacement_history(mode,pattern,replacement,last_used,use_seq) VALUES ('literal',?,'','date',?)",
                             [(str(i),i) for i in range(1,57)])
        first = self.post("replacement-history/list", {})
        second = self.post("replacement-history/list", {"before":first["next"]})
        self.assertEqual([x["use_seq"] for x in first["items"]+second["items"]], list(range(56,0,-1)))
        self.assertIsNone(second["next"])

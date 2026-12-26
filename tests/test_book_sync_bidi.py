"""Two live gateways on ephemeral loopback ports / temporary SQLite databases. No production transfers."""
import json
from pathlib import Path
import subprocess
import time
import unittest
from unittest.mock import patch

from ebook_crawler import book_sync
from tests.test_service import ApiTestBase
from tests.test_batch_progress_layout import CDP
from tests.manage_cdp import chromium, connect
BROWSER=chromium()


class BidirectionalBookSync(ApiTestBase):
    def setUp(self):
        super().setUp()
        self.peer = ApiTestBase()
        self.peer.setUp()
        self.addCleanup(self.peer.tearDown)

    @staticmethod
    def add(node, title, text):
        return node.service.canonical_import("第一章 开篇\n    " + text, title, source="sync")

    def connect(self):
        r = self.post("/api/sync/connect", dict(address=self.peer.base_url, bidirectional=True))
        self.assertTrue(r.ok, r.text)
        return r.json()

    def test_content_identity_both_directions_and_repeat(self):
        # The shared text has different display names, SQL work IDs and shelf origins.
        common = self.add(self, "本地书名", "双方共同内容。")
        peer_common = self.add(self.peer, "不同书名", "双方共同内容。")
        self.peer.admin_server.library.link_canonical(peer_common["work_id"])
        self.assertNotEqual(common["work_id"], peer_common["work_id"])
        text = "。".join(str(i)+"这是一句独立的测试正文" for i in range(1400))+"。"
        incoming = self.add(self.peer, "同名", text)
        outgoing = self.add(self, "同名", "不同的本地作品。")
        c = self.connect()
        for listing, missing in ((c["books"], outgoing), (c["remote_books"], incoming)):
            self.assertEqual([(b["book_md5"], b["owned"]) for b in listing],
                             [(missing["book_md5"], False),(common["book_md5"], True)])
        for action,b in (("send", c["books"][0]), ("pull", c["remote_books"][0])):
            payload = dict(token=c["token"], kind=b["kind"], id=b["id"], book_md5=b["book_md5"])
            r = self.post("/api/sync/" + action, payload)
            self.assertTrue(r.ok, r.text); self.assertTrue(r.json()["created"])
            with patch.object(book_sync, "snapshot_packet", side_effect=AssertionError("unexpected body transfer")):
                r = self.post("/api/sync/"+action, payload)
                self.assertTrue(r.ok, r.text); self.assertFalse(r.json()["created"])
        refreshed=self.post("/api/sync/refresh",dict(token=c["token"])).json()
        for listing in (refreshed["books"], refreshed["remote_books"]):
            self.assertEqual(len(listing), 3); self.assertTrue(all(b["owned"] for b in listing))
        self.assertEqual(self.service.canonical_snapshot(incoming["book_id"])["text"], incoming["text"])
        self.assertEqual(self.peer.service.canonical_snapshot(outgoing["book_id"])["text"], outgoing["text"])

    def test_stale_revision_instance_wrong_body_and_session(self):
        source=self.add(self.peer,"远端书","第一次的真实正文。")
        c=self.connect(); b=c["remote_books"][0]
        args=dict(token=c["token"],kind=b["kind"],id=b["id"],book_md5=b["book_md5"])
        with patch.object(book_sync,"snapshot_packet",return_value=dict(kind=b["kind"],title="异常消息",
                book_md5=b["book_md5"],text="与已勾选的不符。",id_version=2,book_id=b["book_id"],
                splitter_signature=source["splitter_signature"])):
            r=self.post("/api/sync/pull",args)
            self.assertEqual(r.status_code,409,r.text)
        self.assertEqual(self.service.canonical_list(),[])
        self.peer.service.canonical_commit(source["work_id"],source["revision"],source["text"].replace("第一次","第二次"))
        self.assertFalse(self.post("/api/sync/pull",args).ok)
        self.assertFalse(self.post("/api/sync/pull",dict(args,token="stale")).ok)
        self.peer.admin_server.sync_id="8"*32
        self.assertFalse(self.post("/api/sync/refresh",dict(token=c["token"])).ok)
        self.assertEqual(self.service.canonical_list(),[])

    def test_no_edition_or_audio_data_accepted_as_ownership(self):
        rows=[dict(blocked="",book_md5=None,book_id="bk_"+"a"*32,asset_md5="a"*32),
              dict(blocked="章节未齐",book_md5="a"*32)]
        src=[dict(blocked="",book_md5="a"*32)]
        self.assertFalse(book_sync.compare(src,rows)[0]["owned"])
        self.assertTrue(book_sync.compare(src,src)[0]["owned"])

    def test_old_peer_new_ui_requires_comparison_legacy_client_can_still_push(self):
        src=self.add(self,"本地书","旧版兼容测试正文。")
        original=book_sync.remote
        def previous(base,op,payload):
            r=original(base,op,payload)
            if op=="hello":r.pop("features",None)
            return r
        with patch.object(book_sync,"remote",side_effect=previous):
            r=self.post("/api/sync/connect",dict(address=self.peer.base_url,bidirectional=True))
            self.assertEqual(r.status_code,409); self.assertIn("目标版本",r.text)
            c=self.post("/api/sync/connect",dict(address=self.peer.base_url)).json()
            self.assertNotIn("remote_books",c)
            b=c["books"][0]
            self.assertTrue(self.post("/api/sync/send",dict(token=c["token"],kind=b["kind"],id=b["id"])).json()["created"])
            self.assertEqual(self.peer.service.canonical_snapshot(src["book_id"])["book_md5"],src["book_md5"])

    @unittest.skipUnless(BROWSER, "Chromium not installed")
    def test_real_sync_page_upload_and_download(self):
        self.add(self,"甲方独有","这里仅有第一本。")
        self.add(self.peer,"乙方独有","这里仅有第二本。")
        for side in (self,self.peer):
            self.add(side,"共同书","双端都已保存。")
        profile=Path(self.tempdir.name)/"sync-browser"
        proc=subprocess.Popen([BROWSER,"--headless=new","--no-first-run","--disable-gpu","--disable-extensions",
            "--disable-background-networking","--no-proxy-server","--no-default-browser-check",
            "--user-data-dir="+str(profile),"--remote-debugging-port=0","about:blank"],
            stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
        try:
            marker=profile/"DevToolsActivePort"; until=time.monotonic()+15
            while not marker.exists() and time.monotonic()<until:time.sleep(.05)
            port=marker.read_text().splitlines()[0]
            tabs=self.session.get("http://127.0.0.1:"+port+"/json/list",timeout=3).json()
            target=next(t for t in tabs if t["type"]=="page")
            with connect(target["webSocketDebuggerUrl"],proxy=None) as ws:
                c=CDP(ws); c.call("Page.enable"); c.call("Runtime.enable")
                c.call("Page.navigate",url=self.base_url+"/static/sync.html")
                c.until("document.querySelector('#handshake') && typeof document.querySelector('#connect').onsubmit==='function'")
                # Typed address survives a new visit; old history is a fallback, not an automatic connection.
                c.js("localStorage.setItem('syncTargets',JSON.stringify(['http://user:secret@10.0.0.1:8111','10.0.1.8:8111'])); localStorage.removeItem('syncLastTarget')")
                c.call("Page.reload")
                c.until("document.querySelector('#address')?.value==='10.0.1.8:8111'")
                self.assertTrue(c.js("document.querySelector('#books').hidden && !localStorage.getItem('syncTargets').includes('secret')"))
                c.js("document.querySelector('#address').value='192.168.7.2:8111'; document.querySelector('#address').dispatchEvent(new Event('input'))")
                c.js("document.querySelector('#address').value='http://user:password@192.168.7.3:8111/?token=secret'; document.querySelector('#address').dispatchEvent(new Event('input')); document.querySelector('#address').dispatchEvent(new Event('change'))")
                self.assertEqual(c.js("localStorage.getItem('syncLastTarget')"),"192.168.7.2:8111")
                c.call("Page.reload")
                c.until("document.querySelector('#address')?.value==='192.168.7.2:8111'")
                self.assertTrue(c.js("document.querySelector('#books').hidden && performance.getEntriesByType('resource').every(e=>!e.name.includes('/api/sync/connect'))"))
                c.js("document.querySelector('#address').value="+json.dumps(self.peer.base_url)+"; document.querySelector('#handshake').click()")
                c.until("!document.querySelector('#books').hidden")
                self.assertEqual(c.js("localStorage.getItem('syncLastTarget')"),self.peer.base_url)
                for op,label in (("send","远端已经拥有"),("pull","本地已经拥有")):
                    area="#"+op+"-panel"
                    code="s=>document.querySelector("+json.dumps(area)+"+' '+s)"
                    c.js("window.q="+code)
                    self.assertEqual(c.js("q('.entries label:last-child strong').textContent"),label)
                    self.assertTrue(c.js("q('.entries label.owned input').disabled"))
                    self.assertFalse(c.js("q('.entries label:first-child input').disabled"))
                    c.js("window.confirm=()=>true; q('.all').click();q('.transfer').click()")
                    c.until("q('.summary').textContent.includes('新增 1') && !document.querySelector('#handshake').disabled")
                for op in ('send','pull'):
                    self.assertEqual(c.js("document.querySelectorAll('#"+op+"-panel .entries label.owned').length"),3)
                # Simulate the previous books-1 hello from a still-running old
                # instance. It cannot return an instance-bound catalog/export.
                original=book_sync.remote; legacy_ops=[]
                def old_target(base, op, payload):
                    legacy_ops.append(op)
                    if op != "hello":
                        raise AssertionError("unexpected legacy fallback " + op)
                    response=original(base, op, payload)
                    response.pop("features", None)
                    return response
                with patch.object(book_sync, "remote", side_effect=old_target):
                    c.js("document.querySelector('#handshake').click()")
                    c.until("document.querySelector('#status').textContent.includes('请先更新并重启目标服务') && !document.querySelector('#handshake').disabled")
                    self.assertTrue(c.js("document.querySelector('#books').hidden && document.querySelector('#send').disabled && document.querySelector('#pull').disabled"))
                    self.assertEqual(legacy_ops, ["hello"])
                self.assertFalse(c.errors,c.errors)
        finally:
            proc.terminate();proc.wait(10)

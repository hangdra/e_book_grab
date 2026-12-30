"""Real Chromium regression of the global space card and explicit orphan cleanup.

All API data fictional; random loopback port and fresh system-temp browser profile.
Never contacts the production :8111 or accesses any real book data.
"""
from datetime import datetime, timedelta, timezone
from pathlib import Path
import copy
import json
import os
import socket
import subprocess
import tempfile
import threading
import time
import unittest
import urllib.request
from unittest.mock import patch

from fastapi import FastAPI, Request, HTTPException
from fastapi.responses import FileResponse
from tests.test_batch_progress_layout import CDP, BROWSER
from websockets.sync.client import connect
import uvicorn

ROOT=Path(__file__).resolve().parents[1]
SPACE="/api/v1/reader/corpus/space"
ORPHANS="/api/v1/reader/corpus/orphans"
MIB=1024**2


def stats(total=256, orphan=80, safe=48):
    def group(assets,packs,bytes_):
        return dict(assets=assets,packs=packs,bytes=bytes_)
    return dict(total=group(total*10,total,total*MIB),
                unindexed=group(orphan*10,orphan,orphan*MIB),
                deletable=group(safe*10,safe,safe*MIB),
                protected=group((orphan-safe)*10,orphan-safe,(orphan-safe)*MIB),
                db_file_bytes=450*MIB,wal_file_bytes=12*MIB)


def book(i):
    return dict(book_id=f"fixture-{i}",name=f"测试书 {i}",total=8,voice_count=1,
                stats_known=True,generating=False,deletion_busy=False,
                chunks_done=6,bytes=25_000,duration_ms=35000)


@unittest.skipUnless(BROWSER,"Chromium not installed")
class CorpusSpaceUITest(unittest.TestCase):
    def test_real_browser_cached_space_and_confirmation_lifecycle(self):
        app=FastAPI()
        calls={"directory":0,"detail":0,"get":0,"refresh":0,"auto":0,"preview":[],"cleanup":[]}
        controls={"cache":None,"cached_at":None,"refreshing":False,"state":"empty","stale":False,
                  "next_stats":stats(),"refresh_error":False,"preview_assets":18,"preview_packs":3,
                  "preview_bytes":7*MIB,"preview_error":False,"preview_expired":False,
                  "cleanup_conflict":False,"cleanup_unknown":False,"blocked":False,"deferred":True}
        refresh_release=threading.Event();preview_release=threading.Event();cleanup_release=threading.Event()
        preview_release.set();cleanup_release.set()
        books=[book(i) for i in range(24)]
        def space_response(state=None,error=None):
            return dict(state=state or controls["state"],cached_at=controls["cached_at"],
                        stale=controls["stale"],error=error,stats=copy.deepcopy(controls["cache"]),deferred=controls["deferred"])

        @app.get("/tts/corpus")
        def page():return FileResponse(ROOT/"synthesis/web/corpus.html",media_type="text/html")
        @app.get("/static/local-books.js")
        def static():return FileResponse(ROOT/"web/static/local-books.js",media_type="application/javascript")
        @app.get("/api/v1/reader/corpus")
        def overview(directory_only:bool=False):
            calls["directory"]+=1
            return dict(books=books,directory_only=directory_only,stats_known=True)
        @app.get("/api/v1/reader/books/{ident}/corpus")
        def detail(ident:str,directory_only:bool=False,summary_only:bool=False):
            calls["detail"]+=1
            cells={str(i):dict(chunks_done=1,checkpoint_parts=0,bytes=4000,done_chars=100) for i in range(8)}
            return dict(book_id=ident,name=ident,total=8,generating=False,deletion_busy=False,
                        directory_only=False,stats_known=True,
                        voices=[dict(variant_id="fixture-voice",voice_name="测试音色",chunks_done=8,chunks_total=8,
                                     total_chapters=8,done_chapters=8,covered_chars=800,total_chars=800,
                                     bytes=32000,chapters=cells)],
                        chapters=[dict(index=i,title=f"测试章 {i}",chars=100,sentences=5) for i in range(8)])
        @app.get(SPACE)
        def get_space():
            calls["get"]+=1
            if controls["deferred"]:return space_response()
            if controls["cache"] is None and not controls["refreshing"]:
                controls["refreshing"]=True;controls["state"]="refreshing";calls["auto"]+=1
            if controls["refreshing"] and refresh_release.is_set():
                controls["refreshing"]=False
                controls["cache"]=copy.deepcopy(controls["next_stats"])
                controls["cached_at"]=datetime.now(timezone.utc).isoformat()
                controls["state"]="ready"
                controls["stale"]=False
            return space_response()
        @app.post(SPACE+"/refresh")
        async def refresh(req:Request):
            assert req.headers.get("content-type","").split(";")[0]=="application/json"
            assert await req.json()=={}, "real gateway requires explicit JSON body"
            calls["refresh"]+=1
            if controls["refresh_error"]:
                return space_response("error","模拟刷新失败")
            controls["refreshing"]=True;controls["state"]="refreshing"
            return space_response()
        @app.post(ORPHANS+"/preview")
        async def preview(req:Request):
            assert req.headers.get("content-type","").split(";")[0]=="application/json"
            assert await req.json()=={}, "real gateway requires explicit JSON body"
            if not preview_release.wait(10):raise RuntimeError("fixture preview gate timeout")
            if controls["preview_error"]:
                raise HTTPException(409,"合成或维护任务进行中，请稍后")
            token="fixture-preview-"+str(len(calls["preview"])+1)
            expires=datetime.now(timezone.utc)+timedelta(seconds=-1 if controls["preview_expired"] else 60)
            result=dict(token=token,expires_at=expires.isoformat(),assets=controls["preview_assets"],
                        packs=controls["preview_packs"],bytes=controls["preview_bytes"],keys=11,
                        live_recipes=4,live_refs=29,retained_shared_assets=7)
            if controls["blocked"]:result["blocked_reason"]="生成中，暂不能安全删除"
            calls["preview"].append(result)
            return result
        @app.post(ORPHANS+"/cleanup")
        async def cleanup(req:Request):
            assert req.headers.get("content-type","").split(";")[0]=="application/json"
            payload=await req.json()
            calls["cleanup"].append(payload)
            assert payload.keys()=={"token"}
            assert payload["token"]==calls["preview"][-1]["token"]
            if not cleanup_release.wait(10):raise RuntimeError("fixture cleanup gate timeout")
            if controls["cleanup_conflict"]:
                controls["cleanup_conflict"]=False
                controls["preview_assets"]=11;controls["preview_packs"]=2;controls["preview_bytes"]=5*MIB
                raise HTTPException(409,"新增引用，旧预览已失效")
            if controls["cleanup_unknown"]:
                raise HTTPException(503,"模拟连接异常，结果不明")
            controls["next_stats"]=stats(orphan=32,safe=0)
            # Actual cleanup invalidates and schedules one idle cache scan itself.
            controls["refreshing"]=True;controls["state"]="refreshing";calls["auto"]+=1
            return dict(assets=11,packs=2,bytes=5*MIB,keys=11,live_recipes=4,live_refs=29,
                        retained_shared_assets=7,reclaimed_file_bytes=0)
        @app.get("/{path:path}")
        def fallback(path:str):return {}

        with tempfile.TemporaryDirectory(prefix="corpus-space-ui-") as tmp:
            work=Path(tmp).resolve()
            self.assertNotEqual(work,ROOT);self.assertNotIn(ROOT,work.parents)
            profile=work/"browser"
            sk=socket.socket();sk.bind(("127.0.0.1",0))
            server=uvicorn.Server(uvicorn.Config(app,lifespan="off",log_level="error",access_log=False))
            th=threading.Thread(target=lambda:server.run(sockets=[sk]),daemon=True);th.start()
            base="http://127.0.0.1:"+str(sk.getsockname()[1])
            op=urllib.request.build_opener(urllib.request.ProxyHandler({}))
            with patch.dict(os.environ,EBOOK_DATA_DIR=str(work/"fictional-data")):
                proc=subprocess.Popen([BROWSER,"--headless=new","--disable-gpu","--disable-background-networking",
                    "--disable-extensions","--no-first-run","--no-default-browser-check","--no-proxy-server",
                    "--mute-audio","--user-data-dir="+str(profile),"--remote-debugging-port=0","about:blank"],
                    stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
                try:
                    deadline=time.monotonic()+12
                    while not (profile/"DevToolsActivePort").exists() and time.monotonic()<deadline:time.sleep(.05)
                    port=(profile/"DevToolsActivePort").read_text().splitlines()[0]
                    tab=next(v for v in json.load(op.open("http://127.0.0.1:"+port+"/json/list",timeout=5)) if v["type"]=="page")
                    with connect(tab["webSocketDebuggerUrl"],proxy=None) as ws:
                        c=CDP(ws);c.call("Runtime.enable");c.call("Page.enable")
                        c.call("Page.navigate",url=base+"/tts/corpus")
                        def text(id):return c.js(f"document.getElementById({json.dumps(id)}).innerText")
                        def click(id):c.js(f"document.getElementById({json.dumps(id)}).click()")
                        def enabled(id):return c.js(f"!document.getElementById({json.dumps(id)}).disabled")
                        c.until("document.querySelector('#spaceStatusText').innerText.includes('首次统计暂缓')")
                        self.assertEqual(calls["refresh"],0,"busy cold GET must never force POST scan")
                        self.assertEqual(calls["auto"],0)
                        self.assertEqual(text("spaceTotalBytes"),"—","unknown is not fabricated zero")
                        self.assertFalse(enabled("orphanCleanupBtn"))
                        self.assertTrue(enabled("spaceRefreshBtn"))
                        time.sleep(1.45)
                        self.assertEqual(calls["refresh"],0)
                        controls["deferred"]=False
                        c.until("document.querySelector('#spaceStatusText').innerText.includes('正在统计')")
                        self.assertEqual(calls["auto"],1,"idle backend GET schedules one automatic scan")
                        self.assertEqual(calls["refresh"],0)
                        time.sleep(1.45)
                        self.assertEqual(calls["auto"],1,"polling GET must not repeat full scan")
                        refresh_release.set()
                        c.until("document.querySelector('#spaceStatus').dataset.state==='ready'")
                        self.assertIn("256.0 MiB",text("spaceTotalBytes"))
                        self.assertIn("80.00 MiB",text("spaceUnindexedBytes"))
                        self.assertIn("48.00 MiB",text("spaceDeletableBytes"))
                        self.assertIn("450.0 MiB",text("spaceDatabase"))
                        self.assertNotIn("—",text("spaceCachedAt"))
                        self.assertTrue(enabled("orphanCleanupBtn"))
                        # Select an existing book, voice and chapter; keep actual DOM identity and scroll.
                        c.until("document.querySelectorAll('#bookList input[data-book-check]').length===24 && document.querySelectorAll('#voiceList input[data-voice]').length===1 && document.querySelectorAll('#chapterList input[data-chapter]').length===8")
                        c.js("""(() => {
                          let b=document.querySelector('#bookList input[data-book-check="fixture-8"]');
                          b.click();document.querySelector('#voiceList input[data-voice]').click();
                          document.querySelector('#chapterList input[data-chapter="3"]').click();
                          document.getElementById('bookList').scrollTop=260;
                          window.__spaceBookNode=b;
                          window.__spaceScroll=document.getElementById('bookList').scrollTop;
                          return true;
                        })()""")
                        before=(calls["directory"],calls["detail"])
                        refresh_release.clear();controls["next_stats"]=stats(total=512,orphan=95,safe=42)
                        click("spaceRefreshBtn");click("spaceRefreshBtn")
                        c.until("document.querySelector('#spaceStatusText').innerText.includes('上次缓存')")
                        self.assertEqual(calls["refresh"],1)
                        self.assertIn("256.0 MiB",text("spaceTotalBytes"))
                        self.assertFalse(enabled("spaceRefreshBtn"))
                        refresh_release.set()
                        c.until("document.querySelector('#spaceTotalBytes').innerText.includes('512.0')")
                        self.assertEqual((calls["directory"],calls["detail"]),before)
                        self.assertTrue(c.js("""window.__spaceBookNode===document.querySelector('#bookList input[data-book-check="fixture-8"]') &&
                          window.__spaceBookNode.checked &&
                          document.querySelector('#voiceList input[data-voice]').checked &&
                          document.querySelector('#chapterList input[data-chapter="3"]').checked &&
                          document.getElementById('bookList').scrollTop===window.__spaceScroll"""))
                        # Cached reload only reads the cache; neither opening page nor error states trigger scan loops.
                        c.call("Page.navigate",url=base+"/tts/corpus")
                        c.until("document.querySelector('#spaceStatus').dataset.state==='ready'")
                        self.assertEqual(calls["refresh"],1)
                        controls["refresh_error"]=True;click("spaceRefreshBtn")
                        c.until("document.querySelector('#spaceError').innerText.includes('模拟刷新失败')")
                        self.assertIn("512.0 MiB",text("spaceTotalBytes"))
                        self.assertIn("保留上次缓存",text("spaceStatusText"))
                        controls["refresh_error"]=False;click("spaceRefreshBtn")
                        c.until("document.querySelector('#spaceStatus').dataset.state==='ready'")
                        # Real preview gate; cancellation never submits a deletion.
                        preview_release.clear();click("orphanCleanupBtn")
                        c.until("document.querySelector('#orphanCleanupDialog').open")
                        self.assertFalse(enabled("orphanConfirmBtn"))
                        self.assertEqual(calls["cleanup"],[])
                        preview_release.set()
                        c.until("!document.querySelector('#orphanConfirmBtn').disabled")
                        self.assertIn("7.00 MiB",text("orphanPreviewBytes"))
                        self.assertEqual(text("orphanPreviewAssets"),"18 条")
                        self.assertEqual(text("orphanPreviewKeys"),"11 条")
                        self.assertEqual(text("orphanPreviewKept"),"7 条")
                        click("orphanCancelBtn")
                        c.until("!document.querySelector('#orphanCleanupDialog').open")
                        self.assertEqual(calls["cleanup"],[])
                        # Expired/blocked/failed preview cannot be confirmed.
                        controls["preview_expired"]=True;click("orphanCleanupBtn")
                        c.until("document.querySelector('#orphanCleanupError').innerText.includes('过期')")
                        self.assertFalse(enabled("orphanConfirmBtn"))
                        controls["preview_expired"]=False;controls["blocked"]=True;click("orphanRetryBtn")
                        c.until("document.querySelector('#orphanCleanupError').innerText.includes('生成中')")
                        self.assertFalse(enabled("orphanConfirmBtn"))
                        controls["blocked"]=False;controls["preview_error"]=True;click("orphanRetryBtn")
                        c.until("document.querySelector('#orphanCleanupError').innerText.includes('维护任务')")
                        self.assertFalse(enabled("orphanConfirmBtn"))
                        controls["preview_error"]=False;click("orphanRetryBtn")
                        c.until("!document.querySelector('#orphanConfirmBtn').disabled")
                        # 409 must obtain a new preview and wait for explicit second confirmation.
                        controls["cleanup_conflict"]=True;cleanup_release.clear();click("orphanConfirmBtn");click("orphanConfirmBtn")
                        c.until("document.querySelector('#orphanCloseBtn').disabled")
                        self.assertEqual(len(calls["cleanup"]),1)
                        self.assertFalse(enabled("orphanCancelBtn"))
                        cleanup_release.set()
                        c.until("!document.querySelector('#orphanConfirmBtn').disabled && document.querySelector('#orphanPreviewAssets').innerText==='11 条'")
                        self.assertEqual(len(calls["cleanup"]),1,"409 preview retry is NOT automatic cleanup")
                        self.assertIn("再次明确点击确认",text("orphanResultNotice"))
                        self.assertIn("5.00 MiB",text("orphanPreviewBytes"))
                        old_token=calls["cleanup"][0]["token"]
                        refresh_before_cleanup=calls["refresh"];auto_before_cleanup=calls["auto"]
                        click("orphanConfirmBtn")
                        c.until("document.querySelector('#orphanPreviewHeading').innerText.includes('已确认完成')")
                        self.assertEqual(len(calls["cleanup"]),2)
                        self.assertNotEqual(calls["cleanup"][1]["token"],old_token)
                        self.assertEqual(text("orphanPreviewKept"),"7 条")
                        c.until("document.querySelector('#spaceDeletableBytes').innerText==='0 B'")
                        self.assertEqual(calls["refresh"],refresh_before_cleanup,"cleanup success only GETs already-invalidated snapshot")
                        self.assertEqual(calls["auto"],auto_before_cleanup+1)
                        self.assertFalse(enabled("orphanCleanupBtn"))
                        click("orphanCancelBtn")
                        # Unknown write status: invalidate old token, refresh once then explicit preview.
                        controls["next_stats"]=stats();click("spaceRefreshBtn")
                        c.until("!document.querySelector('#orphanCleanupBtn').disabled")
                        controls["cleanup_unknown"]=True;click("orphanCleanupBtn")
                        c.until("!document.querySelector('#orphanConfirmBtn').disabled")
                        click("orphanConfirmBtn")
                        c.until("document.querySelector('#orphanCleanupError').innerText.includes('结果未确认')")
                        self.assertFalse(enabled("orphanConfirmBtn"))
                        self.assertEqual(len(calls["cleanup"]),3)
                        controls["cleanup_unknown"]=False;refresh_release.clear()
                        prev_refresh=calls["refresh"];click("orphanRetryBtn")
                        c.until("document.querySelector('#spaceStatus').dataset.state==='refreshing'")
                        self.assertEqual(calls["refresh"],prev_refresh+1)
                        refresh_release.set()
                        c.until("!document.querySelector('#orphanRetryBtn').disabled && document.querySelector('#orphanRetryBtn').innerText==='重新预览'")
                        click("orphanRetryBtn")
                        c.until("!document.querySelector('#orphanConfirmBtn').disabled")
                        self.assertEqual(calls["refresh"],prev_refresh+1,"unknown retry must not start repeated scan")
                        self.assertEqual(len(calls["cleanup"]),3,"unknown recovery never repeats delete")
                        c.call("Emulation.setDeviceMetricsOverride",width=390,height=844,deviceScaleFactor=1,mobile=True)
                        time.sleep(.2)
                        rect=c.js("""(()=>{const a=document.querySelector('#orphanCleanupDialog').getBoundingClientRect();return {width:a.width,left:a.left,right:a.right,innerWidth,client:document.documentElement.clientWidth,scroll:document.documentElement.scrollWidth,grid:getComputedStyle(document.querySelector('.space-metrics')).gridTemplateColumns,visual:visualViewport.width}})()""")

                        self.assertTrue(rect["width"]<=390 and rect["left"]>=-1 and rect["right"]<=391,rect)
                        self.assertTrue(c.js("getComputedStyle(document.querySelector('.space-metrics')).gridTemplateColumns.split(' ').length===1"))
                        click("orphanCancelBtn")
                        self.assertFalse(c.errors,c.errors)
                        print("Real Chromium cached space: cold dedupe, local refresh, retained selection/scroll, preview expiry/block/cancel, 409 re-confirm, result, unknown recovery and mobile PASS")
                finally:
                    refresh_release.set();preview_release.set();cleanup_release.set()
                    proc.terminate();proc.wait(timeout=12);server.should_exit=True;th.join(10);sk.close()


if __name__=="__main__":
    unittest.main()

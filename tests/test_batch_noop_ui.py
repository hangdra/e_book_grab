"""True batch page navigation and server no-op result, isolated CPU assets."""
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import threading
import time
import unittest
import urllib.request

ROOT=Path(__file__).resolve().parents[1]
sys.path[:0]=[str(ROOT),str(ROOT/"synthesis/src")]
from tests.test_batch_progress_layout import BROWSER,CDP,fixtures

@unittest.skipUnless(BROWSER,"Chromium unavailable")
class BatchNoopBrowserTest(unittest.TestCase):
    def test_browser(self):
        r=subprocess.run([sys.executable,"-B",str(Path(__file__).resolve()),"--isolated"],encoding="utf8",
            errors="replace",capture_output=True,timeout=80)
        self.assertEqual(r.returncode,0,r.stdout+"\n"+r.stderr)
        print(r.stdout)

def exercise():
    from tests.test_batch_noop import NoopAdmission
    from starlette.responses import JSONResponse
    from websockets.sync.client import connect
    import uvicorn
    fixture=NoopAdmission();fixture.setUp()
    book=fixture.publish("test-a")
    from novel_tts.api.app import app
    from novel_tts.services import library as lib
    posts=[]
    row=dict(book_id=book,name="已发布测试书",book_md5="a"*32,registered=True,ready=True,complete=True)
    chapter=dict(index=0,title="章名",chars=18,sentences=2,md5="b"*32)
    async def isolated(scope,receive,send):
        path=scope["path"];method=scope["method"]
        if path.startswith(("/tts/static/","/static/")) or path in ("/tts/batch","/favicon.ico"):
            return await app(scope,receive,send)
        if method=="POST":
            assert path.endswith("/batch/job"),path
            posts.append(path)
            return await app(scope,receive,send)
        if path.endswith("/jobs/active"):return await JSONResponse({"batch":None,"job":None})(scope,receive,send)
        if path.endswith("/voices"):return await JSONResponse({"voices":[dict(voice_id="test",name="测试音色",status="active")]})(scope,receive,send)
        if path.endswith("/reader/config"):return await JSONResponse({"profiles":[],"last_task":{"voice_id":"test"}})(scope,receive,send)
        if path.endswith("/reader/books"):return await JSONResponse({"books":[row]})(scope,receive,send)
        if path.endswith("/chapters"):return await JSONResponse({**row,"directory_only":True,"chapters":[chapter]})(scope,receive,send)
        if path.endswith("/status"):return await JSONResponse({**row,"voice_id":"test","variant_id":"test-s0100","speed":1.0,
            "coverage_variant_id":"test-s0100","chapters":[dict(chapter,done_chars=0,done_sentences=0,chunks_done=0,chunks_total=1,
            ready=False,coverage_known=False)],"voices":[{"variant_id":"test-s0100"}]})(scope,receive,send)
        if path.endswith("/batch/shutdown"):return await JSONResponse(dict(editable=False,task_id=None,armed=False,state="idle",reason="无任务"))(scope,receive,send)
        return await JSONResponse(fixtures(path,"idle"))(scope,receive,send)
    sk=socket.socket();sk.bind(("127.0.0.1",0));port=sk.getsockname()[1]
    server=uvicorn.Server(uvicorn.Config(isolated,lifespan="off",log_level="error",access_log=False))
    th=threading.Thread(target=lambda:server.run(sockets=[sk]),daemon=True);th.start()
    opener=urllib.request.build_opener(urllib.request.ProxyHandler({}))
    profile=Path(fixture.temp.name)/"chrome"
    proc=subprocess.Popen([BROWSER,"--headless=new","--disable-gpu","--disable-background-networking","--no-first-run",
        "--disable-extensions","--no-proxy-server","--no-default-browser-check","--user-data-dir="+str(profile),
        "--remote-debugging-port=0","about:blank"],stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
    try:
        until=time.monotonic()+12
        while not (profile/"DevToolsActivePort").exists() and time.monotonic()<until:time.sleep(.05)
        port2=(profile/"DevToolsActivePort").read_text().splitlines()[0]
        tab=next(x for x in json.load(opener.open("http://127.0.0.1:"+port2+"/json/list",timeout=4)) if x["type"]=="page")
        with connect(tab["webSocketDebuggerUrl"],proxy=None) as ws:
            c=CDP(ws);c.call("Page.enable");c.call("Runtime.enable")
            c.call("Page.navigate",url=f"http://127.0.0.1:{port}/tts/batch")
            c.until("document.querySelector('#localBook input[data-book-check]') && document.querySelector('#voice').value==='test'")
            c.js("document.querySelector('input[name=bookSource][value=local]').click();document.querySelector('#localBook input[data-book-check]').click()")
            c.until("!document.querySelector('#startBtn').disabled")
            c.js("document.querySelector('#startBtn').click()")
            c.until("document.querySelector('#startState').textContent==='无需合成'")
            assert c.js("document.querySelector('#log').textContent.includes('无需合成') && document.querySelector('#stopBtn').disabled && document.querySelector('#shutdownAfterBatch').disabled && !document.querySelector('#shutdownAfterBatch').checked")
            assert len(posts)==1 and lib._BATCH["id"]=="previous" and not lib._GEN_LOCK.locked() and not c.errors,(posts,c.errors)
            print("PASS: browser submitted one start POST with deliberately stale unknown frontend coverage; actual backend no-op, log shown, Stop and shutdown disabled, old task unchanged.")
    finally:
        proc.terminate();proc.wait(12);server.should_exit=True;th.join(12);sk.close();fixture.doCleanups()
    return 0

if __name__=="__main__":
    if "--isolated" in sys.argv:raise SystemExit(exercise())
    unittest.main()

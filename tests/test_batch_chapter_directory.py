"""Actual /tts/batch Chromium entry: fast directories, slow exact coverage, no production data."""
import asyncio
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.request
from urllib.parse import parse_qs

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT))
from tests.test_batch_progress_layout import BROWSER, CDP, fixtures

@unittest.skipUnless(BROWSER,"Chromium not installed")
class ChapterDirectoryBrowserTest(unittest.TestCase):
    def test_browser(self):
        r=subprocess.run([sys.executable,"-B",str(Path(__file__).resolve()),"--isolated"],encoding="utf8",errors="replace",capture_output=True,timeout=85)
        if r.returncode==77:self.skipTest(r.stdout.strip())
        self.assertEqual(r.returncode,0,r.stdout+"\n"+r.stderr)
        print(r.stdout.strip())

def exercise():
    try:
        import uvicorn
        from websockets.sync.client import connect
        from starlette.responses import JSONResponse
    except ImportError as exc:print(exc);return 77
    with tempfile.TemporaryDirectory(prefix="chapter-directory-test-") as tmp:
        work=Path(tmp)
        for key in ("DATA_DIR","CACHE_DIR","TMP","BACKUPS","EXPORTS"):os.environ["NOVEL_TTS_"+key]=str(work/key.lower())
        os.environ.update(NOVEL_TTS_HOME=str(ROOT/"synthesis"),NOVEL_TTS_PRELOAD="none",NOVEL_TTS_ENGINE="mock",EBOOK_DATA_DIR=str(work/"books"))
        sys.path.insert(0,str(ROOT/"synthesis/src"))
        from novel_tts.api.app import app
        ids=["bk_fixture_"+str(i) for i in range(1,7)]
        books=[dict(book_id=b,name="目录测试书 "+str(i+1),book_md5=f"{i+1:032x}",registered=True,ready=True,complete=True) for i,b in enumerate(ids)]
        byid={b["book_id"]:b for b in books}
        def rows(book):
            return [dict(index=i,title="测试章节 "+str(i+1),chars=100,sentences=5,md5=f"{i+100:032x}") for i in range(25)]
        state={"legacy":False,"first_slow":True,"active":0,"peak":0,"dir_active":0,"dir_peak":0,"dir_failed":False,"cov_failed":False,"coverage":[],"dir":[],"fallback":[]}
        async def isolated(scope,receive,send):
            path=scope["path"];method=scope["method"]
            if path.startswith(("/tts/static/","/static/")) or path in ("/tts/batch","/favicon.ico"):return await app(scope,receive,send)
            assert method=="GET",(method,path)
            if path.endswith("/jobs/active"):return await JSONResponse({})(scope,receive,send)
            if path.endswith("/voices"):return await JSONResponse({"voices":[{"voice_id":"demo","name":"甲音色","status":"active"},{"voice_id":"voice2","name":"乙音色","status":"active"}]})(scope,receive,send)
            if path.endswith("/reader/config"):return await JSONResponse({"profiles":[],"last_task":{"voice_id":"demo"}})(scope,receive,send)
            if path.endswith("/reader/books"):return await JSONResponse({"books":books})(scope,receive,send)
            book=path.rsplit("/",2)[-2] if "/books/" in path else ""
            if book in byid and path.endswith("/chapters"):
                state["dir"].append(book)
                if state["legacy"]:return await JSONResponse({"detail":"Not Found"},status_code=404)(scope,receive,send)
                state["dir_active"]+=1;state["dir_peak"]=max(state["dir_peak"],state["dir_active"])
                try:
                    await asyncio.sleep(.95 if book==ids[1] else .035)
                    if book==ids[-1] and not state["dir_failed"]:
                        state["dir_failed"]=True
                        return await JSONResponse({"detail":"模拟章节目录暂时失败"},status_code=503)(scope,receive,send)
                    return await JSONResponse({**byid[book],"directory_only":True,"chapters":rows(book)})(scope,receive,send)
                finally:state["dir_active"]-=1
            if book in byid and path.endswith("/status"):
                q=parse_qs(scope["query_string"].decode());voice=q.get("voice",["demo-s0100"])[0];profile=q.get("profile",[""])[0]
                if q.get("include_checkpoints",["false"])[0]!="true":
                    state["fallback"].append(book)
                    return await JSONResponse({**byid[book],"chapters":rows(book)})(scope,receive,send)
                event={"book":book,"voice":voice,"start":time.monotonic(),"end":None}
                state["coverage"].append(event);state["active"]+=1;state["peak"]=max(state["peak"],state["active"])
                try:
                    if state["first_slow"]:
                        state["first_slow"]=False
                        await asyncio.sleep(10)
                    else:await asyncio.sleep(.055)
                    if voice=="voice2-s0100" and book==ids[2] and not state["cov_failed"]:
                        state["cov_failed"]=True
                        return await JSONResponse({"detail":"模拟覆盖核对暂时失败"},status_code=503)(scope,receive,send)
                    pct=90 if voice=="demo-s0100" else 33
                    data={**byid[book],"voice_id":voice.split("-s")[0],"variant_id":voice,"speed":1.0,
                          "coverage_variant_id":voice,"coverage_profile":profile,
                          "voices":[{"variant_id":voice}],"chapters":[dict(r,done_chars=0,done_sentences=0,chunks_done=0,chunks_total=1,ready=False,
                             coverage_known=True,coverage_chars=pct,coverage_sentences=1,checkpoint_chars=pct,checkpoint_parts=1,
                             checkpoint_soft_parts=0,checkpoint_soft_chars=0) for r in rows(book)]}
                    return await JSONResponse(data)(scope,receive,send)
                finally:event["end"]=time.monotonic();state["active"]-=1
            return await JSONResponse(fixtures(path,"idle"))(scope,receive,send)
        sk=socket.socket();sk.bind(("127.0.0.1",0));port=sk.getsockname()[1]
        server=uvicorn.Server(uvicorn.Config(isolated,lifespan="off",log_level="error",access_log=False))
        th=threading.Thread(target=lambda:server.run(sockets=[sk]),daemon=True);th.start()
        host="http://127.0.0.1:"+str(port);opener=urllib.request.build_opener(urllib.request.ProxyHandler({}));profile=work/"chrome"
        proc=subprocess.Popen([BROWSER,"--headless=new","--disable-gpu","--disable-background-networking","--no-first-run","--no-default-browser-check",
                              "--disable-extensions","--no-proxy-server","--mute-audio","--user-data-dir="+str(profile),"--remote-debugging-port=0","about:blank"],
                             stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
        try:
            deadline=time.monotonic()+12
            while not (profile/"DevToolsActivePort").exists() and time.monotonic()<deadline:time.sleep(.05)
            p=(profile/"DevToolsActivePort").read_text().splitlines()[0]
            tab=next(x for x in json.load(opener.open("http://127.0.0.1:"+p+"/json/list",timeout=4)) if x["type"]=="page")
            with connect(tab["webSocketDebuggerUrl"],proxy=None,max_size=16000000) as ws:
                c=CDP(ws);c.call("Page.enable");c.call("Runtime.enable")
                c.call("Emulation.setDeviceMetricsOverride",width=1280,height=960,deviceScaleFactor=1,mobile=False)
                def nav():
                    c.call("Page.navigate",url=host+"/tts/batch")
                    c.until("document.readyState==='complete' && document.querySelectorAll('#localBook input[data-book-check]').length===6 && document.querySelector('#voice').value==='demo'")
                    c.js("document.querySelector('input[name=bookSource][value=local]').click()")
                    c.until("!document.querySelector('#allLocalBooks').disabled && document.querySelectorAll('#localBook input[data-book-check]').length===6")
                def row(book,index=0):return "document.querySelector("+json.dumps(f'[data-book="{book}"][data-chapter="{index}"]')+")"
                def badge(book,index=0):return "document.querySelector("+json.dumps(f'[data-book="{book}"][data-chapter-pct="{index}"]')+")"
                def group(book):return "document.querySelector("+json.dumps(f'[data-book-group="{book}"]')+")"
                nav();c.js("window.directoryStarted=performance.now();document.querySelector('#allLocalBooks').click()")
                c.until("!!"+row(ids[0]))
                first_ms=c.js("performance.now()-window.directoryStarted")
                assert first_ms<1500,first_ms
                assert c.js(row(ids[0])+".checked&&!"+row(ids[0])+".disabled")
                assert c.js(badge(ids[0])+".textContent.includes('加载中') && !"+badge(ids[0])+".textContent.includes('0%')")
                assert c.js("!"+row(ids[1])+"&&document.querySelector('#startBtn').disabled")
                c.js("window.firstCheck="+row(ids[0])+";window.firstBadge="+badge(ids[0])+";window.firstCheck.click()")
                assert c.js("!window.firstCheck.checked")
                c.until("!!"+row(ids[1])+" && "+group(ids[-1])+".textContent.includes('目录暂时失败')")
                assert c.js(row(ids[1])+".checked && document.querySelector('#startBtn').disabled")
                c.js(group(ids[-1])+".querySelector('[data-retry-chapter]').click()")
                c.until("!!"+row(ids[-1])+" && !document.querySelector('#startBtn').disabled")
                all_ms=c.js("performance.now()-window.directoryStarted")
                assert all_ms<3500,all_ms
                assert state["coverage"] and state["coverage"][0]["end"] is None and state["peak"]==1
                # Operation log is directly below Start/Stop, not beneath diagnostics;
                # the original bounded scroll area and keyboard/wheel access remain.
                assert c.js("document.querySelectorAll('#log').length===1 && document.querySelector('#startBtn').parentElement.nextElementSibling.id==='operationLog' && document.querySelector('#stopBtn').parentElement===document.querySelector('#startBtn').parentElement")
                c.js("document.querySelector('#operationLog').open=true;document.querySelector('#operationLog').scrollIntoView({block:'center'})")
                assert c.js("(()=>{const b=document.querySelector('#startBtn').parentElement.getBoundingClientRect(),l=document.querySelector('#operationLog').getBoundingClientRect();return l.top>=b.bottom&&getComputedStyle(document.querySelector('#log')).overflowY==='auto'})()")
                # Synthetic long text temporarily exercises only the actual log DOM and its
                # bounded style; the normal task log data is restored immediately.
                assert c.js("(()=>{const l=document.querySelector('#log');window.origLog=l.textContent;l.textContent=Array.from({length:50},(_,i)=>'隔离操作日志记录 '+(i+1)).join('\\n');l.scrollTop=50;return l.clientHeight<=190&&l.scrollHeight>l.clientHeight&&l.scrollTop===50})()")
                out=os.environ.get("BATCH_DIRECTORY_SHOTS")
                if out:c.shot(Path(out)/"operation-log-below-actions.png")
                c.js("document.querySelector('#log').textContent=window.origLog;document.querySelector('#operationLog').open=false")
                # Switch the actual voice control during the running 10s cold scan. Directory/selection DOM stays put.
                c.js("(()=>{const v=document.querySelector('#voice');v.value='voice2';v.dispatchEvent(new Event('change',{bubbles:true}));})()")
                assert c.js("window.firstCheck==="+row(ids[0])+" && window.firstBadge==="+badge(ids[0])+" && !window.firstCheck.checked")
                assert c.js("!document.querySelector('#startBtn').disabled && !window.firstBadge.textContent.includes('90%')")
                assert len(state["coverage"])==1
                c.until("window.firstBadge.textContent.includes('33%')")
                assert state["peak"]==1 and state["dir_peak"]<=3
                assert state["coverage"][0]["voice"]=="demo-s0100" and state["coverage"][1]["voice"]=="voice2-s0100"
                assert not any(x["voice"]=="demo-s0100" for x in state["coverage"][1:])
                assert c.js("window.firstCheck==="+row(ids[0])+" && window.firstBadge==="+badge(ids[0])+" && !window.firstCheck.checked")
                assert c.js("![...document.querySelectorAll('[data-chapter-pct]')].some(x=>x.textContent.includes('90%'))")
                c.until(group(ids[2])+".textContent.includes('覆盖读取失败')")
                assert c.js(group(ids[2])+".querySelector('[data-retry-chapter]').textContent==='重试覆盖' && !document.querySelector('#startBtn').disabled")
                c.js(group(ids[2])+".querySelector('[data-retry-chapter]').click()")
                c.until(badge(ids[2])+".textContent.includes('33%')")
                c.until("[...document.querySelectorAll('[data-chapter-pct]')].every(x=>x.textContent.includes('33%'))")
                assert state["peak"]==1
                # Re-selecting the identical content reuses the lightweight directory cache.
                count=state["dir"].count(ids[0])
                c.js("document.querySelector('[data-book-check="+ids[0]+"]').click();document.querySelector('[data-book-check="+ids[0]+"]').click()")
                c.until("!!"+row(ids[0]))
                assert state["dir"].count(ids[0])==count and c.js(row(ids[0])+".checked")
                # Legacy process has no /chapters route. The fallback still requests metadata independently, without checkpts.
                state["legacy"]=True
                nav();c.js("document.querySelector('[data-book-check="+ids[0]+"]').click()")
                c.until("!!"+row(ids[0]))
                assert state["fallback"] and ids[0] in state["fallback"]
                assert c.js(row(ids[0])+".checked && !"+row(ids[0])+".disabled")
                assert not c.errors,c.errors
                print(f"PASS: first 25 chapters visible in {first_ms:.1f} ms; all six directories including failure/retry in {all_ms:.1f} ms while 10s coverage pending. Coverage max concurrency {state['peak']}, directory max {state['dir_peak']}; checked state and DOM preserved, no stale voice, exact coverage recovery, cache and legacy fallback.")
        finally:
            proc.terminate();proc.wait(timeout=12);server.should_exit=True;th.join(12);sk.close()
    return 0

if __name__=="__main__":
    if "--isolated" in sys.argv:raise SystemExit(exercise())
    unittest.main()


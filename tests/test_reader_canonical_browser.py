"""Real reader page clicks, simulated same-origin registration; no generation or production writes."""
import json,os,socket,subprocess,sys,tempfile,threading,time,unittest,urllib.request
from pathlib import Path
from urllib.parse import parse_qs

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT))
from tests.test_batch_progress_layout import BROWSER,CDP,fixtures
from reader_app import bookid

@unittest.skipUnless(BROWSER,"Chromium not installed")
class ReaderCanonicalBrowserTest(unittest.TestCase):
    def test_click(self):
        p=subprocess.run([sys.executable,"-B",str(Path(__file__).resolve()),"--isolated"],encoding="utf8",errors="replace",capture_output=True,timeout=55)
        self.assertEqual(p.returncode,0,p.stdout+"\n"+p.stderr);print(p.stdout.strip())

def exercise():
    import uvicorn
    from starlette.responses import JSONResponse,FileResponse,HTMLResponse,Response
    from websockets.sync.client import connect
    text="第一章 测试\n    甲说。乙答？\n\n第二章 夜晚\n    丙问。"
    built=bookid.parse_book_identity(text);content=built["book_id"];digest=built["summary"]["book_md5"];work_id="a"*32;revision="b"*64
    book=dict(id=work_id,work_id=work_id,canonical_ref=work_id,book_id=content,tts_book_id=content,book_md5=digest,name="阅读器测试",complete=True,ready=True,revision=revision)
    edition={**book,"chapters":[{**ch,"sentence_lines":bookid.chapter_sentence_lines(ch)} for ch in built["parsed"]["chapters"]],"volumes":built["parsed"]["volumes"]}
    status={**book,"id_version":2,"canonical_revision":revision,"md5":digest,"chapters":[dict(index=i,title=ch["title"],total=1,chunks_total=1,chunks_done=0,ready=False) for i,ch in enumerate(edition["chapters"])],"total_chapters":len(edition["chapters"]),"voices":[],"variant_id":"demo-s0100"}
    recorded=[];state={"registered":False,"health":0}
    with tempfile.TemporaryDirectory(prefix="reader-canonical-browser-") as tmp:
        work=Path(tmp);sk=socket.socket();sk.bind(("127.0.0.1",0));port=sk.getsockname()[1];host="http://127.0.0.1:"+str(port)
        boot=dict(api_base="/api/library",books=[book],defaultService=host,services=[dict(url=host,name="fixture",is_default=True)],local_ips=["127.0.0.1"])
        html=(ROOT/"reader_app/ds2V2.html").read_text("utf8").replace("</head>","<script>window.__LIBRARY_BOOT__="+json.dumps(boot)+";</script></head>",1)
        async def handler(scope,receive,send):
            path,method=scope["path"],scope["method"]
            if path in ("/reader","/ds2V2.html"):return await HTMLResponse(html)(scope,receive,send)
            if path=="/sentence-splitter.js":return await FileResponse(ROOT/"synthesis/web/sentence-splitter.js")(scope,receive,send)
            if path=="/pause-settings.js":return await FileResponse(ROOT/"web/static/pause-settings.js")(scope,receive,send)
            if path=="/static/local-books.js":return await FileResponse(ROOT/"web/static/local-books.js")(scope,receive,send)
            if path=="/healthz":state["health"]+=1;return await JSONResponse({"status":"ok"})(scope,receive,send)
            if path=="/api/library/books":return await JSONResponse({"books":[book]})(scope,receive,send)
            if path=="/api/library/books/"+work_id:return await JSONResponse({"book":book})(scope,receive,send)
            if path=="/api/library/books/"+work_id+"/edition":return await JSONResponse(edition)(scope,receive,send)
            if path.endswith("/status") and path.startswith("/api/v1/reader/books/"):
                return await JSONResponse(status if state["registered"] else {"detail":"未登记"},status_code=200 if state["registered"] else 404)(scope,receive,send)
            if method in ("PUT","POST") and path.startswith("/api/v1/reader/"):
                raw=b""
                while True:
                    chunk=await receive();raw+=chunk.get("body",b"")
                    if not chunk.get("more_body"):break
                recorded.append((method,path,parse_qs(scope["query_string"].decode()),raw))
                if path=="/api/v1/reader/import" and method=="POST":state["registered"]=True;return await JSONResponse(status)(scope,receive,send)
                # User click may proceed to /job after confirmed registration, but fixture rejects all generation.
                return await JSONResponse({"detail":"隔离测试不执行真实合成"},status_code=409)(scope,receive,send)
            if path.endswith("/voices"):return await JSONResponse({"voices":[dict(voice_id="demo",id="demo",name="测试音色",status="active")]})(scope,receive,send)
            return await JSONResponse(fixtures(path,"idle"))(scope,receive,send)
        server=uvicorn.Server(uvicorn.Config(handler,lifespan="off",log_level="error",access_log=False));th=threading.Thread(target=lambda:server.run(sockets=[sk]),daemon=True);th.start()
        opener=urllib.request.build_opener(urllib.request.ProxyHandler({}));profile=work/"chrome"
        proc=subprocess.Popen([BROWSER,"--headless=new","--disable-gpu","--disable-background-networking","--no-first-run","--no-default-browser-check","--disable-extensions","--no-proxy-server","--mute-audio","--user-data-dir="+str(profile),"--remote-debugging-port=0","about:blank"],stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
        try:
            deadline=time.monotonic()+12
            while not (profile/"DevToolsActivePort").exists() and time.monotonic()<deadline:time.sleep(.05)
            port2=(profile/"DevToolsActivePort").read_text().splitlines()[0]
            tab=next(x for x in json.load(opener.open("http://127.0.0.1:"+port2+"/json/list",timeout=4)) if x["type"]=="page")
            with connect(tab["webSocketDebuggerUrl"],proxy=None,max_size=16000000) as ws:
                c=CDP(ws);c.call("Page.enable");c.call("Runtime.enable")
                c.call("Page.navigate",url=host+"/reader?book="+work_id)
                c.until("document.readyState==='complete' && document.body.textContent.includes('"+content+"')")
                c.until("document.querySelector('#svcStatus')?.title?.includes('已连接') || document.querySelector('#svcStatus')?.className?.includes('ok') || document.body.textContent.includes('已连接')")
                c.js("document.querySelector('#btnGen').click()")
                c.until("document.querySelector('#genPanel').classList.contains('open')")
                c.js("document.querySelector('#genNext').click()")
                end=time.monotonic()+8
                while not any(r[1]=="/api/v1/reader/import" for r in recorded) and time.monotonic()<end:time.sleep(.05)
                imports=[r for r in recorded if r[1]=="/api/v1/reader/import"]
                assert len(imports)==1 and imports[0][0]=="POST" and imports[0][2]==dict(canonical_ref=[work_id],expected_md5=[digest],expected_book_id=[content]) and imports[0][3]==b"",recorded
                assert not any(r[0]=="PUT" for r in recorded),recorded
                # Real browser input of an unmanaged temporary TXT derives v2 ID for preview; no permanent registration.
                c.js("document.querySelector('#genClose').click()")
                f=work/"preview.txt";f.write_text("第一章 预览\n    不同临时正文。",encoding="utf8");preview=bookid.parse_book_identity(f.read_text("utf8"))["book_id"]
                c.call("DOM.enable");doc=c.call("DOM.getDocument")["root"]["nodeId"];node=c.call("DOM.querySelector",nodeId=doc,selector="#fileInput")["nodeId"];c.call("DOM.setFileInputFiles",nodeId=node,files=[str(f)])
                c.until("document.body.textContent.includes('"+preview+"')")
                c.js("document.querySelector('#btnGen').click();document.querySelector('#genNext').click()")
                c.until("document.body.textContent.includes('生成持久语料前请先将书籍加入电子书库')")
                assert len([r for r in recorded if r[1]=="/api/v1/reader/import"])==1 and not any(r[0]=="PUT" for r in recorded)
                assert not c.errors,c.errors
                print("PASS actual reader click: one empty canonical POST, exact current v2 ID, no PUT; temporary TXT v2 preview gated; no production or generation.")
        finally:proc.terminate();proc.wait(timeout=12);server.should_exit=True;th.join(12);sk.close()
    return 0

if __name__=="__main__":
    if "--isolated" in sys.argv:raise SystemExit(exercise())
    unittest.main()

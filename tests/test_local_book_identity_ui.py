"""Real Chromium at workbench/manage/batch paths; fixture metadata only, no production or GPU."""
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

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT))
from tests.test_batch_progress_layout import BROWSER, CDP, fixtures

@unittest.skipUnless(BROWSER,"Chromium not installed")
class LocalBookIdentityBrowserTest(unittest.TestCase):
    def test_browser(self):
        r=subprocess.run([sys.executable,"-B",str(Path(__file__).resolve()),"--isolated"],encoding="utf8",errors="replace",capture_output=True,timeout=100)
        if r.returncode==77:self.skipTest(r.stdout.strip())
        self.assertEqual(r.returncode,0,r.stdout+"\n"+r.stderr)
        print(r.stdout.strip())


def exercise():
    try:
        import uvicorn
        from websockets.sync.client import connect
        from starlette.responses import JSONResponse,FileResponse,Response
    except ImportError as exc:print(exc);return 77
    current=[dict(id=f"work-{i}",work_id=f"work-{i}",book_id=f"bk_{i:032x}",tts_book_id=f"bk_{i:032x}",book_md5=f"{i+100:032x}",
                  title="同名测试书" if i in (1,18) else f"测试书 {i}",status="completed",complete=True,ready=True,registered=True,
                  total_chapters=4,crawled_chapters=4,word_count=200,has_original=True,created_at="2026-12-25T00:00:00",updated_at="2026-12-25T00:00:00") for i in range(1,19)]
    target=current[-1];target_id=target["book_id"];target_work=target["id"];target_md5=target["book_md5"]
    old_id="bk_"+"a"*32;different_id="bk_"+"b"*32;conflict_id="bk_"+"c"*32;legacy_id="bk_"+target_md5
    old=dict(book_id=old_id,book_md5="d"*32,name=target["title"],historical=True,registered=True,total=5)
    other=dict(book_id=different_id,book_md5=target_md5,name=target["title"],historical=True,retired=True,registered=True,total=4)
    legacy=dict(book_id=legacy_id,book_md5=target_md5,name=target["title"],historical=True,registered=True,total=4,
                same_current_book_id=target_id,same_current_work_id=target_work,same_content_evidence="legacy_id_geometry_v1")
    expired_id="bk_"+"7"*32
    expired=dict(book_id=expired_id,book_md5="8"*32,name=target["title"],historical=True,registered=True,total=4,
                 canonical_ref=target_work,superseded=True,superseded_by_book_id=target_id,superseded_by_work_id=target_work)
    pending=dict(state="pending",generation=2,attempts=1,last_error="模拟离线等待恢复",retry_at=100)
    shared=[]
    for b in current:
        for source in ("clean","reader","tts") if b is target else ("clean","reader"):
            shared.append(dict(id=source+":"+(b["book_id"] if source=="tts" else b["id"]),title=b["title"],book_id=b["book_id"],book_md5=b["book_md5"],
                               work_id=b["work_id"],canonical_ref=b["work_id"],historical=False,complete=True))
    for b in (old,other,legacy,expired):shared.append(dict(b,id="tts:"+b["book_id"],title=b["name"],complete=None))
    # Corrupt/unverified input never merges two contradictory digests or asserts clean absence without an ID.
    shared.extend([dict(id="reader:conflict",title="冲突",book_id=conflict_id,book_md5="e"*32,historical=False),
                   dict(id="tts:conflict",title="冲突",book_id=conflict_id,book_md5="f"*32,historical=True),
                   dict(id="reader:unknown",title="未知身份",book_id=None,book_md5=target_md5,historical=False)])
    batch_rows=[{**b,"name":b["title"],"canonical_ref":b["work_id"],"total":4} for b in current]
    history=[old,other,legacy,expired,{**batch_rows[-1],"historical":True}]
    manage=[dict(id=target_work,work_id=target_work,canonical_ref=target_work,book_id=target_id,book_md5=target_md5,name=target["title"],book_exists=True,fully_in_data=True),
            dict(id="missing-id",work_id="missing-id",canonical_ref="missing-id",name="无正文ID",book_exists=True,fully_in_data=True)]
    state={"dash_reads":0,"shared_reads":0,"worker_history":True,"missing":False,"sync_pending":True,"sync_reads":0};posts=[]
    async def isolated(scope,receive,send):
        path=scope["path"];method=scope["method"]
        if method!="GET":posts.append((method,path));return await JSONResponse({"error":"测试禁止写入"},status_code=405)(scope,receive,send)
        files={"/":ROOT/"web/index.html","/manage":ROOT/"reader_app/web/manage.html","/tts/batch":ROOT/"synthesis/web/batch.html","/pause-settings.js":ROOT/"web/static/pause-settings.js"}
        if path in files:return await FileResponse(files[path],headers={"Cache-Control":"no-store"})(scope,receive,send)
        for prefix,root in (("/static/",ROOT/"web/static"),("/tts/static/",ROOT/"synthesis/web")):
            if path.startswith(prefix):
                p=(root/path[len(prefix):]).resolve()
                if p.is_relative_to(root.resolve()) and p.is_file():return await FileResponse(p)(scope,receive,send)
                return await Response(status_code=404)(scope,receive,send)
        if path=="/api/dashboard":
            state["dash_reads"]+=1;await asyncio.sleep(.25)
            books=current[:-1] if state["missing"] else current
            return await JSONResponse(dict(books=books,tasks=[],stats=dict(book_count=len(books),completed=len(books))))(scope,receive,send)
        if path=="/api/local-books":
            state["shared_reads"]+=1
            rows=[dict(b,registration_sync=pending) if state["sync_pending"] and b.get("work_id")=="work-1" else b for b in shared]
            return await JSONResponse(dict(books=rows,book_md5s={},remaining=0))(scope,receive,send)
        if path=="/api/local-books/registration-sync":
            state["sync_reads"]+=1
            return await JSONResponse(dict(pending={"work-1":pending} if state["sync_pending"] else {}))(scope,receive,send)
        if path=="/api/library/state":return await JSONResponse(dict(books=manage,services=[],stats=dict(books=2,with_audio=0,services=0),settings={}))(scope,receive,send)
        if path=="/api/library/remote-availability":return await JSONResponse(dict(books={},scanning=False))(scope,receive,send)
        if path=="/api/v1/reader/books":
            rows=[dict(b,registration_sync=pending,registered=False) if state["sync_pending"] and b["work_id"]=="work-1" else b for b in batch_rows]
            return await JSONResponse(dict(books=rows,historical_books=history if state["worker_history"] else []))(scope,receive,send)
        if path.endswith("/chapters"):
            return await JSONResponse(dict(book_id=path.rsplit("/",2)[-2],directory_only=True,chapters=[dict(index=i,title=f"章节{i+1}",chars=50,sentences=4) for i in range(4)]))(scope,receive,send)
        if path.endswith("/status") and "/books/" in path:
            return await JSONResponse(dict(book_id=path.rsplit("/",2)[-2],coverage_variant_id="demo-s0100",coverage_profile="",chapters=[dict(index=i,coverage_known=True,coverage_chars=0,coverage_sentences=0) for i in range(4)]))(scope,receive,send)
        return await JSONResponse(fixtures(path,"idle"))(scope,receive,send)
    with tempfile.TemporaryDirectory(prefix="local-book-identity-ui-") as tmp:
        work=Path(tmp);sk=socket.socket();sk.bind(("127.0.0.1",0));port=sk.getsockname()[1]
        server=uvicorn.Server(uvicorn.Config(isolated,lifespan="off",log_level="error",access_log=False))
        th=threading.Thread(target=lambda:server.run(sockets=[sk]),daemon=True);th.start()
        host="http://127.0.0.1:"+str(port);opener=urllib.request.build_opener(urllib.request.ProxyHandler({}));profile=work/"chrome"
        proc=subprocess.Popen([BROWSER,"--headless=new","--disable-gpu","--disable-background-networking","--no-first-run","--no-default-browser-check",
                               "--disable-extensions","--no-proxy-server","--mute-audio","--user-data-dir="+str(profile),"--remote-debugging-port=0","about:blank"],stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
        try:
            deadline=time.monotonic()+12
            while not (profile/"DevToolsActivePort").exists() and time.monotonic()<deadline:time.sleep(.05)
            p=(profile/"DevToolsActivePort").read_text().splitlines()[0]
            tab=next(x for x in json.load(opener.open("http://127.0.0.1:"+p+"/json/list",timeout=4)) if x["type"]=="page")
            with connect(tab["webSocketDebuggerUrl"],proxy=None,max_size=16000000) as ws:
                c=CDP(ws);c.call("Page.enable");c.call("Runtime.enable");c.call("Emulation.setDeviceMetricsOverride",width=1280,height=800,deviceScaleFactor=1,mobile=False)
                def nav(path):c.call("Page.navigate",url=host+path);c.until("document.readyState==='complete'")
                def selector(s):return "document.querySelector("+json.dumps(s)+")"
                rows="[...document.querySelectorAll('[data-local-books=clean] .shared-row')]"
                targetrow=selector(f'[data-local-books="clean"] [data-shared-book-id="{target_id}"]')
                oldrow=selector(f'[data-local-books="clean"] [data-shared-book-id="{old_id}"]')
                card=selector(f'#bookList [data-id="{target_work}"]')
                status=selector('#libraryFocusStatus')
                nav('/#library');c.until("document.querySelectorAll('#bookList .book-card').length===18 && "+rows+".length===23")
                c.js("document.querySelector('[data-local-books=clean]').open=true")
                assert c.js(rows+".map(r=>r.querySelector('[data-clean-membership]').dataset.cleanMembership).join(',')") == ','.join(['absent']+['unknown']*4+['present']*18)
                assert c.js(targetrow+".textContent.includes('清洗书库/阅读库/合成书库 · 同名测试书') && "+targetrow+".textContent.includes('已在清洗书库')")
                assert c.js(oldrow+".textContent.includes('未在清洗书库') && "+oldrow+".textContent.includes('历史语料版本') && "+oldrow+".querySelector('button').disabled")
                assert c.js("[...document.querySelectorAll('[data-local-books=clean] .shared-row')].find(r=>r.textContent.includes('未知身份')).querySelector('button').disabled && document.querySelector('[data-local-books=clean] p').textContent.includes('待核对 4')")
                assert c.js("document.querySelectorAll('[data-shared-book-id="+json.dumps(target_id)+"]').length===1")
                assert c.js("document.querySelectorAll('[data-shared-book-id="+json.dumps(conflict_id)+"]').length===2 && "+rows+".filter(r=>r.dataset.sharedBookId=== "+json.dumps(conflict_id)+").every(r=>r.querySelector('button').disabled)")
                # Same MD5 without the exact server proof is related but must remain separate and read-only.
                otherrow=selector(f'[data-shared-book-id="{different_id}"]')
                assert c.js(otherrow+".textContent.includes('同MD5正文已收录 · 旧ID待核对') && "+otherrow+".textContent.includes('正文已退役') && "+otherrow+".querySelector('button').disabled")
                # Confirmed old-format identity becomes an alias of current, not a new selectable identity.
                assert c.js(targetrow+".textContent.includes('同正文旧ID语料 1') && "+targetrow+".querySelector('[data-legacy-book-id]').dataset.legacyBookId==="+json.dumps(legacy_id)+" && !"+selector(f'[data-shared-book-id="{legacy_id}"]'))
                assert c.js(targetrow+".querySelector('a').getAttribute('href').includes("+json.dumps(target_id)+")")
                assert c.js(targetrow+".querySelector('[data-expired-book-id]').dataset.expiredBookId==="+json.dumps(expired_id)+" && "+targetrow+".textContent.includes('同源过期修订 1') && !"+selector(f'[data-shared-book-id="{expired_id}"]'))
                pendingrow=selector(f'[data-shared-book-id="{current[0]["book_id"]}"]')
                assert c.js(pendingrow+".textContent.includes('新版本登记待重试') && "+pendingrow+".querySelector('[title=模拟离线等待恢复]')!==null")
                state["sync_pending"]=False
                deadline=time.monotonic()+13
                while state["sync_reads"]==0 and time.monotonic()<deadline:time.sleep(.1)
                c.until("!"+pendingrow+".textContent.includes('新版本登记待重试')")

                c.js(oldrow+".scrollIntoView({block:'center'})")
                if os.environ.get("LOCAL_BOOK_UI_SHOTS"):c.shot(Path(os.environ["LOCAL_BOOK_UI_SHOTS"])/"shared-grouped.png")
                # Workbench link uses exact ID, actual scroll and highlight. Search is cleared once on explicit navigation.
                c.js("(()=>{const i=document.querySelector('#searchInput');i.value='完全不存在';i.dispatchEvent(new Event('input',{bubbles:true}));})()")
                c.js(targetrow+".querySelector('a').click()")
                c.until(card+"?.classList.contains('is-library-target') && "+card+".getBoundingClientRect().top>=0 && "+card+".getBoundingClientRect().bottom<=innerHeight+1")
                assert c.js("document.querySelectorAll('.is-library-target').length===1 && document.querySelector('#searchInput').value==='' && "+status+".textContent.includes('已定位正文')")
                c.js("window.scrollTo(0,0)");before=state["dash_reads"]
                deadline=time.monotonic()+7
                while state["dash_reads"]==before and time.monotonic()<deadline:time.sleep(.1)
                time.sleep(.4);assert c.js("window.scrollY===0 && "+card+".classList.contains('is-library-target')"),"poll must not re-scroll"
                # A real manage action navigates through the actual rendered href, not a same-name search.
                nav('/manage');c.until("document.querySelectorAll('#books .book-card').length===2")
                link=selector(f'#books [data-id="{target_work}"] a[href*="book_id="]')
                assert c.js(link+".getAttribute('href').includes("+json.dumps(target_id)+") && "+link+".getAttribute('href').includes("+json.dumps(target_work)+")")
                assert c.js(selector('#books [data-id="missing-id"]')+".textContent.includes('正文 ID 待核对')")
                c.js(link+".click()")
                c.until(card+"?.classList.contains('is-library-target') && "+card+".getBoundingClientRect().top>=0 && "+card+".getBoundingClientRect().bottom<=innerHeight+1")
                if os.environ.get("LOCAL_BOOK_UI_SHOTS"):c.shot(Path(os.environ["LOCAL_BOOK_UI_SHOTS"])/"manage-target-highlight.png")
                c.call("Emulation.setDeviceMetricsOverride",width=390,height=844,deviceScaleFactor=1,mobile=True)
                nav('/#library');c.until("document.querySelectorAll('.is-library-target').length===0")
                nav('/#library?book_id='+target_id+'&work_id='+target_work);c.until(card+"?.classList.contains('is-library-target') && "+card+".getBoundingClientRect().top>=0 && "+card+".getBoundingClientRect().bottom<=innerHeight+1")
                if os.environ.get("LOCAL_BOOK_UI_SHOTS"):c.shot(Path(os.environ["LOCAL_BOOK_UI_SHOTS"])/"target-highlight-mobile.png")
                c.call("Emulation.setDeviceMetricsOverride",width=1280,height=800,deviceScaleFactor=1,mobile=False)
                nav('/#library?book_id='+old_id+'&work_id='+target_work);c.until(status+".textContent.includes('目标正文版本已变化')")
                assert c.js("document.querySelectorAll('.is-library-target').length===0")
                # Actual batch selector keeps historical rows separate and cannot select them; all-select stays 18 current only.
                state["sync_pending"]=True
                nav('/tts/batch');c.until("document.querySelectorAll('#localBook input[data-book-check]').length===18")
                c.js("document.querySelector('input[name=bookSource][value=local]').click()")
                c.until("!document.querySelector('#historicalBookPanel').hidden && document.querySelectorAll('[data-historical-book-id]').length===4")
                c.js("document.querySelector('#historicalBookPanel').open=true")
                assert c.js("document.querySelectorAll('#historicalBookList input').length===0 && "+selector(f'[data-historical-book-id="{old_id}"]')+".textContent.includes('不可选')")
                assert c.js(selector(f'[data-historical-book-id="{expired_id}"]')+".textContent.includes('已过期修订') && document.querySelector('#localBook').textContent.includes('新版本登记待重试')")
                before=state["sync_reads"];state["sync_pending"]=False;deadline=time.monotonic()+13
                while state["sync_reads"]==before and time.monotonic()<deadline:time.sleep(.1)
                c.until("!document.querySelector('#localBook').textContent.includes('新版本登记待重试')")

                assert c.js("document.querySelectorAll('#localBook [data-book-check]').length===18 && !document.querySelector('#localBook').textContent.includes("+json.dumps(old_id)+")")
                c.js("document.querySelector('#allLocalBooks').click()")
                c.until("document.querySelectorAll('#localBook [data-book-check]:checked').length===18")
                if os.environ.get("LOCAL_BOOK_UI_SHOTS"):
                    c.js("document.querySelector('#historicalBookPanel').scrollIntoView({block:'center'})");c.shot(Path(os.environ["LOCAL_BOOK_UI_SHOTS"])/"batch-history.png")
                state["worker_history"]=False;nav('/tts/batch');c.until("document.querySelectorAll('#localBook input[data-book-check]').length===18")
                assert c.js("document.querySelector('#historicalBookPanel').hidden")
                assert not posts and not c.errors,(posts,c.errors)
                print("PASS: 23 groups: exact ID merges three origins, same-name/same-MD5 other IDs stay separate, history/unknown/conflict sorted before 18 current, safe disabled actions; exact workbench/manage navigation, scroll/highlight and no poll jump, missing ID/old version, 18 current all-select + 4 read-only history; exact superseded work identity and pending status refreshed through lightweight polling, proven old ID grouped and unverified same MD5 separate, old API compatibility; no write requests.")
        finally:
            proc.terminate();proc.wait(timeout=12);server.should_exit=True;th.join(12);sk.close()
    return 0

if __name__=="__main__":
    if "--isolated" in sys.argv:raise SystemExit(exercise())
    unittest.main()

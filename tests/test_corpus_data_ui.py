"""Real Chromium interaction with a local inventory API fixture. Never deletes real data."""
from pathlib import Path
import hashlib
import json
import os
import socket
import subprocess
import tempfile
import threading
import time
import unittest
import urllib.request

from tests.test_batch_progress_layout import CDP, BROWSER, fixtures
from fastapi import FastAPI, Request, HTTPException
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from websockets.sync.client import connect
import uvicorn

ROOT=Path(__file__).resolve().parents[1]
URL="/api/local-books/corpus-data"


def book(i):
    digest=hashlib.md5(f"fixture-book-{i}".encode()).hexdigest()
    orphan=i in {0,1,5,50}
    unknown=i==3
    return dict(book_id="bk_"+digest,book_md5=digest,name=f"合成测试书 {i}",work_id="" if orphan else "work-"+str(i),
        reference_status="orphan" if orphan else ("unknown" if unknown else ("same_content" if i==4 else "current")),
        reader_reference=None if unknown else (False if orphan else True),
        cleaning_reference=None if unknown else (False if orphan else i%2==0),
        eligible=orphan or i in {2,3,4},default_selected=i in {0,1,2,3,4,50},
        associated_parts=None if unknown else 100+i,associated_assets=20+i,protected_assets=5,
        removable_assets=15+i,published_parts=50+i,pending_parts=50)


@unittest.skipUnless(BROWSER,"Chromium not installed")
class CorpusDataUITest(unittest.TestCase):
    def test_browser_list_preview_confirm_result_and_unknown_state(self):
        rows=[book(i) for i in range(55)]
        rows[0].update(cleaning_relation="none",reader_relation="none")
        rows[4].update(cleaning_reference=False,reader_reference=False,
                       cleaning_relation="same_content",reader_relation="none")
        rows[6].update(reference_status="same_source",cleaning_reference=False,reader_reference=False,
                       cleaning_relation="same_source",reader_relation="same_source",
                       eligible=True,default_selected=False,associated_parts=0,associated_assets=0)
        rows[10].update(reference_status="unknown",cleaning_reference=False,reader_reference=False,
                        cleaning_relation="same_source",reader_relation="none",eligible=False,default_selected=False,
                        associated_parts=0,associated_assets=0)
        rows[11].update(reference_status="same_source",cleaning_reference=False,reader_reference=False,
                        cleaning_relation="same_source",reader_relation="unknown",eligible=True,default_selected=False)
        rows[12].update(reference_status="same_source",cleaning_reference=False,reader_reference=False,
                        cleaning_relation="same_source",reader_relation="none",eligible=True,default_selected=True)
        rows[7].update(reference_status="unknown",cleaning_reference=False,reader_reference=None,
                       cleaning_relation="historical",reader_relation="unknown",eligible=False)
        rows[8].update(cleaning_relation="direct",reader_relation="direct")
        # A contradictory service response must not make source-matched history
        # an orphan just because direct-reference booleans are false.
        rows[9].update(reference_status="orphan",cleaning_reference=False,reader_reference=False,
                       cleaning_relation="same_source",reader_relation="none",
                       eligible=True,default_selected=True)
        ids={i:r["book_id"] for i,r in enumerate(rows)}
        gets=[];previews=[];deletes=[]
        controls=dict(blocked=False,preview_changed=False,unknown=False,aggregate=True)
        delete_started=threading.Event();delete_release=threading.Event()
        app=FastAPI()
        app.mount("/tts/static",StaticFiles(directory=ROOT/"synthesis/web"),name="tts-static")
        app.mount("/static",StaticFiles(directory=ROOT/"web/static"),name="shared-static")
        @app.get("/tts/batch")
        def batch_page():return FileResponse(ROOT/"synthesis/web/batch.html",media_type="text/html")
        @app.get("/api/v1/reader/books")
        def batch_books():
            current=dict(book(2),tts_book_id=ids[2],work_id="current",canonical_ref="current",complete=True,registered=True,total=1,historical=False)
            history=[dict(r,tts_book_id=ids[2],complete=True,registered=True,total=1,historical=True)
                     for r in rows if r["book_id"] in {ids[4],ids[50]}]
            # Mislabelled current duplicate must never acquire cleanup.
            history.append(dict(current,historical=True))
            return dict(books=[current],historical_books=history)

        @app.get("/tts/corpus")
        def page():return FileResponse(ROOT/"synthesis/web/corpus.html",media_type="text/html")

        @app.get("/api/v1/reader/corpus")
        def overview(directory_only:bool=False):
            return dict(books=[],book_count=0,voice_count=0,directory_only=directory_only,stats_known=not directory_only)

        @app.get(URL)
        def listing(page:int=1,page_size:int=50,book_id:str=""):
            gets.append((page,page_size,book_id))
            start=(page-1)*page_size
            matching=[r for r in rows if not book_id or r["book_id"]==book_id]
            return dict(books=matching[start:start+page_size],page=page,page_size=page_size,total=len(matching),active_blocked=controls["blocked"])

        @app.post(URL+"/preview")
        async def preview(req:Request):
            data=await req.json();previews.append(data)
            items=[]
            for ident in data["book_ids"]:
                row=next(r for r in rows if r["book_id"]==ident)
                items.append(dict(row,token="preview-"+ident,reader_token="reader-"+ident,
                                  eligible=row["eligible"] and not controls["preview_changed"],
                                  reason="引用已变化，需刷新" if controls["preview_changed"] else "仅删除无引用登记"))
            response=dict(items=items,eligible=all(r["eligible"] for r in items))
            if controls["aggregate"]:
                response["totals"]=dict(associated_parts=sum(r["associated_parts"] for r in items),
                                       associated_assets=27,protected_assets=6,removable_assets=21)
            return response

        @app.post(URL+"/delete")
        async def delete(req:Request):
            payload=await req.json();deletes.append(payload)
            delete_started.set()
            if not delete_release.wait(12):raise RuntimeError("fixture delete gate timeout")
            assert payload["confirm"] is True
            assert all(r["token"]=="preview-"+r["book_id"] and r["reader_token"]=="reader-"+r["book_id"] for r in payload["items"])
            if controls["unknown"]:
                raise HTTPException(503,"模拟连接异常，结果未知")
            result=[]
            for i,r in enumerate(payload["items"]):
                actual=next(x for x in rows if x["book_id"]==r["book_id"])
                assert actual["book_md5"]==r["book_md5"] and actual["work_id"]==r["work_id"]
                if i==0:
                    rows.remove(actual);result.append(dict(book_id=r["book_id"],name=actual["name"],completed=True,reason="已删除模拟登记",
                        removed_keys=14,removed_assets=11,retained_assets=5,removed_packs=7,removed_bytes=1024,preserved_quality_records=3))
                else:result.append(dict(book_id=r["book_id"],name=actual["name"],completed=False,reason="preview_changed：共享关系变动"))
            return dict(items=result,completed=all(r["completed"] for r in result))

        @app.get("/{path:path}")
        def default_get(path:str):return fixtures("/"+path,"idle")

        with tempfile.TemporaryDirectory(prefix="corpus-data-ui-") as tmp:
            profile=Path(tmp)/"browser"
            sk=socket.socket();sk.bind(("127.0.0.1",0))
            server=uvicorn.Server(uvicorn.Config(app,lifespan="off",log_level="error",access_log=False))
            th=threading.Thread(target=lambda:server.run(sockets=[sk]),daemon=True);th.start()
            base="http://127.0.0.1:"+str(sk.getsockname()[1]);op=urllib.request.build_opener(urllib.request.ProxyHandler({}))
            proc=subprocess.Popen([BROWSER,"--headless=new","--disable-gpu","--disable-background-networking","--disable-extensions",
                "--no-first-run","--no-default-browser-check","--no-proxy-server","--mute-audio",
                "--user-data-dir="+str(profile),"--remote-debugging-port=0","about:blank"],stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
            try:
                deadline=time.monotonic()+12
                while not (profile/"DevToolsActivePort").exists() and time.monotonic()<deadline:time.sleep(.05)
                port=(profile/"DevToolsActivePort").read_text().splitlines()[0]
                tab=next(v for v in json.load(op.open("http://127.0.0.1:"+port+"/json/list",timeout=5)) if v["type"]=="page")
                with connect(tab["webSocketDebuggerUrl"],proxy=None) as ws:
                    c=CDP(ws);c.call("Runtime.enable");c.call("Page.enable");c.call("Page.navigate",url=base+"/tts/corpus")
                    c.until("document.querySelector('#overviewHint')?.innerText.includes('还没有')")
                    self.assertEqual(gets,[],"data listing must not run on corpus page load")
                    def click(id):c.js("document.querySelector("+json.dumps("#"+id)+").click()")
                    def check(i):return f'document.querySelector({json.dumps("[data-corpus-data-book=\""+ids[i]+"\"]")})'
                    def chosen():return c.js("Array.from(document.querySelectorAll('[data-corpus-data-book]:checked')).map(e=>e.dataset.corpusDataBook)")
                    click("viewCorpusDataBtn")
                    c.until("document.querySelectorAll('[data-corpus-data-book]').length===50")
                    self.assertEqual(set(chosen()),{ids[0],ids[1]})
                    self.assertTrue(c.js(check(2)+".disabled && "+check(3)+".disabled && !"+check(4)+".disabled"))
                    self.assertFalse(c.js(check(4)+".checked"),"verified same-content old ID is manual-only")
                    self.assertIn("清洗库：同正文旧ID（非直接引用）",c.js(check(4)+".closest('tr').innerText"))
                    self.assertIn("清洗库：同源旧分句（非直接引用）",c.js(check(6)+".closest('tr').innerText"))
                    self.assertIn("清洗库：历史关联（非直接引用）",c.js(check(7)+".closest('tr').innerText"))
                    self.assertIn("阅读库：待核实",c.js(check(7)+".closest('tr').innerText"))
                    self.assertIn("清洗库：直接引用",c.js(check(8)+".closest('tr').innerText"))
                    self.assertIn("有匹配（旧接口未区分直接引用）",c.js(check(2)+".closest('tr').innerText"))
                    self.assertIn("清洗库：无引用",c.js(check(0)+".closest('tr').innerText"))
                    self.assertFalse(c.js(check(6)+".disabled || "+check(6)+".checked"))
                    self.assertIn("只允许手动勾选",c.js(check(6)+".closest('tr').innerText"))
                    self.assertTrue(c.js(check(7)+".disabled && "+check(9)+".disabled && "+check(10)+".disabled && "+check(11)+".disabled && "+check(12)+".disabled"))
                    c.js(check(6)+".click()")
                    self.assertIn(ids[6],chosen())
                    c.js(check(6)+".click()")
                    self.assertNotIn(ids[6],chosen())

                    self.assertNotIn(ids[3],chosen())
                    self.assertIn("5 条尚未加载",c.js("document.querySelector('#corpusDataPageInfo').innerText"))
                    # Unknown counts not coerced to zero.
                    self.assertIn("—",c.js(check(3)+".closest('tr').innerText"))
                    c.js(check(1)+".click()")
                    click("corpusDataMore")
                    c.until("document.querySelectorAll('[data-corpus-data-book]').length===55")
                    self.assertEqual(set(chosen()),{ids[0],ids[50]})
                    click("corpusDataRefresh")
                    c.until("document.querySelectorAll('[data-corpus-data-book]').length===50")
                    self.assertEqual(set(chosen()),{ids[0]})
                    click("corpusDataMore")
                    c.until("document.querySelectorAll('[data-corpus-data-book]').length===55")
                    self.assertEqual(set(chosen()),{ids[0],ids[50]})
                    self.assertEqual(deletes,[])
                    # Explicit preview, cancel, stale selection invalidates exact tokens.
                    click("corpusDataPrepare");c.until("!document.querySelector('#corpusDataConfirm').disabled")
                    self.assertEqual(set(previews[-1]["book_ids"]),{ids[0],ids[50]})
                    self.assertIn("去重独立资产 27",c.js("document.querySelector('#corpusDataPreview').innerText"))
                    click("corpusDataCancelPreview");self.assertEqual(deletes,[])
                    click("corpusDataPrepare");c.until("!document.querySelector('#corpusDataConfirm').disabled")
                    c.js(check(0)+".click()")
                    self.assertTrue(c.js("document.querySelector('#corpusDataConfirm').hidden && document.querySelector('#corpusDataConfirm').disabled"))
                    c.js(check(0)+".click()")
                    controls["preview_changed"]=True
                    click("corpusDataPrepare");c.until("document.querySelector('#corpusDataPreview').innerText.includes('预览未通过')")
                    self.assertTrue(c.js("document.querySelector('#corpusDataConfirm').disabled"))
                    click("corpusDataCancelPreview");controls["preview_changed"]=False;controls["aggregate"]=False
                    click("corpusDataPrepare");c.until("!document.querySelector('#corpusDataConfirm').disabled")
                    self.assertIn("关联总条数 250",c.js("document.querySelector('#corpusDataPreview').innerText"))
                    self.assertIn("未提供跨书去重合计",c.js("document.querySelector('#corpusDataPreview').innerText"))
                    click("corpusDataConfirm")
                    self.assertTrue(delete_started.wait(2))
                    self.assertTrue(c.js("document.querySelector('#corpusDataClose').disabled && document.querySelector('#corpusDataRefresh').disabled && document.querySelector('#corpusDataConfirm').disabled"))
                    click("corpusDataConfirm")
                    self.assertEqual(len(deletes),1)
                    delete_release.set()
                    c.until("document.querySelector('#corpusDataResult').innerText.includes('preview_changed') && !document.querySelector('#corpusDataRefresh').disabled")
                    self.assertEqual(len(deletes),1)
                    self.assertIn("部分完成",c.js("document.querySelector('#corpusDataResult').innerText"))
                    self.assertIn("回收资产 11",c.js("document.querySelector('#corpusDataResult').innerText"))
                    self.assertIn("保留共享/受保护资产 5",c.js("document.querySelector('#corpusDataResult').innerText"))
                    self.assertFalse(c.js("!!"+check(0)))
                    # Explicitly rejected remaining item is not quietly selected again.
                    click("corpusDataMore")
                    c.until("!!"+check(50))
                    self.assertFalse(c.js(check(50)+".checked"))
                    self.assertEqual(chosen(),[])
                    controls["blocked"]=True;click("corpusDataRefresh")
                    c.until("document.querySelector('#corpusDataNotice').innerText.includes('暂不能删除') && !document.querySelector('#corpusDataRefresh').disabled")
                    c.js(check(5)+".click()")
                    self.assertTrue(c.js("document.querySelector('#corpusDataPrepare').disabled"))
                    controls["blocked"]=False;click("corpusDataRefresh")
                    c.until("document.querySelector('#corpusDataNotice').hidden && !document.querySelector('#corpusDataPrepare').disabled")
                    controls["unknown"]=True
                    click("corpusDataPrepare");c.until("!document.querySelector('#corpusDataConfirm').disabled")
                    click("corpusDataConfirm")
                    c.until("document.querySelector('#corpusDataResult').innerText.includes('结果未确认')")
                    self.assertEqual(len(deletes),2)
                    self.assertTrue(c.js("document.querySelector('#corpusDataPrepare').disabled"))
                    click("corpusDataPrepare");self.assertEqual(len(deletes),2)
                    click("corpusDataRefresh")
                    c.until("!document.querySelector('#corpusDataRefresh').disabled")
                    self.assertEqual(chosen(),[],"unknown write must not reselect attempted identities")
                    # Narrow viewport: table scrolls independently, controls visible.
                    c.call("Emulation.setDeviceMetricsOverride",width=390,height=844,deviceScaleFactor=1,mobile=True)
                    self.assertTrue(c.js("(()=>{let t=document.querySelector('.data-table-scroll');return t.scrollWidth>t.clientWidth})()"))
                    click("corpusDataClose");c.until("!document.querySelector('#corpusDataDialog').open")
                    c.call("Emulation.clearDeviceMetricsOverride")
                    # ACTUAL batch history link -> the same page/modal -> exact
                    # historical ID, not its normalized alias/current book.
                    controls["unknown"]=False
                    c.call("Page.navigate",url=base+"/tts/batch")
                    c.until("document.querySelectorAll('[data-history-cleanup-id]').length===2")
                    c.js("document.querySelector('#historicalBookPanel summary').click()")
                    link="document.querySelector("+json.dumps('[data-history-cleanup-id="'+ids[4]+'"]')+")"
                    self.assertIn("cleanup_book_id="+ids[4],c.js(link+".href"))
                    self.assertFalse(c.js("!!document.querySelector("+json.dumps('[data-history-cleanup-id="'+ids[2]+'"]')+")"))
                    c.js(link+".click()")
                    c.until("location.pathname==='/tts/corpus' && document.querySelector('#corpusDataDialog').open && document.querySelectorAll('[data-corpus-data-book]').length===1")
                    self.assertEqual(chosen(),[ids[4]])
                    self.assertEqual(gets[-1][2],ids[4])
                    self.assertEqual(len(deletes),2,"click history deletion never submits deletion")
                    self.assertIn("指定的历史登记",c.js("document.querySelector('#corpusDataTarget').innerText"))
                    click("corpusDataPrepare");c.until("!document.querySelector('#corpusDataConfirm').disabled")
                    self.assertEqual(previews[-1]["book_ids"],[ids[4]])
                    click("corpusDataConfirm")
                    c.until("document.querySelector('#corpusDataResult').innerText.includes('删除完成') && !document.querySelector('#corpusDataRefresh').disabled")
                    self.assertEqual(len(deletes),3)
                    self.assertEqual([r["book_id"] for r in deletes[-1]["items"]],[ids[4]])
                    c.js("document.querySelector('#corpusDataReturnBatch').click()")
                    c.until("location.pathname==='/tts/batch' && document.querySelectorAll('[data-history-cleanup-id]').length===1")
                    self.assertFalse(c.js("!!document.querySelector("+json.dumps('[data-history-cleanup-id="'+ids[4]+'"]')+")"))
                    # An exact URL to the current/protected registration is
                    # harmless: one ineligible record, no default choice.
                    c.call("Page.navigate",url=base+"/tts/corpus?cleanup_book_id="+ids[2]+"&from=batch")
                    c.until("document.querySelector('#corpusDataDialog').open && document.querySelectorAll('[data-corpus-data-book]').length===1")
                    self.assertEqual(chosen(),[])
                    self.assertTrue(c.js(check(2)+".disabled && document.querySelector('#corpusDataPrepare').disabled"))
                    self.assertEqual(len(deletes),3)
                    # Exact history target also requires explicit manual
                    # selection for the rigorously verified same-source scope.
                    c.call("Page.navigate",url=base+"/tts/corpus?cleanup_book_id="+ids[6]+"&from=batch")
                    c.until("document.querySelector('#corpusDataDialog').open && document.querySelectorAll('[data-corpus-data-book]').length===1")
                    self.assertEqual(chosen(),[])
                    self.assertFalse(c.js(check(6)+".disabled"))
                    c.js(check(6)+".click()")
                    self.assertEqual(chosen(),[ids[6]])
                    click("corpusDataPrepare");c.until("!document.querySelector('#corpusDataConfirm').disabled")
                    self.assertEqual(previews[-1]["book_ids"],[ids[6]])
                    click("corpusDataCancelPreview");self.assertEqual(len(deletes),3)
                    # Future large inventory: at most 100 defaults selected,
                    # loaded remainder visible and selectable only in batches.
                    for i in range(100,220):
                        rows.append(dict(book(i),work_id="",reference_status="orphan",reader_reference=False,
                                         cleaning_reference=False,eligible=True,default_selected=True))
                    click("corpusDataShowAll")
                    c.until("document.querySelectorAll('[data-corpus-data-book]').length===50")
                    for _ in range(4):
                        if c.js("document.querySelector('#corpusDataMore').hidden"):break
                        before=c.js("document.querySelectorAll('[data-corpus-data-book]').length")
                        click("corpusDataMore")
                        c.until("document.querySelectorAll('[data-corpus-data-book]').length>"+str(before))
                    self.assertEqual(len(chosen()),100)
                    self.assertTrue(c.js("document.querySelector('#corpusDataAll').indeterminate"))
                    self.assertIn("100 / 100 本",c.js("document.querySelector('#corpusDataSelection').innerText"))
                    c.js("Array.from(document.querySelectorAll('[data-corpus-data-book]')).find(x=>!x.checked&&!x.disabled).click()")
                    self.assertEqual(len(chosen()),100)
                    self.assertIn("最多确认删除100本",c.js("document.querySelector('#corpusDataError').innerText"))
                    self.assertEqual(len(deletes),3)
                    self.assertFalse(c.errors,c.errors)
            finally:
                delete_release.set();proc.terminate();proc.wait(timeout=12);server.should_exit=True;th.join(10);sk.close()


    def test_progressive_verification_does_not_block_or_reselect(self):
        # Exact route contract: metadata is cheap, verification is deliberately
        # slow, and can return changed or unavailable identity. No actual writes.
        rows={i:book(i) for i in (0,1,2,3,4,5)}
        rows[5]["default_selected"]=True
        ids={i:r["book_id"] for i,r in rows.items()}
        gates={i:threading.Event() for i in (0,1)}
        state_lock=threading.Lock()
        calls=[];verification_inflight=0;peak_inflight=0
        previews=[]
        app=FastAPI()
        app.mount("/tts/static",StaticFiles(directory=ROOT/"synthesis/web"),name="tts-static")
        app.mount("/static",StaticFiles(directory=ROOT/"web/static"),name="shared-static")

        def directory_row(i):
            row=dict(rows[i])
            if i==5:return row
            row.update(eligible=False,default_selected=False,counts_pending=True)
            row["associated_parts"]=row["associated_assets"]=row["protected_assets"]=None
            row["published_parts"]=row["pending_parts"]=row["legacy_parts"]=None
            if i!=2:
                row.update(reference_status="verifying",verification_pending=True,
                           reader_reference=None,cleaning_reference=None)
            return row

        @app.get("/tts/corpus")
        def corpus_page():return FileResponse(ROOT/"synthesis/web/corpus.html",media_type="text/html")

        @app.get("/api/v1/reader/corpus")
        def overview(directory_only:bool=False):
            return dict(books=[],book_count=0,voice_count=0,directory_only=directory_only,stats_known=not directory_only)

        @app.get(URL)
        def listing(page:int=1,page_size:int=50,book_id:str="",verify:int=0):
            nonlocal verification_inflight,peak_inflight
            if not verify:
                data=[directory_row(i) for i in (5,0,2,1,3,4) if not book_id or ids[i]==book_id]
                return dict(books=data,total=len(data),page=page,page_size=page_size,active_blocked=False)
            i=next(i for i in ids if ids[i]==book_id)
            with state_lock:
                calls.append(i);verification_inflight+=1
                peak_inflight=max(peak_inflight,verification_inflight)
                # Capture a stale response before the gate: reopening the
                # dialog must never apply this old result to a new generation.
                outcome=dict(rows[i],verification_pending=False,counts_pending=False)
            try:
                if i in gates and not gates[i].wait(15):raise RuntimeError("verification fixture gate timeout")
                if i==3:raise HTTPException(503,"模拟后台核查失败")
                if i==4:outcome["book_md5"]="a"*32
                return dict(books=[outcome],total=1,page=1,page_size=50,active_blocked=False)
            finally:
                with state_lock:verification_inflight-=1

        @app.post(URL+"/preview")
        async def preview(req:Request):
            payload=await req.json();previews.append(payload)
            items=[dict(rows[i],token="preview-"+ids[i],reader_token="reader-"+ids[i]) for i in rows if ids[i] in payload["book_ids"]]
            return dict(items=items,eligible=True)

        @app.get("/{path:path}")
        def default_get(path:str):return fixtures("/"+path,"idle")

        def wait_call(i,n=1):
            deadline=time.monotonic()+5
            while time.monotonic()<deadline:
                with state_lock:
                    if calls.count(i)>=n:return
                time.sleep(.01)
            self.fail(f"verification calls {calls}; expected {i} #{n}")

        with tempfile.TemporaryDirectory(prefix="corpus-verification-ui-") as tmp:
            profile=Path(tmp)/"browser"
            sk=socket.socket();sk.bind(("127.0.0.1",0))
            server=uvicorn.Server(uvicorn.Config(app,lifespan="off",log_level="error",access_log=False))
            th=threading.Thread(target=lambda:server.run(sockets=[sk]),daemon=True);th.start()
            base="http://127.0.0.1:"+str(sk.getsockname()[1]);op=urllib.request.build_opener(urllib.request.ProxyHandler({}))
            proc=subprocess.Popen([BROWSER,"--headless=new","--disable-gpu","--disable-background-networking","--disable-extensions",
                "--no-first-run","--no-default-browser-check","--no-proxy-server","--mute-audio",
                "--user-data-dir="+str(profile),"--remote-debugging-port=0","about:blank"],stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
            try:
                deadline=time.monotonic()+12
                while not (profile/"DevToolsActivePort").exists() and time.monotonic()<deadline:time.sleep(.05)
                port=(profile/"DevToolsActivePort").read_text().splitlines()[0]
                tab=next(v for v in json.load(op.open("http://127.0.0.1:"+port+"/json/list",timeout=5)) if v["type"]=="page")
                with connect(tab["webSocketDebuggerUrl"],proxy=None) as ws:
                    c=CDP(ws);c.call("Runtime.enable");c.call("Page.enable");c.call("Page.navigate",url=base+"/tts/corpus")
                    c.until("document.querySelector('#overviewHint')?.innerText.includes('还没有')")
                    def click(ident):c.js("document.querySelector("+json.dumps("#"+ident)+").click()")
                    def check(i):return 'document.querySelector('+json.dumps('[data-corpus-data-book="'+ids[i]+'"]')+')'
                    def chosen():return c.js("Array.from(document.querySelectorAll('[data-corpus-data-book]:checked')).map(e=>e.dataset.corpusDataBook)")
                    start=time.perf_counter()
                    click("viewCorpusDataBtn")
                    c.until("document.querySelectorAll('[data-corpus-data-book]').length===6")
                    elapsed=(time.perf_counter()-start)*1000
                    self.assertLess(elapsed,1000)
                    self.assertEqual(chosen(),[ids[5]])
                    self.assertTrue(c.js(check(0)+".disabled && "+check(1)+".disabled"))
                    self.assertIn("后台加载",c.js(check(0)+".closest('tr').innerText"))
                    self.assertIn("—",c.js(check(0)+".closest('tr').innerText"))
                    wait_call(0)
                    self.assertFalse(gates[0].is_set())
                    # Verified rows are usable while background proof is in
                    # flight, and preview freezes its exact selection.
                    click("corpusDataPrepare")
                    c.until("!document.querySelector('#corpusDataConfirm').disabled")
                    self.assertEqual(previews[-1]["book_ids"],[ids[5]])
                    gates[0].set()
                    time.sleep(.15)
                    self.assertEqual(calls,[0])
                    self.assertEqual(chosen(),[ids[5]])
                    click("corpusDataCancelPreview")
                    wait_call(1)
                    c.until(check(0)+".checked")
                    self.assertEqual(set(chosen()),{ids[0],ids[5]})
                    # User unchecks all while a second row is still pending.
                    click("corpusDataAll")
                    self.assertEqual(chosen(),[])
                    click("corpusDataClose")
                    c.until("!document.querySelector('#corpusDataDialog').open")
                    # Old response captured earlier was eligible. New state is
                    # protected and must override it only after fresh proof.
                    rows[1].update(reference_status="current",reader_reference=True,eligible=False,default_selected=False)
                    click("viewCorpusDataBtn")
                    c.until("document.querySelectorAll('[data-corpus-data-book]').length===6")
                    self.assertEqual(chosen(),[])
                    self.assertTrue(c.js(check(1)+".disabled"))
                    self.assertEqual(calls,[0,0,1])
                    gates[1].set()
                    c.until("document.querySelector('#corpusDataCount').innerText.includes('核查未完成 2 条') && !document.querySelector('#corpusDataCount').innerText.includes('后台核查')")
                    self.assertEqual(chosen(),[])
                    self.assertTrue(c.js(check(1)+".disabled && "+check(3)+".disabled && "+check(4)+".disabled"))
                    self.assertIn("当前书目",c.js(check(1)+".closest('tr').innerText"))
                    self.assertIn("核查未完成",c.js(check(3)+".closest('tr').innerText"))
                    self.assertIn("登记已变化",c.js(check(4)+".closest('tr').innerText"))
                    self.assertIn("102",c.js(check(2)+".closest('tr').innerText"))
                    self.assertEqual(calls[-1],2,"historical proof before current-only counts")
                    self.assertEqual(peak_inflight,1)
                    self.assertFalse(c.errors,c.errors)
                    print(f"progressive six-book Chromium directory: {elapsed:.1f}ms, peak verify requests {peak_inflight}; delayed gate, preview and reopen verified")
            finally:
                for gate in gates.values():gate.set()
                proc.terminate();proc.wait(timeout=12);server.should_exit=True;th.join(10);sk.close()


# The second browser test exercises the actual authority, local worker,
# internal proof, SQLite and exact file cleanup in TEMP, no fixture POSTs.
from tests.test_tts_canonical_snapshot import CanonicalSnapshotTests as _SnapshotFixture

@unittest.skipUnless(BROWSER,"Chromium not installed")
class ActualCorpusDataBrowserTest(unittest.TestCase):
    setUp=_SnapshotFixture.setUp
    identity=_SnapshotFixture.identity
    ingest=_SnapshotFixture.ingest

    def test_live_gateway_history_to_actual_confirmed_cleanup_in_temp(self):
        from unittest.mock import patch
        from novel_tts.api.reader import router
        from ebook_crawler.config import Settings
        from ebook_crawler.service import LibraryService
        from ebook_crawler.server import AdminServer,AdminHandler
        lib=self.lib
        orphan=lib.import_text_book("orphan-fixture.txt",self.raw,name="未引用测试书")
        orphan_id=orphan["book_id"]
        authority=self.root/"authority"
        svc=LibraryService(Settings(data_dir=authority,web_dir=ROOT/"web"),start_workers=False)
        self.addCleanup(svc.shutdown)
        current=svc.canonical_import(self.new.decode("utf8"),"当前测试书",source="migration")
        current_id=self.ingest(self.new,canonical_ref=current["work_id"])["book_id"]
        # Exact historical registration (older geometry-only ID), separate
        # local source but same ordered canonical prose. Current SQL survives.
        legfile=self.root/"novels"/"history-fixture.txt";legfile.write_bytes(self.new)
        chapters=lib.book_import.chapters_for_register(lib.book_import.parse_book(self.new.decode("utf8")))
        history_id="bk_"+self.identity(self.new)[0]
        lib.register(history_id,"历史测试书",chapters,total=len(chapters),source_novel_id=lib._novel_id(legfile))
        self.assertNotEqual(history_id,current_id)
        # Same exact original source, different old sentence geometry.
        # This independent app-owned file must be selectable manually only.
        splitfile=self.root/"novels"/"different-old-split-fixture.txt"
        splitfile.write_bytes(current["text"].encode("utf8"))
        split_chapters=json.loads(json.dumps(chapters))
        split_chapters[0]["sentences"][0]=split_chapters[0]["sentences"][0][:-1]
        splitid="bk_"+lib.identity.book_md5({str(c["index"]):c for c in split_chapters})
        lib.register(splitid,"同源旧分句测试书",split_chapters,total=len(split_chapters),source_novel_id=lib._novel_id(splitfile))
        self.assertNotIn(splitid,{history_id,current_id,orphan_id})
        app=FastAPI();app.include_router(router)
        app.mount("/tts/static",StaticFiles(directory=ROOT/"synthesis/web"),name="tts-static")
        @app.get("/tts/batch")
        def batch():return FileResponse(ROOT/"synthesis/web/batch.html",media_type="text/html")
        @app.get("/tts/corpus")
        def corpus():return FileResponse(ROOT/"synthesis/web/corpus.html",media_type="text/html")
        @app.get("/{path:path}")
        def default_get(path:str):return fixtures("/"+path,"idle")
        sock=socket.socket();sock.bind(("127.0.0.1",0));port=sock.getsockname()[1]
        worker=uvicorn.Server(uvicorn.Config(app,host="127.0.0.1",port=port,log_level="error",lifespan="off"))
        admin=AdminServer(("127.0.0.1",0),AdminHandler,svc,ROOT/"web")
        wt=threading.Thread(target=lambda:worker.run(sockets=[sock]),daemon=True)
        at=threading.Thread(target=admin.serve_forever,daemon=True)
        wt.start();at.start()
        profile=self.root/"actual-browser";op=urllib.request.build_opener(urllib.request.ProxyHandler({}))
        proc=None
        try:
            deadline=time.monotonic()+5
            while not worker.started and time.monotonic()<deadline:time.sleep(.025)
            self.assertTrue(worker.started)
            base=f"http://127.0.0.1:{admin.server_port}"
            with (patch.object(admin.local_speech,"proxy_target",return_value=("127.0.0.1",port)),
                  patch.object(admin.local_speech,"directory",self.root),patch.dict(os.environ,EBOOK_LOCAL_REVISION_TOKEN=admin.local_speech.revision_token)):
                proc=subprocess.Popen([BROWSER,"--headless=new","--disable-gpu","--disable-background-networking",
                    "--disable-extensions","--no-first-run","--no-default-browser-check","--no-proxy-server",
                    "--mute-audio","--user-data-dir="+str(profile),"--remote-debugging-port=0","about:blank"],
                    stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
                deadline=time.monotonic()+12
                while not (profile/"DevToolsActivePort").exists() and time.monotonic()<deadline:time.sleep(.05)
                debug=(profile/"DevToolsActivePort").read_text().splitlines()[0]
                tab=next(v for v in json.load(op.open("http://127.0.0.1:"+debug+"/json/list",timeout=5)) if v["type"]=="page")
                with connect(tab["webSocketDebuggerUrl"],proxy=None) as ws:
                    c=CDP(ws);c.call("Runtime.enable");c.call("Page.enable")
                    c.call("Page.navigate",url=base+"/tts/batch")
                    link="document.querySelector("+json.dumps('[data-history-cleanup-id="'+history_id+'"]')+")"
                    c.until("!!"+link)
                    c.js("document.querySelector('#historicalBookPanel summary').click()")
                    c.js(link+".click()")
                    c.until("location.pathname==='/tts/corpus' && document.querySelectorAll('[data-corpus-data-book]').length===1")
                    self.assertEqual(c.js("document.querySelector('[data-corpus-data-book]').dataset.corpusDataBook"),history_id)
                    c.until("document.querySelector('[data-corpus-data-book]').checked && !document.querySelector('[data-corpus-data-book]').disabled")
                    self.assertIn("同正文旧登记",c.js("document.querySelector('#corpusDataRows').innerText"))
                    self.assertIn("清洗库：同正文旧ID（非直接引用）",c.js("document.querySelector('#corpusDataRows').innerText"))
                    self.assertNotIn("清洗库：直接引用",c.js("document.querySelector('#corpusDataRows').innerText"))

                    self.assertTrue(legfile.exists());self.assertIsNotNone(lib.locate(history_id))
                    c.js("document.querySelector('#corpusDataPrepare').click()")
                    c.until("!document.querySelector('#corpusDataConfirm').disabled")
                    # Real server preview is read-only; no mutation until this click.
                    self.assertTrue(legfile.exists());self.assertIsNotNone(lib.locate(history_id))
                    c.js("document.querySelector('#corpusDataConfirm').click()")
                    c.until("document.querySelector('#corpusDataResult').innerText.includes('删除完成') && !document.querySelector('#corpusDataRefresh').disabled")
                    self.assertFalse(legfile.exists());self.assertIsNone(lib.locate(history_id))
                    self.assertIsNotNone(lib.locate(orphan_id));self.assertIsNotNone(lib.locate(current_id))
                    self.assertEqual(svc.canonical_snapshot(current["work_id"])["book_id"],current_id)
                    c.js("document.querySelector('#corpusDataReturnBatch').click()")
                    orphan_link="document.querySelector("+json.dumps('[data-history-cleanup-id="'+orphan_id+'"]')+")"
                    c.until("location.pathname==='/tts/batch' && !!"+orphan_link)
                    self.assertFalse(c.js("!!"+link))
                    # Real historical target automatically opens read-only;
                    # even after exact same-source proof, it is NOT preselected.
                    source_link="document.querySelector("+json.dumps('[data-history-cleanup-id="'+splitid+'"]')+")"
                    c.until("!!"+source_link)
                    c.js("document.querySelector('#historicalBookPanel summary').click()")
                    c.js(source_link+".click()")
                    c.until("location.pathname==='/tts/corpus' && document.querySelectorAll('[data-corpus-data-book]').length===1")
                    c.until("!document.querySelector('[data-corpus-data-book]').disabled")
                    self.assertEqual(c.js("document.querySelector('[data-corpus-data-book]').dataset.corpusDataBook"),splitid)
                    self.assertFalse(c.js("document.querySelector('[data-corpus-data-book]').checked"))
                    self.assertIn("同源旧分句（非直接引用）",c.js("document.querySelector('#corpusDataRows').innerText"))
                    self.assertIn("只允许手动勾选",c.js("document.querySelector('#corpusDataRows').innerText"))
                    self.assertTrue(c.js("document.querySelector('#corpusDataPrepare').disabled"))
                    self.assertTrue(splitfile.exists());self.assertIsNotNone(lib.locate(splitid))
                    c.js("document.querySelector('[data-corpus-data-book]').click()")
                    c.js("document.querySelector('#corpusDataPrepare').click()")
                    c.until("!document.querySelector('#corpusDataConfirm').disabled")
                    self.assertTrue(splitfile.exists());self.assertIsNotNone(lib.locate(splitid))
                    c.js("document.querySelector('#corpusDataConfirm').click()")
                    c.until("document.querySelector('#corpusDataResult').innerText.includes('删除完成') && !document.querySelector('#corpusDataRefresh').disabled")
                    self.assertFalse(splitfile.exists());self.assertIsNone(lib.locate(splitid))
                    self.assertIsNotNone(lib.locate(orphan_id));self.assertIsNotNone(lib.locate(current_id))
                    self.assertEqual(svc.canonical_snapshot(current["work_id"])["book_id"],current_id)
                    c.js("document.querySelector('#corpusDataReturnBatch').click()")
                    c.until("location.pathname==='/tts/batch' && !!"+orphan_link)
                    self.assertFalse(c.js("!!"+source_link))
        finally:
            if proc is not None:proc.terminate();proc.wait(timeout=12)
            admin.shutdown();admin.server_close();worker.should_exit=True;wt.join(5);at.join(5);sock.close()

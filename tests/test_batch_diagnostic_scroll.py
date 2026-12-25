"""True Chromium regression for the diagnostic dashboard's stable tab viewport.

Uses the actual /tts/batch static route, fixture API, an isolated temporary data
root and Chromium profile, and a random bound port. Never uses the running
service, GPU, or production data.
"""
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

TAB_IDS=("speed","gpu","graph","write","quality","flags")
VIEWPORTS=((1280,960),(1366,680),(390,844),(360,640))

@unittest.skipUnless(BROWSER,"Chromium not installed")
class BatchDiagnosticScrollTest(unittest.TestCase):
    def test_browser(self):
        r=subprocess.run([sys.executable,"-B",str(Path(__file__).resolve()),"--isolated"],
                         encoding="utf8",errors="replace",capture_output=True,timeout=100)
        if r.returncode==77:self.skipTest(r.stdout.strip())
        self.assertEqual(r.returncode,0,r.stdout+"\n"+r.stderr)
        print(r.stdout.strip())

def exercise(baseline=False):
    try:
        import uvicorn
        from websockets.sync.client import connect
        from starlette.responses import JSONResponse
    except ImportError as exc:
        print(exc);return 77
    with tempfile.TemporaryDirectory(prefix="diagnostic-scroll-isolated-") as tmp:
        work=Path(tmp)
        for key in ("DATA_DIR","CACHE_DIR","TMP","BACKUPS","EXPORTS"):
            os.environ["NOVEL_TTS_"+key]=str(work/key.lower())
        os.environ.update(NOVEL_TTS_HOME=str(ROOT/"synthesis"),NOVEL_TTS_PRELOAD="none",
                          NOVEL_TTS_ENGINE="mock",EBOOK_DATA_DIR=str(work/"books"))
        sys.path.insert(0,str(ROOT/"synthesis/src"))
        from novel_tts.api.app import app
        state={"case":"running","bump":False,"large":False};calls=[]
        async def isolated(scope,receive,send):
            path=scope["path"];method=scope["method"]
            if path.startswith(("/tts/static/","/static/")) or path in ("/tts/batch","/favicon.ico"):
                return await app(scope,receive,send)
            assert method=="GET",(method,path)
            calls.append(path)
            data=fixtures(path,state["case"])
            if path.endswith("/system/performance") and state["bump"]:
                data["pipeline"]["stages"]["frontend"]["elapsed_ms"]=4321.0
            if path.endswith("/quality-issues") and state["large"]:
                query=parse_qs(scope["query_string"].decode())
                limit=min(100,int(query.get("limit",["100"])[0]));offset=int(query.get("offset",["0"])[0])
                total=550;base=data["items"][-1]
                data.update(total=total,has_more=offset+limit<total,
                            counts={"terminal":total,"hard_pending":0,"slow_pending":0,"manual_approved":0},
                            items=[dict(base,id="fixture-"+str(i),sentence_index=i,raw_text="隔离测试句子 "+str(i))
                                   for i in range(offset,min(total,offset+limit))])
            return await JSONResponse(data)(scope,receive,send)
        sk=socket.socket();sk.bind(("127.0.0.1",0));port=sk.getsockname()[1]
        server=uvicorn.Server(uvicorn.Config(isolated,lifespan="off",log_level="error",access_log=False))
        th=threading.Thread(target=lambda:server.run(sockets=[sk]),daemon=True);th.start()
        host="http://127.0.0.1:"+str(port)
        opener=urllib.request.build_opener(urllib.request.ProxyHandler({}))
        profile=work/"chrome"
        proc=subprocess.Popen([BROWSER,"--headless=new","--disable-gpu","--disable-background-networking",
            "--no-first-run","--no-default-browser-check","--disable-extensions","--no-proxy-server",
            "--mute-audio","--user-data-dir="+str(profile),"--remote-debugging-port=0","about:blank"],
            stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
        measurements=[]
        try:
            until=time.monotonic()+12
            while not (profile/"DevToolsActivePort").exists() and time.monotonic()<until:time.sleep(.05)
            p=(profile/"DevToolsActivePort").read_text().splitlines()[0]
            page=next(v for v in json.load(opener.open("http://127.0.0.1:"+p+"/json/list",timeout=4)) if v["type"]=="page")
            with connect(page["webSocketDebuggerUrl"],proxy=None,max_size=16000000) as ws:
                c=CDP(ws);c.call("Page.enable");c.call("Runtime.enable")
                def viewport(w,h):c.call("Emulation.setDeviceMetricsOverride",width=w,height=h,deviceScaleFactor=1,mobile=False)
                def nav(mode="running"):
                    state["case"]=mode;c.call("Page.navigate",url=host+"/tts/batch")
                    c.until("document.readyState==='complete' && !!document.querySelector('#tab-write')")
                    if mode=="running":c.until("document.querySelector('#percent').textContent==='62.4%' && document.querySelector('#pipelineRows').rows.length===32")
                def settled():c.js("new Promise(r=>requestAnimationFrame(()=>requestAnimationFrame(()=>r(true))))")
                def bottom():c.js("window.scrollTo({top:document.documentElement.scrollHeight,behavior:'instant'})");settled()
                def shot(name):
                    out=os.environ.get("BATCH_SCROLL_SHOTS")
                    if out:c.shot(Path(out)/name)
                def snapshot():
                    return c.js("""(()=>{const tabs=document.querySelector('.dash-tabs'),pane=document.querySelector('.dash-pane:not([hidden])'),
                      r=tabs.getBoundingClientRect(),p=pane.getBoundingClientRect();
                      return {y:scrollY,doc:document.documentElement.scrollHeight,tabTop:r.top,tabBottom:r.bottom,
                        paneH:p.height,paneTop:p.top,inner:pane.scrollTop,client:pane.clientHeight,content:pane.scrollHeight,
                        gutter:pane.offsetWidth-pane.clientWidth,tabBoxes:[...tabs.children].map(b=>{const a=b.getBoundingClientRect();return [a.left,a.top,a.width,a.height]})}})()""")
                def click(id,mouse=True):
                    q="#tab-"+id
                    r=c.js("(()=>{const r=document.querySelector("+json.dumps(q)+").getBoundingClientRect();return [r.left+r.width/2,r.top+r.height/2]})()")
                    if mouse and 0<=r[1]<=c.js("innerHeight"):
                        c.call("Input.dispatchMouseEvent",type="mousePressed",x=r[0],y=r[1],button="left",clickCount=1)
                        c.call("Input.dispatchMouseEvent",type="mouseReleased",x=r[0],y=r[1],button="left",clickCount=1)
                    else:c.js("document.querySelector("+json.dumps(q)+").click()")
                    try:c.until("document.querySelector("+json.dumps(q)+").getAttribute('aria-selected')==='true'")
                    except AssertionError as exc:
                        target=c.js("(()=>{const t=document.elementFromPoint("+str(r[0])+","+str(r[1])+");return [t?.outerHTML.slice(0,240),document.querySelector('#dashCopyToolbar').getBoundingClientRect().toJSON()]})()")
                        raise AssertionError((q,r,target,snapshot())) from exc
                    settled()
                sizes=VIEWPORTS[:1]+VIEWPORTS[2:3] if baseline else VIEWPORTS
                for w,h in sizes:
                    viewport(w,h);state["bump"]=False;state["large"]=False;nav()
                    click("write",False);bottom()
                    metrics=[]
                    for id in ("speed","gpu","graph","write","quality","flags","speed"):
                        b=snapshot();click(id);a=snapshot()
                        delta={k:round(a[k]-b[k],2) for k in ("y","doc","tabTop","paneH")}
                        metrics.append({"tab":id,**delta})
                        if not baseline:
                            assert all(abs(x)<=1 for x in delta.values()),(w,h,id,b,a,delta)
                            assert all(abs(x-y)<=1 for ab,bb in zip(a["tabBoxes"],b["tabBoxes"]) for x,y in zip(ab,bb)),(w,h,"tab widths/layout",b,a)
                            toolbar_bottom=c.js("document.querySelector('#dashCopyToolbar').getBoundingClientRect().bottom")
                            assert a["tabTop"]>=max(0,toolbar_bottom)+1 and a["tabBottom"]<=h,(w,h,"tabs obscured at bottom",a,toolbar_bottom)
                            assert c.js("document.querySelectorAll('.dash-pane:not([hidden])').length===1")
                            assert c.js("document.documentElement.scrollWidth<=innerWidth+1"),(w,h,"horizontal overflow")
                    measurements.append({"viewport":[w,h],"switches":metrics})
                    if baseline:continue
                    click("write");bottom()
                    b=snapshot();assert b["content"]>b["client"]+100,(w,h,b)
                    # Exercise an actual wheel input inside the vertical content viewport.
                    pt=c.js("(()=>{const r=document.querySelector('#pane-write').getBoundingClientRect();return [r.left+r.width/2,r.top+Math.min(r.height/2,100)]})()")
                    c.call("Input.dispatchMouseEvent",type="mouseWheel",x=pt[0],y=pt[1],deltaX=0,deltaY=140)
                    c.until("document.querySelector('#pane-write').scrollTop>30");settled()
                    a=snapshot();assert abs(a["y"]-b["y"])<=1 and abs(a["tabTop"]-b["tabTop"])<=1,(w,h,"wheel moved outer page",b,a)
                    remembered=a["inner"]
                    click("gpu");click("write")
                    assert abs(snapshot()["inner"]-remembered)<=1,(w,h,"pane offset lost",remembered,snapshot())
                    # Arrow/Home/End keyboard navigation leaves page and tab bar in place.
                    b=snapshot();c.js("document.querySelector('#tab-write').focus({preventScroll:true})")
                    c.call("Input.dispatchKeyEvent",type="keyDown",key="End",code="End",windowsVirtualKeyCode=35,nativeVirtualKeyCode=35)
                    c.call("Input.dispatchKeyEvent",type="keyUp",key="End",code="End",windowsVirtualKeyCode=35,nativeVirtualKeyCode=35)
                    c.until("document.activeElement.id==='tab-flags' && !document.querySelector('#pane-flags').hidden");settled()
                    a=snapshot();assert abs(a["y"]-b["y"])<=1 and abs(a["tabTop"]-b["tabTop"])<=1,(w,h,"keyboard jump",b,a)
                    # Short pane retains same viewport and gutter; long pane has its own scrollbar.
                    assert abs(a["gutter"]-b["gutter"])<=1,(w,h,"scrollbar gutter changed",b,a)
                    if w<=390:
                        click("write")
                        wrap=c.js("""(()=>{const t=document.querySelector('#pipelineRows').closest('.dash-table-wrap');t.scrollIntoView({block:'center',inline:'nearest'});t.scrollLeft=0;const x=t.querySelector('tbody td').getBoundingClientRect().left;t.scrollLeft=120;return {overflow:t.scrollWidth-t.clientWidth,offset:t.scrollLeft,sticky:Math.abs(x-t.querySelector('tbody td').getBoundingClientRect().left)}})()""")
                        assert wrap["overflow"]>0 and wrap["offset"]>0 and wrap["sticky"]<=1,(w,h,wrap)
                    # Put short and long active panes at the bottom for visual review.
                    click("speed",False);bottom();shot(f"diagnostics-speed-{w}x{h}.png")
                    click("write",False);bottom();shot(f"diagnostics-write-{w}x{h}.png")
                print(json.dumps(measurements,ensure_ascii=False))
                if baseline:return 0
                # Live performance response changes a value, but tab viewport, outer
                # scroll and stored active scroll position stay fixed.
                viewport(1280,960);nav();click("write",False);bottom()
                c.js("document.querySelector('#pane-write').scrollTop=220");settled();b=snapshot()
                perf_before=calls.count("/api/v1/system/performance");state["bump"]=True
                c.until("document.querySelector('#pipelineRows').textContent.includes('4321.0 ms')");settled();a=snapshot()
                assert calls.count("/api/v1/system/performance")>perf_before
                assert all(abs(a[k]-b[k])<=1 for k in ("y","tabTop","doc","paneH","inner")),("live refresh moved page",b,a)
                state["large"]=True
                assert c.js("document.querySelector('#qcReviewCard').contains(document.querySelector('#softRetryPanel')) && document.querySelector('#qcReviewCard').contains(document.querySelector('#qcFailurePanel')) && document.querySelector('#softRetryPanel').nextElementSibling.id==='qcFailurePanel'")
                c.js("document.querySelector('#qcReviewCard').scrollIntoView({block:'center'})");shot("quality-card-collapsed-1280.png")
                c.js("document.querySelector('#qcFailurePanel').open=true")
                c.until("document.querySelectorAll('#qcFailureRows .qc-record').length===100")
                geometry=c.js("(()=>{const r=document.querySelector('#qcFailureRows');return {height:r.clientHeight,scrollHeight:r.scrollHeight,scrollWidth:r.scrollWidth}})()")
                assert geometry["height"]<=440 and geometry["scrollHeight"]>geometry["height"]*5,geometry
                c.js("document.querySelector('#qcFailureNext').click()")
                c.until("document.querySelector('[data-failure-id=fixture-100]')!==null")
                assert c.js("document.querySelectorAll('#qcFailureRows .qc-record').length===100")
                c.js("document.querySelector('#qcFailurePanel').scrollIntoView({block:'start'})");shot("quality-merged-1280.png")
                # A legacy/idle job has no soft-rate numbers, but its history list
                # remains visible and independently expandable inside the same card.
                state["large"]=False;state["bump"]=False;nav("legacy")
                c.until("document.querySelector('#softRetryPanel').hidden")
                assert c.js("document.querySelector('#qcFailurePanel').getBoundingClientRect().height>0 && !document.querySelector('#qcReviewCard').hidden")
                c.js("document.querySelector('#qcFailurePanel').open=true")
                c.until("document.querySelectorAll('#qcFailureRows .qc-record').length===3")
                # The first very long invocation is still running: actual closed
                # host intervals and completed decode deliveries should already be visible.
                nav("live_internal");click("graph",False);bottom()
                c.until("document.querySelector('#engineDetailState').textContent.includes('已结束引擎调用 0 次 · 已完成解码交付 3 次')")
                assert c.js("document.querySelector('#engineDetailStageSource').textContent.includes('运行中 #1') && !document.querySelector('#engineDetailStageRows').textContent.includes('等待第一个')")
                assert c.js("(()=>{const row=[...document.querySelector('#engineDetailStageRows').rows].find(r=>r.cells[0].textContent==='自回归推理');window.liveStageRow=row;return [...row.cells].slice(1).map(c=>c.textContent).join('|')==='3|600.0 ms|3|600.0 ms'})()")
                c.js("document.querySelector('#engineDetailBreakdown').open=true")
                assert c.js("document.querySelector('#engineDetailRecentRows').textContent.includes('暂无已结束窗口') && document.querySelector('#engineDetailCodecRows').rows.length===3 && !document.querySelector('#engineDetailDecodeRecent').hidden")
                assert c.js("document.querySelector('#engineDetailCodecScope').textContent.includes('最新解码交付 #3') && document.querySelector('#engineDetailCodecTotals').textContent.includes('6 条解码输入')")
                c.js("document.querySelector('#pane-graph').scrollTop=180");settled();b=snapshot()
                oldperf=calls.count("/api/v1/system/performance");state["case"]="live_internal_progress"
                c.until("document.querySelector('#engineDetailState').textContent.includes('已结束引擎调用 0 次 · 已完成解码交付 10 次')")
                settled();a=snapshot()
                assert calls.count("/api/v1/system/performance")>oldperf
                assert all(abs(a[k]-b[k])<=1 for k in ("y","tabTop","doc","paneH","inner")),("live decode update moved viewport",b,a)
                assert c.js("(()=>{const rows=document.querySelector('#engineDetailCodecRows').rows;return rows.length===8&&rows[0].cells[0].textContent==='#3'&&rows[7].cells[0].textContent==='#10'})()")
                assert c.js("window.liveStageRow===[...document.querySelector('#engineDetailStageRows').rows].find(r=>r.cells[0].textContent==='自回归推理')&&[...window.liveStageRow.cells].slice(1).map(c=>c.textContent).join('|')==='10|2000.0 ms|10|2000.0 ms'")
                assert c.js("document.querySelector('#engineDetailRecentRows').textContent.includes('暂无已结束窗口') && document.querySelector('#engineDetailCodecTotals').textContent.includes('20 条解码输入')")
                c.js("document.querySelector('#engineDetailDecodeRecent').scrollIntoView({block:'center'})")
                shot("diagnostics-live-decode-1280.png")
                assert not c.errors,c.errors
                print("PASS: 4 viewports; six bottom tabs; zero outer scroll/layout shift; wheel, remembered inner offset, keyboard, horizontal table sticky column, actual 4s refresh, grouped QC with 100/550 paged rows and legacy history access, first live call closed intervals and 3→10 decode delivery events while completed calls remain zero.")
        finally:
            proc.terminate();proc.wait(timeout=12)
            server.should_exit=True;th.join(10);sk.close()
    return 0

if __name__=="__main__":
    if "--isolated" in sys.argv:raise SystemExit(exercise("--baseline" in sys.argv))
    unittest.main()


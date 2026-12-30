"""Actual /tts/batch Chromium entrance: task shutdown is simulated, NEVER invokes OS shutdown."""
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
class BatchShutdownBrowserTest(unittest.TestCase):
    def test_browser(self):
        r=subprocess.run([sys.executable,"-B",str(Path(__file__).resolve()),"--isolated"],encoding="utf8",errors="replace",capture_output=True,timeout=110)
        if r.returncode==77:self.skipTest(r.stdout.strip())
        self.assertEqual(r.returncode,0,r.stdout+"\n"+r.stderr)
        print(r.stdout.strip())


def exercise():
    try:
        import uvicorn
        from websockets.sync.client import connect
        from starlette.responses import JSONResponse
    except ImportError as exc:print(exc);return 77
    with tempfile.TemporaryDirectory(prefix="batch-shutdown-ui-") as tmp:
        work=Path(tmp)
        for key in ("DATA_DIR","CACHE_DIR","TMP","BACKUPS","EXPORTS"):os.environ["NOVEL_TTS_"+key]=str(work/key.lower())
        os.environ.update(NOVEL_TTS_HOME=str(ROOT/"synthesis"),NOVEL_TTS_PRELOAD="none",NOVEL_TTS_ENGINE="mock",EBOOK_DATA_DIR=str(work/"books"))
        sys.path.insert(0,str(ROOT/"synthesis/src"));from novel_tts.api.app import app
        # Only our fixture receives shutdown POSTs. No actual shutdown controller or system command is called.
        state={"phase":"idle","task":None,"plan":"idle","permission":"local","read_delay":0,"post_delay":0,"reject":None,"fake_ack":False,"post_started":0,"restart":0}
        posts=[];reads=[];stops=[];starts=[]
        def snapshot():
            if state["permission"]=="remote":return dict(editable=False,task_id=None,armed=False,state="idle",remaining_seconds=None,reason="仅本机可信来源可设置")
            plan=state["plan"];phase=state["phase"]
            if "reason_override" in state:reason=state["reason_override"]
            elif plan=="cancelled":reason="已取消合成完成后关机"
            elif plan=="failed":reason="写盘异常或缺失未核实，不触发关机。"
            elif plan=="countdown":reason=f"任务自然完成，已保存语料和最终质检清单，正常跳过 {state.get('skipped',0)} 条；60秒后请求关机。"
            elif phase=="running" and plan in ("idle","armed"):reason="自然完成且处理保存结束后关机；正常最终质检跳过不阻止关机，手动停止或异常不关机。"
            else:reason="仅本机运行中的批量任务可设置" if phase!="running" and plan=="idle" else None
            return dict(editable=phase=="running" or plan=="countdown",task_id=state["task"],armed=plan in ("armed","countdown"),state=plan,
                        can_preselect=phase=="idle" and plan=="idle",remaining_seconds=60 if plan=="countdown" else None,reason=reason)
        def batch():
            if state["task"] is None or state["phase"] in ("idle","single"):return None
            b=fixtures("/jobs/active","running")["batch"]
            b.update(id=state["task"],status="running" if state["phase"]=="stopping" else state["phase"],stop_requested=state["phase"]=="stopping")
            return b
        async def body(receive):
            buf=b""
            while True:
                m=await receive();buf+=m.get("body",b"")
                if not m.get("more_body"):return json.loads(buf or b"{}")
        async def isolated(scope,receive,send):
            path=scope["path"];method=scope["method"]
            if path.startswith(("/tts/static/","/static/")) or path in ("/tts/batch","/favicon.ico"):return await app(scope,receive,send)
            if path.endswith("/batch/shutdown"):
                if method=="GET":
                    reads.append((state["task"],state["plan"]))
                    if state["permission"]=="legacy":return await JSONResponse({"detail":"Not Found"},status_code=404)(scope,receive,send)
                    if state.get("read_failure"):return await JSONResponse({"detail":"模拟状态断连"},status_code=503)(scope,receive,send)
                    value=snapshot();delay=state["read_delay"]
                    if delay:await asyncio.sleep(delay)
                    return await JSONResponse(value)(scope,receive,send)
                assert method=="POST"
                data=await body(receive);posts.append(data);state["post_started"]+=1
                assert set(data)=={"task_id","armed"} and isinstance(data["armed"],bool),data
                assert data["task_id"]==state["task"],data
                assert state["permission"]=="local"
                if state["reject"]:
                    code=state["reject"];state["reject"]=None
                    await asyncio.sleep(.2)
                    return await JSONResponse({"detail":"模拟服务端拒绝"},status_code=code)(scope,receive,send)
                assert state["phase"]=="running" or (state["plan"]=="countdown" and not data["armed"])
                # Capture the acknowledgement, then delay the HTTP response to model a stop race.
                state["plan"]="armed" if data["armed"] else "cancelled";response=snapshot()
                if state["fake_ack"]:
                    state["fake_ack"]=False;response={**response,"task_id":"old-task-result"}
                await asyncio.sleep(state["post_delay"])
                return await JSONResponse(response)(scope,receive,send)
            if method=="POST" and path.endswith("/batch/job"):
                data=await body(receive);assert data["books"];starts.append(data)
                await asyncio.sleep(.25)
                state.update(phase="running",task=f"task-new-{len(starts)}",plan="idle")
                return await JSONResponse(batch())(scope,receive,send)
            if method=="POST" and path.endswith("/batch/job/stop"):
                stops.append(state["task"]);state.update(phase="stopping",plan="cancelled")
                await asyncio.sleep(.2)
                return await JSONResponse({"batch":batch()})(scope,receive,send)
            assert method=="GET",(method,path)
            if path.endswith("/jobs/active"):
                if state["phase"]=="single":return await JSONResponse({"job":{"book_id":"layout-demo","status":"running","voice_id":"demo"}})(scope,receive,send)
                return await JSONResponse({"batch":batch()})(scope,receive,send)
            return await JSONResponse(fixtures(path,"running" if state["phase"] in ("running","stopping","single") else "idle"))(scope,receive,send)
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
                box="document.querySelector('#shutdownAfterBatch')";opt="document.querySelector('#shutdownOption')";notice="document.querySelector('#shutdownReceipt')";log="document.querySelector('#log')"
                def contains(node,value):return node+".textContent.includes("+json.dumps(value)+")"
                def nav():
                    c.call("Page.navigate",url=host+"/tts/batch")
                    c.until("document.readyState==='complete' && !!"+box+" && document.querySelector('#voice').value==='demo'")
                def enabled():c.until("!"+box+".disabled")
                def key_click():
                    c.js(box+".focus()")
                    c.call("Input.dispatchKeyEvent",type="keyDown",key=" ",code="Space",windowsVirtualKeyCode=32,nativeVirtualKeyCode=32,text=" ")
                    c.call("Input.dispatchKeyEvent",type="keyUp",key=" ",code="Space",windowsVirtualKeyCode=32,nativeVirtualKeyCode=32)
                def checked(value):return ("" if value else "!")+box+".checked"
                def waitpost(n):
                    stop=time.monotonic()+4
                    while len(posts)<n and time.monotonic()<stop:time.sleep(.03)
                    assert len(posts)==n,posts
                def confirm(armed):
                    value="已设置合成完成后关机" if armed else "已取消自动关机"
                    c.until(checked(armed)+" && "+contains(notice,value)+" && "+contains(log,value))
                def layout():
                    assert c.js("document.querySelector('#stopBtn').nextElementSibling.id==='shutdownOption' && document.querySelector('#operationLog').previousElementSibling===document.querySelector('#startBtn').parentElement && document.querySelectorAll('#shutdownAfterBatch').length===1")
                    assert c.js("(()=>{const a=document.querySelector('#shutdownOption').getBoundingClientRect(),p=document.querySelector('#startBtn').parentElement.getBoundingClientRect();return a.left>=p.left-1&&a.right<=p.right+1&&a.bottom<=p.bottom+1})()")
                # Initial authority unknown, idle and remote/legacy cannot arm even with a synthetic change event.
                state["read_delay"]=.8;nav();assert c.js(box+".disabled && !"+box+".checked")
                enabled();state["read_delay"]=0
                key_click();assert not posts and c.js(checked(True)+" && "+contains(opt,"已预选"))
                key_click();assert not posts and c.js(checked(False))
                state.update(phase="running",task="task-A",plan="idle",permission="remote");nav();c.until(contains(opt,"仅本机可信来源"));assert c.js(box+".disabled")
                state["permission"]="legacy";nav();c.until(contains(opt,"当前服务版本不支持"));assert c.js(box+".disabled && !"+box+".checked")
                # Active local batch: default unchecked; keyboard native toggle submits once; no optimistic confirmation.
                state.update(permission="local",post_delay=.7);nav();enabled();layout();assert c.js("!"+box+".checked")
                assert c.js(contains(opt,"正常最终质检跳过不阻止关机")+" && "+contains(opt,"手动停止或异常不关机"))
                key_click();waitpost(1);assert posts[-1]=={"task_id":"task-A","armed":True}
                assert c.js(box+".disabled && !"+box+".checked && "+contains(opt,"等待服务端确认")+" && !"+contains(log,"已设置合成完成后关机"))
                c.js(box+".click()");assert len(posts)==1
                confirm(True);enabled()
                assert c.js(contains(opt,"正常最终质检跳过不阻止关机"))
                if os.environ.get("BATCH_SHUTDOWN_SHOTS"):
                    c.js(opt+".scrollIntoView({block:'center'})");c.shot(Path(os.environ["BATCH_SHUTDOWN_SHOTS"])/"shutdown-armed.png")
                key_click();waitpost(2);assert c.js(box+".disabled && "+checked(True)+" && "+contains(opt,"等待服务端确认"))
                confirm(False);enabled()
                # A remote page/tab can change the plan, and a read failure is not a current success.
                state["read_failure"]=True;c.until(opt+".dataset.state==='error'")
                assert c.js(box+".disabled && "+notice+".hidden && "+contains(opt,"状态断连"))
                state.update(read_failure=False,plan="armed");c.until(checked(True)+" && !"+box+".disabled")
                assert c.js(notice+".hidden") # stale cancel receipt cleared, not a new local arm operation.
                state["plan"]="cancelled";c.until(checked(False)+" && !"+box+".disabled")
                # Rejected toggle restores authoritative cancelled state; a fake-task acknowledgement also cannot succeed.
                count=c.js(log+".textContent.split('已设置合成完成后关机').length")
                state.update(reject=409,post_delay=0);key_click();waitpost(3)
                c.until(contains(notice,"模拟服务端拒绝"));enabled();assert c.js(checked(False))
                assert c.js(log+".textContent.split('已设置合成完成后关机').length") == count
                state["fake_ack"]=True;key_click();waitpost(4)
                c.until(contains(notice,"未确认本次任务"));enabled();assert c.js(checked(True)) # GET reveals actual armed state, no false POST receipt.
                assert c.js(log+".textContent.split('已设置合成完成后关机').length")==count
                key_click();waitpost(5);confirm(False);enabled()
                # Stop while an arm response is in flight: backend clears promise, obsolete acknowledgement cannot be logged.
                state["post_delay"]=1.1;key_click();waitpost(6)
                c.js("document.querySelector('#stopBtn').click()")
                c.until(contains(opt,"任务状态正在变化"));c.until("!"+box+".checked && "+box+".disabled")
                time.sleep(1.3);assert stops==["task-A"] and state["plan"]=="cancelled"
                assert c.js(log+".textContent.split('已设置合成完成后关机').length")==count
                state.update(phase="stopped",post_delay=0);c.until(contains(opt,"已取消"));assert c.js(box+".disabled && !"+box+".checked")
                # New task explicitly created by user must begin with its own unchecked identity.
                c.until("!document.querySelector('#startBtn').disabled")
                c.js("document.querySelector('#startBtn').click()");c.until(contains(opt,"任务状态正在变化"));enabled()
                assert starts and state["task"]=="task-new-1" and c.js(checked(False))
                key_click();waitpost(7);confirm(True)
                assert posts[-1]=={"task_id":"task-new-1","armed":True}
                # Natural completion with durable final QC skips: only the server decides and reports the real count.
                state.update(phase="completed_with_failures",plan="countdown",skipped=10);c.until(opt+".dataset.state==='countdown'");enabled()
                assert c.js(checked(True)+" && !document.querySelector('#shutdownCountdown').hidden && "+contains(opt,"取消勾选可取消")+" && "+contains(opt,"正常跳过 10 条")+" && "+contains(opt,"已保存语料和最终质检清单"))
                # Older compatible backend without a reason: generic countdown, never invent a skipped count.
                state["reason_override"]=None;nav();c.until(opt+".dataset.state==='countdown'");enabled()
                assert c.js(contains(opt,"任务已自然完成")+" && !"+contains(opt,"正常跳过"))
                state.pop("reason_override");nav();c.until(opt+".dataset.state==='countdown'");enabled();assert c.js(checked(True)+" && "+contains(opt,"正常跳过 10 条")) # reload leaves server promise intact
                c.call("Emulation.setDeviceMetricsOverride",width=390,height=844,deviceScaleFactor=1,mobile=True);layout()
                if os.environ.get("BATCH_SHUTDOWN_SHOTS"):
                    c.js(opt+".scrollIntoView({block:'center'})");c.shot(Path(os.environ["BATCH_SHUTDOWN_SHOTS"])/"shutdown-countdown-mobile.png")
                key_click();waitpost(8);confirm(False);assert c.js(box+".disabled && document.querySelector('#shutdownCountdown').hidden")
                # Service restart clears state. A failed batch, a standalone book, and stale old-service data never allow arming.
                state.update(task=None,phase="idle",plan="idle");nav();enabled();assert c.js("!"+box+".checked")
                state.update(task="task-failure",phase="completed_with_failures",plan="failed");nav();c.until(opt+".dataset.state==='error'");assert c.js(box+".disabled && !"+box+".checked && "+contains(opt,"写盘异常或缺失未核实")+" && document.querySelector('#shutdownCountdown').hidden")
                state.update(task=None,phase="single",plan="idle");nav();c.until(contains(opt,"仅本机运行中"));assert c.js(box+".disabled")
                assert len(posts)==8 and not c.errors,(posts,c.errors)
                print("PASS: real /tts/batch desktop/mobile, initial/idle/remote/legacy/single task lock, native keyboard, delayed POST receipts, duplicate click, transient read failure, external change, rejection, wrong-task ack, stop race, new task identity, natural completion/10 final QC skips reason, old reason fallback, countdown and reload/cancel, true failed terminal and restart reset; fixture-only mutations, no real shutdown.")
        finally:
            proc.terminate();proc.wait(timeout=12);server.should_exit=True;th.join(12);sk.close()
    return 0

if __name__=="__main__":
    if "--isolated" in sys.argv:raise SystemExit(exercise())
    unittest.main()

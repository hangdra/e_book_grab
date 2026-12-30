"""Exercise the actual review page with synthetic, paged results on loopback."""
import json
import os
from pathlib import Path
import socket
import subprocess
import tempfile
import threading
import time
import unittest
from unittest.mock import patch
import urllib.request

from tests.test_batch_progress_layout import BROWSER, CDP


@unittest.skipUnless(BROWSER, "Chromium unavailable")
class SenseBrowserTest(unittest.TestCase):
    def test_select_and_review(self):
        import uvicorn
        from fastapi import FastAPI, Request
        from websockets.sync.client import connect

        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.dict(os.environ, EBOOK_DATA_DIR=str(root), NOVEL_TTS_DATA_DIR=str(root/"tts")))
        from novel_tts.api.app import sense_page,pronunciation_page
        app = FastAPI()
        app.get("/tts/pronunciation")(pronunciation_page)
        pron="/api/v1/reader/pronunciation"
        @app.get(pron)
        def defaults():
            return {"沐猴冠":"沐猴罐"}

        passed=[]
        @app.get(pron+"/approved")
        def approved():
            return passed

        @app.post(pron+"/approved")
        def update(body:dict):
            passed[:]=body["items"]
            return passed

        @app.post(pron+"/validate")
        def validate():
            return {"count":1}

        listings=[]
        large=False
        batches=[]
        polls=[]
        @app.get(pron+"/batch")
        def current():
            return dict(job="demo" if len(batches)==1 and "pause" in control and "resume" not in control else None)
        control=[]
        @app.post(pron+"/batch/demo/{action}")
        def change(action:str):
            control.append(action)
            return {}
        @app.post(pron+"/batch")
        def batch(body:dict|list[dict]):
            batches.append(body)
            return dict(job="demo")

        @app.get(pron+"/batch/demo")
        def batch_status():
            polls.append(True)
            if len(batches)==1 and "resume" not in control:
                return dict(total=2,done=1,passed=1,failed=0,running=True,attempt=2,paused="pause" in control,
                            targets=[["book","test"]])
            return dict(total=2,done=2,passed=1,failed=1,replaced=2,running=False,
                        targets=[["book","test"]],locations={"0":[0,0,0,0]},
                        errors={"0":"已替换，待复核 · 读音不符"},updates={"0":dict(asset="new",spoken="沐猴罐")})

        allow_second=threading.Event()
        @app.post(pron)
        def check(body:dict):
            if body.get("candidate"):
                return dict(updated=True,position=[0,0,0,"new"],text="沐猴罐")
            if body.get("redo"):
                return dict(candidate="demo",audio="UklGRg==",text="沐猴罐",seed=1)
            if body.get("position"):
                if body["book"]=="second":allow_second.wait(6)
                return dict(heard="幕侯官",result="读音不符")
            listings.append(True)
            if large:
                return dict(rows=[dict(ch=0,index=i,raw="乳臭",target="乳秀",hits=["乳臭"],
                                       spoken="乳臭",position=[0,i,i,"asset"]) for i in range(4060 if body["book"]=="book" else 4059)])
            if passed:return dict(rows=[])
            return dict(rows=[dict(ch=0,index=0,raw="沐猴冠",target="沐猴罐",hits=["沐猴冠","宰相"],
                                   spoken="沐猴冠",position=[0,0,0,"new" if "resume" in control else "asset"]),
                              dict(ch=0,index=1,raw="宰相",target="宰向",hits=["宰相"]),
                              dict(ch=0,index=2,raw="银行",target="银航",hits=["银行"]),
                              dict(ch=0,index=3,raw="乳臭",target="乳秀",hits=["乳臭"],confirmed=True,
                                   spoken="乳秀",position=[0,3,3,"corrected"])])

        app.get("/tts/sense")(sense_page)
        api = "/api/v1/reader/sense"
        rows = [dict(token=str(i), book_name="测试书", variant_id="test", sentence_index=i,
                     text="原文", heard="其他文字", part=0, chapter=0, can_regen=True) for i in range(51)]
        posts = []
        legacy = False
        progress = dict(checked=1, done=1, total=4, percent=25, eta_seconds=65, skipped=0, errors=0, running=False)
        @app.get(api+"/progress")
        def status():
            return progress

        @app.get(api+"/books")
        def books():
            return [dict(book="book", variant="test", name="测试书", voice="音色", speed=1),
                    dict(book="second", variant="test", name="第二本", voice="音色", speed=1)]

        scopes=[]
        @app.post(api+"/page")
        def scope(body:dict):
            scopes.append(body["targets"])
            return results(**{k:v for k,v in body.items() if k!="targets"})

        @app.get(api)
        def results(offset:int=0, selection:bool=False, include_unavailable:bool=False,run_id:str="",failed_only:bool=False):
            if run_id=="batch" and not selection:
                visible=rows[:1] if failed_only else rows
                return dict(items=visible,counts={"suspect":len(visible)},auto=True,
                            regen=dict(total=50,done=50,passed=49,failed=1),**progress)
            if selection:
                return [[r["token"],r["can_regen"]] for r in rows] if include_unavailable and not legacy else [r["token"] for r in rows if r["can_regen"]]
            return dict(items=rows[offset:offset+50], counts={"suspect":len(rows)}, auto=True, **progress)

        @app.post(api)
        async def submit(request: Request):
            data = await request.json()
            posts.append(data)
            if data["action"]=="regenerate" and len(data["tokens"])==50:
                return dict(count=50,run_id="batch")
            if data["action"] in ("scan","pause","resume"):
                progress.update(running=True,paused=data["action"]=="pause")
                return progress
            if data["action"]=="ignore":
                rows[:] = [r for r in rows if r["token"] not in data["tokens"]]
            if data["action"] == "approve":
                rows.pop()
            return dict(count=len(data.get("tokens", [])))

        sk = self.enterContext(socket.socket())
        sk.bind(("127.0.0.1", 0))
        port = sk.getsockname()[1]
        server = uvicorn.Server(uvicorn.Config(app, lifespan="off", log_level="error"))
        thread = threading.Thread(target=lambda:server.run(sockets=[sk]), daemon=True)
        thread.start()
        self.addCleanup(thread.join, 10)
        self.addCleanup(setattr, server, "should_exit", True)
        profile = root / "chrome"
        proc = subprocess.Popen([BROWSER, "--headless=new", "--disable-gpu", "--disable-background-networking",
            "--no-first-run", "--disable-extensions", "--no-proxy-server", "--no-default-browser-check",
            "--user-data-dir="+str(profile), "--remote-debugging-port=0", "about:blank"],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.addCleanup(proc.wait, 12)
        self.addCleanup(proc.terminate)
        deadline = time.monotonic()+12
        while not (profile/"DevToolsActivePort").exists() and time.monotonic()<deadline:
            time.sleep(.05)
        dev = (profile/"DevToolsActivePort").read_text().splitlines()[0]
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with opener.open("http://127.0.0.1:"+dev+"/json/list", timeout=4) as response:
            tab = next(x for x in json.load(response) if x["type"]=="page")
        with connect(tab["webSocketDebuggerUrl"], proxy=None) as ws:
            c = CDP(ws)
            c.call("Page.enable")
            c.call("Runtime.enable")
            c.call("Page.navigate", url=f"http://127.0.0.1:{port}/tts/sense")
            c.until("document.querySelectorAll('article').length===50 && !busy")
            self.assertEqual(c.js("document.querySelector('.checks [aria-current]').getAttribute('href')"),"sense")
            self.assertTrue(c.js("""(()=>{
                const card=document.querySelector('article');
                const [expected, heard]=card.querySelectorAll('.compare');
                const actions=card.querySelector('.actions');
                return card.querySelector('.location').textContent.includes('第 1 章 · 第 1 句')
                    && expected.querySelector('span').getBoundingClientRect().left===heard.querySelector('span').getBoundingClientRect().left
                    && actions.getBoundingClientRect().top>=heard.getBoundingClientRect().bottom
                    && actions.lastElementChild.classList.contains('primary');
            })()"""))
            self.assertEqual(c.js("comparison('我们一起走。','我们走')[0].querySelectorAll('mark').length"),2)
            self.assertEqual(c.js("comparison('三百年甲','300年乙',{},[],[[],[[0,3,'三百']]]).map(p=>p.querySelector('mark').textContent)"),["甲","乙"])
            self.assertEqual(c.js("comparison('在妈','再马',{在:'zai4',再:'zai4'})[0].querySelector('mark').textContent"),"妈")
            c.js("$('allBooks').click();$('scan').click()")
            c.until("!busy")
            self.assertEqual(posts[0]["targets"], [["book","test"],["second","test"]])
            self.assertEqual(scopes[-1],posts[0]["targets"])
            c.until("$('progress').textContent.includes('25.0%') && $('progress').textContent.includes('1分5秒')")
            c.js("$('pause').click()")
            c.until("!busy && $('pause').textContent==='继续检测'")
            c.js("$('pause').click()")
            c.until("!busy && $('pause').textContent==='暂停检测'")
            self.assertEqual([x["action"] for x in posts],["scan","pause","resume"])
            c.js("$('all').click()")
            c.until("!busy && selected.size===51")
            c.js("$('next').click()")
            c.until("!busy && document.querySelectorAll('article').length===1")
            c.js("document.querySelector('article button:nth-child(2)').click()")
            c.until("!busy && selected.size===50 && offset===0")
            c.js("window.confirm=()=>true;$('attempts').value=4;$('regen').click()")
            c.until("!busy && !selected.size")
            self.assertEqual(posts[-1]["action"], "regenerate")
            self.assertEqual(posts[-1]["tokens"], [str(i) for i in range(50)])
            self.assertEqual(posts[-1]["max_attempts"],4)
            c.until("failedOnly && $('regenBar').value===50 && document.querySelectorAll('article').length===1")
            c.js("$('scope').click()")
            c.until("!busy && !failedOnly")
            c.js("document.querySelector('article button:last-child').click()")
            c.until("!busy")
            self.assertEqual(posts[-1], {"action":"regenerate","tokens":["0"],"max_attempts":4})
            rows[-1]["can_regen"]=False
            c.js("$('all').click()")
            c.until("!busy && selected.size===50 && $('regen').disabled && !$('ignore').disabled")
            c.js("window.confirm=()=>false;$('ignore').click()")
            c.until("!busy && selected.size===50")
            c.js("window.confirm=()=>true;$('ignore').click()")
            c.until("!busy && !selected.size && $('notice').textContent.includes('已忽略 50')")
            self.assertEqual(posts[-1]["action"],"ignore")
            self.assertEqual(len(posts[-1]["tokens"]),50)
            legacy=True
            ids=[format(i,"064x")[::-1] for i in range(1563)]
            rows.extend(dict(token=t,book_name="旧接口",variant_id="test",sentence_index=i,
                             text="测试",heard="其他",part=0,chapter=0,can_regen=True) for i,t in enumerate(ids))
            c.js("$('all').click()")
            c.until("!busy && selected.size===1563 && !$('regen').disabled")
            c.js("$('regen').click()")
            c.until("!busy && !selected.size")
            self.assertEqual(posts[-1],{"action":"regenerate","tokens":ids,"max_attempts":4})
            c.js("$('all').click()")
            c.until("!busy && selected.size===1563")
            c.js("$('ignore').click()")
            c.until("!busy && $('notice').textContent.includes('已忽略 1563') && $('items').textContent.includes('没有待复核')")
            self.assertEqual(posts[-1],{"action":"ignore","tokens":ids})
            self.assertFalse(c.errors)
            c.js("document.querySelector('.checks a[href=pronunciation]').click()")
            c.until("document.querySelector('#find') && !document.querySelector('#find').disabled && document.querySelector('#book').value")
            self.assertEqual(c.js("document.querySelector('.checks [aria-current]').getAttribute('href')"),"pronunciation")
            self.assertTrue(c.js("document.querySelector('.checks a[href=sense]').href.endsWith('/tts/sense')"))
            c.js("$('save').click()")
            c.until("$('msg').textContent.includes('已保存')")
            c.js("$('find').click()")
            c.until("!$('scan').disabled && document.querySelector('main').textContent.includes('沐猴罐')")
            def check_numbers(total):
                self.assertEqual(c.js("$('listCount').textContent"),f"（共 {total} 条）")
                self.assertEqual(c.js("Array.from(document.querySelectorAll('.ordinal'),e=>e.textContent)"),
                                 [f"{i} / {total}" for i in range(1,total+1)])
            check_numbers(3)
            c.js("$('scan').click()")
            c.until("$('msg').textContent.includes('检测完成') && document.querySelector('main').textContent.includes('读音不符')")
            self.assertTrue(c.js("document.querySelector('article').textContent.includes('当前试听输出（对应文本）')"))
            self.assertEqual(c.js("Array.from(document.querySelectorAll('article .row button:not([hidden])')).map(b=>b.textContent)"),["试听当前录音","忽略当前改字","重新合成"])
            c.js("document.querySelector('.redo').click()")
            c.until("document.querySelectorAll('article .listen audio').length===2")
            self.assertTrue(c.js("""(()=>{
                const [a,b]=document.querySelectorAll('article .listen audio');
                return a.src.startsWith('blob:') && b.src.startsWith('data:audio/') &&
                    a.parentNode.textContent==='原版' && b.parentNode.textContent==='重新合成语料' &&
                    [a,b].every(el=>el.offsetWidth>0 && el.offsetWidth<=420) &&
                    b.parentNode.nextElementSibling.textContent==='替换' &&
                    b.parentNode.nextElementSibling.getBoundingClientRect().top>=b.getBoundingClientRect().bottom &&
                    a.getBoundingClientRect().top>=document.querySelector('article .row').getBoundingClientRect().bottom &&
                    b.getBoundingClientRect().top>a.getBoundingClientRect().bottom;
            })()"""))
            c.js("HTMLMediaElement.prototype.play=async()=>{};document.querySelector('article .row button').click()")
            self.assertTrue(c.js("Math.abs(document.querySelector('article .row').getBoundingClientRect().right-document.querySelector('.redo').getBoundingClientRect().right)<2"))
            c.js("window.kept=document.querySelector('main').lastElementChild;window.confirm=()=>true;document.querySelector('article .row button:nth-child(2)').click()")
            c.until("document.querySelectorAll('article').length===1 && $('msg').textContent.includes('已放行')")
            self.assertTrue(c.js("kept.isConnected && $('scan').disabled"))
            check_numbers(1)
            self.assertEqual(len(listings),1)
            self.assertEqual(passed,["沐猴冠","宰相"])
            c.js("$('passed').value='';$('savePassed').click()")
            c.until("$('msg').textContent.includes('已保存 0')")
            c.js("$('find').click()")
            c.until("!!document.querySelector('article')")
            self.assertFalse(c.js("document.querySelector('main').textContent.includes('乳秀')"))
            c.js("$('includeDone').click()")
            c.until("document.querySelector('main').textContent.includes('乳秀') && !!document.querySelector('article b:not([hidden])')")
            check_numbers(4)
            c.js("$('includeDone').click()")
            c.until("!document.querySelector('main').textContent.includes('乳秀') && !!document.querySelector('.redo:not(:disabled)')")
            c.js("document.querySelector('.redo').click()")
            c.until("!!document.querySelector('.adopt:not([hidden]):not(:disabled)')")
            c.js("document.querySelectorAll('article audio')[1].dispatchEvent(new Event('playing'));document.querySelector('.adopt').click()")
            c.until("$('msg').textContent.includes('移出清单') && !document.querySelector('article .redo')")
            check_numbers(2)
            c.js("$('includeDone').click()")
            c.until("document.querySelectorAll('.pick').length===2 && !$('all').disabled")
            c.js("$('all').click();$('attempts').value=2;$('batch').click()")
            c.until("$('batchBar').value===1 && $('batchText').textContent.includes('第 2 次') && $('batch').disabled")
            c.js("$('pauseBatch').click()")
            c.until("$('pauseBatch').textContent==='继续'")
            c.js("location.reload()")
            c.until("document.querySelector('#pauseBatch')?.textContent==='继续' && !document.querySelector('#batchProgress').hidden")
            c.js("window.confirm=()=>true;$('pauseBatch').click()")
            c.until("$('msg').textContent.includes('仅显示本次未通过') && $('batchBar').value===2")
            self.assertEqual(control,["pause","resume"])
            self.assertEqual(len(batches[0]["items"]),2)
            self.assertEqual(batches[0]["max_attempts"],2)
            self.assertTrue(c.js("document.querySelector('main').textContent.includes('读音不符')"))
            self.assertTrue(c.js("rows[0].position[3]==='new' && $('batchText').textContent.includes('已替换 2')"))
            check_numbers(1)
            c.js("$('includeDone').checked=false;$('allBooks').click();$('find').click()")
            c.until("!$('find').disabled && rows.length===2 && document.querySelector('main').textContent.includes('第二本')")
            check_numbers(6)
            c.js("$('scan').click()")
            try:
                c.until("$('scanCurrent').textContent.includes('第二本') && $('scanBar').value===1")
                self.assertTrue(c.js("$('scanTitle').textContent.includes('50%') && $('scanCurrent').textContent.includes('第 2 / 2 组')"))
                self.assertTrue(c.js("$('scanTime').textContent.includes('预计剩余') && $('groupStats').children.length===2"))
            finally:
                allow_second.set()
            c.until("$('scanTitle').textContent.includes('100%') && $('msg').textContent.includes('检测完成')")
            self.assertTrue(c.js("$('scanCurrent').textContent.includes('待复核 2 条') && !$('scanProgress').classList.contains('active')"))
            c.js("$('all').click();$('batch').click()")
            c.until("!$('find').disabled && $('msg').textContent.includes('仅显示本次未通过')")
            self.assertEqual([x["book"] for x in batches[-1]],["book","second"])
            self.assertTrue(all(len(x["items"])==1 for x in batches[-1]))
            c.js("$('find').click()")
            c.until("!$('find').disabled && rows.length===2")
            c.js("document.querySelector('article[data-book=second] .row button:nth-child(2)').click()")
            c.until("!$('find').disabled && $('msg').textContent.includes('已放行')")
            self.assertEqual(c.js("document.querySelectorAll('article[data-book=book]').length"),3)
            self.assertEqual(c.js("document.querySelectorAll('article[data-book=second]').length"),1)
            self.assertEqual(c.js("$('passed').value"),"")
            large=True
            c.js("$('find').click()")
            c.until("!$('find').disabled && rows.length===8119 && main.children.length===500")
            c.js("main.querySelector('.pick').click();statusOf(rows[0],'已检测');scrollTo(0,document.documentElement.scrollHeight)")
            c.until("main.lastElementChild.querySelector('.ordinal').textContent==='8119 / 8119'")
            self.assertEqual(c.js("main.children.length"),500)
            c.js("scrollTo(0,0)")
            c.until("first===0 && main.querySelector('.pick').checked && main.firstElementChild.textContent.includes('已检测')")
            c.js("$('all').click();$('attempts').value=1;window.confirm=msg=>{window.promptText=msg;return false};$('batch').click()")
            self.assertTrue(c.js("promptText.includes('8119') && main.children.length===500 && visible.size===500"))
            c.js("window.confirm=()=>true;$('batch').click()")
            c.until("!$('find').disabled && $('msg').textContent.includes('仅显示本次未通过')")
            self.assertEqual([len(b["items"]) for b in batches[-1]],[4060,4059])
            self.assertFalse(c.errors)

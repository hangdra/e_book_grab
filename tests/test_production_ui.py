"""Real browser and standalone production router with a simulated microphone."""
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
from unittest.mock import patch
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace

from tests.test_batch_progress_layout import BROWSER, CDP

sys.path.insert(0, str(Path(__file__).resolve().parents[1]/"synthesis/src"))

@unittest.skipUnless(BROWSER, "Chromium unavailable")
class ProductionBrowser(unittest.TestCase):
    def test_save_listen_restore(self):
        import uvicorn
        import numpy as np
        from websockets.sync.client import connect
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.dict(os.environ, EBOOK_DATA_DIR=str(root), EBOOK_TTS_DATA_DIR=str(root/"tts"),
                                     NOVEL_TTS_DATA_DIR=str(root/"tts"), EBOOK_LOCAL_REVISION_TOKEN="fixture"))
        from novel_tts.production.__main__ import standalone_app
        app = standalone_app()
        from novel_tts.production.workflow import encode
        sample = root/"sample.wav"
        sample.write_bytes(encode(16000, .1*np.sin(np.arange(16000)*.12)))

        sk = self.enterContext(socket.socket())
        sk.bind(("127.0.0.1", 0))
        port = sk.getsockname()[1]
        server = uvicorn.Server(uvicorn.Config(app, lifespan="off", log_level="error"))
        thread = threading.Thread(target=lambda:server.run(sockets=[sk]), daemon=True)
        thread.start()
        self.addCleanup(thread.join, 10)
        self.addCleanup(setattr, server, "should_exit", True)
        if os.getenv("PRODUCTION_TEST_GATEWAY")=="1":
            from reader_app.tts_proxy import proxy_tts_request
            class Gateway(BaseHTTPRequestHandler):
                do_GET = do_POST = do_PUT = proxy_tts_request
                def log_message(self, *args):
                    pass
                def _send_api_error(self, code, message):
                    self.send_error(code)

            gateway = self.enterContext(ThreadingHTTPServer(("127.0.0.1",0),Gateway))
            gateway.local_speech = SimpleNamespace(proxy_target=lambda:("127.0.0.1",sk.getsockname()[1]),revision_token="fixture")
            threading.Thread(target=gateway.serve_forever, daemon=True).start()
            self.addCleanup(gateway.shutdown)
            port = gateway.server_port
        profile = root / "chrome"
        proc = subprocess.Popen([BROWSER, "--headless=new", "--disable-gpu", "--disable-background-networking",
            "--no-first-run", "--disable-extensions", "--no-proxy-server", "--no-default-browser-check",
            "--use-fake-device-for-media-stream", "--use-fake-ui-for-media-stream",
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
            c.call("Page.navigate", url=f"http://127.0.0.1:{port}/tts/production")
            c.until("document.querySelector('#warmth') !== null")
            c.js("$('name').value='本机试音';$('create').click()")
            c.until("document.querySelector('#rev').textContent.includes('版本')")
            self.assertTrue(c.js("!!$('record').offsetWidth && !$('all').offsetWidth && !$('take').offsetWidth"))
            c.call("Emulation.setDeviceMetricsOverride",width=375,height=780,deviceScaleFactor=1,mobile=True)
            for step in ["room","capture","clone","blind"]:
                c.js(f"document.querySelector('[data-step={step}]').click()")
                self.assertTrue(c.js(f"document.querySelector('[aria-current=step]').dataset.step==='{step}' && document.documentElement.scrollWidth<=375"), step)
            self.assertTrue(c.js("$('blindStart').disabled"))
            for key, mode in [('A1','讲解'),('B2','聊天'),('C1','中英数字'),('D1','自由聊')]:
                c.js(f"$('slot').value='{key}';$('slot').onchange()")
                self.assertIn(mode+'模式', c.js("$('readMode').textContent"))
                self.assertTrue(c.js(f"$('scriptText').textContent===prompts['{key}']"))
            self.assertIn('不用念题', c.js("$('readMode').textContent"))
            c.js("go('capture');$('slot').value='B2';$('slot').onchange();$('editPrompt').click()")
            self.assertTrue(c.js("$('promptEditor').open"))
            c.js("$('promptBody').value='今天一起散步吗？';$('promptHint').value='像邀请朋友';$('savePrompt').click()")
            c.until("!$('promptEditor').open && $('scriptText').textContent==='今天一起散步吗？'")
            c.js("window.editReload=true")
            c.call("Page.reload")
            c.until("!window.editReload && document.querySelectorAll('#slot option').length===12")
            c.js("$('slot').value='B2';$('slot').onchange()")
            self.assertTrue(c.js("$('readMode').textContent.includes('像邀请朋友') && $('scriptText').textContent==='今天一起散步吗？'"))
            from novel_tts.production.evaluate import compare
            diff = compare('🎧今天去公园散步', '🎧今去大公园跑步')
            lines = c.js("""(()=>{
                const box=document.createElement('div');
                renderReading(box,%s);
                return [...box.querySelectorAll('.readingLine')].map(line=>
                    [line.textContent,...Array.from(line.querySelectorAll('mark'),m=>m.textContent)])
            })()""" % json.dumps(diff))
            self.assertEqual(lines, [['原稿🎧今天去公园散步','天','','散'],
                                     ['转写🎧今去大公园跑步','','大','跑']])
            c.call("Emulation.clearDeviceMetricsOverride")
            c.js("$('post').click()")
            self.assertTrue(c.js("$('importer').open && !$('record').offsetWidth && !!$('all').offsetWidth"))
            doc = c.call("DOM.getDocument")["root"]["nodeId"]
            file_id = c.call("DOM.querySelector",nodeId=doc,selector="#file")["nodeId"]
            c.call("DOM.setFileInputFiles",nodeId=file_id,files=[str(sample)])
            c.js("$('upload').click()")
            c.until("!!document.querySelector('#assets input:checked')")
            c.js("go('capture')")
            self.assertTrue(c.js("!$('settings').offsetWidth && !$('transcribe').closest('details').offsetWidth && $('bind').hidden"))
            c.js("document.querySelector('#assets input').click()")
            self.assertTrue(c.js("!!$('bind').offsetWidth && $('bind').textContent.includes($('slot').value)"))
            c.js("""const source=$('assets').querySelector('input:checked').value;
                state.runs.push({id:'fixture',snapshot:{slot:'B2',prompt:'当时的聊天稿',inputs:[source],steps:['transcribe']},results:[]});
                renderAssets([source])""")
            self.assertIn('B2 · 聊天 2/3', c.js("$('assets').textContent"))
            self.assertIn('参考稿：当时的聊天稿', c.js("$('assets').textContent"))
            self.assertTrue(c.js("$('bind').hidden"))
            c.js("state.runs.at(-1).results.push({source,metrics:{heard:'实际说的话'}});state.confirmed.B2='fixture';renderAssets([source])")
            self.assertNotIn('实际说的话', c.js("$('assets').innerText"))
            c.js("document.querySelector('#assets details summary').click()")
            self.assertIn('实际说的话', c.js("$('assets').innerText"))
            self.assertIn('已确认 · 聊天 2/3', c.js("$('assets').textContent"))
            c.js("""for(const slot of ['D1','D2']){
                state.runs.at(-1).snapshot={slot,inputs:[source],steps:['transcribe']};
                renderAssets([source]);
                if(!$('assets').innerText.includes('当前话题（供参考）：'+prompts[slot]))throw Error(slot)
            }""")
            self.assertTrue(c.js("$('bind').hidden"))
            c.js("go('post')")
            self.assertIn('转写：实际说的话', c.js("$('assets').innerText"))
            self.assertIn(sample.name, c.js("$('assets').innerText"))
            c.js("state.runs.at(-1).corrections=[{transcript:'校订内容'}];renderAssets([source])")
            self.assertIn('校订转写：校订内容', c.js("$('assets').innerText"))
            c.js("delete state.confirmed.B2;state.runs.pop();renderAssets([source])")
            self.assertIn('暂无转写', c.js("$('assets').innerText"))
            self.assertFalse(c.js("!!document.querySelector('.takeConfirmed')"))
            self.assertFalse(c.js("Array.from(document.querySelectorAll('input[type=checkbox]')).some(x=>x.offsetWidth&&!x.closest('#assets'))"))
            c.js("$('all').click()")
            c.until("document.querySelector('#runs').textContent.includes('采用结果')")
            self.assertIn('→ 暖声', c.js("$('assets').innerText"))
            self.assertTrue(c.js("""(()=>{
                const [a,b]=document.querySelectorAll('#runs .pair > button');
                return a.offsetTop===b.offsetTop && a.offsetLeft<b.offsetLeft && a.dataset.asset!==b.dataset.asset
            })()"""))
            for index, label in enumerate(('原声','生成音频'),1):
                c.js(f"document.querySelector('#runs .pair > button:nth-of-type({index})').click()")
                c.until(f"$('player').readyState>0 && $('playing').textContent.includes('{label}')")
            c.js("document.querySelector('#runs article .row:last-child button').click()")
            c.until("$('runs').textContent.includes('已采用')")
            c.js("window.beforeReload=true")
            c.call("Page.reload")
            c.until("!window.beforeReload")
            c.until("document.readyState==='complete' && document.querySelector('#postMode')?.value==='warmth' && document.querySelector('#runs').textContent.includes('已采用')")
            c.until("document.querySelectorAll('#slot option').length===12")
            self.assertTrue(c.js("$('post').getAttribute('aria-pressed')==='true'"))
            c.js("document.querySelector('[data-step=room]').click();$('record').click()")
            self.assertTrue(c.js("$('micOptions').disabled && micProfile().mode==='raw'"))
            self.assertNotIn("已采用", c.js("$('runs').textContent"))
            c.until("document.querySelector('#runs canvas')!==null")
            self.assertTrue(c.js("!!roomReport() && $('micActual').textContent.includes('实际') && $('assets').textContent.includes('原始录音')"))
            def select_mode(mode):
                c.js(f"$('micMode').value='{mode}';$('micMode').dispatchEvent(new Event('change',{{bubbles:true}}))")
                return c.js("micProfile().audio")
            self.assertEqual(select_mode("default"), {"channelCount":1})
            self.assertTrue(c.js("!roomReport() && $('take').disabled"))
            self.assertEqual(select_mode("light"), {"channelCount":1,"noiseSuppression":True,
                                                    "autoGainControl":False,"echoCancellation":False})
            select_mode("custom")
            c.js("$('autoGainControl').click();$('echoCancellation').click()")
            self.assertEqual(c.js("micProfile().audio"), {"channelCount":1,"noiseSuppression":False,
                                                         "autoGainControl":True,"echoCancellation":True})
            self.assertEqual(select_mode("raw"), {"channelCount":1,"noiseSuppression":False,
                                                  "autoGainControl":False,"echoCancellation":False})
            self.assertTrue(c.js("!!roomReport()"))
            self.assertTrue(c.js("$('assets').textContent.includes('5.00 秒')"))
            self.assertEqual(c.js("humPeak(Float32Array.from({length:40000},(_,i)=>.001*Math.sin(i*Math.PI/80)),8000).hz"),50)
            self.assertTrue(c.js("!humPeak(new Float32Array(40000),8000)"))
            c.js("document.querySelector('#assets .inspect').click()")
            c.until("!$('hum').hidden && $('hum').textContent.includes('Hz')")
            c.js("window.confirm=s=>{window.question=s;return false};document.querySelector('#assets .inspect').nextElementSibling.click()")
            c.until("!!window.question")
            self.assertTrue(c.js("question.includes('永久删除') && $('assets').textContent.includes('5.00 秒')"))
            self.assertTrue(c.js("""(()=>{
                const saved=state.runs;
                const current=roomReport();
                state.runs=[{snapshot:{steps:['effects']},status:'running'},...saved,current];
                renderRuns();$('past').open=true;
                const ok=$('pastList').querySelectorAll('article').length===1 &&
                    $('pastList').querySelector('button').textContent==='回听' &&
                    !document.querySelector('#runs .remove,#runs .toggleResult') &&
                    $('runs').querySelectorAll('article').length===1;
                state.runs=saved;renderRuns();return ok
            })()"""))
            c.js("window.confirm=()=>true;document.querySelector('#assets .inspect').nextElementSibling.click()")
            c.until("$('notice').textContent.includes('已永久删除')")
            self.assertTrue(c.js("$('hum').hidden && !$('assets').textContent.includes('5.00 秒')"))
            c.js("window.beforeReload=true")
            c.call("Page.reload")
            c.until("!window.beforeReload && document.querySelector('#rev')?.textContent.includes('版本')")
            self.assertTrue(c.js("!$('assets').textContent.includes('5.00 秒') && !state.runs.some(r=>r.snapshot.steps.includes('environment'))"))
            select_mode("light")
            c.js("$('record').click()")
            c.until("!!roomReport() && $('assets').textContent.includes('轻度降噪')")
            c.js("window.beforeReload=true")
            c.call("Page.reload")
            c.until("!window.beforeReload && !!document.querySelector('#runs canvas')")
            self.assertTrue(c.js("micProfile().mode==='light' && !!roomReport() && $('micActual').textContent.includes('降噪')"))
            c.js("""(async()=>{
                
                const wav=await api(project+'/assets/'+state.assets[0].id);
                const {id}=await api(project+'/assets','POST',wav);
                window.oldTake=id;
                await reloadRuns();
                roomReport().results[0].metrics.verdict='安静';
                state.runs.unshift({id:'fixture',status:'succeeded',corrections:[],
                    snapshot:{steps:['transcribe'],inputs:[id],slot:'B2',config:{},revision:state.revision},
                    results:[{source:id,output:id,metrics:{heard:'测试',verdict:'读法一致'}}]});
                go('capture');$('slot').value='B2';$('slot').onchange();
                const next=document.querySelector('#runs button.primary');
                const panel=document.querySelector('#runs .readingLine').closest('details');
                if(panel.open||panel.innerText.includes('测试'))throw Error('转写应默认折叠');
                panel.querySelector('summary').click();
                if(!panel.innerText.includes('测试'))throw Error('展开后应显示转写');
                if(next?.textContent!=='听认通过，下一条' ||
                   getComputedStyle(next).backgroundColor===getComputedStyle(document.querySelector('#runs .retake')).backgroundColor)
                    throw Error('读法一致时需突出下一条按钮');
                const take=state.runs[0];
                state.runs.push({...take,id:'earlier'}, {...take,snapshot:{...take.snapshot,slot:'A1'}});
                renderRuns();
                if($('pastList').querySelectorAll('button').length!==1 ||
                   !$('pastList').textContent.includes('聊天 2') || $('pastList').textContent.includes('重录'))
                    throw Error('历史只应包含同题回听');
                go('clone');
                if($('runs').children.length!==1 || !$('past').hidden || $('assets').children.length ||
                   $('runs').textContent.includes('测试'))throw Error('克隆页混入录音');
                go('capture');
                state.confirmed.B2='fixture';
                renderRuns();
                document.querySelector('#runs .retake').click()
            })()""")
            c.until("!$('finish').hidden && $('slot').value==='B2' && state.assets.some(a=>a.id===oldTake)")
            self.assertTrue(c.js("!!roomReport() && !!stream.active && state.confirmed.B2==='fixture'"))
            c.js("$('stop').click();go('room')")
            select_mode("custom")
            self.assertTrue(c.js("$('autoGainControl').checked && $('echoCancellation').checked && !roomReport()"))
            self.assertTrue(c.js("!document.getElementById('consent')"))
            c.js("go('clone')")
            c.until("document.querySelectorAll('#pool input').length===9")
            self.assertTrue(c.js("!document.querySelector('[data-step=reference]') && !$('nodes').offsetHeight"))
            c.until("document.querySelectorAll('#trialChecks input:checked').length===3")
            self.assertEqual(c.js("Array.from(document.querySelectorAll('#trialChecks section'),s=>s.querySelectorAll('input[type=checkbox]').length)"),[1,1,1])
            c.js("for(const [id,v] of [['speakerThreshold','0.81'],['speakerRetries','3']]){$(id).value=v;$(id).dispatchEvent(new Event('change'))}")
            c.js("document.querySelector('#recordChecks input[value=ending]').click();window.beforeReload=true")
            c.call("Page.reload")
            c.until("!window.beforeReload && document.querySelectorAll('#pool input').length===9")
            self.assertFalse(c.js("document.querySelector('#recordChecks input[value=ending]').checked"))
            self.assertTrue(c.js("+$('speakerThreshold').value===0.81 && +$('speakerRetries').value===3"))
            c.js("$('noChecks').click()")
            self.assertTrue(c.js("$('speakerThreshold').disabled && $('speakerRetries').disabled"))
            self.assertEqual(c.js("document.querySelectorAll('#trialChecks input:checked').length"),0)
            c.js("document.querySelector('#pool .voiceTile[data-kind=builtin] .tools button:last-child').click()")
            c.until("document.querySelectorAll('#pool input').length===8")
            c.js("document.querySelector('#restoreVoices button').click()")
            c.until("document.querySelectorAll('#pool input').length===9")
            for width in (375,1280):
                c.call("Emulation.setDeviceMetricsOverride",width=width,height=800,deviceScaleFactor=1,mobile=False)
                self.assertTrue(c.js("$('pool').scrollWidth<=$('pool').clientWidth && $('cloneSetup').scrollWidth<=$('cloneSetup').clientWidth"))
            c.call("Emulation.clearDeviceMetricsOverride")
            c.js("$('corpusKind').value='article';corpusFields();$('corpusArticle').value='风停了。雨也停了。';$('excerptMode').value='paragraph'")
            c.js("$('allChecks').click();$('selectAll').click()")
            self.assertTrue(c.js("!$('generate').disabled && $('selected').textContent.includes('9')"))
            from novel_tts.production import casting
            with patch("novel_tts.production.auditions.sense_check.recognize",return_value="风停了雨也停了"), patch.object(casting,"identity",return_value={"model":"Custom"}), patch.object(
                    casting,"synthesize",side_effect=lambda *args,**kwargs:(
                        encode(24000,(raw:=(.1*np.sin(np.arange(24000)*(.12 if args[-1]=="Serena" else .16))).astype("<f4"))),
                        {"model_sha256":"mock","rate":24000},raw.tobytes())):
                c.js("$('selectNone').click();document.querySelectorAll('#pool input')[0].click();document.querySelectorAll('#pool input')[1].click();$('generate').click()")
                c.until("document.querySelectorAll('#cards article').length===2")
                self.assertEqual(c.js("$('trialScript').textContent"),"风停了。雨也停了。")
                self.assertNotIn("Serena",c.js("$('cards').textContent"))
                c.js("window.lastSample=$('cards').lastElementChild;window.firstSample=$('cards').firstElementChild")
                for width in (375,1280):
                    c.call("Emulation.setDeviceMetricsOverride",width=width,height=800,deviceScaleFactor=1,mobile=False)
                    self.assertEqual(c.js("firstSample.offsetTop===lastSample.offsetTop"),width==1280)
                    self.assertTrue(c.js("$('cards').scrollWidth<=$('cards').clientWidth"))
                c.call("Emulation.clearDeviceMetricsOverride")
                self.assertTrue(c.js("!!$('roundActions').offsetWidth"))
                self.assertTrue(c.js("!!firstSample.querySelector('.sampleActions').children[1].offsetWidth"))
                self.assertTrue(c.js("!!firstSample.querySelector('.reject').offsetWidth"))
                c.js("firstSample.querySelector('.reject').click()")
                self.assertTrue(c.js("firstSample.matches('.rejected:last-child')"))
                c.js("firstSample.querySelector('.reject').click()")
                self.assertTrue(c.js("firstSample.matches(':first-child:not(.rejected)')"))
                c.js("lastSample.querySelector('.sampleActions').children[1].click()")
                self.assertTrue(c.js("$('cards').firstElementChild===lastSample && lastSample.matches('.promoted') && $('roundActions').children[1].disabled"))
                c.js("firstSample.querySelector('.sampleActions').children[1].click()")
                self.assertFalse(c.js("$('roundActions').children[1].disabled"))
                c.js("""(()=>{
                    const original=window.fetch;
                    window.progressSamples=[];
                    window.fetch=async(url,options)=>{
                        if(url.endsWith('/trials'))return Response.json({id:'slow'});
                        if(!url.endsWith('/trials/slow'))return original(url,options);
                        await new Promise(resolve=>setTimeout(resolve,100));
                        progressSamples.push([$('listenStatus').textContent,$('cards').offsetTop]);
                        if(progressSamples.length===3){
                            window.fetch=original;
                            return Response.json({status:'failed',error:'模拟结束'});
                        }
                        return Response.json({status:'running',done:progressSamples.length-1,total:2});
                    };
                    $('roundActions').children[1].click();
                })()""")
                c.until("$('listenStatus').textContent==='模拟结束'")
                self.assertTrue(c.js("progressSamples.slice(1).every(([msg])=>msg.includes('正在合成')) && new Set(progressSamples.map(x=>x[1])).size===1"))
                c.js("lastSample.querySelector('.reject').click()")
                self.assertTrue(c.js("lastSample.matches('.rejected:not(.promoted)') && $('roundActions').children[1].disabled"))
                c.js("lastSample.querySelector('.sampleActions').children[1].click()")
                self.assertTrue(c.js("lastSample.matches('.promoted:not(.rejected)')"))
                c.js("lastSample.querySelector('.sampleActions').children[1].click()")
                self.assertTrue(c.js("$('cards').lastElementChild===lastSample && !lastSample.matches('.promoted')"))
                c.js("window.beforeReload=true;markQueue.then(()=>window.savedMarks=true)")
                c.until("window.savedMarks===true")
                c.call("Page.reload")
                c.until("!window.beforeReload && document.querySelectorAll('#cards article.promoted').length===1")
                self.assertTrue(c.js("""
                    $('runs').textContent.includes('2 个样本 · 未揭晓') &&
                    $('runs').textContent.includes('风停了。雨也停了。') &&
                    !$('runs').textContent.includes('Serena') && !$('pool').textContent.includes('永久删除')
                """))
                self.assertFalse(c.js("$('cards').textContent.includes('最终选定') || !!document.querySelector('#cards [data-history-token]')"))
                c.js("document.querySelector('#cards article button.primary').click()")
                c.until("$('cards').textContent.includes('Serena')")
                self.assertEqual(c.js("document.querySelectorAll('#remainingVoices button').length"),7)
                c.js("document.querySelector('#remainingVoices button').click()")
                self.assertFalse(c.js("$('roundActions').children[1].disabled"))
                c.js("document.querySelector('#remainingVoices button').click()")
                self.assertTrue(c.js("$('roundActions').children[1].disabled"))
                self.assertIn("本轮最终选定",c.js("$('cards').textContent"))
                self.assertIn("入选 1 轮 · 最终选定 1 次",c.js("$('cards').textContent"))
                c.js("document.querySelector('#winner button.primary').click()")
                c.until("$('winner').textContent.includes('已保存')")
                c.js("$('leave').click()")
                c.until("document.querySelectorAll('#pool input').length===12 && document.querySelectorAll('#pool details input').length===2")
                self.assertTrue(c.js("$('runs').textContent.includes('已揭晓') && $('runs').textContent.includes('回听结果')"))
                c.js("$('dubbing').click()")
                c.until("$('versions').options.length===1")
                c.js("$('bindVersion').click()")
                c.until("$('bound').textContent.startsWith('已绑定')")
                c.js("$('pipeSettings').open=true;document.querySelector('#preNodes input[value=width]').click()")
                c.js("document.querySelector('#postNodes input[value=verify]').click()")
                self.assertTrue(c.js("$('autoPick').disabled && !$('autoPick').checked && $('autoCut').disabled"))
                c.js("document.querySelector('#postNodes input[value=verify]').click();$('autoPick').click()")
                c.js("document.querySelector('#preNodes input[value=width]').closest('.row').querySelector('button').click()")
                self.assertEqual(c.js("currentPlan().before.join(',')"),"space,width,sentence,limit")
                c.js("$('templateName').value='测试管道';$('saveTemplate').click()")
                c.until("$('savedPipes').options.length===2")
                c.js("document.querySelector('#preNodes input[value=reader]').click()")
                self.assertEqual(c.js("currentPlan().before.join(',')"),"space,width,reader,limit")
                c.js("$('savedPipes').dispatchEvent(new Event('change'))")
                self.assertEqual(c.js("currentPlan().before.join(',')"),"space,width,sentence,limit")
                self.assertEqual(c.js("batchConfig().checks.final.fallback"),"previous")
                c.js("$('draft').value='早上好，今天一起去图书馆读点书吧。'.repeat(1600);$('splitDraft').click()")
                c.until("readingValues.length>=1600 && document.querySelectorAll('#expected input').length===150")
                c.js("document.querySelectorAll('#expected button')[1].click()")
                self.assertTrue(c.js("document.querySelector('#expected summary').textContent.startsWith('151')"))
                c.js("$('makeBook').click()")
                c.until("$('batchNotice').textContent.includes('已登记')")
                c.js("$('pipeSettings').open=false")
                c.js("$('draft').value='今天下雨了。明天去公园。你觉得呢？';$('draft').dispatchEvent(new Event('input',{bubbles:true}))")
                c.until("document.querySelectorAll('#expected input').length===3")
                self.assertIn("12 次合成",c.js("$('pipePreview').textContent"))
                c.js("const field=document.querySelectorAll('#expected input')[1];field.value='明天去公园呀。';field.dispatchEvent(new Event('input',{bubbles:true}));window.draftBefore=true")
                c.js("window.draftProject=$('project').value;$('newProject').click();$('name').value='第二个隔离项目';$('create').click()")
                c.until("$('project').value!==draftProject && $('draft').value==='' && !$('room').hidden")
                c.js("$('dubbing').click()")
                c.until("!$('scriptPanel').hidden && !$('noVoice').hidden && !$('bound').textContent.startsWith('已绑定')")
                c.js("$('draft').value='隔离草稿。';$('draft').dispatchEvent(new Event('input'));$('project').value=draftProject;$('project').dispatchEvent(new Event('change'))")
                c.until("document.querySelectorAll('#expected input').length===3")
                self.assertEqual(c.js("document.querySelectorAll('#expected input')[1].value"),'明天去公园呀。')
                c.call("Page.reload")
                c.until("!window.draftBefore && document.querySelectorAll('#expected input').length===3")
                self.assertEqual(c.js("document.querySelectorAll('#expected input')[1].value"),'明天去公园呀。')
                with patch.object(casting,"digest",return_value="mock"),patch(
                        "novel_tts.production.evaluate.transcribe",return_value=dict(heard="模拟",verdict="读法一致")):
                    c.js("$('produce').click()")
                    c.until("document.querySelectorAll('#lines article').length===3")
                    self.assertIn("重复波形",c.js("$('lines').textContent"))
                    c.js("document.querySelector('#lines article button.primary').click()")
                    c.until("$('lines').textContent.includes('已锁定')")
                    c.js("document.querySelector('#lines .row button').click()")
                    c.until("$('scriptPlayer').src.startsWith('blob:')")
                    c.js("window.savedFile=null;window.oldClick=HTMLAnchorElement.prototype.click;HTMLAnchorElement.prototype.click=function(){window.savedFile=this.href};document.querySelector('#lines .row button:nth-child(3)').click()")
                    c.until("window.savedFile!==null")
                    c.js("HTMLAnchorElement.prototype.click=oldClick; Promise.all([savedFile,$('scriptPlayer').src].map(u=>fetch(u).then(r=>r.arrayBuffer()))).then(([a,b])=>window.sameWav=a.byteLength>44&&a.byteLength===b.byteLength&&new Uint8Array(a).every((v,i)=>v===new Uint8Array(b)[i]))")
                    c.until("window.sameWav===true")
                    with patch("novel_tts.services.sense_check.recognize_many",
                               side_effect=lambda clips:{k:"全部错读" for k,x,r in clips}):
                        c.js("""window.firstScript=$('jobs').value;
                            $('draft').value='第一句来啦。'.repeat(6)+'今天出门散步，顺便买菜回家。'+'最后一句啦。'.repeat(6);
                            $('repeats').value=1;$('sliceSize').value=10;$('splitDraft').click()""")
                        c.until("document.querySelectorAll('#expected input').length===14")
                        c.js("$('produce').click()")
                        c.until("document.querySelectorAll('#lines article').length===14")
                        self.assertEqual(c.js("document.querySelectorAll('#lines article:not([hidden])').length"),2)
                        self.assertEqual(c.js("document.querySelectorAll('#lines article[hidden] button').length"),0)
                        c.js("Array.from($('lines').querySelectorAll('button')).find(b=>b.textContent==='定位问题句').click()")
                        self.assertTrue(c.js("$('line-6').open && $('line-6').textContent.includes('整句核对不符')"))
                        c.js("Array.from($('line-6').querySelectorAll('button')).find(b=>b.textContent.startsWith('听整句')).click()")
                        c.until("$('scriptPlayer').duration===2")
                        c.js("$('jobs').value=firstScript;$('jobs').dispatchEvent(new Event('change'))")
                        c.until("document.querySelectorAll('#lines article').length===3")
                    c.js("document.querySelector('#lines .row button:nth-child(2)').click()")
                    c.until("$('assets').textContent.includes('干声第') && document.querySelector('#assets input:checked')!==null")
                    c.until("!$('masterPanel').hidden && $('postMode').value==='master'")
                    c.js("$('all').click()")
                    c.until("$('runs').textContent.includes('下载此版成片')")
                    self.assertIn('基于干声第',c.js("$('runs').textContent"))
                    c.js("""window.exportByText=label=>Array.from($('runs').querySelectorAll('button')).find(b=>b.textContent===label);
                        $('masterFx').value='水下说话';$('masterFx').dispatchEvent(new Event('change'));
                        $('masterLine').value='2';$('all').click()""")
                    c.until("!!exportByText('下载无特效版')")
                    c.js("""window.exported={};HTMLAnchorElement.prototype.click=function(){
                        const name=this.download;fetch(this.href).then(r=>r.blob()).then(async blob=>{
                          if(name.endsWith('.json'))exported.manifest=JSON.parse(await blob.text());
                          else exported[name.split('-')[0]]=blob.size
                        })};
                        for(const title of ['下载此版成片','下载来源干声','下载无特效版','下载时间清单'])exportByText(title).click()""")
                    c.until("exported.manifest && exported['成片']>44 && exported['干声']>44 && exported['无特效']>44")
                    self.assertEqual(c.js("exported.manifest.timeline.map(x=>x.effect)"),[False,True,False])
                    c.js("HTMLAnchorElement.prototype.click=oldClick")
                    c.js("$('voice').click()")
            from tests.test_production_workflow import blind_fixture
            ids=blind_fixture(c.js("$('project').value"))
            c.js("go('blind');$('refresh').click()")
            c.until("$('assets').textContent.includes('克隆')")
            c.js("document.querySelector('[data-step=blind]').click()")
            c.js("for(const box of document.querySelectorAll('#assets input'))if("+json.dumps(ids)+".includes(box.value))box.click();$('blindStart').click()")
            c.until("document.querySelectorAll('#cards article').length===4")
            self.assertNotIn("Base",c.js("$('cards').textContent"))
            c.js("document.querySelector('#cards article .row button').click()")
            c.until("document.querySelector('#cards button[aria-pressed=true]')!==null")
            c.js("window.beforeReload=true")
            c.call("Page.reload")
            c.until("!window.beforeReload")
            c.until("document.querySelector('#cards button[aria-pressed=true]')!==null")
            c.js("window.confirm=()=>true;document.querySelector('#cards article button.primary').click()")
            c.until("document.querySelector('#roundTitle').textContent.includes('已揭晓')")

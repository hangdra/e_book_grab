"""Manage first paint from exact SQL headers; native HTTP and real Chromium."""
import json
from pathlib import Path
import subprocess
import threading
import time
import urllib.request
from unittest.mock import patch
from tests.test_service import ApiTestBase
from reader_app.server import ApiError
from reader_app import manage_catalog


class ManageCatalogTests(ApiTestBase):
    def _new(self,n=1):
        return self.service.canonical_import(f"第一章 样本 {n}\n\n这是第{n}个测试。另一个句子。",f"目录测试{n}")

    def _get(self,path):
        res=self.session.get(self.base_url+path,timeout=15)
        self.assertEqual(res.status_code,200,res.text[:400]);return res.json()

    def test_cold_exact_summary_and_bounded_real_corpus(self):
        snaps=[self._new(i) for i in range(5)]
        lib=self.admin_server.library;lib.ensure_canonical_views();lib._canonical_rows={}
        # Synthetic legacy index + known local payload; no generated audio.
        key=snaps[0]["work_id"];row=lib.get_book_raw(key);audio=lib.resolve_user_path(row['audio_dir']);audio.mkdir(parents=True,exist_ok=True)
        (audio/'dummy.opus').write_bytes(b'fixture-not-real-audio')
        (audio/'index.json').write_text(json.dumps(dict(voice_id='synthetic',voice_name='fixture',chapters=[dict(index=0,chunks=[dict(duration_ms=1500,audio='dummy.opus',start=0,end=2)])])),'utf8')
        lib._canonical_rows={}
        with (patch.object(self.service,"canonical_snapshot",side_effect=AssertionError('cold full parse')),
              patch.object(lib,"_tree_size",side_effect=AssertionError('first paint scanned audio')),
              patch.object(lib,"_read_corpus_index",side_effect=AssertionError('first paint scanned manifest'))):
            listing=self._get('/api/library/state?directory=1')
        self.assertTrue(listing['directory_only']);self.assertEqual(len(listing['books']),5)
        self.assertIsNone(listing['stats']['with_audio']);self.assertEqual(listing['stats']['audio_checked'],0)
        self.assertTrue(all(b['identity']['chars']>0 and b['audio_size'] is None and b['audio_has_data'] is None and b['audio_stat']=='pending' for b in listing['books']))
        ids=[x['id'] for x in listing['books']]
        with patch.object(self.service,"canonical_snapshot",side_effect=AssertionError('cached summary reparsed')):
            first=self._get('/api/library/manage-details?ids='+','.join(ids[:4]))['books']
            second=self._get('/api/library/manage-details?ids='+ids[4])['books']
            lib._canonical_rows={};legacy=self._get('/api/library/state')
        self.assertEqual(len(first),4);self.assertEqual(len(second),1)
        found=next(b for b in first+second if b['id']==key)
        old=next(b for b in legacy['books'] if b['id']==key)
        self.assertGreater(found['audio_size'],0);self.assertEqual(found['audio_duration_ms'],1500)
        for field in ('audio_size','audio_duration_ms','audio_has_data','audio_full_cover','audio_voice_count','book_md5','book_id','identity'):
            self.assertEqual(found[field],old[field],field)
        response=self.session.get(self.base_url+'/api/library/manage-details?ids='+','.join(ids),timeout=10)
        self.assertEqual(response.status_code,400)

    def test_uncached_revision_stale_race_and_serial_busy(self):
        snap=self._new();lib=self.admin_server.library;key=snap['work_id']
        # Missing durable summary: directory still shows exact current ID but no fake count.
        with patch.object(self.service,'canonical_snapshot',side_effect=AssertionError('directory parsed body')):
            row=self._get('/api/library/state?directory=1')['books'][0]
        self.assertEqual(row['book_id'],snap['book_id']);self.assertTrue(row['identity_pending']);self.assertIsNone(row['identity']['chars'])
        # An explicitly invalidated cache must not return the previous content ID.
        with self.service.db._connection() as db:db.execute('DELETE FROM canonical_identity WHERE work_id=?',(key,))
        with patch.object(self.service,'canonical_snapshot',side_effect=AssertionError('directory parsed uncached body')):
            row=self._get('/api/library/state?directory=1')['books'][0]
        self.assertIsNone(row['book_id']);self.assertTrue(row['identity_pending'])
        current=self._get('/api/library/manage-details?ids='+key)['books'][0]
        self.assertEqual(current['book_id'],snap['book_id']);self.assertFalse(current['identity_pending'])
        entered=threading.Event();allow=threading.Event();output=[];original=manage_catalog._public
        def delayed(*args,**kwargs):
            if kwargs.get('scan'):
                entered.set()
                if not allow.wait(8):raise RuntimeError('fixture timeout')
            return original(*args,**kwargs)
        with patch.object(manage_catalog,'_public',side_effect=delayed):
            thread=threading.Thread(target=lambda:output.append(manage_catalog.details(lib,[key])),daemon=True);thread.start()
            try:
                self.assertTrue(entered.wait(2))
                self.assertTrue(manage_catalog.details(lib,[key])['busy'])
                changed=self.service.canonical_commit(key,snap['revision'],snap['text'].replace('测试。','演示。'))
                # While the audio scan is blocked, authoritative current headers remain available.
                listed=self._get('/api/library/state?directory=1')['books'][0]
                self.assertEqual(listed['book_id'],changed['book_id']);self.assertTrue(listed['identity_pending'])
            finally:allow.set();thread.join(8)
        self.assertEqual(output[0]['books'][0]['detail_state'],'stale')
        latest=self._get('/api/library/manage-details?ids='+key)['books'][0]
        self.assertEqual(latest['book_id'],changed['book_id']);self.assertFalse(latest['identity_pending'])
        # Source read failure is explicit, not a fake zero/full result.
        with patch.object(manage_catalog,'_public',side_effect=OSError('test unavailable')):
            err=manage_catalog.details(lib,[key])['books'][0]
        self.assertEqual(err['detail_state'],'error');self.assertNotIn('audio_size',err)

    def test_chromium_first_paint_while_details_blocked(self):
        from tests.test_batch_progress_layout import CDP
        from tests.manage_cdp import chromium,connect
        BROWSER=chromium()
        if not BROWSER:self.skipTest('Chromium not installed')
        snaps=[self._new(i) for i in range(6)];lib=self.admin_server.library;lib.ensure_canonical_views();lib._canonical_rows={}
        gate1=threading.Event();gate2=threading.Event();entered1=threading.Event();entered2=threading.Event();calls=[];original=manage_catalog.details
        def delayed(shelf,keys):
            calls.append(list(keys));idx=len(calls)
            if idx<=2:
                (entered1 if idx==1 else entered2).set()
                if not (gate1 if idx==1 else gate2).wait(12):raise RuntimeError('fixture timeout')
            return original(shelf,keys)
        profile=Path(self.tempdir.name)/'manage-catalog-chromium'
        opener=urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with (patch.object(manage_catalog,'details',side_effect=delayed),
              patch.object(lib,'_tts_get_json',side_effect=ApiError(502,'isolated no upstream')),
              patch.object(lib,'_tts_post_json',side_effect=ApiError(502,'isolated no upstream')),
              patch.object(self.admin_server.local_speech,'proxy_target',return_value=None)):
            proc=subprocess.Popen([BROWSER,'--headless=new','--disable-gpu','--disable-background-networking','--no-first-run','--no-default-browser-check','--disable-extensions','--no-proxy-server','--mute-audio','--user-data-dir='+str(profile),'--remote-debugging-port=0','about:blank'],stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
            try:
                deadline=time.monotonic()+12
                while not (profile/'DevToolsActivePort').exists() and time.monotonic()<deadline:time.sleep(.05)
                port=(profile/'DevToolsActivePort').read_text().splitlines()[0]
                tab=next(v for v in json.load(opener.open('http://127.0.0.1:'+port+'/json/list',timeout=5)) if v['type']=='page')
                with connect(tab['webSocketDebuggerUrl'],proxy=None) as ws:
                    c=CDP(ws);c.call('Runtime.enable');c.call('Page.enable');c.call('Emulation.setDeviceMetricsOverride',width=1280,height=800,deviceScaleFactor=1,mobile=False)
                    tick=time.perf_counter();c.call('Page.navigate',url=self.base_url+'/manage')
                    c.until("document.querySelectorAll('#books .book-card').length===6")
                    first_ms=1000*(time.perf_counter()-tick);self.assertTrue(entered1.wait(3));self.assertLess(first_ms,4000)
                    self.assertEqual(c.js("document.querySelector('#statAudio').textContent"),'—')
                    self.assertTrue(c.js("[...document.querySelectorAll('#books .book-card')].every(x=>x.textContent.includes('朗读统计中')&&x.textContent.includes('待统计'))"))
                    self.assertTrue(c.js("[...document.querySelectorAll('#books [data-act=compact-audio]')].every(x=>x.disabled)"))
                    # Search remains interactive while first details request is blocked.
                    c.js("(()=>{const i=document.querySelector('#search');i.value='目录测试2';i.dispatchEvent(new Event('input',{bubbles:true}));})()")
                    c.until("document.querySelectorAll('#books .book-card').length===1")
                    c.js("(()=>{const i=document.querySelector('#search');i.value='';i.dispatchEvent(new Event('input',{bubbles:true}));})()")
                    c.until("document.querySelectorAll('#books .book-card').length===6")
                    gate1.set();self.assertTrue(entered2.wait(5))
                    c.until("document.querySelector('#statAudio').textContent==='0 / 4'")
                    self.assertEqual(c.js("[...document.querySelectorAll('#books .book-card')].filter(x=>x.textContent.includes('朗读统计中')).length"),2)
                    gate2.set();c.until("document.querySelector('#statAudio').textContent==='0'")
                    self.assertEqual(c.js("[...document.querySelectorAll('#books .book-card')].filter(x=>x.textContent.includes('朗读统计中')).length"),0)
                    self.assertEqual([len(keys) for keys in calls[:2]],[4,2]);self.assertFalse(c.errors,c.errors)
                    print('manage Chromium first 6 cards before blocked details ms',round(first_ms,2),'batches 4+2',flush=True)
            finally:
                gate1.set();gate2.set();proc.terminate();proc.wait(12)

    def test_completed_statistics_return_before_later_book(self):
        keys=[self._new(i)["work_id"] for i in range(3)]
        lib=self.admin_server.library;lib.ensure_canonical_views()
        before=time.monotonic()
        original=manage_catalog._public
        def delay(*a,**kw):
            if kw.get("scan") and time.monotonic()-before<2:time.sleep(2.05)
            return original(*a,**kw)
        with patch.object(manage_catalog,"_public",side_effect=delay):
            first=manage_catalog.details(lib,keys)
        self.assertEqual(len(first["books"]),1)
        self.assertEqual(first["books"][0]["detail_state"],"ready")
        self.assertEqual(first["deferred"],keys[1:])
        second=manage_catalog.details(lib,first["deferred"])
        self.assertEqual(len(second["books"]),2)
        self.assertTrue(all(x["detail_state"]=="ready" for x in second["books"]))

    def test_chromium_detail_timeout_has_terminal_error_and_retry(self):
        from tests.test_batch_progress_layout import CDP
        from tests.manage_cdp import chromium,connect
        browser=chromium()
        if not browser:self.skipTest("Chromium not installed")
        self._new(1);lib=self.admin_server.library;lib.ensure_canonical_views();lib._canonical_rows={}
        gate=threading.Event();entered=threading.Event();retry_gate=threading.Event();retry_entered=threading.Event()
        calls=[];original=manage_catalog.details
        def delayed(shelf,keys):
            calls.append(list(keys))
            if len(calls)==1:
                entered.set();gate.wait(25)
                return dict(books=[],busy=False)
            if len(calls)==2:
                retry_entered.set();retry_gate.wait(15)
            return original(shelf,keys)
        profile=Path(self.tempdir.name)/'manage-timeout-chromium'
        proc=None
        with (patch.object(manage_catalog,'details',side_effect=delayed),
              patch.object(lib,'_tts_get_json',side_effect=ApiError(502,'isolated no upstream')),
              patch.object(lib,'_tts_post_json',side_effect=ApiError(502,'isolated no upstream')),
              patch.object(self.admin_server.local_speech,'proxy_target',return_value=None)):
            try:
                proc=subprocess.Popen([browser,'--headless=new','--disable-gpu','--disable-background-networking','--no-first-run','--no-default-browser-check','--disable-extensions','--no-proxy-server','--mute-audio','--user-data-dir='+str(profile),'--remote-debugging-port=0','about:blank'],stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
                deadline=time.monotonic()+10
                while not (profile/'DevToolsActivePort').exists() and time.monotonic()<deadline:time.sleep(.05)
                port=(profile/'DevToolsActivePort').read_text().splitlines()[0]
                op=urllib.request.build_opener(urllib.request.ProxyHandler({}))
                tab=next(v for v in json.load(op.open('http://127.0.0.1:'+port+'/json/list',timeout=5)) if v['type']=='page')
                with connect(tab['webSocketDebuggerUrl'],proxy=None) as ws:
                    c=CDP(ws);c.call('Runtime.enable');c.call('Page.enable')
                    c.call('Page.navigate',url=self.base_url+'/manage')
                    c.until("document.querySelector('.book-card')?.textContent.includes('朗读统计中')")
                    self.assertTrue(entered.wait(2))
                    start=time.monotonic()
                    deadline=start+23
                    while time.monotonic()<deadline and not c.js("document.querySelector('.book-card')?.textContent.includes('朗读统计失败')"):
                        time.sleep(.1)
                    elapsed=time.monotonic()-start
                    self.assertTrue(c.js("document.querySelector('.book-card')?.textContent.includes('朗读统计失败')"))
                    self.assertGreater(elapsed,19);self.assertLess(elapsed,23)
                    self.assertEqual(c.js("document.querySelector('#statAudio').textContent"),'—')
                    self.assertTrue(c.js("document.querySelector('.book-card .badge').title.includes('超时')"))
                    gate.set()
                    c.js("document.querySelector('#btnRefresh').click()")
                    self.assertTrue(retry_entered.wait(3))
                    # The largest real cold book took 9.778 s. This must remain
                    # pending rather than prematurely display the old 8s error.
                    slow_start=time.monotonic();time.sleep(10.1)
                    self.assertTrue(c.js("document.querySelector('.book-card')?.textContent.includes('朗读统计中')"))
                    self.assertFalse(c.js("document.querySelector('.book-card')?.textContent.includes('朗读统计失败')"))
                    retry_gate.set()
                    c.until("document.querySelector('#statAudio').textContent==='0'&&!document.querySelector('.book-card').textContent.includes('朗读统计失败')")
                    print("manage Chromium timeout terminal seconds",round(elapsed,2),"valid slow retry seconds",round(time.monotonic()-slow_start,2),flush=True)
                    self.assertFalse(c.errors,c.errors)
            finally:
                gate.set();retry_gate.set()
                if proc:proc.terminate();proc.wait(10)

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

    def _detail_request(self,keys,*,refresh=False,poll=False):
        return self._get('/api/library/manage-details?ids='+','.join(keys)+('&refresh=1' if refresh else '')+('&poll=1' if poll else ''))

    def _wait_details(self,keys,*,refresh=False,timeout=12):
        first=self._detail_request(keys,refresh=refresh);rows={x['id']:x for x in first['books']};deadline=time.monotonic()+timeout
        while any(x['detail_state'] in ('queued','running') for x in rows.values()) and time.monotonic()<deadline:
            time.sleep(.04)
            pending=[k for k,v in rows.items() if v['detail_state'] in ('queued','running')]
            rows.update((x['id'],x) for x in self._detail_request(pending,poll=True)['books'])
        self.assertFalse(any(x['detail_state'] in ('queued','running') for x in rows.values()),rows)
        return [rows[k] for k in keys]

    def test_cold_exact_summary_and_bounded_real_corpus(self):
        snaps=[self._new(i) for i in range(5)];lib=self.admin_server.library;lib.ensure_canonical_views();lib._canonical_rows={}
        key=snaps[0]['work_id'];row=lib.get_book_raw(key);audio=lib.resolve_user_path(row['audio_dir']);audio.mkdir(parents=True,exist_ok=True)
        (audio/'dummy.opus').write_bytes(b'fixture-not-real-audio')
        (audio/'index.json').write_text(json.dumps(dict(voice_id='synthetic',voice_name='fixture',chapters=[dict(index=0,chunks=[dict(duration_ms=1500,audio='dummy.opus',start=0,end=2)])])),'utf8')
        lib._canonical_rows={}
        with (patch.object(self.service,'canonical_snapshot',side_effect=AssertionError('cold full parse')),
              patch.object(lib,'_tree_size',side_effect=AssertionError('first paint scanned audio')),
              patch.object(lib,'_read_corpus_index',side_effect=AssertionError('first paint scanned manifest'))):
            listing=self._get('/api/library/state?directory=1')
        self.assertTrue(listing['directory_only']);self.assertEqual(len(listing['books']),5)
        self.assertIsNone(listing['stats']['with_audio']);self.assertEqual(listing['stats']['audio_checked'],0)
        self.assertTrue(all(b['identity']['chars']>0 and b['audio_size'] is None and b['audio_stat']=='pending' for b in listing['books']))
        ids=[x['id'] for x in listing['books']]
        with patch.object(self.service,'canonical_snapshot',side_effect=AssertionError('cached summary reparsed')):
            first=self._wait_details(ids[:4]);second=self._wait_details(ids[4:]);lib._canonical_rows={};legacy=self._get('/api/library/state')
        found=next(b for b in first+second if b['id']==key);old=next(b for b in legacy['books'] if b['id']==key)
        self.assertGreater(found['audio_size'],0);self.assertEqual(found['audio_duration_ms'],1500)
        for field in ('audio_size','audio_duration_ms','audio_has_data','audio_full_cover','audio_voice_count','book_md5','book_id','identity'):
            self.assertEqual(found[field],old[field],field)
        self.assertEqual(self.session.get(self.base_url+'/api/library/manage-details?ids='+','.join(ids),timeout=10).status_code,400)

    def test_uncached_revision_stale_race_and_serial_busy(self):
        snap=self._new();lib=self.admin_server.library;key=snap['work_id']
        with patch.object(self.service,'canonical_snapshot',side_effect=AssertionError('directory parsed body')):
            row=self._get('/api/library/state?directory=1')['books'][0]
        self.assertEqual(row['book_id'],snap['book_id']);self.assertTrue(row['identity_pending']);self.assertIsNone(row['identity']['chars'])
        with self.service.db._connection() as db:db.execute('DELETE FROM canonical_identity WHERE work_id=?',(key,))
        with patch.object(self.service,'canonical_snapshot',side_effect=AssertionError('directory parsed uncached body')):
            row=self._get('/api/library/state?directory=1')['books'][0]
        self.assertIsNone(row['book_id']);self.assertTrue(row['identity_pending'])
        current=self._wait_details([key])[0];self.assertEqual(current['book_id'],snap['book_id']);self.assertFalse(current['identity_pending'])
        raw=lib.get_book_raw(key);audio=lib.resolve_user_path(raw['audio_dir']);audio.mkdir(parents=True,exist_ok=True)
        (audio/'index.json').write_text(json.dumps(dict(chapters=[])),encoding='utf8')
        entered=threading.Event();allow=threading.Event();original=manage_catalog._public
        def delayed(*args,**kwargs):
            if kwargs.get('scan') and not kwargs.get('cache_only') and not entered.is_set():
                entered.set();self.assertTrue(allow.wait(8))
            return original(*args,**kwargs)
        with patch.object(manage_catalog,'_public',side_effect=delayed):
            first=self._detail_request([key],refresh=True)['books'][0]
            try:
                self.assertTrue(entered.wait(3));next_row=self._detail_request([key],refresh=True)['books'][0]
                self.assertEqual(next_row['detail_job_id'],first['detail_job_id']);self.assertEqual(next_row['detail_state'],'running')
                changed=self.service.canonical_commit(key,snap['revision'],snap['text'].replace('测试。','演示。'))
                listed=self._get('/api/library/state?directory=1')['books'][0]
                self.assertEqual(listed['book_id'],changed['book_id']);self.assertIsNone(listed['audio_size'])
            finally:allow.set()
            latest=self._wait_details([key],refresh=True)[0]
        self.assertEqual(latest['book_id'],changed['book_id']);self.assertNotEqual(latest['detail_job_id'],first['detail_job_id'])
        with patch.object(manage_catalog,'_public',side_effect=OSError('test unavailable')):
            err=self._wait_details([key],refresh=True)[0]
        self.assertEqual(err['detail_state'],'error');self.assertNotIn('audio_size',err)

    def test_active_writer_preserves_previous_and_unrelated_ready_without_cold_scan(self):
        first,second,third=[self._new(i) for i in range(3)];lib=self.admin_server.library;lib.ensure_canonical_views();a,b,c=[x['work_id'] for x in (first,second,third)]
        warm=self._wait_details([a,b]);self.assertTrue(all(x['audio_snapshot'] for x in warm))
        cold=lib.get_book_raw(c);folder=lib.resolve_user_path(cold['audio_dir']);folder.mkdir(parents=True,exist_ok=True)
        (folder/'index.json').write_text(json.dumps(dict(chapters=[])),encoding='utf8')
        mode=dict(writing=True)
        from reader_app import stats_cache
        real=stats_cache.audio_snapshots;seen=[];active_path=str(lib.resolve_user_path(lib.get_book_raw(a)['audio_dir']))
        def snapshots(audio):
            seen.append(str(audio))
            if str(audio)==active_path:raise AssertionError('active target scanned')
            return real(audio)
        with patch.object(manage_catalog,'active_audio_writers',side_effect=lambda _:({a},True) if mode['writing'] else (set(),False)):
            with patch.object(stats_cache,'audio_snapshots',side_effect=snapshots),patch.object(lib,'_read_corpus_index',side_effect=AssertionError('cold scan during download')):
                started=time.monotonic();listing=self._get('/api/library/state?directory=1')
                by_id={x['id']:x for x in listing['books']};self.assertEqual(by_id[a]['audio_stat'],'waiting');self.assertEqual(by_id[b]['audio_stat'],'previous');self.assertTrue(by_id[b]['audio_snapshot'])
                self.assertIsNone(by_id[c]['audio_size']);self.assertTrue(listing['audio_writing']);self.assertEqual(seen,[])
                rows={x['id']:x for x in self._wait_details([a,b,c],refresh=True)}
                self.assertEqual(rows[a]['detail_state'],'waiting');self.assertEqual(rows[b]['detail_state'],'ready');self.assertEqual(rows[c]['detail_state'],'waiting')
                self.assertLess(time.monotonic()-started,1);self.assertNotIn(active_path,seen)
                self.service.canonical_commit(b,second['revision'],second['text'].replace('测试。','新正文。'))
                altered={x['id']:x for x in self._get('/api/library/state?directory=1')['books']}[b];self.assertIsNone(altered['audio_size'])
            mode['writing']=False
            self.assertEqual(self._wait_details([c],refresh=True)[0]['detail_state'],'ready')

    def test_long_cold_worker_returns_immediately_and_deduplicates(self):
        lib=self.admin_server.library;a,b=[self._new(i)['work_id'] for i in range(2)];lib.ensure_canonical_views()
        raw=lib.get_book_raw(a);folder=lib.resolve_user_path(raw['audio_dir']);folder.mkdir(parents=True,exist_ok=True);(folder/'index.json').write_text(json.dumps(dict(chapters=[])),encoding='utf8')
        original=manage_catalog._compute_detail;entered=threading.Event();release=threading.Event();jobs=[]
        def blocked(shelf,key,scope,*,cache_only):
            if key==a and not cache_only:
                jobs.append(key);entered.set();self.assertTrue(release.wait(35))
            return original(shelf,key,scope,cache_only=cache_only)
        with patch.object(manage_catalog,'_compute_detail',side_effect=blocked):
            t=time.monotonic();first=self._detail_request([a],refresh=True)['books'][0];self.assertLess(time.monotonic()-t,.5)
            try:
                self.assertTrue(entered.wait(3));t=time.monotonic();again=self._detail_request([a],refresh=True)['books'][0]
                self.assertEqual(again['detail_job_id'],first['detail_job_id']);self.assertLess(time.monotonic()-t,.5)
                small=self._wait_details([b])[0];self.assertEqual(small['detail_state'],'ready')
                self.assertEqual(jobs,[a]);self.assertEqual(self._detail_request([a],poll=True)['books'][0]['detail_state'],'running')
            finally:release.set()
            final=self._wait_details([a])[0];self.assertEqual(final['detail_state'],'ready');self.assertEqual(final['detail_job_id'],first['detail_job_id'])
        print('long cold queue HTTP dispatch and independent fast sibling proven',flush=True)

    def test_chromium_long_job_reload_and_true_failure_preserves_previous(self):
        from tests.test_batch_progress_layout import CDP
        from tests.manage_cdp import chromium,connect
        browser=chromium()
        if not browser:self.skipTest('Chromium not installed')
        lib=self.admin_server.library;a,b,c=[self._new(i)['work_id'] for i in range(3)];lib.ensure_canonical_views()
        self._wait_details([b]);row=lib.get_book_raw(a);folder=lib.resolve_user_path(row['audio_dir']);folder.mkdir(parents=True,exist_ok=True);(folder/'index.json').write_text(json.dumps(dict(chapters=[])),encoding='utf8')
        original=manage_catalog._compute_detail;entered=threading.Event();release=threading.Event();cold=[];mode=dict(fail=False)
        def compute(shelf,key,scope,*,cache_only):
            if key==a and not cache_only:
                cold.append(key);entered.set();self.assertTrue(release.wait(45))
            if key==b and mode['fail']:raise OSError('fixture backend failure')
            return original(shelf,key,scope,cache_only=cache_only)
        profile=Path(self.tempdir.name)/'manage-async-long-chromium';proc=None
        with (patch.object(manage_catalog,'_compute_detail',side_effect=compute),patch.object(lib,'_tts_get_json',side_effect=ApiError(502,'isolated no upstream')),patch.object(lib,'_tts_post_json',side_effect=ApiError(502,'isolated no upstream')),patch.object(self.admin_server.local_speech,'proxy_target',return_value=None)):
            try:
                proc=subprocess.Popen([browser,'--headless=new','--disable-gpu','--disable-background-networking','--no-first-run','--no-default-browser-check','--disable-extensions','--no-proxy-server','--mute-audio','--user-data-dir='+str(profile),'--remote-debugging-port=0','about:blank'],stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
                deadline=time.monotonic()+10
                while not (profile/'DevToolsActivePort').exists() and time.monotonic()<deadline:time.sleep(.05)
                port=(profile/'DevToolsActivePort').read_text().splitlines()[0];op=urllib.request.build_opener(urllib.request.ProxyHandler({}));tab=next(v for v in json.load(op.open('http://127.0.0.1:'+port+'/json/list',timeout=5)) if v['type']=='page')
                with connect(tab['webSocketDebuggerUrl'],proxy=None) as ws:
                    cdp=CDP(ws);cdp.call('Runtime.enable');cdp.call('Page.enable');started=time.monotonic();cdp.call('Page.navigate',url=self.base_url+'/manage')
                    card=lambda key:f"document.querySelector('.book-card[data-id=\"{key}\"]')"
                    cdp.until("document.querySelectorAll('#books .book-card').length===3");self.assertLess(time.monotonic()-started,1.5)
                    self.assertTrue(entered.wait(5));first=self._detail_request([a],poll=True)['books'][0];self.assertEqual(first['detail_state'],'running')
                    cdp.until(card(b)+"?.textContent.includes('未建朗读目录')||"+card(b)+"?.textContent.includes('目录待生成')")
                    time.sleep(20.5)
                    self.assertNotIn('朗读统计失败',cdp.js(card(a)+'.textContent'));self.assertIn('后台长书核验中',cdp.js(card(a)+'.textContent'))
                    cdp.call('Page.reload');cdp.until("document.querySelectorAll('#books .book-card').length===3")
                    next_row=self._detail_request([a],refresh=True)['books'][0];self.assertEqual(first['detail_job_id'],next_row['detail_job_id']);self.assertEqual(cold,[a])
                    release.set();cdp.until(card(a)+"?.textContent.includes('目录待生成')||"+card(a)+"?.textContent.includes('未建朗读目录')")
                    self.assertEqual(cold,[a]);mode['fail']=True
                    cdp.js("document.querySelector('#btnRefresh').click()")
                    cdp.until(card(b)+"?.textContent.includes('上次核验 · 更新未确认')")
                    self.assertTrue(cdp.js(card(b)+".querySelector('.audio-total strong').textContent!=='待核验'"));self.assertTrue(cdp.js(card(b)+".textContent.includes('SQL 逻辑引用')&&"+card(b)+".textContent.includes('SQL 去重包')&&"+card(b)+".textContent.includes('目录文件')"));self.assertFalse(cdp.errors,cdp.errors)
                    print('Chromium actual 20.5s cold job no false failure, reload same job, terminal ready, prior values on true exception',flush=True)
            finally:
                release.set()
                if proc:proc.terminate();proc.wait(10)

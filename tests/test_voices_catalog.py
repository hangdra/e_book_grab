"""Actual isolated modal API and real Chromium, 1,821 chapters."""
import json
import subprocess
import threading
import time
import urllib.request
from pathlib import Path
from unittest.mock import patch
from tests.test_service import ApiTestBase
from reader_app.server import ApiError
from reader_app import manage_catalog, voices_catalog


class VoicesCatalogTests(ApiTestBase):
    def book_fixture(self,count=1821):
        text='\n\n'.join(f'第{i+1}章 样本{i+1}\n    测试句子{i+1}。另一句。' for i in range(count))
        snap=self.service.canonical_import(text,'大书朗读测试');lib=self.admin_server.library;lib.ensure_canonical_views();key=snap['work_id'];book=lib.get_book_raw(key);folder=lib.resolve_audio(book);folder.mkdir(parents=True,exist_ok=True)
        chapters=[]
        for row in snap['identity']['chapters']:
            i=row['index'];file=f'c{i:04d}-000.wav';manifest=f'c{i:04d}-000.json'
            (folder/file).write_bytes(b'fixture payload');(folder/manifest).write_text('{}')
            chapters.append(dict(index=i,md5=row['md5'],title=row['title'],chunks=[dict(index=0,file=file,manifest=manifest,first=0,count=row['sentences'],duration_ms=1000,bytes=15,sample='测试')]))
        (folder/'index.json').write_text(json.dumps(dict(book_id=snap['book_id'],book_md5=snap['book_md5'],voice_id='fixture-voice',voice_name='测试音色',chapters=chapters)),encoding='utf8')
        self.assertEqual(len(chapters),count)
        return snap,lib,key

    def get(self,path):
        r=self.session.get(self.base_url+path,timeout=6);self.assertEqual(r.status_code,200,r.text[:300]);return r.json()

    def local_ready(self,key,geometry=''):
        path=f'/api/library/books/{key}/readaloud/local-matrix?geometry={geometry}'
        started=time.monotonic();first=self.get(path+'&refresh=1');self.assertLess(time.monotonic()-started,.75)
        result=first;deadline=time.monotonic()+12
        while result['detail_state'] in ('queued','running') and time.monotonic()<deadline:
            time.sleep(.05);result=self.get(path)
        self.assertEqual(result['detail_state'],'ready',result.get('error'));return result

    def test_large_current_directory_and_cached_local_matrix(self):
        snap,lib,key=self.book_fixture();path=f'/api/library/books/{key}/readaloud'
        with patch.object(lib,'_local_corpus_map',side_effect=AssertionError('legacy scan')),patch.object(lib,'get_book_public',side_effect=AssertionError('global public scan')),patch.object(lib,'_remote_book_by_md5',side_effect=AssertionError('remote during local management')):
            t=time.monotonic();directory=self.get(path+'/directory');ds=time.monotonic()-t
            self.assertEqual(len(directory['chapters']),1821);self.assertLess(ds,.75)
            data=self.local_ready(key,directory['geometry_token']);self.assertTrue(data['local_stats_known']);self.assertEqual(len(data['chapters']),1821);self.assertEqual(data['chapters'][-1]['local'][0]['chunks'],1)
            with patch.object(lib,'_read_corpus_index',side_effect=AssertionError('warm local modal reread index')):
                started=time.monotonic();warm=self.local_ready(key,directory['geometry_token']);self.assertTrue(warm['local_stats_known']);print('1821 chapter real HTTP directory ms',round(ds*1000,2),'warm confirmed matrix seconds',round(time.monotonic()-started,3),flush=True)
            # A stale browser cannot delete chapter positions of a new edition.
            self.service.canonical_commit(key,snap['revision'],snap['text'].replace('测试句子1。','修改句子。',1))
            r=self.session.get(self.base_url+path+'/local-matrix?geometry='+directory['geometry_token'],timeout=6);self.assertEqual(r.status_code,409)
            with patch.object(lib,'_remove_local_chapter_files',side_effect=AssertionError('stale delete executed')):
                r=self.session.post(self.base_url+path+'/delete',json=dict(chapters=[0],voices=[dict(key='legacy')],modal_geometry=directory['geometry_token']),timeout=6)
                self.assertEqual(r.status_code,409,r.text[:300])

    def test_verified_sql_matrix_available_during_size_only_supplement(self):
        import os,hashlib
        from importlib.util import find_spec
        if not (find_spec('numpy') and find_spec('soundfile')):self.skipTest('asset pool dependencies')
        import numpy as np
        from synthesis.src.novel_tts.services.asset_pool import AssetPool
        from reader_app import stats_cache,coverage_journal as journal
        snap,lib,key=self.book_fixture(3);book=lib.get_book_raw(key);folder=lib.resolve_audio(book)
        synth=Path(self.tempdir.name)/'modal-pool';pool=AssetPool(synth/'readaloud'/'asset-pool')
        file=folder/'c0000-000.wav';manifest=folder/'c0000-000.json';file.unlink()
        recipe=pool.prepare(np.full(480,.1,np.float32),24000,[dict(start=0,count=480,key='fixture')],fmt='wav')
        owner=hashlib.sha256(os.path.normcase(str(manifest.resolve())).encode()).hexdigest();pool.publish(owner,'1',recipe)
        manifest.write_text(json.dumps(dict(storage_kind='pool_manifest_v1',pool=recipe,pool_owner=owner,pool_generation='1')))
        entered=threading.Event();release=threading.Event();original=journal.payload_sizes
        def delayed(*args,**kw):entered.set();self.assertTrue(release.wait(8));return original(*args,**kw)
        with patch.dict(os.environ,{'NOVEL_TTS_DATA_DIR':str(synth)}):
            old=stats_cache.inspect(lib,book,book['content']);self.assertTrue(old['known'])
            directory=self.get(f'/api/library/books/{key}/readaloud/directory')
            with patch.object(journal,'payload_sizes',side_effect=delayed),patch.object(lib,'_read_corpus_index',side_effect=AssertionError('verified cache reparsed')):
                try:
                    result=self.local_ready(key,directory['geometry_token'])
                    self.assertTrue(entered.wait(2));self.assertTrue(result['local_stats_known']);self.assertTrue(result['size_only_pending']);self.assertEqual(result['chapters'][0]['local'][0]['chunks'],1)
                    self.assertIsNone(result['local']['pool_unique_bytes']);self.assertEqual(result['detail_state'],'ready')
                finally:release.set()
                deadline=time.monotonic()+6
                while time.monotonic()<deadline:
                    d=self.get('/api/library/manage-details?ids='+key+'&poll=1')['books'][0]
                    if d['detail_state']=='ready':break
                    time.sleep(.05)
                self.assertEqual(d['detail_job_id'],result['detail_job_id']);self.assertGreater(d['audio_pool_unique_bytes'],0)
        print('SQL local chapter verified before independent size supplement completed, same job',flush=True)

    def test_chromium_virtual_lists_local_ready_while_remote_blocked_close_reopen(self):
        from tests.test_batch_progress_layout import CDP
        from tests.manage_cdp import chromium,connect
        browser=chromium()
        if not browser:self.skipTest('Chromium not installed')
        snap,lib,key=self.book_fixture();path=f'/api/library/books/{key}/readaloud';directory=self.get(path+'/directory');self.local_ready(key,directory['geometry_token'])
        entered=threading.Event();release=threading.Event();calls=[]
        def remote(*args,**kwargs):
            calls.append(1);entered.set();self.assertTrue(release.wait(20));raise ApiError(502,'远端测试失败')
        profile=Path(self.tempdir.name)/'voices-virtual-chrome';proc=None
        with (patch.object(lib,'_remote_books',side_effect=ApiError(502,'isolated upstream unavailable')),
              patch.object(lib,'_remote_book_by_md5',side_effect=remote),patch.object(lib,'get_book_public',side_effect=AssertionError('global public')),
              patch.object(lib,'_local_corpus_map',side_effect=AssertionError('legacy scan')),
              patch.object(self.admin_server.local_speech,'proxy_target',return_value=None)):
            try:
                proc=subprocess.Popen([browser,'--headless=new','--disable-gpu','--disable-background-networking','--no-first-run','--no-default-browser-check','--disable-extensions','--no-proxy-server','--mute-audio','--user-data-dir='+str(profile),'--remote-debugging-port=0','about:blank'],stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
                deadline=time.monotonic()+10
                while not (profile/'DevToolsActivePort').exists() and time.monotonic()<deadline:time.sleep(.05)
                port=(profile/'DevToolsActivePort').read_text().splitlines()[0];op=urllib.request.build_opener(urllib.request.ProxyHandler({}));tab=next(v for v in json.load(op.open('http://127.0.0.1:'+port+'/json/list',timeout=5)) if v['type']=='page')
                with connect(tab['webSocketDebuggerUrl'],proxy=None) as ws:
                    c=CDP(ws);c.call('Runtime.enable');c.call('Page.enable');c.call('Page.navigate',url=self.base_url+'/manage')
                    try:c.until("!!document.querySelector('.book-card [data-act=view-audio]')")
                    except AssertionError:print("browser failure diagnostics",c.errors,c.js("document.body?.textContent.slice(0,800)"),flush=True);raise
                    started=time.monotonic();c.js("document.querySelector('.book-card [data-act=view-audio]').click()")
                    c.until("document.querySelector('#voicesChapterCount').textContent.includes('1821')");first_ms=(time.monotonic()-started)*1000
                    c.until("document.querySelector('#voicesChapterData').textContent.includes('测试音色')&&!!document.querySelector('#voicesChapterData button:not(:disabled)')")
                    matrix_ms=(time.monotonic()-started)*1000;self.assertEqual(calls,[])
                    self.assertLessEqual(c.js("document.querySelectorAll('#voicesChapterList input').length"),80)
                    c.js("(()=>{const e=document.querySelector('#voicesChapterList');e.scrollTop=e.scrollHeight;})()")
                    c.until("!!document.querySelector('#voicesChapterList input[data-voices-chapter=\\\"1820\\\"]')")
                    c.js("document.querySelector('#voicesChapterList input[data-voices-chapter=\\\"1820\\\"]').click()")
                    c.until("document.querySelector('#voicesChapterTitle').textContent.includes('1821')")
                    c.js("document.querySelector('[data-voices-tab=voice]').click()")
                    self.assertTrue(entered.wait(5));self.assertEqual(len(calls),1)
                    c.until("!!document.querySelector('#voicesList input[data-voice-id=fixture-voice]')")
                    c.js("document.querySelector('#voicesList input[data-voice-id=fixture-voice]').click();document.querySelector('#voicesAllChapters').click()")
                    c.until("document.querySelector('#voicesSelectedLabel').textContent.includes('1821')")
                    self.assertTrue(c.js("document.querySelector('#btnVoicesStart').disabled"))
                    self.assertLessEqual(c.js("document.querySelectorAll('#voicesChapters input').length"),80)
                    c.js("(()=>{const e=document.querySelector('#voicesChapters');e.scrollTop=e.scrollHeight;})()")
                    c.until("!!document.querySelector('#voicesChapters button[data-voice-chapter-from=\\\"1820\\\"]')")
                    c.js("document.querySelector('#voicesChapters button[data-voice-chapter-from=\\\"1820\\\"]').click()")
                    c.until("document.querySelector('#voicesSelectedLabel').textContent.includes('已选 1 章')")
                    c.js("document.querySelector('[data-voices-tab=chapter]').click()")
                    c.until("document.querySelector('#voicesChapterData').textContent.includes('测试音色')")
                    c.js("document.querySelector('#voicesDialog [data-close]').click()")
                    c.until("!document.querySelector('#voicesDialog').open");c.js("document.querySelector('.book-card [data-act=view-audio]').click()")
                    try:c.until("document.querySelector('#voicesChapterData').textContent.includes('测试音色')")
                    except AssertionError:
                        print('reopened modal diagnostics',c.errors,c.js("JSON.stringify({open:document.querySelector('#voicesDialog').open,note:document.querySelector('#voicesNote').textContent,data:document.querySelector('#voicesChapterData').textContent,err:document.querySelector('#voicesError').textContent,count:document.querySelector('#voicesChapterCount').textContent})"),flush=True);raise
                    c.js("document.querySelector('[data-voices-tab=voice]').click()")
                    time.sleep(.2);self.assertEqual(len(calls),1);release.set()
                    c.until("document.querySelector('#voicesNote').textContent.includes('远端测试失败')")
                    c.js("document.querySelector('[data-voices-tab=chapter]').click()")
                    c.until("document.querySelector('#voicesChapterData').textContent.includes('测试音色')")
                    self.assertFalse(c.errors,c.errors);print('1821 chapter real Chromium first directory/ms',round(first_ms,2),'local confirmed/ms',round(matrix_ms,2),'remote dedup, virtual last row, 1821 select all',flush=True)
            finally:
                release.set()
                if proc:proc.terminate();proc.wait(10)

    def test_remote_required_route_errors_not_empty_voice_catalog(self):
        """Actual upstream HTTP, exact 404 book miss, and browser-visible states."""
        from http.server import BaseHTTPRequestHandler,ThreadingHTTPServer
        from tests.test_batch_progress_layout import CDP
        from tests.manage_cdp import chromium,connect
        snap,lib,key=self.book_fixture(3)
        mode={'value':'voice404'}
        class Upstream(BaseHTTPRequestHandler):
            def log_message(self,*args):pass
            def reply(self,status,value):
                raw=json.dumps(value,ensure_ascii=False).encode()
                self.send_response(status);self.send_header('Content-Type','application/json');self.send_header('Content-Length',str(len(raw)));self.end_headers();self.wfile.write(raw)
            def do_GET(self):
                m=mode['value'];path=self.path.split('?')[0]
                if path.startswith('/api/v1/reader/by-md5/'):
                    if m=='book404':return self.reply(404,{'detail':'Not Found'})
                    return self.reply(404,{'detail':'没有匹配这个 md5 的电子书: '+path.rsplit('/',1)[-1]})
                if path=='/api/v1/voices':
                    if m=='voice404':return self.reply(404,{'detail':'Not Found'})
                    if m=='bad_schema':return self.reply(200,{'status':'ok'})
                    if m=='network':
                        self.close_connection=True;return
                    if m=='full':return self.reply(200,{'voices':[{'voice_id':'upstream-voice','name':'远端音色'}]})
                    return self.reply(200,{'voices':[]})
                return self.reply(200,{'books':[]})
            def do_POST(self):
                self.rfile.read(int(self.headers.get('Content-Length','0')))
                if self.path=='/api/v1/reader/by-chapter-md5':
                    if mode['value']=='chap405':return self.reply(405,{'detail':'Method Not Allowed'})
                    if mode['value']=='chap_schema':return self.reply(200,{})
                    return self.reply(200,{'by_md5':{}})
                return self.reply(404,{'detail':'Not Found'})
        upstream=ThreadingHTTPServer(('127.0.0.1',0),Upstream);threading.Thread(target=upstream.serve_forever,daemon=True).start()
        service=dict(id='fixture_remote',name='远端样本',url=f'http://127.0.0.1:{upstream.server_port}',is_default=True)
        lib.services_file.write_text(json.dumps({'services':[service]}),encoding='utf8')
        path=f'/api/library/books/{key}/readaloud';directory=self.get(path+'/directory');self.local_ready(key,directory['geometry_token'])
        remote_path=path+'/remote-matrix?geometry='+directory['geometry_token']+'&service_id=fixture_remote'
        def result(value):
            mode['value']=value;d=self.get(remote_path+'&refresh=1');deadline=time.monotonic()+10
            while d['detail_state'] in ('queued','running') and time.monotonic()<deadline:
                time.sleep(.05);d=self.get(remote_path)
            return d
        cases=[('voice404','GET /api/v1/voices · HTTP 404'),('book404','GET /api/v1/reader/by-md5/'),('chap405','POST /api/v1/reader/by-chapter-md5 · HTTP 405'),('bad_schema','HTTP 200 缺少有效 voices'),('chap_schema','HTTP 200 缺少有效 by_md5'),('network','连接朗读服务失败')]
        try:
            for value,message in cases:
                d=result(value);self.assertEqual(d['detail_state'],'error',(value,d.get('error')))
                self.assertIn(message,d['error']);self.assertEqual('远端版本未更新' in d['error'],value!='network')
                self.assertNotEqual((d.get('data') or {}).get('remote',{}).get('available'),True)
            d=result('empty');self.assertEqual(d['detail_state'],'ready');self.assertEqual(d['data']['available_voices'],[])
            self.assertTrue(d['data']['remote']['available']);self.assertEqual(d['data']['voices'],[])
            # Browser uses the actual HTTP endpoint, not JS fixtures.
            browser=chromium()
            if not browser:return
            proc=None;profile=Path(self.tempdir.name)/'remote-errors-chrome'
            mode['value']='voice404';result('voice404')
            with patch.object(self.admin_server.local_speech,'proxy_target',return_value=None):
                try:
                    proc=subprocess.Popen([browser,'--headless=new','--disable-gpu','--disable-background-networking','--no-first-run','--no-default-browser-check','--disable-extensions','--no-proxy-server','--mute-audio','--user-data-dir='+str(profile),'--remote-debugging-port=0','about:blank'],stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
                    deadline=time.monotonic()+10
                    while not (profile/'DevToolsActivePort').exists() and time.monotonic()<deadline:time.sleep(.05)
                    port=(profile/'DevToolsActivePort').read_text().splitlines()[0]
                    op=urllib.request.build_opener(urllib.request.ProxyHandler({}))
                    tab=next(v for v in json.load(op.open('http://127.0.0.1:'+port+'/json/list',timeout=5)) if v['type']=='page')
                    with connect(tab['webSocketDebuggerUrl'],proxy=None) as ws:
                        c=CDP(ws);c.call('Runtime.enable');c.call('Page.enable');c.call('Page.navigate',url=self.base_url+'/manage')
                        c.until("!!document.querySelector('.book-card [data-act=view-audio]')")
                        c.js("document.querySelector('.book-card [data-act=view-audio]').click()")
                        c.until("document.querySelector('#voicesChapterData').textContent.includes('测试音色')")
                        c.js("document.querySelector('[data-voices-tab=voice]').click()")
                        c.until("document.querySelector('#voicesNote').textContent.includes('远端版本未更新或远端接口不存在')&&document.querySelector('#voicesNote').textContent.includes('GET /api/v1/voices · HTTP 404')")
                        self.assertFalse(c.js("document.querySelector('#voicesList').textContent.includes('服务端尚无可用音色')"))
                        for case,expected in [('network','连接朗读服务失败'),('empty','服务端语料已核验'),('full','服务端语料已核验')]:
                            mode['value']=case
                            c.js("document.querySelector('#btnVoicesRefresh').click()")
                            c.until("document.querySelector('#voicesNote').textContent.includes("+json.dumps(expected,ensure_ascii=False)+")")
                            if case=='full':c.until("document.querySelector('#voicesList').textContent.includes('远端音色')")
                            if case=='empty':
                                self.assertTrue(c.js("document.querySelector('#voicesList').textContent.includes('服务端无数据')"))
                                self.assertFalse(c.js("document.querySelector('#voicesNote').textContent.includes('远端版本未更新')"))
                            if case=='network':
                                self.assertFalse(c.js("document.querySelector('#voicesNote').textContent.includes('远端版本未更新')"))
                        # Local gateway 404 is a local API mismatch, even
                        # when the requested route is the remote-matrix proxy.
                        c.js("window._fixtureFetch=window.fetch;window.fetch=(url,opts)=>String(url).includes('/readaloud/remote-matrix?')?Promise.resolve(new Response(JSON.stringify({error:'文件不存在或共享语料不可用'}),{status:404,headers:{'Content-Type':'application/json'}})):window._fixtureFetch(url,opts);document.querySelector('#btnVoicesRefresh').click()")
                        c.until("document.querySelector('#voicesNote').textContent.includes('本机后台尚未更新或本机统计接口不存在')&&document.querySelector('#voicesNote').textContent.includes('HTTP 404')")
                        self.assertFalse(c.js("document.querySelector('#voicesList').textContent.includes('远端音色')"))
                        c.js("window.fetch=window._fixtureFetch;document.querySelector('[data-voices-tab=chapter]').click()")
                        c.until("document.querySelector('#voicesChapterData').textContent.includes('测试音色')")
                        self.assertFalse(c.errors,c.errors)
                finally:
                    if proc:proc.terminate();proc.wait(10);time.sleep(.2)
            print('Remote HTTP route missing, 405, missing fields, network vs known empty; real Chromium verified and local intact',flush=True)
        finally:upstream.shutdown();upstream.server_close()

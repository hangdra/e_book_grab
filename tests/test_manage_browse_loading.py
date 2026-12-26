"""Isolated actual manage browse entry, revision/selection safety and gate tests."""
import copy
import json
import subprocess
import threading
import time
import urllib.request
from pathlib import Path
from unittest.mock import patch
from urllib.parse import urlencode
from tests.test_service import ApiTestBase
from reader_app.server import ApiError
from reader_app import browse_catalog


class ManageBrowseLoadingTest(ApiTestBase):
    def _book_fixture(self,n,chapters=3):
        text="\n\n".join(f"第{i+1}章 第{i+1}章测试{n}\n    样本{n}的第{i+1}个句子。此处另一句。" for i in range(chapters))
        snap=self.service.canonical_import(text,f"浏览测试{n}")
        identity=snap["identity"]
        directory=dict(book_id=snap["book_id"],md5=snap["book_md5"],canonical_ref=snap["work_id"],canonical_revision=snap["revision"],
            file_md5=snap["file_md5"],text_md5=snap["text_md5"],name=snap["title"],directory_only=True,stats_known=False,default_variant="v-a",
            chapters=[{k:x[k] for k in ("index","title","md5","chars","sentences")} for x in identity["chapters"]],
            voices=[dict(variant_id="v-a",voice_id="va",voice_name="测试声线",stats_known=False,speed=1)])
        matrix=copy.deepcopy(directory);matrix.update(directory_only=False,published_only=True,stats_known=True)
        matrix["voices"][0].update(stats_known=True,done_chapters=1,total_chapters=len(directory["chapters"]),chunks_done=1,chunks_total=len(directory["chapters"]),bytes=100,duration_ms=500,ready=False,
            chapters={str(x["index"]):dict(chunks_done=int(x["index"]==0),chunks_total=1,bytes=100 if x["index"]==0 else 0,duration_ms=500 if x["index"]==0 else 0,ready=x["index"]==0) for x in directory["chapters"]})
        left=dict(book_id=snap["book_id"],name=snap["title"],md5=snap["book_md5"],total=len(directory["chapters"]),local_matched=True,local_book_id=snap["work_id"],
            local_candidates=[dict(id=snap["work_id"],name=snap["title"],book_md5=snap["book_md5"],book_id_candidate=snap["book_id"],content_match=True,identity_cached=True)])
        return snap,directory,matrix,left

    def get(self,path):
        res=self.session.get(self.base_url+path,timeout=15)
        self.assertEqual(res.status_code,200,res.text[:500]);return res.json()

    def test_directory_matrix_exact_revision_and_no_duplicate_reads(self):
        snap,raw,pub,left=self._book_fixture(1);lib=self.admin_server.library;lib.ensure_canonical_views();lib._canonical_rows={}
        key=snap['work_id'];base='/api/library/services/svc_local/browse/'+snap['book_id'];calls=[]
        audio=lib.resolve_user_path(lib.get_book_raw(key)['audio_dir']);audio.mkdir(parents=True,exist_ok=True)
        # The new matrix accepts only actual published files/references, not
        # an index entry without its payload. Warm the fixture's valid proof.
        (audio/'c0000-000.wav').write_bytes(b'fixture audio');(audio/'c0000-000.json').write_text('{}')
        index=dict(book_md5=snap['book_md5'],book_id=snap['book_id'],voice_id='va',voice_name='fixture',chapters=[dict(index=0,md5=raw['chapters'][0]['md5'],chunks=[dict(index=0,file='c0000-000.wav',manifest='c0000-000.json',first=0,count=raw['chapters'][0]['sentences'],duration_ms=500,bytes=100)])])
        index_file=audio/'index.json';index_file.write_text(json.dumps(index),'utf8');lib._canonical_rows={}
        from reader_app import stats_cache
        book=lib.get_book_raw(key);self.assertTrue(stats_cache.inspect(lib,book,book['content'])['known'])

        def transport(_base,path,**kw):
            calls.append(path)
            if path.endswith('?directory_only=true'):return raw
            if path.endswith('?published_only=true'):return pub
            raise AssertionError(path)
        with (patch.object(lib,'_tts_get_json',side_effect=transport),
              patch.object(self.service,'canonical_snapshot',side_effect=AssertionError('unexpected full parse')),
              patch.object(lib,'local_books_brief',side_effect=AssertionError('unexpected all-book scan')),
              patch.object(lib,'identity_for_book',side_effect=AssertionError('unexpected identity recomputation'))):
            directory=self.get(base+'/directory?local_book_id='+key)
            self.assertTrue(directory['directory_only']);self.assertFalse(directory['stats_known'])
            self.assertEqual(directory['local']['chapters_matched'],3)
            self.assertTrue(all(r['voices'] is None and r['local_voices'] is None for r in directory['chapters']))
            q=urlencode(dict(local_book_id=key,local_revision=snap['revision'],geometry_token=directory['geometry_token']))
            final=self.get(base+'/matrix?'+q)
            self.assertTrue(final['stats_known']);self.assertEqual(final['chapters'][0]['voices'][0]['chunks_done'],1)
            self.assertEqual(final['chapters'][1]['voices'][0]['chunks_done'],0)
            self.assertTrue(final['local']['local_stats_known']);self.assertEqual(len(calls),2)
            self.assertEqual(final['chapters'][0]['local_voices'][0]['chunks'],1)
            index['chapters'][0]['md5']='f'*32;index_file.write_text(json.dumps(index),'utf8')
            uncertain=self.get(base+'/matrix?'+q)
            self.assertFalse(uncertain['local']['local_stats_known']);self.assertFalse(uncertain['chapters'][0]['local_voices'])
            self.assertTrue(uncertain['local'].get('local_stats_pending') or uncertain['local'].get('error'))

            # Remote changed geometry cannot be shown mixed with the old directory.
            changed=copy.deepcopy(pub);changed['canonical_revision']='new'
            with patch.object(lib,'_tts_get_json',return_value=changed):
                self.assertEqual(self.session.get(self.base_url+base+'/matrix?'+q,timeout=10).status_code,409)
            # Incomplete voice cells are explicitly unknown, without a fake zero.
            changed=copy.deepcopy(pub);del changed['voices'][0]['chapters']['1']
            with patch.object(lib,'_tts_get_json',return_value=changed):
                partial=self.get(base+'/matrix?'+q);self.assertFalse(partial['stats_known']);self.assertFalse(partial['chapters'][1]['stats_known'])
        newer=self.service.canonical_commit(key,snap['revision'],snap['text'].replace('样本1的第1个句子。','样本一句修改。',1))
        self.assertNotEqual(newer['revision'],snap['revision'])
        with patch.object(lib,'_tts_get_json',return_value=pub):
            self.assertEqual(self.session.get(self.base_url+base+'/matrix?'+q,timeout=10).status_code,409)
        # Same source with different chapter geometry never uses chapter order.
        changed=copy.deepcopy(raw);changed['chapters'][0]['md5']='0'*32;changed['file_md5']=newer['file_md5'];changed['text_md5']=newer['text_md5']
        with patch.object(lib,'_tts_get_json',return_value=changed):
            # Missing cached post-edit summary is unknown for the directory, not a false zero.
            self.assertFalse(self.get(base+'/directory?local_book_id='+key)['local']['mapping_known'])
        # Simulate the complete latest summary cached and compare again.
        lib.ensure_canonical_views()
        with patch.object(lib,'_tts_get_json',return_value=changed):
            self.assertIsNone(self.get(base+'/directory?local_book_id='+key)['chapters'][0]['local_index'])

    def test_whole_service_directory_does_not_wait_for_audio(self):
        first=self._book_fixture(1,270);second=self._book_fixture(2,3)
        lib=self.admin_server.library;lib.ensure_canonical_views();lib._canonical_rows={}
        path='/api/library/services/svc_local/browse?directory=1'
        calls=[]
        def transport(_base,endpoint,**kw):
            calls.append(endpoint)
            if endpoint=='/api/v1/reader/books':return dict(books=[first[3],second[3]])
            raise AssertionError("directory called audio API: "+endpoint)
        with (patch.object(lib,'_tts_get_json',side_effect=transport),
              patch.object(lib,'local_books_brief',side_effect=AssertionError('all-book scan')),
              patch.object(lib,'_local_corpus_map',side_effect=AssertionError('audio traversal')),
              patch.object(self.service,'canonical_snapshot',side_effect=AssertionError('full body'))):
            start=time.perf_counter();data=self.get(path)
            self.assertTrue(data['directory_only']);self.assertEqual(len(data['books']),2)
            self.assertTrue(all(b['local_matched'] and b['downloadable_chapters'] is None and b['downloadable_state']=='pending' for b in data['books']))
            self.assertEqual(calls,['/api/v1/reader/books'])
            print('service catalogue fixture ms',round(1000*(time.perf_counter()-start),2),flush=True)

    def test_stalled_remote_scan_and_held_writer_lock_do_not_block_directory(self):
        first=self._book_fixture(1,270);lib=self.admin_server.library
        lib.ensure_canonical_views();lib._canonical_rows={}
        entered=threading.Event();gate=threading.Event();holding=threading.Event();release=threading.Event()
        def remote(base,endpoint,**kw):
            if threading.current_thread().name=="ebook-remote-status":
                entered.set()
                if not gate.wait(12):raise RuntimeError("fixture timeout")
                raise ApiError(502,"fixture service offline")
            if endpoint=='/api/v1/reader/books':return dict(books=[first[3]])
            raise AssertionError(endpoint)
        def hold_writer():
            with lib.lock:
                holding.set();release.wait(12)
        blocker=threading.Thread(target=hold_writer,daemon=True)
        try:
            with patch.object(lib,"_tts_get_json",side_effect=remote):
                self.assertTrue(self.get('/api/library/remote-availability?refresh=1')['scanning'])
                self.assertTrue(entered.wait(3))
                blocker.start();self.assertTrue(holding.wait(3))
                start=time.perf_counter()
                for path in ('/api/library/state?directory=1','/api/library/services/svc_local/browse?directory=1'):
                    # Use an independent bounded HTTP timeout: regression must
                    # fail promptly if any directory tries to acquire lib.lock.
                    res=self.session.get(self.base_url+path,timeout=2)
                    self.assertEqual(res.status_code,200,res.text[:200])
                    self.assertEqual(len(res.json()['books']),1)
                elapsed=time.perf_counter()-start
                self.assertLess(elapsed,1.5)
                self.assertTrue(self.get('/api/library/remote-availability')['scanning'])
                print('two directories while remote hangs and writer lock held ms',round(elapsed*1000,2),flush=True)
        finally:
            release.set();gate.set();blocker.join(5)
            deadline=time.monotonic()+5
            while lib.remote_status_snapshot().get("scanning") and time.monotonic()<deadline:time.sleep(.02)

    def test_real_reader_entry_under_held_writer_and_stalled_remote(self):
        from tests.test_batch_progress_layout import CDP
        from tests.manage_cdp import chromium,connect
        from reader_app.server import read_json_file,write_json_file
        browser=chromium()
        if not browser:self.skipTest("Chromium not installed")
        snap,_,_,_=self._book_fixture(1,270);lib=self.admin_server.library
        lib.ensure_canonical_views();lib._canonical_rows={}
        # Do not let test Chromium contact the user's real 8111 worker.
        config=read_json_file(lib.services_file,{})
        for svc in config["services"]:svc["url"]=self.base_url
        write_json_file(lib.services_file,config,backup=False)
        entered=threading.Event();gate=threading.Event();holding=threading.Event();release=threading.Event()
        def remote(*args,**kwargs):
            if threading.current_thread().name=="ebook-remote-status":
                entered.set();gate.wait(15)
            raise ApiError(502,"fixture upstream unavailable")
        def writer():
            with lib.lock:holding.set();release.wait(15)
        blocker=threading.Thread(target=writer,daemon=True)
        proc=None
        try:
            with (patch.object(lib,'_tts_get_json',side_effect=remote),
                  patch.object(lib,'_tts_post_json',side_effect=ApiError(502,"fixture")),
                  patch.object(self.admin_server.local_speech,'proxy_target',return_value=None),
                  patch.object(lib,'get_book_public',side_effect=AssertionError("reader invoked full audio metadata")),
                  patch.object(lib,'state',side_effect=AssertionError("reader invoked full state"))):
                self.get('/api/library/remote-availability?refresh=1');self.assertTrue(entered.wait(3))
                blocker.start();self.assertTrue(holding.wait(3))
                key=snap["work_id"];start=time.perf_counter()
                response=self.session.get(self.base_url+'/ds2V2.html?book='+key,timeout=2)
                self.assertEqual(response.status_code,200);self.assertIn(key,response.text)
                header=self.session.get(self.base_url+'/api/library/books/'+key+'?directory=1',timeout=2).json()["book"]
                self.assertEqual(header["book_md5"],snap["book_md5"]);self.assertIsNone(header["audio_has_data"])
                edition=self.session.get(self.base_url+'/api/library/books/'+key+'/edition',timeout=3).json()
                self.assertEqual(edition["revision"],snap["revision"]);self.assertEqual(len(edition["chapters"]),270)
                self.assertEqual(edition["chapters"][0]["text"],snap["chapters"][0]["text"])
                print("reader HTML + header + exact 270-chapter edition while locked ms",round(1000*(time.perf_counter()-start),2),flush=True)
                profile=Path(self.tempdir.name)/'reader-lock-browser'
                proc=subprocess.Popen([browser,'--headless=new','--disable-gpu','--disable-background-networking','--no-first-run','--no-default-browser-check','--disable-extensions','--no-proxy-server','--mute-audio','--user-data-dir='+str(profile),'--remote-debugging-port=0','about:blank'],stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
                deadline=time.monotonic()+10
                while not (profile/'DevToolsActivePort').exists() and time.monotonic()<deadline:time.sleep(.05)
                port=(profile/'DevToolsActivePort').read_text().splitlines()[0]
                op=urllib.request.build_opener(urllib.request.ProxyHandler({}))
                tab=next(v for v in json.load(op.open('http://127.0.0.1:'+port+'/json/list',timeout=5)) if v['type']=='page')
                with connect(tab['webSocketDebuggerUrl'],proxy=None) as ws:
                    c=CDP(ws);c.call('Runtime.enable');c.call('Page.enable')
                    tick=time.perf_counter();c.call('Page.navigate',url=self.base_url+'/ds2V2.html?book='+key)
                    c.until("document.querySelector('#bookTitle')?.textContent.includes('浏览测试1')&&document.querySelector('#bookIdentity')?.textContent.includes('bk_')")
                    elapsed=1000*(time.perf_counter()-tick)
                    self.assertLess(elapsed,4000)
                    self.assertTrue(lib.remote_status_snapshot()["scanning"])
                    self.assertFalse(c.errors,c.errors)
                    print("reader real Chromium selected book before release ms",round(elapsed,2),flush=True)
        finally:
            release.set();gate.set();blocker.join(5)
            if proc:proc.terminate();proc.wait(10)
            deadline=time.monotonic()+5
            while lib.remote_status_snapshot()["scanning"] and time.monotonic()<deadline:time.sleep(.03)
            while getattr(lib,"_opened_worker",False) and time.monotonic()<deadline:time.sleep(.03)

    def test_remote_scan_reuses_catalogue_index_and_context(self):
        first=self._book_fixture(1);second=self._book_fixture(2)
        lib=self.admin_server.library;lib.ensure_canonical_views();lib._canonical_rows={}
        recorded=[];index_reads=[]
        def get_catalog(base,**kw):
            recorded.append(base);return [first[3],second[3]]
        def inspect_local(shelf,book,identity,audio=None,*,cache_only=False):
            self.assertTrue(cache_only,'remote availability must not cold-scan local corpus')
            index_reads.append(book['id']);return dict(coverage=dict(voices={}),local_map={},known=True)
        def inspect(book_id,service_id='',_scan_context=None):
            self.assertEqual(book_id,_scan_context[0]['id'])
            self.assertEqual(len(_scan_context[4]),2)
            self.assertEqual(_scan_context[1]['book_md5'],_scan_context[0]['book_md5'])
            return dict(remote=dict(available=True,book_id=first[0]['book_id']),
                        chapters=[dict(index=0,voices=[dict(chunks_done=1,voice_id='va')],local=[])])
        with (patch.object(lib,'_remote_books',side_effect=get_catalog),
              patch('reader_app.stats_cache.inspect',side_effect=inspect_local),
              patch.object(lib,'get_book_public',side_effect=AssertionError('all-book public scan')),
              patch.object(lib,'readaloud_corpora',side_effect=inspect),
              patch.object(self.service,'canonical_snapshot',side_effect=AssertionError('full body'))):
            lib._scan_remote_availability()
            data=lib.remote_status_snapshot()
            self.assertEqual(len(recorded),1)
            self.assertEqual(len(index_reads),2)
            self.assertEqual(len(data['books']),2)
            self.assertTrue(all(b['downloadable'] and b['checked'] for b in data['books'].values()))

    def test_chromium_directory_before_delayed_matrix_and_switch(self):
        from tests.test_batch_progress_layout import CDP
        from tests.manage_cdp import chromium, connect
        BROWSER=chromium()
        if not BROWSER:self.skipTest('Chromium not installed')
        first=self._book_fixture(1,270);second=self._book_fixture(2,3);lib=self.admin_server.library;lib.ensure_canonical_views();lib._canonical_rows={}
        ids={a[0]['book_id']:a for a in (first,second)};legacy_mode=False;gate1=threading.Event();entered1=threading.Event();gate2=threading.Event();entered2=threading.Event();calls=[]
        def transport(_base,path,**kw):
            if path=='/api/v1/reader/books':return dict(books=[first[3],second[3]])
            for bid,row in ids.items():
                if f'/books/{bid}/corpus?directory_only=true' in path:return row[2] if legacy_mode else row[1]
                if f'/books/{bid}/corpus?published_only=true' in path:
                    calls.append(bid);isfirst=bid==first[0]['book_id'];gate=gate1 if isfirst else gate2
                    (entered1 if isfirst else entered2).set()
                    if not gate.wait(12):raise RuntimeError('fixture timeout')
                    return row[2]
            raise ApiError(502,'fixture only')
        left_entered=threading.Event();left_gate=threading.Event();left_calls=[]
        originals=lib.browse_service
        def browse_list(*a,**kw):
            self.assertTrue(kw.get("directory_only"),"Browser must not enter full service audio scan")
            left_calls.append(1)
            if len(left_calls)>1:
                left_entered.set()
                if not left_gate.wait(12):raise RuntimeError('left refresh gate timeout')
            return originals(*a,**kw)

        def legacy(service,bid,local_book_id="",voice=""):
            snap,raw,published,_=ids[bid];remote=browse_catalog._remote_book(published,bid,published['chapters'],known=True)
            rows=[]
            for chapter in published['chapters']:
                cells=[dict(v['chapters'][str(chapter['index'])],variant_id=v['variant_id'],voice_id=v['voice_id'],voice_name=v['voice_name']) for v in published['voices']]
                rows.append(dict(chapter,voices=cells,local_index=chapter['index'],local_voices=[]))
            return dict(remote_book=remote,chapters=rows,local=dict(book_id=snap['work_id'],name=snap['title'],chapters_total=len(rows),chapters_matched=len(rows),aligned=True))

        profile=Path(self.tempdir.name)/'browse-chromium';op=urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with (patch.object(lib,'_tts_get_json',side_effect=transport),patch.object(lib,'browse_service',side_effect=browse_list),patch.object(lib,'browse_remote_book',side_effect=legacy),
              patch.object(lib,'_tts_post_json',side_effect=ApiError(502,'no write')),patch.object(self.admin_server.local_speech,'proxy_target',return_value=None)):
            proc=subprocess.Popen([BROWSER,'--headless=new','--disable-gpu','--disable-background-networking','--no-first-run','--no-default-browser-check','--disable-extensions','--no-proxy-server','--mute-audio','--user-data-dir='+str(profile),'--remote-debugging-port=0','about:blank'],stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
            try:
                deadline=time.monotonic()+12
                while not (profile/'DevToolsActivePort').exists() and time.monotonic()<deadline:time.sleep(.05)
                port=(profile/'DevToolsActivePort').read_text().splitlines()[0];tab=next(v for v in json.load(op.open('http://127.0.0.1:'+port+'/json/list',timeout=5)) if v['type']=='page')
                with connect(tab['webSocketDebuggerUrl'],proxy=None) as ws:
                    c=CDP(ws);c.call('Runtime.enable');c.call('Page.enable');c.call('Emulation.setDeviceMetricsOverride',width=1280,height=800,deviceScaleFactor=1,mobile=False)
                    c.call('Page.navigate',url=self.base_url+'/manage');c.until("document.querySelector('#services [data-act=browse]')!==null")
                    c.js("document.querySelector('[data-tab=services]').click()")
                    tick=time.perf_counter();c.js("document.querySelector('#services [data-act=browse]').click()")
                    c.until("document.querySelectorAll('#browseChapters [data-browse-remote-index]').length===270")
                    first_ms=1000*(time.perf_counter()-tick);self.assertTrue(entered1.wait(2));self.assertLess(first_ms,4000)
                    self.assertTrue(c.js("document.querySelector('#browseChapterHint').textContent.includes('正在后台核验')&&document.querySelector('#btnBrowseDownload').disabled&&document.querySelector('#btnBrowseDelete').disabled"))
                    self.assertEqual(c.js("document.querySelectorAll('[data-browse-book]').length"),2)
                    self.assertTrue(c.js("document.querySelector('#browseBooks').textContent.includes('待核验')"))

                    self.assertTrue(c.js("document.querySelector('#browseChapters').textContent.includes('服务端朗读统计中')&&!document.querySelector('#browseChapters').textContent.includes('还没有音频')"))
                    # Change book while first matrix blocked. New chapters appear immediately.
                    c.js("document.querySelector('[data-browse-book="+json.dumps(second[0]['book_id'])+"]').click()")
                    c.until("document.querySelectorAll('#browseChapters [data-browse-remote-index]').length===3")
                    self.assertTrue(c.js("document.querySelector('#browseBookInfo').textContent.includes('浏览测试2')"))
                    c.js("document.querySelector("+json.dumps('#browseChapters input[data-browse-chapter="0"]')+").click();document.querySelector('#browseVoices input[data-browse-voice]').click();")
                    gate1.set();self.assertTrue(entered2.wait(4));gate2.set()
                    c.until("document.querySelector('#browseChapterHint').textContent.includes('服务端已合成')")
                    self.assertTrue(c.js("document.querySelector('#browseBookInfo').textContent.includes('浏览测试2')&&document.querySelectorAll('#browseChapters input:checked').length===2"))
                    self.assertTrue(c.js("!document.querySelector("+json.dumps('#browseChapters input[data-browse-chapter="0"]')+").checked&&document.querySelector('#browseVoices input').checked"))
                    self.assertEqual(c.js("document.querySelector('#browseChapters').textContent.includes('服务端朗读统计中')"),False)
                    self.assertTrue(c.js("document.querySelector('.browse-book.active .browse-book-hint').textContent.includes('可下载 1 章')"))

                    # Return to the long book with its matrix available: every
                    # chunked row update completes, not just visible rows.
                    c.js("document.querySelector('[data-browse-book="+json.dumps(first[0]['book_id'])+"]').click()")
                    c.until("document.querySelectorAll('#browseChapters [data-browse-remote-index]').length===270&&document.querySelector('#browseChapterHint').textContent.includes('服务端已合成')")
                    self.assertFalse(c.js("document.querySelector('#browseChapters').textContent.includes('服务端朗读统计中')"))
                    # Old worker ignoring directory flag: keep original full
                    # browse fallback and the exact actionable UI.
                    legacy_mode=True
                    c.js("document.querySelector('[data-browse-book="+json.dumps(second[0]['book_id'])+"]').click()")
                    c.until("document.querySelectorAll('#browseChapters [data-browse-remote-index]').length===3&&document.querySelector('#browseChapterHint').textContent.includes('服务端已合成')")
                    # Explicit Refresh: right side completes before the remote whole-service
                    # book list returns. A slow LAN catalogue cannot gate the selected book.
                    legacy_mode=False
                    c.js("document.querySelector('#btnBrowseRefresh').click()")
                    self.assertTrue(left_entered.wait(5))
                    c.until("document.querySelectorAll('#browseChapters [data-browse-remote-index]').length===3&&document.querySelector('#browseChapterHint').textContent.includes('服务端已合成')")
                    left_gate.set()
                    self.assertFalse(c.errors,c.errors)
                    print('browse Chromium first 270 rows before delayed matrix ms',round(first_ms,2),'switch + incremental rows + legacy fallback + right-first refresh',flush=True)
            finally:gate1.set();gate2.set();left_gate.set();proc.terminate();proc.wait(12)

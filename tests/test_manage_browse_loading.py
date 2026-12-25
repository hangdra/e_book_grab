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
        index=dict(book_md5=snap['book_md5'],book_id=snap['book_id'],voice_id='va',voice_name='fixture',chapters=[dict(index=0,md5=raw['chapters'][0]['md5'],chunks=[dict(index=0,duration_ms=500,bytes=100)])])
        index_file=audio/'index.json';index_file.write_text(json.dumps(index),'utf8');lib._canonical_rows={}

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
            self.assertIn('分句身份待核对',uncertain['local']['error'])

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

    def test_chromium_directory_before_delayed_matrix_and_switch(self):
        from tests.test_batch_progress_layout import BROWSER,CDP
        if not BROWSER:self.skipTest('Chromium not installed')
        from websockets.sync.client import connect
        first=self._book_fixture(1,270);second=self._book_fixture(2,3);lib=self.admin_server.library;lib.ensure_canonical_views();lib._canonical_rows={}
        ids={a[0]['book_id']:a for a in (first,second)};legacy_mode=False;gate1=threading.Event();entered1=threading.Event();gate2=threading.Event();entered2=threading.Event();calls=[]
        def transport(_base,path,**kw):
            for bid,row in ids.items():
                if f'/books/{bid}/corpus?directory_only=true' in path:return row[2] if legacy_mode else row[1]
                if f'/books/{bid}/corpus?published_only=true' in path:
                    calls.append(bid);isfirst=bid==first[0]['book_id'];gate=gate1 if isfirst else gate2
                    (entered1 if isfirst else entered2).set()
                    if not gate.wait(12):raise RuntimeError('fixture timeout')
                    return row[2]
            raise ApiError(502,'fixture only')
        listing=dict(service=dict(id='svc_local',name='本机朗读服务'),books=[first[3],second[3]],local_books=[],error='')
        left_entered=threading.Event();left_gate=threading.Event();left_calls=[]
        def browse_list(*a,**kw):
            left_calls.append(1)
            if len(left_calls)>1:
                left_entered.set()
                if not left_gate.wait(12):raise RuntimeError('left refresh gate timeout')
            return listing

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

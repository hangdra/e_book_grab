"""Exact compressed transfer, with actual isolated Opus packs and reader resume."""
from contextlib import closing
import io
import json
import os
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch
import zipfile
import time
from importlib.util import find_spec

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT/"synthesis/src"))

@unittest.skipUnless(find_spec("numpy") and find_spec("soundfile"),"optional audio dependencies")
class CorpusTransferTest(unittest.TestCase):
    def setUp(self):
        import numpy as np
        from novel_tts.services import library as lib, synth, pool_corpus, corpus_transfer, asset_pool
        from novel_tts.platform import audio
        from reader_app import server
        self.lib,self.synth,self.corpus,self.transfer,self.assets,self.audio,self.reader=lib,synth,pool_corpus,corpus_transfer,asset_pool,audio,server
        if not audio.ffmpeg_available():self.skipTest("Opus encoder not installed")
        self.root=Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(patch.dict(os.environ,NOVEL_TTS_DATA_DIR=str(self.root/"source"),
            NOVEL_TTS_CACHE_DIR=str(self.root/"cache"),NOVEL_TTS_TMP=str(self.root/"tmp"),NOVEL_TTS_ENGINE="mock",
            NOVEL_TTS_SENTENCE_VARIANTS="1",NOVEL_TTS_SHARED_POOL="1"))
        (self.root/"tmp").mkdir()
        self.index={"version":1,"books":{}}
        self.enterContext(patch.object(lib,"_load_index",return_value=self.index))
        self.enterContext(patch.object(lib,"_save_index"))
        self.book="portable-test";self.voice=synth.VoiceAsset("test","test","preset")
        self.variant=lib.variant_id_for("test",1)
        def generate(jobs,**kwargs):
            return [np.sin(np.arange(4800,dtype=np.float32)*.01*(1+sum(map(ord,t))%3))*.14 for t,_ in jobs]
        engine=SimpleNamespace(name="mock",synthesize_batch=generate)
        self.enterContext(patch.object(synth,"_engine_for",return_value=engine))
        self.enterContext(patch.object(synth.quality,"check_audio",return_value=synth.quality.QualityReport()))
        self.enterContext(patch.object(synth,"_slow_rate",return_value=None))
        self.lines=["第一句。","第二句。","第三句。","第四句。","第五句。","第六句。","第七句。","第八句。"]
        lib.register(self.book,"fixture",[dict(index=0,title="章",sentences=self.lines)],total=1)
        lib._save_voices(self.book,dict(version=2,default=self.variant,voices={self.variant:lib._variant_meta("test","test",1,"mock",2)}))
        meta=lib._read_book(self.book)
        self.md5=meta["chapters"]["0"]["md5"]
        partial=lib._variant_dir(self.book,self.variant)/"partial"
        groups=[self.lines[i:i+2] for i in range(0,len(self.lines),2)]
        results={}
        synth.synthesize_groups_streaming(groups,self.voice,auto_markup=False,partial_dir=partial,
            group_keys=[(0,i) for i in range(len(groups))],checkpoint_factory=lambda *args:pool_corpus.pending_chunk(*args,fmt="opus",bitrate=24000),
            on_group=lambda i,r:results.update({i:r}))
        self.manifests={}
        for i,group in enumerate(groups):
            self.manifests[i]=lib._save_chunk(self.book,self.variant,meta,0,i,i*2,group,results[i],
                self.voice,1.,2,{"format":"opus","bitrate":24000})
        self.detail=lib.chapter_detail(self.book,0,self.variant)
        self.expected={c["index"]:c for c in self.detail["chunks"]}
        self.dest=self.assets.AssetPool(self.root/"dest")
        self.folder=self.root/"download";self.folder.mkdir()

    def package(self):
        return self.transfer.export(self.lib,self.book,0,self.variant,[0,1,2,3],self.md5)

    def receive(self,package):
        return self.transfer.receive(self.dest,package,self.book,0,self.md5,self.variant,self.expected,2,self.folder,self.reader.atomic_write_bytes)

    def test_actual_compressed_roundtrip_no_codec_in_transfer(self):
        with patch.object(self.assets.AssetPool,"_decode",side_effect=AssertionError("no codec while transferring")), \
             patch.object(self.audio,"save_encoded",side_effect=AssertionError("no encode while transferring")):
            start=time.perf_counter();package=self.package();mid=time.perf_counter()
            received=self.receive(package);end=time.perf_counter()
            self.assertEqual(len(received),4)
            self.assertEqual(set(received),set(range(4)))
            self.assertEqual(self.receive(package),received)
            self.assertEqual(self.dest.stats()["references"],8)
            self.assertEqual(list(self.folder.glob("*.opus")),[])
        # Browser playback resolver sees valid virtual index, after import only.
        for i,m in self.manifests.items():
            imported=json.loads((self.folder/received[i]["manifest"]).read_text(encoding="utf8"))
            self.assertEqual(m["segments"],imported["segments"])
            self.assertEqual(m["pool"]["count"],imported["pool"]["count"])
            import numpy as np
            np.testing.assert_array_equal(self.corpus.get_pool().read(m["pool"]),self.dest.read(imported["pool"],portable=True))
        with closing(self.dest._checkpoint_connection()) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM keys").fetchone()[0],0)
            for pack_id,blob in db.execute("SELECT id,blob FROM packs"):
                self.assertEqual(pack_id,self.transfer.digest(blob))
        t=time.perf_counter()
        for i,m in self.manifests.items():
            self.corpus.materialize(m,"opus",24000,dest_dir=self.root/"legacy")
            self.lib.chapter_manifest(self.book,0,i,self.variant,"opus")
        old_ms=(time.perf_counter()-t)*1000
        print(f"4 chunks / 8 actual Opus fragments: export {(mid-start)*1000:.1f}ms, import {(end-mid)*1000:.1f}ms, transfer {len(package)} bytes, legacy materialize+manifest {old_ms:.1f}ms")

    def test_corruption_and_wrong_geometry_reject_before_write(self):
        package=self.package()
        with self.assertRaises(self.transfer.TransferError):
            self.transfer.receive(self.dest,package,self.book,0,"wrong",self.variant,self.expected,2,self.folder,self.reader.atomic_write_bytes)
        with zipfile.ZipFile(io.BytesIO(package)) as z:
            members={name:z.read(name) for name in z.namelist()}
        name=next(n for n in members if n.startswith("packs/"))
        members[name]=b"X"+members[name][1:]
        out=io.BytesIO()
        with zipfile.ZipFile(out,"w",compression=zipfile.ZIP_STORED) as z:
            for n,d in members.items():z.writestr(n,d)
        with self.assertRaises(self.transfer.TransferError):self.receive(out.getvalue())
        self.assertEqual(self.dest.stats()["references"],0)
        self.assertEqual(list(self.folder.iterdir()),[])
        with self.assertRaises(self.transfer.TransferError):self.transfer.export(self.lib,self.book,0,self.variant,[0],"wrong")

    def test_reader_client_reuses_local_physical_and_imported_virtual_on_resume(self):
        library=self.reader.Library(self.root/"reader")
        # First chunk was previously downloaded as an ordinary physical file.
        old=self.corpus.materialize(self.manifests[0],"opus",24000,dest_dir=self.root/"legacy")[0]
        target=self.folder/"c0002-000.opus";target.write_bytes(old.read_bytes())
        m=self.lib.chapter_manifest(self.book,0,0,self.variant,"opus")
        (self.folder/"c0002-000.json").write_text(json.dumps(m),encoding="utf8")
        existing={2:dict(index=2,title="章",md5=self.md5,chunks=[dict(index=0,first=0,count=2,
            file=target.name,manifest="c0002-000.json",bytes=target.stat().st_size)])}
        initial=target.read_bytes();requests=[]
        def get_bytes(base,path,timeout=None,limit=None):
            from urllib.parse import urlsplit,parse_qs
            q=parse_qs(urlsplit(path).query)
            self.assertIn("/pool-transfer?",path)
            ids=[int(i) for i in q["chunks"][0].split(",")];requests.append(ids)
            return self.transfer.export(self.lib,self.book,0,self.variant,ids,self.md5),{}
        with patch.object(library,"_job_wait_while_paused",return_value=True),patch.object(library,"_job_update"), \
             patch.object(library,"_tts_get_json",return_value=self.detail),patch.object(library,"_tts_get_bytes",side_effect=get_bytes), \
             patch.object(self.reader,"_pool_backend",return_value=(self.dest,self.assets.materialize_manifest,self.dest.root)):
            r=library._sync_one_chapter("job-test",dict(name="fixture"),"http://127.0.0.1",self.book,
                self.folder,{},existing,2,"章","missing",voice=self.variant,remote_chapter=0,expected_chapter_md5=self.md5)
            self.assertEqual(r["downloaded_chunks"],3)
            self.assertEqual(requests,[[1,2,3]])
            r=library._sync_one_chapter("job-test",dict(name="fixture"),"http://127.0.0.1",self.book,
                self.folder,{},existing,2,"章","missing",voice=self.variant,remote_chapter=0,expected_chapter_md5=self.md5)
            self.assertEqual(r["downloaded_chunks"],0);self.assertEqual(requests,[[1,2,3]])
        self.assertEqual(target.read_bytes(),initial)
        self.assertEqual(self.dest.stats()["references"],6)

    def test_explicit_portable_only_for_local_codec_differences(self):
        received=self.receive(self.package())
        m=json.loads((self.folder/received[0]["manifest"]).read_text(encoding="utf8"))
        aid=m["pool"]["parts"][0]["asset_id"]
        # Emulate different decoder rounding for this imported asset. Raw BLOB
        # is still SHA verified; normal nonportable decoding remains strict.
        with self.dest._tx() as db:
            db.execute("UPDATE assets SET decoded_hash=? WHERE id=?",("a"*64,aid))
            db.execute("UPDATE imported_asset_proof SET source_decoded_hash=? WHERE asset=?",("a"*64,aid))
        with self.assertRaises(ValueError):self.dest.read(m["pool"])
        self.assertEqual(len(self.dest.read(m["pool"],portable=True)),m["pool"]["count"])

    def test_no_legacy_fallback_and_duplicate_no_write(self):
        package=self.package();self.receive(package)
        stamps={str(p):p.stat().st_mtime_ns for p in self.folder.iterdir()}
        with closing(self.dest._checkpoint_connection()) as probe:
            before=probe.execute("PRAGMA data_version").fetchone()[0]
            self.receive(package)
            self.assertEqual(probe.execute("PRAGMA data_version").fetchone()[0],before)
        self.assertEqual(stamps,{str(p):p.stat().st_mtime_ns for p in self.folder.iterdir()})
        lib=self.reader.Library(self.root/"legacy-reader")
        detail=dict(self.detail,chunks=[dict(self.detail["chunks"][0],storage_kind="legacy")])
        empty=self.root/"empty";empty.mkdir()
        with patch.object(lib,"_tts_get_json",return_value=detail),patch.object(lib,"_tts_get_bytes",side_effect=AssertionError("legacy download not allowed")):
            with self.assertRaisesRegex(self.reader.ApiError,"Update"):
                lib._sync_one_chapter("j",dict(name="n"),"http://127.0.0.1",self.book,empty,{}, {},0,"章","missing",
                    voice=self.variant,expected_chapter_md5=self.md5)
        self.assertFalse(list(empty.iterdir()))

    def test_interrupted_publish_resume_and_shared_deletion_playback(self):
        package=self.package();write=self.reader.atomic_write_bytes;calls=[]
        def interrupted(path,data):
            calls.append(path)
            if len(calls)>1:raise OSError("fixture interrupted")
            write(path,data)
        with self.assertRaises(OSError):
            self.transfer.receive(self.dest,package,self.book,0,self.md5,self.variant,self.expected,2,self.folder,interrupted)
        first=self.folder/"c0002-000.json";stamp=first.stat().st_mtime_ns
        self.assertEqual(len(list(self.folder.glob("*.json"))),1)
        received=self.receive(package)
        self.assertEqual(first.stat().st_mtime_ns,stamp)
        other=self.root/"other";other.mkdir()
        self.transfer.receive(self.dest,package,self.book,0,self.md5,self.variant,self.expected,2,other,write)
        self.assertEqual(self.dest.stats()["references"],16)
        lib=self.reader.Library(self.root/"delete-reader")
        with patch.object(self.reader,"_pool_backend",return_value=(self.dest,self.assets.materialize_manifest,self.dest.root)), \
             patch.object(lib,"_readaloud_audio_dir",return_value=other):
            out=lib.resolve_readaloud_file(dict(name="fixture"),received[0]["file"],voice_key="legacy")
            pcm,rate=self.audio.load_wav(out)
            self.assertEqual(rate,24000);self.assertEqual(len(pcm),self.manifests[0]["pool"]["count"])
            (removed,freed)=lib._remove_local_chapter_files(self.folder,2,dict(chunks=list(received.values())))
            self.assertGreaterEqual(removed,4)
            self.assertEqual(self.dest.stats()["references"],8)
            self.assertIsNotNone(self.reader.virtual_chunk(other/"c0002-000.json"))

    def test_update_old_service_and_oversize(self):
        from reader_app import audio_updates as u
        keys=[(1,2,i) for i in range(32)]
        review=u.Review.__new__(u.Review)
        for limit,reason in [(1,"分句请求范围错误"),(8,"分句下载批次过大")]:
            def call(action,batch):
                if len(batch)>limit:
                    raise self.reader.ApiError(502,reason,{"remote_detail":reason})
                return {"rows":[{"key":list(k)} for k in batch]}
            review.call=call
            self.assertEqual([tuple(r["key"]) for r in review.fetch_rows(keys)],keys)
        review.call=lambda action,batch:{"rows":[{"key":list(k)} for k in reversed(batch)]}
        with self.assertRaises(self.reader.ApiError):review.fetch_rows(keys)

    def test_bulk_update_7335(self):
        """Real manifests, SQLite refs and HTTP handlers, two repeated short Opus assets."""
        self._bulk_update(7335,32,32)

    def test_sparse_update_2475(self):
        self._bulk_update(2475,1,128,loopback=True)

    def test_update_chunk_spanning_fetch_batches(self):
        self._bulk_update(75,40,128)

    def _bulk_update(self,total,width,batch_size,loopback=False):
        from collections import Counter
        import threading
        from fastapi import FastAPI
        from fastapi.testclient import TestClient
        from novel_tts.api.reader import router
        from reader_app import audio_updates as u
        app=FastAPI();app.include_router(router)
        if loopback:
            import httpx, uvicorn
            server=uvicorn.Server(uvicorn.Config(app,host="127.0.0.1",port=0,log_config=None,ws="none",lifespan="off"))
            thread=threading.Thread(target=server.run,daemon=True)
            thread.start()
            self.addCleanup(thread.join,5)
            self.addCleanup(setattr,server,"should_exit",True)
            deadline=time.monotonic()+10
            while not server.started:
                self.assertTrue(thread.is_alive() and time.monotonic()<deadline)
                time.sleep(.01)
            port=server.servers[0].sockets[0].getsockname()[1]
            client=self.enterContext(httpx.Client(base_url=f"http://127.0.0.1:{port}",trust_env=False))
        else:
            client=self.enterContext(TestClient(app))
        chunks=self.receive(self.package())
        md5=self.lib._read_book(self.book)["md5"]
        template=json.loads((self.folder/"c0002-000.json").read_bytes())
        source=self.corpus.get_pool()
        calls=[];entries=[];items=[]
        with closing(source._checkpoint_connection()) as db:
            ids=[p["asset_id"] for p in template["pool"]["parts"]]
            packs=[db.execute("SELECT pack FROM assets WHERE id=?",(a,)).fetchone()[0] for a in ids]
        refs=([],[])
        for start in range(0,total,width):
            k=start//width;n=min(width,total-start)
            entries.append(dict(chunks[0],index=k,first=start,count=n,manifest=f"c0002-{k:03d}.json"))
            for remote in (True,False):
                path=self.lib.chunk_manifest_path(self.book,self.variant,0,k) if remote else self.folder/entries[-1]["manifest"]
                p=template["pool"]["parts"][int(remote)]
                rec=dict(template["pool"],count=n*p["count"],parts=[dict(p,start=i*p["count"]) for i in range(n)])
                m=dict(template,chapter=0 if remote else 2,chunk=k,first=start,count=n,pool=rec,
                       pool_owner=self.transfer.owner_for(path),pool_generation="source" if remote else "local",
                       segments=[dict(template["segments"][0],index=start+i) for i in range(n)])
                if not loopback:
                    (source if remote else self.dest).publish(m["pool_owner"],m["pool_generation"],rec)
                else:
                    refs[int(remote)].append((m["pool_owner"],m["pool_generation"],0,p["asset_id"]))
                path.write_bytes(self.transfer.dumps(m))
            items.extend(dict(key=[0,k,i],old=ids[0],pack=packs[1],generation="source") for i in range(n))
        if loopback:
            for pool,rows in zip((self.dest,source),refs):
                with pool._tx() as db:
                    db.executemany("INSERT INTO refs VALUES(?,?,?,?)",rows)
        index=dict(book_md5=md5,book_id=self.book,variant_id=self.variant,voice_id="test",
                   chapters=[dict(index=2,remote_index=0,md5=self.md5,chunks=entries)])
        (self.folder/"index.json").write_bytes(self.transfer.dumps(index))
        def post(base,url,body):
            calls.append(len(body["keys"]))
            res=client.post(url,json=body)
            self.assertEqual(res.status_code,200,res.text[:120])
            return res.json()
        shelf=SimpleNamespace(get_book_raw=lambda key:dict(id="local"),resolve_audio=lambda b:self.folder,
            _service_raw=lambda key:dict(url="http://127.0.0.1:32101"),_tts_post_json=post,
            _iter_voice_dirs=lambda root:[],lock=threading.RLock(),_check_pool_migration_idle=lambda:None,
            _running_sync_jobs_locked=lambda:[],book_content_identity=lambda b:dict(book_md5=md5))
        self.enterContext(patch.object(self.reader,"_pool_backend",return_value=(self.dest,None,None)))
        args=dict(service_id="fixture",voice_key=self.transfer.owner_for(self.folder),action="apply")
        args["scope"]=u.Review(shelf,"local",args).scope
        if loopback:
            paths=[self.folder/e["manifest"] for e in entries[:8]]
            original={path:path.read_bytes() for path in paths}
            write=self.reader.atomic_write_bytes
            def fail_one(path,data):
                if path==paths[3]:raise OSError("manifest failure")
                write(path,data)
            with patch.object(self.reader,"atomic_write_bytes",side_effect=fail_one):
                with self.assertRaisesRegex(self.reader.ApiError,"manifest failure"):
                    u.handle(shelf,"local",dict(args,items=items[:8]))
            self.assertEqual(original,{path:path.read_bytes() for path in paths})
            calls.clear()
        commits=[]
        commit=u.corpus_receive._commit
        def count_commit(pool,prepared,*args):
            commits.append(len(prepared))
            return commit(pool,prepared,*args)
        self.enterContext(patch.object(u.corpus_receive,"_commit",count_commit))
        started=time.monotonic()
        timing=Counter()
        for start in range(0,len(items),batch_size):
            batch=items[start:start+batch_size]
            result=u.handle(shelf,"local",dict(args,items=batch))
            timing.update(result["write_ms"])
            timing.update({k:result[k]*1000 for k in ("write_sec","fetch_sec","prepare_sec")})
            self.assertEqual(result["updated"],len(batch))
            self.assertAlmostEqual(sum(v for k,v in result["write_ms"].items() if "wal_guard" not in k)/1000,
                                   result["write_sec"],delta=.05)
        print(total,"positions",len(calls),"requests, elapsed",round(time.monotonic()-started,3),
              "seconds",{k:round(v/1000,3) for k,v in timing.items()})
        self.assertEqual(calls,[min(32,total-i) for i in range(0,total,32)])
        if loopback:
            self.assertEqual(commits,[128]*19+[43])
            with closing(self.dest._checkpoint_connection()) as db:
                self.assertEqual(db.execute("SELECT COUNT(*) FROM refs WHERE generation='local'").fetchone()[0],0)
        for entry in entries:
            m=json.loads((self.folder/entry["manifest"]).read_bytes())
            self.assertEqual([p["asset_id"] for p in m["pool"]["parts"]],[ids[1]]*entry["count"])

    def test_incremental_audio_updates(self):
        from fastapi import FastAPI
        from fastapi.testclient import TestClient
        from novel_tts.api.reader import router
        from novel_tts.services import audio_changes
        from reader_app import audio_updates as updates
        import threading
        app=FastAPI();app.include_router(router)
        client=self.enterContext(TestClient(app))
        chunks=self.receive(self.package())
        md5=self.lib._read_book(self.book)["md5"]
        index=dict(book_md5=md5,book_id=self.book,variant_id=self.variant,voice_id="test",
                   chapters=[dict(index=2,remote_index=0,md5=self.md5,chunks=list(chunks.values()))])
        (self.folder/"index.json").write_text(json.dumps(index),encoding="utf8")
        calls=[]
        def post(base,url,body):
            calls.append(body["action"])
            response=client.post(url,json=body)
            self.assertEqual(response.status_code,200,response.text[:300])
            return response.json()
        book={"id":"local"}
        shelf=SimpleNamespace(get_book_raw=lambda key:book,resolve_audio=lambda b,**kw:self.folder,
            _service_raw=lambda key:dict(url="http://127.0.0.1:32101"),_tts_post_json=post,
            _iter_voice_dirs=lambda root:[],lock=threading.RLock(),_check_pool_migration_idle=lambda:None,
            _running_sync_jobs_locked=lambda:[],book_content_identity=lambda b:dict(book_md5=md5))
        self.enterContext(patch.object(self.reader,"_pool_backend",return_value=(self.dest,None,None)))
        args=dict(service_id="fixture",voice_key=self.transfer.owner_for(self.folder))
        def request(action,**extra):return updates.handle(shelf,"local",dict(args,action=action,**extra))
        self.assertEqual(request("check")["items"],[])
        self.assertEqual(calls,["changes"])
        pool=self.corpus.get_pool()
        path=self.lib.chunk_manifest_path(self.book,self.variant,0,0)
        m=json.loads(path.read_text(encoding="utf8"))
        local=self.folder/"c0002-000.json"
        old=local.read_bytes()
        original=[p["asset_id"] for p in m["pool"]["parts"]]
        self.assertNotEqual(*original)
        m["pool"]["parts"].reverse()
        for i,p in enumerate(m["pool"]["parts"]):p["start"]=i*p["count"]
        m["pool_generation"]="fixture-new"
        m["segments"][0].update(corrected=True,n_text="纠音后的输入")
        pool.publish(m["pool_owner"],m["pool_generation"],m["pool"])
        path.write_text(json.dumps(m),encoding="utf8")
        with pool._tx() as db:audio_changes.record(db,md5,self.variant,m,[0,1])
        plan=request("check")
        self.assertEqual(len(plan["items"]),2)
        self.assertNotIn("fetch",calls)
        review=updates.Review(shelf,"local",args)
        keys=[tuple(item["key"]) for item in plan["items"]]
        self.assertEqual([tuple(r["key"]) for r in review.fetch_rows(keys)],keys)
        self.assertEqual(calls.count("fetch"),1)
        write=self.reader.atomic_write_bytes
        def fail_index(target,content):
            if target.name=="index.json":raise OSError("injected index failure")
            return write(target,content)
        with patch.object(self.reader,"atomic_write_bytes",side_effect=fail_index):
            with self.assertRaisesRegex(self.reader.ApiError,"injected index failure"):
                request("apply",scope=plan["scope"],items=plan["items"])
        self.assertEqual(local.read_bytes(),old)
        chosen=dict(scope=plan["scope"],items=plan["items"][:1])
        self.assertEqual(request("preview",**chosen)["format"],"opus")
        self.assertEqual(local.read_bytes(),old)
        with self.assertRaises(self.reader.ApiError):
            request("apply",scope=plan["scope"],items=[dict(plan["items"][0],pack="0"*64)])
        self.assertEqual(local.read_bytes(),old)
        # A proven local edit changes only one sentence. Keep the downloaded
        # source identity; never grant a changed sentence an old recording.
        book.update(canonical_ref="local",revision="r2")
        shelf._canonical_call=lambda *args:dict(complete=True,revision="r2")
        shelf.book_content_identity=lambda b:dict(book_md5="f"*32)
        with patch.object(updates.edit_audio,"current_state",return_value={}):
            with self.assertRaises(self.reader.ApiError):
                request("check")
        source=dict(work_id="local",book_md5=md5,book_id=self.book)
        with patch.object(updates.edit_audio,"current_state",return_value={"sources":[source]}), \
             patch.object(updates.edit_audio,"chapter_texts",return_value=[self.lines[0],"改字。",*self.lines[2:]]):
            revised=request("check")
            self.assertEqual((len(revised["items"]),revised["skipped"]),(1,1))
            self.assertEqual(request("apply",scope=revised["scope"],items=revised["items"])["updated"],1)
            self.assertEqual(request("check")["items"],[])
            self.assertEqual(request("check")["checked"],0)
        new=json.loads(local.read_bytes())
        self.assertEqual([p["asset_id"] for p in new["pool"]["parts"]],[original[1],original[1]])
        self.assertTrue(self.dest.validate(new["pool"]))
        self.assertEqual(new["segments"][0]["n_text"],"纠音后的输入")
        book.clear();book["id"]="local"
        shelf.book_content_identity=lambda b:dict(book_md5=md5)
        self.assertEqual(len(request("check")["items"]),1)
        self.assertEqual(len(request("audit")["items"]),1)
        with pool._tx() as db:db.execute("UPDATE audio_heads SET epoch='reset'")
        with self.assertRaises(self.reader.ApiError):request("check")
        self.assertEqual(len(request("audit")["items"]),1)
        self.assertEqual(len(request("check")["items"]),1)
        self.assertEqual(request("apply",scope=plan["scope"],items=plan["items"][1:])["updated"],1)
        self.assertFalse(request("check")["items"])
        with pool._tx() as db:db.execute("UPDATE audio_heads SET epoch='another'")
        with self.assertRaises(self.reader.ApiError):request("check")
        self.assertFalse(request("audit")["items"])

    def test_http_bundle_route(self):
        if not find_spec("fastapi"):self.skipTest("Reader-only environment")
        from fastapi import FastAPI
        from fastapi.testclient import TestClient
        from novel_tts.api.reader import router
        app=FastAPI();app.include_router(router)
        cli=TestClient(app)
        p="/api/v1/reader/books/"+self.book+"/chapters/0/pool-transfer"
        args=dict(voice=self.variant,chunks="0,1,2,3",md5=self.md5)
        r=cli.get(p,params=args)
        self.assertTrue(r.is_success,r.text[:500] if not r.is_success else "")
        self.assertEqual(r.headers["content-type"],"application/zip")
        self.assertEqual(len(self.receive(r.content)),4)
        self.assertEqual(cli.get(p,params=dict(args,md5="0"*32)).status_code,400)

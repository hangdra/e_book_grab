"""Durable reader statistics: exact scope, process restart, external mutations."""
import hashlib
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import time
import threading
import unittest
from pathlib import Path
from unittest.mock import patch
from importlib.util import find_spec

from reader_app import server, stats_cache, coverage_journal as journal


@unittest.skipUnless(find_spec("numpy") and find_spec("soundfile"),"pool reader deps")
class ReaderPersistentStatisticsTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.addCleanup(self.tmp.cleanup)
        self.base=Path(self.tmp.name)
        self.reader=self.base/"reader";self.synthesis=self.base/"synthesis"
        self.pool_root=self.synthesis/"readaloud"/"asset-pool"
        self.enterContext(patch.dict(os.environ,{"NOVEL_TTS_DATA_DIR":str(self.synthesis)}))
        from synthesis.src.novel_tts.services.asset_pool import AssetPool
        import numpy as np
        self.pool=AssetPool(self.pool_root)
        self.shelf=server.Library(self.reader)
        self.shared=self.pool.prepare(np.tile(np.full(240,.1,np.float32),2),24000,
                                      [dict(start=0,count=240,key="one"),dict(start=240,count=240,key="two")],fmt="wav")
        self.unique=self.pool.prepare(np.full(480,.2,np.float32),24000,[dict(start=0,count=480,key="unique")],fmt="wav")

    def book(self,name,identity):
        content=dict(book_md5=identity*32,book_id_candidate="bk_"+identity*32,chapters=[dict(index=0,md5="c"*32,sentences=2)])
        return dict(id=name,revision=identity*64,name=name,audio_dir="readaloud/"+name,content=content,book_md5=content["book_md5"])

    def voice(self,book,key,recipe):
        audio=self.reader/book["audio_dir"]
        folder=self.shelf._corpus_dir(audio,key);folder.mkdir(parents=True)
        file=folder/"c0000-000.json"
        owner=hashlib.sha256(os.path.normcase(str(file.resolve())).encode()).hexdigest()
        self.pool.publish(owner,"1",recipe)
        file.write_text(json.dumps(dict(storage_kind="pool_manifest_v1",pool=recipe,pool_owner=owner,pool_generation="1")))
        (folder/"index.json").write_text(json.dumps(dict(book_md5=book["book_md5"],book_id=book["content"]["book_id_candidate"],voice_id=key,voice_name=key,
            chapters=[dict(index=0,md5="c"*32,chunks=[dict(file="c0000-000.wav",manifest=file.name,first=0,count=2,duration_ms=20,bytes=123)])])))
        return file,owner

    def snapshot(self,book,shelf=None):
        return stats_cache.inspect(shelf or self.shelf,book,book["content"])

    def test_persistent_scope_shared_external_mutations_and_restart(self):
        a=self.book("a","a");b=self.book("b","b")
        ap,ao=self.voice(a,"legacy",self.shared)
        av,avo=self.voice(a,"voices/v2",self.unique)
        bp,bo=self.voice(b,"legacy",self.shared)
        first=self.snapshot(a);second=self.snapshot(b)
        self.assertTrue(first["known"] and second["known"])
        self.assertTrue(first["coverage"]["full_cover"] and second["coverage"]["full_cover"])
        self.assertEqual((first["hits"],first["misses"],second["hits"],second["misses"]),(0,2,0,1))
        self.assertTrue((self.reader/"reader-stat-index.sqlite3").exists())
        # A fresh Python process has no in-memory cache. Any content/index read
        # or per-recipe validation must fail this request if persistence fails.
        input_path=self.base/"books.json";input_path.write_text(json.dumps([a,b]))
        script="""import json,sys;from pathlib import Path;from unittest.mock import patch
from reader_app import server,stats_cache
r=server.Library(Path(sys.argv[1]));books=json.loads(Path(sys.argv[2]).read_text())
with patch.object(r,'_read_corpus_index',side_effect=AssertionError('reopened cache reparsed index')),patch.object(server,'_pool_backend',side_effect=AssertionError('reopened cache revalidated pool')):
 print(json.dumps([[x['hits'],x['misses'],x['coverage']['full_cover']] for x in [stats_cache.inspect(r,b,b['content']) for b in books]]))
"""
        run=subprocess.run([sys.executable,"-B","-c",script,str(self.reader),str(input_path)],check=True,capture_output=True,text=True,timeout=10)
        self.assertEqual(json.loads(run.stdout),[[2,0,True],[1,0,True]])
        # New unrelated publication must not invalidate a's or b's summaries,
        # even though the DB/WAL bytes and overall reference count change.
        self.pool.publish("unrelated-owner","1",self.unique)
        with patch.object(self.shelf,"_read_corpus_index",side_effect=AssertionError("unrelated pool publication invalidated current book")):
            self.assertEqual(self.snapshot(a)["hits"],2);self.assertEqual(self.snapshot(b)["hits"],1)
        # Partial external SQL reference deletion: owner still exists, but
        # actual occurrence credentials no longer match. Other shared asset
        # users and a's other variant remain cache hits.
        with sqlite3.connect(self.pool.db_path) as db:
            db.execute("DELETE FROM refs WHERE owner=? AND position=0",(ao,))
        changed=self.snapshot(a)
        self.assertEqual(changed["hits"],1);self.assertFalse(changed["known"])
        # A's v2 still covers all current sentences independently. The old
        # broken legacy variant is not counted, nor does it erase known v2.
        self.assertTrue(changed["coverage"]["full_cover"])
        self.assertEqual(changed["coverage"]["full_voice"]["key"],"voices/v2")
        self.assertEqual(self.snapshot(b)["hits"],1)
        with sqlite3.connect(self.pool.db_path) as db:
            db.execute("INSERT INTO refs VALUES(?,?,?,?)",(ao,"1",0,self.shared["parts"][0]["asset_id"]))
        restored=self.snapshot(a);self.assertTrue(restored["known"]);self.assertEqual(restored["hits"],1)
        # In-place manifest change with original mtime restored: ctime/file
        # fingerprint still changes; only its exact variant misses.
        old=ap.stat();original=ap.read_text();bad=json.loads(original)
        bad["pool"]["parts"][0]["count"]=241
        ap.write_text(json.dumps(bad));os.utime(ap,ns=(old.st_atime_ns,old.st_mtime_ns))
        changed=self.snapshot(a)
        self.assertFalse(changed["known"]);self.assertEqual(changed["hits"],1)
        self.assertEqual(self.snapshot(b)["hits"],1)
        ap.write_text(original);self.assertTrue(self.snapshot(a)["known"])
        # A shared immutable asset/pack mutation affects precisely its
        # consumers; a's separate v2 remains cached.
        asset=self.shared["parts"][0]["asset_id"]
        with sqlite3.connect(self.pool.db_path) as db:
            db.execute("UPDATE assets SET count=count+1 WHERE id=?",(asset,))
        self.assertFalse(self.snapshot(a)["known"])
        self.assertFalse(self.snapshot(b)["known"])
        self.assertEqual(self.snapshot(a)["hits"],1)

    def test_payload_dimensions_backfill_and_cross_voice_pack_dedup(self):
        a=self.book("a","a");b=self.book("b","b")
        _,owner=self.voice(a,"legacy",self.shared);self.voice(a,"voices/v2",self.shared);self.voice(a,"voices/v3",self.unique);self.voice(b,"legacy",self.shared)
        physical=self.reader/a['audio_dir']/'unindexed.wav';physical.write_bytes(b'fixture audio file length only')
        old_a=self.snapshot(a);old_b=self.snapshot(b);self.assertTrue(old_a['known'] and old_b['known'])
        def expected(recipe):
            with sqlite3.connect(self.pool.db_path) as db:
                values=[db.execute('SELECT p.id,p.bytes FROM packs p JOIN assets a ON a.pack=p.id WHERE a.id=?',(row['asset_id'],)).fetchone() for row in recipe['parts']]
            return sum(n for _,n in values),dict(values)
        l1,p1=expected(self.shared);l2,p2=expected(self.unique)
        with patch.object(self.shelf,'_read_corpus_index',side_effect=AssertionError('size backfill reread index')),patch.object(server,'_pool_backend',side_effect=AssertionError('size backfill revalidated pool')):
            with self.assertRaises(stats_cache.CachePending):stats_cache.inspect(self.shelf,a,a['content'],payload_sizes=True,cache_only=True)
            first=stats_cache.inspect(self.shelf,a,a['content'],payload_sizes=True)
            second=stats_cache.inspect(self.shelf,b,b['content'],payload_sizes=True)
        self.assertEqual(first['pool_logical_bytes'],2*l1+l2);self.assertEqual(first['pool_unique_bytes'],sum({**p1,**p2}.values()));self.assertEqual(first['pool_pack_count'],len({**p1,**p2}))
        self.assertEqual(second['pool_logical_bytes'],l1);self.assertEqual(second['pool_unique_bytes'],sum(p1.values()))
        self.assertEqual(first['directory_audio_bytes'],physical.stat().st_size);self.assertEqual(first['size'],old_a['size'])
        fresh=server.Library(self.reader)
        with patch.object(journal,'payload_sizes',side_effect=AssertionError('repeated payload metadata calculation')),patch.object(fresh,'_read_corpus_index',side_effect=AssertionError('repeated index read')):
            warm=stats_cache.inspect(fresh,a,a['content'],payload_sizes=True,cache_only=True)
            self.assertEqual(warm['pool_unique_bytes'],first['pool_unique_bytes']);self.assertEqual(warm['pool_logical_bytes'],first['pool_logical_bytes'])
        # Changing one published owner invalidates exact dimensions. Other
        # previously verified shared pack users remain valid independently.
        with sqlite3.connect(self.pool.db_path) as db:db.execute('DELETE FROM refs WHERE owner=? AND position=0',(owner,))
        broken=stats_cache.inspect(self.shelf,a,a['content'],payload_sizes=True)
        self.assertFalse(broken['known']);self.assertIsNone(broken['pool_unique_bytes']);self.assertIsNone(broken['pool_logical_bytes'])
        with patch.object(journal,'payload_sizes',side_effect=AssertionError('unrelated consumer invalidated')):
            self.assertEqual(stats_cache.inspect(self.shelf,b,b['content'],payload_sizes=True,cache_only=True)['pool_unique_bytes'],second['pool_unique_bytes'])

    def test_native_slice_unique_size_but_no_fake_logical_bytes(self):
        import numpy as np,soundfile as sf
        path=self.base/'native.wav';sf.write(path,np.linspace(-.2,.2,480,dtype=np.float32),24000,subtype='PCM_16')
        recipe=self.pool.import_legacy(dict(sample_rate=24000,format='wav',bytes=path.stat().st_size,reusable_parts=[dict(start=0,count=240,key='part1'),dict(start=240,count=240,key='part2')]),path)
        a=self.book('native','a');self.voice(a,'legacy',recipe)
        with patch.object(journal,'payload_sizes',side_effect=AssertionError('fresh geometry must include pack metrics')):
            first=stats_cache.inspect(self.shelf,a,a['content'],payload_sizes=True)
        self.assertTrue(first['known']);self.assertEqual(first['pool_unique_bytes'],path.stat().st_size);self.assertEqual(first['pool_pack_count'],1)
        self.assertIsNone(first['pool_logical_bytes']);self.assertIn('切片',first['pool_size_reason'])
        with patch.object(journal,'payload_sizes',side_effect=AssertionError('native unknown logical recomputed')):
            warm=stats_cache.inspect(self.shelf,a,a['content'],payload_sizes=True,cache_only=True)
        self.assertIsNone(warm['pool_logical_bytes']);self.assertEqual(warm['pool_unique_bytes'],first['pool_unique_bytes'])

    def test_cache_only_and_existing_watch_do_not_reserve_pool_writer(self):
        b=self.book("b","b");_,owner=self.voice(b,"legacy",self.shared)
        self.assertTrue(self.snapshot(b)["known"])
        deps=[("owner",owner)]+[("asset",part["asset_id"]) for part in self.shared["parts"]]
        writer=sqlite3.connect(self.pool.db_path,timeout=.2)
        try:
            writer.execute("BEGIN IMMEDIATE")
            start=time.monotonic()
            with patch.object(self.shelf,"_read_corpus_index",side_effect=AssertionError("cache only parsed index")),patch.object(server,"_pool_backend",side_effect=AssertionError("cache only entered pool validator")):
                observed=stats_cache.inspect(self.shelf,b,b['content'],cache_only=True)
                self.assertTrue(observed['known']);self.assertEqual(observed['hits'],1)
            self.assertIsNotNone(journal.watch(self.pool.db_path,deps))
            self.assertLess(time.monotonic()-start,.2)
            print('cache-only and already-watched dependency while competing SQL write ms',round((time.monotonic()-start)*1000,2),flush=True)
        finally:writer.rollback();writer.close()

    def test_missing_trigger_rotates_authority_and_no_failed_cache(self):
        b=self.book("b","b");file,owner=self.voice(b,"legacy",self.shared)
        self.assertTrue(self.snapshot(b)["known"]);self.assertEqual(self.snapshot(b)["hits"],1)
        with sqlite3.connect(self.pool.db_path) as db:
            db.execute("DROP TRIGGER reader_cov_v1_refs_delete")
            db.execute("DELETE FROM refs WHERE owner=?",(owner,))
        bad=self.snapshot(b);self.assertFalse(bad["known"]);self.assertEqual(bad["hits"],0)
        self.assertEqual(self.snapshot(b)["hits"],0)

    def test_new_content_revision_and_file_removal_target_exact_variant(self):
        a=self.book("a","a");b=self.book("b","b")
        folder,owner=self.voice(a,"legacy",self.shared)
        self.voice(b,"legacy",self.unique)
        self.snapshot(a);self.snapshot(b)
        a["revision"]="new-revision";a["content"]["chapters"][0]["md5"]="f"*32
        self.assertFalse(self.snapshot(a)["known"]);self.assertEqual(self.snapshot(b)["hits"],1)
        folder.unlink()
        self.assertFalse(self.snapshot(a)["coverage"]["full_cover"]);self.assertEqual(self.snapshot(b)["hits"],1)

    def test_concurrent_same_voice_one_compute_and_persisted_migration_inventory(self):
        b=self.book("b","b");self.voice(b,"legacy",self.shared)
        entered=threading.Event();release=threading.Event();out=[];calls=[]
        real=self.shelf._read_corpus_index
        def blocked(*args,**kwargs):
            calls.append(1);entered.set()
            if not release.wait(5):raise RuntimeError("fixture gate")
            return real(*args,**kwargs)
        def run():out.append(self.snapshot(b))
        with patch.object(self.shelf,"_read_corpus_index",side_effect=blocked):
            first=threading.Thread(target=run);second=threading.Thread(target=run)
            first.start();self.assertTrue(entered.wait(3));second.start();time.sleep(.12);release.set()
            first.join(5);second.join(5)
        self.assertEqual(len(out),2);self.assertEqual(len(calls),1)
        self.assertTrue(all(x["known"] for x in out))
        self.assertEqual(sorted(x["hits"] for x in out),[0,1])
        # The migration badge reuses only the verified path/index inventory;
        # an explicit preview must still independently inspect actual PCM.
        from reader_app import local_pool_migration as migration
        c=self.book("old","d");folder=self.reader/c["audio_dir"];folder.mkdir(parents=True)
        wav=folder/"c0000-000.wav";wav.write_bytes(b"old physical fixture")
        (folder/"c0000-000.json").write_text("{}")
        (folder/"index.json").write_text(json.dumps(dict(book_md5=c["book_md5"],book_id=c["content"]["book_id_candidate"],variant_id="v",
            chapters=[dict(index=0,md5="c"*32,chunks=[dict(file=wav.name,manifest="c0000-000.json")])])))
        with patch.object(migration,"_deps",return_value=True):
            with patch.object(migration,"inventory",wraps=migration.inventory) as inventory:
                first=stats_cache.migration_inventory(self.shelf,c,[c],inventory)
                self.assertEqual((first["old_count"],first["eligible"]),(1,1))
                fresh=server.Library(self.reader)
                second=stats_cache.migration_inventory(fresh,c,[c],inventory)
                self.assertEqual(first,second);self.assertEqual(inventory.call_count,1)
                # Another book sharing this exact directory must not reuse a
                # prior ownership-verified inventory.
                alias=dict(c,id="alias")
                blocked=stats_cache.migration_inventory(fresh,c,[c,alias],inventory)
                self.assertEqual(blocked["eligible"],0)
                self.assertTrue(blocked["blockers"])
                # In-place changes in an original audio file invalidate the
                # inventory and derive the actual new byte total once.
                wav.write_bytes(b"larger physical fixture")
                third=stats_cache.migration_inventory(fresh,c,[c],inventory)
                self.assertNotEqual(third["bytes"],first["bytes"])
                self.assertEqual(third["eligible"],1)

    def test_large_fixture_cold_warm_directory_proof(self):
        b=self.book("large","e");folder=self.reader/b["audio_dir"];folder.mkdir(parents=True)
        chunks=[]
        for i in range(512):
            path=folder/f"c0000-{i:03}.json"
            owner=hashlib.sha256(os.path.normcase(str(path.resolve())).encode()).hexdigest()
            self.pool.publish(owner,"1",self.shared)
            path.write_text(json.dumps(dict(storage_kind="pool_manifest_v1",pool=self.shared,pool_owner=owner,pool_generation="1")))
            chunks.append(dict(file=path.stem+".wav",manifest=path.name,first=2*i,count=2,duration_ms=20,bytes=123))
        b["content"]["chapters"][0]["sentences"]=1024
        (folder/"index.json").write_text(json.dumps(dict(book_md5=b["book_md5"],book_id=b["content"]["book_id_candidate"],voice_id="v",voice_name="v",
            chapters=[dict(index=0,md5="c"*32,chunks=chunks)])))
        tick=time.perf_counter()
        first=self.snapshot(b);cold=time.perf_counter()-tick
        fresh=server.Library(self.reader)
        with patch.object(fresh,"_read_corpus_index",side_effect=AssertionError("warm re-read index")),patch.object(server,"_pool_backend",side_effect=AssertionError("warm re-validated pool")):
            tick=time.perf_counter();second=self.snapshot(b,fresh);warm=time.perf_counter()-tick
        self.assertTrue(first["known"] and second["known"]);self.assertEqual(second["hits"],1)
        self.assertEqual(first["coverage"],second["coverage"])
        self.assertEqual(first["duration_ms"],second["duration_ms"])
        print("512 actual temporary pool manifests cold/warm ms",round(cold*1000,2),round(warm*1000,2),flush=True)

    def test_untracked_publish_sql_write_cost(self):
        # Only derived metadata in an isolated temp pool. New download packs/
        # refs are untracked and add only the trigger's indexed existence test.
        asset=self.shared["parts"][0]["asset_id"]
        def measure(prefix,k=4000):
            start=time.perf_counter()
            with sqlite3.connect(self.pool.db_path) as db:
                db.executemany("INSERT INTO refs VALUES(?,?,?,?)",[(f"{prefix}-{i}","g",0,asset) for i in range(k)])
            return time.perf_counter()-start
        before=[measure("before-"+str(i)) for i in range(3)]
        token=journal.watch(self.pool.db_path,[("owner","watched"),("asset",asset)])
        self.assertIsNotNone(token)
        after=[measure("after-"+str(i)) for i in range(3)]
        self.assertIsNotNone(journal.current(self.pool.db_path,token,[("owner","watched"),("asset",asset)]))
        print("4000 untracked ref writes ms old/new median",round(sorted(before)[1]*1000,2),round(sorted(after)[1]*1000,2),flush=True)

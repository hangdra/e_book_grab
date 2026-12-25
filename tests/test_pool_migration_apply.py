"""Actual isolated Opus migration with precise sample geometry and crash recovery."""
import hashlib
import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch


class MigrationApplyTests(unittest.TestCase):
    def setUp(self):
        self.root=Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.dict(os.environ,NOVEL_TTS_DATA_DIR=str(self.root),
            NOVEL_TTS_CACHE_DIR=str(self.root/"cache"),NOVEL_TTS_TMP=str(self.root/"tmp"),
            NOVEL_TTS_SHARED_POOL="1"))
        self.enterContext(patch.object(sys,"path",[str(Path(__file__).resolve().parents[1]/"synthesis"/"src"),*sys.path]))
        import numpy as np
        from novel_tts.services import library, pool_migration, quality, pool_corpus
        from novel_tts.platform import audio
        self.np,self.lib,self.m,self.audio,self.pc=np,library,pool_migration,audio,pool_corpus
        self.enterContext(patch.object(library,"_INDEX",None))
        self.enterContext(patch.object(library,"_BOOK_CACHE",{}))
        self.enterContext(patch.object(library,"_JOBS",{}))
        self.enterContext(patch.object(pool_migration,"_JOBS",{}))
        self.enterContext(patch.object(pool_migration,"_STATUS_CACHE",{}))
        # These numerical waveforms are not intended as speech. Patch only
        # speech QC in this fixture; encode/decode, offsets and DB are real.
        self.enterContext(patch.object(quality,"check_audio",
                            return_value=quality.QualityReport(ok=True,issues=[])))
        self.key="bk_fixture"
        self.sentences=["\u6d4b\u8bd5\u7532\u3002","\u6d4b\u8bd5\u4e59\u3002"]
        self.variant="v_test"
        self.lib.register(self.key,"old fixture",[dict(index=0,title="test",sentences=self.sentences)],total=1)
        self.meta=self.lib._read_book(self.key)
        self.digest=self.lib.identity.book_md5(self.meta["chapters"])
        self.folder=self.lib.locate(self.key)/"voices"/self.variant/"chapters"
        self.folder.mkdir(parents=True)
        self.pool=lambda:self.pc.get_pool(create=True)

    def make_chunk(self,chunk=0,first=0,count=2,amplitude=.18,group_key=None):
        rate=24000;np=self.np
        durations=[10080+240*i for i in range(count)]
        waves=[];parts=[];segments=[];cursor=0
        for j,n in enumerate(durations):
            t=np.arange(n,dtype=np.float32)/rate
            pcm=amplitude*np.sin(2*np.pi*(250+j*50)*t).astype(np.float32)
            text=self.sentences[first+j]
            key=group_key or hashlib.sha256(("config:"+text).encode()).hexdigest()
            parts.append(dict(key=key,start=cursor,count=n,variant_slot=0,
                              sentence_md5=self.lib.identity.sentence_md5(text)))
            segments.append(dict(index=first+j,part_index=0,part_count=1,text=text,
                sentence_text=text,md5=self.lib.identity.sentence_md5(text),
                start_ms=round(cursor*1000/rate),duration_ms=round(n*1000/rate),pause_after_ms=0))
            waves.append(pcm);cursor+=n
            # Deliberate nonzero gap to catch accidental loss of old Opus residue.
            if j+1<count:
                gap=np.ones(240,np.float32)*.01;waves.append(gap);cursor+=len(gap)
        ap=self.folder/f"000000-{chunk:03d}.ogg"
        self.audio.save_encoded(ap,np.concatenate(waves),rate,"opus",24000)
        mp=ap.with_suffix(".json");sp=self.folder/"000000.json"
        m=dict(chapter=0,chunk=chunk,first=first,count=count,hash=self.lib._hash_sentences(self.sentences[first:first+count]),
               md5=self.lib.identity.chapter_md5(self.sentences[first:first+count]),duration_ms=round(cursor*1000/rate),
               sample_rate=rate,format="opus",ext="ogg",bitrate=24000,bytes=ap.stat().st_size,
               engine="mock",voice_id="v_test",variant_id=self.variant,segment_version=2,
               segment_count=len(segments),segments=segments,reusable_parts=parts)
        mp.write_text(json.dumps(m,ensure_ascii=False),"utf8")
        summary=json.loads(sp.read_text("utf8")) if sp.exists() else dict(chapter=0,
            hash=self.meta["chapters"]["0"]["hash"],chunks={})
        summary["chunks"][str(chunk)]={k:m[k] for k in ("first","count","hash","duration_ms","bytes")}
        sp.write_text(json.dumps(summary),"utf8")
        return ap,mp,sp,m

    def candidate(self):
        data,c=self.m._scan(self.key,self.digest)
        self.assertTrue(data["has_legacy"])
        self.assertGreater(data["eligible_chunks"],0,data)
        return c[0]

    def test_actual_opus_precise_geometry_published_before_delete(self):
        ap,mp,sp,old=self.make_chunk()
        other=self.root/"unrelated.ogg";other.write_bytes(b"unrelated")
        candidate=self.candidate()
        result=self.m._apply_candidate(self.key,self.digest,candidate)
        self.assertEqual(result["converted"],1);self.assertEqual(result["verified"],1)
        self.assertEqual(result["removed_files"],1)
        self.assertFalse(ap.exists());self.assertEqual(other.read_bytes(),b"unrelated")
        manifest=json.loads(mp.read_text("utf8"))
        self.assertTrue(self.pc.valid(manifest))
        self.assertEqual(manifest["segments"],old["segments"])
        self.assertEqual(manifest["duration_ms"],old["duration_ms"])
        self.assertEqual([(p["start"],p["count"]) for p in manifest["reusable_parts"]],
                         [(p["start"],p["count"]) for p in old["reusable_parts"]])
        self.assertEqual(manifest["pool"]["count"],sum(p["count"] for p in old["reusable_parts"])+240)
        self.assertNotEqual(manifest["pool"]["parts"][0]["asset_id"],
                            manifest["pool"]["parts"][-1]["asset_id"])
        out=self.pool().read(manifest["pool"])
        self.assertEqual(len(out),manifest["pool"]["count"])
        self.assertEqual(json.loads(sp.read_text("utf8"))["chunks"]["0"]["pool_generation"],manifest["pool_generation"])
        self.assertFalse(self.m.migration_status(self.key,self.digest,fresh=True)["has_legacy"])

    def test_manifest_failure_preserves_old_and_no_live_ref(self):
        ap,mp,sp,_=self.make_chunk()
        before=[p.read_bytes() for p in (ap,mp,sp)]
        c=self.candidate()
        with patch.object(self.m,"_durable_json",side_effect=OSError("before replace")):
            with self.assertRaises(OSError):self.m._apply_candidate(self.key,self.digest,c)
        self.assertEqual([p.read_bytes() for p in (ap,mp,sp)],before)
        self.assertEqual(self.pool().stats()["references"],0)

    def test_interrupted_summary_then_verified_recovery(self):
        ap,mp,sp,_=self.make_chunk()
        original=ap.read_bytes();c=self.candidate()
        write=self.m._durable_json
        def crash_summary(path,payload):
            if path==sp:raise OSError("summary interruption")
            return write(path,payload)
        with patch.object(self.m,"_durable_json",side_effect=crash_summary):
            with self.assertRaises(OSError):self.m._apply_candidate(self.key,self.digest,c)
        self.assertEqual(ap.read_bytes(),original)
        published=json.loads(mp.read_text("utf8"))
        self.assertTrue(self.pc.valid(published))
        r=self.m._apply_candidate(self.key,self.digest,self.candidate())
        self.assertEqual(r["converted"],0);self.assertEqual(r["verified"],1)
        self.assertEqual(r["removed_files"],1);self.assertFalse(ap.exists())
        self.assertEqual(json.loads(sp.read_text("utf8"))["chunks"]["0"]["pool_generation"],published["pool_generation"])

    def test_unknown_metadata_and_qc_failure_keep_physical(self):
        ap,mp,sp,old=self.make_chunk()
        invalid=dict(old,reusable_parts=[])
        mp.write_text(json.dumps(invalid),"utf8")
        status=self.m.migration_status(self.key,self.digest,fresh=True)
        self.assertTrue(status["has_legacy"]);self.assertEqual(status["eligible_chunks"],0)
        self.assertEqual(status["blocked_chunks"],1)
        self.assertTrue(ap.exists())
        mp.write_text(json.dumps(old),"utf8")
        from novel_tts.services import quality
        c=self.candidate()
        with patch.object(quality,"check_audio",return_value=quality.QualityReport(ok=False,issues=["duration_too_long"])):
            with self.assertRaises(ValueError):self.m._apply_candidate(self.key,self.digest,c)
        self.assertTrue(ap.exists());self.assertFalse(self.pc.is_virtual(json.loads(mp.read_text("utf8"))))

    def test_active_playback_retains_source_then_recovery_deletes(self):
        ap,mp,sp,_=self.make_chunk()
        voices=self.lib._load_voices(self.key)
        entry=self.lib._variant_meta("v_test","test",1.0,"mock",2)
        entry["variant_id"]=self.variant
        voices["voices"][self.variant]=entry;voices["default"]=self.variant
        self.lib._save_voices(self.key,voices)
        path,fmt,release=self.lib.leased_chunk_audio_file(self.key,0,0,self.variant)
        self.assertEqual(path,ap);self.assertEqual(fmt,"opus")
        try:
            r=self.m._apply_candidate(self.key,self.digest,self.candidate())
            self.assertEqual(r["active_reader_retained"],1)
            self.assertEqual(r["removed_files"],0);self.assertTrue(ap.exists())
        finally:release()
        r=self.m._apply_candidate(self.key,self.digest,self.candidate())
        self.assertEqual(r["removed_files"],1);self.assertFalse(ap.exists())

    def test_four_reusable_variants_without_dropping_fifth_recording(self):
        self.key="bk_variant_fixture"
        self.sentences=["\u540c\u53e5\u3002"]*5
        self.lib.register(self.key,"same",[dict(index=0,title="test",sentences=self.sentences)],total=1)
        self.meta=self.lib._read_book(self.key)
        self.digest=self.lib.identity.book_md5(self.meta["chapters"])
        self.folder=self.lib.locate(self.key)/"voices"/self.variant/"chapters"
        self.folder.mkdir(parents=True)
        k=hashlib.sha256(b"same-complete-config-key").hexdigest()
        entries=[self.make_chunk(i,i,1,amplitude=.07+i*.05,group_key=k) for i in range(5)]
        for ap,mp,sp,m in entries:
            c=next(x for x in self.m._scan(self.key,self.digest)[1] if x["audio"]==ap)
            self.assertEqual(self.m._apply_candidate(self.key,self.digest,c)["verified"],1)
        manifests=[json.loads(mp.read_text("utf8")) for ap,mp,sp,m in entries]
        self.assertEqual(len({x["pool"]["parts"][0]["asset_id"] for x in manifests}),5)
        self.assertEqual(sum(bool(x["reusable_parts"][0]["key"]) for x in manifests),4)
        self.assertEqual(manifests[-1]["reusable_parts"][0]["reuse_excluded"],"migration_variant_cap")
        self.assertTrue(all(len(self.pool().read(x["pool"]))==x["pool"]["count"] for x in manifests))

    def test_only_proven_associated_part_removed(self):
        from novel_tts.services import partials
        ap,mp,sp,old=self.make_chunk()
        part_dir=self.folder.parent/"partial";part_dir.mkdir()
        path=partials.part_path(part_dir,0,0)
        index={}
        for p,seg in zip(old["reusable_parts"],old["segments"]):
            index[str(seg["index"])]=dict(md5=seg["md5"],parts={"0":p["key"]})
        handle,_=partials.open_for_resume(path,old["hash"],"known-config",params={"sentence_index":index})
        try:
            for p,seg in zip(old["reusable_parts"],old["segments"]):
                partials.append_part(handle,seg["index"],0,self.np.zeros(p["count"],self.np.float32))
        finally:handle.close()
        unrelated=partials.part_path(part_dir,1,0);unrelated.write_bytes(b"independent unfinished")
        r=self.m._apply_candidate(self.key,self.digest,self.candidate())
        self.assertEqual(r["associated_removed_files"],1)
        self.assertEqual(r["removed_files"],2);self.assertFalse(path.exists())
        self.assertEqual(unrelated.read_bytes(),b"independent unfinished")

    def test_mismatched_associated_part_preserved_and_reported(self):
        ap,mp,sp,old=self.make_chunk()
        part_dir=self.folder.parent/"partial";part_dir.mkdir()
        path=part_dir/"000000-000.part";path.write_bytes(b"unverified independent partial")
        r=self.m._apply_candidate(self.key,self.digest,self.candidate())
        self.assertEqual(r["associated_retained"],1)
        self.assertTrue(path.exists());self.assertFalse(ap.exists())

    def test_http_local_async_and_explicit_confirmation(self):
        self.make_chunk()
        from fastapi import FastAPI
        from fastapi.testclient import TestClient
        from novel_tts.api.reader import router
        app=FastAPI();app.include_router(router)
        path="/api/v1/reader/books/"+self.key+"/pool-migration"
        local=TestClient(app,client=("127.0.0.1",50000));remote=TestClient(app,client=("192.0.2.1",50000))
        payload={"book_md5":self.digest,"remove_originals":True}
        self.assertEqual(remote.post(path,json=payload).status_code,403)
        self.assertEqual(local.post(path,json={**payload,"remove_originals":False}).status_code,400)
        before=local.get(path,params={"book_md5":self.digest})
        self.assertTrue(before.json()["has_legacy"]);self.assertEqual(before.json()["eligible_chunks"],1)
        started=local.post(path,json=payload)
        self.assertEqual(started.status_code,200,started.text)
        deadline=time.monotonic()+15
        while time.monotonic()<deadline:
            state=local.get(path,params={"book_md5":self.digest}).json()
            if state["job"]["status"]!="running":break
            time.sleep(.03)
        self.assertEqual(state["job"]["status"],"done",state)
        self.assertEqual(state["job"]["verified"],1)
        self.assertEqual(state["job"]["removed_files"],1)
        self.assertFalse(state["has_legacy"])
        self.assertFalse(self.lib.generation_busy())


if __name__=="__main__":unittest.main()
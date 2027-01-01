import io
import os
from pathlib import Path
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch
from types import SimpleNamespace
import json

import numpy as np
from fastapi import FastAPI
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parents[1]/"synthesis/src"))


def blind_fixture(pid):
    from novel_tts.production import store,workflow
    with store.database() as db:
        ids = []
        for i in range(4):
            aid = store.uid()
            data=workflow.encode(24000,(.08+i*.05)*np.sin(np.arange(24000)*(.11+i*.03)))
            base=store.save(db,pid,data,24000,24000)
            out=store.save(db,pid,data,24000,24000,base)
            snap=dict(config=dict(clone=dict(text="同一篇短稿",seed=i)),steps=["clone"],inputs=[base],revision=0)
            db.execute("INSERT INTO runs VALUES(?,?,?,?,?,'succeeded',?)",
                       (aid,pid,aid,"{}",json.dumps(snap),store.INSTANCE))
            metrics=dict(device="fixture",elapsed_ms=10,seeded=True,sampling=dict(seed=i),model_sha256="test")
            db.execute("INSERT INTO results VALUES(?,?,?,?)",(aid,base,out,json.dumps(metrics)))
            ids.append(out)
        return ids


class ProductionTest(unittest.TestCase):

    def test_dubbing_pipeline_long_reader_book(self):
        from novel_tts.services import book_import, library
        text="他说：“今天去图书馆吧！”她说：“好的。”" * 1200
        data=dict(text=text,plan=dict(before=["reader","limit"],pronunciation=False))
        response=self.client.post(self.p+"/pipeline",json=data)
        self.assertEqual(response.status_code,200)
        preview=response.json()
        readings=[l["expected"] for l in preview["lines"]]
        self.assertGreater(len(readings),100)
        self.assertEqual(readings,book_import.chapter_sentences(dict(text=text)))
        with (patch.object(library,"_INDEX",None), patch.object(library,"_BOOK_CACHE",{}),
              patch.object(library,"_VOICES_CACHE",{}),patch.object(library,"register",wraps=library.register) as register):
            resp=self.client.post(self.p+"/temporary-book",json=dict(**data,signature=preview["signature"],
                name="长对话",readings=readings))
            self.assertEqual(resp.status_code,200,resp.text)
            self.assertTrue(register.call_args.kwargs["isolated"])
            again=self.client.post(self.p+"/temporary-book",json=dict(**data,signature=preview["signature"],
                name="长对话",readings=readings)).json()
            ids={resp.json()["book_id"],again["book_id"]}
            self.assertEqual(len(ids),2)
            self.assertEqual({b["tts_book_id"] for b in library.list_books() if not b["work_id"]},ids)
            self.assertEqual([s for c in register.call_args.args[2] for s in c["sentences"]],readings)

    def test_pipeline_order_and_limit(self):
        c,p=self.client,self.p
        def preview(**plan):
            return c.post(p+"/pipeline",json=dict(text="２０  米。下一段，数值是2.56公斤。",count=2,plan=plan))
        result=preview(before=["width","space","sentence","limit"],limit=10,retries=2).json()
        self.assertEqual(result["lines"][0]["text"],"20 米。")
        self.assertEqual(result["lines"][2]["fragment"],1)
        self.assertIn("2.56",result["lines"][2]["text"])
        self.assertEqual(result["maximum"],18)
        self.assertEqual(result["trace"][0]["outputs"],["20  米。下一段，数值是2.56公斤。"])
        other=preview(before=["space","width","sentence","limit"],limit=10,retries=2).json()
        self.assertNotEqual(other["signature"],result["signature"])
        self.assertEqual(other["trace"][0]["outputs"],["２０ 米。下一段，数值是2.56公斤。"])
        self.assertEqual(len(preview(before=[]).json()["lines"]),1)
        for plan in [dict(before=["limit","sentence"]),dict(before=["space","space"]),
                     dict(after=["verify"]),dict(after=["speaker","quality","verify"]),
                     dict(after=["verify","quality","warmth","speaker"]),dict(before=["unknown"]),
                     dict(auto_select=False,auto_cut=True),dict(retries=3)]:
            self.assertEqual(preview(**plan).status_code,422,plan)

    def pipeline_fixture(self):
        from novel_tts.production import casting,scripts,evaluate
        c,p=self.client,self.p
        snap=dict(recipe=dict(voice="Ryan",gain=0),metrics=dict(model_sha256="fixture"),settings={},reference={})
        self.enterContext(patch.object(scripts,"resolve",return_value=(snap,None)))
        c.put(p+"/binding",json=dict(previous=None,pack="mock"))
        self.enterContext(patch.object(casting,"identity",return_value={"model":"Custom"}))
        self.enterContext(patch.object(casting,"digest",return_value="fixture"))
        raw=np.asarray(.12*np.sin(np.arange(16000)*.11),dtype="<f4")
        audio=self.w.encode(16000,raw)
        synth=self.enterContext(patch.object(casting,"synthesize",return_value=(
            audio,dict(rate=16000,model_sha256="fixture"),raw.tobytes())))
        asr=self.enterContext(patch.object(evaluate,"transcribe",return_value=dict(heard="对",verdict="读法一致")))
        return c,p,synth,asr,audio

    def test_pipeline_retry_archive_and_cut(self):
        c,p,synth,asr,audio=self.pipeline_fixture()
        asr.side_effect=[dict(heard="错",verdict="请听音复核"),asr.return_value,asr.return_value]
        draft=dict(text="现在出发。明天再来。",count=1,
                   plan=dict(after=["verify","quality","continuity"],retries=1,auto_cut=True))
        plan=c.post(p+"/pipeline",json=draft).json()
        body=dict(draft,signature=plan["signature"],request_id="retry",pack="mock")
        self.assertEqual(c.post(p+"/scripts",json=dict(body,text="不同的稿子。")).status_code,409)
        sid=c.post(p+"/scripts",json=body).json()["id"]
        path=p+"/scripts/"+sid
        self.assertTrue(c.post(p+"/scripts",json=body).json()["reused"])
        self.assertEqual(synth.call_count,3)
        job=c.get(path).json()
        self.assertEqual(job["summary"]["state"],"complete",job)
        self.assertTrue(job["cut"])
        first,last=job["lines"][0]["options"]
        self.assertEqual(last["previous"],first["id"])
        self.assertNotEqual(last["seed"],first["seed"])
        self.assertEqual(last["steps"],["synthesize","archive","verify","quality","continuity"])
        self.assertEqual(first["stage"],"verify")
        self.assertEqual(c.get(path+"/dry/"+first["id"]).content,audio)
        manifest=c.get(path+"/corpus").json()
        self.assertEqual(manifest["source"],draft["text"])
        self.assertEqual(manifest["history"][first["id"]][0]["heard"],"错")
        self.assertEqual(c.get(path+"/corpus",headers={"X-Production-Session":"d"*64}).status_code,404)

    def test_pipeline_pause_gap_recheck(self):
        c,p,synth,asr,audio=self.pipeline_fixture()
        asr.side_effect=[dict(heard=None,verdict="识别失败"),asr.return_value,asr.return_value]
        body=dict(pack="mock",text="先试一下。再试一次。",count=1,plan=dict(retries=2,failure="stop"))
        path=p+"/scripts/"+c.post(p+"/scripts",json=body).json()["id"]
        job=c.get(path).json()
        self.assertEqual(job["status"],"interrupted")
        self.assertEqual(job["pending"],1)
        c.post(path,json=dict(action="resume",revision=job["revision"]))
        gap=c.get(path).json()
        self.assertEqual(gap["summary"]["empty"],[1])
        self.assertEqual(c.post(path+"/cut",json=dict(revision=gap["revision"])).status_code,409)
        key=gap["lines"][0]["options"][0]["id"]
        c.post(path,json=dict(action="recheck",revision=gap["revision"],candidate=key))
        self.assertEqual(synth.call_count,2)
        recovered=c.get(path+"/corpus").json()
        self.assertEqual(len(recovered["history"][key]),2)
        self.assertTrue(recovered["job"]["lines"][0]["options"][0]["ok"])

    def test_pipeline_crash_after_archive(self):
        from novel_tts.production import corpus
        c,p,synth,asr,audio=self.pipeline_fixture()
        with patch.object(corpus,"save_report",side_effect=RuntimeError("stop after PCM")):
            path=p+"/scripts/"+c.post(p+"/scripts",json=dict(pack="mock",text="出发吧。",count=1)).json()["id"]
        job=c.get(path).json()
        self.assertTrue(job["scheduled"][0]["stored"])
        c.post(path,json=dict(action="resume",revision=job["revision"]))
        self.assertEqual(c.get(path).json()["summary"]["state"],"review")
        self.assertEqual(synth.call_count,1)

    def test_pipeline_manual_and_integrity(self):
        from novel_tts.production import store
        c,p,synth,asr,audio=self.pipeline_fixture()
        body=dict(pack="mock",text="先试一下。",count=1,plan=dict(after=["quality"],auto_select=False))
        path=p+"/scripts/"+c.post(p+"/scripts",json=body).json()["id"]
        job=c.get(path).json()
        self.assertFalse(asr.called)
        self.assertEqual(job["summary"]["state"],"review")
        key=job["lines"][0]["options"][0]["id"]
        pick=dict(action="pick",revision=job["revision"],candidate=key)
        self.assertEqual(c.post(path,json=pick).status_code,422)
        self.assertEqual(c.post(path,json=dict(pick,approval="模拟听认")).status_code,200)
        approved=c.get(path+"/corpus").json()
        self.assertEqual(approved["history"][key][-1]["approval"]["note"],"模拟听认")
        with store.database() as db:
            db.execute("UPDATE reading_pcm SET raw=? WHERE id=?",(b"bad",key))
        self.assertEqual(c.get(path+"/dry/"+key).status_code,409)
        self.assertEqual(c.post(path+"/cut",json=dict(revision=approved["job"]["revision"])).status_code,409)

    def test_pipeline_circuit_breaker(self):
        c,p,synth,asr,audio=self.pipeline_fixture()
        synth.side_effect=RuntimeError("fixture")
        path=p+"/scripts/"+c.post(p+"/scripts",json=dict(pack="mock",text="先试试看。",count=5)).json()["id"]
        job=c.get(path).json()
        self.assertEqual((job["status"],job["summary"]["failed"],job["pending"]),("interrupted",3,2))
        self.assertFalse(asr.called)
        synth.side_effect=None
        c.post(path,json=dict(action="resume",revision=job["revision"]))
        self.assertEqual(c.get(path).json()["pending"],0)
        self.assertEqual(synth.call_count,5)

    def test_master_import_without_sentence_boundaries(self):
        from novel_tts.platform.audio import find_ffmpeg
        c,p=self.client,self.p
        body=dict(self.job,node="master",inputs=self.ids[:1],mastering=dict(effect="水下说话",sentence=1))
        self.assertEqual(c.post(p+"/plan",json=body).status_code,422)
        body["mastering"]=dict(effect="老式录音机",start=.1,end=.6)
        plan=c.post(p+"/plan",json=body).json()
        self.assertFalse(plan["master"]["params"]["trim"])
        self.assertEqual(plan["master"]["count"],0)
        if find_ffmpeg():
            body["mastering"]["speed"]=1.2
        response=c.post(p+"/runs",json=body)
        self.assertEqual(response.status_code,202,response.text)
        run=c.get(p+"/runs/"+response.json()["run_id"]).json()
        self.assertEqual(run["status"],"succeeded",run.get("error"))
        metrics=run["results"][0]["metrics"]
        self.assertNotEqual(metrics["source_digest"],metrics["output_digest"])
        if "speed" in body["mastering"]:
            self.assertTrue(12000<metrics["samples"]<15000)

    def test_master_long_cut_and_local_effect(self):
        import wave
        c,p,synth,asr,audio=self.pipeline_fixture()
        body=dict(pack="mock",text="测试这一句。"*35,count=1,plan=dict(auto_cut=True))
        path=p+"/scripts/"+c.post(p+"/scripts",json=body).json()["id"]
        job=c.get(path).json()
        def render(key,**opts):
            request=dict(self.job,request_id=key,inputs=[job["cut"]],node="master",mastering=opts)
            r=c.post(p+"/runs",json=request)
            self.assertEqual(r.status_code,202,r.text)
            run=c.get(p+"/runs/"+r.json()["run_id"]).json()
            self.assertEqual(run["status"],"succeeded",run.get("error"))
            item=run["results"][0]
            self.assertEqual(len(item["metrics"]["timeline"]),35)
            return c.get(p+"/assets/"+item["output"]).content
        plain=render("plain")
        tape=render("tape",sentence=2,effect="老式录音机")
        with wave.open(io.BytesIO(plain)) as wav:
            self.assertEqual(wav.getnframes(),35*16000+34*5120)
        self.assertEqual(plain[:44+32000],tape[:44+32000])
        self.assertNotEqual(plain[44+42240:44+74240],tape[44+42240:44+74240])
        self.assertEqual(plain[44+84480:],tape[44+84480:])
        valley=render("echo",effect="空谷回响",sentence=35)
        self.assertGreater(len(valley),len(plain))
        self.assertNotEqual(render("water",effect="水下说话",start=1.5,end=2.1),plain)
        bad=dict(self.job,node="master",inputs=[job["cut"]],mastering=dict(effect="水下说话",sentence=36))
        self.assertEqual(c.post(p+"/plan",json=bad).status_code,422)
        self.assertEqual(synth.call_count,35)

    def test_track_boundaries_and_corrected_input(self):
        from novel_tts.production import scripts,store
        from novel_tts.production.auditions import matches_script
        c,p,synth,asr,audio=self.pipeline_fixture()
        text="实为沐猴冠。"
        data=c.post(p+"/pipeline",json=dict(text=text)).json()
        self.assertEqual(data["lines"][0]["expected"],"实为沐猴罐。")
        asr.return_value=dict(heard="实为沐猴官",verdict="读法一致")
        sid=c.post(p+"/scripts",json=dict(text=text,count=1,pack="mock")).json()["id"]
        self.assertEqual(c.get(p+"/scripts/"+sid).json()["summary"]["state"],"gaps")
        with patch("novel_tts.services.sense_check.recognize",return_value="三公里"):
            self.assertTrue(matches_script(audio,"3 公里。"))
        for size in (45*16000,45*16000+1):
            with store.database() as db:
                aid=scripts.write_track(db,p.split("/")[-1],16000,[np.zeros(size)],expected=size)
            data=c.get(p+"/assets/"+aid).content
            self.assertEqual(len(data),44+2*size)
            if size>45*16000:
                with self.assertRaises(ValueError):
                    self.w.decode(data)

    def test_stream_download_history(self):
        from novel_tts.production import scripts,store
        c,p,synth,asr,audio=self.pipeline_fixture()
        with store.database() as db:
            aid=scripts.write_track(db,p.split("/")[-1],16000,(np.ones(160000)*.05 for _ in range(15)))
        data=c.get(p+"/assets/"+aid).content
        self.assertEqual(len(data),4800044)
        r=c.get(p+"/assets/"+aid,headers={"Range":"bytes=1048575-1048585"})
        self.assertEqual(r.status_code,206)
        self.assertEqual(r.content,data[1048575:1048586])
        self.assertEqual(c.get(p+"/assets/"+aid,headers={"Range":"bytes=4800044-"}).status_code,416)
        def take(*args,**kwargs):
            raw=(.1*np.sin(np.arange(16000)*(.08+.002*synth.call_count))).astype("<f4")
            return self.w.encode(16000,raw),dict(rate=16000,model_sha256="fixture"),raw.tobytes()
        synth.side_effect=take
        sid=c.post(p+"/scripts",json=dict(text="第一句。第二句。第三句。",pack="mock",count=2)).json()["id"]
        path=p+"/scripts/"+sid
        job=c.get(path).json()
        middle=job["lines"][1]
        other=next(o["id"] for o in middle["options"] if o["id"]!=middle["selected"])
        r=c.post(path,json=dict(action="pick",line=1,candidate=other,revision=job["revision"]))
        self.assertEqual(r.status_code,200,r.text)
        new=c.get(path).json()
        self.assertEqual(new["history"][0]["revision"],job["edition"])
        self.assertEqual(new["lines"][1]["selected"],other)
        self.assertNotEqual(new["edition"],job["edition"])
        self.assertEqual(synth.call_count,6)

    def test_pipeline_fallbacks(self):
        from novel_tts.production import scripts,workflow
        c,p,synth,asr,audio=self.pipeline_fixture()
        scripts.resolve.return_value[0]["recipe"]["gain"]=1
        with patch.object(workflow,"process",side_effect=ValueError("warmth")):
            body=dict(pack="mock",text="测试这一句。"*35,count=1,plan=dict(auto_cut=True))
            path=p+"/scripts/"+c.post(p+"/scripts",json=body).json()["id"]
        job=c.get(path).json()
        self.assertEqual(job["summary"]["state"],"complete")
        self.assertTrue(job["cut"])
        self.assertIsNone(job["error"])
        data=c.get(p+"/assets/"+job["cut"]).content
        with __import__("wave").open(io.BytesIO(data),"rb") as wav:
            self.assertEqual(wav.getnframes(),35*16000+34*5120)
            for i in range(35):
                if i:
                    self.assertEqual(wav.readframes(5120),bytes(10240))
                self.assertEqual(wav.readframes(16000),audio[44:])
        self.assertEqual(c.post(path+"/cut",json=dict(revision=job["revision"])).json()["asset"],job["cut"])
        self.assertEqual(synth.call_count,35)
        option=job["lines"][0]["options"][0]
        self.assertIn("回退",option["warning"])
        self.assertEqual(c.get(path+"/audio/"+option["id"]).content,audio)

    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.dict(os.environ, EBOOK_DATA_DIR=str(root), EBOOK_TTS_DATA_DIR=str(root/"tts"),
                                     NOVEL_TTS_DATA_DIR=str(root/"tts"), NOVEL_TTS_PRODUCTION="1"))
        from novel_tts.api import production
        self.api = production
        self.w = production.workflow
        app = FastAPI()
        app.middleware("http")(production.guard)
        app.include_router(production.router)
        self.client = TestClient(app, base_url="http://localhost", client=("127.0.0.1", 50322),
                                 headers={"X-Production-Session": "a"*64, "X-Audio-Authorized": "yes"})
        self.base = production.PROJECTS
        self.p = self.base + "/" + self.client.post(self.base, json={"name":"试音"}).json()["id"]
        self.data = self.w.encode(16000, .1*np.sin(np.arange(16000)*.12))
        self.ids = [self.client.post(self.p+"/assets", content=self.data).json()["id"] for _ in range(3)]
        self.job = dict(request_id="first", inputs=self.ids, revision=0, scope="single", node="warmth")

    def delete_confirmed(self, aid):
        url = self.p+"/assets/"+aid
        body = dict(revision=self.client.get(self.p).json()["revision"])
        plan = self.client.post(url+"/delete-plan",json=body).json()
        response = self.client.post(url+"/delete",json=dict(body,token=plan["token"]))
        self.assertEqual(response.status_code,200,response.text)
        return response.json()["deleted"]

    def test_delete_rollback_and_adoption(self):
        import sqlite3
        from novel_tts.production import store
        c, p = self.client, self.p
        rid = c.post(p+"/runs",json=dict(self.job,inputs=self.ids[:1])).json()["run_id"]
        self.assertEqual(c.post(p+"/revisions",json=dict(run=rid,revision=0,action="adopt_result")).status_code,200)
        before = c.get(p).json()
        with store.database() as db:
            db.execute("""CREATE TRIGGER fail_delete BEFORE DELETE ON assets
                        BEGIN SELECT RAISE(ABORT,'simulated'); END""")
        with self.assertRaisesRegex(sqlite3.IntegrityError, "simulated"):
            self.delete_confirmed(self.ids[0])
        self.assertEqual(before,c.get(p).json())
        with store.database() as db:
            db.execute("DROP TRIGGER fail_delete")
        self.assertEqual(len(self.delete_confirmed(self.ids[0])),2)
        after = c.get(p).json()
        self.assertIsNone(after["adopted"])
        self.assertEqual(after["history"],[])
        self.assertEqual(after["runs"],[])

    def test_delete_batch_preserves_siblings(self):
        c = self.client
        rid = c.post(self.p+"/runs", json=self.job).json()["run_id"]
        run = c.get(self.p+"/runs/"+rid).json()
        first, other = run["results"][:2]
        url = self.p+"/assets/"+first["source"]
        body = {"revision": 0}
        self.assertEqual(c.post(url+"/delete-plan", json=body,
                                headers={"X-Production-Session":"b"*64}).status_code, 404)
        plan = c.post(url+"/delete-plan", json=body).json()
        self.assertEqual((plan["assets"], plan["batches"]), (2, 1))
        self.assertEqual(c.post(url+"/delete", json=dict(body,token="x"*64)).status_code, 409)
        self.assertEqual(c.get(url).status_code, 200)
        body["token"] = plan["token"]
        self.assertEqual(c.post(url+"/delete", json=body).status_code, 200)
        self.assertEqual(c.post(url+"/delete", json=body).status_code, 409)
        self.assertEqual(c.get(url).status_code, 404)
        self.assertEqual(c.get(self.p+"/assets/"+first["output"]).status_code,404)
        self.assertEqual(c.get(self.p+"/assets/"+other["output"]).status_code,200)
        remaining = c.get(self.p+"/runs/"+rid).json()
        self.assertEqual(remaining["snapshot"]["inputs"], self.ids[1:])
        self.assertEqual(remaining["results"], run["results"][1:])

    def test_delete_derived_blind_and_race(self):
        from novel_tts.production import store
        pid = self.p.split("/")[-1]
        ids = blind_fixture(pid)
        url = self.p+"/assets/"+ids[0]
        def preview():
            return self.client.post(url+"/delete-plan",json={"revision":0})
        token = preview().json()["token"]
        with store.database() as db:
            src = store.asset(db,pid,ids[0])["parent"]
            run = store.derived(db,pid,ids[0],"clone")[0]
            db.execute("INSERT INTO clone_pcm VALUES(?,?,?)",(ids[0],b"test","test"))
            db.execute("INSERT INTO rounds VALUES('rnd',?,'t0')",(pid,))
            for i,key in enumerate(ids):
                db.execute("INSERT INTO ballots VALUES('rnd',?,?,?,?,0,0,5,5)",(i,"t"+str(i),key,b"preview"))
        def delete(key):
            return self.client.post(url+"/delete",json={"revision":0,"token":key})
        self.assertEqual(delete(token).status_code,409)
        plan = preview().json()
        self.assertEqual(plan["rounds"],1)
        with store.database() as db:
            db.execute("UPDATE runs SET status='running' WHERE id=?",(run,))
        self.assertEqual(delete(plan["token"]).status_code,409)
        with store.database() as db:
            db.execute("UPDATE runs SET status='succeeded' WHERE id=?",(run,))
        self.assertEqual(delete(plan["token"]).status_code,200)
        with store.database() as db:
            for table in ("ballots","rounds","clone_pcm"):
                self.assertEqual(db.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0],0)
            self.assertIsNotNone(store.asset(db,pid,src))
            self.assertIsNotNone(store.asset(db,pid,ids[1]))
            self.assertIsNone(db.execute("SELECT 1 FROM runs WHERE id=?",(run,)).fetchone())

    def test_speaker_probe(self):
        from novel_tts.production import speaker
        root = Path(os.environ["EBOOK_DATA_DIR"])
        with patch.dict(os.environ, ERES2NETV2_SOURCE_DIR=str(root), ERES2NETV2_MODEL_DIR=str(root)):
            self.assertFalse(speaker.probe()["weights"])
            (root/"pretrained_eres2netv2w24s4ep4.ckpt").touch()
            self.assertFalse(speaker.probe()["weights"])
            (root/speaker.WEIGHTS).touch()
            info = speaker.probe()
            self.assertTrue(info["weights"])
            self.assertFalse(info["verified"] or info["inference"])

    def test_blind_votes(self):
        from novel_tts.production import blind
        samples = [("a", b"quiet"), ("b", b"loud")]
        copies = blind.anonymize(samples)
        self.assertCountEqual([(item[1],item[2]) for item in copies],samples)
        self.assertTrue(all(item[3:] == (None,None) for item in copies))
        c=self.client
        url=self.p+"/rounds"
        ids=blind_fixture(self.p.split("/")[-1])
        reply=c.post(url,json=dict(revision=0,candidates=ids))
        self.assertEqual(reply.status_code,200,reply.text)
        for aid in ids:
            self.assertNotIn(aid,reply.text)
        current=reply.json()
        self.assertEqual(len(current["items"]),4)
        path=url+"/"+current["id"]
        self.assertEqual(c.get(path).json(),current)
        token=current["items"][0]["token"]
        audio=path+"/audio/"+token
        self.assertEqual(c.get(audio,headers={"X-Production-Session":"b"*64}).status_code,404)
        self.assertEqual(c.get(audio).content[:4],b"RIFF")
        vote=path+"/votes/"+token
        self.assertEqual(c.put(vote,json=dict(field="similarity",value=6)).status_code,422)
        c.put(vote,json=dict(field="similarity",value=4))
        c.put(vote,json=dict(field="naturalness",value=5))
        c.put(vote,json=dict(field="similarity",value=3))
        first=c.get(path).json()["items"][0]
        self.assertEqual(first,dict(token=token,similarity=3,naturalness=5))
        final=c.post(path+"/choose",json=dict(token=token)).json()
        self.assertEqual(final["chosen"],token)
        self.assertEqual(set(x["asset"] for x in final["items"]),set(ids))
        self.assertIsNone(final["items"][1]["similarity"])
        self.assertEqual(c.put(vote,json=dict(field="similarity",value=2)).status_code,409)
        self.assertEqual(c.post(path+"/choose",json=dict(token=token)).status_code,409)

    def test_speaker_features(self):
        from novel_tts.production import speaker
        if speaker.probe()["missing"]:
            self.skipTest("Missing optional speaker dependencies")
        features = speaker.features(.1*np.sin(np.arange(48000)*.12),48000)
        self.assertEqual(tuple(features.shape), (98,80))
        self.assertLess(float(features.mean(0).abs().max()), 1e-5)
        with self.assertRaises(ValueError):
            speaker.features(np.zeros(16000),16000)

    def test_reference_window_and_clip(self):
        from novel_tts.services import sense_check
        rate = 16000
        spoken = .1*np.sin(np.arange(7*rate)*.17)
        x = np.tile(np.r_[spoken, np.zeros(rate)],3)
        original = self.w.encode(rate,x)
        aid = self.client.post(self.p+"/assets",content=original).json()["id"]
        path = self.p+"/assets/"+aid
        windows = self.client.get(path+"/windows").json()["windows"]
        self.assertTrue(windows)
        self.assertTrue(all(2.5 <= w["end"]-w["start"] <= 15 for w in windows))
        config = {"reference":{"start":1.25,"end":6.25}}
        self.client.put(self.p+"/workflow",json=dict(revision=0,config=config))
        job = dict(self.job,node="reference",inputs=[aid],revision=1)
        with patch.object(sense_check,"unavailable",return_value=""), patch.object(
                sense_check,"recognize",return_value="只读此片段") as recognize:
            self.assertEqual(self.client.post(self.p+"/plan",json=job).json()["estimated_bytes"],160044)
            recognize.assert_not_called()
            rid = self.client.post(self.p+"/runs",json=job).json()["run_id"]
            self.assertEqual(len(recognize.call_args.args[0]),80000)
        item = self.client.get(self.p+"/runs/"+rid).json()["results"][0]
        self.assertEqual(item["metrics"]["heard"],"只读此片段")
        self.assertEqual(self.client.get(path).content,original)
        output = self.client.get(self.p+"/assets/"+item["output"]).content
        self.assertEqual(output,self.w.encode(rate,x[20000:100000]))
        self.assertEqual(self.client.post(self.p+"/revisions",json=dict(
            action="adopt_result",run=rid,revision=1)).status_code,409)

    def test_reference_boundaries(self):
        from novel_tts.production.capture import bounds, suggest
        for start,end in [(0,2.49),(0,15.01),(3,2),(19,22)]:
            with self.assertRaises(ValueError):
                bounds(16000,320000,dict(start=start,end=end))
        self.assertEqual(suggest(np.zeros(16000*5),16000)["windows"],[])
        self.assertEqual(suggest(np.ones(40),16000)["windows"],[])

    def test_upgrade_preserves_old_rows(self):
        import sqlite3
        from novel_tts.production import store
        folder=Path(os.environ["EBOOK_DATA_DIR"])/"migration"
        self.enterContext(patch.dict(os.environ,NOVEL_TTS_DATA_DIR=str(folder)))
        root=folder/"production"
        root.mkdir(parents=True)
        db=sqlite3.connect(root/"studio.sqlite3")
        with db:
            db.execute("CREATE TABLE assets(id PRIMARY KEY,project,parent,digest,rate,samples,wav BLOB)")
            db.execute("INSERT INTO assets VALUES('a','p',NULL,'x',16000,16000,?)",(self.data,))
            db.execute("pragma user_version=1")
        db.close()
        with store.database() as db:
            self.assertEqual(db.execute("pragma user_version").fetchone()[0],2)
            self.assertEqual(db.execute("SELECT wav FROM assets").fetchone()[0],self.data)
            self.assertEqual(db.execute("SELECT count(*) FROM reviews").fetchone()[0],0)

    def test_production_shutdown_guard(self):
        from novel_tts.services import library, batch_shutdown
        from novel_tts.engines import lifecycle
        from novel_tts.production.casting import admission
        plan=batch_shutdown.ShutdownPlan(clock=lambda:123,runner=lambda:self.fail("shutdown requested"))
        with patch.object(library,"_GEN_LOCK",threading.Lock()),patch.object(batch_shutdown,"plan",plan),patch.object(
                plan,"new_work",side_effect=AssertionError("must not modify shutdown")):
            for state in ("countdown","armed","requested","failed"):
                plan._state=state
                with self.assertRaisesRegex(RuntimeError,"shutdown_pending"),admission(lambda:False):
                    self.fail("unsafe admission")
                self.assertEqual(plan._state,state)
                self.assertFalse(library.generation_slot_reserved())
            plan._state="idle"
            with self.assertRaisesRegex(ValueError,"fake"),admission(lambda:False):
                self.assertTrue(library.generation_slot_reserved())
                raise ValueError("fake")
            self.assertFalse(library.generation_slot_reserved())
            self.assertEqual(lifecycle.info()["active_scopes"],0)
            with library._GEN_LOCK, self.assertRaises(BlockingIOError),lifecycle.task(production=True):
                self.fail("busy")
            plan.service_exit()
            with self.assertRaisesRegex(RuntimeError,"shutdown_pending"),admission(lambda:False):
                self.fail("closing")

    def test_shutdown_while_production_waits(self):
        from novel_tts.services import library,batch_shutdown
        from novel_tts.production.casting import admission
        plan=batch_shutdown.ShutdownPlan(clock=lambda:100,runner=lambda:self.fail("shutdown requested"))
        with patch.object(library,"_GEN_LOCK",threading.Lock()),patch.object(batch_shutdown,"plan",plan):
            busy=threading.Event()
            errors=[]
            def task():
                try:
                    with admission(lambda:False):
                        errors.append("admitted")
                except RuntimeError as error:
                    errors.append(str(error))
            release=threading.Event()
            def wait(_):
                busy.set()
                release.wait(3)
            with patch("novel_tts.production.casting.time.sleep",side_effect=wait):
                with library._GEN_LOCK:
                    worker=threading.Thread(target=task)
                    worker.start()
                    self.assertTrue(busy.wait(2))
                    plan._state="countdown"
                release.set()
                worker.join(4)
            self.assertEqual(errors,["shutdown_pending"])
            self.assertEqual(plan._state,"countdown")
            self.assertFalse(library.generation_slot_reserved())

    def test_clone_no_custom_fallback(self):
        from novel_tts.production import casting
        folder=Path(os.environ["EBOOK_DATA_DIR"])/"fake_base"
        folder.mkdir()
        (folder/"config.json").write_text('{"tts_model_type":"custom_voice"}')
        with patch.object(casting.engine,"base_model_dir",return_value=folder),patch.object(
                casting.engine,"_package_ready",return_value=True),self.assertRaisesRegex(ValueError,"Base"):
            casting.identity()

    def test_echo_dereverb_reference_clone(self):
        from novel_tts.production import casting,store
        from novel_tts.services import sense_check
        from novel_tts.engines import qwen3tts
        p,c=self.p,self.client
        self.enterContext(patch.object(sense_check,"unavailable",return_value=""))
        self.enterContext(patch.object(sense_check,"recognize",return_value="录音原文"))
        x=np.r_[np.random.default_rng(3).normal(0,.05,16000*3),np.zeros(16000)]
        original=self.w.encode(16000,x)
        source=c.post(p+"/assets",content=original).json()["id"]
        def submit(node,aid,key):
            rev=c.get(p).json()["revision"]
            body=dict(self.job,node=node,revision=rev,inputs=[aid],request_id=key)
            reply=c.post(p+"/runs",json=body)
            self.assertEqual(reply.status_code,202,reply.text)
            run=c.get(p+"/runs/"+reply.json()["run_id"]).json()
            self.assertEqual(run["status"],"succeeded",run)
            return run["id"],run["results"][0]
        def review(rid,action,status=200):
            rev=c.get(p).json()["revision"]
            body=dict(run=rid,revision=rev,action=action,transcript="录音原文")
            reply=c.post(p+"/revisions",json=body)
            self.assertEqual(reply.status_code,status,reply.text)
        cfg=dict(reference=dict(start=0,end=3),clone=dict(text="没录过的短稿"))
        self.assertEqual(c.put(p+"/workflow",json=dict(revision=0,config=cfg)).status_code,200)
        echo,report=submit("echo",source,"echo")
        self.assertTrue(report["metrics"]["valid"])
        ref,_=submit("reference",source,"original")
        review(ref,"set_reference",409)
        review(echo,"mark_echo")
        review(echo,"approve_echo",409)
        review(ref,"set_reference",409)
        wet,clean=submit("dereverb",source,"wet")
        review(wet,"approve_echo")
        self.assertEqual(c.get(p+"/assets/"+source).content,original)
        self.assertEqual(c.get(p+"/assets/"+clean["output"]+"/windows").status_code,200)
        ref,clip=submit("reference",clean["output"],"clip")
        review(ref,"set_reference")
        self.assertEqual(c.get(p).json()["references"][ref]["output"],clip["output"])
        import torch
        from unittest.mock import Mock
        create=Mock(side_effect=lambda **kw:[SimpleNamespace(ref_text=kw["ref_text"],icl_mode=True,
            x_vector_only_mode=False,ref_code=torch.tensor([[2,3]]),ref_spk_embedding=torch.ones(4))])
        fake=SimpleNamespace(device="cpu",model=SimpleNamespace(tts_model_type="base",tts_model_size="0b6"),
            create_voice_clone_prompt=create,
            generate_voice_clone=lambda **kw: ([np.array([.2,-.3]*8000,dtype=np.float32)],16000))
        with patch.object(casting,"identity",return_value={"size":"0b6"}),patch.object(
                casting,"digest",return_value="test"),patch.object(qwen3tts.Qwen3TTSEngine,"_load",return_value=fake) as load,patch.object(
                qwen3tts,"_apply_seed",return_value=True),patch.object(qwen3tts,"_ensure_vram_headroom"):
            _,clone=submit("clone",clip["output"],"clone")
            load.assert_called_once_with("base")
            self.assertFalse(clone["metrics"]["prompt"]["reused"])
            _,again=submit("clone",clip["output"],"clone2")
            self.assertTrue(again["metrics"]["prompt"]["reused"])
            create.assert_called_once()
            self.assertEqual(clone["metrics"]["sampling"]["seed"],42)
            with store.database() as db:
                raw=db.execute("SELECT pcm FROM clone_pcm WHERE asset=?",(clone["output"],)).fetchone()[0]
                self.assertAlmostEqual(float(np.frombuffer(raw,dtype="<f4").max()),.2)
        review(wet,"mark_echo")
        self.assertNotIn(ref,c.get(p).json()["references"])
        deleted = self.delete_confirmed(source)
        self.assertIn(clone["output"], deleted)
        self.assertEqual(c.get(p).json()["reviews"],[])
        self.assertEqual(c.get(p).json()["runs"],[])
        with store.database() as db:
            self.assertIsNone(db.execute("SELECT 1 FROM clone_pcm").fetchone())
            self.assertIsNone(db.execute("SELECT 1 FROM clone_prompts").fetchone())

    def speaker_asset(self, frequency):
        data = self.w.encode(16000, .1*np.sin(np.arange(16000)*frequency))
        return self.client.post(self.p+"/assets",content=data).json()["id"]

    def test_speaker_preflight(self):
        from novel_tts.production import speaker
        candidate = self.speaker_asset(.25)
        job = dict(self.job, node="speaker", inputs=[candidate])
        plan = self.p+"/plan"
        with patch.object(speaker,"encoder") as load:
            for refs in ([], [candidate], self.ids[:2], [self.speaker_asset(0)]):
                self.assertEqual(self.client.post(plan,json=dict(job,references=refs)).status_code,422)
            with patch.object(speaker, "probe", return_value={"errors":["权重摘要不匹配"]}):
                r = self.client.post(plan,json=dict(job,references=self.ids[:1]))
                self.assertEqual(r.status_code,422)
                self.assertIn("摘要",r.json()["detail"])
            load.assert_not_called()
        rid = self.client.post(self.p+"/runs",json=self.job).json()["run_id"]
        out = self.client.get(self.p+"/runs/"+rid).json()["results"][0]["output"]
        self.assertEqual(self.client.post(plan,json=dict(job,inputs=[out],references=self.ids[:1])).status_code,422)

    def test_speaker_scores(self):
        from contextlib import nullcontext
        from novel_tts.production import speaker
        job = dict(self.job,node="speaker",references=[self.ids[0],self.speaker_asset(.27)],
                   inputs=[self.speaker_asset(.28),self.speaker_asset(.29)])
        vectors = iter(np.eye(192)[[0,1,0,2]])
        with patch.object(speaker,"probe",return_value={"errors":[]}), patch.object(
                speaker,"encoder",return_value=nullcontext(lambda *_: next(vectors))) as load:
            self.assertEqual(self.client.post(self.p+"/plan",json=job).json()["inference"],4)
            load.assert_not_called()
            rid = self.client.post(self.p+"/runs",json=job).json()["run_id"]
            self.assertEqual(self.client.post(self.p+"/runs",json=job).json()["run_id"],rid)
            load.assert_called_once()
        run = self.client.get(self.p+"/runs/"+rid).json()
        self.assertEqual(run["snapshot"]["speaker"]["sha256"],speaker.SHA256)
        self.assertEqual([r["metrics"]["cosine"] for r in run["results"]],[.707107,0])
        self.assertEqual(self.client.post(self.p+"/revisions",json=dict(
            action="adopt_result",run=rid,revision=0)).status_code,409)

    @unittest.skipUnless(os.getenv("PRODUCTION_TEST_SPEAKER")=="1","real speaker model opt-in")
    def test_speaker_real(self):
        from novel_tts.production import speaker
        self.assertFalse(speaker.probe()["errors"])
        body = dict(self.job,node="speaker",references=self.ids[:1],inputs=[self.speaker_asset(.33)])
        rid = self.client.post(self.p+"/runs",json=body).json()["run_id"]
        r = self.client.get(self.p+"/runs/"+rid).json()
        self.assertEqual(r["status"],"succeeded")
        metrics = r["results"][0]["metrics"]
        self.assertEqual(metrics["dimension"],192)
        self.assertTrue(-1 <= metrics["cosine"] <= 1)

    def test_readings(self):
        from novel_tts.production.evaluate import compare
        for forms in ("零一二三四五六七八九","〇幺两三四五六七八九","零壹贰叁肆伍陆柒捌玖"):
            for i, char in enumerate(forms):
                self.assertEqual(compare(f"{i}个",char+"个")["verdict"],"读法一致")
                self.assertTrue(compare(f"{(i+1)%10}个",char+"个")["differences"])
        for target, right, wrong in [
            ("10","一十","一百"), ("18","壹拾捌","八十"),
            ("110","幺幺零","幺零幺"), ("12","一二","二一"),
            ("200","两百","二十"), ("2.05","两点〇五","两点五"),
            ("25%","百分之贰拾伍","百分之五十二"),
            ("2026年","二千零二十六年","二零二五年"),
            ("按住它 2 秒","按住它两秒","按住它十二秒"),
            ("两行","2 行","三行"), ("2","兩","12"),
            ("3 个","三个","三"), ("12","十二","二十"), ("2.5 公里","二点五公里","二五公里"),
            ("101","一百零一","一百一"), ("15%","百分之十五","十五百分之"),
            ("2026 年","二零二六年","二六年"), ("订单号 0015","订单号零零一五","订单号十五"),
            ("USB App 他","usb app 她","usb app 你")]:
            self.assertEqual(compare(target,right)["verdict"],"读法一致")
            self.assertTrue(compare(target,wrong)["differences"])
        self.assertEqual(compare("稿件","")["verdict"],"无结果")
        self.assertEqual([d["text"] for d in compare("等2秒再走","等两秒再跑")["differences"]],["走"])
        self.assertTrue(compare("12秒","两秒")["differences"])
        self.assertEqual(compare("大陆有3支队伍","大陆有三支队伍")["reading"],"大陆有三支队伍")
        self.assertEqual(compare("15%","百分之五十")["differences"][0]["source"],[0,3])

    def test_transcribe(self):
        from novel_tts.production.evaluate import transcribe
        from novel_tts.services import sense_check
        with patch.object(sense_check, "recognize") as silent:
            self.assertIsNone(transcribe(np.zeros(16000), 16000, "")["heard"])
            silent.assert_not_called()
        cfg = dict(transcribe=dict(expected="15%"))
        self.client.put(self.p+"/workflow",json=dict(revision=0,config=cfg))
        body = dict(self.job,node="transcribe",inputs=self.ids[:1],revision=1)
        with patch.object(sense_check,"unavailable",return_value="missing"):
            self.assertEqual(self.client.post(self.p+"/plan",json=body).status_code,422)
        with patch.object(sense_check,"unavailable",return_value=""), patch.object(
                sense_check,"recognize",return_value="百分之十五") as mock:
            self.assertEqual(self.client.post(self.p+"/plan",json=body).json()["inference"],1)
            mock.assert_not_called()
            self.client.post(self.p+"/runs",json=body)
            mock.assert_called_once()
        result = self.client.get(self.p).json()["runs"][0]["results"][0]
        self.assertEqual(result["metrics"]["verdict"],"读法一致")

    def test_correction_keeps_original(self):
        from novel_tts.services import sense_check
        target = self.client.get(self.p+"/prompt-set").json()["items"]["A2"]
        body = dict(self.job,node="transcribe",slot="A2",inputs=self.ids[:1])
        with patch.object(sense_check,"unavailable",return_value=""), patch.object(
                sense_check,"recognize",return_value="不同"):
            rid = self.client.post(self.p+"/runs",json=body).json()["run_id"]
        url = self.p+"/revisions"
        confirm = dict(run=rid,revision=0,action="confirm_take")
        self.assertEqual(self.client.post(url,json=confirm).status_code,409)
        correction = dict(confirm,action="correct_transcript",transcript=target)
        self.assertEqual(self.client.post(url,json=correction).status_code,422)
        self.assertEqual(self.client.post(url,json=dict(correction,reason="回听核实")).status_code,200)
        self.assertEqual(self.client.post(url,json=dict(confirm,revision=1)).status_code,200)
        run = self.client.get(self.p+"/runs/"+rid).json()
        self.assertEqual(run["results"][0]["metrics"]["heard"],"不同")
        self.assertEqual(run["corrections"][0]["transcript"],target)
        self.delete_confirmed(self.ids[0])
        self.assertEqual(self.client.get(self.p).json()["confirmed"],{})
        with self.api.store.database() as db:
            for table in ("corrections","takes"):
                self.assertIsNone(db.execute(f"SELECT 1 FROM {table} WHERE run=?",(rid,)).fetchone())

    def test_accept_take_differences(self):
        from novel_tts.services import sense_check
        body = dict(self.job,node="transcribe",slot="A2",inputs=self.ids[:1])
        with patch.object(sense_check,"unavailable",return_value=""), patch.object(
                sense_check,"recognize",return_value="不同"):
            rid = self.client.post(self.p+"/runs",json=body).json()["run_id"]
        confirm = dict(run=rid,revision=0,action="accept_take_differences")
        self.assertEqual(self.client.post(self.p+"/revisions",json=confirm).status_code,200)
        self.assertEqual(self.client.get(self.p).json()["confirmed"],{"A2":rid})
        run = self.client.get(self.p+"/runs/"+rid).json()
        self.assertFalse(run["corrections"])
        self.assertTrue(run["results"][0]["metrics"]["differences"])

    def test_custom_prompt(self):
        from novel_tts.services import sense_check
        url = self.p+"/prompt-set"
        original = self.client.get(url).json()["items"]["B1"]
        edit = dict(slot="B1",revision=0,text="你今天去哪儿了？",hint="像给朋友打电话")
        self.assertEqual(self.client.put(url,json=dict(edit,text="  ")).status_code,422)
        self.assertEqual(self.client.put(url,json=edit).status_code,200)
        self.assertEqual(self.client.put(url,json=edit).status_code,409)
        saved = self.client.get(url).json()
        self.assertEqual(saved["hints"]["B1"],edit["hint"])
        other = self.client.post(self.base,json={"name":"第二个项目"}).json()["id"]
        self.assertEqual(self.client.get(self.base+"/"+other+"/prompt-set").json()["items"]["B1"],original)
        with patch.object(sense_check,"unavailable",return_value=""), patch.object(
                sense_check,"recognize",return_value=edit["text"]):
            job = dict(self.job,slot="B1",node="transcribe",revision=1,inputs=self.ids[:1])
            rid = self.client.post(self.p+"/runs",json=job).json()["run_id"]
            self.assertEqual(self.client.put(url,json=dict(edit,revision=1,text=original)).status_code,200)
            self.assertEqual(self.client.get(url).json()["items"]["B1"],original)
            old = self.client.get(self.p+"/runs/"+rid).json()["results"][0]["metrics"]
            self.assertEqual(old["expected"],edit["text"])
            self.assertEqual(old["verdict"],"读法一致")
            self.assertEqual(self.client.put(url,json=dict(edit,revision=2,slot="D1",text="聊聊周末")).status_code,200)
            job.update(slot="D1",revision=3,inputs=self.ids[1:2],request_id="free")
            rid = self.client.post(self.p+"/runs",json=job).json()["run_id"]
            free = self.client.get(self.p+"/runs/"+rid).json()
            self.assertEqual(free["snapshot"]["prompt"],"聊聊周末")
            self.assertEqual(free["results"][0]["metrics"]["expected"],"")

    def test_prompt_retake(self):
        from novel_tts.services import sense_check
        items = self.client.get(self.p+"/prompt-set").json()["items"]
        self.assertEqual(len(items), 12)
        with patch.object(sense_check,"unavailable",return_value=""), patch.object(
                sense_check,"recognize",side_effect=[items["A1"],items["D1"],items["A1"]]):
            for i, slot in enumerate(["A1","D1","A1"]):
                data = dict(self.job,slot=slot,node="transcribe",request_id=str(i),revision=i,inputs=[self.ids[i]])
                rid = self.client.post(self.p+"/runs",json=data).json()["run_id"]
                response = self.client.post(self.p+"/revisions",json=dict(revision=i,action="confirm_take",run=rid))
                self.assertEqual(response.status_code,200)
        state = self.client.get(self.p).json()
        self.assertEqual(state["confirmed"],dict(A1=rid,D1=state["runs"][1]["id"]))
        self.assertEqual(len(state["runs"]),3)

    def test_environment(self):
        for db, expected in [(-55,"安静"),(-45,"有点吵"),(-35,"太吵")]:
            x = np.random.default_rng(10).normal(size=240000) * 10**(db/20)
            data = self.w.encode(48000, x)
            _, m = self.w.process(data, ["environment"], self.w.validate({}))
            self.assertTrue(m["verdict"].startswith(expected))
            self.assertEqual(len(m["frames"]), 250)
        x[:960] = 0
        self.assertIn("重测", self.w.environment(x,48000,self.w.validate({})["environment"])["verdict"])
        self.assertEqual(self.client.post(self.p+"/plan",json=dict(self.job,node="environment")).status_code,422)

    def test_effect_signature(self):
        for rate in (16000, 24000, 96000):
            t = np.arange(rate)/rate
            x = .1*np.sin(2*np.pi*450*t)+.1*np.sin(2*np.pi*6000*t)
            def render(preset, source=x, **settings):
                cfg = self.w.validate({"effects":dict(preset=preset, **settings)})
                return self.w.effects(source, rate, cfg["effects"])
            for name in ("水下说话", "老式录音机"):
                y = render(name)
                spectrum = abs(np.fft.rfft(y))
                # Modulation spreads both tones across adjacent FFT bins.
                self.assertLess(np.linalg.norm(spectrum[5900:6100]),
                                .15*np.linalg.norm(spectrum[350:550]))
                self.assertLess(spectrum[6000], .1*abs(np.fft.rfft(x)[6000]))
                self.assertTrue(np.array_equal(render(name, wet=0), x))
            impulse = np.zeros(rate)
            impulse[0] = 1
            for tail in (.5, 2.8):
                y = render("空谷回响", impulse, tail=tail)
                self.assertEqual(len(y), rate+round(rate*tail)-1)
                peaks = [max(abs(y[i:i+rate//100])) for i in
                         (round(rate*d*min(1,tail/1.85)) for d in (.235,.421,.692))]
                self.assertTrue(peaks[0]>peaks[1]>peaks[2]>0)

    def test_effects(self):
        for preset in self.w.NODES["effects"][1]["preset"][2]:
            config = self.w.validate({"effects":{"preset":preset}})
            a, metrics = self.w.process(self.data, ["effects"], config)
            self.assertEqual(a, self.w.process(self.data, ["effects"], config)[0])
            self.assertNotEqual(a,self.data)
            self.assertEqual(metrics["tail_samples"] > 0, preset=="空谷回响")

    def test_access(self):
        c = self.client
        self.assertIn("nodes", c.get(self.api.PREFIX+"/capabilities").json())
        self.assertEqual(c.get(self.p,headers={"X-Production-Session":"b"*64}).status_code,404)
        for headers in ({"Origin":"null"},{"Origin":"http://localhost:9876"},{"Host":"example.com"},
                        {"Sec-Fetch-Site":"cross-site"},{"X-Production-Proxy":"forged"}):
            self.assertEqual(c.get(self.p, headers=headers).status_code,403)
        remote = TestClient(c.app,base_url="http://localhost",client=("192.168.1.4", 51879))
        self.assertEqual(remote.get("/tts/production").status_code,403)
        url = self.p+"/assets/"+self.ids[0]
        self.assertEqual(c.get(url,headers={"Range":"bytes=0-3"}).content,b"RIFF")
        self.assertEqual(c.get(url).headers["cache-control"],"no-store")
        self.assertEqual(c.post(self.p+"/assets",content=b"bad").status_code,422)
        self.assertEqual(c.post(self.p+"/plan",content=b"0"*70000).status_code,413)
        with patch.dict(os.environ,EBOOK_LOCAL_REVISION_TOKEN="local"):
            self.assertEqual(c.get(self.p,headers={"X-Forwarded-Host":"localhost:56217",
                "Origin":"http://localhost:56217","X-Production-Proxy":"local"}).status_code,200)

    @unittest.skipUnless(os.getenv("PRODUCTION_TEST_GATEWAY")=="1","integration deferred")
    def test_gateway(self):
        from reader_app import tts_proxy
        errors = []
        h = SimpleNamespace(path=self.p, headers={"Host":"localhost"}, client_address=("10.0.0.2",),
                            _send_api_error=lambda code,msg: errors.append(code))
        tts_proxy.proxy_tts_request(h)
        h.client_address=("127.0.0.1",)
        h.headers["Origin"]="null"
        tts_proxy.proxy_tts_request(h)
        self.assertEqual(errors,[403,403])
        with self.assertRaises(OverflowError):
            tts_proxy._read_chunked(io.BytesIO(b"2\r\nab\r\n3\r\n"), 4)

    def test_plan_adopt_replay(self):
        c, p = self.client, self.p
        self.assertEqual(c.post(p+"/plan",json=dict(self.job,inputs=[])).status_code,422)
        self.assertEqual(c.post(p+"/plan",json=self.job).json()["steps"],["warmth"])
        r = c.post(p+"/runs",json=self.job)
        self.assertEqual(r.status_code,202)
        rid = r.json()["run_id"]
        run = c.get(p+"/runs/"+rid).json()
        self.assertEqual(run["status"],"succeeded")
        self.assertEqual(len(run["results"]),3)
        self.assertEqual(c.post(p+"/revisions",json=dict(run=rid,revision=0,action="adopt_result")).status_code,200)
        self.assertEqual(c.post(p+"/runs",json=self.job).json(),r.json())
        self.assertEqual(c.post(p+"/runs",json=dict(self.job,node="effects")).status_code,409)
        self.assertEqual(c.put(p+"/workflow",json=dict(revision=0,config={})).status_code,409)
        self.assertEqual(c.get(p).json()["adopted"],rid)
        self.assertEqual(c.get(p+"/assets/"+self.ids[0]).content,self.data)

    def test_chain_and_restore(self):
        c, p = self.client, self.p
        cfg = dict(warmth=dict(enabled=True),effects=dict(enabled=True,preset="老式录音机"))
        c.put(p+"/workflow",json=dict(revision=0,config=cfg))
        def render(rev,scope,node,aid):
            body = dict(request_id=str(rev)+scope+node,inputs=[aid],scope=scope,node=node,revision=rev)
            rid = c.post(p+"/runs",json=body).json()["run_id"]
            item = c.get(p+"/runs/"+rid).json()["results"][0]
            return rid,item["output"]
        first, out = render(1,"all","",self.ids[0])
        _, resumed = render(1,"from","warmth",self.ids[0])
        _, warm = render(1,"single","warmth",self.ids[0])
        _, single = render(1,"single","effects",warm)
        for other in (resumed,single):
            self.assertEqual(c.get(p+"/assets/"+out).content,c.get(p+"/assets/"+other).content)
        c.post(p+"/revisions",json=dict(run=first,revision=1,action="adopt_result"))
        second,_ = render(2,"single","warmth",self.ids[1])
        c.post(p+"/revisions",json=dict(run=second,revision=2,action="adopt_result"))
        self.assertEqual(c.get(p).json()["adopted"],second)
        c.post(p+"/revisions",json=dict(run=first,revision=3,action="restore_edit"))
        self.assertEqual(c.get(p).json()["adopted"],first)

    def test_cross_project_and_room_sound(self):
        p = self.base+"/"+self.client.post(self.base,json={"name":"新项目"}).json()["id"]
        self.assertEqual(self.client.get(p+"/assets/"+self.ids[0]).status_code,404)
        self.assertEqual(self.client.post(p+"/plan",json=self.job).status_code,404)
        data = self.w.encode(48000, np.full(240000, .001))
        room = self.client.post(p+"/assets", content=data, headers={
            "X-Capture-Purpose":"room", "X-Capture-Device":"a"*64}).json()["id"]
        self.assertEqual(self.client.post(p+"/plan",json=dict(self.job,inputs=[room])).status_code,422)

    def test_cancel_resume(self):
        started, release = threading.Event(), threading.Event()
        original = self.w.process
        def slow(*args):
            started.set()
            release.wait(5)
            return original(*args)
        with patch.object(self.w,"process",slow):
            thread = threading.Thread(target=self.client.post,args=(self.p+"/runs",),kwargs={"json":self.job})
            thread.start()
            try:
                self.assertTrue(started.wait(5))
                rid = self.client.get(self.p).json()["runs"][0]["id"]
                url = self.p+"/runs/"+rid
                self.assertEqual(self.client.post(url+"/cancel").json()["status"],"cancelling")
            finally:
                release.set()
                thread.join(10)
        r = self.client.get(url).json()
        self.assertEqual(r["status"],"cancelled")
        self.assertEqual(len(r["results"]),1)
        self.client.post(url+"/resume")
        resumed = self.client.get(url).json()
        self.assertEqual(resumed["status"],"succeeded")
        self.assertEqual(r["results"][0],resumed["results"][0])
        self.assertEqual(len(resumed["results"]),3)

    def test_prompt_storage(self):
        import torch
        from novel_tts.production.clone_prompt import ClonePrompt
        from novel_tts.production import store
        model=SimpleNamespace(device="cpu")
        pid=self.p.split("/")[-1]
        def read(project=pid,wav=b"ref",text="短句",model_hash="v1",hit=False):
            cache=ClonePrompt(project,self.ids[0])
            def create():
                self.assertFalse(hit)
                return [SimpleNamespace(ref_code=torch.arange(12).reshape(3,4),ref_text=text,
                    ref_spk_embedding=torch.arange(5,dtype=torch.bfloat16),icl_mode=True,x_vector_only_mode=False)]
            item,=cache.get(model,wav,text,model_hash,create)
            self.assertEqual(item.ref_text,text)
            self.assertTrue(torch.equal(item.ref_code,torch.arange(12).reshape(3,4)))
            self.assertEqual(item.ref_spk_embedding.dtype,torch.bfloat16)
            self.assertEqual(cache.pending is None,hit)
            with store.database() as db:
                cache.persist(db)
        read()
        read(hit=True)
        with store.database() as db:
            db.execute("UPDATE clone_prompts SET payload=?",(b"corrupt",))
        read()
        read(hit=True)
        read(text="新转写")
        read(model_hash="v2")
        read(wav=b"changed")
        read(project="separate")

    def test_recording_prompt_reuse_across_trials_and_bound_pack(self):
        self.enterContext(patch("novel_tts.production.auditions.matches_script",return_value=True))
        import torch
        from unittest.mock import Mock
        from novel_tts.production import casting, store, evaluate
        from novel_tts.services import sense_check
        c,p=self.client,self.p
        text=c.get(p+"/prompt-set").json()["items"]["A1"]
        wav=self.w.encode(16000,np.r_[.1*np.sin(np.arange(64000)*.12),np.zeros(16000)])
        aid=c.post(p+"/assets",content=wav).json()["id"]
        job=dict(self.job,slot="A1",node="transcribe",request_id="take",inputs=[aid])
        with patch.object(sense_check,"unavailable",return_value=""), patch.object(
                sense_check,"recognize",side_effect=[text,"参考短句"]):
            run=c.post(p+"/runs",json=job).json()["run_id"]
        self.assertEqual(c.post(p+"/revisions",json=dict(revision=0,action="confirm_take",run=run)).status_code,200)
        create=Mock(return_value=[SimpleNamespace(ref_text="参考短句",icl_mode=True,x_vector_only_mode=False,
            ref_code=torch.ones((2,3),dtype=torch.int64),ref_spk_embedding=torch.ones(4))])
        generate=Mock(return_value=([np.sin(np.arange(48000)*.12)*.1],24000))
        def model(kind):
            return SimpleNamespace(device="cpu",model=SimpleNamespace(tts_model_type="base" if kind=="base"
                else "custom_voice",tts_model_size="0b6"),create_voice_clone_prompt=create,
                generate_voice_clone=generate,generate_custom_voice=lambda **kw:([np.ones(24000)*.1],24000))
        self.enterContext(patch.object(casting,"identity",return_value=dict(size="0b6",model="mock")))
        self.enterContext(patch.object(casting,"digest",return_value="model"))
        self.enterContext(patch.object(casting.engine.Qwen3TTSEngine,"_load",side_effect=model))
        self.enterContext(patch.object(casting.engine,"_apply_seed",return_value=True))
        self.enterContext(patch.object(casting.engine,"_ensure_vram_headroom"))
        for reused in (False,True):
            rid=c.post(p+"/trials",json=dict(voices=[aid,"Ryan"],disabled=["speaker"])).json()["id"]
            status=c.get(p+"/trials/"+rid).json()
            self.assertEqual(status["status"],"ready",status)
            path=p+"/rounds/"+rid
            with store.database() as db:
                token=db.execute("""SELECT b.token FROM ballots b JOIN voice_samples s ON b.asset=s.id
                    WHERE b.round_id=? AND s.position=0""",(rid,)).fetchone()[0]
            items=c.post(path+"/choose",json=dict(token=token)).json()["items"]
            self.assertEqual(next(x for x in items if x["token"]==token)["prompt_reused"],reused)
        pack=c.post(path+"/pack",json=dict(name="复用")).json()["id"]
        other=self.base+"/"+c.post(self.base,json={"name":"另一个项目"}).json()["id"]
        self.assertEqual(c.put(other+"/binding",json=dict(pack=pack,previous=None)).status_code,200)
        with patch.object(evaluate,"transcribe",return_value=dict(heard="今天出发",verdict="读法一致")):
            result=c.post(other+"/scripts",json=dict(pack=pack,text="今天出发。",speaker=False))
            self.assertEqual(result.status_code,200,result.text)
        self.assertGreater(generate.call_count,2)
        create.assert_called_once()
        with store.database() as db:
            self.assertEqual(db.execute("SELECT project,source FROM clone_prompts").fetchall()[0][:],(p.split("/")[-1],aid))
            self.assertEqual(db.execute("SELECT COUNT(*) FROM clone_prompts").fetchone()[0],1)

    def test_blind_promotion_history(self):
        self.enterContext(patch("novel_tts.production.auditions.matches_script",return_value=True))
        from novel_tts.production import casting
        c,p=self.client,self.p
        self.enterContext(patch.object(casting,"identity",return_value=dict(model="Custom")))
        self.enterContext(patch.object(casting,"synthesize",return_value=(self.data,{},b"raw")))
        for n in (1,2):
            rid=c.post(p+"/trials",json=dict(voices=["Serena","Ryan"])).json()["id"]
            path=p+"/rounds/"+rid
            items=c.get(path).json()["items"]
            for item in items:
                self.assertFalse(set(item)&{"wins","promotions","name","prompt_bytes"})
                for _ in range(2):
                    self.assertEqual(c.put(path+"/marks/"+item["token"],json=dict(mark="promoted")).status_code,200)
            self.assertTrue(all(i["mark"]=="promoted" for i in c.get(path).json()["items"]))
            self.assertEqual(c.put(path+"/marks/bad",json=dict(mark="promoted")).status_code,404)
            vote=items[0]["token"]
            result=c.post(path+"/choose",json=dict(token=vote)).json()
            self.assertEqual(sum(i["wins"] for i in result["items"]),n)
            self.assertTrue(all(i["promotions"]==n for i in result["items"]))
            c.put(p+"/voices/Serena",json={"name":"改名"})
        c.put(path+"/marks/"+vote,json=dict(mark="rejected"))
        data=c.get(p+"/voices").json()
        self.assertEqual(sum(v["promotions"] for v in data["pool"].values()),3)
        self.assertEqual(sum(v["wins"] for v in data["pool"].values()),2)
        self.assertEqual(sum(v["winner"] for v in data["archive"]),2)

    def test_corpus_and_pack_removal(self):
        self.enterContext(patch("novel_tts.production.auditions.matches_script",return_value=True))
        import sqlite3
        from contextlib import closing
        from novel_tts.production import auditions, casting
        c,p=self.client,self.p
        with closing(sqlite3.connect(Path(os.environ["EBOOK_DATA_DIR"])/"library.sqlite3")) as db:
            db.executescript("""
                CREATE TABLE books(id TEXT PRIMARY KEY,title TEXT);
                CREATE TABLE chapters(id INTEGER PRIMARY KEY,book_id TEXT,title TEXT);
                CREATE TABLE chapter_contents(chapter_id INTEGER PRIMARY KEY,content TEXT);
                INSERT INTO books VALUES('a','小镇'),('b','湖畔');
                INSERT INTO chapters VALUES(1,'a','回家'),(2,'b','湖心');
                INSERT INTO chapter_contents VALUES(1,'早上好。'),(2,'水鸟飞过。');
            """)
        self.assertEqual(len(c.get(p+"/books").json()),2)
        self.enterContext(patch.object(casting,"identity",return_value=dict(model="Custom")))
        self.enterContext(patch.object(casting,"synthesize",return_value=(self.data,{},b"raw")))
        def run(**kw):
            r=c.post(p+"/trials",json=kw)
            self.assertEqual(r.status_code,200,r.text)
            url=p+"/rounds/"+r.json()["id"]
            return url,c.get(url).json()
        voices=["Serena","Ryan"]
        url,first=run(voices=voices,book_id="b",mode="paragraph")
        self.assertEqual(first["script"],"水鸟飞过。")
        self.assertIn("湖畔",first["script_origin"])
        self.assertEqual(c.post(p+"/trials",json=dict(previous=first["id"])).status_code,422)
        self.assertEqual(c.post(p+"/trials",json=dict(voices=voices,book_id="missing")).status_code,422)
        article="海风来了。船靠岸了。\n岸边亮起了灯。"
        _,one=run(voices=voices,article=article,mode="paragraph")
        _,two=run(previous=one["id"])
        self.assertEqual({one["script"],two["script"]},set(article.splitlines()))
        for _ in range(20):
            text=auditions.pick_excerpt("一。二。三。四。五。六。","sentences","",lambda t:False)
            self.assertIn(text,"一。二。三。四。五。六。")
            self.assertTrue(1<=text.count("。")<=5)
        c.post(url+"/choose",json={"token":first["items"][0]["token"]})
        pack=c.post(url+"/pack",json={"name":"删除测试"}).json()["id"]
        target=p+"/packs/"+pack+"/delete"
        body=dict(members=[pack])
        self.assertEqual(c.post(target,json=dict(members=["bad"])).status_code,409)
        self.assertEqual(c.put(p+"/binding",json=dict(pack=pack,previous=None)).status_code,200)
        self.assertEqual(c.post(target,json=body).status_code,409)
        c.put(p+"/binding",json=dict(pack=None,previous=pack))
        self.assertEqual(c.post(target,json=body).status_code,200)
        self.assertFalse(c.get(p+"/scripts").json()["packs"])
        self.assertEqual(c.get(url).json()["script"],"水鸟飞过。")

    def test_voice_pool_replay_variant_and_pack(self):
        self.enterContext(patch("novel_tts.production.auditions.matches_script",return_value=True))
        from novel_tts.production import auditions, casting, store
        c,p = self.client,self.p
        self.assertEqual(len(c.get(p+"/voices").json()["pool"]),9)
        c.put(p+"/voices/Serena",json={"name":"新名字"})
        self.enterContext(patch.object(casting,"identity",side_effect=lambda custom:dict(model="Custom" if custom else "Base")))
        synth = self.enterContext(patch.object(casting,"synthesize",return_value=(self.data,{},b"raw")))
        def trial(**body):
            response=c.post(p+"/trials",json=body)
            self.assertEqual(response.status_code,200,response.text)
            rid=response.json()["id"]
            status=c.get(p+"/trials/"+rid).json()
            self.assertEqual(status["status"],"ready",status)
            result=c.get(p+"/rounds/"+rid).json()
            self.assertNotIn("新名字",str(result))
            self.assertNotIn("asset",result["items"][0])
            return result
        import sqlite3
        from contextlib import closing
        with closing(sqlite3.connect(Path(os.environ["EBOOK_DATA_DIR"])/"library.sqlite3")) as library:
            library.executescript("""
                CREATE TABLE books(id TEXT PRIMARY KEY,title TEXT);
                CREATE TABLE chapters(id INTEGER PRIMARY KEY,book_id TEXT,title TEXT);
                CREATE TABLE chapter_contents(chapter_id INTEGER PRIMARY KEY,content TEXT);
                INSERT INTO books VALUES('a','小镇');
                INSERT INTO chapters VALUES(1,'a','第二章 回家');
            """)
            story = "".join(f"第{i}天清晨，街道两旁的店铺都早早打开了大门。" for i in range(12))
            library.execute("INSERT INTO chapter_contents VALUES(1,?)",(story,))
            library.commit()
        first=trial(voices=["Serena","Ryan"])
        self.assertEqual(first["script_origin"],"《小镇》 · 第二章 回家")
        self.assertIn(first["script"].replace(" ",""),story)
        self.assertLessEqual(len(first["script"]),120)
        self.assertEqual(synth.call_args_list[0].args[2]["text"],synth.call_args_list[1].args[2]["text"])
        second=trial(previous=first["id"])
        self.assertNotEqual(first["script"],second["script"])
        url=p+"/rounds/"+first["id"]
        self.assertEqual(c.post(url+"/pack",json={"name":"提前保存"}).status_code,404)
        revealed=c.post(url+"/choose",json={"token":first["items"][0]["token"]}).json()
        self.assertIn("新名字",str(revealed))
        pack=c.post(url+"/pack",json={"name":"成品"}).json()
        self.assertEqual(c.get(p+"/voices").json()["packs"][0]["id"],pack["id"])
        again=p+"/rounds/"+second["id"]
        # Match the same voice across two independently randomized ballots.
        with store.database() as db:
            token=db.execute("""SELECT b.token FROM ballots b JOIN voice_samples s ON s.id=b.asset
                WHERE b.round_id=? AND json_extract(s.config,'$.recipe.voice')=?""",
                (second["id"],next(x["voice"] for x in revealed["items"] if x["token"]==revealed["chosen"]))).fetchone()[0]
        self.assertEqual(c.post(again+"/choose",json={"token":token}).status_code,200)
        duplicate=c.post(again+"/pack",json={"name":"另一个名字"}).json()
        self.assertEqual(duplicate["id"],pack["id"])
        self.assertEqual(len(c.get(p+"/scripts").json()["packs"]),1)
        self.assertEqual(c.put(p+"/binding",json=dict(pack=pack["id"],previous=None)).status_code,200)
        with store.database() as db:
            db.execute("""INSERT INTO voice_packs SELECT ?,?,?,round_id,asset FROM ballots
                WHERE round_id=? AND token=?""",(store.uid(),p,"历史重复",second["id"],token))
        self.assertEqual([x["id"] for x in c.get(p+"/scripts").json()["packs"]],[pack["id"]])
        self.assertEqual(len(c.get(p+"/voices").json()["packs"]),1)
        variant=trial(previous=first["id"],variant=True,temperature=.6,gain=1.2)
        self.assertEqual(first["script"],variant["script"])
        self.assertEqual(first["script_origin"],variant["script_origin"])
        self.assertEqual(synth.call_args.args[2]["temperature"],.6)
        adjusted=p+"/rounds/"+variant["id"]
        with store.database() as db:
            token=db.execute("""SELECT b.token FROM ballots b JOIN voice_samples s ON s.id=b.asset
                WHERE b.round_id=? AND json_extract(s.config,'$.recipe.gain')=1.2""",(variant["id"],)).fetchone()[0]
        self.assertEqual(c.post(adjusted+"/choose",json={"token":token}).status_code,200)
        self.assertEqual(c.post(adjusted+"/pack",json={"name":"成品"}).status_code,200)
        self.assertEqual(len(c.get(p+"/scripts").json()["packs"]),2)
        loser=next(item for item in revealed["items"] if item["token"]!=revealed["chosen"])
        trial(voices=["pack-"+pack["id"],"sample-"+loser["asset"]])
        with store.database() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM voice_samples").fetchone()[0],8)
        group=trial(voices=["Ryan","Vivian","Serena"])
        tokens=[item["token"] for item in group["items"][:2]]
        for invalid in ([],tokens[:1],tokens*2,tokens+[first["items"][0]["token"]]):
            self.assertEqual(c.post(p+"/trials",json=dict(previous=group["id"],promoted=invalid)).status_code,422)
        final=trial(previous=group["id"],promoted=tokens)
        self.assertEqual(len(final["items"]),2)
        self.assertNotEqual(group["script"],final["script"])
        self.assertNotIn("remaining",final)
        result=c.post(p+"/rounds/"+final["id"]+"/choose",json={"token":final["items"][0]["token"]}).json()
        used={i["voice"] for i in result["items"]}
        self.assertEqual(set(result["remaining"]),set(c.get(p+"/voices").json()["pool"])-used)
        extra=next(iter({"Ryan","Vivian","Serena"}-used))
        mixed=trial(previous=final["id"],promoted=[result["chosen"]],voices=[extra])
        self.assertEqual(len(mixed["items"]),2)

    def test_script_path(self):
        import itertools
        from novel_tts.production import selection, scripts
        lines=scripts.split("走了2.5公里。再往前。再往前。")
        self.assertEqual(len(scripts.split("Dr. Liu lives in the U.S. today. 明天呢？")),2)
        self.assertEqual(len(lines),3)
        for i,line in enumerate(lines):
            line["options"]=[dict(id=(i,k),ok=True,cosine=.2*k,speed=3+i+k,lu=-20+k*i)
                             for k in range(4)]
        self.assertEqual(selection.choose(lines,False,False),[(None,None)]*3)
        def value(path):
            total=.6*sum((1+c["cosine"])/2 for c in path)
            for i in (1,2):
                cost=selection.boundary(lines[i-1]["options"],lines[i]["options"],False)
                total-=.4*cost(path[i-1],path[i])
            return total
        best=max(itertools.product(*(l["options"] for l in lines)),key=value)
        self.assertEqual([k for k,_ in selection.choose(lines)],[c["id"] for c in best])
        for i in (0,2):
            lines[i].update(locked=True,selected=(i,0))
        lines[1]["options"]=[dict(id=1,ok=True,cosine=.9),dict(id=2,ok=True,cosine=.7)]
        with patch.object(selection,"boundary",return_value=lambda x,y:.7 if 1 in (x["id"],y["id"]) else .1):
            self.assertEqual(selection.choose(lines)[1][0],2)
            self.assertEqual(selection.choose(lines,True,False)[1][0],1)
            lines[1]["options"][1]["ok"]=False
            self.assertEqual(selection.choose(lines)[1][0],1)
            lines[1]["options"][0]["ok"]=False
            self.assertIsNone(selection.choose(lines)[1][0])

    def test_script_binding_and_redo(self):
        self.enterContext(patch("novel_tts.production.auditions.matches_script",return_value=True))
        from novel_tts.production import casting, evaluate, store
        c,p=self.client,self.p
        other=self.base+"/"+c.post(self.base,json={"name":"配音"}).json()["id"]
        self.enterContext(patch.object(casting,"identity",return_value={"model":"Custom"}))
        digest=self.enterContext(patch.object(casting,"digest",return_value="model"))
        generated=[]
        def synth(*args, **kwargs):
            generated.append(args[2]["seed"])
            raw=np.asarray(.1*np.sin(np.arange(16000)*(.06+.004*len(generated))),dtype="<f4")
            return self.w.encode(16000,raw),dict(model_sha256="model",rate=16000,preview_divisor=1),raw.tobytes()
        self.enterContext(patch.object(casting,"synthesize",side_effect=synth))
        rid=c.post(p+"/trials",json=dict(voices=["Ryan","Serena","Vivian","Eric"])).json()["id"]
        url=p+"/rounds/"+rid
        token=c.get(url).json()["items"][0]["token"]
        c.post(url+"/choose",json=dict(token=token))
        pack=c.post(url+"/pack",json=dict(name="测试版本")).json()["id"]
        warm=c.post(p+"/trials",json=dict(previous=rid,variant=True,temperature=.9,gain=2)).json()["id"]
        self.assertEqual(c.get(p+"/trials/"+warm).json()["status"],"ready")
        self.assertEqual(len(generated),4)
        b=other+"/binding"
        self.assertEqual(c.put(b,json=dict(pack="bad",previous=None)).status_code,404)
        self.assertEqual(c.put(b,json=dict(pack=pack,previous=None)).status_code,200)
        self.assertEqual(c.get(other+"/assets/"+self.ids[0]).status_code,404)
        self.assertEqual(c.get(other+"/scripts",headers={"X-Production-Session":"b"*64}).status_code,404)
        self.enterContext(patch.object(evaluate,"transcribe",side_effect=lambda x,r,t:
            dict(heard=t,verdict="疑似错读" if len(generated)==6 else "读法一致")))
        payload=dict(pack=pack,text="我们出发吧。明天会下雨吗？太阳出来了。")
        sid=c.post(other+"/scripts",json=payload).json()["id"]
        job=other+"/scripts/"+sid
        first=c.get(job).json()
        self.assertEqual(first["status"],"ready",first)
        self.assertEqual(len(generated),16)
        self.assertTrue(all(l["selected"] for l in first["lines"]),first)
        cut=c.post(job+"/cut",json=dict(revision=first["revision"])).json()["asset"]
        self.assertEqual(c.post(job+"/cut",json=dict(revision=first["revision"])).json()["asset"],cut)
        self.assertEqual(len(self.w.decode(c.get(other+"/assets/"+cut).content)[1]),58240)
        self.assertEqual(next(a for a in c.get(other).json()["assets"] if a["id"]==cut)["script"],sid)
        self.assertFalse(first["lines"][0]["options"][1]["ok"])
        audio="/scripts/"+sid+"/audio/"+first["lines"][1]["selected"]
        self.assertEqual(c.get(p+audio).status_code,404)
        redo=dict(action="redo",line=1,revision=first["revision"])
        self.assertEqual(c.post(job,json=redo).status_code,200)
        self.assertEqual(c.post(job,json=redo).status_code,409)
        after=c.get(job).json()
        self.assertEqual(len(generated),20)
        for i in (0,2):
            self.assertEqual(first["lines"][i]["selected"],after["lines"][i]["selected"])
            self.assertEqual(first["lines"][i]["options"],after["lines"][i]["options"])
        self.assertEqual(len(after["lines"][1]["options"]),8)
        self.assertEqual(after["lines"][1]["selected"],first["lines"][1]["selected"])
        self.assertEqual(after["cut"],cut)
        self.assertEqual(after["edition"],first["edition"])
        digest.return_value="changed"
        c.post(job,json=dict(redo,revision=after["revision"]))
        stopped=c.get(job).json()
        self.assertEqual(stopped["pending"],4)
        self.assertEqual(c.post(job+"/cut",json=dict(revision=stopped["revision"])).json()["asset"],cut)
        self.assertEqual(stopped["status"],"interrupted")
        self.assertEqual(len(generated),20)
        c.put(b,json=dict(pack=None,previous=pack))
        self.assertEqual(c.post(p+"/packs/"+pack+"/delete",json=dict(members=[pack])).status_code,409)
        resume=dict(action="resume",revision=stopped["revision"])
        self.assertEqual(c.post(job,json=resume).status_code,409)
        self.assertEqual(c.get(other+audio).status_code,200)
        digest.return_value="model"
        c.put(b,json=dict(pack=pack,previous=None))
        c.post(job,json=resume)
        self.assertEqual(c.get(job).json()["pending"],0)
        self.assertEqual(len(generated),24)
        # Queue a long manuscript without GPU work. Resume after simulated process loss.
        from novel_tts.production import scripts
        with patch.object(scripts,"execute"):
            long=c.post(other+"/scripts",json=dict(pack=pack,text="天气不错。"*100)).json()["id"]
        path=other+"/scripts/"+long
        self.assertEqual(c.post(path,json=dict(action="pause",revision=0)).status_code,200)
        self.assertEqual(c.get(path).json()["status"],"pausing")
        with store.database() as db:
            db.execute("UPDATE scripts SET instance='previous' WHERE id=?",(long,))
            before=dict(db.execute("SELECT id,seed FROM readings WHERE script=?",(long,)))
        self.assertEqual(len(before),400)
        self.assertEqual(c.get(path).json()["status"],"interrupted")
        def fast_check(wav,line,report,*args):
            report.update(ok=True,speed=4)
        with patch.object(scripts,"check",side_effect=fast_check):
            c.post(path,json=dict(action="resume",revision=1))
            complete=c.get(path).json()
            self.assertEqual(complete["pending"],0,complete["error"])
            self.assertEqual(before,{o["id"]:o["seed"] for l in complete["lines"] for o in l["options"]})
            c.post(path,json=dict(action="redo",line=26,revision=complete["revision"]))
            changed=c.get(path).json()
            for i,line in enumerate(changed["lines"]):
                if i==26:
                    self.assertEqual(len(line["options"]),8)
                else:
                    self.assertEqual(line["options"],complete["lines"][i]["options"])
                    self.assertEqual(line["selected"],complete["lines"][i]["selected"])

    def test_optional_ending(self):
        from novel_tts.production import auditions
        rate=16000
        wav=self.w.encode(rate,.1*np.sin(np.arange(rate*4)*.12))
        cfg=self.w.validate({})["dereverb"]
        with self.assertRaisesRegex(ValueError,"收声后留白"):
            auditions.prepare(wav,cfg)
        with patch("novel_tts.production.evaluate.transcribe",return_value=dict(heard="窗边的风")):
            clip,info=auditions.prepare(wav,cfg,disabled=["ending"])
            self.assertTrue(clip)
            self.assertIn("ending",info["report"]["issues"])
        with self.assertRaisesRegex(ValueError,"录音和参考片段削波"):
            auditions.prepare(self.w.encode(rate,np.ones(4*rate)),cfg,disabled=["ending"])

    def test_automatic_reference(self):
        from novel_tts.production import auditions, acoustics
        rate=16000
        x=np.r_[.1*np.sin(np.arange(rate*4)*.12),np.zeros(rate*2)]
        self.assertEqual(acoustics.tail(x,rate)["tail_ms"],0)
        wav=self.w.encode(rate,x)
        cfg=self.w.validate({})["dereverb"]
        with patch("novel_tts.production.evaluate.transcribe",return_value=dict(heard="窗边的风")):
            clip,info=auditions.prepare(wav,cfg)
            self.assertFalse(info["cleaned"])
            self.assertEqual(info["transcript"],"窗边的风")
            report=dict(consistent=True,after=dict(valid=True,tail_ms=500))
            with patch.object(acoustics,"process",return_value=(wav,report)):
                clip,info=auditions.prepare(wav,cfg,force=True)
                self.assertTrue(clip)
                self.assertEqual(info["report"]["after"]["tail_ms"],500)
            with patch.object(acoustics,"tail",return_value=dict(valid=True,tail_ms=300)), patch.object(
                    acoustics,"process",return_value=(wav,dict(consistent=False,after=dict(valid=True,tail_ms=10)))) as clean:
                with self.assertRaisesRegex(ValueError,"去混响"):
                    auditions.prepare(wav,cfg)
                clean.assert_called_once()


    def test_twelve_recordings_and_nine_custom_voices(self):
        self.enterContext(patch("novel_tts.production.auditions.matches_script",return_value=True))
        from contextlib import nullcontext
        from novel_tts.production import casting, speaker
        from novel_tts.services import sense_check
        p,c=self.p,self.client
        prompts=c.get(p+"/prompt-set").json()["items"]
        self.enterContext(patch.object(sense_check,"unavailable",return_value=""))
        for i,(slot,text) in enumerate(prompts.items()):
            wav=self.w.encode(16000,np.r_[.1*np.sin(np.arange(64000)*(.1+i*.01)),np.zeros(16000)])
            aid=c.post(p+"/assets",content=wav).json()["id"]
            job=dict(self.job,slot=slot,node="transcribe",request_id=slot,revision=i,inputs=[aid])
            with patch.object(sense_check,"recognize",side_effect=[text,"片段"+slot]):
                rid=c.post(p+"/runs",json=job).json()["run_id"]
            response=c.post(p+"/revisions",json=dict(revision=i,action="confirm_take",run=rid))
            self.assertEqual(response.status_code,200,response.text)
        voices=c.get(p+"/voices").json()["pool"]
        self.assertEqual(len(voices),21)
        self.enterContext(patch.object(speaker,"probe",return_value=dict(errors=[])))
        self.enterContext(patch.object(speaker,"encoder",return_value=nullcontext(lambda *_:np.ones(192))))
        self.enterContext(patch.object(casting,"identity",side_effect=lambda custom:dict(model="Custom" if custom else "Base")))
        synth=self.enterContext(patch.object(casting,"synthesize",side_effect=lambda *args,**kwargs:(self.data,{},b"raw")))
        rid=c.post(p+"/trials",json=dict(voices=list(voices))).json()["id"]
        status=c.get(p+"/trials/"+rid).json()
        self.assertEqual(status["status"],"ready",status)
        self.assertEqual(synth.call_count,21)
        self.assertEqual([call.args[1] for call in synth.call_args_list[:12]],["片段"+slot for slot in prompts])
        self.assertEqual(len({call.args[-1] for call in synth.call_args_list[12:]}),9)
        path=p+"/rounds/"+rid
        items=c.get(path).json()["items"]
        self.assertEqual(len(items),21)
        self.assertTrue(all("control_count" not in item for item in items))
        from novel_tts.production import store
        with store.database() as db:
            token=db.execute("""SELECT b.token FROM ballots b JOIN voice_samples s ON b.asset=s.id
                WHERE b.round_id=? AND s.position=0""",(rid,)).fetchone()[0]
        revealed=c.post(path+"/choose",json=dict(token=token)).json()["items"]
        pack=c.post(path+"/pack",json=dict(name="克隆包")).json()["id"]
        target=self.base+"/"+c.post(self.base,json=dict(name="目标稿件")).json()["id"]
        self.assertEqual(c.put(target+"/binding",json=dict(pack=pack,previous=None)).status_code,200)
        with store.database() as db:
            db.execute("UPDATE takes SET confirmed=0 WHERE project=? AND slot='A1'",(p.split("/")[-1],))
        self.assertEqual(c.post(target+"/scripts",json=dict(pack=pack,text="换一段话。")).status_code,409)
        with store.database() as db:
            db.execute("UPDATE takes SET confirmed=1 WHERE project=? AND slot='A1'",(p.split("/")[-1],))
        for item in revealed:
            self.assertEqual(item["control_count"],0 if item.get("voice") else 1)
            self.assertEqual(item["score_mode"],None if item.get("voice") else "source")
        self.assertEqual((status["phase"],status["done"],status["total"]),("list",21,21))
        from novel_tts.production import auditions
        key=next(k for k,v in voices.items() if v.get("slot")=="A2")
        c.put(p+"/voices/"+key,json={"name":"我的讲解"})
        with patch.object(speaker,"score",side_effect=[dict(cosine=.5),dict(cosine=.75)]) as score:
            trial=c.post(p+"/trials",json=dict(voices=[key,"Ryan"],threshold=.75,retries=1)).json()["id"]
            self.assertEqual(c.get(p+"/trials/"+trial).json()["status"],"ready")
            self.assertEqual(score.call_count,2)
            self.assertEqual([call.args[2]["seed"] for call in synth.call_args_list[-3:]],[42,43,42])
            from novel_tts.production import store
            with store.database() as db:
                cfg=json.loads(db.execute("SELECT config FROM voice_samples WHERE trial=? AND position=0",(trial,)).fetchone()[0])
            self.assertEqual(cfg["metrics"]["speaker"]["controls"],[key])
            self.assertEqual(cfg["metrics"]["speaker"]["scores"],[.5,.75])
            self.assertEqual(cfg["recipe"]["seed"],43)
        with patch.object(speaker,"score",return_value=dict(cosine=.45)) as score:
            failed=c.post(p+"/trials",json=dict(voices=[key,"Ryan"],threshold=.8,retries=2)).json()["id"]
            result=c.get(p+"/trials/"+failed).json()
            self.assertEqual((result["status"],result["done"],score.call_count),("ready",2,3))
            self.assertEqual(result["rejected"],[dict(key=key,name="我的讲解",label="声纹不匹配")])
            self.assertEqual(len(c.get(p+"/rounds/"+failed).json()["items"]),1)
        with patch.object(speaker,"probe",side_effect=AssertionError):
            for options in [dict(voices=["Serena","Ryan"]),dict(voices=[key,"Ryan"],disabled=["speaker"])]:
                trial=c.post(p+"/trials",json=options).json()["id"]
                self.assertEqual(c.get(p+"/trials/"+trial).json()["status"],"ready")
        keys=list(voices)[:3]
        with patch.object(auditions,"prepare",side_effect=AssertionError):
            trial=c.post(p+"/trials",json=dict(voices=[key,"Ryan"])).json()["id"]
            self.assertEqual(c.get(p+"/trials/"+trial).json()["status"],"ready")
        self.assertEqual(c.post(p+"/trials",json=dict(voices=keys,disabled=["noise"])).status_code,422)
        self.assertEqual(c.post(p+"/trials",json=dict(voices=keys,disabled=["unknown"])).status_code,422)


    def test_sense_trial_retry(self):
        from novel_tts.production import auditions, casting
        from novel_tts.services import sense_check
        c,p=self.client,self.p
        for _ in range(20):
            self.assertIn(auditions.pick_excerpt("风，雨。雷！电？","sentences","",lambda _:False,1),
                          ["风，","雨。","雷！","电？"])
        self.enterContext(patch.object(casting,"identity",return_value=dict(model="Custom")))
        synth=self.enterContext(patch.object(casting,"synthesize",side_effect=lambda *a,**kw:(self.data,{},b"raw")))
        with patch.object(sense_check,"recognize",side_effect=["错","再错","风 雨","漏","风！雨"]):
            rid=c.post(p+"/trials",json=dict(voices=["Ryan","Serena","Vivian"],text="风，雨。",sense_retries=1)).json()["id"]
        result=c.get(p+"/trials/"+rid).json()
        self.assertEqual(result["status"],"ready",result)
        self.assertEqual(result["rejected"],[dict(key="Ryan",name="Qwen3-Custom-Ryan",label="合成文字不匹配")])
        self.assertEqual([x.args[2]["seed"] for x in synth.call_args_list],[42,43,42,42,43])
        first=c.get(p+"/rounds/"+rid).json()
        self.assertEqual(len(first["items"]),2)
        self.assertNotIn("Ryan",str(first))
        with patch.object(sense_check,"recognize",return_value="错") as check:
            again=c.post(p+"/trials",json=dict(previous=rid)).json()["id"]
            self.assertEqual(check.call_count,4)
        self.assertEqual(c.get(p+"/trials/"+again).json()["status"],"failed")


    def test_recording_reference_repair_and_sentence_limit(self):
        from novel_tts.services import sense_check
        from novel_tts.production import auditions
        c,p=self.client,self.p
        wav=self.w.encode(16000,.1*np.sin(np.arange(64000)*.12))
        aid=c.post(p+"/assets",content=wav).json()["id"]
        job=dict(self.job,slot="A1",node="transcribe",inputs=[aid])
        with patch.object(sense_check,"unavailable",return_value=""),patch.object(
                sense_check,"recognize",return_value="风起了"):
            run=c.post(p+"/runs",json=job).json()["run_id"]
            url=p+"/takes/"+aid+"/prepare"
            self.assertEqual(c.post(url,json=dict(revision=0)).status_code,422)
            response=c.post(url,json=dict(revision=0,recording_disabled=["ending"]))
            self.assertEqual(response.status_code,200,response.text)
            self.assertEqual(c.post(url,json=dict(revision=0)).status_code,409)
        for mode in ("auto","sentences"):
            self.assertIn(auditions.pick_excerpt("风，雨。雷！电？",mode,"",lambda _:False,1),
                          ["风，","雨。","雷！","电？"])

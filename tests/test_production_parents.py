"""Private sentence assembly, pass consistency and recovery via the production API."""
import io
import unittest
import wave
from unittest.mock import patch

import numpy as np

from tests import test_production_workflow as fixtures


class ParentTest(unittest.TestCase):
    setUp = fixtures.ProductionTest.setUp
    pipeline_fixture = fixtures.ProductionTest.pipeline_fixture

    def prepare(self):
        c,p,synth,asr,audio = self.pipeline_fixture()
        def render(*args,**kwargs):
            raw = (.1*np.sin(np.arange(16000)*(.08+.002*synth.call_count))).astype("<f4")
            return self.w.encode(16000,raw),dict(rate=16000,model_sha256="fixture"),raw.tobytes()
        synth.side_effect = render
        multi = self.enterContext(patch("novel_tts.services.sense_check.recognize_many",
            side_effect=lambda clips:{k:"今天出门散步，顺便买菜回家。" for k,x,r in clips}))
        return c,p,synth,asr,multi

    def run_story(self,count=2,**options):
        body=dict(pack="mock",text="第一句话。今天出门散步，顺便买菜回家。最后一句话。",
                  count=count,plan=dict(limit=10,pronunciation=False,**options))
        result=self.client.post(self.p+"/scripts",json=body)
        self.assertEqual(result.status_code,200,result.text)
        path=self.p+"/scripts/"+result.json()["id"]
        job=self.client.get(path).json()
        self.assertEqual(job["status"],"ready",job["error"])
        self.assertEqual(len(job["lines"]),4)
        return path,job

    def test_parent_join_and_atomic_pick(self):
        c,p,synth,asr,multi = self.prepare()
        url,job=self.run_story(auto_cut=True)
        self.assertTrue(job["cut"],job["summary"])
        self.assertEqual(synth.call_count,8)
        self.assertEqual(multi.call_count,1)
        self.assertEqual([len(x) for k,x,r in multi.call_args.args[0]],[32000,32000])
        first,second=job["lines"][1:3]
        chosen=next(o for o in first["options"] if o["id"]!=first["selected"])
        partner=next(o for o in second["options"] if o["whole"]==chosen["whole"])
        audio=c.get(url+"/sentence/"+chosen["whole"]).content
        with wave.open(io.BytesIO(audio)) as w:
            self.assertEqual(w.getnframes(),32000)
            self.assertEqual(w.readframes(32000),b"".join(c.get(url+"/dry/"+o["id"]).content[44:]
                                                          for o in (chosen,partner)))
        with wave.open(io.BytesIO(c.get(p+"/assets/"+job["cut"]).content)) as w:
            self.assertEqual(w.getnframes(),4*16000+2*5120)
        data=dict(action="pick",line=2,candidate=partner["id"],revision=job["revision"])
        self.assertEqual(c.post(url,json=data).status_code,200)
        after=c.get(url).json()
        self.assertEqual([l["selected"] for l in after["lines"][1:3]],[chosen["id"],partner["id"]])
        self.assertTrue(all(l["locked"] for l in after["lines"][1:3]))
        self.assertEqual(synth.call_count,8)
        self.assertEqual(c.post(url,json=dict(action="redo",line=1,revision=after["revision"])).status_code,200)
        new=c.get(url).json()
        self.assertEqual(synth.call_count,12)
        self.assertEqual(new["edition"],after["edition"])
        self.assertEqual([l["selected"] for l in new["lines"]],[l["selected"] for l in after["lines"]])
        self.assertEqual(len(multi.call_args.args[0]),2)

    def test_parent_never_mix_passes(self):
        c,p,synth,asr,multi = self.prepare()
        def check(*args):
            if synth.call_count in (4,5):
                return dict(heard="错",verdict="请听音复核")
            return dict(heard=args[-1],verdict="读法一致")
        asr.side_effect=check
        url,job=self.run_story()
        self.assertEqual(job["summary"]["empty"],[2,3])
        multi.assert_not_called()
        key=job["lines"][1]["options"][0]["id"]
        self.assertEqual(c.post(url,json=dict(action="pick",line=1,candidate=key,
                                               revision=job["revision"])).status_code,422)

    def test_parent_recheck_without_synthesis(self):
        c,p,synth,asr,multi = self.prepare()
        valid=multi.side_effect
        multi.side_effect=lambda clips:{k:"完全错误" for k,x,r in clips}
        url,job=self.run_story(count=1)
        self.assertEqual(job["summary"]["empty"],[2,3])
        key=job["lines"][1]["options"][0]["id"]
        multi.side_effect=valid
        self.assertEqual(c.post(url,json=dict(action="recheck",line=1,candidate=key,
                                                revision=job["revision"])).status_code,200)
        # Both surrounding singletons were unscored when the middle was missing.
        # Restoring it cannot silently choose either neighbor.
        recovered=c.get(url).json()
        self.assertEqual(recovered["summary"]["empty"],[])
        self.assertEqual(recovered["summary"]["state"],"review")
        c.post(url,json=dict(action="rank",revision=recovered["revision"]))
        self.assertEqual(c.get(url).json()["summary"]["state"],"complete")
        self.assertEqual(synth.call_count,4)

    def test_parent_45_seconds_and_one_sample_more(self):
        from novel_tts.production import master,store
        c,p,synth,asr,multi=self.prepare()
        for extra in (0,1):
            # Two fragments in the same sentence. Both cross the ten-second writer boundary.
            first=np.full(22*16000,.125,dtype="<f4")
            second=np.full(23*16000+extra,-.25,dtype="<f4")
            synth.side_effect=[(self.w.encode(16000,x),dict(rate=16000,model_sha256="fixture"),x.tobytes())
                               for x in (first,second)]
            body=dict(pack="mock",text="今天出门散步，顺便买菜回家。",count=1,
                      plan=dict(limit=10,pronunciation=False,after=["quality","verify"],auto_select=False))
            with patch("novel_tts.production.scripts.quality.check_audio") as qc:
                qc.return_value.ok=True
                qc.return_value.issues=[]
                path=p+"/scripts/"+c.post(p+"/scripts",json=body).json()["id"]
            job=c.get(path).json()
            opt=job["lines"][0]["options"][0]
            self.assertTrue(opt["whole_ok"])
            c.post(path,json=dict(action="pick",revision=job["revision"],candidate=opt["id"]))
            job=c.get(path).json()
            aid=c.post(path+"/cut",json=dict(revision=job["revision"])).json()["asset"]
            with wave.open(io.BytesIO(c.get(p+"/assets/"+aid).content)) as wav:
                self.assertEqual(wav.getnframes(),45*16000+extra)
                self.assertEqual(wav.readframes(len(first)),self.w.encode(16000,first)[44:])
                self.assertEqual(wav.readframes(len(second)),self.w.encode(16000,second)[44:])
            with store.database() as db:
                info=master.plan(db,p.split("/")[-1],aid,master.Settings())
            self.assertEqual(info["count"],1)
        self.assertEqual(synth.call_count,4)

    def test_parent_retry_uses_the_original_lane(self):
        c,p,synth,asr,multi = self.prepare()
        asr.side_effect=lambda *args: (dict(heard="错",verdict="请听音复核") if synth.call_count==3
                                       else dict(heard=args[-1],verdict="读法一致"))
        url,job=self.run_story(retries=1)
        first,second=job["lines"][1:3]
        retry=next(o for o in first["options"] if o["previous"])
        self.assertEqual(retry["pass_number"],1)
        self.assertEqual(retry["whole"],second["options"][0]["whole"])
        self.assertNotEqual(retry["whole"],second["options"][1]["whole"])
        self.assertEqual(c.get(url+"/sentence/"+retry["whole"],
                               headers={"X-Production-Session":"d"*64}).status_code,404)

    def test_parent_manual_requires_whole_approval(self):
        c,p,synth,asr,multi = self.prepare()
        url,job=self.run_story(count=1,after=["quality"],auto_select=False)
        multi.assert_not_called()
        key=job["lines"][2]["options"][0]["id"]
        action=dict(action="pick",line=2,candidate=key,revision=job["revision"])
        self.assertEqual(c.post(url,json=action).status_code,422)
        self.assertEqual(c.post(url,json=dict(action,approval="模拟整句听认")).status_code,200)
        lines=c.get(url).json()["lines"]
        for line in lines[1:3]:
            item=line["options"][0]
            self.assertEqual(item["approval"]["sentence"],item["whole"])
            self.assertEqual(line["selected"],item["id"])

"""CPU mock of the actual rolling loop: no CUDA execution or production I/O."""
import os
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace as N
from unittest.mock import patch


class RollingRefillEngineTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.object(sys,"path",[str(Path(__file__).resolve().parents[1]/"synthesis/src"),*sys.path]))
        from novel_tts.engines import refill_windows as w,refill_stream as st,qwen3tts_stream as stream,performance
        self.w,self.st,self.stream,self.perf=w,st,stream,performance
        self.enterContext(patch.dict(os.environ,NOVEL_TTS_GRAPH_METRICS="0"))
        self.enterContext(patch.object(performance,"_overrides",{}))
        self.enterContext(patch.object(performance,"record"))
        self.enterContext(patch.object(performance,"count"))
        self.enterContext(patch.object(performance,"engine_codec"))

    def test_prepare_only_exact_arguments_restored_even_on_error(self):
        class Talker:
            def generate(self,**kwargs):return "old"
        t=Talker()
        values=dict(inputs_embeds=object(),attention_mask=object(),
                    trailing_text_hidden=object(),tts_pad_embed=object(),temperature=.7)
        p=self.stream.capture_vendor_prepared(t,lambda:t.generate(**values))
        self.assertIs(p.embeds,values["inputs_embeds"])
        self.assertIs(p.mask,values["attention_mask"])
        self.assertIs(p.trailing,values["trailing_text_hidden"])
        self.assertIs(p.pad,values["tts_pad_embed"])
        self.assertEqual(p.kwargs,{"temperature":.7})
        self.assertNotIn("generate",vars(t))
        self.assertEqual(t.generate(),"old")
        old=lambda **kw:"instance"
        t.generate=old
        with self.assertRaisesRegex(ValueError,"vendor fault"):
            self.stream.capture_vendor_prepared(t,lambda:(_ for _ in ()).throw(ValueError("vendor fault")))
        self.assertIs(t.generate,old)
        with self.assertRaisesRegex(RuntimeError,"did not enter"):
            self.stream.capture_vendor_prepared(t,lambda:None)
        self.assertIs(t.generate,old)

    def test_pure_owner_checkpoint_prefix_and_bound(self):
        s=self.st.StreamState(410,4,1024)
        s.admit(range(4),250,[12]*4,0)
        c=s.checkpoint(4,[True,False,False,True],[2,-1,-1,3])
        self.assertEqual([(x.ordinal,x.frames) for x in c],[(0,1),(3,2)])
        self.assertEqual(s.max_position(4),254)
        s.admit([0,3],511,[12,12],4)
        self.assertEqual(s.max_position(4),511)
        s.emitted_rows([3,0])
        with self.assertRaises(RuntimeError):s.emitted_rows([0])
        s.stop_admission("requested")
        c=s.checkpoint(16,[True]*4,[-1,5,6,8])
        self.assertEqual({x.ordinal for x in c},{1,2,4,5})
        self.assertTrue(next(x for x in c if x.ordinal==4).natural_eos is False)
        s.emitted_rows([x.ordinal for x in c])
        self.assertEqual(s.result(),self.w.StreamResult(6,6,True,"requested"))

    def _run_mock(self,total=401,*,stop_after=False,refuse_at=None,fail_decode=False,observe=False):
        # Actual _Roller Python orchestration and tensor copies on CPU; fake
        # deterministic talker/subtalker replace only original neural forwards.
        import torch
        import numpy as np
        from contextlib import nullcontext
        from novel_tts.engines import qwen3tts_graph as g
        if observe:
            # Real HTTP system/performance route; hardware samplers are
            # isolated. The actual rolling loop and _record remain in use.
            from fastapi import FastAPI
            from fastapi.testclient import TestClient
            from novel_tts.api import system
            from novel_tts.engines import engine_observation as obs,lifecycle
            from novel_tts import batch_tuning
            self.enterContext(patch.dict(os.environ,NOVEL_TTS_GRAPH_METRICS="1"))
            self.enterContext(patch.object(self.perf,"engine_codec",obs.codec))
            self.enterContext(patch.object(self.perf,"gpu_sample",return_value={}))
            self.enterContext(patch.object(system,"list_engines",return_value=[]))
            self.enterContext(patch.object(lifecycle,"info",return_value={}))
            self.enterContext(patch.object(batch_tuning,"latest",return_value=None))
            self.enterContext(patch.object(torch.cuda,"synchronize",side_effect=AssertionError("no CUDA synchronize")))
            self.enterContext(patch.object(torch.cuda,"is_initialized",return_value=False))
            app=FastAPI();app.include_router(system.router)
            client=self.enterContext(TestClient(app))
            self.perf.reset_pipeline();self.addCleanup(self.perf.finish_pipeline)
            seen_events=0;seen_rows=0;seen_frames=0
            snapshot=lambda:client.get("/api/v1/system/performance").json()["pipeline"]["engine_detail"]
        width=4;cap=1024;eos=250;vocab=256
        prompts=(5,254,510,770)
        def pack_width(ordinal):return prompts[(ordinal//width)%len(prompts)]
        def wanted(ordinal):return 999 if ordinal==7 else ordinal%5+1
        def code_at(ordinal,local):return eos if local==wanted(ordinal) else (ordinal+local)%200+1
        def logits(hidden):
            out=torch.full((hidden.shape[0],1,vocab),-100.)
            for row in range(hidden.shape[0]):
                n=int(hidden[row,0,0]);local=int(hidden[row,0,1])
                out[row,0,code_at(n,local)]=100.
            return out
        def pcm_ref(ordinal):
            return np.asarray([[code_at(ordinal,i)]*16 for i in range(wanted(ordinal))],dtype=np.int64)
        used_tiers=[];checks=[];prefix_checks=[]
        class FakeTalker:
            config=N(codec_eos_token_id=eos,num_code_groups=16)
            codec_head=staticmethod(logits)
            def get_input_embeddings(self):return lambda ids:torch.zeros((width,1,2))
        def layer(n):return N(keys=torch.zeros((width,1,n,1)),values=torch.zeros((width,1,n,1)))
        class FakeGraph:
            device=torch.device("cpu")
            max_len=cap
            def __init__(self):
                self.cache=N(layers=[layer(cap)])
                self.mask=torch.zeros((width,1,1,cap),dtype=torch.bool)
                self.rope_deltas=torch.zeros((width,1),dtype=torch.long)
            def _populate(self,cache,emb,mask):
                L=int(emb.shape[1])
                ids=emb[:,-1:,0].reshape(width,1,1,1).expand(-1,1,L,1)
                cache.layers[0].keys[:,:,:L].copy_(ids)
                cache.layers[0].values[:,:,:L].copy_(ids+7)
            def prefill(self,emb,mask):
                self._populate(self.cache,emb,mask)
                self.mask.zero_();self.mask[:,0,0,:emb.shape[1]]=mask.bool()
                self.rope_deltas=-(1-mask).sum(dim=1,keepdim=True)
                return emb
            def prefill_ready(self,emb,mask,scratch):
                L=int(emb.shape[1])
                if scratch is None:scratch=N(layers=[layer(L)])
                self.assert_shape(scratch,L)
                self._populate(scratch,emb,mask)
                return scratch,emb[:,-1:].clone(),-(1-mask).sum(dim=1,keepdim=True)
            def assert_shape(self,scratch,L):
                self_test.assertEqual(scratch.layers[0].keys.shape[2],L)
            def lane_step(self,frame_embed,frame,starts,short,*,active,max_position):
                positions=frame-starts
                for r in range(width):
                    if not bool(active[r]):continue
                    ordinal=int(frame_embed[r,0,0]);local=int(frame_embed[r,0,1])-1
                    L=pack_width(ordinal);pos=int(positions[r])
                    self_test.assertEqual(pos,L+local)
                    pad=ordinal%3
                    self_test.assertTrue(torch.equal(self.mask[r,0,0,:L],
                        torch.arange(L)>=pad))
                    self_test.assertTrue(bool((self.cache.layers[0].keys[r,0,:L,0]==ordinal).all()))
                    self_test.assertTrue(bool((self.cache.layers[0].values[r,0,:L,0]==ordinal+7).all()))
                    self_test.assertEqual(int(self.rope_deltas[r,0]),-pad)
                    self_test.assertFalse(bool(self.mask[r,0,0,pos:].any()))
                    self.mask[r,0,0,pos]=True
                    prefix_checks.append(ordinal)
                self.last_replay_capacity=g.select_capacity(max_position,(256,512,768),cap)
                used_tiers.append(self.last_replay_capacity)
                return logits(frame_embed),frame_embed.clone()
        class FakeSub:
            def replay_frame(self,hidden,first,code0):
                next_h=hidden.clone();next_h[...,1]+=1
                return code0.expand(-1,16).clone(),next_h
        self_test=self
        runner=N(talker=FakeTalker(),kv_bytes_per_frame=8)
        def diagnostic(phase,frame,lanes,log,hidden,code):
            for row,lane in enumerate(lanes):
                if lane is None:continue
                local=frame-lane.start
                # Host checkpoint may observe EOS a few frames late; inactive
                # lanes are not part of the independent reference.
                if local>=min(wanted(lane.ordinal)+1,lane.limit):continue
                if phase=="before" and local<2:
                    expected=torch.full((1,vocab),-100.)
                    expected[0,code_at(lane.ordinal,local)]=100.
                    self.assertTrue(torch.equal(log[row],expected),(lane.ordinal,local))
                    checks.append((lane.ordinal,local))
                if phase=="after":
                    self.assertTrue(bool((code[row]==code_at(lane.ordinal,local)).all()))
        runner.stream_diagnostic_trace=diagnostic
        key=(16,False,50,1.0,.9,1.0,False,50,1.0,.9)
        kwargs={"do_sample":False,"subtalker_dosample":False,"repetition_penalty":1.0}
        def prepare(q,g,model,jobs,start,count,kwargs):
            if refuse_at is not None and start>=refuse_at:
                raise self.w.StreamUnavailable("synthetic next pack declined")
            L=pack_width(start)
            em=torch.zeros((count,L,2))
            mask=torch.ones((count,L),dtype=torch.long)
            for i in range(count):
                ordinal=start+i
                em[i,-1,0]=ordinal
                mask[i,:ordinal%3]=0
            return self.stream.PreparedInputs(em,mask,torch.zeros((count,1,2)),
                                              torch.zeros((1,1,2)),dict(kwargs))
        q=N(_max_new_tokens=lambda _t:10)
        jobs=[(str(i),None) for i in range(total)]
        seen_events=seen_rows=seen_frames=0
        received={};callback_order=[];reserves=[];cancellations=[];stop=[False];pending=[None]
        def before(ids):
            self.assertIsNone(pending[0])
            self.assertLessEqual(len(ids),width)
            pending[0]=set(ids);reserves.append(tuple(ids))
            def cancel():
                cancellations.append(tuple(ids));pending[0]=None
            return cancel
        def callback(rows,ms):
            nonlocal seen_events,seen_rows,seen_frames
            self.assertLessEqual(len(rows),width)
            self.assertGreaterEqual(ms,0)
            actual={i for i,w,e in rows if w is not None}
            self.assertEqual(actual,pending[0] or set())
            pending[0]=None
            for i,w,e in rows:
                self.assertNotIn(i,received)
                received[i]=(w,e);callback_order.append(i)
            if observe:
                actual_rows=[w for _,w,e in rows if w is not None and e is None]
                if actual_rows:seen_events+=1;seen_rows+=len(actual_rows);seen_frames+=sum(len(w) for w in actual_rows)
                d=snapshot()
                self.assertEqual(d["completed"],0);self.assertEqual(d["recent"],[]);self.assertIsNone(d["last"])
                self.assertEqual(d["current"]["rows"],total)
                self.assertGreater(d["current"]["stages"]["autoregression"]["calls"],0)
                self.assertEqual(d["totals"],d["current"]["stages"])
                self.assertEqual(d["codec_completed"],seen_events)
                self.assertEqual(d["codec_totals"].get("items",0),seen_rows)
                self.assertEqual(d["codec_totals"].get("valid_frames",0),seen_frames)
                self.assertEqual(d["codec_totals"].get("d2h_bytes",0),0)
                if seen_events:
                    self.assertEqual(d["codec_last"]["id"],seen_events)
                    self.assertEqual(d["codec_last"]["call_id"],1)
                    self.assertEqual(d["codec_recent"][0]["id"],max(1,seen_events-7))
            if stop_after:stop[0]=True
        def fake_decode(items):
            if fail_decode and items:raise MemoryError("forced decoder failure")
            if observe and items:
                # Actual fake CPU codes produce a completed decode packet;
                # report its real group/shape counts, zero CUDA/D2H.
                import time
                tick=time.perf_counter()
                with self.perf.engine_stage("codec_decode"):
                    out={i:codes.numpy().copy() for i,codes in items}
                n=len(items);frames=[len(x) for x in out.values()]
                wall=(time.perf_counter()-tick)*1000
                return out,dict(group_sizes={n:1},groups=1,items=n,valid_frames=sum(frames),
                    padded_frames=max(frames)*n,frame_budget=320,max_batch=n,d2h_bytes=0,d2h_copies=0,
                    model_host_ms=wall,tokenizer_wall_ms=wall,cuda_ms=0,cuda_samples=0,cuda_expected=0,
                    audio_sec=sum(frames)/24000,rate=24000)
            return {i:codes.numpy().copy() for i,codes in items},{}
        recorder=nullcontext() if observe else patch.object(self.stream._Roller,"_record")
        with patch.object(self.stream,"_room",return_value=True),patch.object(self.stream,"_prepare_pack",side_effect=prepare),patch.object(self.stream._Roller,"_decode",side_effect=fake_decode),recorder:
            roller=self.stream._Roller(q,g,torch,N(),runner,jobs,kwargs,FakeGraph(),FakeSub(),key,True,
                prepare(q,g,N(),jobs,0,width,kwargs),1.,24000,lambda:stop[0],callback,before,width)
            if fail_decode:
                with self.assertRaisesRegex(MemoryError,"forced"):
                    roller.run(lambda w,sr,rate,speed:w)
                self.assertEqual(len(cancellations),1)
                self.assertEqual(received,{})
                return
            if observe:
                # Existing CUDA timing sampler is disabled for CPU fake only.
                # Same profile decorator as Qwen3TTSEngine.synthesize_batch_stream.
                roller.monitor=False
                @obs.profile
                def call(owner,arguments):return roller.run(lambda w,sr,rate,speed:w)
                result=call(None,jobs)
                d=snapshot()
                self.assertEqual(d["completed"],1)
                self.assertEqual(len(d["recent"]),1)
                self.assertIsNone(d["current"])
                self.assertEqual(d["totals"],d["last"]["stages"])
                self.assertEqual(d["codec_totals"],d["last"]["codec"])
                self.assertEqual(d["codec_completed"],seen_events)
                self.assertGreater(seen_events,8);self.assertEqual(len(d["codec_recent"]),8)
            else:result=roller.run(lambda w,sr,rate,speed:w)
        self.assertEqual(result.admitted,result.emitted)
        self.assertEqual(sorted(received),list(range(result.admitted)))
        self.assertIsNone(pending[0]);self.assertEqual(cancellations,[])
        for i,(w,e) in received.items():
            if i==7:
                self.assertIsNone(w);self.assertEqual(e.indices,(i,))
            else:
                self.assertIsNone(e)
                np.testing.assert_array_equal(w,pcm_ref(i))
        if stop_after:
            self.assertTrue(result.interrupted);self.assertLess(result.admitted,total)
            self.assertEqual(result.reason,"stop_admission")
        elif refuse_at is not None:
            self.assertTrue(result.interrupted);self.assertEqual(result.admitted,refuse_at)
        else:
            self.assertEqual(result.admitted,total);self.assertFalse(result.interrupted)
            self.assertNotEqual(callback_order,list(range(total)))
            self.assertEqual(set(used_tiers),{256,512,768,1024})
            self.assertTrue(any(a>b for a,b in zip(used_tiers,used_tiers[1:])))
        self.assertGreater(len(prefix_checks),result.admitted)
        self.assertTrue(all((i,0) in checks for i in received))

    def test_default_enabled_explicit_disabled_and_codec_only_metrics(self):
        with patch.dict(os.environ):
            os.environ.pop("NOVEL_TTS_CROSS_WINDOW_REFILL",None)
            self.assertTrue(self.w.cross_window_enabled())
        from novel_tts.engines import qwen3tts
        with patch.dict(os.environ,{"NOVEL_TTS_CROSS_WINDOW_REFILL":"0"}):
            with self.assertRaises(self.w.StreamUnavailable):
                qwen3tts.Qwen3TTSEngine().synthesize_batch_stream([],on_results=lambda *args:None)
        g=dict(batch=32,frames=4,useful=92,replayed=True,full_sub=True,
               sample=1.,sub=2.,assembly=1.,talk=2.,event_samples=1,
               loop_sec=.15,decode_sec=.1,codec_audio_sec=1.,codec_real_audio_sec=1.,
               codec_cuda_ms=90,codec_cuda_event_samples=1,codec_cuda_event_expected=1)
        codec_only=dict(batch=32,frames=0,useful=0,replayed=False,full_sub=False,
               sample=0.,sub=0.,assembly=0.,talk=0.,event_samples=0,loop_sec=0.,
               decode_sec=.2,codec_audio_sec=2.,codec_real_audio_sec=2.,
               codec_cuda_ms=180,codec_cuda_event_samples=1,codec_cuda_event_expected=1)
        from collections import deque
        with patch.object(self.perf,"_rows",deque([(1.,4,.3,1.,g),(2.,2,.2,2.,codec_only)])):
            d=self.perf.snapshot()
        self.assertEqual(d["batches"],2)
        self.assertEqual(d["graph_batches"],1)
        self.assertEqual(d["graph_hits"],1)
        self.assertAlmostEqual(d["decode_sec"],.3)
        self.assertAlmostEqual(d["decode_rtf"],.1)

    def test_cap_metadata_distinguishes_requested_limit_and_graph_capacity(self):
        import torch
        from novel_tts.engines import qwen3tts_graph as g
        def cap(requested):
            r=self.stream._Roller.__new__(self.stream._Roller)
            r.torch,r.g,r.q=torch,g,N(_max_new_tokens=lambda text:requested)
            r.jobs=[("test",None)];r.frame=8;r.batch=1
            r.finished=torch.tensor([False]);r.ages=torch.tensor([0]);r.limits=torch.tensor([8]);r.eos_ends=torch.tensor([-1])
            r.eos_checks=0;r.eos_sync_ms=0.;r.pending=[];r.pending_first_frame=None
            r.state=self.st.StreamState(1,1,20);r.state.admit([0],10,[8],0)
            r._close_eos();return r.pending[0][2]
        a=cap(8);b=cap(16)
        self.assertFalse(a.full_budget_recovery);self.assertEqual(a.requested_limit,8)
        self.assertTrue(b.full_budget_recovery);self.assertEqual(b.requested_limit,16)
        self.assertEqual(b.limit,8)

    def test_actual_401_loop_greedy_reference_variable_kv_and_errors(self):self._run_mock()
    def test_live_rolling_observation_http_before_return(self):self._run_mock(total=64,observe=True)
    def test_actual_loop_stop_drain_prefix(self):self._run_mock(total=100,stop_after=True)
    def test_actual_loop_refused_ready_pack_drains_without_replay(self):self._run_mock(total=40,refuse_at=12)
    def test_actual_loop_decoder_error_releases_reservation(self):self._run_mock(total=40,fail_decode=True)


if __name__=="__main__":unittest.main()

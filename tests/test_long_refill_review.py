"""CPU regression tests for ragged continuous refill; no GPU/model inference."""
import sys
import unittest
from importlib.util import find_spec
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "synthesis" / "src"))


@unittest.skipUnless(find_spec("qwen_tts"), "optional Qwen environment")
class LongRefillReviewTests(unittest.TestCase):
    def test_ragged_queue_order_reset_and_expired_eos(self):
        import torch
        from novel_tts.engines.qwen3tts_graph import _Refill
        b, width, capacity = 2, 4, 12
        class Dummy:
            batch = b
            def __init__(self):
                self.cache = SimpleNamespace(layers=[SimpleNamespace(
                    keys=torch.full((b,1,capacity,1),-17.),
                    values=torch.full((b,1,capacity,1),-18.))])
                self.mask = torch.ones(b,1,1,capacity,dtype=torch.bool)
                self.rope_deltas = torch.full((b,1),-1,dtype=torch.long)
                self.talker = SimpleNamespace(codec_head=lambda h:h*10)
                self.packs=[]
            def prefill_ready(self, embeds, mask, scratch=None):
                ids=embeds[:,0,0]
                self.packs.append(ids.tolist())
                self.assert_batch(embeds)
                kv=ids[:,None,None,None].expand(b,1,width,1).clone()
                if scratch is None:
                    scratch=SimpleNamespace(layers=[SimpleNamespace(keys=kv,values=kv+100)])
                else:
                    scratch.layers[0].keys.copy_(kv)
                    scratch.layers[0].values.copy_(kv+100)
                return scratch,ids[:,None,None].clone(),ids.long()[:,None]
            def assert_batch(self, embeds):
                assert embeds.shape==(b,width,1)
        tg=Dummy()
        pending=torch.tensor([2.,3.,4.])[:,None,None].expand(3,width,1).clone()
        pmask=torch.tensor([[0,1,1,1],[0,0,1,1],[1,1,1,1]])
        trailing=torch.tensor([20.,30.,40.])[:,None,None]
        r=_Refill(tg,pending,pmask,4,trailing=trailing,scratch_ready=True)
        f=torch.zeros(b,dtype=torch.bool)
        logits=torch.zeros(b,1,1); hidden=torch.zeros_like(logits)
        history=torch.ones(b,8,dtype=torch.bool)
        current=torch.zeros(b,1,1)
        values=[]
        for frame in range(1,11):
            values.append(torch.tensor(r.owner))
            eos=torch.tensor([False,False])
            if frame in (1,3,9): eos[1]=True
            if frame in (4,5): eos[0]=True
            f.logical_or_(eos)
            r.note_eos(eos,frame)
            if frame in (2,4,6,10):
                done=r.advance(tg,frame,f,logits,hidden,history,current)
                if frame==2:
                    self.assertEqual(r.owner,[0,2])
                    self.assertTrue(torch.equal(tg.cache.layers[0].keys[1,0,:width,0],torch.full((width,),2.)))
                    self.assertFalse(tg.mask[1,0,0,width:].any())
                    self.assertEqual(tg.mask[1,0,0,:width].tolist(),[False,True,True,True])
                    self.assertEqual(int(tg.rope_deltas[1,0]),2)
                    self.assertEqual(float(logits[1,0,0]),20.)
                    self.assertEqual(float(current[1,0,0]),20.)
                    self.assertFalse(history[1].any())
                if frame==4:
                    self.assertEqual(r.owner,[3,4])
                    self.assertEqual(tg.packs,[[2.,3.],[4.,4.]])
                if done: break
        r.finalize(frame)
        self.assertEqual(r.next,3)
        self.assertEqual(r.starts,[(0,0),(1,0),(1,2),(0,4),(1,4)])
        self.assertEqual(r.ends,[4,1,3,5,8])  # exact EOS at cap accepted; late EOS rejected.
        self.assertEqual(r.incomplete,[4])
        self.assertEqual(r.collect(values,-1).tolist(),[[0,0,0,0],[1,-1,-1,-1],[2,-1,-1,-1],
                                                      [3,-1,-1,-1],[4,4,4,4]])

    def test_long_to_short_tier_uses_local_position(self):
        from novel_tts.engines.graph_tiers import LanePositions,select_capacity
        lanes=LanePositions(2,70,900)
        self.assertEqual(select_capacity(lanes.max_position(500),(256,512,768,1024),1024),768)
        lanes.checkpoint([True,True],[0,1],500)
        self.assertEqual(lanes.max_position(500),70)
        self.assertEqual(select_capacity(lanes.max_position(500),(256,512,768,1024),1024),256)
        self.assertEqual(select_capacity(256,(256,512),1024),512)

if __name__=="__main__":
    unittest.main()


"""Exclusive GPU rolling-refill greedy correctness diagnostic, synthetic text/code only."""
import argparse,hashlib,json,os,sys,time,traceback
from pathlib import Path
from unittest.mock import patch
from benchmark_long_rtf import guard, env_setup, save_json, fixtures

def main():
    p=argparse.ArgumentParser();p.add_argument('--folder',type=Path,required=True)
    p.add_argument('--confirm-offline',action='store_true');p.add_argument('--width',type=int,default=8)
    a=p.parse_args();assert a.confirm_offline
    folder=guard(a.folder)
    a.refill_queue_batches=4;a.codec_batch_size=8;a.async_qc=1;a.queue_items=None;a.queue_mib=None
    a.fixture_count=96;a.variants=1;a.flag=[]
    env_setup(folder,a)
    os.environ.update(NOVEL_TTS_BATCH_SIZE=str(a.width),NOVEL_TTS_CROSS_WINDOW_REFILL='1',
                      NOVEL_TTS_GREEDY='1',NOVEL_TTS_WARMUP_SYNTH='0')
    import numpy as np,torch
    from novel_tts.engines import qwen3tts as q,qwen3tts_graph as g,qwen3tts_stream as st,registry,lifecycle
    from novel_tts.assets.model import VoiceAsset
    from novel_tts.services.sampling import SamplingParams
    from novel_tts.engines.vram_budget import reserve_bytes
    free,total=torch.cuda.mem_get_info();assert free>=reserve_bytes(total)+5*1024**3
    params=SamplingParams.defaults();kw={**q._generation_kwargs(params),'do_sample':False,'subtalker_dosample':False,'repetition_penalty':1.0}
    assert not kw['do_sample'] and not kw['subtalker_dosample'],kw
    # Three same-width packs with varying padding, all <= about 10 Chinese chars.
    # No corpus IO. Natural EOS is measured; capped rows never count as successful.
    short=sorted({s for s in fixtures() if 2<=len(s)<=10},key=lambda x:(len(x),x))
    n=3*a.width; chosen=[short[(i*17)%len(short)] for i in range(n)]
    voice=VoiceAsset('v_rolling_greedy','Synthetic diagnostic voice','preset',engine_hint='qwen3tts',
                   design={'speaker':'Vivian'},content_hash=hashlib.sha256(b'rolling-greedy').hexdigest())
    jobs=[(s,voice) for s in chosen];report=dict(width=a.width,n=n,lengths=list(map(len,chosen)),kwargs=kw)
    base={};btrace={};strace={};scodes={};scaptured={};deliveries=[];statuses={};eos_id=0
    engine=registry.get_engine('qwen3tts')
    def hold(x):return x.detach().clone()
    try:
        with lifecycle.task(),torch.no_grad():
            model=engine._load('custom');runner=q._talker_of(model)._novel_tts_graph
            eos_id=int(runner.talker.config.codec_eos_token_id)
            # Independent ordinary batches, same inputs and pack width, no refill.
            for offset in range(0,n,a.width):
                data=st._prepare_pack(q,g,model,jobs,offset,a.width,kw)
                def trace(frame,refill,logits,hidden,finished):
                    if frame<2:
                        for i in range(a.width):btrace[(offset+i,frame)]=(hold(logits[i]),hold(hidden[i]))
                runner.diagnostic_trace=trace;runner.real_count=a.width;runner._allow_partial_eos=True;runner._partial_missing=None
                try:
                    q._apply_seed(params)
                    runner.generate(data.embeds,data.mask,data.trailing,data.pad,**data.kwargs)
                    frames=torch.stack(runner.last_codes,dim=1).cpu()
                    for i in range(a.width):base[offset+i]=frames[i].clone()
                finally:
                    runner.diagnostic_trace=None;runner.real_count=None;runner._allow_partial_eos=False;runner._partial_missing=None
                    runner.last_codes=[]
                del data,frames
            torch.cuda.synchronize();print('GREEDY BASE READY',flush=True)
            def stream_trace(phase,frame,lanes,logits,hidden,codes):
                for i,lane in enumerate(lanes):
                    if lane is None:continue
                    local=frame-lane.start
                    if local>=lane.limit:continue
                    if phase=='before' and local<2:
                        strace[lane.ordinal,local]=(hold(logits[i]),hold(hidden[i]))
                    if phase=='after':scodes.setdefault(lane.ordinal,[]).append(hold(codes[i]))
            runner.stream_diagnostic_trace=stream_trace
            def capture_decode(self,items):
                for i,c in items:scaptured[i]=c.detach().cpu().clone()
                return {i:np.empty(0,np.float32) for i,c in items},{}
            def delivered(rows,elapsed_ms):
                ids=[i for i,w,e in rows];assert not set(ids)&statuses.keys()
                deliveries.append(ids)
                for i,w,e in rows:statuses[i]=None if e is None else type(e).__name__
            try:
                with patch.object(st._Roller,'_decode',new=capture_decode),patch.object(q,'_generation_kwargs',return_value=kw):
                    res=engine.synthesize_batch_stream(jobs,sampling=params,batch_size=a.width,
                        should_stop_admission=lambda:False,on_results=delivered,before_decode=lambda ids:None)
                report['result']=res.__dict__;assert res.admitted==res.emitted==n
            finally:runner.stream_diagnostic_trace=None
            def diff(a,b):
                x=a.float().flatten();y=b.float().flatten()
                return dict(max_abs=float((x-y).abs().max()),argmax_match=bool(x.argmax()==y.argmax()),
                            cosine=float(torch.nn.functional.cosine_similarity(x,y,dim=0)))
            def trim(c,cap):
                c=c[:cap]; e=(c[:,0]==eos_id).nonzero().flatten()
                return (c[:int(e[0])],True) if len(e) else (c,False)
            rows=[]
            for j in range(n):
                b,be=trim(base[j],q._max_new_tokens(jobs[j][0]));s,se=trim(torch.stack(scodes[j]).cpu(),q._max_new_tokens(jobs[j][0]))
                m=min(len(b),len(s));bad=(b[:m]!=s[:m]).nonzero()
                result=dict(index=j,baseline_frames=len(b),stream_frames=len(s),baseline_eos=be,stream_eos=se,
                     common_prefix_equal=not bool(len(bad)),first_diff=bad[0].tolist() if len(bad) else None,
                     exact=bool(be==se and torch.equal(b,s)),callback_status=statuses[j],
                     callback_codes_match=bool(torch.equal(s,scaptured[j])) if se and len(s) else None,
                     base_sha256=hashlib.sha256(b.numpy().tobytes()).hexdigest(),stream_sha256=hashlib.sha256(s.numpy().tobytes()).hexdigest())
                for k in range(2):
                    if (j,k) in btrace and (j,k) in strace:
                        x,h=btrace[j,k];y,v=strace[j,k];result[f'frame{k}']=dict(logits=diff(x,y),hidden=diff(h,v))
                rows.append(result)
            report.update(rows=rows,deliveries=deliveries,exact=sum(r['exact'] for r in rows),
                baseline_eos=sum(r['baseline_eos'] for r in rows),stream_eos=sum(r['stream_eos'] for r in rows),
                complete_exact=sum(r['exact'] and r['baseline_eos'] and r['stream_eos'] for r in rows),
                max_first_logit_delta=max(r['frame0']['logits']['max_abs'] for r in rows),
                max_second_logit_delta=max(r['frame1']['logits']['max_abs'] for r in rows if 'frame1' in r),
                peak_reserved_mib=torch.cuda.max_memory_reserved()//2**20,
                free_after_mib=torch.cuda.mem_get_info()[0]//2**20)
    except BaseException as e:report.update(error=repr(e),traceback=traceback.format_exc());raise
    finally:
        save_json(folder/'greedy-report.json',report)
        print('GREEDY '+json.dumps({k:v for k,v in report.items() if k not in ('rows','traceback')},default=str),flush=True)
        print('REPORT '+str(folder/'greedy-report.json'),flush=True)

if __name__=='__main__':main()

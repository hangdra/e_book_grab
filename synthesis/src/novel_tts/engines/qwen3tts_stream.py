"""Opt-in CustomVoice rolling refill using the existing talker/subtalker graphs.

The caller owns the model lease for the entire session. Prompt preparation,
AR, ready prefill and audio decode all use that one GPU owner. No global
vendor monkeypatch or whole-corpus embeddings/hidden-state tensor is retained.
"""
from contextlib import contextmanager
from dataclasses import dataclass
import time
from typing import Any

from . import performance
from .refill_windows import StreamUnavailable
from .refill_stream import StreamState
from .vram_budget import MIB, reserve_bytes


@dataclass
class PreparedInputs:
    embeds: Any
    mask: Any
    trailing: Any
    pad: Any
    kwargs: dict


class _PrepareOnly(Exception):
    """Private sentinel carrying the vendor's exact pre-generation arguments."""
    def __init__(self,payload):
        self.payload=payload
        super().__init__("prepared prompt only")


def capture_vendor_prepared(talker,invoke):
    """Intercept only this leased instance's generate entry, restore on exit.

    The vendor's tokenizer, speaker/language formatting and embedding code
    remain the authority. No sampling or decoder executes in this call.
    """
    old=talker.generate
    was_local="generate" in vars(talker)
    def prepared(inputs_embeds,attention_mask,trailing_text_hidden,tts_pad_embed,**kwargs):
        raise _PrepareOnly(PreparedInputs(inputs_embeds,attention_mask,trailing_text_hidden,
                                          tts_pad_embed,dict(kwargs)))
    setattr(talker,"generate",prepared)
    result=None
    try:
        try:
            invoke()
        except _PrepareOnly as exc:
            result=exc.payload
            # The traceback contains all temporary vendor tensors; do not retain
            # it, especially when preparing successive packs.
            exc.__traceback__=None
    finally:
        if was_local:
            talker.generate=old
        else:
            delattr(talker,"generate")
    if result is None:
        raise RuntimeError("vendor did not enter prepare-only talker call")
    return result


@dataclass
class _Ready:
    start: int
    count: int
    width: int
    limits: tuple
    mask: Any
    trailing: Any
    hidden: Any
    logits: Any
    delta: Any
    taken: int=0


# Existing decoder budget 320 frames is empirically ~1-2 GiB workspace.
# This is a conservative admission estimate, not a claim of exact allocator peaks.
_MIN_CODEC_WORKSPACE=2*1024*MIB


def _sampling_key(kwargs,n_groups):
    return (n_groups,bool(kwargs.get("do_sample",True)),kwargs.get("top_k",50),
        kwargs.get("top_p",1.0),kwargs.get("temperature",0.9),
        float(kwargs.get("repetition_penalty",1.05)),
        bool(kwargs.get("subtalker_dosample",True)),kwargs.get("subtalker_top_k",50),
        kwargs.get("subtalker_top_p",1.0),kwargs.get("subtalker_temperature",0.9))


@contextmanager
def _isolated_mask(g):
    prior=g._MASK_HOLDER["mask"]
    g._MASK_HOLDER["mask"]=None
    try:
        yield
    finally:
        g._MASK_HOLDER["mask"]=prior


def _room(torch,extra=0):
    free,total=torch.cuda.mem_get_info()
    return free>=reserve_bytes(total)+max(0,int(extra))


def _prepare_pack(q,g,model,jobs,start,count,kwargs):
    texts=[jobs[i][0] for i in range(start,start+count)]
    voices=[jobs[i][1] for i in range(start,start+count)]
    with performance.engine_stage("stream_prepare"),_isolated_mask(g):
        prepared=capture_vendor_prepared(model.model.talker,lambda:
            model.generate_custom_voice(text=texts,
                speaker=[v.design["speaker"] for v in voices],
                language=["Chinese"]*count,
                instruct=[(v.design or {}).get("instruct") or "" for v in voices]
                    if any((v.design or {}).get("instruct") for v in voices) else None,
                non_streaming_mode=True,max_new_tokens=max(q._max_new_tokens(t) for t in texts),
                **kwargs))
    if (prepared.embeds.ndim!=3 or prepared.embeds.shape[0]!=count
            or prepared.mask.ndim!=2 or prepared.mask.shape!=prepared.embeds.shape[:2]
            or prepared.trailing.ndim!=3 or prepared.trailing.shape[0]!=count
            or prepared.trailing.shape[-1]!=prepared.embeds.shape[-1]
            or not prepared.embeds.is_cuda):
        raise StreamUnavailable("unsupported prepared prompt tensor shape")
    return prepared


def _graph_setup(q,g,torch,runner,initial,batch,overall_limit):
    length=int(initial.embeds.shape[1])
    with performance.engine_stage("graph_setup"):
        tg,sg=runner._graphs(batch,length+min(overall_limit,512)+4)
        scratch_bytes=batch*length*runner.kv_bytes_per_frame
        # Live KV is already allocated. Reserve one next-pack scratch, output code
        # buffers and a bounded codec workspace before accepting even the first row.
        output_bytes=batch*(tg.max_len+1)*16*8*3
        room=lambda: (runner.total_graph_bytes()+g._EXTRA_GRAPH_RESERVE<=runner.max_graph_bytes
                     and _room(torch,g._EXTRA_GRAPH_RESERVE+scratch_bytes+output_bytes+_MIN_CODEC_WORKSPACE))
        if tg.max_len not in tg.lane_graphs:
            if not room():raise StreamUnavailable("no memory for rolling lane graph")
            tg.capture_lanes((tg.max_len,))
        key=_sampling_key(initial.kwargs,int(runner.talker.config.num_code_groups))
        frame_key=(key[0],key[6],key[7],key[8],key[9])
        if (key[0]!=16 or sg.frame_failed or not performance.enabled("full_sub")
                or g.os.environ.get("NOVEL_TTS_GRAPH_SUB","1")=="0"):
            raise StreamUnavailable("rolling refill requires manual 16-codebook full frame")
        if sg.frame_graph is None:
            if not room():raise StreamUnavailable("no memory for full sub frame")
            sg.capture_frame(tg.emb,frame_key)
        if sg.frame_graph is None or sg.frame_key!=frame_key:
            raise StreamUnavailable("full frame sampling configuration unavailable")
        short=performance.enabled("short_kv")
        if short:
            for size in g.planned_prefixes(tg.max_len,length,min(overall_limit,tg.max_len-length-2)):
                if size not in tg.lane_graphs and room():
                    tg.capture_lanes((size,))
        if not _room(torch,scratch_bytes+output_bytes+_MIN_CODEC_WORKSPACE):
            raise StreamUnavailable("rolling refill working memory unavailable")
        return tg,sg,key,short


class _Roller:
    def __init__(self,q,g,torch,model,runner,jobs,kwargs,tg,sg,key,short,initial,
                 speed,sample_rate,stop,on_results,before_decode,batch):
        self.q,self.g,self.torch=q,g,torch
        self.model,self.runner=model,runner
        self.jobs,self.kwargs=jobs,kwargs
        self.tg,self.sg,self.key,self.short=tg,sg,key,short
        self.speed,self.sample_rate=speed,sample_rate
        self.stop,self.on_results,self.before_decode=stop,on_results,before_decode
        self.batch=batch
        self.state=StreamState(len(jobs),batch,tg.max_len)
        self.device=tg.device
        self.max_frames=tg.max_len
        self.pending=[]                 # <= 2*B GPU code rows or error metadata
        self.pending_first_frame=None
        self.ready=None                 # one physical ready pack
        self.scratch=None
        self.scratch_width=0
        self.frame=0
        self.phase_started=time.perf_counter()
        self.interval=self.g._refill_eos_interval()
        self.monitor=performance.enabled("graph_metrics")
        self.pad=initial.pad
        self.trailing=initial.trailing.clone()
        self.ages=torch.zeros(batch,dtype=torch.long,device=self.device)
        self.widths=torch.full((batch,),int(initial.embeds.shape[1]),dtype=torch.long,device=self.device)
        self.limits=torch.tensor(self._limits(0,batch,int(initial.embeds.shape[1])),
                                 dtype=torch.long,device=self.device)
        self.finished=torch.zeros(batch,dtype=torch.bool,device=self.device)
        self.eos_ends=torch.full((batch,),-1,dtype=torch.long,device=self.device)
        self.rows=torch.arange(batch,device=self.device)
        # One extra sink position prevents inactive lanes clobbering valid code 0
        # after EOS and before its next host checkpoint.
        self.codes=torch.empty((batch,self.max_frames+1,16),device=self.device,dtype=torch.long)
        with performance.engine_stage("prefill_initial"):
            self.hidden=tg.prefill(initial.embeds,initial.mask)[:,-1:]
            self.logits=runner.talker.codec_head(self.hidden)
        self.history=None
        if key[1] and key[5]>1.000001:
            self.history=torch.zeros((batch,self.logits.shape[-1]),dtype=torch.bool,device=self.device)
        self.state.admit(range(batch),int(initial.embeds.shape[1]),
                         self._limits(0,batch,int(initial.embeds.shape[1])),0)
        self.embed_in=runner.talker.get_input_embeddings()
        self.eos_id=int(getattr(runner.talker.config,"codec_eos_token_id",2150))
        self.events=[]
        self.last_record_frames=0
        self.last_record_slots=0
        self.last_record_valid=0
        self.last_record_refilled=0
        self.last_record_tail=0
        self.last_record_admitted=0
        self.last_record_wait=0
        self.tiers={}
        self.eos_checks=0
        self.eos_sync_ms=0.
        self.loop_sec=0.

    def _limits(self,start,count,width):
        return tuple(max(0,min(self.q._max_new_tokens(self.jobs[i][0]),self.tg.max_len-width-2))
                     for i in range(start,start+count))

    def _check_stop(self):
        if self.stop is not None and self.stop():
            self.state.stop_admission("stop_admission")
            self.ready=None
            self.scratch=None
            self.scratch_width=0

    def _prepare_ready(self):
        # Ready pack only starts at next unadmitted ordinal. It may be discarded
        # on stop without treating any of its rows as admitted or failed.
        self._check_stop()
        if self.ready is not None or not self.state.accepting:return
        q,g,torch=self.q,self.g,self.torch
        start=self.state.admitted
        count=min(self.batch,len(self.jobs)-start)
        if not _room(torch,_MIN_CODEC_WORKSPACE):
            self.state.stop_admission("ready_vram")
            return
        try:
            p=_prepare_pack(q,g,self.model,self.jobs,start,count,self.kwargs)
        except StreamUnavailable:
            self.state.stop_admission("ready_prompt_shape")
            return
        width=int(p.embeds.shape[1])
        limits=self._limits(start,count,width)
        if (_sampling_key(p.kwargs,self.key[0])!=self.key
                or p.trailing.shape[1:]!=self.trailing.shape[1:]
                or p.pad.shape!=self.pad.shape
                or p.pad.dtype!=self.pad.dtype
                or min(limits,default=0)<8
                or width+min(max(self.q._max_new_tokens(self.jobs[i][0]) for i in range(start,start+count)),512)+4>self.tg.max_len):
            self.state.stop_admission("ready_capacity")
            return
        # Padded scratch prefill has physical B width but no dummy admission.
        needed=self.batch*width*self.runner.kv_bytes_per_frame
        if width!=self.scratch_width:
            # The vendor's static-cache prefill mask is sized to the exact
            # prompt width. Do not reuse a larger stale scratch shape.
            self.scratch=None
            self.scratch_width=0
        extra=needed if self.scratch is None else 0
        if not _room(torch,_MIN_CODEC_WORKSPACE+extra):
            self.state.stop_admission("ready_vram")
            return
        def pad_batch(x):
            return x if count==self.batch else torch.cat(
                (x,x[-1:].expand(self.batch-count,*x.shape[1:])),dim=0)
        with performance.engine_stage("prefill_ready"),_isolated_mask(g):
            em=pad_batch(p.embeds)
            mask=pad_batch(p.mask)
            self.scratch,hidden,delta=self.tg.prefill_ready(em,mask,self.scratch)
            logits=self.runner.talker.codec_head(hidden)
        self.scratch_width=max(width,self.scratch_width)
        self.ready=_Ready(start,count,width,limits,mask.bool(),p.trailing,hidden,logits,delta)
        if not _room(torch,_MIN_CODEC_WORKSPACE):
            self.state.stop_admission("ready_vram")
            self.ready=None
            self.scratch=None
            self.scratch_width=0

    def _fill(self):
        self._check_stop()
        while self.state.accepting and self.state.empty_rows():
            if self.ready is None:self._prepare_ready()
            if self.ready is None or not self.state.accepting:break
            r=self.ready
            take=min(len(self.state.empty_rows()),r.count-r.taken)
            rows=self.state.empty_rows()[:take]
            if r.start+r.taken!=self.state.admitted:
                raise RuntimeError("prepared pack admission frontier mismatch")
            # Always validate current reserve immediately before changing lane owners.
            if not _room(self.torch,_MIN_CODEC_WORKSPACE):
                self.state.stop_admission("admission_vram")
                self.ready=None
                self.scratch=None
                self.scratch_width=0
                return
            t=self.torch
            ids=t.tensor(rows,device=self.device)
            src=slice(r.taken,r.taken+take)
            for live,staged in zip(self.tg.cache.layers,self.scratch.layers):
                live.keys[:,:,:r.width].index_copy_(0,ids,staged.keys[src,:,:r.width])
                live.values[:,:,:r.width].index_copy_(0,ids,staged.values[src,:,:r.width])
            self.tg.mask.index_fill_(0,ids,False)
            self.tg.mask[:,0,0,:r.width].index_copy_(0,ids,r.mask[src])
            self.tg.rope_deltas.index_copy_(0,ids,r.delta[src])
            self.logits.index_copy_(0,ids,r.logits[src])
            self.hidden.index_copy_(0,ids,r.hidden[src])
            self.trailing.index_copy_(0,ids,r.trailing[src])
            if self.history is not None:self.history.index_fill_(0,ids,False)
            self.finished.index_fill_(0,ids,False)
            self.eos_ends.index_fill_(0,ids,-1)
            self.ages.index_fill_(0,ids,self.frame)
            self.widths.index_fill_(0,ids,r.width)
            self.limits.index_copy_(0,ids,t.tensor(r.limits[src],dtype=t.long,device=self.device))
            self.state.admit(rows,r.width,r.limits[src],self.frame)
            r.taken+=take
            if r.taken==r.count:self.ready=None
        # When the previous pack is exhausted, prepare one next pack *before*
        # the following EOS boundary, even if all lanes are presently occupied.
        if self.state.accepting and self.ready is None:self._prepare_ready()

    def _step(self):
        t,g=self.torch,self.g
        local=self.frame-self.ages
        active=(~self.finished)&(local<self.limits)
        events=None
        if self.monitor and self.frame%16==7:
            events=[t.cuda.Event(enable_timing=True) for _ in range(5)]
            events[0].record()
        diagnostic=getattr(self.runner,"stream_diagnostic_trace",None)
        if diagnostic is not None:
            diagnostic("before",self.frame,tuple(self.state.lanes),self.logits,self.hidden,None)
        code0=g._sample(self.logits,self.key[1],self.key[2],self.key[3],self.key[4],
                        repetition_penalty=self.key[5],history=self.history)
        if events:events[1].record()
        first=self.embed_in(code0)
        code,frame_embed=self.sg.replay_frame(self.hidden,first,code0)
        if events:events[2].record()
        tw=self.trailing.shape[1]
        if tw:
            idx=local.clamp(min=0,max=tw-1).view(-1,1,1).expand(-1,1,self.trailing.shape[-1])
            tr=self.trailing.gather(1,idx)
            frame_embed=frame_embed+t.where((local<tw).view(-1,1,1),tr,self.pad)
        else:
            frame_embed=frame_embed+self.pad
        if events:events[3].record()
        self.logits,self.hidden=self.tg.lane_step(frame_embed,self.frame,
            self.ages-self.widths,self.short,active=active,
            max_position=self.state.max_position(self.frame))
        if events:
            events[4].record()
            self.events.append(events)
        tier=self.tg.last_replay_capacity
        self.tiers[tier]=self.tiers.get(tier,0)+1
        # Active rows write their own local frame; inactive ones use a safe sink.
        write=t.where(active,local,t.full_like(local,self.max_frames))
        self.codes[self.rows,write]=code
        if diagnostic is not None:
            # Only isolated validation enables this hook; callers must clone
            # anything they keep, as the graph's outputs are fixed buffers.
            diagnostic("after",self.frame,tuple(self.state.lanes),self.logits,self.hidden,code)
        if self.history is not None:self.history.scatter_(1,code0,True)
        eos=(code0.view(-1)==self.eos_id)&active
        self.finished|=eos
        self.frame+=1
        valid=(self.frame>self.ages)&(self.frame<=self.ages+self.limits)
        self.eos_ends.copy_(t.where(eos&valid&self.eos_ends.lt(0),self.frame,self.eos_ends))

    def _close_eos(self):
        t=self.torch
        expired=self.finished|(self.ages+self.limits<=self.frame)
        tick=time.perf_counter()
        flags,ends=t.stack((expired.long(),self.eos_ends)).tolist()
        self.eos_sync_ms+=(time.perf_counter()-tick)*1000
        self.eos_checks+=1
        closed=self.state.checkpoint(self.frame,flags,ends)
        self.finished.logical_or_(expired)
        for row in closed:
            if not row.natural_eos:
                performance.count(generation_cap_hits=1)
                error=self.g.GraphIncompleteError((row.ordinal,),row.limit)
                error.requested_limit=int(self.q._max_new_tokens(self.jobs[row.ordinal][0]))
                error.full_budget_recovery=row.limit < error.requested_limit
                self.pending.append((row.ordinal,None,error))
            elif row.frames==0:
                from ..services import quality
                error=quality.QualityError("natural EOS without audio",
                    quality.QualityReport(ok=False,issues=["empty_audio"],metrics={}))
                self.pending.append((row.ordinal,None,error))
            else:
                # Snapshot exact valid codes, excluding the EOS frame, before
                # lane reuse. Never keep the global hidden states.
                self.pending.append((row.ordinal,self.codes[row.row,:row.frames].clone(),None))
        if self.pending and self.pending_first_frame is None:
            self.pending_first_frame=self.frame
        if len(self.pending)>2*self.batch:
            raise RuntimeError("rolling codes exceeded two physical batches")

    def _decode(self,items):
        """Actual decoder with one GPU owner and the existing frame budget."""
        q,g,t=self.q,self.g,self.torch
        tok=self.model.model.speech_tokenizer
        if not items:return {},{}
        budget=int(tok._novel_tts_codec_budget)
        encoded=[{"audio_codes":codes} for _,codes in items]
        plan=q._codec_plan(encoded,budget,performance.enabled("codec_sort"))
        padded=max((max(q._codes_frames(encoded[i]) for i in group)*len(group)
                    for group in plan),default=0)
        # The existing 320-frame route uses ~1-2 GiB temporary workspace.
        # Estimate extra live-Graph decoder workspace based on the actual group.
        workspace=max(_MIN_CODEC_WORKSPACE,int(padded*(_MIN_CODEC_WORKSPACE/320)))
        if not _room(t,workspace):
            q._release_cuda_cache()
        if not _room(t,workspace):
            raise MemoryError("rolling decoder cannot retain 15% VRAM headroom")
        codec_model=tok.model
        old=codec_model.decode
        local="decode" in vars(codec_model)
        samples=[]
        sizes={}
        model_wall=0.
        padded_frames=0
        copies=0
        d2h_bytes=0
        def measured(*args,**kwargs):
            nonlocal model_wall,padded_frames,copies,d2h_bytes
            codes=args[0] if args else kwargs.get("audio_codes")
            size=int(codes.shape[0]);width=int(codes.shape[1])
            sizes[size]=sizes.get(size,0)+1
            padded_frames+=size*width
            # Check every actual microbatch, including a >320 single lane.
            needed=max(_MIN_CODEC_WORKSPACE,int(size*width*(_MIN_CODEC_WORKSPACE/320)))
            if not _room(t,needed):
                q._release_cuda_cache()
                if not _room(t,needed):
                    raise MemoryError("rolling codec microbatch exceeds memory reserve")
            event=None
            if self.monitor and getattr(codes,"is_cuda",False):
                event=(t.cuda.Event(enable_timing=True),t.cuda.Event(enable_timing=True))
                event[0].record()
            tick=time.perf_counter()
            result=old(*args,**kwargs)
            model_wall+=(time.perf_counter()-tick)*1000
            if event:
                event[1].record();samples.append(event)
            for wave in getattr(result,"audio_values",()):
                if getattr(wave,"is_cuda",False):
                    copies+=1;d2h_bytes+=int(wave.numel())*4
            return result
        # Temporary bound-instance measurement/guard inside the exclusive lease.
        codec_model.decode=measured
        tick=time.perf_counter()
        try:
            with performance.engine_stage("codec_decode"),_isolated_mask(g):
                waves,sr=tok.decode(encoded)
        finally:
            if local:codec_model.decode=old
            else:del codec_model.decode
        wall=time.perf_counter()-tick
        if len(waves)!=len(items) or sr<=0:
            raise RuntimeError("rolling decoder returned invalid row cardinality")
        if not _room(t):
            q._release_cuda_cache()
            if not _room(t):
                raise MemoryError("rolling codec exceeded driver VRAM reserve")
        ready=[(a,b) for a,b in samples if b.query()]
        info=dict(groups=sum(sizes.values()),items=len(items),
            valid_frames=sum(q._codes_frames(x) for x in encoded),padded_frames=padded_frames,
            frame_budget=budget,max_batch=max(sizes,default=0),
            d2h_bytes=d2h_bytes,d2h_copies=copies,
            model_host_ms=model_wall,tokenizer_wall_ms=wall*1000,
            cuda_ms=sum(a.elapsed_time(b) for a,b in ready),
            cuda_samples=len(ready),cuda_expected=len(samples),
            audio_sec=sum(len(w) for w in waves)/sr,rate=sr,group_sizes=sizes)
        with performance.engine_stage("pcm_postprocess"):
            import numpy as np
            # Independent CPU arrays, same engine post-processing as old path;
            # QC worker can acquire/freeze them without retaining GPU tensors.
            result={idx:self.engine_post(np.asarray(w,dtype=np.float32),int(sr),
                                         self.sample_rate,self.speed)
                    for (idx,_),w in zip(items,waves)}
        return result,info

    def _record(self,rows,elapsed,codec):
        p=performance;s=self.state
        audio=sum(len(w) for _,w,error in rows if w is not None and error is None)/self.sample_rate
        frames=self.frame-self.last_record_frames
        valid=s.valid_frames-self.last_record_valid
        slots=s.slot_frames-self.last_record_slots
        graph=None
        if frames>0:
            ready=[e for e in self.events if e[-1].query()]
            terms={name:sum(e[i].elapsed_time(e[i+1]) for e in ready)
                   for i,name in enumerate(("sample","sub","assembly","talk"))}
            graph=dict(batch=self.batch,frames=frames,useful=valid,loop_sec=self.loop_sec,
                event_samples=len(ready),replayed=True,full_sub=True,
                kv_tier_frames=dict(self.tiers),
                prefix_frames=sum(n for size,n in self.tiers.items() if size<self.tg.max_len),
                kv_slot_frames=slots,kv_valid_audio_frames=valid,kv_real_count_known=True,
                refilled=s.refilled-self.last_record_refilled,
                refill_logical_count=s.admitted-self.last_record_admitted,
                refill_wait_frames=s.refill_wait_frames-self.last_record_wait,
                refill_tail_slot_frames=s.tail_slot_frames-self.last_record_tail,
                eos_checks=self.eos_checks,eos_sync_ms=self.eos_sync_ms,
                refill_eos_interval=self.interval,**terms)
        # A final second decoder delivery can have zero new AR steps. Its codec
        # statistics still matter; zero frames/slots and replayed=False must not
        # inflate Graph hit/full-batch statistics.
        if graph is None and codec:
            graph=dict(batch=self.batch,frames=0,useful=0,replayed=False,full_sub=False,
                       sample=0.,sub=0.,assembly=0.,talk=0.,event_samples=0,loop_sec=0.)
        if codec:
            p.engine_codec(codec["group_sizes"],**{k:v for k,v in codec.items() if k in {
                "groups","items","valid_frames","padded_frames","frame_budget","max_batch",
                "d2h_bytes","d2h_copies","model_host_ms","tokenizer_wall_ms","cuda_ms","cuda_samples","cuda_expected"}})
            if graph is not None:
                graph.update(codec_skipped=0,codec_batches=codec["groups"],codec_items=codec["items"],
                    codec_valid_frames=codec["valid_frames"],codec_padded_frames=codec["padded_frames"],
                    codec_device="cuda",codec_frame_budget=codec["frame_budget"],codec_max_batch=codec["max_batch"],
                    codec_d2h_bytes=codec["d2h_bytes"],codec_d2h_copies=codec["d2h_copies"],
                    codec_cuda_ms=codec["cuda_ms"],codec_cuda_event_samples=codec["cuda_samples"],
                    codec_cuda_event_expected=codec["cuda_expected"],decode_sec=codec["tokenizer_wall_ms"]/1000,
                    codec_audio_sec=codec["audio_sec"],codec_real_audio_sec=audio)
        p.record(len(rows),elapsed,audio,graph)
        self.last_record_frames=self.frame
        self.last_record_slots=s.slot_frames
        self.last_record_valid=s.valid_frames
        self.last_record_refilled=s.refilled
        self.last_record_admitted=s.admitted
        self.last_record_tail=s.tail_slot_frames
        self.last_record_wait=s.refill_wait_frames
        self.events.clear()
        self.tiers.clear()
        self.eos_checks=0;self.eos_sync_ms=0.;self.loop_sec=0.

    def _flush(self,count):
        selected=self.pending[:count]
        valid=[(i,codes) for i,codes,error in selected if codes is not None and error is None]
        cancel=None;delivered=False
        try:
            if valid and self.before_decode is not None:
                tick=time.perf_counter()
                try:cancel=self.before_decode(tuple(i for i,_ in valid))
                finally:self.phase_started+=time.perf_counter()-tick
            pcm,codec=self._decode(valid)
            rows=[(i,pcm.get(i),error) for i,codes,error in selected]
            if any(error is None and w is None for _,w,error in rows):
                raise RuntimeError("completed rolling row without PCM")
            elapsed=max(0.,time.perf_counter()-self.phase_started)
            self._record(rows,elapsed,codec)
            # Drop GPU code snapshots before potentially blocking on CPU delivery.
            del self.pending[:count]
            if not self.pending:self.pending_first_frame=None
            del valid,selected,pcm
            self.on_results(rows,elapsed*1000)
            self.state.emitted_rows([i for i,_,_ in rows])
            delivered=True
        finally:
            if not delivered and callable(cancel):
                cancel()
            self.phase_started=time.perf_counter()

    def run(self,post):
        self.engine_post=post
        # One ahead-ready pack while the initial physical slots are live.
        performance.count(refill_requested=self.batch,refill_admitted=self.batch)
        self._prepare_ready()
        while any(x is not None for x in self.state.lanes):
            tick=time.perf_counter()
            with performance.engine_stage("autoregression"):
                for _ in range(self.interval):self._step()
                self._close_eos()
            self.loop_sec+=time.perf_counter()-tick
            previous=self.state.admitted
            # A long session must notice external applications changing driver
            # headroom even during a run of very long lanes. This is one host
            # budget check every 64-ish frames, no CUDA synchronization or poll
            # per frame. Existing active slots still drain; no new admission.
            if self.frame % max(self.interval,64//self.interval*self.interval)==0 and not _room(self.torch):
                self.state.stop_admission("runtime_vram")
                self.ready=None;self.scratch=None;self.scratch_width=0
            # Fill immediately after saving codes. Decoding below uses the same
            # sole GPU owner and never runs graph replay in parallel.
            self._fill()
            newly_admitted=self.state.admitted-previous
            if newly_admitted:
                performance.count(refill_requested=newly_admitted,refill_admitted=newly_admitted)
            # Prompt delivery, without forcing tiny per-sentence decoder launches:
            # flush at 16/B completed rows or when the oldest waits 64 AR steps.
            # Replenishment happened first; physical B never changes.
            if (len(self.pending)>=min(16,self.batch) or
                    self.pending_first_frame is not None and
                    self.frame-self.pending_first_frame>=64):
                self._flush(min(len(self.pending),self.batch))
            while len(self.pending)>=self.batch:self._flush(self.batch)
        # Final tail has no new admission. Deliver all genuine EOS and errors;
        # unadmitted suffix is deliberately not in the callback.
        while self.pending:self._flush(min(len(self.pending),self.batch))
        self.ready=None;self.scratch=None
        return self.state.result()


def generate_stream(q,model,runner,jobs,*,speed,sample_rate,params,batch,
                    should_stop_admission,on_results,before_decode,post,started=None):
    """Called under the exclusive Qwen model lease; only one new stream API."""
    import torch
    from . import qwen3tts_graph as g
    from .refill_windows import StreamResult
    if started is None:started=time.perf_counter()
    if should_stop_admission is not None and should_stop_admission():
        return StreamResult(0,0,True,"stop_admission")
    if (runner._disabled or getattr(runner,"refill_width",None) is not None
            or runner.backend!="manual" or len(jobs)<=batch or batch<=1
            or not performance.enabled("incremental_penalty")
            or not performance.enabled("full_sub")
            or g.os.environ.get("NOVEL_TTS_GRAPH_TALKER","1")=="0"
            or model.model.speech_tokenizer.model.get_model_type()!="qwen3_tts_tokenizer_12hz"
            or not getattr(model.model.speech_tokenizer,"_novel_tts_codec_limit",False)
            or int(model.model.speech_tokenizer._novel_tts_codec_budget)>320):
        raise StreamUnavailable("unsupported rolling Graph/decoder configuration")
    kwargs=q._generation_kwargs(params)
    upper=max(q._max_new_tokens(jobs[i][0]) for i in range(len(jobs)))
    if not _room(torch,_MIN_CODEC_WORKSPACE):
        raise StreamUnavailable("insufficient rolling inference headroom")
    prior_mask=g._MASK_HOLDER["mask"]
    try:
        with torch.no_grad():
            try:
                first=_prepare_pack(q,g,model,jobs,0,batch,kwargs)
                try:
                    tg,sg,key,short=_graph_setup(q,g,torch,runner,first,batch,upper)
                except (StreamUnavailable,g.GraphBudgetExceeded):
                    raise
                except Exception as exc:
                    # Capture fault before any admission: follow the existing
                    # install() safety semantics. Never retry in a poisoned stream.
                    runner.last_error=f"{type(exc).__name__}: {exc}"
                    runner._disabled=True
                    g._MASK_HOLDER["mask"]=None
                    prior_mask=None
                    g._uninstall_mask_patch()
                    setattr(runner.talker,g._MARK,False)
                    try:torch.cuda.synchronize()
                    except Exception:pass
                    try:capturing=bool(torch.cuda.is_current_stream_capturing())
                    except Exception:capturing=True
                    try:torch.cuda.empty_cache()
                    except Exception:pass
                    if capturing or g.os.environ.get("NOVEL_TTS_GRAPH_STRICT","0")=="1":
                        raise
                    raise StreamUnavailable("rolling graph capture failed before admission") from None
                if int(first.embeds.shape[1])+min(upper,512)+4>tg.max_len:
                    raise StreamUnavailable("initial prompt too long for rolling graph")
                if should_stop_admission is not None and should_stop_admission():
                    return StreamResult(0,0,True,"stop_admission")
            except g.GraphBudgetExceeded as exc:
                if getattr(exc,"pre_generation_admission",False):
                    raise StreamUnavailable("initial rolling graph admission declined") from None
                raise
            roll=_Roller(q,g,torch,model,runner,jobs,kwargs,tg,sg,key,short,first,
                         speed,sample_rate,should_stop_admission,on_results,before_decode,batch)
            del first
            roll.phase_started=started
            # No other StreamUnavailable is allowed to leave an admitted session.
            # The remaining resource-decline cases stop admission and drain.
            try:
                return roll.run(post)
            except StreamUnavailable as exc:
                raise RuntimeError("rolling session failed after admission") from exc
    finally:
        g._MASK_HOLDER["mask"]=prior_mask

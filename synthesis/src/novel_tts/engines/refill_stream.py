"""Bounded, CPU-only ownership ledger for a live continuous refill session.

Absolute frame numbers are host integers. Each physical lane owns one original
ordinal, its own prompt width/position and hard cap. No accumulated tensor
history or per-frame CPU synchronization is needed.
"""
from dataclasses import dataclass
from .refill_windows import StreamResult


@dataclass(frozen=True)
class Lane:
    ordinal: int
    start: int
    prompt: int
    limit: int


@dataclass(frozen=True)
class Closed:
    row: int
    ordinal: int
    frames: int
    limit: int
    natural_eos: bool


class StreamState:
    def __init__(self,total,width,capacity):
        if width<=0 or total<0 or capacity<=0:
            raise ValueError("invalid stream shape")
        self.total=int(total)
        self.width=int(width)
        self.capacity=int(capacity)
        self.lanes=[None]*self.width
        self.admitted=0
        self.emitted=0
        self.pending=set()
        self.reason=None
        self.slot_frames=0
        self.valid_frames=0
        self.checkpoint_frame=0
        self.refilled=0
        self.tail_slot_frames=0
        self.refill_wait_frames=0
        self.closed_at=[None]*self.width

    @property
    def accepting(self):
        return self.reason is None and self.admitted<self.total

    def stop_admission(self,reason):
        if self.reason is None and self.admitted<self.total:
            self.reason=str(reason)

    def empty_rows(self):
        return [i for i,slot in enumerate(self.lanes) if slot is None]

    def admit(self,rows,prompt_width,limits,frame):
        rows=list(rows);limits=list(limits)
        if (not self.accepting or len(rows)!=len(limits) or not rows
                or len(set(rows))!=len(rows) or self.admitted+len(rows)>self.total
                or frame!=self.checkpoint_frame):
            raise ValueError("non-contiguous stream admission")
        if prompt_width<1 or any(n<1 or prompt_width+n>=self.capacity for n in limits):
            raise ValueError("stream admission exceeds lane cache")
        if any(not 0<=row<self.width or self.lanes[row] is not None for row in rows):
            raise ValueError("cannot replace a live lane")
        out=[]
        for row,n in zip(rows,limits):
            ordinal=self.admitted
            self.admitted+=1
            self.lanes[row]=Lane(ordinal,frame,prompt_width,n)
            out.append(ordinal)
            if self.closed_at[row] is not None:
                self.refilled+=1
                self.refill_wait_frames+=max(0,frame-self.closed_at[row])
            self.closed_at[row]=None
        return tuple(out)

    def checkpoint(self,frame,expired,eos_ends):
        """Close only genuine EOS or hard-capped rows at the existing check boundary."""
        if frame<self.checkpoint_frame or len(expired)!=self.width or len(eos_ends)!=self.width:
            raise ValueError("invalid stream checkpoint")
        old=self.checkpoint_frame
        self.slot_frames+=(frame-old)*self.width
        closes=[]
        interval_tail=0
        for row,lane in enumerate(self.lanes):
            if lane is None:
                interval_tail+=frame-old
                continue
            eos=int(eos_ends[row])
            natural=lane.start<eos<=lane.start+lane.limit and eos<=frame
            capped=frame>=lane.start+lane.limit
            stop=bool(expired[row])
            if stop and not(natural or capped):
                raise RuntimeError("expired slot without EOS or cap")
            # The EOS frame itself never becomes audio. Count only each interval
            # before that position (even if a checkpoint observes it late).
            end=min(frame,lane.start+lane.limit,eos-1 if natural else frame)
            self.valid_frames+=max(0,end-max(old,lane.start))
            if stop or natural or capped:
                close_end=eos if natural else min(frame,lane.start+lane.limit)
                closes.append(Closed(row,lane.ordinal,max(0,close_end-lane.start-1) if natural else 0,
                                     lane.limit,natural))
                self.lanes[row]=None
                self.closed_at[row]=close_end
                self.pending.add(lane.ordinal)
                interval_tail+=max(0, frame-close_end)
        # Slot idleness is true tail only once no more original rows can enter.
        if not self.accepting:
            self.tail_slot_frames+=interval_tail
        self.checkpoint_frame=frame
        if len(self.pending)>2*self.width:
            raise RuntimeError("pending codec queue exceeded two physical batches")
        return closes

    def max_position(self,frame):
        positions=[lane.prompt+frame-lane.start for lane in self.lanes
                   if lane is not None and frame-lane.start<lane.limit]
        return max(positions,default=0)

    def emitted_rows(self,ids):
        ids=list(ids)
        if not ids or len(ids)>self.width or len(set(ids))!=len(ids) or not set(ids)<=self.pending:
            raise RuntimeError("duplicate/unadmitted or oversized encoded delivery")
        self.pending.difference_update(ids)
        self.emitted+=len(ids)

    def result(self):
        if any(x is not None for x in self.lanes) or self.pending or self.emitted!=self.admitted:
            raise RuntimeError("stream stopped without draining admitted ownership")
        if self.admitted<self.total and self.reason is None:
            raise RuntimeError("stream left an unadmitted suffix without a reason")
        return StreamResult(self.admitted,self.emitted,self.admitted<self.total,self.reason)

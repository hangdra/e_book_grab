"""One ordered CPU QC/delivery owner, at most two retained inference windows."""
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from contextvars import copy_context
from contextlib import nullcontext
import logging
import os
import threading
import time

import numpy as np

from ..engines import performance
from .checkpoint_adapter import _available_ram

_log=logging.getLogger(__name__)
_MIB=1024**2


def enabled():
    return os.environ.get("NOVEL_TTS_ASYNC_QC","1").strip().lower() not in {"0","false","off","no"}


def slow_limit_for_available_ram():
    """Same retained slow-PCM tiers in synchronous and async pipelines."""
    available=_available_ram()
    mib=available//_MIB if available is not None else 0
    return (128 if mib>=8192 else 64 if mib>=4096 else
            32 if mib>=2048 or available is None else 8)*_MIB


def slow_retry_has_ram(jobs,sample_rate,speed,engine_name):
    available=_available_ram()
    # A returned raw slow candidate is already QC-approved. If memory
    # cannot safely accommodate another trial, persist it, not risk OOM.
    required=max(512*_MIB,2*raw_window_reservation(jobs,sample_rate,speed,engine_name)+128*_MIB)
    return available is None or available>=required


def raw_window_reservation(jobs,sample_rate,speed,engine_name):
    """Conservative maximum output reservation; not a reduction of GPU batch
    or already allocated RAM. Qwen is limited to 1024 80ms frames.
    """
    if engine_name=="qwen3tts":
        # The official fallback can apply the largest cap in its physical
        # batch to every row. Reserve the whole window at its maximum cap,
        # not the sum of normal Graph per-row limits. This is a CPU RAM
        # admission bound only; the actual GPU scheduler/caps are unchanged.
        maximum=max((max(96,min(1024,len(text)*16)) for text,_ in jobs),default=0)
        seconds=len(jobs)*(maximum*0.08+0.16)
    else:
        seconds=sum(max(2.,len(text)*.75) for text,_ in jobs)
    return int(seconds*sample_rate*4/max(.05,min(1.,speed)))


class InsufficientWindowRAM(MemoryError):
    """A prospective next window alone exceeded the RAM admission bound."""


def adaptive_tail_ram_ok(reserved_bytes):
    available=_available_ram()
    required=max(512*_MIB,2*int(reserved_bytes)+128*_MIB)
    # Unknown headroom must never authorize the optional extra rows.
    return available is not None and available>=required


class OrderedQualityQueue:
    """The caller alone generates GPU results; this worker exclusively delivers
    a window at a time, FIFO. Only a bounded independent CPU snapshot crosses
    threads; it cannot mutate the GPU model, next seed or next window.
    """
    def __init__(self):
        self.executor=ThreadPoolExecutor(max_workers=1,thread_name_prefix="tts-quality")
        self.futures=deque()
        self.lock=threading.RLock()
        self.windows=self.parts=self.bytes=self.active=0
        self.slow_parts=self.slow_bytes=0
        self.reserved=self.returned=0
        self.slow_requested=0
        self.ram=None
        self.limit=64*_MIB
        self.ram_checked=-float("inf")
        self.recovery=0
        self.failed=None
        self.closed=False
        self._refresh(force=True)
        if self.ram is not None:
            mib=self.ram//_MIB
            self.limit=(256 if mib>=8192 else 128 if mib>=4096 else 64 if mib>=2048 else 16)*_MIB
        self.recovery=0
        self._report()

    def _refresh(self,force=False):
        now=time.monotonic()
        if not force and now-self.ram_checked<2:
            return
        self.ram_checked=now
        self.ram=_available_ram()
        mib=self.ram//_MIB if self.ram is not None else 0
        target=(256 if mib>=8192 else 128 if mib>=4096 else
                64 if mib>=2048 or self.ram is None else 16)*_MIB
        if target<self.limit:
            self.limit=target
            self.recovery=0
        elif target>self.limit:
            threshold={64:2048,128:4096,256:8192}[target//_MIB]
            self.recovery=self.recovery+1 if mib>=threshold+512 else 0
            if self.recovery>=3:
                self.limit=target
                self.recovery=0
        else:
            self.recovery=0

    @property
    def slow_limit(self):
        return min(128*_MIB,self.limit//2)

    def _report(self,**events):
        performance.qc_queue_state(pending_windows=self.windows,pending_parts=self.parts,
            pending_pcm_bytes=self.bytes,active_windows=self.active,window_limit=2,
            pcm_byte_limit=self.limit,ram_available_mib=None if self.ram is None else self.ram//_MIB,
            slow_parts=self.slow_parts,slow_pcm_bytes=self.slow_bytes,
            generation_reserved_bytes=self.reserved,returned_pcm_bytes=self.returned,**events)

    def candidates(self,parts,byte_count):
        with self.lock:
            self.slow_parts=parts
            self.slow_bytes=byte_count
            self._report()

    def slow_pressure(self):
        # RAM may have shrunk since the last delivery. Re-evaluate before a
        # new GPU launch, without blocking if the slow ownership is below cap.
        with self.lock:
            self._refresh()
            return self.slow_bytes>0 and self.slow_bytes>=self.slow_limit

    def take_slow_request(self):
        requested=self.slow_requested
        self.slow_requested=0
        return requested

    def _pop(self,kind):
        f=self.futures.popleft()
        blocking=not f.done()
        t=time.perf_counter()
        phase={"capacity":"qc_capacity_wait","drain":"qc_drain","slow":"qc_slow_wait"}[kind]
        try:
            with performance.pipeline_phase("producer",phase) if blocking else nullcontext():
                self.slow_requested|=int(f.result())
        finally:
            if blocking:
                with self.lock:
                    self._report(wait_kind=kind,wait_ms=(time.perf_counter()-t)*1000)

    def reap(self):
        while self.futures and self.futures[0].done():
            self._pop("capacity")

    def drain(self,kind="drain"):
        error=None
        while self.futures:
            try:self._pop(kind)
            except BaseException as exc:
                if error is None:error=exc
        if error is not None:
            raise error

    def clear_reservation(self):
        with self.lock:
            self.reserved=0
            self._report()

    def preflight(self,reserved_bytes):
        """Reserve a slot before launching GPU; do not wait for ordinary QC.
        Maximum prospective raw output is separate from actual pending PCM;
        free RAM must accommodate its eventual snapshot too.
        """
        self.reap()
        required=max(512*_MIB,2*int(reserved_bytes)+128*_MIB)
        while True:
            with self.lock:
                self._refresh()
                full=(self.windows>=2 or self.bytes+self.slow_bytes>=self.limit or
                      self.ram is not None and self.ram<required)
            if not full or not self.futures:break
            self._pop("capacity")
        with self.lock:
            failed=self.failed is not None
        if failed:self.drain("capacity")
        with self.lock:
            self._refresh(force=True)
            if self.ram is not None and self.ram<required:
                raise InsufficientWindowRAM("Insufficient CPU RAM for next bounded TTS inference window; durable checkpoints preserved")
            self.reserved=int(reserved_bytes)
            self._report()

    def submit(self,outcomes,deliver):
        """Transfer a read-only CPU snapshot. Emergency/oversize falls back
        to ordered synchronous delivery without allocating a second payload.
        """
        size=sum(int(np.asarray(piece).size)*4 for _,piece,error in outcomes
                 if piece is not None and error is None)
        returned_size=sum(int(np.asarray(piece).nbytes) for _,piece,error in outcomes
                          if piece is not None and error is None)
        count=len(outcomes)
        with self.lock:
            self.reserved=0
            self.returned=returned_size
            self._report(generated_rows=count)
        try:
            self.reap()
            with self.lock:
                failed=self.failed is not None
            if failed:self.drain("capacity")
        except BaseException:
            with self.lock:
                self.returned=0
                self._report(undelivered_rows=count)
            raise
        while True:
            with self.lock:
                self._refresh()
                full=(self.windows>=2 or self.bytes+self.slow_bytes+size>self.limit or
                      self.ram is not None and self.ram<max(512*_MIB,3*size))
            if not full or not self.futures:break
            try:self._pop("capacity")
            except BaseException:
                with self.lock:
                    self.returned=0
                    self._report(undelivered_rows=count)
                raise
        with self.lock:
            self._refresh(force=True)
            fallback=(size+self.slow_bytes>self.limit or
                      self.ram is not None and self.ram<max(512*_MIB,3*size))
        if fallback:
            # A single unexpectedly large engine window already exists in RAM.
            # Drain older ownership first; QC the original bytes without a copy.
            try:self.drain("capacity")
            except BaseException:
                with self.lock:
                    self.returned=0
                    self._report(undelivered_rows=count)
                raise
            performance.set_pipeline_phase("producer","quality_delivery")
            t=time.perf_counter()
            with self.lock:
                self.returned=0
                self.windows=1; self.parts=count; self.bytes=returned_size
                self._report(admitted_windows=1,admitted_parts=count,sync_fallback_windows=1)
            success=False
            try:
                requested,slow_parts,slow_bytes=deliver(outcomes)
                self.slow_requested|=int(requested)
                success=True
            finally:
                with self.lock:
                    self.windows=self.parts=self.bytes=0
                    if success:self.slow_parts,self.slow_bytes=slow_parts,slow_bytes
                    elapsed=(time.perf_counter()-t)*1000
                    self._report(completed_windows=int(success),completed_parts=count if success else 0,
                                 failed_windows=int(not success),failed_window_rows=0 if success else count,
                                 wait_kind="capacity",wait_ms=elapsed,
                                 delivery_latency_ms=elapsed if success else None)
            return

        # Make even an engine that reuses backing memory safe. The old output
        # becomes eligible for GC as soon as the GPU producer drops its reference.
        frozen=[]
        try:
            for j,piece,error in outcomes:
                if piece is not None and error is None:
                    piece=np.array(piece,dtype=np.float32,copy=True,order="C")
                    piece.flags.writeable=False
                frozen.append((j,piece,error))
        except BaseException:
            frozen.clear()
            with self.lock:
                self.returned=0
                self._report(undelivered_rows=count)
            raise
        context=copy_context()
        enqueued=time.perf_counter()
        with self.lock:
            self.windows+=1; self.parts+=count; self.bytes+=size
            self._report(admitted_windows=1,admitted_parts=count)
        def work():
            success=False
            skipped=False
            try:
                with self.lock:
                    if self.failed is not None:
                        skipped=True
                        raise RuntimeError("prior CPU quality delivery failed; resume durable checkpoints") from self.failed
                    self.active=1
                    self._report()
                with performance.producer_lane("qc"):
                    performance.set_pipeline_phase("producer","quality_delivery")
                    try:
                        requested,slow_parts,slow_bytes=deliver(frozen)
                        success=True
                        return requested
                    finally:
                        performance.set_pipeline_phase("producer","waiting_queue")
            except BaseException as err:
                with self.lock:
                    if self.failed is None:self.failed=err
                raise
            finally:
                # Slow candidates retain their own explicit ownership; the
                # completed window is no longer a queue item.
                frozen.clear()
                with self.lock:
                    self.active=0; self.windows-=1; self.parts-=count;self.bytes-=size
                    if success:self.slow_parts,self.slow_bytes=slow_parts,slow_bytes
                    self._report(completed_windows=int(success),completed_parts=count if success else 0,
                                 failed_windows=int(not success),undelivered_rows=count if skipped else 0,
                                 failed_window_rows=count if not success and not skipped else 0,
                                 delivery_latency_ms=(time.perf_counter()-enqueued)*1000 if success else None)
        try:
            f=self.executor.submit(context.run,work)
        except BaseException:
            with self.lock:
                self.windows-=1;self.parts-=count;self.bytes-=size
                self.returned=0
                self._report(failed_windows=1,undelivered_rows=count)
            raise
        self.futures.append(f)

    def released_returned(self):
        """Call only after the producer drops its original PCM list."""
        with self.lock:
            self.returned=0
            self._report()

    def close(self):
        if self.closed:return
        self.closed=True
        self.clear_reservation()
        try:self.drain()
        finally:self.executor.shutdown(wait=True,cancel_futures=False)

    def __enter__(self):
        return self

    def __exit__(self,typ,value,tb):
        try:self.close()
        except BaseException:
            if typ is None:raise
            _log.exception("QC drain also failed while propagating the earlier synthesis error")
        return False

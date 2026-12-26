"""One bounded read-only transport prefetch; all pool writes remain on the job owner."""
from concurrent.futures import ThreadPoolExecutor
import logging
import time

LOG=logging.getLogger(__name__)


class DownloadAhead:
    """A single future holds at most one bounded ZIP (+ a chapter detail).

    Admission is checked before scheduling and inside the worker. An already
    issued read is allowed to finish on pause/cancel; its result is never
    published by the worker. Closing drains that read before the job exits.
    """
    def __init__(self, allowed):
        self.allowed = allowed
        self.executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="reader-pool-prefetch")
        self.pending = None
        self.closed = False
        self._receiver = None

    def submit(self,key,fetch):
        if self.closed or self.pending is not None or not self.allowed():return False
        def read():
            if self.allowed():return fetch()
            return None
        self.pending=(key,self.executor.submit(read))
        return True

    def take(self,key,*,discard_mismatch=False):
        if self.pending is None:return None
        current,future=self.pending
        if current!=key:
            if discard_mismatch:
                self.pending=None
                if not future.cancel():
                    try:future.result()
                    except Exception:pass
            return None
        self.pending=None
        return future.result()

    def receiver(self,factory):
        """Lazy write session; only the original download owner calls this."""
        if self.closed:raise RuntimeError("download session is closed")
        if self._receiver is None:self._receiver=factory()
        return self._receiver

    def close(self):
        if self.closed:return {}
        self.closed=True
        if self.pending is not None:self.pending[1].cancel()
        self.pending=None
        try:self.executor.shutdown(wait=True,cancel_futures=True)
        finally:
            if self._receiver is not None:
                started=time.perf_counter();stats={}
                try:self._receiver.close()
                except Exception:
                    # Each ZIP is already committed (or rolled back). Do not
                    # mask its terminal status or leave current-job state live.
                    LOG.exception("关闭语料下载写入连接失败")
                    stats["persist_writer_close_failures"]=1
                stats["persist_writer_close_wall_ms"]=(time.perf_counter()-started)*1000
                self._receiver=None
            else:stats={}
        return stats

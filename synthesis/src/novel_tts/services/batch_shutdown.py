"""User-armed, process-local Windows shutdown after one successful reader batch.

No OS delayed shutdown is scheduled. Timer cancellation never invokes shutdown /a.
The only OS request is a fixed, immediate, non-forced command after our own
cancellable countdown and a final serialized idle check.
"""
from __future__ import annotations

import logging
import math
import os
from pathlib import Path
import subprocess
import threading
import time

logger = logging.getLogger(__name__)
COUNTDOWN_SECONDS = 60
IDLE_REASON = "仅当前正在运行的批量合成任务可启用完成后关机。"
LOCAL_REASON = "仅允许本机同源页面控制合成完成后关机。"
UNSUPPORTED_REASON = "当前平台不支持此 Windows 关机功能。"


def supported() -> bool:
    return os.name == "nt"


def _request_windows_shutdown() -> None:
    # Tests must use an injected runner; this extra guard avoids any real
    # system action if a test accidentally reaches this production function.
    if not supported() or os.getenv("EBOOK_TEST_MOCK_TTS") == "1" or os.getenv("NOVEL_TTS_ENGINE") == "mock":
        raise RuntimeError("测试环境或非Windows平台禁止真实关机")
    import ctypes
    buffer = ctypes.create_unicode_buffer(32768)
    n = ctypes.windll.kernel32.GetSystemDirectoryW(buffer, len(buffer))
    if not 0 < n < len(buffer):
        raise OSError("无法定位Windows系统目录")
    exe = str(Path(buffer.value) / "shutdown.exe")
    if not Path(exe).is_file():
        raise FileNotFoundError("系统 shutdown.exe 不存在")
    # /t > 0 implies /f on Windows. Keep our countdown in this process,
    # and request normal shutdown only at its expiration.
    subprocess.run([exe,"/s","/t","0"],shell=False,check=True,timeout=5,
                   capture_output=True,creationflags=getattr(subprocess,"CREATE_NO_WINDOW",0))


def disabled_view(reason=LOCAL_REASON):
    return dict(editable=False,task_id=None,armed=False,state="idle",
                remaining_seconds=None,reason=reason)


class ShutdownPlan:
    def __init__(self, *, clock=time.monotonic, timer_factory=threading.Timer, runner=_request_windows_shutdown):
        self._lock = threading.RLock()
        self._clock, self._timer_factory, self._runner = clock, timer_factory, runner
        self._task_id = None
        self._batch = None
        self._members = frozenset()
        self._state = "idle"
        self._reason = None
        self._deadline = None
        self._timer = None
        self._epoch = 0
        self._closing = False

    def _armed_locked(self):
        return self._state in {"armed","countdown"}

    def _matches_locked(self, batch):
        return (batch is not None and self._batch is batch
                and self._task_id == batch.get("id"))

    def _invalidate_timer_locked(self):
        self._epoch += 1
        if self._timer is not None:
            self._timer.cancel()
        self._timer = None
        self._deadline = None

    def _cancel_locked(self, reason):
        self._invalidate_timer_locked()
        self._state = "cancelled"
        self._reason = reason
        logger.info("取消批量完成后关机 task=%s reason=%s",self._task_id,reason)

    def begin_batch(self, batch):
        with self._lock:
            if self._armed_locked():
                self._cancel_locked("已开始新任务，取消上一个任务的关机计划。")
            self._invalidate_timer_locked()
            self._task_id = batch["id"]
            self._batch = batch  # identity of the actual in-memory admission, not disk history
            self._members = frozenset(str(item.get("book_id")) for item in batch.get("items",[]) if isinstance(item,dict))
            self._state, self._reason = "idle", None

    def _view_locked(self, batch, can_arm, unavailable_reason):
        task_id = batch.get("id") if batch is not None else None
        if self._closing:
            return disabled_view("服务正在退出，关机计划已取消。")
        if not supported():
            return disabled_view(UNSUPPORTED_REASON)
        if not self._matches_locked(batch):
            return dict(disabled_view(unavailable_reason or IDLE_REASON),task_id=task_id)
        armed = self._armed_locked()
        remaining = (max(0,math.ceil(self._deadline-self._clock()))
                     if self._state=="countdown" and self._deadline is not None else None)
        editable = armed or (can_arm and self._state in {"idle","cancelled"})
        return dict(editable=bool(editable),task_id=task_id,armed=armed,state=self._state,
                    remaining_seconds=remaining,reason=self._reason or unavailable_reason or (None if editable else IDLE_REASON))

    def view(self, batch, can_arm=False, unavailable_reason=None):
        with self._lock:
            return self._view_locked(batch,can_arm,unavailable_reason)

    def configure(self, batch, task_id, armed, can_arm, unavailable_reason=None):
        with self._lock:
            if self._closing or not supported():
                raise RuntimeError("服务已退出或当前平台不支持关机。")
            if not self._matches_locked(batch) or task_id != self._task_id:
                raise RuntimeError("批量任务已变化，请刷新后重新选择；未修改任何关机计划。")
            if armed:
                if not can_arm:
                    raise RuntimeError(unavailable_reason or IDLE_REASON)
                if self._state not in {"idle","cancelled","armed"}:
                    raise RuntimeError("该关机计划已结束，不能再次启用。")
                if self._state != "armed":
                    self._invalidate_timer_locked()
                    self._state = "armed"
                    self._reason = f"已启用合成完成后关机：仅本任务自然处理完毕、语料与最终质检跳过清单均确认保存后，倒计时{COUNTDOWN_SECONDS}秒关机；停止或异常不关机。"
                    logger.info("启用批量完成后关机 task=%s",self._task_id)
            else:
                if self._state in {"requested","failed"}:
                    raise RuntimeError("关机请求已结束，不能取消系统层面的其他关机计划。")
                if not self._armed_locked() and not can_arm and self._state != "cancelled":
                    raise RuntimeError(unavailable_reason or IDLE_REASON)
                if self._state != "cancelled" or self._reason != "已取消合成完成后关机。":
                    self._cancel_locked("已取消合成完成后关机。")
            return self._view_locked(batch,can_arm,unavailable_reason)

    def is_armed(self,batch):
        with self._lock:
            return self._matches_locked(batch) and self._state=="armed"

    def cancel_batch(self,batch,reason):
        with self._lock:
            if self._matches_locked(batch) and self._armed_locked():
                self._cancel_locked(reason)

    def cancel_book_stop(self,book_id):
        with self._lock:
            if str(book_id) in self._members and self._armed_locked():
                self._cancel_locked("已停止本任务中的选中书籍，取消合成完成后关机。")

    def blocks_production(self):
        """Called under configuration_guard during non-interrupting admission."""
        with self._lock:
            return self._closing or self._state in {"armed", "countdown", "requested", "failed"}

    def new_work(self):
        # New work during the *completed-task countdown* always cancels. The
        # already-running batch may itself enter nested GPU scopes/reserve
        # related tail work before completion; those do not cancel its arm.
        with self._lock:
            if self._state=="countdown":
                self._cancel_locked("检测到新合成、朗读或维护工作，已取消关机倒计时。")

    def service_exit(self):
        with self._lock:
            self._closing = True
            if self._armed_locked():
                self._cancel_locked("服务正在退出，已取消关机计划。")
            else:
                self._invalidate_timer_locked()

    def start_countdown(self,batch,*,skipped=0):
        """Caller holds configuration_guard, has checked durable done and idleness."""
        with self._lock:
            if self._closing or not self._matches_locked(batch) or self._state!="armed":
                return
            self._invalidate_timer_locked()
            self._state = "countdown"
            self._deadline = self._clock()+COUNTDOWN_SECONDS
            self._reason = (f"任务自然完成，最终质检跳过 {skipped} 个片段，失败清单与其他语料均已保存；"
                            if skipped else "任务自然完成且已保存语料；")
            self._reason += f"{COUNTDOWN_SECONDS}秒后请求系统正常关机；可以取消。"
            token=self._epoch
            try:
                self._schedule_locked(token,COUNTDOWN_SECONDS)
                logger.info("批量完成后关机倒计时 task=%s seconds=%d",self._task_id,COUNTDOWN_SECONDS)
            except Exception:
                logger.exception("无法启动关机倒计时 task=%s",self._task_id)
                self._invalidate_timer_locked()
                self._state,self._reason="failed","无法启动关机倒计时，未请求系统关机。"

    def _schedule_locked(self,token,seconds):
        timer=self._timer_factory(seconds,lambda:self._fire(token))
        timer.daemon=True
        self._timer=timer
        timer.start()

    def _fire(self,token):
        from ..engines import lifecycle
        from . import library
        # Atomic with ALL generation reservations and lifecycle scope entry.
        # Never acquire batch/job mutexes in this direction.
        with lifecycle.configuration_guard() as active_scopes:
            with self._lock:
                if (self._closing or token!=self._epoch or self._state!="countdown"
                        or self._deadline is None):
                    return
                remaining=self._deadline-self._clock()
                if remaining>0:   # An early timer wake must never skip the grace period.
                    try:self._schedule_locked(token,remaining)
                    except Exception:
                        self._invalidate_timer_locked()
                        self._state,self._reason="failed","无法继续关机倒计时，未请求系统关机。"
                    return
                if active_scopes or library.generation_slot_reserved():
                    self._cancel_locked("发现仍有任务运行或收尾，关机倒计时已取消。")
                    return
                # Claim exactly once before calling the OS. The short admission
                # guard also excludes a new task until the command returns.
                self._invalidate_timer_locked()
                try:
                    self._runner()
                except Exception:
                    logger.exception("正常关机请求失败 task=%s",self._task_id)
                    self._state,self._reason="failed","系统关机请求失败或结果未知；未自动重试，请手工检查。"
                else:
                    self._state,self._reason="requested","已请求 Windows 正常关机（未强制关闭其他程序）。"
                    logger.info("已请求正常关机 task=%s",self._task_id)


plan=ShutdownPlan()

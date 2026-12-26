#!/usr/bin/env python3
# SPDX-FileCopyrightText: Copyright (c) 2026 ReSerendipity
# SPDX-License-Identifier: Apache-2.0
"""单 Worker 任务队列（家族模式精简版）。

桌面/单 GPU 场景用一个 worker 串行执行推理，避免并发 OOM。
保留家族仓核心机制：有界队列快速拒绝、任务级超时、取消注册表、
worker 异常自动重启（最多 3 次）。
"""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import Awaitable, Callable

from loguru import logger

from app.integrated_app.exceptions import TaskQueueFullError
from app.integrated_app.middleware.request_id import current_task_id

TaskFactory = Callable[[], Awaitable[None]]
CancelCallback = Callable[[], None]
TimeoutCallback = Callable[[], Awaitable[None]]
QueueItem = tuple[str, TaskFactory, CancelCallback | None, TimeoutCallback | None]

MAX_WORKER_RESTARTS = 3


class TaskQueue:
    STOP_TIMEOUT_S = 10.0

    def __init__(
        self,
        *,
        maxsize: int = 100,
        task_timeout_seconds: int = 86400,
        stop_timeout_seconds: float | None = None,
    ):
        self._queue: asyncio.Queue[QueueItem | None] = asyncio.Queue(maxsize=max(0, maxsize))
        self._cancelled_ids: set[str] = set()
        self._reserved_ids: set[str] = set()
        self._space_waiters: dict[str, asyncio.Future[None]] = {}
        self._current_task_id: str | None = None
        self._worker_task: asyncio.Task | None = None
        self._running = False
        self._stopping = False
        self._task_timeout = max(1, task_timeout_seconds)
        self._stop_timeout = max(0.05, stop_timeout_seconds or self.STOP_TIMEOUT_S)
        self._restart_count = 0
        self._cancel_callbacks: dict[str, CancelCallback] = {}

    # ── 生命周期 ────────────────────────────────────────────────────────────
    async def start(self) -> None:
        if self._worker_task is not None:
            return
        self._running = True
        self._stopping = False
        self._restart_count = 0
        self._worker_task = asyncio.create_task(self._worker_guarded())
        logger.info("任务队列 worker 已启动")

    async def stop(self) -> None:
        self._running = False
        self._stopping = True
        # 关闭时未执行的条目保持数据库 pending，留给下次启动恢复；内存预留必须释放。
        while True:
            try:
                item = self._queue.get_nowait()
            except asyncio.QueueEmpty:
                break
            if item is not None:
                self._release_task_id(item[0])
        self._notify_space_waiters()

        # VOS-02：先给运行中任务发取消令牌，再有界等待；超时强制 cancel worker。
        current = self._current_task_id
        if current:
            callback = self._cancel_callbacks.get(current)
            if callback:
                with contextlib.suppress(Exception):
                    callback()
            self._cancelled_ids.add(current)
        worker = self._worker_task
        if worker is not None:
            if current is None:
                # 空闲 worker 阻塞在 queue.get()，不会自己看到 _running=False。
                worker.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await worker
            else:
                try:
                    await asyncio.wait_for(asyncio.shield(worker), timeout=self._stop_timeout)
                except asyncio.TimeoutError:
                    logger.warning(
                        f"任务队列关闭超过 {self._stop_timeout}s，强制取消 worker"
                        f"（当前任务 {current}）"
                    )
                    worker.cancel()
                    with contextlib.suppress(asyncio.CancelledError, Exception):
                        await asyncio.wait_for(worker, timeout=1.0)
                except asyncio.CancelledError:
                    pass
            self._worker_task = None
        logger.info("任务队列 worker 已停止")

    # ── 提交 ────────────────────────────────────────────────────────────────
    async def submit(
        self,
        task_id: str,
        coro_factory: TaskFactory,
        on_cancel: CancelCallback | None = None,
        on_timeout: TimeoutCallback | None = None,
        wait_for_space: bool = False,
    ) -> bool:
        """提交任务并返回是否入队；同一 task_id 在排队/运行期间保持幂等。"""
        if task_id in self._reserved_ids:
            return False

        # 必须在首次 await 前预留，避免并发提交同一 ID 时重复入队。
        self._reserved_ids.add(task_id)
        accepted = False
        item: QueueItem = (task_id, coro_factory, on_cancel, on_timeout)
        try:
            if self._stopping:
                return False
            while self._queue.full():
                if self._stopping or task_id in self._cancelled_ids:
                    return False
                if not wait_for_space:
                    raise TaskQueueFullError("任务队列已满，请稍后再试")
                waiter = asyncio.get_running_loop().create_future()
                self._space_waiters[task_id] = waiter
                try:
                    await waiter
                finally:
                    self._space_waiters.pop(task_id, None)
            # 空位通知与 request_cancel/stop 可能同时发生，入队前再检查一次。
            if self._stopping or task_id in self._cancelled_ids:
                return False
            self._queue.put_nowait(item)
            accepted = True
            logger.info(f"任务已入队: {task_id} (队列长度 {self._queue.qsize()})")
            return True
        finally:
            if not accepted:
                self._release_task_id(task_id)

    def request_cancel(self, task_id: str) -> None:
        """请求取消：运行中的调用 on_cancel 让推理线程协作退出。"""
        if task_id not in self._reserved_ids:
            return
        self._cancelled_ids.add(task_id)
        callback = self._cancel_callbacks.pop(task_id, None)
        if callback:
            with contextlib.suppress(Exception):
                callback()
        waiter = self._space_waiters.get(task_id)
        if waiter is not None and not waiter.done():
            waiter.set_result(None)

    def is_cancelled(self, task_id: str) -> bool:
        return task_id in self._cancelled_ids

    def is_active(self, task_id: str) -> bool:
        """task_id 是否已预留（等待空位、排队或运行中）。"""
        return task_id in self._reserved_ids

    def current_task_id(self) -> str | None:
        return self._current_task_id

    def stats(self) -> dict:
        """队列运行状态（系统状态页展示用）。"""
        worker = self._worker_task
        return {
            "pending": self._queue.qsize(),
            "capacity": self._queue.maxsize or 0,
            "current_task_id": self._current_task_id,
            "worker_running": bool(worker and not worker.done()),
        }

    def _notify_space_waiters(self) -> None:
        for waiter in tuple(self._space_waiters.values()):
            if not waiter.done():
                waiter.set_result(None)

    def _release_task_id(self, task_id: str) -> None:
        self._reserved_ids.discard(task_id)
        self._cancelled_ids.discard(task_id)
        self._cancel_callbacks.pop(task_id, None)
        waiter = self._space_waiters.get(task_id)
        if waiter is not None and not waiter.done():
            waiter.set_result(None)

    # ── worker ──────────────────────────────────────────────────────────────
    async def _worker_guarded(self) -> None:
        while self._running:
            try:
                await self._worker()
                self._restart_count = 0
                break
            except asyncio.CancelledError:
                break
            except Exception:
                self._restart_count += 1
                if self._restart_count > MAX_WORKER_RESTARTS:
                    logger.error("worker 连续异常退出超过 3 次，放弃重启")
                    break
                logger.exception(f"worker 异常，第 {self._restart_count} 次重启")
                await asyncio.sleep(1.0)

    async def _worker(self) -> None:
        while self._running:
            item = await self._queue.get()
            if item is None:  # 哨兵：停止
                return
            task_id, coro_factory, on_cancel, on_timeout = item
            self._notify_space_waiters()
            if task_id in self._cancelled_ids:
                self._release_task_id(task_id)
                logger.info(f"任务在排队期间被取消，跳过执行: {task_id}")
                continue
            self._current_task_id = task_id
            if on_cancel:
                self._cancel_callbacks[task_id] = on_cancel
            task_token = current_task_id.set(task_id)
            try:
                await asyncio.wait_for(coro_factory(), timeout=self._task_timeout)
            except asyncio.TimeoutError:
                logger.error(f"任务执行超时（{self._task_timeout}s）: {task_id}")
                if on_timeout:
                    try:
                        await on_timeout()
                    except Exception:
                        logger.exception(f"任务超时终态写入失败: {task_id}")
            except asyncio.CancelledError:
                logger.info(f"任务被取消: {task_id}")
                raise
            except Exception:
                logger.exception(f"任务执行失败: {task_id}")
            finally:
                current_task_id.reset(task_token)
                self._current_task_id = None
                self._release_task_id(task_id)

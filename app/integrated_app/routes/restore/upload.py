#!/usr/bin/env python3
# SPDX-FileCopyrightText: Copyright (c) 2026 ReSerendipity
# SPDX-License-Identifier: Apache-2.0
"""单文件上传与修复路由。

POST /api/restore/ —— 上传图片 -> 校验（扩展名 + 魔数 + 大小）-> 落盘
-> 建历史记录与任务 -> 入队（单 worker 串行推理）-> 返回 task_id。
进度经 SSE（GET /api/restore/{task_id}/progress）推送。
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import threading
import time

from fastapi import APIRouter, Depends, File, HTTPException, UploadFile
from loguru import logger
from PIL import Image

from app.integrated_app.config import PROJECT_ROOT
from app.integrated_app.dependencies import (
    get_config,
    get_history_db,
    get_model_manager,
    get_task_queue,
)
from app.integrated_app.engines.vosr2_engine import RestoreParams
from app.integrated_app.exceptions import InferenceCancelled, TaskQueueFullError
from app.integrated_app.history_db import HistoryDB, HistoryRecord
from app.integrated_app.middleware.request_id import current_task_id
from app.integrated_app.model_manager import ModelManager
from app.integrated_app.routes.restore import common
from app.integrated_app.security.magic_check import validate_upload_magic
from app.integrated_app.task_queue import TaskQueue
from app.integrated_app.utils.response import respond_success

router = APIRouter(prefix="/api/restore", tags=["修复"])

_STAGE_LABELS = {
    "load_vae": "加载 VAE",
    "load_venc": "加载 DINOv2",
    "load_dit": "加载 DiT",
    "init": "初始化",
    "encode": "VAE 编码",
    "venc": "特征提取",
    "sample": "扩散采样",
    "decode": "VAE 解码",
    "align": "颜色对齐",
    "done": "完成",
}


def get_uploads_dir() -> str:
    path = os.path.join(PROJECT_ROOT, "data", "uploads")
    os.makedirs(path, exist_ok=True)
    return path


def get_outputs_dir() -> str:
    path = os.path.join(PROJECT_ROOT, "outputs")
    os.makedirs(path, exist_ok=True)
    return path


def restore_output_path(task_id: str, input_path: str, *, legacy: bool = False) -> str:
    """任务输出路径的唯一规则；legacy=True 用于对账旧版 8 位 ID 输出。"""
    stem = os.path.splitext(os.path.basename(input_path))[0]
    if stem.startswith(f"{task_id}_"):
        stem = stem[len(task_id) + 1 :]
    output_task_id = task_id[:8] if legacy else task_id
    return os.path.join(get_outputs_dir(), f"{stem}_vosr2_{output_task_id}.png")


def save_restore_result(result: Image.Image, out_path: str) -> None:
    """先写同目录临时文件，完整保存成功后原子替换最终输出。"""
    part_path = f"{out_path}.part"
    try:
        result.save(part_path, format="PNG")
        os.replace(part_path, out_path)
    finally:
        with contextlib.suppress(OSError):
            os.remove(part_path)


def is_complete_restore_output(out_path: str) -> bool:
    """最终文件必须存在且可通过 Pillow 完整性校验，避免把 legacy 半文件当完成。"""
    try:
        with Image.open(out_path) as image:
            if image.format != "PNG":
                return False
            image.verify()
        return True
    except (OSError, SyntaxError, ValueError):
        return False


def _remove_restore_artifacts(out_path: str, *, remove_final: bool = True) -> None:
    if not out_path:
        return
    paths = (out_path, f"{out_path}.part") if remove_final else (f"{out_path}.part",)
    for path in paths:
        with contextlib.suppress(OSError):
            os.remove(path)


class _ProgressCoalescer:
    """VOS-01：引擎每个 step/tile 只更新内存快照，最多每 300ms 合并写一次 DB。

    回调来自推理线程；flush 协程在事件循环执行，同一时刻最多一个在途任务，
    避免 ``run_coroutine_threadsafe`` 积压 future。
    """

    INTERVAL_S = 0.3

    def __init__(
        self,
        task_id: str,
        history_db: HistoryDB,
        cancel_event: threading.Event | None = None,
        loop: asyncio.AbstractEventLoop | None = None,
    ) -> None:
        self.task_id = task_id
        self.history_db = history_db
        self.cancel_event = cancel_event
        self.loop = loop
        self._lock = threading.Lock()
        self._pending: tuple[float, str, str] | None = None
        self._scheduled = False
        self._closed = False
        self._last_schedule = 0.0

    def __call__(self, stage: str, ratio: float, detail: str = "") -> None:
        if self.cancel_event is not None and self.cancel_event.is_set():
            raise InferenceCancelled(self.task_id)
        label = _STAGE_LABELS.get(stage, stage)
        # detail 来自瓦片级进度（「第 x 块 / 共 y 块」），拼在阶段名后便于前端直显
        message = f"{label} · {detail}" if detail else label
        value = round(min(max(float(ratio), 0.0), 1.0), 4)
        with self._lock:
            if self._closed:
                return
            self._pending = (value, message, stage)
        now = time.monotonic()
        if now - self._last_schedule >= self.INTERVAL_S:
            self._schedule()

    def _schedule(self) -> None:
        loop = self.loop
        if loop is None or loop.is_closed():
            return
        with self._lock:
            if self._scheduled or self._closed:
                return
            self._scheduled = True
            self._last_schedule = time.monotonic()
        try:
            loop.call_soon_threadsafe(self._spawn_flush)
        except RuntimeError:
            with self._lock:
                self._scheduled = False

    def _spawn_flush(self) -> None:
        asyncio.create_task(self._flush())

    async def _write(self, item: tuple[float, str, str]) -> None:
        progress, message, stage = item
        try:
            await common.update_task_state(
                self.task_id,
                self.history_db,
                progress=progress,
                message=message,
                current_stage=stage,
            )
        except Exception:
            logger.debug(f"进度写库失败（忽略，不影响推理）: {self.task_id}")

    async def _flush(self) -> None:
        with self._lock:
            item, self._pending = self._pending, None
            self._scheduled = False
        if item is not None:
            await self._write(item)
        with self._lock:
            more = self._pending is not None and not self._closed
        if more:
            self._schedule()

    async def flush_final(self) -> None:
        with self._lock:
            item, self._pending = self._pending, None
            self._closed = True
            self._scheduled = False
        if item is not None:
            await self._write(item)

    async def aclose(self) -> None:
        with self._lock:
            self._pending = None
            self._closed = True
            self._scheduled = False


def _make_progress_cb(
    task_id: str,
    history_db: HistoryDB,
    cancel_event: threading.Event | None = None,
    loop: asyncio.AbstractEventLoop | None = None,
) -> _ProgressCoalescer:
    """引擎进度回调：取消语义不变，写库由 :class:`_ProgressCoalescer` 合并。"""
    return _ProgressCoalescer(task_id, history_db, cancel_event, loop)


async def _mark_restore_timeout(task_id: str, history_db: HistoryDB, record_id: int | None) -> None:
    await common.update_task_state(
        task_id,
        history_db,
        status="failed",
        error="任务执行超时",
        message="修复超时",
        finished_at=common.now_str(),
    )
    if record_id:
        await history_db.update_record(record_id, status="failed", error="任务执行超时")


async def _complete_published_restore(
    task_id: str,
    record_id: int | None,
    out_path: str,
    history_db: HistoryDB,
    started: float,
) -> bool:
    """为已原子发布的输出补记 completed；失败时回退 processing 供启动对账。"""
    try:
        size = os.path.getsize(out_path)
    except OSError:
        logger.exception(f"已发布输出读取大小失败，保留 PNG 等待启动对账: {task_id}")
        return False
    elapsed = round(time.monotonic() - started, 2)
    for attempt in range(2):
        try:
            await common.update_task_state(
                task_id,
                history_db,
                status="completed",
                progress=1.0,
                message="修复完成",
                current_stage="done",
                output_path=out_path,
                output_size=size,
                processing_time=elapsed,
                finished_at=common.now_str(),
            )
            break
        except (Exception, asyncio.CancelledError):
            if attempt == 0:
                logger.exception(f"已发布输出补记 task completed 失败，重试一次: {task_id}")
                continue
            logger.exception(f"已发布输出补记 completed 失败，保留 PNG 等待启动对账: {task_id}")
            return False

    try:
        if record_id:
            await history_db.update_record(
                record_id,
                status="completed",
                output_file=out_path,
                output_size=size,
                processing_time=elapsed,
            )
    except (Exception, asyncio.CancelledError):
        logger.exception(f"已发布输出补记 record completed 失败，保留 PNG 并回退 task: {task_id}")
        try:
            await common.update_task_state(
                task_id,
                history_db,
                status="processing",
                error="",
                message="等待恢复对账",
                finished_at=None,
            )
        except (Exception, asyncio.CancelledError):
            logger.exception(
                f"任务 completed 回退 processing 失败，下次启动可能无法自动对账: {task_id}"
            )
        return False
    logger.info(f"任务完成: {task_id} -> {out_path}")
    return True


async def _run_restore_task(
    task_id: str,
    input_path: str,
    params: dict,
    history_db: HistoryDB,
    model_manager: ModelManager,
    checkpoint: str,
    cancel_event: threading.Event | None = None,
) -> None:
    """worker 中执行的实际推理协程（同步引擎调用放线程池）。"""
    if cancel_event is not None and cancel_event.is_set():
        logger.info(f"任务在执行前已被取消，跳过: {task_id}")
        return

    task_row = await history_db.get_task(task_id)
    record_id = task_row.get("record_id") if task_row else None
    started = time.monotonic()
    out_path = ""
    published = False
    progress_cb = _make_progress_cb(
        task_id, history_db, cancel_event, asyncio.get_running_loop()
    )

    try:
        out_path = restore_output_path(task_id, input_path)
        if cancel_event is not None and cancel_event.is_set():
            raise InferenceCancelled(task_id)
        await common.update_task_state(
            task_id,
            history_db,
            status="processing",
            progress=0.01,
            message="正在加载模型",
            current_stage="load",
        )

        engine = model_manager.get_engine(checkpoint or None)

        def _run() -> str:
            nonlocal published
            task_token = current_task_id.set(task_id)
            try:
                with logger.contextualize(task_id=task_id):
                    with Image.open(input_path) as img:
                        image = img.convert("RGB")
                    restore_params = RestoreParams(
                        upscale=int(params.get("upscale", 4)),
                        steps=int(params.get("steps", 1)),
                        align_method=params.get("align_method", "wavelet"),
                        seed=int(params.get("seed", 42)),
                        tile_size=int(params.get("tile_size", 0)),
                        vae_tile_size=int(params.get("vae_tile_size", 0)),
                    )
                    result = engine.restore(image, restore_params, progress_cb=progress_cb)
                    save_restore_result(result, out_path)
                    published = True
                    return out_path
            finally:
                current_task_id.reset(task_token)

        loop = asyncio.get_running_loop()
        future = loop.run_in_executor(None, _run)
        try:
            out_path = await asyncio.shield(future)
        except asyncio.CancelledError:
            if cancel_event is not None:
                cancel_event.set()
            try:
                out_path = await asyncio.shield(future)
            except Exception:
                pass
            if published:
                await _complete_published_restore(task_id, record_id, out_path, history_db, started)
                return
            _remove_restore_artifacts(out_path)
            raise
        if cancel_event is not None and cancel_event.is_set():
            raise InferenceCancelled(task_id)
        await _complete_published_restore(task_id, record_id, out_path, history_db, started)
        return

    except InferenceCancelled:
        logger.info(f"任务已取消: {task_id}")
        if published:
            await _complete_published_restore(task_id, record_id, out_path, history_db, started)
            return
        _remove_restore_artifacts(out_path)
        await common.update_task_state(
            task_id,
            history_db,
            status="cancelled",
            error="用户取消",
            message="已取消",
            finished_at=common.now_str(),
        )
        if record_id:
            await history_db.update_record(record_id, status="cancelled", error="用户取消")

    except asyncio.CancelledError:
        if published:
            await _complete_published_restore(task_id, record_id, out_path, history_db, started)
        else:
            _remove_restore_artifacts(out_path)
            raise
        return

    except Exception as exc:
        logger.exception(f"任务失败: {task_id}")
        if published:
            await _complete_published_restore(task_id, record_id, out_path, history_db, started)
            return

        _remove_restore_artifacts(out_path)
        # OOM 等 CUDA 错误后上下文可能中毒：卸载引擎释放显存，
        # 给后续任务一次干净的重载机会（模型会再次懒加载）。
        if "out of memory" in str(exc).lower() or "cuda" in str(exc).lower():
            try:
                model_manager.unload_engine()
                logger.warning(
                    "检测到 CUDA 错误，已卸载引擎释放显存；" "如下个任务仍失败请重启服务"
                )
            except Exception:
                pass
        await common.update_task_state(
            task_id,
            history_db,
            status="failed",
            error=str(exc),
            message="修复失败",
            processing_time=round(time.monotonic() - started, 2),
            finished_at=common.now_str(),
        )
        if record_id:
            await history_db.update_record(
                record_id,
                status="failed",
                error=str(exc),
                processing_time=round(time.monotonic() - started, 2),
            )
    finally:
        # 终态写入后不再允许晚到的进度 flush 覆盖 status/message。
        await progress_cb.aclose()


@router.post("/")
async def upload_and_restore(
    file: UploadFile = File(...),
    params: dict = Depends(common.parse_restore_params),
    history_db: HistoryDB = Depends(get_history_db),
    task_queue: TaskQueue = Depends(get_task_queue),
    model_manager: ModelManager = Depends(get_model_manager),
    config: dict = Depends(get_config),
):
    """上传图片并创建修复任务。"""
    common.validate_image_extension(file.filename or "")

    max_mb = int(config.get("runtime", {}).get("security", {}).get("max_upload_image_mb", 50))
    head = await file.read(16)
    await file.seek(0)
    if not validate_upload_magic(file.filename or "", head):
        raise HTTPException(status_code=400, detail="文件内容与扩展名不符，疑似伪造格式")

    task_id = common.new_task_id()
    safe_name = os.path.basename(file.filename or "upload.png")
    input_path = os.path.join(get_uploads_dir(), f"{task_id}_{safe_name}")
    written = 0
    with open(input_path, "wb") as f:
        while True:
            chunk = await file.read(8192)
            if not chunk:
                break
            written += len(chunk)
            if written > max_mb * 1024 * 1024:
                f.close()
                os.remove(input_path)
                raise HTTPException(status_code=413, detail=f"文件超过大小上限（{max_mb} MB）")
            f.write(chunk)

    checkpoint = params.get("checkpoint") or config.get("model", {}).get(
        "default_checkpoint", "VOSR2"
    )
    record_id = await history_db.add_record(
        HistoryRecord(
            input_file=input_path,
            task_type="image",
            status="pending",
            checkpoint=checkpoint,
            params_json=common.params_to_json(params),
        )
    )
    await history_db.create_task(task_id, record_id, params_json=common.params_to_json(params))

    cancel_event = threading.Event()
    try:
        await task_queue.submit(
            task_id,
            lambda: _run_restore_task(
                task_id,
                input_path,
                params,
                history_db,
                model_manager,
                checkpoint,
                cancel_event,
            ),
            on_cancel=cancel_event.set,
            on_timeout=lambda: _mark_restore_timeout(task_id, history_db, record_id),
        )
    except TaskQueueFullError as exc:
        await history_db.update_record(record_id, status="failed", error=str(exc))
        await history_db.update_task(task_id, status="failed", error=str(exc))
        raise HTTPException(status_code=503, detail=str(exc))

    return respond_success({"task_id": task_id, "status": "pending"})

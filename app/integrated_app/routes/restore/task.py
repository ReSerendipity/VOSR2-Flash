#!/usr/bin/env python3
# SPDX-FileCopyrightText: Copyright (c) 2026 ReSerendipity
# SPDX-License-Identifier: Apache-2.0
"""任务状态路由：SSE 进度 / 取消 / 结果。

- GET  /api/restore/{task_id}/progress  SSE 实时进度（读 tasks 表快照）
- POST /api/restore/{task_id}/cancel    取消排队中/运行中的任务
- GET  /api/restore/{task_id}/result    任务结果信息

媒体类端点（原图 / 预览 / 下载）见 media.py。
"""

from __future__ import annotations

import asyncio
import json
import os

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import StreamingResponse

from app.integrated_app.dependencies import get_config, get_history_db, get_task_queue
from app.integrated_app.history_db import HistoryDB
from app.integrated_app.routes.restore import common
from app.integrated_app.task_queue import TaskQueue
from app.integrated_app.utils.response import respond_success

router = APIRouter(prefix="/api/restore", tags=["修复"])


@router.get("/{task_id}/progress")
async def get_progress(
    task_id: str,
    request: Request,
    history_db: HistoryDB = Depends(get_history_db),
    config: dict = Depends(get_config),
):
    """SSE 实时进度推送（快照式：每次事件后读 tasks 表最新状态）。"""
    task = await common.get_task_state(task_id, history_db)
    if not task:
        raise HTTPException(status_code=404, detail="任务不存在")

    sse_cfg = config.get("runtime", {}).get("sse", {})
    max_duration = int(sse_cfg.get("max_duration_seconds", 3600))
    heartbeat_interval = int(sse_cfg.get("heartbeat_interval_seconds", 30))

    async def event_generator():
        from app.integrated_app.event_bus import event_bus

        start = asyncio.get_event_loop().time()
        queue = await event_bus.subscribe()

        def payload_for(task: dict) -> str:
            data = {
                "task_id": task_id,
                "status": task["status"],
                "progress": task.get("progress", 0),
                "message": task.get("message", ""),
                "current_stage": task.get("current_stage", ""),
                "error": task.get("error") or "",
                "output_path": task.get("output_path") or "",
                "output_size": task.get("output_size", 0),
            }
            return json.dumps(data, ensure_ascii=False)

        try:
            # 建连时读一次快照；之后只消费事件，空闲时零 DB 查询。
            task = await common.get_task_state(task_id, history_db)
            if not task:
                yield f"data: {json.dumps({'error': '任务不存在'})}\n\n"
                return
            yield f"data: {payload_for(task)}\n\n"
            if task["status"] in ("completed", "failed", "cancelled"):
                return

            while True:
                now = asyncio.get_event_loop().time()
                if now - start > max_duration:
                    yield f"data: {json.dumps({'task_id': task_id, 'status': 'timeout'})}\n\n"
                    break
                try:
                    event = await asyncio.wait_for(queue.get(), timeout=heartbeat_interval)
                except asyncio.TimeoutError:
                    yield ": heartbeat\n\n"
                    continue
                data = event.get("data") or {}
                if data.get("task_id") != task_id:
                    continue
                yield f"data: {payload_for(data)}\n\n"
                if data.get("status") in ("completed", "failed", "cancelled"):
                    break
        except asyncio.CancelledError:
            pass
        finally:
            await event_bus.unsubscribe(queue)

    return StreamingResponse(
        event_generator(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


@router.post("/{task_id}/cancel")
async def cancel_task(
    task_id: str,
    history_db: HistoryDB = Depends(get_history_db),
    task_queue: TaskQueue = Depends(get_task_queue),
):
    task = await common.get_task_state(task_id, history_db)
    if not task:
        raise HTTPException(status_code=404, detail="任务不存在")
    if task["status"] not in ("pending", "processing"):
        raise HTTPException(status_code=400, detail=f"任务状态为 {task['status']}，无法取消")
    task_queue.request_cancel(task_id)
    if task["status"] == "pending":
        await common.update_task_state(
            task_id, history_db, status="cancelled", error="用户取消", finished_at=common.now_str()
        )
        record_id = task.get("record_id")
        if record_id:
            await history_db.update_record(record_id, status="cancelled", error="用户取消")
        return respond_success({"task_id": task_id, "status": "cancelled"})

    # VOS-06：运行中先显示“正在停止”，真正终态由推理线程在 tile/step 边界退出后写入。
    await common.update_task_state(
        task_id,
        history_db,
        current_stage="cancelling",
        message="正在停止：等待当前 tile/step 结束…",
    )
    return respond_success({"task_id": task_id, "status": "cancelling"})


@router.get("/{task_id}/result")
async def get_result(task_id: str, history_db: HistoryDB = Depends(get_history_db)):
    task = await common.get_task_state(task_id, history_db)
    if not task:
        raise HTTPException(status_code=404, detail="任务不存在")
    status = task["status"]
    if status in ("pending", "processing"):
        return respond_success(
            {"task_id": task_id, "status": status, "progress": task.get("progress", 0)}
        )
    if status in ("failed", "cancelled"):
        return respond_success({"task_id": task_id, "status": status, "error": task.get("error")})
    output_path = task.get("output_path") or ""
    exists = await asyncio.to_thread(os.path.exists, output_path) if output_path else False
    payload = {
        "task_id": task_id,
        "status": "completed",
        "output_path": output_path,
        "output_size": task.get("output_size", 0),
    }
    if not exists:
        payload["warning"] = "输出文件不存在"
    return respond_success(payload)


# 下载 / 原图 / 预览见 media.py（含格式转换与缩略图缓存）

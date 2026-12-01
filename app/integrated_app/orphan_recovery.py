#!/usr/bin/env python3
# SPDX-FileCopyrightText: Copyright (c) 2026 ReSerendipity
# SPDX-License-Identifier: Apache-2.0
"""孤儿任务回收与任务级重放（崩溃恢复）。

服务崩溃 / 强杀后，tasks 表里 status 仍停在 pending / processing 的记录，
其执行现场（内存队列 / 推理线程）已随进程消失。本模块按原 task_id 对账：

- 输入文件丢失：标记 failed，无法重放；
- 预期最终 PNG 已完整落盘：直接恢复 completed，不再次推理；
- 其余 pending / processing：清空旧终态字段，恢复 pending 并按原 task_id
  重新入队。推理没有瓦片级 checkpoint，中断后从输入整任务重放。

恢复由 lifespan 在队列启动后放到独立后台任务；队列满时等待空位，避免大量
遗留任务阻塞启动。关闭时先取消恢复任务，再停止队列。
"""

from __future__ import annotations

import asyncio
import functools
import json
import os
import threading
from typing import Any

from loguru import logger

from app.integrated_app.history_db import HistoryDB
from app.integrated_app.task_queue import TaskQueue

ERROR_INPUT_LOST = "输入文件已丢失，无法续跑（启动时孤儿回收自动标记）"
ERROR_INVALID_PARAMS = "任务参数损坏，无法重放（启动时孤儿回收自动标记）"


async def _mark_failed(
    history_db: HistoryDB, task_id: str, record_id: int | None, error: str, message: str
) -> None:
    from app.integrated_app.routes.restore import common

    await history_db.update_task(
        task_id,
        status="failed",
        error=error,
        message=message,
        finished_at=common.now_str(),
    )
    if record_id is not None:
        await history_db.update_record(int(record_id), status="failed", error=error)


async def _restore_completed(
    history_db: HistoryDB,
    row: dict,
    record_id: int | None,
    out_path: str,
    common: Any,
) -> None:
    size = os.path.getsize(out_path)
    processing_time = float(row.get("processing_time") or 0.0)
    await history_db.update_task(
        str(row["task_id"]),
        status="completed",
        progress=1.0,
        message="修复完成",
        error="",
        output_path=out_path,
        output_size=size,
        processing_time=processing_time,
        current_stage="done",
        finished_at=common.now_str(),
    )
    if record_id is not None:
        await history_db.update_record(
            int(record_id),
            status="completed",
            output_file=out_path,
            output_size=size,
            processing_time=processing_time,
            error="",
        )


async def _reset_for_replay(history_db: HistoryDB, task_id: str, record_id: int | None) -> None:
    await history_db.update_task(
        task_id,
        status="pending",
        progress=0.0,
        message="等待重新执行",
        error="",
        output_path="",
        output_size=0,
        processing_time=0.0,
        current_stage="",
        finished_at=None,
    )
    if record_id is not None:
        await history_db.update_record(
            int(record_id),
            status="pending",
            error="",
            output_file="",
            output_size=0,
            processing_time=0.0,
        )


async def recover_orphans(
    history_db: HistoryDB,
    task_queue: TaskQueue,
    model_manager: Any,
    wait_for_space: bool = False,
) -> dict[str, int]:
    """对账遗留任务，返回 {"requeued", "marked_failed"}。"""
    try:
        # routes/restore 顶层会导入推理引擎（引擎又顶层 import torch）。瘦包
        # （bootstrap，无 torch）下不能让孤儿恢复把整个 lifespan 带崩：缺依赖
        # 时跳过恢复，等用户装好运行环境重启后再补做。
        from app.integrated_app.routes.restore import common
        from app.integrated_app.routes.restore import upload as upload_mod
    except ImportError as exc:
        logger.warning(f"孤儿任务恢复跳过：推理引擎依赖不可用（{exc}）")
        return {"requeued": 0, "marked_failed": 0}

    orphans = await history_db.get_tasks_by_status(("pending", "processing"))
    if not orphans:
        return {"requeued": 0, "marked_failed": 0}

    # 重新入队的任务在 worker 协程里执行，进度回调需要事件循环句柄（与上传路径一致）
    upload_mod._LOOP_HOLDER["loop"] = asyncio.get_running_loop()
    requeued = 0
    marked_failed = 0
    recovered_completed = 0
    for row in orphans:
        task_id = str(row["task_id"])
        record_id = row.get("record_id")
        try:
            record: dict | None = None
            if record_id is not None:
                record = await history_db.get_record(int(record_id))

            input_path = str((record or {}).get("input_file") or "")
            checkpoint = str((record or {}).get("checkpoint") or "")
            try:
                params = json.loads(str(row.get("params_json") or "{}"))
            except json.JSONDecodeError as exc:
                raise ValueError(ERROR_INVALID_PARAMS) from exc
            if not isinstance(params, dict):
                raise ValueError(ERROR_INVALID_PARAMS)
            if not checkpoint:
                checkpoint = str(params.get("checkpoint") or "")

            if not input_path or not os.path.isfile(input_path):
                await _mark_failed(history_db, task_id, record_id, ERROR_INPUT_LOST, "无法续跑")
                marked_failed += 1
                logger.warning(f"孤儿任务无法续跑（输入丢失）: {task_id}")
                continue

            # 依次兼容数据库旧路径、当前完整 ID 路径和旧版 8 位 ID 路径。
            candidates = dict.fromkeys(
                (
                    str(row.get("output_path") or ""),
                    upload_mod.restore_output_path(task_id, input_path),
                    upload_mod.restore_output_path(task_id, input_path, legacy=True),
                )
            )
            out_path = ""
            for candidate in candidates:
                if not candidate:
                    continue
                complete: bool = await asyncio.to_thread(
                    upload_mod.is_complete_restore_output, candidate
                )
                if complete:
                    out_path = candidate
                    break
            if out_path:
                await _restore_completed(history_db, row, record_id, out_path, common)
                recovered_completed += 1
                logger.info(f"孤儿任务输出已完整落盘，恢复完成（不推理）: {task_id}")
                continue

            is_active = getattr(task_queue, "is_active", None)
            if is_active is not None and is_active(task_id):
                logger.info(f"孤儿任务已在队列中，跳过重复对账: {task_id}")
                continue

            await _reset_for_replay(history_db, task_id, record_id)
            cancel_event = threading.Event()
            factory = functools.partial(
                upload_mod._run_restore_task,
                task_id,
                input_path,
                params,
                history_db,
                model_manager,
                checkpoint,
                cancel_event,
            )
            accepted = await task_queue.submit(
                task_id,
                factory,
                on_cancel=cancel_event.set,
                on_timeout=functools.partial(
                    upload_mod._mark_restore_timeout, task_id, history_db, record_id
                ),
                wait_for_space=wait_for_space,
            )
            if accepted:
                requeued += 1
                logger.info(f"孤儿任务已重新入队（任务级重放）: {task_id} <- {input_path}")
            else:
                logger.info(f"孤儿任务已在队列中，跳过重复提交: {task_id}")
        except Exception as exc:
            error = str(exc) or type(exc).__name__
            logger.exception(f"孤儿任务单条对账失败，继续处理其他任务: {task_id}: {error}")
            try:
                await _mark_failed(history_db, task_id, record_id, error, "恢复失败")
                marked_failed += 1
            except Exception:
                logger.exception(f"孤儿任务失败状态写入失败: {task_id}")

    logger.info(
        f"孤儿任务对账完成: 重新入队 {requeued} 个，恢复完成 {recovered_completed} 个，"
        f"标记失败 {marked_failed} 个（遗留 {len(orphans)} 个）"
    )
    return {"requeued": requeued, "marked_failed": marked_failed}

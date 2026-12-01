#!/usr/bin/env python3
# SPDX-FileCopyrightText: Copyright (c) 2026 ReSerendipity
# SPDX-License-Identifier: Apache-2.0
"""孤儿回收与续跑测试：崩溃遗留的 pending/processing 任务在启动时对账。"""

from __future__ import annotations

import asyncio
import sqlite3
import time
import uuid
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from PIL import Image

from app.integrated_app.history_db import HistoryDB, HistoryRecord
from app.integrated_app.orphan_recovery import (
    ERROR_INPUT_LOST,
    ERROR_INVALID_PARAMS,
    recover_orphans,
)
from app.integrated_app.routes.restore import upload as upload_mod
from app.integrated_app.task_queue import TaskQueue


class _FakeEngine:
    """立即返回原图的假引擎（不碰权重/GPU）。"""

    def restore(self, image, params, progress_cb=None):  # noqa: ANN001, ANN002
        return image


class _FakeModelManager:
    def get_engine(self, name=None):  # noqa: ANN001
        return _FakeEngine()


async def _seed(db_path, task_id, status, *, input_file="", params_json="{}", checkpoint="VOSR2"):
    """造一条任务 + 历史记录，返回 (task_id, record_id)。"""
    db = HistoryDB(db_path=db_path)
    await db.initialize()
    record_id = await db.add_record(
        HistoryRecord(input_file=input_file, checkpoint=checkpoint, status=status)
    )
    await db.create_task(task_id, record_id, params_json=params_json)
    if status != "pending":
        await db.update_task(task_id, status=status)
    await db.close()
    return record_id


def _get_task_row(db_path, task_id):
    con = sqlite3.connect(db_path)
    con.row_factory = sqlite3.Row
    try:
        row = con.execute("SELECT * FROM tasks WHERE task_id = ?", (task_id,)).fetchone()
        return dict(row) if row else None
    finally:
        con.close()


async def _wait_terminal(db: HistoryDB, task_id: str, timeout: float = 15.0) -> dict:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        task = await db.get_task(task_id)
        if task and task["status"] in ("completed", "failed", "cancelled"):
            return task
        await asyncio.sleep(0.05)
    raise AssertionError("任务未在超时内到达终态")


def test_no_orphans_is_noop(tmp_path):
    async def run():
        db = HistoryDB(db_path=str(tmp_path / "t.db"))
        await db.initialize()
        summary = await recover_orphans(db, TaskQueue(), _FakeModelManager())
        await db.close()
        return summary

    assert asyncio.run(run()) == {"requeued": 0, "marked_failed": 0}


def test_processing_orphan_missing_input_marked_failed(tmp_path):
    db_path = str(tmp_path / "t.db")
    task_id = uuid.uuid4().hex[:16]
    record_id = asyncio.run(_seed(db_path, task_id, "processing", input_file="nowhere.png"))

    async def run():
        db = HistoryDB(db_path=db_path)
        await db.initialize()
        summary = await recover_orphans(db, TaskQueue(), _FakeModelManager())
        task = await db.get_task(task_id)
        record = await db.get_record(record_id)
        await db.close()
        return summary, task, record

    summary, task, record = asyncio.run(run())
    assert summary == {"requeued": 0, "marked_failed": 1}
    assert task["status"] == "failed"
    assert ERROR_INPUT_LOST in task["error"]
    assert record["status"] == "failed"
    assert task["finished_at"]


def test_pending_orphan_missing_input_marked_failed(tmp_path):
    db_path = str(tmp_path / "t.db")
    task_id = uuid.uuid4().hex[:16]
    record_id = asyncio.run(_seed(db_path, task_id, "pending", input_file="gone.png"))

    async def run():
        db = HistoryDB(db_path=db_path)
        await db.initialize()
        summary = await recover_orphans(db, TaskQueue(), _FakeModelManager())
        task = await db.get_task(task_id)
        record = await db.get_record(record_id)
        await db.close()
        return summary, task, record

    summary, task, record = asyncio.run(run())
    assert summary == {"requeued": 0, "marked_failed": 1}
    assert task["status"] == "failed"
    assert "丢失" in task["error"]
    assert record["status"] == "failed"


def test_pending_orphan_requeued_and_completes(tmp_path, monkeypatch):
    out_dir = tmp_path / "outputs"
    out_dir.mkdir()
    monkeypatch.setattr(upload_mod, "get_outputs_dir", lambda: str(out_dir))

    img = tmp_path / "in.png"
    Image.new("RGB", (16, 16)).save(img)

    db_path = str(tmp_path / "t.db")
    task_id = uuid.uuid4().hex[:16]
    record_id = asyncio.run(
        _seed(db_path, task_id, "pending", input_file=str(img), params_json='{"upscale": 2}')
    )

    async def run():
        db = HistoryDB(db_path=db_path)
        await db.initialize()
        queue = TaskQueue()
        summary = await recover_orphans(db, queue, _FakeModelManager())
        assert summary == {"requeued": 1, "marked_failed": 0}
        await queue.start()
        task = await _wait_terminal(db, task_id)
        record = await db.get_record(record_id)
        await queue.stop()
        await db.close()
        return task, record

    task, record = asyncio.run(run())
    assert task["status"] == "completed"
    assert task["output_path"]
    assert record["status"] == "completed"
    assert out_dir.joinpath(task["output_path"]).parent == out_dir


def test_legacy_eight_digit_complete_output_is_recovered(tmp_path, monkeypatch):
    """旧版 8 位 ID 的完整输出直接恢复 completed，不重新推理。"""
    out_dir = tmp_path / "outputs"
    out_dir.mkdir()
    monkeypatch.setattr(upload_mod, "get_outputs_dir", lambda: str(out_dir))
    img = tmp_path / "legacy.png"
    Image.new("RGB", (16, 16)).save(img)
    db_path = str(tmp_path / "t.db")
    task_id = uuid.uuid4().hex[:16]
    legacy_path = upload_mod.restore_output_path(task_id, str(img), legacy=True)
    upload_mod.save_restore_result(Image.new("RGB", (24, 24), "blue"), legacy_path)
    record_id = asyncio.run(
        _seed(db_path, task_id, "processing", input_file=str(img), params_json="{}")
    )

    async def run():
        db = HistoryDB(db_path=db_path)
        await db.initialize()
        try:
            summary = await recover_orphans(db, TaskQueue(), _FakeModelManager())
            task = await db.get_task(task_id)
            record = await db.get_record(record_id)
        finally:
            await db.close()
        return summary, task, record

    summary, task, record = asyncio.run(run())
    assert summary == {"requeued": 0, "marked_failed": 0}
    assert task["status"] == "completed"
    assert task["output_path"] == legacy_path
    assert record["status"] == "completed"
    assert record["output_file"] == legacy_path


def test_corrupt_legacy_output_replays_without_deleting_old_file(tmp_path, monkeypatch):
    """损坏旧输出不能当完成；重放生成完整 ID 新输出且保留旧文件。"""
    out_dir = tmp_path / "outputs"
    out_dir.mkdir()
    monkeypatch.setattr(upload_mod, "get_outputs_dir", lambda: str(out_dir))
    img = tmp_path / "corrupt.png"
    Image.new("RGB", (16, 16)).save(img)
    db_path = str(tmp_path / "t.db")
    task_id = uuid.uuid4().hex[:16]
    legacy_path = upload_mod.restore_output_path(task_id, str(img), legacy=True)
    corrupt_bytes = b"not-a-complete-png"
    Path(legacy_path).write_bytes(corrupt_bytes)
    record_id = asyncio.run(
        _seed(db_path, task_id, "processing", input_file=str(img), params_json="{}")
    )

    async def run():
        db = HistoryDB(db_path=db_path)
        await db.initialize()
        queue = TaskQueue()
        await queue.start()
        try:
            summary = await recover_orphans(db, queue, _FakeModelManager(), wait_for_space=True)
            task = await _wait_terminal(db, task_id)
            record = await db.get_record(record_id)
        finally:
            await queue.stop()
            await db.close()
        return summary, task, record

    summary, task, record = asyncio.run(run())
    new_path = upload_mod.restore_output_path(task_id, str(img))
    assert summary == {"requeued": 1, "marked_failed": 0}
    assert task["status"] == "completed"
    assert task["output_path"] == new_path
    assert new_path != legacy_path
    assert record["status"] == "completed"
    assert record["output_file"] == new_path
    assert upload_mod.is_complete_restore_output(new_path)
    assert Path(legacy_path).read_bytes() == corrupt_bytes


@pytest.mark.parametrize("params_json", ['{"upscale":', "null", "[]"])
def test_invalid_params_do_not_block_other_orphans(tmp_path, monkeypatch, params_json):
    """首条参数损坏只失败自身，后续正常记录仍可入队并完成。"""
    out_dir = tmp_path / "outputs"
    out_dir.mkdir()
    monkeypatch.setattr(upload_mod, "get_outputs_dir", lambda: str(out_dir))
    img = tmp_path / "batch.png"
    Image.new("RGB", (16, 16)).save(img)
    db_path = str(tmp_path / "t.db")
    bad_id = "badparams000001"
    good_id = "goodparams00001"
    bad_record = asyncio.run(
        _seed(
            db_path,
            bad_id,
            "pending",
            input_file=str(img),
            params_json=params_json,
        )
    )
    good_record = asyncio.run(
        _seed(
            db_path,
            good_id,
            "pending",
            input_file=str(img),
            params_json='{"upscale": 2}',
        )
    )

    async def run():
        db = HistoryDB(db_path=db_path)
        await db.initialize()
        queue = TaskQueue()
        await queue.start()
        try:
            summary = await recover_orphans(db, queue, _FakeModelManager(), wait_for_space=True)
            bad_task = await db.get_task(bad_id)
            bad_history = await db.get_record(bad_record)
            good_task = await _wait_terminal(db, good_id)
            good_history = await db.get_record(good_record)
        finally:
            await queue.stop()
            await db.close()
        return summary, bad_task, bad_history, good_task, good_history

    summary, bad_task, bad_history, good_task, good_history = asyncio.run(run())
    assert summary == {"requeued": 1, "marked_failed": 1}
    assert bad_task["status"] == "failed"
    assert ERROR_INVALID_PARAMS in bad_task["error"]
    assert bad_history["status"] == "failed"
    assert good_task["status"] == "completed"
    assert good_history["status"] == "completed"


def test_lifespan_startup_recovers_orphans(tmp_path, monkeypatch):
    """集成：app 启动后台对账，pending/processing 均按原 task_id 重放完成。"""
    out_dir = tmp_path / "outputs"
    out_dir.mkdir()
    monkeypatch.setattr(upload_mod, "get_outputs_dir", lambda: str(out_dir))

    from app.integrated_app.app_server import create_app
    from app.integrated_app.model_manager import ModelManager

    def _fake_get_engine(self, name=None):  # noqa: ANN001
        return _FakeEngine()

    monkeypatch.setattr(ModelManager, "get_engine", _fake_get_engine)

    img = tmp_path / "in.png"
    Image.new("RGB", (16, 16)).save(img)
    db_path = str(tmp_path / "h.db")

    asyncio.run(_seed(db_path, "orphpending0001", "pending", input_file=str(img), params_json="{}"))
    asyncio.run(_seed(db_path, "orphprocess01", "processing", input_file=str(img)))

    app = create_app(
        {
            "history": {"db_path": db_path},
            "server": {"auto_open_browser": False},
            "model": {"auto_load": False, "idle_unload_minutes": 0},
        }
    )
    with TestClient(app):
        deadline = time.monotonic() + 15.0
        while time.monotonic() < deadline:
            pending_row = _get_task_row(db_path, "orphpending0001")
            processing_row = _get_task_row(db_path, "orphprocess01")
            if (
                pending_row
                and processing_row
                and pending_row["status"] == "completed"
                and processing_row["status"] == "completed"
            ):
                break
            time.sleep(0.05)

    assert pending_row is not None and pending_row["status"] == "completed"
    assert not pending_row["error"]
    assert processing_row is not None
    assert processing_row["status"] == "completed"
    assert not processing_row["error"]
    assert pending_row["output_path"]
    assert processing_row["output_path"]


def test_pending_orphan_queue_full_isolated_as_failed(tmp_path, monkeypatch):
    """队列满导致单条恢复异常时标记该任务 failed，不中断整批恢复。"""
    from app.integrated_app.exceptions import TaskQueueFullError

    img = tmp_path / "in.png"
    Image.new("RGB", (8, 8)).save(img)
    db_path = str(tmp_path / "t.db")
    task_id = uuid.uuid4().hex[:16]
    asyncio.run(_seed(db_path, task_id, "pending", input_file=str(img)))

    class _FullQueue:
        async def submit(self, *args, **kwargs):  # noqa: ANN002, ANN003
            raise TaskQueueFullError("任务队列已满")

    async def run():
        db = HistoryDB(db_path=db_path)
        await db.initialize()
        try:
            summary = await recover_orphans(db, _FullQueue(), _FakeModelManager())  # type: ignore[arg-type]
            task = await db.get_task(task_id)
        finally:
            await db.close()
        return summary, task

    summary, task = asyncio.run(run())
    assert summary == {"requeued": 0, "marked_failed": 1}
    assert task["status"] == "failed"
    assert "任务队列已满" in task["error"]

#!/usr/bin/env python3
# SPDX-FileCopyrightText: Copyright (c) 2026 ReSerendipity
# SPDX-License-Identifier: Apache-2.0
"""恢复与原子输出失败注入测试：仅使用假引擎和 tmp_path，不加载 GPU/权重。"""

from __future__ import annotations

import asyncio
import sqlite3
import threading
import time
import uuid
from pathlib import Path

import pytest
from PIL import Image

from app.integrated_app.history_db import HistoryDB, HistoryRecord
from app.integrated_app.orphan_recovery import recover_orphans
from app.integrated_app.routes.restore import upload as upload_mod
from app.integrated_app.task_queue import TaskQueue


class _FakeEngine:
    def __init__(self, error: Exception | None = None):
        self.calls = 0
        self.error = error

    def restore(self, image, params, progress_cb=None):  # noqa: ANN001, ANN002
        self.calls += 1
        if self.error is not None:
            raise self.error
        return image


class _FakeModelManager:
    def __init__(self, engine: _FakeEngine | None = None):
        self.engine = engine or _FakeEngine()
        self.unload_calls = 0

    def get_engine(self, name=None):  # noqa: ANN001
        return self.engine

    def unload_engine(self):
        self.unload_calls += 1


def _input_image(tmp_path: Path) -> Path:
    path = tmp_path / "input.png"
    Image.new("RGB", (16, 16), color=(20, 40, 60)).save(path)
    return path


async def _seed(
    db_path: str,
    task_id: str,
    status: str,
    input_path: Path,
    *,
    stale_terminal: bool = False,
) -> int:
    db = HistoryDB(db_path=db_path)
    await db.initialize()
    record_id = await db.add_record(
        HistoryRecord(input_file=str(input_path), checkpoint="VOSR2", status=status)
    )
    await db.create_task(task_id, record_id, params_json='{"upscale": 2}')
    await db.update_task(task_id, status=status)
    if stale_terminal:
        await db.update_task(
            task_id,
            progress=0.4,
            error="旧错误",
            output_path="old.png",
            output_size=123,
            processing_time=4.5,
            current_stage="sample",
            finished_at="2026-01-01 00:00:00",
        )
        await db.update_record(
            record_id,
            status="failed",
            error="旧错误",
            output_file="old.png",
            output_size=123,
            processing_time=4.5,
        )
    await db.close()
    return record_id


def _task_row(db_path: str, task_id: str) -> dict:
    con = sqlite3.connect(db_path)
    con.row_factory = sqlite3.Row
    try:
        row = con.execute("SELECT * FROM tasks WHERE task_id = ?", (task_id,)).fetchone()
        assert row is not None
        return dict(row)
    finally:
        con.close()


async def _wait_terminal(db: HistoryDB, task_id: str, timeout: float = 5.0) -> dict:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        task = await db.get_task(task_id)
        if task and task["status"] in ("completed", "failed", "cancelled"):
            return task
        await asyncio.sleep(0.01)
    raise AssertionError(f"任务未在超时内到达终态: {task_id}")


async def _wait_until(predicate, timeout: float = 5.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        await asyncio.sleep(0.01)
    raise AssertionError("条件未在超时内满足")


def test_restore_output_path_uses_full_task_id(tmp_path, monkeypatch):
    """前 8 位相同的不同任务也不能共用最终输出路径。"""
    out_dir = tmp_path / "outputs"
    out_dir.mkdir()
    monkeypatch.setattr(upload_mod, "get_outputs_dir", lambda: str(out_dir))
    first_id = "0123456789abcdef"
    second_id = "0123456789abcde0"
    input_path = str(tmp_path / "input.png")

    first = upload_mod.restore_output_path(first_id, input_path)
    second = upload_mod.restore_output_path(second_id, input_path)

    assert first != second
    assert Path(first).name == f"input_vosr2_{first_id}.png"
    assert Path(second).name == f"input_vosr2_{second_id}.png"


def test_published_output_survives_db_failure_and_recovers(tmp_path, monkeypatch):
    """原子发布后的补记失败不得删除 PNG；保持 processing 后可由启动对账完成。"""
    out_dir = tmp_path / "outputs"
    out_dir.mkdir()
    monkeypatch.setattr(upload_mod, "get_outputs_dir", lambda: str(out_dir))
    image = _input_image(tmp_path)
    db_path = str(tmp_path / "history.db")
    task_id = uuid.uuid4().hex[:16]
    out_path = upload_mod.restore_output_path(task_id, str(image))

    async def run():
        record_id = await _seed(db_path, task_id, "processing", image)
        db = HistoryDB(db_path=db_path)
        await db.initialize()
        manager = _FakeModelManager()
        original_update = db.update_task
        injected_statuses: list[str] = []

        async def fail_terminal_update(task_id: str, **kwargs):
            status = kwargs.get("status")
            if status in ("completed", "failed"):
                injected_statuses.append(status)
                raise sqlite3.OperationalError("任务状态写入失败")
            return await original_update(task_id, **kwargs)

        try:
            try:
                monkeypatch.setattr(db, "update_task", fail_terminal_update)
                await upload_mod._run_restore_task(
                    task_id,
                    str(image),
                    {},
                    db,
                    manager,
                    "VOSR2",
                )
                task = await db.get_task(task_id)
                record = await db.get_record(record_id)
                assert task["status"] == "processing"
                assert record["status"] == "processing"
                assert injected_statuses == ["completed", "completed"]
                assert Path(out_path).is_file()
                assert upload_mod.is_complete_restore_output(out_path)
                assert not Path(f"{out_path}.part").exists()
                assert manager.engine.calls == 1
            finally:
                monkeypatch.setattr(db, "update_task", original_update)

            summary = await recover_orphans(db, TaskQueue(), manager)
            recovered = await db.get_task(task_id)
            recovered_record = await db.get_record(record_id)
            return summary, recovered, recovered_record, manager.engine.calls
        finally:
            await db.close()

    summary, task, record, calls = asyncio.run(run())
    assert summary == {"requeued": 0, "marked_failed": 0}
    assert task["status"] == "completed"
    assert task["output_path"] == out_path
    assert record["status"] == "completed"
    assert record["output_file"] == out_path
    assert calls == 1


def test_published_output_retries_completed_update_without_failed_status(tmp_path, monkeypatch):
    """首次 completed 写入失败后补记成功，不写 failed 且不重复推理。"""
    out_dir = tmp_path / "outputs"
    out_dir.mkdir()
    monkeypatch.setattr(upload_mod, "get_outputs_dir", lambda: str(out_dir))
    image = _input_image(tmp_path)
    db_path = str(tmp_path / "history.db")
    task_id = uuid.uuid4().hex[:16]
    out_path = upload_mod.restore_output_path(task_id, str(image))

    async def run():
        record_id = await _seed(db_path, task_id, "processing", image)
        db = HistoryDB(db_path=db_path)
        await db.initialize()
        manager = _FakeModelManager()
        original_update = db.update_task
        original_update_record = db.update_record
        task_statuses: list[str] = []
        record_statuses: list[str] = []
        completed_attempts = 0

        async def fail_first_completed_update(task_id: str, **kwargs):
            nonlocal completed_attempts
            status = kwargs.get("status")
            if status in ("completed", "failed"):
                task_statuses.append(status)
            if status == "completed":
                completed_attempts += 1
                if completed_attempts == 1:
                    raise sqlite3.OperationalError("首次任务状态写入失败")
            return await original_update(task_id, **kwargs)

        async def track_record_update(record_id: int, **kwargs):
            record_statuses.append(kwargs.get("status", ""))
            return await original_update_record(record_id, **kwargs)

        try:
            monkeypatch.setattr(db, "update_task", fail_first_completed_update)
            monkeypatch.setattr(db, "update_record", track_record_update)
            await upload_mod._run_restore_task(
                task_id,
                str(image),
                {},
                db,
                manager,
                "VOSR2",
            )
            task = await db.get_task(task_id)
            record = await db.get_record(record_id)
        finally:
            monkeypatch.setattr(db, "update_task", original_update)
            monkeypatch.setattr(db, "update_record", original_update_record)
            await db.close()
        return task, record, task_statuses, record_statuses, manager.engine.calls

    task, record, task_statuses, record_statuses, calls = asyncio.run(run())
    assert task_statuses == ["completed", "completed"]
    assert record_statuses == ["completed"]
    assert task["status"] == "completed"
    assert task["output_path"] == out_path
    assert record["status"] == "completed"
    assert record["output_file"] == out_path
    assert Path(out_path).is_file()
    assert upload_mod.is_complete_restore_output(out_path)
    assert not Path(f"{out_path}.part").exists()
    assert calls == 1


def test_cancel_after_save_before_future_returns_completes(tmp_path, monkeypatch):
    """save 成功后、future 返回前取消：已发布结果必须补记 completed 并保留。"""
    out_dir = tmp_path / "outputs"
    out_dir.mkdir()
    monkeypatch.setattr(upload_mod, "get_outputs_dir", lambda: str(out_dir))
    image = _input_image(tmp_path)
    db_path = str(tmp_path / "history.db")
    task_id = uuid.uuid4().hex[:16]
    out_path = upload_mod.restore_output_path(task_id, str(image))
    cancel_event = threading.Event()
    original_save = upload_mod.save_restore_result

    def save_then_cancel(result, path):
        original_save(result, path)
        cancel_event.set()

    monkeypatch.setattr(upload_mod, "save_restore_result", save_then_cancel)

    async def run():
        record_id = await _seed(db_path, task_id, "processing", image)
        db = HistoryDB(db_path=db_path)
        await db.initialize()
        statuses: list[str] = []
        original_update = db.update_task

        async def track_update(task_id: str, **kwargs):
            statuses.append(kwargs.get("status", ""))
            return await original_update(task_id, **kwargs)

        try:
            monkeypatch.setattr(db, "update_task", track_update)
            await upload_mod._run_restore_task(
                task_id,
                str(image),
                {},
                db,
                _FakeModelManager(),
                "VOSR2",
                cancel_event,
            )
            task = await db.get_task(task_id)
            record = await db.get_record(record_id)
        finally:
            await db.close()
        return task, record, statuses

    task, record, statuses = asyncio.run(run())
    assert task["status"] == "completed"
    assert record["status"] == "completed"
    assert record["output_file"] == out_path
    assert "failed" not in statuses
    assert "cancelled" not in statuses
    assert upload_mod.is_complete_restore_output(out_path)


def test_completed_db_cancellation_is_retried(tmp_path, monkeypatch):
    """completed 更新首次被取消时补记重试，最终两个状态均 completed，不写 failed。"""
    out_dir = tmp_path / "outputs"
    out_dir.mkdir()
    monkeypatch.setattr(upload_mod, "get_outputs_dir", lambda: str(out_dir))
    image = _input_image(tmp_path)
    db_path = str(tmp_path / "history.db")
    task_id = uuid.uuid4().hex[:16]
    out_path = upload_mod.restore_output_path(task_id, str(image))

    async def run():
        record_id = await _seed(db_path, task_id, "processing", image)
        db = HistoryDB(db_path=db_path)
        await db.initialize()
        original_update = db.update_task
        original_update_record = db.update_record
        task_statuses: list[str] = []
        record_statuses: list[str] = []
        completed_attempts = 0

        async def cancel_first_completed_update(task_id: str, **kwargs):
            nonlocal completed_attempts
            status = kwargs.get("status", "")
            task_statuses.append(status)
            if status == "completed":
                completed_attempts += 1
                if completed_attempts == 1:
                    raise asyncio.CancelledError()
            return await original_update(task_id, **kwargs)

        async def track_record_update(record_id: int, **kwargs):
            record_statuses.append(kwargs.get("status", ""))
            return await original_update_record(record_id, **kwargs)

        try:
            monkeypatch.setattr(db, "update_task", cancel_first_completed_update)
            monkeypatch.setattr(db, "update_record", track_record_update)
            await upload_mod._run_restore_task(
                task_id, str(image), {}, db, _FakeModelManager(), "VOSR2"
            )
            task = await db.get_task(task_id)
            record = await db.get_record(record_id)
        finally:
            await db.close()
        return task, record, task_statuses, record_statuses, completed_attempts

    task, record, task_statuses, record_statuses, attempts = asyncio.run(run())
    assert attempts == 2
    assert task_statuses == ["processing", "completed", "completed"]
    assert record_statuses == ["completed"]
    assert "failed" not in task_statuses
    assert "failed" not in record_statuses
    assert task["status"] == "completed"
    assert record["status"] == "completed"
    assert record["output_file"] == out_path
    assert upload_mod.is_complete_restore_output(out_path)


def test_cancellation_while_waiting_for_published_thread_completes(tmp_path, monkeypatch):
    """shield 等待期间收到取消、推理线程仍发布时，不得删除 PNG 或写 cancelled。"""
    out_dir = tmp_path / "outputs"
    out_dir.mkdir()
    monkeypatch.setattr(upload_mod, "get_outputs_dir", lambda: str(out_dir))
    image = _input_image(tmp_path)
    db_path = str(tmp_path / "history.db")
    task_id = uuid.uuid4().hex[:16]
    out_path = upload_mod.restore_output_path(task_id, str(image))
    started = threading.Event()
    release = threading.Event()
    manager = _FakeModelManager()

    def blocking_restore(image, params, progress_cb=None):  # noqa: ANN001, ANN002
        started.set()
        assert release.wait(5)
        return image

    monkeypatch.setattr(manager.engine, "restore", blocking_restore)

    async def run():
        record_id = await _seed(db_path, task_id, "processing", image)
        db = HistoryDB(db_path=db_path)
        await db.initialize()
        statuses: list[str] = []
        original_update = db.update_task

        async def track_update(task_id: str, **kwargs):
            statuses.append(kwargs.get("status", ""))
            return await original_update(task_id, **kwargs)

        try:
            monkeypatch.setattr(db, "update_task", track_update)
            running = asyncio.create_task(
                upload_mod._run_restore_task(
                    task_id, str(image), {}, db, manager, "VOSR2", threading.Event()
                )
            )
            assert await asyncio.to_thread(started.wait, 5)
            running.cancel()
            await asyncio.sleep(0)
            release.set()
            await asyncio.wait_for(running, timeout=5)
            task = await db.get_task(task_id)
            record = await db.get_record(record_id)
        finally:
            release.set()
            await db.close()
        return task, record, statuses

    task, record, statuses = asyncio.run(run())
    assert task["status"] == "completed"
    assert record["status"] == "completed"
    assert "failed" not in statuses
    assert "cancelled" not in statuses
    assert upload_mod.is_complete_restore_output(out_path)


def test_processing_orphan_replays_and_completes(tmp_path, monkeypatch):
    """a：processing 有输入时从原输入重放，不清空为失败。"""
    out_dir = tmp_path / "outputs"
    out_dir.mkdir()
    monkeypatch.setattr(upload_mod, "get_outputs_dir", lambda: str(out_dir))
    image = _input_image(tmp_path)
    db_path = str(tmp_path / "history.db")
    task_id = uuid.uuid4().hex[:16]

    async def run():
        record_id = await _seed(db_path, task_id, "processing", image, stale_terminal=True)
        db = HistoryDB(db_path=db_path)
        await db.initialize()
        queue = TaskQueue()
        manager = _FakeModelManager()
        await queue.start()
        try:
            summary = await recover_orphans(db, queue, manager, wait_for_space=True)
            task = await _wait_terminal(db, task_id)
            record = await db.get_record(record_id)
        finally:
            await queue.stop()
            await db.close()
        return summary, task, record

    summary, task, record = asyncio.run(run())
    assert summary == {"requeued": 1, "marked_failed": 0}
    assert task["status"] == "completed"
    assert task["error"] == ""
    assert task["finished_at"]
    assert Path(task["output_path"]).is_file()
    assert record["status"] == "completed"
    assert record["output_file"] == task["output_path"]


def test_processing_orphan_complete_output_skips_inference(tmp_path, monkeypatch):
    """b：完整原子输出已存在时直接 completed，推理调用次数为 0。"""
    out_dir = tmp_path / "outputs"
    out_dir.mkdir()
    monkeypatch.setattr(upload_mod, "get_outputs_dir", lambda: str(out_dir))
    image = _input_image(tmp_path)
    db_path = str(tmp_path / "history.db")
    task_id = uuid.uuid4().hex[:16]
    out_path = upload_mod.restore_output_path(task_id, str(image))
    upload_mod.save_restore_result(Image.new("RGB", (32, 32), "green"), out_path)

    async def run():
        record_id = await _seed(db_path, task_id, "processing", image, stale_terminal=True)
        db = HistoryDB(db_path=db_path)
        await db.initialize()
        manager = _FakeModelManager()
        try:
            summary = await recover_orphans(db, TaskQueue(), manager)
            task = await db.get_task(task_id)
            record = await db.get_record(record_id)
        finally:
            await db.close()
        return summary, task, record, manager.engine.calls

    summary, task, record, calls = asyncio.run(run())
    assert summary == {"requeued": 0, "marked_failed": 0}
    assert task["status"] == "completed"
    assert task["output_path"] == out_path
    assert task["output_size"] == Path(out_path).stat().st_size
    assert task["error"] == ""
    assert record["status"] == "completed"
    assert record["output_file"] == out_path
    assert calls == 0


def test_pending_orphan_complete_output_skips_inference(tmp_path, monkeypatch):
    """pending 与 processing 使用同一落盘输出检测规则。"""
    out_dir = tmp_path / "outputs"
    out_dir.mkdir()
    monkeypatch.setattr(upload_mod, "get_outputs_dir", lambda: str(out_dir))
    image = _input_image(tmp_path)
    db_path = str(tmp_path / "history.db")
    task_id = uuid.uuid4().hex[:16]
    out_path = upload_mod.restore_output_path(task_id, str(image))
    upload_mod.save_restore_result(Image.new("RGB", (8, 8), "white"), out_path)

    async def run():
        await _seed(db_path, task_id, "pending", image)
        db = HistoryDB(db_path=db_path)
        await db.initialize()
        manager = _FakeModelManager()
        try:
            summary = await recover_orphans(db, TaskQueue(), manager)
            task = await db.get_task(task_id)
        finally:
            await db.close()
        return summary, task, manager.engine.calls

    summary, task, calls = asyncio.run(run())
    assert summary == {"requeued": 0, "marked_failed": 0}
    assert task["status"] == "completed"
    assert task["output_path"] == out_path
    assert calls == 0


def test_duplicate_submit_executes_once():
    """c：同一 task_id 排队期间重复 submit 返回 False，不执行第二遍。"""

    async def run():
        queue = TaskQueue(maxsize=1)
        executed: list[str] = []
        finished = asyncio.Event()

        async def work():
            executed.append("once")
            finished.set()

        assert await queue.submit("same-id", work) is True
        assert await queue.submit("same-id", work) is False
        await queue.start()
        try:
            await asyncio.wait_for(finished.wait(), timeout=2)
            await _wait_until(lambda: not queue.is_active("same-id"))
        finally:
            await queue.stop()
        return executed

    assert asyncio.run(run()) == ["once"]


def test_duplicate_submit_while_running_returns_false():
    """运行中的同一 task_id 也保持幂等。"""

    async def run():
        queue = TaskQueue(maxsize=1)
        started = asyncio.Event()
        release = asyncio.Event()
        calls = 0

        async def work():
            nonlocal calls
            calls += 1
            started.set()
            await release.wait()

        await queue.start()
        try:
            assert await queue.submit("running-id", work)
            await asyncio.wait_for(started.wait(), timeout=2)
            assert await queue.submit("running-id", work) is False
            release.set()
            await _wait_until(lambda: not queue.is_active("running-id"))
        finally:
            release.set()
            await queue.stop()
        return calls

    assert asyncio.run(run()) == 1


def test_full_queue_without_wait_still_raises():
    """普通提交不改变队列满立即抛错的语义，并释放失败预留。"""
    from app.integrated_app.exceptions import TaskQueueFullError

    async def run():
        queue = TaskQueue(maxsize=1)

        async def work():
            return None

        assert await queue.submit("first", work)
        with pytest.raises(TaskQueueFullError):
            await queue.submit("second", work)
        assert not queue.is_active("second")
        await queue.stop()

    asyncio.run(run())


def test_recovery_duplicate_submit_false_is_not_counted(tmp_path, monkeypatch):
    """恢复提交返回 False 时不计 requeued，也不留下 running 假象。"""
    out_dir = tmp_path / "outputs"
    out_dir.mkdir()
    monkeypatch.setattr(upload_mod, "get_outputs_dir", lambda: str(out_dir))
    image = _input_image(tmp_path)
    db_path = str(tmp_path / "history.db")
    task_id = uuid.uuid4().hex[:16]

    class _DuplicateQueue:
        async def submit(self, *args, **kwargs):  # noqa: ANN002, ANN003
            return False

    async def run():
        await _seed(db_path, task_id, "processing", image, stale_terminal=True)
        db = HistoryDB(db_path=db_path)
        await db.initialize()
        try:
            summary = await recover_orphans(  # type: ignore[arg-type]
                db, _DuplicateQueue(), _FakeModelManager(), wait_for_space=True
            )
            task = await db.get_task(task_id)
        finally:
            await db.close()
        return summary, task

    summary, task = asyncio.run(run())
    assert summary == {"requeued": 0, "marked_failed": 0}
    assert task["status"] == "pending"
    assert task["error"] == ""
    assert task["output_path"] == ""
    assert task["finished_at"] is None


def test_recovery_wait_for_space_executes_second_orphan(tmp_path, monkeypatch):
    """d：恢复队列满时等待空位，第二个任务最终也执行，不死锁。"""
    out_dir = tmp_path / "outputs"
    out_dir.mkdir()
    monkeypatch.setattr(upload_mod, "get_outputs_dir", lambda: str(out_dir))
    image = _input_image(tmp_path)
    db_path = str(tmp_path / "history.db")
    first_id = uuid.uuid4().hex[:16]
    second_id = uuid.uuid4().hex[:16]

    async def run():
        await _seed(db_path, first_id, "pending", image)
        await _seed(db_path, second_id, "pending", image)
        db = HistoryDB(db_path=db_path)
        await db.initialize()
        queue = TaskQueue(maxsize=1)
        manager = _FakeModelManager()
        release_blocker = asyncio.Event()

        async def blocker():
            await release_blocker.wait()

        await queue.start()
        recovery_task: asyncio.Task | None = None
        try:
            assert await queue.submit("blocker", blocker)
            recovery_task = asyncio.create_task(
                recover_orphans(db, queue, manager, wait_for_space=True)
            )
            await _wait_until(lambda: queue.stats()["pending"] == 1)
            assert not recovery_task.done()
            release_blocker.set()
            summary = await asyncio.wait_for(recovery_task, timeout=5)
            first = await _wait_terminal(db, first_id)
            second = await _wait_terminal(db, second_id)
        finally:
            release_blocker.set()
            if recovery_task is not None and not recovery_task.done():
                recovery_task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await recovery_task
            await queue.stop()
            await db.close()
        return summary, first, second, manager.engine.calls

    summary, first, second, calls = asyncio.run(run())
    assert summary == {"requeued": 2, "marked_failed": 0}
    assert first["status"] == "completed"
    assert second["status"] == "completed"
    assert calls == 2


def test_partial_pillow_save_fails_without_output(tmp_path, monkeypatch):
    """e：Pillow 写部分 .part 后抛错，任务 failed 且最终文件和 .part 都不存在。"""
    out_dir = tmp_path / "outputs"
    out_dir.mkdir()
    monkeypatch.setattr(upload_mod, "get_outputs_dir", lambda: str(out_dir))
    image = _input_image(tmp_path)
    db_path = str(tmp_path / "history.db")
    task_id = uuid.uuid4().hex[:16]
    seen_formats: list[str] = []

    def fail_save(self, fp, format=None):  # noqa: ANN001, ANN002
        seen_formats.append(format)
        Path(fp).write_bytes(b"partial-png")
        raise OSError("磁盘写入失败")

    monkeypatch.setattr(Image.Image, "save", fail_save)

    async def run():
        record_id = await _seed(db_path, task_id, "pending", image)
        db = HistoryDB(db_path=db_path)
        await db.initialize()
        try:
            await upload_mod._run_restore_task(
                task_id,
                str(image),
                {},
                db,
                _FakeModelManager(),
                "VOSR2",
            )
            task = await db.get_task(task_id)
            record = await db.get_record(record_id)
        finally:
            await db.close()
        return task, record

    task, record = asyncio.run(run())
    out_path = upload_mod.restore_output_path(task_id, str(image))
    assert seen_formats == ["PNG"]
    assert task["status"] == "failed"
    assert "磁盘写入失败" in task["error"]
    assert record["status"] == "failed"
    assert not Path(out_path).exists()
    assert not Path(f"{out_path}.part").exists()
    assert list(out_dir.iterdir()) == []


def test_cuda_oom_unloads_engine_and_leaves_no_output(tmp_path, monkeypatch):
    """f：假引擎抛 CUDA OOM 时卸载引擎、任务 failed、无输出。"""
    out_dir = tmp_path / "outputs"
    out_dir.mkdir()
    monkeypatch.setattr(upload_mod, "get_outputs_dir", lambda: str(out_dir))
    image = _input_image(tmp_path)
    db_path = str(tmp_path / "history.db")
    task_id = uuid.uuid4().hex[:16]
    manager = _FakeModelManager(_FakeEngine(RuntimeError("CUDA out of memory")))

    async def run():
        record_id = await _seed(db_path, task_id, "pending", image)
        db = HistoryDB(db_path=db_path)
        await db.initialize()
        try:
            await upload_mod._run_restore_task(task_id, str(image), {}, db, manager, "VOSR2")
            task = await db.get_task(task_id)
            record = await db.get_record(record_id)
        finally:
            await db.close()
        return task, record

    task, record = asyncio.run(run())
    out_path = upload_mod.restore_output_path(task_id, str(image))
    assert manager.unload_calls == 1
    assert task["status"] == "failed"
    assert "CUDA out of memory" in task["error"]
    assert record["status"] == "failed"
    assert not Path(out_path).exists()
    assert not Path(f"{out_path}.part").exists()
    assert list(out_dir.iterdir()) == []


def test_cancelled_space_wait_releases_reserved_id():
    """等待空位的 submit 被取消时不得泄漏预留 ID。"""

    async def run():
        queue = TaskQueue(maxsize=1)

        async def work():
            return None

        assert await queue.submit("occupies", work)
        waiter = asyncio.create_task(queue.submit("waiting", work, wait_for_space=True))
        await asyncio.sleep(0)
        assert queue.is_active("waiting")
        waiter.cancel()
        with pytest.raises(asyncio.CancelledError):
            await waiter
        assert not queue.is_active("waiting")
        await queue.start()
        try:
            await _wait_until(lambda: not queue.is_active("occupies"))
            assert await queue.submit("waiting", work)
            await _wait_until(lambda: not queue.is_active("waiting"))
        finally:
            await queue.stop()

    asyncio.run(run())


def test_request_cancel_space_wait_returns_false_and_releases_id():
    """运行外取消等待提交返回 False，并清理预留 ID。"""

    async def run():
        queue = TaskQueue(maxsize=1)

        async def work():
            return None

        assert await queue.submit("occupies", work)
        waiter = asyncio.create_task(queue.submit("waiting", work, wait_for_space=True))
        await asyncio.sleep(0)
        queue.request_cancel("waiting")
        assert await asyncio.wait_for(waiter, timeout=2) is False
        assert not queue.is_active("waiting")
        await queue.stop()

    asyncio.run(run())


def test_skipped_cancelled_task_releases_id():
    """worker 跳过排队取消任务后释放 ID，允许以后再次提交同一 ID。"""

    async def run():
        queue = TaskQueue(maxsize=1)
        calls = 0
        finished = asyncio.Event()

        async def work():
            nonlocal calls
            calls += 1
            finished.set()

        assert await queue.submit("same-id", work)
        queue.request_cancel("same-id")
        await queue.start()
        try:
            await _wait_until(lambda: not queue.is_active("same-id"))
            assert calls == 0
            assert await queue.submit("same-id", work)
            await asyncio.wait_for(finished.wait(), timeout=2)
        finally:
            await queue.stop()
        return calls

    assert asyncio.run(run()) == 1


def test_queue_stop_discards_pending_and_can_restart():
    """停止时未执行条目释放 ID，队列可再次启动并执行新任务。"""

    async def run():
        queue = TaskQueue(maxsize=1)
        executed: list[str] = []
        finished = asyncio.Event()

        async def work():
            executed.append("after-restart")
            finished.set()

        assert await queue.submit("discarded", work)
        await queue.stop()
        assert not queue.is_active("discarded")
        await queue.start()
        try:
            assert await queue.submit("after-restart", work)
            await asyncio.wait_for(finished.wait(), timeout=2)
        finally:
            await queue.stop()
        return executed

    assert asyncio.run(run()) == ["after-restart"]


def test_lifespan_recovery_is_background_and_cancelled_before_queue_stop(tmp_path, monkeypatch):
    """启动不被恢复等待阻塞；关闭先取消 recovery，再 stop queue。"""
    from app.integrated_app import orphan_recovery
    from app.integrated_app.app_server import create_app

    entered = threading.Event()
    cancelled = threading.Event()

    async def blocked_recovery(*args, **kwargs):  # noqa: ANN002, ANN003
        assert kwargs["wait_for_space"] is True
        entered.set()
        try:
            await asyncio.Event().wait()
        finally:
            cancelled.set()

    monkeypatch.setattr(orphan_recovery, "recover_orphans", blocked_recovery)
    app = create_app(
        {
            "history": {"db_path": str(tmp_path / "history.db")},
            "server": {"auto_open_browser": False},
            "model": {"auto_load": False, "idle_unload_minutes": 0},
        }
    )
    queue = app.state.task_queue
    original_stop = queue.stop
    stop_order: list[bool] = []
    recovery_task: asyncio.Task | None = None

    async def checked_stop():
        stop_order.append(bool(recovery_task and recovery_task.cancelled()))
        await original_stop()

    monkeypatch.setattr(queue, "stop", checked_stop)

    async def run():
        nonlocal recovery_task
        async with asyncio.timeout(5):
            async with app.router.lifespan_context(app):
                recovery_task = app.state.orphan_recovery_task
                assert await asyncio.to_thread(entered.wait, 2)
                assert not recovery_task.done()

    asyncio.run(run())
    assert cancelled.is_set()
    assert stop_order == [True]


def test_background_recovery_exception_is_logged(monkeypatch, caplog):
    """后台恢复异常必须留下明确错误日志。"""
    import logging

    from app.integrated_app import orphan_recovery
    from app.integrated_app.app_server import _recover_orphans_background

    async def fail_recovery(*args, **kwargs):  # noqa: ANN002, ANN003
        raise RuntimeError("恢复数据库失败")

    monkeypatch.setattr(orphan_recovery, "recover_orphans", fail_recovery)
    with caplog.at_level(logging.ERROR):
        asyncio.run(_recover_orphans_background(None, None, None))  # type: ignore[arg-type]
    assert "后台孤儿恢复失败" in caplog.text
    assert "恢复数据库失败" in caplog.text

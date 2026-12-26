"""VOS-01/02/03：进度合并、关闭有界取消、版本化迁移。"""

from __future__ import annotations

import asyncio
import sqlite3
import time
from pathlib import Path

import pytest

from app.integrated_app.history_db import HistoryDB
from app.integrated_app.task_queue import TaskQueue


def test_progress_callback_coalesces_db_writes(monkeypatch):
    from app.integrated_app.routes.restore import upload as upload_mod

    writes: list[dict] = []

    async def fake_update(_task_id, _db, **kwargs):
        writes.append(kwargs)

    async def run():
        monkeypatch.setattr(upload_mod.common, "update_task_state", fake_update)
        cb = upload_mod._ProgressCoalescer(
            "task-1", object(), loop=asyncio.get_running_loop()
        )
        for index in range(100):
            cb("sample", index / 100, f"tile {index}")
        await cb.flush_final()
        return cb

    asyncio.run(run())
    assert len(writes) <= 2, f"100 次回调写库 {len(writes)} 次，未合并"
    assert writes[-1]["progress"] == 0.99
    assert writes[-1]["current_stage"] == "sample"


def test_stop_sends_cancel_and_is_bounded():
    async def run():
        queue = TaskQueue(stop_timeout_seconds=0.2)
        await queue.start()
        started = asyncio.Event()
        cancelled = asyncio.Event()

        async def stuck():
            started.set()
            await asyncio.sleep(30)

        await queue.submit("stuck", stuck, on_cancel=cancelled.set)
        await asyncio.wait_for(started.wait(), timeout=1)
        t0 = time.monotonic()
        await queue.stop()
        elapsed = time.monotonic() - t0
        return elapsed, cancelled.is_set(), queue.current_task_id()

    elapsed, cancelled, current = asyncio.run(run())
    assert elapsed < 2.0, f"stop 耗时 {elapsed:.2f}s，未按 0.2s 上限强制取消"
    assert cancelled is True, "stop 必须先发 cancel token"
    assert current is None


def _create_v1_db(path: Path) -> None:
    con = sqlite3.connect(path)
    try:
        con.executescript(
            """
            CREATE TABLE history (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                input_file TEXT NOT NULL,
                output_file TEXT DEFAULT '',
                task_type TEXT DEFAULT 'image',
                status TEXT DEFAULT 'pending',
                checkpoint TEXT DEFAULT '',
                params_json TEXT DEFAULT '{}',
                error TEXT DEFAULT '',
                processing_time REAL DEFAULT 0,
                output_size INTEGER DEFAULT 0,
                created_at TEXT NOT NULL
            );
            CREATE TABLE tasks (
                task_id TEXT PRIMARY KEY,
                record_id INTEGER,
                status TEXT DEFAULT 'pending',
                progress REAL DEFAULT 0,
                message TEXT DEFAULT '',
                error TEXT DEFAULT '',
                output_path TEXT DEFAULT '',
                output_size INTEGER DEFAULT 0,
                processing_time REAL DEFAULT 0,
                current_stage TEXT DEFAULT '',
                task_type TEXT DEFAULT 'image',
                params_json TEXT DEFAULT '{}',
                created_at TEXT NOT NULL,
                finished_at TEXT DEFAULT NULL
            );
            INSERT INTO history (input_file, status, created_at) VALUES ('/tmp/a.png', 'completed', '2026-01-01 00:00:00');
            PRAGMA user_version=1;
            """
        )
        con.commit()
    finally:
        con.close()


def test_v1_database_migrates_to_v2_with_backup(tmp_path: Path):
    db_path = tmp_path / "history.db"
    _create_v1_db(db_path)

    async def run():
        db = HistoryDB(db_path=str(db_path))
        await db.initialize()
        cursor = await db.db.execute("PRAGMA user_version")
        version = (await cursor.fetchone())[0]
        cursor = await db.db.execute("PRAGMA table_info(history)")
        columns = {row[1] for row in await cursor.fetchall()}
        cursor = await db.db.execute("SELECT input_file, status FROM history")
        rows = await cursor.fetchall()
        await db.close()
        return version, columns, rows

    version, columns, rows = asyncio.run(run())
    assert version == 2
    assert "updated_at" in columns
    assert rows and rows[0]["input_file"] == "/tmp/a.png"
    assert list(tmp_path.glob("history.db.bak-v1-*")), "迁移前必须备份旧库"


def test_migration_failure_blocks_startup(tmp_path: Path, monkeypatch):
    from app.integrated_app import history_db as history_mod

    db_path = tmp_path / "history.db"
    _create_v1_db(db_path)

    async def boom(_db):
        raise RuntimeError("synthetic migration failure")

    monkeypatch.setitem(history_mod.MIGRATIONS, 1, boom)

    async def run():
        db = HistoryDB(db_path=str(db_path))
        with pytest.raises(RuntimeError) as excinfo:
            await db.initialize()
        return str(excinfo.value)

    message = asyncio.run(run())
    assert "数据库迁移失败" in message
    con = sqlite3.connect(db_path)
    try:
        assert con.execute("PRAGMA user_version").fetchone()[0] == 1
    finally:
        con.close()

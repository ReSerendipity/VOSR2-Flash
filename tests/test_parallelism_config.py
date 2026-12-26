"""VOS-08：多 worker/多 GPU 预留配置的规范化与默认单 worker。"""

from __future__ import annotations

from app.integrated_app.config import DEFAULTS, runtime_parallelism


def test_default_is_single_worker_single_gpu():
    info = runtime_parallelism(DEFAULTS)
    assert info["worker_count"] == 1
    assert info["requested_worker_count"] == 1
    assert info["gpu_devices"] == ["0"]
    assert info["multi_worker_supported"] is False


def test_requested_worker_count_is_recorded_but_not_activated():
    info = runtime_parallelism({"task": {"worker_count": 4, "gpu_devices": [0, 1]}})
    assert info["worker_count"] == 1
    assert info["requested_worker_count"] == 4
    assert info["gpu_devices"] == ["0", "1"]
    assert info["multi_worker_supported"] is False


def test_invalid_values_fall_back_to_single_worker():
    info = runtime_parallelism({"task": {"worker_count": "many", "gpu_devices": []}})
    assert info["worker_count"] == 1
    assert info["requested_worker_count"] == 1
    assert info["gpu_devices"] == ["0"]

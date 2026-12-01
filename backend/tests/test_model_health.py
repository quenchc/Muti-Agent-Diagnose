import pytest
from fastapi.testclient import TestClient

from app.modules.models import cuda
from app.modules.models.api import app


@pytest.mark.parametrize(
    ("gpu_required", "device_count", "expected_status", "expected_accelerator"),
    [("0", 0, 200, "cpu"), ("1", 2, 200, "cuda"), ("1", 0, 503, "cuda")],
)
def test_model_readiness_follows_the_requested_compute_mode(
    monkeypatch, gpu_required, device_count, expected_status, expected_accelerator
):
    monkeypatch.setenv("CXO_REQUIRE_GPU", gpu_required)
    monkeypatch.setattr(cuda, "visible_device_count", lambda: device_count)

    response = TestClient(app).get("/health/ready")

    assert response.status_code == expected_status
    assert response.json()["accelerator"] == expected_accelerator


def test_cuda_device_count_is_read_from_the_driver(monkeypatch):
    class Driver:
        def cuInit(self, flags):
            return 0

        def cuDeviceGetCount(self, count):
            count.contents.value = 2
            return 0

    monkeypatch.setattr(cuda.ctypes, "CDLL", lambda name: Driver())

    assert cuda.visible_device_count() == 2


def test_missing_cuda_driver_reports_zero_devices(monkeypatch):
    def missing_driver(name):
        raise OSError("CUDA driver library is unavailable")

    monkeypatch.setattr(cuda.ctypes, "CDLL", missing_driver)

    assert cuda.visible_device_count() == 0

import pytest
from fastapi.testclient import TestClient

from app.main import app
from app.modules.operations import health
from app.modules.operations.schema import SchemaStatus


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("CXO_DATA_PATH", str(tmp_path))
    monkeypatch.setattr(
        health, "schema_status", lambda: SchemaStatus("ready", "revision", "revision")
    )
    monkeypatch.setattr(health, "broker_ready", lambda: True)
    return TestClient(app)


def test_liveness_is_independent_of_dependencies(client, monkeypatch):
    def fail_if_called():
        pytest.fail("liveness must not probe dependencies")

    for probe in ("schema_status", "broker_ready", "storage_ready"):
        monkeypatch.setattr(health, probe, fail_if_called)

    response = client.get("/health/live")

    assert response.status_code == 200
    assert response.json() == {"status": "ok"}


def test_readiness_reports_available_dependencies(client):
    response = client.get("/health/ready")

    assert response.status_code == 200
    assert response.json() == {
        "status": "ok",
        "checks": {"database": True, "broker": True, "storage": True},
    }


@pytest.mark.parametrize("dependency", ["database", "broker", "storage"])
def test_readiness_returns_503_when_dependency_is_unavailable(client, monkeypatch, dependency):
    if dependency == "storage":
        monkeypatch.delenv("CXO_DATA_PATH")
    elif dependency == "database":
        monkeypatch.setattr(
            health, "schema_status", lambda: SchemaStatus("unavailable", None, "revision")
        )
    else:
        monkeypatch.setattr(health, f"{dependency}_ready", lambda: False)

    response = client.get("/health/ready")

    assert response.status_code == 503
    assert response.json()["checks"][dependency] is False

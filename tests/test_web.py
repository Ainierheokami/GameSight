from fastapi.testclient import TestClient

from gamesight.osd import OsdRegistry
from gamesight.web import app as web_app
from gamesight.web.app import app

client = TestClient(app)


def test_health_endpoint_reports_current_version() -> None:
    response = client.get("/api/health")

    assert response.status_code == 200
    assert response.json() == {"status": "ready", "version": "0.1.0"}


def test_dashboard_and_empty_resource_endpoints_are_available() -> None:
    assert client.get("/").status_code == 200
    assert "root" in client.get("/").text
    assert client.get("/api/games").json() == {"games": []}
    assert client.get("/api/tasks").json() == {"tasks": []}


def test_osd_targets_are_explicitly_saved_to_local_registry(tmp_path) -> None:
    original = web_app.osd_registry
    web_app.osd_registry = OsdRegistry(tmp_path / "local.osd.json")
    try:
        response = client.put("/api/osd/targets", json={"process_name": "msedge.exe", "backend": "d3d11", "enabled": False, "label": "Browser"})
        assert response.status_code == 200
        assert client.get("/api/osd/targets").json()["targets"][0]["process_name"] == "msedge.exe"
    finally:
        web_app.osd_registry = original

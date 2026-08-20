from fastapi.testclient import TestClient

from gamesight.web.app import app

client = TestClient(app)


def test_health_endpoint_reports_current_version() -> None:
    response = client.get("/api/health")

    assert response.status_code == 200
    assert response.json() == {"status": "ready", "version": "0.1.0"}


def test_dashboard_and_empty_resource_endpoints_are_available() -> None:
    assert client.get("/").status_code == 200
    assert client.get("/api/games").json() == {"games": []}
    assert client.get("/api/tasks").json() == {"tasks": []}

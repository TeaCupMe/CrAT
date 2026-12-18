from fastapi.testclient import TestClient

from crat_server.main import app


def test_api_liveness_without_external_services() -> None:
    with TestClient(app) as client:
        response = client.get("/api/v1/system/health")

    assert response.status_code == 200
    assert response.json() == {"service": "crat-api", "status": "ok"}

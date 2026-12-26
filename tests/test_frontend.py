"""Frontend Velora AI satu berkas disajikan backend di path root."""

from tests.conftest import client


def test_frontend_served_at_root():
    response = client.get("/")

    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/html")
    assert "<title>Velora AI</title>" in response.text
    # Mode suara frontend butuh mikrofon dari origin yang sama.
    assert "microphone=(self)" in response.headers["permissions-policy"]


def test_api_still_reachable_alongside_frontend():
    response = client.get("/api/v1/health")

    assert response.status_code == 200

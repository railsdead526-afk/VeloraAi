"""Alur ujung-ke-ujung yang dipakai frontend Velora AI (web/index.html).

Frontend same-origin memakai cookie httpOnly + header CSRF, bukan Bearer
token di localStorage. Test ini meniru persis urutan panggilan frontend:
daftar -> masuk -> profil -> buat percakapan -> streaming -> riwayat ->
ganti judul -> hapus -> keluar -> akses tanpa sesi ditolak.
Provider AI memakai mock bawaan repo.
"""

from unittest.mock import patch

from fastapi.testclient import TestClient

from app.main import app
from tests.conftest import client

EMAIL = "frontend-flow@example.com"
PASSWORD = "securepass123"


def _csrf_headers() -> dict:
    csrf = client.cookies.get("velora_csrf")
    assert csrf, "login harus memasang cookie CSRF untuk frontend"
    return {"X-CSRF-Token": csrf}


def test_frontend_cookie_auth_chat_streaming_flow():
    # Tanpa sesi: akses ditolak.
    anon = TestClient(app)
    assert anon.get("/api/v1/auth/me").status_code == 401
    assert anon.get("/api/v1/conversations").status_code == 401

    # Daftar lalu masuk; sesi lewat cookie httpOnly + CSRF.
    register = client.post(
        "/api/v1/auth/register", json={"email": EMAIL, "password": PASSWORD}
    )
    assert register.status_code == 201
    assert register.json()["email"] == EMAIL

    login = client.post(
        "/api/v1/auth/login", json={"email": EMAIL, "password": PASSWORD}
    )
    assert login.status_code == 200
    assert "velora_access_token" in client.cookies
    assert "velora_csrf" in client.cookies
    set_cookie = "; ".join(login.headers.get_list("set-cookie"))
    assert "velora_access_token=" in set_cookie
    assert "HttpOnly" in set_cookie

    # Profil asli dari API.
    me = client.get("/api/v1/auth/me")
    assert me.status_code == 200
    assert me.json()["email"] == EMAIL
    assert me.json()["role"] == "free"

    # Mutasi tanpa header CSRF ditolak (frontend wajib mengirimnya).
    assert client.post("/api/v1/conversations", json={"title": "Tanpa CSRF"}).status_code == 403

    # Buat percakapan seperti frontend saat pesan pertama dikirim.
    created = client.post(
        "/api/v1/conversations",
        headers=_csrf_headers(),
        json={"title": "Halo Velora"},
    )
    assert created.status_code == 201
    conversation_id = created.json()["id"]

    # Streaming SSE sampai done, dengan message_id.
    with patch("app.api.v1.agent_stream.settings.ai_provider", "mock"), patch(
        "app.api.v1.conversations.settings.ai_provider", "mock"
    ):
        stream = client.post(
            f"/api/v1/conversations/{conversation_id}/messages/stream",
            headers=_csrf_headers(),
            json={"content": "Halo Velora", "use_rag": True},
        )
    assert stream.status_code == 200
    assert "text/event-stream" in stream.headers["content-type"]
    assert '"type": "token"' in stream.text
    assert '"type": "done"' in stream.text
    assert '"message_id"' in stream.text
    assert '"user_message_id"' in stream.text
    assert '"type": "error"' not in stream.text

    # Riwayat termuat ulang dari server: user lalu assistant.
    history = client.get(f"/api/v1/conversations/{conversation_id}/messages")
    assert history.status_code == 200
    messages = history.json()
    assert [m["role"] for m in messages] == ["user", "assistant"]
    assert messages[0]["content"] == "Halo Velora"
    assert messages[1]["content"].strip()

    listing = client.get("/api/v1/conversations")
    assert [c["id"] for c in listing.json()] == [conversation_id]

    # Ganti judul (PATCH) lalu hapus percakapan.
    renamed = client.patch(
        f"/api/v1/conversations/{conversation_id}",
        headers=_csrf_headers(),
        json={"title": "Judul baru"},
    )
    assert renamed.status_code == 200
    assert renamed.json()["title"] == "Judul baru"

    deleted = client.delete(
        f"/api/v1/conversations/{conversation_id}", headers=_csrf_headers()
    )
    assert deleted.status_code == 204
    assert client.get("/api/v1/conversations").json() == []

    # Keluar membersihkan cookie; akses berikutnya ditolak.
    logout = client.post("/api/v1/auth/logout", headers=_csrf_headers())
    assert logout.status_code == 204
    assert client.get("/api/v1/auth/me").status_code == 401


def test_frontend_uses_api_not_local_simulation():
    html = client.get("/").text
    # Tersambung ke API same-origin dengan CSRF + streaming SSE.
    assert "/api/v1" in html
    assert "velora_csrf" in html
    assert "X-CSRF-Token" in html
    assert "/messages/stream" in html
    assert "/auth/register" in html
    assert "/payments/create" in html
    # Tidak ada lagi jawaban simulasi lokal atau akun pura-pura.
    assert "generateAnswer" not in html
    assert "dedi@gmail.com" not in html
    # Token tidak disimpan frontend (sesi cookie httpOnly dari server).
    assert "access_token" not in html

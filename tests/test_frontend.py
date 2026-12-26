"""Frontend Velora AI satu berkas disajikan backend di path root."""

from tests.conftest import client


def test_frontend_served_at_root():
    response = client.get("/")

    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/html")
    assert "<title>Velora AI</title>" in response.text
    # Mode suara frontend butuh mikrofon dari origin yang sama.
    assert "microphone=(self)" in response.headers["permissions-policy"]
    # Logo "G" Google warna-warni inline SVG, tanpa latar putih.
    assert 'class="g-logo"' in response.text
    assert 'fill="#FF3D00"' in response.text
    # Tiga paket dengan harga bawaan; Max bisa dipilih untuk pembayaran.
    assert "Rp149.000" in response.text
    assert 'id="btn-get-max"' in response.text
    assert "DEFAULT_PRICES={pro:49000, max:149000}" in response.text


def test_api_still_reachable_alongside_frontend():
    response = client.get("/api/v1/health")

    assert response.status_code == 200

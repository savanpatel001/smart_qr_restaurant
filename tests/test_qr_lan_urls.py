import re
from pathlib import Path
import pytest
import qrcode
from PIL import Image, ImageChops
from config import Config, TestingConfig
from app import create_app
from app.extensions import db
from app.models import Admin, Restaurant, RestaurantTable
from app.utils.qr_helper import (
    build_table_qr_url,
    detect_lan_ip,
    generate_table_qr,
    get_public_base_url,
    is_loopback_url,
)


def test_config_listens_on_all_interfaces():
    assert Config.FLASK_HOST == "0.0.0.0"
    assert Config.FLASK_PORT == 5000


def test_lan_ip_detection_and_base_url_resolution():
    ip = detect_lan_ip()
    assert not ip.startswith("127.")
    assert not ip.startswith("169.254.")

    # Never use localhost or 127.0.0.1 even when admin browses locally
    resolved_from_127 = get_public_base_url(
        configured_base_url="",
        port=5000,
        request_host_url="http://127.0.0.1:5000/",
    )
    assert not is_loopback_url(resolved_from_127)
    assert f"http://{ip}:5000" == resolved_from_127

    resolved_from_localhost = get_public_base_url(
        configured_base_url="",
        port=5000,
        request_host_url="http://localhost:5000/",
    )
    assert resolved_from_localhost == f"http://{ip}:5000"

    # Production BASE_URL overrides auto-detected LAN IP
    prod = build_table_qr_url("tbl-01-xyz", configured_base_url="https://qr.bistro.example/", port=5000)
    assert prod == "https://qr.bistro.example/table/tbl-01-xyz"

    # Loopback target URL is rejected explicitly
    with pytest.raises(ValueError):
        generate_table_qr("http://127.0.0.1:5000/table/abc", "abc", ".")


@pytest.fixture()
def lan_app(tmp_path):
    class TempLanConfig(TestingConfig):
        QR_FOLDER = str(tmp_path / "qrcodes")
        UPLOAD_FOLDER = str(tmp_path / "uploads")
        BASE_URL = ""
        FLASK_PORT = 5000

    app = create_app(TempLanConfig)
    with app.app_context():
        db.create_all()
        rest = Restaurant(name="Saffron & Ember Kitchen", tagline="Bistro")
        db.session.add(rest)
        db.session.flush()

        adm = Admin(
            restaurant_id=rest.id,
            username="lan_admin",
            email="lan@test.local",
            full_name="LAN Admin",
            role="admin",
        )
        adm.set_password("LanSecret!123")
        db.session.add(adm)
        db.session.commit()

    yield app

    with app.app_context():
        db.session.remove()
        db.drop_all()


def _csrf(client, path="/admin/login") -> str:
    html = client.get(path).get_data(as_text=True)
    m = re.search(r'<meta name="csrf-token" content="([^"]+)"', html)
    assert m
    return m.group(1)


def test_qr_generation_regeneration_and_invalid_table_handling(lan_app):
    admin = lan_app.test_client()
    tok = _csrf(admin, "/admin/login")
    admin.post("/admin/login", data={"csrf_token": tok, "username": "lan_admin", "password": "LanSecret!123"})

    adm_tok = _csrf(admin, "/admin/tables-qr")
    r1 = admin.post(
        "/api/tables",
        headers={"X-CSRFToken": adm_tok},
        json={"table_number": "T-01", "capacity": 2, "zone": "Main"},
    )
    r2 = admin.post(
        "/api/tables",
        headers={"X-CSRFToken": adm_tok},
        json={"table_number": "T-02", "capacity": 4, "zone": "Patio"},
    )
    assert r1.status_code == 201 and r2.status_code == 201
    t1 = r1.get_json()
    t2 = r2.get_json()

    expected_ip = detect_lan_ip()
    assert t1["qr_url"] == f"http://{expected_ip}:5000/table/{t1['qr_token']}"
    assert t2["qr_url"] == f"http://{expected_ip}:5000/table/{t2['qr_token']}"
    assert "127.0.0.1" not in t1["qr_url"] and "localhost" not in t1["qr_url"]

    # Verify generated PNG encodes the exact LAN URL
    qr_png_path = Path(lan_app.config["QR_FOLDER"]) / f"table_{t1['qr_token']}.png"
    qr = qrcode.QRCode(version=1, error_correction=qrcode.constants.ERROR_CORRECT_M, box_size=8, border=3)
    qr.add_data(t1["qr_url"])
    qr.make(fit=True)
    expected_img = qr.make_image(fill_color="#14181f", back_color="#ffffff").convert("RGB")
    actual_img = Image.open(qr_png_path).convert("RGB")
    assert ImageChops.difference(expected_img, actual_img).getbbox() is None

    # Regenerate all QRs button succeeds
    regen = admin.post("/admin/tables/regenerate-all-qr", data={"csrf_token": adm_tok}, follow_redirects=True)
    assert regen.status_code == 200
    assert "Regenerated 2 QR code(s)" in regen.get_data(as_text=True)

    # Invalid table IDs & tokens return 404 cleanly
    assert admin.get("/api/tables/9999").status_code == 404
    assert admin.delete("/api/tables/9999", headers={"X-CSRFToken": adm_tok}).status_code == 404
    assert admin.post("/admin/tables/9999/regenerate-qr", data={"csrf_token": adm_tok}).status_code == 404
    assert admin.get("/table/does-not-exist").status_code == 404
    assert admin.get("/menu?qr=does-not-exist").status_code == 404
    assert admin.get("/menu?table=T-999").status_code == 404

    # Table 1 and Table 2 open distinct table sessions
    c1 = lan_app.test_client()
    c2 = lan_app.test_client()
    m1 = c1.get(f"/table/{t1['qr_token']}", follow_redirects=True).get_data(as_text=True)
    m2 = c2.get(f"/table/{t2['qr_token']}", follow_redirects=True).get_data(as_text=True)
    assert "Table <span data-active-table>T-01</span>" in m1
    assert "Table <span data-active-table>T-02</span>" in m2

import io
from decimal import Decimal
from pathlib import Path
import re
from PIL import Image, PngImagePlugin
import pytest
from config import Config, ProductionConfig, TestingConfig
from app import create_app
from app.extensions import db
from app.models import (
    Admin,
    FoodCategory,
    FoodItem,
    Order,
    Restaurant,
    RestaurantTable,
    Review,
    WaiterCall,
)
from app.utils.validators import ValidationError, save_validated_image
from werkzeug.datastructures import FileStorage


@pytest.fixture()
def multi_tenant_app(tmp_path):
    class SecAuditConfig(TestingConfig):
        QR_FOLDER = str(tmp_path / "qrcodes")
        UPLOAD_FOLDER = str(tmp_path / "uploads")
        LOGIN_MAX_ATTEMPTS = 3
        LOGIN_WINDOW_SECONDS = 60
        LOGIN_COOLDOWN_SECONDS = 60

    app = create_app(SecAuditConfig)
    with app.app_context():
        db.create_all()

        rest_a = Restaurant(name="Alpha Bistro", tagline="Venue A")
        rest_b = Restaurant(name="Beta Kitchen", tagline="Venue B")
        db.session.add_all([rest_a, rest_b])
        db.session.flush()

        adm_a = Admin(
            restaurant_id=rest_a.id,
            username="admin_a",
            email="admin_a@test.local",
            full_name="Alpha Manager",
            role="admin",
        )
        adm_a.set_password("AlphaAdmin!99")

        kit_a = Admin(
            restaurant_id=rest_a.id,
            username="kitchen_a",
            email="kitchen_a@test.local",
            full_name="Alpha Chef",
            role="kitchen",
        )
        kit_a.set_password("AlphaChef!99")

        adm_b = Admin(
            restaurant_id=rest_b.id,
            username="admin_b",
            email="admin_b@test.local",
            full_name="Beta Manager",
            role="admin",
        )
        adm_b.set_password("BetaAdmin!99")

        kit_b = Admin(
            restaurant_id=rest_b.id,
            username="kitchen_b",
            email="kitchen_b@test.local",
            full_name="Beta Chef",
            role="kitchen",
        )
        kit_b.set_password("BetaChef!99")

        disabled_user = Admin(
            restaurant_id=rest_a.id,
            username="disabled_user",
            email="disabled@test.local",
            full_name="Disabled Staff",
            role="admin",
            is_active=False,
        )
        disabled_user.set_password("DisabledPass!99")

        db.session.add_all([adm_a, kit_a, adm_b, kit_b, disabled_user])

        cat_a = FoodCategory(restaurant_id=rest_a.id, name="Alpha Plates", slug="alpha-plates")
        cat_b = FoodCategory(restaurant_id=rest_b.id, name="Beta Plates", slug="beta-plates")
        db.session.add_all([cat_a, cat_b])
        db.session.flush()

        food_a = FoodItem(
            restaurant_id=rest_a.id,
            category_id=cat_a.id,
            name="Alpha Secret Dish",
            short_desc="Venue A special",
            description="Venue A special",
            price=Decimal("20.00"),
            is_available=True,
        )
        food_b = FoodItem(
            restaurant_id=rest_b.id,
            category_id=cat_b.id,
            name="Beta Signature Dish",
            short_desc="Venue B special",
            description="Venue B special",
            price=Decimal("25.00"),
            is_available=True,
        )
        db.session.add_all([food_a, food_b])
        db.session.flush()

        tbl_a1 = RestaurantTable(
            restaurant_id=rest_a.id,
            table_number="A-01",
            zone="Main",
            capacity=4,
            qr_token="qr-alpha-01",
        )
        tbl_a2 = RestaurantTable(
            restaurant_id=rest_a.id,
            table_number="A-02",
            zone="Patio",
            capacity=4,
            qr_token="qr-alpha-02",
        )
        tbl_b1 = RestaurantTable(
            restaurant_id=rest_b.id,
            table_number="B-01",
            zone="Lounge",
            capacity=4,
            qr_token="qr-beta-01",
        )
        db.session.add_all([tbl_a1, tbl_a2, tbl_b1])
        db.session.flush()

        wc_a = WaiterCall(
            restaurant_id=rest_a.id,
            table_id=tbl_a1.id,
            reason="Alpha water request",
            status="Open",
        )
        wc_b = WaiterCall(
            restaurant_id=rest_b.id,
            table_id=tbl_b1.id,
            reason="Beta bill request",
            status="Open",
        )
        db.session.add_all([wc_a, wc_b])
        db.session.commit()

    yield app

    with app.app_context():
        db.session.remove()
        db.drop_all()


def _csrf(client, path="/menu", environ_base=None) -> str:
    kwargs = {"environ_base": environ_base} if environ_base else {}
    html = client.get(path, **kwargs).get_data(as_text=True)
    match = re.search(r'<meta name="csrf-token" content="([^"]+)"', html)
    assert match, f"Missing CSRF token at {path}"
    return match.group(1)


def _login(client, username, password, environ_base=None):
    tok = _csrf(client, "/admin/login", environ_base=environ_base)
    kwargs = {"environ_base": environ_base} if environ_base else {}
    return client.post(
        "/admin/login",
        data={"csrf_token": tok, "username": username, "password": password},
        follow_redirects=False,
        **kwargs,
    )


def test_sec01_order_privacy_idor_and_token_verification(multi_tenant_app):
    cust_a = multi_tenant_app.test_client()
    cust_b = multi_tenant_app.test_client()
    cust_anon = multi_tenant_app.test_client()

    # Customer A scans A-01 and places Order A
    assert cust_a.get("/table/qr-alpha-01", follow_redirects=True).status_code == 200
    tok_a = _csrf(cust_a, "/menu")
    assert (
        cust_a.post(
            "/api/cart/add",
            headers={"X-CSRFToken": tok_a},
            json={"food_item_id": 1, "quantity": 1},
        ).status_code
        == 200
    )
    res_a = cust_a.post(
        "/api/orders",
        headers={"X-CSRFToken": tok_a},
        json={
            "customer_name": "Alice SecretGuest",
            "customer_phone": "555-9090",
            "notes": "Private allergy info",
        },
    )
    assert res_a.status_code == 201
    ord_a = res_a.get_json()
    assert len(ord_a["tracking_token"]) >= 24

    # Customer B scans A-02 and places Order B
    assert cust_b.get("/table/qr-alpha-02", follow_redirects=True).status_code == 200
    tok_b = _csrf(cust_b, "/menu")
    assert (
        cust_b.post(
            "/api/cart/add",
            headers={"X-CSRFToken": tok_b},
            json={"food_item_id": 1, "quantity": 1},
        ).status_code
        == 200
    )
    res_b = cust_b.post(
        "/api/orders",
        headers={"X-CSRFToken": tok_b},
        json={"customer_name": "Bob TableTwo"},
    )
    assert res_b.status_code == 201
    ord_b = res_b.get_json()

    # Customer B /track-order ONLY shows Order B, never Order A
    track_b = cust_b.get("/track-order")
    assert track_b.status_code == 200
    track_b_html = track_b.get_data(as_text=True)
    assert ord_b["order_code"] in track_b_html
    assert ord_a["order_code"] not in track_b_html
    assert "Alice SecretGuest" not in track_b_html
    assert "555-9090" not in track_b_html

    # Customer B cannot access Order A HTML tracking page or JSON API without token
    idor_page = cust_b.get(f"/track-order?code={ord_a['order_code']}")
    assert idor_page.status_code == 403
    idor_page_html = idor_page.get_data(as_text=True)
    assert "Alice SecretGuest" not in idor_page_html
    assert "Alpha Secret Dish" not in idor_page_html
    assert "22.00" not in idor_page_html

    idor_api = cust_b.get(f"/api/orders/{ord_a['order_code']}")
    assert idor_api.status_code == 403
    assert "Alice SecretGuest" not in idor_api.get_data(as_text=True)

    # Wrong token is rejected with 403
    bad_token_api = cust_anon.get(f"/api/orders/{ord_a['order_code']}?token=tampered-invalid-token")
    assert bad_token_api.status_code == 403

    # Anonymous session cannot submit review on Order A
    anon_tok = _csrf(cust_anon, "/menu")
    forged_review = cust_anon.post(
        "/api/reviews",
        headers={"X-CSRFToken": anon_tok},
        json={"order_code": ord_a["order_code"], "rating": 1, "comment": "Forged review"},
    )
    assert forged_review.status_code == 403
    with multi_tenant_app.app_context():
        assert Review.query.count() == 0

    # Shared tokenized tracking link authorizes view without exposing phone/email
    shared_api = cust_anon.get(
        f"/api/orders/{ord_a['order_code']}?token={ord_a['tracking_token']}"
    )
    assert shared_api.status_code == 200
    shared_payload = shared_api.get_json()
    assert shared_payload["customer_name"] == "Alice SecretGuest"
    assert "customer_phone" not in shared_payload
    assert "555-9090" not in shared_api.get_data(as_text=True)

    # Owning session CAN submit review
    own_review = cust_a.post(
        "/api/reviews",
        headers={"X-CSRFToken": tok_a},
        json={"order_code": ord_a["order_code"], "rating": 5, "comment": "Verified owner review"},
    )
    assert own_review.status_code == 201


def test_sec02_debug_disabled_by_default_and_production_config(monkeypatch):
    run_src = Path(__file__).resolve().parent.parent / "run.py"
    assert "debug=True" not in run_src.read_text(encoding="utf-8")

    monkeypatch.delenv("FLASK_DEBUG", raising=False)
    import config as cfg_module
    assert cfg_module._env_bool("FLASK_DEBUG", default=False) is False
    monkeypatch.setenv("FLASK_DEBUG", "true")
    assert cfg_module._env_bool("FLASK_DEBUG", default=False) is True

    assert Config.DEBUG is False
    assert ProductionConfig.DEBUG is False
    import wsgi
    assert wsgi.application.debug is False


def test_sec03_image_upload_pillow_validation_reencoding_and_limits(multi_tenant_app):
    admin = multi_tenant_app.test_client()
    assert _login(admin, "admin_a", "AlphaAdmin!99").status_code == 302
    tok = _csrf(admin, "/admin/food")

    # 1. Disguised PHP/text script with .png extension rejected cleanly
    disguised = admin.post(
        "/admin/food/create",
        data={
            "csrf_token": tok,
            "name": "Malicious File Dish",
            "category_id": "1",
            "price": "10.00",
            "image": (io.BytesIO(b"<?php system($_GET['x']); ?>"), "shell.png"),
        },
        content_type="multipart/form-data",
        follow_redirects=True,
    )
    assert disguised.status_code == 200
    assert "not a valid image" in disguised.get_data(as_text=True)

    # 2. Corrupted/truncated JPEG rejected
    corrupt = admin.post(
        "/admin/food/create",
        data={
            "csrf_token": tok,
            "name": "Corrupt JPEG Dish",
            "category_id": "1",
            "price": "10.00",
            "image": (io.BytesIO(b"\xff\xd8\xff\xe0truncated-data"), "broken.jpg"),
        },
        content_type="multipart/form-data",
        follow_redirects=True,
    )
    assert "not a valid image" in corrupt.get_data(as_text=True)

    # 3. Real BMP disguised as .jpg rejected by Pillow format signature allowlist
    bmp_buf = io.BytesIO()
    Image.new("RGB", (16, 16), color=(20, 40, 60)).save(bmp_buf, format="BMP")
    bmp_buf.seek(0)
    wrong_sig = admin.post(
        "/admin/food/create",
        data={
            "csrf_token": tok,
            "name": "Wrong Sig Dish",
            "category_id": "1",
            "price": "10.00",
            "image": (bmp_buf, "fake.jpg"),
        },
        content_type="multipart/form-data",
        follow_redirects=True,
    )
    assert "Unsupported or disguised image signature" in wrong_sig.get_data(as_text=True)

    # 4. Enforce max upload byte limit
    tiny_png = io.BytesIO()
    Image.new("RGB", (64, 64), color=(80, 120, 90)).save(tiny_png, format="PNG")
    tiny_png.seek(0)
    oversized_fs = FileStorage(stream=tiny_png, filename="big.png")
    with pytest.raises(ValidationError, match="exceeds maximum size"):
        save_validated_image(
            oversized_fs,
            multi_tenant_app.config["UPLOAD_FOLDER"],
            {"png", "jpg", "jpeg", "webp"},
            max_bytes=50,
        )

    # 5. Valid PNG with embedded text metadata is re-encoded cleanly under safe random name
    meta_buf = io.BytesIO()
    png_info = PngImagePlugin.PngInfo()
    png_info.add_text("Comment", "embedded-metadata-should-be-stripped")
    Image.new("RGB", (32, 32), color=(69, 86, 59)).save(meta_buf, format="PNG", pnginfo=png_info)
    meta_buf.seek(0)

    valid_upload = admin.post(
        "/admin/food/create",
        data={
            "csrf_token": tok,
            "name": "Clean Olive Flatbread",
            "category_id": "1",
            "price": "11.50",
            "image": (meta_buf, "../../etc/passwd.png"),
        },
        content_type="multipart/form-data",
        follow_redirects=True,
    )
    assert valid_upload.status_code == 200
    assert "Dish &#39;Clean Olive Flatbread&#39; added to menu." in valid_upload.get_data(as_text=True)

    with multi_tenant_app.app_context():
        item = FoodItem.query.filter_by(name="Clean Olive Flatbread").first()
        assert item is not None
        assert "etc" not in item.image_path and "passwd" not in item.image_path
        saved_path = Path(multi_tenant_app.config["UPLOAD_FOLDER"]) / Path(item.image_path).name
        assert saved_path.exists()
        with Image.open(saved_path) as check_im:
            assert check_im.format == "PNG"
            assert "Comment" not in check_im.info


def test_sec04_multi_restaurant_data_isolation(multi_tenant_app):
    cust_a = multi_tenant_app.test_client()
    cust_b = multi_tenant_app.test_client()

    # Customer A places order at Venue A; Customer B scans Venue B
    cust_a.get("/table/qr-alpha-01", follow_redirects=True)
    tok_ca = _csrf(cust_a, "/menu")
    cust_a.post("/api/cart/add", headers={"X-CSRFToken": tok_ca}, json={"food_item_id": 1, "quantity": 1})
    ord_a = cust_a.post(
        "/api/orders", headers={"X-CSRFToken": tok_ca}, json={"customer_name": "Alpha Only Guest"}
    ).get_json()

    cust_b.get("/table/qr-beta-01", follow_redirects=True)
    tok_cb = _csrf(cust_b, "/menu")
    # Customer at Venue B cannot add Venue A food_item_id=1 to cart
    cross_add = cust_b.post("/api/cart/add", headers={"X-CSRFToken": tok_cb}, json={"food_item_id": 1, "quantity": 1})
    assert cross_add.status_code == 400

    # Admin B (Venue B) cannot see Venue A data or mutate Venue A resources
    admin_b = multi_tenant_app.test_client()
    assert _login(admin_b, "admin_b", "BetaAdmin!99").status_code == 302
    tok_b = _csrf(admin_b, "/admin/dashboard")

    dash_b_html = admin_b.get("/admin/dashboard").get_data(as_text=True)
    assert "Beta Kitchen" in dash_b_html
    assert ord_a["order_code"] not in dash_b_html
    assert "Alpha Only Guest" not in dash_b_html

    food_b_html = admin_b.get("/admin/food").get_data(as_text=True)
    assert "Beta Signature Dish" in food_b_html
    assert "Alpha Secret Dish" not in food_b_html

    # JSON admin mutations targeting Venue A IDs must return 404 and leave DB intact
    assert (
        admin_b.put(
            "/api/food/1",
            headers={"X-CSRFToken": tok_b},
            json={"name": "Hijacked Dish", "price": "1.00"},
        ).status_code
        == 404
    )
    assert admin_b.delete("/api/food/1", headers={"X-CSRFToken": tok_b}).status_code == 404
    assert admin_b.get("/api/tables/1").status_code == 404
    assert admin_b.delete("/api/tables/1", headers={"X-CSRFToken": tok_b}).status_code == 404
    assert (
        admin_b.post(
            f"/admin/orders/{ord_a['order_code']}/settle-payment",
            data={"csrf_token": tok_b, "payment_method": "counter_cash"},
        ).status_code
        == 404
    )

    # Kitchen B (Venue B) cannot see Venue A orders/alerts or mutate Venue A order status/waiter calls
    kit_b = multi_tenant_app.test_client()
    assert _login(kit_b, "kitchen_b", "BetaChef!99").status_code == 302
    tok_kb = _csrf(kit_b, "/kitchen")

    kds_feed_b = kit_b.get("/api/kitchen/orders").get_json()
    assert all(o["order_code"] != ord_a["order_code"] for o in kds_feed_b["orders"])
    assert all("Alpha" not in w["reason"] for w in kds_feed_b["waiter_calls"])

    assert (
        kit_b.post(
            f"/api/orders/{ord_a['order_code']}/status",
            headers={"X-CSRFToken": tok_kb},
            json={"status": "Preparing"},
        ).status_code
        == 404
    )
    assert kit_b.post("/api/waiter-calls/1/resolve", headers={"X-CSRFToken": tok_kb}).status_code == 404

    with multi_tenant_app.app_context():
        assert db.session.get(FoodItem, 1).name == "Alpha Secret Dish"
        assert Order.query.filter_by(order_code=ord_a["order_code"]).first().status == "Pending"
        assert db.session.get(WaiterCall, 1).status == "Open"


def test_sec05_login_rate_limiting_and_no_username_enumeration(multi_tenant_app):
    client = multi_tenant_app.test_client()
    env_attacker = {"REMOTE_ADDR": "203.0.113.10"}

    # Wrong password on existing, inactive, and nonexistent usernames produce identical message (no enumeration)
    tok = _csrf(client, "/admin/login", environ_base=env_attacker)
    r_nonexistent = client.post(
        "/admin/login",
        data={"csrf_token": tok, "username": "no_such_user", "password": "wrong"},
        environ_base=env_attacker,
    )
    tok = _csrf(client, "/admin/login", environ_base=env_attacker)
    r_disabled = client.post(
        "/admin/login",
        data={"csrf_token": tok, "username": "disabled_user", "password": "DisabledPass!99"},
        environ_base=env_attacker,
    )
    msg_1 = r_nonexistent.get_data(as_text=True)
    msg_2 = r_disabled.get_data(as_text=True)
    assert "Invalid username/email or password." in msg_1
    assert "Invalid username/email or password." in msg_2
    assert r_nonexistent.status_code == r_disabled.status_code == 200

    # 3 failed attempts on admin_a triggers cooldown + HTTP 429
    for attempt in range(2):
        tok = _csrf(client, "/admin/login", environ_base=env_attacker)
        fail = client.post(
            "/admin/login",
            data={"csrf_token": tok, "username": "admin_a", "password": f"Wrong#{attempt}"},
            environ_base=env_attacker,
        )
        assert fail.status_code == 200

    tok = _csrf(client, "/admin/login", environ_base=env_attacker)
    locked = client.post(
        "/admin/login",
        data={"csrf_token": tok, "username": "admin_a", "password": "Wrong#3"},
        environ_base=env_attacker,
    )
    assert locked.status_code == 429
    assert "Retry-After" in locked.headers
    assert "Too many failed sign-in attempts" in locked.get_data(as_text=True)

    # Correct password is ALSO blocked during active cooldown from same IP
    tok = _csrf(client, "/admin/login", environ_base=env_attacker)
    blocked_correct = client.post(
        "/admin/login",
        data={"csrf_token": tok, "username": "admin_a", "password": "AlphaAdmin!99"},
        environ_base=env_attacker,
    )
    assert blocked_correct.status_code == 429

    # Different IP is unaffected and can log in normally
    env_clean_ip = {"REMOTE_ADDR": "198.51.100.20"}
    ok = _login(client, "admin_a", "AlphaAdmin!99", environ_base=env_clean_ip)
    assert ok.status_code == 302
    assert "/admin/dashboard" in ok.headers["Location"]

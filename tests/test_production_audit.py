from decimal import Decimal
import hashlib
import hmac
import json
from pathlib import Path
import re
from PIL import Image
import pytest

from config import ProductionConfig, TestingConfig
from app import create_app
from app.extensions import db, socketio
from app.models import (
    Admin,
    FoodCategory,
    FoodItem,
    Order,
    Payment,
    Restaurant,
    RestaurantPaymentSetting,
    RestaurantTable,
    StaffLoginHistory,
    WaiterCall,
)
from app.utils.qr_helper import build_table_qr_url, generate_table_qr, get_public_base_url, is_private_or_loopback_url
from app.utils.upi_payment import encrypt_gateway_secret


def _csrf(client, path="/menu") -> str:
    html = client.get(path).get_data(as_text=True)
    m = re.search(r'<meta name="csrf-token" content="([^"]+)"', html)
    assert m, f"Missing CSRF meta token on {path}"
    return m.group(1)


def _portal_login(client, login_path: str, username: str, password: str):
    tok = _csrf(client, login_path)
    res = client.post(
        login_path,
        data={"csrf_token": tok, "username": username, "password": password},
        follow_redirects=False,
    )
    assert res.status_code == 302, f"Login failed at {login_path}: {res.status_code}"


@pytest.fixture()
def multi_rest_app(tmp_path):
    class AuditTestConfig(TestingConfig):
        QR_FOLDER = str(tmp_path / "qrcodes")
        UPLOAD_FOLDER = str(tmp_path / "uploads")
        DEFAULT_CURRENCY_SYMBOL = "₹"

    app = create_app(AuditTestConfig)
    with app.app_context():
        db.create_all()
        r1 = Restaurant(
            name="Saffron Palace",
            tagline="Royal Indian Bistro",
            currency_symbol="₹",
            tax_rate=Decimal("0.0500"),
            service_charge_rate=Decimal("0.0500"),
            timezone="Asia/Kolkata",
        )
        r2 = Restaurant(
            name="Lotus Harbor",
            tagline="Coastal Kitchen",
            currency_symbol="₹",
            tax_rate=Decimal("0.0500"),
            service_charge_rate=Decimal("0.0000"),
            timezone="Asia/Kolkata",
        )
        db.session.add_all([r1, r2])
        db.session.flush()

        ps1 = RestaurantPaymentSetting(
            restaurant_id=r1.id,
            upi_enabled=True,
            upi_vpa="saffron@okaxis",
            account_display_name="Saffron Palace",
            gateway_provider="razorpay",
            gateway_mode="test",
            encrypted_key_id=encrypt_gateway_secret("rzp_test_r1"),
            encrypted_key_secret=encrypt_gateway_secret("sec_r1_123"),
            encrypted_webhook_secret=encrypt_gateway_secret("whsec_r1_123"),
        )

        ps2 = RestaurantPaymentSetting(
            restaurant_id=r2.id,
            upi_enabled=True,
            upi_vpa="lotus@ybl",
            account_display_name="Lotus Harbor",
            gateway_provider="razorpay",
            gateway_mode="test",
            encrypted_key_id=encrypt_gateway_secret("rzp_test_r2"),
            encrypted_key_secret=encrypt_gateway_secret("sec_r2_999"),
            encrypted_webhook_secret=encrypt_gateway_secret("whsec_r2_999"),
        )
        db.session.add_all([ps1, ps2])

        for rid, prefix in ((r1.id, "r1"), (r2.id, "r2")):
            mgr = Admin(restaurant_id=rid, username=f"{prefix}_mgr", email=f"{prefix}_mgr@test.local", full_name=f"{prefix} Manager", role="manager")
            mgr.set_password("MgrPass!123")
            chef = Admin(restaurant_id=rid, username=f"{prefix}_chef", email=f"{prefix}_chef@test.local", full_name=f"{prefix} Chef", role="kitchen")
            chef.set_password("ChefPass!123")
            waiter = Admin(restaurant_id=rid, username=f"{prefix}_waiter", email=f"{prefix}_waiter@test.local", full_name=f"{prefix} Waiter", role="waiter")
            waiter.set_password("WaiterPass!123")
            db.session.add_all([mgr, chef, waiter])

        cat1 = FoodCategory(restaurant_id=r1.id, name="Starters", slug="starters")
        cat2 = FoodCategory(restaurant_id=r2.id, name="Seafood", slug="seafood")
        db.session.add_all([cat1, cat2])
        db.session.flush()

        d1 = FoodItem(
            restaurant_id=r1.id,
            category_id=cat1.id,
            name="Paneer Tikka",
            price=Decimal("200.00"),
            is_veg=True,
            is_available=True,
            addons_json=json.dumps([{"id": "extra-dip", "name": "Mint Dip", "price": 20.0}]),
        )
        d1_out = FoodItem(
            restaurant_id=r1.id,
            category_id=cat1.id,
            name="Sold Out Dal",
            price=Decimal("150.00"),
            is_veg=True,
            is_available=False,
        )
        d2 = FoodItem(
            restaurant_id=r2.id,
            category_id=cat2.id,
            name="Grilled Pomfret",
            price=Decimal("450.00"),
            is_veg=False,
            is_available=True,
        )
        db.session.add_all([d1, d1_out, d2])

        t1 = RestaurantTable(restaurant_id=r1.id, table_number="T-01", capacity=4, zone="Main", qr_token="tok-r1-t1", is_active=True)
        t2 = RestaurantTable(restaurant_id=r1.id, table_number="T-02", capacity=4, zone="Patio", qr_token="tok-r1-t2", is_active=True)
        t_inactive = RestaurantTable(restaurant_id=r1.id, table_number="T-99", capacity=2, zone="Closed", qr_token="tok-r1-off", is_active=False)
        r2_t1 = RestaurantTable(restaurant_id=r2.id, table_number="T-01", capacity=6, zone="Deck", qr_token="tok-r2-t1", is_active=True)
        db.session.add_all([t1, t2, t_inactive, r2_t1])
        db.session.commit()

    yield app

    with app.app_context():
        db.session.remove()
        db.drop_all()


def test_production_qr_https_and_private_ip_guards(tmp_path):
    assert ProductionConfig.DEBUG is False
    assert ProductionConfig.REQUIRE_HTTPS_QR is True
    assert ProductionConfig.ALLOW_LAN_QR_FALLBACK is False

    assert is_private_or_loopback_url("http://127.0.0.1:5000/table/abc")
    assert is_private_or_loopback_url("http://192.168.1.15:5000/table/abc")
    assert is_private_or_loopback_url("http://10.0.0.4:5000/table/abc")
    assert is_private_or_loopback_url("http://172.16.0.9:5000/table/abc")
    assert not is_private_or_loopback_url("https://dineflow.example.com/table/abc")

    # Production rejects HTTP, loopback, and RFC1918 LAN IPs
    for bad in ("http://dineflow.example.com", "https://192.168.1.50", "https://10.0.0.8", "https://127.0.0.1"):
        with pytest.raises(ValueError):
            get_public_base_url(configured_base_url=bad, require_https=True, allow_lan_fallback=False)

    # Without BASE_URL or public request host, production refuses private LAN auto-detect
    with pytest.raises(RuntimeError):
        get_public_base_url(configured_base_url="", request_host_url="http://127.0.0.1:5000/", require_https=True, allow_lan_fallback=False)

    # Reverse-proxied public domain resolves cleanly to HTTPS
    url = build_table_qr_url(
        "tbl-prod-1",
        configured_base_url="",
        request_host_url="http://order.saffron.in/",
        require_https=True,
        allow_lan_fallback=False,
    )
    assert url == "https://order.saffron.in/table/tbl-prod-1"

    with pytest.raises(ValueError):
        generate_table_qr("http://192.168.1.5/table/abc", "abc", str(tmp_path), require_https=True, allow_private_lan=False)
    rel = generate_table_qr(url, "tbl-prod-1", str(tmp_path), require_https=True, allow_private_lan=False)
    assert Path(tmp_path / Path(rel).name).is_file()


def test_proxy_fix_security_headers_and_health_check(multi_rest_app):
    client = multi_rest_app.test_client()
    health = client.get("/health")
    assert health.status_code == 200
    assert health.get_json() == {"status": "ok", "db": "up"}

    # Simulate Nginx HTTPS termination forwarding headers
    res = client.get(
        "/menu",
        headers={"X-Forwarded-Proto": "https", "X-Forwarded-Host": "menu.dineflow.in", "X-Forwarded-For": "203.0.113.10"},
    )
    assert res.status_code == 200
    assert res.headers.get("X-Content-Type-Options") == "nosniff"
    assert res.headers.get("X-Frame-Options") == "SAMEORIGIN"
    assert res.headers.get("Referrer-Policy") == "strict-origin-when-cross-origin"
    assert "max-age=31536000" in (res.headers.get("Strict-Transport-Security") or "")


def test_qr_scan_trailing_slash_cache_inactive_regenerated_and_table_lock(multi_rest_app):
    c1 = multi_rest_app.test_client()

    # Invalid QR token returns branded 404
    bad = c1.get("/table/not-valid-999")
    assert bad.status_code == 404
    assert "Invalid or Regenerated Table QR" in bad.get_data(as_text=True)

    # Inactive table returns 410 Table Currently Unavailable
    off = c1.get("/table/tok-r1-off")
    assert off.status_code == 410
    assert "Table Currently Unavailable" in off.get_data(as_text=True)

    # Trailing slash /table/<token>/ works with no-store Cache-Control
    ok = c1.get("/table/tok-r1-t1/", follow_redirects=False)
    assert ok.status_code == 302
    assert "no-store" in (ok.headers.get("Cache-Control") or "")

    # Follow into menu -> T-01 active
    menu_res = c1.get(ok.headers["Location"])
    assert menu_res.status_code == 200
    assert "Table <span data-active-table>T-01</span>" in menu_res.get_data(as_text=True)

    # Tampering ?table=T-02 after QR scan is blocked with 403
    hijack = c1.get("/menu?table=T-02")
    assert hijack.status_code == 403

    # Same table ?table=T-01 still works
    assert c1.get("/menu?table=T-01").status_code == 200

    # Manager regenerates QR for T-01 -> old token fails, old session gets 410, new QR works
    mgr = multi_rest_app.test_client()
    _portal_login(mgr, "/manager/login", "r1_mgr", "MgrPass!123")
    csrf_mgr = _csrf(mgr, "/manager/tables")
    with multi_rest_app.app_context():
        t1 = RestaurantTable.query.filter_by(qr_token="tok-r1-t1").first()
        t1_id = t1.id
    regen = mgr.post(f"/manager/tables/{t1_id}/regenerate-qr", data={"csrf_token": csrf_mgr}, follow_redirects=False)
    assert regen.status_code == 302

    with multi_rest_app.app_context():
        new_tok = db.session.get(RestaurantTable, t1_id).qr_token
    assert new_tok != "tok-r1-t1"
    assert c1.get("/table/tok-r1-t1").status_code == 404
    assert c1.get("/menu").status_code == 410

    c_new = multi_rest_app.test_client()
    assert c_new.get(f"/table/{new_tok}", follow_redirects=True).status_code == 200


def test_realtime_multi_restaurant_ordering_upi_webhook_and_security(multi_rest_app):
    # Customers for Table 1 (R1), Table 2 (R1), and Table 1 (R2)
    c_r1_t1 = multi_rest_app.test_client()
    c_r1_t2 = multi_rest_app.test_client()
    c_r2_t1 = multi_rest_app.test_client()
    c_r1_t1.get("/table/tok-r1-t1", follow_redirects=True)
    c_r1_t2.get("/table/tok-r1-t2", follow_redirects=True)
    c_r2_t1.get("/table/tok-r2-t1", follow_redirects=True)

    # Staff clients for R1 + R2
    mgr_r1 = multi_rest_app.test_client()
    chef_r1 = multi_rest_app.test_client()
    waiter_r1 = multi_rest_app.test_client()
    chef_r2 = multi_rest_app.test_client()
    _portal_login(mgr_r1, "/manager/login", "r1_mgr", "MgrPass!123")
    _portal_login(chef_r1, "/kitchen/login", "r1_chef", "ChefPass!123")
    _portal_login(waiter_r1, "/waiter/login", "r1_waiter", "WaiterPass!123")
    _portal_login(chef_r2, "/kitchen/login", "r2_chef", "ChefPass!123")

    # Connect live Socket.IO test clients
    sio_kds_r1 = socketio.test_client(multi_rest_app, namespace="/kitchen", flask_test_client=chef_r1)
    assert sio_kds_r1.is_connected(namespace="/kitchen")
    sio_kds_r1.emit("join_kitchen_display", namespace="/kitchen")
    sio_kds_r1.get_received(namespace="/kitchen")

    sio_waiter_r1 = socketio.test_client(multi_rest_app, flask_test_client=waiter_r1)
    assert sio_waiter_r1.is_connected()
    sio_waiter_r1.emit("join_waiter_desk")
    sio_waiter_r1.get_received()

    # Cross-restaurant food & out-of-stock rejection
    csrf_1 = _csrf(c_r1_t1, "/menu")
    assert c_r1_t1.post("/api/cart/add", headers={"X-CSRFToken": csrf_1}, json={"food_item_id": 2, "quantity": 1}).status_code == 400
    assert c_r1_t1.post("/api/cart/add", headers={"X-CSRFToken": csrf_1}, json={"food_item_id": 3, "quantity": 1}).status_code == 400

    # Valid add + checkout with idempotency_key
    add_res = c_r1_t1.post(
        "/api/cart/add",
        headers={"X-CSRFToken": csrf_1},
        json={"food_item_id": 1, "quantity": 2, "addon_ids": ["extra-dip"]},
    )
    assert add_res.status_code == 200
    assert add_res.get_json()["subtotal"] == 440.00  # 2 * (200 + 20)

    ord_res = c_r1_t1.post(
        "/api/orders",
        headers={"X-CSRFToken": csrf_1},
        json={"customer_name": "Aarav", "payment_method": "upi", "idempotency_key": "idem-audit-1"},
    )
    assert ord_res.status_code == 201
    ord1 = ord_res.get_json()
    assert ord1["total_amount"] == 484.00  # 440 + 22 + 22

    # Duplicate checkout with same idempotency_key returns existing order cleanly
    dup_res = c_r1_t1.post(
        "/api/orders",
        headers={"X-CSRFToken": csrf_1},
        json={"customer_name": "Aarav", "payment_method": "upi", "idempotency_key": "idem-audit-1"},
    )
    assert dup_res.status_code == 201
    assert dup_res.get_json()["order_code"] == ord1["order_code"]

    # Kitchen R1 received real-time socket event + KDS feed includes created_at_iso & IST placed_at
    kds_events = sio_kds_r1.get_received(namespace="/kitchen")
    assert any(ev["name"] == "new_kitchen_order" and ev["args"][0]["order_code"] == ord1["order_code"] for ev in kds_events)
    r1_feed = chef_r1.get("/api/kitchen/orders").get_json()
    assert any(o["order_code"] == ord1["order_code"] and o["created_at_iso"].endswith("Z") for o in r1_feed["orders"])
    # R2 Kitchen cannot see R1's order
    r2_feed = chef_r2.get("/api/kitchen/orders").get_json()
    assert all(o["order_code"] != ord1["order_code"] for o in r2_feed["orders"])

    # Waiter call broadcasts live & reconnect snapshot includes it
    wc = c_r1_t1.post("/api/waiter-call", headers={"X-CSRFToken": csrf_1}, json={"reason": "Water refill"})
    assert wc.status_code == 201
    w_events = sio_waiter_r1.get_received()
    assert any(ev["name"] == "new_waiter_request" and ev["args"][0]["table_number"] == "T-01" for ev in w_events)
    assert any(c["table_number"] == "T-01" for c in waiter_r1.get("/waiter/api/feed").get_json()["waiter_calls"])

    # Cross-table customer (T-02) cannot view T-01 order without token
    assert c_r1_t2.get(f"/api/orders/{ord1['order_code']}").status_code == 403

    # Kitchen -> Preparing -> Ready
    kds_csrf = _csrf(chef_r1, "/kitchen")
    assert chef_r1.post(f"/api/orders/{ord1['order_code']}/status", headers={"X-CSRFToken": kds_csrf}, json={"status": "Preparing"}).status_code == 200
    assert chef_r1.post(f"/api/orders/{ord1['order_code']}/status", headers={"X-CSRFToken": kds_csrf}, json={"status": "Ready"}).status_code == 200

    # UPI initiate (falls back to direct UPI cleanly when remote Razorpay unreachable or in direct mode, or use webhook test)
    # Force direct gateway order ID in DB to verify Razorpay signed webhook security + R1 vs R2 isolation
    with multi_rest_app.app_context():
        p_row = Payment.query.join(Order).filter(Order.order_code == ord1["order_code"]).first()
        p_row.gateway_provider = "razorpay"
        p_row.gateway_order_id = "order_r1_audit_1"
        p_row.upi_txn_ref = "TXN-AUDIT-1"
        db.session.commit()

    wh_body = json.dumps(
        {
            "event": "payment.captured",
            "payload": {
                "payment": {
                    "entity": {
                        "id": "pay_r1_audit_1",
                        "order_id": "order_r1_audit_1",
                        "amount": 48400,
                        "currency": "INR",
                        "notes": {"order_code": ord1["order_code"], "restaurant_id": "1"},
                    }
                }
            },
        }
    ).encode()

    # R2 webhook secret fails with 401
    bad_sig = hmac.new(b"whsec_r2_999", wh_body, hashlib.sha256).hexdigest()
    assert c_r1_t1.post("/api/payments/razorpay/webhook", data=wh_body, content_type="application/json", headers={"X-Razorpay-Signature": bad_sig}).status_code == 401

    # Valid R1 webhook settles payment once; replay is idempotent duplicate=True
    good_sig = hmac.new(b"whsec_r1_123", wh_body, hashlib.sha256).hexdigest()
    w1 = c_r1_t1.post("/api/payments/razorpay/webhook", data=wh_body, content_type="application/json", headers={"X-Razorpay-Signature": good_sig, "X-Razorpay-Event-Id": "evt_audit_1"})
    assert w1.status_code == 200 and w1.get_json()["status"] == "Paid" and w1.get_json()["duplicate"] is False
    w2 = c_r1_t1.post("/api/payments/razorpay/webhook", data=wh_body, content_type="application/json", headers={"X-Razorpay-Signature": good_sig, "X-Razorpay-Event-Id": "evt_audit_1"})
    assert w2.status_code == 200 and w2.get_json()["duplicate"] is True

    # Unauthorized API access checks
    assert waiter_r1.get("/manager/staff").status_code == 403
    assert chef_r1.get("/waiter").status_code == 403
    assert c_r1_t1.get("/api/kitchen/orders").status_code == 401
    assert c_r1_t1.get("/manager/api/daily-stats").status_code == 401

    # Duplicate table via /manager/api/tables returns clean 400 (not 500)
    mgr_tok = _csrf(mgr_r1, "/manager/tables")
    dup_tbl = mgr_r1.post("/manager/api/tables", headers={"X-CSRFToken": mgr_tok}, json={"table_number": "T-01", "capacity": 4, "zone": "Main"})
    assert dup_tbl.status_code == 400

    # R2 failed login does not pollute R1 system_health failed_logins_24h
    with multi_rest_app.app_context():
        r2_id = Restaurant.query.filter_by(name="Lotus Harbor").first().id
        db.session.add(StaffLoginHistory(restaurant_id=r2_id, username_attempted="r2_chef", success=False, failure_reason="bad_pw"))
        db.session.commit()
    sys_html = mgr_r1.get("/manager/system-health").get_data(as_text=True)
    assert "Failed logins (24h):" in sys_html
    # Verify failed_logins_24h is 0 for R1 even though R2 had a failure
    m = re.search(r"Failed logins \(24h\):.*?<strong[^>]*>(\d+)</strong>", sys_html, re.S)
    assert m and m.group(1) == "0"


def test_mobile_touch_stacking_and_modal_placement_regression(multi_rest_app):
    """Ensure QR welcome & UPI modals sit outside <main.df-page-enter>, CSS never traps fixed modals, and toast wrapper uses pointer-events:none."""
    c = multi_rest_app.test_client()
    menu_html = c.get("/table/tok-r1-t1", follow_redirects=True).get_data(as_text=True)
    # Welcome modal must be rendered AFTER </main> so no page-enter stacking context traps it under .modal-backdrop
    assert "</main>" in menu_html
    main_close_idx = menu_html.index("</main>")
    welcome_modal_idx = menu_html.index('id="qrLanguageWelcomeModal"')
    assert welcome_modal_idx > main_close_idx
    assert 'id="dfToastContainer"' in menu_html and "pointer-events: none" in menu_html

    css_text = (Path(__file__).resolve().parent.parent / "app" / "static" / "css" / "style.css").read_text(encoding="utf-8")
    fade_block = re.search(r"@keyframes dfFadeSlideUp\s*\{(.*?)\}\s*\n\s*@keyframes", css_text, re.S)
    assert fade_block and "transform:" not in fade_block.group(1)
    assert "touch-action: manipulation" in css_text

from datetime import datetime, timedelta, timezone
from decimal import Decimal
import hashlib
import hmac
import json
import re
from urllib.parse import parse_qs, urlparse

import pytest

from config import TestingConfig
from app import create_app
from app.extensions import db, socketio
from app.models import (
    Admin,
    AuditLog,
    FoodCategory,
    FoodItem,
    Order,
    Payment,
    PaymentStatusHistory,
    PaymentTransactionEvent,
    Restaurant,
    RestaurantPaymentSetting,
    RestaurantTable,
)


def _rzp_sig(order_id: str, payment_id: str, secret: str) -> str:
    return hmac.new(secret.encode("utf-8"), f"{order_id}|{payment_id}".encode("utf-8"), hashlib.sha256).hexdigest()


def _wh_sig(raw_bytes: bytes, secret: str) -> str:
    return hmac.new(secret.encode("utf-8"), raw_bytes, hashlib.sha256).hexdigest()


@pytest.fixture()
def dyn_upi_app(tmp_path):
    class DynUpiConfig(TestingConfig):
        QR_FOLDER = str(tmp_path / "qrcodes")
        UPLOAD_FOLDER = str(tmp_path / "uploads")
        SQLALCHEMY_DATABASE_URI = f"sqlite:///{(tmp_path / 'dyn_upi.db').as_posix()}"
        WTF_CSRF_ENABLED = False
        RAZORPAY_KEY_ID = ""
        RAZORPAY_KEY_SECRET = ""
        RAZORPAY_WEBHOOK_SECRET = ""

    app = create_app(DynUpiConfig)
    with app.app_context():
        db.create_all()

        r1 = Restaurant(name="Spice Villa", currency_symbol="₹", upi_vpa="oldspice@upi", upi_merchant_name="Spice Villa", upi_enabled=True)
        r2 = Restaurant(name="Coastal Ember", currency_symbol="₹", upi_vpa="coastal@okhdfcbank", upi_merchant_name="Coastal Ember", upi_enabled=True)
        db.session.add_all([r1, r2])
        db.session.flush()

        m1 = Admin(restaurant_id=r1.id, username="mgr_r1", email="m1@test.local", full_name="Manager One", role="manager", is_active=True)
        m1.set_password("MgrOne!99")
        w1 = Admin(restaurant_id=r1.id, username="wtr_r1", email="w1@test.local", full_name="Waiter One", role="waiter", is_active=True)
        w1.set_password("WaiterOne!99")
        m2 = Admin(restaurant_id=r2.id, username="mgr_r2", email="m2@test.local", full_name="Manager Two", role="manager", is_active=True)
        m2.set_password("MgrTwo!99")
        db.session.add_all([m1, w1, m2])

        t1 = RestaurantTable(restaurant_id=r1.id, table_number="T-01", qr_token="qr_r1_01", is_active=True)
        t2 = RestaurantTable(restaurant_id=r2.id, table_number="T-01", qr_token="qr_r2_01", is_active=True)
        c1 = FoodCategory(restaurant_id=r1.id, name="Starters", slug="starters-1", display_order=1)
        c2 = FoodCategory(restaurant_id=r2.id, name="Seafood", slug="seafood-2", display_order=1)
        db.session.add_all([t1, t2, c1, c2])
        db.session.flush()

        f1 = FoodItem(restaurant_id=r1.id, category_id=c1.id, name="Masala Papad", description="Crispy", price=Decimal("100.00"), is_available=True)
        f2 = FoodItem(restaurant_id=r2.id, category_id=c2.id, name="Grilled Paneer", description="Herb", price=Decimal("200.00"), is_available=True)
        db.session.add_all([f1, f2])
        db.session.commit()

    yield app

    with app.app_context():
        db.session.remove()
        db.engine.dispose()


def _place_order(client, qr_token: str, food_id: int, idem: str):
    assert client.get(f"/?qr={qr_token}").status_code == 200
    assert client.post("/api/cart/add", json={"food_item_id": food_id, "quantity": 1}).status_code == 200
    res = client.post(
        "/api/orders",
        json={"customer_name": "Guest Test", "payment_method": "upi", "idempotency_key": idem},
    )
    assert res.status_code == 201
    return res.get_json()


def test_manager_payment_settings_encryption_two_step_vpa_and_multi_restaurant_isolation(dyn_upi_app):
    mgr1 = dyn_upi_app.test_client()
    mgr2 = dyn_upi_app.test_client()
    waiter1 = dyn_upi_app.test_client()
    cust1 = dyn_upi_app.test_client()
    cust2 = dyn_upi_app.test_client()

    # Waiter cannot access Payment Settings
    assert waiter1.post("/waiter/login", data={"username": "wtr_r1", "password": "WaiterOne!99"}).status_code == 302
    assert waiter1.get("/manager/settings/payment").status_code == 403

    # Manager 1 logs in and configures Razorpay test mode + new UPI VPA
    assert mgr1.post("/manager/login", data={"username": "mgr_r1", "password": "MgrOne!99"}).status_code == 302
    ps_res = mgr1.post(
        "/manager/settings/payment",
        data={
            "upi_enabled": "true",
            "upi_vpa": "verifiedspice@okicici",
            "account_display_name": "Spice Villa Verified",
            "gateway_provider": "razorpay",
            "gateway_mode": "test",
            "gateway_key_id": "rzp_test_R1Key999",
            "gateway_key_secret": "rzp_secret_R1_do_not_leak",
            "gateway_webhook_secret": "whsec_R1_unique_secret",
        },
        follow_redirects=True,
    )
    html = ps_res.get_data(as_text=True)
    assert ps_res.status_code == 200
    # Secrets MUST NEVER appear in HTML responses
    assert "rzp_secret_R1_do_not_leak" not in html
    assert "whsec_R1_unique_secret" not in html
    assert "rzp_****y999" in html

    # Extract confirmation code generated for 2-step VPA activation
    m = re.search(r"Confirmation code \(valid 15m\):\s*([A-F0-9]{6})", html)
    assert m is not None
    verify_code = m.group(1)

    # Prior to verification, active VPA remains 'oldspice@upi' (safe switch protection!)
    with dyn_upi_app.app_context():
        rps1 = RestaurantPaymentSetting.query.filter_by(restaurant_id=1).first()
        assert rps1.upi_vpa == "oldspice@upi"
        assert rps1.pending_upi_vpa == "verifiedspice@okicici"
        assert rps1.encrypted_key_secret != "rzp_secret_R1_do_not_leak"
        assert rps1.encrypted_webhook_secret != "whsec_R1_unique_secret"

    # Wrong manager password fails VPA verification
    bad_v = mgr1.post(
        "/manager/settings/payment/verify-vpa",
        data={"verification_code": verify_code, "manager_password": "WrongPassword!"},
        follow_redirects=True,
    )
    assert "Invalid verification code or manager password" in bad_v.get_data(as_text=True)

    # Correct code + manager password activates new UPI VPA + writes audit log
    good_v = mgr1.post(
        "/manager/settings/payment/verify-vpa",
        data={"verification_code": verify_code, "manager_password": "MgrOne!99"},
        follow_redirects=True,
    )
    assert "Verified and activated new UPI ID: verifiedspice@okicici" in good_v.get_data(as_text=True)

    with dyn_upi_app.app_context():
        r1 = db.session.get(Restaurant, 1)
        assert r1.upi_vpa == "verifiedspice@okicici"
        audit_actions = {a.action for a in AuditLog.query.filter_by(restaurant_id=1).all()}
        assert {"PAYMENT_SETTINGS_UPDATED", "UPI_VPA_CHANGE_REQUESTED", "UPI_VPA_ACTIVATED"}.issubset(audit_actions)
        # Ensure plaintext secrets never leaked into audit details
        for a in AuditLog.query.filter_by(restaurant_id=1).all():
            assert "rzp_secret_R1_do_not_leak" not in a.details_json
            assert "whsec_R1_unique_secret" not in a.details_json

    # Manager 2 configures DIFFERENT restaurant (Coastal Ember) settings -> isolated!
    assert mgr2.post("/manager/login", data={"username": "mgr_r2", "password": "MgrTwo!99"}).status_code == 302
    mgr2.post(
        "/manager/settings/payment",
        data={
            "upi_enabled": "true",
            "upi_vpa": "coastal@okhdfcbank",
            "account_display_name": "Coastal Direct",
            "gateway_provider": "direct_upi",
            "gateway_mode": "test",
        },
        follow_redirects=True,
    )

    # Customer at Restaurant 2 uses Coastal Ember's VPA (never Spice Villa's!)
    ord2 = _place_order(cust2, "qr_r2_01", 2, "cust2-idem-1")
    init2 = cust2.post("/api/payments/upi/initiate", json={"order_code": ord2["order_code"], "token": ord2["tracking_token"], "upi_app": "phonepe"}).get_json()
    assert init2["mode"] == "direct_upi"
    assert init2["vpa"] == "coastal@okhdfcbank"
    assert parse_qs(urlparse(init2["upi_links"]["phonepe"]).query)["pa"] == ["coastal@okhdfcbank"]

    # Cross-restaurant isolation: Manager 1 cannot inspect Restaurant 2's payment details
    assert mgr1.get(f"/manager/api/payments/{ord2['order_code']}/details").status_code == 404
    assert ord2["order_code"] not in mgr1.get("/manager/payments").get_data(as_text=True)

    # Customer at Restaurant 1 pays with Restaurant 1's newly verified VPA ('verifiedspice@okicici')
    ord1 = _place_order(cust1, "qr_r1_01", 1, "cust1-after-verify")
    # Set provider direct_upi briefly or inspect direct upi link returned alongside encrypted keys
    mgr1.post(
        "/manager/settings/payment",
        data={
            "upi_enabled": "true",
            "upi_vpa": "verifiedspice@okicici",
            "account_display_name": "Spice Villa Verified",
            "gateway_provider": "direct_upi",
            "gateway_mode": "test",
        },
        follow_redirects=True,
    )
    init1 = cust1.post("/api/payments/upi/initiate", json={"order_code": ord1["order_code"], "token": ord1["tracking_token"], "upi_app": "gpay"}).get_json()
    assert init1["vpa"] == "verifiedspice@okicici"
    assert parse_qs(urlparse(init1["upi_links"]["gpay"]).query)["pa"] == ["verifiedspice@okicici"]
    assert "rzp_secret_R1_do_not_leak" not in json.dumps(init1)


def test_dynamic_upi_lifecycle_refresh_expiry_app_selection_and_live_dashboard(dyn_upi_app, monkeypatch):
    mgr1 = dyn_upi_app.test_client()
    cust1 = dyn_upi_app.test_client()

    # Configure Restaurant 1 with Razorpay test-mode encrypted keys
    assert mgr1.post("/manager/login", data={"username": "mgr_r1", "password": "MgrOne!99"}).status_code == 302
    mgr1.post(
        "/manager/settings/payment",
        data={
            "upi_enabled": "true",
            "upi_vpa": "oldspice@upi",
            "account_display_name": "Spice Villa Test",
            "gateway_provider": "razorpay",
            "gateway_mode": "test",
            "gateway_key_id": "rzp_test_R1LiveCheck",
            "gateway_key_secret": "rzp_sec_R1LiveCheck",
            "gateway_webhook_secret": "whsec_R1LiveCheck",
        },
        follow_redirects=True,
    )

    sio_mgr = socketio.test_client(dyn_upi_app, flask_test_client=mgr1)
    assert sio_mgr.is_connected()
    sio_mgr.emit("join_manager_center")
    sio_mgr.get_received()

    monkeypatch.setattr(
        "app.routes.api_routes.create_razorpay_order_remote",
        lambda **kwargs: {"id": f"order_{kwargs['receipt'][-10:]}", "amount": kwargs["amount_paise"], "currency": "INR"},
    )

    ord1 = _place_order(cust1, "qr_r1_01", 1, "dyn-upi-ord-1")
    code1 = ord1["order_code"]
    tok1 = ord1["tracking_token"]
    expected_paise = int(Decimal(str(ord1["total_amount"])).quantize(Decimal("0.01")) * 100)

    # 1. Client attempts to tamper amount in /initiate payload -> server MUST ignore it and use authoritative bill!
    init_a = cust1.post(
        "/api/payments/upi/initiate",
        json={"order_code": code1, "token": tok1, "amount": 1.00, "upi_app": "gpay"},
    ).get_json()
    assert init_a["razorpay"]["amount"] == expected_paise
    assert init_a["currency_code"] == "INR"
    assert init_a["gateway_mode"] == "test"

    # 2. Customer selects Paytm / refreshes payment page mid-flow -> reuses active txn_ref cleanly (idempotent)
    assert cust1.post("/api/payments/upi/app-select", json={"order_code": code1, "token": tok1, "upi_app": "paytm"}).status_code == 200
    init_b = cust1.post(
        "/api/payments/upi/initiate",
        json={"order_code": code1, "token": tok1},
    ).get_json()
    assert init_b["txn_ref"] == init_a["txn_ref"]
    assert init_b["razorpay"]["order_id"] == init_a["razorpay"]["order_id"]

    # 3. Payment expiry test -> expired session transitions to 'Expired' & next initiate gets a fresh txn_ref
    with dyn_upi_app.app_context():
        p = Payment.query.filter_by(upi_txn_ref=init_a["txn_ref"]).first()
        p.expires_at = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(minutes=1)
        db.session.commit()

    exp_status = cust1.get(f"/api/payments/upi/status/{code1}?token={tok1}").get_json()
    assert exp_status["payment_status"] == "Expired"

    init_c = cust1.post("/api/payments/upi/initiate", json={"order_code": code1, "token": tok1, "upi_app": "bhim"}).get_json()
    assert init_c["txn_ref"] != init_a["txn_ref"]
    assert init_c["status"] == "Pending Verification"
    rzp_ord_id = init_c["razorpay"]["order_id"]

    # 4. Signed webhook verifies against Restaurant 1's encrypted webhook secret -> Paid + live Socket.IO update!
    wh_payload = {
        "event": "payment.captured",
        "payload": {
            "payment": {
                "entity": {
                    "id": "pay_R1Verified001",
                    "order_id": rzp_ord_id,
                    "amount": expected_paise,
                    "currency": "INR",
                    "status": "captured",
                    "notes": {"order_code": code1, "restaurant_id": "1", "txn_ref": init_c["txn_ref"]},
                }
            }
        },
    }
    raw_wh = json.dumps(wh_payload).encode("utf-8")

    # Wrong webhook secret rejected with 401
    assert cust1.post(
        "/api/payments/razorpay/webhook",
        data=raw_wh,
        content_type="application/json",
        headers={"X-Razorpay-Signature": _wh_sig(raw_wh, "wrong_secret")},
    ).status_code == 401

    # Valid restaurant-specific secret succeeds + duplicate webhook is idempotent
    good_headers = {"X-Razorpay-Signature": _wh_sig(raw_wh, "whsec_R1LiveCheck"), "X-Razorpay-Event-Id": "evt_r1_101"}
    ok_wh = cust1.post("/api/payments/razorpay/webhook", data=raw_wh, content_type="application/json", headers=good_headers)
    assert ok_wh.status_code == 200 and ok_wh.get_json() == {"status": "Paid", "duplicate": False}
    dup_wh = cust1.post("/api/payments/razorpay/webhook", data=raw_wh, content_type="application/json", headers=good_headers)
    assert dup_wh.status_code == 200 and dup_wh.get_json()["duplicate"] is True

    events = [ev["name"] for ev in sio_mgr.get_received()]
    assert "manager_dashboard_update" in events

    # 5. Manager Payment Dashboard shows Today's KPIs, Search, Date filter, History & Details modal JSON
    api_pay = mgr1.get(f"/manager/api/payments?method=upi&period=today&q={code1}").get_json()
    assert api_pay["upi_metrics"]["today_paid_count"] == 1
    assert len(api_pay["payments"]) == 1
    assert api_pay["payments"][0]["upi_app"] == "bhim"
    assert api_pay["payments"][0]["status"] == "Paid"

    details = mgr1.get(f"/manager/api/payments/{code1}/details").get_json()
    assert details["verified_at_ist"] != "—"
    assert "IST" in details["created_at_ist"]
    statuses_seen = [h["new_status"] for h in details["history"]]
    assert "Pending Verification" in statuses_seen
    assert "Expired" in statuses_seen
    assert "Paid" in statuses_seen

    sio_mgr.disconnect()

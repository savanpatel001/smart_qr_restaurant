from decimal import Decimal
import hashlib
import hmac
import json
from urllib.parse import parse_qs, urlparse

import pytest

from config import TestingConfig
from app import create_app
from app.extensions import db
from app.models import (
    Admin,
    FoodCategory,
    FoodItem,
    ManagerNotification,
    Order,
    Payment,
    PaymentTransactionEvent,
    Restaurant,
    RestaurantTable,
)


def _rzp_checkout_sig(order_id: str, payment_id: str, secret: str) -> str:
    msg = f"{order_id}|{payment_id}".encode("utf-8")
    return hmac.new(secret.encode("utf-8"), msg, hashlib.sha256).hexdigest()


def _rzp_webhook_sig(raw_body: bytes, secret: str) -> str:
    return hmac.new(secret.encode("utf-8"), raw_body, hashlib.sha256).hexdigest()


@pytest.fixture()
def upi_app(tmp_path):
    class UpiTestConfig(TestingConfig):
        QR_FOLDER = str(tmp_path / "qrcodes")
        UPLOAD_FOLDER = str(tmp_path / "uploads")
        SQLALCHEMY_DATABASE_URI = f"sqlite:///{(tmp_path / 'upi_test.db').as_posix()}"
        WTF_CSRF_ENABLED = False
        RAZORPAY_KEY_ID = ""
        RAZORPAY_KEY_SECRET = ""
        RAZORPAY_WEBHOOK_SECRET = "whsec_test_secret_98765"

    app = create_app(UpiTestConfig)
    with app.app_context():
        db.create_all()
        rest = Restaurant(
            name="Saffron Spice Kitchen",
            currency_symbol="₹",
            upi_vpa="saffronspice@okicici",
            upi_merchant_name="Saffron Spice Kitchen",
            upi_enabled=True,
        )
        db.session.add(rest)
        db.session.flush()

        mgr = Admin(
            restaurant_id=rest.id,
            username="manager_upi",
            email="mgr@saffron.local",
            full_name="Saffron Manager",
            role="manager",
            is_active=True,
        )
        mgr.set_password("ManagerPass!99")
        db.session.add(mgr)

        table = RestaurantTable(
            restaurant_id=rest.id,
            table_number="T-01",
            capacity=4,
            zone="Main Hall",
            qr_token="tbl_upi_01",
            is_active=True,
        )
        cat = FoodCategory(restaurant_id=rest.id, name="Curries", slug="curries", display_order=1)
        db.session.add_all([table, cat])
        db.session.flush()

        dish = FoodItem(
            restaurant_id=rest.id,
            category_id=cat.id,
            name="Paneer Tikka Masala",
            description="Rich charcoal-grilled paneer in spiced tomato gravy.",
            price=Decimal("320.00"),
            is_veg=True,
            is_available=True,
        )
        db.session.add(dish)
        db.session.commit()

    yield app

    with app.app_context():
        db.session.remove()
        db.engine.dispose()


def _create_upi_order_via_customer(client):
    res = client.get("/?qr=tbl_upi_01")
    assert res.status_code == 200
    add_res = client.post("/api/cart/add", json={"food_item_id": 1, "quantity": 2})
    assert add_res.status_code == 200
    ord_res = client.post(
        "/api/orders",
        json={
            "customer_name": "Aarav Patel",
            "customer_phone": "+91 9876543210",
            "payment_method": "upi",
            "idempotency_key": "upi-idem-key-1",
        },
    )
    assert ord_res.status_code == 201
    return ord_res.get_json()


def test_direct_upi_intent_links_qr_and_anti_spoofing(upi_app):
    cust = upi_app.test_client()
    other_cust = upi_app.test_client()
    ord_data = _create_upi_order_via_customer(cust)
    assert ord_data["payment_method"] == "upi"
    assert ord_data["payment_status"] == "Pending Verification"

    # Secret keys must never leak in customer tracking HTML
    track_html = cust.get(f"/track-order?code={ord_data['order_code']}&token={ord_data['tracking_token']}").get_data(as_text=True)
    assert "whsec_test_secret_98765" not in track_html
    assert "Pay Bill via UPI" in track_html

    # Unauthorized customer cannot initiate UPI or view invoice
    assert other_cust.post("/api/payments/upi/initiate", json={"order_code": ord_data["order_code"]}).status_code == 403
    assert other_cust.get(f"/orders/{ord_data['order_code']}/invoice").status_code == 403

    # Authorized customer initiates direct UPI intent
    init_res = cust.post(
        "/api/payments/upi/initiate",
        json={"order_code": ord_data["order_code"], "token": ord_data["tracking_token"]},
    )
    assert init_res.status_code == 200
    payload = init_res.get_json()
    assert payload["mode"] == "direct_upi"
    assert payload["vpa"] == "saffronspice@okicici"
    assert payload["qr_data_url"].startswith("data:image/png;base64,")

    generic_uri = payload["upi_links"]["generic"]
    assert generic_uri.startswith("upi://pay?")
    assert payload["upi_links"]["gpay"].startswith("tez://upi/pay?")
    assert payload["upi_links"]["phonepe"].startswith("phonepe://pay?")
    assert payload["upi_links"]["paytm"].startswith("paytmmp://pay?")

    qs = parse_qs(urlparse(generic_uri).query)
    assert qs["pa"] == ["saffronspice@okicici"]
    assert qs["cu"] == ["INR"]
    assert qs["am"] == [payload["amount_formatted"]]
    assert qs["tr"] == [payload["txn_ref"]]

    # Security check: browser returning from UPI app MUST NOT mark order Paid
    ret_res = cust.post(
        "/api/payments/upi/client-return",
        json={
            "order_code": ord_data["order_code"],
            "token": ord_data["tracking_token"],
            "outcome": "returned",
        },
    )
    assert ret_res.status_code == 202
    ret_json = ret_res.get_json()
    assert ret_json["status"] == "Pending Verification"
    assert ret_json["verified"] is False

    # Customer cancelling inside app marks payment Cancelled cleanly + alerts manager
    cancel_res = cust.post(
        "/api/payments/upi/client-return",
        json={
            "order_code": ord_data["order_code"],
            "token": ord_data["tracking_token"],
            "outcome": "cancelled",
            "reason": "Back button pressed in GPay",
        },
    )
    assert cancel_res.status_code == 200
    assert cancel_res.get_json()["status"] == "Cancelled"

    with upi_app.app_context():
        p = Payment.query.filter_by(upi_txn_ref=payload["txn_ref"]).first()
        assert p.status == "Cancelled"
        notif = ManagerNotification.query.filter_by(event_type="payment_failure").first()
        assert notif is not None


def test_razorpay_signature_api_verify_and_tamper_rejection(upi_app, monkeypatch):
    upi_app.config["RAZORPAY_KEY_ID"] = "rzp_test_key_123"
    upi_app.config["RAZORPAY_KEY_SECRET"] = "rzp_super_secret_456"

    cust = upi_app.test_client()
    ord_data = _create_upi_order_via_customer(cust)
    expected_paise = int(Decimal(str(ord_data["total_amount"])).quantize(Decimal("0.01")) * 100)

    monkeypatch.setattr(
        "app.routes.api_routes.create_razorpay_order_remote",
        lambda **kwargs: {"id": "order_RzpTest001", "amount": kwargs["amount_paise"], "currency": "INR"},
    )

    init_res = cust.post(
        "/api/payments/upi/initiate",
        json={"order_code": ord_data["order_code"], "token": ord_data["tracking_token"]},
    )
    assert init_res.status_code == 200
    init_json = init_res.get_json()
    assert init_json["mode"] == "razorpay"
    assert init_json["razorpay"]["order_id"] == "order_RzpTest001"
    assert init_json["razorpay"]["key_id"] == "rzp_test_key_123"
    assert "rzp_super_secret_456" not in json.dumps(init_json)

    # 1. Tampered HMAC signature must fail with 400 and keep unpaid
    bad_sig_res = cust.post(
        "/api/payments/upi/verify",
        json={
            "order_code": ord_data["order_code"],
            "token": ord_data["tracking_token"],
            "razorpay_order_id": "order_RzpTest001",
            "razorpay_payment_id": "pay_RzpFakeSig",
            "razorpay_signature": "deadbeef_invalid_sig",
        },
    )
    assert bad_sig_res.status_code == 400

    # 2. Valid HMAC signature but remote API shows partial/mismatched amount -> reject
    monkeypatch.setattr(
        "app.routes.api_routes.fetch_razorpay_payment_remote",
        lambda *args, **kwargs: {
            "id": "pay_RzpWrongAmt",
            "order_id": "order_RzpTest001",
            "amount": 100,  # Rs 1.00 mismatch!
            "currency": "INR",
            "status": "captured",
        },
    )
    wrong_amt_sig = _rzp_checkout_sig("order_RzpTest001", "pay_RzpWrongAmt", "rzp_super_secret_456")
    mismatch_res = cust.post(
        "/api/payments/upi/verify",
        json={
            "order_code": ord_data["order_code"],
            "token": ord_data["tracking_token"],
            "razorpay_order_id": "order_RzpTest001",
            "razorpay_payment_id": "pay_RzpWrongAmt",
            "razorpay_signature": wrong_amt_sig,
        },
    )
    assert mismatch_res.status_code == 400

    # 3. Valid HMAC signature + exact captured paise amount from Razorpay -> PAID!
    monkeypatch.setattr(
        "app.routes.api_routes.fetch_razorpay_payment_remote",
        lambda *args, **kwargs: {
            "id": "pay_RzpValid999",
            "order_id": "order_RzpTest001",
            "amount": expected_paise,
            "currency": "INR",
            "status": "captured",
        },
    )
    valid_sig = _rzp_checkout_sig("order_RzpTest001", "pay_RzpValid999", "rzp_super_secret_456")
    ok_res = cust.post(
        "/api/payments/upi/verify",
        json={
            "order_code": ord_data["order_code"],
            "token": ord_data["tracking_token"],
            "razorpay_order_id": "order_RzpTest001",
            "razorpay_payment_id": "pay_RzpValid999",
            "razorpay_signature": valid_sig,
        },
    )
    assert ok_res.status_code == 200
    ok_json = ok_res.get_json()
    assert ok_json["verified"] is True
    assert ok_json["status"] == "Paid"
    assert ok_json["duplicate"] is False

    # Repeat verification is cleanly idempotent
    dup_res = cust.post(
        "/api/payments/upi/verify",
        json={
            "order_code": ord_data["order_code"],
            "token": ord_data["tracking_token"],
            "razorpay_order_id": "order_RzpTest001",
            "razorpay_payment_id": "pay_RzpValid999",
            "razorpay_signature": valid_sig,
        },
    )
    assert dup_res.status_code == 200
    assert dup_res.get_json()["duplicate"] is True

    # Authorized customer can open printable verified invoice
    inv_res = cust.get(f"/orders/{ord_data['order_code']}/invoice?token={ord_data['tracking_token']}")
    assert inv_res.status_code == 200
    inv_html = inv_res.get_data(as_text=True)
    assert ord_data["order_code"] in inv_html
    assert "Paid" in inv_html


def test_razorpay_webhook_hmac_idempotency_and_manager_kpi_dashboard(upi_app):
    cust = upi_app.test_client()
    ord_data = _create_upi_order_via_customer(cust)
    init_res = cust.post(
        "/api/payments/upi/initiate",
        json={"order_code": ord_data["order_code"], "token": ord_data["tracking_token"]},
    )
    txn_ref = init_res.get_json()["txn_ref"]
    expected_paise = int(Decimal(str(ord_data["total_amount"])).quantize(Decimal("0.01")) * 100)

    # Set gateway_order_id on the payment as if gateway checkout created it
    with upi_app.app_context():
        p = Payment.query.filter_by(upi_txn_ref=txn_ref).first()
        p.gateway_order_id = "order_WhMatch01"
        db.session.commit()

    wh_payload = {
        "event": "payment.captured",
        "payload": {
            "payment": {
                "entity": {
                    "id": "pay_WhCaptured01",
                    "order_id": "order_WhMatch01",
                    "amount": expected_paise,
                    "currency": "INR",
                    "status": "captured",
                    "notes": {"order_code": ord_data["order_code"], "txn_ref": txn_ref},
                }
            }
        },
    }
    raw_bytes = json.dumps(wh_payload).encode("utf-8")

    # Invalid webhook signature must return 401
    bad_wh = cust.post(
        "/api/payments/razorpay/webhook",
        data=raw_bytes,
        content_type="application/json",
        headers={"X-Razorpay-Signature": "forged_signature"},
    )
    assert bad_wh.status_code == 401

    # Valid HMAC webhook settles payment + records single PaymentTransactionEvent
    good_sig = _rzp_webhook_sig(raw_bytes, "whsec_test_secret_98765")
    wh_headers = {
        "X-Razorpay-Signature": good_sig,
        "X-Razorpay-Event-Id": "evt_unique_1001",
    }
    ok_wh = cust.post("/api/payments/razorpay/webhook", data=raw_bytes, content_type="application/json", headers=wh_headers)
    assert ok_wh.status_code == 200
    assert ok_wh.get_json() == {"status": "Paid", "duplicate": False}

    # Replay webhook -> duplicate: True, no extra PaymentTransactionEvent
    replay_wh = cust.post("/api/payments/razorpay/webhook", data=raw_bytes, content_type="application/json", headers=wh_headers)
    assert replay_wh.status_code == 200
    assert replay_wh.get_json()["duplicate"] is True

    with upi_app.app_context():
        ev_count = PaymentTransactionEvent.query.filter_by(provider="razorpay", event_key="evt_unique_1001").count()
        assert ev_count == 1
        notif = ManagerNotification.query.filter_by(event_type="payment_confirmed").first()
        assert notif is not None
        assert ord_data["order_code"] in notif.title

    # Manager dashboard shows UPI metrics & settings updates UPI VPA
    mgr_client = upi_app.test_client()
    login_res = mgr_client.post(
        "/manager/login",
        data={"username": "manager_upi", "password": "ManagerPass!99"},
        follow_redirects=True,
    )
    assert login_res.status_code == 200

    pay_dash = mgr_client.get("/manager/payments?method=upi")
    assert pay_dash.status_code == 200
    dash_html = pay_dash.get_data(as_text=True)
    assert "Total UPI Payments" in dash_html
    assert "Verified UPI Paid" in dash_html
    assert txn_ref in dash_html
    assert "pay_WhCaptured01" in dash_html

    # Manager settings validates VPA format & updates restaurant config
    bad_set = mgr_client.post(
        "/manager/settings",
        data={
            "name": "Saffron Spice Kitchen",
            "currency_symbol": "₹",
            "tax_percent": "5",
            "service_percent": "5",
            "prep_sla_minutes": "20",
            "upi_vpa": "not-a-valid-vpa",
            "upi_enabled": "true",
        },
        follow_redirects=True,
    )
    assert "Invalid UPI ID format" in bad_set.get_data(as_text=True)

    good_set = mgr_client.post(
        "/manager/settings",
        data={
            "name": "Saffron Spice Kitchen",
            "currency_symbol": "₹",
            "tax_percent": "5",
            "service_percent": "5",
            "prep_sla_minutes": "20",
            "upi_vpa": "saffronnew@ybl",
            "upi_merchant_name": "Saffron New Merchant",
            "upi_enabled": "true",
        },
        follow_redirects=True,
    )
    assert good_set.status_code == 200
    with upi_app.app_context():
        rest = Restaurant.query.first()
        assert rest.upi_vpa == "saffronnew@ybl"
        assert rest.upi_merchant_name == "Saffron New Merchant"

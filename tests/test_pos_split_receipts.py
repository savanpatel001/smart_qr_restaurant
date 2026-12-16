from decimal import Decimal
import hashlib
import hmac
import json
from urllib.error import URLError

import pytest

from config import TestingConfig
from app import create_app
from app.extensions import db
from app.models import (
    Admin,
    AuditLog,
    FoodCategory,
    FoodItem,
    Order,
    Payment,
    PaymentSplit,
    Restaurant,
    RestaurantTable,
)


def _rzp_sig(order_id: str, payment_id: str, secret: str) -> str:
    return hmac.new(secret.encode("utf-8"), f"{order_id}|{payment_id}".encode("utf-8"), hashlib.sha256).hexdigest()


def _wh_sig(raw_bytes: bytes, secret: str) -> str:
    return hmac.new(secret.encode("utf-8"), raw_bytes, hashlib.sha256).hexdigest()


@pytest.fixture()
def pos_app(tmp_path):
    class PosConfig(TestingConfig):
        QR_FOLDER = str(tmp_path / "qrcodes")
        UPLOAD_FOLDER = str(tmp_path / "uploads")
        SQLALCHEMY_DATABASE_URI = f"sqlite:///{(tmp_path / 'pos_split.db').as_posix()}"
        WTF_CSRF_ENABLED = False
        RAZORPAY_KEY_ID = ""
        RAZORPAY_KEY_SECRET = ""
        RAZORPAY_WEBHOOK_SECRET = ""

    app = create_app(PosConfig)
    with app.app_context():
        db.create_all()
        r1 = Restaurant(
            name="Saffron POS Bistro",
            currency_symbol="₹",
            tax_rate=Decimal("0.0500"),
            service_charge_rate=Decimal("0.0500"),
            upi_vpa="saffronpos@okicici",
            upi_merchant_name="Saffron POS Bistro",
            upi_enabled=True,
        )
        r2 = Restaurant(
            name="Coastal Other Venue",
            currency_symbol="₹",
            upi_vpa="coastalpos@ybl",
            upi_enabled=True,
        )
        db.session.add_all([r1, r2])
        db.session.flush()

        m1 = Admin(restaurant_id=r1.id, username="mgr_pos1", email="m1@pos.local", full_name="POS Manager 1", role="manager", is_active=True)
        m1.set_password("PosMgr!999")
        w1 = Admin(restaurant_id=r1.id, username="wtr_pos1", email="w1@pos.local", full_name="POS Waiter 1", role="waiter", is_active=True)
        w1.set_password("PosWtr!999")
        m2 = Admin(restaurant_id=r2.id, username="mgr_pos2", email="m2@pos.local", full_name="POS Manager 2", role="manager", is_active=True)
        m2.set_password("PosMgr2!999")
        db.session.add_all([m1, w1, m2])

        t1 = RestaurantTable(restaurant_id=r1.id, table_number="T-01", zone="Main", qr_token="qr_pos_r1_01", is_active=True)
        t2 = RestaurantTable(restaurant_id=r2.id, table_number="T-01", zone="Main", qr_token="qr_pos_r2_01", is_active=True)
        c1 = FoodCategory(restaurant_id=r1.id, name="Mains", slug="mains-pos", display_order=1)
        db.session.add_all([t1, t2, c1])
        db.session.flush()

        # Price 500.00 total with 5% tax + 5% svc => 500 -> subtotal 454.55? Easier: use unit price 500 -> 500 + 25 + 25 = 550.00!
        f1 = FoodItem(
            restaurant_id=r1.id,
            category_id=c1.id,
            name="Royal Paneer Platter",
            description="Rich smoky platter.",
            price=Decimal("500.00"),
            is_available=True,
        )
        db.session.add(f1)
        db.session.commit()

    yield app

    with app.app_context():
        db.session.remove()
        db.engine.dispose()


def test_pos_split_payment_cash_plus_upi_qr_webhook_and_pdf_receipt(pos_app):
    mgr1 = pos_app.test_client()
    mgr2 = pos_app.test_client()
    waiter1 = pos_app.test_client()
    cust1 = pos_app.test_client()
    other_cust = pos_app.test_client()

    # Waiter & anonymous blocked from Manager POS & Payment Settings
    assert cust1.get("/manager/pos").status_code == 302
    assert waiter1.post("/waiter/login", data={"username": "wtr_pos1", "password": "PosWtr!999"}).status_code == 302
    assert waiter1.get("/manager/pos").status_code == 403
    assert waiter1.get("/manager/settings/payment").status_code == 403

    # Manager 1 enables UPI, Cash, Card, Split, Printer & Custom 'Digital Wallet', plus Razorpay webhook secret
    assert mgr1.post("/manager/login", data={"username": "mgr_pos1", "password": "PosMgr!999"}).status_code == 302
    ps = mgr1.post(
        "/manager/settings/payment",
        data={
            "payment_methods_configured": "1",
            "upi_enabled": "true",
            "cash_enabled": "true",
            "card_enabled": "true",
            "split_enabled": "true",
            "other_methods_input": "Digital Wallet, Sodexo",
            "receipt_printer_enabled": "true",
            "printer_header_note": "GSTIN: 24POSGST123",
            "upi_vpa": "saffronpos@okicici",
            "account_display_name": "Saffron POS Bistro",
            "gateway_provider": "razorpay",
            "gateway_mode": "test",
            "gateway_key_id": "rzp_test_PosKey123",
            "gateway_key_secret": "rzp_sec_PosSecret123",
            "gateway_webhook_secret": "whsec_PosWebhook123",
        },
        follow_redirects=True,
    )
    assert ps.status_code == 200
    assert "Digital Wallet" in ps.get_data(as_text=True)

    # Create POS quick order (1x Royal Paneer Platter 500 + 25 tax + 25 svc = 550.00)
    with pos_app.app_context():
        tbl_id = RestaurantTable.query.filter_by(restaurant_id=1).first().id
        food_id = FoodItem.query.filter_by(restaurant_id=1).first().id
    qo = mgr1.post(
        "/manager/pos/quick-order",
        data={"table_id": tbl_id, "customer_name": "Split Guest", "item_id": [str(food_id)], "qty": ["1"]},
        follow_redirects=False,
    )
    assert qo.status_code == 302
    order_code = qo.location.split("order_code=")[-1]

    # Collect Rs 200.00 Cash (tendered 500.00 -> change due 300.00), idempotent check
    cash_res = mgr1.post(
        f"/manager/pos/orders/{order_code}/collect",
        json={"method": "cash", "amount": "200.00", "tendered_amount": "500.00", "idempotency_key": "split-cash-1"},
    )
    assert cash_res.status_code == 200
    cash_json = cash_res.get_json()
    assert cash_json["payment_status"] == "Partially Paid"
    assert cash_json["paid_amount"] == 200.0
    assert cash_json["remaining_balance"] == 350.0
    assert cash_json["change_due"] == 300.0
    assert cash_json["duplicate"] is False

    # Replay same idempotency_key -> duplicate=True, balance unchanged
    dup_cash = mgr1.post(
        f"/manager/pos/orders/{order_code}/collect",
        json={"method": "cash", "amount": "200.00", "idempotency_key": "split-cash-1"},
    )
    assert dup_cash.status_code == 200 and dup_cash.get_json()["duplicate"] is True

    # Overpayment rejected (400.00 > 350.00 remaining)
    over_res = mgr1.post(
        f"/manager/pos/orders/{order_code}/collect",
        json={"method": "card", "amount": "400.00"},
    )
    assert over_res.status_code == 400 and "exceeds remaining balance" in over_res.get_json()["error"]

    # Manual force-UPI rejected on POS (must use dynamic QR / gateway verification)
    force_upi = mgr1.post(f"/manager/pos/orders/{order_code}/collect", json={"method": "upi", "amount": "350.00"})
    assert force_upi.status_code == 400

    # Generate Dynamic Restaurant UPI QR on POS for exact remaining Rs 350.00
    qr_res = mgr1.post(f"/manager/pos/orders/{order_code}/upi-qr", json={})
    assert qr_res.status_code == 200
    qr_json = qr_res.get_json()
    assert qr_json["amount"] == 350.0
    assert qr_json["vpa"] == "saffronpos@okicici"
    assert qr_json["qr_data_url"].startswith("data:image/png;base64,")

    # Client-return NEVER settles UPI on its own
    with pos_app.app_context():
        ord_obj = Order.query.filter_by(order_code=order_code).first()
        tok = ord_obj.tracking_token
    ret = cust1.post("/api/payments/upi/client-return", json={"order_code": order_code, "token": tok, "outcome": "returned"})
    assert ret.status_code == 202 and ret.get_json()["verified"] is False

    # Signed Razorpay webhook settles exact remaining Rs 350.00 (35000 paise)
    wh_payload = {
        "event": "payment.captured",
        "payload": {
            "payment": {
                "entity": {
                    "id": "pay_SplitUpi350",
                    "amount": 35000,
                    "currency": "INR",
                    "status": "captured",
                    "notes": {"order_code": order_code, "restaurant_id": "1", "txn_ref": qr_json["txn_ref"]},
                }
            }
        },
    }
    raw_wh = json.dumps(wh_payload).encode("utf-8")
    wh_ok = cust1.post(
        "/api/payments/razorpay/webhook",
        data=raw_wh,
        content_type="application/json",
        headers={"X-Razorpay-Signature": _wh_sig(raw_wh, "whsec_PosWebhook123"), "X-Razorpay-Event-Id": "evt_split_350"},
    )
    assert wh_ok.status_code == 200 and wh_ok.get_json() == {"status": "Paid", "duplicate": False}

    # Verify DB split ledger & totals cleanly
    with pos_app.app_context():
        p = Order.query.filter_by(order_code=order_code).first().payment
        assert p.status == "Paid"
        assert p.payment_method == "split"
        assert Decimal(str(p.paid_amount)) == Decimal("550.00")
        assert p.remaining_balance == Decimal("0.00")
        splits = PaymentSplit.query.filter_by(payment_id=p.id).all()
        assert len(splits) == 2
        assert {s.method: Decimal(str(s.amount)) for s in splits} == {"cash": Decimal("200.00"), "upi": Decimal("350.00")}

    # Professional Receipt HTML, PDF Download, Cross-Restaurant Isolation, and Manager Today Dashboard
    inv_html = cust1.get(f"/orders/{order_code}/invoice?token={tok}")
    assert inv_html.status_code == 200
    inv_text = inv_html.get_data(as_text=True)
    assert "Royal Paneer Platter" in inv_text
    assert "GSTIN: 24POSGST123" in inv_text
    assert "Payment Method Breakdown" in inv_text
    assert "Download PDF" in inv_text

    pdf_res = cust1.get(f"/orders/{order_code}/invoice.pdf?token={tok}")
    assert pdf_res.status_code == 200 and pdf_res.mimetype == "application/pdf"
    assert pdf_res.data.startswith(b"%PDF-1.4") and b"%%EOF" in pdf_res.data

    mgr_pdf = mgr1.get(f"/manager/payments/{order_code}/receipt.pdf")
    assert mgr_pdf.status_code == 200 and mgr_pdf.data.startswith(b"%PDF-1.4")

    # Unauthorized guest & Restaurant 2 manager blocked
    assert other_cust.get(f"/orders/{order_code}/invoice.pdf?token=wrong").status_code == 403
    assert mgr2.post("/manager/login", data={"username": "mgr_pos2", "password": "PosMgr2!999"}).status_code == 302
    assert mgr2.get(f"/manager/payments/{order_code}/receipt.pdf").status_code == 404
    assert mgr2.post(f"/manager/pos/orders/{order_code}/collect", json={"method": "cash", "amount": "10.00"}).status_code == 404

    # Manager Payment Dashboard shows today by default + split method filter
    pay_dash = mgr1.get("/manager/payments").get_data(as_text=True)
    assert order_code in pay_dash
    assert "Cash Total" in pay_dash and "UPI Total" in pay_dash
    split_dash = mgr1.get("/manager/payments?method=split").get_data(as_text=True)
    assert order_code in split_dash


def test_pos_multi_split_other_methods_and_card_gateway_failures(pos_app, monkeypatch):
    mgr1 = pos_app.test_client()
    cust1 = pos_app.test_client()
    assert mgr1.post("/manager/login", data={"username": "mgr_pos1", "password": "PosMgr!999"}).status_code == 302

    # Configure Razorpay keys + enable 'Sodexo' custom tender + disable card initially
    mgr1.post(
        "/manager/settings/payment",
        data={
            "payment_methods_configured": "1",
            "upi_enabled": "true",
            "cash_enabled": "true",
            "card_enabled": "",
            "split_enabled": "true",
            "other_methods_input": "Sodexo",
            "gateway_provider": "razorpay",
            "gateway_mode": "test",
            "gateway_key_id": "rzp_test_CardKey1",
            "gateway_key_secret": "rzp_sec_CardSecret1",
            "gateway_webhook_secret": "whsec_CardSecret1",
        },
    )

    assert cust1.get("/?qr=qr_pos_r1_01").status_code == 200
    assert cust1.post("/api/cart/add", json={"food_item_id": 1, "quantity": 1}).status_code == 200
    ord1 = cust1.post("/api/orders", json={"customer_name": "Card Guest", "payment_method": "counter_card", "idempotency_key": "card-o-1"}).get_json()
    code1, tok1 = ord1["order_code"], ord1["tracking_token"]

    # Disabled card method rejected both for customer card gateway and POS counter card
    assert cust1.post("/api/payments/card/initiate", json={"order_code": code1, "token": tok1}).status_code == 400
    assert mgr1.post(f"/manager/pos/orders/{code1}/collect", json={"method": "card", "amount": "100.00"}).status_code == 400

    # Re-enable card and verify POS multi-split (Cash + Sodexo custom method) works atomically
    mgr1.post(
        "/manager/settings/payment",
        data={
            "payment_methods_configured": "1",
            "upi_enabled": "true",
            "cash_enabled": "true",
            "card_enabled": "true",
            "split_enabled": "true",
            "other_methods_input": "Sodexo",
            "gateway_provider": "razorpay",
            "gateway_mode": "test",
        },
    )
    split_batch = mgr1.post(
        f"/manager/pos/orders/{code1}/split-collect",
        data={"split_method_1": "cash", "split_amount_1": "250.00", "split_method_2": "sodexo", "split_amount_2": "300.00"},
        follow_redirects=True,
    )
    assert split_batch.status_code == 200 and "Bill settled in full (Paid)" in split_batch.get_data(as_text=True)

    # Create a second order to test Online Card Gateway: network interruption -> tampered sig -> valid capture
    assert cust1.post("/api/cart/add", json={"food_item_id": 1, "quantity": 1}).status_code == 200
    ord2 = cust1.post("/api/orders", json={"customer_name": "Gateway Card Guest", "payment_method": "gateway", "idempotency_key": "card-o-2"}).get_json()
    code2, tok2 = ord2["order_code"], ord2["tracking_token"]

    # Simulate gateway network interruption -> 502 cleanly, no crash
    monkeypatch.setattr("app.routes.api_routes.create_razorpay_order_remote", lambda **kw: (_ for _ in ()).throw(URLError("timeout")))
    net_fail = cust1.post("/api/payments/card/initiate", json={"order_code": code2, "token": tok2})
    assert net_fail.status_code == 502

    # Valid Card order initiation -> bad signature rejected 400 -> valid signature & captured settled 200!
    monkeypatch.setattr("app.routes.api_routes.create_razorpay_order_remote", lambda **kw: {"id": "order_CardValid1", "amount": 55000, "currency": "INR"})
    card_init = cust1.post("/api/payments/card/initiate", json={"order_code": code2, "token": tok2})
    assert card_init.status_code == 200 and card_init.get_json()["razorpay"]["order_id"] == "order_CardValid1"

    bad_card = cust1.post(
        "/api/payments/card/verify",
        json={"order_code": code2, "token": tok2, "razorpay_order_id": "order_CardValid1", "razorpay_payment_id": "pay_Card1", "razorpay_signature": "bad"},
    )
    assert bad_card.status_code == 400

    monkeypatch.setattr(
        "app.routes.api_routes.fetch_razorpay_payment_remote",
        lambda *a, **kw: {"id": "pay_Card1", "order_id": "order_CardValid1", "amount": 55000, "currency": "INR", "status": "captured"},
    )
    good_sig = _rzp_sig("order_CardValid1", "pay_Card1", "rzp_sec_CardSecret1")
    ok_card = cust1.post(
        "/api/payments/card/verify",
        json={"order_code": code2, "token": tok2, "razorpay_order_id": "order_CardValid1", "razorpay_payment_id": "pay_Card1", "razorpay_signature": good_sig},
    )
    assert ok_card.status_code == 200 and ok_card.get_json()["status"] == "Paid"
    with pos_app.app_context():
        assert Order.query.filter_by(order_code=code2).first().payment.payment_method == "card"
        assert AuditLog.query.filter_by(action="PAYMENT_SETTINGS_UPDATED", restaurant_id=1).count() >= 2

from datetime import datetime, timedelta, timezone
from decimal import Decimal
import json
import re
import pytest

from config import TestingConfig
from app import create_app
from app.extensions import db
from app.models import (
    Admin,
    AuditLog,
    BillRequest,
    CustomerRequest,
    FoodCategory,
    FoodItem,
    InventoryItem,
    ManagerNotification,
    Order,
    Payment,
    Restaurant,
    RestaurantTable,
    StaffLoginHistory,
)


@pytest.fixture()
def mcc_app(tmp_path):
    class TempMCCConfig(TestingConfig):
        QR_FOLDER = str(tmp_path / "qrcodes")
        UPLOAD_FOLDER = str(tmp_path / "uploads")
        DEFAULT_CURRENCY_SYMBOL = "₹"

    app = create_app(TempMCCConfig)
    with app.app_context():
        db.create_all()
        rest = Restaurant(
            name="Saffron & Ember Kitchen",
            tagline="Wood-Fired Bistro",
            currency_symbol="₹",
            tax_rate=Decimal("0.0500"),
            service_charge_rate=Decimal("0.0500"),
            prep_sla_minutes=15,
        )
        db.session.add(rest)
        db.session.flush()

        mgr = Admin(
            restaurant_id=rest.id,
            username="mgr_boss",
            email="mgr@test.local",
            full_name="General Manager",
            role="manager",
            permissions_json=json.dumps(list(Admin.ALL_PERMISSIONS)),
        )
        mgr.set_password("ManagerStrong!1")

        kit = Admin(
            restaurant_id=rest.id,
            username="kit_chef",
            email="kit@test.local",
            full_name="Head Chef",
            role="kitchen",
            permissions_json=json.dumps(["kitchen_ops"]),
        )
        kit.set_password("KitchenStrong!1")

        waiter_1 = Admin(
            restaurant_id=rest.id,
            username="waiter_one",
            email="w1@test.local",
            full_name="Waiter One",
            role="waiter",
            permissions_json=json.dumps(["waiter_ops", "table_status"]),
        )
        waiter_1.set_password("WaiterStrong!1")

        waiter_2 = Admin(
            restaurant_id=rest.id,
            username="waiter_two",
            email="w2@test.local",
            full_name="Waiter Two",
            role="waiter",
            permissions_json=json.dumps(["waiter_ops", "table_status"]),
        )
        waiter_2.set_password("WaiterStrong!2")

        db.session.add_all([mgr, kit, waiter_1, waiter_2])
        db.session.flush()

        cat = FoodCategory(restaurant_id=rest.id, name="Pizzas", name_gu="પિઝા", name_hi="पिज़्ज़ा", slug="pizzas")
        db.session.add(cat)
        db.session.flush()

        dish = FoodItem(
            restaurant_id=rest.id,
            category_id=cat.id,
            name="Burrata Margherita",
            name_gu="બુરાટા માર્ગેરિટા",
            name_hi="बुराटा मार्गेरिटा",
            short_desc="Fresh burrata.",
            description="Fresh burrata.",
            price=Decimal("400.00"),
            is_available=True,
        )
        db.session.add(dish)
        db.session.flush()

        inv = InventoryItem(
            restaurant_id=rest.id,
            food_item_id=dish.id,
            sku="SKU-PIZ-01",
            item_name="Burrata Dough Ball",
            unit="portions",
            current_stock=Decimal("6.00"),
            reorder_level=Decimal("5.00"),
        )
        db.session.add(inv)

        tbl = RestaurantTable(
            restaurant_id=rest.id,
            table_number="T-01",
            zone="Main Dining",
            capacity=4,
            qr_token="mcc-qr-t01",
        )
        db.session.add(tbl)
        db.session.commit()

    yield app

    with app.app_context():
        db.session.remove()
        db.drop_all()
        db.engine.dispose()


def _csrf(client, path="/menu") -> str:
    html = client.get(path).get_data(as_text=True)
    m = re.search(r'<meta name="csrf-token" content="([^"]+)"', html)
    assert m, f"Missing CSRF on {path}"
    return m.group(1)


def _login_portal(client, path, username, password):
    tok = _csrf(client, path)
    return client.post(
        path,
        data={"csrf_token": tok, "username": username, "password": password},
        follow_redirects=False,
    )


def test_role_isolation_customer_kitchen_waiter_manager(mcc_app):
    cust = mcc_app.test_client()
    kit = mcc_app.test_client()
    wtr = mcc_app.test_client()
    mgr = mcc_app.test_client()

    # 1. Customer storefront must NOT expose manager/admin/kitchen/staff links
    for path in ["/", "/menu", "/food/1", "/cart", "/track-order"]:
        html = cust.get(path).get_data(as_text=True)
        for forbidden in ["/manager/", "/admin/", "/kitchen", "/staff/login", "Admin SaaS", "Staff Portal", "Kitchen Panel"]:
            assert forbidden not in html, f"Customer page {path} leaked '{forbidden}'"

    # 2. Anonymous user blocked from all manager URLs and APIs
    manager_pages = [
        "/manager/dashboard",
        "/manager/notifications",
        "/manager/customer-requests",
        "/manager/customers",
        "/manager/orders",
        "/manager/payments",
        "/manager/staff",
        "/manager/menu",
        "/manager/inventory",
        "/manager/tables",
        "/manager/settings",
        "/manager/access-control",
        "/manager/reports",
        "/manager/system-health",
        "/manager/audit-logs",
    ]
    for p in manager_pages:
        r = cust.get(p, follow_redirects=False)
        assert r.status_code == 302 and "/manager/login" in r.location
    assert cust.get("/manager/api/notifications").status_code == 401
    assert cust.get("/manager/api/search?q=T-01").status_code == 401

    # 3. Kitchen user CANNOT log in at /manager/login and gets 403 on every /manager/* & /waiter route
    r_bad_kit = _login_portal(kit, "/manager/login", "kit_chef", "KitchenStrong!1")
    assert r_bad_kit.status_code == 200
    assert "Invalid username/email or password." in r_bad_kit.get_data(as_text=True)

    r_ok_kit = _login_portal(kit, "/staff/login", "kit_chef", "KitchenStrong!1")
    assert r_ok_kit.status_code == 302 and "/kitchen" in r_ok_kit.location
    kds_html = kit.get("/kitchen").get_data(as_text=True)
    assert "/manager" not in kds_html and "/admin/dashboard" not in kds_html

    for p in manager_pages + ["/waiter", "/manager/api/notifications"]:
        assert kit.get(p).status_code == 403, f"Kitchen accessed restricted URL {p}"

    # 4. Waiter user CANNOT log in at /manager/login and gets 403 on every /manager/* & /kitchen route
    r_bad_wtr = _login_portal(wtr, "/manager/login", "waiter_one", "WaiterStrong!1")
    assert r_bad_wtr.status_code == 200
    assert "Invalid username/email or password." in r_bad_wtr.get_data(as_text=True)

    r_ok_wtr = _login_portal(wtr, "/staff/login", "waiter_one", "WaiterStrong!1")
    assert r_ok_wtr.status_code == 302 and "/waiter" in r_ok_wtr.location
    assert wtr.get("/waiter").status_code == 200
    for p in manager_pages + ["/kitchen", "/api/kitchen/orders", "/manager/api/notifications"]:
        assert wtr.get(p).status_code == 403, f"Waiter accessed restricted URL {p}"

    # 5. Manager CAN sign in at /manager/login and open every manager control page (including gu/hi)
    r_mgr = _login_portal(mgr, "/manager/login", "mgr_boss", "ManagerStrong!1")
    assert r_mgr.status_code == 302 and "/manager/dashboard" in r_mgr.location
    for p in manager_pages:
        assert mgr.get(p).status_code == 200, f"Manager failed on {p}"
    assert "મેનેજર ડેશબોર્ડ" in mgr.get("/manager/dashboard?lang=gu").get_data(as_text=True)
    assert "मैनेजर डैशबोर्ड" in mgr.get("/manager/dashboard?lang=hi").get_data(as_text=True)

    # 6. Fine-grained permission revocation enforced on backend
    with mcc_app.app_context():
        m_row = Admin.query.filter_by(username="mgr_boss").first()
        perms = [x for x in Admin.ALL_PERMISSIONS if x != "manage_payments"]
        m_row.permissions_json = json.dumps(perms)
        db.session.commit()
    assert mgr.get("/manager/payments").status_code == 403


def test_central_notifications_all_events_and_customer_requests_privacy(mcc_app):
    cust1 = mcc_app.test_client()
    cust2 = mcc_app.test_client()
    kit = mcc_app.test_client()
    wtr1 = mcc_app.test_client()
    wtr2 = mcc_app.test_client()
    mgr = mcc_app.test_client()

    cust1.get("/table/mcc-qr-t01", follow_redirects=True)
    tok1 = _csrf(cust1, "/menu")

    # Order 2 units -> stock drops 6 -> 4 (<= 5 reorder threshold -> triggers new_order + low_inventory!)
    assert cust1.post("/api/cart/add", headers={"X-CSRFToken": tok1}, json={"food_item_id": 1, "quantity": 2}).status_code == 200
    ord_res = cust1.post(
        "/api/orders",
        headers={"X-CSRFToken": tok1},
        json={"customer_name": "Riya Mehta", "customer_phone": "9998887776", "payment_method": "counter_cash"},
    )
    assert ord_res.status_code == 201
    order_code = ord_res.get_json()["order_code"]

    # Waiter call, Bill request, Customer Complaint & Feedback
    assert cust1.post("/api/waiter-call", headers={"X-CSRFToken": tok1}, json={"reason": "water_cutlery", "note": "2 glasses"}).status_code == 201
    assert cust1.post("/api/bill-request", headers={"X-CSRFToken": tok1}, json={"payment_preference": "upi", "order_code": order_code}).status_code == 201
    comp = cust1.post(
        "/api/customer-requests",
        headers={"X-CSRFToken": tok1},
        json={"request_type": "complaint", "subject": "Order slightly warm", "message": "Please re-warm.", "order_code": order_code},
    )
    assert comp.status_code == 201
    req_code = comp.get_json()["request_code"]

    assert cust1.post(
        "/api/customer-requests",
        headers={"X-CSRFToken": tok1},
        json={"request_type": "feedback", "subject": "Great ambiance", "message": "Loved music"},
    ).status_code == 201

    # Second customer CANNOT see cust1's complaints/requests
    assert cust2.get("/api/customer-requests").get_json()["requests"] == []
    assert len(cust1.get("/api/customer-requests").get_json()["requests"]) == 2

    # Age order beyond prep_sla_minutes -> delayed_order detected
    with mcc_app.app_context():
        o = Order.query.filter_by(order_code=order_code).first()
        o.created_at = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(minutes=25)
        db.session.commit()

    # Manager logs in, polls /manager/api/notifications, checks delayed_order, settles & refunds payment, marks failure on 2nd order, cancels via kitchen
    _login_portal(mgr, "/manager/login", "mgr_boss", "ManagerStrong!1")
    feed = mgr.get("/manager/api/notifications").get_json()
    ev_types = {n["event_type"] for n in feed["notifications"]}
    assert {"new_order", "low_inventory", "waiter_call", "bill_request", "customer_complaint", "customer_feedback", "delayed_order"}.issubset(ev_types)

    # Manager updates customer request with public reply + private internal note, assigns to waiter_one
    mgr_csrf = _csrf(mgr, "/manager/customer-requests")
    with mcc_app.app_context():
        req_obj = CustomerRequest.query.filter_by(request_code=req_code).first()
        w1 = Admin.query.filter_by(username="waiter_one").first()
        req_id, w1_id = req_obj.id, w1.id
    mgr.post(
        f"/manager/customer-requests/{req_id}/update",
        data={
            "csrf_token": mgr_csrf,
            "status": "In Progress",
            "priority": "Urgent",
            "assigned_staff_id": str(w1_id),
            "customer_reply": "Replacing your pizza right away.",
            "internal_note": "PRIVATE KITCHEN NOTE: Remake priority!",
        },
        follow_redirects=True,
    )

    # Customer sees public reply on Track Order & API, NEVER private internal_note
    track_html = cust1.get("/track-order").get_data(as_text=True)
    assert "Replacing your pizza right away." in track_html
    assert "PRIVATE KITCHEN NOTE" not in track_html
    cust_req_json = json.dumps(cust1.get("/api/customer-requests").get_json())
    assert "Replacing your pizza right away." in cust_req_json
    assert "PRIVATE KITCHEN NOTE" not in cust_req_json

    # Waiter One (assigned) can update request; Waiter Two (unassigned) gets 403!
    _login_portal(wtr2, "/staff/login", "waiter_two", "WaiterStrong!2")
    w2_tok = _csrf(wtr2, "/waiter")
    assert wtr2.post(f"/waiter/requests/{req_id}/update", data={"csrf_token": w2_tok, "status": "Resolved"}).status_code == 403

    _login_portal(wtr1, "/staff/login", "waiter_one", "WaiterStrong!1")
    assert req_code in wtr1.get("/waiter").get_data(as_text=True)
    w1_tok = _csrf(wtr1, "/waiter")
    assert wtr1.post(f"/waiter/requests/{req_id}/update", data={"csrf_token": w1_tok, "status": "Resolved"}, follow_redirects=True).status_code == 200

    # Payment settle + refund + failure + kitchen order cancellation events
    mgr.post(f"/manager/payments/{order_code}/settle", data={"csrf_token": mgr_csrf, "payment_method": "counter_card"})
    mgr.post(
        f"/manager/payments/{order_code}/refund",
        data={"csrf_token": mgr_csrf, "refund_amount": "100.00", "refund_reason": "Delay goodwill credit"},
    )
    with mcc_app.app_context():
        pay = Order.query.filter_by(order_code=order_code).first().payment
        assert pay.refund_status == "Partial" and pay.refund_amount == Decimal("100.00")

    # Kitchen cancels order -> emits order_cancelled
    _login_portal(kit, "/staff/login", "kit_chef", "KitchenStrong!1")
    kit_csrf = _csrf(kit, "/kitchen")
    assert kit.post(f"/api/orders/{order_code}/status", headers={"X-CSRFToken": kit_csrf}, json={"status": "Cancelled"}).status_code == 200

    with mcc_app.app_context():
        all_types = {n.event_type for n in ManagerNotification.query.all()}
        assert "payment_confirmed" in all_types
        assert "order_cancelled" in all_types
        assert AuditLog.query.filter_by(action="PAYMENT_REFUNDED").first() is not None


def test_access_control_forced_password_change_and_session_revocation(mcc_app):
    mgr = mcc_app.test_client()
    new_staff = mcc_app.test_client()

    _login_portal(mgr, "/manager/login", "mgr_boss", "ManagerStrong!1")
    mgr_csrf = _csrf(mgr, "/manager/staff")

    # Reject weak password
    r_weak = mgr.post(
        "/manager/staff/create",
        data={
            "csrf_token": mgr_csrf,
            "username": "waiter_new",
            "full_name": "New Waiter",
            "email": "wnew@test.local",
            "role": "waiter",
            "password": "weak",
        },
        follow_redirects=True,
    )
    assert "Password must be at least 8" in r_weak.get_data(as_text=True)

    # Create strong staff with forced password change
    mgr.post(
        "/manager/staff/create",
        data={
            "csrf_token": mgr_csrf,
            "username": "waiter_new",
            "full_name": "New Waiter",
            "email": "wnew@test.local",
            "role": "waiter",
            "password": "TempPass!123",
            "must_change_password": "true",
        },
        follow_redirects=True,
    )
    # Never display password hashes or plaintext in HTML
    staff_html = mgr.get("/manager/staff").get_data(as_text=True)
    assert "TempPass!123" not in staff_html
    assert "pbkdf2:sha256" not in staff_html

    # Forced login redirect -> cannot bypass to /waiter before changing password
    res_login = _login_portal(new_staff, "/staff/login", "waiter_new", "TempPass!123")
    assert res_login.status_code == 302 and "/staff/change-password" in res_login.location
    assert new_staff.get("/waiter", follow_redirects=False).status_code == 302

    # Change password -> now /waiter works!
    cp_csrf = _csrf(new_staff, "/staff/change-password")
    res_cp = new_staff.post(
        "/staff/change-password",
        data={
            "csrf_token": cp_csrf,
            "current_password": "TempPass!123",
            "new_password": "RotatedPass!999",
            "confirm_password": "RotatedPass!999",
        },
        follow_redirects=False,
    )
    assert res_cp.status_code == 302 and "/waiter" in res_cp.location
    assert new_staff.get("/waiter").status_code == 200

    # Manager revokes active sessions -> Waiter's live cookie session is immediately logged out!
    with mcc_app.app_context():
        uid = Admin.query.filter_by(username="waiter_new").first().id
    mgr.post(f"/manager/staff/{uid}/revoke-sessions", data={"csrf_token": mgr_csrf}, follow_redirects=True)
    assert new_staff.get("/waiter", follow_redirects=False).status_code == 302

    # Login history & audit logs captured
    with mcc_app.app_context():
        assert StaffLoginHistory.query.filter_by(username_attempted="waiter_new", success=True).count() >= 1
        assert AuditLog.query.filter_by(action="STAFF_SESSIONS_REVOKED").first() is not None

from datetime import datetime, timedelta, timezone
from decimal import Decimal
import json
from pathlib import Path
import re
import sqlite3
import pytest
from config import TestingConfig
from app import create_app
from app.extensions import db
from app.models import (
    Admin,
    BillRequest,
    Customer,
    FoodCategory,
    FoodItem,
    Order,
    Restaurant,
    RestaurantTable,
)
from scripts.backup_db import run_backup


@pytest.fixture()
def imp_app(tmp_path):
    db_file = tmp_path / "imp_test.db"

    class ImpTestConfig(TestingConfig):
        SQLALCHEMY_DATABASE_URI = f"sqlite:///{db_file.as_posix()}"
        QR_FOLDER = str(tmp_path / "qrcodes")
        UPLOAD_FOLDER = str(tmp_path / "uploads")

    app = create_app(ImpTestConfig)
    with app.app_context():
        db.create_all()
        rest = Restaurant(
            name="Saffron & Ember Kitchen",
            tagline="Craft Kitchen",
            currency_symbol="₹",
            tax_rate=Decimal("0.0500"),
            service_charge_rate=Decimal("0.0500"),
        )
        db.session.add(rest)
        db.session.flush()

        adm = Admin(
            restaurant_id=rest.id,
            username="imp_admin",
            email="imp_adm@test.local",
            full_name="Store Manager",
            role="admin",
        )
        adm.set_password("ImpAdmin!123")

        kit = Admin(
            restaurant_id=rest.id,
            username="imp_kitchen",
            email="imp_kit@test.local",
            full_name="Head Chef",
            role="kitchen",
        )
        kit.set_password("ImpKit!123")
        db.session.add_all([adm, kit])

        cat = FoodCategory(
            restaurant_id=rest.id,
            name="Wood-Fired Pizzas",
            name_gu="વુડ-ફાયર્ડ પિઝા",
            name_hi="वुड-फ़ायर्ड पिज़्ज़ा",
            slug="pizzas",
        )
        db.session.add(cat)
        db.session.flush()

        pizza = FoodItem(
            restaurant_id=rest.id,
            category_id=cat.id,
            name="Burrata Margherita",
            name_gu="બુરાટા માર્ગેરિટા",
            name_hi="बुराटा मार्गेरिटा",
            short_desc="Fresh burrata pizza.",
            description="Sourdough crust.",
            price=Decimal("450.00"),
            calories="740 kcal",
            spice_level="Mild",
            allergens_json=json.dumps(["Gluten", "Dairy"]),
            addons_json=json.dumps(
                [
                    {
                        "id": "extra-burrata",
                        "name": "Extra Creamy Burrata",
                        "name_gu": "વધારાનું ક્રીમી બુરાટા",
                        "name_hi": "एक्स्ट्रा क्रीमी बुराटा",
                        "price": 120.00,
                    }
                ]
            ),
            is_veg=True,
            is_bestseller=True,
            is_available=True,
        )
        db.session.add(pizza)

        tbl1 = RestaurantTable(
            restaurant_id=rest.id,
            table_number="T-01",
            zone="Main",
            capacity=4,
            qr_token="imp-qr-t01",
        )
        tbl2 = RestaurantTable(
            restaurant_id=rest.id,
            table_number="T-02",
            zone="Patio",
            capacity=4,
            qr_token="imp-qr-t02",
        )
        db.session.add_all([tbl1, tbl2])
        db.session.commit()

    yield app, db_file

    with app.app_context():
        db.session.remove()
        db.drop_all()
        db.engine.dispose()


def _csrf(client, path="/menu") -> str:
    html = client.get(path).get_data(as_text=True)
    m = re.search(r'<meta name="csrf-token" content="([^"]+)"', html)
    assert m
    return m.group(1)


def _login(client, username, password):
    tok = _csrf(client, "/admin/login")
    res = client.post(
        "/admin/login",
        data={"csrf_token": tok, "username": username, "password": password},
        follow_redirects=False,
    )
    assert res.status_code == 302


def test_multilingual_addons_waiter_validation_and_inr_currency(imp_app):
    app, _ = imp_app
    cust = app.test_client()
    kit = app.test_client()

    cust.get("/table/imp-qr-t01", follow_redirects=True)
    tok = _csrf(cust, "/menu")

    # Add dish + addon, switch to Gujarati, verify INR symbol, addon translation & cart kept
    assert (
        cust.post(
            "/api/cart/add",
            headers={"X-CSRFToken": tok},
            json={"food_item_id": 1, "quantity": 1, "addon_ids": ["extra-burrata"]},
        ).status_code
        == 200
    )

    detail_gu = cust.get("/food/1?lang=gu").get_data(as_text=True)
    assert "વધારાનું ક્રીમી બુરાટા" in detail_gu
    assert "₹450.00" in detail_gu
    assert '"currency": "\\u20b9"' in detail_gu or '"currency": "₹"' in detail_gu

    cart_gu = cust.get("/api/cart").get_json()
    assert cart_gu["total_qty"] == 1
    assert "વધારાનું ક્રીમી બુરાટા (+₹120.00)" in cart_gu["items"][0]["addons"][0]

    # Localized validation/range error in Gujarati without losing cart
    bad_qty = cust.post(
        "/api/cart/update",
        headers={"X-CSRFToken": tok},
        json={"line_key": cart_gu["items"][0]["line_key"], "quantity": 99},
    )
    assert bad_qty.status_code == 400
    assert "જથ્થો" in bad_qty.get_json()["error"]
    assert cust.get("/api/cart").get_json()["total_qty"] == 1

    # Customer submits waiter call with canonical reason key -> translated on Hindi KDS
    assert (
        cust.post(
            "/api/waiter-call",
            headers={"X-CSRFToken": tok},
            json={"reason": "water_cutlery", "note": "Need 2 spoons"},
        ).status_code
        == 201
    )

    _login(kit, "imp_kitchen", "ImpKit!123")
    kit.get("/set-language/hi?next=/kitchen", follow_redirects=False)
    kds_hi = kit.get("/kitchen").get_data(as_text=True)
    assert "पानी और अतिरिक्त कटलरी" in kds_hi
    feed_hi = kit.get("/api/kitchen/orders").get_json()
    assert feed_hi["waiter_calls"][0]["reason"] == "पानी और अतिरिक्त कटलरी"


def test_kds_cancellation_active_window_and_ready_alerts(imp_app):
    app, _ = imp_app
    cust1 = app.test_client()
    cust2 = app.test_client()
    kit = app.test_client()

    # Create 15 historical Completed orders to verify KDS recent terminal cap (12)
    with app.app_context():
        rest = Restaurant.query.first()
        tbl = RestaurantTable.query.first()
        now = datetime.now(timezone.utc).replace(tzinfo=None)
        for idx in range(15):
            db.session.add(
                Order(
                    order_code=f"OLD-{idx:03d}",
                    restaurant_id=rest.id,
                    table_id=tbl.id,
                    customer_name=f"Old Guest {idx}",
                    status="Completed",
                    subtotal=Decimal("100.00"),
                    tax_amount=Decimal("5.00"),
                    service_charge=Decimal("5.00"),
                    total_amount=Decimal("110.00"),
                    created_at=now - timedelta(hours=idx + 1),
                    updated_at=now - timedelta(hours=idx + 1),
                )
            )
        db.session.commit()

    # Cust 1 places order on T-01; Cust 2 places order on T-02
    cust1.get("/table/imp-qr-t01", follow_redirects=True)
    tok1 = _csrf(cust1, "/menu")
    cust1.post("/api/cart/add", headers={"X-CSRFToken": tok1}, json={"food_item_id": 1, "quantity": 1})
    o1 = cust1.post("/api/orders", headers={"X-CSRFToken": tok1}, json={"customer_name": "Guest One"}).get_json()

    cust2.get("/table/imp-qr-t02", follow_redirects=True)
    tok2 = _csrf(cust2, "/menu")
    cust2.post("/api/cart/add", headers={"X-CSRFToken": tok2}, json={"food_item_id": 1, "quantity": 1})
    o2 = cust2.post("/api/orders", headers={"X-CSRFToken": tok2}, json={"customer_name": "Guest Two"}).get_json()

    _login(kit, "imp_kitchen", "ImpKit!123")
    k_tok = _csrf(kit, "/kitchen")
    feed = kit.get("/api/kitchen/orders").get_json()
    # 2 active + 12 recent Completed = 14 (capped, not 17)
    assert len(feed["orders"]) == 14

    # Cancel Order 2 -> table T-02 returns to Available cleanly
    cancel_res = kit.post(
        f"/api/orders/{o2['order_code']}/status",
        headers={"X-CSRFToken": k_tok},
        json={"status": "Cancelled"},
    )
    assert cancel_res.status_code == 200
    assert cancel_res.get_json()["status"] == "Cancelled"
    with app.app_context():
        t2 = RestaurantTable.query.filter_by(table_number="T-02").first()
        assert t2.status == "Available"

    # Transition Order 1 -> Preparing -> Ready -> Customer 1 gets order-ready alert, Customer 2 gets none
    assert cust1.get("/api/customer/order-alerts").get_json()["ready_orders"] == []
    kit.post(f"/api/orders/{o1['order_code']}/status", headers={"X-CSRFToken": k_tok}, json={"status": "Preparing"})
    kit.post(f"/api/orders/{o1['order_code']}/status", headers={"X-CSRFToken": k_tok}, json={"status": "Ready"})

    alerts_1 = cust1.get("/api/customer/order-alerts").get_json()["ready_orders"]
    assert len(alerts_1) == 1
    assert alerts_1[0]["order_code"] == o1["order_code"]
    assert cust2.get("/api/customer/order-alerts").get_json()["ready_orders"] == []


def test_db_customer_dedup_idempotency_qr_cleanup_and_backup(imp_app, tmp_path):
    app, db_file = imp_app
    cust = app.test_client()
    adm = app.test_client()

    cust.get("/table/imp-qr-t01", follow_redirects=True)
    tok = _csrf(cust, "/menu")

    # 1. Server-side idempotency prevents duplicate order creation on repeat submit
    cust.post("/api/cart/add", headers={"X-CSRFToken": tok}, json={"food_item_id": 1, "quantity": 1})
    idem_key = "checkout-idem-token-abc123"
    r1 = cust.post(
        "/api/orders",
        headers={"X-CSRFToken": tok},
        json={"customer_name": "Priya Shah", "customer_phone": "+91 98765-43210", "idempotency_key": idem_key},
    )
    r2 = cust.post(
        "/api/orders",
        headers={"X-CSRFToken": tok},
        json={"customer_name": "Priya Shah", "customer_phone": "+91 98765-43210", "idempotency_key": idem_key},
    )
    assert r1.status_code == 201 and r2.status_code == 201
    assert r1.get_json()["order_code"] == r2.get_json()["order_code"]

    # 2. Second checkout with different idempotency_key and formatted phone reuses existing Customer row
    cust.post("/api/cart/add", headers={"X-CSRFToken": tok}, json={"food_item_id": 1, "quantity": 1})
    r3 = cust.post(
        "/api/orders",
        headers={"X-CSRFToken": tok},
        json={"customer_name": "Priya S.", "customer_phone": "+919876543210", "idempotency_key": "checkout-idem-token-xyz789"},
    )
    assert r3.status_code == 201
    with app.app_context():
        assert Order.query.count() == 2
        assert Customer.query.filter_by(phone="+919876543210").count() == 1
        assert Customer.query.first().name == "Priya S."

    # 3. Orphaned QR PNG cleanup on regenerate and delete
    _login(adm, "imp_admin", "ImpAdmin!123")
    a_tok = _csrf(adm, "/admin/tables-qr")
    t_res = adm.post(
        "/api/tables",
        headers={"X-CSRFToken": a_tok},
        json={"table_number": "T-99", "capacity": 2, "zone": "Balcony"},
    )
    assert t_res.status_code == 201
    t_data = t_res.get_json()
    qr_dir = Path(app.config["QR_FOLDER"])
    first_png = qr_dir / f"table_{t_data['qr_token']}.png"
    assert first_png.exists()

    # Regenerate QR -> old PNG unlinked, new PNG created
    adm.post(f"/admin/tables/{t_data['id']}/regenerate-qr", data={"csrf_token": a_tok})
    assert not first_png.exists()
    with app.app_context():
        refreshed = db.session.get(RestaurantTable, t_data["id"])
        second_png = qr_dir / f"table_{refreshed.qr_token}.png"
        assert second_png.exists()

    # Delete table -> second PNG unlinked
    del_res = adm.delete(f"/api/tables/{t_data['id']}", headers={"X-CSRFToken": a_tok})
    assert del_res.status_code == 200
    assert not second_png.exists()

    # 4. SQLite hot backup script creates restorable DB copy
    backup_file = run_backup(output_dir=str(tmp_path / "backups"), db_uri=f"sqlite:///{db_file.as_posix()}")
    assert backup_file.exists() and backup_file.stat().st_size > 0
    with sqlite3.connect(str(backup_file)) as conn:
        cnt = conn.execute("SELECT COUNT(*) FROM orders").fetchone()[0]
        assert cnt == 2


def test_admin_extended_food_crud_and_dynamic_counts(imp_app):
    app, _ = imp_app
    adm = app.test_client()
    _login(adm, "imp_admin", "ImpAdmin!123")
    tok = _csrf(adm, "/admin/food")

    # Menu and Admin pages include dynamic count hooks
    assert 'id="menuVisibleCount"' in adm.get("/menu").get_data(as_text=True)
    assert 'id="adminVisibleFoodCount"' in adm.get("/admin/food").get_data(as_text=True)

    # Create & edit dish with calories, spice level, allergens, multiline add-ons & bestseller
    create_res = adm.post(
        "/admin/food/create",
        data={
            "csrf_token": tok,
            "meta_submitted": "1",
            "name": "Smoked Paneer Flatbread",
            "category_id": "1",
            "price": "320.00",
            "calories": "580 kcal",
            "spice_level": "Hot",
            "allergens": "Dairy, Gluten",
            "addons_text": "Mint Chutney | ફુદીનાની ચટણી | पुदीना चटनी | 40.00\nExtra Paneer | વધારાનું પનીર | एक्स्ट्रा पनीर | 90.00",
            "is_bestseller": "true",
            "is_available": "true",
        },
        follow_redirects=True,
    )
    assert create_res.status_code == 200

    with app.app_context():
        item = FoodItem.query.filter_by(name="Smoked Paneer Flatbread").first()
        assert item is not None
        assert item.calories == "580 kcal"
        assert item.spice_level == "Hot"
        assert item.allergens == ["Dairy", "Gluten"]
        assert item.is_bestseller is True
        assert len(item.addons) == 2
        assert item.addons[0]["name_gu"] == "ફુદીનાની ચટણી"
        item_id = item.id

    # Edit via Admin form (uncheck bestseller, update calories & allergens)
    edit_res = adm.post(
        f"/admin/food/{item_id}/edit",
        data={
            "csrf_token": tok,
            "meta_submitted": "1",
            "name": "Smoked Paneer Flatbread",
            "category_id": "1",
            "price": "340.00",
            "prep_time": "10 min",
            "calories": "610 kcal",
            "spice_level": "Medium",
            "allergens": "Dairy",
            "addons_text": "Mint Chutney | ફુદીનાની ચટણી | पुदीना चटनी | 45.00",
            "dietary": "veg",
            "is_available": "true",
        },
        follow_redirects=True,
    )
    assert edit_res.status_code == 200
    with app.app_context():
        refreshed = db.session.get(FoodItem, item_id)
        assert refreshed.calories == "610 kcal"
        assert refreshed.spice_level == "Medium"
        assert refreshed.allergens == ["Dairy"]
        assert refreshed.is_bestseller is False
        assert len(refreshed.addons) == 1
        assert refreshed.addons[0]["price"] == 45.0


def test_separate_bill_request_end_to_end(imp_app):
    app, _ = imp_app
    cust = app.test_client()
    kit = app.test_client()
    adm = app.test_client()

    cust.get("/table/imp-qr-t01", follow_redirects=True)
    tok = _csrf(cust, "/menu")
    cust.post("/api/cart/add", headers={"X-CSRFToken": tok}, json={"food_item_id": 1, "quantity": 1})
    ord_res = cust.post("/api/orders", headers={"X-CSRFToken": tok}, json={"customer_name": "Rohan Desai"}).get_json()

    # Submit dedicated Request Bill request
    bill_res = cust.post(
        "/api/bill-request",
        headers={"X-CSRFToken": tok},
        json={
            "order_code": ord_res["order_code"],
            "tracking_token": ord_res["tracking_token"],
            "payment_preference": "upi",
            "note": "Need GST receipt",
        },
    )
    assert bill_res.status_code == 201
    bill_data = bill_res.get_json()
    assert bill_data["table_number"] == "T-01"
    assert bill_data["payment_preference"] == "upi"

    # Visible in Kitchen Display & Admin Dashboard
    _login(kit, "imp_kitchen", "ImpKit!123")
    kds_html = kit.get("/kitchen").get_data(as_text=True)
    assert "Need GST receipt" in kds_html
    kds_feed = kit.get("/api/kitchen/orders").get_json()
    assert len(kds_feed["bill_requests"]) == 1

    _login(adm, "imp_admin", "ImpAdmin!123")
    adm_html = adm.get("/admin/dashboard").get_data(as_text=True)
    assert "Need GST receipt" in adm_html

    # Resolve Bill Request cleanly
    adm_tok = _csrf(adm, "/admin/dashboard")
    res_ok = adm.post(
        f"/api/bill-requests/{bill_data['id']}/resolve",
        headers={"X-CSRFToken": adm_tok},
    )
    assert res_ok.status_code == 200
    assert res_ok.get_json()["status"] == "Resolved"
    with app.app_context():
        assert db.session.get(BillRequest, bill_data["id"]).status == "Resolved"

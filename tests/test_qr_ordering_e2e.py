import re
from decimal import Decimal
from pathlib import Path
import pytest
from PIL import Image
from config import TestingConfig
from app import create_app
from app.extensions import db
from app.models import Admin, FoodCategory, FoodItem, Order, Restaurant, RestaurantTable, WaiterCall


@pytest.fixture()
def app_instance(tmp_path):
    class TempTestConfig(TestingConfig):
        QR_FOLDER = str(tmp_path / "qrcodes")
        UPLOAD_FOLDER = str(tmp_path / "uploads")

    app = create_app(TempTestConfig)
    with app.app_context():
        db.create_all()
        rest = Restaurant(
            name="Saffron & Ember Kitchen",
            tagline="Wood-Fired Bistro",
            tax_rate=Decimal("0.0500"),
            service_charge_rate=Decimal("0.0500"),
        )
        db.session.add(rest)
        db.session.flush()

        adm = Admin(
            restaurant_id=rest.id,
            username="admin_e2e",
            email="admin_e2e@test.local",
            full_name="Store Manager",
            role="admin",
        )
        adm.set_password("AdminE2E!123")

        chef = Admin(
            restaurant_id=rest.id,
            username="chef_e2e",
            email="chef_e2e@test.local",
            full_name="Head Chef",
            role="kitchen",
        )
        chef.set_password("ChefE2E!123")
        db.session.add_all([adm, chef])

        cat = FoodCategory(restaurant_id=rest.id, name="Mains", slug="mains")
        db.session.add(cat)
        db.session.flush()

        burger = FoodItem(
            restaurant_id=rest.id,
            category_id=cat.id,
            name="Wagyu Smash Burger",
            short_desc="Brioche double smash burger.",
            description="Served with fries.",
            price=Decimal("18.00"),
            is_veg=False,
            is_available=True,
        )
        pasta = FoodItem(
            restaurant_id=rest.id,
            category_id=cat.id,
            name="Truffle Tagliatelle",
            short_desc="Fresh truffle pasta.",
            description="Handmade pasta.",
            price=Decimal("22.00"),
            is_veg=True,
            is_available=True,
        )
        db.session.add_all([burger, pasta])
        db.session.commit()

    yield app

    with app.app_context():
        db.session.remove()
        db.drop_all()


def _csrf(client, path="/menu") -> str:
    html = client.get(path).get_data(as_text=True)
    m = re.search(r'<meta name="csrf-token" content="([^"]+)"', html)
    assert m, f"Missing CSRF token at {path}"
    return m.group(1)


def _login(client, username, password):
    token = _csrf(client, "/admin/login")
    res = client.post(
        "/admin/login",
        data={"csrf_token": token, "username": username, "password": password},
        follow_redirects=False,
    )
    assert res.status_code == 302


def test_complete_qr_ordering_flow_across_two_tables(app_instance):
    admin_client = app_instance.test_client()
    customer_t1 = app_instance.test_client()
    customer_t2 = app_instance.test_client()
    kitchen_client = app_instance.test_client()

    # 1. Admin creates two tables (T-01 and T-02) with unique QR codes
    _login(admin_client, "admin_e2e", "AdminE2E!123")
    adm_csrf = _csrf(admin_client, "/admin/tables-qr")

    r_t1 = admin_client.post(
        "/api/tables",
        headers={"X-CSRFToken": adm_csrf},
        json={"table_number": "T-01", "capacity": 2, "zone": "Window"},
    )
    r_t2 = admin_client.post(
        "/api/tables",
        headers={"X-CSRFToken": adm_csrf},
        json={"table_number": "T-02", "capacity": 4, "zone": "Patio"},
    )
    assert r_t1.status_code == 201
    assert r_t2.status_code == 201
    t1_data = r_t1.get_json()
    t2_data = r_t2.get_json()
    assert t1_data["qr_token"] != t2_data["qr_token"]

    # Verify both PNG QR files exist and are valid PNG images
    for qr_rel in (t1_data["qr_image_path"], t2_data["qr_image_path"]):
        qr_path = Path(app_instance.config["QR_FOLDER"]) / Path(qr_rel).name
        assert qr_path.exists()
        with Image.open(qr_path) as im:
            assert im.format == "PNG"
            assert im.size[0] > 100

    # 2. Customer 1 scans Table T-01 QR URL -> opens menu & auto-detects T-01
    scan_1 = customer_t1.get(f"/table/{t1_data['qr_token']}", follow_redirects=True)
    assert scan_1.status_code == 200
    html_1 = scan_1.get_data(as_text=True)
    assert "Table <span data-active-table>T-01</span>" in html_1
    assert "qrLanguageWelcomeModal" in html_1

    # Customer 2 scans Table T-02 QR URL -> opens menu & auto-detects T-02
    scan_2 = customer_t2.get(f"/table/{t2_data['qr_token']}", follow_redirects=True)
    assert scan_2.status_code == 200
    html_2 = scan_2.get_data(as_text=True)
    assert "Table <span data-active-table>T-02</span>" in html_2

    # 3. Customer 1 selects Burger (qty=2) and places Order #1
    csrf_1 = _csrf(customer_t1, "/menu")
    cart_1 = customer_t1.post(
        "/api/cart/add",
        headers={"X-CSRFToken": csrf_1},
        json={"food_item_id": 1, "quantity": 2},
    )
    assert cart_1.status_code == 200, cart_1.get_data(as_text=True)
    assert cart_1.get_json()["subtotal"] == 36.00

    ord_1_res = customer_t1.post(
        "/api/orders",
        headers={"X-CSRFToken": csrf_1},
        json={"customer_name": "Alice Table1", "notes": "No pickles", "payment_method": "counter_cash"},
    )
    assert ord_1_res.status_code == 201
    ord_1 = ord_1_res.get_json()
    assert ord_1["table_number"] == "T-01"
    assert ord_1["total_amount"] == 39.60  # 36.00 + 1.80 tax + 1.80 service

    # Customer 1 also triggers Call Waiter
    waiter_1 = customer_t1.post(
        "/api/waiter-call",
        headers={"X-CSRFToken": csrf_1},
        json={"reason": "Water refill & extra cutlery", "note": "2 glasses"},
    )
    assert waiter_1.status_code == 201
    assert waiter_1.get_json()["table_number"] == "T-01"

    # 4. Customer 2 selects Pasta (qty=1) and places Order #2
    csrf_2 = _csrf(customer_t2, "/menu")
    cart_2 = customer_t2.post(
        "/api/cart/add",
        headers={"X-CSRFToken": csrf_2},
        json={"food_item_id": 2, "quantity": 1},
    )
    assert cart_2.status_code == 200
    assert cart_2.get_json()["subtotal"] == 22.00

    ord_2_res = customer_t2.post(
        "/api/orders",
        headers={"X-CSRFToken": csrf_2},
        json={"customer_name": "Bob Table2", "notes": "Extra parmesan", "payment_method": "counter_card"},
    )
    assert ord_2_res.status_code == 201
    ord_2 = ord_2_res.get_json()
    assert ord_2["table_number"] == "T-02"
    assert ord_2["total_amount"] == 24.20

    # 5. Verify both orders & waiter call are actually persisted in the DB
    with app_instance.app_context():
        db_o1 = Order.query.filter_by(order_code=ord_1["order_code"]).first()
        db_o2 = Order.query.filter_by(order_code=ord_2["order_code"]).first()
        assert db_o1 is not None and db_o1.table.table_number == "T-01"
        assert db_o2 is not None and db_o2.table.table_number == "T-02"
        assert db_o1.items[0].item_name_snapshot == "Wagyu Smash Burger"
        assert db_o1.items[0].quantity == 2
        assert db_o2.items[0].item_name_snapshot == "Truffle Tagliatelle"
        assert WaiterCall.query.filter_by(table_id=db_o1.table_id, status="Open").count() == 1

    # 6. Kitchen dashboard receives both orders and the waiter call
    _login(kitchen_client, "chef_e2e", "ChefE2E!123")
    kds_html = kitchen_client.get("/kitchen").get_data(as_text=True)
    assert ord_1["order_code"] in kds_html
    assert ord_2["order_code"] in kds_html
    assert "T-01" in kds_html and "T-02" in kds_html

    kds_feed = kitchen_client.get("/api/kitchen/orders").get_json()
    feed_codes = {o["order_code"] for o in kds_feed["orders"]}
    assert ord_1["order_code"] in feed_codes
    assert ord_2["order_code"] in feed_codes
    assert any(c["table_number"] == "T-01" for c in kds_feed["waiter_calls"])

    # 7. Kitchen advances statuses and resolves waiter call -> Customers see live status
    kds_csrf = _csrf(kitchen_client, "/kitchen")
    assert kitchen_client.post(
        f"/api/orders/{ord_1['order_code']}/status",
        headers={"X-CSRFToken": kds_csrf},
        json={"status": "Preparing"},
    ).status_code == 200
    assert kitchen_client.post(
        f"/api/orders/{ord_1['order_code']}/status",
        headers={"X-CSRFToken": kds_csrf},
        json={"status": "Ready"},
    ).status_code == 200
    assert kitchen_client.post(
        f"/api/orders/{ord_2['order_code']}/status",
        headers={"X-CSRFToken": kds_csrf},
        json={"status": "Preparing"},
    ).status_code == 200

    call_id = kds_feed["waiter_calls"][0]["id"]
    assert kitchen_client.post(
        f"/api/waiter-calls/{call_id}/resolve",
        headers={"X-CSRFToken": kds_csrf},
    ).status_code == 200
    with app_instance.app_context():
        assert db.session.get(WaiterCall, call_id).status == "Resolved"

    # Customer 1 & Customer 2 see live status on API & Track Order page
    live_1 = customer_t1.get(f"/api/orders/{ord_1['order_code']}").get_json()
    live_2 = customer_t2.get(f"/api/orders/{ord_2['order_code']}").get_json()
    assert live_1["status"] == "Ready"
    assert live_2["status"] == "Preparing"

    track_1_html = customer_t1.get(f"/track-order?code={ord_1['order_code']}").get_data(as_text=True)
    assert 'data-current-status="Ready"' in track_1_html
    track_2_html = customer_t2.get(f"/track-order?code={ord_2['order_code']}").get_data(as_text=True)
    assert 'data-current-status="Preparing"' in track_2_html

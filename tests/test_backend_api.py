import json
import re
from decimal import Decimal
from pathlib import Path
import pytest
from sqlalchemy import inspect
from config import TestingConfig
from app import create_app
from app.extensions import db
from app.models import (
    Admin,
    Customer,
    FoodCategory,
    FoodItem,
    Order,
    OrderItem,
    Payment,
    Restaurant,
    RestaurantTable,
    Review,
)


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
            tagline="Test Bistro",
            tax_rate=Decimal("0.0500"),
            service_charge_rate=Decimal("0.0500"),
        )
        db.session.add(rest)
        db.session.flush()

        admin_user = Admin(
            restaurant_id=rest.id,
            username="manager",
            email="manager@test.local",
            full_name="Store Manager",
            role="admin",
        )
        admin_user.set_password("AdminSecret!99")

        kitchen_user = Admin(
            restaurant_id=rest.id,
            username="chef",
            email="chef@test.local",
            full_name="Head Chef",
            role="kitchen",
        )
        kitchen_user.set_password("KitchenSecret!99")
        db.session.add_all([admin_user, kitchen_user])

        cat = FoodCategory(restaurant_id=rest.id, name="Wood-Fired Pizzas", slug="pizzas")
        db.session.add(cat)
        db.session.flush()

        pizza = FoodItem(
            restaurant_id=rest.id,
            category_id=cat.id,
            name="Burrata Margherita",
            short_desc="Creamy burrata pizza.",
            description="Full description.",
            price=Decimal("20.00"),
            addons_json=json.dumps([{"id": "truffle", "name": "Truffle Oil", "price": 2.50}]),
            is_veg=True,
            is_available=True,
        )
        sold_out = FoodItem(
            restaurant_id=rest.id,
            category_id=cat.id,
            name="Sold Out Special",
            short_desc="Unavailable",
            description="Unavailable",
            price=Decimal("15.00"),
            is_veg=False,
            is_available=False,
        )
        db.session.add_all([pizza, sold_out])

        tbl = RestaurantTable(
            restaurant_id=rest.id,
            table_number="T-01",
            zone="Main Dining",
            capacity=4,
            qr_token="qr-token-t01",
        )
        db.session.add(tbl)
        db.session.commit()

        yield app
        db.session.remove()
        db.drop_all()


@pytest.fixture()
def client(app_instance):
    return app_instance.test_client()


def get_csrf(client, path="/menu") -> str:
    html = client.get(path).get_data(as_text=True)
    match = re.search(r'<meta name="csrf-token" content="([^"]+)"', html)
    assert match, f"CSRF token missing on {path}"
    return match.group(1)


def login_as(client, username, password):
    token = get_csrf(client, "/admin/login")
    return client.post(
        "/admin/login",
        data={"csrf_token": token, "username": username, "password": password},
        follow_redirects=False,
    )


def test_all_required_tables_created(app_instance):
    inspector = inspect(db.engine)
    table_names = set(inspector.get_table_names())
    required = {
        "admins",
        "restaurants",
        "tables",
        "food_categories",
        "food_items",
        "customers",
        "orders",
        "order_items",
        "payments",
        "reviews",
        "waiter_calls",
    }
    assert required.issubset(table_names)


def test_password_hashing_and_role_access_control(client, app_instance):
    # Passwords must be hashed, never plaintext
    admin = Admin.query.filter_by(username="manager").first()
    assert admin.password_hash != "AdminSecret!99"
    assert admin.password_hash.startswith("$argon2id$")
    assert admin.check_password("AdminSecret!99")
    assert not admin.check_password("WrongPassword")

    # Unauthenticated access blocked
    assert client.get("/admin/dashboard").status_code == 302
    assert client.get("/kitchen").status_code == 302
    assert client.get("/api/tables").status_code == 401

    # CSRF rejection when token omitted on POST
    csrf_fail = client.post("/api/cart/add", json={"food_item_id": 1, "quantity": 1})
    assert csrf_fail.status_code == 400

    # Kitchen user can access /kitchen, but is blocked from /admin and /api/food
    resp = login_as(client, "chef", "KitchenSecret!99")
    assert resp.status_code == 302
    assert client.get("/kitchen").status_code == 200
    assert client.get("/admin/dashboard").status_code == 302
    token = get_csrf(client, "/kitchen")
    api_forbidden = client.post(
        "/api/food",
        headers={"X-CSRFToken": token},
        json={"name": "Unauthorized", "category_id": 1, "price": "10.00"},
    )
    assert api_forbidden.status_code == 403


def test_food_crud_and_validation(client, app_instance):
    login_as(client, "manager", "AdminSecret!99")
    token = get_csrf(client, "/admin/food")

    # Create category
    cat_res = client.post(
        "/admin/categories",
        data={"csrf_token": token, "name": "Artisan Desserts", "description": "Sweet finishes"},
        follow_redirects=True,
    )
    assert cat_res.status_code == 200
    assert FoodCategory.query.filter_by(name="Artisan Desserts").first() is not None

    # Invalid negative price rejected by API
    bad_food = client.post(
        "/api/food",
        headers={"X-CSRFToken": token},
        json={"name": "Bad Price Dish", "category_id": 1, "price": "-5.00"},
    )
    assert bad_food.status_code == 400

    # Create valid food item via API
    good_food = client.post(
        "/api/food",
        headers={"X-CSRFToken": token},
        json={"name": "Truffle Tart", "category_id": 1, "price": "14.25", "is_veg": True},
    )
    assert good_food.status_code == 201
    new_id = good_food.get_json()["id"]

    # Update via API
    upd = client.put(
        f"/api/food/{new_id}",
        headers={"X-CSRFToken": token},
        json={"price": "16.00", "is_available": False},
    )
    assert upd.status_code == 200
    assert upd.get_json()["price"] == 16.0

    # Delete unused food item
    deleted = client.delete(f"/api/food/{new_id}", headers={"X-CSRFToken": token})
    assert deleted.status_code == 200
    assert db.session.get(FoodItem, new_id) is None


def test_table_management_and_qr_png_generation(client, app_instance):
    login_as(client, "manager", "AdminSecret!99")
    token = get_csrf(client, "/admin/tables-qr")

    res = client.post(
        "/api/tables",
        headers={"X-CSRFToken": token},
        json={"table_number": "T-09", "capacity": 6, "zone": "Patio"},
    )
    assert res.status_code == 201
    payload = res.get_json()
    assert payload["table_number"] == "T-09"
    qr_file = Path(app_instance.config["QR_FOLDER"]) / f"table_{payload['qr_token']}.png"
    assert qr_file.exists()
    assert qr_file.stat().st_size > 100

    # Scanning the generated QR token binds table and redirects to /menu
    scan = client.get(f"/table/{payload['qr_token']}")
    assert scan.status_code == 302
    assert "/menu" in scan.headers["Location"]

    # Invalid QR token returns 404
    assert client.get("/table/nonexistent-token").status_code == 404


def test_cart_order_bill_calculation_status_payment_and_review(client, app_instance):
    token = get_csrf(client, "/menu")

    # Cannot add sold-out item (id=2)
    sold_out_resp = client.post(
        "/api/cart/add",
        headers={"X-CSRFToken": token},
        json={"food_item_id": 2, "quantity": 1},
    )
    assert sold_out_resp.status_code == 400

    # Add 2x Burrata Margherita ($20.00) + Truffle Oil ($2.50) => $22.50 * 2 = $45.00
    add_resp = client.post(
        "/api/cart/add",
        headers={"X-CSRFToken": token},
        json={"food_item_id": 1, "quantity": 2, "addon_ids": ["truffle"], "note": "Well done"},
    )
    assert add_resp.status_code == 200
    cart_json = add_resp.get_json()
    assert cart_json["subtotal"] == 45.00
    assert cart_json["tax_amount"] == 2.25
    assert cart_json["service_charge"] == 2.25
    assert cart_json["total_amount"] == 49.50

    # Place atomic order
    order_resp = client.post(
        "/api/orders",
        headers={"X-CSRFToken": token},
        json={"customer_name": "Jordan Lee", "notes": "Extra napkins", "payment_method": "counter_cash"},
    )
    assert order_resp.status_code == 201
    order_data = order_resp.get_json()
    code = order_data["order_code"]
    assert order_data["status"] == "Pending"
    assert order_data["payment_status"] == "Pending Counter"
    assert order_data["total_amount"] == 49.50

    # Cart should be empty after order placement
    assert client.get("/api/cart").get_json()["total_qty"] == 0

    # Empty cart checkout rejected
    empty_order = client.post(
        "/api/orders",
        headers={"X-CSRFToken": token},
        json={"customer_name": "Jordan Lee"},
    )
    assert empty_order.status_code == 400

    # Waiter call created by customer
    waiter_resp = client.post(
        "/api/waiter-call",
        headers={"X-CSRFToken": token},
        json={"reason": "Water refill"},
    )
    assert waiter_resp.status_code == 201

    # Review submitted & duplicate prevented
    rev_resp = client.post(
        "/api/reviews",
        headers={"X-CSRFToken": token},
        json={"order_code": code, "rating": 5, "comment": "Fantastic burrata!"},
    )
    assert rev_resp.status_code == 201
    dup_rev = client.post(
        "/api/reviews",
        headers={"X-CSRFToken": token},
        json={"order_code": code, "rating": 4, "comment": "Second try"},
    )
    assert dup_rev.status_code == 409

    # Staff status updates: invalid jump rejected, valid sequence succeeds
    login_as(client, "chef", "KitchenSecret!99")
    staff_token = get_csrf(client, "/kitchen")

    bad_jump = client.post(
        f"/api/orders/{code}/status",
        headers={"X-CSRFToken": staff_token},
        json={"status": "Completed"},
    )
    assert bad_jump.status_code == 400

    for st in ("Preparing", "Ready", "Completed"):
        ok_step = client.post(
            f"/api/orders/{code}/status",
            headers={"X-CSRFToken": staff_token},
            json={"status": st},
        )
        assert ok_step.status_code == 200
        assert ok_step.get_json()["status"] == st

    # Admin verifies counter payment & exports sales report
    client.get("/admin/logout")
    login_as(client, "manager", "AdminSecret!99")
    adm_token = get_csrf(client, "/admin/dashboard")
    settle = client.post(
        f"/admin/orders/{code}/settle-payment",
        data={"csrf_token": adm_token, "payment_method": "counter_cash", "transaction_ref": "CASH-101"},
        follow_redirects=True,
    )
    assert settle.status_code == 200

    order_row = Order.query.filter_by(order_code=code).first()
    assert order_row.payment.status == "Paid"
    assert order_row.payment.transaction_ref == "CASH-101"

    csv_res = client.get("/admin/reports/export.csv")
    assert csv_res.status_code == 200
    assert code in csv_res.get_data(as_text=True)

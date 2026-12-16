import io
import re
from decimal import Decimal
from unittest.mock import patch
import pytest
from sqlalchemy.exc import OperationalError
from config import TestingConfig
from app import create_app
from app.extensions import db
from app.models import Admin, Customer, FoodCategory, FoodItem, Order, Restaurant, RestaurantTable


@pytest.fixture()
def sec_app(tmp_path):
    class TempSecConfig(TestingConfig):
        QR_FOLDER = str(tmp_path / "qrcodes")
        UPLOAD_FOLDER = str(tmp_path / "uploads")

    app = create_app(TempSecConfig)
    with app.app_context():
        db.create_all()
        rest = Restaurant(name="Saffron & Ember Kitchen", tagline="Test")
        db.session.add(rest)
        db.session.flush()

        adm = Admin(
            restaurant_id=rest.id,
            username="sec_admin",
            email="sec@test.local",
            full_name="Security Admin",
            role="admin",
            is_active=True,
        )
        adm.set_password("StrongSec!123")

        disabled_adm = Admin(
            restaurant_id=rest.id,
            username="disabled_admin",
            email="dis@test.local",
            full_name="Disabled",
            role="admin",
            is_active=False,
        )
        disabled_adm.set_password("StrongSec!123")
        db.session.add_all([adm, disabled_adm])

        cat = FoodCategory(restaurant_id=rest.id, name="Pizzas", slug="pizzas")
        db.session.add(cat)
        db.session.flush()

        dish = FoodItem(
            restaurant_id=rest.id,
            category_id=cat.id,
            name="Margherita",
            short_desc="Classic",
            description="Classic",
            price=Decimal("15.00"),
            is_available=True,
        )
        db.session.add(dish)

        tbl = RestaurantTable(
            restaurant_id=rest.id,
            table_number="T-10",
            zone="Main",
            capacity=4,
            qr_token="sec-qr-t10",
        )
        db.session.add(tbl)
        db.session.commit()

    yield app

    with app.app_context():
        db.session.remove()
        db.drop_all()


def _csrf(client, path="/menu") -> str:
    html = client.get(path).get_data(as_text=True)
    m = re.search(r'<meta name="csrf-token" content="([^"]+)"', html)
    assert m
    return m.group(1)


def _login(client, username="sec_admin", password="StrongSec!123"):
    tok = _csrf(client, "/admin/login")
    return client.post(
        "/admin/login",
        data={"csrf_token": tok, "username": username, "password": password},
        follow_redirects=False,
    )


def test_security_open_redirect_inactive_user_and_xss_escaping(sec_app):
    client = sec_app.test_client()

    # Inactive user cannot sign in
    tok = _csrf(client, "/admin/login")
    bad_login = client.post(
        "/admin/login",
        data={"csrf_token": tok, "username": "disabled_admin", "password": "StrongSec!123"},
        follow_redirects=True,
    )
    assert bad_login.status_code == 200
    assert "Invalid username/email or password." in bad_login.get_data(as_text=True)

    # Open redirect attempt is ignored and stays local
    tok = _csrf(client, "/admin/login")
    redir = client.post(
        "/admin/login?next=https://evil.example/phish",
        data={"csrf_token": tok, "username": "sec_admin", "password": "StrongSec!123"},
        follow_redirects=False,
    )
    assert redir.status_code == 302
    assert "evil.example" not in redir.headers["Location"]
    assert redir.headers["Location"].endswith("/admin/dashboard")

    # XSS & SQLi payload in dish name is safely stored and HTML-escaped on menu
    adm_tok = _csrf(client, "/admin/food")
    xss_name = "<script>alert(1)</script>'; DROP TABLE orders;--"
    create = client.post(
        "/api/food",
        headers={"X-CSRFToken": adm_tok},
        json={"name": xss_name, "category_id": 1, "price": "12.00"},
    )
    assert create.status_code == 201
    menu_html = client.get("/menu").get_data(as_text=True)
    assert "<script>alert(1)</script>" not in menu_html
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in menu_html


def test_invalid_inputs_and_upload_validation(sec_app):
    client = sec_app.test_client()
    _login(client)
    tok = _csrf(client, "/admin/food")

    # Invalid prices including NaN, Infinity, bool, negative, zero
    for bad_price in ("NaN", "Infinity", "-Infinity", True, "0.00", "-10.50", "100000.00", "abc"):
        res = client.post(
            "/api/food",
            headers={"X-CSRFToken": tok},
            json={"name": "Invalid Price Dish", "category_id": 1, "price": bad_price},
        )
        assert res.status_code == 400, f"Accepted invalid price: {bad_price}"

    # Disallowed upload file extension rejected cleanly
    bad_upload = client.post(
        "/admin/food/create",
        data={
            "csrf_token": tok,
            "name": "Upload Test Dish",
            "category_id": "1",
            "price": "12.50",
            "image": (io.BytesIO(b"not-an-image"), "payload.php"),
        },
        content_type="multipart/form-data",
        follow_redirects=True,
    )
    assert bad_upload.status_code == 200
    assert "Unsupported image format" in bad_upload.get_data(as_text=True)

    # Cart invalid quantities
    cust = sec_app.test_client()
    cust_tok = _csrf(cust, "/menu")
    assert cust.post(
        "/api/cart/add",
        headers={"X-CSRFToken": cust_tok},
        json={"food_item_id": 1, "quantity": True},
    ).status_code == 400
    assert cust.post(
        "/api/cart/add",
        headers={"X-CSRFToken": cust_tok},
        json={"food_item_id": 1, "quantity": 99},
    ).status_code == 400

    # Add valid item, then mark unavailable before checkout -> checkout must fail cleanly
    assert cust.post(
        "/api/cart/add",
        headers={"X-CSRFToken": cust_tok},
        json={"food_item_id": 1, "quantity": 1},
    ).status_code == 200
    assert client.put(
        "/api/food/1",
        headers={"X-CSRFToken": tok},
        json={"is_available": False},
    ).status_code == 200
    checkout = cust.post(
        "/api/orders",
        headers={"X-CSRFToken": cust_tok},
        json={"customer_name": "Guest One"},
    )
    assert checkout.status_code == 400
    assert "no longer available" in checkout.get_json()["error"]


def test_database_failure_triggers_rollback_and_clean_500_json(sec_app):
    cust = sec_app.test_client()
    cust.get("/table/sec-qr-t10", follow_redirects=True)
    tok = _csrf(cust, "/menu")
    assert cust.post(
        "/api/cart/add",
        headers={"X-CSRFToken": tok},
        json={"food_item_id": 1, "quantity": 1},
    ).status_code == 200

    # Simulate database commit failure during order creation
    with patch.object(db.session, "commit", side_effect=OperationalError("stmt", {}, Exception("DB down"))):
        resp = cust.post(
            "/api/orders",
            headers={"X-CSRFToken": tok},
            json={"customer_name": "DB Failure Guest"},
        )
        assert resp.status_code == 500
        assert "A database error occurred" in resp.get_json()["error"]

    # Verify rollback left zero partial orders or customers
    with sec_app.app_context():
        assert Order.query.count() == 0
        assert Customer.query.count() == 0

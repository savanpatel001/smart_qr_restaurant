import re
from decimal import Decimal
import pytest
from config import TestingConfig
from app import create_app
from app.extensions import db
from app.models import Admin, FoodCategory, FoodItem, Restaurant, RestaurantTable


@pytest.fixture()
def app_ctx(tmp_path):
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
            username="admin_test",
            email="admin@test.local",
            full_name="Test Manager",
            role="admin",
        )
        adm.set_password("StrongPass!123")
        db.session.add(adm)

        cat = FoodCategory(restaurant_id=rest.id, name="Wood-Fired Pizzas", slug="pizzas")
        db.session.add(cat)
        db.session.flush()

        item = FoodItem(
            restaurant_id=rest.id,
            category_id=cat.id,
            name="Neapolitan Burrata Margherita",
            short_desc="Fresh burrata & basil.",
            description="Sourdough pizza.",
            price=Decimal("18.50"),
            image_path="images/dish-pizza.jpg",
            is_bestseller=True,
            is_available=True,
        )
        db.session.add(item)

        tbl = RestaurantTable(
            restaurant_id=rest.id,
            table_number="T-01",
            zone="Main Dining",
            capacity=4,
            qr_token="test-qr-01",
        )
        db.session.add(tbl)
        db.session.commit()

        yield app
        db.session.remove()
        db.drop_all()


@pytest.fixture()
def client(app_ctx):
    return app_ctx.test_client()


def _extract_csrf(html: str) -> str:
    match = re.search(r'<meta name="csrf-token" content="([^"]+)"', html)
    assert match, "CSRF meta token not found"
    return match.group(1)


def test_all_eleven_pages_render_for_authenticated_admin(client):
    login_page = client.get("/admin/login").get_data(as_text=True)
    token = _extract_csrf(login_page)
    resp = client.post(
        "/admin/login",
        data={"csrf_token": token, "username": "admin_test", "password": "StrongPass!123"},
        follow_redirects=True,
    )
    assert resp.status_code == 200

    pages_and_markers = [
        ("/", "Saffron &amp; Ember Kitchen"),
        ("/menu", "Digital Menu"),
        ("/food/1", "Neapolitan Burrata Margherita"),
        ("/cart", "Your Dining Tray"),
        ("/track-order", "No active orders found yet"),
        ("/kitchen", "Kitchen Display System (KDS)"),
        ("/admin/dashboard", "Operations Overview"),
        ("/admin/food", "Menu Catalog"),
        ("/admin/tables-qr", "Restaurant Floor Tables"),
        ("/admin/reports", "Daily Revenue Trend"),
    ]
    for path, marker in pages_and_markers:
        r = client.get(path)
        assert r.status_code == 200, f"Failed rendering {path}"
        assert marker in r.get_data(as_text=True)

    # Login page redirects authenticated admin cleanly to dashboard
    assert client.get("/admin/login").status_code == 302


def test_unknown_food_item_returns_404(client):
    response = client.get("/food/9999")
    assert response.status_code == 404
    assert "Page Not Found" in response.get_data(as_text=True)


def test_static_assets_resolve(client):
    assert client.get("/static/css/style.css").status_code == 200
    assert client.get("/static/js/app.js").status_code == 200
    assert client.get("/static/images/hero-dining.jpg").status_code == 200
    assert client.get("/static/images/dish-pizza.jpg").status_code == 200

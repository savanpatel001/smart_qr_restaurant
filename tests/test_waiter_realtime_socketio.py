from decimal import Decimal
import json
import re
import pytest

from config import TestingConfig
from app import create_app
from app.extensions import db, socketio
from app.models import Admin, FoodCategory, FoodItem, Restaurant, RestaurantTable, WaiterCall


@pytest.fixture()
def rt_app(tmp_path):
    class TempRTConfig(TestingConfig):
        QR_FOLDER = str(tmp_path / "qrcodes")
        UPLOAD_FOLDER = str(tmp_path / "uploads")

    app = create_app(TempRTConfig)
    with app.app_context():
        db.create_all()
        rest_a = Restaurant(name="Venue Alpha", tagline="A")
        rest_b = Restaurant(name="Venue Beta", tagline="B")
        db.session.add_all([rest_a, rest_b])
        db.session.flush()

        w_a = Admin(
            restaurant_id=rest_a.id,
            username="waiter_a",
            email="wa@test.local",
            full_name="Waiter Alpha",
            role="waiter",
            permissions_json=json.dumps(["waiter_ops", "table_status"]),
        )
        w_a.set_password("WaiterAlpha!1")

        w_b = Admin(
            restaurant_id=rest_b.id,
            username="waiter_b",
            email="wb@test.local",
            full_name="Waiter Beta",
            role="waiter",
            permissions_json=json.dumps(["waiter_ops", "table_status"]),
        )
        w_b.set_password("WaiterBeta!1")

        k_a = Admin(
            restaurant_id=rest_a.id,
            username="kitchen_a",
            email="ka@test.local",
            full_name="Chef Alpha",
            role="kitchen",
            permissions_json=json.dumps(["kitchen_ops"]),
        )
        k_a.set_password("KitchenAlpha!1")

        m_a = Admin(
            restaurant_id=rest_a.id,
            username="mgr_a",
            email="ma@test.local",
            full_name="Manager Alpha",
            role="manager",
            permissions_json=json.dumps(list(Admin.ALL_PERMISSIONS)),
        )
        m_a.set_password("ManagerAlpha!1")

        k_b = Admin(
            restaurant_id=rest_b.id,
            username="kitchen_b",
            email="kb@test.local",
            full_name="Chef Beta",
            role="kitchen",
            permissions_json=json.dumps(["kitchen_ops"]),
        )
        k_b.set_password("KitchenBeta!1")

        db.session.add_all([w_a, w_b, k_a, k_b, m_a])
        db.session.flush()

        cat_a = FoodCategory(restaurant_id=rest_a.id, name="Pizzas", slug="pizzas")
        db.session.add(cat_a)
        db.session.flush()

        dish_a = FoodItem(
            restaurant_id=rest_a.id,
            category_id=cat_a.id,
            name="Wood-Fired Margherita",
            short_desc="Classic margherita.",
            description="Fresh basil and mozzarella.",
            price=Decimal("320.00"),
            is_available=True,
        )
        db.session.add(dish_a)

        t_a04 = RestaurantTable(restaurant_id=rest_a.id, table_number="T-04", zone="Patio", capacity=4, qr_token="rt-qr-a04")
        t_b01 = RestaurantTable(restaurant_id=rest_b.id, table_number="B-01", zone="Main", capacity=4, qr_token="rt-qr-b01")
        db.session.add_all([t_a04, t_b01])
        db.session.commit()

    yield app

    with app.app_context():
        db.session.remove()
        db.drop_all()
        db.engine.dispose()


def _csrf(client, path="/menu") -> str:
    html = client.get(path).get_data(as_text=True)
    m = re.search(r'<meta name="csrf-token" content="([^"]+)"', html)
    assert m
    return m.group(1)


def _login(client, portal_path, username, password):
    tok = _csrf(client, portal_path)
    res = client.post(
        portal_path,
        data={"csrf_token": tok, "username": username, "password": password},
        follow_redirects=False,
    )
    assert res.status_code == 302


def test_socketio_auth_and_restaurant_isolation(rt_app):
    anon_http = rt_app.test_client()
    kit_http = rt_app.test_client()
    w_a_http = rt_app.test_client()
    w_b_http = rt_app.test_client()
    mgr_a_http = rt_app.test_client()

    # 1. Anonymous & kitchen HTTP sessions are rejected from Socket.IO waiter/manager rooms
    anon_sio = socketio.test_client(rt_app, flask_test_client=anon_http)
    assert not anon_sio.is_connected()

    _login(kit_http, "/staff/login", "kitchen_a", "KitchenAlpha!1")
    kit_sio = socketio.test_client(rt_app, flask_test_client=kit_http)
    assert not kit_sio.is_connected()
    assert kit_http.get("/waiter/api/feed").status_code == 403

    # 2. Authorized Waiter A, Waiter B, Manager A connect cleanly
    _login(w_a_http, "/staff/login", "waiter_a", "WaiterAlpha!1")
    _login(w_b_http, "/staff/login", "waiter_b", "WaiterBeta!1")
    _login(mgr_a_http, "/manager/login", "mgr_a", "ManagerAlpha!1")

    sio_wa = socketio.test_client(rt_app, flask_test_client=w_a_http)
    sio_wb = socketio.test_client(rt_app, flask_test_client=w_b_http)
    sio_ma = socketio.test_client(rt_app, flask_test_client=mgr_a_http)
    assert sio_wa.is_connected() and sio_wb.is_connected() and sio_ma.is_connected()

    # Clear initial queue
    sio_wa.get_received()
    sio_wb.get_received()
    sio_ma.get_received()

    # 3. Customer on Table T-04 (Restaurant A) clicks Call Waiter
    cust_a = rt_app.test_client()
    cust_a.get("/table/rt-qr-a04", follow_redirects=True)
    c_tok = _csrf(cust_a, "/menu")
    res = cust_a.post(
        "/api/waiter-call",
        headers={"X-CSRFToken": c_tok},
        json={"reason": "water_cutlery", "note": "Need 2 chilled glasses"},
    )
    assert res.status_code == 201
    call_id = res.get_json()["id"]

    # Waiter A and Manager A receive new_waiter_request; Waiter B receives NOTHING!
    ev_wa = sio_wa.get_received()
    ev_wb = sio_wb.get_received()
    ev_ma = sio_ma.get_received()

    new_wa = [e for e in ev_wa if e["name"] == "new_waiter_request"]
    assert len(new_wa) == 1
    assert new_wa[0]["args"][0]["id"] == call_id
    assert new_wa[0]["args"][0]["table_number"] == "T-04"
    assert new_wa[0]["args"][0]["status"] == "Open"
    assert [e for e in ev_wb if e["name"] == "new_waiter_request"] == []
    assert any(e["name"] == "manager_notification" for e in ev_ma)

    # 4. Status transitions Accepted -> In Progress -> Resolved emit live updates, IDOR blocked for Waiter B
    wb_tok = _csrf(w_b_http, "/waiter")
    assert (
        w_b_http.post(
            f"/api/waiter-calls/{call_id}/status",
            headers={"X-CSRFToken": wb_tok},
            json={"status": "Accepted"},
        ).status_code
        == 404
    )

    wa_tok = _csrf(w_a_http, "/waiter")
    for st in ("Accepted", "In Progress", "Resolved"):
        upd = w_a_http.post(
            f"/api/waiter-calls/{call_id}/status",
            headers={"X-CSRFToken": wa_tok},
            json={"status": st},
        )
        assert upd.status_code == 200
        assert upd.get_json()["status"] == st

    status_events = [e for e in sio_wa.get_received() if e["name"] == "waiter_request_status_updated"]
    assert [e["args"][0]["status"] for e in status_events] == ["Accepted", "In Progress", "Resolved"]

    # Authoritative snapshot /waiter/api/feed shows Resolved call removed cleanly
    assert w_a_http.get("/waiter/api/feed").get_json()["waiter_calls"] == []


def test_socketio_kitchen_namespace_auth_and_live_orders(rt_app):
    anon_http = rt_app.test_client()
    w_a_http = rt_app.test_client()
    kit_a_http = rt_app.test_client()
    kit_b_http = rt_app.test_client()
    cust_a = rt_app.test_client()

    # 1. Anonymous & Waiter accounts CANNOT connect to /kitchen Socket.IO namespace
    assert not socketio.test_client(rt_app, namespace="/kitchen", flask_test_client=anon_http).is_connected(namespace="/kitchen")

    _login(w_a_http, "/staff/login", "waiter_a", "WaiterAlpha!1")
    assert not socketio.test_client(rt_app, namespace="/kitchen", flask_test_client=w_a_http).is_connected(namespace="/kitchen")
    w_tok = _csrf(w_a_http, "/waiter")
    assert w_a_http.post("/kitchen/api/sound", headers={"X-CSRFToken": w_tok}).status_code == 403

    # 2. Authorized Kitchen A & Kitchen B connect strictly to their own restaurant rooms on /kitchen
    _login(kit_a_http, "/staff/login", "kitchen_a", "KitchenAlpha!1")
    _login(kit_b_http, "/staff/login", "kitchen_b", "KitchenBeta!1")
    sio_ka = socketio.test_client(rt_app, namespace="/kitchen", flask_test_client=kit_a_http)
    sio_kb = socketio.test_client(rt_app, namespace="/kitchen", flask_test_client=kit_b_http)
    assert sio_ka.is_connected(namespace="/kitchen") and sio_kb.is_connected(namespace="/kitchen")
    sio_ka.get_received(namespace="/kitchen")
    sio_kb.get_received(namespace="/kitchen")

    # 3. Customer places order at Table T-04 (Restaurant A) -> Kitchen A receives new_kitchen_order, Kitchen B receives NOTHING
    cust_a.get("/table/rt-qr-a04", follow_redirects=True)
    c_tok = _csrf(cust_a, "/menu")
    assert cust_a.post("/api/cart/add", headers={"X-CSRFToken": c_tok}, json={"food_item_id": 1, "quantity": 1}).status_code == 200
    ord_res = cust_a.post(
        "/api/orders",
        headers={"X-CSRFToken": c_tok},
        json={"customer_name": "KDS Guest", "notes": "Extra crispy", "payment_method": "counter_cash"},
    )
    assert ord_res.status_code == 201
    order_code = ord_res.get_json()["order_code"]

    ev_ka = sio_ka.get_received(namespace="/kitchen")
    ev_kb = sio_kb.get_received(namespace="/kitchen")
    new_orders = [e for e in ev_ka if e["name"] == "new_kitchen_order"]
    assert len(new_orders) == 1
    assert new_orders[0]["args"][0]["order_code"] == order_code
    assert new_orders[0]["args"][0]["table_number"] == "T-04"
    assert [e for e in ev_kb if e["name"] == "new_kitchen_order"] == []

    # 4. Kitchen advances order Preparing -> Ready -> emits kitchen_order_status_updated across /kitchen room
    k_tok = _csrf(kit_a_http, "/kitchen")
    for st in ("Preparing", "Ready"):
        assert (
            kit_a_http.post(
                f"/api/orders/{order_code}/status",
                headers={"X-CSRFToken": k_tok},
                json={"status": st},
            ).status_code
            == 200
        )
    upd_events = [e for e in sio_ka.get_received(namespace="/kitchen") if e["name"] == "kitchen_order_status_updated"]
    assert [e["args"][0]["status"] for e in upd_events] == ["Preparing", "Ready"]

    # Sound preference toggle works for Kitchen staff
    snd = kit_a_http.post("/kitchen/api/sound", headers={"X-CSRFToken": k_tok})
    assert snd.status_code == 200 and snd.get_json()["sound_enabled"] is False

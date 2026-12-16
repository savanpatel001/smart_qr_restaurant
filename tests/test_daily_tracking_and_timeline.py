from datetime import date, datetime, timedelta, timezone
from decimal import Decimal

import pytest
from sqlalchemy import inspect

from config import TestingConfig
from app import create_app
from app.extensions import db, socketio
from app.models import (
    Admin,
    AuditLog,
    BillRequest,
    CustomerRequest,
    FoodCategory,
    FoodItem,
    ManagerNotification,
    Order,
    OrderItem,
    Payment,
    Restaurant,
    RestaurantTable,
    StaffLoginHistory,
    WaiterCall,
)
from app.services import build_order_timeline, compute_daily_dashboard_metrics
from app.utils.timezone import (
    business_date_utc_bounds,
    current_business_date,
    format_local_datetime,
    utc_to_local,
)


def _ist_to_utc_naive(y: int, m: int, d: int, hh: int, mm: int, ss: int = 0) -> datetime:
    ist_tz = timezone(timedelta(hours=5, minutes=30))
    return datetime(y, m, d, hh, mm, ss, tzinfo=ist_tz).astimezone(timezone.utc).replace(tzinfo=None)


@pytest.fixture()
def daily_app(tmp_path):
    db_file = tmp_path / "daily_tracking.db"

    class DailyConfig(TestingConfig):
        QR_FOLDER = str(tmp_path / "qrcodes")
        UPLOAD_FOLDER = str(tmp_path / "uploads")
        SQLALCHEMY_DATABASE_URI = f"sqlite:///{db_file.as_posix()}"
        WTF_CSRF_ENABLED = False

    app = create_app(DailyConfig)
    with app.app_context():
        db.create_all()
        rest = Restaurant(
            name="Midnight Spice",
            currency_symbol="₹",
            timezone="Asia/Kolkata",
            is_active=True,
        )
        db.session.add(rest)
        db.session.flush()

        mgr = Admin(
            restaurant_id=rest.id,
            username="mgr_daily",
            email="mgr@midnight.local",
            full_name="Midnight Manager",
            role="manager",
            is_active=True,
        )
        mgr.set_password("ManagerDaily!99")

        kit = Admin(
            restaurant_id=rest.id,
            username="kit_daily",
            email="kit@midnight.local",
            full_name="Midnight Chef",
            role="kitchen",
            is_active=True,
        )
        kit.set_password("KitchenDaily!99")

        table = RestaurantTable(
            restaurant_id=rest.id,
            table_number="T-01",
            capacity=4,
            zone="Main",
            qr_token="tbl_daily_01",
            is_active=True,
        )
        cat = FoodCategory(restaurant_id=rest.id, name="Thali", slug="thali", display_order=1)
        db.session.add_all([mgr, kit, table, cat])
        db.session.flush()

        dish = FoodItem(
            restaurant_id=rest.id,
            category_id=cat.id,
            name="Gujarati Thali",
            description="Classic festive platter.",
            price=Decimal("250.00"),
            is_veg=True,
            is_available=True,
        )
        db.session.add(dish)
        db.session.commit()

    yield app, DailyConfig

    with app.app_context():
        db.session.remove()
        db.engine.dispose()


def test_asia_kolkata_timezone_midnight_rollover_and_carryover_orders(daily_app):
    app, DailyConfig = daily_app

    # 2026-12-02 23:55 IST (18:25 UTC) vs 2026-12-03 00:05 IST (18:35 UTC)
    pre_midnight_utc = _ist_to_utc_naive(2026, 12, 2, 23, 55, 0)
    post_midnight_utc = _ist_to_utc_naive(2026, 12, 3, 0, 5, 0)
    assert pre_midnight_utc.date() == post_midnight_utc.date() == date(2026, 12, 2)  # same UTC date!
    assert current_business_date("Asia/Kolkata", pre_midnight_utc) == date(2026, 12, 2)
    assert current_business_date("Asia/Kolkata", post_midnight_utc) == date(2026, 12, 3)

    s_utc, e_utc = business_date_utc_bounds(date(2026, 12, 3), "Asia/Kolkata")
    assert s_utc == _ist_to_utc_naive(2026, 12, 3, 0, 0, 0)
    assert e_utc == _ist_to_utc_naive(2026, 12, 4, 0, 0, 0)
    assert format_local_datetime(pre_midnight_utc, "Asia/Kolkata").startswith("2026-12-02 11:55")
    assert utc_to_local(post_midnight_utc, "Asia/Kolkata").strftime("%Y-%m-%d %H:%M") == "2026-12-03 00:05"

    with app.app_context():
        rest = Restaurant.query.first()
        tbl = RestaurantTable.query.first()
        dish = FoodItem.query.first()

        # Pre-midnight Completed + Paid order
        o1 = Order(
            order_code="ORD-PRE-01",
            restaurant_id=rest.id,
            table_id=tbl.id,
            customer_name="Pre Guest 1",
            status="Completed",
            subtotal=Decimal("250.00"),
            tax_amount=Decimal("12.50"),
            service_charge=Decimal("12.50"),
            total_amount=Decimal("275.00"),
            created_at=pre_midnight_utc,
            accepted_at=pre_midnight_utc + timedelta(minutes=1),
            preparing_at=pre_midnight_utc + timedelta(minutes=1),
            ready_at=pre_midnight_utc + timedelta(minutes=3),
            completed_at=pre_midnight_utc + timedelta(minutes=4),
        )
        # Pre-midnight Pending order (must carry over untouched!)
        o2 = Order(
            order_code="ORD-PRE-PEND",
            restaurant_id=rest.id,
            table_id=tbl.id,
            customer_name="Carryover Guest",
            status="Pending",
            subtotal=Decimal("250.00"),
            tax_amount=Decimal("12.50"),
            service_charge=Decimal("12.50"),
            total_amount=Decimal("275.00"),
            created_at=pre_midnight_utc,
        )
        # Pre-midnight Cancelled order
        o3 = Order(
            order_code="ORD-PRE-CANC",
            restaurant_id=rest.id,
            table_id=tbl.id,
            customer_name="Cancel Guest",
            status="Cancelled",
            subtotal=Decimal("250.00"),
            tax_amount=Decimal("12.50"),
            service_charge=Decimal("12.50"),
            total_amount=Decimal("275.00"),
            created_at=pre_midnight_utc,
            cancelled_at=pre_midnight_utc + timedelta(minutes=2),
        )
        db.session.add_all([o1, o2, o3])
        db.session.flush()

        for ord_obj in (o1, o2, o3):
            db.session.add(
                OrderItem(
                    order_id=ord_obj.id,
                    food_item_id=dish.id,
                    item_name_snapshot=dish.name,
                    unit_price_snapshot=dish.price,
                    quantity=1,
                    line_total=dish.price,
                )
            )
        db.session.add(
            Payment(
                order_id=o1.id,
                payment_method="upi",
                amount=o1.total_amount,
                status="Paid",
                transaction_ref="PRE-TXN-1",
                created_at=pre_midnight_utc,
                paid_at=pre_midnight_utc + timedelta(minutes=1),
            )
        )
        db.session.add(WaiterCall(restaurant_id=rest.id, table_id=tbl.id, reason="water_cutlery", created_at=pre_midnight_utc))
        db.session.add(BillRequest(restaurant_id=rest.id, table_id=tbl.id, order_id=o1.id, created_at=pre_midnight_utc))
        db.session.add(
            CustomerRequest(
                restaurant_id=rest.id,
                table_id=tbl.id,
                request_type="complaint",
                subject="Late water",
                created_at=pre_midnight_utc,
            )
        )
        db.session.commit()

        # Before midnight IST (23:59 IST on 2026-12-02) -> counts all pre-midnight activity
        before_stats = compute_daily_dashboard_metrics(rest, currency="₹", now_utc=_ist_to_utc_naive(2026, 12, 2, 23, 59, 0))
        assert before_stats["business_date"] == "2026-12-02"
        assert before_stats["today_orders"] == 3
        assert before_stats["completed_today"] == 1
        assert before_stats["pending_today"] == 1
        assert before_stats["cancelled_today"] == 1
        assert before_stats["today_revenue_num"] == 550.0  # o1 + o2 (excludes cancelled o3)
        assert before_stats["payments_today"] == 1
        assert before_stats["waiter_calls_today"] == 1
        assert before_stats["customer_requests_today"] == 1
        assert before_stats["complaints_today"] == 1

        # Immediately after midnight IST (00:05 IST on 2026-12-03) -> ALL 9 counters auto-reset to ZERO!
        after_stats = compute_daily_dashboard_metrics(rest, currency="₹", now_utc=post_midnight_utc)
        assert after_stats["business_date"] == "2026-12-03"
        assert after_stats["today_orders"] == 0
        assert after_stats["today_revenue_num"] == 0.0
        assert after_stats["completed_today"] == 0
        assert after_stats["pending_today"] == 0
        assert after_stats["cancelled_today"] == 0
        assert after_stats["payments_today"] == 0
        assert after_stats["customer_requests_today"] == 0
        assert after_stats["waiter_calls_today"] == 0
        assert after_stats["complaints_today"] == 0
        # Carryover pre-midnight pending order is NEVER deleted or reset!
        assert after_stats["carryover_pending"] == 1
        assert Order.query.filter_by(order_code="ORD-PRE-PEND").first().status == "Pending"

        # Add one new order on 2026-12-03 00:10 IST
        o4 = Order(
            order_code="ORD-POST-01",
            restaurant_id=rest.id,
            table_id=tbl.id,
            customer_name="Post Guest",
            status="Pending",
            subtotal=Decimal("250.00"),
            tax_amount=Decimal("12.50"),
            service_charge=Decimal("12.50"),
            total_amount=Decimal("275.00"),
            created_at=_ist_to_utc_naive(2026, 12, 3, 0, 10, 0),
        )
        db.session.add(o4)
        db.session.flush()
        db.session.add(
            OrderItem(
                order_id=o4.id,
                food_item_id=dish.id,
                item_name_snapshot=dish.name,
                unit_price_snapshot=dish.price,
                quantity=1,
                line_total=dish.price,
            )
        )
        db.session.commit()

        after_new_stats = compute_daily_dashboard_metrics(rest, currency="₹", now_utc=_ist_to_utc_naive(2026, 12, 3, 0, 12, 0))
        assert after_new_stats["today_orders"] == 1
        assert after_new_stats["pending_today"] == 1
        assert after_new_stats["carryover_pending"] == 1
        assert Order.query.count() == 4  # All historical records preserved

    # Verify persistence across full app/engine restart on the same SQLite DB
    with app.app_context():
        db.session.remove()
        db.engine.dispose()

    restarted_app = create_app(DailyConfig)
    with restarted_app.app_context():
        assert Order.query.count() == 4
        assert Order.query.filter_by(order_code="ORD-PRE-01").first().status == "Completed"
        mgr_client = restarted_app.test_client()
        assert mgr_client.post("/manager/login", data={"username": "mgr_daily", "password": "ManagerDaily!99"}).status_code == 302

        # Historical date report for 2026-12-02 (pre-midnight IST) + CSV export
        rep_day = mgr_client.get("/manager/reports?period=date&date=2026-12-02").get_data(as_text=True)
        assert "550.00" in rep_day

        rep_custom = mgr_client.get("/manager/reports?period=custom&start_date=2026-12-02&end_date=2026-12-03").get_data(as_text=True)
        assert "825.00" in rep_custom  # 3 active/completed orders (275 * 3)

        csv_res = mgr_client.get("/manager/reports/export?period=date&date=2026-12-02")
        assert csv_res.status_code == 200
        csv_txt = csv_res.get_data(as_text=True)
        assert "ORD-PRE-01" in csv_txt
        assert "ORD-POST-01" not in csv_txt
        assert "Order Time (IST)" in csv_txt

        db.session.remove()
        db.engine.dispose()


def test_order_timeline_durations_and_realtime_manager_dashboard(daily_app):
    app, _ = daily_app
    cust = app.test_client()
    kit = app.test_client()
    mgr = app.test_client()

    # Log in kitchen & manager + connect manager Socket.IO client
    assert kit.post("/kitchen/login", data={"username": "kit_daily", "password": "KitchenDaily!99"}).status_code == 302
    assert mgr.post("/manager/login", data={"username": "mgr_daily", "password": "ManagerDaily!99"}).status_code == 302

    sio_mgr = socketio.test_client(app, flask_test_client=mgr)
    assert sio_mgr.is_connected()
    sio_mgr.emit("join_manager_center")
    sio_mgr.get_received()  # clear join ack

    # Customer scans QR, adds dish, places order
    assert cust.get("/?qr=tbl_daily_01").status_code == 200
    assert cust.post("/api/cart/add", json={"food_item_id": 1, "quantity": 1}).status_code == 200
    ord_res = cust.post(
        "/api/orders",
        json={"customer_name": "Timeline Guest", "payment_method": "counter_cash", "idempotency_key": "tl-idem-1"},
    )
    assert ord_res.status_code == 201
    order_code = ord_res.get_json()["order_code"]

    # Socket.IO receives manager_dashboard_update automatically on new order
    events = [ev["name"] for ev in sio_mgr.get_received()]
    assert "manager_dashboard_update" in events

    # Unreached milestones MUST show '—' and never invent timestamps
    tl_pending = mgr.get(f"/manager/orders/{order_code}/timeline?format=json").get_json()
    assert tl_pending["prep_duration"] == "—"
    assert tl_pending["total_duration"] == "—"
    assert tl_pending["food_ready_time"] == "—"

    # Kitchen transitions Preparing -> Ready -> Waiter/Staff marks Served -> Manager settles Payment & Completed
    assert kit.post(f"/api/orders/{order_code}/status", json={"status": "Preparing"}).status_code == 200
    assert kit.post(f"/api/orders/{order_code}/status", json={"status": "Ready"}).status_code == 200
    assert kit.post(f"/api/orders/{order_code}/served").status_code == 200
    assert mgr.post(f"/manager/payments/{order_code}/settle", data={"payment_method": "counter_cash"}).status_code in (200, 302)

    events_after = [ev["name"] for ev in sio_mgr.get_received()]
    assert "manager_dashboard_update" in events_after

    with app.app_context():
        o = Order.query.filter_by(order_code=order_code).first()
        assert o.accepted_at is not None
        assert o.preparing_at is not None
        assert o.ready_at is not None
        assert o.served_at is not None
        assert o.completed_at is not None
        assert o.payment.paid_at is not None
        tl_done = build_order_timeline(o, tz_name="Asia/Kolkata")
        assert tl_done["prep_duration"] != "—"
        assert tl_done["total_duration"] != "—"
        assert "IST" in tl_done["completion_time"]

    # Timeline HTML & Live daily-stats API return accurate data
    assert mgr.get(f"/manager/orders/{order_code}/timeline").status_code == 200
    stats_api = mgr.get("/manager/api/daily-stats").get_json()
    assert stats_api["daily_stats"]["today_orders"] == 1
    assert stats_api["daily_stats"]["completed_today"] == 1
    assert stats_api["daily_stats"]["payments_today"] == 1
    assert stats_api["recent_orders"][0]["order_code"] == order_code

    sio_mgr.disconnect()


def test_main_dashboard_today_only_and_history_reports_pagination_filters(daily_app):
    app, _ = daily_app
    mgr = app.test_client()
    kit = app.test_client()
    cust = app.test_client()

    today_ist = current_business_date("Asia/Kolkata")
    yest_ist = today_ist - timedelta(days=1)
    days_15_ist = today_ist - timedelta(days=15)

    today_utc = _ist_to_utc_naive(today_ist.year, today_ist.month, today_ist.day, 10, 0, 0)
    yest_utc = _ist_to_utc_naive(yest_ist.year, yest_ist.month, yest_ist.day, 15, 0, 0)
    old15_utc = _ist_to_utc_naive(days_15_ist.year, days_15_ist.month, days_15_ist.day, 14, 0, 0)

    with app.app_context():
        rest = Restaurant.query.first()
        tbl = RestaurantTable.query.first()
        dish = FoodItem.query.first()
        rest_id, tbl_id, dish_id, dish_name, dish_price = rest.id, tbl.id, dish.id, dish.name, dish.price
        kit_user = Admin.query.filter_by(username="kit_daily").first()

        # Verify key performance indexes exist in schema
        insp = inspect(db.engine)
        order_indexes = {ix["name"] for ix in insp.get_indexes("orders")}
        pay_indexes = {ix["name"] for ix in insp.get_indexes("payments")}
        login_indexes = {ix["name"] for ix in insp.get_indexes("staff_login_history")}
        assert {"idx_orders_rest_created", "idx_orders_rest_status_created"}.issubset(order_indexes)
        assert {"idx_payments_created_at", "idx_payments_status_paid_at", "idx_payments_txn_ref"}.issubset(pay_indexes)
        assert {"idx_login_rest_created", "idx_login_rest_user_created"}.issubset(login_indexes)

        def _make_order(code: str, guest: str, stamp: datetime, status: str, txn: str):
            o = Order(
                order_code=code,
                restaurant_id=rest_id,
                table_id=tbl_id,
                customer_name=guest,
                status=status,
                subtotal=Decimal("250.00"),
                tax_amount=Decimal("12.50"),
                service_charge=Decimal("12.50"),
                total_amount=Decimal("275.00"),
                created_at=stamp,
                completed_at=(stamp + timedelta(minutes=12)) if status == "Completed" else None,
            )
            db.session.add(o)
            db.session.flush()
            db.session.add(
                OrderItem(
                    order_id=o.id,
                    food_item_id=dish_id,
                    item_name_snapshot=dish_name,
                    unit_price_snapshot=dish_price,
                    quantity=1,
                    line_total=dish_price,
                )
            )
            db.session.add(
                Payment(
                    order_id=o.id,
                    payment_method="upi",
                    amount=o.total_amount,
                    status="Paid",
                    transaction_ref=txn,
                    created_at=stamp,
                    paid_at=stamp + timedelta(minutes=2),
                )
            )
            return o

        _make_order("ORD-OLD-15D", "Old15 Guest", old15_utc, "Completed", "TXN-15D-MATCH")
        _make_order("ORD-YEST-01", "Yesterday Guest", yest_utc, "Completed", "TXN-YEST-MATCH")
        _make_order("ORD-TODAY-01", "Today Guest 1", today_utc, "Preparing", "TXN-TODAY-1")
        _make_order("ORD-TODAY-02", "Today Guest 2", today_utc + timedelta(minutes=5), "Completed", "TXN-TODAY-2")

        db.session.add(
            CustomerRequest(
                restaurant_id=rest.id,
                table_id=tbl.id,
                customer_name="Yesterday Complainant",
                request_type="complaint",
                subject="Yesterday Old Issue",
                status="Resolved",
                created_at=yest_utc,
                resolved_at=yest_utc + timedelta(minutes=5),
            )
        )
        db.session.add(
            CustomerRequest(
                restaurant_id=rest.id,
                table_id=tbl.id,
                customer_name="Today Complainant",
                request_type="complaint",
                subject="Today Active Issue",
                status="New",
                created_at=today_utc,
            )
        )
        db.session.add(
            ManagerNotification(
                restaurant_id=rest.id,
                event_type="new_order",
                priority="normal",
                title="YESTERDAY_NOTIF_HIDDEN",
                created_at=yest_utc,
            )
        )
        db.session.add(
            ManagerNotification(
                restaurant_id=rest.id,
                event_type="new_order",
                priority="high",
                title="TODAY_NOTIF_VISIBLE",
                created_at=today_utc,
            )
        )
        db.session.add(
            AuditLog(
                restaurant_id=rest.id,
                actor_id=kit_user.id,
                actor_username="kit_daily",
                actor_role="kitchen",
                action="KITCHEN_STATUS_CHANGE",
                target_type="order",
                target_id="ORD-YEST-01",
                created_at=yest_utc,
            )
        )
        db.session.add(
            StaffLoginHistory(
                restaurant_id=rest.id,
                admin_id=kit_user.id,
                username_attempted="kit_daily",
                role="kitchen",
                success=True,
                failure_reason="ok",
                ip_address="127.0.0.1",
                created_at=yest_utc,
            )
        )
        db.session.commit()

    # Role access checks on /manager/history
    assert cust.get("/manager/history").status_code == 302
    assert kit.post("/kitchen/login", data={"username": "kit_daily", "password": "KitchenDaily!99"}).status_code == 302
    assert kit.get("/manager/history").status_code == 403

    # Log in manager and inspect Main Dashboard -> MUST ONLY show today's activity!
    assert mgr.post("/manager/login", data={"username": "mgr_daily", "password": "ManagerDaily!99"}).status_code == 302
    dash_html = mgr.get("/manager/dashboard").get_data(as_text=True)
    assert "ORD-TODAY-01" in dash_html and "ORD-TODAY-02" in dash_html
    assert "ORD-YEST-01" not in dash_html
    assert "ORD-OLD-15D" not in dash_html
    assert "Today Active Issue" in dash_html
    assert "Yesterday Old Issue" not in dash_html
    assert "TODAY_NOTIF_VISIBLE" in dash_html
    assert "YESTERDAY_NOTIF_HIDDEN" not in dash_html
    assert "Kitchen Status (Today)" in dash_html
    assert "Waiter &amp; Floor Status" in dash_html

    api_dash = mgr.get("/manager/api/daily-stats").get_json()
    api_codes = {o["order_code"] for o in api_dash["recent_orders"]}
    assert api_codes == {"ORD-TODAY-02", "ORD-TODAY-01"}
    assert api_dash["daily_stats"]["today_orders"] == 2
    assert api_dash["kitchen_status"]["preparing"] == 1

    # History & Reports tabs, date presets, search, and pagination
    hist_today = mgr.get("/manager/history?tab=orders&period=today").get_data(as_text=True)
    assert "ORD-TODAY-01" in hist_today and "ORD-YEST-01" not in hist_today

    hist_yest = mgr.get("/manager/history?tab=orders&period=yesterday").get_data(as_text=True)
    assert "ORD-YEST-01" in hist_yest and "ORD-TODAY-01" not in hist_yest

    hist_7d = mgr.get("/manager/history?tab=orders&period=weekly").get_data(as_text=True)
    assert "ORD-YEST-01" in hist_7d and "ORD-OLD-15D" not in hist_7d

    hist_30d = mgr.get("/manager/history?tab=orders&period=last30").get_data(as_text=True)
    assert "ORD-OLD-15D" in hist_30d and "ORD-YEST-01" in hist_30d and "ORD-TODAY-01" in hist_30d

    hist_custom = mgr.get(
        f"/manager/history?tab=orders&period=custom&start_date={days_15_ist.isoformat()}&end_date={yest_ist.isoformat()}"
    ).get_data(as_text=True)
    assert "ORD-OLD-15D" in hist_custom and "ORD-YEST-01" in hist_custom and "ORD-TODAY-01" not in hist_custom

    # Payment search by transaction reference
    pay_search = mgr.get("/manager/history?tab=payments&period=last30&q=TXN-15D-MATCH").get_data(as_text=True)
    assert "TXN-15D-MATCH" in pay_search and "TXN-TODAY-1" not in pay_search

    # Customer request history, staff activity search, login history search, sales tab
    req_hist = mgr.get("/manager/history?tab=requests&period=yesterday").get_data(as_text=True)
    assert "Yesterday Old Issue" in req_hist

    act_hist = mgr.get("/manager/history?tab=staff_activity&period=yesterday&q=kit_daily").get_data(as_text=True)
    assert "KITCHEN_STATUS_CHANGE" in act_hist

    login_hist = mgr.get("/manager/history?tab=login_history&period=yesterday&q=kit_daily").get_data(as_text=True)
    assert "kit_daily" in login_hist

    sales_hist = mgr.get("/manager/history?tab=sales&period=last30").get_data(as_text=True)
    assert "Daily Business Date Breakdown" in sales_hist

    # DB Pagination across multiple pages (per_page=5 across 6 orders in full-range test, or check orders? Wait: we use per_page=5 minimum -> add 2 more orders or check pagination with 6 total)
    with app.app_context():
        for idx in range(3, 6):
            _make_order(f"ORD-PG-{idx}", f"Page Guest {idx}", today_utc + timedelta(minutes=10 + idx), "Completed", f"TXN-PG-{idx}")
        db.session.commit()

    page1 = mgr.get("/manager/history?tab=orders&period=all&per_page=5&page=1").get_data(as_text=True)
    page2 = mgr.get("/manager/history?tab=orders&period=all&per_page=5&page=2").get_data(as_text=True)
    assert "Page <strong>1</strong> of <strong>2</strong>" in page1
    assert "ORD-PG-5" in page1 and "ORD-OLD-15D" not in page1
    assert "ORD-OLD-15D" in page2 and "ORD-PG-5" not in page2

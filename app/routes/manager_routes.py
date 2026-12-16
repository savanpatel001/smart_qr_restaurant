import csv
import hashlib
import hmac
import io
import json
import os
import re
import secrets
import time
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path

from flask import (
    Blueprint,
    Response,
    current_app,
    flash,
    jsonify,
    redirect,
    render_template,
    request,
    url_for,
)
from sqlalchemy import func, text

from app.extensions import db
from app.i18n import format_currency_locale, format_date_locale, get_locale, t, translate_waiter_reason
from app.models import (
    Admin,
    AuditLog,
    BillRequest,
    Customer,
    CustomerRequest,
    FoodCategory,
    FoodItem,
    InventoryItem,
    ManagerNotification,
    Order,
    OrderItem,
    Payment,
    PaymentSplit,
    PaymentStatusHistory,
    RestaurantPaymentSetting,
    RestaurantTable,
    Review,
    StaffLoginHistory,
    WaiterCall,
)
from app.realtime import (
    emit_kitchen_order_status_updated,
    emit_manager_dashboard_update,
    emit_waiter_request_status_updated,
    serialize_customer_request_for_staff,
    serialize_kitchen_order,
)
from app.routes.auth_routes import authenticate_portal_login
from app.services import (
    build_order_timeline,
    check_and_emit_low_inventory,
    compute_daily_dashboard_metrics,
    compute_sales_report,
    create_order_transaction,
    emit_manager_notification,
    get_restaurant_display_dict,
    sync_delayed_order_notifications,
)
from app.utils.auth import (
    get_current_staff,
    get_staff_restaurant,
    login_staff,
    logout_staff,
    manager_required,
    permission_required,
    record_audit_log,
    validate_manager_password_strength,
)
from app.utils.billing import ALLOWED_TABLE_STATUSES, is_valid_status_transition, quantize_money
from app.utils.qr_helper import build_table_qr_url, generate_table_qr, get_public_base_url, remove_qr_image
from app.utils.receipt_pdf import build_receipt_pdf
from app.utils.timezone import (
    DEFAULT_TIMEZONE,
    business_date_utc_bounds,
    current_business_date,
    format_local_datetime,
    resolve_report_period,
    utc_to_local,
)
from app.utils.upi_payment import (
    build_upi_links,
    encrypt_gateway_secret,
    generate_upi_qr_data_url,
    generate_upi_txn_ref,
    get_or_create_payment_settings,
    is_valid_upi_vpa,
    parse_other_payment_methods,
    record_payment_status_change,
    record_split_payment_leg,
    resolve_restaurant_gateway_config,
)
from app.utils.validators import (
    ValidationError,
    clean_text,
    parse_addons_text,
    parse_allergens,
    save_validated_image,
    slugify,
    validate_bool,
    validate_positive_int,
    validate_price,
)

manager_bp = Blueprint("manager", __name__, url_prefix="/manager")


def _utcnow():
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _manager_ctx(restaurant) -> dict:
    unread_notifs = 0
    open_requests = 0
    open_waiter = 0
    open_bills = 0
    low_stock = 0
    if restaurant:
        unread_notifs = ManagerNotification.query.filter_by(restaurant_id=restaurant.id, is_read=False).count()
        open_requests = CustomerRequest.query.filter(
            CustomerRequest.restaurant_id == restaurant.id,
            CustomerRequest.status.in_(["New", "Assigned", "In Progress"]),
        ).count()
        open_waiter = WaiterCall.query.filter_by(restaurant_id=restaurant.id, status="Open").count()
        open_bills = BillRequest.query.filter_by(restaurant_id=restaurant.id, status="Open").count()
        low_stock = (
            InventoryItem.query.filter(
                InventoryItem.restaurant_id == restaurant.id,
                InventoryItem.is_active.is_(True),
                InventoryItem.current_stock <= InventoryItem.reorder_level,
            ).count()
        )
    return {
        "restaurant": get_restaurant_display_dict(restaurant),
        "restaurant_obj": restaurant,
        "unread_notifications_count": unread_notifs,
        "open_requests_count": open_requests,
        "open_waiter_count": open_waiter,
        "open_bills_count": open_bills,
        "low_stock_count": low_stock,
        "current_staff": get_current_staff(),
    }


def _csv_safe(val) -> str:
    s = str(val or "")
    if s and s[0] in ("=", "+", "-", "@"):
        return "'" + s
    return s


# ---------- Private Manager Authentication ----------
@manager_bp.route("/login", methods=["GET", "POST"])
def login():
    return authenticate_portal_login(
        allow_roles={"manager", "admin"},
        template_name="manager/login.html",
        active_page="manager_login",
        legacy_admin=False,
    )


@manager_bp.route("/logout")
def logout():
    staff = get_current_staff()
    if staff is not None:
        record_audit_log("MANAGER_LOGOUT", "staff", str(staff.id), actor=staff, commit=True)
    logout_staff()
    flash(t("common.signed_out"), "info")
    return redirect(url_for("manager.login"))


@manager_bp.route("/change-password", methods=["GET", "POST"])
@manager_required
def change_password():
    staff = get_current_staff()
    restaurant = get_staff_restaurant()
    error = None
    if request.method == "POST":
        current_pwd = request.form.get("current_password") or ""
        new_pwd = request.form.get("new_password") or ""
        confirm_pwd = request.form.get("confirm_password") or ""
        if not staff.check_password(current_pwd):
            error = t("errors.invalid_current_password")
        elif new_pwd != confirm_pwd:
            error = t("errors.password_mismatch")
        else:
            ok, msg = validate_manager_password_strength(new_pwd)
            if not ok:
                error = msg
            else:
                staff.set_password(new_pwd)
                staff.must_change_password = False
                staff.session_version = int(staff.session_version or 1) + 1
                db.session.commit()
                login_staff(staff, portal="manager")
                db.session.commit()
                record_audit_log("MANAGER_PASSWORD_CHANGED", "staff", str(staff.id), commit=True)
                flash(t("auth.password_updated"), "success")
                return redirect(url_for("manager.dashboard"))
    return render_template(
        "auth/change_password.html",
        restaurant=get_restaurant_display_dict(restaurant),
        staff=staff,
        manager_mode=True,
        error=error,
    )


# ---------- Dashboard & Global Search ----------
def _build_today_operations_snapshot(restaurant, currency: str, daily_stats: dict | None = None) -> dict:
    """Load strictly today's bounded dashboard items (max 5-8 rows) without scanning historical records."""
    tz_name = (getattr(restaurant, "timezone", None) or DEFAULT_TIMEZONE) if restaurant else DEFAULT_TIMEZONE
    if daily_stats is None:
        daily_stats = compute_daily_dashboard_metrics(restaurant, currency=currency)
    staff_kpis = {"total": 0, "active": 0, "inactive": 0, "kitchen": 0, "waiter": 0}
    kitchen_status = {
        "pending": daily_stats.get("kitchen_pending_today", 0),
        "preparing": daily_stats.get("kitchen_preparing_today", 0),
        "ready": daily_stats.get("kitchen_ready_today", 0),
        "active_orders": daily_stats.get("pending_today", 0),
        "carryover": daily_stats.get("carryover_pending", 0),
        "active_accounts": 0,
        "total_accounts": 0,
    }
    waiter_status = {
        "open_calls": daily_stats.get("open_waiter_calls_now", 0),
        "calls_today": daily_stats.get("waiter_calls_today", 0),
        "open_bills": daily_stats.get("open_bill_requests_now", 0),
        "occupied_tables": 0,
        "total_tables": 0,
        "active_accounts": 0,
        "total_accounts": 0,
    }
    if not restaurant:
        return {
            "daily_stats": daily_stats,
            "orders": [],
            "tables": [],
            "occupied_count": 0,
            "notifications": [],
            "customer_requests": [],
            "waiter_calls": [],
            "bill_requests": [],
            "staff_kpis": staff_kpis,
            "kitchen_status": kitchen_status,
            "waiter_status": waiter_status,
            "hourly_sales": [],
            "tz_name": tz_name,
        }

    biz_date = current_business_date(tz_name)
    start_utc, end_utc = business_date_utc_bounds(biz_date, tz_name=tz_name)

    today_all_orders = (
        Order.query.filter(
            Order.restaurant_id == restaurant.id,
            Order.created_at >= start_utc,
            Order.created_at < end_utc,
        )
        .order_by(Order.created_at.desc())
        .all()
    )
    orders = today_all_orders[:8]
    # Build real-DB hourly sales chart for current IST business day (zero fake data)
    slots = [
        ("00-08", range(0, 8)),
        ("08-11", range(8, 11)),
        ("11-14", range(11, 14)),
        ("14-17", range(14, 17)),
        ("17-20", range(17, 20)),
        ("20-23", range(20, 23)),
        ("23-24", range(23, 24)),
    ]
    slot_totals = {lbl: {"revenue": 0.0, "orders": 0} for lbl, _ in slots}
    for ord_row in today_all_orders:
        if ord_row.status == "Cancelled":
            continue
        loc_dt = utc_to_local(ord_row.created_at, tz_name=tz_name)
        hr = loc_dt.hour if loc_dt else 0
        for lbl, hr_rng in slots:
            if hr in hr_rng:
                slot_totals[lbl]["revenue"] += float(ord_row.total_amount or 0)
                slot_totals[lbl]["orders"] += 1
                break
    max_rev = max([v["revenue"] for v in slot_totals.values()] + [1.0])
    hourly_sales = [
        {
            "label": lbl,
            "orders": slot_totals[lbl]["orders"],
            "revenue": round(slot_totals[lbl]["revenue"], 2),
            "revenue_display": format_currency_locale(slot_totals[lbl]["revenue"], currency),
            "height_pct": int(round((slot_totals[lbl]["revenue"] / max_rev) * 100)) if slot_totals[lbl]["revenue"] > 0 else 4,
        }
        for lbl, _ in slots
    ]
    tables = (
        RestaurantTable.query.filter_by(restaurant_id=restaurant.id, is_active=True)
        .order_by(RestaurantTable.table_number.asc())
        .all()
    )
    occupied_count = sum(1 for tbl in tables if tbl.status == "Occupied")
    notifications = (
        ManagerNotification.query.filter(
            ManagerNotification.restaurant_id == restaurant.id,
            ManagerNotification.created_at >= start_utc,
            ManagerNotification.created_at < end_utc,
        )
        .order_by(ManagerNotification.is_read.asc(), ManagerNotification.created_at.desc())
        .limit(8)
        .all()
    )
    customer_requests = (
        CustomerRequest.query.filter(
            CustomerRequest.restaurant_id == restaurant.id,
            CustomerRequest.created_at >= start_utc,
            CustomerRequest.created_at < end_utc,
            CustomerRequest.status.in_(["New", "Assigned", "In Progress"]),
        )
        .order_by(CustomerRequest.created_at.desc())
        .limit(6)
        .all()
    )
    waiter_calls = (
        WaiterCall.query.filter(
            WaiterCall.restaurant_id == restaurant.id,
            WaiterCall.created_at >= start_utc,
            WaiterCall.created_at < end_utc,
            WaiterCall.status.in_(["Open", "Assigned", "Accepted", "In Progress"]),
        )
        .order_by(WaiterCall.created_at.desc())
        .limit(6)
        .all()
    )
    bill_requests = (
        BillRequest.query.filter(
            BillRequest.restaurant_id == restaurant.id,
            BillRequest.created_at >= start_utc,
            BillRequest.created_at < end_utc,
            BillRequest.status == "Open",
        )
        .order_by(BillRequest.created_at.desc())
        .limit(6)
        .all()
    )

    all_staff = Admin.query.filter_by(restaurant_id=restaurant.id).all()
    kitchen_accounts = [m for m in all_staff if (m.role or "").lower() == "kitchen"]
    waiter_accounts = [m for m in all_staff if (m.role or "").lower() == "waiter"]
    staff_kpis = {
        "total": len(all_staff),
        "active": sum(1 for m in all_staff if m.is_active),
        "inactive": sum(1 for m in all_staff if not m.is_active),
        "kitchen": len(kitchen_accounts),
        "waiter": len(waiter_accounts),
    }
    kitchen_status["active_accounts"] = sum(1 for m in kitchen_accounts if m.is_active)
    kitchen_status["total_accounts"] = len(kitchen_accounts)
    waiter_status["active_accounts"] = sum(1 for m in waiter_accounts if m.is_active)
    waiter_status["total_accounts"] = len(waiter_accounts)
    waiter_status["occupied_tables"] = occupied_count
    waiter_status["total_tables"] = len(tables)

    return {
        "daily_stats": daily_stats,
        "orders": orders,
        "tables": tables,
        "occupied_count": occupied_count,
        "notifications": notifications,
        "customer_requests": customer_requests,
        "waiter_calls": waiter_calls,
        "bill_requests": bill_requests,
        "staff_kpis": staff_kpis,
        "kitchen_status": kitchen_status,
        "waiter_status": waiter_status,
        "hourly_sales": hourly_sales,
        "tz_name": tz_name,
    }


@manager_bp.route("/")
@manager_bp.route("/dashboard")
@permission_required("view_dashboard")
def dashboard():
    restaurant = get_staff_restaurant()
    if restaurant:
        sync_delayed_order_notifications(restaurant)
    ctx = _manager_ctx(restaurant)
    snap = _build_today_operations_snapshot(restaurant, currency=ctx["restaurant"]["currency"])
    report = {
        "kpis": {
            "gross_revenue": snap["daily_stats"].get("today_revenue", format_currency_locale(0, ctx["restaurant"]["currency"])),
            "total_orders": snap["daily_stats"].get("today_orders", 0),
            "avg_order_value": format_currency_locale(0, ctx["restaurant"]["currency"]),
            "paid_orders": snap["daily_stats"].get("payments_today", 0),
        },
        "daily_revenue": [],
    }
    if restaurant:
        today_bounds = resolve_report_period("today", tz_name=snap["tz_name"])
        report = compute_sales_report(
            restaurant.id,
            currency=ctx["restaurant"]["currency"],
            start_utc=today_bounds["start_utc"],
            end_utc=today_bounds["end_utc"],
            tz_name=snap["tz_name"],
        )

    return render_template(
        "manager/dashboard.html",
        active_page="manager_dashboard",
        report=report,
        daily_stats=snap["daily_stats"],
        orders=snap["orders"],
        tables=snap["tables"],
        occupied_count=snap["occupied_count"],
        notifications=snap["notifications"],
        customer_requests=snap["customer_requests"],
        waiter_calls=snap["waiter_calls"],
        bill_requests=snap["bill_requests"],
        staff_kpis=snap["staff_kpis"],
        kitchen_status=snap["kitchen_status"],
        waiter_status=snap["waiter_status"],
        hourly_sales=snap["hourly_sales"],
        **ctx,
    )


@manager_bp.route("/api/daily-stats", methods=["GET"])
@permission_required("view_dashboard")
def api_daily_stats():
    restaurant = get_staff_restaurant()
    ctx = _manager_ctx(restaurant)
    snap = _build_today_operations_snapshot(restaurant, currency=ctx["restaurant"]["currency"])
    tz_name = snap["tz_name"]
    return jsonify(
        {
            "daily_stats": snap["daily_stats"],
            "kitchen_status": snap["kitchen_status"],
            "waiter_status": snap["waiter_status"],
            "hourly_sales": snap["hourly_sales"],
            "unread_notifications_count": ctx["unread_notifications_count"],
            "open_requests_count": ctx["open_requests_count"],
            "open_waiter_count": ctx["open_waiter_count"],
            "open_bills_count": ctx["open_bills_count"],
            "low_stock_count": ctx["low_stock_count"],
            "occupied_count": snap["occupied_count"],
            "total_tables": len(snap["tables"]),
            "recent_orders": [
                {
                    "order_code": o.order_code,
                    "table_number": o.table.table_number if o.table else "",
                    "customer_name": o.customer_name,
                    "status": o.status,
                    "status_label": t(f"status.{o.status}"),
                    "payment_status": o.payment.status if o.payment else "Unpaid",
                    "total_display": format_currency_locale(o.total_amount, ctx["restaurant"]["currency"]),
                    "order_time": format_local_datetime(o.created_at, tz_name=tz_name, fmt="%I:%M %p IST"),
                    "prep_duration": o.prep_duration_display,
                    "total_duration": o.total_duration_display,
                    "timeline_url": url_for("manager.order_timeline", order_code=o.order_code),
                }
                for o in snap["orders"]
            ],
            "recent_requests": [
                {
                    "request_code": req.request_code,
                    "subject": req.subject,
                    "customer_name": req.customer_name,
                    "priority": req.priority,
                    "status": req.status,
                    "request_type": req.request_type,
                    "action_url": url_for("manager.customer_requests", q=req.request_code),
                }
                for req in snap["customer_requests"]
            ],
            "recent_notifications": [
                {
                    "uid": n.notification_uid,
                    "title": n.title,
                    "message": n.message,
                    "event_type": n.event_type,
                    "priority": n.priority,
                    "created_at": format_local_datetime(n.created_at, tz_name=tz_name, fmt="%I:%M %p IST"),
                }
                for n in snap["notifications"]
            ],
        }
    ), 200


@manager_bp.route("/api/search")
@manager_required
def api_global_search():
    restaurant = get_staff_restaurant()
    q = (request.args.get("q") or "").strip().lower()
    if not restaurant or len(q) < 2:
        return jsonify({"results": []})
    results = []
    for o in Order.query.filter_by(restaurant_id=restaurant.id).order_by(Order.created_at.desc()).limit(50).all():
        if q in o.order_code.lower() or q in o.customer_name.lower():
            results.append({"type": "order", "label": f"{o.order_code} · {o.customer_name} ({o.status})", "url": url_for("manager.orders", q=o.order_code)})
    for req in CustomerRequest.query.filter_by(restaurant_id=restaurant.id).order_by(CustomerRequest.created_at.desc()).limit(40).all():
        if q in req.request_code.lower() or q in req.subject.lower() or q in req.customer_name.lower():
            results.append({"type": "request", "label": f"{req.request_code} · {req.subject}", "url": url_for("manager.customer_requests", q=req.request_code)})
    for item in FoodItem.query.filter_by(restaurant_id=restaurant.id).limit(40).all():
        if q in item.name.lower() or q in item.name_gu.lower() or q in item.name_hi.lower():
            results.append({"type": "dish", "label": f"{item.name}", "url": url_for("manager.menu", q=item.name)})
    for tbl in RestaurantTable.query.filter_by(restaurant_id=restaurant.id, is_active=True).all():
        if q in tbl.table_number.lower() or q in tbl.zone.lower():
            results.append({"type": "table", "label": f"{tbl.table_number} ({tbl.zone})", "url": url_for("manager.tables")})
    for staff in Admin.query.filter_by(restaurant_id=restaurant.id).all():
        if q in staff.username.lower() or q in staff.full_name.lower():
            results.append({"type": "staff", "label": f"{staff.full_name} (@{staff.username})", "url": url_for("manager.staff")})
    return jsonify({"results": results[:12]})


# ---------- Central Notification System ----------
@manager_bp.route("/notifications")
@permission_required("manage_notifications")
def notifications():
    restaurant = get_staff_restaurant()
    if restaurant:
        sync_delayed_order_notifications(restaurant)
    ctx = _manager_ctx(restaurant)
    event_filter = (request.args.get("event_type") or "").strip()
    priority_filter = (request.args.get("priority") or "").strip()
    read_filter = (request.args.get("read") or "").strip()
    q = (request.args.get("q") or "").strip()

    items, staff_list = [], []
    if restaurant:
        query = ManagerNotification.query.filter_by(restaurant_id=restaurant.id)
        if event_filter:
            query = query.filter_by(event_type=event_filter)
        if priority_filter:
            query = query.filter_by(priority=priority_filter)
        if read_filter == "unread":
            query = query.filter_by(is_read=False)
        elif read_filter == "read":
            query = query.filter_by(is_read=True)
        if q:
            like_q = f"%{q}%"
            query = query.filter(
                (ManagerNotification.title.ilike(like_q))
                | (ManagerNotification.message.ilike(like_q))
                | (ManagerNotification.notification_uid.ilike(like_q))
            )
        items = query.order_by(ManagerNotification.created_at.desc()).limit(100).all()
        staff_list = Admin.query.filter_by(restaurant_id=restaurant.id, is_active=True).order_by(Admin.full_name.asc()).all()

    return render_template(
        "manager/notifications.html",
        active_page="manager_notifications",
        items=items,
        staff_list=staff_list,
        filters={"event_type": event_filter, "priority": priority_filter, "read": read_filter, "q": q},
        **ctx,
    )


@manager_bp.route("/api/notifications")
@manager_required
def api_notifications():
    restaurant = get_staff_restaurant()
    if not restaurant:
        return jsonify({"unread_count": 0, "notifications": [], "sound_enabled": False})
    sync_delayed_order_notifications(restaurant)
    unread_count = ManagerNotification.query.filter_by(restaurant_id=restaurant.id, is_read=False).count()
    latest = (
        ManagerNotification.query.filter_by(restaurant_id=restaurant.id)
        .order_by(ManagerNotification.created_at.desc())
        .limit(20)
        .all()
    )
    staff = get_current_staff()
    sound_enabled = bool(restaurant.sound_alerts_enabled and (staff.sound_alerts_enabled if staff else True))
    return jsonify(
        {
            "unread_count": unread_count,
            "sound_enabled": sound_enabled,
            "notifications": [
                {
                    "id": n.id,
                    "uid": n.notification_uid,
                    "event_type": n.event_type,
                    "priority": n.priority,
                    "title": n.title,
                    "message": n.message,
                    "table_number": n.table.table_number if n.table else "",
                    "order_code": n.order.order_code if n.order else "",
                    "is_read": bool(n.is_read),
                    "resolution_status": n.resolution_status,
                    "assigned_staff": n.assigned_staff.full_name if n.assigned_staff else "",
                    "created_at": format_date_locale(n.created_at),
                }
                for n in latest
            ],
        }
    )


@manager_bp.route("/api/notifications/<int:notif_id>/read", methods=["POST"])
@permission_required("manage_notifications")
def api_notification_read(notif_id: int):
    restaurant = get_staff_restaurant()
    n = ManagerNotification.query.filter_by(id=notif_id, restaurant_id=restaurant.id).first() if restaurant else None
    if not n:
        return jsonify({"error": t("errors.not_found_title")}), 404
    n.is_read = True
    n.read_at = _utcnow()
    if n.resolution_status == "Open":
        n.resolution_status = "Acknowledged"
    db.session.commit()
    return jsonify({"id": n.id, "is_read": n.is_read, "resolution_status": n.resolution_status})


@manager_bp.route("/api/notifications/<int:notif_id>/resolve", methods=["POST"])
@permission_required("manage_notifications")
def api_notification_resolve(notif_id: int):
    restaurant = get_staff_restaurant()
    n = ManagerNotification.query.filter_by(id=notif_id, restaurant_id=restaurant.id).first() if restaurant else None
    if not n:
        return jsonify({"error": t("errors.not_found_title")}), 404
    data = request.get_json(silent=True) or request.form or {}
    staff_id = data.get("assigned_staff_id")
    if staff_id:
        assignee = Admin.query.filter_by(id=int(staff_id), restaurant_id=restaurant.id).first()
        if assignee:
            n.assigned_staff_id = assignee.id
    n.is_read = True
    n.read_at = n.read_at or _utcnow()
    n.resolution_status = "Resolved"
    n.resolved_at = _utcnow()
    db.session.commit()
    record_audit_log("NOTIFICATION_RESOLVED", "notification", n.notification_uid, commit=True)
    if request.is_json or request.accept_mimetypes.best == "application/json":
        return jsonify({"id": n.id, "resolution_status": n.resolution_status})
    flash(t("manager.notif_resolved"), "success")
    return redirect(url_for("manager.notifications"))


@manager_bp.route("/api/notifications/read-all", methods=["POST"])
@permission_required("manage_notifications")
def api_notifications_read_all():
    restaurant = get_staff_restaurant()
    if restaurant:
        ManagerNotification.query.filter_by(restaurant_id=restaurant.id, is_read=False).update(
            {"is_read": True, "read_at": _utcnow()}, synchronize_session=False
        )
        db.session.commit()
    if request.is_json or request.accept_mimetypes.best == "application/json":
        return jsonify({"ok": True})
    return redirect(url_for("manager.notifications"))


@manager_bp.route("/api/notifications/sound", methods=["POST"])
@manager_required
def api_toggle_sound():
    staff = get_current_staff()
    if staff:
        staff.sound_alerts_enabled = not bool(staff.sound_alerts_enabled)
        db.session.commit()
        return jsonify({"sound_enabled": bool(staff.sound_alerts_enabled)})
    return jsonify({"sound_enabled": False}), 401


# ---------- Central Customer Request & Complaint Management ----------
@manager_bp.route("/customer-requests")
@permission_required("manage_requests")
def customer_requests():
    restaurant = get_staff_restaurant()
    ctx = _manager_ctx(restaurant)
    status_filter = (request.args.get("status") or "").strip()
    priority_filter = (request.args.get("priority") or "").strip()
    q = (request.args.get("q") or "").strip()

    reqs, staff_list = [], []
    if restaurant:
        query = CustomerRequest.query.filter_by(restaurant_id=restaurant.id)
        if status_filter:
            query = query.filter_by(status=status_filter)
        if priority_filter:
            query = query.filter_by(priority=priority_filter)
        if q:
            like_q = f"%{q}%"
            query = query.filter(
                (CustomerRequest.request_code.ilike(like_q))
                | (CustomerRequest.subject.ilike(like_q))
                | (CustomerRequest.customer_name.ilike(like_q))
            )
        reqs = query.order_by(CustomerRequest.created_at.desc()).all()
        staff_list = Admin.query.filter_by(restaurant_id=restaurant.id, is_active=True).order_by(Admin.full_name.asc()).all()

    return render_template(
        "manager/customer_requests.html",
        active_page="manager_requests",
        requests_list=reqs,
        staff_list=staff_list,
        filters={"status": status_filter, "priority": priority_filter, "q": q},
        **ctx,
    )


@manager_bp.route("/customer-requests/<int:req_id>/update", methods=["POST"])
@permission_required("manage_requests")
def update_customer_request(req_id: int):
    restaurant = get_staff_restaurant()
    req_obj = CustomerRequest.query.filter_by(id=req_id, restaurant_id=restaurant.id).first_or_404() if restaurant else None
    if not req_obj:
        return redirect(url_for("manager.customer_requests"))

    new_status = (request.form.get("status") or req_obj.status).strip()
    if new_status in {"New", "Assigned", "In Progress", "Resolved", "Closed"}:
        req_obj.status = new_status
        if new_status in {"Resolved", "Closed"}:
            req_obj.resolved_at = _utcnow()

    new_prio = (request.form.get("priority") or req_obj.priority).strip()
    if new_prio in {"Low", "Normal", "High", "Urgent"}:
        req_obj.priority = new_prio

    staff_raw = (request.form.get("assigned_staff_id") or "").strip()
    if staff_raw:
        assignee = Admin.query.filter_by(id=int(staff_raw), restaurant_id=restaurant.id, is_active=True).first()
        if assignee:
            req_obj.assigned_staff_id = assignee.id
            if req_obj.status == "New":
                req_obj.status = "Assigned"
    elif "assigned_staff_id" in request.form and not staff_raw:
        req_obj.assigned_staff_id = None

    try:
        req_obj.customer_reply = clean_text(
            request.form.get("customer_reply", req_obj.customer_reply),
            "Customer reply",
            min_len=0,
            max_len=600,
            required=False,
        )
        req_obj.internal_note = clean_text(
            request.form.get("internal_note", req_obj.internal_note),
            "Internal note",
            min_len=0,
            max_len=600,
            required=False,
        )
        db.session.commit()
        emit_waiter_request_status_updated(restaurant.id, serialize_customer_request_for_staff(req_obj))
        record_audit_log(
            "CUSTOMER_REQUEST_UPDATED",
            "customer_request",
            req_obj.request_code,
            details={"status": req_obj.status, "priority": req_obj.priority, "assigned_staff_id": req_obj.assigned_staff_id},
            commit=True,
        )
        flash(t("manager.request_updated", code=req_obj.request_code), "success")
    except ValidationError as exc:
        flash(str(exc), "danger")
    return redirect(url_for("manager.customer_requests"))


# ---------- Scoped Customers Directory (Manager Only) ----------
@manager_bp.route("/customers")
@permission_required("view_customers")
def customers():
    restaurant = get_staff_restaurant()
    ctx = _manager_ctx(restaurant)
    q = (request.args.get("q") or "").strip().lower()
    customer_rows = []
    if restaurant:
        orders = Order.query.filter_by(restaurant_id=restaurant.id).order_by(Order.created_at.desc()).all()
        cust_map = {}
        for o in orders:
            cid = o.customer_id or f"guest:{o.customer_name.lower()}"
            cust_obj = o.customer
            entry = cust_map.setdefault(
                cid,
                {
                    "id": cust_obj.id if cust_obj else None,
                    "name": cust_obj.name if cust_obj else o.customer_name,
                    "phone": cust_obj.phone if cust_obj else "",
                    "email": cust_obj.email if cust_obj else "",
                    "order_count": 0,
                    "total_spent": 0.0,
                    "last_order_at": o.created_at,
                    "last_order_code": o.order_code,
                },
            )
            entry["order_count"] += 1
            if o.status != "Cancelled":
                entry["total_spent"] += float(o.total_amount)
        rows = list(cust_map.values())
        if q:
            rows = [r for r in rows if q in r["name"].lower() or q in r["phone"].lower() or q in r["email"].lower()]
        rows.sort(key=lambda r: r["last_order_at"], reverse=True)
        customer_rows = rows
    return render_template("manager/customers.html", active_page="manager_customers", customer_rows=customer_rows, q=q, **ctx)


# ---------- Orders Management ----------
@manager_bp.route("/orders")
@permission_required("manage_orders")
def orders():
    restaurant = get_staff_restaurant()
    ctx = _manager_ctx(restaurant)
    status_filter = (request.args.get("status") or "").strip()
    q = (request.args.get("q") or "").strip()
    sla = int(restaurant.prep_sla_minutes or 20) if restaurant else 20
    cutoff = _utcnow() - timedelta(minutes=sla)
    order_list = []
    if restaurant:
        query = Order.query.filter_by(restaurant_id=restaurant.id)
        if status_filter:
            query = query.filter_by(status=status_filter)
        if q:
            like_q = f"%{q}%"
            query = query.filter((Order.order_code.ilike(like_q)) | (Order.customer_name.ilike(like_q)))
        order_list = query.order_by(Order.created_at.desc()).limit(100).all()
    return render_template(
        "manager/orders.html",
        active_page="manager_orders",
        orders=order_list,
        cutoff=cutoff,
        filters={"status": status_filter, "q": q},
        **ctx,
    )


@manager_bp.route("/orders/<string:order_code>/status", methods=["POST"])
@permission_required("manage_orders")
def update_order_status(order_code: str):
    restaurant = get_staff_restaurant()
    if not restaurant:
        return redirect(url_for("manager.orders"))
    order = Order.query.filter_by(order_code=order_code, restaurant_id=restaurant.id).first_or_404()
    next_status = (request.form.get("status") or "").strip()
    if not is_valid_status_transition(order.status, next_status):
        flash(t("errors.invalid_transition", current=order.status, next=next_status), "warning")
        return redirect(url_for("manager.orders"))
    prev_status = order.status
    order.status = next_status
    order.record_status_timestamp(next_status, ts=_utcnow())
    if next_status in {"Completed", "Cancelled"}:
        other_active = Order.query.filter(
            Order.restaurant_id == restaurant.id,
            Order.table_id == order.table_id,
            Order.id != order.id,
            Order.status.in_(["Pending", "Preparing", "Ready"]),
        ).count()
        if next_status == "Cancelled" and other_active == 0:
            order.table.status = "Available"
        elif next_status == "Completed" and order.payment and order.payment.status == "Paid" and other_active == 0:
            order.table.status = "Available"
    if next_status == "Cancelled":
        emit_manager_notification(
            restaurant_id=restaurant.id,
            event_type="order_cancelled",
            title=f"Order {order.order_code} cancelled",
            message=f"Cancelled by manager from {prev_status} (Table {order.table.table_number})",
            priority="high",
            table_id=order.table_id,
            order_id=order.id,
            commit=False,
        )
    db.session.commit()
    emit_kitchen_order_status_updated(restaurant.id, serialize_kitchen_order(order, lang=get_locale()))
    emit_manager_dashboard_update(restaurant.id, "order_status", {"order_code": order.order_code, "status": next_status})
    record_audit_log("ORDER_STATUS_CHANGED", "order", order.order_code, {"from": prev_status, "to": next_status}, commit=True)
    flash(f"{order.order_code}: {t('status.' + next_status)}", "success")
    return redirect(url_for("manager.orders"))


@manager_bp.route("/orders/<string:order_code>/timeline")
@permission_required("manage_orders")
def order_timeline(order_code: str):
    restaurant = get_staff_restaurant()
    ctx = _manager_ctx(restaurant)
    if not restaurant:
        if request.args.get("format") == "json" or request.accept_mimetypes.best == "application/json":
            return jsonify({"error": t("errors.order_not_found")}), 404
        return redirect(url_for("manager.orders"))
    order = Order.query.filter_by(order_code=order_code, restaurant_id=restaurant.id).first_or_404()
    tz_name = getattr(restaurant, "timezone", None) or DEFAULT_TIMEZONE
    timeline = build_order_timeline(order, tz_name=tz_name)
    if request.args.get("format") == "json" or request.accept_mimetypes.best == "application/json":
        return jsonify(timeline), 200
    return render_template(
        "manager/order_timeline.html",
        active_page="manager_orders",
        order=order,
        timeline=timeline,
        **ctx,
    )


# ---------- Payments & Eligible Refunds ----------
def _build_payments_snapshot(restaurant, status_filter="", method_filter="", q="", period="today", date_str="", currency="₹"):
    upi_methods = ("upi", "upi_intent", "razorpay_upi", "gateway")
    cash_methods = ("cash", "counter_cash")
    card_methods = ("card", "counter_card", "razorpay_card")
    tz_name = (getattr(restaurant, "timezone", None) or DEFAULT_TIMEZONE) if restaurant else DEFAULT_TIMEZONE
    today_bounds = resolve_report_period("today", tz_name=tz_name)
    resolved_period = resolve_report_period(period=period or "today", date_str=date_str, tz_name=tz_name)

    upi_metrics = {
        "total_count": 0,
        "total_amount": Decimal("0.00"),
        "paid_count": 0,
        "paid_amount": Decimal("0.00"),
        "today_paid_count": 0,
        "today_paid_amount": Decimal("0.00"),
        "pending_count": 0,
        "failed_count": 0,
        "pos_paid_total": Decimal("0.00"),
        "pos_paid_count": 0,
        "pos_partial_count": 0,
        "pos_pending_count": 0,
        "pos_failed_count": 0,
        "method_totals": {"upi": Decimal("0.00"), "cash": Decimal("0.00"), "card": Decimal("0.00"), "other": Decimal("0.00")},
    }
    pay_rows = []
    if restaurant:
        all_upi = (
            Payment.query.join(Order)
            .filter(Order.restaurant_id == restaurant.id, Payment.payment_method.in_(upi_methods + ("split",)))
            .all()
        )
        upi_metrics["total_count"] = len(all_upi)
        for up in all_upi:
            amt = Decimal(str(up.amount or 0))
            upi_metrics["total_amount"] += amt
            if up.status == "Paid":
                upi_metrics["paid_count"] += 1
                upi_metrics["paid_amount"] += amt
                ref_ts = up.verified_at or up.paid_at
                if ref_ts and today_bounds["start_utc"] <= ref_ts < today_bounds["end_utc"]:
                    upi_metrics["today_paid_count"] += 1
                    upi_metrics["today_paid_amount"] += amt
            elif up.status == "Pending Verification":
                upi_metrics["pending_count"] += 1
            elif up.status in {"Failed", "Cancelled", "Expired"}:
                upi_metrics["failed_count"] += 1

        # Compute overall POS/method KPIs across the active window
        period_payments_q = Payment.query.join(Order).filter(Order.restaurant_id == restaurant.id)
        if resolved_period["start_utc"] is not None:
            period_payments_q = period_payments_q.filter(Payment.created_at >= resolved_period["start_utc"])
        if resolved_period["end_utc"] is not None:
            period_payments_q = period_payments_q.filter(Payment.created_at < resolved_period["end_utc"])
        for pp in period_payments_q.all():
            if pp.status == "Paid":
                upi_metrics["pos_paid_count"] += 1
                upi_metrics["pos_paid_total"] += pp.effective_paid_amount
            elif pp.status == "Partially Paid":
                upi_metrics["pos_partial_count"] += 1
                upi_metrics["pos_paid_total"] += pp.effective_paid_amount
            elif pp.status in {"Pending Verification", "Pending Counter", "Unpaid"}:
                upi_metrics["pos_pending_count"] += 1
            elif pp.status in {"Failed", "Cancelled", "Expired"}:
                upi_metrics["pos_failed_count"] += 1

            if pp.splits:
                for sp in pp.splits:
                    if sp.status != "Paid":
                        continue
                    sp_amt = Decimal(str(sp.amount or 0))
                    if sp.method in upi_methods:
                        upi_metrics["method_totals"]["upi"] += sp_amt
                    elif sp.method in cash_methods:
                        upi_metrics["method_totals"]["cash"] += sp_amt
                    elif sp.method in card_methods:
                        upi_metrics["method_totals"]["card"] += sp_amt
                    else:
                        upi_metrics["method_totals"]["other"] += sp_amt
            elif pp.status == "Paid":
                pp_amt = pp.effective_paid_amount
                if pp.payment_method in upi_methods:
                    upi_metrics["method_totals"]["upi"] += pp_amt
                elif pp.payment_method in cash_methods:
                    upi_metrics["method_totals"]["cash"] += pp_amt
                elif pp.payment_method in card_methods:
                    upi_metrics["method_totals"]["card"] += pp_amt
                else:
                    upi_metrics["method_totals"]["other"] += pp_amt

        query = Payment.query.join(Order).filter(Order.restaurant_id == restaurant.id)
        if status_filter:
            query = query.filter(Payment.status == status_filter)
        if method_filter == "upi":
            query = query.filter(Payment.payment_method.in_(upi_methods + ("split",)))
        elif method_filter == "cash":
            query = query.filter(Payment.payment_method.in_(cash_methods + ("split",)))
        elif method_filter == "card":
            query = query.filter(Payment.payment_method.in_(card_methods + ("split",)))
        elif method_filter == "split":
            query = query.filter(Payment.payment_method == "split")
        if resolved_period["start_utc"] is not None:
            query = query.filter(Payment.created_at >= resolved_period["start_utc"])
        if resolved_period["end_utc"] is not None:
            query = query.filter(Payment.created_at < resolved_period["end_utc"])
        if q:
            like_q = f"%{q}%"
            query = query.filter(
                (Order.order_code.ilike(like_q))
                | (Payment.transaction_ref.ilike(like_q))
                | (Payment.upi_txn_ref.ilike(like_q))
                | (Payment.gateway_payment_id.ilike(like_q))
                | (Payment.gateway_order_id.ilike(like_q))
            )
        pay_rows = query.order_by(Payment.created_at.desc()).limit(100).all()

    return pay_rows, upi_metrics, resolved_period


@manager_bp.route("/payments")
@permission_required("manage_payments")
def payments():
    restaurant = get_staff_restaurant()
    ctx = _manager_ctx(restaurant)
    status_filter = (request.args.get("status") or "").strip()
    method_filter = (request.args.get("method") or "").strip().lower()
    q = (request.args.get("q") or "").strip()
    period = (request.args.get("period") or "today").strip().lower()
    date_str = (request.args.get("date") or "").strip()
    pay_rows, upi_metrics, period_info = _build_payments_snapshot(
        restaurant,
        status_filter=status_filter,
        method_filter=method_filter,
        q=q,
        period=period,
        date_str=date_str,
        currency=ctx["restaurant"]["currency"],
    )
    return render_template(
        "manager/payments.html",
        active_page="manager_payments",
        payments=pay_rows,
        status_filter=status_filter,
        method_filter=method_filter,
        q=q,
        period_info=period_info,
        filter_params={"period": period_info["period"], "date": date_str},
        upi_metrics=upi_metrics,
        **ctx,
    )


@manager_bp.route("/api/payments", methods=["GET"])
@permission_required("manage_payments")
def api_payments():
    restaurant = get_staff_restaurant()
    ctx = _manager_ctx(restaurant)
    status_filter = (request.args.get("status") or "").strip()
    method_filter = (request.args.get("method") or "").strip().lower()
    q = (request.args.get("q") or "").strip()
    period = (request.args.get("period") or "today").strip().lower()
    date_str = (request.args.get("date") or "").strip()
    pay_rows, upi_metrics, _ = _build_payments_snapshot(
        restaurant,
        status_filter=status_filter,
        method_filter=method_filter,
        q=q,
        period=period,
        date_str=date_str,
        currency=ctx["restaurant"]["currency"],
    )
    tz_name = (getattr(restaurant, "timezone", None) or DEFAULT_TIMEZONE) if restaurant else DEFAULT_TIMEZONE
    curr = ctx["restaurant"]["currency"]
    return jsonify(
        {
            "upi_metrics": {
                "total_count": upi_metrics["total_count"],
                "total_amount": format_currency_locale(upi_metrics["total_amount"], curr),
                "paid_count": upi_metrics["paid_count"],
                "paid_amount": format_currency_locale(upi_metrics["paid_amount"], curr),
                "today_paid_count": upi_metrics["today_paid_count"],
                "today_paid_amount": format_currency_locale(upi_metrics["today_paid_amount"], curr),
                "pending_count": upi_metrics["pending_count"],
                "failed_count": upi_metrics["failed_count"],
            },
            "payments": [
                {
                    "order_code": p.order.order_code,
                    "table_number": p.order.table.table_number if p.order and p.order.table else "",
                    "payment_method": p.payment_method,
                    "upi_app": p.upi_app or "",
                    "gateway_provider": p.gateway_provider or "",
                    "status": p.status,
                    "failure_reason": p.failure_reason or "",
                    "txn_ref": p.upi_txn_ref or p.transaction_ref or "-",
                    "gateway_payment_id": p.gateway_payment_id or "",
                    "refund_status": p.refund_status,
                    "amount_display": format_currency_locale(p.amount, curr),
                    "timestamp_ist": format_local_datetime(p.verified_at or p.paid_at or p.created_at, tz_name=tz_name),
                }
                for p in pay_rows
            ],
        }
    ), 200


@manager_bp.route("/api/payments/<string:order_code>/details", methods=["GET"])
@permission_required("manage_payments")
def api_payment_details(order_code: str):
    restaurant = get_staff_restaurant()
    if not restaurant:
        return jsonify({"error": t("errors.order_not_found")}), 404
    order = Order.query.filter_by(order_code=order_code, restaurant_id=restaurant.id).first_or_404()
    p = order.payment
    if not p:
        return jsonify({"error": "Payment record not found."}), 404
    tz_name = getattr(restaurant, "timezone", None) or DEFAULT_TIMEZONE
    curr = get_restaurant_display_dict(restaurant)["currency"]
    return jsonify(
        {
            "order_code": order.order_code,
            "table_number": order.table.table_number if order.table else "",
            "customer_name": order.customer_name,
            "amount_display": format_currency_locale(p.amount, curr),
            "paid_display": format_currency_locale(p.effective_paid_amount, curr),
            "remaining_display": format_currency_locale(p.remaining_balance, curr),
            "currency": p.currency or "INR",
            "payment_method": p.payment_method,
            "upi_app": p.upi_app or "",
            "gateway_provider": p.gateway_provider or "",
            "gateway_order_id": p.gateway_order_id or "",
            "gateway_payment_id": p.gateway_payment_id or "",
            "txn_ref": p.upi_txn_ref or p.transaction_ref or "-",
            "status": p.status,
            "failure_reason": p.failure_reason or "",
            "refund_status": p.refund_status,
            "refund_amount": format_currency_locale(p.refund_amount, curr),
            "created_at_ist": format_local_datetime(p.created_at, tz_name=tz_name),
            "verified_at_ist": format_local_datetime(p.verified_at or p.paid_at, tz_name=tz_name),
            "expires_at_ist": format_local_datetime(p.expires_at, tz_name=tz_name),
            "splits": [
                {
                    "method": sp.method,
                    "label": sp.method_label or sp.method.upper(),
                    "amount_display": format_currency_locale(sp.amount, curr),
                    "status": sp.status,
                    "upi_app": sp.upi_app or "",
                    "transaction_ref": sp.transaction_ref or "-",
                    "paid_at_ist": format_local_datetime(sp.paid_at, tz_name=tz_name),
                }
                for sp in (p.splits or [])
            ],
            "history": [
                {
                    "previous_status": h.previous_status,
                    "new_status": h.new_status,
                    "source": h.source,
                    "note": h.note,
                    "created_at_ist": format_local_datetime(h.created_at, tz_name=tz_name),
                }
                for h in p.status_history
            ],
        }
    ), 200


@manager_bp.route("/payments/<string:order_code>/settle", methods=["POST"])
@permission_required("manage_payments")
def settle_payment(order_code: str):
    restaurant = get_staff_restaurant()
    if not restaurant:
        return redirect(url_for("manager.payments"))
    order = Order.query.filter_by(order_code=order_code, restaurant_id=restaurant.id).first_or_404()
    if order.status == "Cancelled":
        flash(t("errors.cannot_settle_cancelled", code=order.order_code), "warning")
        return redirect(url_for("manager.payments"))
    staff = get_current_staff()
    method = (request.form.get("payment_method") or "counter_cash").strip()
    if method not in {"counter_cash", "counter_card", "gateway", "upi", "upi_intent", "razorpay_upi"}:
        method = "counter_cash"
    ref = clean_text(request.form.get("transaction_ref", ""), "Transaction reference", min_len=0, max_len=120, required=False)
    if order.payment is None:
        order.payment = Payment(order_id=order.id, amount=order.total_amount, payment_method=method)
        db.session.add(order.payment)
        db.session.flush()
    prev_p_status = order.payment.status
    now = _utcnow()
    order.payment.payment_method = method
    order.payment.status = "Paid"
    order.payment.transaction_ref = ref or f"POS-{order.order_code}"
    order.payment.verified_by_admin_id = staff.id if staff else None
    order.payment.paid_at = now
    order.payment.verified_at = now
    record_payment_status_change(order.payment, prev_p_status, "Paid", "manager_manual", f"Settled by @{staff.username if staff else 'manager'}")
    if order.status == "Ready":
        order.status = "Completed"
        order.record_status_timestamp("Completed", ts=now)
    order.table.status = "Available"
    emit_manager_notification(
        restaurant_id=restaurant.id,
        event_type="payment_confirmed",
        title=f"Payment confirmed for {order.order_code}",
        message=f"Method: {method} · Ref: {order.payment.transaction_ref}",
        priority="low",
        table_id=order.table_id,
        order_id=order.id,
        commit=False,
    )
    db.session.commit()
    emit_manager_dashboard_update(restaurant.id, "payment_confirmed", {"order_code": order.order_code})
    record_audit_log("PAYMENT_SETTLED", "payment", order.order_code, {"method": method}, commit=True)
    flash(t("errors.payment_settled", code=order.order_code), "success")
    return redirect(request.referrer or url_for("manager.payments"))


@manager_bp.route("/payments/<string:order_code>/mark-failed", methods=["POST"])
@permission_required("manage_payments")
def mark_payment_failed(order_code: str):
    restaurant = get_staff_restaurant()
    if not restaurant:
        return redirect(url_for("manager.payments"))
    order = Order.query.filter_by(order_code=order_code, restaurant_id=restaurant.id).first_or_404()
    if order.payment is None:
        return redirect(url_for("manager.payments"))
    prev_p_status = order.payment.status
    order.payment.status = "Failed"
    record_payment_status_change(order.payment, prev_p_status, "Failed", "manager_manual", "Marked failed by manager")
    emit_manager_notification(
        restaurant_id=restaurant.id,
        event_type="payment_failure",
        title=f"Payment failure recorded on {order.order_code}",
        message=f"Table {order.table.table_number} requires payment follow-up.",
        priority="critical",
        table_id=order.table_id,
        order_id=order.id,
        commit=False,
    )
    db.session.commit()
    emit_manager_dashboard_update(restaurant.id, "payment_failed", {"order_code": order.order_code})
    record_audit_log("PAYMENT_FAILED", "payment", order.order_code, commit=True)
    flash(t("manager.payment_marked_failed", code=order.order_code), "warning")
    return redirect(url_for("manager.payments"))


@manager_bp.route("/payments/<string:order_code>/refund", methods=["POST"])
@permission_required("manage_payments")
def refund_payment(order_code: str):
    restaurant = get_staff_restaurant()
    if not restaurant:
        return redirect(url_for("manager.payments"))
    order = Order.query.filter_by(order_code=order_code, restaurant_id=restaurant.id).first_or_404()
    pay = order.payment
    if not pay or pay.status != "Paid":
        flash(t("errors.refund_ineligible"), "warning")
        return redirect(url_for("manager.payments"))
    try:
        req_amt = Decimal(str(request.form.get("refund_amount", pay.amount)))
        reason = clean_text(request.form.get("refund_reason", ""), "Refund reason", min_len=2, max_len=255)
        max_refundable = Decimal(str(pay.amount)) - Decimal(str(pay.refund_amount or 0))
        if req_amt <= Decimal("0.00") or req_amt > max_refundable:
            raise ValidationError(t("errors.refund_amount_invalid"))
        staff = get_current_staff()
        pay.refund_amount = Decimal(str(pay.refund_amount or 0)) + req_amt
        pay.refund_status = "Refunded" if pay.refund_amount >= Decimal(str(pay.amount)) else "Partial"
        pay.refund_reason = reason
        pay.refunded_by_id = staff.id if staff else None
        pay.refunded_at = _utcnow()
        db.session.commit()
        record_audit_log(
            "PAYMENT_REFUNDED",
            "payment",
            order.order_code,
            details={"amount": float(req_amt), "status": pay.refund_status, "reason": reason},
            commit=True,
        )
        flash(t("manager.refund_processed", code=order.order_code), "success")
    except (ValidationError, InvalidOperation) as exc:
        flash(str(exc), "danger")
    return redirect(url_for("manager.payments"))


@manager_bp.route("/payments/<string:order_code>/receipt.pdf")
@permission_required("manage_payments")
def manager_receipt_pdf(order_code: str):
    restaurant = get_staff_restaurant()
    if not restaurant:
        return redirect(url_for("manager.payments"))
    order = Order.query.filter_by(order_code=order_code.strip(), restaurant_id=restaurant.id).first_or_404()
    tz_name = getattr(restaurant, "timezone", None) or DEFAULT_TIMEZONE
    gw = resolve_restaurant_gateway_config(restaurant)
    pdf_bytes = build_receipt_pdf(
        order,
        get_restaurant_display_dict(restaurant),
        order.payment,
        tz_name=tz_name,
        printer_note=gw.get("printer_header_note", "") if gw.get("receipt_printer_enabled") else "",
    )
    return Response(
        pdf_bytes,
        mimetype="application/pdf",
        headers={"Content-Disposition": f"attachment; filename=DineFlow_Receipt_{order.order_code}.pdf"},
    )


# ---------- POS Register & Split Payment Terminal ----------
@manager_bp.route("/pos")
@permission_required("manage_payments")
def pos():
    restaurant = get_staff_restaurant()
    ctx = _manager_ctx(restaurant)
    gw = resolve_restaurant_gateway_config(restaurant)
    open_orders, menu_items, tables = [], [], []
    selected_order = None
    selected_code = (request.args.get("order_code") or "").strip()

    if restaurant:
        open_orders = (
            Order.query.filter(
                Order.restaurant_id == restaurant.id,
                Order.status != "Cancelled",
            )
            .order_by(Order.created_at.desc())
            .limit(40)
            .all()
        )
        menu_items = (
            FoodItem.query.filter_by(restaurant_id=restaurant.id, is_available=True)
            .order_by(FoodItem.name.asc())
            .all()
        )
        tables = (
            RestaurantTable.query.filter_by(restaurant_id=restaurant.id, is_active=True)
            .order_by(RestaurantTable.table_number.asc())
            .all()
        )
        if selected_code:
            selected_order = Order.query.filter_by(order_code=selected_code, restaurant_id=restaurant.id).first()
        if selected_order is None and open_orders:
            unpaid_first = [o for o in open_orders if not o.payment or o.payment.status != "Paid"]
            selected_order = unpaid_first[0] if unpaid_first else open_orders[0]

    return render_template(
        "manager/pos.html",
        active_page="manager_pos",
        gw=gw,
        open_orders=open_orders,
        selected_order=selected_order,
        menu_items=menu_items,
        tables=tables,
        **ctx,
    )


@manager_bp.route("/pos/quick-order", methods=["POST"])
@permission_required("manage_payments")
def pos_quick_order():
    restaurant = get_staff_restaurant()
    if not restaurant:
        return redirect(url_for("manager.pos"))
    try:
        table_id = validate_positive_int(request.form.get("table_id"), "Table")
        table = RestaurantTable.query.filter_by(id=table_id, restaurant_id=restaurant.id, is_active=True).first()
        if not table:
            raise ValidationError("Selected table not found.")
        guest_name = clean_text(request.form.get("customer_name") or "Walk-In Guest", "Guest name", min_len=2, max_len=120)
        item_ids = request.form.getlist("item_id")
        quantities = request.form.getlist("qty")
        cart_dict = {}
        for raw_id, raw_qty in zip(item_ids, quantities):
            qty = int(raw_qty or 0)
            if qty <= 0:
                continue
            fid = int(raw_id)
            food = FoodItem.query.filter_by(id=fid, restaurant_id=restaurant.id, is_available=True).first()
            if food:
                cart_dict[str(fid)] = {
                    "food_item_id": food.id,
                    "quantity": min(qty, 50),
                    "addon_ids": [],
                    "note": "POS Order",
                }
        if not cart_dict:
            raise ValidationError("Select at least one menu item with quantity >= 1.")
        order = create_order_transaction(
            restaurant=restaurant,
            table=table,
            customer_name=guest_name,
            customer_phone="",
            order_notes="POS Order",
            payment_method="counter_cash",
            idempotency_key=f"pos-{secrets.token_hex(8)}",
            cart_override=cart_dict,
        )
        flash(f"POS order {order.order_code} created ({format_currency_locale(order.total_amount, restaurant.currency_symbol)}).", "success")
        return redirect(url_for("manager.pos", order_code=order.order_code))
    except (ValidationError, ValueError) as exc:
        flash(str(exc), "danger")
        return redirect(url_for("manager.pos"))


@manager_bp.route("/pos/orders/<string:order_code>/collect", methods=["POST"])
@permission_required("manage_payments")
def pos_collect_payment(order_code: str):
    restaurant = get_staff_restaurant()
    is_json = request.is_json
    if not restaurant:
        return (jsonify({"error": "Restaurant not found."}), 404) if is_json else redirect(url_for("manager.pos"))
    order = Order.query.filter_by(order_code=order_code.strip(), restaurant_id=restaurant.id).first_or_404()
    staff = get_current_staff()
    payload = request.get_json(silent=True) if is_json else request.form
    method = str((payload or {}).get("method") or "cash").strip().lower()
    if method == "upi":
        msg = "Online UPI requires server/webhook verification. Generate a dynamic UPI QR instead of manual force-settling."
        if is_json:
            return jsonify({"error": msg}), 400
        flash(msg, "warning")
        return redirect(url_for("manager.pos", order_code=order.order_code))

    try:
        amt = Decimal(str((payload or {}).get("amount") or "0"))
    except (InvalidOperation, ValueError):
        amt = Decimal("0")
    tendered_raw = (payload or {}).get("tendered_amount")
    tendered_amt = None
    if tendered_raw not in (None, ""):
        try:
            tendered_amt = Decimal(str(tendered_raw))
        except (InvalidOperation, ValueError):
            tendered_amt = None

    txn_ref = clean_text((payload or {}).get("transaction_ref") or "", "Transaction ref", min_len=0, max_len=120, required=False)
    idem = str((payload or {}).get("idempotency_key") or "").strip()[:64] or None

    split_row, dup, err_msg = record_split_payment_leg(
        order=order,
        method=method,
        amount=amt,
        staff=staff,
        transaction_ref=txn_ref,
        tendered_amount=tendered_amt,
        idempotency_key=idem,
        mark_paid=True,
        source="pos_register",
    )
    if err_msg:
        if is_json:
            return jsonify({"error": err_msg}), 400
        flash(err_msg, "danger")
        return redirect(url_for("manager.pos", order_code=order.order_code))

    change_due = Decimal("0.00")
    if method in {"cash", "counter_cash"} and tendered_amt is not None and tendered_amt > split_row.amount:
        change_due = quantize_money(tendered_amt - split_row.amount)

    if is_json:
        return jsonify(
            {
                "order_code": order.order_code,
                "payment_status": order.payment.status,
                "paid_amount": float(order.payment.effective_paid_amount),
                "remaining_balance": float(order.payment.remaining_balance),
                "change_due": float(change_due),
                "duplicate": dup,
                "split_id": split_row.id,
            }
        ), 200
    flash(
        f"Collected {split_row.method_label} {split_row.amount:.2f} on {order.order_code}. Remaining: {order.payment.remaining_balance:.2f}",
        "success",
    )
    return redirect(url_for("manager.pos", order_code=order.order_code))


@manager_bp.route("/pos/orders/<string:order_code>/split-collect", methods=["POST"])
@permission_required("manage_payments")
def pos_split_collect(order_code: str):
    restaurant = get_staff_restaurant()
    if not restaurant:
        return redirect(url_for("manager.pos"))
    order = Order.query.filter_by(order_code=order_code.strip(), restaurant_id=restaurant.id).first_or_404()
    staff = get_current_staff()
    gw = resolve_restaurant_gateway_config(restaurant)
    if not gw.get("split_enabled", True):
        flash("Split payments are disabled for this restaurant.", "warning")
        return redirect(url_for("manager.pos", order_code=order.order_code))

    m1 = (request.form.get("split_method_1") or "cash").strip().lower()
    a1_raw = request.form.get("split_amount_1") or "0"
    m2 = (request.form.get("split_method_2") or "card").strip().lower()
    a2_raw = request.form.get("split_amount_2") or "0"
    ref1 = (request.form.get("split_ref_1") or "").strip()
    ref2 = (request.form.get("split_ref_2") or "").strip()

    try:
        a1 = quantize_money(Decimal(str(a1_raw)))
        a2 = quantize_money(Decimal(str(a2_raw)))
    except (InvalidOperation, ValueError):
        flash("Enter valid numeric split payment amounts.", "danger")
        return redirect(url_for("manager.pos", order_code=order.order_code))

    if a1 <= Decimal("0.00") or a2 <= Decimal("0.00"):
        flash("Both split tender amounts must be greater than zero.", "danger")
        return redirect(url_for("manager.pos", order_code=order.order_code))

    remaining = order.payment.remaining_balance if order.payment else quantize_money(Decimal(str(order.total_amount)))
    if a1 + a2 > remaining:
        flash(f"Split sum ({a1 + a2:.2f}) cannot exceed remaining balance ({remaining:.2f}).", "danger")
        return redirect(url_for("manager.pos", order_code=order.order_code))

    # Collect offline/terminal leg(s) immediately; online UPI leg generates verified QR instead of fake-marking Paid!
    messages = []
    if m1 != "upi":
        sp1, _, err1 = record_split_payment_leg(order, m1, a1, staff=staff, transaction_ref=ref1, mark_paid=True, source="pos_split")
        if err1:
            flash(err1, "danger")
            return redirect(url_for("manager.pos", order_code=order.order_code))
        messages.append(f"{sp1.method_label} {sp1.amount:.2f} settled")

    if m2 != "upi":
        sp2, _, err2 = record_split_payment_leg(order, m2, a2, staff=staff, transaction_ref=ref2, mark_paid=True, source="pos_split")
        if err2:
            flash(err2, "danger")
            return redirect(url_for("manager.pos", order_code=order.order_code))
        messages.append(f"{sp2.method_label} {sp2.amount:.2f} settled")

    if m1 == "upi" or m2 == "upi":
        upi_amt = a1 if m1 == "upi" else a2
        messages.append(f"UPI leg {upi_amt:.2f} ready — scan Dynamic UPI QR below to complete verification.")
        flash(" · ".join(messages), "info")
        return redirect(url_for("manager.pos", order_code=order.order_code, upi_amount=f"{upi_amt:.2f}"))

    flash("Split payment recorded: " + " + ".join(messages), "success")
    return redirect(url_for("manager.pos", order_code=order.order_code))


@manager_bp.route("/pos/orders/<string:order_code>/upi-qr", methods=["POST"])
@permission_required("manage_payments")
def pos_generate_upi_qr(order_code: str):
    restaurant = get_staff_restaurant()
    if not restaurant:
        return jsonify({"error": "Restaurant not found."}), 404
    order = Order.query.filter_by(order_code=order_code.strip(), restaurant_id=restaurant.id).first_or_404()
    gw = resolve_restaurant_gateway_config(restaurant)
    if not gw.get("upi_enabled"):
        return jsonify({"error": "Online UPI payments are disabled in Payment Settings."}), 400
    vpa = gw.get("upi_vpa", "")
    if not is_valid_upi_vpa(vpa):
        return jsonify({"error": "Configure and verify a valid Restaurant UPI ID first."}), 400

    payment = order.payment
    if payment is None:
        payment = Payment(
            order_id=order.id,
            payment_method="upi",
            currency="INR",
            amount=quantize_money(Decimal(str(order.total_amount))),
            paid_amount=Decimal("0.00"),
            status="Pending Verification",
        )
        db.session.add(payment)
        db.session.flush()
    remaining = payment.remaining_balance
    if remaining <= Decimal("0.00"):
        return jsonify({"error": "Order is already fully paid.", "status": "Paid"}), 400

    data = request.get_json(silent=True) or {}
    req_amt = remaining
    if data.get("amount") not in (None, ""):
        try:
            cand = quantize_money(Decimal(str(data.get("amount"))))
            if Decimal("0.00") < cand <= remaining:
                req_amt = cand
        except (InvalidOperation, ValueError):
            pass

    txn_ref = generate_upi_txn_ref(order.order_code)
    payment.upi_txn_ref = txn_ref
    payment.expires_at = _utcnow() + timedelta(minutes=15)
    if payment.effective_paid_amount == Decimal("0.00"):
        payment.status = "Pending Verification"
    # Track pending UPI leg so webhook / verify settles the exact leg amount cleanly
    pending_upi = next((s for s in (payment.splits or []) if s.status == "Pending" and s.method == "upi"), None)
    if pending_upi:
        pending_upi.amount = req_amt
        pending_upi.transaction_ref = txn_ref
    else:
        db.session.add(
            PaymentSplit(
                payment_id=payment.id,
                order_id=order.id,
                restaurant_id=restaurant.id,
                method="upi",
                method_label="UPI QR",
                amount=req_amt,
                status="Pending",
                transaction_ref=txn_ref,
            )
        )
    db.session.commit()

    links = build_upi_links(
        vpa=vpa,
        merchant_name=gw.get("account_display_name") or restaurant.name,
        amount=req_amt,
        order_code=order.order_code,
        txn_ref=txn_ref,
        table_number=order.table.table_number if order.table else "POS",
    )
    return jsonify(
        {
            "order_code": order.order_code,
            "txn_ref": txn_ref,
            "vpa": vpa,
            "merchant_name": gw.get("account_display_name") or restaurant.name,
            "amount": float(req_amt),
            "amount_formatted": format_currency_locale(req_amt, restaurant.currency_symbol),
            "qr_data_url": generate_upi_qr_data_url(links["generic"]),
            "upi_links": links,
            "status_url": url_for("api.api_upi_payment_status", order_code=order.order_code, token=order.tracking_token),
        }
    ), 200


# ---------- Staff Accounts & Access Control ----------
def _generate_secure_temp_password(length: int = 12) -> str:
    upper = "ABCDEFGHJKLMNPQRSTUVWXYZ"
    lower = "abcdefghijkmnopqrstuvwxyz"
    digits = "23456789"
    special = "!@#$%&*"
    pool = upper + lower + digits + special
    chars = [
        secrets.choice(upper),
        secrets.choice(lower),
        secrets.choice(digits),
        secrets.choice(special),
    ] + [secrets.choice(pool) for _ in range(max(4, length - 4))]
    secrets.SystemRandom().shuffle(chars)
    return "".join(chars)


@manager_bp.route("/staff")
@permission_required("manage_staff")
def staff():
    restaurant = get_staff_restaurant()
    ctx = _manager_ctx(restaurant)
    q = (request.args.get("q") or "").strip().lower()
    role_filter = (request.args.get("role") or "").strip().lower()
    status_filter = (request.args.get("status") or "").strip().lower()

    all_staff = (
        Admin.query.filter_by(restaurant_id=restaurant.id).order_by(Admin.created_at.desc()).all()
        if restaurant
        else []
    )
    staff_kpis = {
        "total": len(all_staff),
        "active": sum(1 for s in all_staff if s.is_active),
        "inactive": sum(1 for s in all_staff if not s.is_active),
        "kitchen": sum(1 for s in all_staff if (s.role or "").lower() == "kitchen"),
        "waiter": sum(1 for s in all_staff if (s.role or "").lower() == "waiter"),
    }

    staff_rows = []
    for s in all_staff:
        if role_filter:
            if role_filter == "manager" and not s.is_manager:
                continue
            if role_filter in {"kitchen", "waiter"} and (s.role or "").lower() != role_filter:
                continue
        if status_filter == "active" and not s.is_active:
            continue
        if status_filter == "inactive" and s.is_active:
            continue
        if q:
            haystack = f"{s.full_name} {s.username} {s.email}".lower()
            if q not in haystack:
                continue
        staff_rows.append(s)

    password_history = []
    login_history = []
    if restaurant:
        password_history = (
            AuditLog.query.filter(
                AuditLog.restaurant_id == restaurant.id,
                AuditLog.action.in_(
                    [
                        "STAFF_CREATED",
                        "STAFF_PASSWORD_RESET",
                        "PASSWORD_CHANGED",
                        "MANAGER_PASSWORD_CHANGED",
                    ]
                ),
            )
            .order_by(AuditLog.created_at.desc())
            .limit(25)
            .all()
        )
        login_history = (
            StaffLoginHistory.query.filter(StaffLoginHistory.restaurant_id == restaurant.id)
            .order_by(StaffLoginHistory.created_at.desc())
            .limit(25)
            .all()
        )

    return render_template(
        "manager/staff.html",
        active_page="manager_staff",
        staff_rows=staff_rows,
        staff_kpis=staff_kpis,
        q=request.args.get("q", ""),
        role_filter=role_filter,
        status_filter=status_filter,
        password_history=password_history,
        login_history=login_history,
        **ctx,
    )


@manager_bp.route("/staff/create", methods=["POST"])
@permission_required("manage_staff")
def create_staff():
    restaurant = get_staff_restaurant()
    if not restaurant:
        return redirect(url_for("manager.staff"))
    try:
        username = clean_text(request.form.get("username"), "Username", min_len=3, max_len=64).lower()
        email = clean_text(request.form.get("email"), "Email", min_len=5, max_len=120).lower()
        full_name = clean_text(request.form.get("full_name"), "Full name", min_len=2, max_len=120)
        role = (request.form.get("role") or "waiter").strip().lower()
        if role not in {"manager", "kitchen", "waiter"}:
            raise ValidationError(t("errors.invalid_staff_role"))

        auto_generate = validate_bool(request.form.get("auto_generate"))
        raw_pwd = request.form.get("password") or ""
        generated_pwd = ""
        if auto_generate or not raw_pwd:
            generated_pwd = _generate_secure_temp_password()
            raw_pwd = generated_pwd
        else:
            ok, msg = validate_manager_password_strength(raw_pwd)
            if not ok:
                raise ValidationError(msg)

        if Admin.query.filter((Admin.username == username) | (Admin.email == email)).first():
            raise ValidationError(t("errors.staff_duplicate"))

        default_perms = (
            list(Admin.ALL_PERMISSIONS)
            if role == "manager"
            else (["kitchen_ops"] if role == "kitchen" else ["waiter_ops", "table_status"])
        )
        member = Admin(
            restaurant_id=restaurant.id,
            username=username,
            email=email,
            full_name=full_name,
            role=role,
            permissions_json=json.dumps(default_perms),
            must_change_password=True if generated_pwd else validate_bool(request.form.get("must_change_password")),
            is_active=validate_bool(request.form.get("is_active", True)),
        )
        member.set_password(raw_pwd)
        db.session.add(member)
        emit_manager_notification(
            restaurant_id=restaurant.id,
            event_type="staff_change",
            title=f"New {role} account created: @{username}",
            message=f"Staff member {full_name} added by manager.",
            priority="low",
            commit=False,
        )
        db.session.commit()
        record_audit_log("STAFF_CREATED", "staff", username, {"role": role, "active": member.is_active}, commit=True)
        flash(t("manager.staff_created", username=username), "success")
        if generated_pwd:
            flash(t("manager.generated_temp_notice", username=username, temp_password=generated_pwd), "warning")
    except ValidationError as exc:
        flash(str(exc), "danger")
    return redirect(url_for("manager.staff"))


@manager_bp.route("/staff/<int:staff_id>/edit", methods=["POST"])
@permission_required("manage_staff")
def edit_staff(staff_id: int):
    restaurant = get_staff_restaurant()
    current = get_current_staff()
    member = Admin.query.filter_by(id=staff_id, restaurant_id=restaurant.id).first_or_404() if restaurant else None
    if not member:
        return redirect(url_for("manager.staff"))
    try:
        full_name = clean_text(request.form.get("full_name"), "Full name", min_len=2, max_len=120)
        username_raw = (request.form.get("username") or member.username or "").strip().lower()
        if not re.match(r"^[a-z0-9._-]{3,64}$", username_raw):
            raise ValidationError(t("errors.invalid_username"))
        email = clean_text(request.form.get("email"), "Email", min_len=5, max_len=120).lower()
        new_role = (request.form.get("role") or member.role).strip().lower()
        if new_role not in {"manager", "kitchen", "waiter"}:
            raise ValidationError(t("errors.invalid_staff_role"))

        if current and member.id == current.id and new_role not in Admin.MANAGER_ROLES:
            raise ValidationError(t("errors.cannot_modify_self"))

        dup = Admin.query.filter(
            Admin.id != member.id,
            db.or_(Admin.username == username_raw, Admin.email == email),
        ).first()
        if dup:
            raise ValidationError(t("errors.staff_duplicate"))

        old_username = member.username
        old_role = (member.role or "").lower()
        member.full_name = full_name
        member.username = username_raw
        member.email = email
        if username_raw != old_username:
            member.session_version = int(member.session_version or 1) + 1
        if new_role != old_role and not (old_role == "admin" and new_role == "manager"):
            member.role = new_role
            default_perms = (
                list(Admin.ALL_PERMISSIONS)
                if new_role == "manager"
                else (["kitchen_ops"] if new_role == "kitchen" else ["waiter_ops", "table_status"])
            )
            member.permissions_json = json.dumps(default_perms)
            if username_raw == old_username:
                member.session_version = int(member.session_version or 1) + 1

        emit_manager_notification(
            restaurant_id=restaurant.id,
            event_type="staff_change",
            title=f"Staff details updated for @{member.username}",
            message=f"{full_name} ({member.role})",
            priority="low",
            commit=False,
        )
        db.session.commit()
        record_audit_log(
            "STAFF_UPDATED",
            "staff",
            member.username,
            {
                "old_username": old_username,
                "new_username": member.username,
                "full_name": full_name,
                "email": email,
                "role": member.role,
            },
            commit=True,
        )
        flash(t("manager.staff_updated", username=member.username), "success")
    except ValidationError as exc:
        flash(str(exc), "danger")
    return redirect(url_for("manager.staff"))


@manager_bp.route("/staff/<int:staff_id>/toggle", methods=["POST"])
@permission_required("manage_staff")
def toggle_staff(staff_id: int):
    restaurant = get_staff_restaurant()
    current = get_current_staff()
    member = Admin.query.filter_by(id=staff_id, restaurant_id=restaurant.id).first_or_404() if restaurant else None
    if not member or (current and member.id == current.id):
        flash(t("errors.cannot_modify_self"), "warning")
        return redirect(url_for("manager.staff"))
    member.is_active = not member.is_active
    if not member.is_active:
        member.session_version = int(member.session_version or 1) + 1
    emit_manager_notification(
        restaurant_id=restaurant.id,
        event_type="staff_change",
        title=f"Account @{member.username} {'activated' if member.is_active else 'deactivated'}",
        priority="normal",
        commit=False,
    )
    db.session.commit()
    record_audit_log("STAFF_TOGGLED", "staff", member.username, {"is_active": member.is_active}, commit=True)
    flash(t("manager.staff_updated", username=member.username), "success")
    return redirect(url_for("manager.staff"))


@manager_bp.route("/staff/<int:staff_id>/reset-password", methods=["POST"])
@permission_required("manage_staff")
def reset_staff_password(staff_id: int):
    restaurant = get_staff_restaurant()
    member = Admin.query.filter_by(id=staff_id, restaurant_id=restaurant.id).first_or_404() if restaurant else None
    if not member:
        return redirect(url_for("manager.staff"))
    auto_generate = validate_bool(request.form.get("auto_generate"))
    new_pwd = request.form.get("new_password") or ""
    generated_pwd = ""
    if auto_generate or not new_pwd:
        generated_pwd = _generate_secure_temp_password()
        new_pwd = generated_pwd
    else:
        ok, msg = validate_manager_password_strength(new_pwd)
        if not ok:
            flash(msg, "danger")
            return redirect(url_for("manager.staff"))

    member.set_password(new_pwd)
    member.must_change_password = True if generated_pwd else validate_bool(request.form.get("force_change", True))
    member.session_version = int(member.session_version or 1) + 1
    emit_manager_notification(
        restaurant_id=restaurant.id,
        event_type="staff_change",
        title=f"Password reset triggered for @{member.username}",
        message="Active sessions revoked and password rotation enforced." if member.must_change_password else "Active sessions revoked.",
        priority="high",
        commit=False,
    )
    db.session.commit()
    record_audit_log("STAFF_PASSWORD_RESET", "staff", member.username, {"force_change": member.must_change_password}, commit=True)
    flash(t("manager.password_reset_done", username=member.username), "success")
    if generated_pwd:
        flash(t("manager.generated_temp_notice", username=member.username, temp_password=generated_pwd), "warning")
    return redirect(url_for("manager.staff"))


@manager_bp.route("/staff/<int:staff_id>/revoke-sessions", methods=["POST"])
@permission_required("manage_staff")
def revoke_staff_sessions(staff_id: int):
    restaurant = get_staff_restaurant()
    member = Admin.query.filter_by(id=staff_id, restaurant_id=restaurant.id).first_or_404() if restaurant else None
    if not member:
        return redirect(url_for("manager.staff"))
    member.session_version = int(member.session_version or 1) + 1
    emit_manager_notification(
        restaurant_id=restaurant.id,
        event_type="staff_change",
        title=f"Sessions revoked for @{member.username}",
        priority="normal",
        commit=False,
    )
    db.session.commit()
    record_audit_log("STAFF_SESSIONS_REVOKED", "staff", member.username, commit=True)
    flash(t("manager.sessions_revoked", username=member.username), "success")
    return redirect(request.referrer or url_for("manager.staff"))


@manager_bp.route("/staff/<int:staff_id>/force-password-change", methods=["POST"])
@permission_required("manage_staff")
def force_password_change(staff_id: int):
    restaurant = get_staff_restaurant()
    member = Admin.query.filter_by(id=staff_id, restaurant_id=restaurant.id).first_or_404() if restaurant else None
    if not member:
        return redirect(url_for("manager.staff"))
    member.must_change_password = True
    member.session_version = int(member.session_version or 1) + 1
    emit_manager_notification(
        restaurant_id=restaurant.id,
        event_type="staff_change",
        title=f"Forced password change enabled for @{member.username}",
        message="Active sessions revoked; password update required on next sign in.",
        priority="high",
        commit=False,
    )
    db.session.commit()
    record_audit_log("STAFF_FORCE_PASSWORD_CHANGE", "staff", member.username, commit=True)
    flash(f"Password change required on next login for @{member.username}.", "success")
    return redirect(request.referrer or url_for("manager.staff"))


@manager_bp.route("/access-control")
@permission_required("manage_access")
def access_control():
    restaurant = get_staff_restaurant()
    ctx = _manager_ctx(restaurant)
    staff_rows, login_history = [], []
    if restaurant:
        staff_rows = Admin.query.filter_by(restaurant_id=restaurant.id).order_by(Admin.role.asc(), Admin.username.asc()).all()
        login_history = (
            StaffLoginHistory.query.filter(StaffLoginHistory.restaurant_id == restaurant.id)
            .order_by(StaffLoginHistory.created_at.desc())
            .limit(40)
            .all()
        )
    return render_template(
        "manager/access_control.html",
        active_page="manager_access",
        staff_rows=staff_rows,
        all_permissions=Admin.ALL_PERMISSIONS,
        login_history=login_history,
        **ctx,
    )


@manager_bp.route("/access-control/<int:staff_id>/permissions", methods=["POST"])
@permission_required("manage_access")
def update_permissions(staff_id: int):
    restaurant = get_staff_restaurant()
    current = get_current_staff()
    member = Admin.query.filter_by(id=staff_id, restaurant_id=restaurant.id).first_or_404() if restaurant else None
    if not member:
        return redirect(url_for("manager.access_control"))
    new_role = (request.form.get("role") or member.role).strip().lower()
    if new_role not in {"manager", "admin", "kitchen", "waiter"}:
        new_role = member.role
    if current and member.id == current.id and new_role not in Admin.MANAGER_ROLES:
        flash(t("errors.cannot_modify_self"), "warning")
        return redirect(url_for("manager.access_control"))
    selected = request.form.getlist("permissions")
    allowed_set = set(Admin.ALL_PERMISSIONS) | {"kitchen_ops", "waiter_ops", "table_status"}
    clean_perms = [p for p in selected if p in allowed_set]
    member.role = new_role
    member.permissions_json = json.dumps(clean_perms)
    member.session_version = int(member.session_version or 1) + 1
    emit_manager_notification(
        restaurant_id=restaurant.id,
        event_type="staff_change",
        title=f"Permissions updated for @{member.username}",
        message=f"Role: {new_role} ({len(clean_perms)} permissions)",
        priority="normal",
        commit=False,
    )
    db.session.commit()
    record_audit_log("PERMISSIONS_UPDATED", "staff", member.username, {"role": new_role, "permissions": clean_perms}, commit=True)
    flash(t("manager.permissions_updated", username=member.username), "success")
    return redirect(url_for("manager.access_control"))


# ---------- Centralized Menu & Food Management ----------
@manager_bp.route("/menu")
@permission_required("manage_menu")
def menu():
    restaurant = get_staff_restaurant()
    ctx = _manager_ctx(restaurant)
    categories, menu_items = [], []
    if restaurant:
        categories = (
            FoodCategory.query.filter_by(restaurant_id=restaurant.id)
            .order_by(FoodCategory.display_order.asc(), FoodCategory.id.asc())
            .all()
        )
        menu_items = FoodItem.query.filter_by(restaurant_id=restaurant.id).order_by(FoodItem.id.desc()).all()
    return render_template(
        "manager/menu.html",
        active_page="manager_menu",
        categories=categories,
        menu_items=menu_items,
        **ctx,
    )


@manager_bp.route("/menu/categories/create", methods=["POST"])
@permission_required("manage_menu")
def create_category():
    restaurant = get_staff_restaurant()
    if not restaurant:
        return redirect(url_for("manager.menu"))
    try:
        name = clean_text(request.form.get("name"), "Category name", min_len=2, max_len=80)
        name_gu = clean_text(request.form.get("name_gu", ""), "Gujarati name", min_len=0, max_len=80, required=False)
        name_hi = clean_text(request.form.get("name_hi", ""), "Hindi name", min_len=0, max_len=80, required=False)
        desc = clean_text(request.form.get("description", ""), "Description", min_len=0, max_len=255, required=False)
        existing = FoodCategory.query.filter_by(restaurant_id=restaurant.id, name=name).first()
        if existing:
            raise ValidationError(f"Category '{name}' already exists.")
        cat = FoodCategory(
            restaurant_id=restaurant.id,
            name=name,
            name_gu=name_gu,
            name_hi=name_hi,
            slug=slugify(name),
            description=desc,
        )
        db.session.add(cat)
        db.session.commit()
        record_audit_log("CATEGORY_CREATED", "food_category", str(cat.id), {"name": name}, commit=True)
        flash(t("errors.category_created", name=name), "success")
    except ValidationError as exc:
        flash(str(exc), "danger")
    return redirect(url_for("manager.menu"))


@manager_bp.route("/menu/categories/<int:cat_id>/delete", methods=["POST"])
@permission_required("manage_menu")
def delete_category(cat_id: int):
    restaurant = get_staff_restaurant()
    if not restaurant:
        return redirect(url_for("manager.menu"))
    cat = FoodCategory.query.filter_by(id=cat_id, restaurant_id=restaurant.id).first_or_404()
    if cat.items:
        flash(t("errors.category_in_use", name=cat.name), "warning")
        return redirect(url_for("manager.menu"))
    db.session.delete(cat)
    db.session.commit()
    record_audit_log("CATEGORY_DELETED", "food_category", str(cat_id), {"name": cat.name}, commit=True)
    flash(t("errors.category_removed", name=cat.name), "info")
    return redirect(url_for("manager.menu"))


@manager_bp.route("/menu/items/create", methods=["POST"])
@permission_required("manage_menu")
def create_food_item():
    restaurant = get_staff_restaurant()
    if not restaurant:
        return redirect(url_for("manager.menu"))
    try:
        name = clean_text(request.form.get("name"), "Dish name", min_len=2, max_len=140)
        name_gu = clean_text(request.form.get("name_gu", ""), "Gujarati dish name", min_len=0, max_len=140, required=False)
        name_hi = clean_text(request.form.get("name_hi", ""), "Hindi dish name", min_len=0, max_len=140, required=False)
        cat_id = validate_positive_int(request.form.get("category_id"), "Category", min_val=1, max_val=999999)
        cat = FoodCategory.query.filter_by(id=cat_id, restaurant_id=restaurant.id).first()
        if not cat:
            raise ValidationError(t("errors.category_not_found"))
        price = validate_price(request.form.get("price"))
        prep_time = clean_text(request.form.get("prep_time", "12-15 min"), "Prep time", min_len=2, max_len=40)
        calories = clean_text(request.form.get("calories", ""), "Calories", min_len=0, max_len=40, required=False)
        spice_level = (request.form.get("spice_level") or "Mild").strip()
        if spice_level not in {"None", "Mild", "Medium", "Hot"}:
            spice_level = "Mild"
        allergens_json = parse_allergens(request.form.get("allergens", ""))
        addons_json = parse_addons_text(request.form.get("addons_text", ""))
        is_bestseller = validate_bool(request.form.get("is_bestseller"))
        desc = clean_text(request.form.get("description", ""), "Description", min_len=0, max_len=2000, required=False)
        desc_gu = clean_text(request.form.get("description_gu", ""), "Gujarati description", min_len=0, max_len=2000, required=False)
        desc_hi = clean_text(request.form.get("description_hi", ""), "Hindi description", min_len=0, max_len=2000, required=False)
        short_desc = desc[:140] if desc else f"Freshly prepared {name}."
        short_desc_gu = desc_gu[:140] if desc_gu else ""
        short_desc_hi = desc_hi[:140] if desc_hi else ""
        is_veg = request.form.get("dietary", "veg") == "veg"

        uploaded = save_validated_image(
            request.files.get("image"),
            current_app.config["UPLOAD_FOLDER"],
            current_app.config["ALLOWED_IMAGE_EXTENSIONS"],
        )
        item = FoodItem(
            restaurant_id=restaurant.id,
            category_id=cat.id,
            name=name,
            name_gu=name_gu,
            name_hi=name_hi,
            short_desc=short_desc,
            short_desc_gu=short_desc_gu,
            short_desc_hi=short_desc_hi,
            description=desc or short_desc,
            description_gu=desc_gu,
            description_hi=desc_hi,
            price=price,
            prep_time=prep_time,
            calories=calories,
            spice_level=spice_level,
            allergens_json=allergens_json,
            addons_json=addons_json,
            is_veg=is_veg,
            is_bestseller=is_bestseller,
            image_path=uploaded or "images/dish-pizza.jpg",
            is_available=True,
        )
        db.session.add(item)
        db.session.commit()
        record_audit_log("MENU_ITEM_CREATED", "food_item", str(item.id), {"name": item.name, "price": float(item.price)}, commit=True)
        flash(t("errors.dish_added", name=item.name), "success")
    except ValidationError as exc:
        flash(str(exc), "danger")
    return redirect(url_for("manager.menu"))


@manager_bp.route("/menu/items/<int:item_id>/edit", methods=["POST"])
@permission_required("manage_menu")
def edit_food_item(item_id: int):
    restaurant = get_staff_restaurant()
    if not restaurant:
        return redirect(url_for("manager.menu"))
    item = FoodItem.query.filter_by(id=item_id, restaurant_id=restaurant.id).first_or_404()
    try:
        item.name = clean_text(request.form.get("name"), "Dish name", min_len=2, max_len=140)
        item.name_gu = clean_text(request.form.get("name_gu", ""), "Gujarati dish name", min_len=0, max_len=140, required=False)
        item.name_hi = clean_text(request.form.get("name_hi", ""), "Hindi dish name", min_len=0, max_len=140, required=False)
        cat_id = validate_positive_int(request.form.get("category_id"), "Category", min_val=1, max_val=999999)
        cat = FoodCategory.query.filter_by(id=cat_id, restaurant_id=restaurant.id).first()
        if not cat:
            raise ValidationError(t("errors.category_not_found"))
        item.category_id = cat.id
        item.price = validate_price(request.form.get("price"))
        item.prep_time = clean_text(request.form.get("prep_time", item.prep_time), "Prep time", min_len=2, max_len=40)
        item.calories = clean_text(request.form.get("calories", item.calories), "Calories", min_len=0, max_len=40, required=False)
        spice = (request.form.get("spice_level") or item.spice_level).strip()
        if spice in {"None", "Mild", "Medium", "Hot"}:
            item.spice_level = spice
        if "allergens" in request.form:
            item.allergens_json = parse_allergens(request.form.get("allergens", ""))
        if "addons_text" in request.form:
            item.addons_json = parse_addons_text(request.form.get("addons_text", ""))
        desc = clean_text(request.form.get("description", ""), "Description", min_len=0, max_len=2000, required=False)
        desc_gu = clean_text(request.form.get("description_gu", ""), "Gujarati description", min_len=0, max_len=2000, required=False)
        desc_hi = clean_text(request.form.get("description_hi", ""), "Hindi description", min_len=0, max_len=2000, required=False)
        if desc:
            item.description = desc
            item.short_desc = desc[:140]
        item.description_gu = desc_gu
        item.short_desc_gu = desc_gu[:140] if desc_gu else ""
        item.description_hi = desc_hi
        item.short_desc_hi = desc_hi[:140] if desc_hi else ""
        item.is_veg = request.form.get("dietary", "veg") == "veg"
        item.is_available = validate_bool(request.form.get("is_available"))
        item.is_bestseller = validate_bool(request.form.get("is_bestseller"))
        uploaded = save_validated_image(
            request.files.get("image"),
            current_app.config["UPLOAD_FOLDER"],
            current_app.config["ALLOWED_IMAGE_EXTENSIONS"],
        )
        if uploaded:
            item.image_path = uploaded
        db.session.commit()
        record_audit_log("MENU_ITEM_UPDATED", "food_item", str(item.id), {"name": item.name, "price": float(item.price)}, commit=True)
        flash(t("errors.dish_updated", name=item.name), "success")
    except ValidationError as exc:
        flash(str(exc), "danger")
    return redirect(url_for("manager.menu"))


@manager_bp.route("/menu/items/<int:item_id>/toggle", methods=["POST"])
@permission_required("manage_menu")
def toggle_food_availability(item_id: int):
    restaurant = get_staff_restaurant()
    if not restaurant:
        return redirect(url_for("manager.menu"))
    item = FoodItem.query.filter_by(id=item_id, restaurant_id=restaurant.id).first_or_404()
    item.is_available = not item.is_available
    db.session.commit()
    record_audit_log("MENU_ITEM_TOGGLED", "food_item", str(item.id), {"is_available": item.is_available}, commit=True)
    state_label = t("admin.available") if item.is_available else t("common.sold_out")
    flash(t("errors.dish_marked_state", name=item.name, state=state_label), "info")
    return redirect(url_for("manager.menu"))


@manager_bp.route("/menu/items/<int:item_id>/delete", methods=["POST"])
@permission_required("manage_menu")
def delete_food_item(item_id: int):
    restaurant = get_staff_restaurant()
    if not restaurant:
        return redirect(url_for("manager.menu"))
    item = FoodItem.query.filter_by(id=item_id, restaurant_id=restaurant.id).first_or_404()
    if OrderItem.query.filter_by(food_item_id=item.id).first():
        item.is_available = False
        db.session.commit()
        record_audit_log("MENU_ITEM_ARCHIVED", "food_item", str(item.id), commit=True)
        flash(t("errors.dish_archived", name=item.name), "warning")
    else:
        db.session.delete(item)
        db.session.commit()
        record_audit_log("MENU_ITEM_DELETED", "food_item", str(item_id), {"name": item.name}, commit=True)
        flash(t("errors.dish_deleted", name=item.name), "info")
    return redirect(url_for("manager.menu"))


@manager_bp.route("/api/food", methods=["POST"])
@permission_required("manage_menu")
def api_create_food():
    data = request.get_json(silent=True) or {}
    restaurant = get_staff_restaurant()
    if not restaurant:
        return jsonify({"error": t("errors.no_active_table")}), 400
    try:
        name = clean_text(data.get("name"), "Dish name", min_len=2, max_len=140)
        cat_id = validate_positive_int(data.get("category_id"), "Category ID", min_val=1, max_val=999999)
        cat = FoodCategory.query.filter_by(id=cat_id, restaurant_id=restaurant.id).first()
        if not cat:
            raise ValidationError(t("errors.category_not_found"))
        price = validate_price(data.get("price"))
        item = FoodItem(
            restaurant_id=restaurant.id,
            category_id=cat.id,
            name=name,
            name_gu=clean_text(data.get("name_gu", ""), "Gujarati dish name", min_len=0, max_len=140, required=False),
            name_hi=clean_text(data.get("name_hi", ""), "Hindi dish name", min_len=0, max_len=140, required=False),
            short_desc=clean_text(data.get("short_desc", ""), "Short description", min_len=0, max_len=255, required=False),
            description=clean_text(data.get("description", ""), "Description", min_len=0, max_len=2000, required=False),
            price=price,
            calories=clean_text(data.get("calories", ""), "Calories", min_len=0, max_len=40, required=False),
            spice_level=str(data.get("spice_level", "Mild")).strip() if str(data.get("spice_level", "Mild")).strip() in {"None", "Mild", "Medium", "Hot"} else "Mild",
            is_veg=validate_bool(data.get("is_veg", True)),
            is_bestseller=validate_bool(data.get("is_bestseller", False)),
            is_available=validate_bool(data.get("is_available", True)),
            allergens_json=parse_allergens(data.get("allergens", [])),
            addons_json=parse_addons_text(data.get("addons", [])),
        )
        db.session.add(item)
        db.session.commit()
        record_audit_log("MENU_ITEM_CREATED", "food_item", str(item.id), {"name": item.name}, commit=True)
        return jsonify({"id": item.id, "name": item.name, "price": float(item.price)}), 201
    except ValidationError as exc:
        return jsonify({"error": str(exc)}), 400


@manager_bp.route("/api/food/<int:item_id>", methods=["PUT", "DELETE"])
@permission_required("manage_menu")
def api_food_detail(item_id: int):
    restaurant = get_staff_restaurant()
    item = FoodItem.query.filter_by(id=item_id, restaurant_id=restaurant.id).first() if restaurant else None
    if not item:
        return jsonify({"error": t("errors.dish_not_found")}), 404
    if request.method == "DELETE":
        if OrderItem.query.filter_by(food_item_id=item.id).first():
            item.is_available = False
            db.session.commit()
            return jsonify({"id": item.id, "archived": True}), 200
        db.session.delete(item)
        db.session.commit()
        return jsonify({"deleted": True}), 200
    data = request.get_json(silent=True) or {}
    try:
        if "name" in data:
            item.name = clean_text(data["name"], "Dish name", min_len=2, max_len=140)
        if "price" in data:
            item.price = validate_price(data["price"])
        if "is_available" in data:
            item.is_available = validate_bool(data["is_available"])
        db.session.commit()
        return jsonify({"id": item.id, "name": item.name, "price": float(item.price), "is_available": item.is_available})
    except ValidationError as exc:
        return jsonify({"error": str(exc)}), 400


# ---------- Inventory Management ----------
@manager_bp.route("/inventory")
@permission_required("manage_inventory")
def inventory():
    restaurant = get_staff_restaurant()
    ctx = _manager_ctx(restaurant)
    inv_rows, menu_items = [], []
    if restaurant:
        inv_rows = InventoryItem.query.filter_by(restaurant_id=restaurant.id, is_active=True).order_by(InventoryItem.current_stock.asc(), InventoryItem.item_name.asc()).all()
        menu_items = FoodItem.query.filter_by(restaurant_id=restaurant.id).order_by(FoodItem.name.asc()).all()
    return render_template("manager/inventory.html", active_page="manager_inventory", inv_rows=inv_rows, menu_items=menu_items, **ctx)


@manager_bp.route("/inventory/create", methods=["POST"])
@permission_required("manage_inventory")
def create_inventory_item():
    restaurant = get_staff_restaurant()
    if not restaurant:
        return redirect(url_for("manager.inventory"))
    try:
        item_name = clean_text(request.form.get("item_name"), "Inventory item name", min_len=2, max_len=140)
        sku = clean_text(request.form.get("sku", ""), "SKU", min_len=0, max_len=40, required=False) or f"SKU-{secrets.token_hex(2).upper()}"
        unit = clean_text(request.form.get("unit", "portions"), "Unit", min_len=1, max_len=24)
        stock = max(Decimal("0.00"), Decimal(str(request.form.get("current_stock", "0"))))
        reorder = max(Decimal("0.00"), Decimal(str(request.form.get("reorder_level", "10"))))
        raw_fid = (request.form.get("food_item_id") or "").strip()
        food_item_id = None
        if raw_fid:
            linked = FoodItem.query.filter_by(id=int(raw_fid), restaurant_id=restaurant.id).first()
            if linked:
                food_item_id = linked.id
        inv = InventoryItem(
            restaurant_id=restaurant.id,
            food_item_id=food_item_id,
            sku=sku,
            item_name=item_name,
            unit=unit,
            current_stock=stock,
            reorder_level=reorder,
        )
        db.session.add(inv)
        db.session.flush()
        if inv.is_low_stock:
            check_and_emit_low_inventory(restaurant.id, inv, commit=False)
        db.session.commit()
        record_audit_log("INVENTORY_CREATED", "inventory", inv.sku, {"stock": float(stock)}, commit=True)
        flash(t("manager.inventory_saved", name=inv.item_name), "success")
    except (ValidationError, InvalidOperation, ValueError) as exc:
        flash(str(exc), "danger")
    return redirect(url_for("manager.inventory"))


@manager_bp.route("/inventory/<int:inv_id>/adjust", methods=["POST"])
@permission_required("manage_inventory")
def adjust_inventory(inv_id: int):
    restaurant = get_staff_restaurant()
    inv = InventoryItem.query.filter_by(id=inv_id, restaurant_id=restaurant.id).first_or_404() if restaurant else None
    if not inv:
        return redirect(url_for("manager.inventory"))
    try:
        stock = max(Decimal("0.00"), Decimal(str(request.form.get("current_stock", inv.current_stock))))
        reorder = max(Decimal("0.00"), Decimal(str(request.form.get("reorder_level", inv.reorder_level))))
        inv.current_stock = stock
        inv.reorder_level = reorder
        if inv.is_low_stock:
            check_and_emit_low_inventory(restaurant.id, inv, commit=False)
        db.session.commit()
        record_audit_log("INVENTORY_UPDATED", "inventory", inv.sku, {"stock": float(stock), "reorder": float(reorder)}, commit=True)
        flash(t("manager.inventory_saved", name=inv.item_name), "success")
    except InvalidOperation:
        flash(t("errors.val_invalid_decimal", field="Stock"), "danger")
    return redirect(url_for("manager.inventory"))


# ---------- Tables & QR Code Control ----------
@manager_bp.route("/tables")
@permission_required("manage_tables")
def tables():
    restaurant = get_staff_restaurant()
    ctx = _manager_ctx(restaurant)
    base_url = get_public_base_url(
        configured_base_url=current_app.config.get("BASE_URL"),
        port=current_app.config.get("FLASK_PORT", 5000),
        request_host_url=request.host_url,
    )
    table_list = []
    qr_urls = {}
    if restaurant:
        table_list = (
            RestaurantTable.query.filter_by(restaurant_id=restaurant.id, is_active=True)
            .order_by(RestaurantTable.table_number.asc())
            .all()
        )
        for tbl in table_list:
            qr_urls[tbl.id] = build_table_qr_url(
                tbl.qr_token,
                configured_base_url=current_app.config.get("BASE_URL"),
                port=current_app.config.get("FLASK_PORT", 5000),
                request_host_url=request.host_url,
            )
    return render_template(
        "manager/tables.html",
        active_page="manager_tables",
        tables=table_list,
        qr_urls=qr_urls,
        qr_base_url=base_url,
        **ctx,
    )


@manager_bp.route("/tables/create", methods=["POST"])
@permission_required("manage_tables")
def create_table():
    restaurant = get_staff_restaurant()
    if not restaurant:
        return redirect(url_for("manager.tables"))
    try:
        table_number = clean_text(request.form.get("table_number"), "Table number", min_len=1, max_len=24).upper()
        capacity = validate_positive_int(request.form.get("capacity", 4), "Capacity", min_val=1, max_val=24)
        zone = clean_text(request.form.get("zone", "Main Dining"), "Dining zone", min_len=2, max_len=64)
        existing = RestaurantTable.query.filter_by(restaurant_id=restaurant.id, table_number=table_number).first()
        if existing and existing.is_active:
            raise ValidationError(f"Table '{table_number}' already exists.")
        token = secrets.token_urlsafe(8)
        scan_url = build_table_qr_url(
            token,
            configured_base_url=current_app.config.get("BASE_URL"),
            port=current_app.config.get("FLASK_PORT", 5000),
            request_host_url=request.host_url,
        )
        qr_path = generate_table_qr(scan_url, token, current_app.config["QR_FOLDER"])
        if existing and not existing.is_active:
            existing.is_active = True
            existing.capacity = capacity
            existing.zone = zone
            existing.qr_token = token
            existing.qr_image_path = qr_path
            existing.status = "Available"
        else:
            db.session.add(
                RestaurantTable(
                    restaurant_id=restaurant.id,
                    table_number=table_number,
                    capacity=capacity,
                    zone=zone,
                    qr_token=token,
                    qr_image_path=qr_path,
                )
            )
        db.session.commit()
        record_audit_log("TABLE_CREATED", "table", table_number, {"zone": zone}, commit=True)
        flash(t("errors.table_created", number=table_number), "success")
    except (ValidationError, ValueError, RuntimeError) as exc:
        flash(str(exc), "danger")
    return redirect(url_for("manager.tables"))


@manager_bp.route("/tables/<int:table_id>/regenerate-qr", methods=["POST"])
@permission_required("manage_tables")
def regenerate_table_qr(table_id: int):
    restaurant = get_staff_restaurant()
    if not restaurant:
        return redirect(url_for("manager.tables"))
    tbl = RestaurantTable.query.filter_by(id=table_id, restaurant_id=restaurant.id, is_active=True).first_or_404()
    old_qr = tbl.qr_image_path
    new_token = secrets.token_urlsafe(8)
    scan_url = build_table_qr_url(
        new_token,
        configured_base_url=current_app.config.get("BASE_URL"),
        port=current_app.config.get("FLASK_PORT", 5000),
        request_host_url=request.host_url,
    )
    tbl.qr_token = new_token
    tbl.qr_image_path = generate_table_qr(scan_url, new_token, current_app.config["QR_FOLDER"])
    db.session.commit()
    remove_qr_image(old_qr, current_app.config["QR_FOLDER"])
    record_audit_log("TABLE_QR_REGENERATED", "table", tbl.table_number, commit=True)
    flash(t("errors.qr_regenerated", number=tbl.table_number), "info")
    return redirect(url_for("manager.tables"))


@manager_bp.route("/tables/<int:table_id>/status", methods=["POST"])
@permission_required("manage_tables")
def update_table_status(table_id: int):
    restaurant = get_staff_restaurant()
    if not restaurant:
        return redirect(url_for("manager.tables"))
    tbl = RestaurantTable.query.filter_by(id=table_id, restaurant_id=restaurant.id, is_active=True).first_or_404()
    next_status = (request.form.get("status") or "").strip()
    if next_status in ALLOWED_TABLE_STATUSES:
        tbl.status = next_status
        db.session.commit()
        record_audit_log("TABLE_STATUS_CHANGED", "table", tbl.table_number, {"status": next_status}, commit=True)
        flash(t("errors.table_status_updated", number=tbl.table_number, status=t(f"table_status.{next_status}")), "info")
    return redirect(url_for("manager.tables"))


@manager_bp.route("/tables/<int:table_id>/delete", methods=["POST"])
@permission_required("manage_tables")
def delete_table(table_id: int):
    restaurant = get_staff_restaurant()
    if not restaurant:
        return redirect(url_for("manager.tables"))
    tbl = RestaurantTable.query.filter_by(id=table_id, restaurant_id=restaurant.id, is_active=True).first_or_404()
    old_qr = tbl.qr_image_path
    tnum = tbl.table_number
    if tbl.orders:
        tbl.is_active = False
        db.session.commit()
        flash(t("errors.table_deactivated", number=tnum), "warning")
    else:
        db.session.delete(tbl)
        db.session.commit()
        flash(t("errors.table_deleted", number=tnum), "info")
    remove_qr_image(old_qr, current_app.config["QR_FOLDER"])
    record_audit_log("TABLE_REMOVED", "table", tnum, commit=True)
    return redirect(url_for("manager.tables"))


@manager_bp.route("/api/tables", methods=["GET", "POST"])
@permission_required("manage_tables")
def api_tables():
    restaurant = get_staff_restaurant()
    if not restaurant:
        return jsonify({"error": t("errors.no_active_table")}), 400
    if request.method == "GET":
        tables = RestaurantTable.query.filter_by(restaurant_id=restaurant.id, is_active=True).all()
        return jsonify(
            [
                {
                    "id": tbl.id,
                    "table_number": tbl.table_number,
                    "zone": tbl.zone,
                    "capacity": tbl.capacity,
                    "qr_token": tbl.qr_token,
                    "status": tbl.status,
                }
                for tbl in tables
            ]
        )
    data = request.get_json(silent=True) or {}
    try:
        table_number = clean_text(data.get("table_number"), "Table number", min_len=1, max_len=24).upper()
        capacity = validate_positive_int(data.get("capacity", 4), "Capacity", min_val=1, max_val=24)
        zone = clean_text(data.get("zone", "Main Dining"), "Zone", min_len=2, max_len=64)
        existing = RestaurantTable.query.filter_by(restaurant_id=restaurant.id, table_number=table_number).first()
        if existing and existing.is_active:
            raise ValidationError(f"Table '{table_number}' already exists.")
        token = secrets.token_urlsafe(8)
        scan_url = build_table_qr_url(token, configured_base_url=current_app.config.get("BASE_URL"), port=current_app.config.get("FLASK_PORT", 5000), request_host_url=request.host_url)
        qr_path = generate_table_qr(scan_url, token, current_app.config["QR_FOLDER"])
        if existing and not existing.is_active:
            existing.is_active = True
            existing.capacity = capacity
            existing.zone = zone
            existing.qr_token = token
            existing.qr_image_path = qr_path
            existing.status = "Available"
            tbl = existing
        else:
            tbl = RestaurantTable(restaurant_id=restaurant.id, table_number=table_number, capacity=capacity, zone=zone, qr_token=token, qr_image_path=qr_path)
            db.session.add(tbl)
        db.session.commit()
        record_audit_log("TABLE_CREATED", "table", table_number, {"zone": zone}, commit=True)
        return jsonify({"id": tbl.id, "table_number": tbl.table_number, "qr_token": tbl.qr_token, "qr_url": scan_url}), 201
    except (ValidationError, ValueError, RuntimeError) as exc:
        return jsonify({"error": str(exc)}), 400


# ---------- Restaurant Settings ----------
@manager_bp.route("/settings", methods=["GET", "POST"])
@permission_required("manage_settings")
def settings():
    restaurant = get_staff_restaurant()
    ctx = _manager_ctx(restaurant)
    if request.method == "POST" and restaurant:
        try:
            restaurant.name = clean_text(request.form.get("name"), "Restaurant name", min_len=2, max_len=120)
            restaurant.tagline = clean_text(request.form.get("tagline", ""), "Tagline", min_len=0, max_len=180, required=False)
            restaurant.address = clean_text(request.form.get("address", ""), "Address", min_len=0, max_len=255, required=False)
            restaurant.phone = clean_text(request.form.get("phone", ""), "Phone", min_len=0, max_len=40, required=False)
            sym = clean_text(request.form.get("currency_symbol", "$"), "Currency symbol", min_len=1, max_len=8)
            restaurant.currency_symbol = sym
            tax_pct = Decimal(str(request.form.get("tax_percent", "5")))
            svc_pct = Decimal(str(request.form.get("service_percent", "5")))
            if tax_pct < 0 or tax_pct > 50 or svc_pct < 0 or svc_pct > 50:
                raise ValidationError(t("errors.tax_rate_range"))
            restaurant.tax_rate = (tax_pct / Decimal("100")).quantize(Decimal("0.0001"))
            restaurant.service_charge_rate = (svc_pct / Decimal("100")).quantize(Decimal("0.0001"))
            restaurant.prep_sla_minutes = validate_positive_int(request.form.get("prep_sla_minutes", 20), "Prep SLA", min_val=1, max_val=240)
            restaurant.sound_alerts_enabled = validate_bool(request.form.get("sound_alerts_enabled"))
            restaurant.auto_accept_orders = validate_bool(request.form.get("auto_accept_orders"))
            upi_vpa = (request.form.get("upi_vpa") or "").strip()
            if upi_vpa and not is_valid_upi_vpa(upi_vpa):
                raise ValidationError(t("manager.upi_invalid_vpa"))
            restaurant.upi_vpa = upi_vpa
            restaurant.upi_merchant_name = clean_text(
                request.form.get("upi_merchant_name", ""),
                "UPI Merchant Name",
                min_len=0,
                max_len=120,
                required=False,
            )
            restaurant.upi_enabled = validate_bool(request.form.get("upi_enabled"))
            staff = get_current_staff()
            rps = get_or_create_payment_settings(restaurant)
            rps.upi_vpa = restaurant.upi_vpa
            rps.account_display_name = restaurant.upi_merchant_name or restaurant.name
            rps.upi_enabled = restaurant.upi_enabled
            rps.updated_by_id = staff.id if staff else None
            rps.updated_at = _utcnow()
            db.session.commit()
            record_audit_log("RESTAURANT_SETTINGS_UPDATED", "restaurant", str(restaurant.id), {"currency": sym, "prep_sla": restaurant.prep_sla_minutes, "upi_enabled": restaurant.upi_enabled}, commit=True)
            flash(t("manager.settings_saved"), "success")
            return redirect(url_for("manager.settings"))
        except (ValidationError, InvalidOperation) as exc:
            flash(str(exc), "danger")
    return render_template("manager/settings.html", active_page="manager_settings", **ctx)


@manager_bp.route("/settings/payment", methods=["GET", "POST"])
@permission_required("manage_settings")
def payment_settings():
    restaurant = get_staff_restaurant()
    ctx = _manager_ctx(restaurant)
    if not restaurant:
        return redirect(url_for("manager.dashboard"))

    rps = get_or_create_payment_settings(restaurant)
    db.session.commit()
    tz_name = getattr(restaurant, "timezone", None) or DEFAULT_TIMEZONE

    if request.method == "POST":
        staff = get_current_staff()
        try:
            upi_enabled = validate_bool(request.form.get("upi_enabled"))
            display_name = clean_text(
                request.form.get("account_display_name", restaurant.name),
                "Account display name",
                min_len=2,
                max_len=120,
            )
            provider = (request.form.get("gateway_provider") or "direct_upi").strip().lower()
            if provider not in {"direct_upi", "razorpay"}:
                provider = "direct_upi"
            mode = (request.form.get("gateway_mode") or "test").strip().lower()
            if mode not in {"test", "live"}:
                mode = "test"

            submitted_vpa = (request.form.get("upi_vpa") or "").strip()
            if submitted_vpa and not is_valid_upi_vpa(submitted_vpa):
                raise ValidationError(t("manager.upi_invalid_vpa"))

            key_id = (request.form.get("gateway_key_id") or "").strip()
            key_secret = (request.form.get("gateway_key_secret") or "").strip()
            wh_secret = (request.form.get("gateway_webhook_secret") or "").strip()
            clear_keys = validate_bool(request.form.get("clear_gateway_keys"))

            rps.upi_enabled = upi_enabled
            if "payment_methods_configured" in request.form or "cash_enabled" in request.form:
                rps.cash_enabled = validate_bool(request.form.get("cash_enabled"))
                rps.card_enabled = validate_bool(request.form.get("card_enabled"))
                rps.split_enabled = validate_bool(request.form.get("split_enabled"))
                rps.receipt_printer_enabled = validate_bool(request.form.get("receipt_printer_enabled"))
                rps.printer_header_note = clean_text(
                    request.form.get("printer_header_note", ""),
                    "Receipt printer note",
                    min_len=0,
                    max_len=255,
                    required=False,
                )
                raw_other = (request.form.get("other_methods_input") or "").strip()
                if raw_other:
                    custom_list = [
                        {"label": lbl.strip(), "enabled": True}
                        for lbl in raw_other.replace("\n", ",").split(",")
                        if lbl.strip()
                    ]
                    rps.other_methods_json = json.dumps(parse_other_payment_methods(custom_list), ensure_ascii=False)
                else:
                    rps.other_methods_json = "[]"
            rps.account_display_name = display_name
            rps.gateway_provider = provider
            rps.gateway_mode = mode
            restaurant.upi_enabled = upi_enabled
            restaurant.upi_merchant_name = display_name

            keys_changed = False
            if clear_keys:
                rps.encrypted_key_id = ""
                rps.encrypted_key_secret = ""
                rps.encrypted_webhook_secret = ""
                keys_changed = True
            else:
                if key_id:
                    rps.encrypted_key_id = encrypt_gateway_secret(key_id)
                    keys_changed = True
                if key_secret:
                    rps.encrypted_key_secret = encrypt_gateway_secret(key_secret)
                    keys_changed = True
                if wh_secret:
                    rps.encrypted_webhook_secret = encrypt_gateway_secret(wh_secret)
                    keys_changed = True

            current_active_vpa = (rps.upi_vpa or restaurant.upi_vpa or "").strip()
            vpa_pending_msg = ""
            if submitted_vpa and submitted_vpa != current_active_vpa:
                if not current_active_vpa:
                    # First-time VPA setup activates cleanly + still logs verification timestamp
                    rps.upi_vpa = submitted_vpa
                    restaurant.upi_vpa = submitted_vpa
                    rps.verified_at = _utcnow()
                else:
                    # Require safe 2-step confirmation before overwriting an existing active UPI destination
                    verify_code = secrets.token_hex(3).upper()
                    rps.pending_upi_vpa = submitted_vpa
                    rps.vpa_verify_hash = hashlib.sha256(verify_code.encode("utf-8")).hexdigest()
                    rps.vpa_verify_expires_at = _utcnow() + timedelta(minutes=15)
                    record_audit_log(
                        "UPI_VPA_CHANGE_REQUESTED",
                        "payment_settings",
                        str(restaurant.id),
                        {"current_vpa": current_active_vpa, "pending_vpa": submitted_vpa},
                        commit=False,
                    )
                    vpa_pending_msg = (
                        f"Verification required before switching active UPI ID to {submitted_vpa}. "
                        f"Confirmation code (valid 15m): {verify_code}"
                    )

            rps.updated_by_id = staff.id if staff else None
            rps.updated_at = _utcnow()
            db.session.commit()
            record_audit_log(
                "PAYMENT_SETTINGS_UPDATED",
                "payment_settings",
                str(restaurant.id),
                {
                    "upi_enabled": rps.upi_enabled,
                    "gateway_provider": rps.gateway_provider,
                    "gateway_mode": rps.gateway_mode,
                    "keys_updated": keys_changed,
                },
                commit=True,
            )
            flash(t("manager.settings_saved"), "success")
            if vpa_pending_msg:
                flash(vpa_pending_msg, "warning")
            return redirect(url_for("manager.payment_settings"))
        except ValidationError as exc:
            flash(str(exc), "danger")

    gw = resolve_restaurant_gateway_config(restaurant)
    logs = (
        AuditLog.query.filter(
            AuditLog.restaurant_id == restaurant.id,
            AuditLog.action.in_(
                [
                    "PAYMENT_SETTINGS_UPDATED",
                    "UPI_VPA_CHANGE_REQUESTED",
                    "UPI_VPA_ACTIVATED",
                    "RESTAURANT_SETTINGS_UPDATED",
                ]
            ),
        )
        .order_by(AuditLog.created_at.desc())
        .limit(20)
        .all()
    )
    return render_template(
        "manager/payment_settings.html",
        active_page="manager_payment_settings",
        rps=rps,
        gw=gw,
        updated_at_ist=format_local_datetime(rps.updated_at, tz_name=tz_name),
        verified_at_ist=format_local_datetime(rps.verified_at, tz_name=tz_name),
        payment_setting_logs=logs,
        **ctx,
    )


@manager_bp.route("/settings/payment/verify-vpa", methods=["POST"])
@permission_required("manage_settings")
def verify_pending_upi_vpa():
    restaurant = get_staff_restaurant()
    if not restaurant:
        return redirect(url_for("manager.payment_settings"))

    rps = get_or_create_payment_settings(restaurant)
    staff = get_current_staff()
    code = (request.form.get("verification_code") or "").strip().upper()
    manager_password = request.form.get("manager_password") or ""

    if not rps.pending_upi_vpa or not rps.vpa_verify_hash:
        flash("No pending UPI ID change to verify.", "warning")
        return redirect(url_for("manager.payment_settings"))

    if rps.vpa_verify_expires_at and _utcnow() > rps.vpa_verify_expires_at:
        rps.pending_upi_vpa = ""
        rps.vpa_verify_hash = ""
        rps.vpa_verify_expires_at = None
        db.session.commit()
        flash("UPI verification code expired. Please submit the UPI change again.", "danger")
        return redirect(url_for("manager.payment_settings"))

    code_digest = hashlib.sha256(code.encode("utf-8")).hexdigest()
    code_ok = hmac.compare_digest(code_digest, rps.vpa_verify_hash)
    pwd_ok = bool(staff and staff.check_password(manager_password))

    if not (code_ok and pwd_ok):
        record_audit_log(
            "UPI_VPA_VERIFY_FAILED",
            "payment_settings",
            str(restaurant.id),
            {"pending_vpa": rps.pending_upi_vpa},
            commit=True,
        )
        flash("Invalid verification code or manager password. Active UPI ID unchanged.", "danger")
        return redirect(url_for("manager.payment_settings"))

    old_vpa = rps.upi_vpa
    new_vpa = rps.pending_upi_vpa
    rps.upi_vpa = new_vpa
    restaurant.upi_vpa = new_vpa
    rps.pending_upi_vpa = ""
    rps.vpa_verify_hash = ""
    rps.vpa_verify_expires_at = None
    rps.verified_at = _utcnow()
    rps.updated_by_id = staff.id if staff else None
    rps.updated_at = _utcnow()

    emit_manager_notification(
        restaurant_id=restaurant.id,
        event_type="system_event",
        title=f"Active UPI ID verified & updated to {new_vpa}",
        message=f"Verified by @{staff.username if staff else 'manager'} (previous: {old_vpa or 'unset'})",
        priority="high",
        commit=False,
    )
    db.session.commit()
    record_audit_log(
        "UPI_VPA_ACTIVATED",
        "payment_settings",
        str(restaurant.id),
        {"old_vpa": old_vpa, "new_vpa": new_vpa},
        commit=True,
    )
    flash(f"Verified and activated new UPI ID: {new_vpa}", "success")
    return redirect(url_for("manager.payment_settings"))


# ---------- Reports, System Health & Audit Logs ----------
@manager_bp.route("/reports")
@permission_required("view_reports")
def reports():
    restaurant = get_staff_restaurant()
    ctx = _manager_ctx(restaurant)
    tz_name = (getattr(restaurant, "timezone", None) or DEFAULT_TIMEZONE) if restaurant else DEFAULT_TIMEZONE
    period = request.args.get("period") or "today"
    date_str = request.args.get("date", "")
    start_str = request.args.get("start_date", "")
    end_str = request.args.get("end_date", "")
    resolved = resolve_report_period(
        period=period,
        date_str=date_str,
        start_str=start_str,
        end_str=end_str,
        tz_name=tz_name,
    )
    report = (
        compute_sales_report(
            restaurant.id,
            currency=ctx["restaurant"]["currency"],
            start_utc=resolved["start_utc"],
            end_utc=resolved["end_utc"],
            tz_name=tz_name,
        )
        if restaurant
        else {
            "kpis": {
                "gross_revenue": "$0.00",
                "total_orders": 0,
                "all_orders": 0,
                "completed_orders": 0,
                "cancelled_orders": 0,
                "avg_order_value": "$0.00",
                "paid_orders": 0,
            },
            "daily_revenue": [],
            "top_items": [],
            "category_split": [],
        }
    )
    return render_template(
        "manager/reports.html",
        active_page="manager_reports",
        report=report,
        period_info=resolved,
        filter_params={"period": resolved["period"], "date": date_str, "start_date": start_str, "end_date": end_str},
        **ctx,
    )


def _apply_date_window(query, column, resolved: dict):
    if resolved.get("start_utc") is not None:
        query = query.filter(column >= resolved["start_utc"])
    if resolved.get("end_utc") is not None:
        query = query.filter(column < resolved["end_utc"])
    return query


@manager_bp.route("/history")
@permission_required("view_reports")
def history():
    restaurant = get_staff_restaurant()
    ctx = _manager_ctx(restaurant)
    tz_name = (getattr(restaurant, "timezone", None) or DEFAULT_TIMEZONE) if restaurant else DEFAULT_TIMEZONE
    tab = (request.args.get("tab") or "orders").strip().lower()
    if tab not in {"orders", "payments", "requests", "staff_activity", "login_history", "sales"}:
        tab = "orders"
    period = request.args.get("period") or "today"
    date_str = request.args.get("date", "")
    start_str = request.args.get("start_date", "")
    end_str = request.args.get("end_date", "")
    q = (request.args.get("q") or "").strip()[:80]
    page = max(1, request.args.get("page", 1, type=int) or 1)
    per_page = min(50, max(5, request.args.get("per_page", 15, type=int) or 15))

    resolved = resolve_report_period(
        period=period,
        date_str=date_str,
        start_str=start_str,
        end_str=end_str,
        tz_name=tz_name,
    )
    counts = {"orders": 0, "payments": 0, "requests": 0, "staff_activity": 0, "login_history": 0}
    pagination = None
    items = []
    report = None

    if restaurant:
        orders_q = _apply_date_window(Order.query.filter_by(restaurant_id=restaurant.id), Order.created_at, resolved)
        payments_q = _apply_date_window(
            Payment.query.join(Order).filter(Order.restaurant_id == restaurant.id),
            Payment.created_at,
            resolved,
        )
        requests_q = _apply_date_window(
            CustomerRequest.query.filter_by(restaurant_id=restaurant.id),
            CustomerRequest.created_at,
            resolved,
        )
        audit_q = _apply_date_window(AuditLog.query.filter_by(restaurant_id=restaurant.id), AuditLog.created_at, resolved)
        login_q = _apply_date_window(
            StaffLoginHistory.query.filter_by(restaurant_id=restaurant.id),
            StaffLoginHistory.created_at,
            resolved,
        )

        counts = {
            "orders": orders_q.count(),
            "payments": payments_q.count(),
            "requests": requests_q.count(),
            "staff_activity": audit_q.count(),
            "login_history": login_q.count(),
        }

        like_q = f"%{q}%" if q else ""
        if tab == "orders":
            if like_q:
                orders_q = orders_q.join(RestaurantTable).filter(
                    db.or_(
                        Order.order_code.ilike(like_q),
                        Order.customer_name.ilike(like_q),
                        RestaurantTable.table_number.ilike(like_q),
                    )
                )
            pagination = orders_q.order_by(Order.created_at.desc()).paginate(page=page, per_page=per_page, error_out=False)
            items = pagination.items
        elif tab == "payments":
            if like_q:
                payments_q = payments_q.filter(
                    db.or_(
                        Order.order_code.ilike(like_q),
                        Order.customer_name.ilike(like_q),
                        Payment.transaction_ref.ilike(like_q),
                        Payment.upi_txn_ref.ilike(like_q),
                        Payment.gateway_payment_id.ilike(like_q),
                        Payment.gateway_order_id.ilike(like_q),
                    )
                )
            pagination = payments_q.order_by(Payment.created_at.desc()).paginate(page=page, per_page=per_page, error_out=False)
            items = pagination.items
        elif tab == "requests":
            if like_q:
                requests_q = requests_q.outerjoin(Order).filter(
                    db.or_(
                        CustomerRequest.request_code.ilike(like_q),
                        CustomerRequest.customer_name.ilike(like_q),
                        CustomerRequest.subject.ilike(like_q),
                        Order.order_code.ilike(like_q),
                    )
                )
            pagination = requests_q.order_by(CustomerRequest.created_at.desc()).paginate(page=page, per_page=per_page, error_out=False)
            items = pagination.items
        elif tab == "staff_activity":
            if like_q:
                audit_q = audit_q.filter(
                    db.or_(
                        AuditLog.actor_username.ilike(like_q),
                        AuditLog.action.ilike(like_q),
                        AuditLog.target_id.ilike(like_q),
                    )
                )
            pagination = audit_q.order_by(AuditLog.created_at.desc()).paginate(page=page, per_page=per_page, error_out=False)
            items = pagination.items
        elif tab == "login_history":
            if like_q:
                login_q = login_q.filter(
                    db.or_(
                        StaffLoginHistory.username_attempted.ilike(like_q),
                        StaffLoginHistory.role.ilike(like_q),
                        StaffLoginHistory.failure_reason.ilike(like_q),
                    )
                )
            pagination = login_q.order_by(StaffLoginHistory.created_at.desc()).paginate(page=page, per_page=per_page, error_out=False)
            items = pagination.items
        elif tab == "sales":
            report = compute_sales_report(
                restaurant.id,
                currency=ctx["restaurant"]["currency"],
                start_utc=resolved["start_utc"],
                end_utc=resolved["end_utc"],
                tz_name=tz_name,
            )

    return render_template(
        "manager/history.html",
        active_page="manager_history",
        active_tab=tab,
        counts=counts,
        items=items,
        pagination=pagination,
        report=report,
        period_info=resolved,
        filter_params={
            "period": resolved["period"],
            "date": date_str,
            "start_date": start_str,
            "end_date": end_str,
            "q": q,
            "per_page": per_page,
        },
        **ctx,
    )


@manager_bp.route("/reports/export")
@permission_required("view_reports")
def export_reports_csv():
    restaurant = get_staff_restaurant()
    if not restaurant:
        return redirect(url_for("manager.reports"))
    tz_name = getattr(restaurant, "timezone", None) or DEFAULT_TIMEZONE
    period = request.args.get("period") or "all"
    resolved = resolve_report_period(
        period=period,
        date_str=request.args.get("date", ""),
        start_str=request.args.get("start_date", ""),
        end_str=request.args.get("end_date", ""),
        tz_name=tz_name,
    )
    query = Order.query.filter_by(restaurant_id=restaurant.id)
    if resolved["start_utc"] is not None:
        query = query.filter(Order.created_at >= resolved["start_utc"])
    if resolved["end_utc"] is not None:
        query = query.filter(Order.created_at < resolved["end_utc"])
    orders = query.order_by(Order.created_at.desc()).all()
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(
        [
            "Order Code",
            "Table",
            "Guest Name",
            "Status",
            "Payment Status",
            "Refund Status",
            "Subtotal",
            "Tax",
            "Service",
            "Total",
            "Order Time (IST)",
            "Payment Time (IST)",
            "Prep Duration",
            "Total Duration",
        ]
    )
    for o in orders:
        writer.writerow(
            [
                _csv_safe(o.order_code),
                _csv_safe(o.table.table_number),
                _csv_safe(o.customer_name),
                _csv_safe(o.status),
                _csv_safe(o.payment.status if o.payment else "Unpaid"),
                _csv_safe(o.payment.refund_status if o.payment else "None"),
                f"{o.subtotal:.2f}",
                f"{o.tax_amount:.2f}",
                f"{o.service_charge:.2f}",
                f"{o.total_amount:.2f}",
                format_local_datetime(o.created_at, tz_name=tz_name),
                format_local_datetime(o.payment.paid_at, tz_name=tz_name) if (o.payment and o.payment.paid_at) else "",
                o.prep_duration_display,
                o.total_duration_display,
            ]
        )
    record_audit_log("REPORTS_CSV_EXPORTED", "report", str(restaurant.id), {"rows": len(orders), "period": resolved["period"]}, commit=True)
    return Response(
        buf.getvalue(),
        mimetype="text/csv",
        headers={"Content-Disposition": f"attachment; filename=dineflow_report_{resolved['period']}.csv"},
    )


@manager_bp.route("/system-health")
@permission_required("view_health")
def system_health():
    restaurant = get_staff_restaurant()
    ctx = _manager_ctx(restaurant)
    t0 = time.perf_counter()
    db_ok = True
    try:
        db.session.execute(text("SELECT 1"))
    except Exception:
        db_ok = False
    db_ms = round((time.perf_counter() - t0) * 1000, 2)

    qr_dir = Path(current_app.config["QR_FOLDER"])
    upload_dir = Path(current_app.config["UPLOAD_FOLDER"])
    backups_dir = Path(current_app.root_path).parent / "backups"
    backup_files = sorted(backups_dir.glob("*.*"), key=lambda p: p.stat().st_mtime, reverse=True) if backups_dir.exists() else []

    delayed_count, failed_pay_count, sys_err_count, failed_login_count = 0, 0, 0, 0
    if restaurant:
        cutoff = _utcnow() - timedelta(minutes=int(restaurant.prep_sla_minutes or 20))
        delayed_count = Order.query.filter(
            Order.restaurant_id == restaurant.id,
            Order.status.in_(["Pending", "Preparing"]),
            Order.created_at <= cutoff,
        ).count()
        failed_pay_count = Payment.query.join(Order).filter(Order.restaurant_id == restaurant.id, Payment.status == "Failed").count()
        sys_err_count = ManagerNotification.query.filter_by(restaurant_id=restaurant.id, event_type="system_error", resolution_status="Open").count()
        failed_login_count = StaffLoginHistory.query.filter(
            StaffLoginHistory.restaurant_id == restaurant.id,
            StaffLoginHistory.success.is_(False),
            StaffLoginHistory.created_at >= _utcnow() - timedelta(hours=24),
        ).count()

    health = {
        "db_ok": db_ok,
        "db_latency_ms": db_ms,
        "db_dialect": db.engine.dialect.name,
        "qr_dir_exists": qr_dir.exists(),
        "qr_png_count": len(list(qr_dir.glob("*.png"))) if qr_dir.exists() else 0,
        "upload_dir_exists": upload_dir.exists(),
        "latest_backup": backup_files[0].name if backup_files else "None recorded in ./backups",
        "delayed_orders": delayed_count,
        "failed_payments": failed_pay_count,
        "open_system_errors": sys_err_count,
        "failed_logins_24h": failed_login_count,
    }
    return render_template("manager/system_health.html", active_page="manager_health", health=health, **ctx)


@manager_bp.route("/audit-logs")
@permission_required("view_audit")
def audit_logs():
    restaurant = get_staff_restaurant()
    ctx = _manager_ctx(restaurant)
    q = (request.args.get("q") or "").strip()
    action_filter = (request.args.get("action") or "").strip()
    logs = []
    if restaurant:
        query = AuditLog.query.filter((AuditLog.restaurant_id == restaurant.id) | (AuditLog.restaurant_id.is_(None)))
        if action_filter:
            query = query.filter_by(action=action_filter)
        if q:
            like_q = f"%{q}%"
            query = query.filter(
                (AuditLog.action.ilike(like_q))
                | (AuditLog.actor_username.ilike(like_q))
                | (AuditLog.target_id.ilike(like_q))
            )
        logs = query.order_by(AuditLog.created_at.desc()).limit(100).all()
    return render_template(
        "manager/audit_logs.html",
        active_page="manager_audit",
        logs=logs,
        filters={"q": q, "action": action_filter},
        **ctx,
    )

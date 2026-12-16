from datetime import datetime, timezone
from flask import Blueprint, flash, jsonify, redirect, render_template, request, url_for
from app.extensions import db
from app.i18n import get_locale, t
from app.models import BillRequest, CustomerRequest, RestaurantTable, WaiterCall
from app.realtime import (
    emit_waiter_request_status_updated,
    serialize_bill_request,
    serialize_customer_request_for_staff,
    serialize_waiter_call,
)
from app.services import get_restaurant_display_dict
from app.utils.auth import get_current_staff, get_staff_restaurant, record_audit_log, waiter_required
from app.utils.billing import ALLOWED_TABLE_STATUSES
from app.utils.validators import ValidationError, clean_text

waiter_bp = Blueprint("waiter", __name__)

ACTIVE_WAITER_CALL_STATUSES = ("Open", "Assigned", "Accepted", "In Progress")


def _utcnow():
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _fetch_waiter_desk_state(restaurant, staff):
    if not restaurant:
        return [], [], [], []
    waiter_calls = (
        WaiterCall.query.filter(
            WaiterCall.restaurant_id == restaurant.id,
            WaiterCall.status.in_(ACTIVE_WAITER_CALL_STATUSES),
        )
        .order_by(WaiterCall.created_at.desc())
        .all()
    )
    bill_requests = (
        BillRequest.query.filter_by(restaurant_id=restaurant.id, status="Open")
        .order_by(BillRequest.created_at.desc())
        .all()
    )
    req_q = CustomerRequest.query.filter(
        CustomerRequest.restaurant_id == restaurant.id,
        CustomerRequest.status.in_(["New", "Assigned", "Accepted", "In Progress"]),
    )
    if staff and not staff.is_manager:
        req_q = req_q.filter(CustomerRequest.assigned_staff_id == staff.id)
    assigned_requests = req_q.order_by(CustomerRequest.created_at.desc()).all()
    tables = (
        RestaurantTable.query.filter_by(restaurant_id=restaurant.id, is_active=True)
        .order_by(RestaurantTable.table_number.asc())
        .all()
    )
    return waiter_calls, bill_requests, assigned_requests, tables


@waiter_bp.route("/waiter")
@waiter_bp.route("/waiter/dashboard")
@waiter_required
def dashboard():
    restaurant = get_staff_restaurant()
    staff = get_current_staff()
    waiter_calls, bill_requests, assigned_requests, tables = _fetch_waiter_desk_state(restaurant, staff)
    return render_template(
        "waiter/dashboard.html",
        restaurant=get_restaurant_display_dict(restaurant),
        waiter_calls=waiter_calls,
        bill_requests=bill_requests,
        assigned_requests=assigned_requests,
        tables=tables,
        current_staff=staff,
        active_page="waiter",
    )


@waiter_bp.route("/waiter/api/feed", methods=["GET"])
@waiter_required
def api_waiter_feed():
    """Authoritative snapshot for reconnect sync & polling fallback scoped to waiter's restaurant."""
    restaurant = get_staff_restaurant()
    staff = get_current_staff()
    lang = get_locale()
    waiter_calls, bill_requests, assigned_requests, tables = _fetch_waiter_desk_state(restaurant, staff)
    sound_enabled = bool(
        (restaurant.sound_alerts_enabled if restaurant else True)
        and (staff.sound_alerts_enabled if staff else True)
    )
    return jsonify(
        {
            "restaurant_id": restaurant.id if restaurant else None,
            "sound_enabled": sound_enabled,
            "waiter_calls": [serialize_waiter_call(c, lang=lang) for c in waiter_calls],
            "bill_requests": [serialize_bill_request(b) for b in bill_requests],
            "assigned_requests": [serialize_customer_request_for_staff(r) for r in assigned_requests],
            "tables": [
                {"id": tbl.id, "table_number": tbl.table_number, "zone": tbl.zone, "status": tbl.status}
                for tbl in tables
            ],
        }
    ), 200


@waiter_bp.route("/waiter/api/sound", methods=["POST"])
@waiter_required
def api_toggle_waiter_sound():
    staff = get_current_staff()
    if staff is None:
        return jsonify({"sound_enabled": False}), 401
    staff.sound_alerts_enabled = not bool(staff.sound_alerts_enabled)
    db.session.commit()
    return jsonify({"sound_enabled": bool(staff.sound_alerts_enabled)}), 200


@waiter_bp.route("/waiter/tables/<int:table_id>/status", methods=["POST"])
@waiter_required
def update_table_status(table_id: int):
    restaurant = get_staff_restaurant()
    if not restaurant:
        return redirect(url_for("waiter.dashboard"))
    tbl = RestaurantTable.query.filter_by(id=table_id, restaurant_id=restaurant.id, is_active=True).first_or_404()
    next_status = (request.form.get("status") or "").strip()
    if next_status in ALLOWED_TABLE_STATUSES:
        tbl.status = next_status
        db.session.commit()
        record_audit_log("WAITER_TABLE_STATUS", "table", tbl.table_number, {"status": next_status}, commit=True)
        flash(t("errors.table_status_updated", number=tbl.table_number, status=t(f"table_status.{next_status}")), "info")
    return redirect(url_for("waiter.dashboard"))


@waiter_bp.route("/waiter/requests/<int:req_id>/update", methods=["POST"])
@waiter_required
def update_assigned_request(req_id: int):
    restaurant = get_staff_restaurant()
    staff = get_current_staff()
    req_obj = CustomerRequest.query.filter_by(id=req_id, restaurant_id=restaurant.id).first_or_404() if restaurant else None
    if not req_obj or (staff and not staff.is_manager and req_obj.assigned_staff_id != staff.id):
        flash(t("errors.permission_denied"), "danger")
        return redirect(url_for("waiter.dashboard")), 403
    new_status = (request.form.get("status") or req_obj.status).strip()
    if new_status in {"Assigned", "Accepted", "In Progress", "Resolved", "Cancelled"}:
        req_obj.status = new_status
        if new_status in {"Resolved", "Cancelled"}:
            req_obj.resolved_at = _utcnow()
    try:
        reply = clean_text(request.form.get("customer_reply", req_obj.customer_reply), "Reply", min_len=0, max_len=600, required=False)
        req_obj.customer_reply = reply
        db.session.commit()
        record_audit_log("WAITER_REQUEST_UPDATED", "customer_request", req_obj.request_code, {"status": req_obj.status}, commit=True)
        emit_waiter_request_status_updated(restaurant.id, serialize_customer_request_for_staff(req_obj))
        flash(t("manager.request_updated", code=req_obj.request_code), "success")
    except ValidationError as exc:
        flash(str(exc), "danger")
    return redirect(url_for("waiter.dashboard"))

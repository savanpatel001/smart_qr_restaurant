from datetime import datetime, timedelta, timezone
from decimal import Decimal
import hmac
import json
import secrets
from urllib.error import HTTPError, URLError
from flask import Blueprint, current_app, jsonify, make_response, request, session, url_for
from app.extensions import csrf, db
from app.i18n import (
    LANG_COOKIE_NAME,
    get_client_bundle,
    get_locale,
    is_supported_language,
    t,
    translate_waiter_reason,
)
from app.models import (
    Admin,
    BillRequest,
    CustomerRequest,
    FoodCategory,
    FoodItem,
    Order,
    Payment,
    Restaurant,
    RestaurantTable,
    Review,
    WaiterCall,
)
from app.realtime import (
    emit_kitchen_order_status_updated,
    emit_manager_dashboard_update,
    emit_new_kitchen_order,
    emit_new_waiter_request,
    emit_waiter_request_status_updated,
    serialize_bill_request,
    serialize_customer_request_for_staff,
    serialize_kitchen_order,
    serialize_waiter_call,
)
from app.services import (
    add_item_to_cart,
    build_cart_summary,
    create_order_transaction,
    emit_manager_notification,
    get_kds_orders,
    get_restaurant_display_dict,
    get_session_cart,
    resolve_active_restaurant,
    resolve_active_table,
    save_session_cart,
)
from app.utils.auth import (
    admin_required,
    get_current_staff,
    get_staff_restaurant,
    is_order_authorized,
    kitchen_required,
    record_audit_log,
    staff_required,
)
from app.utils.billing import is_valid_status_transition, quantize_money
from app.utils.qr_helper import build_table_qr_url, generate_table_qr, remove_qr_image
from app.utils.timezone import DEFAULT_TIMEZONE, format_local_datetime
from app.utils.upi_payment import (
    ALLOWED_UPI_APPS,
    build_upi_links,
    check_and_expire_payment,
    create_razorpay_order_remote,
    fetch_razorpay_payment_remote,
    generate_upi_qr_data_url,
    generate_upi_txn_ref,
    has_processed_payment_event,
    is_valid_upi_vpa,
    record_payment_status_change,
    record_upi_payment_failure,
    resolve_restaurant_gateway_config,
    settle_upi_payment_verified,
    verify_razorpay_checkout_signature,
    verify_razorpay_webhook_signature,
)
from app.utils.validators import (
    ValidationError,
    clean_text,
    parse_addons_text,
    parse_allergens,
    validate_bool,
    validate_positive_int,
    validate_price,
    validate_rating,
)

api_bp = Blueprint("api", __name__, url_prefix="/api")


def _utc_now():
    return datetime.now(timezone.utc).replace(tzinfo=None)


# ---------- Language Switch API ----------
@api_bp.route("/language", methods=["POST"])
def api_set_language():
    data = request.get_json(silent=True) or {}
    lang = str(data.get("lang", "")).strip().lower()
    if not is_supported_language(lang):
        return jsonify({"error": "Unsupported language. Choose en, gu, or hi."}), 400

    session["lang"] = lang
    staff = get_current_staff()
    if staff is not None:
        staff.preferred_lang = lang
        db.session.commit()

    restaurant = get_staff_restaurant() if staff else resolve_active_restaurant()
    currency = get_restaurant_display_dict(restaurant)["currency"]
    resp = make_response(jsonify({"lang": lang, "bundle": get_client_bundle(lang, currency=currency)}), 200)
    resp.set_cookie(LANG_COOKIE_NAME, lang, max_age=60 * 60 * 24 * 365, samesite="Lax")
    return resp


# ---------- Public Menu & Cart APIs ----------
@api_bp.route("/menu", methods=["GET"])
def api_menu():
    restaurant = resolve_active_restaurant()
    if not restaurant:
        return jsonify({"categories": [], "items": []})

    lang = get_locale()
    categories = FoodCategory.query.filter_by(restaurant_id=restaurant.id, is_active=True).all()
    items = FoodItem.query.filter_by(restaurant_id=restaurant.id).all()
    return jsonify(
        {
            "categories": [
                {"id": c.id, "name": c.localized_name(lang), "slug": c.slug} for c in categories
            ],
            "items": [
                {
                    "id": m.id,
                    "category_id": m.category_id,
                    "category_name": m.category.localized_name(lang),
                    "name": m.localized_name(lang),
                    "price": float(m.price),
                    "is_veg": m.is_veg,
                    "is_available": m.is_available,
                    "image_path": m.image_path,
                }
                for m in items
            ],
        }
    )


@api_bp.route("/cart", methods=["GET"])
def api_get_cart():
    restaurant = resolve_active_restaurant()
    resolve_active_table(restaurant)
    summary = build_cart_summary(restaurant)
    summary.pop("totals_decimal", None)
    return jsonify(summary)


@api_bp.route("/cart/add", methods=["POST"])
def api_add_cart():
    data = request.get_json(silent=True) or {}
    restaurant = resolve_active_restaurant()
    resolve_active_table(restaurant)
    try:
        food_id = validate_positive_int(data.get("food_item_id"), "Food item ID", min_val=1, max_val=999999)
        quantity = data.get("quantity", 1)
        addon_ids = data.get("addon_ids") or []
        if not isinstance(addon_ids, list):
            raise ValidationError("addon_ids must be a list.")
        note = data.get("note", "")

        add_item_to_cart(
            food_id,
            quantity,
            [str(a) for a in addon_ids],
            note,
            restaurant_id=restaurant.id if restaurant else None,
        )
        summary = build_cart_summary(restaurant)
        summary.pop("totals_decimal", None)
        return jsonify(summary), 200
    except ValidationError as exc:
        return jsonify({"error": str(exc)}), 400


@api_bp.route("/cart/update", methods=["POST"])
def api_update_cart():
    data = request.get_json(silent=True) or {}
    restaurant = resolve_active_restaurant()
    resolve_active_table(restaurant)
    line_key = str(data.get("line_key", ""))
    raw_qty = data.get("quantity", 1)
    if isinstance(raw_qty, bool):
        return jsonify({"error": t("errors.invalid_quantity")}), 400
    try:
        quantity = int(raw_qty)
    except (ValueError, TypeError):
        return jsonify({"error": t("errors.invalid_quantity")}), 400
    if quantity < 0 or quantity > 20:
        return jsonify({"error": t("errors.quantity_range")}), 400

    cart = get_session_cart()
    if line_key not in cart:
        return jsonify({"error": t("errors.cart_item_not_found")}), 404

    if quantity == 0:
        del cart[line_key]
    else:
        cart[line_key]["quantity"] = quantity
    save_session_cart(cart)
    summary = build_cart_summary(restaurant)
    summary.pop("totals_decimal", None)
    return jsonify(summary), 200


@api_bp.route("/cart/remove", methods=["POST"])
def api_remove_cart():
    data = request.get_json(silent=True) or {}
    restaurant = resolve_active_restaurant()
    resolve_active_table(restaurant)
    line_key = str(data.get("line_key", ""))
    cart = get_session_cart()
    cart.pop(line_key, None)
    save_session_cart(cart)
    summary = build_cart_summary(restaurant)
    summary.pop("totals_decimal", None)
    return jsonify(summary), 200


@api_bp.route("/cart/clear", methods=["POST"])
def api_clear_cart():
    restaurant = resolve_active_restaurant()
    resolve_active_table(restaurant)
    save_session_cart({})
    summary = build_cart_summary(restaurant)
    summary.pop("totals_decimal", None)
    return jsonify(summary), 200


# ---------- Customer Ordering & Tracking APIs ----------
@api_bp.route("/orders", methods=["POST"])
def api_place_order():
    data = request.get_json(silent=True) or {}
    restaurant = resolve_active_restaurant()
    table = resolve_active_table(restaurant)
    if not restaurant or not table:
        return jsonify({"error": t("errors.no_active_table")}), 400

    try:
        order = create_order_transaction(
            restaurant=restaurant,
            table=table,
            customer_name=data.get("customer_name", ""),
            customer_phone=data.get("customer_phone", ""),
            order_notes=data.get("notes", ""),
            payment_method=data.get("payment_method", "counter_cash"),
            idempotency_key=data.get("idempotency_key"),
        )
        emit_new_kitchen_order(restaurant.id, serialize_kitchen_order(order, lang=get_locale()))
        return jsonify(
            {
                "order_code": order.order_code,
                "tracking_token": order.tracking_token,
                "table_number": table.table_number,
                "status": order.status,
                "payment_method": order.payment.payment_method if order.payment else "counter_cash",
                "payment_status": order.payment.status if order.payment else "Pending Counter",
                "subtotal": float(order.subtotal),
                "tax_amount": float(order.tax_amount),
                "service_charge": float(order.service_charge),
                "total_amount": float(order.total_amount),
                "redirect_url": url_for(
                    "customer.track_order",
                    code=order.order_code,
                    token=order.tracking_token,
                ),
            }
        ), 201
    except ValidationError as exc:
        return jsonify({"error": str(exc)}), 400


@api_bp.route("/orders/<string:order_code>", methods=["GET"])
def api_get_order(order_code: str):
    supplied_token = request.args.get("token") or request.headers.get("X-Order-Token")
    order = Order.query.filter_by(order_code=order_code).first()
    if not is_order_authorized(order, supplied_token=supplied_token):
        return jsonify({"error": t("errors.order_access_denied")}), 403
    return jsonify(
        {
            "order_code": order.order_code,
            "table_number": order.table.table_number,
            "customer_name": order.customer_name,
            "status": order.status,
            "status_label": t(f"status.{order.status}"),
            "payment_status": order.payment.status if order.payment else "Unpaid",
            "subtotal": float(order.subtotal),
            "tax_amount": float(order.tax_amount),
            "service_charge": float(order.service_charge),
            "total_amount": float(order.total_amount),
            "items": [
                {
                    "name": i.item_name_snapshot,
                    "quantity": i.quantity,
                    "unit_price": float(i.unit_price_snapshot),
                    "line_total": float(i.line_total),
                }
                for i in order.items
            ],
        }
    )


@api_bp.route("/customer/order-alerts", methods=["GET"])
def api_customer_order_alerts():
    """Return Ready orders belonging strictly to the current customer session."""
    owned = session.get("owned_orders")
    if not isinstance(owned, dict) or not owned:
        return jsonify({"ready_orders": []}), 200

    restaurant = resolve_active_restaurant()
    if not restaurant:
        return jsonify({"ready_orders": []}), 200

    candidates = (
        Order.query.filter(
            Order.restaurant_id == restaurant.id,
            Order.order_code.in_(list(owned.keys())),
            Order.status == "Ready",
        )
        .order_by(Order.updated_at.desc())
        .all()
    )
    ready_orders = [
        {
            "order_code": o.order_code,
            "table_number": o.table.table_number,
            "status_label": t(f"status.{o.status}"),
            "tracking_url": url_for("customer.track_order", code=o.order_code, token=o.tracking_token),
        }
        for o in candidates
        if is_order_authorized(o)
    ]
    return jsonify({"ready_orders": ready_orders}), 200


@api_bp.route("/kitchen/orders", methods=["GET"])
@kitchen_required
def api_kitchen_orders():
    """Live feed of kitchen orders, waiter calls & bill requests scoped strictly to staff restaurant."""
    restaurant = get_staff_restaurant()
    if not restaurant:
        return jsonify({"orders": [], "waiter_calls": [], "bill_requests": []})

    lang = get_locale()
    tz_name = getattr(restaurant, "timezone", None) or DEFAULT_TIMEZONE
    orders = get_kds_orders(restaurant.id)
    calls = (
        WaiterCall.query.filter(
            WaiterCall.restaurant_id == restaurant.id,
            WaiterCall.status.in_(["Open", "Assigned", "Accepted", "In Progress"]),
        )
        .order_by(WaiterCall.created_at.desc())
        .all()
    )
    bills = (
        BillRequest.query.filter_by(restaurant_id=restaurant.id, status="Open")
        .order_by(BillRequest.created_at.desc())
        .all()
    )

    return jsonify(
        {
            "orders": [
                {
                    "order_code": o.order_code,
                    "table_number": o.table.table_number,
                    "customer_name": o.customer_name,
                    "status": o.status,
                    "status_label": t(f"status.{o.status}"),
                    "notes": o.notes,
                    "placed_at": format_local_datetime(o.created_at, tz_name=tz_name, fmt="%I:%M %p"),
                    "created_at_iso": o.created_at.isoformat() + "Z" if o.created_at else "",
                    "items": [
                        {
                            "name": i.food_item.localized_name(lang) if i.food_item else i.item_name_snapshot,
                            "quantity": i.quantity,
                            "addons_text": i.addons_text,
                            "special_note": i.special_note,
                        }
                        for i in o.items
                    ],
                }
                for o in orders
            ],
            "waiter_calls": [
                {
                    "id": c.id,
                    "table_number": c.table.table_number,
                    "reason": translate_waiter_reason(c.reason, lang=lang),
                    "note": c.note,
                    "time": format_local_datetime(c.created_at, tz_name=tz_name, fmt="%I:%M %p"),
                }
                for c in calls
            ],
            "bill_requests": [
                {
                    "id": b.id,
                    "table_number": b.table.table_number,
                    "order_code": b.order.order_code if b.order else "",
                    "payment_preference": b.payment_preference,
                    "note": b.note,
                    "time": format_local_datetime(b.created_at, tz_name=tz_name, fmt="%I:%M %p"),
                }
                for b in bills
            ],
        }
    )


@api_bp.route("/orders/<string:order_code>/status", methods=["POST"])
@kitchen_required
def api_update_order_status(order_code: str):
    restaurant = get_staff_restaurant()
    if not restaurant:
        return jsonify({"error": t("errors.order_not_found")}), 404
    data = request.get_json(silent=True) or {}
    next_status = str(data.get("status", "")).strip()
    order = Order.query.filter_by(order_code=order_code, restaurant_id=restaurant.id).first()
    if not order:
        return jsonify({"error": t("errors.order_not_found")}), 404

    if not is_valid_status_transition(order.status, next_status):
        return jsonify(
            {"error": t("errors.invalid_transition", current=order.status, next=next_status)}
        ), 400

    prev_status = order.status
    order.status = next_status
    order.record_status_timestamp(next_status, ts=_utc_now())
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
            title=f"Order {order.order_code} cancelled at Kitchen",
            message=f"Table {order.table.table_number} order marked Cancelled.",
            priority="high",
            table_id=order.table_id,
            order_id=order.id,
            commit=False,
        )
    db.session.commit()
    record_audit_log("ORDER_STATUS_CHANGED", "order", order.order_code, {"from": prev_status, "to": next_status}, commit=True)
    emit_kitchen_order_status_updated(restaurant.id, serialize_kitchen_order(order, lang=get_locale()))
    return jsonify(
        {
            "order_code": order.order_code,
            "status": order.status,
            "status_label": t(f"status.{order.status}"),
        }
    ), 200


@api_bp.route("/orders/<string:order_code>/served", methods=["POST"])
@staff_required
def api_mark_order_served(order_code: str):
    """Record exact food serving timestamp (served_at) by waiter, kitchen, or manager."""
    restaurant = get_staff_restaurant()
    if not restaurant:
        return jsonify({"error": t("errors.order_not_found")}), 404
    order = Order.query.filter_by(order_code=order_code, restaurant_id=restaurant.id).first()
    if not order:
        return jsonify({"error": t("errors.order_not_found")}), 404
    if order.status == "Cancelled":
        return jsonify({"error": "Cannot mark cancelled order as served."}), 400
    now = _utc_now()
    if order.served_at is None:
        order.served_at = now
    db.session.commit()
    record_audit_log("ORDER_SERVED", "order", order.order_code, {"served_at": order.served_at.isoformat()}, commit=True)
    emit_manager_dashboard_update(restaurant.id, "order_served", {"order_code": order.order_code})
    return jsonify({"order_code": order.order_code, "served_at": order.served_at.isoformat() + "Z"}), 200


@api_bp.route("/waiter-call", methods=["POST"])
def api_waiter_call():
    data = request.get_json(silent=True) or {}
    restaurant = resolve_active_restaurant()
    table = resolve_active_table(restaurant)
    if not restaurant or not table:
        return jsonify({"error": "Active table required."}), 400
    try:
        reason = clean_text(data.get("reason"), "Assistance reason", min_len=2, max_len=160)
        note = clean_text(data.get("note", ""), "Note", min_len=0, max_len=255, required=False)
        call = WaiterCall(
            restaurant_id=restaurant.id,
            table_id=table.id,
            reason=reason,
            note=note,
            status="Open",
        )
        db.session.add(call)
        db.session.flush()
        emit_manager_notification(
            restaurant_id=restaurant.id,
            event_type="waiter_call",
            title=f"Waiter call at Table {table.table_number}",
            message=f"{translate_waiter_reason(reason)} {f'({note})' if note else ''}".strip(),
            priority="high",
            table_id=table.id,
            commit=False,
        )
        db.session.commit()
        payload = serialize_waiter_call(call, lang=get_locale())
        emit_new_waiter_request(restaurant.id, payload)
        return jsonify({"id": call.id, "table_number": table.table_number, "status": call.status, "created_at": payload["created_at"]}), 201
    except ValidationError as exc:
        return jsonify({"error": str(exc)}), 400


@api_bp.route("/waiter-calls/<int:call_id>/status", methods=["POST"])
@staff_required
def api_update_waiter_call_status(call_id: int):
    restaurant = get_staff_restaurant()
    if not restaurant:
        return jsonify({"error": t("errors.waiter_call_not_found")}), 404
    call = WaiterCall.query.filter_by(id=call_id, restaurant_id=restaurant.id).first()
    if not call:
        return jsonify({"error": t("errors.waiter_call_not_found")}), 404

    data = request.get_json(silent=True) or {}
    next_status = str(data.get("status", "")).strip()
    allowed = {"Open", "Assigned", "Accepted", "In Progress", "Resolved", "Cancelled"}
    if next_status not in allowed:
        return jsonify({"error": f"Invalid status '{next_status}'."}), 400

    now = _utc_now()
    staff = get_current_staff()
    assigned_id = data.get("assigned_staff_id")
    if assigned_id:
        assignee = Admin.query.filter_by(id=int(assigned_id), restaurant_id=restaurant.id, is_active=True).first()
        if assignee:
            call.assigned_staff_id = assignee.id
            if call.assigned_at is None:
                call.assigned_at = now
    elif next_status in {"Accepted", "In Progress"} and staff and not call.assigned_staff_id:
        call.assigned_staff_id = staff.id
        if call.assigned_at is None:
            call.assigned_at = now

    call.status = next_status
    if next_status in {"Accepted", "In Progress"} and call.accepted_at is None:
        call.accepted_at = now
    if next_status in {"Resolved", "Cancelled"}:
        call.resolved_at = now
    db.session.commit()
    record_audit_log("WAITER_CALL_STATUS_UPDATED", "waiter_call", str(call.id), {"status": call.status}, commit=True)
    payload = serialize_waiter_call(call, lang=get_locale())
    emit_waiter_request_status_updated(restaurant.id, payload)
    return jsonify(payload), 200


@api_bp.route("/waiter-calls/<int:call_id>/resolve", methods=["POST"])
@staff_required
def api_resolve_waiter_call(call_id: int):
    restaurant = get_staff_restaurant()
    if not restaurant:
        return jsonify({"error": t("errors.waiter_call_not_found")}), 404
    call = WaiterCall.query.filter_by(id=call_id, restaurant_id=restaurant.id).first()
    if not call:
        return jsonify({"error": t("errors.waiter_call_not_found")}), 404
    call.status = "Resolved"
    call.resolved_at = _utc_now()
    db.session.commit()
    payload = serialize_waiter_call(call, lang=get_locale())
    emit_waiter_request_status_updated(restaurant.id, payload)
    return jsonify({"id": call.id, "status": call.status}), 200


@api_bp.route("/bill-request", methods=["POST"])
def api_bill_request():
    """Dedicated customer bill settlement request saved to DB for staff dashboards."""
    data = request.get_json(silent=True) or {}
    restaurant = resolve_active_restaurant()
    table = resolve_active_table(restaurant)
    if not restaurant or not table:
        return jsonify({"error": t("errors.active_table_required")}), 400
    try:
        pref = str(data.get("payment_preference", "counter_cash")).strip()
        if pref not in {"counter_cash", "counter_card", "upi"}:
            pref = "counter_cash"
        note = clean_text(data.get("note", ""), "Note", min_len=0, max_len=255, required=False)

        order_obj = None
        order_code = str(data.get("order_code", "")).strip()
        supplied_token = str(data.get("tracking_token", "")).strip()
        if order_code:
            candidate = Order.query.filter_by(
                order_code=order_code, restaurant_id=restaurant.id
            ).first()
            if candidate and is_order_authorized(candidate, supplied_token=supplied_token):
                order_obj = candidate
        if order_obj is None:
            owned = session.get("owned_orders")
            if isinstance(owned, dict) and owned:
                order_obj = (
                    Order.query.filter(
                        Order.restaurant_id == restaurant.id,
                        Order.table_id == table.id,
                        Order.order_code.in_(list(owned.keys())),
                    )
                    .order_by(Order.created_at.desc())
                    .first()
                )

        bill_req = BillRequest(
            restaurant_id=restaurant.id,
            table_id=table.id,
            order_id=order_obj.id if order_obj else None,
            payment_preference=pref,
            note=note,
            status="Open",
        )
        db.session.add(bill_req)
        db.session.flush()
        emit_manager_notification(
            restaurant_id=restaurant.id,
            event_type="bill_request",
            title=f"Bill requested by Table {table.table_number}",
            message=f"Preference: {pref} {f'| {note}' if note else ''}".strip(),
            priority="high",
            table_id=table.id,
            order_id=order_obj.id if order_obj else None,
            commit=False,
        )
        db.session.commit()
        emit_new_waiter_request(restaurant.id, serialize_bill_request(bill_req))
        return (
            jsonify(
                {
                    "id": bill_req.id,
                    "table_number": table.table_number,
                    "order_code": order_obj.order_code if order_obj else "",
                    "payment_preference": bill_req.payment_preference,
                    "status": bill_req.status,
                }
            ),
            201,
        )
    except ValidationError as exc:
        return jsonify({"error": str(exc)}), 400


@api_bp.route("/bill-requests/<int:req_id>/resolve", methods=["POST"])
@staff_required
def api_resolve_bill_request(req_id: int):
    restaurant = get_staff_restaurant()
    if not restaurant:
        return jsonify({"error": t("errors.bill_req_not_found")}), 404
    bill_req = BillRequest.query.filter_by(id=req_id, restaurant_id=restaurant.id).first()
    if not bill_req:
        return jsonify({"error": t("errors.bill_req_not_found")}), 404
    bill_req.status = "Resolved"
    bill_req.resolved_at = _utc_now()
    db.session.commit()
    emit_waiter_request_status_updated(restaurant.id, serialize_bill_request(bill_req))
    return jsonify({"id": bill_req.id, "status": bill_req.status}), 200


@api_bp.route("/customer-requests", methods=["GET", "POST"])
def api_customer_requests():
    """Customer complaint/feedback submission and strictly session-owned status retrieval."""
    restaurant = resolve_active_restaurant()
    table = resolve_active_table(restaurant)
    if not restaurant or not table:
        return jsonify({"error": t("errors.active_table_required")}), 400

    owned = session.get("owned_requests")
    if not isinstance(owned, dict):
        owned = {}

    if request.method == "GET":
        if not owned:
            return jsonify({"requests": []}), 200
        candidates = (
            CustomerRequest.query.filter(
                CustomerRequest.restaurant_id == restaurant.id,
                CustomerRequest.request_code.in_(list(owned.keys())),
            )
            .order_by(CustomerRequest.created_at.desc())
            .all()
        )
        visible = []
        tz_name = getattr(restaurant, "timezone", None) or DEFAULT_TIMEZONE
        for req_obj in candidates:
            tok = owned.get(req_obj.request_code, "")
            if tok and hmac.compare_digest(str(tok), str(req_obj.session_token)):
                visible.append(
                    {
                        "request_code": req_obj.request_code,
                        "request_type": req_obj.request_type,
                        "subject": req_obj.subject,
                        "message": req_obj.message,
                        "priority": req_obj.priority,
                        "status": req_obj.status,
                        "customer_reply": req_obj.customer_reply,
                        "created_at": format_local_datetime(req_obj.created_at, tz_name=tz_name, fmt="%I:%M %p"),
                    }
                )
        return jsonify({"requests": visible}), 200

    data = request.get_json(silent=True) or {}
    try:
        req_type = str(data.get("request_type", "complaint")).strip().lower()
        if req_type not in {"complaint", "feedback", "service", "other"}:
            req_type = "complaint"
        subject = clean_text(data.get("subject"), "Subject", min_len=3, max_len=160)
        message = clean_text(data.get("message", ""), "Message", min_len=2, max_len=800)
        cust_name = clean_text(data.get("customer_name", "Table Guest"), "Name", min_len=1, max_len=120, required=False) or "Table Guest"

        order_obj = None
        order_code = str(data.get("order_code", "")).strip()
        if order_code:
            cand = Order.query.filter_by(order_code=order_code, restaurant_id=restaurant.id).first()
            if cand and is_order_authorized(cand):
                order_obj = cand

        sess_tok = secrets.token_urlsafe(24)
        req_obj = CustomerRequest(
            restaurant_id=restaurant.id,
            table_id=table.id,
            order_id=order_obj.id if order_obj else None,
            customer_id=order_obj.customer_id if order_obj else None,
            customer_name=cust_name,
            session_token=sess_tok,
            request_type=req_type,
            subject=subject,
            message=message,
            priority="High" if req_type == "complaint" else "Normal",
            status="New",
        )
        db.session.add(req_obj)
        db.session.flush()

        notif_type = "customer_complaint" if req_type == "complaint" else "customer_feedback"
        notif_prio = "high" if req_type == "complaint" else "normal"
        emit_manager_notification(
            restaurant_id=restaurant.id,
            event_type=notif_type,
            title=f"{req_type.title()} ({req_obj.request_code}) from Table {table.table_number}",
            message=subject,
            priority=notif_prio,
            table_id=table.id,
            order_id=order_obj.id if order_obj else None,
            commit=False,
        )
        db.session.commit()
        emit_new_waiter_request(restaurant.id, serialize_customer_request_for_staff(req_obj))

        owned[req_obj.request_code] = req_obj.session_token
        session["owned_requests"] = owned
        session.modified = True
        return jsonify(
            {
                "request_code": req_obj.request_code,
                "status": req_obj.status,
                "request_type": req_obj.request_type,
            }
        ), 201
    except ValidationError as exc:
        return jsonify({"error": str(exc)}), 400


@api_bp.route("/reviews", methods=["POST"])
def api_submit_review():
    data = request.get_json(silent=True) or {}
    order_code = str(data.get("order_code", "")).strip()
    supplied_token = str(
        data.get("tracking_token")
        or request.args.get("token")
        or request.headers.get("X-Order-Token")
        or ""
    ).strip()
    order = Order.query.filter_by(order_code=order_code).first()
    if not is_order_authorized(order, supplied_token=supplied_token):
        return jsonify({"error": t("errors.order_access_denied")}), 403
    if order.review is not None:
        return jsonify({"error": t("errors.review_duplicate")}), 409

    try:
        rating = validate_rating(data.get("rating"))
        comment = clean_text(data.get("comment", ""), "Review comment", min_len=0, max_len=600, required=False)
        review = Review(
            order_id=order.id,
            restaurant_id=order.restaurant_id,
            table_id=order.table_id,
            customer_id=order.customer_id,
            customer_name=order.customer_name,
            rating=rating,
            comment=comment,
        )
        db.session.add(review)
        db.session.commit()
        return jsonify({"id": review.id, "rating": review.rating, "order_code": order.order_code}), 201
    except ValidationError as exc:
        return jsonify({"error": str(exc)}), 400


# ---------- Admin JSON CRUD APIs (Food & Tables, Restaurant-Scoped) ----------
@api_bp.route("/food", methods=["POST"])
@admin_required
def api_create_food():
    data = request.get_json(silent=True) or {}
    restaurant = get_staff_restaurant()
    if not restaurant:
        return jsonify({"error": "Active restaurant required."}), 400
    try:
        name = clean_text(data.get("name"), "Dish name", min_len=2, max_len=140)
        name_gu = clean_text(data.get("name_gu", ""), "Gujarati dish name", min_len=0, max_len=140, required=False)
        name_hi = clean_text(data.get("name_hi", ""), "Hindi dish name", min_len=0, max_len=140, required=False)
        cat_id = validate_positive_int(data.get("category_id"), "Category ID", min_val=1, max_val=999999)
        cat = FoodCategory.query.filter_by(id=cat_id, restaurant_id=restaurant.id).first()
        if not cat:
            raise ValidationError(t("errors.category_not_found"))
        price = validate_price(data.get("price"))
        calories = clean_text(data.get("calories", ""), "Calories", min_len=0, max_len=40, required=False)
        spice_level = str(data.get("spice_level", "Mild")).strip()
        if spice_level not in {"None", "Mild", "Medium", "Hot"}:
            spice_level = "Mild"
        allergens_json = parse_allergens(data.get("allergens", []))
        addons_json = parse_addons_text(data.get("addons", []))
        short_desc = clean_text(data.get("short_desc", ""), "Short description", min_len=0, max_len=255, required=False)
        desc = clean_text(data.get("description", short_desc), "Description", min_len=0, max_len=2000, required=False)
        desc_gu = clean_text(data.get("description_gu", ""), "Gujarati description", min_len=0, max_len=2000, required=False)
        desc_hi = clean_text(data.get("description_hi", ""), "Hindi description", min_len=0, max_len=2000, required=False)
        item = FoodItem(
            restaurant_id=restaurant.id,
            category_id=cat.id,
            name=name,
            name_gu=name_gu,
            name_hi=name_hi,
            short_desc=short_desc,
            short_desc_gu=desc_gu[:140] if desc_gu else "",
            short_desc_hi=desc_hi[:140] if desc_hi else "",
            description=desc,
            description_gu=desc_gu,
            description_hi=desc_hi,
            price=price,
            calories=calories,
            spice_level=spice_level,
            is_veg=validate_bool(data.get("is_veg", True)),
            is_bestseller=validate_bool(data.get("is_bestseller", False)),
            is_available=validate_bool(data.get("is_available", True)),
            allergens_json=allergens_json,
            addons_json=addons_json,
        )
        db.session.add(item)
        db.session.commit()
        return jsonify({"id": item.id, "name": item.name, "price": float(item.price)}), 201
    except ValidationError as exc:
        return jsonify({"error": str(exc)}), 400


@api_bp.route("/food/<int:item_id>", methods=["PUT"])
@admin_required
def api_update_food(item_id: int):
    restaurant = get_staff_restaurant()
    if not restaurant:
        return jsonify({"error": "Dish not found."}), 404
    data = request.get_json(silent=True) or {}
    item = FoodItem.query.filter_by(id=item_id, restaurant_id=restaurant.id).first()
    if not item:
        return jsonify({"error": "Dish not found."}), 404
    try:
        if "name" in data:
            item.name = clean_text(data["name"], "Dish name", min_len=2, max_len=140)
        if "category_id" in data:
            cat_id = validate_positive_int(data.get("category_id"), "Category ID", min_val=1, max_val=999999)
            cat = FoodCategory.query.filter_by(id=cat_id, restaurant_id=restaurant.id).first()
            if not cat:
                raise ValidationError(t("errors.category_not_found"))
            item.category_id = cat.id
        if "price" in data:
            item.price = validate_price(data["price"])
        if "calories" in data:
            item.calories = clean_text(data.get("calories", ""), "Calories", min_len=0, max_len=40, required=False)
        if "spice_level" in data:
            lvl = str(data.get("spice_level", "Mild")).strip()
            if lvl in {"None", "Mild", "Medium", "Hot"}:
                item.spice_level = lvl
        if "allergens" in data:
            item.allergens_json = parse_allergens(data["allergens"])
        if "addons" in data:
            item.addons_json = parse_addons_text(data["addons"])
        if "is_bestseller" in data:
            item.is_bestseller = validate_bool(data["is_bestseller"])
        if "is_available" in data:
            item.is_available = validate_bool(data["is_available"])
        db.session.commit()
        return jsonify({"id": item.id, "name": item.name, "price": float(item.price), "is_available": item.is_available}), 200
    except ValidationError as exc:
        return jsonify({"error": str(exc)}), 400


@api_bp.route("/food/<int:item_id>", methods=["DELETE"])
@admin_required
def api_delete_food(item_id: int):
    restaurant = get_staff_restaurant()
    if not restaurant:
        return jsonify({"error": "Dish not found."}), 404
    item = FoodItem.query.filter_by(id=item_id, restaurant_id=restaurant.id).first()
    if not item:
        return jsonify({"error": "Dish not found."}), 404
    from app.models import OrderItem
    if OrderItem.query.filter_by(food_item_id=item.id).first():
        item.is_available = False
        db.session.commit()
        return jsonify({"id": item.id, "archived": True}), 200
    db.session.delete(item)
    db.session.commit()
    return jsonify({"deleted": True}), 200


@api_bp.route("/tables", methods=["GET", "POST"])
@admin_required
def api_tables():
    restaurant = get_staff_restaurant()
    if not restaurant:
        return jsonify({"error": "Active restaurant required."}), 400
    if request.method == "GET":
        tables = RestaurantTable.query.filter_by(restaurant_id=restaurant.id, is_active=True).all()
        return jsonify(
            [
                {
                    "id": t.id,
                    "table_number": t.table_number,
                    "zone": t.zone,
                    "capacity": t.capacity,
                    "qr_token": t.qr_token,
                    "qr_url": build_table_qr_url(
                        t.qr_token,
                        configured_base_url=current_app.config.get("BASE_URL"),
                        port=current_app.config.get("FLASK_PORT", 5000),
                        request_host_url=request.host_url,
                    ),
                    "qr_image_path": t.qr_image_path,
                    "status": t.status,
                }
                for t in tables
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
            tbl = existing
        else:
            tbl = RestaurantTable(
                restaurant_id=restaurant.id,
                table_number=table_number,
                capacity=capacity,
                zone=zone,
                qr_token=token,
                qr_image_path=qr_path,
            )
            db.session.add(tbl)
        db.session.commit()
        return jsonify(
            {
                "id": tbl.id,
                "table_number": tbl.table_number,
                "qr_token": tbl.qr_token,
                "qr_url": scan_url,
                "qr_image_path": tbl.qr_image_path,
            }
        ), 201
    except (ValidationError, ValueError, RuntimeError) as exc:
        return jsonify({"error": str(exc)}), 400


@api_bp.route("/tables/<int:table_id>", methods=["GET", "DELETE"])
@admin_required
def api_table_detail(table_id: int):
    restaurant = get_staff_restaurant()
    if not restaurant:
        return jsonify({"error": "Table not found."}), 404
    tbl = RestaurantTable.query.filter_by(id=table_id, restaurant_id=restaurant.id, is_active=True).first()
    if not tbl:
        return jsonify({"error": "Table not found."}), 404
    if request.method == "GET":
        return jsonify(
            {
                "id": tbl.id,
                "table_number": tbl.table_number,
                "zone": tbl.zone,
                "capacity": tbl.capacity,
                "qr_token": tbl.qr_token,
                "qr_image_path": tbl.qr_image_path,
                "status": tbl.status,
            }
        )
    old_qr = tbl.qr_image_path
    if tbl.orders:
        tbl.is_active = False
        db.session.commit()
        remove_qr_image(old_qr, current_app.config["QR_FOLDER"])
        return jsonify({"id": tbl.id, "deactivated": True}), 200
    db.session.delete(tbl)
    db.session.commit()
    remove_qr_image(old_qr, current_app.config["QR_FOLDER"])
    return jsonify({"deleted": True}), 200


# ---------- Direct UPI & Razorpay Payment Verification APIs ----------
def _authorized_order_from_request(order_code: str, supplied_token: str = ""):
    order = Order.query.filter_by(order_code=order_code).first()
    if not order:
        return None, (jsonify({"error": t("errors.order_not_found")}), 404)
    if not is_order_authorized(order, supplied_token=supplied_token):
        return None, (jsonify({"error": t("errors.order_access_denied")}), 403)
    return order, None


@api_bp.route("/payments/upi/initiate", methods=["POST"])
def api_initiate_upi_payment():
    data = request.get_json(silent=True) or {}
    order_code = str(data.get("order_code", "")).strip()
    supplied_token = str(data.get("token", "")).strip()
    selected_app = str(data.get("upi_app", "")).strip().lower()
    if selected_app not in ALLOWED_UPI_APPS:
        selected_app = ""

    order, err = _authorized_order_from_request(order_code, supplied_token)
    if err:
        return err

    if order.status == "Cancelled":
        return jsonify({"error": t("upi.order_cancelled_error")}), 400

    restaurant = db.session.get(Restaurant, order.restaurant_id)
    gw = resolve_restaurant_gateway_config(restaurant)
    if not restaurant or not gw["upi_enabled"]:
        return jsonify({"error": t("upi.upi_disabled_error")}), 400

    payment = order.payment
    if payment is None:
        payment = Payment(
            order_id=order.id,
            payment_method="upi",
            currency="INR",
            amount=order.total_amount,
            status="Pending Verification",
        )
        db.session.add(payment)
        db.session.flush()

    check_and_expire_payment(payment)

    invoice_url = url_for(
        "customer.order_invoice",
        order_code=order.order_code,
        token=order.tracking_token,
    )
    if payment.status == "Paid":
        return jsonify(
            {
                "already_paid": True,
                "order_code": order.order_code,
                "status": payment.status,
                "transaction_ref": payment.transaction_ref,
                "invoice_url": invoice_url,
            }
        ), 200

    vpa = gw["upi_vpa"]
    merchant_name = gw["account_display_name"]
    key_id = gw["key_id"]
    key_secret = gw["key_secret"]
    has_razorpay = gw["gateway_provider"] == "razorpay" and bool(key_id and key_secret)

    if not has_razorpay and not is_valid_upi_vpa(vpa):
        return jsonify({"error": t("upi.vpa_missing_error")}), 400

    now = _utc_now()
    needs_fresh_ref = (
        not payment.upi_txn_ref
        or payment.status in {"Failed", "Cancelled", "Expired"}
        or (payment.expires_at and now >= payment.expires_at)
    )
    if needs_fresh_ref:
        payment.upi_txn_ref = generate_upi_txn_ref(order.order_code)
        payment.gateway_order_id = None
        payment.expires_at = now + timedelta(minutes=15)
    elif payment.expires_at is None:
        payment.expires_at = now + timedelta(minutes=15)

    txn_ref = payment.upi_txn_ref
    exact_amount = payment.remaining_balance if payment.effective_paid_amount > Decimal("0.00") else quantize_money(Decimal(str(order.total_amount)))
    amount_paise = int(exact_amount * 100)

    prev_status = payment.status
    if payment.effective_paid_amount == Decimal("0.00"):
        payment.payment_method = "upi"
        payment.status = "Pending Verification"
    payment.currency = "INR"
    payment.amount = quantize_money(Decimal(str(order.total_amount)))
    payment.transaction_ref = txn_ref
    payment.failure_reason = ""
    if selected_app:
        payment.upi_app = selected_app

    razorpay_payload = None
    mode = "direct_upi"
    if has_razorpay:
        try:
            if not payment.gateway_order_id:
                rzp_order = create_razorpay_order_remote(
                    key_id=key_id,
                    key_secret=key_secret,
                    amount_paise=amount_paise,
                    receipt=txn_ref,
                    notes={
                        "order_code": order.order_code,
                        "restaurant_id": str(order.restaurant_id),
                        "txn_ref": txn_ref,
                    },
                )
                payment.gateway_order_id = rzp_order.get("id", "")
            mode = "razorpay"
            payment.gateway_provider = "razorpay"
            razorpay_payload = {
                "key_id": key_id,
                "order_id": payment.gateway_order_id,
                "amount": amount_paise,
                "currency": "INR",
                "name": merchant_name,
                "description": f"Order {order.order_code} - Table {order.table.table_number}",
            }
        except (HTTPError, URLError, ValueError, RuntimeError) as exc:
            db.session.rollback()
            return jsonify({"error": f"Gateway order initialization failed: {exc}"}), 502
    else:
        payment.gateway_provider = "direct_upi"

    if prev_status != "Pending Verification" or needs_fresh_ref:
        record_payment_status_change(
            payment,
            prev_status,
            "Pending Verification",
            "customer_initiate",
            f"Mode={mode}, txn_ref={txn_ref}",
        )

    upi_links = {}
    qr_data_url = ""
    if is_valid_upi_vpa(vpa):
        upi_links = build_upi_links(
            vpa=vpa,
            merchant_name=merchant_name,
            amount=exact_amount,
            order_code=order.order_code,
            txn_ref=txn_ref,
            table_number=order.table.table_number if order.table else "",
        )
        upi_links["other"] = upi_links["generic"]
        qr_data_url = generate_upi_qr_data_url(upi_links["generic"])

    tz_name = getattr(restaurant, "timezone", None) or DEFAULT_TIMEZONE
    db.session.commit()
    return jsonify(
        {
            "already_paid": False,
            "order_code": order.order_code,
            "status": payment.status,
            "mode": mode,
            "gateway_mode": gw["gateway_mode"],
            "txn_ref": txn_ref,
            "amount": float(exact_amount),
            "amount_formatted": f"{exact_amount:.2f}",
            "currency": get_restaurant_display_dict(restaurant)["currency"],
            "currency_code": "INR",
            "vpa": vpa,
            "merchant_name": merchant_name,
            "upi_app": payment.upi_app,
            "expires_at_ist": format_local_datetime(payment.expires_at, tz_name=tz_name),
            "upi_links": upi_links,
            "qr_data_url": qr_data_url,
            "razorpay": razorpay_payload,
            "invoice_url": invoice_url,
        }
    ), 200


@api_bp.route("/payments/upi/app-select", methods=["POST"])
def api_select_upi_app():
    """Record customer's selected UPI application without changing payment verification status."""
    data = request.get_json(silent=True) or {}
    order_code = str(data.get("order_code", "")).strip()
    supplied_token = str(data.get("token", "")).strip()
    selected_app = str(data.get("upi_app", "")).strip().lower()
    if selected_app not in ALLOWED_UPI_APPS:
        selected_app = "other"

    order, err = _authorized_order_from_request(order_code, supplied_token)
    if err:
        return err
    payment = order.payment
    if not payment or payment.status == "Paid":
        return jsonify({"ok": True}), 200

    payment.upi_app = selected_app
    record_payment_status_change(
        payment,
        payment.status,
        payment.status,
        "upi_app_launch",
        f"Customer selected UPI app: {selected_app}",
    )
    db.session.commit()
    return jsonify({"ok": True, "upi_app": selected_app}), 200


@api_bp.route("/payments/upi/client-return", methods=["POST"])
def api_upi_client_return():
    """Handle client app return / cancel without ever trusting client redirects as payment proof."""
    data = request.get_json(silent=True) or {}
    order_code = str(data.get("order_code", "")).strip()
    supplied_token = str(data.get("token", "")).strip()
    outcome = str(data.get("outcome", "returned")).strip().lower()
    reason = str(data.get("reason", "")).strip()[:255]

    order, err = _authorized_order_from_request(order_code, supplied_token)
    if err:
        return err

    payment = order.payment
    if payment is None:
        return jsonify({"error": "Payment record not found."}), 404

    invoice_url = url_for(
        "customer.order_invoice",
        order_code=order.order_code,
        token=order.tracking_token,
    )
    if payment.status == "Paid":
        return jsonify(
            {
                "order_code": order.order_code,
                "status": "Paid",
                "verified": True,
                "transaction_ref": payment.transaction_ref,
                "invoice_url": invoice_url,
            }
        ), 200

    provider = payment.gateway_provider or "direct_upi"
    ref_base = payment.upi_txn_ref or order.order_code
    if outcome == "cancelled":
        record_upi_payment_failure(
            payment=payment,
            status="Cancelled",
            reason=reason or "Payment cancelled by customer in UPI app.",
            provider=provider,
            event_key=f"client-cancel:{ref_base}:{secrets.token_hex(4)}",
            raw_payload={"outcome": outcome, "reason": reason},
        )
        return jsonify(
            {
                "order_code": order.order_code,
                "status": payment.status,
                "verified": False,
                "message": t("upi.status_cancelled_desc"),
            }
        ), 200

    if outcome == "failed":
        record_upi_payment_failure(
            payment=payment,
            status="Failed",
            reason=reason or "UPI app reported payment failure.",
            provider=provider,
            event_key=f"client-fail:{ref_base}:{secrets.token_hex(4)}",
            raw_payload={"outcome": outcome, "reason": reason},
        )
        return jsonify(
            {
                "order_code": order.order_code,
                "status": payment.status,
                "verified": False,
                "message": t("upi.status_failed_desc"),
            }
        ), 200

    # Even if client sends ?status=SUCCESS or tries to claim paid, NEVER mark Paid here.
    payment.status = "Pending Verification"
    db.session.commit()
    return jsonify(
        {
            "order_code": order.order_code,
            "status": payment.status,
            "verified": False,
            "message": t("upi.pending_verification_desc"),
        }
    ), 202


@api_bp.route("/payments/upi/verify", methods=["POST"])
def api_verify_upi_payment():
    """Server-side Razorpay signature + capture API verification."""
    data = request.get_json(silent=True) or {}
    order_code = str(data.get("order_code", "")).strip()
    supplied_token = str(data.get("token", "")).strip()
    rzp_order_id = str(data.get("razorpay_order_id", "")).strip()
    rzp_payment_id = str(data.get("razorpay_payment_id", "")).strip()
    rzp_signature = str(data.get("razorpay_signature", "")).strip()

    order, err = _authorized_order_from_request(order_code, supplied_token)
    if err:
        return err

    payment = order.payment
    if payment is None:
        return jsonify({"error": "Payment record not found."}), 404

    invoice_url = url_for(
        "customer.order_invoice",
        order_code=order.order_code,
        token=order.tracking_token,
    )
    if payment.status == "Paid":
        return jsonify(
            {
                "order_code": order.order_code,
                "status": "Paid",
                "verified": True,
                "duplicate": True,
                "transaction_ref": payment.transaction_ref,
                "invoice_url": invoice_url,
            }
        ), 200

    restaurant = db.session.get(Restaurant, order.restaurant_id)
    gw = resolve_restaurant_gateway_config(restaurant)
    key_id = gw["key_id"]
    key_secret = gw["key_secret"]
    if not (key_id and key_secret):
        return jsonify({"error": "Payment gateway keys are not configured on server."}), 400

    if not (rzp_order_id and rzp_payment_id and rzp_signature):
        return jsonify({"error": "Missing gateway verification parameters."}), 400

    if payment.gateway_order_id and payment.gateway_order_id != rzp_order_id:
        record_upi_payment_failure(
            payment=payment,
            status="Failed",
            reason="Gateway order_id mismatch.",
            provider="razorpay",
            event_key=f"rzp-mismatch:{rzp_payment_id or rzp_order_id}",
            raw_payload={"expected": payment.gateway_order_id, "received": rzp_order_id},
        )
        return jsonify({"error": "Gateway order mismatch."}), 400

    if not verify_razorpay_checkout_signature(rzp_order_id, rzp_payment_id, rzp_signature, key_secret):
        record_upi_payment_failure(
            payment=payment,
            status="Failed",
            reason="Invalid Razorpay checkout signature.",
            provider="razorpay",
            event_key=f"rzp-badsig:{rzp_payment_id}",
            raw_payload={"order_id": rzp_order_id, "payment_id": rzp_payment_id},
        )
        return jsonify({"error": "Invalid payment signature."}), 400

    try:
        remote = fetch_razorpay_payment_remote(key_id, key_secret, rzp_payment_id)
    except (HTTPError, URLError, ValueError, RuntimeError) as exc:
        return jsonify({"error": f"Failed to verify payment with gateway: {exc}"}), 502

    expected_paise = int(
        quantize_money(
            Decimal(str(payment.remaining_balance if payment.effective_paid_amount > Decimal("0.00") else payment.amount))
        )
        * 100
    )
    remote_amount = int(remote.get("amount", -1)) if str(remote.get("amount", "")).isdigit() else -1
    remote_currency = str(remote.get("currency", "")).upper()
    remote_order_id = str(remote.get("order_id", "")).strip()
    remote_status = str(remote.get("status", "")).lower()

    if remote_order_id != rzp_order_id or remote_currency != "INR" or remote_amount != expected_paise:
        record_upi_payment_failure(
            payment=payment,
            status="Failed",
            reason=f"Gateway payment mismatch (amount={remote_amount}, expected={expected_paise}).",
            provider="razorpay",
            event_key=f"rzp-amt-mismatch:{rzp_payment_id}",
            raw_payload=remote,
        )
        return jsonify({"error": "Payment amount or order mismatch."}), 400

    if remote_status != "captured":
        if remote_status == "failed":
            record_upi_payment_failure(
                payment=payment,
                status="Failed",
                reason=remote.get("error_description") or "Gateway reported payment failed.",
                provider="razorpay",
                event_key=f"rzp-fail:{rzp_payment_id}",
                raw_payload=remote,
            )
            return jsonify({"error": "Payment failed at gateway.", "status": "Failed"}), 400
        return jsonify({"status": "Pending Verification", "verified": False}), 202

    _, duplicate = settle_upi_payment_verified(
        payment=payment,
        txn_ref=payment.upi_txn_ref or rzp_payment_id,
        gateway_payment_id=rzp_payment_id,
        provider="razorpay",
        event_key=f"rzp-verify:{rzp_payment_id}",
        raw_payload=remote,
    )
    return jsonify(
        {
            "order_code": order.order_code,
            "status": payment.status,
            "verified": True,
            "duplicate": duplicate,
            "transaction_ref": payment.transaction_ref,
            "gateway_payment_id": payment.gateway_payment_id,
            "invoice_url": invoice_url,
        }
    ), 200


@api_bp.route("/payments/razorpay/webhook", methods=["POST"])
@csrf.exempt
def api_razorpay_webhook():
    """Signed Razorpay webhook receiver with strict per-restaurant HMAC-SHA256 verification and idempotency."""
    raw_body = request.get_data(cache=True) or b""
    signature = request.headers.get("X-Razorpay-Signature", "").strip()

    try:
        payload = json.loads(raw_body.decode("utf-8"))
    except ValueError:
        return jsonify({"error": "Invalid JSON payload."}), 400

    event_name = str(payload.get("event", "")).strip()
    pay_entity = ((payload.get("payload") or {}).get("payment") or {}).get("entity") or {}
    rzp_order_id = str(pay_entity.get("order_id", "")).strip()
    rzp_payment_id = str(pay_entity.get("id", "")).strip()
    notes = pay_entity.get("notes") if isinstance(pay_entity.get("notes"), dict) else {}

    payment = None
    if rzp_order_id:
        payment = Payment.query.filter_by(gateway_order_id=rzp_order_id).first()
    if payment is None and notes.get("order_code"):
        ord_obj = Order.query.filter_by(order_code=str(notes["order_code"]).strip()).first()
        payment = ord_obj.payment if ord_obj else None
    if payment is None and notes.get("txn_ref"):
        payment = Payment.query.filter_by(upi_txn_ref=str(notes["txn_ref"]).strip()).first()

    restaurant = db.session.get(Restaurant, payment.order.restaurant_id) if (payment and payment.order) else None
    gw = resolve_restaurant_gateway_config(restaurant)
    webhook_secret = gw["webhook_secret"]

    if not webhook_secret or not verify_razorpay_webhook_signature(raw_body, signature, webhook_secret):
        return jsonify({"error": "Invalid webhook signature."}), 401

    if payment is None:
        return jsonify({"error": "Matching payment not found."}), 404

    if notes.get("restaurant_id") and payment.order and str(notes["restaurant_id"]).strip() != str(payment.order.restaurant_id):
        record_upi_payment_failure(
            payment=payment,
            status="Failed",
            reason="Webhook restaurant_id mismatch.",
            provider="razorpay",
            event_key=f"rzp-wh-rest-mismatch:{rzp_payment_id or rzp_order_id}",
            raw_payload=payload,
            source="webhook",
        )
        return jsonify({"error": "Restaurant mismatch in webhook."}), 400

    wh_event_id = request.headers.get("X-Razorpay-Event-Id", "").strip()
    if event_name in {"payment.captured", "order.paid"}:
        event_key = wh_event_id or f"rzp-wh:{rzp_payment_id or rzp_order_id}:{event_name}"
        if payment.status == "Paid" or has_processed_payment_event("razorpay", event_key):
            return jsonify({"status": payment.status, "duplicate": True}), 200
        expected_paise = int(
            quantize_money(
                Decimal(str(payment.remaining_balance if payment.effective_paid_amount > Decimal("0.00") else payment.amount))
            )
            * 100
        )
        wh_amount = int(pay_entity.get("amount", -1)) if str(pay_entity.get("amount", "")).isdigit() else -1
        wh_currency = str(pay_entity.get("currency", "")).upper()
        if wh_currency != "INR" or wh_amount != expected_paise:
            record_upi_payment_failure(
                payment=payment,
                status="Failed",
                reason=f"Webhook amount mismatch ({wh_amount} vs {expected_paise}).",
                provider="razorpay",
                event_key=wh_event_id or f"rzp-wh-mismatch:{rzp_payment_id or rzp_order_id}",
                raw_payload=payload,
                source="webhook",
            )
            return jsonify({"error": "Webhook amount mismatch."}), 400

        _, duplicate = settle_upi_payment_verified(
            payment=payment,
            txn_ref=payment.upi_txn_ref or rzp_payment_id or rzp_order_id,
            gateway_payment_id=rzp_payment_id,
            provider="razorpay",
            event_key=event_key,
            raw_payload=payload,
            source="webhook",
        )
        return jsonify({"status": payment.status, "duplicate": duplicate}), 200

    if event_name == "payment.failed":
        event_key = wh_event_id or f"rzp-wh-fail:{rzp_payment_id or rzp_order_id}"
        reason = str(pay_entity.get("error_description") or "Razorpay webhook reported failure.").strip()
        record_upi_payment_failure(
            payment=payment,
            status="Failed",
            reason=reason,
            provider="razorpay",
            event_key=event_key,
            raw_payload=payload,
            source="webhook",
        )
        return jsonify({"status": payment.status}), 200

    return jsonify({"ignored": True, "event": event_name}), 200


@api_bp.route("/payments/upi/status/<order_code>", methods=["GET"])
def api_upi_payment_status(order_code: str):
    supplied_token = request.args.get("token", "").strip()
    order, err = _authorized_order_from_request(order_code, supplied_token)
    if err:
        return err

    payment = order.payment
    check_and_expire_payment(payment)
    restaurant = db.session.get(Restaurant, order.restaurant_id)
    tz_name = getattr(restaurant, "timezone", None) or DEFAULT_TIMEZONE if restaurant else DEFAULT_TIMEZONE
    invoice_url = url_for(
        "customer.order_invoice",
        order_code=order.order_code,
        token=order.tracking_token,
    )
    if not payment:
        return jsonify(
            {
                "order_code": order.order_code,
                "order_status": order.status,
                "payment_status": "Pending Counter",
                "payment_method": "counter_cash",
                "verified": False,
                "amount": float(order.total_amount),
                "currency": "INR",
                "invoice_url": invoice_url,
            }
        ), 200

    return jsonify(
        {
            "order_code": order.order_code,
            "order_status": order.status,
            "payment_status": payment.status,
            "payment_method": payment.payment_method,
            "upi_app": payment.upi_app or "",
            "gateway_provider": payment.gateway_provider,
            "txn_ref": payment.upi_txn_ref or payment.transaction_ref,
            "transaction_ref": payment.transaction_ref,
            "gateway_payment_id": payment.gateway_payment_id,
            "failure_reason": payment.failure_reason,
            "verified": payment.status == "Paid",
            "amount": float(payment.amount),
            "paid_amount": float(payment.effective_paid_amount),
            "remaining_balance": float(payment.remaining_balance),
            "splits": [
                {
                    "method": sp.method,
                    "label": sp.method_label or sp.method.upper(),
                    "amount": float(sp.amount),
                    "status": sp.status,
                    "upi_app": sp.upi_app or "",
                    "transaction_ref": sp.transaction_ref or "",
                }
                for sp in (payment.splits or [])
            ],
            "currency": payment.currency or "INR",
            "paid_at": format_local_datetime(payment.paid_at, tz_name=tz_name) if payment.paid_at else "",
            "verified_at_ist": format_local_datetime(payment.verified_at or payment.paid_at, tz_name=tz_name) if (payment.verified_at or payment.paid_at) else "",
            "expires_at_ist": format_local_datetime(payment.expires_at, tz_name=tz_name) if payment.expires_at else "",
            "invoice_url": invoice_url,
        }
    ), 200


@api_bp.route("/payments/card/initiate", methods=["POST"])
def api_initiate_card_payment():
    """Initialize a backend-verified Card gateway checkout for the remaining order balance."""
    data = request.get_json(silent=True) or {}
    order_code = str(data.get("order_code", "")).strip()
    supplied_token = str(data.get("token", "")).strip()
    order, err = _authorized_order_from_request(order_code, supplied_token)
    if err:
        return err
    if order.status == "Cancelled":
        return jsonify({"error": t("upi.order_cancelled_error")}), 400
    restaurant = db.session.get(Restaurant, order.restaurant_id)
    gw = resolve_restaurant_gateway_config(restaurant)
    if not gw.get("card_enabled", True):
        return jsonify({"error": "Card payments are disabled for this restaurant."}), 400
    if not (gw.get("key_id") and gw.get("key_secret")):
        return jsonify({"error": "Online Card gateway credentials are not configured; please pay by Card at counter POS."}), 400

    payment = order.payment
    if payment is None:
        payment = Payment(
            order_id=order.id,
            payment_method="card",
            currency="INR",
            amount=quantize_money(Decimal(str(order.total_amount))),
            status="Pending Verification",
        )
        db.session.add(payment)
        db.session.flush()
    if payment.status == "Paid" or payment.remaining_balance <= Decimal("0.00"):
        return jsonify({"already_paid": True, "order_code": order.order_code, "status": "Paid"}), 200

    payable = payment.remaining_balance
    amount_paise = int(payable * 100)
    txn_ref = generate_upi_txn_ref(order.order_code)
    try:
        rzp_order = create_razorpay_order_remote(
            key_id=gw["key_id"],
            key_secret=gw["key_secret"],
            amount_paise=amount_paise,
            receipt=txn_ref,
            notes={"order_code": order.order_code, "restaurant_id": str(order.restaurant_id), "method": "card"},
        )
    except (HTTPError, URLError, ValueError, RuntimeError) as exc:
        return jsonify({"error": f"Card gateway order initialization failed: {exc}"}), 502

    payment.gateway_provider = "razorpay"
    payment.gateway_order_id = rzp_order.get("id", "")
    payment.transaction_ref = txn_ref
    db.session.commit()
    return jsonify(
        {
            "order_code": order.order_code,
            "txn_ref": txn_ref,
            "razorpay": {
                "key_id": gw["key_id"],
                "order_id": payment.gateway_order_id,
                "amount": amount_paise,
                "currency": "INR",
                "name": gw["account_display_name"],
            },
        }
    ), 200


@api_bp.route("/payments/card/verify", methods=["POST"])
def api_verify_card_payment():
    """Server-side Razorpay Card signature + capture verification."""
    data = request.get_json(silent=True) or {}
    order_code = str(data.get("order_code", "")).strip()
    supplied_token = str(data.get("token", "")).strip()
    rzp_order_id = str(data.get("razorpay_order_id", "")).strip()
    rzp_payment_id = str(data.get("razorpay_payment_id", "")).strip()
    rzp_signature = str(data.get("razorpay_signature", "")).strip()

    order, err = _authorized_order_from_request(order_code, supplied_token)
    if err:
        return err
    payment = order.payment
    if not payment:
        return jsonify({"error": "Payment record not found."}), 404
    if payment.status == "Paid":
        return jsonify({"order_code": order.order_code, "status": "Paid", "verified": True, "duplicate": True}), 200

    restaurant = db.session.get(Restaurant, order.restaurant_id)
    gw = resolve_restaurant_gateway_config(restaurant)
    if not (gw.get("key_id") and gw.get("key_secret")):
        return jsonify({"error": "Gateway keys are not configured."}), 400
    if not (rzp_order_id and rzp_payment_id and rzp_signature):
        return jsonify({"error": "Missing gateway verification parameters."}), 400
    if payment.gateway_order_id and payment.gateway_order_id != rzp_order_id:
        return jsonify({"error": "Gateway order mismatch."}), 400
    if not verify_razorpay_checkout_signature(rzp_order_id, rzp_payment_id, rzp_signature, gw["key_secret"]):
        record_upi_payment_failure(
            payment=payment,
            status="Failed",
            reason="Invalid card gateway signature.",
            provider="razorpay",
            event_key=f"card-badsig:{rzp_payment_id}",
            raw_payload={"order_id": rzp_order_id, "payment_id": rzp_payment_id},
        )
        return jsonify({"error": "Invalid payment signature."}), 400

    try:
        remote = fetch_razorpay_payment_remote(gw["key_id"], gw["key_secret"], rzp_payment_id)
    except (HTTPError, URLError, ValueError, RuntimeError) as exc:
        return jsonify({"error": f"Failed to verify card payment with gateway: {exc}"}), 502

    expected_paise = int(quantize_money(Decimal(str(payment.remaining_balance or payment.amount))) * 100)
    remote_amount = int(remote.get("amount", -1)) if str(remote.get("amount", "")).isdigit() else -1
    if str(remote.get("order_id", "")).strip() != rzp_order_id or str(remote.get("currency", "")).upper() != "INR" or remote_amount != expected_paise:
        return jsonify({"error": "Payment amount or order mismatch."}), 400
    if str(remote.get("status", "")).lower() != "captured":
        return jsonify({"error": "Card payment was not captured.", "status": "Failed"}), 400

    _, duplicate = settle_upi_payment_verified(
        payment=payment,
        txn_ref=payment.transaction_ref or rzp_payment_id,
        gateway_payment_id=rzp_payment_id,
        provider="razorpay",
        event_key=f"card-verify:{rzp_payment_id}",
        raw_payload=remote,
        method_override="card",
        method_label="Card Gateway",
    )
    return jsonify(
        {
            "order_code": order.order_code,
            "status": payment.status,
            "verified": True,
            "duplicate": duplicate,
            "transaction_ref": payment.transaction_ref,
            "invoice_url": url_for("customer.order_invoice", order_code=order.order_code, token=order.tracking_token),
        }
    ), 200

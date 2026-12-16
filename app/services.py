from datetime import datetime, timedelta, timezone
from decimal import Decimal
import os
import re
import secrets
from flask import abort, current_app, request, session
from sqlalchemy import func
from sqlalchemy.exc import SQLAlchemyError
from app.extensions import db
from app.i18n import format_currency_locale, format_date_locale, get_locale, t
from app.models import (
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
    Restaurant,
    RestaurantTable,
    WaiterCall,
)
from app.utils.billing import calculate_order_totals, quantize_money
from app.utils.timezone import (
    DEFAULT_TIMEZONE,
    business_date_utc_bounds,
    current_business_date,
    duration_seconds_between,
    format_duration_human,
    format_local_datetime,
    utc_to_local,
)
from app.utils.validators import ValidationError, clean_text, validate_positive_int


def get_kds_orders(restaurant_id: int, recent_terminal_limit: int = 12) -> list[Order]:
    """Return all active orders plus the most recent completed/cancelled orders."""
    active_orders = (
        Order.query.filter(
            Order.restaurant_id == restaurant_id,
            Order.status.in_(["Pending", "Preparing", "Ready"]),
        )
        .order_by(Order.created_at.desc())
        .all()
    )
    terminal_orders = (
        Order.query.filter(
            Order.restaurant_id == restaurant_id,
            Order.status.in_(["Completed", "Cancelled"]),
        )
        .order_by(Order.updated_at.desc(), Order.created_at.desc())
        .limit(recent_terminal_limit)
        .all()
    )
    combined = active_orders + terminal_orders
    combined.sort(key=lambda o: o.created_at, reverse=True)
    return combined


def get_default_restaurant() -> Restaurant | None:
    return Restaurant.query.filter_by(is_active=True).order_by(Restaurant.id.asc()).first()


def resolve_active_restaurant() -> Restaurant | None:
    """Resolve active restaurant from ?qr= token, signed session, or default venue."""
    qr_token = request.args.get("qr", "").strip()
    if qr_token:
        tbl = RestaurantTable.query.filter_by(qr_token=qr_token).first()
        if not tbl:
            abort(404)
        if not tbl.is_active:
            abort(410, description=f"Table {tbl.table_number} is currently unavailable.")
        rest = Restaurant.query.filter_by(id=tbl.restaurant_id, is_active=True).first()
        if not rest:
            abort(403, description="This restaurant is currently inactive.")
        session["restaurant_id"] = tbl.restaurant_id
        session["table_id"] = tbl.id
        session["table_number"] = tbl.table_number
        session["qr_token"] = tbl.qr_token
        session["qr_verified"] = True
        return rest

    sess_rid = session.get("restaurant_id")
    if sess_rid:
        rest = Restaurant.query.filter_by(id=sess_rid, is_active=True).first()
        if rest:
            return rest

    return get_default_restaurant()


def get_restaurant_display_dict(restaurant: Restaurant | None) -> dict:
    from app.utils.upi_payment import resolve_restaurant_gateway_config

    env_currency = os.environ.get("RESTAURANT_CURRENCY_SYMBOL", "").strip()
    gw = resolve_restaurant_gateway_config(restaurant)
    if restaurant is None:
        return {
            "brand": "DineFlow QR",
            "restaurant_name": "Saffron & Ember Kitchen",
            "tagline": "Wood-Fired Bistro & Craft Kitchen",
            "address": "248 Market Street",
            "phone": "+1 (555) 284-9100",
            "currency": env_currency or current_app.config.get("DEFAULT_CURRENCY_SYMBOL", "$"),
            "tax_rate": current_app.config.get("DEFAULT_TAX_RATE", 0.05),
            "service_rate": current_app.config.get("DEFAULT_SERVICE_RATE", 0.05),
            "upi_vpa": gw["upi_vpa"],
            "upi_merchant_name": gw["account_display_name"],
            "upi_enabled": gw["upi_enabled"],
            "gateway_provider": gw["gateway_provider"],
            "gateway_mode": gw["gateway_mode"],
        }
    return {
        "brand": "DineFlow QR",
        "restaurant_name": restaurant.name,
        "tagline": restaurant.tagline,
        "address": restaurant.address,
        "phone": restaurant.phone,
        "currency": env_currency or restaurant.currency_symbol,
        "tax_rate": float(restaurant.tax_rate),
        "service_rate": float(restaurant.service_charge_rate),
        "upi_vpa": gw["upi_vpa"],
        "upi_merchant_name": gw["account_display_name"],
        "upi_enabled": gw["upi_enabled"],
        "gateway_provider": gw["gateway_provider"],
        "gateway_mode": gw["gateway_mode"],
    }


def resolve_active_table(restaurant: Restaurant | None) -> RestaurantTable | None:
    """Resolve active table from ?qr= token, ?table= param, or QR-locked server session."""
    if restaurant is None:
        return None

    qr_token = request.args.get("qr", "").strip()
    if qr_token:
        tbl = RestaurantTable.query.filter_by(
            restaurant_id=restaurant.id, qr_token=qr_token
        ).first()
        if not tbl:
            abort(404)
        if not tbl.is_active:
            abort(410, description=f"Table {tbl.table_number} is currently unavailable.")
        session["table_id"] = tbl.id
        session["table_number"] = tbl.table_number
        session["qr_token"] = tbl.qr_token
        session["qr_verified"] = True
        return tbl

    requested_table = request.args.get("table", "").strip()
    if requested_table:
        from app.utils.auth import get_current_staff

        # Lock QR-verified diner sessions so manual URL edits (?table=T-02) cannot hijack another table
        if (
            session.get("qr_verified")
            and get_current_staff() is None
            and requested_table.upper() != str(session.get("table_number") or "").upper()
        ):
            abort(403, description="Cross-table switching requires scanning the target table QR code.")

        tbl = RestaurantTable.query.filter_by(
            restaurant_id=restaurant.id, table_number=requested_table, is_active=True
        ).first()
        if not tbl:
            abort(404)
        session["table_id"] = tbl.id
        session["table_number"] = tbl.table_number
        return tbl

    table_id = session.get("table_id")
    if table_id:
        tbl = RestaurantTable.query.filter_by(
            id=table_id, restaurant_id=restaurant.id
        ).first()
        if tbl and tbl.is_active:
            sess_qr = session.get("qr_token")
            if session.get("qr_verified") and sess_qr and tbl.qr_token != sess_qr:
                for k in ("table_id", "table_number", "qr_token", "qr_verified"):
                    session.pop(k, None)
                abort(410, description="Your table QR code was updated by management. Please scan the new QR code on your table.")
            return tbl
        if tbl and not tbl.is_active and session.get("qr_verified"):
            for k in ("table_id", "table_number", "qr_token", "qr_verified"):
                session.pop(k, None)
            abort(410, description=f"Table {tbl.table_number} is currently unavailable.")

    fallback = RestaurantTable.query.filter_by(
        restaurant_id=restaurant.id, is_active=True
    ).order_by(RestaurantTable.id.asc()).first()
    if fallback:
        session["table_id"] = fallback.id
        session["table_number"] = fallback.table_number
    return fallback


def _cart_bucket_key(table_id: int | None = None) -> str:
    tid = table_id if table_id is not None else session.get("table_id")
    return str(tid or "default")


def get_session_cart(table_id: int | None = None) -> dict:
    carts = session.get("carts_by_table")
    if not isinstance(carts, dict):
        carts = {}
    bucket = carts.get(_cart_bucket_key(table_id))
    return bucket if isinstance(bucket, dict) else {}


def save_session_cart(cart: dict, table_id: int | None = None) -> None:
    carts = session.get("carts_by_table")
    if not isinstance(carts, dict):
        carts = {}
    carts[_cart_bucket_key(table_id)] = cart
    session["carts_by_table"] = carts
    session.modified = True


def build_cart_summary(restaurant: Restaurant | None, cart_override: dict | None = None) -> dict:
    """Validate every session cart line against authoritative DB food prices."""
    raw_cart = cart_override if isinstance(cart_override, dict) else get_session_cart()
    lang = get_locale()
    currency = get_restaurant_display_dict(restaurant)["currency"]
    items = []
    line_totals = []
    cleaned_cart = {}

    for line_key, entry in raw_cart.items():
        food_id = entry.get("food_item_id")
        qty = entry.get("quantity", 1)
        addon_ids = entry.get("addon_ids", [])
        note = entry.get("note", "")

        food = db.session.get(FoodItem, food_id)
        if not food or not food.is_available or (restaurant and food.restaurant_id != restaurant.id):
            continue

        valid_qty = max(1, min(20, int(qty)))
        available_addons = {
            a["id"]: a for a in food.localized_addons(lang) if isinstance(a, dict) and "id" in a
        }
        chosen_addons = []
        addons_unit_total = Decimal("0.00")
        for aid in addon_ids:
            if aid in available_addons:
                addon_obj = available_addons[aid]
                addon_price = quantize_money(Decimal(str(addon_obj["price"])))
                addons_unit_total += addon_price
                addon_label = addon_obj.get("localized_name") or addon_obj.get("name", "")
                chosen_addons.append(f"{addon_label} (+{currency}{addon_price:.2f})")

        unit_price = quantize_money(Decimal(str(food.price)))
        unit_combined = quantize_money(unit_price + addons_unit_total)
        line_total = quantize_money(unit_combined * valid_qty)
        line_totals.append(line_total)

        cleaned_cart[line_key] = {
            "food_item_id": food.id,
            "quantity": valid_qty,
            "addon_ids": [aid for aid in addon_ids if aid in available_addons],
            "note": note,
        }
        items.append(
            {
                "line_key": line_key,
                "food_item_id": food.id,
                "name": food.localized_name(lang),
                "image": food.image_path,
                "unit_price": float(unit_price),
                "addons_total": float(addons_unit_total),
                "unit_combined": float(unit_combined),
                "addons": chosen_addons,
                "note": note,
                "quantity": valid_qty,
                "line_total": float(line_total),
            }
        )

    if cleaned_cart != raw_cart:
        save_session_cart(cleaned_cart)

    tax_rate = Decimal(str(restaurant.tax_rate)) if restaurant else Decimal("0.05")
    service_rate = Decimal(str(restaurant.service_charge_rate)) if restaurant else Decimal("0.05")
    totals = calculate_order_totals(line_totals, tax_rate, service_rate)

    return {
        "items": items,
        "total_qty": sum(i["quantity"] for i in items),
        "subtotal": float(totals["subtotal"]),
        "tax_amount": float(totals["tax_amount"]),
        "service_charge": float(totals["service_charge"]),
        "total_amount": float(totals["total_amount"]),
        "totals_decimal": totals,
    }


def add_item_to_cart(
    food_id: int,
    quantity: int,
    addon_ids: list[str],
    note: str,
    restaurant_id: int | None = None,
) -> dict:
    if restaurant_id is not None:
        food = FoodItem.query.filter_by(id=food_id, restaurant_id=restaurant_id).first()
    else:
        food = db.session.get(FoodItem, food_id)
    if not food:
        raise ValidationError(t("errors.dish_missing"))
    if not food.is_available:
        raise ValidationError(t("errors.dish_sold_out", name=food.localized_name(get_locale())))

    qty = validate_positive_int(quantity, "Quantity", min_val=1, max_val=20)
    clean_note = clean_text(note, "Kitchen note", min_len=0, max_len=200, required=False)

    valid_addon_ids = sorted(
        {aid for aid in addon_ids if any(a.get("id") == aid for a in food.addons)}
    )
    line_key = f"{food.id}:{'+'.join(valid_addon_ids)}:{clean_note}"

    cart = get_session_cart()
    if line_key in cart:
        cart[line_key]["quantity"] = min(20, cart[line_key]["quantity"] + qty)
    else:
        cart[line_key] = {
            "food_item_id": food.id,
            "quantity": qty,
            "addon_ids": valid_addon_ids,
            "note": clean_note,
        }
    save_session_cart(cart)
    return cart


def generate_order_code() -> str:
    stamp = datetime.now(timezone.utc).strftime("%m%d")
    for _ in range(10):
        suffix = secrets.token_hex(3).upper()
        code = f"ORD-{stamp}-{suffix}"
        if Order.query.filter_by(order_code=code).first() is None:
            return code
    return f"ORD-{stamp}-{secrets.token_hex(4).upper()}"


def _record_owned_order(order: Order) -> None:
    owned = session.get("owned_orders")
    if not isinstance(owned, dict):
        owned = {}
    owned[order.order_code] = order.tracking_token
    if len(owned) > 20:
        for old_key in list(owned.keys())[:-20]:
            owned.pop(old_key, None)
    session["owned_orders"] = owned
    session["last_order_code"] = order.order_code
    session.modified = True


def _normalize_phone(raw_phone: str) -> str:
    cleaned = re.sub(r"[\s\-()]+", "", (raw_phone or "").strip())
    return cleaned[:32]


def create_order_transaction(
    restaurant: Restaurant,
    table: RestaurantTable,
    customer_name: str,
    customer_phone: str,
    order_notes: str,
    payment_method: str,
    idempotency_key: str | None = None,
    cart_override: dict | None = None,
) -> Order:
    """Create Order, OrderItems, Customer, and Payment atomically inside a DB transaction."""
    clean_idem = (idempotency_key or "").strip()[:64] or None
    if clean_idem:
        existing_order = Order.query.filter_by(
            restaurant_id=restaurant.id, idempotency_key=clean_idem
        ).first()
        if existing_order is not None:
            if cart_override is None:
                save_session_cart({}, table_id=table.id)
                _record_owned_order(existing_order)
            return existing_order

    if table.restaurant_id != restaurant.id:
        raise ValidationError(t("errors.no_active_table"))

    raw_cart = cart_override if isinstance(cart_override, dict) else get_session_cart()
    for entry in raw_cart.values():
        food = db.session.get(FoodItem, entry.get("food_item_id"))
        if not food or not food.is_available or food.restaurant_id != restaurant.id:
            raise ValidationError(t("errors.cart_unavailable"))

    summary = build_cart_summary(restaurant, cart_override=cart_override)
    if not summary["items"]:
        raise ValidationError(t("errors.cart_empty"))

    guest_name = clean_text(customer_name, "Guest name", min_len=2, max_len=120)
    guest_phone = clean_text(customer_phone, "Phone", min_len=0, max_len=32, required=False)
    normalized_phone = _normalize_phone(guest_phone)
    clean_notes = clean_text(order_notes, "Order notes", min_len=0, max_len=500, required=False)

    normalized_pay = (payment_method or "counter_cash").strip().lower()
    if normalized_pay not in {"counter_cash", "counter_card", "upi", "gateway"}:
        normalized_pay = "counter_cash"
    is_upi = normalized_pay in {"upi", "gateway"}

    try:
        customer = None
        if normalized_phone:
            customer = Customer.query.filter_by(phone=normalized_phone).first()
        if customer is not None:
            customer.name = guest_name
        else:
            customer = Customer(name=guest_name, phone=normalized_phone)
            db.session.add(customer)
            db.session.flush()

        totals = summary["totals_decimal"]
        order_code = generate_order_code()
        tracking_token = secrets.token_urlsafe(24)
        order = Order(
            order_code=order_code,
            tracking_token=tracking_token,
            idempotency_key=clean_idem,
            restaurant_id=restaurant.id,
            table_id=table.id,
            customer_id=customer.id,
            customer_name=guest_name,
            notes=clean_notes,
            status="Pending",
            subtotal=totals["subtotal"],
            tax_amount=totals["tax_amount"],
            service_charge=totals["service_charge"],
            total_amount=totals["total_amount"],
        )
        db.session.add(order)
        db.session.flush()

        for line in summary["items"]:
            order_item = OrderItem(
                order_id=order.id,
                food_item_id=line["food_item_id"],
                item_name_snapshot=line["name"],
                unit_price_snapshot=quantize_money(Decimal(str(line["unit_price"]))),
                quantity=line["quantity"],
                addons_text=", ".join(line["addons"]),
                addons_total=quantize_money(Decimal(str(line["addons_total"]))),
                special_note=line["note"],
                line_total=quantize_money(Decimal(str(line["line_total"]))),
            )
            db.session.add(order_item)

        payment = Payment(
            order_id=order.id,
            payment_method="upi" if is_upi else normalized_pay,
            gateway_provider="" if is_upi else "counter",
            amount=totals["total_amount"],
            status="Pending Verification" if is_upi else "Pending Counter",
            transaction_ref="",
        )
        db.session.add(payment)

        table.status = "Occupied"

        currency_sym = get_restaurant_display_dict(restaurant)["currency"]
        emit_manager_notification(
            restaurant_id=restaurant.id,
            event_type="new_order",
            title=f"New order {order.order_code} from Table {table.table_number}",
            message=f"{guest_name} placed {len(summary['items'])} item(s) total {currency_sym}{totals['total_amount']:.2f}",
            priority="normal",
            table_id=table.id,
            order_id=order.id,
            commit=False,
        )

        # Deduct linked inventory & raise low-stock notification if needed
        low_stock_alerted = False
        for line in summary["items"]:
            inv_items = InventoryItem.query.filter_by(
                restaurant_id=restaurant.id, food_item_id=line["food_item_id"], is_active=True
            ).all()
            for inv in inv_items:
                next_stock = max(Decimal("0.00"), Decimal(str(inv.current_stock)) - Decimal(str(line["quantity"])))
                inv.current_stock = next_stock
                if next_stock <= Decimal(str(inv.reorder_level)):
                    if check_and_emit_low_inventory(restaurant.id, inv, commit=False):
                        low_stock_alerted = True

        db.session.commit()
    except SQLAlchemyError:
        db.session.rollback()
        raise

    if low_stock_alerted:
        from app.realtime import emit_manager_dashboard_update

        emit_manager_dashboard_update(restaurant.id, "low_inventory", {"order_code": order.order_code})

    save_session_cart({}, table_id=table.id)
    _record_owned_order(order)
    return order


def emit_manager_notification(
    restaurant_id: int,
    event_type: str,
    title: str,
    message: str = "",
    priority: str = "normal",
    table_id: int | None = None,
    order_id: int | None = None,
    assigned_staff_id: int | None = None,
    commit: bool = False,
) -> ManagerNotification | None:
    """Create a central ManagerNotification record safely."""
    if priority not in {"low", "normal", "high", "critical"}:
        priority = "normal"
    notif = ManagerNotification(
        restaurant_id=restaurant_id,
        event_type=(event_type or "system_event")[:40],
        table_id=table_id,
        order_id=order_id,
        priority=priority,
        title=(title or "")[:160],
        message=(message or "")[:500],
        assigned_staff_id=assigned_staff_id,
        is_read=False,
        resolution_status="Open",
    )
    db.session.add(notif)
    if commit:
        db.session.commit()
    return notif


def check_and_emit_low_inventory(restaurant_id: int, inv: InventoryItem, commit: bool = False) -> bool:
    """Create a low_inventory alert if one is not already Open for this SKU/item."""
    existing = ManagerNotification.query.filter(
        ManagerNotification.restaurant_id == restaurant_id,
        ManagerNotification.event_type == "low_inventory",
        ManagerNotification.resolution_status == "Open",
        ManagerNotification.title.contains(inv.item_name[:80]),
    ).first()
    if existing is None:
        emit_manager_notification(
            restaurant_id=restaurant_id,
            event_type="low_inventory",
            title=f"Low inventory: {inv.item_name}",
            message=f"Stock is {inv.current_stock} {inv.unit} (threshold {inv.reorder_level} {inv.unit})",
            priority="high",
            commit=commit,
        )
        if commit:
            from app.realtime import emit_manager_dashboard_update

            emit_manager_dashboard_update(restaurant_id, "low_inventory", {"item_name": inv.item_name})
        return True
    return False


def sync_delayed_order_notifications(restaurant: Restaurant | None) -> int:
    """Detect active Pending/Preparing orders exceeding prep_sla_minutes and emit delayed_order alerts once."""
    if not restaurant:
        return 0
    sla = max(1, int(restaurant.prep_sla_minutes or 20))
    cutoff = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(minutes=sla)
    delayed_orders = Order.query.filter(
        Order.restaurant_id == restaurant.id,
        Order.status.in_(["Pending", "Preparing"]),
        Order.created_at <= cutoff,
    ).all()
    created = 0
    for ord_obj in delayed_orders:
        already = ManagerNotification.query.filter_by(
            restaurant_id=restaurant.id,
            event_type="delayed_order",
            order_id=ord_obj.id,
        ).first()
        if already is None:
            emit_manager_notification(
                restaurant_id=restaurant.id,
                event_type="delayed_order",
                title=f"Delayed order {ord_obj.order_code} (Table {ord_obj.table.table_number})",
                message=f"Order has remained in '{ord_obj.status}' status past {sla}-minute SLA.",
                priority="critical",
                table_id=ord_obj.table_id,
                order_id=ord_obj.id,
                commit=False,
            )
            created += 1
    if created:
        db.session.commit()
    return created


def compute_daily_dashboard_metrics(
    restaurant: Restaurant | None,
    currency: str = "$",
    now_utc: datetime | None = None,
) -> dict:
    """Compute strictly current-business-day counters in Asia/Kolkata without deleting historical data."""
    if not restaurant:
        biz_date = current_business_date(DEFAULT_TIMEZONE, now_utc=now_utc)
        return {
            "business_date": biz_date.isoformat(),
            "timezone": DEFAULT_TIMEZONE,
            "today_orders": 0,
            "today_revenue": format_currency_locale(0, currency),
            "today_revenue_num": 0.0,
            "completed_today": 0,
            "pending_today": 0,
            "cancelled_today": 0,
            "carryover_pending": 0,
            "kitchen_pending_today": 0,
            "kitchen_preparing_today": 0,
            "kitchen_ready_today": 0,
            "payments_today": 0,
            "payments_today_amount": format_currency_locale(0, currency),
            "payments_today_amount_num": 0.0,
            "customer_requests_today": 0,
            "active_requests_today": 0,
            "open_requests_carryover": 0,
            "waiter_calls_today": 0,
            "open_waiter_calls_now": 0,
            "open_bill_requests_now": 0,
            "complaints_today": 0,
            "bill_requests_today": 0,
            "today_notifications_count": 0,
        }

    tz_name = (getattr(restaurant, "timezone", None) or DEFAULT_TIMEZONE).strip() or DEFAULT_TIMEZONE
    biz_date = current_business_date(tz_name, now_utc=now_utc)
    start_utc, end_utc = business_date_utc_bounds(biz_date, tz_name=tz_name)

    today_orders_rows = Order.query.filter(
        Order.restaurant_id == restaurant.id,
        Order.created_at >= start_utc,
        Order.created_at < end_utc,
    ).all()

    today_orders = len(today_orders_rows)
    completed_today = sum(1 for o in today_orders_rows if o.status == "Completed")
    kitchen_pending_today = sum(1 for o in today_orders_rows if o.status == "Pending")
    kitchen_preparing_today = sum(1 for o in today_orders_rows if o.status == "Preparing")
    kitchen_ready_today = sum(1 for o in today_orders_rows if o.status == "Ready")
    pending_today = kitchen_pending_today + kitchen_preparing_today + kitchen_ready_today
    cancelled_today = sum(1 for o in today_orders_rows if o.status == "Cancelled")
    today_revenue_num = sum((float(o.total_amount) for o in today_orders_rows if o.status != "Cancelled"), 0.0)

    carryover_pending = Order.query.filter(
        Order.restaurant_id == restaurant.id,
        Order.created_at < start_utc,
        Order.status.in_(["Pending", "Preparing", "Ready"]),
    ).count()

    paid_today_rows = (
        Payment.query.join(Order)
        .filter(
            Order.restaurant_id == restaurant.id,
            Payment.status == "Paid",
            Payment.paid_at.isnot(None),
            Payment.paid_at >= start_utc,
            Payment.paid_at < end_utc,
        )
        .all()
    )
    payments_today = len(paid_today_rows)
    payments_today_amount_num = sum((float(p.amount) for p in paid_today_rows), 0.0)

    reqs_today = CustomerRequest.query.filter(
        CustomerRequest.restaurant_id == restaurant.id,
        CustomerRequest.created_at >= start_utc,
        CustomerRequest.created_at < end_utc,
    ).all()
    customer_requests_today = len(reqs_today)
    complaints_today = sum(1 for r in reqs_today if (r.request_type or "").lower() == "complaint")
    active_requests_today = sum(1 for r in reqs_today if r.status in {"New", "Assigned", "In Progress"})
    open_requests_carryover = CustomerRequest.query.filter(
        CustomerRequest.restaurant_id == restaurant.id,
        CustomerRequest.created_at < start_utc,
        CustomerRequest.status.in_(["New", "Assigned", "In Progress"]),
    ).count()

    waiter_calls_today = WaiterCall.query.filter(
        WaiterCall.restaurant_id == restaurant.id,
        WaiterCall.created_at >= start_utc,
        WaiterCall.created_at < end_utc,
    ).count()
    open_waiter_calls_now = WaiterCall.query.filter(
        WaiterCall.restaurant_id == restaurant.id,
        WaiterCall.status.in_(["Open", "Assigned", "Accepted", "In Progress"]),
    ).count()

    bill_requests_today = BillRequest.query.filter(
        BillRequest.restaurant_id == restaurant.id,
        BillRequest.created_at >= start_utc,
        BillRequest.created_at < end_utc,
    ).count()
    open_bill_requests_now = BillRequest.query.filter(
        BillRequest.restaurant_id == restaurant.id,
        BillRequest.status == "Open",
    ).count()

    today_notifications_count = ManagerNotification.query.filter(
        ManagerNotification.restaurant_id == restaurant.id,
        ManagerNotification.created_at >= start_utc,
        ManagerNotification.created_at < end_utc,
    ).count()

    return {
        "business_date": biz_date.isoformat(),
        "timezone": tz_name,
        "start_utc": start_utc.isoformat() + "Z",
        "end_utc": end_utc.isoformat() + "Z",
        "today_orders": today_orders,
        "today_revenue": format_currency_locale(today_revenue_num, currency),
        "today_revenue_num": today_revenue_num,
        "completed_today": completed_today,
        "pending_today": pending_today,
        "cancelled_today": cancelled_today,
        "carryover_pending": carryover_pending,
        "kitchen_pending_today": kitchen_pending_today,
        "kitchen_preparing_today": kitchen_preparing_today,
        "kitchen_ready_today": kitchen_ready_today,
        "payments_today": payments_today,
        "payments_today_amount": format_currency_locale(payments_today_amount_num, currency),
        "payments_today_amount_num": payments_today_amount_num,
        "customer_requests_today": customer_requests_today,
        "active_requests_today": active_requests_today,
        "open_requests_carryover": open_requests_carryover,
        "waiter_calls_today": waiter_calls_today,
        "open_waiter_calls_now": open_waiter_calls_now,
        "open_bill_requests_now": open_bill_requests_now,
        "complaints_today": complaints_today,
        "bill_requests_today": bill_requests_today,
        "today_notifications_count": today_notifications_count,
    }


def build_order_timeline(order: Order, tz_name: str = DEFAULT_TIMEZONE) -> dict:
    """Build exact Asia/Kolkata timeline and durations for an order without inventing missing times."""
    pay_confirmed_at = order.payment.paid_at if (order.payment and order.payment.paid_at) else None
    prep_start = order.preparing_at or order.accepted_at
    prep_end = order.ready_at
    total_end = order.completed_at or order.cancelled_at or order.served_at

    milestones = [
        {"key": "order_created", "label": "Customer Order Placed", "at": order.created_at, "display": format_local_datetime(order.created_at, tz_name)},
        {"key": "payment_confirmed", "label": "Payment Confirmed", "at": pay_confirmed_at, "display": format_local_datetime(pay_confirmed_at, tz_name)},
        {"key": "kitchen_accepted", "label": "Kitchen Accepted", "at": order.accepted_at, "display": format_local_datetime(order.accepted_at, tz_name)},
        {"key": "prep_started", "label": "Preparation Started", "at": order.preparing_at, "display": format_local_datetime(order.preparing_at, tz_name)},
        {"key": "food_ready", "label": "Food Ready", "at": order.ready_at, "display": format_local_datetime(order.ready_at, tz_name)},
        {"key": "food_served", "label": "Food Served", "at": order.served_at, "display": format_local_datetime(order.served_at, tz_name)},
        {"key": "order_completed", "label": "Order Completed", "at": order.completed_at, "display": format_local_datetime(order.completed_at, tz_name)},
        {"key": "order_cancelled", "label": "Order Cancelled", "at": order.cancelled_at, "display": format_local_datetime(order.cancelled_at, tz_name)},
    ]

    return {
        "order_code": order.order_code,
        "table_number": order.table.table_number if order.table else "",
        "customer_name": order.customer_name,
        "status": order.status,
        "payment_status": order.payment.status if order.payment else "Unpaid",
        "timezone": tz_name,
        "order_time": format_local_datetime(order.created_at, tz_name),
        "payment_time": format_local_datetime(pay_confirmed_at, tz_name),
        "kitchen_accepted_time": format_local_datetime(order.accepted_at, tz_name),
        "prep_start_time": format_local_datetime(order.preparing_at, tz_name),
        "food_ready_time": format_local_datetime(order.ready_at, tz_name),
        "serving_time": format_local_datetime(order.served_at, tz_name),
        "completion_time": format_local_datetime(order.completed_at, tz_name),
        "cancellation_time": format_local_datetime(order.cancelled_at, tz_name),
        "prep_duration": format_duration_human(prep_start, prep_end),
        "prep_duration_seconds": duration_seconds_between(prep_start, prep_end),
        "total_duration": format_duration_human(order.created_at, total_end),
        "total_duration_seconds": duration_seconds_between(order.created_at, total_end),
        "milestones": [
            {"key": m["key"], "label": m["label"], "reached": m["at"] is not None, "display": m["display"]}
            for m in milestones
            if m["key"] != "order_cancelled" or m["at"] is not None
        ],
    }


def compute_sales_report(
    restaurant_id: int,
    currency: str = "$",
    start_utc: datetime | None = None,
    end_utc: datetime | None = None,
    tz_name: str = DEFAULT_TIMEZONE,
) -> dict:
    """Shared DB-aggregated revenue, top-dishes, and category breakdown helper with date-range filtering."""
    order_filters = [Order.restaurant_id == restaurant_id, Order.status != "Cancelled"]
    all_order_filters = [Order.restaurant_id == restaurant_id]
    if start_utc is not None:
        order_filters.append(Order.created_at >= start_utc)
        all_order_filters.append(Order.created_at >= start_utc)
    if end_utc is not None:
        order_filters.append(Order.created_at < end_utc)
        all_order_filters.append(Order.created_at < end_utc)

    active_orders = Order.query.filter(*order_filters).order_by(Order.created_at.asc()).all()
    all_orders_period = Order.query.filter(*all_order_filters).all()

    gross_revenue = sum((float(o.total_amount) for o in active_orders), 0.0)
    total_orders = len(active_orders)
    avg_order = (gross_revenue / total_orders) if total_orders else 0.0
    cancelled_orders = sum(1 for o in all_orders_period if o.status == "Cancelled")
    completed_orders = sum(1 for o in all_orders_period if o.status == "Completed")

    lang = get_locale()
    daily_map = {}
    for o in active_orders:
        local_dt = utc_to_local(o.created_at, tz_name=tz_name) or o.created_at
        day_iso = local_dt.date().isoformat()
        day_label = format_date_locale(o.created_at, include_time=False, lang=lang, tz_name=tz_name)
        bucket = daily_map.setdefault(day_iso, {"date": day_iso, "day": day_label, "revenue": 0.0, "orders": 0})
        bucket["revenue"] += float(o.total_amount)
        bucket["orders"] += 1
    daily_revenue = [daily_map[k] for k in sorted(daily_map.keys())]

    top_rows = (
        db.session.query(
            OrderItem.item_name_snapshot,
            FoodCategory.name,
            func.sum(OrderItem.quantity).label("qty_sold"),
            func.sum(OrderItem.line_total).label("revenue"),
        )
        .join(Order, Order.id == OrderItem.order_id)
        .join(FoodItem, FoodItem.id == OrderItem.food_item_id)
        .join(FoodCategory, FoodCategory.id == FoodItem.category_id)
        .filter(*order_filters)
        .group_by(OrderItem.item_name_snapshot, FoodCategory.name)
        .order_by(func.sum(OrderItem.quantity).desc())
        .limit(8)
        .all()
    )
    top_items = [
        {
            "name": row[0],
            "category": row[1],
            "qty_sold": int(row[2] or 0),
            "revenue": float(row[3] or 0),
        }
        for row in top_rows
    ]

    cat_rows = (
        db.session.query(
            FoodCategory.name,
            func.sum(OrderItem.line_total).label("cat_rev"),
        )
        .join(FoodItem, FoodItem.category_id == FoodCategory.id)
        .join(OrderItem, OrderItem.food_item_id == FoodItem.id)
        .join(Order, Order.id == OrderItem.order_id)
        .filter(*order_filters)
        .group_by(FoodCategory.name)
        .order_by(func.sum(OrderItem.line_total).desc())
        .all()
    )
    total_cat_rev = sum((float(r[1] or 0) for r in cat_rows), 0.0) or 1.0
    category_split = [
        {
            "name": r[0],
            "amount": format_currency_locale(float(r[1] or 0), currency),
            "percent": round((float(r[1] or 0) / total_cat_rev) * 100),
        }
        for r in cat_rows
    ]

    paid_filters = [Order.restaurant_id == restaurant_id, Payment.status == "Paid"]
    if start_utc is not None:
        paid_filters.append(Payment.paid_at.isnot(None))
        paid_filters.append(Payment.paid_at >= start_utc)
    if end_utc is not None:
        paid_filters.append(Payment.paid_at < end_utc)

    paid_count = Payment.query.join(Order).filter(*paid_filters).count()

    return {
        "kpis": {
            "gross_revenue": format_currency_locale(gross_revenue, currency),
            "gross_revenue_num": gross_revenue,
            "total_orders": total_orders,
            "all_orders": len(all_orders_period),
            "completed_orders": completed_orders,
            "cancelled_orders": cancelled_orders,
            "avg_order_value": format_currency_locale(avg_order, currency),
            "paid_orders": paid_count,
        },
        "daily_revenue": daily_revenue,
        "top_items": top_items,
        "category_split": category_split,
    }

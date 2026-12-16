import hmac
from urllib.parse import urlparse
from flask import Blueprint, Response, abort, flash, make_response, redirect, render_template, request, session, url_for
from app.extensions import db
from app.i18n import LANG_COOKIE_NAME, is_supported_language, t
from app.models import CustomerRequest, FoodCategory, FoodItem, Order, Restaurant, RestaurantTable
from app.utils.auth import get_current_staff, is_order_authorized
from app.utils.receipt_pdf import build_receipt_pdf
from app.utils.timezone import DEFAULT_TIMEZONE, format_local_datetime
from app.utils.upi_payment import resolve_restaurant_gateway_config
from app.services import (
    build_cart_summary,
    get_default_restaurant,
    get_restaurant_display_dict,
    resolve_active_restaurant,
    resolve_active_table,
)

customer_bp = Blueprint("customer", __name__)


def _customer_base_context(active_page: str):
    restaurant = resolve_active_restaurant()
    table = resolve_active_table(restaurant)
    cart_summary = build_cart_summary(restaurant)
    return restaurant, {
        "restaurant": get_restaurant_display_dict(restaurant),
        "active_page": active_page,
        "active_table": table.table_number if table else "T-01",
        "active_table_id": table.id if table else None,
        "cart_summary": cart_summary,
    }


@customer_bp.route("/")
def home():
    restaurant, ctx = _customer_base_context("home")
    if restaurant:
        featured = (
            FoodItem.query.filter_by(restaurant_id=restaurant.id, is_bestseller=True)
            .order_by(FoodItem.id.asc())
            .limit(4)
            .all()
        )
        all_items = FoodItem.query.filter_by(restaurant_id=restaurant.id).all()
        tables = (
            RestaurantTable.query.filter_by(restaurant_id=restaurant.id, is_active=True)
            .order_by(RestaurantTable.table_number.asc())
            .all()
        )
    else:
        featured, all_items, tables = [], [], []

    return render_template(
        "home.html",
        featured_items=featured,
        menu_items=all_items,
        tables=tables,
        **ctx,
    )


@customer_bp.route("/set-language/<string:lang>")
def set_language(lang: str):
    """Switch active UI language cleanly without altering cart or active orders."""
    target = lang.strip().lower()
    if not is_supported_language(target):
        target = "en"
    session["lang"] = target

    staff = get_current_staff()
    if staff is not None:
        staff.preferred_lang = target
        db.session.commit()

    next_url = request.args.get("next", "")
    parsed = urlparse(next_url)
    if not next_url or parsed.scheme or parsed.netloc or not next_url.startswith("/"):
        next_url = url_for("customer.home")

    resp = make_response(redirect(next_url))
    resp.set_cookie(LANG_COOKIE_NAME, target, max_age=60 * 60 * 24 * 365, samesite="Lax")
    return resp


@customer_bp.route("/table/<string:qr_token>")
@customer_bp.route("/table/<string:qr_token>/")
def scan_table_qr(qr_token: str):
    """Landing URL encoded inside each table's generated QR code."""
    clean_tok = (qr_token or "").strip()
    tbl = RestaurantTable.query.filter_by(qr_token=clean_tok).first()
    if tbl is None:
        resp = make_response(
            render_template(
                "errors/qr_error.html",
                code_label="QR Code Not Recognized",
                heading="Invalid or Regenerated Table QR",
                message="We could not verify this table QR code. If the restaurant updated its QR standees, please scan the latest QR on your table or ask your server.",
                icon="bi-qr-code",
            ),
            404,
        )
        resp.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
        return resp
    if not tbl.is_active:
        resp = make_response(
            render_template(
                "errors/qr_error.html",
                code_label=f"Table {tbl.table_number} Inactive",
                heading="Table Currently Unavailable",
                message=f"Table {tbl.table_number} is currently deactivated or closed for service. Please speak with restaurant staff for seating.",
                icon="bi-slash-circle",
            ),
            410,
        )
        resp.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
        return resp

    rest = Restaurant.query.filter_by(id=tbl.restaurant_id).first()
    if rest is None or not rest.is_active:
        resp = make_response(
            render_template(
                "errors/qr_error.html",
                code_label="Ordering Paused",
                heading="Restaurant Ordering Unavailable",
                message="Digital QR ordering for this venue is currently paused. Please ask restaurant staff for assistance.",
                icon="bi-shop-window",
            ),
            403,
        )
        resp.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
        return resp

    session["restaurant_id"] = tbl.restaurant_id
    session["table_id"] = tbl.id
    session["table_number"] = tbl.table_number
    session["qr_token"] = tbl.qr_token
    session["qr_verified"] = True
    flash(t("common.qr_verified_flash", table=tbl.table_number, zone=tbl.zone), "success")
    resp = make_response(redirect(url_for("customer.menu", qr=tbl.qr_token, welcome="1")))
    resp.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
    resp.headers["Pragma"] = "no-cache"
    return resp


@customer_bp.route("/menu")
def menu():
    restaurant, ctx = _customer_base_context("menu")
    if restaurant:
        categories = (
            FoodCategory.query.filter_by(restaurant_id=restaurant.id, is_active=True)
            .order_by(FoodCategory.display_order.asc(), FoodCategory.id.asc())
            .all()
        )
        menu_items = (
            FoodItem.query.filter_by(restaurant_id=restaurant.id)
            .order_by(FoodItem.is_available.desc(), FoodItem.is_bestseller.desc(), FoodItem.id.asc())
            .all()
        )
    else:
        categories, menu_items = [], []

    return render_template(
        "customer/menu.html",
        categories=categories,
        menu_items=menu_items,
        **ctx,
    )


@customer_bp.route("/food/<int:item_id>")
def food_details(item_id: int):
    restaurant, ctx = _customer_base_context("menu")
    if restaurant:
        item = FoodItem.query.filter_by(id=item_id, restaurant_id=restaurant.id).first()
    else:
        item = FoodItem.query.filter_by(id=item_id).first()
    if item is None:
        abort(404)
    related = (
        FoodItem.query.filter(
            FoodItem.restaurant_id == item.restaurant_id,
            FoodItem.id != item.id,
            FoodItem.is_available.is_(True),
        )
        .limit(3)
        .all()
    )
    return render_template(
        "customer/food_details.html",
        item=item,
        related_items=related,
        **ctx,
    )


@customer_bp.route("/cart")
def cart():
    _, ctx = _customer_base_context("cart")
    return render_template("customer/cart.html", **ctx)


@customer_bp.route("/track-order")
def track_order():
    restaurant, ctx = _customer_base_context("track")
    explicit_code = request.args.get("code", "").strip()
    supplied_token = request.args.get("token", "").strip()
    session_last_code = session.get("last_order_code", "")

    owned_map = session.get("owned_orders")
    owned_codes = list(owned_map.keys()) if isinstance(owned_map, dict) else []

    orders = []
    current_order = None
    access_denied = False

    if restaurant:
        if owned_codes:
            owned_rows = (
                Order.query.filter(
                    Order.restaurant_id == restaurant.id,
                    Order.order_code.in_(owned_codes),
                )
                .order_by(Order.created_at.desc())
                .limit(8)
                .all()
            )
            orders = [o for o in owned_rows if is_order_authorized(o)]

        if explicit_code:
            candidate = Order.query.filter_by(order_code=explicit_code).first()
            if candidate and is_order_authorized(candidate, supplied_token=supplied_token):
                current_order = candidate
                if all(o.id != current_order.id for o in orders):
                    orders = [current_order] + orders
            else:
                access_denied = True
                orders = []
        elif session_last_code:
            candidate = Order.query.filter_by(
                restaurant_id=restaurant.id, order_code=session_last_code
            ).first()
            if candidate and is_order_authorized(candidate):
                current_order = candidate
        if current_order is None and not access_denied and orders:
            current_order = orders[0]

    if current_order:
        ctx["active_table"] = current_order.table.table_number

    owned_reqs = []
    if restaurant:
        req_map = session.get("owned_requests")
        if isinstance(req_map, dict) and req_map:
            candidates = (
                CustomerRequest.query.filter(
                    CustomerRequest.restaurant_id == restaurant.id,
                    CustomerRequest.request_code.in_(list(req_map.keys())),
                )
                .order_by(CustomerRequest.created_at.desc())
                .all()
            )
            owned_reqs = [
                r for r in candidates if req_map.get(r.request_code) and hmac.compare_digest(str(req_map[r.request_code]), str(r.session_token))
            ]

    status_code = 403 if access_denied else 200
    return (
        render_template(
            "customer/track_order.html",
            orders=orders,
            current_order=current_order,
            owned_requests=owned_reqs,
            access_denied=access_denied,
            **ctx,
        ),
        status_code,
    )


@customer_bp.route("/orders/<order_code>/invoice")
def order_invoice(order_code: str):
    """Printable / verified customer invoice protected by order authorization."""
    order = Order.query.filter_by(order_code=order_code.strip()).first()
    if not order:
        abort(404)
    supplied_token = request.args.get("token", "").strip()
    if not is_order_authorized(order, supplied_token=supplied_token):
        abort(403)
    restaurant_obj = db.session.get(Restaurant, order.restaurant_id)
    restaurant_dict = get_restaurant_display_dict(restaurant_obj)
    gw = resolve_restaurant_gateway_config(restaurant_obj)
    tz_name = getattr(restaurant_obj, "timezone", None) or DEFAULT_TIMEZONE
    pdf_url = url_for("customer.order_invoice_pdf", order_code=order.order_code, token=order.tracking_token)
    share_url = url_for("customer.order_invoice", order_code=order.order_code, token=order.tracking_token, _external=True)
    return render_template(
        "customer/invoice.html",
        order=order,
        payment=order.payment,
        restaurant=restaurant_dict,
        cart_summary=build_cart_summary(restaurant_obj),
        active_page="track",
        active_table=order.table.table_number if order.table else "T-01",
        printer_enabled=bool(gw.get("receipt_printer_enabled")),
        printer_note=gw.get("printer_header_note", ""),
        tz_name=tz_name,
        pdf_url=pdf_url,
        share_url=share_url,
    )


@customer_bp.route("/orders/<order_code>/invoice.pdf")
def order_invoice_pdf(order_code: str):
    """Downloadable PDF receipt protected by identical order authorization."""
    order = Order.query.filter_by(order_code=order_code.strip()).first()
    if not order:
        abort(404)
    supplied_token = request.args.get("token", "").strip()
    if not is_order_authorized(order, supplied_token=supplied_token):
        abort(403)
    restaurant_obj = db.session.get(Restaurant, order.restaurant_id)
    gw = resolve_restaurant_gateway_config(restaurant_obj)
    tz_name = getattr(restaurant_obj, "timezone", None) or DEFAULT_TIMEZONE
    pdf_bytes = build_receipt_pdf(
        order,
        get_restaurant_display_dict(restaurant_obj),
        order.payment,
        tz_name=tz_name,
        printer_note=gw.get("printer_header_note", "") if gw.get("receipt_printer_enabled") else "",
    )
    return Response(
        pdf_bytes,
        mimetype="application/pdf",
        headers={"Content-Disposition": f"attachment; filename=DineFlow_Receipt_{order.order_code}.pdf"},
    )

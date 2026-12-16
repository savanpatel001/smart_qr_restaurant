import csv
import io
import json
import secrets
from datetime import datetime, timezone
from flask import Blueprint, Response, current_app, flash, redirect, render_template, request, url_for
from sqlalchemy import func
from app.extensions import db
from app.i18n import format_currency_locale, format_date_locale, get_locale, t
from app.models import (
    BillRequest,
    FoodCategory,
    FoodItem,
    Order,
    OrderItem,
    Payment,
    RestaurantTable,
    Review,
    WaiterCall,
)
from app.realtime import emit_manager_dashboard_update
from app.services import compute_sales_report, get_restaurant_display_dict
from app.utils.auth import admin_required, get_current_staff, get_staff_restaurant, record_audit_log
from app.utils.upi_payment import record_payment_status_change
from app.utils.billing import ALLOWED_TABLE_STATUSES
from app.utils.qr_helper import build_table_qr_url, generate_table_qr, get_public_base_url, remove_qr_image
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

admin_bp = Blueprint("admin", __name__, url_prefix="/admin")


def _utc_now():
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _compute_sales_report(restaurant_id: int, currency: str = "$") -> dict:
    return compute_sales_report(restaurant_id, currency=currency)


@admin_bp.route("/")
@admin_bp.route("/dashboard")
@admin_required
def dashboard():
    restaurant = get_staff_restaurant()
    display_rest = get_restaurant_display_dict(restaurant)
    orders, tables, waiter_calls, bill_requests, reviews = [], [], [], [], []
    report = {
        "kpis": {
            "gross_revenue": format_currency_locale(0, display_rest["currency"]),
            "total_orders": 0,
            "avg_order_value": format_currency_locale(0, display_rest["currency"]),
            "paid_orders": 0,
        }
    }
    occupied_count = 0

    if restaurant:
        report = _compute_sales_report(restaurant.id, currency=display_rest["currency"])
        orders = (
            Order.query.filter_by(restaurant_id=restaurant.id)
            .order_by(Order.created_at.desc())
            .limit(12)
            .all()
        )
        tables = (
            RestaurantTable.query.filter_by(restaurant_id=restaurant.id, is_active=True)
            .order_by(RestaurantTable.table_number.asc())
            .all()
        )
        occupied_count = sum(1 for t in tables if t.status == "Occupied")
        waiter_calls = (
            WaiterCall.query.filter_by(restaurant_id=restaurant.id, status="Open")
            .order_by(WaiterCall.created_at.desc())
            .all()
        )
        bill_requests = (
            BillRequest.query.filter_by(restaurant_id=restaurant.id, status="Open")
            .order_by(BillRequest.created_at.desc())
            .all()
        )
        reviews = (
            Review.query.filter_by(restaurant_id=restaurant.id)
            .order_by(Review.created_at.desc())
            .limit(5)
            .all()
        )

    return render_template(
        "admin/dashboard.html",
        restaurant=display_rest,
        report=report,
        orders=orders,
        tables=tables,
        occupied_count=occupied_count,
        waiter_calls=waiter_calls,
        bill_requests=bill_requests,
        reviews=reviews,
        active_page="admin_dashboard",
    )


@admin_bp.route("/orders/<string:order_code>/settle-payment", methods=["POST"])
@admin_required
def settle_order_payment(order_code: str):
    restaurant = get_staff_restaurant()
    if not restaurant:
        flash("No active restaurant configured.", "danger")
        return redirect(url_for("admin.dashboard"))
    order = Order.query.filter_by(restaurant_id=restaurant.id, order_code=order_code).first_or_404()
    if order.status == "Cancelled":
        flash(f"Cannot settle payment for cancelled order {order.order_code}.", "warning")
        return redirect(url_for("admin.dashboard"))

    staff = get_current_staff()
    method = request.form.get("payment_method", "counter_cash")
    if method not in {"counter_cash", "counter_card"}:
        method = "counter_cash"
    try:
        ref = clean_text(request.form.get("transaction_ref", ""), "Reference", min_len=0, max_len=120, required=False)
    except ValidationError as exc:
        flash(str(exc), "danger")
        return redirect(url_for("admin.dashboard"))

    now = _utc_now()
    if order.payment is None:
        order.payment = Payment(
            order_id=order.id,
            payment_method=method,
            amount=order.total_amount,
        )
    prev_pay_status = order.payment.status
    order.payment.payment_method = method
    order.payment.gateway_provider = "counter"
    order.payment.paid_amount = order.total_amount
    order.payment.status = "Paid"
    order.payment.transaction_ref = ref or f"POS-{order.order_code}"
    order.payment.verified_by_admin_id = staff.id if staff else None
    order.payment.paid_at = order.payment.paid_at or now
    order.payment.verified_at = now
    record_payment_status_change(
        order.payment,
        prev_pay_status,
        "Paid",
        source="admin_pos",
        note=f"Counter settlement by {staff.username if staff else 'admin'}",
    )
    if order.status == "Ready":
        order.status = "Completed"
        order.record_status_timestamp("Completed", ts=now)
    order.table.status = "Available"

    db.session.commit()
    record_audit_log(
        "ADMIN_PAYMENT_SETTLED",
        "order",
        order.order_code,
        {"method": method, "amount": float(order.total_amount), "ref": order.payment.transaction_ref},
        commit=True,
    )
    emit_manager_dashboard_update(restaurant.id, "payment_settled", {"order_code": order.order_code})
    flash(t("errors.payment_settled", code=order.order_code), "success")
    return redirect(url_for("admin.dashboard"))


# ---------- Food & Category Management ----------
@admin_bp.route("/food")
@admin_required
def food_management():
    restaurant = get_staff_restaurant()
    categories, menu_items = [], []
    if restaurant:
        categories = (
            FoodCategory.query.filter_by(restaurant_id=restaurant.id)
            .order_by(FoodCategory.display_order.asc(), FoodCategory.id.asc())
            .all()
        )
        menu_items = (
            FoodItem.query.filter_by(restaurant_id=restaurant.id)
            .order_by(FoodItem.id.desc())
            .all()
        )
    return render_template(
        "admin/food_management.html",
        restaurant=get_restaurant_display_dict(restaurant),
        categories=categories,
        menu_items=menu_items,
        active_page="food_management",
    )


@admin_bp.route("/categories", methods=["POST"])
@admin_required
def create_category():
    restaurant = get_staff_restaurant()
    try:
        name = clean_text(request.form.get("name"), "Category name", min_len=2, max_len=80)
        name_gu = clean_text(request.form.get("name_gu", ""), "Gujarati category name", min_len=0, max_len=80, required=False)
        name_hi = clean_text(request.form.get("name_hi", ""), "Hindi category name", min_len=0, max_len=80, required=False)
        desc = clean_text(request.form.get("description", ""), "Description", min_len=0, max_len=255, required=False)
        icon = clean_text(request.form.get("icon", "bi-tag"), "Icon", min_len=2, max_len=64, required=False) or "bi-tag"

        exists = FoodCategory.query.filter_by(restaurant_id=restaurant.id, name=name).first()
        if exists:
            raise ValidationError(f"Category '{name}' already exists.")

        cat = FoodCategory(
            restaurant_id=restaurant.id,
            name=name,
            name_gu=name_gu,
            name_hi=name_hi,
            slug=slugify(name),
            icon=icon,
            description=desc,
        )
        db.session.add(cat)
        db.session.commit()
        flash(t("errors.category_created", name=cat.name), "success")
    except ValidationError as exc:
        flash(str(exc), "danger")
    return redirect(url_for("admin.food_management"))


@admin_bp.route("/categories/<int:cat_id>/delete", methods=["POST"])
@admin_required
def delete_category(cat_id: int):
    restaurant = get_staff_restaurant()
    cat = FoodCategory.query.filter_by(id=cat_id, restaurant_id=restaurant.id).first_or_404()
    if cat.items:
        flash(t("errors.category_in_use", name=cat.name), "warning")
    else:
        db.session.delete(cat)
        db.session.commit()
        flash(t("errors.category_removed", name=cat.name), "success")
    return redirect(url_for("admin.food_management"))


@admin_bp.route("/food/create", methods=["POST"])
@admin_required
def create_food_item():
    restaurant = get_staff_restaurant()
    try:
        name = clean_text(request.form.get("name"), "Dish name", min_len=2, max_len=140)
        name_gu = clean_text(request.form.get("name_gu", ""), "Gujarati dish name", min_len=0, max_len=140, required=False)
        name_hi = clean_text(request.form.get("name_hi", ""), "Hindi dish name", min_len=0, max_len=140, required=False)
        cat_id = validate_positive_int(request.form.get("category_id"), "Category", min_val=1, max_val=999999)
        cat = FoodCategory.query.filter_by(id=cat_id, restaurant_id=restaurant.id).first()
        if not cat:
            raise ValidationError(t("errors.category_not_found"))

        price = validate_price(request.form.get("price"))
        prep_time = clean_text(request.form.get("prep_time", "12-15 min"), "Prep time", min_len=1, max_len=40, required=False) or "12-15 min"
        calories = clean_text(request.form.get("calories", ""), "Calories", min_len=0, max_len=40, required=False)
        spice_level = request.form.get("spice_level", "Mild").strip()
        if spice_level not in {"None", "Mild", "Medium", "Hot"}:
            spice_level = "Mild"
        allergens_json = parse_allergens(request.form.get("allergens", ""))
        addons_json = parse_addons_text(request.form.get("addons_text", ""))
        short_desc = clean_text(request.form.get("short_desc", ""), "Short description", min_len=0, max_len=255, required=False)
        description = clean_text(request.form.get("description", short_desc), "Description", min_len=0, max_len=2000, required=False)
        description_gu = clean_text(request.form.get("description_gu", ""), "Gujarati description", min_len=0, max_len=2000, required=False)
        description_hi = clean_text(request.form.get("description_hi", ""), "Hindi description", min_len=0, max_len=2000, required=False)
        dietary = request.form.get("dietary", "veg")
        is_veg = dietary == "veg"
        is_bestseller = validate_bool(request.form.get("is_bestseller"))
        is_available = validate_bool(request.form.get("is_available", "true"))

        uploaded = save_validated_image(
            request.files.get("image"),
            current_app.config["UPLOAD_FOLDER"],
            current_app.config["ALLOWED_IMAGE_EXTENSIONS"],
            max_bytes=current_app.config.get("MAX_CONTENT_LENGTH", 5 * 1024 * 1024),
        )

        item = FoodItem(
            restaurant_id=restaurant.id,
            category_id=cat.id,
            name=name,
            name_gu=name_gu,
            name_hi=name_hi,
            short_desc=short_desc or description[:140],
            short_desc_gu=description_gu[:140] if description_gu else "",
            short_desc_hi=description_hi[:140] if description_hi else "",
            description=description or short_desc,
            description_gu=description_gu,
            description_hi=description_hi,
            price=price,
            prep_time=prep_time,
            calories=calories,
            spice_level=spice_level,
            is_veg=is_veg,
            is_bestseller=is_bestseller,
            is_available=is_available,
            image_path=uploaded or "images/dish-pizza.jpg",
            allergens_json=allergens_json,
            addons_json=addons_json,
        )
        db.session.add(item)
        db.session.commit()
        flash(t("errors.dish_added", name=item.name), "success")
    except ValidationError as exc:
        flash(str(exc), "danger")
    return redirect(url_for("admin.food_management"))


@admin_bp.route("/food/<int:item_id>/edit", methods=["POST"])
@admin_required
def edit_food_item(item_id: int):
    restaurant = get_staff_restaurant()
    item = FoodItem.query.filter_by(id=item_id, restaurant_id=restaurant.id).first_or_404()
    try:
        item.name = clean_text(request.form.get("name"), "Dish name", min_len=2, max_len=140)
        item.name_gu = clean_text(request.form.get("name_gu", item.name_gu), "Gujarati dish name", min_len=0, max_len=140, required=False)
        item.name_hi = clean_text(request.form.get("name_hi", item.name_hi), "Hindi dish name", min_len=0, max_len=140, required=False)
        cat_id = validate_positive_int(request.form.get("category_id"), "Category", min_val=1, max_val=999999)
        cat = FoodCategory.query.filter_by(id=cat_id, restaurant_id=restaurant.id).first()
        if not cat:
            raise ValidationError(t("errors.category_not_found"))
        item.category_id = cat.id
        item.price = validate_price(request.form.get("price"))
        item.prep_time = clean_text(request.form.get("prep_time", item.prep_time), "Prep time", min_len=1, max_len=40, required=False) or item.prep_time
        if "calories" in request.form:
            item.calories = clean_text(request.form.get("calories", ""), "Calories", min_len=0, max_len=40, required=False)
        if "spice_level" in request.form:
            lvl = request.form.get("spice_level", "Mild").strip()
            item.spice_level = lvl if lvl in {"None", "Mild", "Medium", "Hot"} else item.spice_level
        if "allergens" in request.form:
            item.allergens_json = parse_allergens(request.form.get("allergens", ""))
        if "addons_text" in request.form:
            item.addons_json = parse_addons_text(request.form.get("addons_text", ""))
        short_desc = clean_text(request.form.get("short_desc", ""), "Short description", min_len=0, max_len=255, required=False)
        description = clean_text(request.form.get("description", short_desc), "Description", min_len=0, max_len=2000, required=False)
        description_gu = clean_text(request.form.get("description_gu", item.description_gu), "Gujarati description", min_len=0, max_len=2000, required=False)
        description_hi = clean_text(request.form.get("description_hi", item.description_hi), "Hindi description", min_len=0, max_len=2000, required=False)
        item.short_desc = short_desc or description[:140]
        item.short_desc_gu = description_gu[:140] if description_gu else ""
        item.short_desc_hi = description_hi[:140] if description_hi else ""
        item.description = description or short_desc
        item.description_gu = description_gu
        item.description_hi = description_hi
        item.is_veg = request.form.get("dietary", "veg") == "veg"
        if "meta_submitted" in request.form or "is_bestseller" in request.form:
            item.is_bestseller = validate_bool(request.form.get("is_bestseller"))
        item.is_available = validate_bool(request.form.get("is_available"))

        uploaded = save_validated_image(
            request.files.get("image"),
            current_app.config["UPLOAD_FOLDER"],
            current_app.config["ALLOWED_IMAGE_EXTENSIONS"],
            max_bytes=current_app.config.get("MAX_CONTENT_LENGTH", 5 * 1024 * 1024),
        )
        if uploaded:
            item.image_path = uploaded

        db.session.commit()
        flash(t("errors.dish_updated", name=item.name), "success")
    except ValidationError as exc:
        flash(str(exc), "danger")
    return redirect(url_for("admin.food_management"))


@admin_bp.route("/food/<int:item_id>/toggle", methods=["POST"])
@admin_required
def toggle_food_availability(item_id: int):
    restaurant = get_staff_restaurant()
    item = FoodItem.query.filter_by(id=item_id, restaurant_id=restaurant.id).first_or_404()
    item.is_available = not item.is_available
    db.session.commit()
    state = t("admin.available") if item.is_available else t("common.sold_out")
    flash(t("errors.dish_marked_state", name=item.name, state=state), "info")
    return redirect(url_for("admin.food_management"))


@admin_bp.route("/food/<int:item_id>/delete", methods=["POST"])
@admin_required
def delete_food_item(item_id: int):
    restaurant = get_staff_restaurant()
    item = FoodItem.query.filter_by(id=item_id, restaurant_id=restaurant.id).first_or_404()
    has_orders = OrderItem.query.filter_by(food_item_id=item.id).first() is not None
    if has_orders:
        item.is_available = False
        db.session.commit()
        flash(t("errors.dish_archived", name=item.name), "warning")
    else:
        db.session.delete(item)
        db.session.commit()
        flash(t("errors.dish_deleted", name=item.name), "success")
    return redirect(url_for("admin.food_management"))


# ---------- Tables & QR Code Management ----------
@admin_bp.route("/tables-qr")
@admin_required
def table_qr_management():
    restaurant = get_staff_restaurant()
    tables = []
    qr_urls = {}
    base_url = get_public_base_url(
        configured_base_url=current_app.config.get("BASE_URL"),
        port=current_app.config.get("FLASK_PORT", 5000),
        request_host_url=request.host_url,
    )
    if restaurant:
        tables = (
            RestaurantTable.query.filter_by(restaurant_id=restaurant.id, is_active=True)
            .order_by(RestaurantTable.table_number.asc())
            .all()
        )
        qr_urls = {
            tbl.id: build_table_qr_url(
                tbl.qr_token,
                configured_base_url=current_app.config.get("BASE_URL"),
                port=current_app.config.get("FLASK_PORT", 5000),
                request_host_url=request.host_url,
            )
            for tbl in tables
        }
    return render_template(
        "admin/table_qr_management.html",
        restaurant=get_restaurant_display_dict(restaurant),
        tables=tables,
        qr_urls=qr_urls,
        qr_base_url=base_url,
        active_page="table_qr_management",
    )


@admin_bp.route("/tables/create", methods=["POST"])
@admin_required
def create_table():
    restaurant = get_staff_restaurant()
    try:
        table_number = clean_text(request.form.get("table_number"), "Table number", min_len=1, max_len=24).upper()
        capacity = validate_positive_int(request.form.get("capacity", 4), "Seating capacity", min_val=1, max_val=24)
        zone = clean_text(request.form.get("zone", "Main Dining"), "Zone", min_len=2, max_len=64)

        exists = RestaurantTable.query.filter_by(
            restaurant_id=restaurant.id, table_number=table_number
        ).first()
        if exists and exists.is_active:
            raise ValidationError(f"Table '{table_number}' already exists.")

        token = secrets.token_urlsafe(8)
        scan_url = build_table_qr_url(
            token,
            configured_base_url=current_app.config.get("BASE_URL"),
            port=current_app.config.get("FLASK_PORT", 5000),
            request_host_url=request.host_url,
        )
        qr_rel_path = generate_table_qr(scan_url, token, current_app.config["QR_FOLDER"])

        if exists and not exists.is_active:
            exists.is_active = True
            exists.capacity = capacity
            exists.zone = zone
            exists.qr_token = token
            exists.qr_image_path = qr_rel_path
            exists.status = "Available"
            tbl = exists
        else:
            tbl = RestaurantTable(
                restaurant_id=restaurant.id,
                table_number=table_number,
                capacity=capacity,
                zone=zone,
                qr_token=token,
                qr_image_path=qr_rel_path,
                status="Available",
            )
            db.session.add(tbl)
        db.session.commit()
        flash(t("errors.table_created", number=tbl.table_number), "success")
    except (ValidationError, ValueError, RuntimeError) as exc:
        flash(str(exc), "danger")
    return redirect(url_for("admin.table_qr_management"))


@admin_bp.route("/tables/<int:table_id>/regenerate-qr", methods=["POST"])
@admin_required
def regenerate_table_qr(table_id: int):
    restaurant = get_staff_restaurant()
    tbl = RestaurantTable.query.filter_by(id=table_id, restaurant_id=restaurant.id, is_active=True).first_or_404()
    old_qr_path = tbl.qr_image_path
    new_token = secrets.token_urlsafe(8)
    scan_url = build_table_qr_url(
        new_token,
        configured_base_url=current_app.config.get("BASE_URL"),
        port=current_app.config.get("FLASK_PORT", 5000),
        request_host_url=request.host_url,
    )
    tbl.qr_token = new_token
    tbl.qr_image_path = generate_table_qr(scan_url, new_token, current_app.config["QR_FOLDER"])
    if old_qr_path and old_qr_path != tbl.qr_image_path:
        remove_qr_image(old_qr_path, current_app.config["QR_FOLDER"])
    db.session.commit()
    flash(t("errors.qr_regenerated", number=tbl.table_number), "success")
    return redirect(url_for("admin.table_qr_management"))


@admin_bp.route("/tables/regenerate-all-qr", methods=["POST"])
@admin_required
def regenerate_all_table_qrs():
    restaurant = get_staff_restaurant()
    if not restaurant:
        flash(t("errors.no_active_table"), "danger")
        return redirect(url_for("admin.table_qr_management"))

    tables = RestaurantTable.query.filter_by(restaurant_id=restaurant.id, is_active=True).all()
    for tbl in tables:
        scan_url = build_table_qr_url(
            tbl.qr_token,
            configured_base_url=current_app.config.get("BASE_URL"),
            port=current_app.config.get("FLASK_PORT", 5000),
            request_host_url=request.host_url,
        )
        tbl.qr_image_path = generate_table_qr(scan_url, tbl.qr_token, current_app.config["QR_FOLDER"])
    db.session.commit()
    flash(f"Regenerated {len(tables)} QR code(s) for active tables.", "success")
    return redirect(url_for("admin.table_qr_management"))


@admin_bp.route("/tables/<int:table_id>/status", methods=["POST"])
@admin_required
def update_table_status(table_id: int):
    restaurant = get_staff_restaurant()
    tbl = RestaurantTable.query.filter_by(id=table_id, restaurant_id=restaurant.id).first_or_404()
    new_status = request.form.get("status", "Available")
    if new_status not in ALLOWED_TABLE_STATUSES:
        flash("Invalid table status.", "danger")
    else:
        tbl.status = new_status
        db.session.commit()
        flash(f"Table {tbl.table_number} status updated to {new_status}.", "info")
    return redirect(url_for("admin.table_qr_management"))


@admin_bp.route("/tables/<int:table_id>/delete", methods=["POST"])
@admin_required
def delete_table(table_id: int):
    restaurant = get_staff_restaurant()
    tbl = RestaurantTable.query.filter_by(id=table_id, restaurant_id=restaurant.id).first_or_404()
    old_qr_path = tbl.qr_image_path
    if tbl.orders:
        tbl.is_active = False
        db.session.commit()
        remove_qr_image(old_qr_path, current_app.config["QR_FOLDER"])
        flash(f"Table {tbl.table_number} has historical orders and was deactivated.", "warning")
    else:
        db.session.delete(tbl)
        db.session.commit()
        remove_qr_image(old_qr_path, current_app.config["QR_FOLDER"])
        flash(f"Table {tbl.table_number} deleted.", "success")
    return redirect(url_for("admin.table_qr_management"))


# ---------- Sales Reports & CSV Export ----------
@admin_bp.route("/reports")
@admin_required
def sales_reports():
    restaurant = get_staff_restaurant()
    display_rest = get_restaurant_display_dict(restaurant)
    report = (
        _compute_sales_report(restaurant.id, currency=display_rest["currency"])
        if restaurant
        else {
            "kpis": {
                "gross_revenue": format_currency_locale(0, display_rest["currency"]),
                "total_orders": 0,
                "avg_order_value": format_currency_locale(0, display_rest["currency"]),
                "paid_orders": 0,
            },
            "daily_revenue": [],
            "top_items": [],
            "category_split": [],
        }
    )
    return render_template(
        "admin/sales_reports.html",
        restaurant=display_rest,
        report=report,
        active_page="sales_reports",
    )


@admin_bp.route("/reports/export.csv")
@admin_required
def export_sales_csv():
    restaurant = get_staff_restaurant()
    orders = (
        Order.query.filter_by(restaurant_id=restaurant.id)
        .order_by(Order.created_at.desc())
        .all()
        if restaurant
        else []
    )
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(["Order Code", "Table", "Guest", "Status", "Payment Status", "Subtotal", "Tax", "Service", "Total", "Created At"])
    for o in orders:
        writer.writerow([
            o.order_code,
            o.table.table_number,
            o.customer_name,
            o.status,
            o.payment.status if o.payment else "Unpaid",
            f"{o.subtotal:.2f}",
            f"{o.tax_amount:.2f}",
            f"{o.service_charge:.2f}",
            f"{o.total_amount:.2f}",
            o.created_at.isoformat(),
        ])
    return Response(
        buf.getvalue(),
        mimetype="text/csv",
        headers={"Content-Disposition": "attachment; filename=sales_orders_report.csv"},
    )

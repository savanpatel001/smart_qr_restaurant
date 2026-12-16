"""Database initializer & safe seed script for Smart QR Restaurant System.

Reads initial admin/kitchen passwords from environment variables so no production
credentials are hardcoded in source code.
"""

import json
import os
import secrets
from decimal import Decimal
from app import create_app
from app.extensions import db
from app.models import (
    Admin,
    AuditLog,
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
    RestaurantPaymentSetting,
    RestaurantTable,
    Review,
    WaiterCall,
)
from app.sample_data import CATEGORIES, MENU_ITEMS, RESTAURANT_INFO, TABLES
from app.utils.billing import calculate_order_totals
from app.utils.qr_helper import build_table_qr_url, generate_table_qr
from app.utils.validators import slugify


def seed_database(app=None):
    app = app or create_app()
    with app.app_context():
        db.create_all()

        restaurant = Restaurant.query.first()
        if restaurant is None:
            restaurant = Restaurant(
                name=RESTAURANT_INFO["restaurant_name"],
                tagline=RESTAURANT_INFO["tagline"],
                address=RESTAURANT_INFO["address"],
                phone=RESTAURANT_INFO["phone"],
                currency_symbol=app.config.get("DEFAULT_CURRENCY_SYMBOL", RESTAURANT_INFO["currency"]),
                upi_vpa=app.config.get("DEFAULT_UPI_VPA", "saffronember@upi"),
                upi_merchant_name=app.config.get("DEFAULT_UPI_MERCHANT_NAME", RESTAURANT_INFO["restaurant_name"]),
                upi_enabled=True,
                tax_rate=Decimal("0.0500"),
                service_charge_rate=Decimal("0.0500"),
            )
            db.session.add(restaurant)
            db.session.flush()

        if not RestaurantPaymentSetting.query.filter_by(restaurant_id=restaurant.id).first():
            db.session.add(
                RestaurantPaymentSetting(
                    restaurant_id=restaurant.id,
                    upi_enabled=bool(restaurant.upi_enabled),
                    upi_vpa=restaurant.upi_vpa or "saffronember@upi",
                    account_display_name=restaurant.upi_merchant_name or restaurant.name,
                    gateway_provider="direct_upi",
                    gateway_mode="test",
                )
            )
            db.session.flush()

        # Staff users (passwords sourced from environment variables or generated securely)
        manager_user = os.environ.get("SEED_MANAGER_USERNAME", "manager")
        manager_email = os.environ.get("SEED_MANAGER_EMAIL", "manager@saffronember.local")
        manager_pwd = os.environ.get("SEED_MANAGER_PASSWORD") or secrets.token_urlsafe(12)
        if not Admin.query.filter_by(username=manager_user).first():
            mgr = Admin(
                restaurant_id=restaurant.id,
                username=manager_user,
                email=manager_email,
                full_name="General Manager",
                role="manager",
                permissions_json=json.dumps(list(Admin.ALL_PERMISSIONS)),
            )
            mgr.set_password(manager_pwd)
            db.session.add(mgr)
            if not os.environ.get("SEED_MANAGER_PASSWORD"):
                print(f"[seed] Generated manager password for '{manager_user}': {manager_pwd}")

        kitchen_user = os.environ.get("SEED_KITCHEN_USERNAME", "kitchen")
        kitchen_email = os.environ.get("SEED_KITCHEN_EMAIL", "kitchen@saffronember.local")
        kitchen_pwd = os.environ.get("SEED_KITCHEN_PASSWORD") or secrets.token_urlsafe(12)
        if not Admin.query.filter_by(username=kitchen_user).first():
            kit = Admin(
                restaurant_id=restaurant.id,
                username=kitchen_user,
                email=kitchen_email,
                full_name="Head Chef (KDS)",
                role="kitchen",
                permissions_json=json.dumps(["kitchen_ops"]),
            )
            kit.set_password(kitchen_pwd)
            db.session.add(kit)
            if not os.environ.get("SEED_KITCHEN_PASSWORD"):
                print(f"[seed] Generated kitchen password for '{kitchen_user}': {kitchen_pwd}")

        waiter_user = os.environ.get("SEED_WAITER_USERNAME", "waiter")
        waiter_email = os.environ.get("SEED_WAITER_EMAIL", "waiter@saffronember.local")
        waiter_pwd = os.environ.get("SEED_WAITER_PASSWORD") or secrets.token_urlsafe(12)
        if not Admin.query.filter_by(username=waiter_user).first():
            wtr = Admin(
                restaurant_id=restaurant.id,
                username=waiter_user,
                email=waiter_email,
                full_name="Dining Floor Waiter",
                role="waiter",
                permissions_json=json.dumps(["waiter_ops", "table_status"]),
            )
            wtr.set_password(waiter_pwd)
            db.session.add(wtr)
            if not os.environ.get("SEED_WAITER_PASSWORD"):
                print(f"[seed] Generated waiter password for '{waiter_user}': {waiter_pwd}")

        # Categories
        cat_map = {}
        for idx, c in enumerate(CATEGORIES):
            cat = FoodCategory.query.filter_by(restaurant_id=restaurant.id, name=c["name"]).first()
            if cat is None:
                cat = FoodCategory(
                    restaurant_id=restaurant.id,
                    name=c["name"],
                    name_gu=c.get("name_gu", ""),
                    name_hi=c.get("name_hi", ""),
                    slug=slugify(c["name"]),
                    icon=c["icon"],
                    display_order=idx,
                )
                db.session.add(cat)
                db.session.flush()
            cat_map[c["id"]] = cat

        # Menu Items
        food_list = []
        for item_data in MENU_ITEMS:
            existing = FoodItem.query.filter_by(restaurant_id=restaurant.id, name=item_data["name"]).first()
            if existing is None:
                existing = FoodItem(
                    restaurant_id=restaurant.id,
                    category_id=cat_map[item_data["category_id"]].id,
                    name=item_data["name"],
                    name_gu=item_data.get("name_gu", ""),
                    name_hi=item_data.get("name_hi", ""),
                    short_desc=item_data["short_desc"],
                    short_desc_gu=item_data.get("short_desc_gu", ""),
                    short_desc_hi=item_data.get("short_desc_hi", ""),
                    description=item_data["description"],
                    description_gu=item_data.get("description_gu", ""),
                    description_hi=item_data.get("description_hi", ""),
                    price=Decimal(str(item_data["price"])),
                    prep_time=item_data["prep_time"],
                    calories=item_data["calories"],
                    spice_level=item_data["spice_level"],
                    allergens_json=json.dumps(item_data["allergens"]),
                    addons_json=json.dumps(item_data["addons"]),
                    image_path=item_data["image"],
                    is_veg=item_data["is_veg"],
                    is_bestseller=item_data["is_bestseller"],
                    is_available=item_data["is_available"],
                )
                db.session.add(existing)
                db.session.flush()
            food_list.append(existing)

        # Tables & real QR PNG generation (non-loopback LAN IP or configured BASE_URL)
        table_map = {}
        qr_folder = app.config["QR_FOLDER"]
        base_url_cfg = app.config.get("BASE_URL")
        flask_port = app.config.get("FLASK_PORT", 5000)
        for t in TABLES:
            tbl = RestaurantTable.query.filter_by(
                restaurant_id=restaurant.id, table_number=t["table_number"]
            ).first()
            token = tbl.qr_token if tbl is not None else t["qr_token"]
            scan_url = build_table_qr_url(token, configured_base_url=base_url_cfg, port=flask_port)
            qr_path = generate_table_qr(scan_url, token, qr_folder)
            if tbl is None:
                tbl = RestaurantTable(
                    restaurant_id=restaurant.id,
                    table_number=t["table_number"],
                    zone=t["zone"],
                    capacity=t["capacity"],
                    qr_token=token,
                    qr_image_path=qr_path,
                    status=t["status"],
                )
                db.session.add(tbl)
                db.session.flush()
            else:
                tbl.qr_image_path = qr_path
            table_map[t["table_number"]] = tbl

        # Sample Orders / Customers / Payments / Reviews if none exist yet
        if Order.query.count() == 0 and food_list and table_map:
            demo_specs = [
                ("ORD-2042", "T-02", "Elena Rostova", "Pending", "Pending Counter", [food_list[0], food_list[4]]),
                ("ORD-2041", "T-01", "Marcus Vance", "Preparing", "Pending Counter", [food_list[2], food_list[6]]),
                ("ORD-2040", "T-04", "Priya Nair", "Ready", "Paid", [food_list[1], food_list[3]]),
                ("ORD-2039", "T-05", "David Chen", "Completed", "Paid", [food_list[5], food_list[0]]),
            ]
            for code, t_num, guest_name, st, pay_st, items in demo_specs:
                cust = Customer(name=guest_name)
                db.session.add(cust)
                db.session.flush()
                line_totals = [Decimal(str(i.price)) for i in items]
                totals = calculate_order_totals(line_totals, restaurant.tax_rate, restaurant.service_charge_rate)
                ord_obj = Order(
                    order_code=code,
                    restaurant_id=restaurant.id,
                    table_id=table_map[t_num].id,
                    customer_id=cust.id,
                    customer_name=guest_name,
                    status=st,
                    subtotal=totals["subtotal"],
                    tax_amount=totals["tax_amount"],
                    service_charge=totals["service_charge"],
                    total_amount=totals["total_amount"],
                )
                db.session.add(ord_obj)
                db.session.flush()
                for f in items:
                    db.session.add(
                        OrderItem(
                            order_id=ord_obj.id,
                            food_item_id=f.id,
                            item_name_snapshot=f.name,
                            unit_price_snapshot=f.price,
                            quantity=1,
                            line_total=f.price,
                        )
                    )
                db.session.add(
                    Payment(
                        order_id=ord_obj.id,
                        payment_method="counter_cash",
                        amount=totals["total_amount"],
                        status=pay_st,
                        transaction_ref=f"POS-{code}" if pay_st == "Paid" else "",
                    )
                )
                if st == "Completed":
                    db.session.add(
                        Review(
                            order_id=ord_obj.id,
                            restaurant_id=restaurant.id,
                            table_id=table_map[t_num].id,
                            customer_id=cust.id,
                            customer_name=guest_name,
                            rating=5,
                            comment="Wood-fired crust and quick table QR ordering!",
                        )
                    )

            db.session.add(
                WaiterCall(
                    restaurant_id=restaurant.id,
                    table_id=table_map["T-04"].id,
                    reason="Water refill & extra cutlery",
                    status="Open",
                )
            )
            db.session.add(
                ManagerNotification(
                    restaurant_id=restaurant.id,
                    event_type="waiter_call",
                    table_id=table_map["T-04"].id,
                    priority="normal",
                    title="Waiter assistance requested at Table T-04",
                    message="Water refill & extra cutlery",
                    resolution_status="Open",
                )
            )

        # Inventory records (create initial stock tracking rows if missing)
        if not InventoryItem.query.filter_by(restaurant_id=restaurant.id).first():
            for idx, item in enumerate(food_list):
                stock = Decimal("6.00") if idx == 2 else Decimal("34.00")
                inv = InventoryItem(
                    restaurant_id=restaurant.id,
                    food_item_id=item.id,
                    sku=f"SKU-{item.id:03d}",
                    item_name=f"{item.name} Portions",
                    unit="portions",
                    current_stock=stock,
                    reorder_level=Decimal("10.00"),
                )
                db.session.add(inv)
                if stock <= Decimal("10.00"):
                    db.session.add(
                        ManagerNotification(
                            restaurant_id=restaurant.id,
                            event_type="low_inventory",
                            priority="high",
                            title=f"Low inventory: {item.name} Portions",
                            message=f"Stock at {stock} portions (reorder threshold: 10.00)",
                            resolution_status="Open",
                        )
                    )

        if not CustomerRequest.query.filter_by(restaurant_id=restaurant.id).first():
            t04 = RestaurantTable.query.filter_by(restaurant_id=restaurant.id, table_number="T-04").first()
            db.session.add(
                CustomerRequest(
                    restaurant_id=restaurant.id,
                    table_id=t04.id if t04 else None,
                    customer_name="Priya Nair",
                    request_type="feedback",
                    subject="Extra spicy chili oil on the side",
                    message="Loved the truffle pasta; could we get chili flakes on the side?",
                    priority="Normal",
                    status="New",
                )
            )

        if not AuditLog.query.filter_by(restaurant_id=restaurant.id).first():
            db.session.add(
                AuditLog(
                    restaurant_id=restaurant.id,
                    actor_username="system",
                    actor_role="system",
                    action="SYSTEM_INITIALIZED",
                    target_type="restaurant",
                    target_id=str(restaurant.id),
                    details_json=json.dumps({"event": "seed_database"}),
                )
            )

        db.session.commit()
        print("[seed] Database initialized and seeded successfully.")


if __name__ == "__main__":
    seed_database()

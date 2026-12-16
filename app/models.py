import json
import secrets
from datetime import datetime, timezone
from decimal import Decimal
from werkzeug.security import check_password_hash, generate_password_hash
from app.extensions import db

try:
    from argon2 import PasswordHasher as _Argon2Hasher
    from argon2.exceptions import InvalidHashError as _Argon2InvalidHash, VerifyMismatchError as _Argon2VerifyMismatch

    _ARGON2 = _Argon2Hasher()
except ImportError:  # pragma: no cover
    _ARGON2 = None
    _Argon2InvalidHash = ValueError
    _Argon2VerifyMismatch = ValueError


def utcnow():
    return datetime.now(timezone.utc).replace(tzinfo=None)


class Restaurant(db.Model):
    __tablename__ = "restaurants"

    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(120), nullable=False)
    tagline = db.Column(db.String(180), nullable=False, default="")
    address = db.Column(db.String(255), nullable=False, default="")
    phone = db.Column(db.String(40), nullable=False, default="")
    currency_symbol = db.Column(db.String(8), nullable=False, default="$")
    upi_vpa = db.Column(db.String(120), nullable=False, default="")
    upi_merchant_name = db.Column(db.String(120), nullable=False, default="")
    upi_enabled = db.Column(db.Boolean, nullable=False, default=True)
    tax_rate = db.Column(db.Numeric(5, 4), nullable=False, default=Decimal("0.0500"))
    service_charge_rate = db.Column(db.Numeric(5, 4), nullable=False, default=Decimal("0.0500"))
    prep_sla_minutes = db.Column(db.Integer, nullable=False, default=20)
    timezone = db.Column(db.String(64), nullable=False, default="Asia/Kolkata")
    sound_alerts_enabled = db.Column(db.Boolean, nullable=False, default=True)
    auto_accept_orders = db.Column(db.Boolean, nullable=False, default=False)
    is_active = db.Column(db.Boolean, nullable=False, default=True)
    created_at = db.Column(db.DateTime, nullable=False, default=utcnow)

    admins = db.relationship("Admin", back_populates="restaurant", cascade="all, delete-orphan")
    tables = db.relationship("RestaurantTable", back_populates="restaurant", cascade="all, delete-orphan")
    categories = db.relationship("FoodCategory", back_populates="restaurant", cascade="all, delete-orphan")
    food_items = db.relationship("FoodItem", back_populates="restaurant", cascade="all, delete-orphan")
    payment_settings = db.relationship(
        "RestaurantPaymentSetting",
        back_populates="restaurant",
        uselist=False,
        cascade="all, delete-orphan",
    )


class Admin(db.Model):
    __tablename__ = "admins"

    id = db.Column(db.Integer, primary_key=True)
    restaurant_id = db.Column(db.Integer, db.ForeignKey("restaurants.id", ondelete="CASCADE"), nullable=False)
    username = db.Column(db.String(64), unique=True, nullable=False)
    email = db.Column(db.String(120), unique=True, nullable=False)
    full_name = db.Column(db.String(120), nullable=False)
    password_hash = db.Column(db.String(255), nullable=False)
    role = db.Column(db.String(20), nullable=False, default="manager")  # 'manager' | 'admin' | 'kitchen' | 'waiter'
    permissions_json = db.Column(db.Text, nullable=False, default="[]")
    preferred_lang = db.Column(db.String(8), nullable=False, default="en")
    must_change_password = db.Column(db.Boolean, nullable=False, default=False)
    session_version = db.Column(db.Integer, nullable=False, default=1)
    sound_alerts_enabled = db.Column(db.Boolean, nullable=False, default=True)
    last_login_at = db.Column(db.DateTime, nullable=True)
    password_changed_at = db.Column(db.DateTime, nullable=True)
    is_active = db.Column(db.Boolean, nullable=False, default=True)
    created_at = db.Column(db.DateTime, nullable=False, default=utcnow)

    restaurant = db.relationship("Restaurant", back_populates="admins")

    MANAGER_ROLES = {"manager", "admin"}
    ALL_PERMISSIONS = (
        "view_dashboard",
        "manage_notifications",
        "manage_requests",
        "view_customers",
        "manage_orders",
        "manage_payments",
        "manage_staff",
        "manage_access",
        "manage_menu",
        "manage_inventory",
        "manage_tables",
        "manage_settings",
        "view_reports",
        "view_health",
        "view_audit",
    )

    @property
    def is_manager(self) -> bool:
        return (self.role or "").lower() in self.MANAGER_ROLES

    @property
    def permissions(self) -> list[str]:
        if self.is_manager:
            raw = self._parsed_permissions()
            return raw if raw else list(self.ALL_PERMISSIONS)
        return self._parsed_permissions()

    def _parsed_permissions(self) -> list[str]:
        try:
            data = json.loads(self.permissions_json or "[]")
            return [str(p) for p in data] if isinstance(data, list) else []
        except (ValueError, TypeError):
            return []

    def has_permission(self, perm: str) -> bool:
        if not self.is_active:
            return False
        if self.is_manager:
            perms = self._parsed_permissions()
            return True if not perms else (perm in perms or "*" in perms)
        return perm in self._parsed_permissions()

    def set_password(self, raw_password: str) -> None:
        if _ARGON2 is not None:
            self.password_hash = _ARGON2.hash(raw_password)
        else:
            self.password_hash = generate_password_hash(raw_password, method="pbkdf2:sha256")
        self.password_changed_at = utcnow()

    def check_password(self, raw_password: str) -> bool:
        stored = self.password_hash or ""
        if stored.startswith("$argon2") and _ARGON2 is not None:
            try:
                ok = _ARGON2.verify(stored, raw_password)
                if ok and _ARGON2.check_needs_rehash(stored):
                    self.password_hash = _ARGON2.hash(raw_password)
                return bool(ok)
            except (_Argon2VerifyMismatch, _Argon2InvalidHash, ValueError):
                return False
        ok = check_password_hash(stored, raw_password)
        if ok and _ARGON2 is not None and not stored.startswith("$argon2"):
            self.password_hash = _ARGON2.hash(raw_password)
        return ok


class RestaurantTable(db.Model):
    __tablename__ = "tables"
    __table_args__ = (
        db.UniqueConstraint("restaurant_id", "table_number", name="uq_restaurant_table_number"),
    )

    id = db.Column(db.Integer, primary_key=True)
    restaurant_id = db.Column(db.Integer, db.ForeignKey("restaurants.id", ondelete="CASCADE"), nullable=False)
    table_number = db.Column(db.String(24), nullable=False)
    zone = db.Column(db.String(64), nullable=False, default="Main Dining")
    capacity = db.Column(db.Integer, nullable=False, default=4)
    qr_token = db.Column(db.String(64), unique=True, nullable=False)
    qr_image_path = db.Column(db.String(255), nullable=False, default="")
    status = db.Column(db.String(24), nullable=False, default="Available")  # Available | Occupied | Reserved
    is_active = db.Column(db.Boolean, nullable=False, default=True)
    created_at = db.Column(db.DateTime, nullable=False, default=utcnow)

    restaurant = db.relationship("Restaurant", back_populates="tables")
    orders = db.relationship("Order", back_populates="table")


class FoodCategory(db.Model):
    __tablename__ = "food_categories"
    __table_args__ = (
        db.UniqueConstraint("restaurant_id", "name", name="uq_restaurant_category_name"),
    )

    id = db.Column(db.Integer, primary_key=True)
    restaurant_id = db.Column(db.Integer, db.ForeignKey("restaurants.id", ondelete="CASCADE"), nullable=False)
    name = db.Column(db.String(80), nullable=False)
    name_gu = db.Column(db.String(80), nullable=False, default="")
    name_hi = db.Column(db.String(80), nullable=False, default="")
    slug = db.Column(db.String(90), nullable=False)
    icon = db.Column(db.String(64), nullable=False, default="bi-tag")
    description = db.Column(db.String(255), nullable=False, default="")
    display_order = db.Column(db.Integer, nullable=False, default=0)
    is_active = db.Column(db.Boolean, nullable=False, default=True)
    created_at = db.Column(db.DateTime, nullable=False, default=utcnow)

    restaurant = db.relationship("Restaurant", back_populates="categories")
    items = db.relationship("FoodItem", back_populates="category")

    def localized_name(self, lang: str = "en") -> str:
        if lang == "gu" and self.name_gu:
            return self.name_gu
        if lang == "hi" and self.name_hi:
            return self.name_hi
        return self.name


class FoodItem(db.Model):
    __tablename__ = "food_items"

    id = db.Column(db.Integer, primary_key=True)
    restaurant_id = db.Column(db.Integer, db.ForeignKey("restaurants.id", ondelete="CASCADE"), nullable=False)
    category_id = db.Column(db.Integer, db.ForeignKey("food_categories.id", ondelete="RESTRICT"), nullable=False)
    name = db.Column(db.String(140), nullable=False)
    name_gu = db.Column(db.String(140), nullable=False, default="")
    name_hi = db.Column(db.String(140), nullable=False, default="")
    short_desc = db.Column(db.String(255), nullable=False, default="")
    short_desc_gu = db.Column(db.String(255), nullable=False, default="")
    short_desc_hi = db.Column(db.String(255), nullable=False, default="")
    description = db.Column(db.Text, nullable=False, default="")
    description_gu = db.Column(db.Text, nullable=False, default="")
    description_hi = db.Column(db.Text, nullable=False, default="")
    price = db.Column(db.Numeric(10, 2), nullable=False)
    prep_time = db.Column(db.String(40), nullable=False, default="12-15 min")
    calories = db.Column(db.String(40), nullable=False, default="")
    spice_level = db.Column(db.String(24), nullable=False, default="Mild")
    allergens_json = db.Column(db.Text, nullable=False, default="[]")
    addons_json = db.Column(db.Text, nullable=False, default="[]")
    image_path = db.Column(db.String(255), nullable=False, default="images/dish-pizza.jpg")
    is_veg = db.Column(db.Boolean, nullable=False, default=True)
    is_bestseller = db.Column(db.Boolean, nullable=False, default=False)
    is_available = db.Column(db.Boolean, nullable=False, default=True)
    created_at = db.Column(db.DateTime, nullable=False, default=utcnow)
    updated_at = db.Column(db.DateTime, nullable=False, default=utcnow, onupdate=utcnow)

    restaurant = db.relationship("Restaurant", back_populates="food_items")
    category = db.relationship("FoodCategory", back_populates="items")

    @property
    def allergens(self):
        try:
            return json.loads(self.allergens_json or "[]")
        except (ValueError, TypeError):
            return []

    @property
    def addons(self):
        try:
            return json.loads(self.addons_json or "[]")
        except (ValueError, TypeError):
            return []

    @property
    def price_float(self) -> float:
        return float(self.price)

    def localized_name(self, lang: str = "en") -> str:
        if lang == "gu" and self.name_gu:
            return self.name_gu
        if lang == "hi" and self.name_hi:
            return self.name_hi
        return self.name

    def localized_short_desc(self, lang: str = "en") -> str:
        if lang == "gu" and self.short_desc_gu:
            return self.short_desc_gu
        if lang == "hi" and self.short_desc_hi:
            return self.short_desc_hi
        return self.short_desc

    def localized_description(self, lang: str = "en") -> str:
        if lang == "gu" and self.description_gu:
            return self.description_gu
        if lang == "hi" and self.description_hi:
            return self.description_hi
        return self.description

    def localized_addons(self, lang: str = "en") -> list[dict]:
        """Return addons list with localized display name based on active language."""
        result = []
        for addon in self.addons:
            if not isinstance(addon, dict):
                continue
            label = addon.get("name", "")
            if lang == "gu" and addon.get("name_gu"):
                label = addon["name_gu"]
            elif lang == "hi" and addon.get("name_hi"):
                label = addon["name_hi"]
            result.append(
                {
                    "id": addon.get("id", ""),
                    "name": addon.get("name", ""),
                    "name_gu": addon.get("name_gu", ""),
                    "name_hi": addon.get("name_hi", ""),
                    "localized_name": label,
                    "price": addon.get("price", 0),
                }
            )
        return result


class Customer(db.Model):
    __tablename__ = "customers"

    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(120), nullable=False)
    phone = db.Column(db.String(32), nullable=False, default="")
    email = db.Column(db.String(120), nullable=False, default="")
    created_at = db.Column(db.DateTime, nullable=False, default=utcnow)

    orders = db.relationship("Order", back_populates="customer")


class Order(db.Model):
    __tablename__ = "orders"
    __table_args__ = (
        db.Index("idx_orders_status_created", "status", "created_at"),
        db.Index("idx_orders_rest_created", "restaurant_id", "created_at"),
        db.Index("idx_orders_rest_status_created", "restaurant_id", "status", "created_at"),
        db.Index("idx_orders_rest_customer", "restaurant_id", "customer_name"),
    )

    id = db.Column(db.Integer, primary_key=True)
    order_code = db.Column(db.String(32), unique=True, nullable=False)
    tracking_token = db.Column(
        db.String(64),
        unique=True,
        nullable=False,
        default=lambda: secrets.token_urlsafe(24),
    )
    idempotency_key = db.Column(db.String(64), unique=True, nullable=True)
    restaurant_id = db.Column(db.Integer, db.ForeignKey("restaurants.id", ondelete="CASCADE"), nullable=False)
    table_id = db.Column(db.Integer, db.ForeignKey("tables.id", ondelete="RESTRICT"), nullable=False)
    customer_id = db.Column(db.Integer, db.ForeignKey("customers.id", ondelete="SET NULL"), nullable=True)
    customer_name = db.Column(db.String(120), nullable=False)
    notes = db.Column(db.String(500), nullable=False, default="")
    status = db.Column(db.String(24), nullable=False, default="Pending")
    subtotal = db.Column(db.Numeric(10, 2), nullable=False)
    tax_amount = db.Column(db.Numeric(10, 2), nullable=False)
    service_charge = db.Column(db.Numeric(10, 2), nullable=False)
    total_amount = db.Column(db.Numeric(10, 2), nullable=False)
    created_at = db.Column(db.DateTime, nullable=False, default=utcnow)
    accepted_at = db.Column(db.DateTime, nullable=True)
    preparing_at = db.Column(db.DateTime, nullable=True)
    ready_at = db.Column(db.DateTime, nullable=True)
    served_at = db.Column(db.DateTime, nullable=True)
    completed_at = db.Column(db.DateTime, nullable=True)
    cancelled_at = db.Column(db.DateTime, nullable=True)
    updated_at = db.Column(db.DateTime, nullable=False, default=utcnow, onupdate=utcnow)

    table = db.relationship("RestaurantTable", back_populates="orders")
    customer = db.relationship("Customer", back_populates="orders")
    items = db.relationship("OrderItem", back_populates="order", cascade="all, delete-orphan")
    payment = db.relationship("Payment", back_populates="order", uselist=False, cascade="all, delete-orphan")
    review = db.relationship("Review", back_populates="order", uselist=False, cascade="all, delete-orphan")

    def record_status_timestamp(self, next_status: str, ts: datetime | None = None) -> None:
        stamp = ts or utcnow()
        if next_status == "Preparing":
            if self.accepted_at is None:
                self.accepted_at = stamp
            if self.preparing_at is None:
                self.preparing_at = stamp
        elif next_status == "Ready":
            if self.ready_at is None:
                self.ready_at = stamp
        elif next_status == "Completed":
            if self.served_at is None:
                self.served_at = stamp
            if self.completed_at is None:
                self.completed_at = stamp
        elif next_status == "Cancelled":
            if self.cancelled_at is None:
                self.cancelled_at = stamp

    @property
    def prep_duration_display(self) -> str:
        from app.utils.timezone import format_duration_human

        start = self.preparing_at or self.accepted_at
        return format_duration_human(start, self.ready_at)

    @property
    def total_duration_display(self) -> str:
        from app.utils.timezone import format_duration_human

        end = self.completed_at or self.cancelled_at or self.served_at
        return format_duration_human(self.created_at, end)


class OrderItem(db.Model):
    __tablename__ = "order_items"

    id = db.Column(db.Integer, primary_key=True)
    order_id = db.Column(db.Integer, db.ForeignKey("orders.id", ondelete="CASCADE"), nullable=False)
    food_item_id = db.Column(db.Integer, db.ForeignKey("food_items.id", ondelete="RESTRICT"), nullable=False)
    item_name_snapshot = db.Column(db.String(140), nullable=False)
    unit_price_snapshot = db.Column(db.Numeric(10, 2), nullable=False)
    quantity = db.Column(db.Integer, nullable=False)
    addons_text = db.Column(db.String(500), nullable=False, default="")
    addons_total = db.Column(db.Numeric(10, 2), nullable=False, default=Decimal("0.00"))
    special_note = db.Column(db.String(255), nullable=False, default="")
    line_total = db.Column(db.Numeric(10, 2), nullable=False)

    order = db.relationship("Order", back_populates="items")
    food_item = db.relationship("FoodItem")

    @property
    def item_name(self) -> str:
        return self.item_name_snapshot

    @property
    def unit_price(self):
        return self.unit_price_snapshot

    @property
    def notes(self) -> str:
        return self.special_note


class Payment(db.Model):
    __tablename__ = "payments"
    __table_args__ = (
        db.Index("idx_payments_status_paid_at", "status", "paid_at"),
        db.Index("idx_payments_created_at", "created_at"),
        db.Index("idx_payments_txn_ref", "transaction_ref"),
    )

    id = db.Column(db.Integer, primary_key=True)
    order_id = db.Column(db.Integer, db.ForeignKey("orders.id", ondelete="CASCADE"), unique=True, nullable=False)
    payment_method = db.Column(db.String(32), nullable=False, default="counter_cash")
    gateway_provider = db.Column(db.String(32), nullable=False, default="")  # razorpay | direct_upi | counter
    gateway_order_id = db.Column(db.String(120), unique=True, nullable=True)
    gateway_payment_id = db.Column(db.String(120), unique=True, nullable=True)
    upi_txn_ref = db.Column(db.String(64), unique=True, nullable=True)
    upi_app = db.Column(db.String(32), nullable=False, default="")  # gpay | phonepe | paytm | bhim | other
    currency = db.Column(db.String(8), nullable=False, default="INR")
    amount = db.Column(db.Numeric(10, 2), nullable=False)
    paid_amount = db.Column(db.Numeric(10, 2), nullable=False, default=Decimal("0.00"))
    status = db.Column(db.String(32), nullable=False, default="Pending Counter")  # Unpaid | Pending Counter | Pending Verification | Partially Paid | Paid | Failed | Cancelled | Expired
    transaction_ref = db.Column(db.String(120), nullable=False, default="")
    failure_reason = db.Column(db.String(255), nullable=False, default="")
    verified_by_admin_id = db.Column(db.Integer, db.ForeignKey("admins.id", ondelete="SET NULL"), nullable=True)
    refund_status = db.Column(db.String(24), nullable=False, default="None")  # None | Partial | Refunded
    refund_amount = db.Column(db.Numeric(10, 2), nullable=False, default=Decimal("0.00"))
    refund_reason = db.Column(db.String(255), nullable=False, default="")
    refunded_by_id = db.Column(db.Integer, db.ForeignKey("admins.id", ondelete="SET NULL"), nullable=True)
    refunded_at = db.Column(db.DateTime, nullable=True)
    created_at = db.Column(db.DateTime, nullable=False, default=utcnow)
    paid_at = db.Column(db.DateTime, nullable=True)
    verified_at = db.Column(db.DateTime, nullable=True)
    expires_at = db.Column(db.DateTime, nullable=True)

    order = db.relationship("Order", back_populates="payment")
    verified_by = db.relationship("Admin", foreign_keys=[verified_by_admin_id])
    refunded_by = db.relationship("Admin", foreign_keys=[refunded_by_id])
    status_history = db.relationship(
        "PaymentStatusHistory",
        back_populates="payment",
        order_by="PaymentStatusHistory.created_at.asc()",
        cascade="all, delete-orphan",
    )
    splits = db.relationship(
        "PaymentSplit",
        back_populates="payment",
        order_by="PaymentSplit.created_at.asc(), PaymentSplit.id.asc()",
        cascade="all, delete-orphan",
    )

    @property
    def effective_paid_amount(self) -> Decimal:
        total = Decimal(str(self.amount or 0)).quantize(Decimal("0.01"))
        paid = Decimal(str(self.paid_amount or 0)).quantize(Decimal("0.01"))
        if self.status == "Paid" and paid == Decimal("0.00") and not self.splits:
            return total
        return paid

    @property
    def remaining_balance(self) -> Decimal:
        total = Decimal(str(self.amount or 0)).quantize(Decimal("0.01"))
        rem = total - self.effective_paid_amount
        return rem if rem > Decimal("0.00") else Decimal("0.00")


class Review(db.Model):
    __tablename__ = "reviews"

    id = db.Column(db.Integer, primary_key=True)
    order_id = db.Column(db.Integer, db.ForeignKey("orders.id", ondelete="CASCADE"), unique=True, nullable=False)
    restaurant_id = db.Column(db.Integer, db.ForeignKey("restaurants.id", ondelete="CASCADE"), nullable=False)
    table_id = db.Column(db.Integer, db.ForeignKey("tables.id", ondelete="RESTRICT"), nullable=False)
    customer_id = db.Column(db.Integer, db.ForeignKey("customers.id", ondelete="SET NULL"), nullable=True)
    customer_name = db.Column(db.String(120), nullable=False)
    rating = db.Column(db.Integer, nullable=False)
    comment = db.Column(db.String(600), nullable=False, default="")
    created_at = db.Column(db.DateTime, nullable=False, default=utcnow)

    order = db.relationship("Order", back_populates="review")
    table = db.relationship("RestaurantTable")


class WaiterCall(db.Model):
    __tablename__ = "waiter_calls"
    __table_args__ = (
        db.Index("idx_waiter_rest_created", "restaurant_id", "created_at"),
        db.Index("idx_waiter_rest_status_created", "restaurant_id", "status", "created_at"),
    )

    id = db.Column(db.Integer, primary_key=True)
    restaurant_id = db.Column(db.Integer, db.ForeignKey("restaurants.id", ondelete="CASCADE"), nullable=False)
    table_id = db.Column(db.Integer, db.ForeignKey("tables.id", ondelete="CASCADE"), nullable=False)
    reason = db.Column(db.String(160), nullable=False)
    note = db.Column(db.String(255), nullable=False, default="")
    status = db.Column(db.String(24), nullable=False, default="Open")  # Open | Assigned | Accepted | In Progress | Resolved | Cancelled
    assigned_staff_id = db.Column(db.Integer, db.ForeignKey("admins.id", ondelete="SET NULL"), nullable=True)
    assigned_at = db.Column(db.DateTime, nullable=True)
    accepted_at = db.Column(db.DateTime, nullable=True)
    created_at = db.Column(db.DateTime, nullable=False, default=utcnow)
    resolved_at = db.Column(db.DateTime, nullable=True)

    table = db.relationship("RestaurantTable")
    assigned_staff = db.relationship("Admin", foreign_keys=[assigned_staff_id])


class BillRequest(db.Model):
    __tablename__ = "bill_requests"
    __table_args__ = (
        db.Index("idx_billreq_rest_created", "restaurant_id", "created_at"),
        db.Index("idx_billreq_rest_status_created", "restaurant_id", "status", "created_at"),
    )

    id = db.Column(db.Integer, primary_key=True)
    restaurant_id = db.Column(db.Integer, db.ForeignKey("restaurants.id", ondelete="CASCADE"), nullable=False)
    table_id = db.Column(db.Integer, db.ForeignKey("tables.id", ondelete="CASCADE"), nullable=False)
    order_id = db.Column(db.Integer, db.ForeignKey("orders.id", ondelete="SET NULL"), nullable=True)
    payment_preference = db.Column(db.String(32), nullable=False, default="counter_cash")
    note = db.Column(db.String(255), nullable=False, default="")
    status = db.Column(db.String(24), nullable=False, default="Open")  # Open | Resolved
    created_at = db.Column(db.DateTime, nullable=False, default=utcnow)
    resolved_at = db.Column(db.DateTime, nullable=True)

    table = db.relationship("RestaurantTable")
    order = db.relationship("Order")


class InventoryItem(db.Model):
    __tablename__ = "inventory_items"

    id = db.Column(db.Integer, primary_key=True)
    restaurant_id = db.Column(db.Integer, db.ForeignKey("restaurants.id", ondelete="CASCADE"), nullable=False)
    food_item_id = db.Column(db.Integer, db.ForeignKey("food_items.id", ondelete="SET NULL"), nullable=True)
    sku = db.Column(db.String(40), nullable=False, default="")
    item_name = db.Column(db.String(140), nullable=False)
    unit = db.Column(db.String(24), nullable=False, default="units")
    current_stock = db.Column(db.Numeric(10, 2), nullable=False, default=Decimal("0.00"))
    reorder_level = db.Column(db.Numeric(10, 2), nullable=False, default=Decimal("10.00"))
    is_active = db.Column(db.Boolean, nullable=False, default=True)
    updated_at = db.Column(db.DateTime, nullable=False, default=utcnow, onupdate=utcnow)

    food_item = db.relationship("FoodItem")

    @property
    def is_low_stock(self) -> bool:
        return self.current_stock <= self.reorder_level


class ManagerNotification(db.Model):
    __tablename__ = "notifications"
    __table_args__ = (
        db.Index("idx_notif_rest_read_created", "restaurant_id", "is_read", "created_at"),
        db.Index("idx_notif_rest_created", "restaurant_id", "created_at"),
    )

    id = db.Column(db.Integer, primary_key=True)
    notification_uid = db.Column(
        db.String(40),
        unique=True,
        nullable=False,
        default=lambda: f"NTF-{secrets.token_hex(5).upper()}",
    )
    restaurant_id = db.Column(db.Integer, db.ForeignKey("restaurants.id", ondelete="CASCADE"), nullable=False)
    event_type = db.Column(db.String(40), nullable=False)
    table_id = db.Column(db.Integer, db.ForeignKey("tables.id", ondelete="SET NULL"), nullable=True)
    order_id = db.Column(db.Integer, db.ForeignKey("orders.id", ondelete="SET NULL"), nullable=True)
    priority = db.Column(db.String(16), nullable=False, default="normal")  # low | normal | high | critical
    title = db.Column(db.String(160), nullable=False)
    message = db.Column(db.String(500), nullable=False, default="")
    is_read = db.Column(db.Boolean, nullable=False, default=False)
    assigned_staff_id = db.Column(db.Integer, db.ForeignKey("admins.id", ondelete="SET NULL"), nullable=True)
    resolution_status = db.Column(db.String(24), nullable=False, default="Open")  # Open | Acknowledged | Resolved
    created_at = db.Column(db.DateTime, nullable=False, default=utcnow)
    read_at = db.Column(db.DateTime, nullable=True)
    resolved_at = db.Column(db.DateTime, nullable=True)

    table = db.relationship("RestaurantTable")
    order = db.relationship("Order")
    assigned_staff = db.relationship("Admin", foreign_keys=[assigned_staff_id])


class CustomerRequest(db.Model):
    __tablename__ = "customer_requests"
    __table_args__ = (
        db.Index("idx_creq_rest_created", "restaurant_id", "created_at"),
        db.Index("idx_creq_rest_status_created", "restaurant_id", "status", "created_at"),
    )

    id = db.Column(db.Integer, primary_key=True)
    request_code = db.Column(
        db.String(32),
        unique=True,
        nullable=False,
        default=lambda: f"REQ-{secrets.token_hex(4).upper()}",
    )
    restaurant_id = db.Column(db.Integer, db.ForeignKey("restaurants.id", ondelete="CASCADE"), nullable=False)
    table_id = db.Column(db.Integer, db.ForeignKey("tables.id", ondelete="SET NULL"), nullable=True)
    order_id = db.Column(db.Integer, db.ForeignKey("orders.id", ondelete="SET NULL"), nullable=True)
    customer_id = db.Column(db.Integer, db.ForeignKey("customers.id", ondelete="SET NULL"), nullable=True)
    customer_name = db.Column(db.String(120), nullable=False, default="Guest")
    session_token = db.Column(db.String(64), nullable=False, default="")
    request_type = db.Column(db.String(24), nullable=False, default="complaint")  # complaint | feedback | service
    subject = db.Column(db.String(160), nullable=False)
    message = db.Column(db.String(800), nullable=False, default="")
    priority = db.Column(db.String(16), nullable=False, default="Normal")  # Low | Normal | High | Urgent
    status = db.Column(db.String(24), nullable=False, default="New")  # New | Assigned | In Progress | Resolved | Closed
    assigned_staff_id = db.Column(db.Integer, db.ForeignKey("admins.id", ondelete="SET NULL"), nullable=True)
    customer_reply = db.Column(db.String(600), nullable=False, default="")
    internal_note = db.Column(db.String(600), nullable=False, default="")
    created_at = db.Column(db.DateTime, nullable=False, default=utcnow)
    updated_at = db.Column(db.DateTime, nullable=False, default=utcnow, onupdate=utcnow)
    resolved_at = db.Column(db.DateTime, nullable=True)

    table = db.relationship("RestaurantTable")
    order = db.relationship("Order")
    customer = db.relationship("Customer")
    assigned_staff = db.relationship("Admin", foreign_keys=[assigned_staff_id])


class StaffLoginHistory(db.Model):
    __tablename__ = "staff_login_history"
    __table_args__ = (
        db.Index("idx_login_rest_created", "restaurant_id", "created_at"),
        db.Index("idx_login_rest_user_created", "restaurant_id", "username_attempted", "created_at"),
    )

    id = db.Column(db.Integer, primary_key=True)
    restaurant_id = db.Column(db.Integer, db.ForeignKey("restaurants.id", ondelete="SET NULL"), nullable=True)
    admin_id = db.Column(db.Integer, db.ForeignKey("admins.id", ondelete="SET NULL"), nullable=True)
    username_attempted = db.Column(db.String(64), nullable=False)
    role = db.Column(db.String(24), nullable=False, default="")
    success = db.Column(db.Boolean, nullable=False, default=False)
    failure_reason = db.Column(db.String(160), nullable=False, default="")
    ip_address = db.Column(db.String(64), nullable=False, default="")
    user_agent = db.Column(db.String(255), nullable=False, default="")
    created_at = db.Column(db.DateTime, nullable=False, default=utcnow)

    admin = db.relationship("Admin", foreign_keys=[admin_id])


class AuditLog(db.Model):
    __tablename__ = "audit_logs"
    __table_args__ = (
        db.Index("idx_audit_rest_created", "restaurant_id", "created_at"),
        db.Index("idx_audit_rest_actor_created", "restaurant_id", "actor_username", "created_at"),
    )

    id = db.Column(db.Integer, primary_key=True)
    restaurant_id = db.Column(db.Integer, db.ForeignKey("restaurants.id", ondelete="SET NULL"), nullable=True)
    actor_id = db.Column(db.Integer, db.ForeignKey("admins.id", ondelete="SET NULL"), nullable=True)
    actor_username = db.Column(db.String(64), nullable=False, default="system")
    actor_role = db.Column(db.String(24), nullable=False, default="")
    action = db.Column(db.String(80), nullable=False)
    target_type = db.Column(db.String(40), nullable=False, default="")
    target_id = db.Column(db.String(64), nullable=False, default="")
    details_json = db.Column(db.Text, nullable=False, default="{}")
    ip_address = db.Column(db.String(64), nullable=False, default="")
    created_at = db.Column(db.DateTime, nullable=False, default=utcnow)

    actor = db.relationship("Admin", foreign_keys=[actor_id])


class PaymentTransactionEvent(db.Model):
    __tablename__ = "payment_events"
    __table_args__ = (
        db.UniqueConstraint("provider", "event_key", name="uq_payment_event_provider_key"),
    )

    id = db.Column(db.Integer, primary_key=True)
    restaurant_id = db.Column(db.Integer, db.ForeignKey("restaurants.id", ondelete="CASCADE"), nullable=True)
    payment_id = db.Column(db.Integer, db.ForeignKey("payments.id", ondelete="SET NULL"), nullable=True)
    order_id = db.Column(db.Integer, db.ForeignKey("orders.id", ondelete="SET NULL"), nullable=True)
    provider = db.Column(db.String(32), nullable=False)
    event_key = db.Column(db.String(120), nullable=False)
    event_type = db.Column(db.String(64), nullable=False)
    status = db.Column(db.String(32), nullable=False)
    amount = db.Column(db.Numeric(10, 2), nullable=False, default=Decimal("0.00"))
    raw_payload_json = db.Column(db.Text, nullable=False, default="{}")
    created_at = db.Column(db.DateTime, nullable=False, default=utcnow)

    payment = db.relationship("Payment", foreign_keys=[payment_id])
    order = db.relationship("Order", foreign_keys=[order_id])


class RestaurantPaymentSetting(db.Model):
    __tablename__ = "restaurant_payment_settings"

    id = db.Column(db.Integer, primary_key=True)
    restaurant_id = db.Column(db.Integer, db.ForeignKey("restaurants.id", ondelete="CASCADE"), unique=True, nullable=False)
    upi_enabled = db.Column(db.Boolean, nullable=False, default=True)
    cash_enabled = db.Column(db.Boolean, nullable=False, default=True)
    card_enabled = db.Column(db.Boolean, nullable=False, default=True)
    split_enabled = db.Column(db.Boolean, nullable=False, default=True)
    other_methods_json = db.Column(db.Text, nullable=False, default="[]")
    upi_vpa = db.Column(db.String(120), nullable=False, default="")
    pending_upi_vpa = db.Column(db.String(120), nullable=False, default="")
    vpa_verify_hash = db.Column(db.String(128), nullable=False, default="")
    vpa_verify_expires_at = db.Column(db.DateTime, nullable=True)
    account_display_name = db.Column(db.String(120), nullable=False, default="")
    gateway_provider = db.Column(db.String(32), nullable=False, default="direct_upi")  # direct_upi | razorpay
    gateway_mode = db.Column(db.String(16), nullable=False, default="test")  # test | live
    encrypted_key_id = db.Column(db.Text, nullable=False, default="")
    encrypted_key_secret = db.Column(db.Text, nullable=False, default="")
    encrypted_webhook_secret = db.Column(db.Text, nullable=False, default="")
    updated_by_id = db.Column(db.Integer, db.ForeignKey("admins.id", ondelete="SET NULL"), nullable=True)
    updated_at = db.Column(db.DateTime, nullable=False, default=utcnow, onupdate=utcnow)
    verified_at = db.Column(db.DateTime, nullable=True)
    receipt_printer_enabled = db.Column(db.Boolean, nullable=False, default=False)
    printer_header_note = db.Column(db.String(255), nullable=False, default="")

    restaurant = db.relationship("Restaurant", back_populates="payment_settings")
    updated_by = db.relationship("Admin", foreign_keys=[updated_by_id])


class PaymentSplit(db.Model):
    __tablename__ = "payment_splits"
    __table_args__ = (
        db.Index("idx_psplit_payment_created", "payment_id", "created_at"),
        db.Index("idx_psplit_rest_created", "restaurant_id", "created_at"),
        db.Index("idx_psplit_txn_ref", "transaction_ref"),
    )

    id = db.Column(db.Integer, primary_key=True)
    payment_id = db.Column(db.Integer, db.ForeignKey("payments.id", ondelete="CASCADE"), nullable=False)
    order_id = db.Column(db.Integer, db.ForeignKey("orders.id", ondelete="CASCADE"), nullable=False)
    restaurant_id = db.Column(db.Integer, db.ForeignKey("restaurants.id", ondelete="CASCADE"), nullable=False)
    method = db.Column(db.String(32), nullable=False)
    method_label = db.Column(db.String(64), nullable=False, default="")
    amount = db.Column(db.Numeric(10, 2), nullable=False)
    tendered_amount = db.Column(db.Numeric(10, 2), nullable=True)
    status = db.Column(db.String(24), nullable=False, default="Pending")  # Pending | Paid | Failed | Cancelled | Refunded
    upi_app = db.Column(db.String(32), nullable=False, default="")
    transaction_ref = db.Column(db.String(120), nullable=False, default="")
    gateway_order_id = db.Column(db.String(120), nullable=True)
    gateway_payment_id = db.Column(db.String(120), nullable=True)
    idempotency_key = db.Column(db.String(64), unique=True, nullable=True)
    recorded_by_id = db.Column(db.Integer, db.ForeignKey("admins.id", ondelete="SET NULL"), nullable=True)
    paid_at = db.Column(db.DateTime, nullable=True)
    created_at = db.Column(db.DateTime, nullable=False, default=utcnow)

    payment = db.relationship("Payment", back_populates="splits")
    order = db.relationship("Order")
    recorded_by = db.relationship("Admin", foreign_keys=[recorded_by_id])


class PaymentStatusHistory(db.Model):
    __tablename__ = "payment_status_history"

    id = db.Column(db.Integer, primary_key=True)
    payment_id = db.Column(db.Integer, db.ForeignKey("payments.id", ondelete="CASCADE"), nullable=False)
    order_id = db.Column(db.Integer, db.ForeignKey("orders.id", ondelete="CASCADE"), nullable=False)
    restaurant_id = db.Column(db.Integer, db.ForeignKey("restaurants.id", ondelete="CASCADE"), nullable=False)
    previous_status = db.Column(db.String(32), nullable=False, default="")
    new_status = db.Column(db.String(32), nullable=False)
    source = db.Column(db.String(40), nullable=False, default="system")
    note = db.Column(db.String(255), nullable=False, default="")
    created_at = db.Column(db.DateTime, nullable=False, default=utcnow)

    payment = db.relationship("Payment", back_populates="status_history")
    order = db.relationship("Order")

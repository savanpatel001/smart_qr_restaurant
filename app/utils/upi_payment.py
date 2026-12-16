"""Direct UPI intent URI builder, dynamic UPI QR generator, and Razorpay server-side verifier."""

import base64
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import hashlib
import hmac
import io
import json
import re
import secrets
from urllib.parse import urlencode
from urllib.request import Request, urlopen

from cryptography.fernet import Fernet, InvalidToken
import qrcode
from flask import current_app
from sqlalchemy.exc import IntegrityError

from app.extensions import db
from app.models import (
    AuditLog,
    Payment,
    PaymentSplit,
    PaymentStatusHistory,
    PaymentTransactionEvent,
    Restaurant,
    RestaurantPaymentSetting,
)
from app.utils.billing import quantize_money

_VPA_RE = re.compile(r"^[a-zA-Z0-9._-]{2,256}@[a-zA-Z]{2,64}$")
ALLOWED_UPI_APPS = {"gpay", "phonepe", "paytm", "bhim", "other", "razorpay"}


def _utcnow():
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _credential_fernet() -> Fernet:
    raw = (
        (current_app.config.get("PAYMENT_CREDENTIAL_KEY") or "").strip()
        or (current_app.config.get("SECRET_KEY") or "dev-fallback-key")
    )
    digest = hashlib.sha256(f"{raw}:dineflow-payment-creds-v1".encode("utf-8")).digest()
    return Fernet(base64.urlsafe_b64encode(digest))


def encrypt_gateway_secret(plaintext: str | None) -> str:
    clean = (plaintext or "").strip()
    if not clean:
        return ""
    return _credential_fernet().encrypt(clean.encode("utf-8")).decode("ascii")


def decrypt_gateway_secret(token: str | None) -> str:
    clean = (token or "").strip()
    if not clean:
        return ""
    try:
        return _credential_fernet().decrypt(clean.encode("ascii")).decode("utf-8")
    except (InvalidToken, ValueError):
        return ""


def mask_secret(plaintext: str | None) -> str:
    clean = (plaintext or "").strip()
    if not clean:
        return ""
    if len(clean) <= 8:
        return "****"
    return f"{clean[:4]}****{clean[-4:]}"


def parse_other_payment_methods(raw_val) -> list[dict]:
    """Normalize Manager-configured custom payment methods safely."""
    items = []
    if isinstance(raw_val, str):
        try:
            raw_val = json.loads(raw_val or "[]")
        except (ValueError, TypeError):
            raw_val = []
    if not isinstance(raw_val, list):
        return []
    seen = set()
    for row in raw_val:
        if not isinstance(row, dict):
            continue
        label = str(row.get("label") or "").strip()[:48]
        raw_code = str(row.get("code") or label).strip().lower()
        code = re.sub(r"[^a-z0-9_]+", "_", raw_code).strip("_")[:28]
        if not code or not label or code in seen or code in {"upi", "cash", "card", "split"}:
            continue
        seen.add(code)
        items.append({"code": code, "label": label, "enabled": bool(row.get("enabled", True))})
    return items[:10]


def get_or_create_payment_settings(restaurant: Restaurant) -> RestaurantPaymentSetting:
    """Return restaurant-specific payment settings, initializing cleanly from Restaurant if absent."""
    rps = RestaurantPaymentSetting.query.filter_by(restaurant_id=restaurant.id).first()
    if rps is None:
        rps = RestaurantPaymentSetting(
            restaurant_id=restaurant.id,
            upi_enabled=bool(getattr(restaurant, "upi_enabled", True)),
            cash_enabled=True,
            card_enabled=True,
            split_enabled=True,
            other_methods_json="[]",
            upi_vpa=(restaurant.upi_vpa or "").strip(),
            account_display_name=(restaurant.upi_merchant_name or restaurant.name or "").strip(),
            gateway_provider="direct_upi",
            gateway_mode="test",
            receipt_printer_enabled=False,
            printer_header_note="",
        )
        db.session.add(rps)
        db.session.flush()
    return rps


def resolve_restaurant_gateway_config(restaurant: Restaurant | None) -> dict:
    """Resolve active restaurant UPI & gateway credentials safely (server-side only)."""
    default_vpa = (current_app.config.get("DEFAULT_UPI_VPA") or "").strip()
    default_merchant = (current_app.config.get("DEFAULT_UPI_MERCHANT_NAME") or "DineFlow Restaurant").strip()
    env_key_id = (current_app.config.get("RAZORPAY_KEY_ID") or "").strip()
    env_key_secret = (current_app.config.get("RAZORPAY_KEY_SECRET") or "").strip()
    env_wh_secret = (current_app.config.get("RAZORPAY_WEBHOOK_SECRET") or "").strip()

    if restaurant is None:
        return {
            "upi_enabled": True,
            "cash_enabled": True,
            "card_enabled": True,
            "split_enabled": True,
            "other_methods": [],
            "receipt_printer_enabled": False,
            "printer_header_note": "",
            "upi_vpa": default_vpa,
            "pending_upi_vpa": "",
            "account_display_name": default_merchant,
            "gateway_provider": "razorpay" if (env_key_id and env_key_secret) else "direct_upi",
            "gateway_mode": "test",
            "key_id": env_key_id,
            "key_secret": env_key_secret,
            "webhook_secret": env_wh_secret,
            "has_key_id": bool(env_key_id),
            "has_key_secret": bool(env_key_secret),
            "has_webhook_secret": bool(env_wh_secret),
        }

    rps = get_or_create_payment_settings(restaurant)
    dec_key_id = decrypt_gateway_secret(rps.encrypted_key_id) or env_key_id
    dec_key_secret = decrypt_gateway_secret(rps.encrypted_key_secret) or env_key_secret
    dec_wh_secret = decrypt_gateway_secret(rps.encrypted_webhook_secret) or env_wh_secret

    active_vpa = (rps.upi_vpa or restaurant.upi_vpa or default_vpa).strip()
    display_name = (rps.account_display_name or restaurant.upi_merchant_name or restaurant.name or default_merchant).strip()
    provider = (rps.gateway_provider or "direct_upi").strip()
    if provider not in {"direct_upi", "razorpay"}:
        provider = "direct_upi"
    # Automatic Razorpay activation if global keys configured and restaurant hasn't explicitly forced another
    if dec_key_id and dec_key_secret and env_key_id and env_key_secret and not rps.encrypted_key_id:
        provider = "razorpay"

    other_methods = parse_other_payment_methods(getattr(rps, "other_methods_json", "[]"))
    return {
        "upi_enabled": bool(rps.upi_enabled and getattr(restaurant, "upi_enabled", True)),
        "cash_enabled": bool(getattr(rps, "cash_enabled", True)),
        "card_enabled": bool(getattr(rps, "card_enabled", True)),
        "split_enabled": bool(getattr(rps, "split_enabled", True)),
        "other_methods": other_methods,
        "receipt_printer_enabled": bool(getattr(rps, "receipt_printer_enabled", False)),
        "printer_header_note": (getattr(rps, "printer_header_note", "") or "").strip(),
        "upi_vpa": active_vpa,
        "pending_upi_vpa": (rps.pending_upi_vpa or "").strip(),
        "account_display_name": display_name,
        "gateway_provider": provider,
        "gateway_mode": (rps.gateway_mode or "test").strip(),
        "key_id": dec_key_id,
        "key_secret": dec_key_secret,
        "webhook_secret": dec_wh_secret,
        "has_key_id": bool(dec_key_id),
        "has_key_secret": bool(dec_key_secret),
        "has_webhook_secret": bool(dec_wh_secret),
        "key_id_masked": mask_secret(dec_key_id),
        "settings_obj": rps,
    }


def record_payment_status_change(
    payment: Payment,
    previous_status: str,
    new_status: str,
    source: str,
    note: str = "",
) -> None:
    if not payment or not payment.order:
        return
    entry = PaymentStatusHistory(
        payment_id=payment.id,
        order_id=payment.order.id,
        restaurant_id=payment.order.restaurant_id,
        previous_status=(previous_status or "")[:32],
        new_status=new_status[:32],
        source=(source or "system")[:40],
        note=(note or "")[:255],
    )
    db.session.add(entry)


def check_and_expire_payment(payment: Payment | None) -> bool:
    """If a Pending Verification payment is past expires_at, mark Expired cleanly and return True."""
    if not payment or payment.status != "Pending Verification":
        return False
    if payment.expires_at and _utcnow() >= payment.expires_at:
        prev = payment.status
        payment.status = "Expired"
        payment.failure_reason = "Payment window expired before verification."
        record_payment_status_change(payment, prev, "Expired", "expiry", payment.failure_reason)
        if payment.order:
            from app.services import emit_manager_notification
            from app.realtime import emit_manager_dashboard_update

            emit_manager_notification(
                restaurant_id=payment.order.restaurant_id,
                event_type="payment_failure",
                title=f"UPI payment expired on {payment.order.order_code}",
                message=payment.failure_reason,
                priority="normal",
                table_id=payment.order.table_id,
                order_id=payment.order.id,
                commit=False,
            )
            db.session.commit()
            emit_manager_dashboard_update(payment.order.restaurant_id, "payment_expired", {"order_code": payment.order.order_code})
        else:
            db.session.commit()
        return True
    return False


def is_valid_upi_vpa(vpa: str) -> bool:
    return bool(vpa and _VPA_RE.match(vpa.strip()))


def generate_upi_txn_ref(order_code: str) -> str:
    clean = re.sub(r"[^A-Za-z0-9]", "", order_code or "")[-8:] or "ORD"
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d%H%M")
    return f"DF{stamp}{clean}{secrets.token_hex(2).upper()}"[:48]


def build_upi_links(
    vpa: str,
    merchant_name: str,
    amount: Decimal,
    order_code: str,
    txn_ref: str,
    table_number: str = "",
) -> dict[str, str]:
    """Build standard NPCI UPI deep-link URI and app-targeted intents."""
    exact_amt = f"{quantize_money(Decimal(str(amount))):.2f}"
    note = f"DineFlow {order_code}" + (f" Table {table_number}" if table_number else "")
    query = urlencode(
        {
            "pa": vpa.strip(),
            "pn": (merchant_name or "DineFlow Restaurant")[:50],
            "tr": txn_ref,
            "tn": note[:80],
            "am": exact_amt,
            "cu": "INR",
        }
    )
    generic = f"upi://pay?{query}"
    return {
        "generic": generic,
        "gpay": f"tez://upi/pay?{query}",
        "phonepe": f"phonepe://pay?{query}",
        "paytm": f"paytmmp://pay?{query}",
        "bhim": generic,
    }


def generate_upi_qr_data_url(upi_uri: str) -> str:
    """Render an in-memory PNG QR code data URL for devices without installed UPI apps."""
    qr = qrcode.QRCode(
        version=None,
        error_correction=qrcode.constants.ERROR_CORRECT_M,
        box_size=7,
        border=2,
    )
    qr.add_data(upi_uri)
    qr.make(fit=True)
    img = qr.make_image(fill_color="#1E293B", back_color="#FFFFFF")
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    b64 = base64.b64encode(buf.getvalue()).decode("ascii")
    return f"data:image/png;base64,{b64}"


def verify_razorpay_checkout_signature(order_id: str, payment_id: str, signature: str, secret: str) -> bool:
    if not (order_id and payment_id and signature and secret):
        return False
    msg = f"{order_id}|{payment_id}".encode("utf-8")
    expected = hmac.new(secret.encode("utf-8"), msg, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, signature.strip())


def verify_razorpay_webhook_signature(raw_body: bytes, signature: str, secret: str) -> bool:
    if not (raw_body and signature and secret):
        return False
    expected = hmac.new(secret.encode("utf-8"), raw_body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, signature.strip())


def create_razorpay_order_remote(
    key_id: str,
    key_secret: str,
    amount_paise: int,
    receipt: str,
    notes: dict | None = None,
) -> dict:
    """Create an authoritative Razorpay Order via HTTPS Basic Auth."""
    payload = json.dumps(
        {
            "amount": int(amount_paise),
            "currency": "INR",
            "receipt": receipt[:40],
            "payment_capture": 1,
            "notes": notes or {},
        }
    ).encode("utf-8")
    auth_token = base64.b64encode(f"{key_id}:{key_secret}".encode("utf-8")).decode("ascii")
    req = Request(
        "https://api.razorpay.com/v1/orders",
        data=payload,
        method="POST",
        headers={
            "Authorization": f"Basic {auth_token}",
            "Content-Type": "application/json",
        },
    )
    with urlopen(req, timeout=10) as resp:
        return json.loads(resp.read().decode("utf-8"))


def fetch_razorpay_payment_remote(key_id: str, key_secret: str, payment_id: str) -> dict:
    """Fetch payment details directly from Razorpay API for server-side validation."""
    auth_token = base64.b64encode(f"{key_id}:{key_secret}".encode("utf-8")).decode("ascii")
    req = Request(
        f"https://api.razorpay.com/v1/payments/{payment_id}",
        method="GET",
        headers={"Authorization": f"Basic {auth_token}"},
    )
    with urlopen(req, timeout=10) as resp:
        return json.loads(resp.read().decode("utf-8"))


def has_processed_payment_event(provider: str, event_key: str) -> bool:
    if not event_key:
        return False
    return (
        PaymentTransactionEvent.query.filter_by(provider=provider, event_key=event_key).first()
        is not None
    )


def record_payment_event(
    payment: Payment | None,
    order_id: int | None,
    provider: str,
    event_key: str,
    event_type: str,
    status: str,
    amount: Decimal,
    raw_payload: dict | str = "",
    restaurant_id: int | None = None,
) -> bool:
    """Insert an idempotent PaymentTransactionEvent; returns False if already processed."""
    if has_processed_payment_event(provider, event_key):
        return False
    payload_str = raw_payload if isinstance(raw_payload, str) else json.dumps(raw_payload or {}, ensure_ascii=False)
    ev = PaymentTransactionEvent(
        restaurant_id=restaurant_id,
        payment_id=payment.id if payment else None,
        order_id=order_id,
        provider=provider[:32],
        event_key=event_key[:120],
        event_type=event_type[:64],
        status=status[:32],
        amount=quantize_money(Decimal(str(amount))),
        raw_payload_json=payload_str[:4000],
    )
    db.session.add(ev)
    try:
        db.session.flush()
        return True
    except IntegrityError:
        db.session.rollback()
        return False


def sync_payment_from_splits(payment: Payment, verified_by_id: int | None = None) -> None:
    """Recompute master payment paid_amount, status, method, and timestamps from splits."""
    now = _utcnow()
    paid_splits = (
        PaymentSplit.query.filter_by(payment_id=payment.id, status="Paid")
        .order_by(PaymentSplit.id.asc())
        .all()
    )
    if not paid_splits:
        return
    paid_sum = quantize_money(sum((Decimal(str(s.amount or 0)) for s in paid_splits), Decimal("0.00")))
    total = quantize_money(Decimal(str(payment.amount or 0)))
    payment.paid_amount = min(paid_sum, total)
    distinct_methods = {s.method for s in paid_splits}
    payment.payment_method = "split" if (len(paid_splits) > 1 or len(distinct_methods) > 1) else paid_splits[0].method
    refs = [s.transaction_ref for s in paid_splits if s.transaction_ref]
    if refs:
        payment.transaction_ref = " + ".join(refs)[:120]
    if verified_by_id and not payment.verified_by_admin_id:
        payment.verified_by_admin_id = verified_by_id
    if paid_sum >= total and total > Decimal("0.00"):
        payment.status = "Paid"
        payment.failure_reason = ""
        if not payment.paid_at:
            payment.paid_at = now
        if not payment.verified_at:
            payment.verified_at = now
    elif paid_sum > Decimal("0.00"):
        payment.status = "Partially Paid"


def is_tender_method_enabled(gw: dict, method: str) -> tuple[bool, str]:
    """Check whether a tender method ('cash', 'card', 'upi', or custom code) is enabled and return display label."""
    m = (method or "").strip().lower()
    if m in {"cash", "counter_cash"}:
        return bool(gw.get("cash_enabled", True)), "Cash"
    if m in {"card", "counter_card", "razorpay_card"}:
        return bool(gw.get("card_enabled", True)), "Card"
    if m in {"upi", "upi_intent", "razorpay_upi", "gateway"}:
        return bool(gw.get("upi_enabled", True)), "UPI"
    for extra in gw.get("other_methods", []):
        if extra["code"] == m and extra["enabled"]:
            return True, extra["label"]
    return False, m.title()


def record_split_payment_leg(
    order,
    method: str,
    amount: Decimal,
    staff=None,
    transaction_ref: str = "",
    tendered_amount: Decimal | None = None,
    upi_app: str = "",
    gateway_provider: str = "",
    gateway_order_id: str | None = None,
    gateway_payment_id: str | None = None,
    idempotency_key: str | None = None,
    mark_paid: bool = True,
    source: str = "pos_register",
) -> tuple[PaymentSplit | None, bool, str]:
    """Create a validated, idempotent split or partial payment leg without allowing overpayment."""
    from app.realtime import (
        emit_kitchen_order_status_updated,
        emit_manager_dashboard_update,
        emit_new_waiter_request,
        serialize_kitchen_order,
    )
    from app.services import emit_manager_notification

    if order.status == "Cancelled":
        return None, False, "Cannot collect payment for a cancelled order."

    clean_idem = (idempotency_key or "").strip()[:64] or None
    if clean_idem:
        existing = PaymentSplit.query.filter_by(idempotency_key=clean_idem).first()
        if existing:
            return existing, True, ""

    restaurant = db.session.get(Restaurant, order.restaurant_id)
    gw = resolve_restaurant_gateway_config(restaurant)
    enabled, label = is_tender_method_enabled(gw, method)
    if not enabled:
        return None, False, f"Payment method '{method}' is currently disabled for this restaurant."

    amt = quantize_money(Decimal(str(amount or 0)))
    if amt <= Decimal("0.00"):
        return None, False, "Payment leg amount must be greater than zero."

    payment = order.payment
    if payment is None:
        payment = Payment(
            order_id=order.id,
            payment_method=method,
            currency="INR",
            amount=quantize_money(Decimal(str(order.total_amount))),
            paid_amount=Decimal("0.00"),
            status="Unpaid",
        )
        db.session.add(payment)
        db.session.flush()

    rem = payment.remaining_balance
    if rem <= Decimal("0.00") or payment.status == "Paid":
        return None, False, "Order is already fully paid."
    if amt > rem:
        return None, False, f"Split amount ({amt:.2f}) exceeds remaining balance ({rem:.2f})."
    if amt < rem and not gw.get("split_enabled", True):
        return None, False, "Partial and split payments are currently disabled for this restaurant."

    now = _utcnow()
    prev_status = payment.status
    ref = (transaction_ref or "").strip()[:120] or f"POS-{method.upper()}-{order.order_code[-6:]}-{secrets.token_hex(2).upper()}"
    split_row = PaymentSplit(
        payment_id=payment.id,
        order_id=order.id,
        restaurant_id=order.restaurant_id,
        method=method.strip().lower()[:32],
        method_label=label[:64],
        amount=amt,
        tendered_amount=quantize_money(Decimal(str(tendered_amount))) if tendered_amount is not None else None,
        status="Paid" if mark_paid else "Pending",
        upi_app=(upi_app or "").strip().lower()[:32],
        transaction_ref=ref,
        gateway_order_id=gateway_order_id,
        gateway_payment_id=gateway_payment_id,
        idempotency_key=clean_idem,
        recorded_by_id=staff.id if staff else None,
        paid_at=now if mark_paid else None,
    )
    db.session.add(split_row)
    db.session.flush()
    if gateway_provider:
        payment.gateway_provider = gateway_provider

    sync_payment_from_splits(payment, verified_by_id=staff.id if staff else None)
    record_payment_status_change(
        payment,
        prev_status,
        payment.status,
        source,
        f"{label} {amt:.2f} ({'Paid' if mark_paid else 'Pending'}) ref={ref}",
    )
    if mark_paid and payment.status == "Paid" and order.status == "Ready":
        order.status = "Completed"
        order.record_status_timestamp("Completed", ts=now)
        if order.table:
            order.table.status = "Available"

    if mark_paid:
        emit_manager_notification(
            restaurant_id=order.restaurant_id,
            event_type="payment_confirmed",
            title=f"{'Full' if payment.status == 'Paid' else 'Partial'} payment ({label}) on {order.order_code}",
            message=f"{amt:.2f} collected · Remaining: {payment.remaining_balance:.2f} · Ref: {ref}",
            priority="low" if payment.status == "Paid" else "normal",
            table_id=order.table_id,
            order_id=order.id,
            commit=False,
        )
        db.session.add(
            AuditLog(
                restaurant_id=order.restaurant_id,
                actor_id=staff.id if staff else None,
                actor_username=staff.username if staff else "system",
                actor_role=staff.role if staff else "system",
                action="POS_SPLIT_PAYMENT_RECORDED",
                target_type="payment",
                target_id=order.order_code,
                details_json=json.dumps({"method": method, "amount": float(amt), "remaining": float(payment.remaining_balance), "ref": ref}),
            )
        )
    db.session.commit()
    if mark_paid:
        emit_kitchen_order_status_updated(order.restaurant_id, serialize_kitchen_order(order))
        emit_new_waiter_request(
            order.restaurant_id,
            {"kind": "manager_notification", "order_code": order.order_code, "status": payment.status},
        )
        emit_manager_dashboard_update(order.restaurant_id, "payment_confirmed", {"order_code": order.order_code})
    return split_row, False, ""


def settle_upi_payment_verified(
    payment: Payment,
    txn_ref: str,
    gateway_payment_id: str | None,
    provider: str,
    event_key: str,
    raw_payload: dict | str = "",
    source: str = "gateway_verify",
    method_override: str = "upi",
    method_label: str = "UPI",
) -> tuple[bool, bool]:
    """Atomically settle verified UPI/Card gateway payment and sync splits cleanly.

    Returns (settled_ok, duplicate).
    """
    from app.realtime import (
        emit_kitchen_order_status_updated,
        emit_manager_dashboard_update,
        emit_new_waiter_request,
        serialize_kitchen_order,
    )
    from app.services import emit_manager_notification

    if payment.status == "Paid" or has_processed_payment_event(provider, event_key):
        return True, True

    order = payment.order
    payable_amt = payment.remaining_balance if payment.remaining_balance > Decimal("0.00") else quantize_money(Decimal(str(payment.amount or 0)))
    if not record_payment_event(
        payment=payment,
        order_id=order.id if order else None,
        provider=provider,
        event_key=event_key,
        event_type="payment_verified",
        status="Paid",
        amount=payable_amt,
        raw_payload=raw_payload,
        restaurant_id=order.restaurant_id if order else None,
    ):
        return True, True

    now = _utcnow()
    prev_status = payment.status
    clean_ref = txn_ref[:120]
    existing_pending_split = next(
        (s for s in (payment.splits or []) if s.status == "Pending" and s.method in {"upi", "card", "razorpay_card", method_override}),
        None,
    )
    if existing_pending_split is not None:
        existing_pending_split.status = "Paid"
        existing_pending_split.gateway_payment_id = gateway_payment_id
        existing_pending_split.transaction_ref = clean_ref
        existing_pending_split.paid_at = now
    else:
        db.session.add(
            PaymentSplit(
                payment_id=payment.id,
                order_id=order.id if order else payment.order_id,
                restaurant_id=order.restaurant_id if order else 1,
                method=method_override,
                method_label=method_label,
                amount=payable_amt,
                status="Paid",
                upi_app=payment.upi_app or "",
                transaction_ref=clean_ref,
                gateway_order_id=payment.gateway_order_id,
                gateway_payment_id=gateway_payment_id,
                paid_at=now,
            )
        )
    db.session.flush()

    payment.currency = "INR"
    payment.gateway_provider = provider
    if gateway_payment_id:
        payment.gateway_payment_id = gateway_payment_id
    sync_payment_from_splits(payment)
    if payment.status != "Paid":
        payment.transaction_ref = clean_ref
        payment.status = "Paid"
        payment.paid_amount = quantize_money(Decimal(str(payment.amount or 0)))
        payment.failure_reason = ""
        payment.paid_at = now
        payment.verified_at = now

    record_payment_status_change(
        payment,
        prev_status,
        payment.status,
        source,
        f"Verified {method_label} ref={payment.transaction_ref}",
    )

    if order:
        if order.status == "Ready":
            order.status = "Completed"
            order.record_status_timestamp("Completed", ts=now)
            order.table.status = "Available"
        emit_manager_notification(
            restaurant_id=order.restaurant_id,
            event_type="payment_confirmed",
            title=f"{method_label} payment verified for {order.order_code}",
            message=f"Table {order.table.table_number} paid {payable_amt:.2f} (Ref: {payment.transaction_ref})",
            priority="normal",
            table_id=order.table_id,
            order_id=order.id,
            commit=False,
        )
        db.session.add(
            AuditLog(
                restaurant_id=order.restaurant_id,
                actor_username="payment_gateway",
                actor_role="system",
                action=f"{method_override.upper()}_PAYMENT_VERIFIED",
                target_type="payment",
                target_id=order.order_code,
                details_json=json.dumps({"provider": provider, "txn_ref": payment.transaction_ref, "amount": float(payable_amt)}),
            )
        )

    db.session.commit()
    if order:
        emit_kitchen_order_status_updated(order.restaurant_id, serialize_kitchen_order(order))
        emit_new_waiter_request(
            order.restaurant_id,
            {
                "kind": "manager_notification",
                "order_code": order.order_code,
                "status": "Paid",
                "table_number": order.table.table_number,
            },
        )
        emit_manager_dashboard_update(order.restaurant_id, "payment_confirmed", {"order_code": order.order_code})
    return True, False


def record_upi_payment_failure(
    payment: Payment,
    status: str,
    reason: str,
    provider: str,
    event_key: str,
    raw_payload: dict | str = "",
    source: str = "gateway",
) -> bool:
    """Record Failed, Cancelled, or Expired payment without overwriting Paid orders or prior paid splits."""
    from app.realtime import emit_manager_dashboard_update, emit_new_waiter_request
    from app.services import emit_manager_notification

    if payment.status == "Paid":
        return False
    if has_processed_payment_event(provider, event_key):
        return False

    order = payment.order
    clean_status = status if status in {"Cancelled", "Expired", "Failed"} else "Failed"
    record_payment_event(
        payment=payment,
        order_id=order.id if order else None,
        provider=provider,
        event_key=event_key,
        event_type=f"payment_{clean_status.lower()}",
        status=clean_status,
        amount=payment.remaining_balance,
        raw_payload=raw_payload,
        restaurant_id=order.restaurant_id if order else None,
    )
    prev_status = payment.status
    # Preserve Partially Paid status if a valid Cash/Card leg was already settled
    target_status = "Partially Paid" if payment.effective_paid_amount > Decimal("0.00") else clean_status
    payment.status = target_status
    payment.failure_reason = (reason or "")[:255]
    record_payment_status_change(payment, prev_status, target_status, source, payment.failure_reason)

    if order:
        emit_manager_notification(
            restaurant_id=order.restaurant_id,
            event_type="payment_failure",
            title=f"UPI payment {clean_status.lower()} on {order.order_code}",
            message=reason or f"Table {order.table.table_number} payment {clean_status.lower()}.",
            priority="critical" if clean_status == "Failed" else "normal",
            table_id=order.table_id,
            order_id=order.id,
            commit=False,
        )
        db.session.add(
            AuditLog(
                restaurant_id=order.restaurant_id,
                actor_username="payment_gateway",
                actor_role="system",
                action=f"UPI_PAYMENT_{clean_status.upper()}",
                target_type="payment",
                target_id=order.order_code,
                details_json=json.dumps({"provider": provider, "reason": payment.failure_reason}),
            )
        )

    db.session.commit()
    if order:
        emit_new_waiter_request(
            order.restaurant_id,
            {"kind": "manager_notification", "order_code": order.order_code, "status": clean_status},
        )
        emit_manager_dashboard_update(order.restaurant_id, f"payment_{clean_status.lower()}", {"order_code": order.order_code})
    return True

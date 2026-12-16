from datetime import datetime, timezone
from functools import wraps
import hmac
import json
import time
from flask import current_app, jsonify, redirect, render_template, request, session, url_for
from app.extensions import db
from app.i18n import t
from app.models import Admin, AuditLog, Restaurant, StaffLoginHistory


def _utcnow():
    return datetime.now(timezone.utc).replace(tzinfo=None)


def get_current_staff():
    """Return active staff ONLY if session_version matches DB and session is unexpired."""
    admin_id = session.get("staff_id")
    if not admin_id:
        return None
    now_ts = int(time.time())
    idle_limit = int(current_app.config.get("SESSION_IDLE_TIMEOUT_SECONDS", 3600) or 0)
    lifetime_td = current_app.config.get("PERMANENT_SESSION_LIFETIME")
    max_age = int(lifetime_td.total_seconds()) if lifetime_td else 0

    last_seen = session.get("staff_last_seen")
    login_at = session.get("staff_login_at")
    if idle_limit > 0 and last_seen is not None and (now_ts - int(last_seen)) > idle_limit:
        logout_staff()
        return None
    if max_age > 0 and login_at is not None and (now_ts - int(login_at)) > max_age:
        logout_staff()
        return None

    staff = db.session.get(Admin, admin_id)
    sess_ver = session.get("session_version")
    rest_active = bool(staff and staff.restaurant and staff.restaurant.is_active)
    if (
        staff is None
        or not staff.is_active
        or not rest_active
        or (sess_ver is not None and int(sess_ver) != int(staff.session_version or 1))
    ):
        logout_staff()
        return None

    session["staff_last_seen"] = now_ts
    return staff


def login_staff(staff: Admin, portal: str = "staff") -> None:
    now_ts = int(time.time())
    session.permanent = True
    session["staff_id"] = staff.id
    session["staff_role"] = staff.role
    session["staff_name"] = staff.full_name
    session["restaurant_id"] = staff.restaurant_id
    session["session_version"] = int(staff.session_version or 1)
    session["auth_portal"] = portal
    session["staff_login_at"] = now_ts
    session["staff_last_seen"] = now_ts
    if staff.preferred_lang in {"en", "gu", "hi"}:
        session["lang"] = staff.preferred_lang
    staff.last_login_at = _utcnow()


def logout_staff() -> None:
    for key in (
        "staff_id",
        "staff_role",
        "staff_name",
        "restaurant_id",
        "session_version",
        "auth_portal",
        "staff_login_at",
        "staff_last_seen",
    ):
        session.pop(key, None)


def _is_api_request() -> bool:
    return (
        request.path.startswith("/api/")
        or request.path.startswith("/manager/api/")
        or request.path.startswith("/waiter/api/")
        or request.path.startswith("/kitchen/api/")
        or request.accept_mimetypes.best == "application/json"
    )


def get_staff_restaurant():
    """Return the active Restaurant belonging strictly to the logged-in staff member."""
    staff = get_current_staff()
    if staff is None:
        return None
    return Restaurant.query.filter_by(id=staff.restaurant_id, is_active=True).first()


def record_login_attempt(username_attempted: str, staff: Admin | None, success: bool, reason: str = "") -> None:
    """Persist staff/manager authentication attempt for audit & review."""
    try:
        entry = StaffLoginHistory(
            restaurant_id=staff.restaurant_id if staff else None,
            admin_id=staff.id if staff else None,
            username_attempted=(username_attempted or "")[:64],
            role=staff.role if staff else "",
            success=bool(success),
            failure_reason=(reason or "")[:160],
            ip_address=(request.remote_addr or "")[:64],
            user_agent=(request.headers.get("User-Agent", "") or "")[:255],
        )
        db.session.add(entry)
        db.session.commit()
    except Exception:
        db.session.rollback()


def record_audit_log(
    action: str,
    target_type: str = "",
    target_id: str = "",
    details: dict | None = None,
    restaurant_id: int | None = None,
    actor: Admin | None = None,
    commit: bool = False,
) -> None:
    """Write a security/management event into audit_logs."""
    try:
        current = actor or get_current_staff()
        rest_id = restaurant_id if restaurant_id is not None else (current.restaurant_id if current else None)
        entry = AuditLog(
            restaurant_id=rest_id,
            actor_id=current.id if current else None,
            actor_username=current.username if current else "system",
            actor_role=current.role if current else "system",
            action=action[:80],
            target_type=(target_type or "")[:40],
            target_id=str(target_id or "")[:64],
            details_json=json.dumps(details or {}, ensure_ascii=False),
            ip_address=(request.remote_addr or "")[:64] if request else "",
        )
        db.session.add(entry)
        if commit:
            db.session.commit()
    except Exception:
        if commit:
            db.session.rollback()


def validate_manager_password_strength(password: str) -> tuple[bool, str]:
    """Enforce strong password rules for manager and staff accounts."""
    if not password or len(password) < 8:
        return False, t("errors.val_min_len", field="Password", min_len=8)
    has_upper = any(c.isupper() for c in password)
    has_lower = any(c.islower() for c in password)
    has_digit = any(c.isdigit() for c in password)
    if not (has_upper and has_lower and has_digit):
        return False, t("errors.password_complexity")
    return True, ""


def is_order_authorized(order, supplied_token: str | None = None) -> bool:
    """Authorize order access for owning customer session, valid tracking token, or same-restaurant staff."""
    if order is None:
        return False

    staff = get_current_staff()
    if staff is not None and staff.restaurant_id == order.restaurant_id:
        return True

    owned = session.get("owned_orders")
    if isinstance(owned, dict):
        sess_token = owned.get(order.order_code)
        if sess_token and order.tracking_token and hmac.compare_digest(str(sess_token), str(order.tracking_token)):
            return True

    clean_supplied = (supplied_token or "").strip()
    if clean_supplied and order.tracking_token and hmac.compare_digest(clean_supplied, str(order.tracking_token)):
        return True

    return False


def _enforce_password_rotation(staff: Admin, is_manager_area: bool = False):
    """Force password change before accessing operational dashboards when flagged."""
    if not staff.must_change_password:
        return None
    allowed_endpoints = {
        "manager.change_password",
        "manager.logout",
        "auth.change_password",
        "auth.logout",
        "customer.set_language",
    }
    if request.endpoint in allowed_endpoints:
        return None
    if _is_api_request():
        return jsonify({"error": t("errors.must_change_password"), "must_change_password": True}), 403
    if staff.is_manager or is_manager_area:
        return redirect(url_for("manager.change_password"))
    return redirect(url_for("auth.change_password"))


def staff_required(view_func):
    """Allow authenticated staff ('manager', 'admin', 'kitchen', or 'waiter')."""

    @wraps(view_func)
    def wrapped(*args, **kwargs):
        staff = get_current_staff()
        if staff is None:
            if _is_api_request():
                return jsonify({"error": t("errors.auth_required")}), 401
            return redirect(url_for("auth.staff_login", next=request.path))
        rot = _enforce_password_rotation(staff, is_manager_area=False)
        if rot is not None:
            return rot
        return view_func(*args, **kwargs)

    return wrapped


def kitchen_required(view_func):
    """Restrict access strictly to kitchen operations ('kitchen' or 'manager'). Blocks 'waiter'."""

    @wraps(view_func)
    def wrapped(*args, **kwargs):
        staff = get_current_staff()
        if staff is None:
            if _is_api_request():
                return jsonify({"error": t("errors.auth_required")}), 401
            return redirect(url_for("auth.kitchen_login", next=request.path))
        if not (staff.is_manager or staff.role == "kitchen"):
            if _is_api_request():
                return jsonify({"error": t("errors.kitchen_required")}), 403
            return render_template("errors/403.html", message=t("errors.kitchen_required")), 403
        rot = _enforce_password_rotation(staff, is_manager_area=False)
        if rot is not None:
            return rot
        return view_func(*args, **kwargs)

    return wrapped


def waiter_required(view_func):
    """Restrict access strictly to waiter operations ('waiter' or 'manager'). Blocks 'kitchen'."""

    @wraps(view_func)
    def wrapped(*args, **kwargs):
        staff = get_current_staff()
        if staff is None:
            if _is_api_request():
                return jsonify({"error": t("errors.auth_required")}), 401
            return redirect(url_for("auth.waiter_login", next=request.path))
        if not (staff.is_manager or staff.role == "waiter"):
            if _is_api_request():
                return jsonify({"error": t("errors.waiter_required")}), 403
            return render_template("errors/403.html", message=t("errors.waiter_required")), 403
        rot = _enforce_password_rotation(staff, is_manager_area=False)
        if rot is not None:
            return rot
        return view_func(*args, **kwargs)

    return wrapped


def manager_required(view_func):
    """Restrict access strictly to authorized manager accounts ('manager' or 'admin')."""

    @wraps(view_func)
    def wrapped(*args, **kwargs):
        in_manager_space = request.path.startswith("/manager")
        staff = get_current_staff()
        if staff is None:
            if _is_api_request():
                return jsonify({"error": t("errors.auth_required")}), 401
            if in_manager_space:
                return redirect(url_for("manager.login", next=request.path))
            return redirect(url_for("auth.login", next=request.path))
        if not staff.is_manager:
            if _is_api_request():
                return jsonify({"error": t("errors.manager_required")}), 403
            if in_manager_space:
                return render_template("errors/403.html", message=t("errors.manager_required")), 403
            return redirect(url_for("waiter.dashboard") if staff.role == "waiter" else url_for("kitchen.dashboard"))
        rot = _enforce_password_rotation(staff, is_manager_area=in_manager_space)
        if rot is not None:
            return rot
        return view_func(*args, **kwargs)

    return wrapped


def permission_required(perm: str):
    """Enforce fine-grained backend capability on manager endpoints."""

    def decorator(view_func):
        @wraps(view_func)
        @manager_required
        def wrapped(*args, **kwargs):
            staff = get_current_staff()
            if staff is None or not staff.has_permission(perm):
                if _is_api_request():
                    return jsonify({"error": t("errors.permission_denied")}), 403
                return render_template("errors/403.html", message=t("errors.permission_denied")), 403
            return view_func(*args, **kwargs)

        return wrapped

    return decorator


# Backwards alias used by existing admin routes/APIs
admin_required = manager_required

from urllib.parse import urlparse
from flask import Blueprint, current_app, flash, jsonify, redirect, render_template, request, url_for
from werkzeug.security import check_password_hash, generate_password_hash
from app.extensions import db
from app.i18n import t
from app.models import Admin
from app.services import get_default_restaurant, get_restaurant_display_dict
from app.utils.auth import (
    get_current_staff,
    login_staff,
    logout_staff,
    record_audit_log,
    record_login_attempt,
    staff_required,
    validate_manager_password_strength,
)

auth_bp = Blueprint("auth", __name__)

# Dummy hash checked when username is not found so timing stays uniform (prevents user enumeration)
try:
    from argon2 import PasswordHasher as _Argon2Hasher

    _AUTH_ARGON2 = _Argon2Hasher()
    _DUMMY_ARGON2 = _AUTH_ARGON2.hash("dummy-timing-equalizer-value")
except ImportError:  # pragma: no cover
    _AUTH_ARGON2 = None
    _DUMMY_ARGON2 = None

_DUMMY_PWHASH = generate_password_hash("dummy-timing-equalizer-value", method="pbkdf2:sha256")


def _dummy_check(password: str) -> None:
    if _AUTH_ARGON2 is not None and _DUMMY_ARGON2:
        try:
            _AUTH_ARGON2.verify(_DUMMY_ARGON2, password)
        except Exception:
            pass
    else:
        check_password_hash(_DUMMY_PWHASH, password)


def _safe_next_url(next_url: str | None, fallback: str) -> str:
    if not next_url:
        return fallback
    parsed = urlparse(next_url)
    if parsed.scheme or parsed.netloc or not next_url.startswith("/"):
        return fallback
    return next_url


def default_destination_for_staff(staff: Admin, legacy_admin: bool = False) -> str:
    if staff.must_change_password:
        return url_for("manager.change_password") if staff.is_manager else url_for("auth.change_password")
    if staff.is_manager:
        return url_for("admin.dashboard") if legacy_admin else url_for("manager.dashboard")
    if staff.role == "waiter":
        return url_for("waiter.dashboard")
    return url_for("kitchen.dashboard")


def authenticate_portal_login(
    allow_roles: set[str] | None = None,
    template_name: str = "auth/login.html",
    active_page: str = "staff_login",
    legacy_admin: bool = False,
    default_portal: str | None = None,
    portal_meta: dict | None = None,
):
    """Shared brute-force-protected login handler with history logging & strict role scope."""
    restaurant = get_default_restaurant()
    current_staff = get_current_staff()
    form_action = url_for(request.endpoint, next=request.args.get("next", "")) if request.endpoint else request.path
    meta = portal_meta or {}
    if current_staff and request.method == "GET":
        if allow_roles is None or (current_staff.role or "").lower() in allow_roles:
            return redirect(default_destination_for_staff(current_staff, legacy_admin=legacy_admin))
        # Logged-in non-manager requesting /manager/login or wrong portal stays on login prompt cleanly

    error = None
    status_code = 200
    if request.method == "POST":
        identifier = (request.form.get("username") or "").strip()
        password = request.form.get("password") or ""
        client_ip = request.remote_addr or "unknown"
        limiter = current_app.extensions.get("login_rate_limiter")

        if limiter is not None:
            allowed, retry_after = limiter.check(client_ip, identifier)
            if not allowed:
                record_login_attempt(identifier, None, False, reason="rate_limited")
                return (
                    render_template(
                        template_name,
                        restaurant=get_restaurant_display_dict(restaurant),
                        active_page=active_page,
                        form_action=form_action,
                        portal_meta=meta,
                        error=t("auth.too_many_attempts"),
                    ),
                    429,
                    {"Retry-After": str(retry_after)},
                )

        staff = Admin.query.filter(
            (Admin.username == identifier) | (Admin.email == identifier.lower())
        ).first()

        if staff is None:
            _dummy_check(password)
            valid_login = False
            fail_reason = "invalid_credentials"
        else:
            pwd_ok = staff.check_password(password)
            rest_active = bool(staff.restaurant and staff.restaurant.is_active)
            role_ok = allow_roles is None or (staff.role or "").lower() in allow_roles
            valid_login = pwd_ok and staff.is_active and rest_active and role_ok
            fail_reason = (
                ""
                if valid_login
                else (
                    "account_disabled"
                    if (pwd_ok and not staff.is_active)
                    else ("role_forbidden" if (pwd_ok and not role_ok) else "invalid_credentials")
                )
            )

        if not valid_login:
            record_login_attempt(identifier, staff, False, reason=fail_reason)
            if limiter is not None:
                now_blocked, retry_after = limiter.record_failure(client_ip, identifier)
                if now_blocked:
                    return (
                        render_template(
                            template_name,
                            restaurant=get_restaurant_display_dict(restaurant),
                            active_page=active_page,
                            form_action=form_action,
                            portal_meta=meta,
                            error=t("auth.too_many_attempts"),
                        ),
                        429,
                        {"Retry-After": str(retry_after)},
                    )
            error = t("auth.invalid_credentials")
        else:
            if limiter is not None:
                limiter.reset(client_ip, identifier)
            portal_name = default_portal or ("manager" if (staff.is_manager and not legacy_admin) else staff.role)
            login_staff(staff, portal=portal_name)
            db.session.commit()
            record_login_attempt(identifier, staff, True, reason="ok")
            record_audit_log(
                action="STAFF_LOGIN",
                target_type="staff",
                target_id=str(staff.id),
                details={"portal": portal_name, "role": staff.role},
                restaurant_id=staff.restaurant_id,
                actor=staff,
                commit=True,
            )
            flash(t("common.signed_in_as", name=staff.full_name, role=staff.role), "success")
            default_dest = default_destination_for_staff(staff, legacy_admin=legacy_admin)
            if staff.must_change_password:
                return redirect(default_dest)
            next_url = _safe_next_url(request.args.get("next") or request.form.get("next"), default_dest)
            if not staff.is_manager and (next_url.startswith("/admin") or next_url.startswith("/manager")):
                next_url = default_dest
            if staff.role == "kitchen" and next_url.startswith("/waiter"):
                next_url = default_dest
            if staff.role == "waiter" and next_url.startswith("/kitchen"):
                next_url = default_dest
            return redirect(next_url)

    return (
        render_template(
            template_name,
            restaurant=get_restaurant_display_dict(restaurant),
            active_page=active_page,
            form_action=form_action,
            portal_meta=meta,
            error=error,
        ),
        status_code,
    )


@auth_bp.route("/staff/login", methods=["GET", "POST"])
def staff_login():
    """Dedicated operational login for Kitchen & Waiter staff."""
    return authenticate_portal_login(
        allow_roles={"kitchen", "waiter"},
        template_name="auth/login.html",
        active_page="staff_login",
        legacy_admin=False,
    )


@auth_bp.route("/kitchen/login", methods=["GET", "POST"])
def kitchen_login():
    """Dedicated Kitchen Display System login (blocks Waiter role cleanly)."""
    return authenticate_portal_login(
        allow_roles={"kitchen", "manager", "admin"},
        template_name="auth/login.html",
        active_page="kitchen_login",
        legacy_admin=False,
        default_portal="kitchen",
        portal_meta={
            "badge": "Kitchen KDS Portal",
            "title": "Kitchen Display System Login",
            "desc": "Sign in with your Manager-issued Kitchen credentials to view live prep tickets and update order readiness.",
            "icon": "bi-fire",
            "placeholder": "kitchen",
        },
    )


@auth_bp.route("/waiter/login", methods=["GET", "POST"])
def waiter_login():
    """Dedicated Waiter Floor Desk login (blocks Kitchen role cleanly)."""
    return authenticate_portal_login(
        allow_roles={"waiter", "manager", "admin"},
        template_name="auth/login.html",
        active_page="waiter_login",
        legacy_admin=False,
        default_portal="waiter",
        portal_meta={
            "badge": "Waiter Floor Desk Portal",
            "title": "Waiter Floor Desk Login",
            "desc": "Sign in with your Manager-issued Waiter credentials to respond to table calls, bill requests, and dining floor tasks.",
            "icon": "bi-bell-fill",
            "placeholder": "waiter",
        },
    )


@auth_bp.route("/admin/login", methods=["GET", "POST"])
def login():
    return authenticate_portal_login(
        allow_roles=None,
        template_name="auth/login.html",
        active_page="admin_login",
        legacy_admin=True,
    )


@auth_bp.route("/staff/change-password", methods=["GET", "POST"])
@staff_required
def change_password():
    staff = get_current_staff()
    if staff and staff.is_manager:
        return redirect(url_for("manager.change_password"))
    if not staff or not staff.must_change_password:
        return render_template("errors/403.html", message=t("errors.password_centralized_only")), 403
    restaurant = get_default_restaurant()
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
                login_staff(staff, portal="staff")
                db.session.commit()
                record_audit_log("PASSWORD_CHANGED", "staff", str(staff.id), commit=True)
                flash(t("auth.password_updated"), "success")
                return redirect(default_destination_for_staff(staff))
    return render_template(
        "auth/change_password.html",
        restaurant=get_restaurant_display_dict(restaurant),
        staff=staff,
        manager_mode=False,
        error=error,
    )


@auth_bp.route("/staff/logout")
@auth_bp.route("/kitchen/logout")
@auth_bp.route("/waiter/logout")
@auth_bp.route("/admin/logout")
def logout():
    staff = get_current_staff()
    role = (staff.role or "").lower() if staff else ""
    if staff is not None:
        record_audit_log("STAFF_LOGOUT", "staff", str(staff.id), actor=staff, commit=True)
    logout_staff()
    flash(t("common.signed_out"), "info")
    if role in {"manager", "admin"}:
        return redirect(url_for("manager.login"))
    if role == "kitchen":
        return redirect(url_for("auth.kitchen_login"))
    if role == "waiter":
        return redirect(url_for("auth.waiter_login"))
    return redirect(url_for("auth.staff_login"))


@auth_bp.route("/api/auth/me")
def current_user():
    staff = get_current_staff()
    if staff is None:
        return jsonify({"authenticated": False}), 401
    return jsonify(
        {
            "authenticated": True,
            "id": staff.id,
            "username": staff.username,
            "full_name": staff.full_name,
            "role": staff.role,
            "is_manager": staff.is_manager,
            "must_change_password": bool(staff.must_change_password),
        }
    )

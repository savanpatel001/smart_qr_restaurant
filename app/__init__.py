import logging
import os
from flask import Flask, jsonify, redirect, render_template, request, session
from flask_wtf.csrf import CSRFError
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError
from werkzeug.middleware.proxy_fix import ProxyFix
from config import Config
from app.extensions import csrf, db, socketio
from app.i18n import (
    format_currency_locale,
    format_date_locale,
    get_client_bundle,
    get_language_options,
    get_locale,
    t,
    translate_waiter_reason,
)
from app.utils.qr_helper import is_loopback_url
from app.utils.timezone import DEFAULT_TIMEZONE, format_local_datetime


def create_app(config_class=Config):
    """Application factory for DineFlow QR (Flask + SQLAlchemy + MySQL + i18n)."""
    app = Flask(__name__)
    app.config.from_object(config_class)

    if not app.logger.handlers:
        handler = logging.StreamHandler()
        handler.setFormatter(logging.Formatter("[%(asctime)s] %(levelname)s in %(module)s: %(message)s"))
        app.logger.addHandler(handler)
    app.logger.setLevel(logging.INFO if not app.debug else logging.DEBUG)

    x_for = int(app.config.get("PROXY_FIX_X_FOR", 1) or 0)
    x_proto = int(app.config.get("PROXY_FIX_X_PROTO", 1) or 0)
    x_host = int(app.config.get("PROXY_FIX_X_HOST", 1) or 0)
    if x_for or x_proto or x_host:
        app.wsgi_app = ProxyFix(app.wsgi_app, x_for=x_for, x_proto=x_proto, x_host=x_host, x_prefix=1)

    db.init_app(app)
    csrf.init_app(app)
    from app.realtime import register_realtime_handlers

    register_realtime_handlers(socketio)
    socketio.init_app(app)

    from app.utils.rate_limit import LoginRateLimiter

    app.extensions["login_rate_limiter"] = LoginRateLimiter(
        max_attempts=app.config.get("LOGIN_MAX_ATTEMPTS", 5),
        window_seconds=app.config.get("LOGIN_WINDOW_SECONDS", 300),
        cooldown_seconds=app.config.get("LOGIN_COOLDOWN_SECONDS", 120),
    )

    from app.routes.admin_routes import admin_bp
    from app.routes.api_routes import api_bp
    from app.routes.auth_routes import auth_bp
    from app.routes.customer_routes import customer_bp
    from app.routes.kitchen_routes import kitchen_bp
    from app.routes.manager_routes import manager_bp
    from app.routes.waiter_routes import waiter_bp

    app.register_blueprint(customer_bp)
    app.register_blueprint(auth_bp)
    app.register_blueprint(kitchen_bp)
    app.register_blueprint(waiter_bp)
    app.register_blueprint(manager_bp)
    app.register_blueprint(admin_bp)
    app.register_blueprint(api_bp)

    @app.context_processor
    def inject_i18n():
        lang = get_locale()
        currency = os.environ.get("RESTAURANT_CURRENCY_SYMBOL", "").strip()
        if not currency:
            try:
                from app.services import get_default_restaurant, resolve_active_restaurant
                from app.utils.auth import get_staff_restaurant

                rest = get_staff_restaurant() if session.get("staff_id") else resolve_active_restaurant()
                if rest is None:
                    rest = get_default_restaurant()
                currency = rest.currency_symbol if rest else app.config.get("DEFAULT_CURRENCY_SYMBOL", "$")
            except Exception:
                currency = app.config.get("DEFAULT_CURRENCY_SYMBOL", "$")
        return {
            "t": t,
            "_": t,
            "translate_waiter_reason": translate_waiter_reason,
            "current_lang": lang,
            "supported_languages": get_language_options(),
            "client_i18n": get_client_bundle(lang, currency=currency),
            "format_date": format_date_locale,
            "format_currency": format_currency_locale,
            "local_dt": lambda dt, tz_name=DEFAULT_TIMEZONE, fmt="%d %b %Y, %I:%M %p": format_local_datetime(dt, tz_name=tz_name, fmt=fmt),
            "local_time": lambda dt, tz_name=DEFAULT_TIMEZONE: format_local_datetime(dt, tz_name=tz_name, fmt="%I:%M %p"),
        }

    @app.before_request
    def _enforce_https_in_production():
        if request.path in {"/health", "/api/health"}:
            return None
        if (
            app.config.get("ENFORCE_HTTPS")
            and not app.testing
            and not app.debug
            and not request.is_secure
            and not is_loopback_url(request.host_url)
        ):
            target = request.url.replace("http://", "https://", 1)
            return redirect(target, code=301)
        return None

    @app.after_request
    def _apply_security_headers(response):
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("X-Frame-Options", "SAMEORIGIN")
        response.headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
        response.headers.setdefault("Permissions-Policy", "camera=(), microphone=(), geolocation=()")
        if request.is_secure or app.config.get("SESSION_COOKIE_SECURE"):
            response.headers.setdefault("Strict-Transport-Security", "max-age=31536000; includeSubDomains")
        return response

    @app.route("/health")
    @app.route("/api/health")
    def health_check():
        try:
            db.session.execute(text("SELECT 1"))
            return jsonify({"status": "ok", "db": "up"}), 200
        except Exception:
            app.logger.exception("Health check database ping failed")
            return jsonify({"status": "degraded", "db": "down"}), 503

    def _wants_json() -> bool:
        return (
            request.path.startswith("/api/")
            or request.path.startswith("/manager/api/")
            or request.path.startswith("/waiter/api/")
            or request.path.startswith("/kitchen/api/")
            or request.accept_mimetypes.best == "application/json"
        )

    @app.errorhandler(CSRFError)
    def handle_csrf_error(error):
        if _wants_json():
            return jsonify({"error": t("errors.csrf_error")}), 400
        return render_template("errors/500.html", message=t("errors.csrf_error")), 400

    @app.errorhandler(403)
    def forbidden_error(error):
        msg = getattr(error, "description", None) or t("errors.permission_denied")
        if _wants_json():
            return jsonify({"error": msg}), 403
        return render_template("errors/403.html", message=msg), 403

    @app.errorhandler(410)
    def gone_qr_error(error):
        msg = getattr(error, "description", None) or "This table QR code is inactive or outdated."
        if _wants_json():
            return jsonify({"error": msg}), 410
        return render_template(
            "errors/qr_error.html",
            code_label="Inactive Table QR",
            heading="Table QR Unavailable",
            message=msg,
            icon="bi-slash-circle",
        ), 410

    @app.errorhandler(404)
    def not_found(error):
        if _wants_json():
            return jsonify({"error": t("errors.not_found_title")}), 404
        if request.path.startswith("/table/") or request.args.get("qr"):
            return render_template(
                "errors/qr_error.html",
                code_label="QR Verification Failed",
                heading="Invalid or Outdated QR Code",
                message="This QR code does not match an active dining table. It may have been replaced—please ask staff for the current table QR stand.",
                icon="bi-qr-code",
            ), 404
        return render_template("errors/404.html"), 404

    @app.errorhandler(413)
    def payload_too_large(error):
        if _wants_json():
            return jsonify({"error": t("errors.payload_too_large")}), 413
        return render_template("errors/500.html", message=t("errors.payload_too_large")), 413

    def _record_system_error(err_msg: str) -> None:
        try:
            from app.services import emit_manager_notification, get_default_restaurant

            rest = get_default_restaurant()
            if rest is not None:
                emit_manager_notification(
                    restaurant_id=rest.id,
                    event_type="system_error",
                    title="System / Server Exception Logged",
                    message=str(err_msg)[:400],
                    priority="critical",
                    commit=True,
                )
        except Exception:
            db.session.rollback()

    @app.errorhandler(SQLAlchemyError)
    def handle_db_error(error):
        db.session.rollback()
        _record_system_error(f"SQLAlchemyError on {request.path}")
        if _wants_json():
            return jsonify({"error": t("errors.db_error")}), 500
        return render_template("errors/500.html", message=t("errors.db_error")), 500

    @app.errorhandler(500)
    def internal_error(error):
        db.session.rollback()
        _record_system_error(f"HTTP 500 on {request.path}")
        if _wants_json():
            return jsonify({"error": t("errors.server_error_default")}), 500
        return render_template("errors/500.html", message=t("errors.server_error_default")), 500

    return app

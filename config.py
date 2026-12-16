from datetime import timedelta
import os
import secrets
from pathlib import Path
from urllib.parse import quote_plus
from dotenv import load_dotenv

BASE_DIR = Path(__file__).resolve().parent
load_dotenv(BASE_DIR / ".env")


def build_mysql_uri() -> str:
    """Build SQLAlchemy MySQL URI strictly from environment variables."""
    direct_url = os.environ.get("DATABASE_URL", "").strip()
    if direct_url:
        return direct_url

    host = os.environ.get("MYSQL_HOST", "127.0.0.1")
    port = os.environ.get("MYSQL_PORT", "3306")
    user = os.environ.get("MYSQL_USER", "")
    password = os.environ.get("MYSQL_PASSWORD", "")
    db_name = os.environ.get("MYSQL_DB", "smart_qr_restaurant")

    if not user:
        return f"mysql+pymysql://@{host}:{port}/{db_name}?charset=utf8mb4"

    encoded_user = quote_plus(user)
    encoded_pwd = quote_plus(password)
    auth = f"{encoded_user}:{encoded_pwd}" if password else encoded_user
    return f"mysql+pymysql://{auth}@{host}:{port}/{db_name}?charset=utf8mb4"


def _env_bool(name: str, default: bool = False) -> bool:
    raw = os.environ.get(name)
    if raw is None:
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


class Config:
    """Base configuration using environment variables for secrets and DB credentials."""

    DEBUG = _env_bool("FLASK_DEBUG", default=False)
    TESTING = False
    SECRET_KEY = os.environ.get("SECRET_KEY") or secrets.token_hex(32)
    SQLALCHEMY_DATABASE_URI = build_mysql_uri()
    SQLALCHEMY_TRACK_MODIFICATIONS = False
    SQLALCHEMY_ENGINE_OPTIONS = {
        "pool_pre_ping": True,
        "pool_recycle": 280,
    }

    WTF_CSRF_ENABLED = True
    SESSION_COOKIE_HTTPONLY = True
    SESSION_COOKIE_SAMESITE = "Lax"
    SESSION_COOKIE_SECURE = _env_bool("SESSION_COOKIE_SECURE", default=False)
    PERMANENT_SESSION_LIFETIME = timedelta(minutes=int(os.environ.get("SESSION_LIFETIME_MINUTES", 480)))
    SESSION_IDLE_TIMEOUT_SECONDS = int(os.environ.get("SESSION_IDLE_TIMEOUT_SECONDS", 3600))

    MAX_CONTENT_LENGTH = 5 * 1024 * 1024  # 5 MB max upload
    UPLOAD_FOLDER = str(BASE_DIR / "app" / "static" / "uploads" / "menu")
    QR_FOLDER = str(BASE_DIR / "app" / "static" / "qrcodes")
    ALLOWED_IMAGE_EXTENSIONS = {"png", "jpg", "jpeg", "webp"}

    DEFAULT_TAX_RATE = 0.05
    DEFAULT_SERVICE_RATE = 0.05
    DEFAULT_CURRENCY_SYMBOL = os.environ.get("DEFAULT_CURRENCY_SYMBOL", "$").strip() or "$"
    DEFAULT_TIMEZONE = os.environ.get("DEFAULT_TIMEZONE", "Asia/Kolkata").strip() or "Asia/Kolkata"

    # UPI & Razorpay Gateway Settings (secrets stay strictly server-side)
    RAZORPAY_KEY_ID = os.environ.get("RAZORPAY_KEY_ID", "").strip()
    RAZORPAY_KEY_SECRET = os.environ.get("RAZORPAY_KEY_SECRET", "").strip()
    RAZORPAY_WEBHOOK_SECRET = os.environ.get("RAZORPAY_WEBHOOK_SECRET", "").strip()
    DEFAULT_UPI_VPA = os.environ.get("DEFAULT_UPI_VPA", "saffronember@upi").strip()
    DEFAULT_UPI_MERCHANT_NAME = os.environ.get("DEFAULT_UPI_MERCHANT_NAME", "Saffron & Ember Kitchen").strip()

    # Login Brute-Force Rate Limiting
    LOGIN_MAX_ATTEMPTS = int(os.environ.get("LOGIN_MAX_ATTEMPTS", 5))
    LOGIN_WINDOW_SECONDS = int(os.environ.get("LOGIN_WINDOW_SECONDS", 300))
    LOGIN_COOLDOWN_SECONDS = int(os.environ.get("LOGIN_COOLDOWN_SECONDS", 120))

    # Network & QR URL Settings (never hardcode a LAN IP in source code)
    FLASK_HOST = os.environ.get("FLASK_HOST", "0.0.0.0")
    FLASK_PORT = int(os.environ.get("FLASK_PORT", 5000))
    BASE_URL = os.environ.get("BASE_URL", "").strip().rstrip("/")
    REQUIRE_HTTPS_QR = _env_bool("REQUIRE_HTTPS_QR", default=False)
    ALLOW_LAN_QR_FALLBACK = _env_bool("ALLOW_LAN_QR_FALLBACK", default=True)
    ENFORCE_HTTPS = _env_bool("ENFORCE_HTTPS", default=False)
    PREFERRED_URL_SCHEME = "http"
    PROXY_FIX_X_FOR = int(os.environ.get("PROXY_FIX_X_FOR", 1))
    PROXY_FIX_X_PROTO = int(os.environ.get("PROXY_FIX_X_PROTO", 1))
    PROXY_FIX_X_HOST = int(os.environ.get("PROXY_FIX_X_HOST", 1))


class ProductionConfig(Config):
    """Hardened production configuration for WSGI deployments."""

    DEBUG = False
    TESTING = False
    SESSION_COOKIE_SECURE = _env_bool("SESSION_COOKIE_SECURE", default=True)
    REQUIRE_HTTPS_QR = _env_bool("REQUIRE_HTTPS_QR", default=True)
    ALLOW_LAN_QR_FALLBACK = _env_bool("ALLOW_LAN_QR_FALLBACK", default=False)
    ENFORCE_HTTPS = _env_bool("ENFORCE_HTTPS", default=False)
    PREFERRED_URL_SCHEME = "https"


class TestingConfig(Config):
    """Isolated configuration for automated pytest runs."""

    TESTING = True
    SECRET_KEY = "pytest-isolated-test-key"
    SQLALCHEMY_DATABASE_URI = os.environ.get("TEST_DATABASE_URL", "sqlite:///:memory:")
    SQLALCHEMY_ENGINE_OPTIONS = {}
    WTF_CSRF_ENABLED = True
    REQUIRE_HTTPS_QR = False
    ALLOW_LAN_QR_FALLBACK = True
    ENFORCE_HTTPS = False

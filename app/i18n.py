import json
from datetime import datetime
from pathlib import Path
from flask import g, has_request_context, request, session

SUPPORTED_LANGUAGES = ("en", "gu", "hi")
DEFAULT_LANGUAGE = "en"
LANG_COOKIE_NAME = "df_lang"

_TRANSLATIONS_DIR = Path(__file__).resolve().parent.parent / "translations"
_CACHE: dict[str, dict] = {}


def load_translations() -> dict[str, dict]:
    """Load en/gu/hi JSON translation dictionaries from translations/."""
    if not _CACHE:
        for code in SUPPORTED_LANGUAGES:
            path = _TRANSLATIONS_DIR / f"{code}.json"
            with path.open("r", encoding="utf-8") as fh:
                _CACHE[code] = json.load(fh)
    return _CACHE


def is_supported_language(code: str | None) -> bool:
    return bool(code and code.strip().lower() in SUPPORTED_LANGUAGES)


def normalize_language(code: str | None) -> str:
    if is_supported_language(code):
        return code.strip().lower()
    return DEFAULT_LANGUAGE


def get_locale() -> str:
    """Resolve current language: ?lang= > session > staff profile > cookie > default 'en'."""
    if not has_request_context():
        return DEFAULT_LANGUAGE

    if hasattr(g, "_resolved_locale"):
        return g._resolved_locale

    query_lang = request.args.get("lang")
    if is_supported_language(query_lang):
        lang = query_lang.strip().lower()
        session["lang"] = lang
        g._resolved_locale = lang
        return lang

    sess_lang = session.get("lang")
    if is_supported_language(sess_lang):
        g._resolved_locale = sess_lang.strip().lower()
        return g._resolved_locale

    # Check authenticated staff user's persisted profile language if available
    staff_id = session.get("staff_id")
    if staff_id:
        from app.extensions import db
        from app.models import Admin

        staff = db.session.get(Admin, staff_id)
        if staff and is_supported_language(staff.preferred_lang):
            session["lang"] = staff.preferred_lang
            g._resolved_locale = staff.preferred_lang
            return staff.preferred_lang

    cookie_lang = request.cookies.get(LANG_COOKIE_NAME)
    if is_supported_language(cookie_lang):
        g._resolved_locale = cookie_lang.strip().lower()
        return g._resolved_locale

    g._resolved_locale = DEFAULT_LANGUAGE
    return DEFAULT_LANGUAGE


def _lookup_dotted(data: dict, key: str):
    cur = data
    for part in key.split("."):
        if isinstance(cur, dict) and part in cur:
            cur = cur[part]
        else:
            return None
    return cur


def t(key: str, lang: str | None = None, **kwargs) -> str:
    """Translate a dotted translation key with safe English fallback."""
    translations = load_translations()
    target_lang = normalize_language(lang or get_locale())
    val = _lookup_dotted(translations.get(target_lang, {}), key)
    if val is None and target_lang != DEFAULT_LANGUAGE:
        val = _lookup_dotted(translations.get(DEFAULT_LANGUAGE, {}), key)
    if val is None:
        return key
    if isinstance(val, str) and kwargs:
        try:
            return val.format(**kwargs)
        except (KeyError, ValueError):
            return val
    return str(val)


def get_language_options() -> list[dict]:
    translations = load_translations()
    return [
        {
            "code": code,
            "native_name": translations[code]["meta"]["native_name"],
            "short_label": translations[code]["meta"]["short_label"],
        }
        for code in SUPPORTED_LANGUAGES
    ]


def get_client_bundle(lang: str | None = None, currency: str = "$") -> dict:
    """Return client-side translation keys needed by static/js/app.js."""
    translations = load_translations()
    target_lang = normalize_language(lang or get_locale())
    bundle = translations.get(target_lang, translations[DEFAULT_LANGUAGE])
    return {
        "lang": target_lang,
        "currency": currency or "$",
        "js": bundle.get("js", {}),
        "cart": bundle.get("cart", {}),
        "menu": bundle.get("menu", {}),
        "common": bundle.get("common", {}),
        "status": bundle.get("status", {}),
        "kitchen": bundle.get("kitchen", {}),
        "bill": bundle.get("bill", {}),
        "manager": bundle.get("manager", {}),
        "requests": bundle.get("requests", {}),
        "upi": bundle.get("upi", {}),
        "payment_status": bundle.get("payment_status", {}),
        "errors": bundle.get("errors", {}),
    }


_WAITER_REASON_LEGACY_MAP = {
    "water_cutlery": "water_cutlery",
    "water refill & extra cutlery": "water_cutlery",
    "need extra napkins & water refill": "water_cutlery",
    "water refill": "water_cutlery",
    "allergy_menu": "allergy_menu",
    "menu or allergy question": "allergy_menu",
    "bill_request": "bill_request",
    "requesting printed bill / counter pay": "bill_request",
    "requesting printed bill at table": "bill_request",
    "table_assist": "table_assist",
    "table assistance": "table_assist",
}


def translate_waiter_reason(reason: str | None, lang: str | None = None) -> str:
    raw = (reason or "").strip()
    if not raw:
        return ""
    key = _WAITER_REASON_LEGACY_MAP.get(raw.lower())
    if key:
        return t(f"waiter.reasons.{key}", lang=lang)
    return raw


def format_date_locale(dt: datetime | None, include_time: bool = True, lang: str | None = None, tz_name: str = "Asia/Kolkata") -> str:
    if dt is None:
        return ""
    from app.utils.timezone import utc_to_local

    local_dt = utc_to_local(dt, tz_name=tz_name) or dt
    target_lang = normalize_language(lang or get_locale())
    month_label = t(f"months.{local_dt.month}", lang=target_lang)
    date_part = f"{month_label} {local_dt.day:02d}"
    if not include_time:
        return date_part
    return f"{date_part}, {local_dt.strftime('%I:%M %p')}"


def format_currency_locale(amount, symbol: str = "$") -> str:
    try:
        num = float(amount or 0)
    except (TypeError, ValueError):
        num = 0.0
    return f"{symbol}{num:,.2f}"

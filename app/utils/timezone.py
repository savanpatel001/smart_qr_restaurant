"""Asia/Kolkata timezone conversion and exact UTC half-open business-day range helpers."""

from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

DEFAULT_TIMEZONE = "Asia/Kolkata"
_IST_FIXED = timezone(timedelta(hours=5, minutes=30), name="IST")


def get_tz(tz_name: str = DEFAULT_TIMEZONE):
    clean = (tz_name or DEFAULT_TIMEZONE).strip() or DEFAULT_TIMEZONE
    try:
        return ZoneInfo(clean)
    except ZoneInfoNotFoundError:
        if clean == DEFAULT_TIMEZONE:
            return _IST_FIXED
        return _IST_FIXED


def ensure_utc_aware(dt: datetime | None) -> datetime | None:
    if dt is None:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def utc_to_local(dt: datetime | None, tz_name: str = DEFAULT_TIMEZONE) -> datetime | None:
    """Convert stored UTC datetime (naive or aware) to target restaurant timezone."""
    aware_utc = ensure_utc_aware(dt)
    if aware_utc is None:
        return None
    return aware_utc.astimezone(get_tz(tz_name))


def current_business_date(tz_name: str = DEFAULT_TIMEZONE, now_utc: datetime | None = None) -> date:
    """Return current business calendar date in the restaurant's timezone (Asia/Kolkata)."""
    ref = ensure_utc_aware(now_utc) or datetime.now(timezone.utc)
    return ref.astimezone(get_tz(tz_name)).date()


def business_date_utc_bounds(biz_date: date, tz_name: str = DEFAULT_TIMEZONE) -> tuple[datetime, datetime]:
    """Return [start_utc_naive, end_utc_naive) covering 00:00..24:00 of biz_date in tz_name."""
    return date_span_utc_bounds(biz_date, biz_date, tz_name=tz_name)


def date_span_utc_bounds(
    start_local_date: date,
    end_local_date_inclusive: date,
    tz_name: str = DEFAULT_TIMEZONE,
) -> tuple[datetime, datetime]:
    """Convert inclusive local calendar dates to half-open naive UTC bounds [start_utc, end_utc)."""
    tz = get_tz(tz_name)
    start_local = datetime(start_local_date.year, start_local_date.month, start_local_date.day, 0, 0, 0, tzinfo=tz)
    end_next = end_local_date_inclusive + timedelta(days=1)
    end_local = datetime(end_next.year, end_next.month, end_next.day, 0, 0, 0, tzinfo=tz)
    start_utc = start_local.astimezone(timezone.utc).replace(tzinfo=None)
    end_utc = end_local.astimezone(timezone.utc).replace(tzinfo=None)
    return start_utc, end_utc


def _parse_iso_date(raw: str | None) -> date | None:
    s = (raw or "").strip()
    if not s:
        return None
    try:
        return date.fromisoformat(s)
    except ValueError:
        return None


def resolve_report_period(
    period: str | None = "today",
    date_str: str | None = "",
    start_str: str | None = "",
    end_str: str | None = "",
    tz_name: str = DEFAULT_TIMEZONE,
    now_utc: datetime | None = None,
) -> dict:
    """Resolve preset or custom date inputs into explicit IST dates + naive UTC range bounds."""
    today = current_business_date(tz_name=tz_name, now_utc=now_utc)
    clean_period = (period or "today").strip().lower()

    if clean_period == "yesterday":
        d = today - timedelta(days=1)
        start_d, end_d = d, d
        label = f"Yesterday ({d.isoformat()})"
    elif clean_period == "date":
        parsed = _parse_iso_date(date_str) or today
        start_d, end_d = parsed, parsed
        label = f"Date ({parsed.isoformat()})"
    elif clean_period == "weekly":
        start_d = today - timedelta(days=6)
        end_d = today
        label = f"Last 7 Days ({start_d.isoformat()} to {end_d.isoformat()})"
    elif clean_period in {"last30", "30d", "last_30_days", "30days"}:
        clean_period = "last30"
        start_d = today - timedelta(days=29)
        end_d = today
        label = f"Last 30 Days ({start_d.isoformat()} to {end_d.isoformat()})"
    elif clean_period == "monthly":
        start_d = today.replace(day=1)
        end_d = today
        label = f"This Month ({start_d.isoformat()} to {end_d.isoformat()})"
    elif clean_period == "custom":
        s_parsed = _parse_iso_date(start_str) or today
        e_parsed = _parse_iso_date(end_str) or s_parsed
        if e_parsed < s_parsed:
            s_parsed, e_parsed = e_parsed, s_parsed
        start_d, end_d = s_parsed, e_parsed
        label = f"Custom ({start_d.isoformat()} to {end_d.isoformat()})"
    elif clean_period == "all":
        return {
            "period": "all",
            "label": "All Time",
            "start_date": None,
            "end_date": None,
            "start_utc": None,
            "end_utc": None,
            "timezone": tz_name,
        }
    else:
        clean_period = "today"
        start_d, end_d = today, today
        label = f"Today ({today.isoformat()})"

    start_utc, end_utc = date_span_utc_bounds(start_d, end_d, tz_name=tz_name)
    return {
        "period": clean_period,
        "label": label,
        "start_date": start_d,
        "end_date": end_d,
        "start_utc": start_utc,
        "end_utc": end_utc,
        "timezone": tz_name,
    }


def duration_seconds_between(start_dt: datetime | None, end_dt: datetime | None) -> int | None:
    """Return non-negative whole seconds between two UTC timestamps, or None if either missing."""
    s = ensure_utc_aware(start_dt)
    e = ensure_utc_aware(end_dt)
    if s is None or e is None:
        return None
    diff = int((e - s).total_seconds())
    return max(0, diff)


def format_duration_human(start_dt: datetime | None, end_dt: datetime | None) -> str:
    secs = duration_seconds_between(start_dt, end_dt)
    if secs is None:
        return "—"
    mins, rem_sec = divmod(secs, 60)
    hrs, rem_min = divmod(mins, 60)
    if hrs > 0:
        return f"{hrs}h {rem_min}m"
    if mins > 0:
        return f"{mins}m {rem_sec}s"
    return f"{rem_sec}s"


def format_local_datetime(dt: datetime | None, tz_name: str = DEFAULT_TIMEZONE, fmt: str = "%Y-%m-%d %I:%M:%S %p IST") -> str:
    local_dt = utc_to_local(dt, tz_name=tz_name)
    if local_dt is None:
        return "—"
    return local_dt.strftime(fmt)

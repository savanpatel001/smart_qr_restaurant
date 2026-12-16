import io
import json
import re
import uuid
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from pathlib import Path
from PIL import Image, UnidentifiedImageError
from werkzeug.utils import secure_filename
from app.i18n import t

_SAFE_IMAGE_FORMATS = {
    "PNG": ("PNG", "png"),
    "JPEG": ("JPEG", "jpg"),
    "WEBP": ("WEBP", "webp"),
}
_MAX_IMAGE_PIXELS = 25_000_000
_DEFAULT_MAX_UPLOAD_BYTES = 5 * 1024 * 1024


class ValidationError(ValueError):
    """Raised when user or API input fails validation."""


EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


def clean_text(value, field_name: str, min_len: int = 1, max_len: int = 120, required: bool = True) -> str:
    text = ("" if value is None else str(value)).strip()
    if not text:
        if required:
            raise ValidationError(t("errors.val_required", field=field_name))
        return ""
    if len(text) < min_len:
        raise ValidationError(t("errors.val_min_len", field=field_name, min_len=min_len))
    if len(text) > max_len:
        raise ValidationError(t("errors.val_max_len", field=field_name, max_len=max_len))
    return text


def validate_price(value, field_name: str = "Price") -> Decimal:
    if isinstance(value, bool):
        raise ValidationError(t("errors.val_invalid_decimal", field=field_name))
    try:
        dec = Decimal(str(value).strip())
    except (InvalidOperation, AttributeError):
        raise ValidationError(t("errors.val_invalid_decimal", field=field_name))
    if not dec.is_finite():
        raise ValidationError(t("errors.val_finite_number", field=field_name))
    if dec < Decimal("0.01") or dec > Decimal("99999.99"):
        raise ValidationError(t("errors.val_price_range", field=field_name))
    return dec.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def validate_positive_int(value, field_name: str, min_val: int = 1, max_val: int = 100) -> int:
    if isinstance(value, bool):
        raise ValidationError(t("errors.val_whole_number", field=field_name))
    try:
        num = int(str(value).strip())
    except (ValueError, TypeError):
        raise ValidationError(t("errors.val_whole_number", field=field_name))
    if num < min_val or num > max_val:
        raise ValidationError(t("errors.val_int_range", field=field_name, min_val=min_val, max_val=max_val))
    return num


def validate_rating(value) -> int:
    return validate_positive_int(value, "Rating", min_val=1, max_val=5)


def validate_email(value, required: bool = False) -> str:
    email = ("" if value is None else str(value)).strip().lower()
    if not email:
        if required:
            raise ValidationError(t("errors.val_email_required"))
        return ""
    if len(email) > 120 or not EMAIL_RE.match(email):
        raise ValidationError(t("errors.val_invalid_email"))
    return email


def validate_bool(value) -> bool:
    if isinstance(value, bool):
        return value
    if value is None:
        return False
    return str(value).strip().lower() in {"1", "true", "yes", "on"}


def slugify(text: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", text.strip().lower()).strip("-")
    return slug or "category"


def parse_allergens(raw) -> str:
    """Normalize comma-separated or list allergens into a clean JSON list string."""
    if isinstance(raw, list):
        items = [str(x).strip() for x in raw]
    else:
        items = [part.strip() for part in str(raw or "").split(",")]
    cleaned = [x[:40] for x in items if x]
    return json.dumps(cleaned[:12])


def parse_addons_text(raw) -> str:
    """Parse structured add-ons (list[dict] or newline 'Name | GU | HI | Price') into JSON."""
    if isinstance(raw, list):
        out = []
        for idx, entry in enumerate(raw):
            if not isinstance(entry, dict):
                continue
            name = clean_text(entry.get("name", ""), "Add-on name", min_len=1, max_len=80)
            price = validate_price(entry.get("price", "0.01"), "Add-on price")
            out.append(
                {
                    "id": slugify(str(entry.get("id") or name)) or f"addon-{idx + 1}",
                    "name": name,
                    "name_gu": clean_text(entry.get("name_gu", ""), "Gujarati add-on", min_len=0, max_len=80, required=False),
                    "name_hi": clean_text(entry.get("name_hi", ""), "Hindi add-on", min_len=0, max_len=80, required=False),
                    "price": float(price),
                }
            )
        return json.dumps(out)

    text = str(raw or "").strip()
    if not text:
        return json.dumps([])
    out = []
    for idx, line in enumerate(text.splitlines()):
        clean_line = line.strip()
        if not clean_line:
            continue
        parts = [p.strip() for p in clean_line.split("|")]
        if len(parts) == 2:
            name, price_str = parts
            name_gu, name_hi = "", ""
        elif len(parts) == 4:
            name, name_gu, name_hi, price_str = parts
        else:
            raise ValidationError(t("errors.addon_invalid", line=clean_line))
        name = clean_text(name, "Add-on name", min_len=1, max_len=80)
        price = validate_price(price_str, "Add-on price")
        out.append(
            {
                "id": slugify(name) or f"addon-{idx + 1}",
                "name": name,
                "name_gu": name_gu[:80],
                "name_hi": name_hi[:80],
                "price": float(price),
            }
        )
    return json.dumps(out)


def save_validated_image(
    file_storage,
    upload_dir: str,
    allowed_extensions: set[str],
    max_bytes: int = _DEFAULT_MAX_UPLOAD_BYTES,
) -> str | None:
    """Validate signature & pixels with Pillow, re-encode cleanly, and return static-relative path."""
    if not file_storage or not file_storage.filename:
        return None
    filename = secure_filename(file_storage.filename)
    if "." not in filename:
        raise ValidationError(t("errors.val_image_ext"))
    ext = filename.rsplit(".", 1)[1].lower()
    if ext not in allowed_extensions:
        allowed = ", ".join(sorted(allowed_extensions))
        raise ValidationError(t("errors.val_image_format", allowed=allowed))

    file_storage.stream.seek(0)
    raw_bytes = file_storage.stream.read(max_bytes + 1)
    size = len(raw_bytes)
    if size <= 0:
        raise ValidationError(t("errors.val_image_empty"))
    if size > max_bytes:
        raise ValidationError(t("errors.val_image_size", mb=max(1, max_bytes // (1024 * 1024))))

    previous_limit = Image.MAX_IMAGE_PIXELS
    Image.MAX_IMAGE_PIXELS = _MAX_IMAGE_PIXELS
    try:
        # Pass 1: verify file signature and structure without trusting filename extension
        with Image.open(io.BytesIO(raw_bytes)) as probe:
            detected_format = (probe.format or "").upper()
            probe.verify()

        if detected_format not in _SAFE_IMAGE_FORMATS:
            raise ValidationError(t("errors.val_image_sig"))

        save_format, save_ext = _SAFE_IMAGE_FORMATS[detected_format]

        # Pass 2: fully decode pixel data and strip embedded metadata/payloads by re-encoding
        with Image.open(io.BytesIO(raw_bytes)) as img:
            img.load()
            if save_format == "JPEG":
                converted = img.convert("RGB")
            elif img.mode in ("RGB", "RGBA", "L", "LA"):
                converted = img
            else:
                converted = img.convert("RGBA")
            reencoded = Image.frombytes(converted.mode, converted.size, converted.tobytes())
    except ValidationError:
        raise
    except (UnidentifiedImageError, Image.DecompressionBombError, OSError, ValueError):
        raise ValidationError(t("errors.val_image_corrupt"))
    finally:
        Image.MAX_IMAGE_PIXELS = previous_limit

    target_dir = Path(upload_dir)
    target_dir.mkdir(parents=True, exist_ok=True)
    unique_name = f"{uuid.uuid4().hex}.{save_ext}"
    reencoded.save(str(target_dir / unique_name), format=save_format)
    return f"uploads/menu/{unique_name}"

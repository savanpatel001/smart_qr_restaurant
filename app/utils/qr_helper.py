import ipaddress
import socket
from pathlib import Path
from urllib.parse import urlparse, urlunparse
import qrcode

LOOPBACK_HOSTS = {"localhost", "127.0.0.1", "::1", "0.0.0.0"}


def is_loopback_url(url: str) -> bool:
    if not url:
        return True
    parsed = urlparse(url)
    host = (parsed.hostname or "").strip().lower()
    if not host or host in LOOPBACK_HOSTS:
        return True
    try:
        ip_obj = ipaddress.ip_address(host)
        return ip_obj.is_loopback or ip_obj.is_unspecified
    except ValueError:
        return False


def is_private_or_loopback_url(url: str) -> bool:
    """Return True if URL points to loopback, link-local, RFC1918 private LAN IP, or .local mDNS."""
    if is_loopback_url(url):
        return True
    parsed = urlparse(url)
    host = (parsed.hostname or "").strip().lower()
    if host.endswith(".local"):
        return True
    try:
        ip_obj = ipaddress.ip_address(host)
        return (
            ip_obj.is_private
            or ip_obj.is_loopback
            or ip_obj.is_link_local
            or ip_obj.is_reserved
            or ip_obj.is_multicast
            or ip_obj.is_unspecified
        )
    except ValueError:
        return False


def _ensure_https_url(url: str) -> str:
    parsed = urlparse(url)
    if parsed.scheme.lower() == "https":
        return url
    return urlunparse(("https", parsed.netloc, parsed.path, parsed.params, parsed.query, parsed.fragment))


def detect_lan_ip() -> str:
    """Detect the host machine's active LAN IPv4 address without hardcoding any IP."""
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        # Does not transmit packets; asks the OS routing table for the outbound interface IP
        sock.connect(("8.8.8.8", 80))
        ip = sock.getsockname()[0]
        if ip and not ip.startswith("127.") and not ip.startswith("169.254."):
            return ip
    except OSError:
        pass
    finally:
        sock.close()

    try:
        _, _, ips = socket.gethostbyname_ex(socket.gethostname())
        for ip in ips:
            if ip and not ip.startswith("127.") and not ip.startswith("169.254."):
                return ip
    except OSError:
        pass

    raise RuntimeError(
        "Could not detect a non-loopback LAN IPv4 address. "
        "Connect to Wi-Fi/LAN or set the BASE_URL environment variable."
    )


def _app_qr_flags(
    require_https: bool | None, allow_lan_fallback: bool | None
) -> tuple[bool, bool]:
    try:
        from flask import current_app

        cfg = current_app.config
        req_https = bool(cfg.get("REQUIRE_HTTPS_QR", False)) if require_https is None else bool(require_https)
        allow_lan = bool(cfg.get("ALLOW_LAN_QR_FALLBACK", True)) if allow_lan_fallback is None else bool(allow_lan_fallback)
        return req_https, allow_lan
    except RuntimeError:
        return (
            bool(require_https) if require_https is not None else False,
            bool(allow_lan_fallback) if allow_lan_fallback is not None else True,
        )


def get_public_base_url(
    configured_base_url: str | None = None,
    port: int = 5000,
    request_host_url: str | None = None,
    require_https: bool | None = None,
    allow_lan_fallback: bool | None = None,
) -> str:
    """Resolve a public QR base URL (BASE_URL > proxy/request host > dev LAN fallback)."""
    req_https, allow_lan = _app_qr_flags(require_https, allow_lan_fallback)
    if configured_base_url:
        cleaned = configured_base_url.strip().rstrip("/")
        if cleaned:
            if is_loopback_url(cleaned):
                if not allow_lan:
                    raise ValueError("Production BASE_URL cannot be localhost or loopback.")
            elif not allow_lan and is_private_or_loopback_url(cleaned):
                raise ValueError(f"Production BASE_URL cannot use private LAN IP '{cleaned}'.")
            else:
                if req_https:
                    parsed_cfg = urlparse(cleaned)
                    if parsed_cfg.scheme.lower() != "https":
                        raise ValueError("Production BASE_URL must use https://.")
                return cleaned

    if request_host_url:
        cleaned_req = request_host_url.strip().rstrip("/")
        if cleaned_req and not is_loopback_url(cleaned_req):
            if not allow_lan and is_private_or_loopback_url(cleaned_req):
                cleaned_req = ""
            if cleaned_req:
                return _ensure_https_url(cleaned_req) if req_https else cleaned_req

    if not allow_lan:
        raise RuntimeError(
            "BASE_URL with a valid HTTPS public domain must be configured in production."
        )

    lan_ip = detect_lan_ip()
    base = f"http://{lan_ip}:{int(port)}"
    if req_https:
        raise RuntimeError("Production QR codes require BASE_URL using https://.")
    return base


def build_table_qr_url(
    qr_token: str,
    configured_base_url: str | None = None,
    port: int = 5000,
    request_host_url: str | None = None,
    require_https: bool | None = None,
    allow_lan_fallback: bool | None = None,
) -> str:
    """Build the full table-specific QR URL (/table/<qr_token>) safely for dev or production."""
    base = get_public_base_url(
        configured_base_url=configured_base_url,
        port=port,
        request_host_url=request_host_url,
        require_https=require_https,
        allow_lan_fallback=allow_lan_fallback,
    )
    return f"{base}/table/{qr_token}"


def generate_table_qr(
    target_url: str,
    qr_token: str,
    qr_folder: str,
    require_https: bool | None = None,
    allow_private_lan: bool | None = None,
) -> str:
    """Generate a high-contrast PNG QR code for a table and return static-relative path."""
    req_https, allow_lan = _app_qr_flags(require_https, allow_private_lan)
    if is_loopback_url(target_url):
        raise ValueError(
            f"Refusing to encode loopback URL '{target_url}' in table QR code."
        )
    if not allow_lan and is_private_or_loopback_url(target_url):
        raise ValueError(
            f"Refusing to encode private LAN URL '{target_url}' in production table QR code."
        )
    if req_https and urlparse(target_url).scheme.lower() != "https":
        raise ValueError(
            f"Refusing to encode non-HTTPS URL '{target_url}' in production table QR code."
        )

    folder = Path(qr_folder)
    folder.mkdir(parents=True, exist_ok=True)

    qr = qrcode.QRCode(
        version=1,
        error_correction=qrcode.constants.ERROR_CORRECT_M,
        box_size=8,
        border=3,
    )
    qr.add_data(target_url)
    qr.make(fit=True)

    img = qr.make_image(fill_color="#14181f", back_color="#ffffff")
    filename = f"table_{qr_token}.png"
    img.save(str(folder / filename))
    return f"qrcodes/{filename}"


def remove_qr_image(qr_image_path: str | None, qr_folder: str) -> bool:
    """Safely remove an orphaned QR PNG file inside qr_folder."""
    if not qr_image_path:
        return False
    folder_resolved = Path(qr_folder).resolve()
    candidate = (folder_resolved / Path(qr_image_path).name).resolve()
    if candidate.parent != folder_resolved or candidate.suffix.lower() != ".png":
        return False
    if candidate.is_file():
        candidate.unlink()
        return True
    return False

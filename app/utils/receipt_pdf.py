"""Lightweight standards-compliant PDF 1.4 receipt generator (no native OS dependencies)."""

from decimal import Decimal
from app.utils.timezone import DEFAULT_TIMEZONE, format_local_datetime


def _pdf_escape(text: str) -> str:
    clean = (
        str(text or "")
        .replace("\u20b9", "Rs.")
        .replace("\u2014", "-")
        .replace("\u00b7", "|")
    )
    ascii_safe = clean.encode("ascii", "replace").decode("ascii")
    return ascii_safe.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")


def _fmt_amt(val, currency: str = "Rs.") -> str:
    curr = "Rs." if currency in {"₹", "\u20b9", "INR"} else currency
    num = Decimal(str(val or 0)).quantize(Decimal("0.01"))
    return f"{curr} {num:.2f}"


def build_receipt_pdf(order, restaurant_dict: dict, payment, tz_name: str = DEFAULT_TIMEZONE, printer_note: str = "") -> bytes:
    """Render an itemized, split-payment-aware restaurant receipt as a valid binary PDF."""
    curr = restaurant_dict.get("currency") or "Rs."
    brand = restaurant_dict.get("restaurant_name") or "DineFlow QR"
    address = restaurant_dict.get("address") or ""
    phone = restaurant_dict.get("phone") or ""
    upi_vpa = restaurant_dict.get("upi_vpa") or ""

    lines: list[tuple[str, bool]] = []
    lines.append((f"{brand}", True))
    if address:
        lines.append((address[:72], False))
    if phone:
        lines.append((f"Tel: {phone}", False))
    if upi_vpa:
        lines.append((f"UPI VPA: {upi_vpa}", False))
    if printer_note:
        lines.append((printer_note[:72], False))
    lines.append(("-" * 74, False))
    table_no = order.table.table_number if getattr(order, "table", None) else "Counter"
    lines.append((f"RECEIPT / INVOICE: {order.order_code}    Table: {table_no}", True))
    lines.append((f"Guest: {order.customer_name}    Order Time: {format_local_datetime(order.created_at, tz_name=tz_name)}", False))
    pay_status = payment.status if payment else "Unpaid"
    lines.append((f"Payment Status: {pay_status}", True))
    if payment and payment.transaction_ref:
        lines.append((f"Transaction Ref: {payment.transaction_ref}", False))
    if payment and payment.paid_at:
        lines.append((f"Verified / Paid At: {format_local_datetime(payment.paid_at, tz_name=tz_name)}", False))
    lines.append(("-" * 74, False))
    lines.append((f"{'Item':<36} {'Qty':>4} {'Rate':>14} {'Amount':>16}", True))
    lines.append(("-" * 74, False))

    for item in order.items:
        name = (getattr(item, "item_name_snapshot", None) or getattr(item, "item_name", ""))[:35]
        qty = int(item.quantity or 0)
        rate = _fmt_amt(item.unit_price_snapshot, curr)
        total = _fmt_amt(item.line_total, curr)
        lines.append((f"{name:<36} {qty:>4} {rate:>14} {total:>16}", False))
        if getattr(item, "addons_text", ""):
            lines.append((f"   + {item.addons_text[:68]}", False))

    lines.append(("-" * 74, False))
    lines.append((f"{'Subtotal:':<56} {_fmt_amt(order.subtotal, curr):>16}", False))
    lines.append((f"{'Tax:':<56} {_fmt_amt(order.tax_amount, curr):>16}", False))
    lines.append((f"{'Service Charge:':<56} {_fmt_amt(order.service_charge, curr):>16}", False))
    lines.append((f"{'TOTAL BILL:':<56} {_fmt_amt(order.total_amount, curr):>16}", True))

    if payment:
        paid_val = payment.effective_paid_amount
        rem_val = payment.remaining_balance
        lines.append((f"{'Total Paid:':<56} {_fmt_amt(paid_val, curr):>16}", False))
        lines.append((f"{'Remaining Balance:':<56} {_fmt_amt(rem_val, curr):>16}", False))
        splits = list(getattr(payment, "splits", []) or [])
        if splits:
            lines.append(("-" * 74, False))
            lines.append(("PAYMENT TENDER BREAKDOWN:", True))
            for sp in splits:
                lbl = sp.method_label or sp.method.upper()
                app = f" ({sp.upi_app.upper()})" if sp.upi_app else ""
                ref = f" | Ref: {sp.transaction_ref}" if sp.transaction_ref else ""
                lines.append((f"- {lbl}{app} [{sp.status}]: {_fmt_amt(sp.amount, curr)}{ref}"[:74], False))

    lines.append(("-" * 74, False))
    lines.append(("Thank you for dining with us! Powered by DineFlow QR POS.", False))

    # Build PDF content stream (page 612 x 792 pt, Courier / Courier-Bold monospace alignment)
    ops = ["BT", "/F1 9.5 Tf", "42 752 Td", "13 TL"]
    for idx, (text_line, is_bold) in enumerate(lines[:54]):
        font = "/F2 9.5 Tf" if is_bold else "/F1 9.5 Tf"
        ops.append(font)
        if idx > 0:
            ops.append("T*")
        ops.append(f"({_pdf_escape(text_line)}) Tj")
    ops.append("ET")
    stream_bytes = "\n".join(ops).encode("ascii")

    objects = [
        b"1 0 obj\n<< /Type /Catalog /Pages 2 0 R >>\nendobj\n",
        b"2 0 obj\n<< /Type /Pages /Kids [3 0 R] /Count 1 >>\nendobj\n",
        b"3 0 obj\n<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Resources << /Font << /F1 4 0 R /F2 5 0 R >> >> /Contents 6 0 R >>\nendobj\n",
        b"4 0 obj\n<< /Type /Font /Subtype /Type1 /BaseFont /Courier >>\nendobj\n",
        b"5 0 obj\n<< /Type /Font /Subtype /Type1 /BaseFont /Courier-Bold >>\nendobj\n",
        f"6 0 obj\n<< /Length {len(stream_bytes)} >>\nstream\n".encode("ascii") + stream_bytes + b"\nendstream\nendobj\n",
    ]

    pdf = bytearray(b"%PDF-1.4\n")
    offsets = [0]
    for obj in objects:
        offsets.append(len(pdf))
        pdf.extend(obj)
    xref_start = len(pdf)
    pdf.extend(f"xref\n0 {len(offsets)}\n".encode("ascii"))
    pdf.extend(b"0000000000 65535 f \n")
    for off in offsets[1:]:
        pdf.extend(f"{off:010d} 00000 n \n".encode("ascii"))
    pdf.extend(
        f"trailer\n<< /Size {len(offsets)} /Root 1 0 R >>\nstartxref\n{xref_start}\n%%EOF\n".encode("ascii")
    )
    return bytes(pdf)

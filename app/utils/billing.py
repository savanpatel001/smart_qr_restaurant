from decimal import Decimal, ROUND_HALF_UP

ALLOWED_STATUS_TRANSITIONS = {
    "Pending": {"Preparing", "Cancelled"},
    "Preparing": {"Ready", "Cancelled"},
    "Ready": {"Completed"},
    "Completed": set(),
    "Cancelled": set(),
}

ALLOWED_TABLE_STATUSES = {"Available", "Occupied", "Reserved"}
ALLOWED_PAYMENT_METHODS = {"counter_cash", "counter_card", "gateway", "upi", "upi_intent", "razorpay_upi"}


def quantize_money(amount: Decimal) -> Decimal:
    return amount.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def calculate_order_totals(line_totals: list[Decimal], tax_rate: Decimal, service_rate: Decimal) -> dict:
    """Compute authoritative subtotal, tax, service charge, and total using Decimal."""
    subtotal = sum(line_totals, Decimal("0.00"))
    subtotal = quantize_money(subtotal)
    tax_amount = quantize_money(subtotal * Decimal(str(tax_rate)))
    service_charge = quantize_money(subtotal * Decimal(str(service_rate)))
    total_amount = quantize_money(subtotal + tax_amount + service_charge)
    return {
        "subtotal": subtotal,
        "tax_amount": tax_amount,
        "service_charge": service_charge,
        "total_amount": total_amount,
    }


def is_valid_status_transition(current_status: str, next_status: str) -> bool:
    return next_status in ALLOWED_STATUS_TRANSITIONS.get(current_status, set())

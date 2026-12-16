from flask import Blueprint, jsonify, render_template
from app.extensions import db
from app.models import BillRequest, WaiterCall
from app.services import get_kds_orders, get_restaurant_display_dict
from app.utils.auth import get_current_staff, get_staff_restaurant, kitchen_required

kitchen_bp = Blueprint("kitchen", __name__)


@kitchen_bp.route("/kitchen")
@kitchen_required
def dashboard():
    restaurant = get_staff_restaurant()
    staff = get_current_staff()
    orders = []
    waiter_calls = []
    bill_requests = []
    if restaurant:
        orders = get_kds_orders(restaurant.id)
        waiter_calls = (
            WaiterCall.query.filter(
                WaiterCall.restaurant_id == restaurant.id,
                WaiterCall.status.in_(["Open", "Assigned", "Accepted", "In Progress"]),
            )
            .order_by(WaiterCall.created_at.desc())
            .all()
        )
        bill_requests = (
            BillRequest.query.filter_by(restaurant_id=restaurant.id, status="Open")
            .order_by(BillRequest.created_at.desc())
            .all()
        )

    sound_enabled = bool(
        (restaurant.sound_alerts_enabled if restaurant else True)
        and (staff.sound_alerts_enabled if staff else True)
    )
    tz_name = (getattr(restaurant, "timezone", None) or "Asia/Kolkata") if restaurant else "Asia/Kolkata"
    return render_template(
        "kitchen/dashboard.html",
        restaurant=get_restaurant_display_dict(restaurant),
        orders=orders,
        waiter_calls=waiter_calls,
        bill_requests=bill_requests,
        sound_enabled=sound_enabled,
        tz_name=tz_name,
        active_page="kitchen",
    )


@kitchen_bp.route("/kitchen/api/sound", methods=["POST"])
@kitchen_required
def api_toggle_kitchen_sound():
    staff = get_current_staff()
    if staff is None:
        return jsonify({"sound_enabled": False}), 401
    staff.sound_alerts_enabled = not bool(staff.sound_alerts_enabled)
    db.session.commit()
    return jsonify({"sound_enabled": bool(staff.sound_alerts_enabled)}), 200

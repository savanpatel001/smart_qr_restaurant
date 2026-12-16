"""Real-time Socket.IO event handlers and restaurant-scoped room broadcasters."""

from flask_socketio import join_room
from app.extensions import socketio
from app.i18n import t, translate_waiter_reason
from app.utils.auth import get_current_staff
from app.utils.timezone import utc_to_local


def _local_time_str(dt, fmt: str = "%I:%M %p") -> str:
    local_dt = utc_to_local(dt)
    return local_dt.strftime(fmt) if local_dt else ""


def waiter_room(restaurant_id: int) -> str:
    return f"restaurant:{int(restaurant_id)}:waiters"


def manager_room(restaurant_id: int) -> str:
    return f"restaurant:{int(restaurant_id)}:managers"


def kitchen_room(restaurant_id: int) -> str:
    return f"restaurant:{int(restaurant_id)}:kitchen"


def _is_waiter_or_manager(staff) -> bool:
    return bool(staff is not None and (staff.is_manager or (staff.role or "").lower() == "waiter"))


def _is_kitchen_or_manager(staff) -> bool:
    return bool(staff is not None and (staff.is_manager or (staff.role or "").lower() == "kitchen"))


def _handle_socket_connect(auth=None):
    """Authenticate Socket.IO connections strictly using server session + waiter/manager role."""
    staff = get_current_staff()
    if not _is_waiter_or_manager(staff):
        return False
    join_room(waiter_room(staff.restaurant_id))
    if staff.is_manager:
        join_room(manager_room(staff.restaurant_id))
    return True


def _handle_kitchen_connect(auth=None):
    """Authenticate Kitchen Socket.IO namespace strictly for kitchen or manager staff."""
    staff = get_current_staff()
    if not _is_kitchen_or_manager(staff):
        return False
    join_room(kitchen_room(staff.restaurant_id), namespace="/kitchen")
    return True


def _handle_join_waiter_desk(_data=None):
    staff = get_current_staff()
    if not _is_waiter_or_manager(staff):
        return {"ok": False, "error": "Unauthorized"}
    join_room(waiter_room(staff.restaurant_id))
    return {"ok": True, "room": waiter_room(staff.restaurant_id)}


def _handle_join_manager_center(_data=None):
    staff = get_current_staff()
    if staff is None or not staff.is_manager:
        return {"ok": False, "error": "Unauthorized"}
    join_room(manager_room(staff.restaurant_id))
    return {"ok": True, "room": manager_room(staff.restaurant_id)}


def _handle_join_kitchen_display(_data=None):
    staff = get_current_staff()
    if not _is_kitchen_or_manager(staff):
        return {"ok": False, "error": "Unauthorized"}
    join_room(kitchen_room(staff.restaurant_id), namespace="/kitchen")
    return {"ok": True, "room": kitchen_room(staff.restaurant_id)}


def register_realtime_handlers(sio=socketio) -> None:
    """Attach Socket.IO handlers idempotently prior to socketio.init_app(app)."""
    sio.on_event("connect", _handle_socket_connect)
    sio.on_event("join_waiter_desk", _handle_join_waiter_desk)
    sio.on_event("join_manager_center", _handle_join_manager_center)
    sio.on_event("connect", _handle_kitchen_connect, namespace="/kitchen")
    sio.on_event("join_kitchen_display", _handle_join_kitchen_display, namespace="/kitchen")


def serialize_waiter_call(call, lang: str = "en") -> dict:
    """Serialize WaiterCall safely without exposing customer private PII."""
    return {
        "id": call.id,
        "kind": "waiter_call",
        "restaurant_id": call.restaurant_id,
        "table_number": call.table.table_number if call.table else "",
        "request_type": "waiter_call",
        "reason": call.reason,
        "reason_label": translate_waiter_reason(call.reason, lang=lang),
        "note": call.note or "",
        "status": call.status,
        "assigned_staff_id": call.assigned_staff_id,
        "assigned_staff_name": call.assigned_staff.full_name if call.assigned_staff else "",
        "created_at": call.created_at.isoformat() + "Z" if call.created_at else "",
        "time": _local_time_str(call.created_at),
    }


def serialize_bill_request(bill_req) -> dict:
    return {
        "id": bill_req.id,
        "kind": "bill_request",
        "restaurant_id": bill_req.restaurant_id,
        "table_number": bill_req.table.table_number if bill_req.table else "",
        "order_code": bill_req.order.order_code if bill_req.order else "",
        "request_type": "bill_request",
        "payment_preference": bill_req.payment_preference,
        "note": bill_req.note or "",
        "status": bill_req.status,
        "created_at": bill_req.created_at.isoformat() + "Z" if bill_req.created_at else "",
        "time": _local_time_str(bill_req.created_at),
    }


def serialize_customer_request_for_staff(req_obj) -> dict:
    """Serialize CustomerRequest for authorized waiter/manager channels (never exposes internal_note)."""
    return {
        "id": req_obj.id,
        "kind": "customer_request",
        "request_code": req_obj.request_code,
        "restaurant_id": req_obj.restaurant_id,
        "table_number": req_obj.table.table_number if req_obj.table else "",
        "request_type": req_obj.request_type,
        "subject": req_obj.subject,
        "message": req_obj.message,
        "priority": req_obj.priority,
        "status": req_obj.status,
        "assigned_staff_id": req_obj.assigned_staff_id,
        "assigned_staff_name": req_obj.assigned_staff.full_name if req_obj.assigned_staff else "",
        "customer_reply": req_obj.customer_reply or "",
        "created_at": req_obj.created_at.isoformat() + "Z" if req_obj.created_at else "",
        "time": _local_time_str(req_obj.created_at),
    }


def serialize_kitchen_order(order, lang: str = "en") -> dict:
    """Serialize an Order cleanly for Kitchen Display System without exposing phone/email PII."""
    return {
        "id": order.id,
        "order_code": order.order_code,
        "restaurant_id": order.restaurant_id,
        "table_number": order.table.table_number if order.table else "",
        "customer_name": order.customer_name,
        "status": order.status,
        "status_label": t(f"status.{order.status}", lang=lang),
        "notes": order.notes or "",
        "placed_at": _local_time_str(order.created_at),
        "created_at": order.created_at.isoformat() + "Z" if order.created_at else "",
        "items": [
            {
                "name": i.food_item.localized_name(lang) if i.food_item else i.item_name_snapshot,
                "quantity": i.quantity,
                "addons_text": i.addons_text or "",
                "special_note": i.special_note or "",
            }
            for i in order.items
        ],
    }


def emit_manager_dashboard_update(restaurant_id: int, event_kind: str = "refresh", payload: dict | None = None) -> None:
    """Push real-time dashboard refresh ping to authorized manager rooms for a restaurant."""
    try:
        data = dict(payload or {})
        data.setdefault("event_kind", event_kind)
        data.setdefault("restaurant_id", int(restaurant_id))
        socketio.emit("manager_dashboard_update", data, to=manager_room(restaurant_id))
    except Exception:
        pass


def emit_new_waiter_request(restaurant_id: int, payload: dict, include_manager_notif: bool = True) -> None:
    """Broadcast newly committed waiter/bill/customer request strictly to restaurant rooms."""
    try:
        socketio.emit("new_waiter_request", payload, to=waiter_room(restaurant_id))
        socketio.emit("new_waiter_request", payload, to=manager_room(restaurant_id))
        if include_manager_notif:
            socketio.emit("manager_notification", payload, to=manager_room(restaurant_id))
        socketio.emit("manager_dashboard_update", {"event_kind": payload.get("kind", "request"), **payload}, to=manager_room(restaurant_id))
        socketio.emit("kitchen_feed_refresh", {"kind": payload.get("kind", "")}, to=kitchen_room(restaurant_id), namespace="/kitchen")
    except Exception:
        pass


def emit_waiter_request_status_updated(restaurant_id: int, payload: dict) -> None:
    """Broadcast request status transition strictly to restaurant rooms."""
    try:
        socketio.emit("waiter_request_status_updated", payload, to=waiter_room(restaurant_id))
        socketio.emit("waiter_request_status_updated", payload, to=manager_room(restaurant_id))
        socketio.emit("manager_dashboard_update", {"event_kind": "request_status", **payload}, to=manager_room(restaurant_id))
        socketio.emit("kitchen_feed_refresh", {"kind": payload.get("kind", "")}, to=kitchen_room(restaurant_id), namespace="/kitchen")
    except Exception:
        pass


def emit_new_kitchen_order(restaurant_id: int, payload: dict) -> None:
    """Broadcast new customer order to KDS (/kitchen) and Manager Control Center."""
    try:
        socketio.emit("new_kitchen_order", payload, to=kitchen_room(restaurant_id), namespace="/kitchen")
        socketio.emit("manager_notification", payload, to=manager_room(restaurant_id))
        socketio.emit("manager_dashboard_update", {"event_kind": "new_order", **payload}, to=manager_room(restaurant_id))
    except Exception:
        pass


def emit_kitchen_order_status_updated(restaurant_id: int, payload: dict) -> None:
    """Broadcast order status transition across all KDS screens and Manager Control Center."""
    try:
        socketio.emit("kitchen_order_status_updated", payload, to=kitchen_room(restaurant_id), namespace="/kitchen")
        socketio.emit("manager_notification", payload, to=manager_room(restaurant_id))
        socketio.emit("manager_dashboard_update", {"event_kind": "order_status", **payload}, to=manager_room(restaurant_id))
    except Exception:
        pass

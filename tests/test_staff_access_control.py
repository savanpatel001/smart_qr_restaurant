from datetime import timedelta
import time

import pytest

from config import TestingConfig
from app import create_app
from app.extensions import db
from app.models import Admin, AuditLog, Restaurant, StaffLoginHistory


@pytest.fixture()
def staff_auth_app(tmp_path):
    class StaffAuthConfig(TestingConfig):
        QR_FOLDER = str(tmp_path / "qrcodes")
        UPLOAD_FOLDER = str(tmp_path / "uploads")
        SQLALCHEMY_DATABASE_URI = f"sqlite:///{(tmp_path / 'staff_auth_test.db').as_posix()}"
        WTF_CSRF_ENABLED = False
        LOGIN_MAX_ATTEMPTS = 5
        PERMANENT_SESSION_LIFETIME = timedelta(hours=8)
        SESSION_IDLE_TIMEOUT_SECONDS = 3600

    app = create_app(StaffAuthConfig)
    with app.app_context():
        db.create_all()
        rest_a = Restaurant(name="DineFlow Venue A", is_active=True)
        rest_b = Restaurant(name="DineFlow Venue B", is_active=True)
        db.session.add_all([rest_a, rest_b])
        db.session.flush()

        mgr_a = Admin(
            restaurant_id=rest_a.id,
            username="mgr_a",
            email="mgra@dineflow.local",
            full_name="Manager Alpha",
            role="manager",
            is_active=True,
        )
        mgr_a.set_password("ManagerAlpha!99")

        mgr_b = Admin(
            restaurant_id=rest_b.id,
            username="mgr_b",
            email="mgrb@dineflow.local",
            full_name="Manager Beta",
            role="manager",
            is_active=True,
        )
        mgr_b.set_password("ManagerBeta!99")

        db.session.add_all([mgr_a, mgr_b])
        db.session.commit()

    yield app

    with app.app_context():
        db.session.remove()
        db.engine.dispose()


def _login(client, url: str, username: str, password: str, follow_redirects: bool = False):
    return client.post(
        url,
        data={"username": username, "password": password},
        follow_redirects=follow_redirects,
    )


def test_manager_staff_lifecycle_password_reset_force_change_and_deactivation(staff_auth_app):
    mgr_client = staff_auth_app.test_client()
    waiter_client = staff_auth_app.test_client()

    # 1. Manager logs in to private Manager Portal
    assert _login(mgr_client, "/manager/login", "mgr_a", "ManagerAlpha!99").status_code == 302

    # Manager creates a Waiter account with initial password
    create_res = mgr_client.post(
        "/manager/staff/create",
        data={
            "full_name": "Karan Mehta",
            "username": "waiter_karan",
            "email": "karan@dineflow.local",
            "role": "waiter",
            "password": "InitWaiter!12",
            "must_change_password": "",
            "is_active": "true",
        },
        follow_redirects=True,
    )
    assert create_res.status_code == 200
    page_html = create_res.get_data(as_text=True)
    assert "Staff &amp; Access Management" in page_html
    assert "waiter_karan" in page_html
    assert "InitWaiter!12" not in page_html  # Never expose/echo passwords in UI

    # Duplicate username blocked
    dup_res = mgr_client.post(
        "/manager/staff/create",
        data={
            "full_name": "Duplicate User",
            "username": "waiter_karan",
            "email": "other@dineflow.local",
            "role": "waiter",
            "password": "InitWaiter!12",
            "is_active": "true",
        },
        follow_redirects=True,
    )
    assert "already registered" in dup_res.get_data(as_text=True).lower()
    with staff_auth_app.app_context():
        assert Admin.query.filter_by(username="waiter_karan").count() == 1

    with staff_auth_app.app_context():
        karan = Admin.query.filter_by(username="waiter_karan").first()
        assert karan is not None
        assert karan.password_hash != "InitWaiter!12"
        assert karan.role == "waiter"
        karan_id = karan.id

    # 2. Waiter logs in successfully on Waiter Login Portal -> lands on /waiter
    w_login = _login(waiter_client, "/waiter/login", "waiter_karan", "InitWaiter!12")
    assert w_login.status_code == 302 and "/waiter" in w_login.location
    assert waiter_client.get("/waiter/dashboard").status_code == 200

    # 3. Manager resets waiter password (force change checked)
    reset_res = mgr_client.post(
        f"/manager/staff/{karan_id}/reset-password",
        data={"new_password": "TempReset!99", "force_change": "true"},
        follow_redirects=True,
    )
    assert reset_res.status_code == 200
    assert "STAFF_PASSWORD_RESET" in reset_res.get_data(as_text=True)

    # Active waiter session is immediately invalidated (session_version rotated)
    kicked_res = waiter_client.get("/waiter/dashboard", follow_redirects=False)
    assert kicked_res.status_code == 302 and "/waiter/login" in kicked_res.location

    # Old password no longer works
    old_pwd_res = _login(waiter_client, "/waiter/login", "waiter_karan", "InitWaiter!12")
    assert old_pwd_res.status_code == 200
    assert waiter_client.get("/waiter/dashboard", follow_redirects=False).status_code == 302

    # Temporary password works -> forces password change before accessing Waiter Desk
    temp_login = _login(waiter_client, "/waiter/login", "waiter_karan", "TempReset!99")
    assert temp_login.status_code == 302 and "/staff/change-password" in temp_login.location
    assert waiter_client.get("/waiter/dashboard", follow_redirects=False).status_code == 302
    assert waiter_client.get("/waiter/api/feed").status_code == 403

    # Waiter completes mandatory password change
    cp_res = waiter_client.post(
        "/staff/change-password",
        data={
            "current_password": "TempReset!99",
            "new_password": "KaranFinal!2026",
            "confirm_password": "KaranFinal!2026",
        },
        follow_redirects=False,
    )
    assert cp_res.status_code == 302 and "/waiter" in cp_res.location
    assert waiter_client.get("/waiter/dashboard").status_code == 200

    # 4. Manager revokes waiter sessions explicitly -> active session kicked out
    rev_res = mgr_client.post(f"/manager/staff/{karan_id}/revoke-sessions", follow_redirects=True)
    assert rev_res.status_code == 200
    assert waiter_client.get("/waiter/api/feed").status_code == 401

    # Re-login with updated final password succeeds
    re_login = _login(waiter_client, "/waiter/login", "waiter_karan", "KaranFinal!2026")
    assert re_login.status_code == 302 and "/waiter" in re_login.location
    assert waiter_client.get("/waiter/api/feed").status_code == 200

    # 5. Manager deactivates waiter -> kicked out & cannot log back in
    tog_res = mgr_client.post(f"/manager/staff/{karan_id}/toggle", follow_redirects=True)
    assert tog_res.status_code == 200
    assert waiter_client.get("/waiter/api/feed").status_code == 401

    blocked_login = _login(waiter_client, "/waiter/login", "waiter_karan", "KaranFinal!2026")
    assert blocked_login.status_code == 200
    assert waiter_client.get("/waiter/dashboard", follow_redirects=False).status_code == 302

    with staff_auth_app.app_context():
        hist = StaffLoginHistory.query.filter_by(username_attempted="waiter_karan", failure_reason="account_disabled").first()
        assert hist is not None
        audit_actions = {
            a.action for a in AuditLog.query.filter_by(target_id="waiter_karan").all()
        }
        assert {"STAFF_CREATED", "STAFF_PASSWORD_RESET", "STAFF_SESSIONS_REVOKED", "STAFF_TOGGLED"}.issubset(audit_actions)


def test_role_isolation_kitchen_waiter_manager_and_session_expiry(staff_auth_app):
    mgr_a = staff_auth_app.test_client()
    mgr_b = staff_auth_app.test_client()
    kit_client = staff_auth_app.test_client()
    waiter_client = staff_auth_app.test_client()

    assert _login(mgr_a, "/manager/login", "mgr_a", "ManagerAlpha!99").status_code == 302
    assert _login(mgr_b, "/manager/login", "mgr_b", "ManagerBeta!99").status_code == 302

    # Manager A creates Kitchen Chef & Waiter + Edit Details check + Auto-generate check
    mgr_a.post(
        "/manager/staff/create",
        data={
            "full_name": "Chef Vikram",
            "username": "chef_vikram",
            "email": "vikram@dineflow.local",
            "role": "kitchen",
            "password": "ChefVikram!88",
            "must_change_password": "",
            "is_active": "true",
        },
        follow_redirects=True,
    )
    create_auto = mgr_a.post(
        "/manager/staff/create",
        data={
            "full_name": "Waiter Neha",
            "username": "waiter_neha",
            "email": "neha@dineflow.local",
            "role": "waiter",
            "auto_generate": "true",
            "is_active": "true",
        },
        follow_redirects=True,
    )
    assert "One-time setup password for @waiter_neha" in create_auto.get_data(as_text=True)

    # Give Waiter Neha a known password without force change for direct portal checks
    with staff_auth_app.app_context():
        vikram = Admin.query.filter_by(username="chef_vikram").first()
        neha = Admin.query.filter_by(username="waiter_neha").first()
        assert neha.must_change_password is True
        neha.set_password("WaiterNeha!88")
        neha.must_change_password = False
        db.session.commit()
        vikram_id = vikram.id
        neha_id = neha.id

    # Edit staff details cleanly (name updated + audit logged)
    edit_res = mgr_a.post(
        f"/manager/staff/{neha_id}/edit",
        data={"full_name": "Neha Sharma", "email": "neha.s@dineflow.local", "role": "waiter"},
        follow_redirects=True,
    )
    assert "Neha Sharma" in edit_res.get_data(as_text=True)

    # Multi-tenant isolation: Manager B cannot see, edit, toggle, or reset Restaurant A staff
    assert mgr_b.post(f"/manager/staff/{neha_id}/toggle").status_code == 404
    assert mgr_b.post(f"/manager/staff/{neha_id}/edit", data={"full_name": "Hack", "email": "h@h.io", "role": "manager"}).status_code == 404
    assert mgr_b.post(f"/manager/staff/{neha_id}/reset-password", data={"new_password": "HackPass!99"}).status_code == 404
    assert "chef_vikram" not in mgr_b.get("/manager/staff").get_data(as_text=True)

    # Search & Role filtering in Manager A portal (check staff table section cleanly)
    filtered_kit = mgr_a.get("/manager/staff?role=kitchen&status=active&q=vikram").get_data(as_text=True)
    staff_table_section = filtered_kit.split("Staff Name / Username", 1)[1].split("Password &amp; Credential Reset History", 1)[0]
    assert "chef_vikram" in staff_table_section
    assert "waiter_neha" not in staff_table_section

    # Kitchen staff CANNOT log into Waiter or Manager portals
    assert _login(kit_client, "/waiter/login", "chef_vikram", "ChefVikram!88").status_code == 200
    assert kit_client.get("/waiter/dashboard", follow_redirects=False).status_code == 302
    assert _login(kit_client, "/manager/login", "chef_vikram", "ChefVikram!88").status_code == 200
    assert kit_client.get("/manager/staff", follow_redirects=False).status_code == 302

    # Kitchen staff logs into /kitchen/login -> accesses /kitchen -> blocked from waiter & manager routes
    k_ok = _login(kit_client, "/kitchen/login", "chef_vikram", "ChefVikram!88")
    assert k_ok.status_code == 302 and "/kitchen" in k_ok.location
    assert kit_client.get("/kitchen").status_code == 200
    assert kit_client.get("/waiter/dashboard").status_code == 403
    assert kit_client.get("/waiter/api/feed").status_code == 403
    assert kit_client.get("/manager/staff").status_code == 403
    assert kit_client.get("/manager/api/notifications").status_code == 403
    assert kit_client.get("/admin/dashboard").status_code == 302  # redirected away from admin

    # Kitchen staff cannot escalate their own permissions
    assert kit_client.post(f"/manager/access-control/{vikram_id}/permissions", data={"role": "manager"}).status_code == 403

    # Waiter CANNOT log into Kitchen or Manager portals
    assert _login(waiter_client, "/kitchen/login", "waiter_neha", "WaiterNeha!88").status_code == 200
    assert _login(waiter_client, "/manager/login", "waiter_neha", "WaiterNeha!88").status_code == 200

    # Waiter logs into /waiter/login -> accesses /waiter/dashboard -> blocked from kitchen & manager APIs
    w_ok = _login(waiter_client, "/waiter/login", "waiter_neha", "WaiterNeha!88")
    assert w_ok.status_code == 302 and "/waiter" in w_ok.location
    assert waiter_client.get("/waiter/dashboard").status_code == 200
    assert waiter_client.get("/kitchen").status_code == 403
    assert waiter_client.get("/api/kitchen/orders").status_code == 403
    assert waiter_client.get("/manager/staff").status_code == 403
    assert waiter_client.get("/manager/api/notifications").status_code == 403
    assert waiter_client.post(
        "/manager/staff/create",
        data={"full_name": "Rogue", "username": "rogue1", "email": "r@r.io", "role": "manager", "password": "RoguePass!99"},
    ).status_code == 403

    # Server-side session idle expiration auto-logs out staff
    with waiter_client.session_transaction() as sess:
        sess["staff_last_seen"] = int(time.time()) - 7200  # 2h idle > 1h limit
    assert waiter_client.get("/waiter/api/feed").status_code == 401


def test_centralized_argon2id_username_change_and_no_self_password_reset(staff_auth_app):
    mgr_client = staff_auth_app.test_client()
    waiter_client = staff_auth_app.test_client()
    kit_client = staff_auth_app.test_client()
    customer_client = staff_auth_app.test_client()

    # Separate login interfaces render distinct portal identities backed by central auth DB
    k_page = kit_client.get("/kitchen/login")
    w_page = waiter_client.get("/waiter/login")
    m_page = mgr_client.get("/manager/login")
    assert k_page.status_code == 200 and "Kitchen KDS Portal" in k_page.get_data(as_text=True)
    assert w_page.status_code == 200 and "Waiter Floor Desk Portal" in w_page.get_data(as_text=True)
    assert m_page.status_code == 200 and "/manager/login" in m_page.get_data(as_text=True)

    # Unauthenticated / Customer sessions are blocked from all Manager, Kitchen, and Waiter routes & APIs
    assert customer_client.get("/manager/dashboard").status_code == 302
    assert customer_client.get("/manager/staff").status_code == 302
    assert customer_client.get("/manager/access-control").status_code == 302
    assert customer_client.get("/manager/api/notifications").status_code == 401
    assert customer_client.get("/kitchen").status_code == 302
    assert customer_client.get("/waiter/dashboard").status_code == 302

    # Manager logs in and creates Waiter & Kitchen accounts -> verify Argon2id hash stored (never plaintext)
    assert _login(mgr_client, "/manager/login", "mgr_a", "ManagerAlpha!99").status_code == 302
    mgr_dash = mgr_client.get("/manager/dashboard")
    assert mgr_dash.status_code == 200
    assert "Staff &amp; Access Management" in mgr_dash.get_data(as_text=True)

    mgr_client.post(
        "/manager/staff/create",
        data={
            "full_name": "Arjun Nair",
            "username": "waiter_arjun",
            "email": "arjun@dineflow.local",
            "role": "waiter",
            "password": "WaiterArjun!11",
            "must_change_password": "",
            "is_active": "true",
        },
        follow_redirects=True,
    )
    mgr_client.post(
        "/manager/staff/create",
        data={
            "full_name": "Chef Meera",
            "username": "chef_meera",
            "email": "meera@dineflow.local",
            "role": "kitchen",
            "password": "ChefMeera!11",
            "must_change_password": "",
            "is_active": "true",
        },
        follow_redirects=True,
    )

    with staff_auth_app.app_context():
        arjun = Admin.query.filter_by(username="waiter_arjun").first()
        meera = Admin.query.filter_by(username="chef_meera").first()
        assert arjun is not None and arjun.password_hash.startswith("$argon2id$")
        assert meera is not None and meera.password_hash.startswith("$argon2id$")
        arjun_id = arjun.id

    # Waiter & Kitchen log in cleanly, dashboards do NOT offer independent password change links
    assert _login(waiter_client, "/waiter/login", "waiter_arjun", "WaiterArjun!11").status_code == 302
    waiter_html = waiter_client.get("/waiter/dashboard").get_data(as_text=True)
    assert "/staff/change-password" not in waiter_html

    assert _login(kit_client, "/kitchen/login", "chef_meera", "ChefMeera!11").status_code == 302
    kit_html = kit_client.get("/kitchen").get_data(as_text=True)
    assert "/staff/change-password" not in kit_html

    # Waiter & Kitchen are blocked (403) from self-initiated /staff/change-password unless Manager forced rotation
    assert waiter_client.get("/staff/change-password").status_code == 403
    assert waiter_client.post(
        "/staff/change-password",
        data={"current_password": "WaiterArjun!11", "new_password": "SelfHack!999", "confirm_password": "SelfHack!999"},
    ).status_code == 403
    assert kit_client.post(
        "/staff/change-password",
        data={"current_password": "ChefMeera!11", "new_password": "SelfHack!999", "confirm_password": "SelfHack!999"},
    ).status_code == 403

    # Manager changes Waiter's username -> revokes active session, old username fails, new username succeeds
    rename_res = mgr_client.post(
        f"/manager/staff/{arjun_id}/edit",
        data={
            "full_name": "Arjun Nair",
            "username": "waiter_arjun_v2",
            "email": "arjun@dineflow.local",
            "role": "waiter",
        },
        follow_redirects=True,
    )
    assert rename_res.status_code == 200
    assert "waiter_arjun_v2" in rename_res.get_data(as_text=True)
    assert waiter_client.get("/waiter/api/feed").status_code == 401
    assert _login(waiter_client, "/waiter/login", "waiter_arjun", "WaiterArjun!11").status_code == 200
    assert waiter_client.get("/waiter/dashboard", follow_redirects=False).status_code == 302
    assert _login(waiter_client, "/waiter/login", "waiter_arjun_v2", "WaiterArjun!11").status_code == 302
    assert waiter_client.get("/waiter/dashboard").status_code == 200

    # Manager forces password change on existing account -> revokes session and requires rotation on next login
    force_res = mgr_client.post(f"/manager/staff/{arjun_id}/force-password-change", follow_redirects=True)
    assert force_res.status_code == 200
    assert waiter_client.get("/waiter/api/feed").status_code == 401
    relogin = _login(waiter_client, "/waiter/login", "waiter_arjun_v2", "WaiterArjun!11")
    assert relogin.status_code == 302 and "/staff/change-password" in relogin.location

    # Staff completes Manager-enforced password change -> succeeds & Argon2id hash updated
    ok_rotate = waiter_client.post(
        "/staff/change-password",
        data={
            "current_password": "WaiterArjun!11",
            "new_password": "ArjunRotated!2026",
            "confirm_password": "ArjunRotated!2026",
        },
        follow_redirects=False,
    )
    assert ok_rotate.status_code == 302 and "/waiter" in ok_rotate.location
    assert waiter_client.get("/waiter/dashboard").status_code == 200
    with staff_auth_app.app_context():
        arjun_after = db.session.get(Admin, arjun_id)
        assert arjun_after.password_hash.startswith("$argon2id$")
        assert arjun_after.must_change_password is False
        assert AuditLog.query.filter_by(action="STAFF_FORCE_PASSWORD_CHANGE", target_id="waiter_arjun_v2").first() is not None
        rename_audit = AuditLog.query.filter_by(action="STAFF_UPDATED", target_id="waiter_arjun_v2").first()
        assert rename_audit is not None and "waiter_arjun" in (rename_audit.details_json or "")

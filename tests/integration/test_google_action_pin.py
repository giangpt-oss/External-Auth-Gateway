"""Only synthetic identities, a temporary ledger and a counted provider."""
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

from app.config import Settings
from app.main import create_app
from app.models import GoogleConnection, GoogleAccountSelection, TelegramConnection, User
from app.workspace.selection_manager import current_account_pin


@pytest.fixture
def gateway(tmp_path):
    app = create_app(Settings(APP_ENV="test", DATABASE_URL=f"sqlite:///{tmp_path / 'pin.db'}",
                              AGENT_TO_GATEWAY_SECRET="a" * 40, GATEWAY_TO_AGENT_SECRET="b" * 40))
    with app.state.session_factory.begin() as db:
        db.add(User(id=1, tenant="example.test", database="test", odoo_uid=2, login="test", name="Test", active=True))
        db.flush()
        db.add(TelegramConnection(user_id=1, telegram_user_id=7, private_chat_id=7, binding_id="link", status="connected"))
        for account in (11, 12):
            db.add(GoogleConnection(id=account, user_id=1, google_sub=str(account), email=f"{account}@example.test",
                                    expires_at=datetime(2030, 1, 1), encrypted_access_token="fake",
                                    scopes="https://www.googleapis.com/auth/gmail.send", status="connected"))
        db.flush()
        db.add(GoogleAccountSelection(user_id=1, active_account_id=11, selection_version=3))

    calls = []

    def provider(**kwargs):
        calls.append(current_account_pin(kwargs["user_id"]))
        return {"id": "private-A"}

    with patch("app.internal.routes._verify_odoo_account"), \
         patch("app.odoo.service.OdooService.compute_permissions", return_value=["gmail.send", "calendar.write", "workspace.gmail.write"]) as permissions, \
         patch("app.internal.routes._get_google_client", return_value=SimpleNamespace(
             send_email=provider, create_calendar_event=provider, update_calendar_event=provider)):
        client = TestClient(app, headers={"Authorization": "Bearer " + "a" * 40})
        yield client, app.state.session_factory, calls, permissions


URL = "/internal/v1/users/1/actions"
BINDING = dict(telegram_user_id=7, chat_id=7, telegram_binding_id="link")
PIN = dict(google_account_id=11, google_selection_version=3)
ARGS = {"to": "test@example.test", "subject": "subject", "body": "body", "summary": "event",
        "start_time": "2030-01-01T00:00Z", "end_time": "2030-01-01T01:00Z", "event_id": "event"}


@pytest.mark.parametrize("action", ["gmail.send", "calendar.create", "calendar.update"])
@pytest.mark.parametrize("pin", [{}, {"google_account_id": 11}, {**PIN, "google_account_id": 12},
                                 {**PIN, "google_selection_version": 1}])
def test_missing_or_stale_pin_never_dispatches(gateway, pin, action):
    client, _, calls, _ = gateway
    response = client.post(URL, json={**BINDING, **pin, "operation_id": "op", "action": action, "arguments": ARGS})
    assert calls == []
    assert response.json()["status"] == "ACCOUNT_CHANGED"


def test_completed_replay_is_status_only_and_rechecks_permissions(gateway):
    client, sessions, calls, permissions = gateway
    payload = {**BINDING, **PIN, "operation_id": "op", "action": "gmail.send", "arguments": ARGS}
    assert client.post(URL, json=payload).json()["status"] == "completed"
    assert client.post(URL, json=payload).json() == {"status": "completed"}
    assert "private-A" not in client.get(URL + "/op", params=BINDING).text
    permissions.return_value = []
    assert client.post(URL, json=payload).json()["status"] == "PERMISSION_DENIED"
    permissions.return_value = ["gmail.send"]
    with sessions.begin() as db:
        db.query(GoogleAccountSelection).update({"active_account_id": 12, "selection_version": 4})
    assert client.post(URL, json=payload).json()["status"] == "ACCOUNT_CHANGED"
    assert "private-A" not in client.get(URL + "/op", params=BINDING).text
    assert [(p.account_id, p.selection_version) for p in calls] == [(11, 3)]


def test_disconnected_account_rejected(gateway):
    client, sessions, calls, _ = gateway
    with sessions.begin() as db:
        db.query(GoogleConnection).filter_by(id=11).update({"status": "disconnected"})
    result = client.post(URL, json={**BINDING, **PIN, "operation_id": "op", "action": "gmail.send", "arguments": ARGS})
    assert calls == []
    assert result.json()["status"] == "NOT_CONNECTED"


def test_p04_account_switch_portal_reload_oauth_errors_and_remove_last(tmp_path):
    """P0.4: end-to-end A1/A2 switch, Portal + Agent identity consistency, revoked A1, OAuth decline & wrong-account callback, and removing last account."""
    from datetime import UTC, timedelta
    from urllib.parse import parse_qs, urlsplit
    from cryptography.fernet import Fernet
    from app.auth.routes import get_auth_service
    from app.auth.service import AuthenticatedUser
    from app.security import encrypt_secret

    fernet_key = Fernet.generate_key().decode()
    settings = Settings(
        _env_file=None,
        APP_ENV="test",
        DATABASE_URL=f"sqlite:///{tmp_path / 'p04.db'}",
        ENCRYPTION_KEY=fernet_key,
        AGENT_TO_GATEWAY_SECRET="a" * 40,
        GATEWAY_TO_AGENT_SECRET="b" * 40,
        GOOGLE_CLIENT_ID="fake-client-id",
        GOOGLE_CLIENT_SECRET="fake-client-secret",
    )
    app = create_app(settings)
    sf = app.state.session_factory
    with sf.begin() as db:
        db.add(User(id=1, tenant="https://erp.example.test", database="company", odoo_uid=2,
                    login="user@example.test", name="User One", active=True))
        db.flush()
        db.add(TelegramConnection(user_id=1, telegram_user_id=7, private_chat_id=7,
                                  binding_id="link", status="connected"))
        for acc_id, sub, email in ((11, "sub_a1", "a1@example.test"), (12, "sub_a2", "a2@example.test")):
            db.add(GoogleConnection(
                id=acc_id, user_id=1, google_sub=sub, email=email,
                expires_at=datetime.now(UTC) + timedelta(hours=1),
                encrypted_access_token=encrypt_secret(f"tok_{acc_id}", fernet_key),
                encrypted_refresh_token=encrypt_secret(f"ref_{acc_id}", fernet_key),
                scopes="https://www.googleapis.com/auth/gmail.send",
                status="connected",
            ))
        db.flush()
        db.add(GoogleAccountSelection(user_id=1, active_account_id=11, selection_version=3, state="accepting"))

    identity_user = AuthenticatedUser(
        id=1, tenant="https://erp.example.test", database="company", odoo_uid=2,
        login="user@example.test", name="User One", partner_id=None, tz="Asia/Bangkok", active=True,
    )
    fake_auth = SimpleNamespace(
        get_user_by_session=lambda sid: (identity_user, SimpleNamespace(id=None, csrf_secret="csrf-tok")) if sid == "sess-1" else None,
        get_user_secret=lambda uid: "odoo-sec",
    )
    app.dependency_overrides[get_auth_service] = lambda: fake_auth

    calls = []

    def provider(**kwargs):
        calls.append(current_account_pin(kwargs["user_id"]))
        return {"id": "sent-ok"}

    fake_odoo_svc = SimpleNamespace(
        get_employee_profile=lambda uid, sec: {"job_title": "Sales", "department": "HQ", "manager_name": "Boss"},
        compute_permissions=lambda **kw: ["gmail.send"] if kw.get("google_status") == "connected" else [],
    )
    with patch("app.internal.routes._verify_odoo_account"), \
         patch("app.internal.dependencies._verify_odoo_account"), \
         patch("app.internal.dependencies._get_odoo_service", return_value=fake_odoo_svc), \
         patch("app.odoo.service.OdooService.compute_permissions", side_effect=lambda **kw: ["gmail.send"] if kw.get("google_status") == "connected" else []), \
         patch("app.internal.routes._get_google_client", return_value=SimpleNamespace(send_email=provider)), \
         patch("app.google.oauth.httpx.post") as mock_http_post, \
         patch("app.google.oauth.id_token.verify_oauth2_token") as mock_verify_id:
        client = TestClient(app)
        client.cookies.set("session_id", "sess-1")
        agent_hdr = {"Authorization": "Bearer " + "a" * 40}
        csrf_hdr = {"Accept": "application/json", "X-CSRF-Token": "csrf-tok"}

        # 1. Switch A1 (id=11, v=3) -> A2 (id=12) via Portal API
        sw = client.post("/connections/google/accounts/12/activate?current_version=3",
                         data={"csrf_token": "csrf-tok"}, headers=csrf_hdr)
        assert sw.status_code == 200
        assert sw.json()["status"] == "switched"
        assert sw.json()["active_account_id"] == 12
        assert sw.json()["selection_version"] == 4

        # Reload Portal + query accounts API + query Agent resolve_identity -> ALL show A2 (id=12, v=4)
        accts = client.get("/connections/google/accounts", headers={"Accept": "application/json"}).json()
        assert accts["active_account_id"] == 12
        assert accts["selection_version"] == 4
        portal_html = client.get("/").text
        assert "a2@example.test" in portal_html
        assert "Đang hoạt động" in portal_html

        id_res = client.post(
            "/internal/v1/identity/resolve",
            json={"telegram_user_id": 7, "chat_id": 7, "contract_version": 2},
            headers=agent_hdr,
        )
        assert id_res.status_code == 200
        id_data = id_res.json()
        assert id_data["google_account_id"] == 12
        assert id_data["google_account_email"] == "a2@example.test"
        assert id_data["google_selection_version"] == 4

        # Old confirmation pinned to A1 (11, 3) NEVER dispatches under A2
        stale_exec = client.post(
            URL,
            json={**BINDING, "google_account_id": 11, "google_selection_version": 3,
                  "operation_id": "op_old_a1", "action": "gmail.send", "arguments": ARGS},
            headers=agent_hdr,
        )
        assert stale_exec.json()["status"] == "ACCOUNT_CHANGED"
        assert calls == []

        # 2. Mark A1 as reconnect_required (revoked/expired) while active, verify action blocked with reconnect guidance
        with sf.begin() as db:
            db.query(GoogleConnection).filter_by(id=11).update({"status": "reconnect_required"})
            db.query(GoogleAccountSelection).filter_by(user_id=1).update({"active_account_id": 11, "selection_version": 5})

        rev_exec = client.post(
            URL,
            json={**BINDING, "google_account_id": 11, "google_selection_version": 5,
                  "operation_id": "op_revoked_a1", "action": "gmail.send", "arguments": ARGS},
            headers=agent_hdr,
        )
        assert rev_exec.json()["status"] == "RECONNECT_REQUIRED"
        assert "kết nối lại" in rev_exec.json()["message"].lower()
        assert calls == []

        # 3. Expired A1: start reconnect OAuth -> user declines consent -> redirects with error, A1 remains reconnect_required
        start_resp = client.post(
            "/connections/google/start?mode=reconnect&account_id=11",
            data={"csrf_token": "csrf-tok", "mode": "reconnect", "account_id": "11"},
            headers={"Accept": "text/html", "X-CSRF-Token": "csrf-tok"},
            follow_redirects=False,
        )
        assert start_resp.status_code == 303
        auth_url = start_resp.headers["location"]
        auth_qs = parse_qs(urlsplit(auth_url).query)
        state_tok = auth_qs["state"][0]

        decline = client.get("/oauth/google/callback?error=access_denied", follow_redirects=False)
        assert decline.status_code == 303
        assert "google_access_denied" in decline.headers["location"]

        # 4. Reconnect OAuth callback with WRONG Google account -> MUST reject & redirect cleanly (no 500 UnicodeEncodeError!)
        mock_http_post.return_value = SimpleNamespace(
            status_code=200,
            json=lambda: {
                "access_token": "wrong_at", "refresh_token": "wrong_rt",
                "expires_in": 3600, "id_token": "fake_id_jwt", "scope": "https://www.googleapis.com/auth/gmail.send",
            },
        )
        mock_verify_id.return_value = {
            "sub": "sub_wrong_person",
            "email": "wrong@example.test",
            "nonce": auth_qs["nonce"][0],
        }
        wrong_cb = client.get(f"/oauth/google/callback?code=fake_code&state={state_tok}", follow_redirects=False)
        assert wrong_cb.status_code == 303
        assert "error=" in wrong_cb.headers["location"]
        with sf() as db:
            a1 = db.query(GoogleConnection).filter_by(id=11).one()
            assert a1.status == "reconnect_required"
            assert a1.google_sub == "sub_a1"

        # 5. Deleting a non-existent account ID MUST fail (not return 200 success!)
        bad_del = client.post("/connections/google/accounts/9999/delete",
                              data={"csrf_token": "csrf-tok"}, headers=csrf_hdr)
        assert bad_del.status_code == 404
        assert bad_del.json().get("status") != "success"

        # 6. Deleting pending draining target account clears draining state
        with sf.begin() as db:
            db.query(GoogleAccountSelection).filter_by(user_id=1).update({
                "active_account_id": 12, "state": "draining", "target_account_id": 11,
            })
        del_a1 = client.post("/connections/google/accounts/11/delete",
                             data={"csrf_token": "csrf-tok"}, headers=csrf_hdr)
        assert del_a1.status_code == 200
        with sf() as db:
            sel = db.query(GoogleAccountSelection).filter_by(user_id=1).one()
            assert sel.state == "accepting"
            assert sel.target_account_id is None
            assert db.query(GoogleConnection).filter_by(id=11).first() is None

        # A2 still works cleanly after A1 is removed!
        id_after_del_a1 = client.post(
            "/internal/v1/identity/resolve",
            json={"telegram_user_id": 7, "chat_id": 7, "contract_version": 2},
            headers=agent_hdr,
        ).json()
        assert id_after_del_a1["google_account_id"] == 12
        a2_ver = id_after_del_a1["google_selection_version"]
        ok_a2 = client.post(
            URL,
            json={**BINDING, "google_account_id": 12, "google_selection_version": a2_ver,
                  "operation_id": "op_a2_ok", "action": "gmail.send", "arguments": ARGS},
            headers=agent_hdr,
        )
        assert ok_a2.json()["status"] == "completed"
        assert [(p.account_id, p.selection_version) for p in calls] == [(12, a2_ver)]

        # Active last account row on Portal must expose delete button keyed by ID
        html_a2 = client.get("/").text
        assert 'data-stitch-action="delete"' in html_a2
        assert 'data-account-id="12"' in html_a2

        # 7. Delete LAST/default account A2 -> disconnected state on both Portal (including verified screen) and Agent!
        del_a2 = client.post("/connections/google/accounts/12/delete",
                             data={"csrf_token": "csrf-tok"}, headers=csrf_hdr)
        assert del_a2.status_code == 200
        accts_empty = client.get("/connections/google/accounts", headers={"Accept": "application/json"}).json()
        assert accts_empty["accounts"] == []
        assert accts_empty["active_account_id"] is None
        portal_empty = client.get("/").text
        assert "Chưa liên kết" in portal_empty

        id_empty = client.post(
            "/internal/v1/identity/resolve",
            json={"telegram_user_id": 7, "chat_id": 7, "contract_version": 2},
            headers=agent_hdr,
        ).json()
        assert id_empty["google_account_id"] is None
        assert id_empty["google_account_email"] is None
        assert "gmail.send" not in id_empty["permissions"]

        after_empty_exec = client.post(
            URL,
            json={**BINDING, "google_account_id": 12, "google_selection_version": a2_ver,
                  "operation_id": "op_after_empty", "action": "gmail.send", "arguments": ARGS},
            headers=agent_hdr,
        )
        assert after_empty_exec.json()["status"] in ("ACCOUNT_CHANGED", "NOT_CONNECTED")
        assert len(calls) == 1

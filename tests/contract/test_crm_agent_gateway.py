"""I3: Contract tests between Agent and Gateway CRM endpoints, flags, closed schemas & buttons."""
from __future__ import annotations

from types import SimpleNamespace

from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.business.crm_routes import router as crm_router
from app.internal.security import verify_agent_secret
from app.telegram.client import normalize_agent_response


def _make_app(enabled: bool):
    app = FastAPI()
    app.state.settings = SimpleNamespace(
        ENABLE_BUSINESS_ACTIONS=enabled,
        ENABLE_BUSINESS_CRM=enabled,
    )
    app.dependency_overrides[verify_agent_secret] = lambda: True
    app.include_router(crm_router)
    return TestClient(app)


def test_crm_routes_disabled_by_flag_return_unsupported():
    client = _make_app(False)
    for path, body in (
        ("/internal/v1/users/1/business/crm/search", {"telegram_user_id": 1, "chat_id": 1, "telegram_binding_id": "b"}),
        ("/internal/v1/users/1/business/crm/detail", {"telegram_user_id": 1, "chat_id": 1, "telegram_binding_id": "b", "lead_id": 1}),
        ("/internal/v1/users/1/business/crm/options", {"telegram_user_id": 1, "chat_id": 1, "telegram_binding_id": "b", "kind": "stages"}),
        ("/internal/v1/users/1/business/crm/timeline", {"telegram_user_id": 1, "chat_id": 1, "telegram_binding_id": "b", "lead_id": 1}),
    ):
        resp = client.post(path, json=body)
        assert resp.status_code == 200
        assert resp.json()["status"] == "UNSUPPORTED"


def test_crm_routes_reject_extra_fields_and_invalid_limit():
    client = _make_app(True)
    resp = client.post("/internal/v1/users/1/business/crm/search", json={
        "telegram_user_id": 1, "chat_id": 1, "telegram_binding_id": "b",
        "model": "res.users",  # forbidden!
    })
    assert resp.status_code == 422

    resp2 = client.post("/internal/v1/users/1/business/crm/search", json={
        "telegram_user_id": 1, "chat_id": 1, "telegram_binding_id": "b",
        "limit": 100,  # exceeds max 25!
    })
    assert resp2.status_code == 422


def test_telegram_client_allows_crm_action_buttons():
    tok = "a" * 24
    payload = normalize_agent_response({
        "messages": ["Phiếu cơ hội"],
        "inline_buttons": {
            "0": [
                [{"text": "Báo giá mới", "callback_data": f"crmq:{tok}"}, {"text": "Cho thuê mới", "callback_data": f"crmr:{tok}"}],
                [{"text": "Đạt", "callback_data": f"crmw:{tok}"}, {"text": "Mất", "callback_data": f"crml:{tok}"}],
                [{"text": "Mở trên Odoo", "url": "https://test.odoo.invalid/odoo/crm/1"}],
            ]
        },
    })
    assert len(payload["inline_buttons"]["0"]) == 3

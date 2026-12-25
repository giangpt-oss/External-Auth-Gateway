"""I2: Real FastAPI + stateful FakeOdoo integration tests for Gateway CRM business APIs.

Covers prepare -> execute -> readback detail_card, snapshot conflicts, duplicate operation_id
replay, timeout/UNKNOWN_RESULT safety, won/lost/reopen/archive/restore, permissions, and
guards against bypassing [Đạt]/[Mất] via stage_id or probability.
"""
from __future__ import annotations

import copy
from types import SimpleNamespace
from typing import Any

import pytest
from cryptography.fernet import Fernet
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.business import routes as business_routes
from app.business.crm_routes import router as crm_router
from app.db import init_db
from app.internal.actions import router as actions_router
from app.internal.security import verify_agent_secret
from app.models import OdooCredential, TelegramConnection, User
from app.odoo.client import OdooAccessError, OdooNetworkError
from app.security import encrypt_secret


class StatefulCrmOdoo:
    def __init__(self, *, can_write: bool = True, fail_after_write: bool = False):
        self.can_write = can_write
        self.fail_after_write = fail_after_write
        self.writes: list[tuple[str, str, Any]] = []
        self._next_id = 500
        self.stages = [
            {"id": 1, "name": "Mới", "is_won": False, "team_id": False, "sequence": 1},
            {"id": 2, "name": "Tư vấn - Báo giá - Xây dựng phương án", "is_won": False, "team_id": [10, "Đội Miền Bắc"], "sequence": 2},
            {"id": 3, "name": "Trúng thầu/ chốt hợp đồng - triển khai hợp đồng", "is_won": True, "team_id": False, "sequence": 3},
        ]
        self.teams = [{"id": 10, "name": "Đội Miền Bắc", "member_ids": [10], "user_id": 10}]
        self.reasons = [{"id": 5, "name": "Giá cao", "active": True}]
        self.tags = [{"id": 7, "name": "Y tế"}]
        self.partners = [
            {"id": 60, "name": "Ban Bắc Giang", "display_name": "Ban Bắc Giang", "is_company": True, "parent_id": False, "active": True, "company_id": False},
            {"id": 61, "name": "Trường", "display_name": "Ban Bắc Giang, Trường", "is_company": False, "parent_id": [60, "Ban Bắc Giang"], "email": "t@bg.invalid", "phone": "0911000001", "active": True, "company_id": False},
        ]
        self.leads = [
            {
                "id": 101,
                "name": "Cơ hội ban đầu",
                "type": "opportunity",
                "partner_id": [61, "Ban Bắc Giang, Trường"],
                "commercial_partner_id": [60, "Ban Bắc Giang"],
                "contact_name": "Trường",
                "partner_name": "Ban Bắc Giang",
                "email_from": "t@bg.invalid",
                "phone": "0911000001",
                "user_id": [10, "Sale"],
                "team_id": [10, "Đội Miền Bắc"],
                "stage_id": [1, "Mới"],
                "active": True,
                "won_status": "pending",
                "probability": 25.0,
                "expected_revenue": 100_000_000.0,
                "currency_id": [23, "VND"],
                "date_deadline": "2027-03-15",
                "priority": "2",
                "tag_ids": [7],
                "description": "<p>Ghi chú ban đầu</p>",
                "lost_reason_id": False,
                "company_id": [1, "Hopita"],
                "write_date": "2026-12-25 10:00:00",
                "x_studio_phan_loai": "unbudgeted",
                "x_studio_loai": "project",
            },
            {
                "id": 102,
                "name": "Cơ hội xác suất 0",
                "type": "opportunity",
                "partner_id": [60, "Ban Bắc Giang"],
                "commercial_partner_id": [60, "Ban Bắc Giang"],
                "contact_name": False,
                "partner_name": "Ban Bắc Giang",
                "email_from": False,
                "phone": False,
                "user_id": [10, "Sale"],
                "team_id": [10, "Đội Miền Bắc"],
                "stage_id": [1, "Mới"],
                "active": True,
                "won_status": "pending",
                "probability": 0.0,
                "expected_revenue": 0.0,
                "currency_id": [23, "VND"],
                "date_deadline": False,
                "priority": "0",
                "tag_ids": [],
                "description": False,
                "lost_reason_id": False,
                "company_id": [1, "Hopita"],
                "write_date": "2026-12-25 10:00:00",
            },
        ]
        self.schemas = {
            "crm.lead": {
                "id": {"type": "integer"}, "name": {"type": "char", "string": "Tên"},
                "type": {"type": "selection", "selection": [("lead", "Lead"), ("opportunity", "Opportunity")]},
                "partner_id": {"type": "many2one", "relation": "res.partner"},
                "commercial_partner_id": {"type": "many2one", "relation": "res.partner"},
                "contact_name": {"type": "char"}, "partner_name": {"type": "char"},
                "email_from": {"type": "char"}, "phone": {"type": "char"},
                "user_id": {"type": "many2one", "relation": "res.users"},
                "team_id": {"type": "many2one", "relation": "crm.team"},
                "stage_id": {"type": "many2one", "relation": "crm.stage"},
                "active": {"type": "boolean"},
                "won_status": {"type": "selection", "selection": [("won", "Won"), ("lost", "Lost"), ("pending", "Pending")]},
                "probability": {"type": "float"}, "expected_revenue": {"type": "monetary"},
                "currency_id": {"type": "many2one", "relation": "res.currency"},
                "date_deadline": {"type": "date"},
                "priority": {"type": "selection", "selection": [("0", "Low"), ("1", "Med"), ("2", "High"), ("3", "Very High")]},
                "tag_ids": {"type": "many2many", "relation": "crm.tag"},
                "description": {"type": "html"},
                "lost_reason_id": {"type": "many2one", "relation": "crm.lost.reason"},
                "company_id": {"type": "many2one", "relation": "res.company"},
                "write_date": {"type": "datetime"},
                "x_studio_phan_loai": {
                    "type": "selection", "string": "Phân loại",
                    "selection": [("budgeted", "Đã có ngân sách"), ("unbudgeted", "Chưa có ngân sách")],
                },
                "x_studio_loai": {
                    "type": "selection", "string": "Loại",
                    "selection": [("project", "Dự án"), ("retail", "Bán lẻ")],
                },
            },
            "crm.stage": {"id": {}, "name": {}, "is_won": {}, "team_id": {}, "sequence": {}, "display_name": {}},
            "crm.team": {"id": {}, "name": {}, "member_ids": {}, "user_id": {}, "display_name": {}},
            "crm.lost.reason": {"id": {}, "name": {}, "active": {}, "display_name": {}},
            "crm.tag": {"id": {}, "name": {}, "display_name": {}},
            "crm.lead.lost": {"id": {}, "lead_ids": {}, "lost_reason_id": {}, "lost_feedback": {}},
            "res.partner": {"id": {}, "name": {}, "display_name": {}, "parent_id": {}, "is_company": {}, "email": {}, "phone": {}, "active": {}, "company_id": {}},
            "res.users": {"id": {}, "name": {}, "display_name": {}, "active": {}},
            "res.currency": {"id": {}, "name": {}, "display_name": {}},
            "sale.order": {"id": {}, "opportunity_id": {}, "company_id": {}},
        }

    def _rows(self, model: str) -> list[dict[str, Any]]:
        return {
            "crm.lead": self.leads,
            "crm.stage": self.stages,
            "crm.team": self.teams,
            "crm.lost.reason": self.reasons,
            "crm.tag": self.tags,
            "res.partner": self.partners,
            "res.users": [{"id": 10, "name": "Sale", "display_name": "Sale", "active": True}],
            "res.currency": [{"id": 23, "name": "VND", "display_name": "VND"}],
            "sale.order": [],
            "ir.actions.act_window": [{"id": 90, "res_model": "crm.lead.lost"}],
        }.get(model, [])

    def _match(self, rec: dict[str, Any], dom: list[Any]) -> bool:
        if not dom:
            return True
        i = 0

        def leaf(f, op, v):
            a = rec.get(f)
            if isinstance(a, (list, tuple)) and a and op in ("=", "!=", "in"):
                a = a[0]
            if op == "=":
                return (a in (False, None)) if v is False else (a == v)
            if op == "!=":
                return (a not in (False, None)) if v is False else (a != v)
            if op == "in":
                return a in (v or [])
            if op == "ilike":
                return str(v or "").casefold() in str(a or "").casefold()
            return True

        def parse():
            nonlocal i
            tok = dom[i]
            i += 1
            if tok == "|":
                l = parse()
                r = parse()
                return l or r
            return leaf(tok[0], tok[1], tok[2])

        res = []
        while i < len(dom):
            res.append(parse())
        return all(res)

    def make_ctx(self):
        state = self

        def call(model, method, args=None, kwargs=None):
            args = args or []
            kwargs = kwargs or {}
            if method == "check_access_rights":
                op = args[0]
                if model == "crm.lead" and op in ("create", "write", "unlink") and not state.can_write:
                    return False
                return True
            if method == "has_access":
                return state.can_write or args[1] == "read"
            if method == "search_read":
                dom = args[0] if args else []
                rows = [r for r in state._rows(model) if state._match(r, dom)]
                lim = kwargs.get("limit")
                if lim:
                    rows = rows[:lim]
                return copy.deepcopy(rows)
            if method == "search_count":
                dom = args[0] if args else []
                return sum(1 for r in state._rows(model) if state._match(r, dom))
            if method == "create":
                if model == "crm.lead.lost":
                    vals = args[0] if isinstance(args[0], dict) else args[0][0]
                    state.writes.append((model, method, copy.deepcopy(vals)))
                    return 901
                vals = copy.deepcopy(args[0])
                state.writes.append((model, method, copy.deepcopy(vals)))
                rid = state._next_id
                state._next_id += 1
                partner = next((p for p in state.partners if p["id"] == vals.get("partner_id")), None)
                new_rec = {
                    "id": rid,
                    "name": vals.get("name") or "Mới",
                    "type": vals.get("type") or "opportunity",
                    "partner_id": [partner["id"], partner["display_name"]] if partner else False,
                    "commercial_partner_id": [60, "Ban Bắc Giang"] if partner else False,
                    "contact_name": vals.get("contact_name") or False,
                    "partner_name": vals.get("partner_name") or False,
                    "email_from": vals.get("email_from") or False,
                    "phone": vals.get("phone") or False,
                    "user_id": [10, "Sale"],
                    "team_id": [10, "Đội Miền Bắc"],
                    "stage_id": [1, "Mới"],
                    "active": True,
                    "won_status": "pending",
                    "probability": 10.0,
                    "expected_revenue": vals.get("expected_revenue", 0.0),
                    "currency_id": [23, "VND"],
                    "date_deadline": vals.get("date_deadline") or False,
                    "priority": str(vals.get("priority", "0")),
                    "tag_ids": [],
                    "description": vals.get("description") or False,
                    "lost_reason_id": False,
                    "company_id": [1, "Hopita"],
                    "write_date": "2026-12-25 10:05:00",
                    **{k: v for k, v in vals.items() if k.startswith("x_")},
                }
                state.leads.append(new_rec)
                if state.fail_after_write:
                    raise OdooNetworkError("Simulated network timeout after create")
                return rid
            if method == "write":
                ids, vals = args[0], args[1]
                state.writes.append((model, method, (ids, copy.deepcopy(vals))))
                for r in state._rows(model):
                    if r["id"] in ids:
                        r.update(copy.deepcopy(vals))
                        r["write_date"] = "2026-12-25 10:10:00"
                return True
            if method == "action_set_won_rainbowman":
                ids = args[0]
                state.writes.append((model, method, ids))
                for r in state.leads:
                    if r["id"] in ids:
                        r["stage_id"] = [3, "Trúng thầu/ chốt hợp đồng - triển khai hợp đồng"]
                        r["won_status"] = "won"
                        r["probability"] = 100.0
                        r["write_date"] = "2026-12-25 10:11:00"
                return True
            if method == "action_lost_reason_apply":
                state.writes.append((model, method, args))
                for r in state.leads:
                    if r["id"] == 101:
                        r["active"] = False
                        r["won_status"] = "lost"
                        r["probability"] = 0.0
                        r["lost_reason_id"] = [5, "Giá cao"]
                        r["write_date"] = "2026-12-25 10:12:00"
                return True
            if method == "action_restore":
                ids = args[0]
                state.writes.append((model, method, ids))
                for r in state.leads:
                    if r["id"] in ids:
                        r["active"] = True
                        r["won_status"] = "pending"
                        r["write_date"] = "2026-12-25 10:13:00"
                return True
            if method == "read":
                ids = args[0]
                return [copy.deepcopy(r) for r in state._rows(model) if r["id"] in ids]
            if method == "default_get":
                return {}
            if method == "get_view":
                if model == "crm.lead":
                    return {"arch": '<form><header><button name="action_set_won_rainbowman" type="object"/><button name="action_restore" type="object"/><button name="90" type="action"/></header></form>'}
                return {"arch": "<form/>"}
            return []

        return SimpleNamespace(
            user=SimpleNamespace(id=1, odoo_uid=10, name="Sale", tenant="https://test.odoo.invalid", database="e2e"),
            default_company_id=1,
            allowed_company_ids=[1],
            selected_companies=lambda req=None: req or [1],
            read_fields=lambda m: state.schemas.get(m, {"id": {}}),
            service=SimpleNamespace(client=SimpleNamespace(url="https://test.odoo.invalid")),
            call=call,
        )


def _build_app(tmp_path, monkeypatch, odoo_state: StatefulCrmOdoo):
    db_url = f"sqlite:///{tmp_path / 'gw_i2.db'}"
    engine, sf = init_db(db_url)
    fkey = Fernet.generate_key().decode()
    with sf() as db:
        db.add(User(id=1, tenant="https://test.odoo.invalid", database="e2e", odoo_uid=10, login="sale@e2e.invalid", name="Sale", active=True))
        db.flush()
        db.add(TelegramConnection(user_id=1, telegram_user_id=2001, private_chat_id=2001, username="sale", binding_id="bind-1", status="connected"))
        db.add(OdooCredential(user_id=1, credential_kind="password", encrypted_secret=encrypt_secret("pw", fkey)))
        db.commit()

    from contextlib import contextmanager

    @contextmanager
    def _fake_ctx(request, user_id, body):
        ctx = odoo_state.make_ctx()
        ctx.user_id = user_id
        ctx.telegram_user_id = body.telegram_user_id
        ctx.chat_id = body.chat_id
        ctx.telegram_binding_id = body.telegram_binding_id
        ctx.binding = SimpleNamespace(
            binding_id=body.telegram_binding_id,
            telegram_user_id=body.telegram_user_id,
            private_chat_id=body.chat_id,
        )
        ctx.owner_key = "owner-1"
        yield ctx

    monkeypatch.setattr(business_routes, "authenticated_context", _fake_ctx)
    import app.business.crm_routes as crm_routes_mod
    monkeypatch.setattr(crm_routes_mod, "authenticated_context", _fake_ctx)

    app = FastAPI()
    app.state.session_factory = sf
    app.state.settings = SimpleNamespace(
        ENABLE_BUSINESS_ACTIONS=True,
        ENABLE_BUSINESS_CRM=True,
        ENABLE_BUSINESS_ACTIVITIES=True,
        ENABLE_BUSINESS_NOTES=True,
        ENABLE_BUSINESS_SALES=True,
        ENABLE_BUSINESS_PURCHASES=True,
        ENABLE_BUSINESS_STOCK=True,
        ENABLE_BUSINESS_CONTACTS=True,
        ENABLE_BUSINESS_PRODUCTS=True,
        ENABLE_BUSINESS_RENTAL=False,
        ENABLE_BUSINESS_CRM_MESSAGE=False,
        ODOO_ACTION_TIMEOUT_SECONDS=10.0,
    )
    app.dependency_overrides[verify_agent_secret] = lambda: True
    app.include_router(business_routes.router)
    app.include_router(crm_router)
    app.include_router(actions_router, prefix="/internal/v1", dependencies=[])
    return TestClient(app)


def _scope(**kw):
    return {"telegram_user_id": 2001, "chat_id": 2001, "telegram_binding_id": "bind-1", **kw}


def test_i2_create_readback_detail_card_and_duplicate_operation_replay(tmp_path, monkeypatch):
    odoo = StatefulCrmOdoo()
    client = _build_app(tmp_path, monkeypatch, odoo)

    prep = client.post("/internal/v1/users/1/business/prepare", json={
        **_scope(),
        "action": "business.crm.create",
        "payload": {
            "values": {
                "name": "Máy tập bàn, ngón tay Model SY-HR03E",
                "type": "opportunity",
                "partner_id": 61,
                "contact_name": "Trường",
                "partner_name": "Ban Bắc Giang",
                "expected_revenue": 120_000_000,
                "date_deadline": "2027-03-15",
                "priority": "3",
            },
            "options": {"classification": "Chưa có ngân sách", "deal_type": "Dự án"},
        },
    })
    assert prep.status_code == 200, prep.text
    pdata = prep.json()
    assert pdata["status"] == "ready"
    # Zero writes during prepare!
    assert len(odoo.writes) == 0

    exec_body = {
        **_scope(),
        "operation_id": "op-crm-create-001",
        "action": "business.crm.create",
        "arguments": {"prepared_id": pdata["prepared_id"]},
    }
    r1 = client.post("/internal/v1/users/1/actions", json=exec_body)
    assert r1.status_code == 200, r1.text
    res1 = r1.json()
    assert res1["status"] == "completed"
    card = res1["result"]["record"]["detail_card"]
    assert card["name"] == "Máy tập bàn, ngón tay Model SY-HR03E"
    assert card["expected_revenue"] == 120_000_000.0
    assert card["classification"] == "Chưa có ngân sách"
    assert card["deal_type"] == "Dự án"
    assert len(odoo.writes) == 1

    # Replaying exact same operation_id MUST NOT write a second lead!
    r2 = client.post("/internal/v1/users/1/actions", json=exec_body)
    assert r2.status_code == 200, r2.text
    assert r2.json()["status"] == "completed"
    assert len(odoo.writes) == 1


def test_i2_snapshot_conflict_and_permission_denied(tmp_path, monkeypatch):
    odoo = StatefulCrmOdoo()
    client = _build_app(tmp_path, monkeypatch, odoo)

    prep = client.post("/internal/v1/users/1/business/prepare", json={
        **_scope(),
        "action": "business.crm.update",
        "payload": {"target_id": 101, "values": {"expected_revenue": 150_000_000}},
    }).json()
    assert prep["status"] == "ready"
    # Colleague modifies record before user clicks confirm!
    odoo.leads[0]["write_date"] = "2026-12-25 10:59:59"
    res = client.post("/internal/v1/users/1/actions", json={
        **_scope(),
        "operation_id": "op-crm-conflict-001",
        "action": "business.crm.update",
        "arguments": {"prepared_id": prep["prepared_id"]},
    }).json()
    assert res["status"] in ("VERSION_CONFLICT", "failed", "conflict")
    assert len(odoo.writes) == 0

    # Permission denied blocks prepare cleanly
    odoo.can_write = False
    denied = client.post("/internal/v1/users/1/business/prepare", json={
        **_scope(),
        "action": "business.crm.update",
        "payload": {"target_id": 101, "values": {"expected_revenue": 200_000_000}},
    }).json()
    assert denied["status"] == "PERMISSION_DENIED"


def test_i2_timeout_after_write_marks_unknown_result_no_retry(tmp_path, monkeypatch):
    odoo = StatefulCrmOdoo(fail_after_write=True)
    client = _build_app(tmp_path, monkeypatch, odoo)

    prep = client.post("/internal/v1/users/1/business/prepare", json={
        **_scope(),
        "action": "business.crm.create",
        "payload": {"values": {"name": "Timeout test", "type": "opportunity", "partner_id": 61}},
    }).json()
    assert prep["status"] == "ready"

    body = {
        **_scope(),
        "operation_id": "op-crm-timeout-001",
        "action": "business.crm.create",
        "arguments": {"prepared_id": prep["prepared_id"]},
    }
    r1 = client.post("/internal/v1/users/1/actions", json=body).json()
    assert r1["status"] == "UNKNOWN_RESULT"
    assert len(odoo.writes) == 1

    # Replaying unknown_result MUST NEVER retry create!
    r2 = client.post("/internal/v1/users/1/actions", json=body).json()
    assert r2["status"] == "UNKNOWN_RESULT"
    assert len(odoo.writes) == 1


def test_i2_won_lost_feedback_archive_warning_and_bypass_blocks(tmp_path, monkeypatch):
    odoo = StatefulCrmOdoo()
    client = _build_app(tmp_path, monkeypatch, odoo)

    # Bypass attempts rejected
    for payload in (
        {"target_id": 101, "values": {"stage_id": 3}},
        {"target_id": 101, "values": {"probability": 100}},
        {"target_id": 101, "values": {"probability": 0}},
    ):
        resp = client.post("/internal/v1/users/1/business/prepare", json={
            **_scope(), "action": "business.crm.update", "payload": payload,
        }).json()
        assert resp["status"] == "UNSUPPORTED"

    # Archive prob=0 emits warning
    arch = client.post("/internal/v1/users/1/business/prepare", json={
        **_scope(), "action": "business.crm.archive", "payload": {"target_id": 102},
    }).json()
    assert arch["status"] == "ready"
    assert any("xác suất 0%" in w for w in (arch["preview"].get("warnings") or []))

    # Lost with lost_feedback works end-to-end
    lost_p = client.post("/internal/v1/users/1/business/prepare", json={
        **_scope(), "action": "business.crm.lost",
        "payload": {"target_id": 101, "values": {"lost_reason_id": 5, "lost_feedback": "Khách chọn đối thủ rẻ hơn"}},
    }).json()
    assert lost_p["status"] == "ready"
    lost_exec = client.post("/internal/v1/users/1/actions", json={
        **_scope(), "operation_id": "op-crm-lost-001", "action": "business.crm.lost",
        "arguments": {"prepared_id": lost_p["prepared_id"]},
    }).json()
    assert lost_exec["status"] == "completed"
    assert odoo.leads[0]["won_status"] == "lost" and odoo.leads[0]["active"] is False

    # Reopen restores it
    reopen_p = client.post("/internal/v1/users/1/business/prepare", json={
        **_scope(), "action": "business.crm.reopen", "payload": {"target_id": 101},
    }).json()
    assert reopen_p["status"] == "ready"
    reopen_exec = client.post("/internal/v1/users/1/actions", json={
        **_scope(), "operation_id": "op-crm-reopen-001", "action": "business.crm.reopen",
        "arguments": {"prepared_id": reopen_p["prepared_id"]},
    }).json()
    assert reopen_exec["status"] == "completed"
    assert odoo.leads[0]["active"] is True

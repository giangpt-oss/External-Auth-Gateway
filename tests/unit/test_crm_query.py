"""U2: Gateway CRM query, scoping, active/archived/lost separation, pagination & custom fields."""
from __future__ import annotations

import copy
from types import SimpleNamespace
from typing import Any

import pytest

from app.business.crm_query import crm_options, detail_crm, search_crm
from app.business.crm_schemas import CrmOptionsRequest, CrmSearchRequest


def _make_scope(**kw):
    base = {"telegram_user_id": 1001, "chat_id": 1001, "telegram_binding_id": "bind-crm"}
    base.update(kw)
    return base


class FakeCrmService:
    def __init__(self, data: dict[str, list[dict[str, Any]]], *, odoo_uid: int = 10, company_id: int = 1, custom_fields: dict[str, Any] | None = None):
        self.data = data
        self.company_id = company_id
        self.last_calls: list[tuple[str, str, list[Any], dict[str, Any]]] = []
        self._schemas: dict[str, dict[str, Any]] = {
            "crm.lead": {
                "id": {"type": "integer"}, "name": {"type": "char"}, "type": {"type": "selection"},
                "partner_id": {"type": "many2one"}, "commercial_partner_id": {"type": "many2one"},
                "contact_name": {"type": "char"}, "partner_name": {"type": "char"},
                "email_from": {"type": "char"}, "phone": {"type": "char"},
                "user_id": {"type": "many2one"}, "team_id": {"type": "many2one"},
                "stage_id": {"type": "many2one"}, "active": {"type": "boolean"},
                "won_status": {"type": "selection"}, "probability": {"type": "float"},
                "expected_revenue": {"type": "monetary"}, "currency_id": {"type": "many2one"},
                "date_deadline": {"type": "date"}, "priority": {"type": "selection"},
                "tag_ids": {"type": "many2many"}, "description": {"type": "html"},
                "lost_reason_id": {"type": "many2one"}, "company_id": {"type": "many2one"},
                "write_date": {"type": "datetime"},
                **(custom_fields or {}),
            },
            "crm.stage": {"id": {}, "name": {}, "is_won": {}, "team_id": {}, "sequence": {}},
            "crm.team": {"id": {}, "name": {}, "member_ids": {}, "user_id": {}},
            "crm.tag": {"id": {}, "name": {}},
            "sale.order": {"id": {}, "opportunity_id": {}, "company_id": {}},
            "res.partner": {"id": {}, "name": {}, "display_name": {}, "parent_id": {}, "is_company": {}, "email": {}, "phone": {}, "function": {}, "active": {}, "company_id": {}},
        }

        def call(model, method, args=None, kwargs=None):
            args = args or []
            kwargs = kwargs or {}
            self.last_calls.append((model, method, copy.deepcopy(args), copy.deepcopy(kwargs)))
            rows = list(self.data.get(model, []))
            dom = args[0] if args else []
            filtered = [r for r in rows if _match(r, dom)]
            if method == "search_count":
                return len(filtered)
            if method == "search_read":
                off = int(kwargs.get("offset") or 0)
                lim = kwargs.get("limit")
                page = filtered[off:off + lim] if lim else filtered[off:]
                fields = kwargs.get("fields")
                if fields:
                    return [{f: copy.deepcopy(r.get(f)) for f in fields if f in r} for r in page]
                return copy.deepcopy(page)
            return []

        self.ctx = SimpleNamespace(
            user=SimpleNamespace(odoo_uid=odoo_uid, name="Sale"),
            selected_companies=lambda req=None: req or [company_id],
            service=SimpleNamespace(client=SimpleNamespace(url="https://test.odoo.invalid")),
            call=call,
        )

    def schema(self, model):
        return self._schemas.get(model, {"id": {}})

    def access(self, model, op):
        return True

    def record(self, model, rec_id, fields=None, track=False):
        for r in self.data.get(model, []):
            if r["id"] == rec_id:
                return copy.deepcopy(r)
        raise KeyError(rec_id)


def _match(rec: dict[str, Any], dom: list[Any]) -> bool:
    if not dom:
        return True
    i = 0

    def leaf(f, op, v):
        if "." in f:
            return True
        a = rec.get(f)
        if isinstance(a, (list, tuple)) and a and op in ("=", "!=", "in"):
            a = a[0]
        if op == "=":
            if v is False:
                return a in (False, None)
            return a == v
        if op == "!=":
            return a != v
        if op == "in":
            return a in (v or [])
        if op == "ilike":
            return str(v or "").casefold() in str(a or "").casefold()
        if op == ">":
            return (a or 0) > v
        if op == "<":
            return (a or 0) < v
        if op == ">=":
            return str(a or "") >= str(v or "")
        if op == "<=":
            return str(a or "") <= str(v or "")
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


def _sample_data():
    return {
        "crm.stage": [
            {"id": 1, "name": "Mới", "is_won": False, "team_id": False, "sequence": 1},
            {"id": 2, "name": "Tư vấn - Báo giá - Xây dựng phương án", "is_won": False, "team_id": False, "sequence": 2},
            {"id": 3, "name": "Trúng thầu/ chốt hợp đồng - triển khai hợp đồng", "is_won": True, "team_id": False, "sequence": 3},
        ],
        "crm.team": [
            {"id": 10, "name": "Đội Miền Bắc", "member_ids": [10], "user_id": 10},
        ],
        "crm.tag": [{"id": 1, "name": "Y tế"}],
        "crm.lead": [
            {"id": 101, "name": "Máy siêu âm 1", "type": "opportunity", "partner_id": [61, "Ban Bắc Giang, Trường"], "user_id": [10, "Sale A"], "team_id": [10, "Đội Miền Bắc"], "stage_id": [1, "Mới"], "active": True, "won_status": "pending", "probability": 10.0, "expected_revenue": 120_000_000.0, "currency_id": [23, "VND"], "company_id": [1, "Cty 1"], "priority": "3", "tag_ids": [1], "description": "<p>Ghi chú <b>quan trọng</b></p>", "write_date": "2026-12-25 10:00:00"},
            {"id": 102, "name": "Máy siêu âm đã mất", "type": "opportunity", "partner_id": [50, "ABC"], "user_id": [10, "Sale A"], "team_id": [10, "Đội Miền Bắc"], "stage_id": [1, "Mới"], "active": False, "won_status": "lost", "probability": 0.0, "lost_reason_id": [5, "Giá cao"], "company_id": [1, "Cty 1"], "write_date": "2026-12-24 10:00:00"},
            {"id": 103, "name": "Hồ sơ của đồng nghiệp", "type": "opportunity", "partner_id": [50, "ABC"], "user_id": [20, "Sale B"], "team_id": [10, "Đội Miền Bắc"], "stage_id": [1, "Mới"], "active": True, "won_status": "pending", "probability": 20.0, "company_id": [1, "Cty 1"], "write_date": "2026-12-23 10:00:00"},
        ],
    }


def test_search_defaults_mine_active_and_lost_includes_archived():
    svc = FakeCrmService(_sample_data())
    mine = search_crm(svc, CrmSearchRequest(**_make_scope()))
    assert [r["id"] for r in mine["items"]] == [101]
    assert mine["scope_used"] == "mine"
    assert mine["active_mode"] == "active"

    team = search_crm(svc, CrmSearchRequest(**_make_scope(scope="team")))
    assert {r["id"] for r in team["items"]} == {101, 103}

    lost = search_crm(svc, CrmSearchRequest(**_make_scope(outcome="lost")))
    assert [r["id"] for r in lost["items"]] == [102]
    assert lost["active_mode"] == "all"


def test_search_rejects_contradictory_filters():
    with pytest.raises(ValueError):
        CrmSearchRequest(**_make_scope(outcome="lost", active_mode="active"))
    with pytest.raises(ValueError):
        CrmSearchRequest(**_make_scope(outcome="won", active_mode="archived"))


def test_empty_search_reports_empty_message_and_stage_status():
    svc = FakeCrmService({"crm.lead": [], "crm.stage": []})
    res = search_crm(svc, CrmSearchRequest(**_make_scope(query="khongtontai")))
    assert res["items"] == []
    assert res["empty_message"] == "Không có cơ hội khớp bộ lọc này."
    assert res["stages"]["status"] == "empty"


def test_detail_discovers_custom_classification_and_deal_type_from_schema():
    custom = {
        "x_studio_phan_loai": {"type": "selection", "string": "Phân loại", "selection": [("budgeted", "Đã có ngân sách"), ("unbudgeted", "Chưa có ngân sách")]},
        "x_studio_loai": {"type": "selection", "string": "Loại:", "selection": [("project", "Dự án"), ("retail", "Bán lẻ")]},
        "x_studio_ten_nguoi": {"type": "char", "string": "Tên người"},
        "x_studio_ten_cong_ty": {"type": "many2one", "string": "Tên công ty"},
    }
    data = _sample_data()
    data["crm.lead"][0]["x_studio_phan_loai"] = "unbudgeted"
    data["crm.lead"][0]["x_studio_loai"] = "project"
    data["crm.lead"][0]["x_studio_ten_nguoi"] = "Bệnh viện E"
    data["crm.lead"][0]["x_studio_ten_cong_ty"] = False
    svc = FakeCrmService(data, custom_fields=custom)
    res = detail_crm(svc, 101)
    rec = res["record"]
    assert rec["classification"] == "Chưa có ngân sách"
    assert rec["deal_type"] == "Dự án"
    assert rec["display_person_name"] == "Bệnh viện E"
    assert rec["display_company_name"] is None
    assert rec["description_text"] == "Ghi chú quan trọng"
    assert rec["tags"] == [{"id": 1, "name": "Y tế"}]
    assert res["available_actions"]["can_create_rental"] is False


def test_crm_options_filters_contacts_by_parent_and_stages_by_team():
    data = _sample_data()
    data["res.partner"] = [
        {"id": 60, "name": "Ban Bắc Giang", "is_company": True, "parent_id": False, "active": True},
        {"id": 61, "name": "Trường", "parent_id": [60, "Ban Bắc Giang"], "is_company": False, "active": True, "email": "t@bg.invalid"},
        {"id": 71, "name": "Trường", "parent_id": [70, "Ban Bắc Ninh"], "is_company": False, "active": True},
    ]
    svc = FakeCrmService(data)
    res = crm_options(svc, CrmOptionsRequest(**_make_scope(kind="contacts", parent_partner_id=60)))
    assert [r["id"] for r in res["items"]] == [61]

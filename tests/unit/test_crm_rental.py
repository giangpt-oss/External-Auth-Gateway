"""Unit & route tests for Hopita Odoo 19 sale_renting rental quotation flow (Auth_gateway)."""
from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.business import crm_routes
from app.business.catalog import ACTIONS
from app.business.service import BusinessError, BusinessService, enabled
from app.quotations.rental import (
    RentalUnavailableError,
    build_rental_order_values_and_preview,
    lookup_rental_options,
    normalize_odoo_utc_dt,
)


class _RentalFakeCtx:
    def __init__(self, *, installed: bool = True, onchange_missing_total: bool = False):
        self.installed = installed
        self.onchange_missing_total = onchange_missing_total
        self.default_company_id = 1
        self.calls: list[tuple[str, str, Any, Any]] = []
        self.created_orders: list[dict[str, Any]] = []
        self.service = SimpleNamespace(client=SimpleNamespace(url="https://odoo.test.invalid"))

    def selected_companies(self, requested=None):
        return [1]

    def read_fields(self, model: str):
        return _SCHEMAS[model]

    def call(self, model: str, method: str, args: list[Any], kwargs: dict[str, Any] | None = None):
        kw = kwargs or {}
        self.calls.append((model, method, args, kw))
        if method == "check_access_rights":
            return True
        if model == "ir.module.module" and method == "search_read":
            return [{"id": 1175, "name": "sale_renting", "state": "installed"}] if self.installed else []
        if model == "ir.model.access" and method == "check":
            return True
        if model == "ir.rule":
            return []
        if method == "fields_get":
            return _SCHEMAS[model]
        if model == "crm.lead" and method == "search_read":
            dom = args[0]
            lid = dom[0][2]
            if lid == 19:
                return [{
                    "id": 19, "name": "Cơ hội thuê", "display_name": "Cơ hội thuê",
                    "type": "opportunity", "partner_id": [18675, "ALEXANDAVE"],
                    "stage_id": [1, "New"], "active": True, "company_id": [1, "Hopita"],
                    "write_date": "2026-12-25 08:00:00",
                }]
            if lid == 99:
                return [{
                    "id": 99, "name": "Lead chưa chuyển", "display_name": "Lead chưa chuyển",
                    "type": "lead", "partner_id": [18675, "ALEXANDAVE"],
                    "stage_id": [1, "New"], "active": True, "company_id": [1, "Hopita"],
                    "write_date": "2026-12-25 08:00:00",
                }]
            return []
        if model == "res.partner" and method == "search_read":
            return [{
                "id": 18675, "name": "ALEXANDAVE", "display_name": "ALEXANDAVE",
                "active": True, "company_id": False, "write_date": "2026-12-20 00:00:00",
            }]
        if model == "product.pricelist" and method == "search_read":
            return [{
                "id": 1, "name": "Default (VND)", "display_name": "Default (VND)",
                "currency_id": [23, "VND"], "active": True, "company_id": False,
                "write_date": "2026-12-20 00:00:00",
            }]
        if model == "product.product" and method == "search_read":
            dom = args[0]
            products = [
                {
                    "id": 1662, "name": "Bao cuốn tay phụ kiện",
                    "display_name": "Bao cuốn tay phụ kiện", "default_code": False,
                    "uom_id": [38, "Cái"], "taxes_id": [16], "rent_ok": True,
                    "active": True, "company_id": False, "write_date": "2026-12-20 00:00:00",
                },
                {
                    "id": 1663, "name": "Sản phẩm chỉ bán",
                    "display_name": "Sản phẩm chỉ bán", "default_code": False,
                    "uom_id": [38, "Cái"], "taxes_id": [16], "rent_ok": False,
                    "active": True, "company_id": False, "write_date": "2026-12-20 00:00:00",
                },
            ]
            # Filter by id if requested
            for term in dom:
                if isinstance(term, (list, tuple)) and term[0] == "id" and term[1] == "=":
                    products = [p for p in products if p["id"] == term[2]]
                if isinstance(term, (list, tuple)) and term[0] == "rent_ok" and term[1] == "=":
                    products = [p for p in products if p["rent_ok"] == term[2]]
            return products
        if model == "sale.order" and method == "onchange":
            assert kw.get("context", {}).get("default_is_rental_order") is True
            if self.onchange_missing_total:
                return {"value": {"duration_days": 1, "order_line": []}}
            return {
                "value": {
                    "duration_days": 1,
                    "amount_untaxed": 13888889.0,
                    "amount_tax": 1111111.0,
                    "amount_total": 15000000.0,
                    "order_line": [
                        (0, 0, {
                            "product_id": [1662, "Bao cuốn tay phụ kiện"],
                            "product_uom_qty": 3.0,
                            "price_unit": 5000000.0,
                            "price_subtotal": 13888889.0,
                            "price_total": 15000000.0,
                            "tax_ids": [16],
                        }),
                    ],
                },
            }
        if model == "sale.order" and method == "create":
            vals = args[0]
            assert kw.get("context", {}).get("default_is_rental_order") is True
            order = {
                "id": 24, "name": "S00024", "state": "draft", "active": True,
                "partner_id": [vals["partner_id"], "ALEXANDAVE"],
                "opportunity_id": [vals["opportunity_id"], "Cơ hội thuê"],
                "is_rental_order": True,
                "rental_start_date": vals["rental_start_date"],
                "rental_return_date": vals["rental_return_date"],
                "duration_days": 1,
                "amount_untaxed": 13888889.0,
                "amount_tax": 1111111.0,
                "amount_total": 15000000.0,
                "currency_id": [23, "VND"],
                "company_id": [1, "Hopita"],
                "write_date": "2026-12-25 08:05:00",
            }
            self.created_orders.append(order)
            return 24
        if model == "sale.order" and method == "search_read":
            return list(self.created_orders)
        raise AssertionError(f"Unexpected RPC: {model}.{method} {args} {kw}")


_SCHEMAS = {
    "crm.lead": {"id": {"type": "integer"}, "name": {"type": "char"}, "display_name": {"type": "char"}, "type": {"type": "selection"}, "partner_id": {"type": "many2one"}, "stage_id": {"type": "many2one"}, "active": {"type": "boolean"}, "company_id": {"type": "many2one"}, "write_date": {"type": "datetime"}},
    "res.partner": {"id": {"type": "integer"}, "name": {"type": "char"}, "display_name": {"type": "char"}, "active": {"type": "boolean"}, "company_id": {"type": "many2one"}, "write_date": {"type": "datetime"}},
    "product.pricelist": {"id": {"type": "integer"}, "name": {"type": "char"}, "display_name": {"type": "char"}, "currency_id": {"type": "many2one"}, "active": {"type": "boolean"}, "company_id": {"type": "many2one"}, "write_date": {"type": "datetime"}},
    "product.product": {"id": {"type": "integer"}, "name": {"type": "char"}, "display_name": {"type": "char"}, "default_code": {"type": "char"}, "uom_id": {"type": "many2one"}, "taxes_id": {"type": "many2many"}, "rent_ok": {"type": "boolean"}, "active": {"type": "boolean"}, "company_id": {"type": "many2one"}, "write_date": {"type": "datetime"}},
    "sale.order": {
        "id": {"type": "integer"}, "name": {"type": "char"}, "display_name": {"type": "char"},
        "state": {"type": "selection"}, "active": {"type": "boolean"}, "company_id": {"type": "many2one"},
        "partner_id": {"type": "many2one"}, "opportunity_id": {"type": "many2one"},
        "is_rental_order": {"type": "boolean"}, "rental_start_date": {"type": "datetime"},
        "rental_return_date": {"type": "datetime"}, "duration_days": {"type": "integer"},
        "amount_untaxed": {"type": "monetary"}, "amount_tax": {"type": "monetary"},
        "amount_total": {"type": "monetary"}, "currency_id": {"type": "many2one"},
        "write_date": {"type": "datetime"},
    },
}


def test_normalize_odoo_utc_dt_converts_vietnam_time():
    dt_utc, s = normalize_odoo_utc_dt("2026-12-25T15:00:00+07:00")
    assert s == "2026-12-25 08:00:00"
    assert dt_utc.hour == 8


def test_rental_enabled_flag_gates_strictly():
    defn = ACTIONS["business.sales.rental_create"]
    assert enabled(SimpleNamespace(ENABLE_BUSINESS_ACTIONS=True, ENABLE_BUSINESS_RENTAL=True), defn) is True
    assert enabled(SimpleNamespace(ENABLE_BUSINESS_ACTIONS=True, ENABLE_BUSINESS_RENTAL=False), defn) is False
    assert enabled(SimpleNamespace(ENABLE_BUSINESS_ACTIONS=False, ENABLE_BUSINESS_RENTAL=True), defn) is False


def test_lookup_rental_options_filters_rent_ok_and_fails_closed():
    ctx_ok = _RentalFakeCtx(installed=True)
    svc = BusinessService(ctx_ok)
    svc.company_id = 1
    res = lookup_rental_options(svc, "products", query="bao")
    assert res["status"] == "ok"
    assert [r["id"] for r in res["items"]] == [1662]

    ctx_off = _RentalFakeCtx(installed=False)
    svc_off = BusinessService(ctx_off)
    svc_off.company_id = 1
    assert lookup_rental_options(svc_off, "products")["status"] == "UNSUPPORTED"


def test_build_rental_preview_and_rejections():
    ctx = _RentalFakeCtx(installed=True)
    svc = BusinessService(ctx)
    svc.company_id = 1
    bundle = build_rental_order_values_and_preview(
        svc,
        opportunity_id=19,
        partner_id=18675,
        pricelist_id=1,
        rental_start="2026-12-25T15:00:00+07:00",
        rental_return="2026-12-26T15:00:00+07:00",
        lines=[{"product_id": 1662, "quantity": 3}],
    )
    prev = bundle["preview"]
    assert prev["is_rental_order"] is True
    assert prev["duration_days"] == 1
    assert prev["amount_untaxed"] == 13888889.0
    assert prev["amount_tax"] == 1111111.0
    assert prev["amount_total"] == 15000000.0
    assert bundle["create_values"]["rental_start_date"] == "2026-12-25 08:00:00"
    assert bundle["create_values"]["rental_return_date"] == "2026-12-26 08:00:00"
    assert not any(m == "create" for _, m, _, _ in ctx.calls)

    with pytest.raises(RentalUnavailableError, match="Cho thuê"):
        build_rental_order_values_and_preview(
            svc, opportunity_id=19, partner_id=18675, pricelist_id=1,
            rental_start="2026-12-25T15:00:00+07:00", rental_return="2026-12-26T15:00:00+07:00",
            lines=[{"product_id": 1663, "quantity": 1}],
        )
    with pytest.raises(RentalUnavailableError, match="sau thời điểm bắt đầu"):
        build_rental_order_values_and_preview(
            svc, opportunity_id=19, partner_id=18675, pricelist_id=1,
            rental_start="2026-12-26T15:00:00+07:00", rental_return="2026-12-25T15:00:00+07:00",
            lines=[{"product_id": 1662, "quantity": 1}],
        )
    with pytest.raises(RentalUnavailableError, match="cơ hội"):
        build_rental_order_values_and_preview(
            svc, opportunity_id=99, partner_id=18675, pricelist_id=1,
            rental_start="2026-12-25T15:00:00+07:00", rental_return="2026-12-26T15:00:00+07:00",
            lines=[{"product_id": 1662, "quantity": 1}],
        )

    svc_bad = BusinessService(_RentalFakeCtx(installed=True, onchange_missing_total=True))
    svc_bad.company_id = 1
    with pytest.raises(RentalUnavailableError, match="đầy đủ"):
        build_rental_order_values_and_preview(
            svc_bad, opportunity_id=19, partner_id=18675, pricelist_id=1,
            rental_start="2026-12-25T15:00:00+07:00", rental_return="2026-12-26T15:00:00+07:00",
            lines=[{"product_id": 1662, "quantity": 1}],
        )


def test_business_service_prepare_and_execute_rental_create_zero_action_confirm():
    ctx = _RentalFakeCtx(installed=True)
    svc = BusinessService(ctx)
    payload = {
        "company_id": 1,
        "values": {
            "opportunity_id": 19,
            "partner_id": 18675,
            "pricelist_id": 1,
            "rental_start_date": "2026-12-25T15:00:00+07:00",
            "rental_return_date": "2026-12-26T15:00:00+07:00",
        },
        "lines": [{"product_id": 1662, "quantity": 3}],
    }
    prep = svc.prepare("business.sales.rental_create", payload)
    assert prep["status"] == "ready"
    assert prep["preview"]["amount_total"] == 15000000.0
    assert not any(m == "create" for _, m, _, _ in ctx.calls)

    stages = []
    out = svc.execute("business.sales.rental_create", prep["payload"], prep["snapshot"], "op_rent_1", lambda s, d: stages.append((s, d)))
    assert out["status"] == "completed"
    assert out["record"]["is_rental_order"] is True
    assert out["record"]["opportunity_id"] == [19, "Cơ hội thuê"]
    assert out["record"]["amount_total"] == 15000000.0
    assert any(s == "rental_created" for s, _ in stages)
    assert not any(m == "action_confirm" for _, m, _, _ in ctx.calls)
    # Check onchange called once in prepare + once in execute re-prepare (NOT a third time in adapters.execute)
    assert sum(1 for _, m, _, _ in ctx.calls if m == "onchange") == 2


def test_business_service_rental_create_missing_fields_returns_needs_information():
    svc = BusinessService(_RentalFakeCtx(installed=True))
    res = svc.prepare("business.sales.rental_create", {"company_id": 1, "values": {}, "lines": []})
    assert res["status"] == "needs_information"
    assert "lines" in res["missing"]
    assert "target_id" not in res["missing"]


def test_rental_routes_gated_by_enable_business_rental(monkeypatch):
    app = FastAPI()
    app.include_router(crm_routes.router)
    from app.internal.security import verify_agent_secret
    app.dependency_overrides[verify_agent_secret] = lambda: True
    app.state.settings = SimpleNamespace(ENABLE_BUSINESS_ACTIONS=True, ENABLE_BUSINESS_RENTAL=False)

    class _DummyCM:
        def __init__(self, ctx):
            self.ctx = ctx

        def __enter__(self):
            return self.ctx

        def __exit__(self, *exc):
            return False

    fake_ctx = _RentalFakeCtx(installed=True)
    monkeypatch.setattr(crm_routes, "authenticated_context", lambda request, user_id, body: _DummyCM(fake_ctx))

    client = TestClient(app)
    body = {"telegram_user_id": 1, "chat_id": 1, "telegram_binding_id": "b", "kind": "products", "query": "bao", "limit": 10}
    r_off = client.post("/internal/v1/users/1/business/crm/rental/options", json=body)
    assert r_off.json()["status"] == "UNSUPPORTED"

    app.state.settings = SimpleNamespace(ENABLE_BUSINESS_ACTIONS=True, ENABLE_BUSINESS_RENTAL=True)
    r_on = client.post("/internal/v1/users/1/business/crm/rental/options", json=body)
    assert r_on.json()["status"] == "ok"
    assert [i["id"] for i in r_on.json()["items"]] == [1662]

    prev_body = {
        "telegram_user_id": 1, "chat_id": 1, "telegram_binding_id": "b",
        "opportunity_id": 19, "partner_id": 18675, "pricelist_id": 1,
        "rental_start_date": "2026-12-25T15:00:00+07:00",
        "rental_return_date": "2026-12-26T15:00:00+07:00",
        "lines": [{"product_id": 1662, "quantity": 3}],
    }
    r_prev = client.post("/internal/v1/users/1/business/crm/rental/preview", json=prev_body)
    assert r_prev.json()["status"] == "ok"
    assert r_prev.json()["preview"]["amount_total"] == 15000000.0

"""True dual-app E2E tests for Odoo Quotations: Telegram chat -> Draft -> Preview -> Create -> Reconciliation -> PDF -> Approval.

Runs BOTH real FastAPI applications (Auth_gateway + Module AI - Agent) in isolated temporary
source copies using separate virtual-environment interpreters on dynamic loopback ports,
with independent temporary SQLite databases and synthetic secrets.

Only external service boundaries are stubbed on loopback:
  1. StatefulFakeQuoteOdoo (real XML-RPC /xmlrpc/2/object + JSON-RPC /jsonrpc)
  2. FakeTelegramServer (real Bot API endpoints: sendMessage, editMessageText, sendDocument, etc.)
  3. Fail-closed LLM configuration (GEMINI_API_KEY empty; deterministic Vietnamese flows need 0 LLM calls)
"""
from __future__ import annotations

import copy
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import xmlrpc.client
from contextlib import suppress
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import httpx
import pytest
from cryptography.fernet import Fernet

from app.db import init_db
from app.models import ActionOperation, OdooCredential, TelegramConnection, User
from app.quotations.pdf_review import QuotationPdfToken
from app.quotations.reconciliation import get_order_reconciliation
from app.quotations.tracking import QuotationRecordLink
from app.security import encrypt_secret
from tests.integration.test_purchase_chat_approval_e2e import (
    FakeTelegramState,
    _find_free_port,
    _match_domain,
    _project,
    _start_fake_telegram,
)


class FakeQuoteOdooState:
    """In-memory stateful Odoo simulator for sale.order quotation lifecycle & Studio approval."""

    def __init__(self) -> None:
        self.lock = threading.RLock()
        self.rpc_log: list[dict[str, Any]] = []
        self.create_payloads: list[dict[str, Any]] = []
        self.drop_after_create = 0
        self.mutate_on_create: dict[str, Any] = {}
        self.mutation_after_mismatch: dict[str, Any] = {}
        self._next_order_id = 200
        self._next_line_id = 2000
        self._next_req_id = 10
        self._next_entry_id = 700
        self._write_seq = 1
        self._init_fixtures()

    def _init_fixtures(self) -> None:
        self.users: dict[int, dict[str, Any]] = {
            10: {
                "id": 10, "name": "Nhân Viên Sale", "login": "sale@e2e.invalid",
                "active": True, "share": False, "tz": "Asia/Bangkok",
                "partner_id": [1010, "Nhân Viên Sale"], "company_ids": [1], "company_id": [1, "Công ty E2E"],
                "groups": ["base.group_user", "sales_team.group_sale_salesman"],
                "all_group_ids": [1, 600],
            },
            11: {
                "id": 11, "name": "Trưởng Phòng KD", "login": "manager@e2e.invalid",
                "active": True, "share": False, "tz": "Asia/Bangkok",
                "partner_id": [1011, "Trưởng Phòng KD"], "company_ids": [1], "company_id": [1, "Công ty E2E"],
                "groups": ["base.group_user", "sales_team.group_sale_manager"],
                "all_group_ids": [1, 601],
            },
        }
        self.secrets = {"sale_secret": 10, "mgr_secret": 11}
        bg = "Ban bảo vệ chăm sóc sức khỏe cán bộ tỉnh Bắc Giang"
        bn = "Ban bảo vệ chăm sóc sức khỏe cán bộ tỉnh Bắc Ninh"
        hg = "Ban bảo vệ chăm sóc sức khỏe cán bộ tỉnh Hậu Giang"
        ag = "Ban bảo vệ chăm sóc sức khỏe cán bộ tỉnh An Giang"
        hag = "Ban bảo vệ chăm sóc sức khỏe cán bộ tỉnh Hà Giang"
        tg = "Ban bảo vệ chăm sóc sức khỏe cán bộ tỉnh Tiền Giang"
        self.partners: dict[int, dict[str, Any]] = {
            50: {
                "id": 50, "name": "Công ty ABC", "display_name": "Công ty ABC",
                "parent_id": False, "company_id": False, "active": True, "is_company": True,
                "property_product_pricelist": [1, "Default (VND)"],
                "property_payment_term_id": [4, "30 ngày"],
                "property_account_position_id": False,
            },
            60: {
                "id": 60, "name": bg, "display_name": bg,
                "parent_id": False, "company_id": False, "active": True, "is_company": True,
                "property_product_pricelist": [1, "Default (VND)"],
                "property_payment_term_id": [4, "30 ngày"],
                "property_account_position_id": False,
            },
            61: {
                "id": 61, "name": "Trường", "display_name": f"{bg}, Trường",
                "parent_id": [60, bg], "company_id": False, "active": True, "is_company": False,
                "email": "truong.bg@e2e.invalid", "phone": "0911000001", "function": "Chuyên viên",
                "property_product_pricelist": [1, "Default (VND)"],
                "property_payment_term_id": [4, "30 ngày"],
                "property_account_position_id": False,
            },
            62: {
                "id": 62, "name": "Lan", "display_name": f"{bg}, Lan",
                "parent_id": [60, bg], "company_id": False, "active": True, "is_company": False,
                "property_product_pricelist": [1, "Default (VND)"],
                "property_payment_term_id": [4, "30 ngày"],
                "property_account_position_id": False,
            },
            70: {
                "id": 70, "name": bn, "display_name": bn,
                "parent_id": False, "company_id": False, "active": True, "is_company": True,
                "property_product_pricelist": [1, "Default (VND)"],
                "property_payment_term_id": [4, "30 ngày"],
                "property_account_position_id": False,
            },
            71: {
                "id": 71, "name": "Trường", "display_name": f"{bn}, Trường",
                "parent_id": [70, bn], "company_id": False, "active": True, "is_company": False,
                "property_product_pricelist": [1, "Default (VND)"],
                "property_payment_term_id": [4, "30 ngày"],
                "property_account_position_id": False,
            },
            80: {
                "id": 80, "name": hg, "display_name": hg,
                "parent_id": False, "company_id": False, "active": True, "is_company": True,
                "property_product_pricelist": [1, "Default (VND)"],
                "property_payment_term_id": [4, "30 ngày"],
                "property_account_position_id": False,
            },
            81: {
                "id": 81, "name": "Trường", "display_name": f"{hg}, Trường",
                "parent_id": [80, hg], "company_id": False, "active": True, "is_company": False,
                "property_product_pricelist": [1, "Default (VND)"],
                "property_payment_term_id": [4, "30 ngày"],
                "property_account_position_id": False,
            },
            82: {"id": 82, "name": ag, "display_name": ag, "parent_id": False, "company_id": False, "active": True, "is_company": True, "property_product_pricelist": [1, "Default (VND)"], "property_payment_term_id": [4, "30 ngày"], "property_account_position_id": False},
            83: {"id": 83, "name": hag, "display_name": hag, "parent_id": False, "company_id": False, "active": True, "is_company": True, "property_product_pricelist": [1, "Default (VND)"], "property_payment_term_id": [4, "30 ngày"], "property_account_position_id": False},
            84: {"id": 84, "name": tg, "display_name": tg, "parent_id": False, "company_id": False, "active": True, "is_company": True, "property_product_pricelist": [1, "Default (VND)"], "property_payment_term_id": [4, "30 ngày"], "property_account_position_id": False},
        }
        self.pricelists: dict[int, dict[str, Any]] = {
            1: {"id": 1, "name": "Default", "display_name": "Default (VND)", "currency_id": [23, "VND"], "company_id": [1, "Công ty E2E"], "active": True},
            3: {"id": 3, "name": "Giá cho KH thương mại", "display_name": "Giá cho KH thương mại (VND)", "currency_id": [23, "VND"], "company_id": [1, "Công ty E2E"], "active": True},
        }
        self.products: dict[int, dict[str, Any]] = {
            101: {"id": 101, "name": "Ghế nhựa", "display_name": "Ghế nhựa", "default_code": "GHE01", "sale_ok": True, "active": True, "list_price": 200_000.0, "uom_id": [1, "Cái"], "taxes_id": [], "currency_id": [23, "VND"], "company_id": False},
            102: {"id": 102, "name": "Bàn gỗ", "display_name": "Bàn gỗ", "default_code": "BAN01", "sale_ok": True, "active": True, "list_price": 500_000.0, "uom_id": [1, "Cái"], "taxes_id": [], "currency_id": [23, "VND"], "company_id": False},
            103: {"id": 103, "name": "Dụng cụ tập cơ bàn, ngón tay Model: SY-HR03E", "display_name": "Dụng cụ tập cơ bàn, ngón tay Model: SY-HR03E", "default_code": "SY-HR03E", "sale_ok": True, "active": True, "list_price": 350_000.0, "uom_id": [1, "Cái"], "taxes_id": [], "currency_id": [23, "VND"], "company_id": False},
            104: {"id": 104, "name": "Thiết bị hỗ trợ khác, ngón tay Model: SY-HR03E", "display_name": "Thiết bị hỗ trợ khác, ngón tay Model: SY-HR03E", "default_code": "SY-HR03E-B", "sale_ok": True, "active": True, "list_price": 999_000.0, "uom_id": [1, "Cái"], "taxes_id": [], "currency_id": [23, "VND"], "company_id": False},
        }
        self.payment_terms: dict[int, dict[str, Any]] = {
            1: {"id": 1, "name": "Thanh toán ngay", "display_name": "Thanh toán ngay", "company_id": False, "active": True},
            4: {"id": 4, "name": "30 ngày", "display_name": "30 ngày", "company_id": False, "active": True},
            5: {"id": 5, "name": "45 ngày", "display_name": "45 ngày", "company_id": False, "active": True},
        }
        self.uoms = {1: {"id": 1, "name": "Cái", "display_name": "Cái", "category_id": [1, "Unit"]}}
        self.currencies = {23: {"id": 23, "name": "VND", "display_name": "VND", "rounding": 1.0}}
        self.companies = {1: {"id": 1, "name": "Công ty E2E", "display_name": "Công ty E2E", "currency_id": [23, "VND"]}}
        self.orders: dict[int, dict[str, Any]] = {}
        self.lines: dict[int, dict[str, Any]] = {}
        self.studio_rules: list[dict[str, Any]] = [
            {
                "id": 1, "model_name": "sale.order", "method": "action_confirm", "action_id": False,
                "name": "Duyệt báo giá cấp 1", "active": True, "approver_ids": [11],
                "approval_group_id": False, "exclusive_user": False, "domain": False,
                "notification_order": 1, "can_validate": True,
            },
        ]
        self.studio_requests: dict[int, dict[str, Any]] = {}
        self.studio_entries: dict[int, dict[str, Any]] = {}
        self.activities: dict[int, dict[str, Any]] = {}
        self._next_activity_id = 5000
        self.composers: dict[int, dict[str, Any]] = {}
        self.attachments: dict[int, dict[str, Any]] = {}
        self._next_composer_id = 3000
        self._next_attachment_id = 4000
        self.user_has_group_map = {10: {"base.group_user", "sales_team.group_sale_salesman"}, 11: {"base.group_user", "sales_team.group_sale_manager"}}

    def _next_write_date(self) -> str:
        self._write_seq += 1
        return f"2026-12-24 10:00:{self._write_seq % 60:02d}"

    def count_rpc(self, model: str, method: str) -> int:
        with self.lock:
            return sum(1 for r in self.rpc_log if r["model"] == model and r["method"] == method)

    def _price_for(self, pricelist_id: int, product_id: int) -> float:
        if pricelist_id == 3 and product_id == 101:
            return 180_000.0
        return float(self.products[product_id]["list_price"])

    def _fields_get(self, model: str) -> dict[str, Any]:
        if model == "sale.order":
            return {
                "id": {"type": "integer"}, "name": {"type": "char", "readonly": True}, "state": {"type": "selection"},
                "write_date": {"type": "datetime", "readonly": True}, "create_uid": {"type": "many2one", "relation": "res.users"},
                "partner_id": {"type": "many2one", "relation": "res.partner", "required": True},
                "partner_invoice_id": {"type": "many2one", "relation": "res.partner"},
                "partner_shipping_id": {"type": "many2one", "relation": "res.partner"},
                "company_id": {"type": "many2one", "relation": "res.company"},
                "pricelist_id": {"type": "many2one", "relation": "product.pricelist"},
                "currency_id": {"type": "many2one", "relation": "res.currency"},
                "payment_term_id": {"type": "many2one", "relation": "account.payment.term"},
                "validity_date": {"type": "date"}, "date_order": {"type": "datetime"},
                "user_id": {"type": "many2one", "relation": "res.users"},
                "fiscal_position_id": {"type": "many2one", "relation": "account.fiscal.position"},
                "amount_untaxed": {"type": "monetary", "readonly": True},
                "amount_tax": {"type": "monetary", "readonly": True},
                "amount_total": {"type": "monetary", "readonly": True},
                "order_line": {"type": "one2many", "relation": "sale.order.line"},
                "note": {"type": "html"}, "client_order_ref": {"type": "char"}, "origin": {"type": "char"},
            }
        if model == "sale.order.line":
            return {
                "id": {"type": "integer"}, "write_date": {"type": "datetime", "readonly": True},
                "product_id": {"type": "many2one", "relation": "product.product", "required": True},
                "name": {"type": "text"}, "product_uom_qty": {"type": "float"},
                "product_uom_id": {"type": "many2one", "relation": "uom.uom"},
                "price_unit": {"type": "float", "readonly": False}, "discount": {"type": "float"},
                "tax_ids": {"type": "many2many", "relation": "account.tax"},
                "price_subtotal": {"type": "monetary", "readonly": True},
                "price_tax": {"type": "monetary", "readonly": True},
                "price_total": {"type": "monetary", "readonly": True},
                "customer_lead": {"type": "float"},
            }
        if model == "product.pricelist":
            return {"id": {"type": "integer"}, "name": {"type": "char"}, "display_name": {"type": "char"}, "currency_id": {"type": "many2one", "relation": "res.currency"}, "company_id": {"type": "many2one", "relation": "res.company"}, "active": {"type": "boolean"}}
        if model == "res.partner":
            return {"id": {"type": "integer"}, "name": {"type": "char"}, "display_name": {"type": "char"}, "parent_id": {"type": "many2one"}, "email": {"type": "char"}, "phone": {"type": "char"}, "function": {"type": "char"}, "company_id": {"type": "many2one"}, "active": {"type": "boolean"}, "is_company": {"type": "boolean"}, "property_product_pricelist": {"type": "many2one"}, "property_payment_term_id": {"type": "many2one"}, "property_account_position_id": {"type": "many2one"}}
        if model == "product.product":
            return {"id": {"type": "integer"}, "name": {"type": "char"}, "display_name": {"type": "char"}, "default_code": {"type": "char"}, "sale_ok": {"type": "boolean"}, "active": {"type": "boolean"}, "list_price": {"type": "float"}, "uom_id": {"type": "many2one"}, "taxes_id": {"type": "many2many"}, "currency_id": {"type": "many2one"}, "company_id": {"type": "many2one"}}
        if model == "uom.uom":
            return {"id": {"type": "integer"}, "name": {"type": "char"}, "display_name": {"type": "char"}, "category_id": {"type": "many2one"}}
        if model == "res.company":
            return {"id": {"type": "integer"}, "name": {"type": "char"}, "display_name": {"type": "char"}, "currency_id": {"type": "many2one"}}
        if model == "res.currency":
            return {"id": {"type": "integer"}, "name": {"type": "char"}, "display_name": {"type": "char"}, "rounding": {"type": "float"}}
        if model == "account.payment.term":
            return {"id": {"type": "integer"}, "name": {"type": "char"}, "display_name": {"type": "char"}, "company_id": {"type": "many2one"}, "active": {"type": "boolean"}}
        return {"id": {"type": "integer"}, "name": {"type": "char"}, "display_name": {"type": "char"}, "company_id": {"type": "many2one"}}

    def execute_kw(self, uid: int, secret: str, model: str, method: str, args: list[Any], kwargs: dict[str, Any] | None = None) -> Any:
        kwargs = kwargs or {}
        if self.secrets.get(secret) != uid:
            raise RuntimeError("Access Denied")
        with self.lock:
            self.rpc_log.append({"uid": uid, "model": model, "method": method})
            if method == "fields_get":
                return self._fields_get(model)
            if method == "check_access_rights":
                return True
            if method == "has_group":
                return bool(args and args[0] in self.user_has_group_map.get(uid, set()))
            if model == "ir.module.module" and method == "search_read":
                return [{"name": "sale_management", "state": "installed"}]
            if model == "res.users" and method in ("read", "search_read"):
                if method == "read":
                    return [copy.deepcopy(self.users[i]) for i in args[0] if i in self.users]
                return [copy.deepcopy(u) for u in self.users.values() if _match_domain(u, args[0] if args else [])]
            if model == "res.users" and method == "has_group":
                return bool(args and args[0] in self.user_has_group_map.get(uid, set()))
            if model in ("res.partner", "product.pricelist", "product.product", "account.payment.term", "uom.uom", "res.currency", "res.company"):
                table = {
                    "res.partner": self.partners, "product.pricelist": self.pricelists,
                    "product.product": self.products, "account.payment.term": self.payment_terms,
                    "uom.uom": self.uoms, "res.currency": self.currencies, "res.company": self.companies,
                }[model]
                if method == "read":
                    return [_project(table[i], kwargs.get("fields")) for i in args[0] if i in table]
                if method == "search_count":
                    return sum(1 for r in table.values() if _match_domain(r, args[0] if args else []))
                if method == "search_read":
                    rows = [r for r in table.values() if _match_domain(r, args[0] if args else [])]
                    off = int(kwargs.get("offset") or 0)
                    lim = kwargs.get("limit")
                    rows = rows[off:off + lim] if lim else rows[off:]
                    return [_project(r, kwargs.get("fields")) for r in rows]
                return []
            if model == "sale.order" and method == "default_get":
                return {"validity_date": "2027-01-31", "payment_term_id": 4}
            if model == "sale.order.line" and method == "onchange":
                vals = args[1] or {}
                pl_id = (vals.get("order_id") or {}).get("pricelist_id") or 1
                pid = vals.get("product_id")
                qty = float(vals.get("product_uom_qty") or 1.0)
                pu = float(vals["price_unit"]) if vals.get("price_unit") is not None else self._price_for(pl_id, pid)
                sub = round(pu * qty, 2)
                return {"value": {
                    "name": self.products[pid]["display_name"],
                    "product_uom_id": self.products[pid]["uom_id"][0],
                    "price_unit": pu,
                    "tax_ids": [[6, 0, []]],
                    "discount": 0.0,
                    "price_subtotal": sub,
                    "price_tax": 0.0,
                    "price_total": sub,
                }}
            if model == "sale.order" and method == "onchange":
                vals = args[1] or {}
                pl_id = vals.get("pricelist_id") or 1
                total = 0.0
                for cmd in vals.get("order_line") or []:
                    d = cmd[2]
                    pu = float(d["price_unit"]) if d.get("price_unit") is not None else self._price_for(pl_id, d["product_id"])
                    total += round(pu * float(d.get("product_uom_qty") or 1.0), 2)
                return {"value": {
                    "partner_id": vals.get("partner_id"),
                    "pricelist_id": pl_id,
                    "payment_term_id": vals.get("payment_term_id") or 4,
                    "validity_date": vals.get("validity_date") or "2027-01-31",
                    "currency_id": 23,
                    "amount_untaxed": total,
                    "amount_tax": 0.0,
                    "amount_total": total,
                }}
            if model == "sale.order" and method == "create":
                vals = copy.deepcopy(args[0])
                self.create_payloads.append(copy.deepcopy(vals))
                oid = self._next_order_id
                self._next_order_id += 1
                pl_id = vals.get("pricelist_id") or 1
                line_ids = []
                total = 0.0
                for cmd in vals.get("order_line") or []:
                    ld = cmd[2]
                    lid = self._next_line_id
                    self._next_line_id += 1
                    pid = ld["product_id"]
                    qty = float(ld.get("product_uom_qty") or 1.0)
                    pu = float(ld["price_unit"]) if ld.get("price_unit") is not None else self._price_for(pl_id, pid)
                    if "line_price_unit" in self.mutate_on_create:
                        pu = float(self.mutate_on_create["line_price_unit"])
                    sub = round(pu * qty, 2)
                    total += sub
                    self.lines[lid] = {
                        "id": lid, "write_date": self._next_write_date(), "write_uid": [uid, self.users[uid]["name"]],
                        "company_id": [1, "Công ty E2E"],
                        "product_id": [pid, self.products[pid]["display_name"]], "name": ld.get("name") or self.products[pid]["display_name"],
                        "product_uom_qty": qty, "product_uom_id": [1, "Cái"], "price_unit": pu, "discount": 0.0,
                        "tax_ids": [], "price_subtotal": sub, "price_tax": 0.0, "price_total": sub, "customer_lead": 0.0,
                    }
                    line_ids.append(lid)
                pt_id = int(self.mutate_on_create.get("payment_term_id") or vals.get("payment_term_id") or 4)
                vdate = str(self.mutate_on_create.get("validity_date") or vals.get("validity_date") or "2027-01-31")
                amt_total = float(self.mutate_on_create.get("amount_total", total))
                self.orders[oid] = {
                    "id": oid, "name": f"S00{oid}", "state": "draft", "write_date": self._next_write_date(),
                    "write_uid": [uid, self.users[uid]["name"]], "create_uid": [uid, self.users[uid]["name"]],
                    "company_id": [1, "Công ty E2E"], "currency_id": [23, "VND"],
                    "partner_id": [vals["partner_id"], self.partners[vals["partner_id"]]["display_name"]],
                    "pricelist_id": [pl_id, self.pricelists[pl_id]["display_name"]],
                    "payment_term_id": [pt_id, self.payment_terms[pt_id]["display_name"]],
                    "validity_date": vdate, "date_order": "2026-12-24 10:00:00",
                    "user_id": [vals.get("user_id") or uid, self.users[vals.get("user_id") or uid]["name"]],
                    "amount_untaxed": total, "amount_tax": 0.0, "amount_total": amt_total,
                    "order_line": line_ids, "note": "", "client_order_ref": "", "origin": "",
                }
                if self.drop_after_create > 0:
                    self.drop_after_create -= 1
                    raise ConnectionResetError("Simulated network drop after Odoo create!")
                return oid
            if model == "sale.order" and method in ("read", "search_read"):
                if method == "read":
                    return [_project(self.orders[i], kwargs.get("fields")) for i in args[0] if i in self.orders]
                rows = [r for r in self.orders.values() if _match_domain(r, args[0] if args else [])]
                return [_project(r, kwargs.get("fields")) for r in rows]
            if model == "sale.order.line" and method == "read":
                return [_project(self.lines[i], kwargs.get("fields")) for i in args[0] if i in self.lines]
            if model == "sale.order.line" and method == "search_read":
                rows = [r for r in self.lines.values() if _match_domain(r, args[0] if args else [])]
                return [_project(r, kwargs.get("fields")) for r in rows]
            if model == "sale.order.line" and method == "search_count":
                return sum(1 for r in self.lines.values() if _match_domain(r, args[0] if args else []))
            if model == "ir.model.data" and method == "check_object_reference":
                if args == ["sale", "action_report_saleorder"]:
                    return ["ir.actions.report", 901]
                if args == ["sale", "email_template_edi_sale"]:
                    return ["mail.template", 902]
                return [False, False]
            if model == "ir.actions.report" and method == "search_read":
                return [{"id": 901, "model": "sale.order", "report_type": "qweb-pdf", "group_ids": []}]
            if model == "mail.template" and method == "read":
                return [{"id": 902, "model": "sale.order", "report_template_ids": [901], "attachment_ids": []}]
            if model == "mail.compose.message":
                if method == "create":
                    import base64
                    cid = self._next_composer_id
                    self._next_composer_id += 1
                    aid = self._next_attachment_id
                    self._next_attachment_id += 1
                    res_ids = json.loads(args[0].get("res_ids") or "[]")
                    oname = self.orders[res_ids[0]]["name"] if res_ids and res_ids[0] in self.orders else "quote"
                    pdf_bytes = f"%PDF-1.4\n% {oname}\n%%EOF".encode("utf-8")
                    self.attachments[aid] = {
                        "id": aid, "name": f"{oname}.pdf", "res_model": "mail.compose.message",
                        "res_id": 0, "create_uid": [uid, self.users[uid]["name"]],
                        "type": "binary", "mimetype": "application/pdf",
                        "file_size": len(pdf_bytes), "datas": base64.b64encode(pdf_bytes).decode("ascii"),
                    }
                    self.composers[cid] = {"id": cid, "attachment_ids": [aid]}
                    return cid
                if method == "read":
                    return [copy.deepcopy(self.composers[i]) for i in args[0] if i in self.composers]
            if model == "ir.attachment" and method == "search_read":
                rows = [r for r in self.attachments.values() if _match_domain(r, args[0] if args else [])]
                return [_project(r, kwargs.get("fields")) for r in rows]
            if model == "ir.model.access" and method == "check":
                return True
            if model == "ir.actions.act_window" and method == "search_read":
                return []
            if model == "sale.order" and method == "write":
                for oid in args[0]:
                    self.orders[oid].update(args[1])
                    self.orders[oid]["write_date"] = self._next_write_date()
                return True
            if model == "sale.order.line" and method == "write":
                for lid in args[0]:
                    ln = self.lines[lid]
                    ln.update(args[1])
                    sub = round(float(ln["price_unit"]) * float(ln["product_uom_qty"]), 2)
                    ln["price_subtotal"] = sub
                    ln["price_total"] = sub
                    ln["write_date"] = self._next_write_date()
                return True
            if model == "studio.approval.rule":
                if method == "search_read":
                    return [copy.deepcopy(r) for r in self.studio_rules if _match_domain(r, args[0] if args else [])]
                if method == "get_approval_spec":
                    spec_items = args[0] if args and isinstance(args[0], list) else []
                    spec_in = spec_items[0] if spec_items and isinstance(spec_items[0], dict) else {}
                    res_id = int(spec_in.get("res_id") or 0)
                    meth = str(spec_in.get("method") or "action_confirm")
                    entries = [copy.deepcopy(e) for e in self.studio_entries.values() if e["res_id"] == res_id]
                    all_rules = {}
                    rule_ids = []
                    for r in self.studio_rules:
                        rc = copy.deepcopy(r)
                        rc["can_validate"] = uid in (rc.get("approver_ids") or [])
                        all_rules[str(rc["id"])] = rc
                        rule_ids.append(rc["id"])
                    return {
                        "all_rules": all_rules,
                        "sale.order": [[[res_id, meth, False], {"rules": rule_ids, "entries": entries}]],
                    }
                if method == "set_approval":
                    raw_rule = args[0][0] if args and isinstance(args[0], (list, tuple)) else args[0]
                    rule_id = int(raw_rule)
                    res_id = int(kwargs["res_id"] if "res_id" in kwargs else args[1])
                    approved = bool(kwargs["approved"]) if "approved" in kwargs else True
                    eid = self._next_entry_id
                    self._next_entry_id += 1
                    self.studio_entries[eid] = {
                        "id": eid, "rule_id": [rule_id, "Duyệt báo giá cấp 1"], "res_id": res_id,
                        "user_id": [uid, self.users[uid]["name"]], "approved": approved,
                        "model": "sale.order", "method": "action_confirm",
                    }
                    return True
                if method == "delete_approval":
                    raw_rule = args[0][0] if args and isinstance(args[0], (list, tuple)) else args[0]
                    rule_id = int(raw_rule)
                    res_id = int(kwargs["res_id"] if "res_id" in kwargs else args[1])
                    eid = self._next_entry_id
                    self._next_entry_id += 1
                    self.studio_entries[eid] = {
                        "id": eid, "rule_id": [rule_id, "Duyệt báo giá cấp 1"], "res_id": res_id,
                        "user_id": [uid, self.users[uid]["name"]], "approved": False,
                        "model": "sale.order", "method": "action_confirm",
                    }
                    return True
            if model == "studio.approval.request":
                if method == "search_read":
                    return [copy.deepcopy(r) for r in self.studio_requests.values() if _match_domain(r, args[0] if args else [])]
                if method == "create":
                    rid = self._next_req_id
                    self._next_req_id += 1
                    rec = {"id": rid, **args[0]}
                    self.studio_requests[rid] = rec
                    return rid
            if model == "ir.model" and method == "search_read":
                return [{"id": 77, "model": "sale.order"}]
            if model == "ir.model.data" and method == "search_read":
                return [{"id": 88, "res_id": 4, "module": "mail", "name": "mail_activity_data_todo", "model": "mail.activity.type"}]
            if model == "mail.activity":
                if method == "search_read":
                    rows = [r for r in self.activities.values() if _match_domain(r, args[0] if args else [])]
                    return [_project(r, kwargs.get("fields")) for r in rows]
                if method == "create":
                    aid = self._next_activity_id
                    self._next_activity_id += 1
                    vals = args[0]
                    act_uid = int(vals.get("user_id") or 11)
                    self.activities[aid] = {
                        "id": aid, "res_model": "sale.order", "res_id": int(vals.get("res_id") or 0),
                        "user_id": [act_uid, self.users[act_uid]["name"]], "summary": vals.get("summary") or "Grant Approval",
                    }
                    return aid
            if model == "studio.approval.rule" and method == "check_approval":
                res_id = int(args[1]) if len(args) > 1 else 0
                rid = self._next_req_id
                self._next_req_id += 1
                self.studio_requests[rid] = {
                    "id": rid, "rule_id": [1, "Duyệt báo giá cấp 1"], "res_id": res_id, "method": "action_confirm",
                }
                return {"approved": False, "rules": [{"id": 1}]}
            if model == "studio.approval.rule" and method == "create_request":
                rid = self._next_req_id
                self._next_req_id += 1
                self.studio_requests[rid] = {"id": rid, "rule_id": [1, "Duyệt báo giá cấp 1"], "res_id": args[1] if len(args) > 1 else 0}
                return True
            if model == "studio.approval.entry":
                if method == "search_read":
                    return [copy.deepcopy(e) for e in self.studio_entries.values() if _match_domain(e, args[0] if args else [])]
            if model == "ir.actions.report" and method == "_render_qweb_pdf":
                return [b"%PDF-1.4\n%E2E-SYNTHETIC\n%%EOF", "pdf"]
            if model == "mail.message" and method == "search_read":
                return []
            return []


def _start_fake_quote_odoo(state: FakeQuoteOdooState):
    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            raw = self.rfile.read(int(self.headers.get("Content-Length", "0")))
            if self.path.startswith("/xmlrpc/2/object"):
                params, method = xmlrpc.client.loads(raw)
                try:
                    if method == "execute_kw":
                        _db, uid, secret, model, m, m_args = params[:6]
                        m_kw = params[6] if len(params) > 6 else {}
                        res = state.execute_kw(uid, secret, model, m, list(m_args), dict(m_kw))
                    else:
                        res = []
                    body = xmlrpc.client.dumps((res,), methodresponse=True, allow_none=True).encode("utf-8")
                except Exception as exc:
                    body = xmlrpc.client.dumps(xmlrpc.client.Fault(1, str(exc)), allow_none=True).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "text/xml")
                self.end_headers()
                self.wfile.write(body)
                return
            if self.path.startswith("/jsonrpc"):
                data = json.loads(raw.decode("utf-8"))
                p = data.get("params") or {}
                svc_args = p.get("args") or []
                try:
                    if p.get("service") == "object" and p.get("method") == "execute_kw":
                        _db, uid, secret, model, m, m_args = svc_args[:6]
                        m_kw = svc_args[6] if len(svc_args) > 6 else {}
                        res = state.execute_kw(uid, secret, model, m, list(m_args), dict(m_kw))
                    else:
                        res = []
                    resp = {"jsonrpc": "2.0", "id": data.get("id"), "result": res}
                except Exception as exc:
                    resp = {"jsonrpc": "2.0", "id": data.get("id"), "error": {"code": 200, "message": str(exc)}}
                body = json.dumps(resp).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(body)
                return
            self.send_response(404)
            self.end_headers()

        def log_message(self, format, *args):
            pass

    srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, srv.server_address[1]


class DualAppQuoteHarness:
    def __init__(self, tmp_path: Path) -> None:
        self.tmp_path = tmp_path
        self.odoo = FakeQuoteOdooState()
        self.tg = FakeTelegramState()
        self.odoo_srv, self.odoo_port = _start_fake_quote_odoo(self.odoo)
        self.tg_srv, self.tg_port = _start_fake_telegram(self.tg)
        self.odoo_url = f"http://127.0.0.1:{self.odoo_port}"
        self.gw_port = _find_free_port()
        self.agent_port = _find_free_port()
        self.gw_to_agent_secret = "e2e_gw_to_agent_quote_secret_001"
        self.agent_to_gw_secret = "e2e_agent_to_gw_quote_secret_002"
        self.webhook_secret = "e2e_tg_quote_webhook_secret_003"
        self.bot_token = "888888:E2E_QUOTE_SYNTHETIC_BOT_TOKEN"
        self.fernet_key = Fernet.generate_key().decode()
        self.db_path = tmp_path / "gw_quote_e2e.db"
        self.db_url = f"sqlite:///{self.db_path}"
        self.agent_data_dir = tmp_path / "agent_data"
        self.agent_data_dir.mkdir(parents=True, exist_ok=True)
        self._update_id = 5000

        self.gw_repo = Path(os.environ.get("E2E_GATEWAY_REPO", str(Path(__file__).resolve().parents[2]))).resolve()
        self.agent_repo = Path(os.environ.get("E2E_AGENT_REPO", str(self.gw_repo.parent / "Module AI - Agent"))).resolve()
        self.gw_python = Path(os.environ.get("E2E_GATEWAY_PYTHON", str(self.gw_repo / ".venv/Scripts/python.exe")))
        self.agent_python = Path(os.environ.get("E2E_AGENT_PYTHON", str(self.agent_repo / ".venv/Scripts/python.exe")))
        if not self.gw_python.exists():
            self.gw_python = Path(sys.executable)

        ignore = shutil.ignore_patterns(
            ".env", ".env.*", "*.env", "*.pem", "*.key", "__pycache__", "*.pyc",
            ".agent_data", "data", "*.db", "*.db-*", "*.sqlite*", "*.log", ".venv", ".git",
        )
        self.gw_copy = tmp_path / "gw_src"
        self.agent_copy = tmp_path / "agent_src"
        self.gw_copy.mkdir()
        for d in ("alembic", "app", "tests"):
            shutil.copytree(self.gw_repo / d, self.gw_copy / d, ignore=ignore)
        for f in ("alembic.ini", "pyproject.toml"):
            if (self.gw_repo / f).exists():
                shutil.copy2(self.gw_repo / f, self.gw_copy / f)
        self.agent_copy.mkdir()
        shutil.copytree(self.agent_repo / "app", self.agent_copy / "app", ignore=ignore)
        if (self.agent_repo / "pyproject.toml").exists():
            shutil.copy2(self.agent_repo / "pyproject.toml", self.agent_copy / "pyproject.toml")

        self.engine, self.session_factory = init_db(self.db_url)
        with self.session_factory() as db:
            for uid, odoo_uid, login, name, tg_id, bind_id, raw_secret in (
                (1, 10, "sale@e2e.invalid", "Nhân Viên Sale", 2001, "bind_sale", "sale_secret"),
                (2, 11, "manager@e2e.invalid", "Trưởng Phòng KD", 2002, "bind_mgr", "mgr_secret"),
            ):
                db.add(User(id=uid, tenant=self.odoo_url, database="e2e_odoo_db", odoo_uid=odoo_uid, login=login, name=name, active=True))
                db.flush()
                db.add(TelegramConnection(user_id=uid, telegram_user_id=tg_id, private_chat_id=tg_id, username=f"q_{uid}", binding_id=bind_id, status="connected"))
                db.add(OdooCredential(user_id=uid, credential_kind="password", encrypted_secret=encrypt_secret(raw_secret, self.fernet_key)))
            db.commit()

        self._agent_log = open(tmp_path / "agent.log", "w", encoding="utf-8")
        self._gw_log = open(tmp_path / "gateway.log", "w", encoding="utf-8")
        self.agent_proc = None
        self.gw_proc = None

    def _base_env(self) -> dict[str, str]:
        return {k: os.environ[k] for k in ("SystemRoot", "SystemDrive", "WINDIR", "ComSpec", "PATH", "PATHEXT", "NUMBER_OF_PROCESSORS", "PROCESSOR_ARCHITECTURE", "OS") if k in os.environ}

    def start(self) -> None:
        aenv = {**self._base_env(), "INTEGRATION_MODE": "gateway", "GATEWAY_BASE_URL": f"http://127.0.0.1:{self.gw_port}",
                "GATEWAY_TO_AGENT_SECRET": self.gw_to_agent_secret, "AGENT_TO_GATEWAY_SECRET": self.agent_to_gw_secret,
                "AGENT_DATA_DIR": str(self.agent_data_dir), "ENABLE_BUSINESS_ACTIONS": "true",
                "ENABLE_QUOTATIONS": "true", "ENABLE_QUOTATION_APPROVAL_FLOW": "true",
                "ENABLE_TWO_STAGE_ROUTER": "false", "GEMINI_API_KEY": "",
                "PYTHONPATH": str(self.agent_copy), "HOME": str(self.tmp_path), "USERPROFILE": str(self.tmp_path), "TEMP": str(self.tmp_path), "TMP": str(self.tmp_path)}
        self.agent_proc = subprocess.Popen([str(self.agent_python), "-I", "-B", "-X", "utf8", "-m", "uvicorn", "app.main:app", "--host", "127.0.0.1", "--port", str(self.agent_port)],
                                           cwd=str(self.agent_copy), env=aenv, stdout=self._agent_log, stderr=subprocess.STDOUT)
        self._wait_ready(f"http://127.0.0.1:{self.agent_port}/")
        genv = {**self._base_env(), "PYTHONPATH": str(self.gw_copy), "HOME": str(self.tmp_path), "USERPROFILE": str(self.tmp_path), "TEMP": str(self.tmp_path), "TMP": str(self.tmp_path),
                "E2E_GW_TO_AGENT_SECRET": self.gw_to_agent_secret, "E2E_AGENT_TO_GW_SECRET": self.agent_to_gw_secret,
                "E2E_WEBHOOK_SECRET": self.webhook_secret, "E2E_BOT_TOKEN": self.bot_token, "E2E_ENCRYPTION_KEY": self.fernet_key}
        launcher = str(self.gw_copy / "tests/integration/run_quotation_e2e_gateway.py")
        self.gw_proc = subprocess.Popen([str(self.gw_python), "-I", "-B", "-X", "utf8", launcher, "--port", str(self.gw_port), "--db-url", self.db_url,
                                        "--agent-url", f"http://127.0.0.1:{self.agent_port}", "--tg-mock-url", f"http://127.0.0.1:{self.tg_port}"],
                                        cwd=str(self.gw_copy), env=genv, stdout=self._gw_log, stderr=subprocess.STDOUT)
        self._wait_ready(f"http://127.0.0.1:{self.gw_port}/healthz")

    def _wait_ready(self, url: str, timeout: float = 60.0) -> None:
        deadline = time.time() + timeout
        while time.time() < deadline:
            try:
                if httpx.get(url, timeout=1.0).status_code in (200, 404):
                    return
            except Exception:
                pass
            time.sleep(0.25)
        raise RuntimeError(f"Service did not start at {url}")

    def close(self) -> None:
        for proc in (self.gw_proc, self.agent_proc):
            if proc and proc.poll() is None:
                proc.terminate()
                with suppress(Exception):
                    proc.wait(timeout=5)
        for srv in (self.tg_srv, self.odoo_srv):
            with suppress(Exception):
                srv.shutdown()
        for fh in (self._gw_log, self._agent_log):
            with suppress(Exception):
                fh.close()
        with suppress(Exception):
            self.engine.dispose()

    def send_text(self, tg_user_id: int, text: str, *, wait_reply: bool = True, timeout: float = 25.0) -> list[dict[str, Any]]:
        self._update_id += 1
        seq = self.tg.last_seq()
        payload = {"update_id": self._update_id, "message": {"message_id": self._update_id, "date": int(time.time()), "chat": {"id": tg_user_id, "type": "private"}, "from": {"id": tg_user_id, "is_bot": False, "first_name": "E2E"}, "text": text}}
        r = httpx.post(f"http://127.0.0.1:{self.gw_port}/webhooks/telegram", json=payload, headers={"X-Telegram-Bot-Api-Secret-Token": self.webhook_secret}, timeout=10.0)
        assert r.status_code == 200
        if not wait_reply:
            return []
        self.tg.wait_for(tg_user_id, after_seq=seq, timeout=timeout)
        return self.tg.substantive_for(tg_user_id, after_seq=seq)

    def send_callback(self, tg_user_id: int, message: dict[str, Any], data: str, *, wait_reply: bool = True, timeout: float = 25.0) -> list[dict[str, Any]]:
        self._update_id += 1
        seq = self.tg.last_seq()
        cb_id = f"cb_{self._update_id}"
        payload = {"update_id": self._update_id, "callback_query": {"id": cb_id, "from": {"id": tg_user_id, "is_bot": False, "first_name": "E2E"}, "message": {"message_id": message["message_id"], "chat": {"id": tg_user_id, "type": "private"}}, "data": data}}
        r = httpx.post(f"http://127.0.0.1:{self.gw_port}/webhooks/telegram", json=payload, headers={"X-Telegram-Bot-Api-Secret-Token": self.webhook_secret}, timeout=10.0)
        assert r.status_code == 200
        if not wait_reply:
            self.tg.wait_for_callback_answer(cb_id, timeout=timeout)
            return self.tg.substantive_for(tg_user_id, after_seq=seq)
        self.tg.wait_for(tg_user_id, after_seq=seq, timeout=timeout)
        return self.tg.substantive_for(tg_user_id, after_seq=seq)

    def find_button(self, messages: list[dict[str, Any]], label_substring: str) -> tuple[dict[str, Any], str]:
        for msg in reversed(messages):
            for btn in self.tg.buttons_of(msg):
                if label_substring.casefold() in str(btn.get("text") or "").casefold() and btn.get("callback_data"):
                    return msg, str(btn["callback_data"])
        raise AssertionError(f"Button containing {label_substring!r} not found in {messages}")


@pytest.fixture
def q_e2e(tmp_path: Path):
    h = DualAppQuoteHarness(tmp_path)
    h.start()
    try:
        yield h
    finally:
        h.close()


def _create_quote_via_chat(h: DualAppQuoteHarness) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    h.send_text(2001, "Tạo báo giá cho Công ty ABC\nGhế nhựa số lượng 2\nBảng giá: Default\nHết hạn 31/01/2027\nThanh toán 30 ngày")
    deadline = time.time() + 20
    confirm_msg = confirm_cb = None
    while time.time() < deadline:
        msgs = h.tg.substantive_for(2001)
        try:
            confirm_msg, confirm_cb = h.find_button(msgs, "Tạo báo giá này")
            break
        except AssertionError:
            time.sleep(0.3)
    assert confirm_msg is not None and confirm_cb is not None, (
        f"Confirm button missing: {h.tg.substantive_for(2001)}\n"
        f"--- AGENT LOG ---\n{Path(h.tmp_path / 'agent.log').read_text(encoding='utf-8', errors='replace')[-2000:]}\n"
        f"--- GW LOG ---\n{Path(h.tmp_path / 'gateway.log').read_text(encoding='utf-8', errors='replace')[-2000:]}"
    )
    h.send_callback(2001, confirm_msg, confirm_cb)
    # Wait for QuoteExecutionWorker to finish and send PDF.
    deadline = time.time() + 30
    while time.time() < deadline:
        if h.odoo.count_rpc("sale.order", "create") >= 1 and any(m.get("method") == "sendDocument" for m in h.tg.substantive_for(2001)):
            break
        time.sleep(0.3)
    assert h.odoo.count_rpc("sale.order", "create") == 1, (
        f"Expected 1 sale.order.create, got {h.odoo.count_rpc('sale.order', 'create')}\n"
        f"TG msgs: {h.tg.substantive_for(2001)}\n"
        f"--- AGENT LOG ---\n{Path(h.tmp_path / 'agent.log').read_text(encoding='utf-8', errors='replace')[-2000:]}\n"
        f"--- GW LOG ---\n{Path(h.tmp_path / 'gateway.log').read_text(encoding='utf-8', errors='replace')[-2500:]}"
    )
    return h.tg.substantive_for(2001), next(iter(h.odoo.orders.values()))


def test_e2e_quote_01_matched_create_pdf_and_approval(q_e2e: DualAppQuoteHarness):
    # B5 + B3a/B3b/B3c: Start with Công ty ABC (customer A), switch to Trường under Ban Bắc Giang (customer B),
    # verify full display_name in preview, exact child partner_id=61 in create payload AND readback.
    bg_truong = "Ban bảo vệ chăm sóc sức khỏe cán bộ tỉnh Bắc Giang, Trường"
    q_e2e.send_text(2001, "Tạo báo giá cho Công ty ABC\nGhế nhựa số lượng 2\nBảng giá: Default\nHết hạn 31/01/2027\nThanh toán 30 ngày")
    deadline = time.time() + 20
    while time.time() < deadline:
        try:
            q_e2e.find_button(q_e2e.tg.substantive_for(2001), "Tạo báo giá này")
            break
        except AssertionError:
            time.sleep(0.3)
    seq_before_switch = q_e2e.tg.last_seq()
    q_e2e.send_text(2001, f"Đổi khách hàng thành {bg_truong}")
    deadline = time.time() + 20
    confirm_msg = confirm_cb = None
    switch_msgs: list[dict[str, Any]] = []
    while time.time() < deadline:
        switch_msgs = q_e2e.tg.substantive_for(2001, after_seq=seq_before_switch)
        try:
            confirm_msg, confirm_cb = q_e2e.find_button(switch_msgs, "Tạo báo giá này")
            break
        except AssertionError:
            time.sleep(0.3)
    assert confirm_msg is not None and confirm_cb is not None, (
        f"New confirm button after switching to Trường missing: {switch_msgs}\n"
        f"AGENT_LOG={Path(q_e2e.tmp_path / 'agent.log').read_text(encoding='utf-8', errors='replace')[-2000:]}\n"
        f"GW_LOG={Path(q_e2e.tmp_path / 'gateway.log').read_text(encoding='utf-8', errors='replace')[-2000:]}"
    )
    preview_text = str(confirm_msg.get("text") or "")
    assert bg_truong in preview_text, f"Preview missing full contact display_name: {preview_text}"
    q_e2e.send_callback(2001, confirm_msg, confirm_cb)
    deadline = time.time() + 30
    while time.time() < deadline:
        if q_e2e.odoo.count_rpc("sale.order", "create") >= 1 and any(m.get("method") == "sendDocument" for m in q_e2e.tg.substantive_for(2001)):
            break
        time.sleep(0.3)
    assert q_e2e.odoo.count_rpc("sale.order", "create") == 1
    assert q_e2e.odoo.create_payloads[0]["partner_id"] == 61
    msgs = q_e2e.tg.substantive_for(2001)
    order = next(iter(q_e2e.odoo.orders.values()))
    assert order["partner_id"][0] == 61
    assert order["partner_id"][1] == bg_truong
    assert order["amount_total"] == 400_000.0
    rec = get_order_reconciliation(q_e2e.session_factory, tenant=q_e2e.odoo_url, database="e2e_odoo_db", order_id=order["id"], company_id=1)
    assert rec and rec["status"] == "matched"
    pdf_msg, appr_cb = q_e2e.find_button(msgs, "Xác nhận gửi duyệt")
    appr_reply = q_e2e.send_callback(2001, pdf_msg, appr_cb)
    assert q_e2e.odoo.count_rpc("sale.order", "create") == 1
    deadline = time.time() + 15
    while time.time() < deadline:
        if q_e2e.odoo.studio_requests:
            break
        time.sleep(0.3)
    assert len(q_e2e.odoo.studio_requests) == 1, f"appr_reply={appr_reply}\nGW_LOG={Path(q_e2e.tmp_path / 'gateway.log').read_text(encoding='utf-8', errors='replace')[-2000:]}\nAGENT_LOG={Path(q_e2e.tmp_path / 'agent.log').read_text(encoding='utf-8', errors='replace')[-2000:]}"

    # B5: Manager receives PDF and clicks "Phê duyệt" -> internal Studio approval ONLY (no sale.order.action_confirm).
    deadline = time.time() + 15
    mgr_msg = grant_cb = None
    while time.time() < deadline:
        mgr_msgs = q_e2e.tg.substantive_for(2002)
        try:
            mgr_msg, grant_cb = q_e2e.find_button(mgr_msgs, "Phê duyệt")
            break
        except AssertionError:
            time.sleep(0.3)
    assert mgr_msg is not None and grant_cb is not None, (
        f"Manager approve button missing: {q_e2e.tg.substantive_for(2002)}\n"
        f"GW_LOG={Path(q_e2e.tmp_path / 'gateway.log').read_text(encoding='utf-8', errors='replace')[-2000:]}"
    )
    grant_reply = q_e2e.send_callback(2002, mgr_msg, grant_cb)
    deadline = time.time() + 15
    while time.time() < deadline:
        if q_e2e.odoo.studio_entries:
            break
        time.sleep(0.3)
    assert len(q_e2e.odoo.studio_entries) == 1, f"grant_reply={grant_reply}\nGW_LOG={Path(q_e2e.tmp_path / 'gateway.log').read_text(encoding='utf-8', errors='replace')[-2000:]}"
    entry = next(iter(q_e2e.odoo.studio_entries.values()))
    assert entry["user_id"][0] == 11
    assert entry["res_id"] == order["id"]
    assert entry["rule_id"][0] == 1
    assert entry["approved"] is True
    assert q_e2e.odoo.orders[order["id"]]["state"] == "draft"
    assert q_e2e.odoo.count_rpc("sale.order", "action_confirm") == 0
    assert q_e2e.odoo.count_rpc("sale.order", "create") == 1

    # Replay clicking the same "Phê duyệt" button MUST be idempotent.
    q_e2e.send_callback(2002, mgr_msg, grant_cb, wait_reply=False)
    time.sleep(0.5)
    assert len(q_e2e.odoo.studio_entries) == 1
    assert q_e2e.odoo.count_rpc("sale.order", "create") == 1
    assert q_e2e.odoo.count_rpc("sale.order", "action_confirm") == 0
    assert q_e2e.odoo.orders[order["id"]]["state"] == "draft"
    creator_texts = "\n".join(str(m.get("text") or m.get("caption") or "") for m in q_e2e.tg.substantive_for(2001))
    assert "chuyển thành đơn bán hàng" not in creator_texts.casefold()


def test_e2e_quote_02_mismatch_locks_approval_until_accepted(q_e2e: DualAppQuoteHarness):
    q_e2e.odoo.mutate_on_create = {"payment_term_id": 1, "amount_total": 900_000.0}
    msgs, order = _create_quote_via_chat(q_e2e)
    rec = get_order_reconciliation(q_e2e.session_factory, tenant=q_e2e.odoo_url, database="e2e_odoo_db", order_id=order["id"], company_id=1)
    assert rec and rec["status"] == "mismatch"
    assert any(d["field"] == "payment_term_id" for d in rec["diffs"])
    assert any(d["field"] == "amount_total" for d in rec["diffs"])
    # MUST NOT show approval submit button while mismatched!
    with pytest.raises(AssertionError):
        q_e2e.find_button(msgs, "Xác nhận gửi duyệt")
    pdf_msg, acc_cb = q_e2e.find_button(msgs, "Chấp nhận bản Odoo")
    acc_reply = q_e2e.send_callback(2001, pdf_msg, acc_cb)
    deadline = time.time() + 15
    while time.time() < deadline:
        rec2 = get_order_reconciliation(q_e2e.session_factory, tenant=q_e2e.odoo_url, database="e2e_odoo_db", order_id=order["id"], company_id=1)
        if rec2 and rec2["status"] == "accepted":
            break
        time.sleep(0.3)
    assert rec2["status"] == "accepted", f"acc_reply={acc_reply}\nrec2={rec2}\nGW_LOG={Path(q_e2e.tmp_path / 'gateway.log').read_text(encoding='utf-8', errors='replace')[-2000:]}\nAGENT_LOG={Path(q_e2e.tmp_path / 'agent.log').read_text(encoding='utf-8', errors='replace')[-2000:]}"
    assert q_e2e.odoo.count_rpc("sale.order", "create") == 1
    assert q_e2e.odoo.count_rpc("studio.approval.request", "create") == 0  # MUST NOT auto-submit approval!
    assert q_e2e.find_button(q_e2e.tg.substantive_for(2001), "Xác nhận gửi duyệt")


def test_e2e_quote_03_reject_records_false_no_action_confirm(q_e2e: DualAppQuoteHarness):
    msgs, order = _create_quote_via_chat(q_e2e)
    pdf_msg, appr_cb = q_e2e.find_button(msgs, "Xác nhận gửi duyệt")
    q_e2e.send_callback(2001, pdf_msg, appr_cb)
    deadline = time.time() + 15
    mgr_msg = reject_cb = None
    while time.time() < deadline:
        mgr_msgs = q_e2e.tg.substantive_for(2002)
        try:
            mgr_msg, reject_cb = q_e2e.find_button(mgr_msgs, "Huỷ duyệt")
            break
        except AssertionError:
            time.sleep(0.3)
    assert mgr_msg is not None and reject_cb is not None, (
        f"Manager reject button missing: {q_e2e.tg.substantive_for(2002)}\n"
        f"GW_LOG={Path(q_e2e.tmp_path / 'gateway.log').read_text(encoding='utf-8', errors='replace')[-2000:]}"
    )
    q_e2e.send_callback(2002, mgr_msg, reject_cb)
    deadline = time.time() + 15
    while time.time() < deadline:
        if q_e2e.odoo.studio_entries:
            break
        time.sleep(0.3)
    assert len(q_e2e.odoo.studio_entries) == 1
    entry = next(iter(q_e2e.odoo.studio_entries.values()))
    assert entry["user_id"][0] == 11
    assert entry["res_id"] == order["id"]
    assert entry["rule_id"][0] == 1
    assert entry["approved"] is False
    assert q_e2e.odoo.orders[order["id"]]["state"] == "draft"
    assert q_e2e.odoo.count_rpc("sale.order", "action_confirm") == 0
    assert q_e2e.odoo.count_rpc("sale.order", "create") == 1

    # Replay clicking the same reject button MUST be idempotent.
    q_e2e.send_callback(2002, mgr_msg, reject_cb, wait_reply=False)
    time.sleep(0.5)
    assert len(q_e2e.odoo.studio_entries) == 1
    assert q_e2e.odoo.count_rpc("sale.order", "action_confirm") == 0
    assert q_e2e.odoo.orders[order["id"]]["state"] == "draft"


def test_e2e_quote_04_exact_six_line_message_end_to_end(q_e2e: DualAppQuoteHarness):
    """Exact 6-line real Telegram quotation message -> Preview -> Create -> PDF -> Approve (no action_confirm)."""
    bg_truong = "Ban bảo vệ chăm sóc sức khỏe cán bộ tỉnh Bắc Giang, Trường"
    prod_full = "Dụng cụ tập cơ bàn, ngón tay Model: SY-HR03E"
    six_line_msg = "\n".join([
        bg_truong,
        "Bảng giá KH thương mại",
        "1/3/2027",
        "45 ngày",
        prod_full,
        "7",
    ])
    q_e2e.send_text(2001, "Tạo báo giá")
    seq_after_start = q_e2e.tg.last_seq()
    q_e2e.send_text(2001, six_line_msg)
    deadline = time.time() + 25
    confirm_msg = confirm_cb = None
    msgs_after: list[dict[str, Any]] = []
    while time.time() < deadline:
        msgs_after = q_e2e.tg.substantive_for(2001, after_seq=seq_after_start)
        try:
            confirm_msg, confirm_cb = q_e2e.find_button(msgs_after, "Tạo báo giá này")
            break
        except AssertionError:
            time.sleep(0.3)
    assert confirm_msg is not None and confirm_cb is not None, (
        f"Confirm button missing for exact 6-line message: {msgs_after}\n"
        f"AGENT_LOG={Path(q_e2e.tmp_path / 'agent.log').read_text(encoding='utf-8', errors='replace')[-2500:]}\n"
        f"GW_LOG={Path(q_e2e.tmp_path / 'gateway.log').read_text(encoding='utf-8', errors='replace')[-2500:]}"
    )
    all_text = "\n".join(str(m.get("text") or "") for m in msgs_after)
    assert bg_truong in all_text
    assert prod_full in all_text
    assert "Bắc Ninh" not in all_text and "Hậu Giang" not in all_text and "An Giang" not in all_text and "Hà Giang" not in all_text and "Tiền Giang" not in all_text

    q_e2e.send_callback(2001, confirm_msg, confirm_cb)
    deadline = time.time() + 30
    while time.time() < deadline:
        if q_e2e.odoo.count_rpc("sale.order", "create") >= 1 and any(m.get("method") == "sendDocument" for m in q_e2e.tg.substantive_for(2001)):
            break
        time.sleep(0.3)
    assert q_e2e.odoo.count_rpc("sale.order", "create") == 1
    payload = q_e2e.odoo.create_payloads[0]
    assert payload["partner_id"] == 61
    assert payload["pricelist_id"] == 3
    assert payload["payment_term_id"] == 5
    assert payload["validity_date"] == "2027-03-01"
    assert len(payload["order_line"]) == 1
    line_vals = payload["order_line"][0][2]
    assert line_vals["product_id"] == 103
    assert float(line_vals["product_uom_qty"]) == 7.0

    order = next(iter(q_e2e.odoo.orders.values()))
    assert order["partner_id"][0] == 61
    assert order["partner_id"][1] == bg_truong
    assert order["pricelist_id"][0] == 3
    assert order["payment_term_id"][0] == 5
    assert order["validity_date"] == "2027-03-01"
    assert order["amount_total"] == 2_450_000.0
    stored_line = next(iter(q_e2e.odoo.lines.values()))
    assert stored_line["product_id"][0] == 103
    assert float(stored_line["product_uom_qty"]) == 7.0

    msgs = q_e2e.tg.substantive_for(2001)
    pdf_msg, appr_cb = q_e2e.find_button(msgs, "Xác nhận gửi duyệt")
    q_e2e.send_callback(2001, pdf_msg, appr_cb)
    deadline = time.time() + 15
    mgr_msg = grant_cb = None
    while time.time() < deadline:
        try:
            mgr_msg, grant_cb = q_e2e.find_button(q_e2e.tg.substantive_for(2002), "Phê duyệt")
            break
        except AssertionError:
            time.sleep(0.3)
    assert mgr_msg is not None and grant_cb is not None
    q_e2e.send_callback(2002, mgr_msg, grant_cb)
    deadline = time.time() + 15
    while time.time() < deadline:
        if q_e2e.odoo.studio_entries:
            break
        time.sleep(0.3)
    assert len(q_e2e.odoo.studio_entries) == 1
    entry = next(iter(q_e2e.odoo.studio_entries.values()))
    assert entry["user_id"][0] == 11
    assert entry["res_id"] == order["id"]
    assert entry["rule_id"][0] == 1
    assert entry["approved"] is True
    assert q_e2e.odoo.orders[order["id"]]["state"] == "draft"
    assert q_e2e.odoo.count_rpc("sale.order", "action_confirm") == 0
    assert q_e2e.odoo.count_rpc("sale.order", "create") == 1

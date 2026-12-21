"""True dual-app E2E tests for Odoo Purchasing: Telegram chat -> RFQ -> Multi-level & Standard Approval.

Runs BOTH real FastAPI applications (Auth_gateway + Module AI - Agent) in isolated temporary
source copies using separate virtual-environment interpreters on dynamic loopback ports,
with independent temporary SQLite databases and synthetic secrets.

Only external service boundaries are stubbed on loopback:
  1. StatefulFakeOdooServer (real XML-RPC /xmlrpc/2/object + JSON-RPC /jsonrpc)
  2. FakeTelegramServer (real Bot API endpoints: sendMessage, editMessageText, sendDocument, etc.)
  3. Fail-closed LLM configuration (GEMINI_API_KEY empty; deterministic Vietnamese flows need 0 LLM calls)

Internal HTTP between Agent and Gateway, auth headers, routing, sessions, confirmation previews,
TelegramResult callback authorization, BusinessService, PurchaseStudioApproval, and TelegramAIWorker
all run unmodified. Zero internal business APIs are mocked and zero approval tokens are forged.
"""
from __future__ import annotations

import base64
import copy
import email.parser
import email.policy
import json
import os
import re
import shutil
import socket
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

from app.business.models import PurchaseApprovalToken
from app.db import init_db
from app.models import ActionOperation, OdooCredential, TelegramConnection, User
from app.security import encrypt_secret

# ---------------------------------------------------------------------------
# Helpers: ports, domain matching, sanitization
# ---------------------------------------------------------------------------

def _find_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _match_leaf(rec: dict[str, Any], field: str, op: str, val: Any) -> bool:
    actual = rec.get(field)
    if isinstance(actual, list | tuple) and actual and op in ("=", "!=", "in", "not in") and not isinstance(val, list | tuple):
        actual_cmp = actual[0]
    elif isinstance(actual, list | tuple) and actual and op in ("in", "not in") and all(isinstance(v, int) for v in val):
        actual_cmp = actual[0]
    else:
        actual_cmp = actual
    if op == "=":
        return actual_cmp == val
    if op == "!=":
        return actual_cmp != val
    if op == "in":
        return actual_cmp in (val or [])
    if op == "not in":
        return actual_cmp not in (val or [])
    if op == "ilike":
        return str(val or "").casefold() in str(actual or "").casefold()
    if op == "=ilike":
        return str(actual or "").casefold() == str(val or "").casefold()
    if op == ">":
        return (actual or 0) > val
    if op == ">=":
        return (actual or 0) >= val
    if op == "<":
        return (actual or 0) < val
    if op == "<=":
        return (actual or 0) <= val
    return True


def _match_domain(rec: dict[str, Any], domain: list[Any]) -> bool:
    if not domain:
        return True
    idx = 0

    def parse() -> bool:
        nonlocal idx
        if idx >= len(domain):
            return True
        token = domain[idx]
        idx += 1
        if token == "|":
            left = parse()
            right = parse()
            return left or right
        if token == "&":
            left = parse()
            right = parse()
            return left and right
        if token == "!":
            return not parse()
        if isinstance(token, list | tuple) and len(token) == 3:
            return _match_leaf(rec, str(token[0]), str(token[1]), token[2])
        return True

    results: list[bool] = []
    while idx < len(domain):
        results.append(parse())
    return all(results)


def _project(rec: dict[str, Any], fields: list[str] | None) -> dict[str, Any]:
    if not fields:
        return copy.deepcopy(rec)
    out = {"id": rec["id"]} if "id" in rec else {}
    for f in fields:
        if f in rec:
            out[f] = copy.deepcopy(rec[f])
    return out


# ---------------------------------------------------------------------------
# External Stub 1: Stateful Fake Odoo Server (XML-RPC + JSON-RPC)
# ---------------------------------------------------------------------------

class FakeOdooState:
    """In-memory stateful Odoo simulator with RPC history, per-uid RBAC, Studio & standard approval."""

    def __init__(self, approval_mode: str = "studio") -> None:
        self.lock = threading.RLock()
        self.approval_mode = approval_mode  # "studio" | "standard"
        self.rpc_log: list[dict[str, Any]] = []
        self.drop_after_write: dict[tuple[str, str], int] = {}
        self._next_order_id = 100
        self._next_line_id = 1000
        self._next_req_id = 1
        self._next_entry_id = 500
        self._next_activity_id = 900
        self._next_composer_id = 2000
        self._next_attachment_id = 3000
        self._write_seq = 1
        self._init_fixtures()

    def _init_fixtures(self) -> None:
        self.users: dict[int, dict[str, Any]] = {
            10: {
                "id": 10, "name": "Người Mua Hàng", "login": "buyer@e2e.invalid",
                "active": True, "share": False, "tz": "Asia/Bangkok",
                "partner_id": [1010, "Người Mua Hàng"], "company_ids": [1], "company_id": [1, "Công ty E2E"],
                "groups": {"base.group_user", "purchase.group_purchase_user"},
                "all_group_ids": [1, 500],
            },
            11: {
                "id": 11, "name": "Duyệt Cấp 1", "login": "approver1@e2e.invalid",
                "active": True, "share": False, "tz": "Asia/Bangkok",
                "partner_id": [1011, "Duyệt Cấp 1"], "company_ids": [1], "company_id": [1, "Công ty E2E"],
                "groups": {"base.group_user", "purchase.group_purchase_user", "purchase.group_purchase_manager"},
                "all_group_ids": [1, 500, 501],
            },
            12: {
                "id": 12, "name": "Duyệt Cấp 2", "login": "approver2@e2e.invalid",
                "active": True, "share": False, "tz": "Asia/Bangkok",
                "partner_id": [1012, "Duyệt Cấp 2"], "company_ids": [1], "company_id": [1, "Công ty E2E"],
                "groups": {"base.group_user", "purchase.group_purchase_user", "purchase.group_purchase_manager"},
                "all_group_ids": [1, 500, 501],
            },
            13: {
                "id": 13, "name": "Người Không Có Quyền", "login": "unauth@e2e.invalid",
                "active": True, "share": False, "tz": "Asia/Bangkok",
                "partner_id": [1013, "Người Không Có Quyền"], "company_ids": [1], "company_id": [1, "Công ty E2E"],
                "groups": {"base.group_user"},
                "all_group_ids": [1],
            },
        }
        self.partners: dict[int, dict[str, Any]] = {
            10: {
                "id": 10, "name": "Công ty An Phát", "display_name": "Công ty An Phát",
                "active": True, "supplier_rank": 1, "company_id": [1, "Công ty E2E"],
                "email": "anphat10@e2e.invalid", "write_date": "2026-12-01 00:00:00",
            },
            11: {
                "id": 11, "name": "Công ty An Phát", "display_name": "Công ty An Phát",
                "active": True, "supplier_rank": 1, "company_id": [1, "Công ty E2E"],
                "email": "anphat11@e2e.invalid", "write_date": "2026-12-01 00:00:00",
            },
            12: {
                "id": 12, "name": "Công ty Duy Nhất", "display_name": "Công ty Duy Nhất",
                "active": True, "supplier_rank": 1, "company_id": [1, "Công ty E2E"],
                "email": "duynhat@e2e.invalid", "write_date": "2026-12-01 00:00:00",
            },
        }
        self.products: dict[int, dict[str, Any]] = {
            20: {
                "id": 20, "name": "Bàn làm việc", "display_name": "Bàn làm việc",
                "default_code": "BLV-20", "uom_id": [5, "Cái"], "purchase_ok": True,
                "sale_ok": True, "active": True, "list_price": 500000.0,
                "company_id": False, "write_date": "2026-12-01 00:00:00",
            },
            21: {
                "id": 21, "name": "Bàn làm việc", "display_name": "Bàn làm việc",
                "default_code": "BLV-21", "uom_id": [5, "Cái"], "purchase_ok": True,
                "sale_ok": True, "active": True, "list_price": 650000.0,
                "company_id": False, "write_date": "2026-12-01 00:00:00",
            },
            22: {
                "id": 22, "name": "Ghế công thái học", "display_name": "Ghế công thái học",
                "default_code": "GCTH-22", "uom_id": [5, "Cái"], "purchase_ok": True,
                "sale_ok": True, "active": True, "list_price": 300000.0,
                "company_id": False, "write_date": "2026-12-01 00:00:00",
            },
        }
        self.uoms: dict[int, dict[str, Any]] = {
            5: {"id": 5, "name": "Cái", "display_name": "Cái", "active": True, "company_id": False, "rounding": 0.01, "write_date": "2026-12-01 00:00:00"},
        }
        self.currencies: dict[int, dict[str, Any]] = {
            23: {"id": 23, "name": "VND", "display_name": "VND", "active": True, "company_id": False, "rounding": 1.0, "write_date": "2026-12-01 00:00:00"},
        }
        self.companies: dict[int, dict[str, Any]] = {
            1: {"id": 1, "name": "Công ty E2E", "display_name": "Công ty E2E", "currency_id": [23, "VND"]},
        }
        self.orders: dict[int, dict[str, Any]] = {}
        self.lines: dict[int, dict[str, Any]] = {}
        self.studio_requests: list[dict[str, Any]] = []
        self.studio_entries: list[dict[str, Any]] = []
        self.activities: list[dict[str, Any]] = []
        self.composers: dict[int, dict[str, Any]] = {}
        self.attachments: dict[int, dict[str, Any]] = {}

    def reset(self, approval_mode: str = "studio") -> None:
        with self.lock:
            self.approval_mode = approval_mode
            self.rpc_log.clear()
            self.drop_after_write.clear()
            self._next_order_id = 100
            self._next_line_id = 1000
            self._next_req_id = 1
            self._next_entry_id = 500
            self._next_activity_id = 900
            self._next_composer_id = 2000
            self._next_attachment_id = 3000
            self._write_seq = 1
            self._init_fixtures()

    def _next_write_date(self) -> str:
        self._write_seq += 1
        return f"2026-12-01 01:{self._write_seq // 60:02d}:{self._write_seq % 60:02d}"

    def count_rpc(self, model: str, method: str) -> int:
        with self.lock:
            return sum(1 for r in self.rpc_log if r["model"] == model and r["method"] == method)

    def studio_entries_for(self, order_id: int) -> list[dict[str, Any]]:
        with self.lock:
            return [copy.deepcopy(e) for e in self.studio_entries if e["res_id"] == order_id]

    def mutate_order_line(self, order_id: int, *, price_unit: float | None = None, product_qty: float | None = None) -> None:
        """Simulate an independent external edit directly in Odoo after preview or submit."""
        with self.lock:
            order = self.orders[order_id]
            for lid in order["order_line"]:
                ln = self.lines[lid]
                if price_unit is not None:
                    ln["price_unit"] = float(price_unit)
                if product_qty is not None:
                    ln["product_qty"] = float(product_qty)
                ln["write_date"] = self._next_write_date()
            order["amount_total"] = sum(
                self.lines[lid]["product_qty"] * self.lines[lid]["price_unit"]
                for lid in order["order_line"]
            )
            order["write_date"] = self._next_write_date()

    def _should_drop_after(self, model: str, method: str) -> bool:
        key = (model, method)
        if self.drop_after_write.get(key, 0) > 0:
            self.drop_after_write[key] -= 1
            return True
        return False

    def _studio_rules_for(self, uid: int) -> list[dict[str, Any]]:
        if self.approval_mode != "studio":
            return []
        return [
            {
                "id": 10, "method": "button_confirm", "action_id": False,
                "sequence": 10, "approver_ids": [11], "can_validate": uid == 11,
            },
            {
                "id": 20, "method": "button_confirm", "action_id": False,
                "sequence": 20, "approver_ids": [12], "can_validate": uid == 12,
            },
        ]

    def get_approval_spec(self, uid: int, record_id: int, method: str) -> dict[str, Any]:
        with self.lock:
            self.rpc_log.append({"uid": uid, "model": "studio.approval.rule", "method": "get_approval_spec", "res_id": record_id})
            if uid not in self.users or not self.users[uid]["active"]:
                raise PermissionError("AccessDenied")
            rules = self._studio_rules_for(uid)
            if not rules:
                return {"purchase.order": [], "all_rules": {}}
            entries = [
                {k: v for k, v in e.items() if k != "res_id"}
                for e in self.studio_entries
                if e["res_id"] == record_id
            ]
            return {
                "purchase.order": [
                    ([record_id, method, False], {"rules": [r["id"] for r in rules], "entries": entries})
                ],
                "all_rules": {str(r["id"]): r for r in rules},
            }

    def execute_kw(self, db: str, uid: int, secret: str, model: str, method: str, args: list[Any], kwargs: dict[str, Any]) -> tuple[Any, bool]:
        """Execute an Odoo XML-RPC call. Returns (result, drop_connection_after_write)."""
        with self.lock:
            self.rpc_log.append({"uid": uid, "model": model, "method": method})
            user = self.users.get(uid)
            if not user or not user["active"]:
                raise xmlrpc.client.Fault(1, "AccessDenied: invalid or inactive user")
            groups = user["groups"]
            is_purchase_user = "purchase.group_purchase_user" in groups
            is_purchase_mgr = "purchase.group_purchase_manager" in groups

            if method == "has_group" and model == "res.users":
                group_xmlid = args[1] if len(args) >= 2 and isinstance(args[0], list | tuple) else args[0]
                return (group_xmlid in groups), False

            if method == "check_access_rights":
                op = args[0]
                if model in ("purchase.order", "purchase.order.line"):
                    allowed = is_purchase_user
                elif model in ("res.partner", "product.product", "uom.uom", "res.currency", "res.company", "account.tax", "account.payment.term"):
                    allowed = True if op == "read" else is_purchase_user
                elif model in ("crm.lead", "sale.order", "sale.order.line"):
                    allowed = False
                else:
                    allowed = True
                if not allowed and (len(args) < 2 or args[1]):
                    raise xmlrpc.client.Fault(1, f"AccessError: denied {op} on {model}")
                return allowed, False

            if method in ("check_access_rule", "has_access"):
                if model in ("purchase.order", "purchase.order.line") and not is_purchase_user:
                    raise xmlrpc.client.Fault(1, f"AccessError: no record access on {model}")
                return True, False

            if method == "default_get":
                return {}, False

            if method == "get_view" and model == "purchase.order":
                return {
                    "arch": (
                        "<form>"
                        "<button name='button_confirm' type='object'/>"
                        "<button name='button_approve' type='object' groups='purchase.group_purchase_manager'/>"
                        "<button name='button_cancel' type='object'/>"
                        "</form>"
                    )
                }, False

            if method == "fields_get":
                return self._fields_get(model), False

            if model == "res.users":
                if method == "read":
                    ids = args[0]
                    fields = kwargs.get("fields")
                    return [_project(self.users[i], fields) for i in ids if i in self.users], False
                if method == "search_read":
                    dom = args[0] if args else []
                    fields = kwargs.get("fields")
                    return [_project(u, fields) for u in self.users.values() if _match_domain(u, dom)], False

            if model == "res.groups":
                if method == "read":
                    ids = args[0]
                    out = []
                    for gid in ids:
                        if gid == 501:
                            out.append({"id": 501, "user_ids": [11, 12], "users": [11, 12]})
                    return out, False

            if model == "hr.employee" and method == "search_read":
                return [{
                    "id": uid, "user_id": [uid, user["name"]], "name": user["name"],
                    "job_title": "Nhân viên", "department_id": [1, "Mua hàng"], "parent_id": False,
                }], False

            if model == "ir.model.data":
                if method == "search_read":
                    dom = args[0] if args else []
                    rows = [
                        {"id": 1, "module": "purchase", "name": "group_purchase_manager", "model": "res.groups", "res_id": 501},
                        {"id": 2, "module": "mail", "name": "mail_activity_data_todo", "model": "mail.activity.type", "res_id": 601},
                    ]
                    return [_project(r, kwargs.get("fields")) for r in rows if _match_domain(r, dom)], False
                if method == "check_object_reference":
                    mod, name = args[0], args[1]
                    refs = {
                        ("purchase", "report_purchase_quotation"): ["ir.actions.report", 701],
                        ("purchase", "action_report_purchase_order"): ["ir.actions.report", 702],
                        ("purchase", "email_template_edi_purchase"): ["mail.template", 801],
                        ("purchase", "email_template_edi_purchase_done"): ["mail.template", 802],
                    }
                    if (mod, name) not in refs:
                        raise xmlrpc.client.Fault(1, f"ValueError: missing xmlid {mod}.{name}")
                    return refs[(mod, name)], False

            if model == "ir.actions.report" and method == "search_read":
                dom = args[0] if args else []
                rows = [
                    {"id": 701, "model": "purchase.order", "report_type": "qweb-pdf", "group_ids": []},
                    {"id": 702, "model": "purchase.order", "report_type": "qweb-pdf", "group_ids": []},
                ]
                return [_project(r, kwargs.get("fields")) for r in rows if _match_domain(r, dom)], False

            if model == "mail.template" and method == "read":
                ids = args[0]
                templates = {
                    801: {"id": 801, "model": "purchase.order", "report_template_ids": [701], "attachment_ids": []},
                    802: {"id": 802, "model": "purchase.order", "report_template_ids": [702], "attachment_ids": []},
                }
                return [_project(templates[i], kwargs.get("fields")) for i in ids if i in templates], False

            if model == "mail.compose.message":
                if method == "create":
                    vals = args[0]
                    cid = self._next_composer_id
                    self._next_composer_id += 1
                    aid = self._next_attachment_id
                    self._next_attachment_id += 1
                    pdf_bytes = b"%PDF-1.4\n% E2E Fake Odoo PO Document\n%%EOF\n"
                    self.attachments[aid] = {
                        "id": aid, "name": "RFQ_E2E.pdf", "res_model": "mail.compose.message",
                        "res_id": 0, "create_uid": [uid, user["name"]], "type": "binary",
                        "mimetype": "application/pdf", "file_size": len(pdf_bytes),
                        "datas": base64.b64encode(pdf_bytes).decode("ascii"),
                    }
                    self.composers[cid] = {"id": cid, "attachment_ids": [aid], **vals}
                    return cid, False
                if method == "read":
                    ids = args[0]
                    return [_project(self.composers[i], kwargs.get("fields")) for i in ids if i in self.composers], False

            if model == "ir.attachment" and method == "search_read":
                dom = args[0] if args else []
                return [_project(a, kwargs.get("fields")) for a in self.attachments.values() if _match_domain(a, dom)], False

            if model == "ir.model" and method == "search_read":
                dom = args[0] if args else []
                rows = [{"id": 901, "model": "purchase.order"}]
                return [_project(r, kwargs.get("fields")) for r in rows if _match_domain(r, dom)], False

            if model == "mail.activity":
                if method == "search_read":
                    dom = args[0] if args else []
                    return [_project(a, kwargs.get("fields")) for a in self.activities if _match_domain(a, dom)], False
                if method == "create":
                    vals = dict(args[0])
                    aid = self._next_activity_id
                    self._next_activity_id += 1
                    u_rec = self.users.get(vals.get("user_id"), {"name": "User"})
                    vals["id"] = aid
                    vals["user_id"] = [vals["user_id"], u_rec["name"]]
                    self.activities.append(vals)
                    return aid, False

            if model in ("res.partner", "product.product", "uom.uom", "res.currency", "res.company"):
                table = {
                    "res.partner": self.partners,
                    "product.product": self.products,
                    "uom.uom": self.uoms,
                    "res.currency": self.currencies,
                    "res.company": self.companies,
                }[model]
                if method == "read":
                    return [_project(table[i], kwargs.get("fields")) for i in args[0] if i in table], False
                if method == "search_read":
                    dom = args[0] if args else []
                    limit = kwargs.get("limit") or 100
                    matched = [_project(r, kwargs.get("fields")) for r in table.values() if _match_domain(r, dom)]
                    return matched[:limit], False

            if model == "purchase.order":
                if not is_purchase_user:
                    raise xmlrpc.client.Fault(1, "AccessError: purchase.order requires purchase user rights")
                if method == "onchange":
                    form = args[1]
                    out_lines = []
                    for cmd in form.get("order_line", []):
                        v = dict(cmd[2])
                        prod = self.products[v["product_id"]]
                        out_lines.append((0, 0, {
                            "product_id": {"id": prod["id"], "display_name": prod["display_name"]},
                            "name": prod["display_name"],
                            "product_qty": v["product_qty"],
                            "product_uom": {"id": 5, "display_name": "Cái"},
                            "price_unit": prod["list_price"],
                            "taxes_id": [],
                            "date_planned": v.get("date_planned") or "2026-12-30 02:30:00",
                        }))
                    return {"value": {"currency_id": {"id": 23, "display_name": "VND"}, "order_line": out_lines}}, False

                if method == "create":
                    vals = copy.deepcopy(args[0])
                    oid = self._next_order_id
                    self._next_order_id += 1
                    partner = self.partners[vals["partner_id"]]
                    currency = self.currencies[vals.get("currency_id", 23)]
                    cmds = vals.pop("order_line", [])
                    order = {
                        "id": oid,
                        "name": f"P00{oid}",
                        "state": "draft",
                        "partner_id": [partner["id"], partner["display_name"]],
                        "currency_id": [currency["id"], currency["name"]],
                        "company_id": [1, "Công ty E2E"],
                        "user_id": [uid, user["name"]],
                        "date_order": vals.get("date_order") or "2026-12-18 07:00:00",
                        "date_planned": vals.get("date_planned") or "2026-12-30 02:30:00",
                        "partner_ref": vals.get("partner_ref") or False,
                        "notes": vals.get("notes") or False,
                        "order_line": [],
                        "amount_untaxed": 0.0,
                        "amount_tax": 0.0,
                        "amount_total": 0.0,
                        "write_date": self._next_write_date(),
                    }
                    self.orders[oid] = order
                    self._apply_line_cmds(oid, cmds)
                    return oid, self._should_drop_after("purchase.order", "create")

                if method == "write":
                    ids, vals = args[0], copy.deepcopy(args[1])
                    for oid in ids:
                        order = self.orders[oid]
                        cmds = vals.pop("order_line", [])
                        for k, v in vals.items():
                            if k == "partner_id":
                                p = self.partners[v]
                                order[k] = [p["id"], p["display_name"]]
                            elif k == "currency_id":
                                c = self.currencies[v]
                                order[k] = [c["id"], c["name"]]
                            else:
                                order[k] = v
                        self._apply_line_cmds(oid, cmds)
                        order["write_date"] = self._next_write_date()
                    return True, False

                if method == "read":
                    return [_project(self.orders[i], kwargs.get("fields")) for i in args[0] if i in self.orders], False

                if method == "search_read":
                    dom = args[0] if args else []
                    limit = kwargs.get("limit") or 100
                    matched = [_project(r, kwargs.get("fields")) for r in self.orders.values() if _match_domain(r, dom)]
                    return matched[:limit], False

                if method == "search_count":
                    dom = args[0] if args else []
                    return sum(1 for r in self.orders.values() if _match_domain(r, dom)), False

                if method == "button_confirm":
                    oid = args[0][0]
                    order = self.orders[oid]
                    if self.approval_mode == "studio":
                        approved_ids = {e["rule_id"][0] for e in self.studio_entries if e["res_id"] == oid and e["approved"] is True}
                        if not ({10, 20} <= approved_ids):
                            raise xmlrpc.client.Fault(1, "AccessError: Studio approval rules are not yet approved")
                        order["state"] = "purchase"
                    else:
                        order["state"] = "to approve"
                    order["write_date"] = self._next_write_date()
                    return True, False

                if method == "button_approve":
                    if not is_purchase_mgr:
                        raise xmlrpc.client.Fault(1, "AccessError: requires purchase.group_purchase_manager")
                    oid = args[0][0]
                    order = self.orders[oid]
                    if order["state"] != "to approve":
                        raise xmlrpc.client.Fault(1, "ValidationError: PO not in to approve state")
                    order["state"] = "purchase"
                    order["write_date"] = self._next_write_date()
                    return True, self._should_drop_after("purchase.order", "button_approve")

                if method == "button_cancel":
                    oid = args[0][0]
                    order = self.orders[oid]
                    order["state"] = "cancel"
                    order["write_date"] = self._next_write_date()
                    return True, False

                if method == "message_post":
                    return 1, False

            if model == "purchase.order.line":
                if not is_purchase_user:
                    raise xmlrpc.client.Fault(1, "AccessError: purchase.order.line requires purchase user rights")
                if method == "read":
                    return [_project(self.lines[i], kwargs.get("fields")) for i in args[0] if i in self.lines], False
                if method == "search_read":
                    dom = args[0] if args else []
                    return [_project(r, kwargs.get("fields")) for r in self.lines.values() if _match_domain(r, dom)], False
                if method == "search_count":
                    dom = args[0] if args else []
                    return sum(1 for r in self.lines.values() if _match_domain(r, dom)), False

            if model == "studio.approval.request":
                if method == "search_read":
                    dom = args[0] if args else []
                    return [_project(r, kwargs.get("fields")) for r in self.studio_requests if _match_domain(r, dom)], False
                if method == "create":
                    vals = args[0]
                    rid = self._next_req_id
                    self._next_req_id += 1
                    row = {"id": rid, "rule_id": [vals["rule_id"], f"Rule {vals['rule_id']}"], "res_id": vals["res_id"]}
                    self.studio_requests.append(row)
                    return rid, False

            if model == "studio.approval.rule":
                if method == "check_approval":
                    _res_model, res_id, _meth, _act = args[0], args[1], args[2], args[3]
                    existing_rids = {r["rule_id"][0] for r in self.studio_requests if r["res_id"] == res_id}
                    for rule in self._studio_rules_for(uid):
                        if rule["id"] not in existing_rids:
                            rid = self._next_req_id
                            self._next_req_id += 1
                            self.studio_requests.append({
                                "id": rid, "rule_id": [rule["id"], f"Rule {rule['id']}"], "res_id": res_id,
                            })
                    return {"approved": False}, False

                if method == "set_approval":
                    rule_ids = args[0]
                    res_id = kwargs["res_id"]
                    approved = kwargs["approved"]
                    rules = sorted(self._studio_rules_for(uid), key=lambda r: (r["sequence"], r["id"]))
                    decided_ids = {e["rule_id"][0] for e in self.studio_entries if e["res_id"] == res_id}
                    if any(e["res_id"] == res_id and e["approved"] is False for e in self.studio_entries):
                        raise xmlrpc.client.Fault(1, "AccessError: order approval already rejected")
                    pending = [r for r in rules if r["id"] not in decided_ids]
                    if not pending:
                        raise xmlrpc.client.Fault(1, "AccessError: no pending approval rule")
                    active = pending[0]
                    for rid in rule_ids:
                        if rid != active["id"] or not active["can_validate"]:
                            raise xmlrpc.client.Fault(1, "AccessError: user cannot approve this rule or out of sequence")
                        eid = self._next_entry_id
                        self._next_entry_id += 1
                        self.studio_entries.append({
                            "id": eid, "res_id": res_id, "rule_id": [rid, f"Rule {rid}"],
                            "approved": bool(approved), "user_id": [uid, user["name"]],
                        })
                    return True, self._should_drop_after("studio.approval.rule", "set_approval")

            if model in ("stock.picking", "account.move") and method == "search_count":
                return 0, False

            return [], False

    def _apply_line_cmds(self, oid: int, cmds: list[Any]) -> None:
        order = self.orders[oid]
        for cmd in cmds:
            op = cmd[0]
            if op == 0:
                lid = self._next_line_id
                self._next_line_id += 1
                v = copy.deepcopy(cmd[2])
                prod = self.products[v["product_id"]]
                uom_id = v.get("product_uom") or 5
                taxes = v.get("taxes_id", [])
                if taxes and isinstance(taxes[0], list | tuple) and taxes[0][0] == 6:
                    taxes = list(taxes[0][2])
                self.lines[lid] = {
                    "id": lid,
                    "sequence": len(order["order_line"]) * 10 + 10,
                    "order_id": [oid, order["name"]],
                    "product_id": [prod["id"], prod["display_name"]],
                    "name": v.get("name") or prod["display_name"],
                    "product_qty": float(v["product_qty"]),
                    "product_uom": [uom_id, self.uoms[uom_id]["name"]],
                    "price_unit": float(v.get("price_unit", prod["list_price"])),
                    "taxes_id": taxes,
                    "discount": float(v.get("discount", 0.0)),
                    "date_planned": v.get("date_planned") or order["date_planned"],
                    "write_date": self._next_write_date(),
                }
                order["order_line"].append(lid)
            elif op == 1:
                lid = cmd[1]
                v = copy.deepcopy(cmd[2])
                if "product_id" in v:
                    prod = self.products[v["product_id"]]
                    v["product_id"] = [prod["id"], prod["display_name"]]
                if "product_uom" in v:
                    v["product_uom"] = [v["product_uom"], self.uoms[v["product_uom"]]["name"]]
                if "taxes_id" in v and v["taxes_id"] and isinstance(v["taxes_id"][0], list | tuple) and v["taxes_id"][0][0] == 6:
                    v["taxes_id"] = list(v["taxes_id"][0][2])
                v["write_date"] = self._next_write_date()
                self.lines[lid].update(v)
            elif op == 2:
                lid = cmd[1]
                self.lines.pop(lid, None)
                if lid in order["order_line"]:
                    order["order_line"].remove(lid)
        order["amount_untaxed"] = sum(
            self.lines[lid]["product_qty"] * self.lines[lid]["price_unit"] for lid in order["order_line"]
        )
        order["amount_total"] = order["amount_untaxed"]

    @staticmethod
    def _fields_get(model: str) -> dict[str, dict[str, Any]]:
        if model == "purchase.order":
            return {
                "id": {"type": "integer", "string": "ID", "readonly": True},
                "name": {"type": "char", "string": "Số RFQ", "readonly": True},
                "state": {"type": "selection", "string": "Trạng thái", "readonly": True},
                "partner_id": {"type": "many2one", "relation": "res.partner", "string": "Nhà cung cấp", "required": True, "readonly": False},
                "currency_id": {"type": "many2one", "relation": "res.currency", "string": "Tiền tệ", "required": False, "readonly": False},
                "company_id": {"type": "many2one", "relation": "res.company", "string": "Công ty", "required": True, "readonly": False},
                "user_id": {"type": "many2one", "relation": "res.users", "string": "Người mua", "required": False, "readonly": False},
                "date_order": {"type": "datetime", "string": "Hạn đặt hàng", "required": False, "readonly": False},
                "date_planned": {"type": "datetime", "string": "Ngày nhận hàng dự kiến", "required": False, "readonly": False},
                "partner_ref": {"type": "char", "string": "Mã nhà cung cấp", "required": False, "readonly": False},
                "notes": {"type": "html", "string": "Ghi chú", "required": False, "readonly": False},
                "order_line": {"type": "one2many", "relation": "purchase.order.line", "string": "Dòng hàng", "readonly": False},
                "amount_untaxed": {"type": "monetary", "string": "Trước thuế", "readonly": True},
                "amount_tax": {"type": "monetary", "string": "Thuế", "readonly": True},
                "amount_total": {"type": "monetary", "string": "Tổng", "readonly": True},
                "write_date": {"type": "datetime", "string": "Write Date", "readonly": True},
            }
        if model == "purchase.order.line":
            return {
                "id": {"type": "integer", "readonly": True},
                "sequence": {"type": "integer", "readonly": False},
                "order_id": {"type": "many2one", "relation": "purchase.order", "readonly": False},
                "product_id": {"type": "many2one", "relation": "product.product", "readonly": False},
                "name": {"type": "char", "readonly": False},
                "product_qty": {"type": "float", "readonly": False},
                "product_uom": {"type": "many2one", "relation": "uom.uom", "readonly": False},
                "price_unit": {"type": "float", "readonly": False},
                "taxes_id": {"type": "many2many", "relation": "account.tax", "readonly": False},
                "discount": {"type": "float", "readonly": False},
                "date_planned": {"type": "datetime", "readonly": False},
                "write_date": {"type": "datetime", "readonly": True},
            }
        if model == "res.groups":
            return {"id": {"type": "integer"}, "user_ids": {"type": "many2many", "relation": "res.users"}}
        return {
            "id": {"type": "integer"}, "name": {"type": "char"}, "display_name": {"type": "char"},
            "default_code": {"type": "char"}, "email": {"type": "char"}, "active": {"type": "boolean"},
            "supplier_rank": {"type": "integer"}, "purchase_ok": {"type": "boolean"}, "sale_ok": {"type": "boolean"},
            "uom_id": {"type": "many2one", "relation": "uom.uom"}, "company_id": {"type": "many2one", "relation": "res.company"},
            "rounding": {"type": "float"}, "type_tax_use": {"type": "selection"}, "write_date": {"type": "datetime"},
        }


def _start_fake_odoo(state: FakeOdooState) -> tuple[ThreadingHTTPServer, int]:
    class Handler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length", "0"))
            raw = self.rfile.read(length)
            if self.path == "/jsonrpc":
                req = json.loads(raw.decode("utf-8"))
                params = req.get("params") or {}
                call_args = params.get("args") or []
                uid = call_args[1]
                spec_arg = call_args[5][0][0]
                try:
                    result = state.get_approval_spec(uid, spec_arg["res_id"], spec_arg["method"])
                    body = json.dumps({"jsonrpc": "2.0", "id": req.get("id", 1), "result": result}).encode("utf-8")
                except Exception as exc:
                    body = json.dumps({
                        "jsonrpc": "2.0", "id": req.get("id", 1),
                        "error": {"code": 200, "message": "Odoo Server Error", "data": {"name": "odoo.exceptions.AccessError", "message": str(exc)}},
                    }).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return

            if self.path == "/xmlrpc/2/object":
                params, method_name = xmlrpc.client.loads(raw)
                assert method_name == "execute_kw"
                db, uid, secret, model, method, m_args = params[:6]
                m_kwargs = params[6] if len(params) > 6 else {}
                try:
                    result, drop_after = state.execute_kw(db, uid, secret, model, method, m_args, m_kwargs)
                except xmlrpc.client.Fault as fault:
                    body = xmlrpc.client.dumps(fault, allow_none=True).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "text/xml")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return
                if drop_after:
                    # Simulate genuine TCP connection drop AFTER Odoo persisted the write!
                    with suppress(OSError):
                        self.connection.shutdown(socket.SHUT_RDWR)
                    self.close_connection = True
                    return
                body = xmlrpc.client.dumps((result,), methodresponse=True, allow_none=True).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "text/xml")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return

            self.send_response(404)
            self.end_headers()

        def log_message(self, format: str, *args: Any) -> None:
            pass

    port = _find_free_port()
    srv = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    threading.Thread(target=srv.serve_forever, daemon=True, name="FakeOdooHTTP").start()
    return srv, port


# ---------------------------------------------------------------------------
# External Stub 2: Fake Telegram Bot API Server
# ---------------------------------------------------------------------------

class FakeTelegramState:
    def __init__(self) -> None:
        self.lock = threading.RLock()
        self._next_mid = 100
        self.deliveries: list[dict[str, Any]] = []
        self.messages: dict[tuple[int, int], dict[str, Any]] = {}
        self.callback_answers: list[dict[str, Any]] = []
        self.cleared_keyboards: list[tuple[int, int]] = []

    def clear(self) -> None:
        with self.lock:
            self.deliveries.clear()
            self.messages.clear()
            self.callback_answers.clear()
            self.cleared_keyboards.clear()

    def record_send(self, *, chat_id: int, method: str, text: str, reply_markup: dict[str, Any] | None, filename: str | None = None) -> int:
        with self.lock:
            self._next_mid += 1
            mid = self._next_mid
            entry = {
                "seq": len(self.deliveries) + 1,
                "chat_id": int(chat_id),
                "message_id": mid,
                "method": method,
                "text": text,
                "reply_markup": reply_markup or {},
                "filename": filename,
                "at": time.time(),
            }
            self.messages[(int(chat_id), mid)] = entry
            self.deliveries.append(entry)
            return mid

    def record_edit(self, *, chat_id: int, message_id: int, text: str, reply_markup: dict[str, Any] | None) -> None:
        with self.lock:
            entry = {
                "seq": len(self.deliveries) + 1,
                "chat_id": int(chat_id),
                "message_id": int(message_id),
                "method": "editMessageText",
                "text": text,
                "reply_markup": reply_markup or {},
                "filename": None,
                "at": time.time(),
            }
            self.messages[(int(chat_id), int(message_id))] = entry
            self.deliveries.append(entry)

    def buttons_of(self, msg: dict[str, Any]) -> list[dict[str, str]]:
        kb = (msg.get("reply_markup") or {}).get("inline_keyboard") or []
        return [btn for row in kb for btn in row if isinstance(btn, dict)]

    def substantive_for(self, chat_id: int, *, after_seq: int = 0) -> list[dict[str, Any]]:
        with self.lock:
            out = []
            for d in self.deliveries:
                if d["seq"] <= after_seq or d["chat_id"] != chat_id:
                    continue
                txt = d.get("text") or ""
                if txt.startswith("Đang xử lý yêu cầu") or "Đã chờ " in txt:
                    continue
                out.append(copy.deepcopy(d))
            return out

    def wait_for(self, chat_id: int, *, after_seq: int = 0, predicate=None, timeout: float = 20.0) -> dict[str, Any]:
        deadline = time.time() + timeout
        while time.time() < deadline:
            items = self.substantive_for(chat_id, after_seq=after_seq)
            for item in reversed(items):
                if predicate is None or predicate(item):
                    return item
            time.sleep(0.1)
        seen = self.substantive_for(chat_id, after_seq=after_seq)
        raise AssertionError(f"Timed out waiting for Telegram delivery to chat={chat_id} after seq={after_seq}. Seen: {seen}")

    def wait_for_callback_answer(self, callback_id: str, timeout: float = 10.0) -> dict[str, Any]:
        deadline = time.time() + timeout
        while time.time() < deadline:
            with self.lock:
                for ans in self.callback_answers:
                    if ans.get("callback_query_id") == callback_id:
                        return ans
            time.sleep(0.05)
        raise AssertionError(f"Timed out waiting for answerCallbackQuery for {callback_id}")

    def last_seq(self) -> int:
        with self.lock:
            return len(self.deliveries)


def _parse_multipart(content_type: str, body: bytes) -> tuple[dict[str, str], dict[str, tuple[str, bytes]]]:
    header = f"Content-Type: {content_type}\r\nMIME-Version: 1.0\r\n\r\n".encode("latin-1")
    msg = email.parser.BytesParser(policy=email.policy.default).parsebytes(header + body)
    fields: dict[str, str] = {}
    files: dict[str, tuple[str, bytes]] = {}
    for part in msg.iter_parts():
        name = part.get_param("name", header="content-disposition")
        filename = part.get_param("filename", header="content-disposition")
        payload = part.get_payload(decode=True) or b""
        if filename:
            files[str(name)] = (str(filename), payload)
        elif name:
            fields[str(name)] = payload.decode("utf-8", errors="replace")
    return fields, files


def _start_fake_telegram(tg_state: FakeTelegramState) -> tuple[ThreadingHTTPServer, int]:
    class Handler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length", "0"))
            raw = self.rfile.read(length)
            method = self.path.rsplit("/", 1)[-1]
            ctype = self.headers.get("Content-Type", "")

            if method == "sendMessage":
                payload = json.loads(raw.decode("utf-8"))
                mid = tg_state.record_send(
                    chat_id=int(payload["chat_id"]),
                    method="sendMessage",
                    text=str(payload.get("text") or ""),
                    reply_markup=payload.get("reply_markup"),
                )
                resp = {"ok": True, "result": {"message_id": mid}}
            elif method == "sendDocument":
                fields, files = _parse_multipart(ctype, raw)
                rm = json.loads(fields["reply_markup"]) if fields.get("reply_markup") else None
                fname = next(iter(files.values()))[0] if files else None
                mid = tg_state.record_send(
                    chat_id=int(fields["chat_id"]),
                    method="sendDocument",
                    text=fields.get("caption", ""),
                    reply_markup=rm,
                    filename=fname,
                )
                resp = {"ok": True, "result": {"message_id": mid}}
            elif method == "editMessageText":
                payload = json.loads(raw.decode("utf-8"))
                tg_state.record_edit(
                    chat_id=int(payload["chat_id"]),
                    message_id=int(payload["message_id"]),
                    text=str(payload.get("text") or ""),
                    reply_markup=payload.get("reply_markup"),
                )
                resp = {"ok": True, "result": {"message_id": int(payload["message_id"])}}
            elif method == "answerCallbackQuery":
                payload = json.loads(raw.decode("utf-8"))
                with tg_state.lock:
                    tg_state.callback_answers.append(payload)
                resp = {"ok": True, "result": True}
            elif method == "editMessageReplyMarkup":
                payload = json.loads(raw.decode("utf-8"))
                with tg_state.lock:
                    tg_state.cleared_keyboards.append((int(payload["chat_id"]), int(payload["message_id"])))
                resp = {"ok": True, "result": True}
            else:
                resp = {"ok": True, "result": True}

            body = json.dumps(resp).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format: str, *args: Any) -> None:
            pass

    port = _find_free_port()
    srv = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    threading.Thread(target=srv.serve_forever, daemon=True, name="FakeTelegramHTTP").start()
    return srv, port


# ---------------------------------------------------------------------------
# Dual-App Isolated Harness (Two real Uvicorn servers in isolated temp copies)
# ---------------------------------------------------------------------------

class DualAppPurchaseHarness:
    def __init__(self, tmp_path: Path) -> None:
        self.tmp_path = tmp_path
        self.odoo = FakeOdooState("studio")
        self.tg = FakeTelegramState()
        self.odoo_srv, self.odoo_port = _start_fake_odoo(self.odoo)
        self.tg_srv, self.tg_port = _start_fake_telegram(self.tg)
        self.odoo_url = f"http://127.0.0.1:{self.odoo_port}"
        self.gw_port = _find_free_port()
        self.agent_port = _find_free_port()
        self.gw_to_agent_secret = "e2e_gw_to_agent_secret_32chars_001"
        self.agent_to_gw_secret = "e2e_agent_to_gw_secret_32chars_002"
        self.webhook_secret = "e2e_tg_webhook_secret_token_003"
        self.bot_token = "999999:E2E_SYNTHETIC_BOT_TOKEN_DO_NOT_LEAK"
        self.fernet_key = Fernet.generate_key().decode()
        self.db_path = tmp_path / "gw_purchase_e2e.db"
        self.db_url = f"sqlite:///{self.db_path}"
        self.agent_data_dir = tmp_path / "agent_data"
        self.agent_data_dir.mkdir(parents=True, exist_ok=True)
        self._update_id = 1000
        self.event_trace: list[dict[str, Any]] = []

        self.gw_repo = Path(os.environ.get("E2E_GATEWAY_REPO", str(Path(__file__).resolve().parents[2]))).resolve()
        self.agent_repo = Path(os.environ.get("E2E_AGENT_REPO", str(self.gw_repo.parent / "Module AI - Agent"))).resolve()
        if not self.agent_repo.is_dir():
            raise RuntimeError(f"Missing sibling Agent repo at {self.agent_repo}; set E2E_AGENT_REPO")

        self.gw_python = Path(os.environ.get("E2E_GATEWAY_PYTHON", str(self.gw_repo / ".venv/Scripts/python.exe")))
        self.agent_python = Path(os.environ.get("E2E_AGENT_PYTHON", str(self.agent_repo / ".venv/Scripts/python.exe")))
        if not self.gw_python.exists():
            self.gw_python = Path(sys.executable)
        if not self.agent_python.exists():
            raise RuntimeError(f"Missing Agent venv interpreter at {self.agent_python}")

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
        for d in ("app",):
            shutil.copytree(self.agent_repo / d, self.agent_copy / d, ignore=ignore)
        for f in ("pyproject.toml",):
            if (self.agent_repo / f).exists():
                shutil.copy2(self.agent_repo / f, self.agent_copy / f)

        self.engine, self.session_factory = init_db(self.db_url)
        self.seed_users()

        self.agent_log_path = tmp_path / "agent.log"
        self.gw_log_path = tmp_path / "gateway.log"
        self._agent_log_fh = open(self.agent_log_path, "w", encoding="utf-8")
        self._gw_log_fh = open(self.gw_log_path, "w", encoding="utf-8")
        self.agent_proc: subprocess.Popen | None = None
        self.gw_proc: subprocess.Popen | None = None

    def seed_users(self) -> None:
        with self.session_factory() as db:
            db.query(PurchaseApprovalToken).delete()
            db.query(ActionOperation).delete()
            db.query(OdooCredential).delete()
            db.query(TelegramConnection).delete()
            db.query(User).delete()
            specs = [
                (1, 10, "buyer@e2e.invalid", "Người Mua Hàng", 1001, "bind_buyer", "buyer_secret"),
                (2, 11, "approver1@e2e.invalid", "Duyệt Cấp 1", 1002, "bind_l1", "l1_secret"),
                (3, 12, "approver2@e2e.invalid", "Duyệt Cấp 2", 1003, "bind_l2", "l2_secret"),
                (4, 13, "unauth@e2e.invalid", "Người Không Có Quyền", 1004, "bind_unauth", "unauth_secret"),
            ]
            for uid, odoo_uid, login, name, tg_id, bind_id, raw_secret in specs:
                db.add(User(
                    id=uid, tenant=self.odoo_url, database="e2e_odoo_db",
                    odoo_uid=odoo_uid, login=login, name=name, active=True,
                ))
                db.flush()
                db.add(TelegramConnection(
                    user_id=uid, telegram_user_id=tg_id, private_chat_id=tg_id,
                    username=f"user_{uid}", binding_id=bind_id, status="connected",
                ))
                db.add(OdooCredential(
                    user_id=uid, credential_kind="password",
                    encrypted_secret=encrypt_secret(raw_secret, self.fernet_key),
                ))
            db.commit()

    def _base_env(self) -> dict[str, str]:
        return {
            k: os.environ[k]
            for k in ("SystemRoot", "SystemDrive", "WINDIR", "ComSpec", "PATH", "PATHEXT",
                      "NUMBER_OF_PROCESSORS", "PROCESSOR_ARCHITECTURE", "OS")
            if k in os.environ
        }

    def start(self) -> None:
        self._start_agent()
        self._start_gateway()

    def _start_agent(self) -> None:
        agent_env = self._base_env()
        agent_env.update({
            "INTEGRATION_MODE": "gateway",
            "GATEWAY_BASE_URL": f"http://127.0.0.1:{self.gw_port}",
            "GATEWAY_TO_AGENT_SECRET": self.gw_to_agent_secret,
            "AGENT_TO_GATEWAY_SECRET": self.agent_to_gw_secret,
            "AGENT_DATA_DIR": str(self.agent_data_dir),
            "ENABLE_BUSINESS_ACTIONS": "true",
            "ENABLE_QUOTATIONS": "true",
            "ENABLE_QUOTATION_APPROVAL_FLOW": "true",
            "ENABLE_TWO_STAGE_ROUTER": "false",
            "GEMINI_API_KEY": "",
            "PYTHONPATH": str(self.agent_copy),
            "HOME": str(self.tmp_path),
            "USERPROFILE": str(self.tmp_path),
            "TEMP": str(self.tmp_path),
            "TMP": str(self.tmp_path),
        })
        self.agent_proc = subprocess.Popen(
            [str(self.agent_python), "-I", "-B", "-X", "utf8", "-m", "uvicorn",
             "app.main:app", "--host", "127.0.0.1", "--port", str(self.agent_port)],
            cwd=str(self.agent_copy),
            env=agent_env,
            stdout=self._agent_log_fh,
            stderr=subprocess.STDOUT,
        )
        self._wait_ready(f"http://127.0.0.1:{self.agent_port}/", "Agent", proc=self.agent_proc)

    def _start_gateway(self) -> None:
        gw_env = self._base_env()
        gw_env.update({
            "PYTHONPATH": str(self.gw_copy),
            "HOME": str(self.tmp_path),
            "USERPROFILE": str(self.tmp_path),
            "TEMP": str(self.tmp_path),
            "TMP": str(self.tmp_path),
            "E2E_GW_TO_AGENT_SECRET": self.gw_to_agent_secret,
            "E2E_AGENT_TO_GW_SECRET": self.agent_to_gw_secret,
            "E2E_WEBHOOK_SECRET": self.webhook_secret,
            "E2E_BOT_TOKEN": self.bot_token,
            "E2E_ENCRYPTION_KEY": self.fernet_key,
        })
        launcher = str(self.gw_copy / "tests/integration/run_purchase_e2e_gateway.py")
        self.gw_proc = subprocess.Popen(
            [
                str(self.gw_python), "-I", "-B", "-X", "utf8", launcher,
                "--port", str(self.gw_port),
                "--db-url", self.db_url,
                "--agent-url", f"http://127.0.0.1:{self.agent_port}",
                "--tg-mock-url", f"http://127.0.0.1:{self.tg_port}",
            ],
            cwd=str(self.gw_copy),
            env=gw_env,
            stdout=self._gw_log_fh,
            stderr=subprocess.STDOUT,
        )
        self._wait_ready(f"http://127.0.0.1:{self.gw_port}/healthz", "Gateway", proc=self.gw_proc)

    def restart_gateway(self) -> None:
        """Stop and restart Gateway + TelegramAIWorker while preserving SQLite DB & Fake Odoo."""
        if self.gw_proc and self.gw_proc.poll() is None:
            self.gw_proc.terminate()
            try:
                self.gw_proc.wait(timeout=8)
            except subprocess.TimeoutExpired:
                self.gw_proc.kill()
                self.gw_proc.wait(timeout=5)
        self._start_gateway()

    def _wait_ready(self, url: str, label: str, *, proc: subprocess.Popen | None = None, timeout: float = 60.0) -> None:
        deadline = time.time() + timeout
        while time.time() < deadline:
            if proc is not None and proc.poll() is not None:
                break
            try:
                r = httpx.get(url, timeout=1.0)
                if r.status_code in (200, 404):
                    return
            except Exception:
                pass
            time.sleep(0.2)
        self._agent_log_fh.flush()
        self._gw_log_fh.flush()
        a_log = self.agent_log_path.read_text(encoding="utf-8", errors="replace") if self.agent_log_path.exists() else ""
        g_log = self.gw_log_path.read_text(encoding="utf-8", errors="replace") if self.gw_log_path.exists() else ""
        raise RuntimeError(f"{label} failed to boot within {timeout}s\nAGENT LOG:\n{a_log}\nGW LOG:\n{g_log}")

    def close(self) -> None:
        for proc in (self.gw_proc, self.agent_proc):
            if proc and proc.poll() is None:
                with suppress(Exception):
                    proc.terminate()
                try:
                    proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    with suppress(Exception):
                        proc.kill()
                        proc.wait(timeout=5)
        with suppress(Exception):
            self._gw_log_fh.close()
        with suppress(Exception):
            self._agent_log_fh.close()
        with suppress(Exception):
            self.odoo_srv.shutdown()
            self.odoo_srv.server_close()
        with suppress(Exception):
            self.tg_srv.shutdown()
            self.tg_srv.server_close()
        with suppress(Exception):
            self.engine.dispose()

    def next_update_id(self) -> int:
        self._update_id += 1
        return self._update_id

    def send_text(self, chat_id: int, text: str, *, wait_reply: bool = True, timeout: float = 25.0) -> dict[str, Any] | None:
        seq = self.tg.last_seq()
        uid = self.next_update_id()
        resp = httpx.post(
            f"http://127.0.0.1:{self.gw_port}/webhooks/telegram",
            headers={"X-Telegram-Bot-Api-Secret-Token": self.webhook_secret},
            json={
                "update_id": uid,
                "message": {
                    "message_id": uid * 10,
                    "date": int(time.time()),
                    "from": {"id": chat_id, "first_name": f"U{chat_id}", "is_bot": False},
                    "chat": {"id": chat_id, "type": "private"},
                    "text": text,
                },
            },
            timeout=10.0,
        )
        assert resp.status_code == 200, resp.text
        if not wait_reply:
            return None
        return self.tg.wait_for(chat_id, after_seq=seq, timeout=timeout)

    def send_callback(
        self,
        *,
        actor_chat_id: int,
        message_chat_id: int,
        message_id: int,
        callback_data: str,
        callback_id: str | None = None,
        update_id: int | None = None,
    ) -> tuple[httpx.Response, str]:
        uid = update_id if update_id is not None else self.next_update_id()
        cb_id = callback_id or f"cbq_{uid}"
        resp = httpx.post(
            f"http://127.0.0.1:{self.gw_port}/webhooks/telegram",
            headers={"X-Telegram-Bot-Api-Secret-Token": self.webhook_secret},
            json={
                "update_id": uid,
                "callback_query": {
                    "id": cb_id,
                    "from": {"id": actor_chat_id, "first_name": f"U{actor_chat_id}", "is_bot": False},
                    "message": {
                        "message_id": message_id,
                        "chat": {"id": message_chat_id, "type": "private"},
                    },
                    "data": callback_data,
                },
            },
            timeout=10.0,
        )
        return resp, cb_id

    def find_button(self, msg: dict[str, Any], prefix: str) -> str:
        for btn in self.tg.buttons_of(msg):
            cb = str(btn.get("callback_data") or "")
            if cb.startswith(prefix):
                return cb
        raise AssertionError(f"Button with prefix {prefix!r} not found in message: {msg}")

    def record_trace(
        self,
        *,
        scenario: str,
        role: str,
        step: str,
        draft_id: str | None = None,
        version: int | None = None,
        operation_id: str | None = None,
        order_id: int | None = None,
        order_name: str | None = None,
        approval_level: str | None = None,
        state_before: str | None = None,
        state_after: str | None = None,
    ) -> None:
        # Sanitize any sensitive tokens if accidentally present in operation_id
        safe_op = re.sub(r"([0-9a-f]{8})[0-9a-f]{16}", r"\1***", str(operation_id)) if operation_id else None
        self.event_trace.append({
            "scenario": scenario,
            "role": role,
            "step": step,
            "draft_id": draft_id,
            "version": version,
            "operation_id": safe_op,
            "order_id": order_id,
            "order_name": order_name,
            "approval_level": approval_level,
            "state_before": state_before,
            "state_after": state_after,
        })

    def assert_logs_sanitized(self, raw_tokens: list[str]) -> None:
        self._gw_log_fh.flush()
        self._agent_log_fh.flush()
        combined = (
            self.gw_log_path.read_text(encoding="utf-8", errors="replace")
            + "\n"
            + self.agent_log_path.read_text(encoding="utf-8", errors="replace")
            + "\n"
            + json.dumps(self.event_trace, ensure_ascii=False)
        )
        forbidden = [
            self.bot_token,
            self.fernet_key,
            self.gw_to_agent_secret,
            self.agent_to_gw_secret,
            self.webhook_secret,
            "buyer_secret",
            "l1_secret",
            "l2_secret",
            "unauth_secret",
            *raw_tokens,
        ]
        for secret in forbidden:
            assert secret not in combined, f"Sensitive secret/token leaked into logs or trace: {secret[:8]}..."

    def create_rfq_through_chat(
        self,
        *,
        chat_id: int = 1001,
        supplier_idx_btn: str = "Công ty An Phát [ID 10]",
        product_idx_btn: str = "Bàn làm việc [ID 20]",
        initial_qty: str = "2 cái",
        revised_qty: str | None = "3 cái",
    ) -> tuple[dict[str, Any], dict[str, Any], str, str, int]:
        """Drive a full Telegram chat RFQ flow and return (confirm_msg, pappr_msg, confirm_cb, pappr_cb, order_id)."""
        r1 = self.send_text(chat_id, "Tạo yêu cầu báo giá mua hàng")
        assert "Đơn mua hàng nháp" in r1["text"]

        # Duplicate supplier lookup -> real option buttons
        r2 = self.send_text(chat_id, "Công ty An Phát")
        sup_btns = self.tg.buttons_of(r2)
        sup_btn = next((b for b in sup_btns if b.get("text") == supplier_idx_btn), None)
        assert sup_btn is not None, f"Missing supplier option {supplier_idx_btn} in {sup_btns}"
        seq_s = self.tg.last_seq()
        resp_s, _ = self.send_callback(
            actor_chat_id=chat_id, message_chat_id=chat_id,
            message_id=r2["message_id"], callback_data=sup_btn["callback_data"],
        )
        assert resp_s.status_code == 200
        r3 = self.tg.wait_for(chat_id, after_seq=seq_s)
        assert "sản phẩm" in r3["text"].lower()

        # Product name -> asks quantity
        r4 = self.send_text(chat_id, "Bàn làm việc")
        assert "số lượng" in r4["text"].lower()

        # Quantity -> duplicate product buttons
        r5 = self.send_text(chat_id, initial_qty)
        prod_btns = self.tg.buttons_of(r5)
        prod_btn = next((b for b in prod_btns if b.get("text") == product_idx_btn), None)
        assert prod_btn is not None, f"Missing product option {product_idx_btn} in {prod_btns}"
        seq_p = self.tg.last_seq()
        resp_p, _ = self.send_callback(
            actor_chat_id=chat_id, message_chat_id=chat_id,
            message_id=r5["message_id"], callback_data=prod_btn["callback_data"],
        )
        assert resp_p.status_code == 200
        r6 = self.tg.wait_for(chat_id, after_seq=seq_p, predicate=lambda m: any(b.get("callback_data", "").startswith("confirm:") for b in self.tg.buttons_of(m)))

        preview_msg = r6
        if revised_qty:
            preview_msg = self.send_text(chat_id, f"đổi thành {revised_qty}")
            assert any(b.get("callback_data", "").startswith("confirm:") for b in self.tg.buttons_of(preview_msg))

        # Explicit "xem trước" -> fresh confirmation button
        latest_preview = self.send_text(chat_id, "xem trước")
        confirm_cb = self.find_button(latest_preview, "confirm:")

        # Click REAL confirm button -> Gateway creates RFQ + sends PDF/pappr prompt
        seq_c = self.tg.last_seq()
        resp_c, _ = self.send_callback(
            actor_chat_id=chat_id, message_chat_id=chat_id,
            message_id=latest_preview["message_id"], callback_data=confirm_cb,
        )
        assert resp_c.status_code == 200
        pappr_msg = self.tg.wait_for(
            chat_id, after_seq=seq_c,
            predicate=lambda m: any(b.get("callback_data", "").startswith("pappr:") for b in self.tg.buttons_of(m)),
            timeout=25.0,
        )
        # Also wait for Gateway's worker reply completing the confirm turn before returning
        self.tg.wait_for(
            chat_id, after_seq=seq_c,
            predicate=lambda m: m["message_id"] != pappr_msg["message_id"] and ("odoo" in m["text"].lower() or "p00" in m["text"].lower()),
            timeout=20.0,
        )
        pappr_cb = self.find_button(pappr_msg, "pappr:")
        order_id = max(self.odoo.orders.keys())
        return latest_preview, pappr_msg, confirm_cb, pappr_cb, order_id


@pytest.fixture(scope="module")
def e2e_env(tmp_path_factory):
    tmp_path = tmp_path_factory.mktemp("purchase_dual_app_e2e")
    harness = DualAppPurchaseHarness(tmp_path)
    try:
        harness.start()
        yield harness
    finally:
        harness.close()


# ---------------------------------------------------------------------------
# E2E Test 1: Studio Multi-Level Happy Path (Steps 1–7) + Replay + Restart + Sanitized Trace
# ---------------------------------------------------------------------------

def test_e2e_01_studio_multilevel_full_lifecycle_replay_and_restart(e2e_env: DualAppPurchaseHarness):
    env = e2e_env
    env.odoo.reset("studio")
    env.tg.clear()
    env.seed_users()
    collected_tokens: list[str] = []

    # Step 1: Start RFQ via Telegram
    r1 = env.send_text(1001, "Tạo yêu cầu báo giá mua hàng")
    assert "Đơn mua hàng nháp" in r1["text"]
    assert env.odoo.count_rpc("purchase.order", "create") == 0
    env.record_trace(scenario="studio_full", role="buyer", step="start_rfq", state_before="none", state_after="draft_local")

    # Step 2: Duplicate suppliers + wrong-entity guard + duplicate products + wrong-entity guard + revision + preview
    r2 = env.send_text(1001, "Công ty An Phát")
    sup_btns = env.tg.buttons_of(r2)
    assert [b["text"] for b in sup_btns] == ["Công ty An Phát [ID 10]", "Công ty An Phát [ID 11]"]

    # Wrong entity while choosing supplier: "chọn sản phẩm thứ hai" must clarify and NOT select supplier ID 11!
    wrong_prod = env.send_text(1001, "chọn sản phẩm thứ hai")
    assert "nhà cung cấp" in wrong_prod["text"].lower() or "không có danh sách sản phẩm" in wrong_prod["text"].lower()
    assert env.odoo.count_rpc("purchase.order", "create") == 0

    # Select supplier ID 10 by typed Vietnamese ordinal (verified live through both real apps!)
    r3 = env.send_text(1001, "chọn nhà cung cấp thứ nhất")
    assert "sản phẩm" in r3["text"].lower()

    # Enter product name -> quantity -> duplicate product buttons
    r4 = env.send_text(1001, "Bàn làm việc")
    assert "số lượng" in r4["text"].lower()
    r5 = env.send_text(1001, "2 cái")
    prod_btns = env.tg.buttons_of(r5)
    assert [b["text"] for b in prod_btns] == ["Bàn làm việc [ID 20]", "Bàn làm việc [ID 21]"]

    # Wrong entity while choosing product: "chọn nhà cung cấp thứ hai" must clarify and NOT pick product ID 21!
    wrong_sup = env.send_text(1001, "chọn nhà cung cấp thứ hai")
    assert "sản phẩm" in wrong_sup["text"].lower() or "không có danh sách nhà cung cấp" in wrong_sup["text"].lower()
    assert env.odoo.count_rpc("purchase.order", "create") == 0

    # Select product ID 20 by typed Vietnamese ordinal -> preview generated with real confirm: button!
    old_preview = env.send_text(1001, "chọn sản phẩm thứ nhất")
    assert any(b.get("callback_data", "").startswith("confirm:") for b in env.tg.buttons_of(old_preview))
    old_confirm_cb = env.find_button(old_preview, "confirm:")

    # Revise "đổi thành 3 cái" and request "xem trước"
    rev_preview = env.send_text(1001, "đổi thành 3 cái")
    assert "3 Cái" in rev_preview["text"]
    latest_preview = env.send_text(1001, "xem trước")
    assert "Công ty An Phát" in latest_preview["text"]
    assert "Bàn làm việc - 3 Cái" in latest_preview["text"]
    assert "VND" in latest_preview["text"]
    assert "500" in latest_preview["text"]
    assert env.odoo.count_rpc("res.partner", "create") == 0
    assert env.odoo.count_rpc("product.product", "create") == 0
    latest_confirm_cb = env.find_button(latest_preview, "confirm:")
    assert latest_confirm_cb != old_confirm_cb

    # Old confirmation button from earlier preview must NOT create an RFQ
    seq_old = env.tg.last_seq()
    env.send_callback(actor_chat_id=1001, message_chat_id=1001, message_id=old_preview["message_id"], callback_data=old_confirm_cb)
    env.tg.wait_for(1001, after_seq=seq_old)
    assert env.odoo.count_rpc("purchase.order", "create") == 0

    # Step 3: Click latest REAL confirm button -> Gateway creates exactly 1 purchase.order and sends pappr:
    seq_c = env.tg.last_seq()
    env.send_callback(actor_chat_id=1001, message_chat_id=1001, message_id=latest_preview["message_id"], callback_data=latest_confirm_cb)
    pappr_msg = env.tg.wait_for(
        1001, after_seq=seq_c,
        predicate=lambda m: any(b.get("callback_data", "").startswith("pappr:") for b in env.tg.buttons_of(m)),
        timeout=25.0,
    )
    assert env.odoo.count_rpc("purchase.order", "create") == 1
    order_id = next(iter(env.odoo.orders))
    order = env.odoo.orders[order_id]
    line = env.odoo.lines[order["order_line"][0]]
    assert order["partner_id"][0] == 10
    assert line["product_id"][0] == 20
    assert line["product_qty"] == 3.0
    assert line["price_unit"] == 500000.0
    assert order["state"] == "draft"
    pappr_cb = env.find_button(pappr_msg, "pappr:")
    collected_tokens.append(pappr_cb.split(":", 1)[1])
    env.record_trace(
        scenario="studio_full", role="buyer", step="create_rfq",
        operation_id=latest_confirm_cb, order_id=order_id, order_name=order["name"],
        state_before="draft_local", state_after="draft",
    )

    # Step 4: Buyer clicks REAL pappr: button -> Gateway submits Studio approval -> ONLY L1 receives pgrant/prej!
    seq_sub = env.tg.last_seq()
    env.send_callback(actor_chat_id=1001, message_chat_id=1001, message_id=pappr_msg["message_id"], callback_data=pappr_cb)
    l1_prompt = env.tg.wait_for(
        1002, after_seq=seq_sub,
        predicate=lambda m: any(b.get("callback_data", "").startswith("pgrant:") for b in env.tg.buttons_of(m)),
        timeout=25.0,
    )
    buyer_sub_reply = env.tg.wait_for(
        1001, after_seq=seq_sub,
        predicate=lambda m: "đã gửi yêu cầu phê duyệt" in m["text"].lower(),
        timeout=20.0,
    )
    assert order["name"] in buyer_sub_reply["text"]
    assert len(env.tg.substantive_for(1003, after_seq=seq_sub)) == 0  # L2 NOT notified yet!
    assert len(env.odoo.studio_requests) == 2
    l1_grant_cb = env.find_button(l1_prompt, "pgrant:")
    l1_rej_cb = env.find_button(l1_prompt, "prej:")
    collected_tokens.extend([l1_grant_cb.split(":", 1)[1], l1_rej_cb.split(":", 1)[1]])
    env.record_trace(
        scenario="studio_full", role="buyer", step="submit_approval",
        operation_id=f"purchase_token:{pappr_cb.split(':', 1)[1]}", order_id=order_id, order_name=order["name"],
        approval_level="L1_pending", state_before="draft", state_after="awaiting_approval",
    )

    # Step 5: L1 clicks REAL pgrant: -> ONLY Rule 10 decided, PO still draft, L2 receives fresh pgrant/prej!
    seq_l1 = env.tg.last_seq()
    env.send_callback(actor_chat_id=1002, message_chat_id=1002, message_id=l1_prompt["message_id"], callback_data=l1_grant_cb)
    l2_prompt = env.tg.wait_for(
        1003, after_seq=seq_l1,
        predicate=lambda m: any(b.get("callback_data", "").startswith("pgrant:") for b in env.tg.buttons_of(m)),
        timeout=25.0,
    )
    buyer_mid = env.tg.wait_for(
        1001, after_seq=seq_l1,
        predicate=lambda m: "cấp trên" in m["text"].lower() and order["name"].lower() in m["text"].lower(),
        timeout=20.0,
    )
    env.tg.wait_for(
        1002, after_seq=seq_l1,
        predicate=lambda m: "đã ghi nhận phê duyệt" in m["text"].lower(),
        timeout=20.0,
    )
    assert "chờ cấp duyệt tiếp theo" in buyer_mid["text"].lower()
    assert env.odoo.count_rpc("studio.approval.rule", "set_approval") == 1
    assert [(e["rule_id"][0], e["approved"], e["user_id"][0]) for e in env.odoo.studio_entries_for(order_id)] == [(10, True, 11)]
    assert env.odoo.orders[order_id]["state"] == "draft"
    l2_grant_cb = env.find_button(l2_prompt, "pgrant:")
    l2_rej_cb = env.find_button(l2_prompt, "prej:")
    collected_tokens.extend([l2_grant_cb.split(":", 1)[1], l2_rej_cb.split(":", 1)[1]])
    env.record_trace(
        scenario="studio_full", role="approver_l1", step="approve_level_1",
        operation_id=f"purchase_token:{l1_grant_cb.split(':', 1)[1]}", order_id=order_id, order_name=order["name"],
        approval_level="L1", state_before="pending(L1,L2)", state_after="pending(L2)",
    )

    # Step 6: L2 clicks REAL pgrant: -> Rule 20 decided, all rules approved, PO stays draft, Buyer notified final!
    seq_l2 = env.tg.last_seq()
    env.send_callback(actor_chat_id=1003, message_chat_id=1003, message_id=l2_prompt["message_id"], callback_data=l2_grant_cb)
    buyer_final = env.tg.wait_for(
        1001, after_seq=seq_l2,
        predicate=lambda m: "cấp trên" in m["text"].lower() and order["name"].lower() in m["text"].lower(),
        timeout=25.0,
    )
    l2_reply = env.tg.wait_for(
        1003, after_seq=seq_l2,
        predicate=lambda m: "đã phê duyệt" in m["text"].lower(),
        timeout=20.0,
    )
    assert order["name"] in buyer_final["text"]
    assert "đủ các cấp" in buyer_final["text"].lower() or "đủ điều kiện" in buyer_final["text"].lower()
    assert "đủ các bước duyệt" in l2_reply["text"].lower() or "phê duyệt" in l2_reply["text"].lower()
    assert env.odoo.count_rpc("studio.approval.rule", "set_approval") == 2
    assert [(e["rule_id"][0], e["approved"], e["user_id"][0]) for e in env.odoo.studio_entries_for(order_id)] == [
        (10, True, 11), (20, True, 12),
    ]
    # Studio approved MUST NOT auto-confirm PO, create stock receipt, or create invoice
    assert env.odoo.orders[order_id]["state"] == "draft"
    assert env.odoo.count_rpc("purchase.order", "button_confirm") == 0
    assert env.odoo.count_rpc("stock.picking", "button_validate") == 0
    assert env.odoo.count_rpc("account.move", "create") == 0
    env.record_trace(
        scenario="studio_full", role="approver_l2", step="approve_level_2",
        operation_id=f"purchase_token:{l2_grant_cb.split(':', 1)[1]}", order_id=order_id, order_name=order["name"],
        approval_level="L2", state_before="pending(L2)", state_after="studio_approved(po=draft)",
    )

    # Step 7: Replay callbacks + Stop/Restart Gateway worker + Replay again -> zero duplicates!
    env.send_callback(actor_chat_id=1001, message_chat_id=1001, message_id=latest_preview["message_id"], callback_data=latest_confirm_cb)
    env.send_callback(actor_chat_id=1001, message_chat_id=1001, message_id=pappr_msg["message_id"], callback_data=pappr_cb)
    env.send_callback(actor_chat_id=1002, message_chat_id=1002, message_id=l1_prompt["message_id"], callback_data=l1_grant_cb)
    env.send_callback(actor_chat_id=1003, message_chat_id=1003, message_id=l2_prompt["message_id"], callback_data=l2_grant_cb)
    time.sleep(1.5)
    env.restart_gateway()
    env.send_callback(actor_chat_id=1001, message_chat_id=1001, message_id=latest_preview["message_id"], callback_data=latest_confirm_cb)
    env.send_callback(actor_chat_id=1003, message_chat_id=1003, message_id=l2_prompt["message_id"], callback_data=l2_grant_cb)
    time.sleep(1.5)

    assert env.odoo.count_rpc("purchase.order", "create") == 1
    assert env.odoo.count_rpc("studio.approval.rule", "set_approval") == 2
    assert len(env.odoo.orders) == 1
    env.record_trace(
        scenario="anti_replay", role="system", step="replay_after_worker_restart",
        order_id=order_id, order_name=order["name"],
        state_before="studio_approved", state_after="studio_approved(rfq_creates=1,decisions=2)",
    )
    traced_order_ids = {t["order_id"] for t in env.event_trace if t.get("order_id") is not None}
    assert traced_order_ids == {order_id}
    env.assert_logs_sanitized(collected_tokens)


# ---------------------------------------------------------------------------
# E2E Test 2: Standard Odoo Purchase Approval (draft -> to approve -> purchase)
# ---------------------------------------------------------------------------

def test_e2e_02_standard_odoo_purchase_approval_lifecycle(e2e_env: DualAppPurchaseHarness):
    env = e2e_env
    env.odoo.reset("standard")
    env.tg.clear()
    env.seed_users()

    _preview, pappr_msg, _confirm_cb, pappr_cb, order_id = env.create_rfq_through_chat()
    order = env.odoo.orders[order_id]
    assert order["state"] == "draft"

    # Buyer clicks pappr: -> standard Odoo button_confirm moves PO to 'to approve' and notifies purchase managers
    seq_sub = env.tg.last_seq()
    env.send_callback(actor_chat_id=1001, message_chat_id=1001, message_id=pappr_msg["message_id"], callback_data=pappr_cb)
    mgr_prompt = env.tg.wait_for(
        1002, after_seq=seq_sub,
        predicate=lambda m: any(b.get("callback_data", "").startswith("pgrant:") for b in env.tg.buttons_of(m)),
        timeout=25.0,
    )
    env.tg.wait_for(1001, after_seq=seq_sub, predicate=lambda m: "đã gửi yêu cầu phê duyệt" in m["text"].lower(), timeout=20.0)
    assert env.odoo.orders[order_id]["state"] == "to approve"
    assert env.odoo.count_rpc("purchase.order", "button_confirm") == 1
    assert env.odoo.count_rpc("purchase.order", "button_approve") == 0

    mgr_grant_cb = env.find_button(mgr_prompt, "pgrant:")
    assert env.find_button(mgr_prompt, "prej:")

    # Manager clicks pgrant: -> button_approve transitions PO from 'to approve' to 'purchase' and notifies buyer
    seq_app = env.tg.last_seq()
    env.send_callback(actor_chat_id=1002, message_chat_id=1002, message_id=mgr_prompt["message_id"], callback_data=mgr_grant_cb)
    buyer_done = env.tg.wait_for(
        1001, after_seq=seq_app,
        predicate=lambda m: "cấp trên" in m["text"].lower() and order["name"].lower() in m["text"].lower(),
        timeout=25.0,
    )
    env.tg.wait_for(1002, after_seq=seq_app, predicate=lambda m: "đã phê duyệt" in m["text"].lower(), timeout=20.0)
    assert order["name"] in buyer_done["text"]
    assert "phê duyệt" in buyer_done["text"].lower()
    assert env.odoo.orders[order_id]["state"] == "purchase"
    assert env.odoo.count_rpc("purchase.order", "button_approve") == 1
    assert env.odoo.count_rpc("stock.picking", "button_validate") == 0
    assert env.odoo.count_rpc("account.move", "create") == 0


# ---------------------------------------------------------------------------
# E2E Test 3: Rejection at Level 1 AND Rejection at Level 2 (irreversible by old pgrant:)
# ---------------------------------------------------------------------------

def test_e2e_03_rejection_level1_and_level2_cannot_be_reversed(e2e_env: DualAppPurchaseHarness):
    env = e2e_env
    env.odoo.reset("studio")
    env.tg.clear()
    env.seed_users()

    # Part A: Reject at Level 1
    _p1, pappr1, _c1, pappr_cb1, oid1 = env.create_rfq_through_chat()
    seq_s1 = env.tg.last_seq()
    env.send_callback(actor_chat_id=1001, message_chat_id=1001, message_id=pappr1["message_id"], callback_data=pappr_cb1)
    l1_msg = env.tg.wait_for(1002, after_seq=seq_s1, predicate=lambda m: any(b.get("callback_data", "").startswith("prej:") for b in env.tg.buttons_of(m)))
    env.tg.wait_for(1001, after_seq=seq_s1, predicate=lambda m: "đã gửi yêu cầu phê duyệt" in m["text"].lower(), timeout=20.0)
    l1_rej_cb = env.find_button(l1_msg, "prej:")
    l1_grant_cb = env.find_button(l1_msg, "pgrant:")

    seq_r1 = env.tg.last_seq()
    env.send_callback(actor_chat_id=1002, message_chat_id=1002, message_id=l1_msg["message_id"], callback_data=l1_rej_cb)
    buyer_rej1 = env.tg.wait_for(1001, after_seq=seq_r1, predicate=lambda m: "từ chối" in m["text"].lower(), timeout=25.0)
    env.tg.wait_for(1002, after_seq=seq_r1, predicate=lambda m: "đã từ chối" in m["text"].lower(), timeout=20.0)
    assert "từ chối" in buyer_rej1["text"].lower()
    assert env.odoo.studio_entries_for(oid1)[0]["approved"] is False
    assert len(env.tg.substantive_for(1003, after_seq=seq_r1)) == 0  # L2 NEVER notified!

    # Clicking old pgrant: button CANNOT reverse rejection
    env.send_callback(actor_chat_id=1002, message_chat_id=1002, message_id=l1_msg["message_id"], callback_data=l1_grant_cb)
    time.sleep(1.0)
    assert len(env.odoo.studio_entries_for(oid1)) == 1
    assert env.odoo.studio_entries_for(oid1)[0]["approved"] is False
    env.record_trace(
        scenario="reject_l1", role="approver_l1", step="reject_level_1",
        order_id=oid1, order_name=env.odoo.orders[oid1]["name"],
        approval_level="L1", state_before="pending(L1,L2)", state_after="rejected",
    )

    # Part B: Approve Level 1 -> Reject at Level 2
    _p2, pappr2, _c2, pappr_cb2, oid2 = env.create_rfq_through_chat()
    seq_s2 = env.tg.last_seq()
    env.send_callback(actor_chat_id=1001, message_chat_id=1001, message_id=pappr2["message_id"], callback_data=pappr_cb2)
    l1_msg2 = env.tg.wait_for(1002, after_seq=seq_s2, predicate=lambda m: any(b.get("callback_data", "").startswith("pgrant:") for b in env.tg.buttons_of(m)))
    env.tg.wait_for(1001, after_seq=seq_s2, predicate=lambda m: "đã gửi yêu cầu phê duyệt" in m["text"].lower(), timeout=20.0)
    seq_a1 = env.tg.last_seq()
    env.send_callback(actor_chat_id=1002, message_chat_id=1002, message_id=l1_msg2["message_id"], callback_data=env.find_button(l1_msg2, "pgrant:"))
    l2_msg2 = env.tg.wait_for(1003, after_seq=seq_a1, predicate=lambda m: any(b.get("callback_data", "").startswith("prej:") for b in env.tg.buttons_of(m)))
    env.tg.wait_for(1002, after_seq=seq_a1, predicate=lambda m: "đã ghi nhận phê duyệt" in m["text"].lower(), timeout=20.0)
    l2_rej_cb = env.find_button(l2_msg2, "prej:")
    l2_grant_cb = env.find_button(l2_msg2, "pgrant:")

    seq_r2 = env.tg.last_seq()
    env.send_callback(actor_chat_id=1003, message_chat_id=1003, message_id=l2_msg2["message_id"], callback_data=l2_rej_cb)
    buyer_rej2 = env.tg.wait_for(1001, after_seq=seq_r2, predicate=lambda m: "từ chối" in m["text"].lower(), timeout=25.0)
    env.tg.wait_for(1003, after_seq=seq_r2, predicate=lambda m: "đã từ chối" in m["text"].lower(), timeout=20.0)
    assert "từ chối" in buyer_rej2["text"].lower()
    assert [(e["rule_id"][0], e["approved"]) for e in env.odoo.studio_entries_for(oid2)] == [(10, True), (20, False)]

    # Clicking old L2 pgrant: button CANNOT reverse L2 rejection
    env.send_callback(actor_chat_id=1003, message_chat_id=1003, message_id=l2_msg2["message_id"], callback_data=l2_grant_cb)
    time.sleep(1.0)
    assert [(e["rule_id"][0], e["approved"]) for e in env.odoo.studio_entries_for(oid2)] == [(10, True), (20, False)]
    env.record_trace(
        scenario="reject_l2", role="approver_l2", step="reject_level_2",
        order_id=oid2, order_name=env.odoo.orders[oid2]["name"],
        approval_level="L2", state_before="pending(L2)", state_after="rejected",
    )


# ---------------------------------------------------------------------------
# E2E Test 4: Permissions, Self-Approval, Out-of-Order, Out-of-Range, Expired Token, Account Switch
# ---------------------------------------------------------------------------

def test_e2e_04_permissions_out_of_order_tokens_and_account_switch(e2e_env: DualAppPurchaseHarness):
    env = e2e_env
    env.odoo.reset("studio")
    env.tg.clear()
    env.seed_users()

    # 1. Out-of-range ordinal ("chọn thứ hai" on 1-item list / no choices) -> clarifies, 0 writes
    env.send_text(1001, "Tạo yêu cầu báo giá mua hàng")
    r_oor = env.send_text(1001, "chọn thứ hai")
    assert "không có danh sách" in r_oor["text"].lower() or "chỉ có" in r_oor["text"].lower()
    assert env.odoo.count_rpc("purchase.order", "create") == 0

    # 2. Create RFQ and submit approval -> L1 receives pgrant:
    _prev, pappr_msg, _confirm_cb, pappr_cb, oid = env.create_rfq_through_chat()
    seq_s = env.tg.last_seq()
    env.send_callback(actor_chat_id=1001, message_chat_id=1001, message_id=pappr_msg["message_id"], callback_data=pappr_cb)
    l1_msg = env.tg.wait_for(1002, after_seq=seq_s, predicate=lambda m: any(b.get("callback_data", "").startswith("pgrant:") for b in env.tg.buttons_of(m)))
    l1_grant_cb = env.find_button(l1_msg, "pgrant:")
    l1_token = l1_grant_cb.split(":", 1)[1]

    # 3. Unauthorized user (chat 1004) tries to use L1's callback -> 0 writes!
    _, cb_u1 = env.send_callback(actor_chat_id=1004, message_chat_id=1004, message_id=l1_msg["message_id"], callback_data=l1_grant_cb)
    env.tg.wait_for_callback_answer(cb_u1)
    # 4. Buyer (chat 1001) tries self-approval with L1's callback -> 0 writes!
    _, cb_u2 = env.send_callback(actor_chat_id=1001, message_chat_id=1001, message_id=l1_msg["message_id"], callback_data=l1_grant_cb)
    env.tg.wait_for_callback_answer(cb_u2)
    # 5. L2 (chat 1003) tries out-of-order approval using L1's callback -> 0 writes!
    _, cb_u3 = env.send_callback(actor_chat_id=1003, message_chat_id=1003, message_id=l1_msg["message_id"], callback_data=l1_grant_cb)
    env.tg.wait_for_callback_answer(cb_u3)
    # 6. Wrong message_id for L1 -> 0 writes!
    _, cb_u4 = env.send_callback(actor_chat_id=1002, message_chat_id=1002, message_id=l1_msg["message_id"] + 999, callback_data=l1_grant_cb)
    env.tg.wait_for_callback_answer(cb_u4)
    # 7. Direct internal API call as L2 (user_id=3) trying to approve while L1 rule 10 is still pending -> 0 writes!
    #    (Also tests wrong-user token rejection at Gateway's internal approval-decision endpoint.)
    r_l2_direct = httpx.post(
        f"http://127.0.0.1:{env.gw_port}/internal/v1/users/3/business/purchases/approval-decision",
        headers={"Authorization": f"Bearer {env.agent_to_gw_secret}"},
        json={
            "telegram_user_id": 1003, "chat_id": 1003, "telegram_binding_id": "bind_l2",
            "token": l1_token, "decision": "approve",
        },
        timeout=10.0,
    )
    assert r_l2_direct.status_code == 200
    assert r_l2_direct.json()["status"] == "stale"

    # 8. Expired token (age created_at beyond 7d TTL) -> L1 click rejected with 0 writes!
    with env.session_factory() as db:
        row = db.get(PurchaseApprovalToken, l1_token)
        row.created_at = time.time() - (8 * 24 * 3600)
        db.commit()
    seq_exp = env.tg.last_seq()
    env.send_callback(actor_chat_id=1002, message_chat_id=1002, message_id=l1_msg["message_id"], callback_data=l1_grant_cb)
    exp_reply = env.tg.wait_for(1002, after_seq=seq_exp, timeout=15.0)
    assert "cũ" in exp_reply["text"].lower() or "hết" in exp_reply["text"].lower() or "xử lý" in exp_reply["text"].lower()
    assert env.odoo.count_rpc("studio.approval.rule", "set_approval") == 0

    # Restore TTL, then switch/relink L1's Telegram binding_id mid-flow -> L1 click rejected with 0 writes!
    with env.session_factory() as db:
        row = db.get(PurchaseApprovalToken, l1_token)
        row.created_at = time.time()
        conn = db.query(TelegramConnection).filter_by(user_id=2).first()
        conn.binding_id = "bind_l1_switched"
        db.commit()
    _, cb_sw = env.send_callback(actor_chat_id=1002, message_chat_id=1002, message_id=l1_msg["message_id"], callback_data=l1_grant_cb)
    env.tg.wait_for_callback_answer(cb_sw)
    time.sleep(0.8)
    assert env.odoo.count_rpc("studio.approval.rule", "set_approval") == 0

    # 9. Buyer switches account/binding mid-flow after preview -> old confirm button blocked with 0 PO creates!
    env.seed_users()
    creates_before = env.odoo.count_rpc("purchase.order", "create")
    env.send_text(1001, "Tạo yêu cầu báo giá mua hàng")
    r2 = env.send_text(1001, "Công ty Duy Nhất")
    assert "sản phẩm" in r2["text"].lower()
    env.send_text(1001, "Ghế công thái học")
    prev = env.send_text(1001, "2 cái")
    confirm_cb = env.find_button(prev, "confirm:")
    with env.session_factory() as db:
        conn_b = db.query(TelegramConnection).filter_by(user_id=1).first()
        conn_b.binding_id = "bind_buyer_switched"
        db.commit()
    _, cb_bsw = env.send_callback(actor_chat_id=1001, message_chat_id=1001, message_id=prev["message_id"], callback_data=confirm_cb)
    env.tg.wait_for_callback_answer(cb_bsw)
    time.sleep(0.8)
    assert env.odoo.count_rpc("purchase.order", "create") == creates_before


# ---------------------------------------------------------------------------
# E2E Test 5: Commercial Mutation on Fake Odoo After Preview AND After Approval Submit
# ---------------------------------------------------------------------------

def test_e2e_05_commercial_mutation_invalidates_submit_and_approval(e2e_env: DualAppPurchaseHarness):
    env = e2e_env
    env.odoo.reset("studio")
    env.tg.clear()
    env.seed_users()

    # Part A: External Odoo price change after RFQ creation blocks pappr: submit (0 approval requests)
    _prev1, pappr1, _c1, pappr_cb1, oid1 = env.create_rfq_through_chat()
    env.odoo.mutate_order_line(oid1, price_unit=750000.0)
    seq_m1 = env.tg.last_seq()
    env.send_callback(actor_chat_id=1001, message_chat_id=1001, message_id=pappr1["message_id"], callback_data=pappr_cb1)
    stale1 = env.tg.wait_for(1001, after_seq=seq_m1, timeout=20.0)
    assert "đã thay đổi" in stale1["text"].lower() or "hết hiệu lực" in stale1["text"].lower()
    assert len(env.odoo.studio_requests) == 0

    # Part B: External Odoo quantity change AFTER approval submit blocks L1 pgrant: (0 set_approval writes)
    _prev2, pappr2, _c2, pappr_cb2, oid2 = env.create_rfq_through_chat()
    seq_s2 = env.tg.last_seq()
    env.send_callback(actor_chat_id=1001, message_chat_id=1001, message_id=pappr2["message_id"], callback_data=pappr_cb2)
    l1_msg = env.tg.wait_for(1002, after_seq=seq_s2, predicate=lambda m: any(b.get("callback_data", "").startswith("pgrant:") for b in env.tg.buttons_of(m)))
    l1_grant_cb = env.find_button(l1_msg, "pgrant:")

    env.odoo.mutate_order_line(oid2, product_qty=9.0)
    seq_m2 = env.tg.last_seq()
    env.send_callback(actor_chat_id=1002, message_chat_id=1002, message_id=l1_msg["message_id"], callback_data=l1_grant_cb)
    stale2 = env.tg.wait_for(1002, after_seq=seq_m2, timeout=20.0)
    assert "đã thay đổi" in stale2["text"].lower() or "hết hiệu lực" in stale2["text"].lower()
    assert env.odoo.count_rpc("studio.approval.rule", "set_approval") == 0


# ---------------------------------------------------------------------------
# E2E Test 6: Concurrent Confirm Clicks + Network Drop After Odoo Write + Restart
# ---------------------------------------------------------------------------

def test_e2e_06_concurrent_confirms_and_network_drop_after_write(e2e_env: DualAppPurchaseHarness):
    env = e2e_env
    env.odoo.reset("studio")
    env.tg.clear()
    env.seed_users()

    # Part A: Two simultaneous confirm callbacks from 2 threads -> EXACTLY 1 purchase.order.create!
    env.send_text(1001, "Tạo yêu cầu báo giá mua hàng")
    env.send_text(1001, "Công ty Duy Nhất")
    env.send_text(1001, "Ghế công thái học")
    preview = env.send_text(1001, "2 cái")
    confirm_cb = env.find_button(preview, "confirm:")

    barrier = threading.Barrier(2)
    seq_conc = env.tg.last_seq()
    u1, u2 = env.next_update_id(), env.next_update_id()

    def fire(uid: int) -> None:
        barrier.wait(timeout=5)
        env.send_callback(
            actor_chat_id=1001, message_chat_id=1001,
            message_id=preview["message_id"], callback_data=confirm_cb, update_id=uid,
        )

    t1 = threading.Thread(target=fire, args=(u1,))
    t2 = threading.Thread(target=fire, args=(u2,))
    t1.start()
    t2.start()
    t1.join(timeout=15)
    t2.join(timeout=15)

    pappr_conc = env.tg.wait_for(
        1001, after_seq=seq_conc,
        predicate=lambda m: any(b.get("callback_data", "").startswith("pappr:") for b in env.tg.buttons_of(m)),
        timeout=25.0,
    )
    env.tg.wait_for(
        1001, after_seq=seq_conc,
        predicate=lambda m: m["message_id"] != pappr_conc["message_id"] and ("odoo" in m["text"].lower() or "p00" in m["text"].lower()),
        timeout=20.0,
    )
    time.sleep(1.0)
    assert env.odoo.count_rpc("purchase.order", "create") == 1

    # Part B: Network drop AFTER Odoo persists purchase.order.create -> unknown_result, no auto-recreate on replay/restart!
    env.send_text(1001, "Tạo yêu cầu báo giá mua hàng")
    env.send_text(1001, "Công ty Duy Nhất")
    env.send_text(1001, "Ghế công thái học")
    prev_drop = env.send_text(1001, "4 cái")
    confirm_drop_cb = env.find_button(prev_drop, "confirm:")

    env.odoo.drop_after_write[("purchase.order", "create")] = 1
    seq_drop = env.tg.last_seq()
    env.send_callback(actor_chat_id=1001, message_chat_id=1001, message_id=prev_drop["message_id"], callback_data=confirm_drop_cb)
    drop_reply = env.tg.wait_for(1001, after_seq=seq_drop, timeout=25.0)
    assert any(k in drop_reply["text"].lower() for k in ("chưa xác định", "chưa xác minh", "mất kết nối", "đối soát")), drop_reply
    assert env.odoo.count_rpc("purchase.order", "create") == 2  # +1 for this order (persisted before drop, NEVER retried!)
    with env.session_factory() as db:
        unknown_ops = db.query(ActionOperation).filter_by(action="business.purchases.create", status="unknown_result").all()
        assert len(unknown_ops) == 1

    # Restart Gateway & replay confirm -> MUST stay 2 (no duplicate RFQ!)
    env.restart_gateway()
    env.send_callback(actor_chat_id=1001, message_chat_id=1001, message_id=prev_drop["message_id"], callback_data=confirm_drop_cb)
    time.sleep(1.5)
    assert env.odoo.count_rpc("purchase.order", "create") == 2

    # Part C: Network drop AFTER Odoo persists studio.approval.rule.set_approval -> unknown_result, replay does NOT re-call!
    _p3, pappr3, _c3, pappr_cb3, oid3 = env.create_rfq_through_chat()
    seq_s3 = env.tg.last_seq()
    env.send_callback(actor_chat_id=1001, message_chat_id=1001, message_id=pappr3["message_id"], callback_data=pappr_cb3)
    l1_drop_msg = env.tg.wait_for(1002, after_seq=seq_s3, predicate=lambda m: any(b.get("callback_data", "").startswith("pgrant:") for b in env.tg.buttons_of(m)))
    env.tg.wait_for(1001, after_seq=seq_s3, predicate=lambda m: "đã gửi yêu cầu phê duyệt" in m["text"].lower(), timeout=20.0)
    l1_drop_cb = env.find_button(l1_drop_msg, "pgrant:")

    env.odoo.drop_after_write[("studio.approval.rule", "set_approval")] = 1
    seq_ad = env.tg.last_seq()
    env.send_callback(actor_chat_id=1002, message_chat_id=1002, message_id=l1_drop_msg["message_id"], callback_data=l1_drop_cb)
    ad_reply = env.tg.wait_for(1002, after_seq=seq_ad, timeout=25.0)
    assert any(k in ad_reply["text"].lower() for k in ("chưa xác định", "chưa xác minh", "mất kết nối", "đối soát")), ad_reply
    assert env.odoo.count_rpc("studio.approval.rule", "set_approval") == 1

    # Replay L1 pgrant: directly via Gateway -> still unknown_result and STILL 1 set_approval RPC!
    l1_tok = l1_drop_cb.split(":", 1)[1]
    replay_dec = httpx.post(
        f"http://127.0.0.1:{env.gw_port}/internal/v1/users/2/business/purchases/approval-decision",
        headers={"Authorization": f"Bearer {env.agent_to_gw_secret}"},
        json={
            "telegram_user_id": 1002, "chat_id": 1002, "telegram_binding_id": "bind_l1",
            "token": l1_tok, "decision": "approve",
        },
        timeout=10.0,
    )
    assert replay_dec.status_code == 200
    assert replay_dec.json()["status"] == "unknown_result"
    assert env.odoo.count_rpc("studio.approval.rule", "set_approval") == 1
    env.assert_logs_sanitized([l1_tok])

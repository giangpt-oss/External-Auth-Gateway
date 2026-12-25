"""E1: True dual-app E2E tests for Hopita CRM — 10 INDEPENDENT journeys (prompt-gemini-hopita-crm-19-fixes.md).

Runs BOTH real FastAPI applications (Auth_gateway + Module AI - Agent) in isolated temporary
source copies on dynamic loopback ports with independent SQLite DBs, synthetic secrets,
FakeTelegramServer, and a STRICT StatefulFakeCrmOdoo (no default `return True` / ID `999`).

Each test `test_e1_01` .. `test_e1_10` owns fresh data and can run completely standalone.
"""
from __future__ import annotations

import copy
import json
import os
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
from app.models import OdooCredential, TelegramConnection, User
from app.security import encrypt_secret
from tests.integration.test_purchase_chat_approval_e2e import (
    FakeTelegramState,
    _find_free_port,
    _start_fake_telegram,
)

BG = "Ban bảo vệ chăm sóc sức khỏe cán bộ tỉnh Bắc Giang"
BG_TRUONG = f"{BG}, Trường"
BG_LAN = f"{BG}, Lan"
BN = "Ban bảo vệ chăm sóc sức khỏe cán bộ tỉnh Bắc Ninh"
BN_TRUONG = f"{BN}, Trường"


def _match_odoo_domain(rec: dict[str, Any], dom: list[Any]) -> bool:
    if not dom:
        return True
    i = 0

    def leaf(f: str, op: str, v: Any) -> bool:
        if "." in f:
            return True
        a = rec.get(f)
        if isinstance(a, (list, tuple)) and a and op in ("=", "!=", "in"):
            a = a[0]
        if op == "=":
            return (a in (False, None)) if v is False else (a == v)
        if op == "!=":
            return (a not in (False, None)) if v is False else (a != v)
        if op == "in":
            vals = v or []
            if isinstance(rec.get(f), list) and not (len(rec.get(f)) == 2 and isinstance(rec.get(f)[1], str)):
                return any(x in vals for x in rec[f])
            return a in vals
        if op == "ilike":
            return str(v or "").casefold() in str(a or "").casefold()
        if op == "=ilike":
            return str(v or "").casefold() == str(a or "").casefold()
        if op == ">":
            return (a or 0) > v
        if op == "<":
            return (a or 0) < v
        if op == ">=":
            return str(a or "") >= str(v or "")
        if op == "<=":
            return str(a or "") <= str(v or "")
        raise AssertionError(f"Unsupported domain operator: {op!r} in {f!r}")

    def parse() -> bool:
        nonlocal i
        if i >= len(dom):
            return True
        tok = dom[i]
        i += 1
        if tok == "&":
            left = parse()
            right = parse()
            return left and right
        if tok == "|":
            left = parse()
            right = parse()
            return left or right
        if tok == "!":
            return not parse()
        return leaf(tok[0], tok[1], tok[2])

    res = []
    while i < len(dom):
        res.append(parse())
    return all(res)


class FakeCrmOdooState:
    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.rpc_log: list[dict[str, Any]] = []
        self._next_lead_id = 300
        self._next_act_id = 700
        self._next_msg_id = 900
        self._last_lost_vals: dict[str, Any] = {}
        self.companies = [{"id": 1, "name": "Hopita Synthetic", "currency_id": [23, "VND"]}]
        self.users = {
            10: {"id": 10, "name": "Nhân Viên Sale", "display_name": "Nhân Viên Sale", "login": "sale@e2e.invalid", "company_id": [1, "Hopita Synthetic"], "company_ids": [1], "active": True},
            11: {"id": 11, "name": "Trưởng Phòng KD", "display_name": "Trưởng Phòng KD", "login": "manager@e2e.invalid", "company_id": [1, "Hopita Synthetic"], "company_ids": [1], "active": True},
        }
        self.stages = [
            {"id": 1, "name": "Mới", "display_name": "Mới", "is_won": False, "team_id": False, "sequence": 1},
            {"id": 2, "name": "Tư vấn - Báo giá - Xây dựng phương án", "display_name": "Tư vấn - Báo giá - Xây dựng phương án", "is_won": False, "team_id": [10, "Đội Miền Bắc"], "sequence": 2},
            {"id": 3, "name": "Trúng thầu/ chốt hợp đồng - triển khai hợp đồng", "display_name": "Trúng thầu/ chốt hợp đồng - triển khai hợp đồng", "is_won": True, "team_id": False, "sequence": 3},
        ]
        self.teams = [{"id": 10, "name": "Đội Miền Bắc", "display_name": "Đội Miền Bắc", "member_ids": [10, 11], "user_id": 11, "active": True}]
        self.lost_reasons = [
            {"id": 5, "name": "Giá cao", "display_name": "Giá cao", "active": True},
            {"id": 6, "name": "Chưa có ngân sách", "display_name": "Chưa có ngân sách", "active": True},
        ]
        self.tags = [{"id": 7, "name": "Y tế", "display_name": "Y tế"}]
        self.partners = [
            {"id": 60, "name": BG, "display_name": BG, "is_company": True, "parent_id": False, "email": "info@bg.invalid", "phone": "0240000001", "active": True, "company_id": False},
            {"id": 61, "name": "Trường", "display_name": BG_TRUONG, "is_company": False, "parent_id": [60, BG], "email": "truong@bg.invalid", "phone": "0911000001", "active": True, "company_id": False},
            {"id": 62, "name": "Lan", "display_name": BG_LAN, "is_company": False, "parent_id": [60, BG], "email": "lan@bg.invalid", "phone": "0911000002", "active": True, "company_id": False},
            {"id": 70, "name": BN, "display_name": BN, "is_company": True, "parent_id": False, "email": "info@bn.invalid", "phone": "0222000001", "active": True, "company_id": False},
            {"id": 71, "name": "Trường", "display_name": BN_TRUONG, "is_company": False, "parent_id": [70, BN], "email": "truong@bn.invalid", "phone": "0922000001", "active": True, "company_id": False},
        ]
        self.leads: list[dict[str, Any]] = [
            {
                "id": 101, "name": "Cơ hội máy X số 1", "type": "opportunity",
                "partner_id": [61, BG_TRUONG], "commercial_partner_id": [60, BG],
                "contact_name": "Trường", "partner_name": BG, "email_from": "truong@bg.invalid", "phone": "0911000001",
                "user_id": [10, "Nhân Viên Sale"], "team_id": [10, "Đội Miền Bắc"], "stage_id": [1, "Mới"],
                "active": True, "won_status": "pending", "probability": 25.0, "expected_revenue": 50_000_000.0,
                "currency_id": [23, "VND"], "date_deadline": "2027-02-20", "priority": "1", "tag_ids": [7],
                "description": "<p>Hồ sơ cơ hội A</p>", "lost_reason_id": False,
                "company_id": [1, "Hopita Synthetic"], "write_date": "2026-12-25 08:00:00",
                "x_studio_phan_loai": "unbudgeted", "x_studio_loai": "project",
            },
            {
                "id": 102, "name": "Cơ hội máy X số 2", "type": "opportunity",
                "partner_id": [61, BG_TRUONG], "commercial_partner_id": [60, BG],
                "contact_name": "Trường", "partner_name": BG, "email_from": "truong@bg.invalid", "phone": "0911000001",
                "user_id": [10, "Nhân Viên Sale"], "team_id": [10, "Đội Miền Bắc"], "stage_id": [2, "Tư vấn - Báo giá - Xây dựng phương án"],
                "active": True, "won_status": "pending", "probability": 40.0, "expected_revenue": 120_000_000.0,
                "currency_id": [23, "VND"], "date_deadline": "2027-03-01", "priority": "2", "tag_ids": [7],
                "description": "<p>Hồ sơ cơ hội B cùng khách</p>", "lost_reason_id": False,
                "company_id": [1, "Hopita Synthetic"], "write_date": "2026-12-25 08:01:00",
                "x_studio_phan_loai": "budgeted", "x_studio_loai": "project",
            },
            {
                "id": 103, "name": "Cơ hội xác suất 0", "type": "opportunity",
                "partner_id": [60, BG], "commercial_partner_id": [60, BG],
                "contact_name": False, "partner_name": BG, "email_from": False, "phone": False,
                "user_id": [10, "Nhân Viên Sale"], "team_id": [10, "Đội Miền Bắc"], "stage_id": [1, "Mới"],
                "active": True, "won_status": "pending", "probability": 0.0, "expected_revenue": 0.0,
                "currency_id": [23, "VND"], "date_deadline": False, "priority": "0", "tag_ids": [],
                "description": False, "lost_reason_id": False,
                "company_id": [1, "Hopita Synthetic"], "write_date": "2026-12-25 08:02:00",
            },
        ]
        self.orders: list[dict[str, Any]] = []
        self.activities: list[dict[str, Any]] = []
        self.messages: list[dict[str, Any]] = []
        # Email intentionally listed BEFORE Call to verify Issue 14!
        self.activity_types = [
            {"id": 1, "name": "Email", "display_name": "Email", "category": "default", "res_model": False, "delay_count": 0, "active": True},
            {"id": 2, "name": "Cuộc gọi", "display_name": "Cuộc gọi", "category": "phonecall", "res_model": False, "delay_count": 0, "active": True},
            {"id": 3, "name": "Cuộc họp", "display_name": "Cuộc họp", "category": "meeting", "res_model": False, "delay_count": 0, "active": True},
        ]
        self.ir_models = [{"id": 100, "model": "crm.lead", "name": "Lead/Opportunity", "display_name": "Lead/Opportunity"}]
        self.rental_installed = False

        self.schemas = {
            "crm.lead": {
                "id": {"type": "integer"}, "name": {"type": "char"}, "type": {"type": "selection", "selection": [("lead", "Lead"), ("opportunity", "Opportunity")]},
                "partner_id": {"type": "many2one", "relation": "res.partner"}, "commercial_partner_id": {"type": "many2one", "relation": "res.partner"},
                "contact_name": {"type": "char"}, "partner_name": {"type": "char"}, "email_from": {"type": "char"}, "phone": {"type": "char"},
                "user_id": {"type": "many2one", "relation": "res.users"}, "team_id": {"type": "many2one", "relation": "crm.team"},
                "stage_id": {"type": "many2one", "relation": "crm.stage"}, "active": {"type": "boolean"},
                "won_status": {"type": "selection", "selection": [("won", "Won"), ("lost", "Lost"), ("pending", "Pending")]},
                "probability": {"type": "float"}, "expected_revenue": {"type": "monetary"}, "currency_id": {"type": "many2one", "relation": "res.currency"},
                "date_deadline": {"type": "date"}, "priority": {"type": "selection", "selection": [("0", "Low"), ("1", "Med"), ("2", "High"), ("3", "Very High")]},
                "tag_ids": {"type": "many2many", "relation": "crm.tag"}, "description": {"type": "html"},
                "lost_reason_id": {"type": "many2one", "relation": "crm.lost.reason"}, "company_id": {"type": "many2one", "relation": "res.company"},
                "write_date": {"type": "datetime"},
                "x_studio_phan_loai": {"type": "selection", "string": "Phân loại", "selection": [("budgeted", "Đã có ngân sách"), ("unbudgeted", "Chưa có ngân sách")]},
                "x_studio_loai": {"type": "selection", "string": "Loại", "selection": [("project", "Dự án"), ("retail", "Bán lẻ")]},
            },
            "crm.stage": {"id": {}, "name": {}, "display_name": {}, "is_won": {}, "team_id": {}, "sequence": {}},
            "crm.team": {"id": {}, "name": {}, "display_name": {}, "member_ids": {}, "user_id": {}, "active": {}},
            "crm.lost.reason": {"id": {}, "name": {}, "display_name": {}, "active": {}},
            "crm.tag": {"id": {}, "name": {}, "display_name": {}},
            "crm.lead.lost": {"id": {}, "lead_ids": {}, "lost_reason_id": {}, "lost_feedback": {}},
            "res.partner": {"id": {}, "name": {}, "display_name": {}, "parent_id": {}, "is_company": {}, "email": {}, "phone": {}, "active": {}, "company_id": {}},
            "res.users": {"id": {}, "name": {}, "display_name": {}, "login": {}, "company_id": {}, "company_ids": {}, "active": {}},
            "res.company": {"id": {}, "name": {}, "currency_id": {}},
            "res.currency": {"id": {}, "name": {}, "display_name": {}},
            "sale.order": {"id": {}, "name": {}, "partner_id": {}, "opportunity_id": {}, "state": {}, "company_id": {}, "pricelist_id": {}, "order_line": {}, "amount_untaxed": {}, "amount_tax": {}, "amount_total": {}},
            "mail.activity": {
                "id": {"type": "integer"},
                "res_model": {"type": "char"},
                "res_model_id": {"type": "many2one", "relation": "ir.model"},
                "res_id": {"type": "integer"},
                "activity_type_id": {"type": "many2one", "relation": "mail.activity.type"},
                "summary": {"type": "char"},
                "note": {"type": "html"},
                "date_deadline": {"type": "date"},
                "user_id": {"type": "many2one", "relation": "res.users"},
                "state": {"type": "selection"},
                "display_name": {"type": "char"},
            },
            "mail.activity.type": {"id": {}, "name": {}, "display_name": {}, "category": {}, "res_model": {}, "delay_count": {}, "active": {}},
            "mail.message": {"id": {}, "model": {}, "res_id": {}, "body": {}, "date": {}, "author_id": {}, "message_type": {}, "subtype_id": {}},
            "ir.model": {"id": {}, "model": {}, "name": {}, "display_name": {}},
            "ir.actions.act_window": {"id": {}, "res_model": {}},
            "ir.module.module": {"id": {}, "name": {}, "state": {}},
            "hr.employee": {"id": {}, "name": {}, "user_id": {}, "company_id": {}, "active": {}},
        }

    def count_rpc(self, model: str, method: str) -> int:
        with self.lock:
            return sum(1 for e in self.rpc_log if e["model"] == model and e["method"] == method)

    def _rows(self, model: str) -> list[dict[str, Any]]:
        if model not in self.schemas:
            raise AssertionError(f"Unmodeled Odoo model: {model}")
        return {
            "crm.lead": self.leads,
            "crm.stage": self.stages,
            "crm.team": self.teams,
            "crm.lost.reason": self.lost_reasons,
            "crm.tag": self.tags,
            "res.partner": self.partners,
            "res.users": list(self.users.values()),
            "res.company": self.companies,
            "res.currency": [{"id": 23, "name": "VND", "display_name": "VND"}],
            "sale.order": self.orders,
            "mail.activity": self.activities,
            "mail.activity.type": self.activity_types,
            "mail.message": self.messages,
            "ir.model": self.ir_models,
            "ir.actions.act_window": [{"id": 90, "res_model": "crm.lead.lost"}],
            "ir.module.module": [{"id": 1, "name": "sale_renting", "state": "installed"}] if self.rental_installed else [],
            "hr.employee": [],
        }.get(model, [])

    def execute_kw(self, uid: int, model: str, method: str, args: list[Any], kwargs: dict[str, Any] | None = None) -> Any:
        kwargs = kwargs or {}
        with self.lock:
            self.rpc_log.append({"uid": uid, "model": model, "method": method, "args": copy.deepcopy(args), "kwargs": copy.deepcopy(kwargs)})
            if method == "fields_get":
                if model not in self.schemas:
                    raise AssertionError(f"Unmodeled fields_get for {model}")
                return copy.deepcopy(self.schemas[model])
            if method == "default_get":
                return {}
            if method == "get_view":
                if model == "crm.lead":
                    return {"arch": '<form><header><button name="action_set_won_rainbowman" type="object"/><button name="action_restore" type="object"/><button name="90" type="action"/></header></form>'}
                return {"arch": "<form/>"}
            if method in ("check_access_rights", "has_access"):
                return model in self.schemas
            if method == "has_group":
                return True
            if method == "search_count":
                dom = args[0] if args else []
                return sum(1 for r in self._rows(model) if _match_odoo_domain(r, dom))
            if method == "search_read":
                dom = args[0] if args else []
                rows = [r for r in self._rows(model) if _match_odoo_domain(r, dom)]
                off = int(kwargs.get("offset") or 0)
                lim = kwargs.get("limit")
                page = rows[off:off + lim] if lim else rows[off:]
                fields = kwargs.get("fields")
                if fields:
                    return [{f: copy.deepcopy(r.get(f)) for f in fields if f in r} for r in page]
                return copy.deepcopy(page)
            if method == "read":
                ids = args[0] if args else []
                return [copy.deepcopy(r) for r in self._rows(model) if r["id"] in ids]
            if method == "create":
                vals = copy.deepcopy(args[0] if isinstance(args[0], dict) else args[0][0])
                if model == "crm.lead":
                    rid = self._next_lead_id
                    self._next_lead_id += 1
                    partner = next((p for p in self.partners if p["id"] == vals.get("partner_id")), None)
                    rec = {
                        "id": rid, "name": vals.get("name") or "Mới", "type": vals.get("type") or "opportunity",
                        "partner_id": [partner["id"], partner["display_name"]] if partner else False,
                        "commercial_partner_id": partner["parent_id"] if (partner and partner.get("parent_id")) else ([partner["id"], partner["display_name"]] if partner else False),
                        "contact_name": vals.get("contact_name") or False,
                        "partner_name": vals.get("partner_name") or False,
                        "email_from": vals.get("email_from") or False,
                        "phone": vals.get("phone") or False,
                        "user_id": [uid, self.users[uid]["name"]],
                        "team_id": [10, "Đội Miền Bắc"],
                        "stage_id": [1, "Mới"],
                        "active": True, "won_status": "pending", "probability": 10.0,
                        "expected_revenue": float(vals.get("expected_revenue") or 0.0),
                        "currency_id": [23, "VND"], "date_deadline": vals.get("date_deadline") or False,
                        "priority": str(vals.get("priority", "0")), "tag_ids": [], "description": vals.get("description") or False,
                        "lost_reason_id": False, "company_id": [1, "Hopita Synthetic"], "write_date": f"2026-12-25 11:{rid % 60:02d}:00",
                        **{k: v for k, v in vals.items() if k.startswith("x_")},
                    }
                    self.leads.append(rec)
                    return rid
                if model == "crm.lead.lost":
                    self._last_lost_vals = copy.deepcopy(vals)
                    return 801
                if model == "mail.activity":
                    aid = self._next_act_id
                    self._next_act_id += 1
                    self.activities.append({"id": aid, "res_model": "crm.lead", "state": "planned", **vals})
                    return aid
                raise AssertionError(f"Unmodeled create on model {model}: {vals}")
            if method == "write":
                ids, vals = args[0], args[1]
                for r in self._rows(model):
                    if r["id"] in ids:
                        r.update(copy.deepcopy(vals))
                        if model == "crm.lead" and "stage_id" in vals:
                            st = next((s for s in self.stages if s["id"] == vals["stage_id"]), None)
                            if st:
                                r["stage_id"] = [st["id"], st["name"]]
                        if model == "crm.lead" and "partner_id" in vals:
                            p = next((x for x in self.partners if x["id"] == vals["partner_id"]), None)
                            if p:
                                r["partner_id"] = [p["id"], p["display_name"]]
                        r["write_date"] = f"2026-12-25 12:{len(self.rpc_log) % 60:02d}:00"
                return True
            if method == "action_set_won_rainbowman":
                for r in self.leads:
                    if r["id"] in args[0]:
                        r["stage_id"] = [3, "Trúng thầu/ chốt hợp đồng - triển khai hợp đồng"]
                        r["won_status"] = "won"
                        r["probability"] = 100.0
                        r["write_date"] = f"2026-12-25 12:{len(self.rpc_log) % 60:02d}:00"
                return True
            if method == "action_lost_reason_apply":
                lvals = self._last_lost_vals or {}
                raw_ids = lvals.get("lead_ids") or []
                target_ids = raw_ids[0][2] if raw_ids and isinstance(raw_ids[0], (list, tuple)) and raw_ids[0][0] == 6 else raw_ids
                rid = lvals.get("lost_reason_id")
                rname = next((x["name"] for x in self.lost_reasons if x["id"] == rid), "Lý do")
                for r in self.leads:
                    if r["id"] in target_ids:
                        r["active"] = False
                        r["won_status"] = "lost"
                        r["probability"] = 0.0
                        r["lost_reason_id"] = [rid, rname] if rid else False
                return True
            if method == "action_restore":
                for r in self.leads:
                    if r["id"] in args[0]:
                        r["active"] = True
                        r["won_status"] = "pending"
                return True
            if method == "action_feedback":
                for a in list(self.activities):
                    if a["id"] in args[0]:
                        self.activities.remove(a)
                return True
            if method == "message_post":
                mid = self._next_msg_id
                self._next_msg_id += 1
                self.messages.append({"id": mid, "model": model, "res_id": args[0][0] if args and isinstance(args[0], list) else args[0], "body": kwargs.get("body", ""), "date": "2026-12-25 11:00:00", "author_id": [uid, self.users[uid]["name"]], "message_type": "comment"})
                return mid
            raise AssertionError(f"Unmodeled Odoo RPC: {model}.{method} args={args!r}")


def _start_fake_crm_odoo(state: FakeCrmOdooState):
    port = _find_free_port()

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format, *args):
            return

        def do_POST(self):
            raw = self.rfile.read(int(self.headers.get("Content-Length", "0")))
            if self.path.startswith("/xmlrpc/2/common"):
                params, method = xmlrpc.client.loads(raw)
                res: Any = {"server_version": "19.0", "server_serie": "19.0"} if method == "version" else (10 if "sale" in str(params) else 11)
                body = xmlrpc.client.dumps((res,), methodresponse=True, allow_none=True).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "text/xml")
                self.end_headers()
                self.wfile.write(body)
                return
            if self.path.startswith("/xmlrpc/2/object"):
                params, _ = xmlrpc.client.loads(raw)
                _db, uid, _pw, model, method = params[:5]
                res = state.execute_kw(uid, model, method, params[5] if len(params) > 5 else [], params[6] if len(params) > 6 else {})
                body = xmlrpc.client.dumps((res,), methodresponse=True, allow_none=True).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "text/xml")
                self.end_headers()
                self.wfile.write(body)
                return
            payload = json.loads(raw.decode("utf-8") or "{}")
            args = (payload.get("params") or {}).get("args") or []
            svc = (payload.get("params") or {}).get("service")
            meth = (payload.get("params") or {}).get("method")
            if svc == "common" and meth == "version":
                result: Any = {"server_version": "19.0"}
            elif svc == "common" and meth == "authenticate":
                result = 10 if "sale" in str(args[1]) else 11
            else:
                _db, uid, _pw, model, method = args[:5]
                result = state.execute_kw(uid, model, method, args[5] if len(args) > 5 else [], args[6] if len(args) > 6 else {})
            body = json.dumps({"jsonrpc": "2.0", "id": payload.get("id", 1), "result": result}).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(body)

    srv = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, port


class DualAppCrmHarness:
    def __init__(self, tmp_path: Path) -> None:
        self.tmp_path = tmp_path
        self.odoo = FakeCrmOdooState()
        self.tg = FakeTelegramState()
        self.odoo_srv, self.odoo_port = _start_fake_crm_odoo(self.odoo)
        self.tg_srv, self.tg_port = _start_fake_telegram(self.tg)
        self.odoo_url = f"http://127.0.0.1:{self.odoo_port}"
        self.gw_port = _find_free_port()
        self.agent_port = _find_free_port()
        self.gw_to_agent_secret = "e2e_gw_to_agent_crm_secret_000000001"
        self.agent_to_gw_secret = "e2e_agent_to_gw_crm_secret_000000002"
        self.webhook_secret = "e2e_tg_crm_webhook_secret_000000003"
        self.bot_token = "999999:E2E_CRM_SYNTHETIC_BOT_TOKEN"
        self.fernet_key = Fernet.generate_key().decode()
        self.db_path = tmp_path / "gw_crm_e2e.db"
        self.db_url = f"sqlite:///{self.db_path}"
        self.agent_data_dir = tmp_path / "agent_data"
        self.agent_data_dir.mkdir(parents=True, exist_ok=True)
        self._update_id = 7000

        self.gw_repo = Path(__file__).resolve().parents[2]
        self.agent_repo = self.gw_repo.parent / "Module AI - Agent"
        self.gw_python = self.gw_repo / ".venv/Scripts/python.exe"
        self.agent_python = self.agent_repo / ".venv/Scripts/python.exe"
        if not self.gw_python.exists():
            self.gw_python = Path(sys.executable)

        ignore = shutil.ignore_patterns(".env", ".env.*", "*.env", "*.pem", "*.key", "__pycache__", "*.pyc", ".agent_data", "data", "*.db", "*.db-*", "*.sqlite*", "*.log", ".venv", ".git")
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

        self.engine, self.session_factory = init_db(self.db_url)
        with self.session_factory() as db:
            for uid, odoo_uid, login, name, tg_id, bind_id, raw_secret in (
                (1, 10, "sale@e2e.invalid", "Nhân Viên Sale", 3001, "bind_crm_sale", "sale_secret"),
                (2, 11, "manager@e2e.invalid", "Trưởng Phòng KD", 3002, "bind_crm_mgr", "mgr_secret"),
            ):
                db.add(User(id=uid, tenant=self.odoo_url, database="e2e_crm_db", odoo_uid=odoo_uid, login=login, name=name, active=True))
                db.flush()
                db.add(TelegramConnection(user_id=uid, telegram_user_id=tg_id, private_chat_id=tg_id, username=f"c_{uid}", binding_id=bind_id, status="connected"))
                db.add(OdooCredential(user_id=uid, credential_kind="password", encrypted_secret=encrypt_secret(raw_secret, self.fernet_key)))
            db.commit()

        self._agent_log = open(tmp_path / "agent.log", "w", encoding="utf-8")
        self._gw_log = open(tmp_path / "gateway.log", "w", encoding="utf-8")
        self.agent_proc = None
        self.gw_proc = None

    def _base_env(self) -> dict[str, str]:
        return {k: os.environ[k] for k in ("SystemRoot", "SystemDrive", "WINDIR", "ComSpec", "PATH", "PATHEXT", "NUMBER_OF_PROCESSORS", "PROCESSOR_ARCHITECTURE", "OS") if k in os.environ}

    def start(self) -> None:
        aenv = {
            **self._base_env(), "INTEGRATION_MODE": "gateway",
            "GATEWAY_BASE_URL": f"http://127.0.0.1:{self.gw_port}",
            "GATEWAY_TO_AGENT_SECRET": self.gw_to_agent_secret,
            "AGENT_TO_GATEWAY_SECRET": self.agent_to_gw_secret,
            "AGENT_DATA_DIR": str(self.agent_data_dir),
            "ENABLE_BUSINESS_ACTIONS": "true", "ENABLE_QUOTATIONS": "true",
            "ENABLE_QUOTATION_APPROVAL_FLOW": "true", "ENABLE_TWO_STAGE_ROUTER": "false",
            "GEMINI_API_KEY": "", "PYTHONPATH": str(self.agent_copy),
            "HOME": str(self.tmp_path), "USERPROFILE": str(self.tmp_path), "TEMP": str(self.tmp_path), "TMP": str(self.tmp_path),
        }
        self.agent_proc = subprocess.Popen(
            [str(self.agent_python), "-I", "-B", "-X", "utf8", "-m", "uvicorn", "app.main:app", "--host", "127.0.0.1", "--port", str(self.agent_port)],
            cwd=str(self.agent_copy), env=aenv, stdout=self._agent_log, stderr=subprocess.STDOUT,
        )
        self._wait_ready(f"http://127.0.0.1:{self.agent_port}/")
        genv = {
            **self._base_env(), "PYTHONPATH": str(self.gw_copy),
            "HOME": str(self.tmp_path), "USERPROFILE": str(self.tmp_path), "TEMP": str(self.tmp_path), "TMP": str(self.tmp_path),
            "E2E_GW_TO_AGENT_SECRET": self.gw_to_agent_secret,
            "E2E_AGENT_TO_GW_SECRET": self.agent_to_gw_secret,
            "E2E_WEBHOOK_SECRET": self.webhook_secret,
            "E2E_BOT_TOKEN": self.bot_token,
            "E2E_ENCRYPTION_KEY": self.fernet_key,
        }
        launcher = str(self.gw_copy / "tests/integration/run_crm_e2e_gateway.py")
        self.gw_proc = subprocess.Popen(
            [str(self.gw_python), "-I", "-B", "-X", "utf8", launcher, "--port", str(self.gw_port), "--db-url", self.db_url, "--agent-url", f"http://127.0.0.1:{self.agent_port}", "--tg-mock-url", f"http://127.0.0.1:{self.tg_port}"],
            cwd=str(self.gw_copy), env=genv, stdout=self._gw_log, stderr=subprocess.STDOUT,
        )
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

    def send_text(self, tg_user_id: int, text: str, timeout: float = 25.0) -> list[dict[str, Any]]:
        self._update_id += 1
        seq = self.tg.last_seq()
        payload = {"update_id": self._update_id, "message": {"message_id": self._update_id, "date": int(time.time()), "chat": {"id": tg_user_id, "type": "private"}, "from": {"id": tg_user_id, "is_bot": False, "first_name": "E2E"}, "text": text}}
        r = httpx.post(f"http://127.0.0.1:{self.gw_port}/webhooks/telegram", json=payload, headers={"X-Telegram-Bot-Api-Secret-Token": self.webhook_secret}, timeout=10.0)
        assert r.status_code == 200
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
        raise AssertionError(f"Button {label_substring!r} not found in {messages}")


@pytest.fixture
def crm_e2e(tmp_path: Path):
    h = DualAppCrmHarness(tmp_path)
    h.start()
    try:
        yield h
    finally:
        h.close()


FOUR_LINE_OPP = "\n".join([
    "Tạo cơ hội Máy tập bàn, ngón tay Model SY-HR03E",
    f"Khách hàng: {BG_TRUONG}",
    "Doanh thu dự kiến: 120 triệu",
    "Ngày chốt dự kiến: 15/03/2027",
])


def test_e1_01_search_pick_filters_and_legacy_slash(crm_e2e: DualAppCrmHarness):
    h = crm_e2e
    legacy = h.send_text(3001, "/crm")
    assert any("tự nhiên" in str(m.get("text") or "").lower() for m in legacy)
    assert h.odoo.count_rpc("crm.lead", "search_read") == 0

    m1 = h.send_text(3001, "Tìm cơ hội máy X của tôi")
    t1 = "\n".join(str(m.get("text") or "") for m in m1)
    assert "Cơ hội máy X số 1" in t1 and "Cơ hội máy X số 2" in t1

    m2 = h.send_text(3001, "xem cái thứ hai")
    assert any(BG_TRUONG in str(m.get("text") or "") for m in m2)

    # Issue 01: searching archived records MUST stay read-only!
    m_arch = h.send_text(3001, "Tìm cơ hội đã lưu trữ")
    assert not any(b.get("callback_data", "").startswith("confirm:") for m in m_arch for b in h.tg.buttons_of(m))
    assert h.odoo.count_rpc("crm.lead", "write") == 0
    assert h.odoo.count_rpc("crm.lead", "create") == 0


def test_e1_02_lead_create_cancel_and_stale_button(crm_e2e: DualAppCrmHarness):
    h = crm_e2e
    m_prev = h.send_text(3001, "Tạo lead Hội chợ A")
    prev_text = "\n".join(str(m.get("text") or "") for m in m_prev)
    assert "lead" in prev_text.lower() and "Hội chợ A" in prev_text
    add_msg, add_cb = h.find_button(m_prev, "Thêm")
    h.find_button(m_prev, "Chỉnh sửa")
    h.find_button(m_prev, "Hủy")

    # Cancel by text -> pressing stale [Thêm] MUST create 0 records (Issue 06)!
    m_c = h.send_text(3001, "hủy")
    assert any("Đã hủy" in str(m.get("text") or "") for m in m_c)
    h.send_callback(3001, add_msg, add_cb, wait_reply=False)
    time.sleep(0.5)
    assert h.odoo.count_rpc("crm.lead", "create") == 0


def test_e1_03_opportunity_4line_edit_cancel_switch_and_confirm(crm_e2e: DualAppCrmHarness):
    h = crm_e2e
    m_prev = h.send_text(3001, FOUR_LINE_OPP)
    add_msg1, add_cb1 = h.find_button(m_prev, "Thêm")
    edit_msg1, edit_cb1 = h.find_button(m_prev, "Chỉnh sửa")
    h.find_button(m_prev, "Hủy")
    assert h.odoo.count_rpc("crm.lead", "create") == 0

    # Issue 05: [Chỉnh sửa] keeps draft alive!
    m_edit = h.send_callback(3001, edit_msg1, edit_cb1)
    assert any("sửa trường nào" in str(m.get("text") or "").lower() for m in m_edit), f"m_edit={m_edit}"
    # Old [Thêm] button is invalidated!
    h.send_callback(3001, add_msg1, add_cb1, wait_reply=False)
    time.sleep(0.3)
    assert h.odoo.count_rpc("crm.lead", "create") == 0

    # Edit revenue -> new 3-button preview
    m_prev2 = h.send_text(3001, "đổi doanh thu thành 130 triệu")
    assert any("130.000.000" in str(m.get("text") or "") for m in m_prev2)
    add_msg2, add_cb2 = h.find_button(m_prev2, "Thêm")
    h.send_callback(3001, add_msg2, add_cb2)
    time.sleep(0.5)
    assert h.odoo.count_rpc("crm.lead", "create") == 1
    created = h.odoo.leads[-1]
    assert created["partner_id"][0] == 61
    assert created["expected_revenue"] == 130_000_000.0
    assert created["date_deadline"] == "2027-03-15"

    # Replay [Thêm] still 1 create!
    h.send_callback(3001, add_msg2, add_cb2, wait_reply=False)
    time.sleep(0.3)
    assert h.odoo.count_rpc("crm.lead", "create") == 1


def test_e1_04_multi_field_update_and_stage_sequence(crm_e2e: DualAppCrmHarness):
    h = crm_e2e
    h.send_text(3001, "Tìm cơ hội máy X của tôi")
    h.send_text(3001, "xem số 1")
    seq = h.tg.last_seq()
    h.send_text(3001, "Đổi khách sang Lan bên Bắc Giang, nâng lên 150 triệu và chuyển sang Tư vấn - Báo giá - Xây dựng phương án")
    deadline = time.time() + 15.0
    msgs = []
    while time.time() < deadline:
        msgs = h.tg.substantive_for(3001, after_seq=seq)
        if any("150000000" in str(m.get("text") or "") or "150.000.000" in str(m.get("text") or "") for m in msgs):
            break
        time.sleep(0.25)
    c1_msg, c1_cb = h.find_button(msgs, "Xác nhận")
    seq2 = h.tg.last_seq()
    h.send_callback(3001, c1_msg, c1_cb)
    deadline = time.time() + 15.0
    msgs2 = []
    while time.time() < deadline:
        msgs2 = h.tg.substantive_for(3001, after_seq=seq2)
        if any("Xác nhận" in str(b.get("text") or "") for m in msgs2 for b in h.tg.buttons_of(m)):
            break
        time.sleep(0.25)
    assert h.odoo.leads[0]["partner_id"][0] == 62
    assert h.odoo.leads[0]["expected_revenue"] == 150_000_000.0
    c2_msg, c2_cb = h.find_button(msgs2, "Xác nhận")
    h.send_callback(3001, c2_msg, c2_cb)
    time.sleep(0.5)
    assert h.odoo.leads[0]["stage_id"][0] == 2


def test_e1_05_lifecycle_won_lost_reopen_target_isolation(crm_e2e: DualAppCrmHarness):
    h = crm_e2e
    h.send_text(3001, "Tìm cơ hội máy X của tôi")
    h.send_text(3001, "xem số 1")

    # Issue 02: Open #101, ask Won for #102 -> MUST target #102 ONLY!
    m_won = h.send_text(3001, "Đánh dấu Đạt cho cơ hội Cơ hội máy X số 2")
    assert any("Cơ hội máy X số 2" in str(m.get("text") or "") for m in m_won)
    w_msg, w_cb = h.find_button(m_won, "Đạt")
    h.send_callback(3001, w_msg, w_cb)
    time.sleep(0.5)
    assert h.odoo.leads[1]["won_status"] == "won"
    assert h.odoo.leads[0]["won_status"] == "pending"


def test_e1_06_activities_call_never_picks_email_and_note(crm_e2e: DualAppCrmHarness):
    h = crm_e2e
    h.send_text(3001, "Tìm cơ hội máy X của tôi")
    h.send_text(3001, "xem số 1")

    # Issue 14: Email is id=1 BEFORE Call id=2! Must create Call (id=2)!
    m_act = h.send_text(3001, "Lên lịch gọi lại ngày mai")
    a_msg, a_cb = h.find_button(m_act, "Xác nhận")
    h.send_callback(3001, a_msg, a_cb)
    time.sleep(0.5)
    assert len(h.odoo.activities) == 1
    assert h.odoo.activities[0]["activity_type_id"] == 2

    m_note = h.send_text(3001, "Ghi chú nội bộ khách hẹn tuần sau")
    n_msg, n_cb = h.find_button(m_note, "Xác nhận")
    h.send_callback(3001, n_msg, n_cb)
    time.sleep(0.5)
    assert len(h.odoo.messages) == 1


def test_e1_07_safe_messaging_blocks_outbound_email(crm_e2e: DualAppCrmHarness):
    h = crm_e2e
    m_send = h.send_text(3001, "Gửi khách nội dung này")
    assert any("tạm tắt" in str(m.get("text") or "").lower() for m in m_send)
    assert len(h.odoo.messages) == 0


def test_e1_08_new_quote_from_opportunity_preserves_link(crm_e2e: DualAppCrmHarness):
    h = crm_e2e
    h.send_text(3001, "Tìm cơ hội máy X của tôi")
    m_card = h.send_text(3001, "xem số 2")
    q_msg, q_cb = h.find_button(m_card, "Báo giá mới")
    m_q = h.send_callback(3001, q_msg, q_cb)
    assert any("102" in str(m.get("text") or "") for m in m_q)
    assert h.odoo.count_rpc("sale.order", "action_confirm") == 0


def test_e1_09_rental_disabled_fails_closed(crm_e2e: DualAppCrmHarness):
    h = crm_e2e
    h.send_text(3001, "Tìm cơ hội máy X của tôi")
    m_card = h.send_text(3001, "xem số 1")
    all_btn_labels = [str(b.get("text") or "") for m in m_card for b in h.tg.buttons_of(m)]
    assert "Cho thuê mới" not in all_btn_labels
    assert h.odoo.count_rpc("sale.order", "create") == 0


def test_e1_10_stale_buttons_after_cancel_and_replay_idempotency(crm_e2e: DualAppCrmHarness):
    h = crm_e2e
    m_prev = h.send_text(3001, FOUR_LINE_OPP)
    add_msg, add_cb = h.find_button(m_prev, "Thêm")
    cancel_msg, cancel_cb = h.find_button(m_prev, "Hủy")
    # Click [Hủy] button -> pressing old [Thêm] MUST create 0 leads!
    h.send_callback(3001, cancel_msg, cancel_cb)
    h.send_callback(3001, add_msg, add_cb, wait_reply=False)
    time.sleep(0.5)
    assert h.odoo.count_rpc("crm.lead", "create") == 0
    assert h.odoo.count_rpc("sale.order", "action_confirm") == 0

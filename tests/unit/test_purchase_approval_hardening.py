"""Regression tests for Phase C: purchase confirmation, Studio approval, commercial snapshots, and durable ledger."""
from types import SimpleNamespace
import json
import time

import pytest
from fastapi import HTTPException
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.business.models import BusinessPreparation, PurchaseApprovalToken
from app.business.purchase_approval import (
    PurchaseStudioApproval,
    _save_review,
    decide_purchase_approval,
    submit_purchase_approval,
)
from app.config import Settings
from app.models import ActionOperation, Base, User
from app.odoo.client import OdooAccessError, OdooError, OdooNetworkError
from app.reporting.schemas import TelegramScope


class FakePurchaseClient:
    def __init__(self, *, po_record, po_lines, studio_spec=None, studio_error=None, decide_error=None,
                 studio_requests=None, studio_entries=None):
        self.po_record = dict(po_record)
        self.po_lines = [dict(l) for l in po_lines]
        self.studio_spec = studio_spec
        self.studio_error = studio_error
        self.decide_error = decide_error
        self.studio_requests = list(studio_requests or [])
        self.studio_entries = list(studio_entries or [])
        self.calls = []
        self.set_approval_calls = []

    def studio_approval_spec(self, uid, secret, record_id, method, company_id, model="purchase.order"):
        self.calls.append(("studio_approval_spec", model, record_id, method, company_id))
        if self.studio_error is not None:
            raise self.studio_error
        return self.studio_spec

    def execute(self, uid, secret, model, method, args=None, kwargs=None):
        args = args or []
        kwargs = kwargs or {}
        self.calls.append((model, method, args, kwargs))
        if method == "check_access_rights":
            return True
        if model == "purchase.order" and method == "search_read":
            return [dict(self.po_record)]
        if model == "purchase.order" and method == "read":
            return [dict(self.po_record)]
        if model == "purchase.order.line" and method in ("search_read", "read"):
            return [dict(l) for l in self.po_lines]
        if model == "purchase.order" and method == "fields_get":
            return {
                "id": {"type": "integer"}, "name": {"type": "char"}, "state": {"type": "selection"},
                "partner_id": {"type": "many2one"}, "currency_id": {"type": "many2one"},
                "company_id": {"type": "many2one"}, "amount_total": {"type": "monetary"},
                "date_planned": {"type": "datetime"}, "order_line": {"type": "one2many"},
                "write_date": {"type": "datetime"},
            }
        if model == "purchase.order.line" and method == "fields_get":
            return {
                "id": {"type": "integer"}, "sequence": {"type": "integer"}, "product_id": {"type": "many2one"},
                "product_qty": {"type": "float"}, "product_uom": {"type": "many2one"},
                "price_unit": {"type": "float"}, "taxes_id": {"type": "many2many"},
                "discount": {"type": "float"}, "date_planned": {"type": "datetime"},
                "write_date": {"type": "datetime"},
            }
        if model == "studio.approval.request" and method == "search_read":
            return list(self.studio_requests)
        if model == "studio.approval.request" and method == "create":
            req_data = args[0]
            new_req = {"id": len(self.studio_requests) + 1, "rule_id": [req_data["rule_id"], "Rule"], "res_id": req_data["res_id"]}
            self.studio_requests.append(new_req)
            return new_req["id"]
        if model == "studio.approval.rule" and method == "check_approval":
            self.studio_requests.append({"id": 99, "rule_id": [1, "Rule 1"], "res_id": self.po_record["id"]})
            return {"approved": False}
        if model == "studio.approval.rule" and method == "set_approval":
            if self.decide_error is not None:
                raise self.decide_error
            rule_ids = args[0]
            approved = kwargs.get("approved")
            for rid in rule_ids:
                self.set_approval_calls.append((rid, approved))
                self.studio_entries.append({
                    "id": len(self.studio_entries) + 100,
                    "rule_id": [rid, f"Rule {rid}"],
                    "approved": approved,
                    "user_id": [uid, "Approver"],
                })
                # Keep studio_spec entries in sync
                if isinstance(self.studio_spec, dict) and "purchase.order" in self.studio_spec:
                    for key, val in self.studio_spec["purchase.order"]:
                        if key == [self.po_record["id"], "button_confirm", False]:
                            val["entries"] = list(self.studio_entries)
            return True
        if model == "mail.activity" and method == "search_read":
            return []
        if model == "ir.model" and method == "search_read":
            return []
        if model == "res.users" and method == "search_read":
            return [{"id": uid, "name": "Approver"}]
        if model == "purchase.order" and method == "button_confirm":
            self.po_record["state"] = "purchase"
            return True
        return []


class FakePurchaseContext:
    def __init__(self, client, *, user_id=1, odoo_uid=10, company_ids=None):
        self.user = SimpleNamespace(
            id=user_id, odoo_uid=odoo_uid, name="Test User", login="test@example.com",
            tenant="https://odoo.example.com", database="odoo_db",
        )
        self.service = SimpleNamespace(client=client)
        self.secret = "sec"
        self.company_ids = company_ids or [1]
        self.default_company_id = self.company_ids[0]
        self.active_company_ids = [self.default_company_id]
        self._meta = {}

    def selected_companies(self, requested):
        chosen = requested or [self.default_company_id]
        if not set(chosen).issubset(self.company_ids):
            raise HTTPException(403, "Công ty không thuộc phạm vi tài khoản Odoo.")
        self.active_company_ids = chosen
        return chosen

    def call(self, model, method, args=None, kwargs=None):
        return self.service.client.execute(self.user.odoo_uid, self.secret, model, method, args or [], kwargs or {})

    def read_fields(self, model):
        if model not in self._meta:
            self._meta[model] = self.call(model, "fields_get", [], {})
        return self._meta[model]


@pytest.fixture
def purchase_env(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'purchase_c.db'}")
    Base.metadata.create_all(engine)
    sf = sessionmaker(bind=engine)
    with sf.begin() as db:
        db.add(User(id=1, tenant="https://odoo.example.com", database="odoo_db", odoo_uid=10, login="u1", name="User 1"))
    settings = Settings(
        _env_file=None,
        APP_ENV="test",
        ENABLE_BUSINESS_ACTIONS=True,
        ENABLE_BUSINESS_PURCHASES=True,
        TELEGRAM_BOT_TOKEN="",
    )
    request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(settings=settings, session_factory=sf)))
    yield request, sf, settings
    engine.dispose()


def _base_po():
    po = {
        "id": 50, "name": "PO00050", "state": "draft",
        "partner_id": [7, "Supplier A"], "currency_id": [1, "VND"], "company_id": [1, "Company 1"],
        "amount_total": 1000.0, "date_planned": "2026-12-10 00:00:00",
        "order_line": [501], "write_date": "2026-12-01 01:00:00",
    }
    lines = [{
        "id": 501, "sequence": 10, "product_id": [99, "Laptop"], "product_qty": 2.0,
        "product_uom": [1, "Units"], "price_unit": 500.0, "taxes_id": [3],
        "discount": 0.0, "date_planned": "2026-12-10 00:00:00", "write_date": "2026-12-01 01:00:00",
    }]
    return po, lines


def _studio_spec(order_id, rules, entries=None):
    return {
        "purchase.order": [
            ([order_id, "button_confirm", False], {
                "rules": [r["id"] for r in rules],
                "entries": list(entries or []),
            })
        ],
        "all_rules": {str(r["id"]): r for r in rules},
    }


def _scope():
    return TelegramScope(telegram_user_id=100, chat_id=100, telegram_binding_id="bind-1")


def _seed_token(sf, ctx, *, token, role="approver", save_review=True, legacy_no_fingerprint=False):
    with sf.begin() as db:
        db.add(PurchaseApprovalToken(
            token=token, role=role, user_id=1, tenant=ctx.user.tenant, database=ctx.user.database,
            chat_id=100, telegram_binding_id="bind-1", order_id=50, order_name="PO00050",
            company_id=1, active=1, created_at=time.time(),
        ))
        if save_review:
            _save_review(db, ctx, token=token, user_id=1, scope=_scope(), order_id=50, company_id=1)
        elif legacy_no_fingerprint:
            now = time.time()
            db.add(BusinessPreparation(
                id="pr_" + token, user_id=1, tenant=ctx.user.tenant, database=ctx.user.database,
                binding_id="bind-1", chat_id="100", action="purchase.review",
                data_json=json.dumps([{"model": "purchase.order", "id": 50, "write_date": "2026-12-01 01:00:00"}]),
                created_at=now, expires_at=now + 3600,
            ))


def test_studio_inspect_blocks_on_network_permission_or_invalid_response():
    po, lines = _base_po()
    for err in (OdooNetworkError("timeout"), OdooAccessError("denied"), OdooError("unexpected")):
        client = FakePurchaseClient(po_record=po, po_lines=lines, studio_error=err)
        ctx = FakePurchaseContext(client)
        adapter = PurchaseStudioApproval(ctx, 1)
        with pytest.raises(OdooError):
            adapter.inspect(50)

    # Malformed non-dict response must also raise (never silently return no_rules)
    bad_client = FakePurchaseClient(po_record=po, po_lines=lines, studio_spec="invalid")
    with pytest.raises(OdooError):
        PurchaseStudioApproval(FakePurchaseContext(bad_client), 1).inspect(50)

    # Valid empty spec returns no_rules
    empty_client = FakePurchaseClient(po_record=po, po_lines=lines, studio_spec={"purchase.order": [], "all_rules": {}})
    state = PurchaseStudioApproval(FakePurchaseContext(empty_client), 1).inspect(50)
    assert state["status"] == "no_rules"


def test_commercial_snapshot_detects_commercial_changes_and_ignores_chatter(purchase_env):
    request, sf, _ = purchase_env
    po, lines = _base_po()
    rules = [{"id": 1, "method": "button_confirm", "action_id": False, "can_validate": True, "sequence": 10}]
    client = FakePurchaseClient(
        po_record=po, po_lines=lines,
        studio_spec=_studio_spec(50, rules),
        studio_requests=[{"id": 1, "rule_id": [1, "L1"], "res_id": 50}],
    )
    ctx = FakePurchaseContext(client)

    # 1. Changing write_date (e.g. chatter post / approval activity) must NOT invalidate token
    tok_chatter = "a" * 24
    _seed_token(sf, ctx, token=tok_chatter, role="approver")
    client.po_record["write_date"] = "2026-12-01 09:59:59"
    res = decide_purchase_approval(request, ctx, user_id=1, scope=_scope(), token=tok_chatter, decision="approve")
    assert res["status"] == "completed"

    # 2. Changing price / qty / tax / discount / planned date / supplier / currency MUST invalidate token
    mutations = [
        lambda: client.po_lines[0].__setitem__("price_unit", 600.0),
        lambda: client.po_lines[0].__setitem__("product_qty", 5.0),
        lambda: client.po_lines[0].__setitem__("taxes_id", [3, 4]),
        lambda: client.po_lines[0].__setitem__("discount", 10.0),
        lambda: client.po_record.__setitem__("date_planned", "2026-12-20 00:00:00"),
        lambda: client.po_record.__setitem__("partner_id", [8, "Supplier B"]),
        lambda: client.po_record.__setitem__("currency_id", [2, "USD"]),
    ]
    for idx, mutate in enumerate(mutations):
        po2, lines2 = _base_po()
        c2 = FakePurchaseClient(
            po_record=po2, po_lines=lines2,
            studio_spec=_studio_spec(50, rules),
            studio_requests=[{"id": 1, "rule_id": [1, "L1"], "res_id": 50}],
        )
        ctx2 = FakePurchaseContext(c2)
        tok = f"{idx:024x}"
        _seed_token(sf, ctx2, token=tok, role="approver")
        # Apply mutation against c2
        client = c2
        mutate()
        out = decide_purchase_approval(request, ctx2, user_id=1, scope=_scope(), token=tok, decision="approve")
        assert out["status"] == "stale", f"Mutation #{idx} was not rejected as stale: {out}"
        assert not c2.set_approval_calls

    # 3. Legacy token missing commercial_fingerprint must require fresh preview
    tok_legacy = "e" * 24
    po3, lines3 = _base_po()
    c3 = FakePurchaseClient(
        po_record=po3, po_lines=lines3,
        studio_spec=_studio_spec(50, rules),
        studio_requests=[{"id": 1, "rule_id": [1, "L1"], "res_id": 50}],
    )
    ctx3 = FakePurchaseContext(c3)
    _seed_token(sf, ctx3, token=tok_legacy, role="approver", save_review=False, legacy_no_fingerprint=True)
    out_legacy = decide_purchase_approval(request, ctx3, user_id=1, scope=_scope(), token=tok_legacy, decision="approve")
    assert out_legacy["status"] == "stale"
    assert not c3.set_approval_calls


def test_studio_branches_enforce_feature_flag_and_company(purchase_env):
    request, sf, settings = purchase_env
    po, lines = _base_po()
    rules = [{"id": 1, "method": "button_confirm", "action_id": False, "can_validate": True, "sequence": 10}]
    client = FakePurchaseClient(
        po_record=po, po_lines=lines,
        studio_spec=_studio_spec(50, rules),
        studio_requests=[{"id": 1, "rule_id": [1, "L1"], "res_id": 50}],
    )
    ctx = FakePurchaseContext(client)

    tok_req = "1" * 24
    tok_app = "2" * 24
    _seed_token(sf, ctx, token=tok_req, role="requester")
    _seed_token(sf, ctx, token=tok_app, role="approver")

    # Feature flag disabled -> Studio submit & approve must be blocked
    settings.ENABLE_BUSINESS_PURCHASES = False
    with pytest.raises(HTTPException) as exc1:
        submit_purchase_approval(request, ctx, user_id=1, scope=_scope(), token=tok_req)
    assert exc1.value.status_code == 409
    with pytest.raises(HTTPException) as exc2:
        decide_purchase_approval(request, ctx, user_id=1, scope=_scope(), token=tok_app, decision="approve")
    assert exc2.value.status_code == 409

    # Company changed / no longer allowed -> blocked
    settings.ENABLE_BUSINESS_PURCHASES = True
    ctx_other_company = FakePurchaseContext(client, company_ids=[2])
    with pytest.raises(HTTPException) as exc3:
        decide_purchase_approval(request, ctx_other_company, user_id=1, scope=_scope(), token=tok_app, decision="approve")
    assert exc3.value.status_code == 403


def test_multi_level_studio_approval_enforces_order_and_separates_confirm(purchase_env):
    request, sf, _ = purchase_env
    po, lines = _base_po()
    rules = [
        {"id": 10, "method": "button_confirm", "action_id": False, "can_validate": False, "sequence": 10},
        {"id": 20, "method": "button_confirm", "action_id": False, "can_validate": True, "sequence": 20},
    ]
    client = FakePurchaseClient(
        po_record=po, po_lines=lines,
        studio_spec=_studio_spec(50, rules),
        studio_requests=[{"id": 1, "rule_id": [10, "L1"], "res_id": 50}],
    )
    ctx = FakePurchaseContext(client)
    tok = "3" * 24
    _seed_token(sf, ctx, token=tok, role="approver")

    # Level 2 approver CANNOT skip Level 1
    out = decide_purchase_approval(request, ctx, user_id=1, scope=_scope(), token=tok, decision="approve")
    assert out["status"] == "error"
    assert not client.set_approval_calls

    # User with permission on BOTH Level 1 & Level 2 executes ONLY Level 1 (active step), NOT both!
    rules[0]["can_validate"] = True
    tok2 = "4" * 24
    _seed_token(sf, ctx, token=tok2, role="approver")
    out2 = decide_purchase_approval(request, ctx, user_id=1, scope=_scope(), token=tok2, decision="approve")
    assert out2["status"] == "completed"
    assert client.set_approval_calls == [(10, True)]
    assert not any(call[1] == "button_confirm" for call in client.calls)


def test_token_decision_idempotency_conflict_and_timeout_unknown_result(purchase_env):
    request, sf, _ = purchase_env
    po, lines = _base_po()
    rules = [{"id": 10, "method": "button_confirm", "action_id": False, "can_validate": True, "sequence": 10}]
    client = FakePurchaseClient(
        po_record=po, po_lines=lines,
        studio_spec=_studio_spec(50, rules),
        studio_requests=[{"id": 1, "rule_id": [10, "L1"], "res_id": 50}],
    )
    ctx = FakePurchaseContext(client)
    tok = "5" * 24
    _seed_token(sf, ctx, token=tok, role="approver")

    # 1. First approve succeeds with stable operation_id
    r1 = decide_purchase_approval(request, ctx, user_id=1, scope=_scope(), token=tok, decision="approve")
    assert r1["status"] == "completed"
    assert r1.get("operation_id") == f"purchase_token:{tok}"
    assert len(client.set_approval_calls) == 1

    # 2. Duplicate approve on same token returns saved state without re-calling Odoo
    r2 = decide_purchase_approval(request, ctx, user_id=1, scope=_scope(), token=tok, decision="approve")
    assert r2["status"] == "completed"
    assert r2.get("operation_id") == f"purchase_token:{tok}"
    assert len(client.set_approval_calls) == 1

    # 3. Conflicting decision (reject) on same token is rejected
    r3 = decide_purchase_approval(request, ctx, user_id=1, scope=_scope(), token=tok, decision="reject")
    assert r3["status"] == "conflict"
    assert r3.get("operation_id") == f"purchase_token:{tok}"
    assert len(client.set_approval_calls) == 1

    # 4. Timeout after dispatch -> unknown_result with operation_id; retry does NOT resend mutation
    po2, lines2 = _base_po()
    c_timeout = FakePurchaseClient(
        po_record=po2, po_lines=lines2,
        studio_spec=_studio_spec(50, rules),
        studio_requests=[{"id": 1, "rule_id": [10, "L1"], "res_id": 50}],
        decide_error=OdooNetworkError("Read timed out after dispatch"),
    )
    ctx_timeout = FakePurchaseContext(c_timeout)
    tok_to = "6" * 24
    _seed_token(sf, ctx_timeout, token=tok_to, role="approver")

    t1 = decide_purchase_approval(request, ctx_timeout, user_id=1, scope=_scope(), token=tok_to, decision="approve")
    assert t1["status"] == "unknown_result"
    assert t1.get("operation_id") == f"purchase_token:{tok_to}"

    # Clear error to prove second click does NOT retry the mutation automatically
    c_timeout.decide_error = None
    t2 = decide_purchase_approval(request, ctx_timeout, user_id=1, scope=_scope(), token=tok_to, decision="approve")
    assert t2["status"] == "unknown_result"
    assert t2.get("operation_id") == f"purchase_token:{tok_to}"
    assert not c_timeout.set_approval_calls


def test_p03_gateway_purchase_rfq_lifecycle_idempotency_stale_and_approval_states(purchase_env):
    """P0.3: Gateway RFQ create/update/confirm readback, duplicate-click/timeout safety, stale mutation, and approval state separation."""
    from unittest.mock import patch
    from app.business.routes import execute_business_action, prepare as prepare_business
    from app.business.schemas import PrepareRequest
    from app.internal.actions import UserActionRequest

    request, sf, _ = purchase_env

    class FakePurchaseLifecycleClient:
        def __init__(self, *, confirm_state="to approve", fail_create_network=False):
            self.url = "https://odoo.example.com"
            self.confirm_state = confirm_state
            self.fail_create_network = fail_create_network
            self.create_count = 0
            self.calls = []
            self.orders = {}
            self.lines = {}
            self.next_order_id = 70
            self.next_line_id = 700
            self.studio_spec = {"purchase.order": [], "all_rules": {}}
            self.studio_requests = []
            self.studio_entries = []

        def studio_approval_spec(self, uid, secret, record_id, method, company_id, model="purchase.order"):
            return self.studio_spec

        def execute(self, uid, secret, model, method, args=None, kwargs=None):
            args = args or []
            kwargs = kwargs or {}
            self.calls.append((model, method, args, kwargs))
            if method in ("check_access_rights", "check_access_rule", "has_access"):
                return True
            if method == "default_get":
                return {}
            if method == "get_view":
                return {"arch": "<form><button name='button_confirm' type='object'/><button name='button_approve' type='object'/></form>"}
            if method == "fields_get":
                if model == "purchase.order":
                    return {
                        "id": {"type": "integer"}, "name": {"type": "char"}, "state": {"type": "selection"},
                        "partner_id": {"type": "many2one", "relation": "res.partner"},
                        "currency_id": {"type": "many2one", "relation": "res.currency"},
                        "company_id": {"type": "many2one", "relation": "res.company"},
                        "date_planned": {"type": "datetime"},
                        "order_line": {"type": "one2many", "relation": "purchase.order.line"},
                        "amount_total": {"type": "monetary"}, "amount_tax": {"type": "monetary"},
                        "write_date": {"type": "datetime"},
                    }
                if model == "purchase.order.line":
                    return {
                        "id": {"type": "integer"}, "order_id": {"type": "many2one"},
                        "product_id": {"type": "many2one"}, "name": {"type": "char"},
                        "product_qty": {"type": "float"}, "product_uom": {"type": "many2one"},
                        "price_unit": {"type": "float"}, "taxes_id": {"type": "many2many"},
                        "date_planned": {"type": "datetime"}, "write_date": {"type": "datetime"},
                    }
                return {
                    "id": {"type": "integer"}, "name": {"type": "char"}, "display_name": {"type": "char"},
                    "active": {"type": "boolean"}, "uom_id": {"type": "many2one"},
                    "purchase_ok": {"type": "boolean"}, "sale_ok": {"type": "boolean"},
                    "type_tax_use": {"type": "selection"}, "rounding": {"type": "float"},
                    "write_date": {"type": "datetime"},
                }
            if model == "res.partner" and method in ("read", "search_read"):
                return [{"id": 10, "name": "Công ty An Phát", "display_name": "Công ty An Phát", "active": True, "company_id": [1, "C1"], "write_date": "2026-12-01 00:00:00"}]
            if model == "product.product" and method in ("read", "search_read"):
                return [{"id": 20, "name": "Bàn làm việc", "display_name": "Bàn làm việc", "uom_id": [5, "Cái"], "purchase_ok": True, "sale_ok": True, "active": True, "write_date": "2026-12-01 00:00:00"}]
            if model == "uom.uom" and method in ("read", "search_read"):
                return [{"id": 5, "name": "Cái", "display_name": "Cái", "rounding": 0.01, "write_date": "2026-12-01 00:00:00"}]
            if model == "res.currency" and method in ("read", "search_read"):
                return [{"id": 23, "name": "VND", "display_name": "VND", "rounding": 1.0, "write_date": "2026-12-01 00:00:00"}]
            if model == "purchase.order" and method == "onchange":
                form = args[1]
                out_lines = []
                for cmd in form.get("order_line", []):
                    v = dict(cmd[2])
                    out_lines.append((0, 0, {
                        "product_id": {"id": v["product_id"], "display_name": "Bàn làm việc"},
                        "name": "Bàn làm việc",
                        "product_qty": v["product_qty"],
                        "product_uom": {"id": 5, "display_name": "Cái"},
                        "price_unit": 500000.0,
                        "taxes_id": [],
                        "date_planned": v.get("date_planned") or "2026-12-30 02:30:00",
                    }))
                return {"value": {"currency_id": {"id": 23, "display_name": "VND"}, "order_line": out_lines}}
            if model == "purchase.order" and method == "create":
                self.create_count += 1
                if self.fail_create_network:
                    raise OdooNetworkError("Connection dropped after create")
                vals = dict(args[0])
                oid = self.next_order_id
                self.next_order_id += 1
                cmds = vals.pop("order_line", [])
                self.orders[oid] = {
                    "id": oid, "name": f"P000{oid}", "state": "draft",
                    "partner_id": [vals["partner_id"], "Công ty An Phát"],
                    "currency_id": [vals.get("currency_id", 23), "VND"],
                    "company_id": [1, "C1"],
                    "date_planned": "2026-12-30 02:30:00",
                    "order_line": [],
                    "amount_total": 0.0, "amount_tax": 0.0,
                    "write_date": "2026-12-01 01:00:00",
                }
                self._apply_cmds(oid, cmds)
                return oid
            if model == "purchase.order" and method == "write":
                oid = args[0][0]
                vals = dict(args[1])
                cmds = vals.pop("order_line", [])
                self.orders[oid].update({k: v for k, v in vals.items() if k != "partner_id"})
                self._apply_cmds(oid, cmds)
                self.orders[oid]["write_date"] = "2026-12-01 02:00:00"
                return True
            if model == "purchase.order" and method == "button_confirm":
                oid = args[0][0]
                self.orders[oid]["state"] = self.confirm_state
                return True
            if model == "purchase.order" and method == "button_approve":
                oid = args[0][0]
                self.orders[oid]["state"] = "purchase"
                return True
            if model == "purchase.order" and method in ("read", "search_read"):
                oid = args[0][0] if method == "read" else next(c[2] for c in args[0] if isinstance(c, tuple) and c[0] == "id")
                return [dict(self.orders[oid])] if oid in self.orders else []
            if model == "purchase.order.line" and method in ("read", "search_read"):
                if method == "read":
                    ids = args[0]
                else:
                    ids = []
                    for c in args[0]:
                        if isinstance(c, tuple) and c[0] == "id" and c[1] == "in":
                            ids = c[2]
                        elif isinstance(c, tuple) and c[0] == "id" and c[1] == "=":
                            ids = [c[2]]
                return [dict(self.lines[i]) for i in ids if i in self.lines]
            return []

        def _apply_cmds(self, oid, cmds):
            order = self.orders[oid]
            for cmd in cmds:
                op = cmd[0]
                if op == 0:
                    lid = self.next_line_id
                    self.next_line_id += 1
                    v = dict(cmd[2])
                    if "taxes_id" in v and isinstance(v["taxes_id"], list) and v["taxes_id"] and v["taxes_id"][0][0] == 6:
                        v["taxes_id"] = list(v["taxes_id"][0][2])
                    v["id"] = lid
                    v["order_id"] = [oid, order["name"]]
                    v["product_id"] = [v["product_id"], "Bàn làm việc"]
                    v["product_uom"] = [v.get("product_uom", 5), "Cái"]
                    v["write_date"] = "2026-12-01 01:00:00"
                    self.lines[lid] = v
                    order["order_line"].append(lid)
                elif op == 1:
                    lid = cmd[1]
                    v = dict(cmd[2])
                    if "taxes_id" in v and isinstance(v["taxes_id"], list) and v["taxes_id"] and v["taxes_id"][0][0] == 6:
                        v["taxes_id"] = list(v["taxes_id"][0][2])
                    if "product_id" in v:
                        v["product_id"] = [v["product_id"], "Bàn làm việc"]
                    if "product_uom" in v:
                        v["product_uom"] = [v["product_uom"], "Cái"]
                    v["write_date"] = "2026-12-01 02:00:00"
                    self.lines[lid].update(v)
                elif op == 2:
                    lid = cmd[1]
                    self.lines.pop(lid, None)
                    if lid in order["order_line"]:
                        order["order_line"].remove(lid)

    client = FakePurchaseLifecycleClient(confirm_state="to approve")
    ctx = FakePurchaseContext(client)

    from contextlib import contextmanager

    @contextmanager
    def fake_auth_ctx(_req, _uid, _scope):
        yield ctx

    with patch("app.business.routes.authenticated_context", side_effect=fake_auth_ctx), \
         patch("app.business.purchase_approval.send_requester_approval_prompt", return_value=None):
        # 1. Prepare + execute RFQ with 2 lines of the SAME product (qty 2 and qty 5)
        prep = prepare_business(
            1,
            PrepareRequest(
                telegram_user_id=100, chat_id=100, telegram_binding_id="bind-1",
                action="business.purchases.create",
                payload={
                    "company_id": 1,
                    "values": {"partner_id": 10},
                    "lines": [
                        {"product_id": 20, "quantity": 2.0, "date_planned": "2026-12-30 02:30:00+00:00"},
                        {"product_id": 20, "quantity": 5.0, "date_planned": "2026-12-30 02:30:00+00:00"},
                    ],
                },
            ),
            request,
        )
        assert prep["status"] == "ready"
        prepared_id = prep["prepared_id"]

        act_req = UserActionRequest(
            telegram_user_id=100, chat_id=100, telegram_binding_id="bind-1",
            operation_id="op_po_create_1", action="business.purchases.create",
            arguments={"prepared_id": prepared_id},
        )
        res1 = execute_business_action(1, act_req, request)
        assert res1["status"] == "completed"
        rec = res1["result"]["record"]
        assert rec["currency_id"] == [23, "VND"]
        assert len(rec["lines"]) == 2
        assert [ln["product_qty"] for ln in rec["lines"]] == [2.0, 5.0]
        assert all(ln["product_uom"] == [5, "Cái"] for ln in rec["lines"])
        assert all(ln["date_planned"] == "2026-12-30 02:30:00" for ln in rec["lines"])
        assert client.create_count == 1

        # 2. Duplicate click (same operation_id AND new operation_id reusing prepared_id) NEVER creates 2nd RFQ
        res1_replay = execute_business_action(1, act_req, request)
        assert res1_replay["status"] == "completed"
        assert client.create_count == 1
        with pytest.raises(HTTPException) as reuse_exc:
            execute_business_action(
                1,
                UserActionRequest(
                    telegram_user_id=100, chat_id=100, telegram_binding_id="bind-1",
                    operation_id="op_po_create_dup", action="business.purchases.create",
                    arguments={"prepared_id": prepared_id},
                ),
                request,
            )
        assert reuse_exc.value.status_code == 409
        assert client.create_count == 1

        # 3. Network timeout during create -> UNKNOWN_RESULT and replay does NOT create 2nd RFQ
        prep_to = prepare_business(
            1,
            PrepareRequest(
                telegram_user_id=100, chat_id=100, telegram_binding_id="bind-1",
                action="business.purchases.create",
                payload={
                    "company_id": 1,
                    "values": {"partner_id": 10},
                    "lines": [{"product_id": 20, "quantity": 3.0, "date_planned": "2026-12-30 02:30:00+00:00"}],
                },
            ),
            request,
        )
        client.fail_create_network = True
        to_req = UserActionRequest(
            telegram_user_id=100, chat_id=100, telegram_binding_id="bind-1",
            operation_id="op_po_create_timeout", action="business.purchases.create",
            arguments={"prepared_id": prep_to["prepared_id"]},
        )
        res_to1 = execute_business_action(1, to_req, request)
        assert res_to1["status"] == "UNKNOWN_RESULT"
        assert client.create_count == 2
        client.fail_create_network = False
        res_to2 = execute_business_action(1, to_req, request)
        assert res_to2["status"] == "UNKNOWN_RESULT"
        assert client.create_count == 2

        # 4. Edit ONE of the two same-product lines by line_id; mutating price/qty on Odoo after preview invalidates it
        order_id = rec["id"]
        line1_id, line2_id = rec["lines"][0]["id"], rec["lines"][1]["id"]
        upd_prep = prepare_business(
            1,
            PrepareRequest(
                telegram_user_id=100, chat_id=100, telegram_binding_id="bind-1",
                action="business.purchases.update",
                payload={
                    "company_id": 1,
                    "target_id": order_id,
                    "lines": [{
                        "id": line2_id, "product_id": 20, "quantity": 4.0,
                        "price_unit": 500000.0, "price_confirmed": True,
                        "tax_ids": [], "date_planned": "2026-12-30 02:30:00+00:00",
                    }],
                },
            ),
            request,
        )
        assert upd_prep["status"] == "ready"
        # Mutate price on Odoo before execute -> stale conflict, no write!
        client.lines[line2_id]["price_unit"] = 777000.0
        res_stale = execute_business_action(
            1,
            UserActionRequest(
                telegram_user_id=100, chat_id=100, telegram_binding_id="bind-1",
                operation_id="op_po_upd_stale", action="business.purchases.update",
                arguments={"prepared_id": upd_prep["prepared_id"]},
            ),
            request,
        )
        assert res_stale["status"] == "VERSION_CONFLICT"
        assert client.lines[line2_id]["product_qty"] == 5.0

        # Re-prepare after mutation and execute cleanly -> only line2 changes to qty=4, line1 stays qty=2
        upd_prep2 = prepare_business(
            1,
            PrepareRequest(
                telegram_user_id=100, chat_id=100, telegram_binding_id="bind-1",
                action="business.purchases.update",
                payload={
                    "company_id": 1,
                    "target_id": order_id,
                    "lines": [{
                        "id": line2_id, "product_id": 20, "quantity": 4.0,
                        "price_unit": 777000.0, "price_confirmed": True,
                        "tax_ids": [], "date_planned": "2026-12-30 02:30:00+00:00",
                    }],
                },
            ),
            request,
        )
        res_upd = execute_business_action(
            1,
            UserActionRequest(
                telegram_user_id=100, chat_id=100, telegram_binding_id="bind-1",
                operation_id="op_po_upd_ok", action="business.purchases.update",
                arguments={"prepared_id": upd_prep2["prepared_id"]},
            ),
            request,
        )
        assert res_upd["status"] == "completed"
        by_id = {ln["id"]: ln for ln in res_upd["result"]["record"]["lines"]}
        assert by_id[line1_id]["product_qty"] == 2.0
        assert by_id[line2_id]["product_qty"] == 4.0

        # 5. Unapproved Studio rule blocks confirm (no self-approval or bypass)
        client.studio_spec = _studio_spec(
            order_id,
            [{"id": 10, "method": "button_confirm", "action_id": False, "can_validate": False, "sequence": 10}],
        )
        blocked_conf = prepare_business(
            1,
            PrepareRequest(
                telegram_user_id=100, chat_id=100, telegram_binding_id="bind-1",
                action="business.purchases.confirm",
                payload={"company_id": 1, "target_id": order_id},
            ),
            request,
        )
        assert blocked_conf["status"] == "PERMISSION_DENIED"
        assert client.orders[order_id]["state"] == "draft"

        # Once Studio approves (status='approved'), PO is still draft until confirm; confirm -> 'to approve' -> awaiting_approval
        client.studio_spec = _studio_spec(
            order_id,
            [{"id": 10, "method": "button_confirm", "action_id": False, "can_validate": True, "sequence": 10}],
            entries=[{"id": 101, "rule_id": [10, "L1"], "approved": True, "user_id": [20, "Manager"]}],
        )
        assert PurchaseStudioApproval(ctx, 1).inspect(order_id)["status"] == "approved"
        assert client.orders[order_id]["state"] == "draft"

        conf_prep = prepare_business(
            1,
            PrepareRequest(
                telegram_user_id=100, chat_id=100, telegram_binding_id="bind-1",
                action="business.purchases.confirm",
                payload={"company_id": 1, "target_id": order_id},
            ),
            request,
        )
        assert conf_prep["status"] == "ready"
        res_conf = execute_business_action(
            1,
            UserActionRequest(
                telegram_user_id=100, chat_id=100, telegram_binding_id="bind-1",
                operation_id="op_po_confirm_1", action="business.purchases.confirm",
                arguments={"prepared_id": conf_prep["prepared_id"]},
            ),
            request,
        )
        assert res_conf["result"]["status"] == "awaiting_approval"
        assert res_conf["result"]["record"]["state"] == "to approve"

        # Verify ZERO stock receipt, ZERO invoice, ZERO auto button_approve
        called_pairs = {(m, fn) for m, fn, _, _ in client.calls}
        assert ("stock.picking", "button_validate") not in called_pairs
        assert ("account.move", "create") not in called_pairs
        assert ("purchase.order", "action_create_invoice") not in called_pairs
        assert ("purchase.order", "button_approve") not in called_pairs


def test_p03_multilevel_handoff_dispatches_next_level_and_reject_button(purchase_env, monkeypatch):
    """P0.3: approver keyboard must include prej: reject button, and L1 approval must dispatch L2 buttons to L2 only."""
    from app.business.purchase_approval import approver_po_keyboard
    from app.models import TelegramConnection

    request, sf, settings = purchase_env
    settings.TELEGRAM_BOT_TOKEN = "fake-bot-token"

    # 1. Keyboard must emit BOTH pgrant and prej
    kb = approver_po_keyboard("a" * 24)
    all_callbacks = [btn["callback_data"] for row in kb for btn in row]
    assert f"pgrant:{'a' * 24}" in all_callbacks
    assert f"prej:{'a' * 24}" in all_callbacks

    # Seed Buyer (uid=10, chat=100), L1 Approver (uid=11, chat=101), L2 Approver (uid=12, chat=102)
    with sf.begin() as db:
        db.add(TelegramConnection(user_id=1, telegram_user_id=100, private_chat_id=100, binding_id="bind-buyer", status="connected"))
        db.add(User(id=2, tenant="https://odoo.example.com", database="odoo_db", odoo_uid=11, login="l1", name="Approver L1"))
        db.add(User(id=3, tenant="https://odoo.example.com", database="odoo_db", odoo_uid=12, login="l2", name="Approver L2"))
        db.flush()
        db.add(TelegramConnection(user_id=2, telegram_user_id=101, private_chat_id=101, binding_id="bind-l1", status="connected"))
        db.add(TelegramConnection(user_id=3, telegram_user_id=102, private_chat_id=102, binding_id="bind-l2", status="connected"))

    po, lines = _base_po()

    class MultiUserStudioClient(FakePurchaseClient):
        def studio_approval_spec(self, uid, secret, record_id, method, company_id, model="purchase.order"):
            self.calls.append(("studio_approval_spec", model, record_id, method, company_id))
            r1 = {"id": 10, "method": "button_confirm", "action_id": False, "sequence": 10, "approver_ids": [11], "can_validate": uid == 11}
            r2 = {"id": 20, "method": "button_confirm", "action_id": False, "sequence": 20, "approver_ids": [12], "can_validate": uid == 12}
            return _studio_spec(record_id, [r1, r2], entries=list(self.studio_entries))

    client = MultiUserStudioClient(po_record=po, po_lines=lines)
    sent_tg: list[dict] = []

    class FakeTG:
        def __init__(self, token):
            self.token = token

        def send_message(self, chat_id, text, inline_keyboard=None, **kwargs):
            mid = len(sent_tg) + 1
            sent_tg.append({"chat_id": chat_id, "text": text, "inline_keyboard": inline_keyboard, "message_id": mid})
            return {"message_id": mid}

        def send_document(self, chat_id, filename, data, caption="", inline_keyboard=None, **kwargs):
            mid = len(sent_tg) + 1
            sent_tg.append({"chat_id": chat_id, "caption": caption, "inline_keyboard": inline_keyboard, "message_id": mid})
            return {"message_id": mid}

    monkeypatch.setattr("app.business.purchase_approval.TelegramClient", FakeTG)
    monkeypatch.setattr("app.business.purchase_approval.render_purchase_pdf", lambda ctx, rec: ("PO00050.pdf", b"%PDF-1.4"))

    buyer_ctx = FakePurchaseContext(client, user_id=1, odoo_uid=10)
    buyer_ctx.user.name = "Buyer"
    l1_ctx = FakePurchaseContext(client, user_id=2, odoo_uid=11)
    l1_ctx.user.name = "Approver L1"
    l2_ctx = FakePurchaseContext(client, user_id=3, odoo_uid=12)
    l2_ctx.user.name = "Approver L2"

    buyer_scope = TelegramScope(telegram_user_id=100, chat_id=100, telegram_binding_id="bind-buyer")
    l1_scope = TelegramScope(telegram_user_id=101, chat_id=101, telegram_binding_id="bind-l1")
    l2_scope = TelegramScope(telegram_user_id=102, chat_id=102, telegram_binding_id="bind-l2")

    req_tok = "a" * 24
    with sf.begin() as db:
        db.add(PurchaseApprovalToken(
            token=req_tok, role="requester", user_id=1, tenant=buyer_ctx.user.tenant, database=buyer_ctx.user.database,
            chat_id=100, telegram_binding_id="bind-buyer", order_id=50, order_name="PO00050",
            company_id=1, active=1, created_at=time.time(),
        ))
        _save_review(db, buyer_ctx, token=req_tok, user_id=1, scope=buyer_scope, order_id=50, company_id=1)

    # Submit approval -> ONLY L1 receives pgrant/prej buttons
    sub_res = submit_purchase_approval(request, buyer_ctx, user_id=1, scope=buyer_scope, token=req_tok)
    assert sub_res["status"] == "awaiting_approval"
    l1_msgs = [m for m in sent_tg if m["chat_id"] == 101 and m.get("inline_keyboard")]
    l2_msgs_before = [m for m in sent_tg if m["chat_id"] == 102 and m.get("inline_keyboard")]
    assert len(l1_msgs) == 1
    assert len(l2_msgs_before) == 0

    l1_cbs = [btn["callback_data"] for row in l1_msgs[0]["inline_keyboard"] for btn in row]
    l1_grant = next(cb.split(":", 1)[1] for cb in l1_cbs if cb.startswith("pgrant:"))
    assert any(cb.startswith("prej:") for cb in l1_cbs)

    # L1 approves -> only rule 10 decided, L2 now receives pgrant/prej buttons, buyer notified intermediate
    d1 = decide_purchase_approval(request, l1_ctx, user_id=2, scope=l1_scope, token=l1_grant, decision="approve")
    assert d1["status"] == "completed"
    assert client.set_approval_calls == [(10, True)]
    l2_msgs_after = [m for m in sent_tg if m["chat_id"] == 102 and m.get("inline_keyboard")]
    assert len(l2_msgs_after) == 1, f"L2 never received next-level button! sent_tg={sent_tg}"
    buyer_mid = [m for m in sent_tg if m["chat_id"] == 100]
    assert buyer_mid and "chờ cấp duyệt tiếp theo" in buyer_mid[-1]["text"].lower()

    l2_cbs = [btn["callback_data"] for row in l2_msgs_after[0]["inline_keyboard"] for btn in row]
    l2_grant = next(cb.split(":", 1)[1] for cb in l2_cbs if cb.startswith("pgrant:"))
    assert any(cb.startswith("prej:") for cb in l2_cbs)

    # L2 approves -> rule 20 decided, Studio approved, PO still draft, ORIGINAL buyer notified final
    d2 = decide_purchase_approval(request, l2_ctx, user_id=3, scope=l2_scope, token=l2_grant, decision="approve")
    assert d2["status"] == "completed"
    assert client.set_approval_calls == [(10, True), (20, True)]
    assert client.po_record["state"] == "draft"
    assert not any(c[1] == "button_confirm" for c in client.calls)
    buyer_final = [m for m in sent_tg if m["chat_id"] == 100]
    assert len(buyer_final) == 2
    assert "đủ điều kiện" in buyer_final[-1]["text"].lower() or "đủ các cấp" in buyer_final[-1]["text"].lower()


def test_odoo_client_write_never_auto_retries_on_remote_disconnect():
    """Write RPCs must NEVER be silently retried by xmlrpc.client.Transport after server disconnect."""
    import socket
    import threading
    from http.server import BaseHTTPRequestHandler, HTTPServer

    from app.odoo.client import OdooClient

    hits = []

    class DropHandler(BaseHTTPRequestHandler):
        def do_POST(self):
            length = int(self.headers.get("Content-Length", "0"))
            _ = self.rfile.read(length)
            hits.append(self.path)
            # Simulate server accepting and persisting the write, then dropping TCP before replying.
            self.connection.shutdown(socket.SHUT_RDWR)
            self.close_connection = True

        def log_message(self, format, *args):
            pass

    srv = HTTPServer(("127.0.0.1", 0), DropHandler)
    port = srv.server_address[1]
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    client = OdooClient(f"http://127.0.0.1:{port}", "db", timeout=5)
    try:
        with pytest.raises(OdooNetworkError):
            client.execute(10, "sec", "purchase.order", "create", [{"partner_id": 10}])
        assert len(hits) == 1, f"Write RPC was retried! hits={hits}"
    finally:
        client.close()
        srv.shutdown()
        srv.server_close()

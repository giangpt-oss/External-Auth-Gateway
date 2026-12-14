"""Unit tests for Gateway quotation optional fields, versioned PDF edits, and Studio approval callbacks."""
from __future__ import annotations

from copy import deepcopy
from contextlib import nullcontext
import html
import json
import time
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.business import models as _business_models  # noqa: F401
from app.models import Base, OdooCredential, TelegramConnection, TelegramUpdate, User
from app.quotations import pdf_review
from app.quotations import routes as quotation_routes
from app.quotations.approval import APPROVAL_METHOD
from app.quotations.service import QuotationService, QuotationValidationError
from app.quotations.tracking import QuotationRecordLink
from app.reporting.context import VerifiedContext
from app.reporting.schemas import TelegramScope
from app.telegram.service import TelegramService


class FakeOdooClient:
    def __init__(self):
        self.writes = []
        self.version_counter = 0
        self.notes = []
        self.activities = []
        self.order = {
            "id": 97,
            "name": "S00097",
            "state": "draft",
            "write_date": "2026-11-24 10:00:00",
            "company_id": [2, "Công ty Demo"],
            "currency_id": [1, "VND"],
            "amount_total": 500000.0,
            "order_line": [31],
            "partner_id": [11, "Khách hàng A"],
            "pricelist_id": [3, "Thương mại"],
            "payment_term_id": [5, "30 ngày"],
        }
        self.lines = {
            31: {
                "id": 31,
                "product_id": [22, "Bao tay"],
                "name": "Bao tay y tế",
                "product_uom_qty": 2.0,
                "price_unit": 250000.0,
                "write_date": "2026-11-24 10:00:00",
                "write_uid": [10, "Sale"],
                "company_id": [2, "Công ty Demo"],
            }
        }
        self.rule = {
            "id": 14,
            "method": APPROVAL_METHOD,
            "action_id": False,
            "can_validate": False,
            "approver_ids": [24],
            "approval_group_id": False,
        }
        self.entries = []
        self.requests = []

    def studio_approval_spec(self, uid, secret, record_id, method, company):
        rule_copy = deepcopy(self.rule)
        rule_copy["can_validate"] = uid == 24
        return {
            "all_rules": {"14": rule_copy},
            "sale.order": [[[record_id, method, False], {"rules": [14], "entries": deepcopy(self.entries)}]],
        }

    def execute(self, uid, secret, model, method, args, kwargs):
        if model == "res.users" and method == "read":
            return [{"company_id": [2, "Công ty Demo"], "company_ids": [2]}]
        if model == "mail.activity" and method == "search_read":
            return deepcopy(self.activities)
        if model == "mail.activity" and method == "create":
            values = args[0]
            self.activities.append({"id": len(self.activities) + 1,
                                    "user_id": [values["user_id"], "Approver"],
                                    "summary": values["summary"]})
            return len(self.activities)
        if model == "ir.model" and method == "search_read":
            return [{"id": 1}]
        if model == "ir.model.data" and method == "search_read":
            return [{"res_id": 1}]
        if method == "check_access_rights":
            return True
        if method == "fields_get":
            if model == "sale.order":
                return {
                    "id": {"type": "integer", "string": "ID"},
                    "name": {"type": "char", "string": "Số báo giá", "readonly": True},
                    "state": {"type": "selection", "string": "Trạng thái", "readonly": True},
                    "write_date": {"type": "datetime", "string": "Cập nhật", "readonly": True},
                    "company_id": {"type": "many2one", "relation": "res.company", "string": "Công ty"},
                    "partner_id": {"type": "many2one", "relation": "res.partner", "string": "Khách hàng"},
                    "user_id": {"type": "many2one", "relation": "res.users", "string": "Nhân viên sales"},
                    "pricelist_id": {"type": "many2one", "relation": "product.pricelist", "string": "Bảng giá"},
                    "currency_id": {"type": "many2one", "relation": "res.currency", "string": "Tiền tệ"},
                    "payment_term_id": {"type": "many2one", "relation": "account.payment.term", "string": "Điều khoản"},
                    "validity_date": {"type": "date", "string": "Ngày hết hạn"},
                    "order_line": {"type": "one2many", "relation": "sale.order.line", "string": "Dòng hàng"},
                    "amount_total": {"type": "monetary", "string": "Tổng"},
                    "require_signature": {"type": "boolean", "string": "Chữ ký online"},
                    "require_payment": {"type": "boolean", "string": "Thanh toán online"},
                    "commitment_date": {"type": "datetime", "string": "Ngày giao hàng"},
                    "team_id": {"type": "many2one", "relation": "crm.team", "string": "Bộ phận sales"},
                    "tag_ids": {"type": "many2many", "relation": "crm.tag", "string": "Thẻ"},
                    "client_order_ref": {"type": "char", "string": "Tham chiếu KH"},
                    "x_studio_thoi_gian_bao_tri": {
                        "type": "selection",
                        "string": "Thời gian bảo trì",
                        "selection": [("3m", "3 tháng"), ("12m", "12 tháng")],
                    },
                    "x_approved_flag": {"type": "boolean", "string": "Approved"},
                }
            if model == "sale.order.line":
                return {
                    "id": {"type": "integer", "string": "ID"},
                    "write_date": {"type": "datetime"},
                    "write_uid": {"type": "many2one", "relation": "res.users"},
                    "product_id": {"type": "many2one", "relation": "product.product", "string": "Sản phẩm"},
                    "name": {"type": "text", "string": "Mô tả"},
                    "product_uom_qty": {"type": "float", "string": "Số lượng"},
                    "product_uom_id": {"type": "many2one", "relation": "uom.uom", "string": "ĐVT"},
                    "price_unit": {"type": "float", "string": "Đơn giá"},
                    "tax_ids": {"type": "many2many", "relation": "account.tax", "string": "Thuế"},
                    "company_id": {"type": "many2one", "relation": "res.company", "string": "Công ty"},
                }
            return {
                "id": {"type": "integer"},
                "display_name": {"type": "char"},
                "name": {"type": "char"},
                "company_id": {"type": "many2one", "relation": "res.company"},
                "active": {"type": "boolean"},
            }
        if method == "default_get":
            return {}
        if model == "sale.order" and method in ("search_read", "read"):
            return [deepcopy(self.order)]
        if model == "res.users" and method == "search_read":
            return [{"id": 10, "name": "Nhân viên Sale", "display_name": "Nhân viên Sale",
                     "company_ids": [2], "active": True, "share": False}]
        if model == "sale.order.line" and method in ("read", "search_read"):
            return [deepcopy(self.lines[31])]
        if model == "sale.order.line" and method == "write":
            ids, vals = args
            self.writes.append(("sale.order.line", ids, vals))
            self.lines[ids[0]].update(vals)
            self.version_counter += 1
            self.lines[ids[0]]["write_date"] = f"2026-11-24 10:{self.version_counter:02d}:00"
            return True
        if model == "sale.order" and method == "write":
            ids, vals = args
            self.writes.append(("sale.order", ids, vals))
            self.order.update(vals)
            self.version_counter += 1
            self.order["write_date"] = f"2026-11-24 10:{self.version_counter:02d}:00"
            return True
        if model == "sale.order" and method == "action_confirm":
            assert args == [[97]]
            self.writes.append(("action_confirm", args, kwargs))
            self.order['state'] = 'sale'
            return True
        if model == "sale.order" and method == "message_post":
            self.writes.append(("message_post", args, kwargs))
            body = (kwargs['body'] if kwargs.get('body_is_html')
                    else f"<p>{html.escape(kwargs['body'])}</p>")
            self.notes.append({'id': 500 + len(self.notes) + 1, 'body': body,
                               'create_date': '2026-11-24 10:01:30'})
            return None  # This Odoo tenant persists the note without returning an integer ID.
        if model == "mail.message" and method == "search_read":
            return deepcopy(self.notes)
        if model == "mail.message" and method == "read":
            return [deepcopy(note) for note in self.notes if note['id'] in args[0]]
        if model == "crm.team" and method == "search_read":
            return [{"id": 52, "display_name": "Miền Nam", "company_id": [2, "Công ty Demo"], "active": True}]
        if model == "crm.tag" and method == "search_read":
            return [{"id": 7, "display_name": "VIP", "active": True}]
        if model == "account.payment.term" and method == "search_read":
            return [{"id": 9, "display_name": "Thanh toán ngay", "company_id": [2, "Công ty Demo"], "active": True}]
        if model == "res.company" and method == "search_read":
            return [{"id": 2, "display_name": "Công ty Demo", "currency_id": [1, "VND"], "active": True}]
        if model == "res.currency" and method == "search_read":
            return [{"id": 1, "display_name": "VND", "active": True}]
        if model == "res.partner" and method == "search_read":
            return [{"id": 11, "display_name": "Khách A", "company_id": [2, "Công ty Demo"], "active": True}]
        if model == "product.pricelist" and method == "search_read":
            return [{"id": 3, "display_name": "Thương mại", "currency_id": [1, "VND"], "company_id": [2, "Công ty Demo"], "active": True}]
        if model == "product.product" and method == "search_read":
            return [{"id": 22, "display_name": "Bao tay", "uom_id": [1, "Hộp"], "sale_ok": True, "list_price": 250000.0, "currency_id": [1, "VND"], "active": True}]
        if model == "uom.uom" and method == "search_read":
            return [{"id": 1, "display_name": "Hộp", "category_id": [1, "Đơn vị"], "active": True}]
        if model == "studio.approval.rule" and method == "check_approval":
            self.requests = [{"id": 901, "rule_id": [14, "Manager Approval"], "res_id": 97}]
            return True
        if model == "studio.approval.rule" and method == "set_approval":
            self.entries = [{"id": 801, "rule_id": [14, "Manager Approval"],
                             "res_id": 97, "approved": kwargs["approved"],
                             "user_id": [uid, "Trưởng phòng"]}]
            return True
        if model == "studio.approval.rule" and method == "delete_approval":
            assert uid == 24 and args == [[14]] and kwargs['res_id'] == 97
            self.writes.append(('delete_approval', args, kwargs))
            self.entries = []
            return True
        if model == "studio.approval.request" and method == "search_read":
            return deepcopy(self.requests)
        if model == "studio.approval.request" and method == "unlink":
            self.requests = []
            return True
        if model in ("studio.approval.rule", "studio.approval.entry") and method == "read":
            return [{"id": args[0][0]}]
        return []


def test_optional_metadata_candidates_and_prepare_validation():
    odoo = FakeOdooClient()
    svc = QuotationService(odoo, 10, "secret")

    sel_meta = svc.optional_metadata("x_studio_thoi_gian_bao_tri")
    assert sel_meta == {
        "available": True,
        "type": "selection",
        "options": [{"value": "3m", "label": "3 tháng"}, {"value": "12m", "label": "12 tháng"}],
    }
    assert svc.optional_metadata("require_signature") == {"available": True, "type": "boolean", "options": []}
    assert svc.optional_metadata("x_approved_flag")["available"] is False

    cand = svc.optional_candidates("team_id", "Miền")
    assert cand["items"][0]["id"] == 52

    prepared = svc.prepare({
        "partner_id": 11,
        "pricelist_id": 3,
        "payment_term_id": 9,
        "validity_date": "2026-12-20",
        "lines": [{"product_id": 22, "quantity": 2}],
        "optional_fields": {
            "require_signature": False,
            "team_id": 52,
            "tag_ids": [7],
            "x_studio_thoi_gian_bao_tri": "12m",
            "commitment_date": "2026-12-20 07:30:00",
            "client_order_ref": "REF-99",
        },
    })
    assert prepared["status"] == "ready"
    vals = prepared["values"]
    assert vals["require_signature"] is False
    assert vals["team_id"] == 52
    assert vals["tag_ids"] == [[6, 0, [7]]]
    assert vals["x_studio_thoi_gian_bao_tri"] == "12m"
    assert vals["commitment_date"] == "2026-12-20 07:30:00"
    assert vals["client_order_ref"] == "REF-99"

    with pytest.raises(QuotationValidationError):
        svc.prepare({
            "partner_id": 11,
            "pricelist_id": 3,
            "lines": [{"product_id": 22, "quantity": 1}],
            "optional_fields": {"x_approved_flag": True},
        })


def test_telegram_service_maps_pdf_callbacks_without_clearing_edit_buttons():
    sf = sessionmaker(bind=create_engine("sqlite://"))
    Base.metadata.create_all(sf.kw["bind"])
    tok = "a" * 24
    feedback_tok = "b" * 24
    with sf() as db:
        db.add(User(id=1, tenant="https://odoo.invalid", database="db", odoo_uid=10,
                    login="sale", name="Sale", active=True))
        db.add(TelegramConnection(user_id=1, telegram_user_id=55, private_chat_id=55,
                                  binding_id="bind_sale", status="connected"))
        db.add(pdf_review.QuotationPdfToken(
            token=tok, role="sale", user_id=1, tenant="https://odoo.invalid",
            database="db", chat_id=55, telegram_binding_id="bind_sale",
            order_id=97, order_name="S00097", company_id=2,
            order_version="2026-11-24 10:00:00", message_id=700,
            active=1, created_at=time.time(),
        ))
        db.add(pdf_review.QuotationPdfToken(
            token=feedback_tok, role="approver", user_id=1,
            tenant="https://odoo.invalid", database="db", chat_id=55,
            telegram_binding_id="bind_sale", order_id=130,
            order_name="S00131", company_id=2, order_version="v1",
            message_id=701, active=1, created_at=time.time(),
        ))
        db.commit()
    tg_client = SimpleNamespace(
        answer_callback_query=Mock(),
        clear_inline_keyboard=Mock(),
        send_message=Mock(),
    )
    svc = TelegramService(
        session_factory=sf,
        telegram_client=tg_client,
        bot_username="demo_bot",
        webhook_secret="sec",
        enable_ai_forwarding=True,
    )
    res_edit = svc.ingest_update({
        "update_id": 1001,
        "callback_query": {
            "id": "cb_1",
            "data": f"qedit:{tok}",
            "from": {"id": 55, "is_bot": False},
            "message": {"message_id": 700, "chat": {"id": 55, "type": "private"}},
        },
    })
    assert res_edit["status"] == "ok"
    tg_client.clear_inline_keyboard.assert_not_called()

    res_appr = svc.ingest_update({
        "update_id": 1002,
        "callback_query": {
            "id": "cb_2",
            "data": f"qappr:{tok}",
            "from": {"id": 55, "is_bot": False},
            "message": {"message_id": 700, "chat": {"id": 55, "type": "private"}},
        },
    })
    assert res_appr["status"] == "ok"
    tg_client.clear_inline_keyboard.assert_called_once_with(55, 700)

    forged = svc.ingest_update({
        "update_id": 1003,
        "callback_query": {"id": "cb_3", "data": f"qappr:{tok}",
                           "from": {"id": 55, "is_bot": False},
                           "message": {"message_id": 701, "chat": {"id": 55, "type": "private"}}},
    })
    assert forged["status"] == "ignored"
    feedback = svc.ingest_update({
        "update_id": 1004,
        "callback_query": {"id": "cb_4", "data": f"qfeed:{feedback_tok}",
            "from": {"id": 55, "is_bot": False},
            "message": {"message_id": 701, "chat": {"id": 55, "type": "private"}}},
    })
    assert feedback["status"] == "ok"
    with sf() as db:
        saved = db.query(TelegramUpdate).filter_by(update_id=1004).one()
        assert json.loads(saved.payload)["message"]["text"] == "/quote_feedback " + feedback_tok
    tg_client.clear_inline_keyboard.assert_called_once_with(55, 700)


def test_approver_delivery_checks_recipient_odoo_identity(monkeypatch):
    sf = sessionmaker(bind=create_engine("sqlite://"))
    Base.metadata.create_all(sf.kw["bind"])
    with sf() as db:
        db.add(User(id=2, tenant="https://odoo.invalid", database="db", odoo_uid=24,
                    login="mgr", name="Manager", active=True))
        db.add(OdooCredential(user_id=2, credential_kind="api_key", encrypted_secret="fixture"))
        db.commit()
    monkeypatch.setattr("app.odoo.client.OdooClient", lambda *args: object())
    monkeypatch.setattr("app.security.decrypt_secret", lambda *args: "fixture-secret")
    observed = []

    def inspect(self, order_id):
        observed.append((self.uid, order_id))
        return {"status": "pending", "requests": [{"id": 901}],
                "rules": [{"id": 14, "can_validate": self.uid == 24}]}

    monkeypatch.setattr(pdf_review.QuotationApproval, "inspect", inspect)
    state = {"rules": [{"id": 14, "notification_order": 1, "approver_ids": [24]}],
             "entries": []}
    with sf() as db:
        person = db.get(User, 2)
        assert pdf_review._can_receive_approval(
            SimpleNamespace(ENCRYPTION_KEY="fixture"), sf, person, 97, 2, state
        ) is True
    assert observed == [(24, 97)]


def test_feedback_context_is_scoped_to_bound_approver_chat():
    from app.quotations.routes import approval_feedback_context

    sf = sessionmaker(bind=create_engine('sqlite://'))
    Base.metadata.create_all(sf.kw['bind'])
    with sf() as db:
        for user_id, chat in ((1, 101), (2, 202)):
            db.add(User(id=user_id, tenant='tenant', database='db', odoo_uid=user_id,
                        login=str(user_id), name=str(user_id), active=True))
            db.add(TelegramConnection(user_id=user_id, telegram_user_id=chat,
                private_chat_id=chat, binding_id=f'bind-{chat}', status='connected'))
        db.add(pdf_review.QuotationPdfToken(token='e' * 24, role='approver',
            user_id=2, tenant='tenant', database='db', chat_id=202,
            telegram_binding_id='bind-202', order_id=130, order_name='S00131',
            company_id=1, order_version='v1', message_id=434,
            active=1, created_at=time.time()))
        db.commit()
    req = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(
        settings=SimpleNamespace(ENABLE_QUOTATIONS=True), session_factory=sf)))
    assert approval_feedback_context(2, req, TelegramScope(
        telegram_user_id=202, chat_id=202, telegram_binding_id='bind-202')) == {'has_approver_pdf': True}
    assert approval_feedback_context(1, req, TelegramScope(
        telegram_user_id=101, chat_id=101, telegram_binding_id='bind-101')) == {'has_approver_pdf': False}


@pytest.mark.parametrize('outcome', ['confirmed', 'unknown'])
def test_manual_feedback_recovery_is_one_shot_and_never_reposts_odoo(tmp_path, monkeypatch, outcome):
    sf = sessionmaker(bind=create_engine(f"sqlite:///{tmp_path / 'gateway.db'}"))
    Base.metadata.create_all(sf.kw['bind'])
    approver_token, sale_token = 'a' * 24, 'b' * 24
    with sf() as db:
        db.add_all([
            User(id=1, tenant='https://odoo.invalid', database='db', odoo_uid=29,
                 login='sale', name='Trần Minh Trúc', active=True),
            User(id=2, tenant='https://odoo.invalid', database='db', odoo_uid=27,
                 login='approver', name='Giang Phạm Trường', active=True),
            TelegramConnection(user_id=1, telegram_user_id=101, private_chat_id=101,
                               binding_id='bind-sale', status='connected'),
            pdf_review.QuotationPdfToken(token=approver_token, role='approver', user_id=2,
                tenant='https://odoo.invalid', database='db', chat_id=202,
                telegram_binding_id='bind-approver', order_id=161, order_name='S00162',
                company_id=1, order_version='v1', message_id=691, requester_user_id=1,
                requester_chat_id=101, requester_binding_id='bind-sale', active=0,
                created_at=time.time()),
            pdf_review.QuotationPdfToken(token=sale_token, role='sale', user_id=1,
                tenant='https://odoo.invalid', database='db', chat_id=101,
                telegram_binding_id='bind-sale', order_id=161, order_name='S00162',
                company_id=1, order_version='v1', message_id=None, active=1,
                created_at=time.time()),
            pdf_review.QuoteApprovalDelivery(token='qfb_' + approver_token,
                pdf_token=approver_token, rule_id=14, approver_user_id=27,
                order_id=161, company_id=1, version='v1', chat_id=202,
                telegram_user_id=202, binding_id='bind-approver', message_id=None,
                status='delivery_unknown', feedback_text='Chỉnh số lượng lên 6',
                created_at=time.time()),
        ])
        db.commit()
    fake_odoo = Mock()
    fake_odoo.execute.return_value = [{'id': 161, 'user_id': [29, 'Trần Minh Trúc'],
                                       'company_id': [1, 'Company']}]
    ctx = VerifiedContext(user=SimpleNamespace(id=2, odoo_uid=27, name='Giang Phạm Trường',
                                               tenant='https://odoo.invalid', database='db'),
                          service=SimpleNamespace(client=fake_odoo), secret='fixture',
                          company_ids=[1], default_company_id=1, session_factory=sf)
    request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(
        session_factory=sf, settings=SimpleNamespace(TELEGRAM_BOT_TOKEN='mock-token'))))
    monkeypatch.setattr(pdf_review, '_read_order_for_token', lambda *_: {
        'id': 161, 'name': 'S00162', 'state': 'draft', 'user_id': [29, 'Trần Minh Trúc']})
    monkeypatch.setattr(pdf_review, '_order_version', lambda _: 'v1')
    verified = Mock(return_value=15075)
    monkeypatch.setattr(pdf_review, '_verified_feedback_note', verified)
    sent = []

    def send_message(chat_id, text, **kwargs):
        sent.append((chat_id, text, kwargs))
        if outcome == 'unknown':
            raise pdf_review.TelegramDeliveryUnknownError('mock missing response')
        return {'message_id': 701}

    monkeypatch.setattr(pdf_review, 'TelegramClient', lambda _token: SimpleNamespace(send_message=send_message))
    args = {'order_id': 161, 'operator': 'test operator', 'reason': 'sale reported no message'}
    ready = pdf_review.recover_unknown_feedback_delivery(request, ctx, **args)
    assert ready['status'] == 'ready' and ready['note_id'] == 15075
    assert sent == []
    result = pdf_review.recover_unknown_feedback_delivery(request, ctx, **args, execute=True)
    assert result['status'] == ('delivered' if outcome == 'confirmed' else 'delivery_unknown')
    assert len(sent) == 1 and sent[0][0] == 101
    assert 'Chỉnh số lượng lên 6' in sent[0][1]
    assert sent[0][2]['inline_keyboard'] == []
    assert pdf_review.recover_unknown_feedback_delivery(request, ctx, **args, execute=True)['status'] == 'blocked'
    with sf() as db:
        receipt = db.get(pdf_review.QuoteApprovalDelivery, 'qfb_' + approver_token)
        edit_token = db.get(pdf_review.QuotationPdfToken, sale_token)
        assert receipt.status == ('delivered' if outcome == 'confirmed' else 'manual_unknown')
        assert receipt.message_id == (701 if outcome == 'confirmed' else None)
        assert edit_token.message_id == (701 if outcome == 'confirmed' else None)
    verified.assert_called()
    assert fake_odoo.execute.call_count >= 1
    assert all(call.args[3] == 'read' for call in fake_odoo.execute.call_args_list)


def test_feedback_note_escapes_user_text_and_reconciles_new_and_old_body():
    feedback = 'Giữ A & B <mẫu> > C\nDòng hai: & < >'
    name = 'Giang & Trường'
    body = pdf_review._feedback_note_body(name, feedback)
    assert body == ('<p>Góp ý duyệt từ Giang &amp; Trường:<br/>'
                    'Giữ A &amp; B &lt;mẫu&gt; &gt; C<br/>'
                    'Dòng hai: &amp; &lt; &gt;</p>')

    receipt = SimpleNamespace(created_at=time.time(), approver_user_id=24,
                              feedback_text=feedback)
    adapter = Mock()
    adapter.call.return_value = [{'id': 501, 'body': body}]
    assert pdf_review._verified_feedback_note(adapter, receipt, {'id': 97}, name) == 501
    adapter.call.assert_called_once()

    # Existing pending receipts still reconcile their escaped legacy note.
    old_feedback = 'Giữ A & B <mẫu> > C'
    old_receipt = SimpleNamespace(created_at=time.time(), approver_user_id=24,
                                  feedback_text=old_feedback)
    old_body = (f'<p>&lt;p&gt;&lt;b&gt;Góp ý duyệt từ Giang &amp; Trường:'
                f'&lt;/b&gt; {html.escape(old_feedback)}&lt;/p&gt;</p>')
    adapter.call.return_value = [{'id': 502, 'body': old_body}]
    assert pdf_review._verified_feedback_note(adapter, old_receipt, {'id': 97}, name) == 502


def _latest_sale_token(sf):
    with sf() as db:
        row = db.query(pdf_review.QuotationPdfToken).filter_by(
            role='sale', active=1).first()
        assert row is not None
        return row.token


@pytest.mark.parametrize('changes,expected_write,expected_qty,expected_price', [
    ({'price_unit': 1000000}, {'price_unit': 1000000.0}, 2.0, 1000000.0),
    ({'quantity': 4}, {'product_uom_qty': 4.0}, 4.0, 250000.0),
    ({'quantity': 4, 'price_unit': 1000000},
     {'product_uom_qty': 4.0, 'price_unit': 1000000.0}, 4.0, 1000000.0),
])
def test_pdf_edit_writes_only_requested_line_fields_and_reads_back(
        monkeypatch, changes, expected_write, expected_qty, expected_price):
    sf = sessionmaker(bind=create_engine('sqlite://'))
    Base.metadata.create_all(sf.kw['bind'])
    with sf() as db:
        db.add(User(id=1, tenant='https://odoo.invalid', database='db',
                    odoo_uid=10, login='sale', name='Sale', active=True))
        db.add(TelegramConnection(user_id=1, telegram_user_id=101,
                                  private_chat_id=101, binding_id='bind_sale', status='connected'))
        db.add(QuotationRecordLink(user_id=1, operation_id='op-97',
                                   tenant='https://odoo.invalid', database='db',
                                   order_id=97, company_id=2))
        db.commit()
    odoo = FakeOdooClient()
    sent = []
    monkeypatch.setattr(pdf_review, 'render_quotation_pdf',
                        lambda ctx, order: ('S00097.pdf', b'%PDF-1.7\n%%EOF'))
    monkeypatch.setattr(pdf_review, 'TelegramClient',
                        lambda token: SimpleNamespace(send_document=lambda *a, **kw:
                            sent.append((a, kw)) or {'message_id': 701}))
    settings = SimpleNamespace(TELEGRAM_BOT_TOKEN='test-token',
                               ENABLE_QUOTATION_APPROVAL_FLOW=False)
    request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(
        settings=settings, session_factory=sf)))
    ctx = VerifiedContext(user=SimpleNamespace(id=1, tenant='https://odoo.invalid',
        database='db', odoo_uid=10, name='Sale'),
        service=SimpleNamespace(client=odoo), secret='test', company_ids=[2],
        default_company_id=2, session_factory=sf)
    scope = TelegramScope(telegram_user_id=101, chat_id=101,
                          telegram_binding_id='bind_sale')
    assert pdf_review.retry_sale_pdf(request, ctx, 1, scope, name='S00097')['status'] == 'sent'
    assert sent[-1][1]['inline_keyboard'] == []
    token = _latest_sale_token(sf)
    result = pdf_review.edit_sale_pdf(request, ctx, 1, scope,
                                      token=token, line_id=31, **changes)
    assert result['status'] == 'sent'
    assert [write for write in odoo.writes if write[0] == 'sale.order.line'] == [
        ('sale.order.line', [31], expected_write)]
    assert odoo.lines[31]['product_uom_qty'] == expected_qty
    assert odoo.lines[31]['price_unit'] == expected_price


def test_pdf_edit_route_passes_unit_price_without_quantity(monkeypatch):
    received = []
    monkeypatch.setattr(quotation_routes, 'enabled', lambda request: None)
    monkeypatch.setattr(quotation_routes, 'authenticated_context',
                        lambda request, user_id, body: nullcontext('ctx'))
    monkeypatch.setattr(pdf_review, 'edit_sale_pdf',
                        lambda *args, **kwargs: received.append(kwargs) or {'status': 'sent'})
    body = quotation_routes.PdfEditRequest.model_validate({
        'telegram_user_id': 101, 'chat_id': 101, 'telegram_binding_id': 'bind_sale',
        'token': 'a' * 24, 'line_id': 31, 'price_unit': 1000000})
    assert quotation_routes.pdf_edit(1, body, SimpleNamespace()) == {'status': 'sent'}
    assert received[0]['line_id'] == 31
    assert received[0]['price_unit'] == 1000000
    assert received[0]['quantity'] is None


def test_pdf_context_is_scoped_and_asks_when_two_quotes_are_recent(monkeypatch):
    sf = sessionmaker(bind=create_engine('sqlite://'))
    Base.metadata.create_all(sf.kw['bind'])
    now = time.time()
    with sf() as db:
        for token, user_id, chat_id, name, message_id in (
            ('a' * 24, 1, 101, 'S00179', 701),
            ('b' * 24, 1, 101, 'S00180', 702),
            ('c' * 24, 2, 202, 'S00181', 703),
        ):
            db.add(pdf_review.QuotationPdfToken(token=token, role='sale',
                user_id=user_id, tenant='https://odoo.invalid', database='db',
                chat_id=chat_id, telegram_binding_id=f'bind_{user_id}',
                order_id=int(name[1:]), order_name=name, company_id=2,
                order_version='v1', message_id=message_id, active=1,
                created_at=now))
        db.commit()
    request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(session_factory=sf)))
    ctx = SimpleNamespace(user=SimpleNamespace(tenant='https://odoo.invalid', database='db'))
    scope = TelegramScope(telegram_user_id=101, chat_id=101, telegram_binding_id='bind_1')
    opened = []
    def open_token(_request, _ctx, _user_id, _scope, token):
        opened.append(token)
        return {'status': 'OK', 'name': 'S00179' if token == 'a' * 24 else 'S00180'}
    monkeypatch.setattr(pdf_review, 'open_sale_pdf', open_token)
    assert pdf_review.resolve_sale_pdf_context(request, ctx, 1, scope)['status'] == 'ambiguous'
    assert opened == []
    by_name = pdf_review.resolve_sale_pdf_context(request, ctx, 1, scope, name='S00179')
    assert by_name['token'] == 'a' * 24
    by_reply = pdf_review.resolve_sale_pdf_context(request, ctx, 1, scope,
                                                   reply_to_message_id=702)
    assert by_reply['token'] == 'b' * 24
    assert pdf_review.resolve_sale_pdf_context(request, ctx, 1, scope,
        name='S00179', reply_to_message_id=702)['status'] == 'not_found'
    assert pdf_review.resolve_sale_pdf_context(request, ctx, 1, scope,
        name='S00181')['status'] == 'not_found'
    assert opened == ['a' * 24, 'b' * 24]
    with sf() as db:
        db.get(pdf_review.QuotationPdfToken, 'b' * 24).created_at = now - 3600
        db.commit()
    current = pdf_review.resolve_sale_pdf_context(request, ctx, 1, scope)
    assert current['token'] == 'a' * 24


def test_approver_context_is_scoped_and_pdf_reply_selects_exact_order(monkeypatch):
    sf = sessionmaker(bind=create_engine('sqlite://'))
    Base.metadata.create_all(sf.kw['bind'])
    with sf() as db:
        for token, user_id, chat_id, order_id, message_id in (
            ('d' * 24, 2, 202, 179, 801),
            ('e' * 24, 2, 202, 180, 802),
            ('f' * 24, 3, 303, 181, 803),
        ):
            db.add(pdf_review.QuotationPdfToken(token=token, role='approver',
                user_id=user_id, tenant='https://odoo.invalid', database='db',
                chat_id=chat_id, telegram_binding_id=f'bind_{user_id}',
                order_id=order_id, order_name=f'S{order_id:05d}', company_id=2,
                order_version='v1', message_id=message_id, active=1,
                created_at=time.time()))
        db.commit()
    request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(session_factory=sf)))
    ctx = SimpleNamespace(user=SimpleNamespace(tenant='https://odoo.invalid', database='db'))
    scope = TelegramScope(telegram_user_id=202, chat_id=202, telegram_binding_id='bind_2')
    opened = []
    def open_token(_request, _ctx, _user_id, _scope, token):
        opened.append(token)
        return {'status': 'OK', 'name': 'S00179' if token == 'd' * 24 else 'S00180'}
    monkeypatch.setattr(pdf_review, 'open_approval_pdf', open_token)
    assert pdf_review.resolve_approver_pdf_context(request, ctx, 2, scope)['status'] == 'ambiguous'
    assert pdf_review.resolve_approver_pdf_context(request, ctx, 2, scope,
        name='S00179')['token'] == 'd' * 24
    assert pdf_review.resolve_approver_pdf_context(request, ctx, 2, scope,
        reply_to_message_id=802)['token'] == 'e' * 24
    assert pdf_review.resolve_approver_pdf_context(request, ctx, 2, scope,
        name='S00181')['status'] == 'not_found'
    assert opened == ['d' * 24, 'e' * 24]
    # A previous feedback PDF may coexist with the new current PDF for the
    # same quotation. An explicit code selects the current approval round.
    ctx.user.odoo_uid = 24
    with sf() as db:
        db.add(pdf_review.QuotationPdfToken(token='g' * 24, role='approver',
            user_id=2, tenant='https://odoo.invalid', database='db',
            chat_id=202, telegram_binding_id='bind_2', order_id=179,
            order_name='S00179', company_id=2, order_version='old',
            message_id=804, active=0, created_at=time.time()))
        db.add(pdf_review.QuoteApprovalDelivery(token='qfb_' + 'g' * 24,
            pdf_token='g' * 24, rule_id=14, approver_user_id=24,
            order_id=179, company_id=2, version='old', chat_id=202,
            telegram_user_id=202, binding_id='bind_2', status='delivered',
            feedback_text='Bản cũ', created_at=time.time()))
        db.commit()
    assert pdf_review.resolve_approver_pdf_context(request, ctx, 2, scope,
        name='S00179')['token'] == 'd' * 24


def test_studio_rejection_is_one_decision_keeps_draft_and_invalidates_old_pdf(monkeypatch):
    sf = sessionmaker(bind=create_engine('sqlite://'))
    Base.metadata.create_all(sf.kw['bind'])
    with sf() as db:
        db.add(User(id=1, tenant='https://odoo.invalid', database='db',
                    odoo_uid=10, login='sale', name='Sale', active=True))
        db.add(User(id=2, tenant='https://odoo.invalid', database='db',
                    odoo_uid=24, login='mgr', name='Reviewer', active=True))
        db.add(OdooCredential(user_id=2, credential_kind='api_key',
                              encrypted_secret='mock-encrypted'))
        db.add(TelegramConnection(user_id=1, telegram_user_id=101,
                                  private_chat_id=101, binding_id='sale', status='connected'))
        db.add(TelegramConnection(user_id=2, telegram_user_id=202,
                                  private_chat_id=202, binding_id='mgr', status='connected'))
        db.add(QuotationRecordLink(user_id=1, operation_id='op-97',
                                   tenant='https://odoo.invalid', database='db',
                                   order_id=97, company_id=2))
        db.commit()
    odoo = FakeOdooClient()
    monkeypatch.setattr(pdf_review, '_can_receive_approval', lambda *args: True)
    docs = []
    messages = []
    monkeypatch.setattr(pdf_review, 'render_quotation_pdf',
                        lambda *args: ('S00097.pdf', b'%PDF-mock'))
    monkeypatch.setattr(pdf_review, 'TelegramClient',
        lambda token: SimpleNamespace(
            send_document=lambda chat_id, *args, **kw:
                docs.append((chat_id, kw)) or {'message_id': 700 + len(docs)},
            send_message=lambda chat_id, text, **kw:
                messages.append((chat_id, text)) or {'message_id': 900 + len(messages)}))
    monkeypatch.setattr('app.security.decrypt_secret', lambda *args: 'mock')
    settings = SimpleNamespace(TELEGRAM_BOT_TOKEN='fake', ENCRYPTION_KEY='mock-key',
                               ENABLE_QUOTATION_APPROVAL_FLOW=True)
    request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(
        settings=settings, session_factory=sf)))
    def context(user_id, uid):
        return VerifiedContext(user=SimpleNamespace(id=user_id,
            tenant='https://odoo.invalid', database='db', odoo_uid=uid,
            name='Reviewer' if uid == 24 else 'Sale'),
            service=SimpleNamespace(client=odoo), secret='mock',
            company_ids=[2], default_company_id=2, session_factory=sf)
    sale_ctx, approver_ctx = context(1, 10), context(2, 24)
    sale_scope = TelegramScope(telegram_user_id=101, chat_id=101,
                               telegram_binding_id='sale')
    approver_scope = TelegramScope(telegram_user_id=202, chat_id=202,
                                   telegram_binding_id='mgr')
    assert pdf_review.retry_sale_pdf(request, sale_ctx, 1, sale_scope,
                                     name='S00097')['status'] == 'sent'
    sale_token = _latest_sale_token(sf)
    assert pdf_review.submit_pdf_approval(request, sale_ctx, 1, sale_scope,
                                          sale_token)['status'] == 'sent'
    approver_pdf = docs[-1]
    assert approver_pdf[0] == 202
    buttons = approver_pdf[1]['inline_keyboard'][0]
    assert [button['text'] for button in buttons] == ['Phê duyệt', 'Huỷ duyệt']
    token = buttons[1]['callback_data'].split(':')[1]
    assert buttons[0]['callback_data'] == 'qgrant:' + token
    first = pdf_review.decide_approval_pdf(request, approver_ctx, 2,
        approver_scope, token=token, reject=True)
    assert first['status'] == 'rejected'
    assert odoo.order['state'] == 'draft'
    assert odoo.entries[0]['approved'] is False
    assert len([call for call in odoo.writes if call[0] == 'action_confirm']) == 0
    assert len([call for call in odoo.writes if call[0] == 'message_post']) == 0
    assert len(messages) == 1 and messages[0][0] == 101
    assert pdf_review.decide_approval_pdf(request, approver_ctx, 2,
        approver_scope, token=token)['status'] == 'stale'
    assert pdf_review.decide_approval_pdf(request, approver_ctx, 2,
        approver_scope, token=token, feedback='Chỉnh số lượng')['status'] == 'stale'
    repeated = pdf_review.decide_approval_pdf(request, approver_ctx, 2,
        approver_scope, token=token, reject=True)
    assert repeated['status'] == 'rejected'
    assert len(messages) == 1
    assert len([call for call in odoo.writes if call[0] == 'action_confirm']) == 0
    edited = pdf_review.edit_sale_pdf(request, sale_ctx, 1, sale_scope,
                                      token=sale_token, line_id=31, quantity=3)
    assert edited['status'] == 'sent'
    assert odoo.lines[31]['product_uom_qty'] == 3
    new_sale_token = _latest_sale_token(sf)
    assert docs[-1][1]['inline_keyboard'][0][0]['text'] == 'Xác nhận gửi duyệt'
    assert pdf_review.submit_pdf_approval(request, sale_ctx, 1, sale_scope,
                                          new_sale_token)['status'] == 'sent'
    assert len([call for call in odoo.writes if call[0] == 'delete_approval']) == 1
    assert odoo.entries == []
    assert len(odoo.requests) == 1
    assert docs[-1][0] == 202
    assert [button['text'] for button in docs[-1][1]['inline_keyboard'][0]] == [
        'Phê duyệt', 'Huỷ duyệt']
    assert pdf_review.decide_approval_pdf(request, approver_ctx, 2,
        approver_scope, token=token)['status'] == 'stale'


def test_pdf_lifecycle_edit_submit_feedback_and_grant(monkeypatch):
    sf = sessionmaker(bind=create_engine("sqlite://"))
    Base.metadata.create_all(sf.kw["bind"])
    with sf() as db:
        db.add(User(id=1, tenant="https://odoo.invalid", database="db", odoo_uid=10, login="sale", name="Nhân viên Sale", active=True))
        db.add(User(id=2, tenant="https://odoo.invalid", database="db", odoo_uid=24, login="mgr", name="Trưởng phòng", active=True))
        db.add(TelegramConnection(user_id=1, telegram_user_id=101, private_chat_id=101, binding_id="bind_sale", status="connected"))
        db.add(TelegramConnection(user_id=2, telegram_user_id=202, private_chat_id=202, binding_id="bind_mgr", status="connected"))
        db.add(QuotationRecordLink(user_id=1, operation_id="op-97", tenant="https://odoo.invalid",
                                   database="db", order_id=97, company_id=2))
        db.commit()

    odoo = FakeOdooClient()
    sent_docs = []
    sent_msgs = []
    feedback_delivery_fails = [False]
    monkeypatch.setattr(pdf_review, "render_quotation_pdf", lambda ctx, order: (f"{order['name']}.pdf", b"%PDF-1.7\n%%EOF"))
    monkeypatch.setattr(pdf_review, "_can_receive_approval", lambda *args: True)

    def send_document(chat_id, filename, content, **kwargs):
        if feedback_delivery_fails[0] and chat_id == 101:
            raise pdf_review.TelegramError('delivery rejected')
        sent_docs.append((chat_id, filename, kwargs))
        return {"message_id": 700 + len(sent_docs)}

    def send_message(chat_id, text, **kwargs):
        if feedback_delivery_fails[0] and chat_id == 101:
            raise pdf_review.TelegramError('delivery rejected')
        sent_msgs.append((chat_id, text))
        return {"message_id": 900 + len(sent_msgs)}

    monkeypatch.setattr(
        pdf_review,
        "TelegramClient",
        lambda token: SimpleNamespace(
            send_document=send_document,
            send_message=send_message,
        ),
    )

    settings = SimpleNamespace(TELEGRAM_BOT_TOKEN="bot-token", ENABLE_QUOTATION_APPROVAL_FLOW=True)
    request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(settings=settings, session_factory=sf)))

    def make_ctx(user_id: int, odoo_uid: int, name: str):
        return VerifiedContext(
            user=SimpleNamespace(id=user_id, tenant="https://odoo.invalid", database="db", odoo_uid=odoo_uid, name=name),
            service=SimpleNamespace(client=odoo),
            secret="sec",
            company_ids=[2],
            default_company_id=2,
            session_factory=sf,
        )

    sale_ctx = make_ctx(1, 10, "Nhân viên Sale")
    mgr_ctx = make_ctx(2, 24, "Trưởng phòng")
    sale_scope = TelegramScope(telegram_user_id=101, chat_id=101, telegram_binding_id="bind_sale")
    mgr_scope = TelegramScope(telegram_user_id=202, chat_id=202, telegram_binding_id="bind_mgr")

    # 1. Retry PDF issues a versioned sale token with inline buttons
    retried = pdf_review.retry_sale_pdf(request, sale_ctx, 1, sale_scope, name="S00097")
    assert retried == {"status": "sent", "order_id": 97, "name": "S00097"}
    first_kb = sent_docs[-1][2]["inline_keyboard"][0]
    assert [button['text'] for button in first_kb] == ['Xác nhận gửi duyệt']
    first_token = _latest_sale_token(sf)
    assert len(first_token) == 24

    # 2. Open & edit quantity on same sale.order; old token becomes stale
    odoo.order['user_id'] = [27, 'Giang']
    opened = pdf_review.open_sale_pdf(request, sale_ctx, 1, sale_scope, first_token)
    assert opened["status"] == "OK" and opened["order_id"] == 97
    assert opened['optional_items']['user_id'] == {'value': 27, 'label': 'Giang'}
    edited = pdf_review.edit_sale_pdf(request, sale_ctx, 1, sale_scope, token=first_token, line_id=31, quantity=5)
    assert edited == {"status": "sent", "order_id": 97, "name": "S00097"}
    assert odoo.lines[31]["product_uom_qty"] == 5.0
    assert odoo.order['user_id'] == [27, 'Giang']
    assert pdf_review.open_sale_pdf(request, sale_ctx, 1, sale_scope, first_token)["status"] == "stale"

    second_token = _latest_sale_token(sf)
    assert second_token != first_token
    with sf() as db:
        assert db.get(pdf_review.QuotationPdfToken, first_token).order_version != db.get(pdf_review.QuotationPdfToken, second_token).order_version

    # 3. Submit approval -> delivers approver PDF with qgrant/qfeed buttons to manager chat 202
    submitted = pdf_review.submit_pdf_approval(request, sale_ctx, 1, sale_scope, second_token)
    assert submitted["status"] == "sent"
    assert sent_docs[-1][0] == 202
    appr_kb = sent_docs[-1][2]["inline_keyboard"][0]
    appr_token = appr_kb[0]["callback_data"].split(":")[1]
    sent_before_retry = len(sent_docs)
    retried_request = pdf_review.submit_pdf_approval(request, sale_ctx, 1, sale_scope, second_token)
    assert retried_request["status"] == "sent"
    assert len(sent_docs) == sent_before_retry
    assert len(odoo.requests) == 1

    # 4. Manager opens feedback & sends revision comment -> delivered back to sale chat 101 with fresh sale PDF
    assert pdf_review.open_approval_pdf(request, mgr_ctx, 2, mgr_scope, appr_token)["status"] == "OK"
    feedback_delivery_fails[0] = True
    fb_res = pdf_review.decide_approval_pdf(request, mgr_ctx, 2, mgr_scope, token=appr_token, feedback="Giảm số lượng xuống 4")
    assert fb_res["status"] == "recorded_not_delivered"
    assert len([write for write in odoo.writes if write[0] == "message_post"]) == 1
    assert next(write[2] for write in odoo.writes if write[0] == 'message_post')['body_is_html'] is True
    with sf() as db:
        db.query(pdf_review.QuoteApprovalDelivery).filter_by(
            token='qfb_' + appr_token).update({'status': 'delivering'})
        db.commit()
    sent_before_concurrent_retry = len(sent_docs)
    concurrent_retry = pdf_review.decide_approval_pdf(
        request, mgr_ctx, 2, mgr_scope, token=appr_token, feedback='Giảm số lượng xuống 4')
    assert concurrent_retry['status'] == 'delivery_unknown'
    assert len(sent_docs) == sent_before_concurrent_retry
    with sf() as db:
        # Simulate a lost HTTP response after Odoo saved the note.
        db.query(pdf_review.QuoteApprovalDelivery).filter_by(
            token='qfb_' + appr_token).update({'status': 'posting'})
        db.commit()
    hidden_note = odoo.notes.pop()
    pending_check = pdf_review.decide_approval_pdf(
        request, mgr_ctx, 2, mgr_scope, token=appr_token, feedback='Giảm số lượng xuống 4')
    assert pending_check['status'] == 'in_progress'
    assert len([write for write in odoo.writes if write[0] == 'message_post']) == 1
    odoo.notes.append(hidden_note)
    feedback_delivery_fails[0] = False
    fb_res = pdf_review.decide_approval_pdf(request, mgr_ctx, 2, mgr_scope, token=appr_token, feedback="Giảm số lượng xuống 4")
    assert fb_res["status"] == "recorded"
    assert len([write for write in odoo.writes if write[0] == "message_post"]) == 1
    for update_id, comment in [('tg-101', 'Giữ nguyên tên sản phẩm'),
                               ('tg-102', 'Và kiểm tra lại đơn giá')]:
        sent_feedback = pdf_review.decide_approval_pdf(
            request, mgr_ctx, 2, mgr_scope, token=appr_token,
            feedback=comment, feedback_id=update_id)
        assert sent_feedback['status'] == 'recorded'
        assert sent_docs[-1][0] == 101
        assert pdf_review.decide_approval_pdf(
            request, mgr_ctx, 2, mgr_scope, token=appr_token,
            feedback=comment, feedback_id=update_id)['status'] == 'recorded'
    assert len([write for write in odoo.writes if write[0] == 'message_post']) == 3
    assert pdf_review.decide_approval_pdf(request, mgr_ctx, 2, mgr_scope, token=appr_token)['status'] == 'stale'
    assert sent_docs[-1][0] == 101
    assert sent_docs[-1][2]['inline_keyboard'] == []
    third_token = _latest_sale_token(sf)
    feedback_pdf_message_id = 700 + len(sent_docs)
    assert pdf_review.resolve_sale_pdf_context(request, sale_ctx, 1, sale_scope,
        reply_to_message_id=feedback_pdf_message_id)['token'] == third_token
    assert pdf_review.submit_pdf_approval(request, sale_ctx, 1, sale_scope, third_token)['status'] == 'edit_required'
    assert pdf_review.retry_sale_pdf(request, sale_ctx, 1, sale_scope, name='S00097')['status'] == 'sent'
    assert sent_docs[-1][2]['inline_keyboard'] == []
    third_token = _latest_sale_token(sf)

    # 5. Sale user resubmits approval -> Manager clicks Grant Approval -> approved on Odoo & notified
    updated = pdf_review.edit_sale_pdf(request, sale_ctx, 1, sale_scope,
                                       token=third_token, line_id=31, quantity=4)
    assert updated['status'] == 'sent'
    assert odoo.lines[31]['product_uom_qty'] == 4.0
    assert pdf_review.decide_approval_pdf(
        request, mgr_ctx, 2, mgr_scope, token=appr_token,
        feedback='Tin gửi sau PDF mới', feedback_id='tg-stale-after-edit')['status'] == 'stale'
    assert odoo.order['write_date'] == '2026-11-24 10:00:00'
    assert [button['callback_data'].split(':')[0] for button in sent_docs[-1][2]['inline_keyboard'][0]] == ['qappr']
    with sf() as db:
        assert db.get(pdf_review.QuoteApprovalDelivery, 'qfb_' + appr_token).status == 'sale_edited'
    fourth_token = _latest_sale_token(sf)
    with sf() as db:
        bound_pdf = db.get(pdf_review.QuotationPdfToken, fourth_token)
        assert (bound_pdf.order_id, bound_pdf.user_id, bound_pdf.chat_id, bound_pdf.message_id) == (97, 1, 101, 700 + len(sent_docs))
        assert bound_pdf.order_version.startswith('v2:')
    assert pdf_review.submit_pdf_approval(request, sale_ctx, 1, sale_scope, third_token)['status'] == 'stale'
    # An edit saved by the previous Gateway build has a delivered feedback
    # receipt but a later Odoo line write; retry must restore both PDF buttons.
    with sf() as db:
        legacy = db.get(pdf_review.QuoteApprovalDelivery, 'qfb_' + appr_token)
        legacy.status = 'delivered'
        legacy.version = odoo.order['write_date']
        db.commit()
    writes_before_pdf_retry = len(odoo.writes)
    assert pdf_review.retry_sale_pdf(request, sale_ctx, 1, sale_scope, name='S00097')['status'] == 'sent'
    assert len(odoo.writes) == writes_before_pdf_retry
    assert [button['callback_data'].split(':')[0] for button in sent_docs[-1][2]['inline_keyboard'][0]] == ['qappr']
    with sf() as db:
        assert db.get(pdf_review.QuoteApprovalDelivery, 'qfb_' + appr_token).status == 'sale_edited'
    fifth_token = _latest_sale_token(sf)
    assert pdf_review.submit_pdf_approval(request, sale_ctx, 1, sale_scope, fourth_token)['status'] == 'stale'
    # A failed PDF dispatch after a verified edit must be recoverable without
    # applying the Odoo line write again.
    feedback_delivery_fails[0] = True
    failed_pdf = pdf_review.edit_sale_pdf(request, sale_ctx, 1, sale_scope,
                                          token=fifth_token, line_id=31, quantity=3)
    assert failed_pdf['status'] == 'saved_pdf_failed'
    assert odoo.lines[31]['product_uom_qty'] == 3.0
    writes_after_failed_pdf = len(odoo.writes)
    feedback_delivery_fails[0] = False
    assert pdf_review.retry_sale_pdf(request, sale_ctx, 1, sale_scope, name='S00097')['status'] == 'sent'
    assert len(odoo.writes) == writes_after_failed_pdf
    assert [button['callback_data'].split(':')[0] for button in sent_docs[-1][2]['inline_keyboard'][0]] == ['qappr']
    sixth_token = _latest_sale_token(sf)
    resub = pdf_review.submit_pdf_approval(request, sale_ctx, 1, sale_scope, sixth_token)
    assert resub["status"] == "sent"
    appr_token_2 = sent_docs[-1][2]["inline_keyboard"][0][0]["callback_data"].split(":")[1]
    sent_after_resub = len(sent_docs)
    assert pdf_review.submit_pdf_approval(request, sale_ctx, 1, sale_scope, sixth_token)['status'] == 'sent'
    assert len(sent_docs) == sent_after_resub
    assert len(odoo.requests) == 1
    second_feedback = pdf_review.decide_approval_pdf(
        request, mgr_ctx, 2, mgr_scope, token=appr_token_2,
        feedback='Chỉnh số lượng lên 4',
        feedback_id='tg-second-1',
    )
    assert second_feedback['status'] == 'recorded'
    assert pdf_review.decide_approval_pdf(
        request, mgr_ctx, 2, mgr_scope, token=appr_token_2,
        feedback='Và giữ nguyên giá', feedback_id='tg-second-2')['status'] == 'recorded'
    assert len([write for write in odoo.writes if write[0] == 'message_post']) == 5
    assert pdf_review.decide_approval_pdf(request, mgr_ctx, 2, mgr_scope, token=appr_token_2)['status'] == 'stale'
    assert sent_docs[-1][2]['inline_keyboard'] == []
    second_feedback_sale_token = _latest_sale_token(sf)
    assert pdf_review.submit_pdf_approval(request, sale_ctx, 1, sale_scope, second_feedback_sale_token)['status'] == 'edit_required'
    second_edit = pdf_review.edit_sale_pdf(request, sale_ctx, 1, sale_scope,
                                           token=second_feedback_sale_token, line_id=31, quantity=4)
    assert second_edit['status'] == 'sent'
    assert [button['callback_data'].split(':')[0] for button in sent_docs[-1][2]['inline_keyboard'][0]] == ['qappr']
    final_sale_token = _latest_sale_token(sf)
    assert pdf_review.submit_pdf_approval(request, sale_ctx, 1, sale_scope, final_sale_token)['status'] == 'sent'
    final_approver_token = sent_docs[-1][2]['inline_keyboard'][0][0]['callback_data'].split(':')[1]
    granted = pdf_review.decide_approval_pdf(request, mgr_ctx, 2, mgr_scope, token=final_approver_token)
    assert granted["status"] == "approved"
    with sf() as db:
        assert db.get(pdf_review.QuoteApprovalDelivery,
                      'qac_' + final_approver_token).odoo_entry_id == 801
    assert any(chat_id == 101 and "phê duyệt" in msg for chat_id, msg in sent_msgs)

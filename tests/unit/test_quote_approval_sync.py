"""Odoo decisions are reconciled without writing to Odoo or resending Telegram."""
from contextlib import contextmanager
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.business.models import QuotationApprovalReview
from app.models import Base, TelegramConnection, User
from app.quotations import approval_sync, pdf_review
from app.quotations.interaction import QuoteApprovalDelivery
from app.quotations.pdf_review import QuotationPdfToken
from app.telegram.client import TelegramDeliveryUnknownError


@pytest.mark.parametrize("approved,expected", [
    (True, "✅ Manager đã phê duyệt báo giá S00097 trên Odoo."),
    (False, "❌ Manager đã từ chối duyệt báo giá S00097 trên Odoo."),
])
def test_direct_odoo_decision_notifies_sale_once(monkeypatch, approved, expected):
    sf = sessionmaker(bind=create_engine("sqlite://"))
    Base.metadata.create_all(sf.kw["bind"])
    row = QuotationPdfToken(
        token="a" * 24, role="sale", user_id=1, tenant="tenant", database="db",
        chat_id=123, telegram_binding_id="binding", order_id=97,
        order_name="S00097", company_id=3, order_version="v1",
        message_id=44, active=1, created_at=100,
    )
    with sf() as db:
        db.add(User(id=1, tenant="tenant", database="db", odoo_uid=5,
                    login="sale", name="Sale"))
        db.add(TelegramConnection(user_id=1, telegram_user_id=123,
                                  private_chat_id=123, binding_id="binding",
                                  status="connected"))
        db.add(row)
        db.add(QuotationApprovalReview(
            key=approval_sync._review_key(row), digest="digest",
            operation_id="op", requester_id=1, created_at=100,
            verified=1,
        ))
        db.commit()
    state = {"status": "approved" if approved else "rejected", "entries": [{
        "id": 55, "rule_id": [14, "Step 1"], "approved": approved,
        "user_id": [11, "Manager"],
    }]}
    adapter = Mock()
    adapter.inspect.return_value = state
    monkeypatch.setattr(approval_sync, "QuotationApproval", lambda *args: adapter)
    monkeypatch.setattr(approval_sync, "_read_order_for_token", lambda *args: {
        "id": 97, "name": "S00097", "state": "draft", "write_date": "v1",
    })

    @contextmanager
    def context_factory(request, user_id, scope):
        yield SimpleNamespace(user=SimpleNamespace(odoo_uid=5, name="Sale"),
                              service=SimpleNamespace(client=Mock()), secret="mock")

    telegram = Mock()
    telegram.send_message.return_value = {"message_id": 80}
    settings = SimpleNamespace(TELEGRAM_BOT_TOKEN="mock")
    for _ in range(2):
        approval_sync.reconcile_once(settings, sf, telegram_client=telegram,
                                     context_factory=context_factory)
    telegram.send_message.assert_called_once_with(123, expected)
    with sf() as db:
        assert db.query(QuotationPdfToken).filter_by(role="sync", message_id=80).count() == 1


def test_unknown_delivery_is_not_retried_blindly(monkeypatch):
    sf = sessionmaker(bind=create_engine("sqlite://"))
    Base.metadata.create_all(sf.kw["bind"])
    row = QuotationPdfToken(token="b" * 24, role="sale", user_id=1,
                            tenant="tenant", database="db", chat_id=123,
                            telegram_binding_id="binding", order_id=97,
                            order_name="S00097", company_id=3,
                            order_version="v1", message_id=44, active=1,
                            created_at=100)
    with sf() as db:
        db.add(User(id=1, tenant="tenant", database="db", odoo_uid=5,
                    login="sale", name="Sale"))
        db.add(TelegramConnection(user_id=1, telegram_user_id=123,
                                  private_chat_id=123, binding_id="binding",
                                  status="connected"))
        db.add(row)
        db.add(QuotationApprovalReview(key=approval_sync._review_key(row),
                    digest="digest", operation_id="op", requester_id=1,
                    created_at=100, verified=1))
        db.commit()
    adapter = Mock()
    adapter.inspect.return_value = {"status": "approved", "entries": [{
        "id": 55, "rule_id": [14, "Step 1"], "approved": True,
        "user_id": [11, "Manager"],
    }]}
    monkeypatch.setattr(approval_sync, "QuotationApproval", lambda *args: adapter)
    monkeypatch.setattr(approval_sync, "_read_order_for_token", lambda *args: {
        "id": 97, "state": "draft", "write_date": "v1",
    })

    @contextmanager
    def context_factory(request, user_id, scope):
        yield SimpleNamespace(user=SimpleNamespace(odoo_uid=5, name="Sale"),
                              service=SimpleNamespace(client=Mock()), secret="mock")

    telegram = Mock()
    telegram.send_message.side_effect = TelegramDeliveryUnknownError("timeout")
    settings = SimpleNamespace(TELEGRAM_BOT_TOKEN="mock")
    for _ in range(2):
        approval_sync.reconcile_once(settings, sf, telegram_client=telegram,
                                     context_factory=context_factory)
    telegram.send_message.assert_called_once()
    with sf() as db:
        assert db.query(QuotationPdfToken).filter_by(role="sync", message_id=None).count() == 1


def test_manual_odoo_confirm_with_state_and_write_date_change_notifies_once(monkeypatch):
    sf = sessionmaker(bind=create_engine("sqlite://"))
    Base.metadata.create_all(sf.kw["bind"])
    sale_row = QuotationPdfToken(
        token="c" * 24, role="sale", user_id=1, tenant="tenant", database="db",
        chat_id=123, telegram_binding_id="binding", order_id=157,
        order_name="S00157", company_id=3, order_version="v2:oldhash",
        message_id=44, active=1, created_at=100,
    )
    approver_row = QuotationPdfToken(
        token="d" * 24, role="approver", user_id=2, tenant="tenant", database="db",
        chat_id=456, telegram_binding_id="binding-2", order_id=157,
        order_name="S00157", company_id=3, order_version="v2:oldhash",
        message_id=45, active=1, created_at=101,
    )
    with sf() as db:
        db.add(User(id=1, tenant="tenant", database="db", odoo_uid=5,
                    login="sale", name="Sale"))
        db.add(TelegramConnection(user_id=1, telegram_user_id=123,
                                  private_chat_id=123, binding_id="binding",
                                  status="connected"))
        db.add(sale_row)
        db.add(approver_row)
        db.add(QuotationApprovalReview(
            key=approval_sync._review_key(sale_row), digest="digest",
            operation_id="op", requester_id=1, created_at=100, verified=1,
        ))
        db.commit()

    adapter = Mock()
    adapter.inspect.return_value = {
        "status": "approved",
        "entries": [{
            "id": 77, "rule_id": [14, "Step 1"], "approved": True,
            "user_id": [11, "Boss"],
        }],
    }
    monkeypatch.setattr(approval_sync, "QuotationApproval", lambda *args: adapter)
    monkeypatch.setattr(approval_sync, "_read_order_for_token", lambda *args: {
        "id": 157, "name": "S00157", "state": "sale", "write_date": "2026-12-08 04:00:00",
    })

    @contextmanager
    def context_factory(request, user_id, scope):
        yield SimpleNamespace(user=SimpleNamespace(odoo_uid=5, name="Sale"),
                              service=SimpleNamespace(client=Mock()), secret="mock")

    telegram = Mock()
    telegram.send_message.return_value = {"message_id": 91}
    settings = SimpleNamespace(TELEGRAM_BOT_TOKEN="mock")
    for _ in range(2):
        approval_sync.reconcile_once(settings, sf, telegram_client=telegram,
                                     context_factory=context_factory)

    telegram.send_message.assert_called_once_with(
        123, "✅ Boss đã phê duyệt và xác nhận báo giá S00157 thành đơn bán hàng trên Odoo."
    )
    with sf() as db:
        refreshed_approver = db.get(QuotationPdfToken, "d" * 24)
        assert refreshed_approver.active == 0


def test_telegram_approved_order_is_not_double_notified_by_sync(monkeypatch):
    sf = sessionmaker(bind=create_engine("sqlite://"))
    Base.metadata.create_all(sf.kw["bind"])
    sale_row = QuotationPdfToken(
        token="e" * 24, role="sale", user_id=1, tenant="tenant", database="db",
        chat_id=123, telegram_binding_id="binding", order_id=158,
        order_name="S00158", company_id=3, order_version="v2:hash",
        message_id=44, active=1, created_at=100,
    )
    with sf() as db:
        db.add(User(id=1, tenant="tenant", database="db", odoo_uid=5,
                    login="sale", name="Sale"))
        db.add(TelegramConnection(user_id=1, telegram_user_id=123,
                                  private_chat_id=123, binding_id="binding",
                                  status="connected"))
        db.add(sale_row)
        db.add(QuotationApprovalReview(
            key=approval_sync._review_key(sale_row), digest="digest",
            operation_id="op", requester_id=1, created_at=100, verified=1,
        ))
        db.add(QuoteApprovalDelivery(
            token="qap_done", pdf_token="f" * 24, rule_id=14,
            approver_user_id=11, order_id=158, company_id=3, version="v2:hash",
            chat_id=456, telegram_user_id=456, binding_id="binding-2",
            status="confirmed", created_at=101,
        ))
        db.commit()

    adapter = Mock()
    adapter.inspect.return_value = {
        "status": "approved",
        "entries": [{
            "id": 88, "rule_id": [14, "Step 1"], "approved": True,
            "user_id": [11, "Boss"],
        }],
    }
    monkeypatch.setattr(approval_sync, "QuotationApproval", lambda *args: adapter)
    monkeypatch.setattr(approval_sync, "_read_order_for_token", lambda *args: {
        "id": 158, "name": "S00158", "state": "sale", "write_date": "2026-12-08 04:05:00",
    })

    @contextmanager
    def context_factory(request, user_id, scope):
        yield SimpleNamespace(user=SimpleNamespace(odoo_uid=5, name="Sale"),
                              service=SimpleNamespace(client=Mock()), secret="mock")

    telegram = Mock()
    settings = SimpleNamespace(TELEGRAM_BOT_TOKEN="mock")
    approval_sync.reconcile_once(settings, sf, telegram_client=telegram,
                                 context_factory=context_factory)
    telegram.send_message.assert_not_called()


def test_odoo_web_created_pending_quotation_delivers_pdf_to_approver_once(monkeypatch):
    sf = sessionmaker(bind=create_engine("sqlite://"))
    Base.metadata.create_all(sf.kw["bind"])
    with sf() as db:
        db.add(User(id=1, tenant="tenant", database="db", odoo_uid=5,
                    login="sale", name="Sale Web"))
        db.add(User(id=2, tenant="tenant", database="db", odoo_uid=11,
                    login="boss", name="Boss"))
        db.add(TelegramConnection(user_id=1, telegram_user_id=123,
                                  private_chat_id=123, binding_id="b-sale",
                                  status="connected"))
        db.add(TelegramConnection(user_id=2, telegram_user_id=456,
                                  private_chat_id=456, binding_id="b-boss",
                                  status="connected"))
        db.commit()

    order_data = {
        "id": 201,
        "name": "S00201",
        "state": "draft",
        "company_id": [3, "Công ty A"],
        "partner_id": [9, "Pagani"],
        "amount_total": 1000000.0,
        "currency_id": [1, "VND"],
        "write_date": "2026-12-08 05:00:00",
        "lines": [{"id": 1, "write_date": "2026-12-08 05:00:00", "product_id": [7, "ET800"],
                   "name": "ET800", "product_uom_qty": 2.0, "price_unit": 500000.0}],
    }
    state = {
        "status": "pending",
        "rules": [{"id": 14, "notification_order": 1, "approver_ids": [11], "can_validate": True}],
        "entries": [],
        "requests": [{"id": 99, "rule_id": [14, "Step 1"], "res_id": 201}],
    }
    adapter = Mock()
    adapter.inspect.return_value = state
    adapter.call.return_value = [{"id": 11, "name": "Boss"}]
    monkeypatch.setattr(approval_sync, "QuotationApproval", lambda *args: adapter)
    monkeypatch.setattr(approval_sync, "_read_order_for_token", lambda *args: order_data)
    monkeypatch.setattr(approval_sync, "commercial_snapshot", lambda *args: "snap-201")
    monkeypatch.setattr(pdf_review, "_can_receive_approval", lambda *args: True)
    monkeypatch.setattr(pdf_review, "render_quotation_pdf", lambda *args: ("S00201.pdf", b"%PDF-1.4 mock"))

    def fake_ctx_call(model, method, args, kwargs=None):
        if model == "studio.approval.rule":
            return [{"id": 14}]
        if model == "studio.approval.request":
            return [{"id": 99, "res_id": 201, "rule_id": [14, "Step 1"]}]
        if model == "sale.order":
            return [{
                "id": 201, "name": "S00201", "state": "draft",
                "company_id": [3, "Công ty A"],
                "user_id": [5, "Sale Web"],
                "create_uid": [5, "Sale Web"],
                "write_date": "2026-12-08 05:00:00",
            }]
        return []

    @contextmanager
    def context_factory(request, user_id, scope):
        uid = 5 if user_id == 1 else 11
        name = "Sale Web" if user_id == 1 else "Boss"
        yield SimpleNamespace(
            user=SimpleNamespace(id=user_id, tenant="tenant", database="db", odoo_uid=uid, name=name),
            service=SimpleNamespace(client=Mock()),
            secret="mock",
            default_company_id=3,
            session_factory=sf,
            call=fake_ctx_call,
        )

    telegram = Mock()
    telegram.send_document.return_value = {"message_id": 501}
    settings = SimpleNamespace(
        TELEGRAM_BOT_TOKEN="mock",
        ENABLE_QUOTATION_APPROVAL_FLOW=True,
    )

    for _ in range(2):
        approval_sync.reconcile_odoo_pending_approvals(
            settings, sf, telegram_client=telegram, context_factory=context_factory,
        )

    telegram.send_document.assert_called_once()
    call_args = telegram.send_document.call_args
    assert call_args[0][0] == 456
    assert call_args[0][1] == "S00201.pdf"
    assert "S00201" in call_args[1]["caption"]
    assert call_args[1]["inline_keyboard"][0][0]["text"] == "Phê duyệt"
    assert call_args[1]["inline_keyboard"][0][1]["text"] == "Yêu cầu chỉnh sửa"
    with sf() as db:
        assert db.query(QuotationPdfToken).filter_by(role="approver", order_id=201, user_id=2, active=1).count() == 1
        assert db.query(QuotationPdfToken).filter_by(role="sale", order_id=201, user_id=1).count() == 1
        assert db.query(QuotationApprovalReview).count() == 1


def test_manual_odoo_approval_notifies_approver_when_creator_has_no_telegram(monkeypatch):
    sf = sessionmaker(bind=create_engine("sqlite://"))
    Base.metadata.create_all(sf.kw["bind"])
    approver_row = QuotationPdfToken(
        token="g" * 24, role="approver", user_id=2, tenant="tenant", database="db",
        chat_id=456, telegram_binding_id="b-boss", order_id=154,
        order_name="S00155", company_id=3, order_version="v2:hash",
        message_id=1583, active=1, created_at=100,
    )
    with sf() as db:
        db.add(User(id=2, tenant="tenant", database="db", odoo_uid=27,
                    login="boss", name="Boss"))
        db.add(TelegramConnection(user_id=2, telegram_user_id=456,
                                  private_chat_id=456, binding_id="b-boss",
                                  status="connected"))
        db.add(approver_row)
        db.commit()

    adapter = Mock()
    adapter.inspect.return_value = {
        "status": "approved",
        "entries": [{
            "id": 98, "rule_id": [14, "Step 1"], "approved": True,
            "user_id": [27, "Boss"],
        }],
    }
    monkeypatch.setattr(approval_sync, "QuotationApproval", lambda *args: adapter)
    monkeypatch.setattr(approval_sync, "_read_order_for_token", lambda *args: {
        "id": 154, "name": "S00155", "state": "sale", "write_date": "2026-12-08 03:37:33",
    })

    @contextmanager
    def context_factory(request, user_id, scope):
        yield SimpleNamespace(user=SimpleNamespace(odoo_uid=27, name="Boss"),
                              service=SimpleNamespace(client=Mock()), secret="mock")

    telegram = Mock()
    telegram.send_message.return_value = {"message_id": 1600}
    settings = SimpleNamespace(TELEGRAM_BOT_TOKEN="mock")
    for _ in range(2):
        approval_sync.reconcile_once(settings, sf, telegram_client=telegram,
                                     context_factory=context_factory)

    telegram.send_message.assert_called_once_with(
        456, "✅ Boss đã phê duyệt và xác nhận báo giá S00155 thành đơn bán hàng trên Odoo."
    )
    with sf() as db:
        assert db.get(QuotationPdfToken, "g" * 24).active == 0


def test_decide_approval_pdf_timeout_returns_retry_button_and_recovers(monkeypatch):
    import time
    from app.odoo.client import OdooNetworkError

    sf = sessionmaker(bind=create_engine("sqlite://"))
    Base.metadata.create_all(sf.kw["bind"])
    approver_token = "a1b2c3d4" * 3
    with sf() as db:
        db.add(User(id=2, tenant="tenant", database="db", odoo_uid=27, login="boss", name="Boss", active=True))
        db.add(TelegramConnection(user_id=2, telegram_user_id=456, private_chat_id=456,
                                  binding_id="b-boss", status="connected"))
        db.add(QuotationPdfToken(
            token=approver_token, role="approver", user_id=2, tenant="tenant", database="db",
            chat_id=456, telegram_binding_id="b-boss", order_id=177, order_name="S00178",
            company_id=1, order_version="v2:hash177", message_id=1670, active=1, created_at=time.time(),
        ))
        db.commit()

    order = {"id": 177, "name": "S00178", "state": "draft", "company_id": [1, "Cty"], "write_date": "v2:hash177"}
    adapter = Mock()
    adapter.inspect.return_value = {
        "status": "pending",
        "rules": [{"id": 14, "can_validate": True}],
        "entries": [],
        "requests": [{"id": 181, "rule_id": [14, "Step 1"], "res_id": 177}],
    }
    adapter.decide.side_effect = OdooNetworkError("Network error during Odoo call: timed out")
    monkeypatch.setattr(pdf_review, "_read_order_for_token", lambda *a, **k: order)
    monkeypatch.setattr(pdf_review, "_order_version", lambda o: "v2:hash177")
    monkeypatch.setattr(pdf_review, "QuotationApproval", lambda *a: adapter)
    monkeypatch.setattr("app.business.quotation_approval.require_review", lambda *a: None)

    request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(
        settings=SimpleNamespace(TELEGRAM_BOT_TOKEN="tok"), session_factory=sf,
    )))
    ctx = SimpleNamespace(
        user=SimpleNamespace(id=2, tenant="tenant", database="db", odoo_uid=27, name="Boss"),
        service=SimpleNamespace(client=Mock()),
        secret="sec",
        default_company_id=1,
        session_factory=sf,
    )
    scope = pdf_review.TelegramScope(telegram_user_id=456, chat_id=456, telegram_binding_id="b-boss")

    first = pdf_review.decide_approval_pdf(request, ctx, 2, scope, token=approver_token)
    assert first["status"] == "in_progress"
    assert first["retry_button"] == {"text": "Kiểm tra & hoàn tất duyệt", "callback_data": f"qgrant:{approver_token}"}

    # Simulate waiting >30s then clicking the retry button when Odoo succeeded cleanly on retry/reconcile.
    with sf() as db:
        db.query(QuoteApprovalDelivery).update({"created_at": 1.0})
        db.commit()
    adapter.decide.side_effect = None
    adapter.decide.return_value = {
        "status": "approved",
        "rules": [{"id": 14, "can_validate": True}],
        "entries": [{"id": 99, "rule_id": [14, "Step 1"], "approved": True, "user_id": [27, "Boss"]}],
        "requests": [],
    }
    monkeypatch.setattr(pdf_review, "_approval_progress", lambda *a, **k: {
        "status": "approved", "message": "Báo giá S00178 đã được phê duyệt và chuyển thành đơn bán hàng."
    })
    second = pdf_review.decide_approval_pdf(request, ctx, 2, scope, token=approver_token)
    assert second["status"] == "approved"
    with sf() as db:
        assert db.get(QuotationPdfToken, approver_token).active == 0

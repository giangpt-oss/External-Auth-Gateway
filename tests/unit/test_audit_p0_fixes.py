"""Regression tests for P0/P1 audit fixes in Auth Gateway."""
from __future__ import annotations

import json
import time
from types import SimpleNamespace
from unittest.mock import Mock

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.db import Base
from app.models import TelegramConnection, TelegramResult, TelegramUpdate, User
from app.quotations.pdf_review import QuotationPdfToken
from app.telegram.client import normalize_agent_response
from app.telegram.results import attach_source, remember
from app.telegram.service import TelegramService
from app.telegram.worker import TelegramAIWorker


def _in_memory_sf():
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    return sessionmaker(bind=engine)


def test_normalize_agent_response_accepts_approval_retry_button():
    payload = {
        "request_id": "tg-100",
        "messages": ["Chưa xác minh được quyết định duyệt trên Odoo: timed out."],
        "inline_buttons": {
            "0": [[{"text": "Kiểm tra & hoàn tất duyệt", "callback_data": f"qgrant:{'a' * 24}"}]]
        },
    }
    normalized = normalize_agent_response(payload)
    assert normalized["inline_buttons"]["0"][0][0]["callback_data"] == f"qgrant:{'a' * 24}"


def test_results_remember_upserts_and_ignores_url_buttons():
    sf = _in_memory_sf()
    chunk = {
        "inline_keyboard": [[
            {"text": "Mở Odoo", "url": "https://erp.test/web"},
            {"text": "Kiểm tra & hoàn tất duyệt", "callback_data": f"qgrant:{'b' * 24}"},
        ]]
    }
    remember(sf, 77, "bind-1", "tg-1", {"message_id": 501}, chunk)
    # Second call on same (chat_id, message_id) must upsert without IntegrityError
    remember(sf, 77, "bind-1", "tg-1-retry", {"message_id": 501}, chunk)
    with sf() as db:
        row = db.get(TelegramResult, (77, 501))
        assert row is not None
        assert row.request_id == "tg-1-retry"
        assert json.loads(row.choices) == {f"qgrant:{'b' * 24}": "b" * 24}


def test_retry_qgrant_callback_succeeds_from_followup_message():
    sf = _in_memory_sf()
    tok = "c" * 24
    with sf() as db:
        u = User(tenant="https://erp.test", database="db", odoo_uid=9, login="boss@test", name="Boss", active=True)
        db.add(u)
        db.flush()
        db.add(TelegramConnection(
            user_id=u.id, telegram_user_id=88, private_chat_id=88,
            binding_id="bind-boss", status="connected",
        ))
        # Original PDF was message_id=400, while retry inline button is on message_id=405
        db.add(QuotationPdfToken(
            token=tok, role="approver", user_id=u.id, tenant="https://erp.test",
            database="db", chat_id=88, message_id=400, telegram_binding_id="bind-boss",
            order_id=170, order_name="S00170", company_id=1, order_version="2026-12-16 10:00:00",
            active=1, created_at=time.time(),
        ))
        db.commit()

    remember(
        sf, 88, "bind-boss", "tg-retry-msg", {"message_id": 405},
        {"inline_keyboard": [[{"text": "Kiểm tra & hoàn tất duyệt", "callback_data": f"qgrant:{tok}"}]]},
    )
    tg_client = SimpleNamespace(
        answer_callback_query=Mock(),
        clear_inline_keyboard=Mock(),
        send_message=Mock(),
    )
    svc = TelegramService(
        session_factory=sf,
        telegram_client=tg_client,
        bot_username="hopita_bot",
        webhook_secret="sec",
        enable_ai_forwarding=True,
    )
    res = svc.ingest_update({
        "update_id": 9001,
        "callback_query": {
            "id": "cb-retry",
            "from": {"id": 88, "is_bot": False},
            "data": f"qgrant:{tok}",
            "message": {"message_id": 405, "chat": {"id": 88, "type": "private"}},
        },
    })
    assert res["status"] == "ok"
    with sf() as db:
        up = db.query(TelegramUpdate).filter_by(update_id=9001).one()
        body = json.loads(up.payload)
        assert body["message"]["text"] == f"/quote_grant {tok}"
        assert body["_verified_event"]["command"] == "quote_grant"


def test_attach_source_populates_reply_to_result_key_when_reply_to_message_id_set():
    sf = _in_memory_sf()
    remember(sf, 88, "bind-1", "tg-source-42", {"message_id": 321}, "Danh sách đơn mua")
    req_payload = {
        "chat_id": 88,
        "telegram_binding_id": "bind-1",
        "reply_to_message_id": 321,
    }
    attach_source(sf, req_payload, {})
    assert req_payload["reply_to_result_key"] == "tg-source-42"

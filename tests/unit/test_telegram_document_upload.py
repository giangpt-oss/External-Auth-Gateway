import base64
import json
from types import SimpleNamespace
from unittest.mock import MagicMock

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.models import Base, TelegramConnection, TelegramUpdate, User
from app.telegram.client import TelegramClient
from app.telegram.service import TelegramService
from app.telegram.worker import TelegramAIWorker


def _setup_worker_db():
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    sf = sessionmaker(bind=engine)
    with sf() as db:
        db.add(User(id=1, tenant="https://odoo.invalid", database="db", odoo_uid=5, login="u1", name="User 1", active=True))
        db.add(TelegramConnection(user_id=1, telegram_user_id=7, private_chat_id=7, binding_id="bind-1", status="connected"))
        db.commit()
    return sf


def test_ingest_accepts_document_without_text():
    sf = _setup_worker_db()
    svc = TelegramService(sf, TelegramClient(""), "testbot", "secret", enable_ai_forwarding=True)
    res = svc.ingest_update({
        "update_id": 9001,
        "message": {
            "message_id": 10,
            "from": {"id": 7, "is_bot": False},
            "chat": {"id": 7, "type": "private"},
            "document": {"file_id": "file_abc", "file_name": "bao_gia_mau.pdf", "mime_type": "application/pdf", "file_size": 1024},
        },
    })
    assert res == {"status": "ok"}
    with sf() as db:
        row = db.query(TelegramUpdate).filter_by(update_id=9001).one()
        assert row.status == "pending"


def test_worker_downloads_supported_document_and_forwards_to_agent(monkeypatch):
    sf = _setup_worker_db()
    tg_client = MagicMock()
    tg_client.download_file.return_value = (b"%PDF-1.4 fake content", "documents/file_1.pdf")
    tg_client.send_message.return_value = {"message_id": 500}
    svc = TelegramService(sf, tg_client, "testbot", "secret", enable_ai_forwarding=True)
    svc.ingest_update({
        "update_id": 9002,
        "message": {
            "message_id": 11,
            "from": {"id": 7, "is_bot": False},
            "chat": {"id": 7, "type": "private"},
            "caption": "Tạo báo giá giống file này nhưng khách hàng Pagani",
            "document": {"file_id": "file_pdf_1", "file_name": "quote_template.pdf", "mime_type": "application/pdf", "file_size": 500},
        },
    })
    captured = {}

    def fake_post(url, json=None, headers=None, timeout=None):
        captured["json"] = json
        resp = MagicMock()
        resp.status_code = 200
        resp.json.return_value = {"request_id": "tg-9002", "messages": ["Đã nhận báo giá mẫu."]}
        return resp

    monkeypatch.setattr("app.telegram.worker.httpx.post", fake_post)
    settings = SimpleNamespace(
        TELEGRAM_BOT_TOKEN="tok",
        AI_AGENT_BASE_URL="http://127.0.0.1:8000",
        GATEWAY_TO_AGENT_SECRET="secret",
    )
    worker = TelegramAIWorker(settings, sf, telegram_client=tg_client)
    with sf() as db:
        row_id = db.query(TelegramUpdate).order_by(TelegramUpdate.id.desc()).first().id
    ok = worker._process_single_update(row_id)
    assert ok is True
    tg_client.download_file.assert_called_once()
    assert captured["json"]["text"] == "Tạo báo giá giống file này nhưng khách hàng Pagani"
    assert len(captured["json"]["uploaded_files"]) == 1
    uf = captured["json"]["uploaded_files"][0]
    assert uf["filename"] == "quote_template.pdf"
    assert base64.b64decode(uf["content_base64"]) == b"%PDF-1.4 fake content"


def test_worker_rejects_unsupported_document_without_calling_agent(monkeypatch):
    sf = _setup_worker_db()
    tg_client = MagicMock()
    svc = TelegramService(sf, tg_client, "testbot", "secret", enable_ai_forwarding=True)
    svc.ingest_update({
        "update_id": 9003,
        "message": {
            "message_id": 12,
            "from": {"id": 7, "is_bot": False},
            "chat": {"id": 7, "type": "private"},
            "document": {"file_id": "file_exe_1", "file_name": "installer.exe", "file_size": 500},
        },
    })
    post_mock = MagicMock()
    monkeypatch.setattr("app.telegram.worker.httpx.post", post_mock)
    settings = SimpleNamespace(
        TELEGRAM_BOT_TOKEN="tok",
        AI_AGENT_BASE_URL="http://127.0.0.1:8000",
        GATEWAY_TO_AGENT_SECRET="secret",
    )
    worker = TelegramAIWorker(settings, sf, telegram_client=tg_client)
    with sf() as db:
        row_id = db.query(TelegramUpdate).order_by(TelegramUpdate.id.desc()).first().id
    ok = worker._process_single_update(row_id)
    assert ok is True
    post_mock.assert_not_called()
    tg_client.send_message.assert_called_once()
    assert "chưa được hỗ trợ" in tg_client.send_message.call_args[0][1]

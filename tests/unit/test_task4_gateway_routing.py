from unittest.mock import MagicMock

import pytest

from app.telegram.service import TelegramService


@pytest.fixture
def mock_telegram_service():
    mock_db_session = MagicMock()
    mock_session_factory = MagicMock()
    mock_session_factory.return_value.__enter__.return_value = mock_db_session

    mock_client = MagicMock()

    service = TelegramService(
        session_factory=mock_session_factory,
        telegram_client=mock_client,
        bot_username="test_bot",
        webhook_secret="test_secret",
        enable_ai_forwarding=True,
    )
    return service, mock_db_session


def test_crm_routing_legacy_search_handled_by_gateway(mock_telegram_service):
    """P0.0a: Mọi lệnh /crm cũ phải bị chặn tại Gateway (status='gateway_command'), không gọi AI hay CRM Odoo."""
    service, db = mock_telegram_service

    for idx, cmd in enumerate([
        "/crm",
        "/crm@test_bot",
        "/CRM Công ty Vinamilk",
        "/crm search Vinamilk",
        "/crm create Khách hàng tiềm năng A | 0901234567",
        "/crm update 42 | 3 | 100000000",
    ], start=101):
        update = {
            "update_id": idx,
            "message": {
                "chat": {"id": 12345, "type": "private"},
                "from": {"id": 12345, "is_bot": False},
                "text": cmd,
            },
        }
        res = service.ingest_update(update)
        assert res["status"] == "ok"
        saved_update = db.add.call_args_list[-1][0][0]
        assert saved_update.status == "gateway_command", f"Lệnh '{cmd}' không được chuyển sang AI."


def test_crm_natural_message_forwarded_to_agent(mock_telegram_service):
    """Câu hội thoại tự nhiên về CRM phải được chuyển sang Agent (status='pending')."""
    service, db = mock_telegram_service
    for idx, text in enumerate([
        "Cho tôi xem các cơ hội đang theo đuổi",
        "Tạo cơ hội máy X",
        "đổi doanh thu thành 120 triệu",
    ], start=201):
        update = {
            "update_id": idx,
            "message": {
                "chat": {"id": 12345, "type": "private"},
                "from": {"id": 12345, "is_bot": False},
                "text": text,
            },
        }
        res = service.ingest_update(update)
        assert res["status"] == "ok"
        saved_update = db.add.call_args_list[-1][0][0]
        assert saved_update.status == "pending"

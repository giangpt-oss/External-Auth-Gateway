from unittest.mock import MagicMock

import pytest

from app.db import init_db
from app.models import OdooCredential, TelegramConnection, User
from app.odoo.client import OdooAccessError, OdooClient
from app.security import encrypt_secret
from app.telegram.client import TelegramClient
from app.telegram.service import TelegramService


@pytest.fixture
def crm_components(temp_db_path, fernet_key):
    engine, session_factory = init_db(f"sqlite:///{temp_db_path}")

    # Create User A
    with session_factory() as db:
        user_a = User(
            tenant="https://test.odoo.com",
            database="test_db",
            odoo_uid=11,
            login="user_a@company.com",
            name="Sales Rep A",
        )
        db.add(user_a)
        db.flush()
        db.add(
            OdooCredential(
                user_id=user_a.id,
                credential_kind="api_key",
                encrypted_secret=encrypt_secret("key_a", fernet_key),
            )
        )
        db.add(
            TelegramConnection(
                user_id=user_a.id,
                telegram_user_id=11111,
                private_chat_id=11111,
                status="connected",
            )
        )

        # Create User B
        user_b = User(
            tenant="https://test.odoo.com",
            database="test_db",
            odoo_uid=22,
            login="user_b@company.com",
            name="Sales Rep B",
        )
        db.add(user_b)
        db.flush()
        db.add(
            OdooCredential(
                user_id=user_b.id,
                credential_kind="api_key",
                encrypted_secret=encrypt_secret("key_b", fernet_key),
            )
        )
        db.add(
            TelegramConnection(
                user_id=user_b.id,
                telegram_user_id=22222,
                private_chat_id=22222,
                status="connected",
            )
        )
        db.commit()

    mock_odoo = MagicMock(spec=OdooClient)
    mock_tele = MagicMock(spec=TelegramClient)

    service = TelegramService(
        session_factory=session_factory,
        telegram_client=mock_tele,
        bot_username="MyOdooBot",
        webhook_secret="secret",
        odoo_client=mock_odoo,
        encryption_key=fernet_key,
        odoo_base_url="https://test.odoo.com",
    )

    yield service, session_factory, mock_odoo, mock_tele
    engine.dispose()


@pytest.mark.parametrize("text", [
    "/crm",
    "/crm@MyOdooBot Vinamilk",
    "/CRM từ khóa",
    "/crm search Vinamilk",
    "/crm create Cơ hội A | 0901234567",
    "/crm update 42 | 3 | 100000000",
])
def test_legacy_crm_commands_rejected_without_odoo_calls(crm_components, text):
    service, _, mock_odoo, mock_tele = crm_components
    update = {
        "update_id": 201 + abs(hash(text)) % 10000,
        "message": {
            "message_id": 1,
            "chat": {"id": 11111, "type": "private"},
            "from": {"id": 11111, "is_bot": False},
            "text": text,
        },
    }
    service.process_update_dict(update)
    mock_odoo.execute.assert_not_called()
    mock_tele.send_message.assert_called_once()
    msg_sent = mock_tele.send_message.call_args[0][1]
    assert "ngừng hỗ trợ" in msg_sent.lower()
    assert "Cho tôi xem các cơ hội đang theo đuổi" in msg_sent

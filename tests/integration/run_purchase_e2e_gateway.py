# ruff: noqa: E402
"""Launch a real Auth_gateway Uvicorn server for isolated dual-app purchase E2E tests.

Only redirects the external Telegram API base URL to the loopback fake Telegram server.
All internal auth, routing, OdooService, BusinessService, PurchaseStudioApproval,
and TelegramAIWorker logic run unmodified against the loopback Stateful Fake Odoo server.
"""
import argparse
import logging
import os
import sys
from contextlib import asynccontextmanager
from pathlib import Path

root_dir = str(Path(__file__).resolve().parent.parent.parent)
if root_dir not in sys.path:
    sys.path.insert(0, root_dir)

import uvicorn
from fastapi import FastAPI

from app.config import Settings
from app.main import create_app
from app.telegram.client import TelegramClient
from app.telegram.worker import TelegramAIWorker

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
_logger = logging.getLogger("PurchaseE2EGateway")


def main() -> None:
    parser = argparse.ArgumentParser(description="Run isolated Auth_gateway for Purchase E2E tests")
    parser.add_argument("--port", type=int, required=True)
    parser.add_argument("--db-url", type=str, required=True)
    parser.add_argument("--agent-url", type=str, required=True)
    parser.add_argument("--tg-mock-url", type=str, required=True)
    args = parser.parse_args()

    # Only redirect the external Telegram API endpoint; zero internal business mocks.
    TelegramClient.API_BASE = args.tg_mock_url.rstrip("/")

    settings = Settings(
        _env_file=None,
        APP_ENV="test",
        DATABASE_URL=args.db_url,
        ENABLE_AI_AGENT_FORWARDING=True,
        AI_AGENT_BASE_URL=args.agent_url,
        GATEWAY_TO_AGENT_SECRET=os.environ["E2E_GW_TO_AGENT_SECRET"],
        AGENT_TO_GATEWAY_SECRET=os.environ["E2E_AGENT_TO_GW_SECRET"],
        TELEGRAM_WEBHOOK_SECRET=os.environ["E2E_WEBHOOK_SECRET"],
        TELEGRAM_BOT_TOKEN=os.environ["E2E_BOT_TOKEN"],
        PUBLIC_BASE_URL=f"http://127.0.0.1:{args.port}",
        SECRET_KEY="purchase_e2e_session_secret_key_32chars!",
        ENCRYPTION_KEY=os.environ["E2E_ENCRYPTION_KEY"],
        ENABLE_BUSINESS_ACTIONS=True,
        ENABLE_BUSINESS_PURCHASES=True,
        ENABLE_QUOTATIONS=True,
        ENABLE_QUOTATION_APPROVAL_FLOW=True,
        DEFAULT_TIMEZONE="Asia/Bangkok",
    )

    app = create_app(settings)
    tg_client = TelegramClient(bot_token=settings.TELEGRAM_BOT_TOKEN)
    worker = TelegramAIWorker(
        settings=settings,
        session_factory=app.state.session_factory,
        telegram_client=tg_client,
    )

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        _logger.info("Starting real TelegramAIWorker...")
        worker.start()
        try:
            yield
        finally:
            _logger.info("Stopping TelegramAIWorker...")
            worker.stop()

    app.router.lifespan_context = lifespan
    uvicorn.run(app, host="127.0.0.1", port=args.port, log_level="warning")


if __name__ == "__main__":
    main()

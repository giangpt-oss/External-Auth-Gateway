import logging
import re
from contextlib import asynccontextmanager
from threading import Lock
from urllib.parse import urlsplit

from fastapi import Depends, FastAPI, status
from fastapi.responses import JSONResponse
from sqlalchemy import text
from sqlalchemy.orm import Session

from app.config import Settings
from app.db import init_db

logger = logging.getLogger(__name__)
_BOT_TOKEN_LOG_RE = re.compile(r"/bot[^/\s]+/")


class _RedactSecretsFilter(logging.Filter):
    """Prevent Telegram bot tokens embedded in Bot API URLs from appearing in logs."""

    def filter(self, record: logging.LogRecord) -> bool:
        if isinstance(record.msg, str) and "/bot" in record.msg:
            record.msg = _BOT_TOKEN_LOG_RE.sub("/bot<REDACTED>/", record.msg)
        if record.args:
            if isinstance(record.args, tuple):
                record.args = tuple(
                    _BOT_TOKEN_LOG_RE.sub("/bot<REDACTED>/", a) if isinstance(a, str) else a
                    for a in record.args
                )
            elif isinstance(record.args, dict):
                record.args = {
                    k: (_BOT_TOKEN_LOG_RE.sub("/bot<REDACTED>/", v) if isinstance(v, str) else v)
                    for k, v in record.args.items()
                }
        return True


def _configure_safe_http_logging() -> None:
    for name in ("httpx", "httpcore"):
        http_logger = logging.getLogger(name)
        if http_logger.level == logging.NOTSET or http_logger.level < logging.WARNING:
            http_logger.setLevel(logging.WARNING)
        if not any(isinstance(f, _RedactSecretsFilter) for f in http_logger.filters):
            http_logger.addFilter(_RedactSecretsFilter())


def create_app(settings: Settings | None = None) -> FastAPI:
    _configure_safe_http_logging()
    if settings is None:
        settings = Settings()

    from app.business import models as business_models  # noqa: F401
    from app.quotations import execution as quotation_execution  # noqa: F401
    from app.quotations import jobs as quotation_jobs  # noqa: F401
    from app.quotations import pdf_review as quotation_pdf_review  # noqa: F401
    from app.reporting import models as reporting_models  # noqa: F401

    engine, session_factory = init_db(settings.DATABASE_URL)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        app.state.settings = settings
        app.state.engine = engine
        app.state.session_factory = session_factory
        if settings.DRIVE_INDEX_ENABLED:
            import httpx
            app.state.drive_http_client = httpx.AsyncClient(http2=True, timeout=30)

        report_worker = None
        quote_worker = None
        quote_execution_worker = None
        approval_sync_worker = None
        quotation_event_sync_worker = None
        workspace_worker = None
        drive_index_worker = None
        if settings.ENABLE_QUOTATIONS and settings.APP_ENV != 'test':
            if settings.ENABLE_QUOTATION_EVENT_SYNC and settings.ENABLE_QUOTATION_APPROVAL_SYNC:
                raise RuntimeError('Chỉ bật một bộ đồng bộ duyệt Odoo để tránh gửi Telegram trùng.')
            from app.quotations.jobs import QuotePreparationWorker
            quote_worker = QuotePreparationWorker(settings, session_factory)
            quote_worker.start()
            from app.quotations.execution import QuoteExecutionWorker
            quote_execution_worker = QuoteExecutionWorker(settings, session_factory)
            quote_execution_worker.start()
            if settings.ENABLE_QUOTATION_APPROVAL_SYNC:
                from app.quotations.approval_sync import ApprovalSyncWorker
                approval_sync_worker = ApprovalSyncWorker(settings, session_factory)
                approval_sync_worker.start()
            if settings.ENABLE_QUOTATION_EVENT_SYNC:
                from app.quotations.event_sync import QuotationEventSyncWorker
                quotation_event_sync_worker = QuotationEventSyncWorker(settings, session_factory)
                quotation_event_sync_worker.start()
        if settings.ENABLE_REPORTING and settings.APP_ENV != "test":
            from app.reporting.worker import ReportWorker
            report_worker = ReportWorker(settings, session_factory)
            report_worker.start()

        if settings.APP_ENV != "test" and settings.WORKSPACE_EMBEDDED_WORKER:
            from app.workspace.worker import WorkspaceWorker
            workspace_worker = WorkspaceWorker(settings, session_factory)
            workspace_worker.start()
            if settings.DRIVE_INDEX_ENABLED:
                drive_index_worker = WorkspaceWorker(
                    settings,
                    session_factory,
                    worker_id="drive-index-worker-1",
                    poll_interval=0.5,
                    background=True,
                )
                drive_index_worker.start()

        scheduler = None
        ai_worker = None
        google_client = None
        odoo_client = None
        poller_stop_event = None
        if settings.APP_ENV != "test":
            from app.calendar.reminders import ReminderService
            from app.google.client import GoogleClient
            from app.google.oauth import GoogleOAuthService
            from app.jobs.scheduler import BackgroundScheduler
            from app.jobs.service import JobService
            from app.odoo.client import OdooClient
            from app.telegram.client import TelegramClient

            redirect_uri = settings.google_redirect_uri
            google_oauth = GoogleOAuthService(
                session_factory=session_factory,
                client_id=settings.GOOGLE_CLIENT_ID,
                client_secret=settings.GOOGLE_CLIENT_SECRET,
                redirect_uri=redirect_uri,
                encryption_key=settings.ENCRYPTION_KEY or "dev_dummy_key_000000000000000000000=",
                allowed_domains=settings.GOOGLE_WORKSPACE_DOMAINS,
            )
            google_client = GoogleClient(google_oauth)
            odoo_client = OdooClient(url=settings.ODOO_URL, db=settings.ODOO_DB)
            tele_client = TelegramClient(bot_token=settings.TELEGRAM_BOT_TOKEN)

            reminder = ReminderService(
                session_factory=session_factory,
                telegram_client=tele_client,
                encryption_key=settings.ENCRYPTION_KEY or "dev_dummy_key_000000000000000000000=",
                odoo_client=odoo_client,
                odoo_base_url=settings.ODOO_URL,
            )
            job_service = JobService(
                session_factory=session_factory,
                google_oauth=google_oauth,
                reminder_service=reminder,
            )
            scheduler = BackgroundScheduler(
                job_service=job_service,
                refresh_interval=settings.REFRESH_JOB_SECONDS,
                reminder_interval=settings.REMINDER_JOB_SECONDS,
            )
            scheduler.start()
            if settings.ENABLE_AI_AGENT_FORWARDING:
                from app.telegram.worker import TelegramAIWorker

                ai_worker = TelegramAIWorker(
                    settings=settings,
                    session_factory=session_factory,
                    telegram_client=tele_client,
                )
                ai_worker.start()

            # Automatic Telegram poller for development mode
            poller_stop_event = None
            if (
                settings.APP_ENV == "development"
                and settings.TELEGRAM_BOT_TOKEN
                and "dummy" not in settings.TELEGRAM_BOT_TOKEN
            ):
                import threading

                import httpx

                poller_stop_event = threading.Event()
                from app.telegram.service import create_telegram_service

                tele_svc = create_telegram_service(
                    settings=settings,
                    session_factory=session_factory,
                    telegram_client=tele_client,
                    odoo_client=odoo_client,
                )

                def _poll_worker():
                    offset = None
                    api_url = (
                        f"https://api.telegram.org/bot{settings.TELEGRAM_BOT_TOKEN}/getUpdates"
                    )
                    with httpx.Client(timeout=30.0) as client:
                        while not poller_stop_event.is_set():
                            try:
                                params = {"timeout": 20, "allowed_updates": '["message","edited_message","callback_query"]'}
                                if offset is not None:
                                    params["offset"] = offset
                                resp = client.get(api_url, params=params)
                                if resp.status_code == 200:
                                    data = resp.json()
                                    if data.get("ok"):
                                        updates = data.get("result", [])
                                        for up in updates:
                                            tele_svc.ingest_update(up)
                                            offset = up["update_id"] + 1
                                        if not updates:
                                            poller_stop_event.wait(0.1)
                                else:
                                    logger.warning(
                                        "DevTelegramPoller HTTP %s: %s",
                                        resp.status_code,
                                        resp.text[:300],
                                    )
                                    poller_stop_event.wait(1.5)
                            except httpx.TimeoutException:
                                # Normal long-polling cycle completed without new updates
                                continue
                            except Exception as exc:
                                logger.warning("DevTelegramPoller error: %s", exc)
                                poller_stop_event.wait(1.0)

                p_thread = threading.Thread(
                    target=_poll_worker, daemon=True, name="DevTelegramPoller"
                )
                p_thread.start()

        yield

        if report_worker:
            report_worker.stop()
        if quote_worker:
            quote_worker.stop()
        if quote_execution_worker:
            quote_execution_worker.stop()
        if approval_sync_worker:
            approval_sync_worker.stop()
        if quotation_event_sync_worker:
            quotation_event_sync_worker.stop()
        if drive_index_worker:
            await drive_index_worker.stop()
        if workspace_worker:
            await workspace_worker.stop()
        if settings.DRIVE_INDEX_ENABLED:
            await app.state.drive_http_client.aclose()
        if poller_stop_event:
            poller_stop_event.set()
        if ai_worker:
            ai_worker.stop()
        if scheduler:
            scheduler.stop()
        workspace_service = getattr(app.state, "workspace_service", None)
        if workspace_service is not None:
            workspace_service.close()
        gateway_google_client = getattr(app.state, "google_client", None)
        for client in (gateway_google_client, google_client):
            if client is not None:
                client.close()
                await client.unified_client.close()
        if odoo_client is not None:
            odoo_client.close()
        for client in app.state.odoo_clients.values():
            client.close()
        engine.dispose()

    app = FastAPI(
        title="External Auth Gateway",
        version="0.1.0",
        lifespan=lifespan,
    )

    app.state.settings = settings
    app.state.engine = engine
    app.state.session_factory = session_factory
    app.state.outbound_clients_lock = Lock()
    app.state.odoo_clients = {}

    @app.middleware("http")
    async def verify_browser_origin(request, call_next):
        if request.method in {"POST", "PUT", "PATCH", "DELETE"}:
            origin = request.headers.get("origin")
            try:
                allowed = {
                    (urlsplit(url).scheme, urlsplit(url).netloc)
                    for url in (settings.PUBLIC_BASE_URL, str(request.base_url))
                }
                blocked = bool(origin and (urlsplit(origin).scheme, urlsplit(origin).netloc) not in allowed)
            except ValueError:
                blocked = True
            if blocked or request.headers.get("sec-fetch-site") == "cross-site":
                return JSONResponse(status_code=403, content={"detail": "Nguồn yêu cầu không hợp lệ."})
        return await call_next(request)

    from app.workspace.network_slots import NetworkSlots, network_slots, outbound_user_id

    gateway_slots = NetworkSlots(engine)

    @app.middleware("http")
    async def workspace_network_limits(request, call_next):
        token = network_slots.set(gateway_slots)
        parts = request.url.path.split("/")
        owner = parts[4] if parts[:4] == ["", "internal", "v1", "users"] and len(parts) > 4 else ""
        owner_token = outbound_user_id.set(int(owner) if owner.isascii() and owner.isdecimal() and len(owner) <= 19 else None)
        try:
            return await call_next(request)
        finally:
            outbound_user_id.reset(owner_token)
            network_slots.reset(token)

    def get_db() -> Session:
        db = session_factory()
        try:
            yield db
        finally:
            db.close()

    @app.get("/healthz", status_code=status.HTTP_200_OK)
    def healthz(db: Session = Depends(get_db)):
        try:
            db.execute(text("SELECT 1"))
            db_status = "connected"
        except Exception:
            db_status = "disconnected"
            return JSONResponse(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                content={"status": "error", "database": db_status},
            )
        return {"status": "ok", "database": db_status}

    from pathlib import Path

    from fastapi.staticfiles import StaticFiles

    from app.auth.routes import router as auth_router
    from app.google.routes import router as google_router
    from app.internal.routes import router as internal_router
    from app.portal.routes import router as portal_router
    from app.telegram.routes import router as telegram_router
    from app.workspace.routes import portal_router as workspace_download_router
    from app.workspace.routes import router as workspace_router

    static_dir = Path(__file__).resolve().parent / "portal" / "static"
    if static_dir.exists():
        app.mount("/static", StaticFiles(directory=str(static_dir)), name="static")

    app.include_router(portal_router)
    app.include_router(auth_router)
    app.include_router(google_router)
    app.include_router(telegram_router)
    app.include_router(internal_router)
    from app.quotations.routes import router as quotations_router
    from app.reporting.routes import router as reporting_router

    app.include_router(reporting_router)
    app.include_router(quotations_router)
    from app.business.routes import router as business_router
    app.include_router(business_router)
    from app.business.crm_routes import router as crm_router
    app.include_router(crm_router)
    app.include_router(workspace_router)
    app.include_router(workspace_download_router)

    return app


app = create_app()

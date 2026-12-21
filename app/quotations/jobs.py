"""Durable read-only quotation checks, outside the chat turn deadline."""
import json
import secrets
import threading
import time
from types import SimpleNamespace

from fastapi import HTTPException
from sqlalchemy import Column, Float, Integer, String, Text

from app.models import Base
from app.odoo.client import OdooAccessError, OdooNetworkError, OdooRateLimitError
from app.quotations.service import QuotationService, QuotationValidationError
from app.reporting.context import authenticated_context
from app.reporting.schemas import TelegramScope


_PREPARE_NOTIFY_MESSAGES = {
    'completed': 'Đã kiểm tra nháp báo giá. Bạn có thể mở lại nháp để xem kết quả.',
    'failed': 'Chưa kiểm tra được nháp báo giá. Hãy mở lại nháp và thử kiểm tra lại.',
}


def _safe_prepare_error_message(exc: Exception) -> str:
    if isinstance(exc, OdooAccessError):
        return 'Tài khoản không có quyền kiểm tra báo giá này trên Odoo. Hãy kiểm tra quyền và thử kiểm tra lại.'
    if isinstance(exc, OdooRateLimitError):
        return 'Odoo đang giới hạn tần suất truy vấn. Hãy đợi giây lát rồi mở lại nháp và thử kiểm tra lại.'
    if isinstance(exc, OdooNetworkError):
        return 'Không thể kết nối tới Odoo để kiểm tra nháp báo giá. Hãy mở lại nháp và thử kiểm tra lại.'
    if isinstance(exc, QuotationValidationError):
        return 'Dữ liệu nháp báo giá chưa hợp lệ hoặc chưa đầy đủ. Hãy mở lại nháp và thử kiểm tra lại.'
    if isinstance(exc, HTTPException):
        return 'Phiên hoặc quyền kiểm tra báo giá đã thay đổi. Hãy mở lại nháp và thử kiểm tra lại.'
    return 'Chưa kiểm tra được nháp báo giá. Hãy mở lại nháp và thử kiểm tra lại.'


class QuotePreparationJob(Base):
    __tablename__ = 'quotation_preparation_jobs'
    id = Column(String(70), primary_key=True)
    user_id = Column(Integer, nullable=False, index=True)
    tenant = Column(String(500), nullable=False)
    database = Column(String(250), nullable=False)
    scope_json = Column(Text, nullable=False)
    payload_json = Column(Text, nullable=False)
    status = Column(String(24), nullable=False, default='queued')
    token = Column(String(50), nullable=True)
    lease_until = Column(Float, nullable=False, default=0)
    result_json = Column(Text, nullable=True)
    created_at = Column(Float, nullable=False)
    notified = Column(String(24), nullable=False, default='pending')


def load_result(request, ctx, user_id, scope, job_id):
    with request.app.state.session_factory() as db:
        job = db.query(QuotePreparationJob).filter_by(id=job_id, user_id=user_id).first()
        if not job or time.time() - job.created_at > 1800:
            raise HTTPException(404, 'Lượt kiểm tra không tồn tại hoặc đã quá 30 phút.')
        raw_scope = job.scope_json
        raw_result = job.result_json
        job_tenant = job.tenant
        job_database = job.database
        status = job.status
    try:
        stored_scope = TelegramScope.model_validate_json(raw_scope) if isinstance(raw_scope, str) else None
    except (ValueError, TypeError):
        stored_scope = None
    if stored_scope is None:
        raise HTTPException(403, 'Không thể xác minh phạm vi lượt kiểm tra báo giá.')
    if job_tenant != ctx.user.tenant or job_database != ctx.user.database or stored_scope != scope:
        raise HTTPException(403, 'Lượt kiểm tra thuộc tài khoản/liên kết khác.')
    result = None
    if raw_result is not None and raw_result != '':
        try:
            parsed = json.loads(raw_result)
        except (ValueError, TypeError):
            raise HTTPException(404, 'Dữ liệu kết quả kiểm tra báo giá không hợp lệ; vui lòng kiểm tra lại nháp.') from None
        if not isinstance(parsed, dict):
            raise HTTPException(404, 'Dữ liệu kết quả kiểm tra báo giá không hợp lệ; vui lòng kiểm tra lại nháp.')
        result = parsed
    if result and result.get('metadata'):
        metadata = result.get('metadata')
        payload = result.get('payload')
        if not isinstance(metadata, dict) or not isinstance(metadata.get('models'), dict) or not isinstance(payload, dict):
            raise HTTPException(404, 'Dữ liệu kết quả kiểm tra báo giá không hợp lệ; vui lòng kiểm tra lại nháp.')
        service = QuotationService(ctx.service.client, ctx.user.odoo_uid, ctx.secret)
        service._check_create()
        company_id, _ = service._companies(payload.get('company_id'))
        for model, meta in metadata['models'].items():
            if not isinstance(meta, dict) or not isinstance(meta.get('fields'), dict | list):
                raise HTTPException(404, 'Dữ liệu kết quả kiểm tra báo giá không hợp lệ; vui lòng kiểm tra lại nháp.')
            if not set(meta['fields']).issubset(service._schema(model)):
                raise HTTPException(403, 'Quyền đọc trường đã thay đổi; hãy sửa nháp và kiểm tra lại.')
        if payload.get('partner_id'):
            service._record('res.partner', payload['partner_id'], company_id)
        for line in payload.get('lines', []):
            if isinstance(line, dict) and line.get('product_id'):
                service._record('product.product', line['product_id'], company_id)
    return {'status': status, 'job_id': job_id, 'result': result}


class QuotePreparationWorker:
    def __init__(self, settings, session_factory):
        self.settings, self.sf = settings, session_factory
        self.stop_event = threading.Event()
        self.thread = None
        self.request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(
            settings=settings,
            session_factory=session_factory,
            outbound_clients_lock=threading.Lock(),
            odoo_clients={},
        )))

    def start(self):
        self.thread = threading.Thread(target=self.run, daemon=True, name='QuotePreparationWorker')
        self.thread.start()

    def stop(self):
        self.stop_event.set()
        if self.thread:
            self.thread.join(timeout=5)

    def run(self):
        import logging
        while not self.stop_event.is_set():
            try:
                self.tick()
            except Exception:
                logging.getLogger(__name__).exception('Quotation preparation worker failed')
            self.stop_event.wait(1)

    def tick(self):
        import logging
        now = time.time()
        with self.sf() as db:
            db.query(QuotePreparationJob).filter(QuotePreparationJob.status == 'running', QuotePreparationJob.lease_until < now).update({'status': 'queued', 'token': None}, synchronize_session=False)
            job = db.query(QuotePreparationJob).filter(QuotePreparationJob.status == 'queued', QuotePreparationJob.created_at > now - 1800).order_by(QuotePreparationJob.created_at).first()
            if not job:
                return
            job_id, user_id, tenant, database = job.id, job.user_id, job.tenant, job.database
            raw_scope, raw_payload = job.scope_json, job.payload_json
            token = secrets.token_hex(16)
            changed = db.query(QuotePreparationJob).filter_by(id=job_id, status='queued').update({'status': 'running', 'token': token, 'lease_until': now + 300})
            db.commit()
        if not changed:
            return
        try:
            scope = TelegramScope.model_validate_json(raw_scope)
        except Exception as exc:
            logging.getLogger(__name__).warning('Quote preparation %s invalid scope: %s', job_id, type(exc).__name__)
            result = {'status': 'error', 'message': 'Dữ liệu phạm vi kiểm tra báo giá không hợp lệ. Hãy mở lại nháp và thử kiểm tra lại.'}
            with self.sf() as db:
                db.query(QuotePreparationJob).filter_by(id=job_id, token=token, status='running').update({
                    'status': 'failed',
                    'result_json': json.dumps(result, ensure_ascii=False),
                    'lease_until': 0,
                    'notified': 'blocked',
                })
                db.commit()
            return
        try:
            payload = json.loads(raw_payload)
            if not isinstance(payload, dict):
                raise ValueError('payload must be a JSON object')
        except Exception as exc:
            logging.getLogger(__name__).warning('Quote preparation %s invalid payload: %s', job_id, type(exc).__name__)
            result = {'status': 'error', 'message': 'Dữ liệu nháp báo giá không hợp lệ. Hãy mở lại nháp và thử kiểm tra lại.'}
            with self.sf() as db:
                changed = db.query(QuotePreparationJob).filter_by(id=job_id, token=token, status='running').update({
                    'status': 'failed',
                    'result_json': json.dumps(result, ensure_ascii=False),
                    'lease_until': 0,
                })
                db.commit()
            if changed and self.settings.TELEGRAM_BOT_TOKEN:
                try:
                    self.notify(job_id, user_id, scope)
                except Exception as nexc:
                    logging.getLogger(__name__).warning('Quote preparation notify failed: %s', type(nexc).__name__)
            return
        try:
            with authenticated_context(self.request, user_id, scope) as ctx:
                if ctx.user.tenant != tenant or ctx.user.database != database:
                    raise ValueError('Phạm vi Odoo đã thay đổi.')
                result = QuotationService(ctx.service.client, ctx.user.odoo_uid, ctx.secret).prepare(payload)
                result.pop('values', None)
            status = 'completed'
        except Exception as exc:
            logging.getLogger(__name__).warning('Quote preparation %s failed: %s', job_id, type(exc).__name__)
            result = {'status': 'error', 'message': _safe_prepare_error_message(exc)}
            status = 'failed'
        with self.sf() as db:
            changed = db.query(QuotePreparationJob).filter_by(id=job_id, token=token, status='running').update({'status': status, 'result_json': json.dumps(result, ensure_ascii=False), 'lease_until': 0})
            db.commit()
        if changed and self.settings.TELEGRAM_BOT_TOKEN:
            try:
                self.notify(job_id, user_id, scope)
            except Exception as nexc:
                logging.getLogger(__name__).warning('Quote preparation notify failed: %s', type(nexc).__name__)

    def notify(self, job_id, user_id, scope):
        # At most one notification attempt. An ambiguous send is never replayed.
        with authenticated_context(self.request, user_id, scope) as ctx:
            with self.sf() as db:
                job = db.query(QuotePreparationJob).filter_by(id=job_id, user_id=user_id).first()
                if not job or job.notified != 'pending':
                    return
                try:
                    stored_scope = json.loads(job.scope_json)
                except Exception:
                    stored_scope = None
                if (
                    job.tenant != ctx.user.tenant
                    or job.database != ctx.user.database
                    or stored_scope != scope.model_dump()
                ):
                    db.query(QuotePreparationJob).filter_by(
                        id=job_id, user_id=user_id, notified='pending',
                    ).update({'notified': 'blocked'})
                    db.commit()
                    return
                job_status = job.status
                if job_status not in _PREPARE_NOTIFY_MESSAGES:
                    return
                changed = db.query(QuotePreparationJob).filter_by(
                    id=job_id, user_id=user_id, notified='pending',
                ).update({'notified': 'sending'})
                db.commit()
            if not changed:
                return
            from app.telegram.client import TelegramClient
            try:
                TelegramClient(self.settings.TELEGRAM_BOT_TOKEN).send_message(
                    scope.chat_id,
                    _PREPARE_NOTIFY_MESSAGES[job_status],
                )
                state = 'delivered'
            except Exception:
                state = 'unknown'
            with self.sf() as db:
                db.query(QuotePreparationJob).filter_by(
                    id=job_id, user_id=user_id, notified='sending',
                ).update({'notified': state})
                db.commit()

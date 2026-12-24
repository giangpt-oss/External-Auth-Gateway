"""Confirmed quotation outbox. A claimed write is never automatically replayed."""
import json
import logging
import threading
import time

from sqlalchemy import Column, Float, Integer, String, Text, text

from app.models import ActionOperation, Base
from app.odoo.client import OdooNetworkError
from app.quotations.approval import APPROVAL_LABELS, read_approval_status
from app.quotations.jobs import QuotePreparationWorker
from app.quotations.pdf import render_quotation_pdf
from app.quotations.service import QuotationMissingFields, QuotationService
from app.quotations.tracking import QuotationRecordLink, begin_tracking, record_created
from app.reporting.context import authenticated_context, bound_telegram_user
from app.reporting.schemas import TelegramScope


class QuoteExecutionJob(Base):
    __tablename__ = 'quotation_execution_jobs'
    operation_id = Column(String(64), primary_key=True)
    user_id = Column(Integer, primary_key=True)
    tenant = Column(String(500), nullable=False)
    database = Column(String(250), nullable=False)
    scope_json = Column(Text, nullable=False)
    payload_json = Column(Text, nullable=False)
    status = Column(String(24), nullable=False, default='queued')
    started_at = Column(Float, nullable=True)
    notified = Column(String(24), nullable=False, default='pending')


def error_summary(error):
    lines = [line.strip() for line in str(error).splitlines() if line.strip()]
    return (lines[-1] if lines else 'Không xác định được lỗi.')[:700]


def quotation_failure_message(error, details):
    summary = error_summary(error or 'Chưa xác định được lỗi.')
    legacy_prefix = 'Còn thiếu thông tin:'
    missing = details.get('missing_fields') or []
    if not missing and summary.startswith(legacy_prefix):
        missing = [path.strip() for path in summary[len(legacy_prefix):].split(',') if path.strip()]
    if not missing:
        return f'Trạng thái: Lỗi tạo báo giá.\nLý do: {summary}\nNháp được giữ.'

    defaults = {'partner_id': 'Khách hàng', 'partner_invoice_id': 'Địa chỉ xuất hóa đơn',
                'partner_shipping_id': 'Địa chỉ giao hàng', 'lines': 'Dòng sản phẩm',
                'product_id': 'Sản phẩm', 'quantity': 'Số lượng', 'price_unit': 'Đơn giá',
                'tax_ids': 'Thuế', 'uom_id': 'Đơn vị tính'}
    labels = details.get('field_labels') or {}
    fields = []
    for path in missing:
        parts = path.split('.')
        field = parts[-1]
        label = labels.get(path)
        if not label or label.casefold() == field.casefold():
            label = defaults.get(field, 'Trường bắt buộc trên báo giá')
        prefix = f'Dòng {int(parts[1]) + 1}: ' if len(parts) > 2 and parts[0] == 'lines' and parts[1].isdigit() else ''
        fields.append(prefix + label)
    instruction = ('Bạn gửi giá trị cho các trường trên, tôi sẽ tiếp tục từ nháp đã lưu.'
                   if details.get('missing_fields') else 'Nháp được giữ.')
    return 'Odoo cần bổ sung thông tin để tạo báo giá:\n• ' + '\n• '.join(dict.fromkeys(fields)) + '\n' + instruction


def result_text(result):
    name = result.get('name') or str(result.get('id', 'chưa có mã'))
    state = result.get('state') or 'chưa xác định'
    labels = {'draft': 'Báo giá nháp', 'sent': 'Đã gửi tới khách hàng (trạng thái Odoo)', 'sale': 'Đơn bán đã xác nhận', 'cancel': 'Đã hủy', 'done': 'Đã khóa/hoàn tất'}
    message = f"Báo giá {name}\nTrạng thái: {labels.get(state, state)}.\nĐã tạo trên Odoo."
    if result.get('amount_total') is not None:
        currency = result.get('currency_id') or []
        label = currency[1] if isinstance(currency, list) and len(currency) > 1 else ''
        message += f"\nTổng tiền: {result['amount_total']} {label}."
    if result.get('reconciliation_status') == 'mismatch' and result.get('reconciliation_diffs'):
        from app.quotations.reconciliation import format_reconciliation_diff
        message += '\n' + format_reconciliation_diff(result['reconciliation_diffs'])
    elif result.get('reconciliation_status') == 'check_pending':
        message += '\nChưa đọc lại được báo giá từ Odoo để đối chiếu. Đã tạm khóa gửi duyệt.'
    elif result.get('verification') == 'check_required':
        message += '\nCần kiểm tra chênh lệch với bản xem trước trước khi sử dụng.'
    if result.get('approval'):
        message += '\nDuyệt nội bộ: ' + APPROVAL_LABELS.get(result['approval'].get('status'), APPROVAL_LABELS['unknown']) + '.'
    if result.get('url'):
        message += '\n' + result['url']
    return message


class _ExecutionInconsistentError(Exception):
    """Raised when ActionOperation or QuotationRecordLink becomes ineligible before RPC write."""


class QuoteExecutionWorker(QuotePreparationWorker):
    @staticmethod
    def _is_eligible_for_execution(db, user_id, op_id) -> bool:
        op = db.query(ActionOperation).filter_by(user_id=user_id, operation_id=op_id).first()
        if not op or op.action != 'sales.quotation.create' or op.status != 'in_progress':
            return False
        link = db.get(QuotationRecordLink, (user_id, op_id))
        if link is not None and link.order_id is not None:
            return False
        return True

    def _stage(self, user_id, op_id, stage) -> bool:
        logging.getLogger(__name__).info('Quote operation %s stage=%s', op_id, stage)
        with self.sf() as db:
            updated = db.query(ActionOperation).filter_by(
                user_id=user_id,
                operation_id=op_id,
                action='sales.quotation.create',
                status='in_progress',
            ).update({'error_message': 'stage: ' + stage}, synchronize_session=False)
            db.commit()
            return updated == 1

    def _heartbeat(self, user_id, op_id, stop):
        while not stop.wait(20):
            with self.sf() as db:
                db.query(QuoteExecutionJob).filter_by(user_id=user_id, operation_id=op_id, status='executing').update(
                    {'started_at': time.time()})
                db.commit()

    def _safe_notify_pending(self):
        try:
            self.notify_pending()
        except Exception as exc:
            logging.getLogger(__name__).warning('Quote notify_pending failed: %s', type(exc).__name__)

    def notify_pending(self):
        """Recover terminal results persisted before a crash, without replaying writes."""
        if not self.settings.TELEGRAM_BOT_TOKEN:
            return
        with self.sf() as db:
            job = db.query(QuoteExecutionJob).filter(QuoteExecutionJob.notified == 'pending',
                QuoteExecutionJob.status.in_(['completed', 'failed', 'unknown_result'])).first()
            if not job:
                return
            op_id, user_id = job.operation_id, job.user_id
            tenant, database = job.tenant, job.database
            raw_scope = job.scope_json
            claimed = bool(db.query(QuoteExecutionJob).filter_by(
                operation_id=op_id, user_id=user_id, notified='pending',
            ).update({'notified': 'sending'}))
            db.commit()
        if not claimed:
            return
        send_started = False
        try:
            scope = TelegramScope.model_validate_json(raw_scope)
            with self.sf() as db:
                operation = db.query(ActionOperation).filter_by(operation_id=op_id, user_id=user_id).first()
                if not operation:
                    raise ValueError('Thiếu bản ghi ActionOperation.')
                result = None
                if operation.status == 'completed':
                    parsed_result = json.loads(operation.result_json) if operation.result_json else None
                    if not isinstance(parsed_result, dict) or not isinstance(parsed_result.get('result'), dict):
                        raise ValueError('Dữ liệu kết quả báo giá không hợp lệ.')
                    result = parsed_result['result']
                    message = result_text(result)
                elif operation.status == 'unknown_result':
                    message = 'Trạng thái: Chưa rõ kết quả tạo báo giá. Không tự tạo lại; bạn có thể hỏi tiến độ để đối soát.'
                else:
                    parsed_err = json.loads(operation.result_json) if operation.result_json else {}
                    details = (parsed_err.get('result') or {}) if isinstance(parsed_err, dict) else {}
                    message = quotation_failure_message(operation.error_message, details)
            with authenticated_context(self.request, user_id, scope) as ctx:
                if ctx.user.tenant != tenant or ctx.user.database != database:
                    raise ValueError('Tài khoản Odoo đã thay đổi.')
                from app.telegram.client import TelegramClient
                client = TelegramClient(self.settings.TELEGRAM_BOT_TOKEN)
                document = None
                if result is not None:
                    logging.getLogger(__name__).info('Quote operation %s stage=pdf_readback', op_id)
                    saved_rec_status = result.get('reconciliation_status')
                    saved_rec_diffs = result.get('reconciliation_diffs') or []
                    result = QuotationService(ctx.service.client, ctx.user.odoo_uid, ctx.secret)._readback(
                        result['id'], result['company_id'][0])
                    from app.quotations.reconciliation import get_order_reconciliation
                    rec_state = get_order_reconciliation(
                        self.sf, tenant=tenant, database=database,
                        order_id=result['id'], company_id=result['company_id'][0],
                    )
                    if rec_state:
                        result['reconciliation_status'] = rec_state['status']
                        result['reconciliation_diffs'] = rec_state['diffs']
                        if rec_state['status'] in ('mismatch', 'check_pending'):
                            result['verification'] = 'check_required'
                    elif saved_rec_status:
                        result['reconciliation_status'] = saved_rec_status
                        result['reconciliation_diffs'] = saved_rec_diffs
                        if saved_rec_status in ('mismatch', 'check_pending'):
                            result['verification'] = 'check_required'
                    if getattr(self.settings, 'ENABLE_QUOTATION_APPROVAL_FLOW', False):
                        try:
                            result['approval'] = read_approval_status(ctx, result)
                        except Exception as exc:
                            result['approval'] = {'status': 'unknown'}
                            logging.getLogger(__name__).warning('Quote approval status unavailable: %s', type(exc).__name__)
                        message = result_text(result)
                    elif result.get('reconciliation_status') in ('mismatch', 'check_pending'):
                        message = result_text(result)
                    try:
                        logging.getLogger(__name__).info('Quote operation %s stage=pdf_render', op_id)
                        document = render_quotation_pdf(ctx, result)
                    except Exception as exc:
                        logging.getLogger(__name__).warning('Quote PDF unavailable: %s', type(exc).__name__)
                        message += '\nChưa lấy được file PDF. Báo giá vẫn đã lưu; nhắn “Gửi lại PDF” để thử xuất và gửi lại đúng bản ghi này.'
                with self.sf() as db:
                    recipient = bound_telegram_user(db, user_id, scope)
                    if recipient.tenant != tenant or recipient.database != database:
                        raise ValueError('Tài khoản Odoo đã thay đổi.')
                send_started = True
                logging.getLogger(__name__).info('Quote operation %s stage=telegram_dispatch', op_id)
                if document:
                    from app.quotations.pdf_review import issue_sale_pdf_token, mark_pdf_token_delivered, sale_pdf_keyboard

                    filename, content = document
                    keyboard = None
                    if result and result.get('state') == 'draft' and result.get('id') and result.get('company_id'):
                        can_req = bool(
                            getattr(self.settings, 'ENABLE_QUOTATION_APPROVAL_FLOW', False)
                            and (result.get('approval') or {}).get('status') not in ('pending', 'approved')
                            and result.get('reconciliation_status') not in ('mismatch', 'check_pending')
                        )
                        order_for_token = dict(result)
                        if not order_for_token.get('write_date'):
                            try:
                                rows = ctx.call(
                                    'sale.order',
                                    'read',
                                    [[result['id']]],
                                    {'fields': ['write_date']},
                                )
                                if rows and rows[0].get('write_date'):
                                    order_for_token['write_date'] = rows[0]['write_date']
                            except Exception:
                                pass
                        pdf_token = issue_sale_pdf_token(
                            self.sf,
                            user_id=user_id,
                            tenant=tenant,
                            database=database,
                            scope=scope,
                            order=order_for_token,
                            company_id=result['company_id'][0],
                        )
                        keyboard = sale_pdf_keyboard(
                            pdf_token,
                            can_request_approval=can_req,
                            reconciliation_status=result.get('reconciliation_status'),
                            order_url=result.get('url'),
                        )
                    sent = client.send_document(
                        scope.chat_id,
                        filename,
                        content,
                        caption=message,
                        content_type='application/pdf',
                        inline_keyboard=keyboard,
                    )
                    if keyboard:
                        mark_pdf_token_delivered(self.sf, pdf_token, sent)
                else:
                    fallback_kb = None
                    if result and result.get('state') == 'draft' and result.get('id') and result.get('company_id') and result.get('reconciliation_status') in ('mismatch', 'check_pending'):
                        from app.quotations.pdf_review import issue_sale_pdf_token, mark_pdf_token_delivered, sale_pdf_keyboard
                        pdf_token = issue_sale_pdf_token(
                            self.sf, user_id=user_id, tenant=tenant, database=database,
                            scope=scope, order=dict(result), company_id=result['company_id'][0],
                        )
                        fallback_kb = sale_pdf_keyboard(
                            pdf_token, can_request_approval=False,
                            reconciliation_status=result.get('reconciliation_status'),
                            order_url=result.get('url'),
                        )
                    sent = client.send_message(
                        scope.chat_id, message,
                        reply_markup={'inline_keyboard': fallback_kb} if fallback_kb else None,
                    )
                    if fallback_kb:
                        mark_pdf_token_delivered(self.sf, pdf_token, sent)
                logging.getLogger(__name__).info('Quote operation %s stage=telegram_delivered', op_id)
            delivery = 'delivered'
        except Exception as exc:
            # A network failure after dispatch is ambiguous; never blindly resend.
            delivery = 'unknown' if send_started else 'blocked'
            logging.getLogger(__name__).warning('Quote notification %s: %s', delivery, type(exc).__name__)
        with self.sf() as db:
            db.query(QuoteExecutionJob).filter_by(operation_id=op_id, user_id=user_id,
                notified='sending').update({'notified': delivery})
            db.commit()

    def tick(self):
        self._safe_notify_pending()
        claimed = False
        op_id = user_id = tenant = database = raw_scope = raw_payload = None
        with self.sf() as db:
            if db.get_bind().dialect.name == 'sqlite':
                db.execute(text('BEGIN IMMEDIATE'))
            # A crash after claim is ambiguous even when no response was persisted.
            stale = db.query(QuoteExecutionJob).filter(QuoteExecutionJob.status == 'executing', QuoteExecutionJob.started_at < time.time() - 300).all()
            for job in stale:
                job.status = 'unknown_result'
                db.query(ActionOperation).filter_by(
                    user_id=job.user_id, operation_id=job.operation_id,
                    action='sales.quotation.create', status='in_progress',
                ).update({'status': 'unknown_result', 'error_message': 'Worker gián đoạn; cần đối soát, không tự tạo lại.'}, synchronize_session=False)
            queued_jobs = (
                db.query(QuoteExecutionJob)
                .filter_by(status='queued')
                .order_by(QuoteExecutionJob.operation_id)
                .all()
            )
            for job in queued_jobs:
                if not self._is_eligible_for_execution(db, job.user_id, job.operation_id):
                    db.query(QuoteExecutionJob).filter_by(
                        operation_id=job.operation_id, user_id=job.user_id, status='queued',
                    ).update({'status': 'reconcile_required', 'notified': 'blocked'}, synchronize_session=False)
                    logging.getLogger(__name__).warning(
                        'Quote operation %s isolated as reconcile_required before claim', job.operation_id,
                    )
                    continue
                cand_op_id, cand_uid = job.operation_id, job.user_id
                cand_tenant, cand_db = job.tenant, job.database
                cand_scope, cand_payload = job.scope_json, job.payload_json
                job_updated = db.query(QuoteExecutionJob).filter_by(
                    operation_id=cand_op_id, user_id=cand_uid, status='queued',
                ).update({'status': 'executing', 'started_at': time.time()}, synchronize_session=False)
                op_updated = db.query(ActionOperation).filter_by(
                    user_id=cand_uid, operation_id=cand_op_id,
                    action='sales.quotation.create', status='in_progress',
                ).update({'error_message': 'stage: claimed'}, synchronize_session=False)
                if job_updated == 1 and op_updated == 1:
                    op_id, user_id, tenant, database = cand_op_id, cand_uid, cand_tenant, cand_db
                    raw_scope, raw_payload = cand_scope, cand_payload
                    claimed = True
                    break
                db.rollback()
                return
            db.commit()
        if not claimed:
            return
        try:
            scope = TelegramScope.model_validate_json(raw_scope)
        except Exception as exc:
            logging.getLogger(__name__).warning('Quote operation %s invalid scope before RPC: %s', op_id, type(exc).__name__)
            safe_error = 'Dữ liệu phạm vi yêu cầu báo giá không hợp lệ. Vui lòng tạo lại bản xem trước.'
            with self.sf() as db:
                db.query(QuoteExecutionJob).filter_by(operation_id=op_id, user_id=user_id, status='executing').update({
                    'status': 'failed',
                    'notified': 'blocked',
                })
                db.query(ActionOperation).filter_by(
                    user_id=user_id,
                    operation_id=op_id,
                    action='sales.quotation.create',
                    status='in_progress',
                ).update({'status': 'failed', 'result_json': None, 'error_message': safe_error}, synchronize_session=False)
                db.commit()
            return
        try:
            payload = json.loads(raw_payload)
            if not isinstance(payload, dict):
                raise ValueError('payload must be a JSON object')
        except Exception as exc:
            logging.getLogger(__name__).warning('Quote operation %s invalid payload before RPC: %s', op_id, type(exc).__name__)
            safe_error = 'Dữ liệu nháp báo giá không hợp lệ. Vui lòng kiểm tra lại nháp và thử lại.'
            with self.sf() as db:
                db.query(QuoteExecutionJob).filter_by(operation_id=op_id, user_id=user_id, status='executing').update({
                    'status': 'failed',
                })
                db.query(ActionOperation).filter_by(
                    user_id=user_id,
                    operation_id=op_id,
                    action='sales.quotation.create',
                    status='in_progress',
                ).update({'status': 'failed', 'result_json': None, 'error_message': safe_error}, synchronize_session=False)
                db.commit()
            self._safe_notify_pending()
            return
        stop_heartbeat = threading.Event()
        heartbeat = threading.Thread(target=self._heartbeat, args=(user_id, op_id, stop_heartbeat), daemon=True)
        heartbeat.start()
        create_dispatched = False
        last_rpc = None
        aborted_inconsistent = False
        try:
            with authenticated_context(self.request, user_id, scope) as ctx:
                if ctx.user.tenant != tenant or ctx.user.database != database:
                    raise ValueError('Tài khoản Odoo đã thay đổi.')
                begin_tracking(self.sf, user_id, op_id, tenant, database)
                if not self._stage(user_id, op_id, 'preparing_read'):
                    raise _ExecutionInconsistentError('ActionOperation no longer in_progress before preparing_read')
                service = QuotationService(ctx.service.client, ctx.user.odoo_uid, ctx.secret)

                def mark_create_started():
                    nonlocal create_dispatched
                    # Re-verify create permission immediately before RPC write.
                    service._check_create()
                    with self.sf() as db:
                        if db.get_bind().dialect.name == 'sqlite':
                            db.execute(text('BEGIN IMMEDIATE'))
                        link = db.get(QuotationRecordLink, (user_id, op_id))
                        if link is not None and link.order_id is not None:
                            db.rollback()
                            raise _ExecutionInconsistentError('QuotationRecordLink already holds order_id before RPC write')
                        updated = db.query(ActionOperation).filter_by(
                            user_id=user_id,
                            operation_id=op_id,
                            action='sales.quotation.create',
                            status='in_progress',
                        ).update({'error_message': 'stage: create_dispatched'}, synchronize_session=False)
                        if updated != 1:
                            db.rollback()
                            raise _ExecutionInconsistentError('ActionOperation no longer in_progress before create RPC')
                        db.commit()
                    logging.getLogger(__name__).info('Quote operation %s stage=create_dispatched', op_id)
                    create_dispatched = True

                def mark_created(order_id, company_id):
                    logging.getLogger(__name__).info('Quote operation %s stage=id_received order_id=%s', op_id, order_id)
                    record_created(self.sf, user_id, op_id, order_id, company_id)
                    self._stage(user_id, op_id, 'id_saved')

                def record_rpc(model, method):
                    nonlocal last_rpc
                    last_rpc = f'{model}.{method}'

                service.on_rpc_started = record_rpc
                confirmed_preview = payload.pop('_confirmed_preview', None) if isinstance(payload, dict) else None
                confirmed_snapshot = None
                if isinstance(confirmed_preview, dict):
                    from app.quotations.reconciliation import build_snapshot_from_preview, save_confirmed_snapshot
                    confirmed_snapshot = build_snapshot_from_preview(confirmed_preview, payload)
                    save_confirmed_snapshot(self.sf, user_id, op_id, confirmed_snapshot)
                if confirmed_snapshot is not None:
                    result = service.create(op_id, payload,
                        on_created=mark_created, on_create_started=mark_create_started,
                        confirmed_snapshot=confirmed_snapshot)
                else:
                    result = service.create(op_id, payload,
                        on_created=mark_created, on_create_started=mark_create_started)
                from app.quotations.reconciliation import record_reconciliation_result
                rec_status = result.get('reconciliation_status') or 'matched'
                order_ver = None
                if result.get('write_date'):
                    from app.quotations.pdf_review import _order_version
                    try:
                        order_ver = _order_version(result)
                    except Exception:
                        order_ver = str(result.get('write_date'))
                record_reconciliation_result(
                    self.sf, user_id, op_id,
                    status=rec_status,
                    diffs=result.get('reconciliation_diffs') or [],
                    actual_order=result,
                    order_version=order_ver,
                )
                self._stage(user_id, op_id, 'readback_complete')
                result['url'] = tenant.rstrip('/') + f"/web#id={result['id']}&model=sale.order&view_type=form"
            status = 'completed'
            final = {'status': status, 'result': result}
            error = None
        except _ExecutionInconsistentError as exc:
            aborted_inconsistent = True
            logging.getLogger(__name__).warning('Quote operation %s aborted before RPC write: %s', op_id, exc)
        except Exception as exc:
            with self.sf() as db:
                link = db.get(QuotationRecordLink, (user_id, op_id))
                created = bool(link and link.order_id)
            if created:
                from app.quotations.reconciliation import record_reconciliation_result
                record_reconciliation_result(self.sf, user_id, op_id, status='check_pending', diffs=[])
            status = 'unknown_result' if created or (create_dispatched and isinstance(exc, OdooNetworkError)) else 'failed'
            error = error_summary(exc)
            if isinstance(exc, OdooNetworkError) and last_rpc:
                error = f'RPC {last_rpc} failed before response: {error}'
            logging.getLogger(__name__).warning('Quote operation %s failed phase=%s rpc=%s status=%s error_type=%s',
                op_id, 'after_create' if created else 'create' if create_dispatched else 'precreate',
                last_rpc or 'none', status, type(exc).__name__)
            final = {'status': status, 'result': exc.details} if status == 'failed' and isinstance(exc, QuotationMissingFields) else None
        finally:
            stop_heartbeat.set()
            heartbeat.join(timeout=1)
        if aborted_inconsistent:
            with self.sf() as db:
                db.query(QuoteExecutionJob).filter_by(operation_id=op_id, user_id=user_id, status='executing').update({
                    'status': 'reconcile_required',
                    'notified': 'blocked',
                }, synchronize_session=False)
                db.commit()
            return
        with self.sf() as db:
            db.query(QuoteExecutionJob).filter_by(operation_id=op_id, user_id=user_id, status='executing').update({'status': status})
            db.query(ActionOperation).filter_by(
                user_id=user_id,
                operation_id=op_id,
                action='sales.quotation.create',
                status='in_progress',
            ).update({
                'status': status,
                'result_json': json.dumps(final, ensure_ascii=False) if final else None,
                'error_message': error,
            }, synchronize_session=False)
            db.commit()
        self._safe_notify_pending()

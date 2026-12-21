"""Bounded, read-only Odoo event discovery for quotation Telegram notices.

The worker is opt-in. A first scan records a baseline and never replays older
Odoo messages, decisions, or edits. Telegram delivery is tracked separately.
"""
from __future__ import annotations

import hashlib
import html
import json
import logging
import re
import secrets
import time
from html.parser import HTMLParser
from threading import Event, Thread

from sqlalchemy import BigInteger, Column, Float, Integer, String, Text
from sqlalchemy.exc import IntegrityError

from app.models import Base
from app.telegram.client import TelegramDeliveryUnknownError, TelegramError

logger = logging.getLogger(__name__)


class QuotationSyncCheckpoint(Base):
    __tablename__ = 'quotation_sync_checkpoints'

    key = Column(String(64), primary_key=True)
    tenant = Column(String(500), nullable=False)
    database = Column(String(250), nullable=False)
    user_id = Column(Integer, nullable=False)
    order_id = Column(Integer, nullable=False, default=0)
    message_cursor = Column(Integer, nullable=False, default=0)
    entry_cursor = Column(Integer, nullable=False, default=0)
    order_version = Column(String(128), nullable=True)
    snapshot_json = Column(Text, nullable=True)
    initialized_at = Column(Float, nullable=False, default=time.time)


class QuotationSyncNotice(Base):
    __tablename__ = 'quotation_sync_notices'

    key = Column(String(64), primary_key=True)
    recipient_user_id = Column(Integer, nullable=False)
    chat_id = Column(BigInteger, nullable=False)
    tenant = Column(String(500), nullable=True)
    database = Column(String(250), nullable=True)
    order_id = Column(Integer, nullable=True)
    company_id = Column(Integer, nullable=True)
    text = Column(Text, nullable=False)
    keyboard_json = Column(Text, nullable=True)
    preserve_text = Column(Integer, nullable=False, default=0)
    status = Column(String(24), nullable=False, default='pending')
    message_id = Column(Integer, nullable=True)
    attempts = Column(Integer, nullable=False, default=0)
    next_retry_at = Column(Float, nullable=False, default=0)
    created_at = Column(Float, nullable=False, default=time.time)


class QuotationOdooEditRequest(Base):
    __tablename__ = 'quotation_odoo_edit_requests'

    key = Column(String(64), primary_key=True)
    tenant = Column(String(500), nullable=False)
    database = Column(String(250), nullable=False)
    order_id = Column(Integer, nullable=False)
    company_id = Column(Integer, nullable=False)
    creator_user_id = Column(Integer, nullable=False)
    note_id = Column(Integer, nullable=False)
    author_uid = Column(Integer, nullable=False)
    order_version = Column(String(128), nullable=False)
    request_ids_json = Column(Text, nullable=False)
    sale_token = Column(String(32), nullable=False)
    status = Column(String(24), nullable=False, default='pending')
    created_at = Column(Float, nullable=False, default=time.time)


def event_key(*parts) -> str:
    return hashlib.sha256(json.dumps(parts, ensure_ascii=False,
                                     separators=(',', ':')).encode()).hexdigest()[:64]


class _MentionParser(HTMLParser):
    def __init__(self):
        super().__init__()
        self.partner_ids: set[int] = set()
        self.text: list[str] = []

    def handle_starttag(self, tag, attrs):
        if tag in ('p', 'div', 'br', 'li'):
            self.text.append('\n')
        attributes = dict(attrs)
        if (tag == 'a' and attributes.get('data-oe-model') == 'res.partner'
                and 'o_mail_redirect' in (attributes.get('class') or '').split()):
            try:
                partner_id = int(attributes.get('data-oe-id') or 0)
            except (TypeError, ValueError):
                return
            if partner_id > 0:
                self.partner_ids.add(partner_id)

    def handle_data(self, data):
        self.text.append(data)

    def handle_endtag(self, tag):
        if tag in ('p', 'div', 'li'):
            self.text.append('\n')


def note_mentions(message: dict) -> tuple[set[int], str]:
    """Extract only real Odoo mention anchors, never free-text @names."""
    if message.get('model') != 'sale.order' or message.get('message_type') != 'comment':
        return set(), ''
    parser = _MentionParser()
    parser.feed(str(message.get('body') or ''))
    recipients = set(message.get('partner_ids') or [])
    return parser.partner_ids & recipients, html.unescape(''.join(parser.text)).strip()


def explicit_change_request(content: str) -> bool:
    """Only an explicit Odoo note instruction opens the sale edit path."""
    lowered = content.casefold()
    if re.search(r'\b(?:yêu cầu|đề nghị)\s+chỉnh\s+sửa\s*:', lowered):
        return True
    action = re.search(r'\b(?:chỉnh|sửa|đổi)\s+'
                       r'(?:số lượng|đơn giá|sản phẩm|ngày giao|ngày hết hạn|bảng giá)\b',
                       lowered)
    if not action:
        return False
    preceding = lowered[max(0, action.start() - 24):action.start()]
    return not re.search(r'\b(?:không|chưa|đừng)\s+(?:cần\s+)?$', preceding)


def open_odoo_note_edit_request(sf, ctx, sale_pdf, order: dict) -> dict:
    """Withdraw only the verified old Studio request when the creator edits.

    Detection and Telegram notification are read-only on Odoo. The native
    request is closed here, under the creator's own permission, after their
    explicit edit action and before any sale.order write.
    """
    from app.quotations.approval import QuotationApproval
    from app.quotations.pdf_review import (
        QuotationPdfToken, _find_approver_uids, _order_version,
    )
    from app.odoo.client import OdooError

    with sf() as db:
        marker = db.query(QuotationOdooEditRequest).filter_by(
            tenant=ctx.user.tenant, database=ctx.user.database,
            order_id=order['id'], company_id=sale_pdf.company_id,
            creator_user_id=ctx.user.id, sale_token=sale_pdf.token,
            order_version=_order_version(order), status='pending').order_by(
                QuotationOdooEditRequest.created_at.desc()).first()
        external_pdf = None if marker else db.query(QuotationPdfToken).filter_by(
            role='odoo_edit', tenant=ctx.user.tenant, database=ctx.user.database,
            order_id=order['id'], company_id=sale_pdf.company_id,
            user_id=ctx.user.id, order_version=_order_version(order),
            message_id=sale_pdf.message_id).filter(
                QuotationPdfToken.message_id.is_not(None)).first()
        if not marker and not external_pdf:
            return {'status': 'locked', 'message':
                    'Báo giá vẫn chờ duyệt trên Odoo; chưa có yêu cầu chỉnh sửa rõ ràng cho nút này.'}
        expected_ids = set(json.loads(marker.request_ids_json)) if marker else None
        marker_key = marker.key if marker else None
        author_uid = marker.author_uid if marker else None
    creator_m2o = order.get('create_uid')
    creator_uid = (creator_m2o[0] if isinstance(creator_m2o, (list, tuple))
                   and creator_m2o else None)
    if creator_uid != ctx.user.odoo_uid:
        return {'status': 'locked', 'message': 'Nút Chỉnh sửa không thuộc người tạo báo giá trên Odoo.'}
    adapter = QuotationApproval(ctx.service.client, ctx.user.odoo_uid,
                                ctx.secret, sale_pdf.company_id)
    state = adapter.inspect(order['id'])
    if state.get('status') != 'pending' or state.get('entries'):
        return {'status': 'locked', 'message':
                'Vòng duyệt Odoo đã thay đổi; cần kiểm tra trước khi sửa báo giá.'}
    current_ids = {item['id'] for item in state.get('requests') or []
                   if type(item.get('id')) is int}
    if not current_ids or (expected_ids is not None and current_ids != expected_ids):
        return {'status': 'locked', 'message':
                'Yêu cầu duyệt Odoo không còn khớp ghi chú góp ý; chưa sửa báo giá.'}
    if author_uid is not None and author_uid not in _find_approver_uids(adapter, state):
        return {'status': 'locked', 'message':
                'Người ghi yêu cầu chỉnh sửa không còn là người duyệt bước hiện hành.'}
    try:
        if adapter.call('studio.approval.request', 'unlink', [sorted(current_ids)]) is not True:
            return {'status': 'in_progress', 'message':
                    'Odoo chưa xác nhận đóng yêu cầu duyệt cũ; chưa sửa báo giá.'}
    except OdooError:
        # A timeout can occur after unlink. Never repeat this write blindly.
        pass
    after = adapter.inspect(order['id'])
    if after.get('requests') or after.get('status') != 'not_requested':
        return {'status': 'in_progress', 'message':
                'Chưa xác minh được Odoo đã đóng vòng duyệt cũ; chưa sửa báo giá.'}
    if marker_key:
        with sf() as db:
            db.query(QuotationOdooEditRequest).filter_by(
                key=marker_key, status='pending').update({'status': 'opened'})
            db.commit()
    return {'status': 'ready'}


def record_odoo_note_telegram_edit(sf, sale_pdf, order: dict) -> None:
    """Prevent polling from sending the PDF already sent by the edit callback."""
    from types import SimpleNamespace
    from app.quotations.pdf_review import QuotationPdfToken
    with sf() as db:
        marker = db.query(QuotationOdooEditRequest).filter_by(
            tenant=sale_pdf.tenant, database=sale_pdf.database,
            order_id=sale_pdf.order_id, company_id=sale_pdf.company_id,
            creator_user_id=sale_pdf.user_id, sale_token=sale_pdf.token,
            status='opened').first()
        external_pdf = db.query(QuotationPdfToken).filter_by(
            role='odoo_edit', tenant=sale_pdf.tenant,
            database=sale_pdf.database, order_id=sale_pdf.order_id,
            company_id=sale_pdf.company_id, user_id=sale_pdf.user_id,
            order_version=sale_pdf.order_version,
            message_id=sale_pdf.message_id).filter(
                QuotationPdfToken.message_id.is_not(None)).first()
    if marker or external_pdf:
        record_order_baseline(sf, SimpleNamespace(
            tenant=sale_pdf.tenant, database=sale_pdf.database,
            order_id=sale_pdf.order_id, user_id=sale_pdf.user_id), order)


def quotation_snapshot(order: dict) -> dict:
    """Persist the exact values used to prove before/after changes."""
    from app.quotations.optional import OPTIONAL_FIELDS
    header = ('partner_id', 'pricelist_id', 'validity_date', 'payment_term_id',
              'state', *OPTIONAL_FIELDS)
    return {
        'header': {field: order.get(field) for field in header if field in order},
        'lines': {str(line['id']): {field: line.get(field) for field in
                  ('product_id', 'product_uom_qty', 'price_unit')}
                  for line in order.get('lines') or [] if type(line.get('id')) is int},
    }


def quotation_changes(before: dict, after: dict) -> list[tuple[str, object, object]]:
    from app.quotations.optional import OPTIONAL_FIELDS
    labels = {'partner_id': 'Khách hàng', 'pricelist_id': 'Bảng giá',
              'validity_date': 'Ngày hết hạn', 'payment_term_id': 'Điều khoản thanh toán',
              'state': 'Trạng thái', **{key: value[0] for key, value in OPTIONAL_FIELDS.items()}}
    changes = []
    for field, old in before.get('header', {}).items():
        if field in (after.get('header') or {}) and after['header'][field] != old:
            changes.append((labels.get(field, field), old, after['header'][field]))
    old_lines, new_lines = before.get('lines') or {}, after.get('lines') or {}
    for line_id in sorted(set(old_lines) | set(new_lines), key=int):
        old, new = old_lines.get(line_id), new_lines.get(line_id)
        if old is None or new is None:
            changes.append((f'Dòng sản phẩm #{line_id}', old, new))
            continue
        for field, label in [('product_id', 'Sản phẩm'),
                             ('product_uom_qty', 'Số lượng'), ('price_unit', 'Đơn giá')]:
            if old.get(field) != new.get(field):
                changes.append((f'{label} dòng #{line_id}', old.get(field), new.get(field)))
    return changes


def record_order_baseline(sf, row, order: dict) -> None:
    """Snapshot the exact version the sale chose to submit for approval."""
    from app.quotations.pdf_review import _order_version
    key = event_key('quote-edit-checkpoint-v1', row.tenant,
                    row.database, row.order_id)
    version = _order_version(order)
    values = {'order_version': version,
              'snapshot_json': json.dumps(quotation_snapshot(order), ensure_ascii=False)}
    with sf() as db:
        checkpoint = db.get(QuotationSyncCheckpoint, key)
        if checkpoint:
            checkpoint.order_version = version
            checkpoint.snapshot_json = values['snapshot_json']
        else:
            db.add(QuotationSyncCheckpoint(key=key, tenant=row.tenant,
                database=row.database, user_id=row.user_id, order_id=row.order_id,
                message_cursor=0, entry_cursor=0,
                initialized_at=time.time(), **values))
        db.commit()


def queue_notice(sf, key: str, recipient_user_id: int, chat_id: int, text: str,
                 *, tenant: str | None = None, database: str | None = None,
                 order_id: int | None = None, company_id: int | None = None,
                 keyboard: list | None = None, preserve_text: bool = False) -> bool:
    """A unique event/recipient pair can be queued only once."""
    if not text or type(chat_id) is not int or chat_id <= 0:
        return False
    with sf() as db:
        if db.get(QuotationSyncNotice, key):
            return False
        db.add(QuotationSyncNotice(key=key, recipient_user_id=recipient_user_id,
                                   chat_id=chat_id, tenant=tenant, database=database,
                                   order_id=order_id, company_id=company_id,
                                   text=text,
                                   keyboard_json=json.dumps(keyboard, ensure_ascii=False) if keyboard else None,
                                   preserve_text=int(preserve_text), status='pending',
                                   attempts=0, next_retry_at=0))
        try:
            db.commit()
            return True
        except IntegrityError:
            db.rollback()
            return False


def deliver_notices(sf, telegram_client, *, limit: int = 10,
                    now: float | None = None, settings=None) -> int:
    """Retry only definite send failures. Unknown results need human reconciliation."""
    now = time.time() if now is None else now
    with sf() as db:
        pending = [(row.key, row.recipient_user_id, row.chat_id, row.text,
                    row.tenant, row.database, row.order_id, row.company_id,
                    row.keyboard_json, row.preserve_text)
                   for row in db.query(QuotationSyncNotice)
                   .filter(QuotationSyncNotice.status.in_(('pending', 'failed')),
                           QuotationSyncNotice.next_retry_at <= now,
                           QuotationSyncNotice.attempts < 3)
                   .order_by(QuotationSyncNotice.created_at).limit(limit).all()]
    sent_count = 0
    for key, recipient_id, chat_id, message, tenant, database, order_id, company_id, keyboard_json, preserve_text in pending:
        if settings is not None:
            from app.models import TelegramConnection, User
            with sf() as db:
                owner = db.get(User, recipient_id)
                connection = db.query(TelegramConnection).filter_by(
                    user_id=recipient_id, private_chat_id=chat_id,
                    status='connected').first()
                linked = bool(owner and owner.active and connection and
                              owner.tenant == tenant and owner.database == database)
            allowed = linked
            if allowed and order_id and company_id:
                service = _credentialed_service(sf, settings, recipient_id)
                allowed = bool(service and _can_read_order(service, order_id, company_id))
            if not allowed:
                with sf() as db:
                    db.query(QuotationSyncNotice).filter_by(key=key).update({'status': 'blocked'})
                    db.commit()
                continue
        with sf() as db:
            claimed = db.query(QuotationSyncNotice).filter(
                QuotationSyncNotice.key == key,
                QuotationSyncNotice.status.in_(('pending', 'failed')),
                QuotationSyncNotice.next_retry_at <= now,
                QuotationSyncNotice.attempts < 3,
            ).update({'status': 'sending', 'attempts': QuotationSyncNotice.attempts + 1},
                     synchronize_session=False)
            db.commit()
        if claimed != 1:
            continue
        try:
            options = {}
            if keyboard_json:
                options['inline_keyboard'] = json.loads(keyboard_json)
            if preserve_text:
                options['preserve_text'] = True
            response = telegram_client.send_message(chat_id, message, **options)
            message_id = response.get('message_id') if isinstance(response, dict) else None
            if type(message_id) is not int:
                raise TelegramDeliveryUnknownError('Telegram did not return a message ID')
            if keyboard_json:
                from app.quotations.pdf_review import mark_pdf_token_delivered
                callback = options['inline_keyboard'][0][0]['callback_data']
                if callback.startswith('qedit:'):
                    mark_pdf_token_delivered(sf, callback[6:], response)
        except TelegramDeliveryUnknownError:
            status, retry_at, message_id = 'unknown', 0, None
        except TelegramError:
            status, retry_at, message_id = 'failed', now + 60, None
        except Exception:
            status, retry_at, message_id = 'unknown', 0, None
        else:
            status, retry_at = 'sent', 0
            sent_count += 1
        with sf() as db:
            db.query(QuotationSyncNotice).filter_by(key=key, status='sending').update(
                {'status': status, 'next_retry_at': retry_at, 'message_id': message_id})
            db.commit()
    return sent_count


def _local_recipient(sf, tenant: str, database: str, *, partner_id: int | None = None,
                     odoo_uid: int | None = None):
    from app.models import TelegramConnection, User
    with sf() as db:
        query = db.query(User, TelegramConnection).outerjoin(
            TelegramConnection, TelegramConnection.user_id == User.id).filter(
                User.tenant == tenant, User.database == database, User.active.is_(True))
        if partner_id is not None:
            query = query.filter(User.partner_id == partner_id)
        if odoo_uid is not None:
            query = query.filter(User.odoo_uid == odoo_uid)
        rows = query.limit(2).all()
        if len(rows) != 1:
            return None
        user, connection = rows[0]
        return {'id': user.id, 'odoo_uid': user.odoo_uid, 'name': user.name,
                'partner_id': user.partner_id, 'tenant': user.tenant,
                'database': user.database,
                'telegram_user_id': connection.telegram_user_id if connection and connection.status == 'connected' else None,
                'chat_id': connection.private_chat_id if connection and connection.status == 'connected' else None,
                'binding_id': connection.binding_id if connection and connection.status == 'connected' else None}


def _missing_local_recipient_reason(sf, tenant: str, database: str, partner_id: int) -> str:
    from app.models import User
    with sf() as db:
        users = db.query(User).filter_by(tenant=tenant, database=database,
                                          partner_id=partner_id).all()
    if not users:
        return 'chưa có tài khoản Gateway liên kết với người được tag'
    if not any(user.active for user in users):
        return 'tài khoản Gateway đã ngừng hoạt động'
    return 'liên kết tài khoản Gateway không duy nhất'


def _credentialed_service(sf, settings, user_id: int):
    from app.models import User
    from app.odoo.client import OdooClient
    from app.quotations.service import QuotationService
    from app.security import decrypt_secret
    with sf() as db:
        user = db.get(User, user_id)
        if not user or not user.active or not user.credential:
            return None
        secret = decrypt_secret(user.credential.encrypted_secret, settings.ENCRYPTION_KEY)
        return QuotationService(OdooClient(user.tenant, user.database), user.odoo_uid, secret)


def _can_read_order(service, order_id: int, company_id: int) -> bool:
    from app.odoo.client import OdooRateLimitError
    try:
        company, _ = service._companies(company_id)
        rows = service._rpc('sale.order', 'search_read',
                            [[('id', '=', order_id), ('company_id', '=', company)]],
                            company, fields=['id'], limit=1)
        return len(rows) == 1
    except OdooRateLimitError:
        raise
    except Exception:
        return False


def poll_note_mentions(sf, settings, source_user, service, *, limit: int = 20,
                       ctx=None) -> int:
    """Scan only new notes visible to this Odoo user, with a durable cursor."""
    from app.odoo.client import OdooError
    key = event_key('quote-note-cursor-v1', source_user.tenant,
                    source_user.database, source_user.id)
    with sf() as db:
        checkpoint = db.get(QuotationSyncCheckpoint, key)
    if checkpoint is None:
        latest = service._rpc('mail.message', 'search_read',
                              [[('model', '=', 'sale.order')]],
                              fields=['id'], order='id desc', limit=1)
        with sf() as db:
            db.add(QuotationSyncCheckpoint(
                key=key, tenant=source_user.tenant, database=source_user.database,
                user_id=source_user.id, order_id=0,
                message_cursor=latest[0]['id'] if latest else 0,
                entry_cursor=0, initialized_at=time.time()))
            try:
                db.commit()
            except IntegrityError:
                db.rollback()
        return 0
    rows = service._rpc('mail.message', 'search_read', [[
        ('model', '=', 'sale.order'), ('message_type', '=', 'comment'),
        ('id', '>', checkpoint.message_cursor)]],
        fields=['id', 'model', 'res_id', 'body', 'partner_ids', 'message_type',
                'author_id', 'create_uid'], order='id asc', limit=limit)
    queued = 0
    for note in rows:
        note_id = note.get('id')
        if type(note_id) is not int:
            continue
        tagged, content = note_mentions(note)
        if tagged and content and type(note.get('res_id')) is int:
            headers = service._rpc('sale.order', 'search_read',
                                   [[('id', '=', note['res_id'])]],
                                   fields=['id', 'name', 'company_id', 'create_uid'], limit=1)
            if len(headers) == 1 and headers[0].get('company_id'):
                order = headers[0]
                company_id = order['company_id'][0]
                author = note.get('author_id')
                author_name = author[1] if isinstance(author, (list, tuple)) and len(author) > 1 else 'Tác giả Odoo'
                creator_m2o = order.get('create_uid')
                creator_uid = (creator_m2o[0] if isinstance(creator_m2o, (list, tuple))
                               and creator_m2o else None)
                creator = (_local_recipient(sf, source_user.tenant, source_user.database,
                                            odoo_uid=creator_uid)
                           if type(creator_uid) is int else None)
                edit_keyboard = None
                edit_target_id = None
                if ctx and creator and creator['chat_id'] and creator['binding_id'] and explicit_change_request(content):
                    from app.quotations.approval import QuotationApproval
                    from app.quotations.pdf_review import (
                        QuotationPdfToken, _find_approver_uids,
                        _order_version, _read_order_for_token,
                        issue_sale_pdf_token,
                    )
                    from app.reporting.schemas import TelegramScope
                    actor_m2o = note.get('create_uid')
                    actor_uid = (actor_m2o[0] if isinstance(actor_m2o, (list, tuple))
                                 and actor_m2o else None)
                    adapter = QuotationApproval(ctx.service.client,
                                                ctx.user.odoo_uid, ctx.secret, company_id)
                    state = adapter.inspect(order['id'])
                    if (type(actor_uid) is int and actor_uid in _find_approver_uids(adapter, state)
                            and state.get('status') == 'pending'):
                        current = _read_order_for_token(ctx, order['id'], company_id)
                        creator_service = _credentialed_service(sf, settings, creator['id'])
                        if (current.get('state') == 'draft' and creator_service
                                and _can_read_order(creator_service, order['id'], company_id)):
                            marker_key = event_key('quote-odoo-note-edit-v1',
                                source_user.tenant, source_user.database, order['id'], note_id)
                            with sf() as db:
                                marker = db.get(QuotationOdooEditRequest, marker_key)
                            token = marker.sale_token if marker else None
                            if marker is None:
                                scope = TelegramScope(
                                    telegram_user_id=creator['telegram_user_id'],
                                    chat_id=creator['chat_id'],
                                    telegram_binding_id=creator['binding_id'])
                                token = issue_sale_pdf_token(sf, user_id=creator['id'],
                                    tenant=source_user.tenant,
                                    database=source_user.database, scope=scope,
                                    order=current, company_id=company_id)
                                req_ids = sorted(item['id'] for item in state.get('requests') or []
                                                 if type(item.get('id')) is int)
                                if req_ids:
                                    with sf() as db:
                                        db.add(QuotationOdooEditRequest(
                                            key=marker_key, tenant=source_user.tenant,
                                            database=source_user.database,
                                            order_id=order['id'], company_id=company_id,
                                            creator_user_id=creator['id'], note_id=note_id,
                                            author_uid=actor_uid,
                                            order_version=_order_version(current),
                                            request_ids_json=json.dumps(req_ids),
                                            sale_token=token, status='pending',
                                            created_at=time.time()))
                                        db.query(QuotationPdfToken).filter_by(
                                            role='approver', tenant=source_user.tenant,
                                            database=source_user.database,
                                            order_id=order['id'], active=1).update({'active': 0})
                                        db.commit()
                                    marker = True
                            if marker:
                                edit_target_id = creator['id']
                                edit_keyboard = [[{'text': 'Chỉnh sửa',
                                                   'callback_data': 'qedit:' + token}]]
                missing: list[tuple[int, str, str | None]] = []
                notified_targets = set()
                for partner_id in sorted(tagged):
                    target = _local_recipient(sf, source_user.tenant,
                                              source_user.database, partner_id=partner_id)
                    if not target:
                        reason = _missing_local_recipient_reason(
                            sf, source_user.tenant, source_user.database, partner_id)
                        missing.append((partner_id, reason, None))
                        continue
                    if not target['chat_id'] or not target['binding_id']:
                        missing.append((partner_id, 'chưa liên kết Telegram', target['name']))
                        continue
                    target_service = _credentialed_service(sf, settings, target['id'])
                    if not target_service:
                        missing.append((partner_id, 'chưa có thông tin xác thực Odoo trong Gateway', target['name']))
                        continue
                    if not _can_read_order(target_service, order['id'], company_id):
                        missing.append((partner_id, 'chưa xác minh được quyền xem báo giá bằng tài khoản Odoo', target['name']))
                        continue
                    identity = target_service._rpc('res.users', 'read',
                                                   [[target['odoo_uid']]], company_id,
                                                   fields=['partner_id'])
                    if len(identity) != 1 or not identity[0].get('partner_id') or identity[0]['partner_id'][0] != partner_id:
                        missing.append((partner_id, 'liên kết Odoo không còn khớp', target['name']))
                        continue
                    notified_targets.add(target['id'])
                    text = f'💬 {author_name} đã @tag bạn trong ghi chú báo giá {order["name"]}:\n{content}'
                    if queue_notice(sf, event_key('quote-mention-v1', source_user.tenant,
                                                  source_user.database, note_id, target['id']),
                                    target['id'], target['chat_id'], text,
                                    tenant=source_user.tenant, database=source_user.database,
                                    order_id=order['id'], company_id=company_id,
                                    keyboard=edit_keyboard if target['id'] == edit_target_id else None,
                                    preserve_text=True):
                        queued += 1
                if edit_target_id and edit_target_id not in notified_targets:
                    text = (f'💬 {author_name} yêu cầu chỉnh sửa báo giá {order["name"]}:\n'
                            f'{content}')
                    if queue_notice(sf, event_key('quote-mention-v1', source_user.tenant,
                                                  source_user.database, note_id, edit_target_id),
                                    edit_target_id, creator['chat_id'], text,
                                    tenant=source_user.tenant, database=source_user.database,
                                    order_id=order['id'], company_id=company_id,
                                    keyboard=edit_keyboard, preserve_text=True):
                        queued += 1
                if missing:
                    if creator and creator['chat_id']:
                        partner_ids = sorted({partner_id for partner_id, _, _ in missing})
                        partner_names = {}
                        try:
                            partners = service._rpc('res.partner', 'search_read',
                                [[('id', 'in', partner_ids)]],
                                fields=['id', 'display_name'], limit=len(partner_ids))
                            partner_names = {item['id']: item['display_name'] for item in partners
                                             if type(item.get('id')) is int and item.get('display_name')}
                        except OdooError:
                            pass
                        details = [f'{partner_names.get(partner_id) or fallback_name or f"Odoo partner #{partner_id}"} ({reason})'
                                   for partner_id, reason, fallback_name in missing]
                        text = (f'Ghi chú @tag trên báo giá {order["name"]} chưa chuyển Telegram cho: '
                                + ', '.join(details) + '.')
                        queue_notice(sf, event_key('quote-mention-missing-v1', source_user.tenant,
                                                   source_user.database, note_id, creator['id']),
                                     creator['id'], creator['chat_id'], text,
                                     tenant=source_user.tenant, database=source_user.database,
                                     order_id=order['id'], company_id=company_id)
        with sf() as db:
            db.query(QuotationSyncCheckpoint).filter_by(key=key).update(
                {'message_cursor': note_id})
            db.commit()
    return queued


def poll_pending_requests(request, ctx, sf, telegram_client, *, limit: int = 20) -> int:
    """Discover only new native Studio requests, including Odoo-web quotations.

    This path observes action_confirm's request record; it never calls
    check_approval, set_approval, or creates a second Studio request.
    """
    from types import SimpleNamespace
    from app.business.models import QuotationApprovalReview
    from app.business.quotation_approval import commercial_snapshot
    from app.business.service import BusinessService
    from app.odoo.client import OdooAccessError
    from app.quotations.approval import APPROVAL_METHOD, QuotationApproval
    from app.quotations.pdf_review import (
        QuotationPdfToken, _deliver_pending_approval_pdfs,
        _order_version, _read_order_for_token,
    )

    user = ctx.user
    key = event_key('quote-request-cursor-v1', user.tenant, user.database, user.id)
    with sf() as db:
        checkpoint = db.get(QuotationSyncCheckpoint, key)
    if checkpoint is None:
        latest = ctx.call('studio.approval.request', 'search_read', [[]],
                          {'fields': ['id'], 'order': 'id desc', 'limit': 1})
        with sf() as db:
            db.add(QuotationSyncCheckpoint(key=key, tenant=user.tenant,
                database=user.database, user_id=user.id, order_id=0,
                message_cursor=latest[0]['id'] if latest else 0,
                entry_cursor=0, initialized_at=time.time()))
            try:
                db.commit()
            except IntegrityError:
                db.rollback()
        return 0

    rules = ctx.call('studio.approval.rule', 'search_read', [[
            ('model_id.model', '=', 'sale.order'),
            ('method', '=', APPROVAL_METHOD), ('active', '=', True)]],
        {'fields': ['id'], 'limit': 50})
    rule_ids = {item['id'] for item in rules if type(item.get('id')) is int}
    if not rule_ids:
        return 0
    requests = ctx.call('studio.approval.request', 'search_read', [[
            ('id', '>', checkpoint.message_cursor),
            ('rule_id', 'in', sorted(rule_ids))]],
        {'fields': ['id', 'res_id', 'rule_id'], 'order': 'id asc', 'limit': limit})
    handled = 0
    for item in requests:
        request_id = item.get('id')
        order_id = item.get('res_id')
        if type(request_id) is not int:
            continue
        if type(order_id) is int:
            headers = ctx.call('sale.order', 'search_read', [[('id', '=', order_id)]],
                {'fields': ['id', 'name', 'state', 'company_id', 'create_uid'], 'limit': 1})
            if len(headers) == 1 and headers[0].get('state') in ('draft', 'sent'):
                header = headers[0]
                company = header.get('company_id')
                company_id = company[0] if isinstance(company, (list, tuple)) and company else None
                if type(company_id) is int:
                    try:
                        order = _read_order_for_token(ctx, order_id, company_id)
                        adapter = QuotationApproval(ctx.service.client, user.odoo_uid,
                                                    ctx.secret, company_id)
                        state = adapter.inspect(order_id)
                    except OdooAccessError:
                        # The request model can be broader than sale.order
                        # record access. Other linked users may still see it.
                        with sf() as db:
                            db.query(QuotationSyncCheckpoint).filter_by(key=key).update(
                                {'message_cursor': request_id})
                            db.commit()
                        continue
                    present = {row.get('id') for row in state.get('requests') or []}
                    if state.get('status') == 'pending' and request_id in present:
                        with sf() as db:
                            edit_waiting = db.query(QuotationOdooEditRequest).filter_by(
                                tenant=user.tenant, database=user.database,
                                order_id=order_id, company_id=company_id,
                                order_version=_order_version(order),
                                status='pending').first() is not None
                        if edit_waiting:
                            with sf() as db:
                                db.query(QuotationSyncCheckpoint).filter_by(key=key).update(
                                    {'message_cursor': request_id})
                                db.commit()
                            continue
                        creator_m2o = header.get('create_uid')
                        creator_uid = (creator_m2o[0] if isinstance(creator_m2o, (list, tuple))
                                       and creator_m2o else None)
                        creator_name = (creator_m2o[1] if isinstance(creator_m2o, (list, tuple))
                                        and len(creator_m2o) > 1 else 'Người tạo Odoo')
                        creator = (_local_recipient(sf, user.tenant, user.database,
                                                    odoo_uid=creator_uid)
                                   if type(creator_uid) is int else None)
                        if creator and creator['chat_id'] and creator['binding_id']:
                            own = _credentialed_service(sf, request.app.state.settings, creator['id'])
                            if not own or not _can_read_order(own, order_id, company_id):
                                creator = None
                        else:
                            creator = None
                        business = BusinessService(ctx)
                        business.company_id = company_id
                        digest = commercial_snapshot(business, order)
                        # Keep the same review key as the PDF callback fence.
                        review_key = hashlib.sha256(json.dumps([
                            user.tenant, user.database, company_id, order_id]).encode()).hexdigest()
                        with sf() as db:
                            review = db.get(QuotationApprovalReview, review_key)
                            if review and review.digest != digest:
                                # A previously submitted PDF no longer matches.
                                # Do not endorse an Odoo edit by refreshing it.
                                db.query(QuotationSyncCheckpoint).filter_by(key=key).update(
                                    {'message_cursor': request_id})
                                db.commit()
                                continue
                            if review is None:
                                db.add(QuotationApprovalReview(
                                    key=review_key, digest=digest,
                                    operation_id=f'odoo-web-{order_id}',
                                    requester_id=creator['id'] if creator else 0,
                                    created_at=time.time(), verified=1))
                            if creator:
                                existing = db.query(QuotationPdfToken).filter_by(
                                    role='sale', user_id=creator['id'],
                                    tenant=user.tenant, database=user.database,
                                    order_id=order_id, company_id=company_id,
                                    order_version=_order_version(order)).first()
                                if existing is None:
                                    db.add(QuotationPdfToken(
                                        token=secrets.token_hex(12), role='sale',
                                        user_id=creator['id'], tenant=user.tenant,
                                        database=user.database, chat_id=creator['chat_id'],
                                        telegram_binding_id=creator['binding_id'],
                                        order_id=order_id, order_name=order['name'],
                                        company_id=company_id,
                                        order_version=_order_version(order),
                                        active=0, created_at=time.time()))
                            db.commit()
                        if creator:
                            record_order_baseline(sf, SimpleNamespace(
                                tenant=user.tenant, database=user.database,
                                order_id=order_id, user_id=creator['id']), order)
                        delivered, uncertain, missing, failed, *_ = _deliver_pending_approval_pdfs(
                            request, ctx, adapter, state, order,
                            creator['id'] if creator else None,
                            creator['chat_id'] if creator else None,
                            creator['binding_id'] if creator else None,
                            creator_name, telegram_client=telegram_client)
                        if creator and (missing or failed):
                            queue_notice(sf, event_key('quote-request-warning-v1',
                                user.tenant, user.database, request_id, creator['id']),
                                creator['id'], creator['chat_id'],
                                f'Yêu cầu duyệt báo giá {order["name"]} đã có trên Odoo; '
                                'chưa xác nhận gửi PDF tới: ' + ', '.join(missing + failed),
                                tenant=user.tenant, database=user.database,
                                order_id=order_id, company_id=company_id)
                        handled += 1 if delivered or uncertain else 0
        with sf() as db:
            db.query(QuotationSyncCheckpoint).filter_by(key=key).update(
                {'message_cursor': request_id})
            db.commit()
    return handled


def poll_approval_decisions(sf, source_user, service, *, limit: int = 20) -> int:
    """Notify only Studio decisions newer than the persisted baseline."""
    from app.quotations.approval import APPROVAL_METHOD, QuotationApproval
    from app.quotations.interaction import QuoteApprovalDelivery
    from app.quotations.pdf_review import QuotationPdfToken

    key = event_key('quote-entry-cursor-v1', source_user.tenant,
                    source_user.database, source_user.id)
    with sf() as db:
        checkpoint = db.get(QuotationSyncCheckpoint, key)
    if checkpoint is None:
        latest = service._rpc('studio.approval.entry', 'search_read', [[]],
                              fields=['id'], order='id desc', limit=1)
        with sf() as db:
            db.add(QuotationSyncCheckpoint(
                key=key, tenant=source_user.tenant, database=source_user.database,
                user_id=source_user.id, order_id=0,
                message_cursor=0, entry_cursor=latest[0]['id'] if latest else 0,
                initialized_at=time.time()))
            try:
                db.commit()
            except IntegrityError:
                db.rollback()
        return 0
    entries = service._rpc('studio.approval.entry', 'search_read',
                           [[('id', '>', checkpoint.entry_cursor)]],
                           fields=['id', 'res_id', 'rule_id', 'user_id', 'approved'],
                           order='id asc', limit=limit)
    queued = 0
    for entry in entries:
        entry_id = entry.get('id')
        if type(entry_id) is not int:
            continue
        order_id = entry.get('res_id')
        rule = entry.get('rule_id')
        if type(order_id) is int and isinstance(rule, (list, tuple)) and rule:
            rules = service._rpc('studio.approval.rule', 'search_read',
                                 [[('id', '=', rule[0]), ('method', '=', APPROVAL_METHOD),
                                   ('model_id.model', '=', 'sale.order')]],
                                 fields=['id'], limit=1)
            if rules:
                with sf() as db:
                    via_telegram = db.query(QuoteApprovalDelivery).join(
                        QuotationPdfToken,
                        QuotationPdfToken.token == QuoteApprovalDelivery.pdf_token).filter(
                        QuoteApprovalDelivery.odoo_entry_id == entry_id,
                        QuoteApprovalDelivery.order_id == order_id,
                        QuotationPdfToken.tenant == source_user.tenant,
                        QuotationPdfToken.database == source_user.database,
                        QuotationPdfToken.role == 'approver',
                        QuoteApprovalDelivery.status.in_((
                            'deciding', 'approved', 'approved_pending',
                            'confirming', 'confirmed', 'confirm_error',
                            'confirm_unknown', 'rejecting', 'reject_unknown',
                            'rejected'))).first() is not None
                if not via_telegram:
                    headers = service._rpc('sale.order', 'search_read',
                                           [[('id', '=', order_id)]],
                                           fields=['id', 'name', 'state',
                                                   'company_id', 'create_uid'], limit=1)
                    if len(headers) == 1:
                        order = headers[0]
                        company = order.get('company_id')
                        creator_m2o = order.get('create_uid')
                        company_id = company[0] if isinstance(company, (list, tuple)) and company else None
                        creator_uid = (creator_m2o[0] if isinstance(creator_m2o, (list, tuple))
                                       and creator_m2o else None)
                        creator = (_local_recipient(sf, source_user.tenant,
                                                    source_user.database, odoo_uid=creator_uid)
                                   if type(creator_uid) is int else None)
                        if creator and creator['chat_id'] and type(company_id) is int:
                            adapter = QuotationApproval(service.client, service.uid,
                                                        service.secret, company_id)
                            state = adapter.inspect(order_id)
                            actor = entry.get('user_id')
                            actor_name = (actor[1] if isinstance(actor, (list, tuple))
                                          and len(actor) > 1 else 'Người duyệt Odoo')
                            name = order['name']
                            if entry.get('approved') is False:
                                message = f'{actor_name} đã từ chối bước duyệt báo giá {name} trên Odoo.'
                            elif state.get('status') == 'approved' and order['state'] in ('sale', 'done'):
                                message = f'{actor_name} đã duyệt đủ bước; báo giá {name} đã thành đơn bán trên Odoo.'
                            elif state.get('status') == 'approved':
                                message = f'{actor_name} đã duyệt đủ bước cho báo giá {name}; Odoo chưa xác nhận đơn bán.'
                            else:
                                message = f'{actor_name} đã duyệt một bước cho báo giá {name}; còn bước duyệt tiếp theo.'
                            notice_key = (event_key('quote-sale-state-v1', source_user.tenant,
                                                    source_user.database, order_id, creator['id'])
                                          if entry.get('approved') is True
                                          and state.get('status') == 'approved'
                                          and order['state'] in ('sale', 'done')
                                          else event_key('quote-direct-decision-v1',
                                                         source_user.tenant, source_user.database,
                                                         entry_id, creator['id']))
                            if queue_notice(sf, notice_key,
                                            creator['id'], creator['chat_id'], message,
                                            tenant=source_user.tenant,
                                            database=source_user.database,
                                            order_id=order_id, company_id=company_id):
                                queued += 1
        with sf() as db:
            db.query(QuotationSyncCheckpoint).filter_by(key=key).update(
                {'entry_cursor': entry_id})
            db.commit()
    return queued


def poll_sale_conversions(sf, source_user, service, *, offset: int = 0,
                          limit: int = 10) -> int:
    """Catch a later Odoo sale confirmation without claiming an approval did it."""
    from types import SimpleNamespace
    from app.quotations.approval_sync import _already_confirmed_via_telegram
    from app.quotations.pdf_review import QuotationPdfToken

    with sf() as db:
        rows = db.query(QuotationPdfToken).filter_by(
            role='sale', user_id=source_user.id,
            tenant=source_user.tenant,
            database=source_user.database).order_by(
                QuotationPdfToken.created_at.desc()).all()
        unique = {}
        for row in rows:
            unique.setdefault(row.order_id, {column.name: getattr(row, column.name)
                                             for column in QuotationPdfToken.__table__.columns})
        all_rows = list(unique.values())
        chosen = (all_rows[offset % len(all_rows):] +
                  all_rows[:offset % len(all_rows)])[:limit] if all_rows else []
    if not chosen:
        return 0
    orders = service._rpc('sale.order', 'search_read',
                          [[('id', 'in', [row['order_id'] for row in chosen])]],
                          fields=['id', 'name', 'state'], limit=len(chosen))
    by_id = {row['id']: row for row in orders if type(row.get('id')) is int}
    queued = 0
    for sale in chosen:
        order = by_id.get(sale['order_id'])
        if not order:
            continue
        key = event_key('quote-edit-checkpoint-v1', sale['tenant'],
                        sale['database'], sale['order_id'])
        with sf() as db:
            checkpoint = db.get(QuotationSyncCheckpoint, key)
            if checkpoint is None:
                continue
            snapshot = json.loads(checkpoint.snapshot_json) if checkpoint.snapshot_json else {}
        previous = (snapshot.get('header') or {}).get('state')
        if order.get('state') not in ('sale', 'done') or previous in ('sale', 'done'):
            continue
        row = SimpleNamespace(**sale)
        if not _already_confirmed_via_telegram(sf, row):
            text = (f'Báo giá {order["name"]} đã được xác nhận thành đơn bán trên Odoo. '
                    'Đây là trạng thái Odoo đã đọc lại; không suy đoán người thực hiện.')
            if queue_notice(sf, event_key('quote-sale-state-v1', sale['tenant'],
                                          sale['database'], sale['order_id'],
                                          sale['user_id']),
                            sale['user_id'], sale['chat_id'], text,
                            tenant=sale['tenant'], database=sale['database'],
                            order_id=sale['order_id'], company_id=sale['company_id']):
                queued += 1
        snapshot.setdefault('header', {})['state'] = order['state']
        with sf() as db:
            db.query(QuotationSyncCheckpoint).filter_by(key=key).update(
                {'snapshot_json': json.dumps(snapshot, ensure_ascii=False)})
            db.commit()
    return queued


def _value_text(value) -> str:
    if value is True:
        return 'Bật'
    if value is False or value is None or value == '':
        return 'Trống'
    if isinstance(value, (list, tuple)) and len(value) == 2 and type(value[0]) is int:
        return str(value[1])
    if isinstance(value, dict):
        return ', '.join(f'{name}: {_value_text(item)}' for name, item in value.items())
    return str(value)


def _verified_last_writer(order: dict, differences: list) -> str | None:
    """Only attribute an edit when the changed record has a write_uid."""
    header_changed = any('dòng #' not in name and 'Dòng sản phẩm #' not in name
                         for name, _, _ in differences)
    actors = []
    if header_changed:
        writer = order.get('write_uid')
        if not isinstance(writer, (list, tuple)) or len(writer) < 2:
            return None
        actors.append((writer[0], writer[1]))
    line_ids = {int(name.rsplit('#', 1)[1]) for name, _, _ in differences
                if 'dòng #' in name or 'Dòng sản phẩm #' in name}
    for line_id in line_ids:
        line = next((item for item in order.get('lines') or [] if item.get('id') == line_id), None)
        writer = line.get('write_uid') if line else None
        if not isinstance(writer, (list, tuple)) or len(writer) < 2:
            return None
        actors.append((writer[0], writer[1]))
    return actors[0][1] if actors and all(item[0] == actors[0][0] for item in actors) else None


def poll_external_edits(request, ctx, sf, telegram_client, *, limit: int = 2,
                        offset: int = 0) -> int:
    """Detect edits to reviewed PDFs; never infer an author without write_uid."""
    from app.quotations.approval import QuotationApproval
    from app.quotations.pdf import render_quotation_pdf
    from app.quotations.pdf_review import (
        QuotationPdfToken, _order_version, _read_order_for_token,
        _mark_feedback_edited, _find_approver_uids, issue_sale_pdf_token,
        mark_pdf_token_delivered, sale_pdf_keyboard,
    )
    from app.reporting.schemas import TelegramScope

    with sf() as db:
        rows = db.query(QuotationPdfToken).filter_by(
            role='sale', user_id=ctx.user.id,
            tenant=ctx.user.tenant, database=ctx.user.database).order_by(
            QuotationPdfToken.created_at.desc()).all()
        latest = {}
        for row in rows:
            latest.setdefault((row.order_id, row.company_id),
                              {column.name: getattr(row, column.name)
                               for column in QuotationPdfToken.__table__.columns})
        all_candidates = list(latest.values())
        candidates = (all_candidates[offset % len(all_candidates):] +
                      all_candidates[:offset % len(all_candidates)])[:limit] if all_candidates else []
    changed = 0
    for sale in candidates:
        with sf() as db:
            pending_pdf = db.query(QuotationPdfToken).filter_by(
                role='approver', tenant=sale['tenant'], database=sale['database'],
                order_id=sale['order_id'], active=1).first()
            edit_note = db.query(QuotationOdooEditRequest).filter_by(
                tenant=sale['tenant'], database=sale['database'],
                order_id=sale['order_id'], company_id=sale['company_id'],
                creator_user_id=sale['user_id']).filter(
                QuotationOdooEditRequest.status.in_(('pending', 'opened'))).order_by(
                    QuotationOdooEditRequest.created_at.desc()).first()
            if not pending_pdf and not edit_note:
                continue
            reviewer_query = db.query(QuotationPdfToken).filter_by(
                role='approver', tenant=sale['tenant'], database=sale['database'],
                order_id=sale['order_id'])
            if pending_pdf:
                reviewer_query = reviewer_query.filter_by(active=1)
            else:
                reviewer_query = reviewer_query.filter_by(order_version=edit_note.order_version)
            reviewers = [(row.user_id, row.chat_id) for row in reviewer_query.all()]
        order = _read_order_for_token(ctx, sale['order_id'], sale['company_id'])
        version = _order_version(order)
        snapshot = quotation_snapshot(order)
        key = event_key('quote-edit-checkpoint-v1', sale['tenant'],
                        sale['database'], sale['order_id'])
        with sf() as db:
            old = db.get(QuotationSyncCheckpoint, key)
            if old is None:
                db.add(QuotationSyncCheckpoint(
                    key=key, tenant=sale['tenant'], database=sale['database'],
                    user_id=sale['user_id'], order_id=sale['order_id'],
                    order_version=version,
                    snapshot_json=json.dumps(snapshot, ensure_ascii=False),
                    message_cursor=0, entry_cursor=0,
                    initialized_at=time.time()))
                db.commit()
                continue
            previous_version = old.order_version
            before = json.loads(old.snapshot_json) if old.snapshot_json else {}
        if previous_version == version:
            continue
        if order.get('state') != 'draft':
            with sf() as db:
                db.query(QuotationSyncCheckpoint).filter_by(key=key).update({
                    'order_version': version,
                    'snapshot_json': json.dumps(snapshot, ensure_ascii=False)})
                db.commit()
            continue
        differences = quotation_changes(before, snapshot)
        if not differences:
            # write_date may have moved for chatter or an untracked field.
            continue
        approval_adapter = QuotationApproval(ctx.service.client, ctx.user.odoo_uid,
                                             ctx.secret, sale['company_id'])
        studio = approval_adapter.inspect(order['id'])
        if studio.get('status') not in ('pending', 'not_requested'):
            with sf() as db:
                db.query(QuotationPdfToken).filter_by(
                    role='approver', tenant=sale['tenant'], database=sale['database'],
                    order_id=sale['order_id'], active=1).update({'active': 0})
                db.query(QuotationSyncCheckpoint).filter_by(key=key).update({
                    'order_version': version,
                    'snapshot_json': json.dumps(snapshot, ensure_ascii=False)})
                db.commit()
            continue
        _mark_feedback_edited(sf, order['id'], sale['company_id'])
        author_name = _verified_last_writer(order, differences)
        actor = (f'Odoo ghi nhận người ghi cuối trên các bản ghi đã đổi: {author_name}. '
                 'Chưa xác minh được tác giả của từng thay đổi giữa hai lượt quét.'
                 if author_name else 'Odoo chưa xác minh được người sửa từ dữ liệu hiện có.')
        details = '\n'.join(f'- {field}: {_value_text(old)} → {_value_text(new)}'
                            for field, old, new in differences[:19])
        event = event_key('quote-external-edit-v1', sale['tenant'],
                          sale['database'], sale['order_id'], version)
        text = (f'Báo giá {order["name"]} đang chờ duyệt đã thay đổi trực tiếp trên Odoo. '
                f'{actor}\n{details}\nNút duyệt PDF cũ không còn hiệu lực.')
        current_reviewer_uids = _find_approver_uids(approval_adapter, studio)
        for reviewer_id, chat_id in set(reviewers):
            with sf() as db:
                from app.models import TelegramConnection, User
                person = db.get(User, reviewer_id)
                link = db.query(TelegramConnection).filter_by(
                    user_id=reviewer_id, status='connected',
                    private_chat_id=chat_id).first()
                allowed = bool(person and person.active and link and
                               person.tenant == sale['tenant'] and person.database == sale['database'] and
                               person.odoo_uid in current_reviewer_uids)
            if allowed:
                reviewer_service = _credentialed_service(sf, request.app.state.settings,
                                                          reviewer_id)
                allowed = bool(reviewer_service and
                               _can_read_order(reviewer_service, order['id'], sale['company_id']))
            if allowed:
                queue_notice(sf, event_key(event, reviewer_id), reviewer_id,
                             chat_id, text, tenant=sale['tenant'],
                             database=sale['database'], order_id=order['id'],
                             company_id=sale['company_id'])
        with sf() as db:
            db.query(QuotationPdfToken).filter_by(
                role='approver', tenant=sale['tenant'], database=sale['database'],
                order_id=sale['order_id'], active=1).update({'active': 0})
            db.commit()
        sale_scope = TelegramScope(telegram_user_id=ctx.user.telegram_connection.telegram_user_id,
                                   chat_id=ctx.user.telegram_connection.private_chat_id,
                                   telegram_binding_id=ctx.user.telegram_connection.binding_id)
        # This marker is reserved before a PDF send. An unknown Telegram result
        # keeps it reserved, so a later poll cannot send a duplicate.
        pdf_key = event_key('quote-external-pdf-v1', sale['tenant'],
                            sale['database'], sale['order_id'], version)[:24]
        with sf() as db:
            marker = db.get(QuotationPdfToken, pdf_key)
            if marker:
                continue
            db.add(QuotationPdfToken(token=pdf_key, role='odoo_edit',
                user_id=sale['user_id'], tenant=sale['tenant'], database=sale['database'],
                chat_id=sale_scope.chat_id, telegram_binding_id=sale_scope.telegram_binding_id,
                order_id=sale['order_id'], order_name=order['name'],
                company_id=sale['company_id'], order_version=version,
                active=0, created_at=time.time()))
            try:
                db.commit()
            except IntegrityError:
                db.rollback()
                continue
        dispatch_started = False
        try:
            filename, pdf = render_quotation_pdf(ctx, order)
            sale_token = issue_sale_pdf_token(sf, user_id=sale['user_id'],
                tenant=sale['tenant'], database=sale['database'], scope=sale_scope,
                order=order, company_id=sale['company_id'])
            dispatch_started = True
            sent = telegram_client.send_document(
                sale_scope.chat_id, filename, pdf,
                caption=(f'Báo giá {order["name"]} đã thay đổi trên Odoo. Kiểm tra PDF này; '
                         'chỉ bấm Xác nhận gửi duyệt sau khi đã kiểm tra.\n' + details),
                content_type='application/pdf',
                inline_keyboard=sale_pdf_keyboard(sale_token, can_request_approval=True))
            mark_pdf_token_delivered(sf, sale_token, sent)
            message_id = sent.get('message_id') if isinstance(sent, dict) else None
            if type(message_id) is not int:
                raise TelegramDeliveryUnknownError('Telegram did not return a message ID')
        except TelegramDeliveryUnknownError:
            logger.warning('External quote PDF result unknown order_id=%s', sale['order_id'])
            with sf() as db:
                db.query(QuotationPdfToken).filter_by(token=pdf_key).update({'active': 3})
                db.query(QuotationSyncCheckpoint).filter_by(key=key).update({
                    'order_version': version,
                    'snapshot_json': json.dumps(snapshot, ensure_ascii=False)})
                db.commit()
            queue_notice(sf, event_key(event, 'sale-pdf-unknown', sale['user_id']),
                         sale['user_id'], sale_scope.chat_id,
                         f'Chưa rõ Telegram đã nhận PDF mới của báo giá {order["name"]}. '
                         'Hãy kiểm tra chat; hệ thống không tự gửi lại để tránh trùng.',
                         tenant=sale['tenant'], database=sale['database'],
                         order_id=order['id'], company_id=sale['company_id'])
            continue
        except TelegramError:
            with sf() as db:
                db.query(QuotationPdfToken).filter_by(token=pdf_key).update({'active': 2})
                db.query(QuotationSyncCheckpoint).filter_by(key=key).update({
                    'order_version': version,
                    'snapshot_json': json.dumps(snapshot, ensure_ascii=False)})
                db.commit()
            queue_notice(sf, event_key(event, 'sale-pdf-failed', sale['user_id']),
                         sale['user_id'], sale_scope.chat_id,
                         f'Báo giá {order["name"]} đã đổi trên Odoo nhưng chưa gửi được PDF mới. '
                         f'Hãy dùng lệnh Gửi lại PDF {order["name"]}; chưa gửi duyệt lại.',
                         tenant=sale['tenant'], database=sale['database'],
                         order_id=order['id'], company_id=sale['company_id'])
            continue
        except Exception as exc:
            with sf() as db:
                db.query(QuotationPdfToken).filter_by(token=pdf_key).update(
                    {'active': 3 if dispatch_started else 2})
                db.query(QuotationSyncCheckpoint).filter_by(key=key).update({
                    'order_version': version,
                    'snapshot_json': json.dumps(snapshot, ensure_ascii=False)})
                db.commit()
            logger.warning('External quote PDF failed order_id=%s cause=%s',
                           sale['order_id'], type(exc).__name__)
            queue_notice(sf, event_key(event, 'sale-pdf-error', sale['user_id']),
                         sale['user_id'], sale_scope.chat_id,
                         (f'Chưa rõ Telegram đã nhận PDF mới của {order["name"]}; '
                          'hãy kiểm tra chat, không tự gửi lại.' if dispatch_started else
                          f'Chưa xuất được PDF mới của {order["name"]}; hãy dùng lệnh Gửi lại PDF sau khi kiểm tra Odoo.'),
                         tenant=sale['tenant'], database=sale['database'],
                         order_id=order['id'], company_id=sale['company_id'])
            continue
        with sf() as db:
            db.query(QuotationPdfToken).filter_by(token=pdf_key).update({'message_id': message_id})
            db.query(QuotationSyncCheckpoint).filter_by(key=key).update({
                'order_version': version,
                'snapshot_json': json.dumps(snapshot, ensure_ascii=False)})
            db.commit()
        changed += 1
    return changed


def reconcile_events_once(settings, sf, *, telegram_client=None,
                          context_factory=None, offset: int = 0,
                          max_users: int = 2) -> int:
    """Poll bounded Odoo batches; all Telegram writes pass through receipts."""
    from types import SimpleNamespace
    from app.models import TelegramConnection, User
    from app.odoo.client import OdooRateLimitError
    from app.quotations.service import QuotationService
    from app.reporting.context import authenticated_context
    from app.reporting.schemas import TelegramScope
    from app.telegram.client import TelegramClient

    telegram_client = telegram_client or TelegramClient(settings.TELEGRAM_BOT_TOKEN)
    context_factory = context_factory or authenticated_context
    request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(
        settings=settings, session_factory=sf)))
    with sf() as db:
        accounts = db.query(User, TelegramConnection).join(
            TelegramConnection, TelegramConnection.user_id == User.id).filter(
                User.active.is_(True), TelegramConnection.status == 'connected').order_by(
                    User.id.asc()).all()
        scanners = [(user.id, conn.telegram_user_id, conn.private_chat_id,
                     conn.binding_id) for user, conn in accounts
                    if conn.private_chat_id and conn.binding_id]
    if not scanners:
        return 0
    chosen = (scanners[offset % len(scanners):] +
              scanners[:offset % len(scanners)])[:max_users]
    for user_id, telegram_user_id, chat_id, binding_id in chosen:
        scope = TelegramScope(telegram_user_id=telegram_user_id, chat_id=chat_id,
                              telegram_binding_id=binding_id)
        try:
            with context_factory(request, user_id, scope) as ctx:
                service = QuotationService(ctx.service.client, ctx.user.odoo_uid,
                                           ctx.secret)
                for stage in (
                    lambda service=service: poll_note_mentions(sf, settings, ctx.user, service,
                                               limit=20, ctx=ctx),
                    lambda: poll_pending_requests(request, ctx, sf, telegram_client, limit=20),
                    lambda service=service: poll_approval_decisions(sf, ctx.user, service, limit=20),
                    lambda service=service: poll_sale_conversions(sf, ctx.user, service,
                                                  offset=offset, limit=10),
                    lambda: poll_external_edits(request, ctx, sf, telegram_client,
                                                limit=2, offset=offset),
                ):
                    try:
                        stage()
                    except OdooRateLimitError:
                        raise
                    except Exception as exc:
                        logger.warning('Quotation event stage failed user_id=%s cause=%s',
                                       user_id, type(exc).__name__)
        except OdooRateLimitError:
            raise
        except Exception as exc:
            logger.warning('Quotation event scan failed user_id=%s cause=%s',
                           user_id, type(exc).__name__)
    return deliver_notices(sf, telegram_client, limit=10, settings=settings)


class QuotationEventSyncWorker:
    def __init__(self, settings, sf):
        self.settings, self.sf = settings, sf
        self.stop_event = Event()
        self.thread = Thread(target=self._run, daemon=True,
                             name='QuotationEventSync')

    def start(self):
        self.thread.start()

    def stop(self):
        self.stop_event.set()
        self.thread.join(timeout=5)

    def _run(self):
        from app.odoo.client import OdooRateLimitError
        interval = max(60, int(getattr(self.settings,
                                       'QUOTATION_EVENT_SYNC_INTERVAL', 120)))
        offset = 0
        while not self.stop_event.is_set():
            try:
                reconcile_events_once(self.settings, self.sf, offset=offset)
            except OdooRateLimitError as exc:
                delay = min(900, max(interval, exc.retry_after or interval * 2))
                logger.warning('Quotation event scan rate limited; wait %.0f seconds', delay)
                self.stop_event.wait(delay)
            except Exception as exc:
                logger.warning('Quotation event scan failed cause=%s', type(exc).__name__)
            offset += 1
            if self.stop_event.wait(interval):
                break

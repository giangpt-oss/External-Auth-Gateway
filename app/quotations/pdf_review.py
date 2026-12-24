"""Versioned Telegram PDF tokens for saved quotation edits and Studio approval."""
from __future__ import annotations

import html
import hashlib
import json
import logging
import re
import secrets
import time
from datetime import UTC, datetime
from html.parser import HTMLParser
from typing import Any

from sqlalchemy import BigInteger, Column, Float, Integer, String
from sqlalchemy.exc import IntegrityError

from app.business.models import QuotationApprovalReview
from app.business.quotation_approval import commercial_snapshot, review_key
from app.business.service import BusinessError, BusinessService
from app.models import Base, TelegramConnection, User
from app.odoo.client import OdooAccessError, OdooError
from app.quotations.approval import APPROVAL_LABELS, QuotationApproval, read_approval_status
from app.quotations.interaction import QuoteApprovalDelivery
from app.quotations.optional import OPTIONAL_FIELDS
from app.quotations.pdf import render_quotation_pdf
from app.quotations.service import QuotationService, QuotationValidationError, _id, _m2o, _number
from app.quotations.tracking import QuotationRecordLink
from app.reporting.context import bound_telegram_user
from app.reporting.schemas import TelegramScope
from app.telegram.client import TelegramClient, TelegramDeliveryUnknownError, TelegramError

logger = logging.getLogger(__name__)

TOKEN_RE = re.compile(r"^[0-9a-f]{24}$")
TOKEN_TTL_SECONDS = 7 * 24 * 3600


class QuotationPdfToken(Base):
    __tablename__ = "quotation_pdf_tokens"

    token = Column(String(24), primary_key=True)
    role = Column(String(16), nullable=False)  # 'sale' | 'approver'
    user_id = Column(Integer, nullable=False, index=True)
    tenant = Column(String(500), nullable=False)
    database = Column(String(250), nullable=False)
    chat_id = Column(BigInteger, nullable=False)
    telegram_binding_id = Column(String(128), nullable=False)
    order_id = Column(Integer, nullable=False, index=True)
    order_name = Column(String(128), nullable=False)
    company_id = Column(Integer, nullable=False)
    order_version = Column(String(64), nullable=False)
    message_id = Column(Integer, nullable=True)
    requester_user_id = Column(Integer, nullable=True)
    requester_chat_id = Column(BigInteger, nullable=True)
    requester_binding_id = Column(String(128), nullable=True)
    active = Column(Integer, nullable=False, default=1)
    created_at = Column(Float, nullable=False, default=time.time)


def sale_pdf_keyboard(
    token: str,
    *,
    can_request_approval: bool,
    reconciliation_status: str | None = None,
    order_url: str | None = None,
) -> list[list[dict[str, str]]]:
    if reconciliation_status == "mismatch":
        row = [{"text": "Chấp nhận bản Odoo", "callback_data": f"qacc:{token}"}]
        if order_url:
            row.append({"text": "Mở trên Odoo", "url": order_url})
        return [row]
    if reconciliation_status == "check_pending":
        return [[{"text": "Thử kiểm tra lại", "callback_data": f"qrechk:{token}"}]]
    return [[{"text": "Xác nhận gửi duyệt", "callback_data": f"qappr:{token}"}]] if can_request_approval else []


def approver_pdf_keyboard(token: str) -> list[list[dict[str, str]]]:
    return [[
        {"text": "Phê duyệt", "callback_data": f"qgrant:{token}"},
        {"text": "Huỷ duyệt", "callback_data": f"qreject:{token}"},
    ]]


def _order_version(order: dict[str, Any]) -> str:
    version = order.get("write_date")
    if not isinstance(version, str) or not version:
        raise QuotationValidationError("Odoo chưa trả phiên bản ghi của báo giá.")
    # Odoo does not bump sale.order.write_date when only a sale.order.line changes.
    # Include the lines in every newly issued PDF/approval token's revision.
    lines = order.get("lines")
    if not isinstance(lines, list):
        # Older call sites and callback fixtures may supply header metadata
        # only. Real PDF reads always include a list of lines.
        return version
    snapshot = {
        "order_write_date": version,
        "lines": [
            {key: line.get(key) for key in ("id", "write_date", "product_id", "name", "product_uom_qty", "price_unit")}
            for line in sorted(lines, key=lambda item: item.get("id") or 0)
        ],
    }
    return "v2:" + hashlib.sha256(json.dumps(snapshot, sort_keys=True, ensure_ascii=False).encode()).hexdigest()[:61]


def _can_request_approval(settings: Any, order: dict[str, Any]) -> bool:
    if order.get("state") != "draft":
        return False
    if order.get("reconciliation_status") in ("mismatch", "check_pending"):
        return False
    if not getattr(settings, "ENABLE_QUOTATION_APPROVAL_FLOW", False):
        return False
    approval = order.get("approval") or {}
    # A rejected quotation may be edited and explicitly resubmitted. The
    # submit handler verifies that edit before invoking Studio's revoke action.
    return approval.get("status") not in ("pending", "approved")


def _feedback_edit_required(sf, order_id: int, company_id: int, version: str) -> bool:
    with sf() as db:
        return db.query(QuoteApprovalDelivery).filter_by(
            order_id=order_id, company_id=company_id,
        ).filter(QuoteApprovalDelivery.token.like('qfb_%'),
                 QuoteApprovalDelivery.status.in_(['recorded', 'delivered', 'delivery_unknown'])).first() is not None


def _mark_feedback_edited(sf, order_id: int, company_id: int) -> None:
    # This is Gateway's workflow state. Studio remains not_requested until the
    # sale explicitly presses the new PDF's approval button.
    with sf() as db:
        db.query(QuoteApprovalDelivery).filter_by(
            order_id=order_id, company_id=company_id, status='delivered',
        ).filter(QuoteApprovalDelivery.token.like('qfb_%')).update(
            {'status': 'sale_edited'}, synchronize_session=False,
        )
        db.commit()


def _recover_verified_legacy_edit(ctx, sf, order: dict[str, Any], company_id: int) -> None:
    """Recognize an edit made before this fix using Odoo's own note/line clock.

    Only a verified feedback note followed by a line write by this sale clears
    the old receipt. Absence of evidence leaves the approval button blocked.
    """
    with sf() as db:
        receipts = db.query(QuoteApprovalDelivery).filter_by(
            order_id=order['id'], company_id=company_id, status='delivered',
        ).filter(QuoteApprovalDelivery.token.like('qfb_%')).all()
        candidates = []
        for receipt in receipts:
            if receipt.version.startswith('v2:'):
                return
            approver = db.query(User).filter_by(
                tenant=ctx.user.tenant, database=ctx.user.database,
                odoo_uid=receipt.approver_user_id,
            ).first()
            if not approver:
                return
            candidates.append((receipt.token, receipt, approver.name))
    if not candidates:
        return
    adapter = QuotationApproval(ctx.service.client, ctx.user.odoo_uid, ctx.secret, company_id)
    for token, receipt, approver_name in candidates:
        note_id = _verified_feedback_note(adapter, receipt, order, approver_name)
        if note_id is None:
            return
        notes = adapter.call('mail.message', 'read', [[note_id]], fields=['id', 'create_date'])
        if len(notes) != 1 or not notes[0].get('create_date'):
            return
        note_date = notes[0]['create_date']
        edited = any(
            line.get('write_date') and line['write_date'] > note_date
            and _m2o(line.get('write_uid')) == ctx.user.odoo_uid
            for line in order.get('lines') or []
        )
        if not edited:
            return
    with sf() as db:
        db.query(QuoteApprovalDelivery).filter(
            QuoteApprovalDelivery.token.in_([item[0] for item in candidates]),
            QuoteApprovalDelivery.status == 'delivered',
        ).update({'status': 'sale_edited'}, synchronize_session=False)
        db.commit()


def issue_sale_pdf_token(
    sf,
    *,
    user_id: int,
    tenant: str,
    database: str,
    scope: TelegramScope,
    order: dict[str, Any],
    company_id: int,
) -> str:
    token = secrets.token_hex(12)
    version = _order_version(order)
    with sf() as db:
        db.query(QuotationPdfToken).filter_by(
            role="sale",
            user_id=user_id,
            tenant=tenant,
            database=database,
            order_id=order["id"],
            active=1,
        ).update({"active": 0})
        db.add(
            QuotationPdfToken(
                token=token,
                role="sale",
                user_id=user_id,
                tenant=tenant,
                database=database,
                chat_id=scope.chat_id,
                telegram_binding_id=scope.telegram_binding_id,
                order_id=order["id"],
                order_name=str(order.get("name") or order["id"]),
                company_id=company_id,
                order_version=version,
                active=1,
                created_at=time.time(),
            )
        )
        db.commit()
    return token


def mark_pdf_token_delivered(sf, token: str, sent: dict[str, Any]) -> None:
    message_id = sent.get("message_id") if isinstance(sent, dict) else None
    if type(message_id) is not int:
        raise ValueError("Telegram did not confirm the PDF message ID")
    with sf() as db:
        row = db.get(QuotationPdfToken, token)
        if row is None:
            raise ValueError("PDF token is no longer persisted")
        row.message_id = message_id
        db.commit()


def _load_valid_token(
    sf,
    *,
    token: str,
    role: str,
    user_id: int,
    tenant: str,
    database: str,
    scope: TelegramScope,
) -> QuotationPdfToken | None:
    if not isinstance(token, str) or not TOKEN_RE.fullmatch(token):
        return None
    with sf() as db:
        row = db.get(QuotationPdfToken, token)
        if not row or row.role != role or row.active != 1:
            return None
        if (
            row.user_id != user_id
            or row.tenant != tenant
            or row.database != database
            or row.chat_id != scope.chat_id
            or row.telegram_binding_id != scope.telegram_binding_id
        ):
            return None
        if time.time() - (row.created_at or 0) > TOKEN_TTL_SECONDS:
            return None
        return row


def _read_order_for_token(ctx, order_id: int, company_id: int) -> dict[str, Any]:
    svc = QuotationService(ctx.service.client, ctx.user.odoo_uid, ctx.secret)
    chosen_company, _ = svc._companies(company_id)
    schema = svc._schema("sale.order")
    fields = [
        f for f in (
            "id", "name", "state", "write_date", "write_uid", "create_uid", "user_id", "company_id", "currency_id",
            "amount_untaxed", "amount_tax", "amount_total", "order_line", "partner_id", "pricelist_id",
            "validity_date", "payment_term_id", *OPTIONAL_FIELDS,
        )
        if f in schema or f == "id"
    ]
    rows = svc._rpc(
        "sale.order",
        "search_read",
        [[("id", "=", order_id), ("company_id", "=", chosen_company)]],
        chosen_company,
        fields=fields,
        limit=1,
    )
    if len(rows) != 1:
        raise OdooAccessError("Không tìm thấy hoặc không có quyền đọc báo giá này trên Odoo.")
    order = dict(rows[0])
    line_schema = svc._schema("sale.order.line")
    line_fields = [
        f for f in ("id", "write_date", "write_uid", "product_id", "name", "product_uom_qty", "price_unit", "discount", "tax_id", "tax_ids", "product_uom", "product_uom_id", "price_subtotal", "price_total", "customer_lead")
        if f in line_schema or f == "id"
    ]
    order["lines"] = (
        svc._rpc("sale.order.line", "read", [order.get("order_line") or []], chosen_company, fields=line_fields)
        if order.get("order_line")
        else []
    )
    order["url"] = f"{ctx.user.tenant.rstrip('/')}/web#id={order_id}&model=sale.order&view_type=form"
    return order


def _pdf_caption(order: dict[str, Any], prefix: str | None = None) -> str:
    labels = {
        "draft": "Báo giá nháp",
        "sent": "Đã gửi tới khách hàng",
        "sale": "Đơn bán đã xác nhận",
        "cancel": "Đã hủy",
    }
    state_lbl = labels.get(order.get("state"), str(order.get("state") or "nháp"))
    lines = [prefix] if prefix else []
    lines.append(f"Báo giá {order.get('name')} · {state_lbl}")
    if order.get("amount_total") is not None:
        currency = order.get("currency_id") or []
        cur_lbl = currency[1] if isinstance(currency, list | tuple) and len(currency) > 1 else ""
        lines.append(f"Tổng tiền: {order['amount_total']} {cur_lbl}".strip())
    if order.get("reconciliation_status") == "mismatch" and order.get("reconciliation_diffs"):
        from app.quotations.reconciliation import format_reconciliation_diff
        lines.append(format_reconciliation_diff(order["reconciliation_diffs"]))
    elif order.get("reconciliation_status") == "check_pending":
        lines.append("Chưa đọc lại được báo giá từ Odoo để đối chiếu. Đã tạm khóa gửi duyệt.")
    if order.get("approval"):
        st = order["approval"].get("status")
        lines.append("Duyệt nội bộ: " + APPROVAL_LABELS.get(st, APPROVAL_LABELS["unknown"]))
    if order.get("url"):
        lines.append(order["url"])
    return "\n".join(lines)


def open_sale_pdf(request, ctx, user_id: int, scope: TelegramScope, token: str) -> dict[str, Any]:
    sf = request.app.state.session_factory
    row = _load_valid_token(
        sf, token=token, role="sale", user_id=user_id,
        tenant=ctx.user.tenant, database=ctx.user.database, scope=scope,
    )
    if not row:
        return {"status": "stale", "message": "Nút PDF này đã cũ hoặc không thuộc tài khoản của bạn. Hãy gửi lại PDF mới."}
    order = _read_order_for_token(ctx, row.order_id, row.company_id)
    if _order_version(order) != row.order_version:
        return {"status": "stale", "message": f"Báo giá {order['name']} đã thay đổi kể từ bản PDF này. Hãy dùng bản PDF mới nhất."}
    if order.get("state") != "draft":
        return {"status": "locked", "message": f"Báo giá {order['name']} không còn ở trạng thái nháp nên không thể chỉnh sửa qua PDF."}
    optional_items = QuotationService(ctx.service.client, ctx.user.odoo_uid, ctx.secret).optional_current(
        order['id'], row.company_id)
    def _m2o_name(val: Any) -> str:
        return str(val[1]) if isinstance(val, (list, tuple)) and len(val) > 1 and val[1] else ""

    return {
        "status": "OK",
        "order_id": order["id"],
        "name": order["name"],
        "version": _order_version(order),
        "company_id": row.company_id,
        "lines": order["lines"],
        "optional_items": optional_items,
        "core_summary": {
            "partner": _m2o_name(order.get("partner_id")),
            "pricelist": _m2o_name(order.get("pricelist_id")),
            "validity_date": str(order.get("validity_date") or ""),
            "payment_term": _m2o_name(order.get("payment_term_id")),
        },
    }


def resolve_sale_pdf_context(request, ctx, user_id: int, scope: TelegramScope, *,
                             name: str | None = None,
                             reply_to_message_id: int | None = None) -> dict[str, Any]:
    """Select only a delivered PDF from this authenticated private chat."""
    sf = request.app.state.session_factory
    with sf() as db:
        rows = db.query(QuotationPdfToken).filter_by(
            role='sale', user_id=user_id, tenant=ctx.user.tenant,
            database=ctx.user.database, chat_id=scope.chat_id,
            telegram_binding_id=scope.telegram_binding_id, active=1,
        ).filter(QuotationPdfToken.message_id.isnot(None)).order_by(
            QuotationPdfToken.created_at.desc()).all()
        candidates = [(row.token, row.order_name, row.message_id, row.created_at)
                      for row in rows if time.time() - (row.created_at or 0) <= TOKEN_TTL_SECONDS]
    if reply_to_message_id is not None:
        candidates = [row for row in candidates if row[2] == reply_to_message_id]
    if name:
        candidates = [row for row in candidates if row[1].upper() == name.upper()]
    if not candidates:
        return {'status': 'not_found', 'message':
                'Chưa xác định được PDF báo giá trong phiên Telegram này. Hãy nêu mã báo giá hoặc trả lời đúng PDF hiện hành.'}
    if not name and reply_to_message_id is None and len(candidates) > 1:
        recent = [row for row in candidates if time.time() - row[3] <= 30 * 60]
        if len(recent) == 1:
            candidates = recent
        else:
            names = ', '.join(sorted({row[1] for row in candidates}))
            return {'status': 'ambiguous', 'message':
                    f'Bạn muốn sửa báo giá nào? Hãy nêu mã báo giá hoặc trả lời PDF tương ứng: {names}.'}
    if len(candidates) != 1:
        return {'status': 'ambiguous', 'message':
                'Có nhiều PDF phù hợp. Hãy trả lời trực tiếp đúng PDF báo giá cần sửa.'}
    token = candidates[0][0]
    opened = open_sale_pdf(request, ctx, user_id, scope, token)
    return {'token': token, **opened} if opened.get('status') == 'OK' else opened


def retry_sale_pdf(
    request,
    ctx,
    user_id: int,
    scope: TelegramScope,
    *,
    order_id: int | None = None,
    name: str | None = None,
    company_id: int | None = None,
) -> dict[str, Any]:
    settings = request.app.state.settings
    sf = request.app.state.session_factory
    svc = QuotationService(ctx.service.client, ctx.user.odoo_uid, ctx.secret)
    chosen_company, _ = svc._companies(company_id)
    with sf() as db:
        bound_telegram_user(db, user_id, scope)
    if order_id is None:
        if not name or not str(name).strip():
            raise QuotationValidationError("Cần cung cấp mã hoặc ID báo giá để gửi lại PDF.")
        found = svc.status_by_name(str(name).strip(), chosen_company)
        if found.get("status") != "OK":
            return {"status": "error", "message": found.get("message") or "Không tìm thấy báo giá trên Odoo."}
        order_id = found["result"]["id"]
    with sf() as db:
        linked = db.query(QuotationRecordLink).filter_by(
            user_id=user_id, tenant=ctx.user.tenant, database=ctx.user.database,
            order_id=order_id, company_id=chosen_company,
        ).first()
    order = _read_order_for_token(ctx, _id(order_id, "order_id"), chosen_company)
    if linked is None:
        creator = order.get('create_uid')
        creator_uid = creator[0] if isinstance(creator, (list, tuple)) and creator else None
        with sf() as db:
            web_token = db.query(QuotationPdfToken).filter_by(
                role='sale', user_id=user_id,
                tenant=ctx.user.tenant, database=ctx.user.database,
                order_id=order_id, company_id=chosen_company).first()
        if creator_uid != ctx.user.odoo_uid or web_token is None:
            return {"status": "stale", "message":
                    "Báo giá không thuộc bản nháp đã tạo hoặc liên kết từ tài khoản này."}
    if order.get("state") != "draft":
        return {"status": "locked", "message": "Báo giá không còn ở trạng thái nháp."}
    version = _order_version(order)
    with sf() as db:
        edit_marker = db.query(QuotationPdfToken).filter_by(
            role='odoo_edit', tenant=ctx.user.tenant, database=ctx.user.database,
            order_id=order_id, user_id=user_id, order_version=version).order_by(
                QuotationPdfToken.created_at.desc()).first()
        marker_token = edit_marker.token if edit_marker else None
        marker_state = edit_marker.active if edit_marker else None
    if marker_state == 3:
        return {'status': 'delivery_unknown', 'message':
                f'Chưa rõ PDF mới của {order["name"]} đã tới Telegram chưa. Hãy đối chiếu chat trước khi gửi lại.'}
    if getattr(settings, "ENABLE_QUOTATION_APPROVAL_FLOW", False):
        order["approval"] = read_approval_status(ctx, order)
        if _feedback_edit_required(sf, order['id'], chosen_company, _order_version(order)):
            _recover_verified_legacy_edit(ctx, sf, order, chosen_company)
    filename, content = render_quotation_pdf(ctx, order)
    if marker_token and marker_state == 2:
        with sf() as db:
            claimed = db.query(QuotationPdfToken).filter_by(
                token=marker_token, role='odoo_edit', active=2).update({'active': 3})
            db.commit()
        if claimed != 1:
            return {'status': 'delivery_unknown', 'message':
                    'Một yêu cầu gửi lại PDF đang được xử lý; chưa gửi lần thứ hai.'}
    try:
        token = issue_sale_pdf_token(
            sf, user_id=user_id, tenant=ctx.user.tenant, database=ctx.user.database,
            scope=scope, order=order, company_id=chosen_company,
        )
    except Exception:
        if marker_token and marker_state == 2:
            with sf() as db:
                db.query(QuotationPdfToken).filter_by(token=marker_token, active=3).update(
                    {'active': 2})
                db.commit()
        raise
    from app.quotations.reconciliation import get_order_reconciliation
    rec_state = get_order_reconciliation(
        sf, tenant=ctx.user.tenant, database=ctx.user.database,
        order_id=order["id"], company_id=chosen_company,
    )
    if rec_state:
        order["reconciliation_status"] = rec_state["status"]
        order["reconciliation_diffs"] = rec_state["diffs"]
    can_approve = ((marker_token is not None or _can_request_approval(settings, order))
                   and order.get("reconciliation_status") not in ("mismatch", "check_pending")
                   and not _feedback_edit_required(sf, order['id'], chosen_company, version))
    keyboard = (
        sale_pdf_keyboard(
            token,
            can_request_approval=can_approve,
            reconciliation_status=order.get("reconciliation_status"),
            order_url=order.get("url"),
        )
        if order.get("state") == "draft"
        else None
    )
    client = TelegramClient(settings.TELEGRAM_BOT_TOKEN)
    try:
        sent = client.send_document(
            scope.chat_id,
            filename,
            content,
            caption=_pdf_caption(order),
            content_type="application/pdf",
            inline_keyboard=keyboard,
        )
        mark_pdf_token_delivered(sf, token, sent)
    except TelegramDeliveryUnknownError:
        if marker_token:
            with sf() as db:
                db.query(QuotationPdfToken).filter_by(token=marker_token).update({'active': 3})
                db.commit()
        return {'status': 'delivery_unknown', 'message':
                f'Chưa rõ Telegram đã nhận PDF của {order["name"]}; không tự gửi lại.'}
    except TelegramError:
        if marker_token and marker_state == 2:
            with sf() as db:
                db.query(QuotationPdfToken).filter_by(token=marker_token).update({'active': 2})
                db.commit()
        return {'status': 'error', 'message':
                f'Chưa gửi được PDF của {order["name"]}; báo giá Odoo không bị tạo hoặc sửa lại.'}
    except Exception:
        if marker_token:
            with sf() as db:
                db.query(QuotationPdfToken).filter_by(token=marker_token).update({'active': 3})
                db.commit()
        return {'status': 'delivery_unknown', 'message':
                f'Chưa xác định được kết quả gửi PDF của {order["name"]}; không tự gửi lại.'}
    if marker_token:
        message_id = sent.get('message_id') if isinstance(sent, dict) else None
        with sf() as db:
            db.query(QuotationPdfToken).filter_by(token=marker_token).update(
                {'active': 0, 'message_id': message_id})
            db.commit()
    return {"status": "sent", "order_id": order["id"], "name": order["name"]}


def edit_sale_pdf(
    request,
    ctx,
    user_id: int,
    scope: TelegramScope,
    *,
    token: str,
    line_id: int | None = None,
    quantity: float | None = None,
    price_unit: float | None = None,
    payment_term_id: int | None = None,
    pricelist_id: int | None = None,
    validity_date: str | None = None,
    optional_fields: dict[str, Any] | None = None,
) -> dict[str, Any]:
    settings = request.app.state.settings
    sf = request.app.state.session_factory
    row = _load_valid_token(
        sf, token=token, role="sale", user_id=user_id,
        tenant=ctx.user.tenant, database=ctx.user.database, scope=scope,
    )
    if not row:
        return {"status": "stale", "message": "Nút PDF này đã cũ hoặc không còn hiệu lực. Hãy gửi lại PDF mới."}
    svc = QuotationService(ctx.service.client, ctx.user.odoo_uid, ctx.secret)
    company_id = row.company_id
    order = _read_order_for_token(ctx, row.order_id, company_id)
    if _order_version(order) != row.order_version:
        return {"status": "stale", "message": f"Báo giá {order['name']} đã được cập nhật ở nơi khác. Hãy lấy PDF mới trước khi sửa."}
    if order.get("state") != "draft":
        return {"status": "locked", "message": f"Báo giá {order['name']} không còn là bản nháp nên không thể chỉnh sửa."}
    line_edit = line_id is not None or quantity is not None or price_unit is not None
    line_values: dict[str, float] = {}
    old_line = None
    if line_edit:
        lid = _id(line_id, "line_id")
        if quantity is not None:
            line_values['product_uom_qty'] = _number(quantity, "Số lượng", positive=True)
        if price_unit is not None:
            line_values['price_unit'] = _number(price_unit, "Đơn giá")
        if not line_values:
            raise QuotationValidationError("Chưa xác định số lượng hoặc đơn giá cần sửa.")
        old_line = next((item for item in order.get('lines') or [] if item.get('id') == lid), None)
        if lid not in (order.get("order_line") or []) or old_line is None:
            raise QuotationValidationError("Dòng sản phẩm không thuộc báo giá đã chọn.")
    if getattr(settings, "ENABLE_QUOTATION_APPROVAL_FLOW", False):
        approval = read_approval_status(ctx, order)
        if approval.get("status") == "pending":
            # Validate the requested edit and Odoo write rights before closing
            # the old Studio request. Invalid input must leave it untouched.
            if line_edit:
                if not svc._rpc("sale.order.line", "check_access_rights", ["write", False]):
                    raise OdooAccessError("Tài khoản không có quyền cập nhật dòng báo giá.")
            elif payment_term_id is not None:
                svc._record("account.payment.term", _id(payment_term_id, "payment_term_id"),
                            company_id, ["id", "display_name"])
            elif pricelist_id is not None:
                svc._record("product.pricelist", _id(pricelist_id, "pricelist_id"),
                            company_id, ["id", "display_name"])
            elif validity_date is not None:
                if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", str(validity_date).strip()):
                    raise QuotationValidationError("Ngày hết hạn báo giá phải có định dạng YYYY-MM-DD.")
            elif optional_fields:
                if not svc._optional_values(optional_fields, company_id):
                    raise QuotationValidationError("Không có trường tùy chọn hợp lệ để cập nhật.")
            else:
                raise QuotationValidationError("Chưa xác định thông tin cần chỉnh sửa trên báo giá.")
            if not svc._rpc("sale.order", "check_access_rights", ["write", False]):
                raise OdooAccessError("Tài khoản không có quyền cập nhật báo giá trên Odoo.")
            from app.quotations.event_sync import open_odoo_note_edit_request
            ready = open_odoo_note_edit_request(sf, ctx, row, order)
            if ready['status'] != 'ready':
                return ready
        elif approval.get("status") == "approved":
            return {
                "status": "locked",
                "message": f"Báo giá {order['name']} đang chờ duyệt hoặc đã được duyệt nội bộ nên không thể sửa trực tiếp.",
            }

    if not svc._rpc("sale.order", "check_access_rights", ["write", False]):
        raise OdooAccessError("Tài khoản không có quyền cập nhật báo giá trên Odoo.")

    if line_edit:
        if not svc._rpc("sale.order.line", "check_access_rights", ["write", False]):
            raise OdooAccessError("Tài khoản không có quyền cập nhật dòng báo giá.")
        svc._rpc("sale.order.line", "write", [[lid], line_values], company_id)
    elif payment_term_id is not None:
        ptid = _id(payment_term_id, "payment_term_id")
        svc._record("account.payment.term", ptid, company_id, ["id", "display_name"])
        svc._rpc("sale.order", "write", [[order["id"]], {"payment_term_id": ptid}], company_id)
    elif pricelist_id is not None:
        plid = _id(pricelist_id, "pricelist_id")
        svc._record("product.pricelist", plid, company_id, ["id", "display_name"])
        old_plid = _m2o(order.get("pricelist_id"))
        svc._rpc("sale.order", "write", [[order["id"]], {"pricelist_id": plid}], company_id)
        if old_plid != plid:
            # Always recompute ALL line prices (including manual prices) when switching to a different pricelist.
            svc._rpc("sale.order", "action_update_prices", [[order["id"]]], company_id)
    elif validity_date is not None:
        vdate = str(validity_date).strip()
        if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", vdate):
            raise QuotationValidationError("Ngày hết hạn báo giá phải có định dạng YYYY-MM-DD.")
        svc._rpc("sale.order", "write", [[order["id"]], {"validity_date": vdate}], company_id)
    elif optional_fields:
        vals = svc._optional_values(optional_fields, company_id)
        if not vals:
            raise QuotationValidationError("Không có trường tùy chọn hợp lệ để cập nhật.")
        svc._rpc("sale.order", "write", [[order["id"]], vals], company_id)
    else:
        raise QuotationValidationError("Chưa xác định thông tin cần chỉnh sửa trên báo giá.")

    # Invalidate all old tokens for this quotation across tenant/database
    with sf() as db:
        db.query(QuotationPdfToken).filter_by(
            tenant=ctx.user.tenant, database=ctx.user.database, order_id=order["id"], active=1,
        ).update({"active": 0})
        db.commit()

    updated = _read_order_for_token(ctx, order["id"], company_id)
    if line_edit:
        verified_line = next((item for item in updated['lines'] if item['id'] == lid), None)
        expected_line = {field: line_values.get(field, old_line[field])
                         for field in ('product_uom_qty', 'price_unit')}
        if not verified_line or any(
                abs(float(verified_line[field]) - expected) > 1e-6
                for field, expected in expected_line.items()):
            return {'status': 'saved_pdf_failed', 'order_id': order['id'], 'name': order['name'],
                    'message': f"Chưa xác minh được số lượng và đơn giá của báo giá {order['name']} sau khi sửa trên Odoo. Hãy kiểm tra Odoo trước khi gửi duyệt."}
    from app.quotations.event_sync import record_odoo_note_telegram_edit
    record_odoo_note_telegram_edit(sf, row, updated)
    _mark_feedback_edited(sf, order['id'], company_id)
    from app.quotations.reconciliation import compare_snapshots, get_order_reconciliation, record_reconciliation_result
    rec_state = get_order_reconciliation(
        sf, tenant=ctx.user.tenant, database=ctx.user.database,
        order_id=order['id'], company_id=company_id,
    )
    if rec_state and rec_state['status'] in ('mismatch', 'check_pending'):
        if rec_state.get('confirmed_snapshot'):
            new_diffs = compare_snapshots(rec_state['confirmed_snapshot'], updated)
            new_rec_status = 'mismatch' if new_diffs else 'matched'
            record_reconciliation_result(
                sf, rec_state['user_id'], rec_state['operation_id'],
                status=new_rec_status, diffs=new_diffs, actual_order=updated,
                order_version=_order_version(updated),
            )
            updated['reconciliation_status'] = new_rec_status
            updated['reconciliation_diffs'] = new_diffs
        else:
            updated['reconciliation_status'] = rec_state['status']
            updated['reconciliation_diffs'] = rec_state['diffs']
    if getattr(settings, "ENABLE_QUOTATION_APPROVAL_FLOW", False):
        updated["approval"] = read_approval_status(ctx, updated)
    try:
        filename, content = render_quotation_pdf(ctx, updated)
        new_token = issue_sale_pdf_token(
            sf, user_id=user_id, tenant=ctx.user.tenant, database=ctx.user.database,
            scope=scope, order=updated, company_id=company_id,
        )
        keyboard = sale_pdf_keyboard(
            new_token,
            can_request_approval=_can_request_approval(settings, updated),
            reconciliation_status=updated.get('reconciliation_status'),
            order_url=updated.get('url'),
        )
        sent = TelegramClient(settings.TELEGRAM_BOT_TOKEN).send_document(
            scope.chat_id,
            filename,
            content,
            caption=_pdf_caption(updated, prefix=f"Đã cập nhật báo giá {updated['name']}."),
            content_type="application/pdf",
            inline_keyboard=keyboard,
        )
        mark_pdf_token_delivered(sf, new_token, sent)
        return {"status": "sent", "order_id": updated["id"], "name": updated["name"]}
    except Exception as exc:
        logger.warning("Saved quote edited on Odoo but PDF resend failed: %s", type(exc).__name__)
        return {
            "status": "saved_pdf_failed",
            "order_id": updated["id"],
            "name": updated["name"],
            "message": f"Đã lưu thay đổi trên báo giá {updated['name']} nhưng chưa gửi được PDF mới. Bạn có thể nhắn 'Gửi lại PDF {updated['name']}'.",
        }


def _find_approver_uids(adapter: QuotationApproval, state: dict[str, Any]) -> set[int]:
    approved = {entry["rule_id"][0] for entry in state.get("entries") or []
                if entry.get("approved") is True and entry.get("rule_id")}
    remaining = [rule for rule in state.get("rules") or [] if rule["id"] not in approved]
    if not remaining:
        return set()
    order = min(int(rule.get("notification_order") or 1) for rule in remaining)
    return _approver_uids_for_rules(adapter, [rule for rule in remaining
                                              if int(rule.get('notification_order') or 1) == order])


def _approver_uids_for_rules(adapter, rules) -> set[int]:
    uids: set[int] = set()
    for rule in rules:
        for uid in rule.get("approver_ids") or []:
            if isinstance(uid, int):
                uids.add(uid)
        grp = _m2o(rule.get("approval_group_id"))
        if grp:
            try:
                groups = adapter.call("res.groups", "read", [[grp]], fields=["users"])
                if groups and isinstance(groups[0].get("users"), list):
                    uids.update(u for u in groups[0]["users"] if isinstance(u, int))
            except OdooError:
                pass
    return uids


def _can_receive_approval(settings, sf, person, order_id: int, company_id: int, state: dict[str, Any]) -> bool:
    """Verify each recipient with that recipient's own Odoo credential."""
    from app.models import OdooCredential
    from app.odoo.client import OdooClient
    from app.security import decrypt_secret

    with sf() as db:
        credential = db.query(OdooCredential).filter_by(user_id=person.id).first()
        if credential is None:
            return False
        secret = decrypt_secret(credential.encrypted_secret, settings.ENCRYPTION_KEY)
    own = QuotationApproval(OdooClient(person.tenant, person.database), person.odoo_uid,
                            secret, company_id).inspect(order_id)
    approved = {entry["rule_id"][0] for entry in state.get("entries") or []
                if entry.get("approved") is True and entry.get("rule_id")}
    remaining = [rule for rule in state.get("rules") or [] if rule["id"] not in approved]
    if not remaining:
        return False
    order = min(int(rule.get("notification_order") or 1) for rule in remaining)
    pending_rules = {rule["id"] for rule in remaining
                     if int(rule.get("notification_order") or 1) == order}
    return bool(own["status"] == "pending" and own["requests"]
                and any(rule["id"] in pending_rules and rule.get("can_validate") is True
                        for rule in own["rules"]))


def _deliver_pending_approval_pdfs(request, ctx, adapter, state, order,
                                   requester_user_id, requester_chat_id,
                                   requester_binding_id, requester_name,
                                   *, telegram_client=None):
    """Send only the current Studio step, reusing confirmed deliveries on retries."""
    settings = request.app.state.settings
    sf = request.app.state.session_factory
    approved = {entry['rule_id'][0] for entry in state.get('entries') or []
                if entry.get('approved') is True and entry.get('rule_id')}
    remaining = [rule for rule in state.get('rules') or [] if rule['id'] not in approved]
    current_order = min((int(rule.get('notification_order') or 1) for rule in remaining), default=None)
    approver_uids = _find_approver_uids(adapter, state)
    later_uids = _approver_uids_for_rules(adapter, [rule for rule in remaining
        if current_order is not None and int(rule.get('notification_order') or 1) > current_order]) - approver_uids
    delivered_count = uncertain_count = 0
    delivered_names: list[str] = []
    uncertain_names: list[str] = []
    missing_names: list[str] = []
    failed_names: list[str] = []
    later_names: list[str] = []
    if not approver_uids:
        return delivered_count, uncertain_count, missing_names, failed_names, delivered_names, later_names, uncertain_names
    try:
        all_uids = approver_uids | later_uids
        people = adapter.call("res.users", "search_read", [[("id", "in", sorted(all_uids))]],
                              fields=["id", "name"], limit=len(all_uids))
        names = {person["id"]: person["name"] for person in people}
    except OdooError:
        names = {}
    later_names = [names.get(uid, f'Odoo #{uid}') for uid in sorted(later_uids)]
    if not settings.TELEGRAM_BOT_TOKEN:
        failed_names = [names.get(uid, f'Odoo #{uid}') for uid in sorted(approver_uids)]
        return delivered_count, uncertain_count, missing_names, failed_names, delivered_names, later_names, uncertain_names
    try:
        filename, pdf_bytes = render_quotation_pdf(ctx, order)
        client = telegram_client or TelegramClient(settings.TELEGRAM_BOT_TOKEN)
        with sf() as db:
            targets = (
                db.query(User, TelegramConnection)
                .join(TelegramConnection, TelegramConnection.user_id == User.id)
                .filter(
                    User.active.is_(True),
                    User.tenant == ctx.user.tenant,
                    User.database == ctx.user.database,
                    User.odoo_uid.in_(list(approver_uids)),
                    TelegramConnection.status == "connected",
                ).all()
            )
        linked_uids = {person.odoo_uid for person, connection in targets
                       if connection.binding_id and connection.private_chat_id}
        missing_names = [names.get(uid, f"Odoo #{uid}") for uid in sorted(approver_uids - linked_uids)]
        seen_user_ids: set[int] = set()
        for approver_user, tg_conn in targets:
            if not tg_conn.binding_id or not tg_conn.private_chat_id:
                continue
            if approver_user.id in seen_user_ids:
                continue
            seen_user_ids.add(approver_user.id)
            try:
                if not _can_receive_approval(settings, sf, approver_user,
                                             order["id"], _m2o(order["company_id"]), state):
                    continue
            except OdooError as exc:
                logger.warning("Could not verify approver %s: %s", approver_user.id, type(exc).__name__)
                failed_names.append(names.get(approver_user.odoo_uid, f"Odoo #{approver_user.odoo_uid}"))
                continue
            with sf() as db:
                previous = db.query(QuotationPdfToken).filter_by(
                    role="approver", user_id=approver_user.id,
                    tenant=ctx.user.tenant, database=ctx.user.database,
                    order_id=order["id"], order_version=_order_version(order),
                    active=1,
                ).order_by(QuotationPdfToken.created_at.desc()).first()
                if previous:
                    if previous.message_id is not None:
                        delivered_count += 1
                        delivered_names.append(names.get(approver_user.odoo_uid, f'Odoo #{approver_user.odoo_uid}'))
                    else:
                        uncertain_count += 1
                        uncertain_names.append(names.get(approver_user.odoo_uid, f'Odoo #{approver_user.odoo_uid}'))
                    continue
                appr_token = secrets.token_hex(12)
                db.add(QuotationPdfToken(
                    token=appr_token, role="approver", user_id=approver_user.id,
                    tenant=ctx.user.tenant, database=ctx.user.database,
                    chat_id=tg_conn.private_chat_id,
                    telegram_binding_id=tg_conn.binding_id,
                    order_id=order["id"], order_name=order["name"],
                    company_id=_m2o(order["company_id"]),
                    order_version=_order_version(order),
                    requester_user_id=requester_user_id,
                    requester_chat_id=requester_chat_id,
                    requester_binding_id=requester_binding_id,
                    active=1, created_at=time.time(),
                ))
                db.commit()
            try:
                sent = client.send_document(
                    tg_conn.private_chat_id, filename, pdf_bytes,
                    caption=_pdf_caption(order, prefix=(
                        f"📋 Yêu cầu phê duyệt báo giá {order['name']} từ {requester_name}.")),
                    content_type="application/pdf",
                    inline_keyboard=approver_pdf_keyboard(appr_token),
                )
                mark_pdf_token_delivered(sf, appr_token, sent)
                delivered_count += 1
                delivered_names.append(names.get(approver_user.odoo_uid, f'Odoo #{approver_user.odoo_uid}'))
            except Exception as exc:
                if isinstance(exc, TelegramError) and not isinstance(exc, TelegramDeliveryUnknownError):
                    with sf() as db:
                        db.query(QuotationPdfToken).filter_by(token=appr_token).update({"active": 0})
                        db.commit()
                    failed_names.append(names.get(approver_user.odoo_uid, f"Odoo #{approver_user.odoo_uid}"))
                else:
                    uncertain_count += 1
                    uncertain_names.append(names.get(approver_user.odoo_uid, f'Odoo #{approver_user.odoo_uid}'))
                logger.warning("Could not deliver approval PDF to approver %s: %s",
                               approver_user.id, type(exc).__name__)
    except Exception as exc:
        logger.warning("Could not render PDF for approver delivery: %s", type(exc).__name__)
        failed_names.extend(names.get(uid, f'Odoo #{uid}') for uid in sorted(approver_uids)
                            if names.get(uid, f'Odoo #{uid}') not in delivered_names + missing_names + failed_names)
    return delivered_count, uncertain_count, missing_names, failed_names, delivered_names, later_names, uncertain_names


def _reopen_studio_after_rejection(request, ctx, row, order, state, scope):
    """Revoke only the prior reviewer's rejection after a verified new PDF."""
    sf = request.app.state.session_factory
    settings = request.app.state.settings
    with sf() as db:
        matches = db.query(QuoteApprovalDelivery).filter_by(
            order_id=row.order_id, company_id=row.company_id, status='rejected',
        ).filter(QuoteApprovalDelivery.token.like('qac_%')).order_by(
            QuoteApprovalDelivery.created_at.desc()).all()
        current = [item for item in matches if item.odoo_entry_id and any(
            entry.get('id') == item.odoo_entry_id and entry.get('approved') is False
            for entry in state.get('entries') or [])]
        if len(current) != 1:
            return {'status': 'stale', 'message':
                    'Không xác minh được đúng một quyết định từ chối Studio để Thu hồi. Cần đối soát Odoo.'}
        rejected = current[0]
        if (row.order_version == rejected.version or
                row.created_at <= rejected.created_at):
            return {'status': 'edit_required', 'message':
                    f'Báo giá {order["name"]} cần được sale sửa và nhận PDF mới trước khi gửi duyệt lại.'}
        prior_pdf = db.get(QuotationPdfToken, rejected.pdf_token)
        reviewer = db.get(User, prior_pdf.user_id) if prior_pdf else None
        if (not prior_pdf or not reviewer or not reviewer.active or not reviewer.credential
                or reviewer.tenant != row.tenant or reviewer.database != row.database
                or reviewer.odoo_uid != rejected.approver_user_id):
            return {'status': 'error', 'message':
                    'Không còn liên kết Odoo hợp lệ của người đã từ chối để Thu hồi trên Studio.'}
        reviewer_uid = reviewer.odoo_uid
        encrypted_secret = reviewer.credential.encrypted_secret
        rule_id, entry_id = rejected.rule_id, rejected.odoo_entry_id
        receipt_key = 'qrv_' + row.token
        prior_receipt = db.get(QuoteApprovalDelivery, receipt_key)
        if prior_receipt is None:
            db.add(QuoteApprovalDelivery(
                token=receipt_key, pdf_token=row.token, rule_id=rule_id,
                approver_user_id=reviewer_uid, order_id=row.order_id,
                company_id=row.company_id, version=row.order_version,
                chat_id=row.chat_id, telegram_user_id=scope.telegram_user_id,
                binding_id=row.telegram_binding_id, status='revoking',
                odoo_entry_id=entry_id, created_at=time.time()))
            try:
                db.commit()
            except IntegrityError:
                return {'status': 'in_progress', 'message':
                        'Thao tác Thu hồi Studio đang được xử lý; chưa gửi yêu cầu duyệt thứ hai.'}
            first_attempt = True
        else:
            first_attempt = False
            if (prior_receipt.odoo_entry_id != entry_id or prior_receipt.rule_id != rule_id
                    or prior_receipt.version != row.order_version):
                return {'status': 'stale', 'message': 'Mốc Thu hồi Studio không khớp PDF hiện hành.'}
    from app.security import decrypt_secret
    reviewer_secret = decrypt_secret(encrypted_secret, settings.ENCRYPTION_KEY)
    reviewer_adapter = QuotationApproval(ctx.service.client, reviewer_uid,
                                         reviewer_secret, row.company_id)
    if first_attempt:
        try:
            reviewer_adapter.revoke_own_rejection(row.order_id, rule_id, entry_id)
        except OdooError as exc:
            logger.warning('Studio revoke needs reconciliation order_id=%s cause=%s',
                           row.order_id, type(exc).__name__)
    try:
        checked = reviewer_adapter.inspect(row.order_id)
    except OdooError:
        checked = None
    if checked is None or any(entry.get('id') == entry_id for entry in checked['entries']):
        with sf() as db:
            db.query(QuoteApprovalDelivery).filter_by(token=receipt_key).update(
                {'status': 'revoke_unknown'})
            db.commit()
        return {'status': 'in_progress', 'message':
                'Chưa xác minh được kết quả Thu hồi trên Studio; không tự lặp thao tác ghi.'}
    with sf() as db:
        db.query(QuoteApprovalDelivery).filter_by(token=receipt_key).update({'status': 'revoked'})
        db.commit()
    return None


def submit_pdf_approval(request, ctx, user_id: int, scope: TelegramScope, token: str) -> dict[str, Any]:
    settings = request.app.state.settings
    if not getattr(settings, "ENABLE_QUOTATION_APPROVAL_FLOW", False):
        return {"status": "error", "message": "Luồng phê duyệt báo giá nội bộ hiện chưa được bật trên Gateway."}
    sf = request.app.state.session_factory
    row = _load_valid_token(
        sf, token=token, role="sale", user_id=user_id,
        tenant=ctx.user.tenant, database=ctx.user.database, scope=scope,
    )
    if not row:
        return {"status": "stale", "message": "Nút gửi duyệt trên PDF này đã cũ. Hãy gửi lại PDF mới."}
    order = _read_order_for_token(ctx, row.order_id, row.company_id)
    if _order_version(order) != row.order_version:
        return {"status": "stale", "message": f"Báo giá {order['name']} đã thay đổi kể từ bản PDF này. Hãy kiểm tra bản PDF mới nhất."}
    if order.get("state") != "draft":
        return {"status": "error", "message": f"Báo giá {order['name']} không ở trạng thái nháp nên không thể gửi duyệt."}

    if _feedback_edit_required(sf, order['id'], row.company_id, row.order_version):
        return {"status": "edit_required", "message":
                f"Báo giá {order['name']} đang chờ sales sửa theo góp ý. Hãy nhập yêu cầu sửa kèm mã báo giá hoặc trả lời PDF; kiểm tra PDF mới rồi mới gửi duyệt lại."}

    from app.quotations.reconciliation import format_reconciliation_diff, get_order_reconciliation
    rec_state = get_order_reconciliation(
        sf, tenant=row.tenant, database=row.database,
        order_id=order["id"], company_id=row.company_id,
    )
    if rec_state and rec_state["status"] in ("mismatch", "check_pending"):
        detail = format_reconciliation_diff(rec_state["diffs"]) if rec_state["status"] == "mismatch" else (
            "Chưa đọc lại được báo giá từ Odoo để đối chiếu."
        )
        return {
            "status": "reconciliation_required",
            "message": f"Đã tạm khóa gửi duyệt báo giá {order['name']}.\n{detail}",
        }

    adapter = QuotationApproval(ctx.service.client, ctx.user.odoo_uid, ctx.secret, row.company_id)
    initial_state = adapter.inspect(order["id"])
    reopened_rejection = initial_state.get('status') == 'rejected'
    if reopened_rejection:
        recovery = _reopen_studio_after_rejection(request, ctx, row, order, initial_state, scope)
        if recovery is not None:
            return recovery
        initial_state = adapter.inspect(order['id'])
        # Native Studio revoke may keep its pending request. Reuse that request
        # for the verified new PDF; do not erase it or create a duplicate.
        if initial_state.get('status') not in ('not_requested', 'pending') or initial_state.get('entries'):
            return {'status': 'in_progress', 'message':
                    'Studio chưa xác nhận vòng duyệt có thể gửi lại; chưa gửi PDF duyệt mới.'}
    if initial_state.get("status") in ("approved", "rejected"):
        return {"status": "stale", "message": "Báo giá đã có kết quả duyệt trên Odoo."}

    # A direct Odoo edit invalidates the prior approval PDF. Re-open its Studio
    # request only after the sale explicitly submits the new, delivered PDF.
    with sf() as db:
        edit_marker = db.query(QuotationPdfToken).filter_by(
            role='odoo_edit', tenant=row.tenant, database=row.database,
            order_id=row.order_id, user_id=row.user_id,
            order_version=row.order_version).filter(
                QuotationPdfToken.message_id.is_not(None)).order_by(
                    QuotationPdfToken.created_at.desc()).first()
        marker_token = edit_marker.token if edit_marker else None
        marker_ready = bool(edit_marker and edit_marker.active == 1)
    if marker_token and not marker_ready:
        if initial_state.get('status') == 'pending':
            if initial_state.get('entries'):
                return {'status': 'stale', 'message':
                        'Odoo còn quyết định duyệt của bản trước khi sửa. Cần kiểm tra/reset vòng duyệt trên Odoo trước khi gửi lại.'}
            request_ids = [item['id'] for item in initial_state.get('requests') or []
                           if type(item.get('id')) is int]
            if request_ids:
                adapter.call('studio.approval.request', 'unlink', [request_ids])
            initial_state = adapter.inspect(order['id'])
            if initial_state.get('status') != 'not_requested' or initial_state.get('requests'):
                return {'status': 'in_progress', 'message':
                        'Odoo chưa xác nhận đã đóng vòng duyệt PDF cũ; chưa gửi PDF mới cho người duyệt.'}
        with sf() as db:
            db.query(QuotationPdfToken).filter_by(token=marker_token, role='odoo_edit',
                                                   active=0).update({'active': 1})
            db.commit()

    if getattr(settings, 'ENABLE_QUOTATION_EVENT_SYNC', False):
        from app.quotations.event_sync import record_order_baseline
        record_order_baseline(sf, row, order)

    business = BusinessService(ctx)
    business.company_id = row.company_id
    key = review_key(business, order)
    digest = commercial_snapshot(business, order)
    op_id = "qappr_" + secrets.token_hex(12)
    with sf() as db:
        existing = db.get(QuotationApprovalReview, key)
        if existing:
            db.delete(existing)
            db.flush()
        db.add(
            QuotationApprovalReview(
                key=key,
                digest=digest,
                operation_id=op_id,
                requester_id=user_id,
                created_at=time.time(),
                verified=0,
            )
        )
        db.commit()

    state = adapter.request(order["id"])
    if state.get("status") != "pending":
        return {"status": "error", "message": "Odoo chưa ghi nhận trạng thái chờ duyệt cho báo giá này."}

    refreshed = _read_order_for_token(ctx, order["id"], row.company_id)
    with sf() as db:
        db.query(QuotationApprovalReview).filter_by(key=key, operation_id=op_id).update({"verified": 1})
        db.commit()

    delivered_count, uncertain_count, missing_names, failed_names, delivered_names, later_names, uncertain_names = _deliver_pending_approval_pdfs(
        request, ctx, adapter, state, refreshed, user_id, scope.chat_id,
        scope.telegram_binding_id, ctx.user.name,
    )
    if delivered_count or uncertain_count:
        from app.quotations.event_sync import QuotationOdooEditRequest
        with sf() as db:
            db.query(QuotationOdooEditRequest).filter_by(
                tenant=row.tenant, database=row.database,
                order_id=row.order_id, company_id=row.company_id,
                creator_user_id=row.user_id).filter(
                QuotationOdooEditRequest.status.in_(('pending', 'opened'))).update(
                    {'status': 'resubmitted'}, synchronize_session=False)
            db.commit()

    lines = [f"Yêu cầu duyệt báo giá {refreshed['name']} đã được ghi trên Odoo."]
    if len(delivered_names) == 1:
        lines.append(f"Đã gửi báo giá {refreshed['name']} cho người phê duyệt: {delivered_names[0]} qua Telegram.")
    elif delivered_names:
        lines.append(f"Đã gửi báo giá {refreshed['name']} cho người phê duyệt qua Telegram:")
        lines.extend('- ' + name for name in delivered_names)
    else:
        lines.append('Hiện chưa xác nhận gửi PDF cho người phê duyệt qua Telegram.')
    if uncertain_count:
        lines.append('Chưa xác định được kết quả gửi PDF cho người phê duyệt; hệ thống không tự gửi trùng:')
        lines.extend('- ' + name for name in uncertain_names)
    if missing_names:
        lines.append('Người phê duyệt chưa liên kết Telegram:')
        lines.extend('- ' + name for name in missing_names)
    if failed_names:
        lines.append('Gửi PDF Telegram thất bại hoặc chưa xác minh được:')
        lines.extend('- ' + name for name in failed_names)
    if later_names:
        lines.append('Người phê duyệt ở bước sau, chưa đến lượt gửi:')
        lines.extend('- ' + name for name in later_names)
    return {"status": "sent", "message": '\n'.join(lines)}


def open_approval_pdf(request, ctx, user_id: int, scope: TelegramScope, token: str) -> dict[str, Any]:
    sf = request.app.state.session_factory
    row = _load_valid_token(
        sf, token=token, role="approver", user_id=user_id,
        tenant=ctx.user.tenant, database=ctx.user.database, scope=scope,
    )
    if not row:
        return {"status": "stale", "message": "Bản duyệt này đã cũ hoặc không còn hiệu lực."}
    order = _read_order_for_token(ctx, row.order_id, row.company_id)
    if _order_version(order) != row.order_version:
        return {"status": "stale", "message": f"Báo giá {order['name']} đã thay đổi. Hãy chờ bản PDF mới."}
    adapter = QuotationApproval(ctx.service.client, ctx.user.odoo_uid, ctx.secret, row.company_id)
    state = adapter.inspect(order["id"])
    candidates = [
        rule for rule in state["rules"]
        if rule.get("can_validate") is True
        and not any(e.get("rule_id", [None])[0] == rule["id"] for e in state["entries"])
    ]
    if state["status"] != "pending" or not candidates:
        return {"status": "stale", "message": f"Báo giá {order['name']} không còn bước duyệt đang chờ cho tài khoản của bạn."}
    return {"status": "OK", "order_id": order["id"], "name": order["name"],
            "version": row.order_version, "company_id": row.company_id,
            "message_id": row.message_id}


def resolve_approver_pdf_context(request, ctx, user_id: int, scope: TelegramScope, *,
                                 name: str | None = None,
                                 reply_to_message_id: int | None = None) -> dict[str, Any]:
    """Select a current approver PDF only from this person's private chat."""
    sf = request.app.state.session_factory
    with sf() as db:
        completed = {item.pdf_token for item in db.query(QuoteApprovalDelivery).filter(
            QuoteApprovalDelivery.token.like('qfb_%'),
            QuoteApprovalDelivery.status == 'delivered',
            QuoteApprovalDelivery.chat_id == scope.chat_id,
            QuoteApprovalDelivery.binding_id == scope.telegram_binding_id,
            QuoteApprovalDelivery.approver_user_id == ctx.user.odoo_uid,
        ).all()} if getattr(ctx.user, 'odoo_uid', None) else set()
        rows = db.query(QuotationPdfToken).filter_by(
            role='approver', user_id=user_id, tenant=ctx.user.tenant,
            database=ctx.user.database, chat_id=scope.chat_id,
            telegram_binding_id=scope.telegram_binding_id,
        ).filter(QuotationPdfToken.message_id.isnot(None)).order_by(
            QuotationPdfToken.created_at.desc()).all()
        active_tokens = {row.token for row in rows if row.active}
        candidates = [(row.token, row.order_name, row.message_id, row.created_at)
                      for row in rows if (row.active or row.token in completed)
                      and time.time() - (row.created_at or 0) <= TOKEN_TTL_SECONDS]
    if reply_to_message_id is not None:
        candidates = [row for row in candidates if row[2] == reply_to_message_id]
    if name:
        candidates = [row for row in candidates if row[1].upper() == name.upper()]
        current = [row for row in candidates if row[0] in active_tokens]
        if current:
            candidates = current
    if not candidates:
        return {'status': 'not_found', 'message':
                'Chưa xác định được PDF duyệt trong phiên Telegram này. Hãy nêu mã báo giá hoặc trả lời đúng PDF duyệt hiện hành.'}
    if not name and reply_to_message_id is None and len(candidates) > 1:
        recent = [row for row in candidates if time.time() - row[3] <= 30 * 60]
        if len(recent) == 1:
            candidates = recent
        else:
            names = ', '.join(sorted({row[1] for row in candidates}))
            return {'status': 'ambiguous', 'message':
                    f'Bạn muốn góp ý báo giá nào? Hãy nêu mã hoặc trả lời PDF duyệt tương ứng: {names}.'}
    if len(candidates) != 1:
        return {'status': 'ambiguous', 'message':
                'Có nhiều PDF duyệt phù hợp. Hãy trả lời trực tiếp đúng PDF cần góp ý.'}
    token = candidates[0][0]
    if token in completed:
        with sf() as db:
            row = db.get(QuotationPdfToken, token)
        order = _read_order_for_token(ctx, row.order_id, row.company_id)
        adapter = QuotationApproval(ctx.service.client, ctx.user.odoo_uid, ctx.secret, row.company_id)
        state = adapter.inspect(order['id'])
        valid = (order.get('state') == 'draft' and _order_version(order) == row.order_version
                 and not state.get('requests') and state.get('status') not in ('approved', 'rejected')
                 and any(rule.get('can_validate') is True for rule in state.get('rules') or []))
        opened = ({'status': 'OK', 'order_id': order['id'], 'name': order['name'],
                   'version': row.order_version, 'company_id': row.company_id,
                   'message_id': row.message_id} if valid else
                  {'status': 'stale', 'message': 'Lượt góp ý đã kết thúc hoặc báo giá đã đổi. Hãy chọn PDF hiện hành.'})
    else:
        opened = open_approval_pdf(request, ctx, user_id, scope, token)
    return {'token': token, **opened} if opened.get('status') == 'OK' else opened


def _feedback_receipt_key(token: str, feedback_id: str | None = None) -> str:
    # Legacy button feedback used one receipt per PDF. Telegram text updates
    # need one stable receipt per update so distinct sentences are retained.
    return ('qfb_' + hashlib.sha256(f'{token}:{feedback_id}'.encode()).hexdigest()[:24]
            if feedback_id else 'qfb_' + token)


def _continue_feedback_thread(request, ctx, user_id, scope, token, feedback, feedback_id):
    """Accept another message in a verified feedback round, without reopening approval."""
    sf = request.app.state.session_factory
    key = _feedback_receipt_key(token, feedback_id)
    with sf() as db:
        row = db.get(QuotationPdfToken, token)
        first = db.query(QuoteApprovalDelivery).filter(
            QuoteApprovalDelivery.pdf_token == token,
            QuoteApprovalDelivery.token.like('qfb_%'),
            QuoteApprovalDelivery.status.in_(('delivered', 'recorded')),
        ).order_by(QuoteApprovalDelivery.created_at.asc()).first()
        receipt = db.get(QuoteApprovalDelivery, key)
        if (not row or row.role != 'approver' or row.user_id != user_id
                or row.tenant != ctx.user.tenant or row.database != ctx.user.database
                or row.chat_id != scope.chat_id
                or row.telegram_binding_id != scope.telegram_binding_id
                or not first or first.status not in ('delivered', 'recorded')
                or first.approver_user_id != ctx.user.odoo_uid):
            return {'status': 'stale', 'message': 'Phiên góp ý không còn hợp lệ. Hãy chọn báo giá hoặc PDF hiện hành.'}
        if receipt and receipt.feedback_text != feedback:
            return {'status': 'feedback_mismatch', 'message': 'Mã tin góp ý đã dùng cho nội dung khác.'}
    order = _read_order_for_token(ctx, row.order_id, row.company_id)
    if order.get('state') != 'draft' or _order_version(order) != row.order_version:
        return {'status': 'stale', 'message': 'Báo giá đã thay đổi hoặc kết thúc lượt duyệt. Hãy chọn PDF hiện hành.'}
    adapter = QuotationApproval(ctx.service.client, ctx.user.odoo_uid, ctx.secret, row.company_id)
    state = adapter.inspect(order['id'])
    if (state.get('status') in ('approved', 'rejected') or state.get('requests')
            or any(entry.get('rule_id', [None])[0] == first.rule_id
                   for entry in state.get('entries') or [])
            or not any(rule.get('can_validate') is True
                and rule.get('id') == first.rule_id for rule in state.get('rules') or [])):
        return {'status': 'stale', 'message': 'Lượt duyệt đã đổi hoặc có yêu cầu mới. Hãy chọn PDF hiện hành.'}
    if receipt:
        if receipt.status == 'thread_posting':
            note_id = _verified_feedback_note(adapter, receipt, order, ctx.user.name)
            if note_id is None:
                return {'status': 'in_progress', 'message': 'Chưa đối soát được ghi chú trước; không tự ghi lại.'}
            with sf() as db:
                db.query(QuoteApprovalDelivery).filter_by(token=key, status='thread_posting').update(
                    {'status': 'recorded', 'odoo_entry_id': note_id})
                db.commit()
            with sf() as db:
                receipt = db.get(QuoteApprovalDelivery, key)
        return _deliver_recorded_feedback(request, ctx, row, receipt, order)
    if not feedback.strip() or len(feedback) > 2000:
        return {'status': 'error', 'message': 'Góp ý phải có nội dung và không quá 2000 ký tự.'}
    receipt = QuoteApprovalDelivery(
        token=key, pdf_token=token, rule_id=first.rule_id,
        approver_user_id=ctx.user.odoo_uid, order_id=order['id'],
        company_id=row.company_id, version=row.order_version,
        chat_id=scope.chat_id, telegram_user_id=scope.telegram_user_id,
        binding_id=scope.telegram_binding_id, status='thread_posting',
        feedback_text=feedback, created_at=time.time())
    try:
        with sf() as db:
            db.add(receipt)
            db.commit()
    except IntegrityError:
        return {'status': 'in_progress', 'message': 'Tin góp ý đang được xử lý; không gửi trùng.'}
    with sf() as db:
        receipt = db.get(QuoteApprovalDelivery, key)
    try:
        adapter.call('sale.order', 'message_post', [[order['id']]],
            body=_feedback_note_body(ctx.user.name, feedback), body_is_html=True,
            message_type='comment', subtype_xmlid='mail.mt_note', partner_ids=[],
            context={'mail_notify_force_send': False, 'mail_post_autofollow': False})
    except OdooAccessError:
        with sf() as db:
            db.query(QuoteApprovalDelivery).filter_by(token=key, status='thread_posting').delete()
            db.commit()
        raise
    note_id = _verified_feedback_note(adapter, receipt, order, ctx.user.name)
    if note_id is None:
        return {'status': 'in_progress', 'message': 'Chưa xác minh được ghi chú trên Odoo; không tự ghi lại.'}
    with sf() as db:
        db.query(QuoteApprovalDelivery).filter_by(token=key, status='thread_posting').update(
            {'status': 'recorded', 'odoo_entry_id': note_id})
        db.commit()
    with sf() as db:
        receipt = db.get(QuoteApprovalDelivery, key)
    return _deliver_recorded_feedback(request, ctx, row, receipt, order)


def _approval_receipt_key(token: str) -> str:
    return 'qac_' + token


def _notify_sale_approval_result(request, row, result):
    if result['status'] not in ('approved', 'confirm_error', 'confirm_unknown', 'rejected'):
        return
    if not row.requester_user_id or not row.requester_chat_id or not row.requester_binding_id:
        return
    settings = request.app.state.settings
    if not settings.TELEGRAM_BOT_TOKEN:
        return
    sf = request.app.state.session_factory
    with sf() as db:
        linked = db.query(TelegramConnection).filter_by(
            user_id=row.requester_user_id, private_chat_id=row.requester_chat_id,
            binding_id=row.requester_binding_id, status='connected').first()
    if not linked:
        return
    from app.quotations.approval_sync import _mark_delivery, _reserve
    marker_type = ('sale-confirmed:' if result['status'] == 'approved' else
                   'sale-rejected:' if result['status'] == 'rejected' else 'sale-confirm-error:')
    marker = hashlib.sha256((marker_type + row.token).encode()).hexdigest()[:24]
    if not _reserve(sf, row, marker):
        return
    try:
        sent = TelegramClient(settings.TELEGRAM_BOT_TOKEN).send_message(
            row.requester_chat_id, ('✅ ' if result['status'] == 'approved' else
                                    '❌ ' if result['status'] == 'rejected' else '⚠️ ') + result['message'])
        _mark_delivery(sf, marker, sent)
    except TelegramError as exc:
        if not isinstance(exc, TelegramDeliveryUnknownError):
            with sf() as db:
                db.query(QuotationPdfToken).filter_by(token=marker, role='sync', message_id=None).delete()
                db.commit()
        logger.warning('Could not notify sale of approval result: %s', type(exc).__name__)


def _approval_progress(request, ctx, row, receipt, adapter):
    """Reconcile a Telegram approval and confirm only its reviewed Odoo record."""
    sf = request.app.state.session_factory
    order = _read_order_for_token(ctx, row.order_id, row.company_id)
    if order['state'] in ('sale', 'done'):
        if receipt.status not in ('approved', 'confirming', 'confirm_error', 'confirm_unknown', 'confirmed'):
            return {'status': 'stale', 'message': 'Đơn bán đã tồn tại; chưa xác minh được quyết định từ nút PDF này.'}
        with sf() as db:
            db.query(QuoteApprovalDelivery).filter_by(token=receipt.token).update({'status': 'confirmed'})
            db.commit()
        return {'status': 'approved', 'message':
                f"Báo giá {order['name']} đã được phê duyệt và chuyển thành đơn bán hàng."}
    if order['state'] not in ('draft', 'sent') or _order_version(order) != receipt.version:
        return {'status': 'stale', 'message':
                f"Nội dung báo giá {order['name']} đã thay đổi; không dùng quyết định từ PDF cũ để xác nhận đơn bán."}
    if receipt.status == 'confirmed':
        return {'status': 'confirm_unknown', 'message':
                f"Chưa đọc được trạng thái đơn bán của {order['name']} dù đã có dấu hoàn tất; cần đối soát Odoo."}
    if receipt.status == 'approved_pending':
        return {'status': 'approved_pending', 'message':
                f"Đã phê duyệt bước hiện tại của {order['name']}; Odoo còn bước duyệt tiếp theo."}
    state = adapter.inspect(order['id'])
    own_entry = any(e.get('rule_id', [None])[0] == receipt.rule_id and e.get('approved') is True
                    for e in state.get('entries') or [])
    if receipt.status == 'deciding' and not own_entry:
        if time.time() - receipt.created_at < 30:
            return {'status': 'in_progress', 'message': 'Odoo đang xử lý quyết định duyệt; chưa gửi lại thao tác ghi.'}
        if state['status'] != 'pending':
            return {'status': 'stale', 'message': 'Trạng thái duyệt đã thay đổi; cần kiểm tra Odoo.'}
        state = adapter.decide(order['id'], receipt.rule_id, True)
        own_entry = any(e.get('rule_id', [None])[0] == receipt.rule_id and e.get('approved') is True
                        for e in state.get('entries') or [])
    if receipt.status == 'deciding':
        if not own_entry or state['status'] not in ('approved', 'pending'):
            return {'status': 'in_progress', 'message': 'Chưa xác minh được quyết định duyệt trên Odoo.'}
        own_entries = [entry for entry in state.get('entries') or []
                       if entry.get('rule_id', [None])[0] == receipt.rule_id
                       and entry.get('approved') is True
                       and isinstance(entry.get('user_id'), (list, tuple))
                       and entry['user_id'][0] == receipt.approver_user_id
                       and type(entry.get('id')) is int]
        if len(own_entries) == 1:
            with sf() as db:
                db.query(QuoteApprovalDelivery).filter_by(token=receipt.token).update(
                    {'odoo_entry_id': own_entries[0]['id']})
                db.commit()
        next_status = 'approved' if state['status'] == 'approved' else 'approved_pending'
        refreshed = _read_order_for_token(ctx, order['id'], row.company_id)
        with sf() as db:
            db.query(QuoteApprovalDelivery).filter_by(token=receipt.token, status='deciding').update(
                {'status': next_status, 'version': _order_version(refreshed)})
            db.commit()
        if next_status == 'approved_pending':
            return {'status': 'approved_pending', 'message':
                    f"Đã phê duyệt bước hiện tại của {order['name']}; Odoo còn bước duyệt tiếp theo."}
        order = refreshed
    if state['status'] != 'approved' or not own_entry:
        return {'status': 'stale', 'message': 'Odoo chưa xác nhận đủ các bước duyệt; chưa chuyển đơn bán.'}
    if receipt.status in ('confirming', 'confirm_unknown') and time.time() - receipt.created_at < 30:
        return {'status': 'confirm_unknown', 'message': 'Odoo đang xử lý xác nhận đơn bán; chưa gửi lại thao tác ghi.'}
    try:
        can_write = adapter.call('sale.order', 'check_access_rights', ['write'], raise_exception=False)
    except OdooError as exc:
        return {'status': 'confirm_error', 'message':
                f"Báo giá {order['name']} đã duyệt đủ, nhưng chưa kiểm tra được quyền xác nhận đơn bán: {exc}."}
    if can_write is not True:
        return {'status': 'confirm_error', 'message':
                f"Báo giá {order['name']} đã duyệt đủ, nhưng người duyệt không có quyền xác nhận đơn bán."}
    with sf() as db:
        claimed = db.query(QuoteApprovalDelivery).filter_by(
            token=receipt.token, created_at=receipt.created_at).filter(
            QuoteApprovalDelivery.status.in_(('approved', 'confirm_error', 'confirm_unknown', 'confirming'))
        ).update({'status': 'confirming', 'created_at': time.time()})
        db.commit()
    if claimed != 1:
        return {'status': 'confirm_unknown', 'message':
                f"Báo giá {order['name']} đang được xác nhận trên Odoo; chưa gửi thao tác lần hai."}
    try:
        adapter.call('sale.order', 'action_confirm', [[order['id']]],
                     context={'validate_analytic': True})
    except OdooError as exc:
        refreshed = _read_order_for_token(ctx, order['id'], row.company_id)
        if refreshed['state'] not in ('sale', 'done'):
            with sf() as db:
                db.query(QuoteApprovalDelivery).filter_by(token=receipt.token).update(
                    {'status': 'confirm_unknown' if exc.error_code.value in ('NETWORK_ERROR', 'UNKNOWN_RESULT') else 'confirm_error'})
                db.commit()
            return {'status': 'confirm_unknown' if exc.error_code.value in ('NETWORK_ERROR', 'UNKNOWN_RESULT') else 'confirm_error',
                    'message': f"Báo giá {order['name']} đã duyệt đủ nhưng chưa xác nhận được đơn bán: {exc}. Chỉ cần thử lại bước xác nhận."}
    refreshed = _read_order_for_token(ctx, order['id'], row.company_id)
    if refreshed['id'] != order['id'] or refreshed['name'] != order['name'] or refreshed['state'] not in ('sale', 'done'):
        return {'status': 'confirm_unknown', 'message':
                f"Báo giá {order['name']} đã duyệt đủ nhưng Odoo chưa xác minh trạng thái đơn bán; không báo hoàn tất."}
    with sf() as db:
        db.query(QuoteApprovalDelivery).filter_by(token=receipt.token).update({'status': 'confirmed'})
        db.commit()
    return {'status': 'approved', 'message':
            f"Báo giá {order['name']} đã được phê duyệt và chuyển thành đơn bán hàng."}


def _feedback_note_body(approver_name: str, feedback: str) -> str:
    """Send safe HTML over RPC, with explicit line breaks for chatter."""
    label = f"Góp ý duyệt từ {approver_name or 'cấp trên'}:"
    safe_feedback = html.escape(feedback.replace('\r\n', '\n').replace('\r', '\n'))
    return f"<p>{html.escape(label)}<br/>{safe_feedback.replace(chr(10), '<br/>')}</p>"


class _FeedbackNoteText(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []

    def handle_data(self, data: str) -> None:
        self.parts.append(data)

    def handle_starttag(self, tag: str, attrs) -> None:
        if tag == 'br':
            self.parts.append('\n')

    def handle_startendtag(self, tag: str, attrs) -> None:
        self.handle_starttag(tag, attrs)

    def handle_endtag(self, tag: str) -> None:
        if tag in ('p', 'div'):
            self.parts.append('\n')

    def get_text(self) -> str:
        return ''.join(self.parts).rstrip('\n')


def _verified_feedback_note(adapter, receipt, order, approver_name):
    """Reconcile a posted note by quotation, author, text and receipt time."""
    since = datetime.fromtimestamp(receipt.created_at - 5, UTC).strftime('%Y-%m-%d %H:%M:%S')
    feedback_text = receipt.feedback_text.replace('\r\n', '\n').replace('\r', '\n')
    expected_text = f"Góp ý duyệt từ {approver_name or 'cấp trên'}:\n{feedback_text}"
    legacy_expected = (f"<p><b>Góp ý duyệt từ {html.escape(approver_name or 'cấp trên')}:</b> "
                       f"{html.escape(receipt.feedback_text)}</p>")
    rows = adapter.call('mail.message', 'search_read', [[
        ('model', '=', 'sale.order'), ('res_id', '=', order['id']),
        ('create_uid', '=', receipt.approver_user_id),
        ('create_date', '>=', since), ('message_type', '=', 'comment'),
    ]], fields=['id', 'body'], order='id desc', limit=20)
    matches = []
    for item in rows:
        body = str(item.get('body') or '')
        visible = _FeedbackNoteText()
        visible.feed(body)
        # Keep the old escaped-HTML form for receipts that were already in
        # posting state before this deployment. Never post those notes again.
        is_legacy = html.unescape(legacy_expected) in html.unescape(body)
        if visible.get_text() == expected_text.rstrip('\n') or is_legacy:
            matches.append(item)
    return matches[0]['id'] if len(matches) == 1 and type(matches[0].get('id')) is int else None


def _finish_verified_feedback(request, ctx, row, receipt, order, adapter, state):
    """Close only the verified approval round, then deliver without reposting."""
    if state.get('status') in ('approved', 'rejected'):
        return {'status': 'stale', 'message':
                f"Báo giá {order['name']} đã có quyết định duyệt; cần kiểm tra Odoo trước khi chuyển góp ý."}
    own_rule = next((rule for rule in state.get('rules') or []
                     if rule.get('id') == receipt.rule_id and rule.get('can_validate') is True), None)
    if not own_rule:
        return {'status': 'stale', 'message':
                f"Quyền duyệt báo giá {order['name']} đã thay đổi; chưa đóng vòng duyệt."}
    req_ids = [item['id'] for item in state.get('requests') or [] if type(item.get('id')) is int]
    if req_ids and adapter.call('studio.approval.request', 'unlink', [req_ids]) is not True:
        return {'status': 'in_progress', 'message':
                f"Đã xác minh góp ý trên Odoo nhưng chưa đóng được yêu cầu duyệt cũ của {order['name']}. Không ghi chú lần hai."}
    remaining = adapter.inspect(order['id'])
    if remaining.get('requests'):
        return {'status': 'in_progress', 'message':
                f"Đã xác minh góp ý trên Odoo nhưng yêu cầu duyệt cũ của {order['name']} vẫn còn. Không ghi chú lần hai."}
    version = _order_version(_read_order_for_token(ctx, order['id'], row.company_id))
    sf = request.app.state.session_factory
    with sf() as db:
        db.query(QuoteApprovalDelivery).filter_by(token=receipt.token, status='posting').update(
            {'status': 'recorded', 'version': version})
        db.query(QuotationPdfToken).filter_by(
            tenant=ctx.user.tenant, database=ctx.user.database,
            order_id=order['id'], active=1).update({'active': 0})
        db.commit()
    with sf() as db:
        recorded = db.get(QuoteApprovalDelivery, receipt.token)
    return _deliver_recorded_feedback(request, ctx, row, recorded, order)


def _deliver_recorded_feedback(request, ctx, row, receipt, order):
    """Retry delivery from the same Odoo note; never post feedback twice."""
    sf = request.app.state.session_factory
    if receipt.status in ('delivered', 'sale_edited'):
        return {'status': 'recorded', 'message': f"Góp ý báo giá {order['name']} đã chuyển cho nhân viên phụ trách."}
    if receipt.status in ('delivery_unknown', 'manual_delivering', 'manual_unknown'):
        return {'status': 'delivery_unknown', 'message':
                f"Chưa xác định được Telegram đã nhận góp ý báo giá {order['name']} hay chưa. Không tự gửi lại để tránh trùng."}
    if receipt.status == 'delivering':
        return {'status': 'delivery_unknown', 'message':
                f"Đang đối soát lần gửi góp ý báo giá {order['name']}; không gửi thêm để tránh trùng."}
    if receipt.status == 'manual_failed':
        return {'status': 'recorded_not_delivered', 'message':
                f"Đã ghi góp ý trên báo giá {order['name']}, nhưng lần chuyển thủ công bị Telegram từ chối. Không tự gửi lại."}
    if not request.app.state.settings.TELEGRAM_BOT_TOKEN or not row.requester_user_id:
        return {'status': 'recorded_not_delivered', 'message':
                f"Đã ghi góp ý trên báo giá {order['name']}, nhưng chưa có liên kết Telegram người tạo để chuyển."}
    with sf() as db:
        tg = db.query(TelegramConnection).filter_by(
            user_id=row.requester_user_id, private_chat_id=row.requester_chat_id,
            binding_id=row.requester_binding_id, status='connected').first()
    if not tg:
        return {'status': 'recorded_not_delivered', 'message':
                f"Đã ghi góp ý trên báo giá {order['name']}, nhưng người tạo chưa liên kết Telegram hợp lệ."}
    refreshed = _read_order_for_token(ctx, row.order_id, row.company_id)
    scope = TelegramScope(telegram_user_id=tg.telegram_user_id,
                          chat_id=row.requester_chat_id,
                          telegram_binding_id=row.requester_binding_id)
    sale_token = issue_sale_pdf_token(sf, user_id=row.requester_user_id,
        tenant=ctx.user.tenant, database=ctx.user.database, scope=scope,
        order=refreshed, company_id=row.company_id)
    with sf() as db:
        claimed = db.query(QuoteApprovalDelivery).filter_by(
            token=receipt.token, status='recorded').update({'status': 'delivering'})
        db.commit()
    if claimed != 1:
        with sf() as db:
            current = db.get(QuoteApprovalDelivery, receipt.token)
        return _deliver_recorded_feedback(request, ctx, row, current, order)
    caption = f"💬 Góp ý chỉnh sửa báo giá {order['name']} từ {ctx.user.name}:\n{receipt.feedback_text}"
    keyboard = sale_pdf_keyboard(sale_token, can_request_approval=False)
    client = TelegramClient(request.app.state.settings.TELEGRAM_BOT_TOKEN)
    dispatch_started = False
    try:
        try:
            filename, pdf_bytes = render_quotation_pdf(ctx, refreshed)
            dispatch_started = True
            sent = client.send_document(row.requester_chat_id, filename, pdf_bytes,
                caption=caption, content_type='application/pdf', inline_keyboard=keyboard)
        except TelegramDeliveryUnknownError:
            raise
        except TelegramError:
            dispatch_started = True
            sent = client.send_message(row.requester_chat_id, caption,
                reply_markup={'inline_keyboard': keyboard})
        mark_pdf_token_delivered(sf, sale_token, sent)
    except TelegramDeliveryUnknownError as exc:
        logger.warning('Feedback Telegram result unknown order_id=%s stage=send_document error=%s cause=%s',
                       order['id'], type(exc).__name__, type(exc.__cause__).__name__ if exc.__cause__ else 'none')
        with sf() as db:
            db.query(QuoteApprovalDelivery).filter_by(token=receipt.token, status='delivering').update(
                {'status': 'delivery_unknown'})
            db.commit()
        return {'status': 'delivery_unknown', 'message':
                f"Đã ghi góp ý trên báo giá {order['name']}; chưa rõ Telegram đã nhận, nên không gửi lại tự động."}
    except TelegramError as exc:
        logger.warning('Could not deliver feedback to requester: %s', type(exc).__name__)
        with sf() as db:
            db.query(QuoteApprovalDelivery).filter_by(token=receipt.token, status='delivering').update(
                {'status': 'recorded'})
            db.commit()
        return {'status': 'recorded_not_delivered', 'message':
                f"Đã ghi góp ý trên báo giá {order['name']}, nhưng chưa gửi được Telegram. Có thể gửi lại cùng nội dung góp ý."}
    except Exception as exc:
        logger.warning('Feedback delivery result uncertain: %s', type(exc).__name__)
        if dispatch_started:
            with sf() as db:
                db.query(QuoteApprovalDelivery).filter_by(token=receipt.token, status='delivering').update(
                    {'status': 'delivery_unknown'})
                db.commit()
            return {'status': 'delivery_unknown', 'message':
                    f"Đã ghi góp ý trên báo giá {order['name']}; chưa rõ Telegram đã nhận nên không tự gửi lại."}
        with sf() as db:
            db.query(QuoteApprovalDelivery).filter_by(token=receipt.token, status='delivering').update(
                {'status': 'recorded'})
            db.commit()
        return {'status': 'recorded_not_delivered', 'message':
                f"Đã ghi góp ý trên báo giá {order['name']}, nhưng chưa xuất được PDF; có thể thử lại cùng nội dung góp ý."}
    with sf() as db:
        db.query(QuoteApprovalDelivery).filter_by(token=receipt.token, status='delivering').update(
            {'status': 'delivered', 'message_id': sent['message_id']})
        db.commit()
    return {'status': 'recorded', 'message':
            f"Đã ghi nhận và chuyển góp ý chỉnh sửa báo giá {order['name']} cho nhân viên phụ trách."}


def recover_unknown_feedback_delivery(request, ctx, *, order_id: int, operator: str,
                                      reason: str, execute: bool = False) -> dict[str, Any]:
    """One operator-authorized text delivery of an already verified Odoo note.

    This never posts a note or edits an order. An uncertain result is terminal
    until a human reconciles the sale chat; repeated calls cannot send twice.
    """
    if not operator.strip() or not reason.strip():
        raise ValueError('Operator and reason are required for manual recovery')
    sf = request.app.state.session_factory
    with sf() as db:
        receipts = db.query(QuoteApprovalDelivery).filter_by(
            order_id=order_id, status='delivery_unknown').all()
        if len(receipts) != 1:
            return {'status': 'blocked', 'message': 'Expected exactly one unknown feedback delivery.'}
        receipt = receipts[0]
        row = db.get(QuotationPdfToken, receipt.pdf_token)
        sale = db.get(User, row.requester_user_id) if row and row.requester_user_id else None
        linked = db.query(TelegramConnection).filter_by(
            user_id=row.requester_user_id, private_chat_id=row.requester_chat_id,
            binding_id=row.requester_binding_id, status='connected').first() if row else None
        sale_tokens = db.query(QuotationPdfToken).filter_by(
            role='sale', user_id=row.requester_user_id, order_id=order_id,
            active=1, message_id=None).all() if row else []
        if (not row or row.role != 'approver' or row.order_id != order_id
                or row.user_id != ctx.user.id or receipt.approver_user_id != ctx.user.odoo_uid
                or row.tenant != ctx.user.tenant or row.database != ctx.user.database
                or not sale or not linked or len(sale_tokens) != 1):
            return {'status': 'blocked', 'message': 'Sale, binding, or unsent edit button no longer matches.'}
        sale_token = sale_tokens[0]
        if (sale_token.tenant != row.tenant or sale_token.database != row.database
                or sale_token.chat_id != row.requester_chat_id
                or sale_token.telegram_binding_id != row.requester_binding_id
                or sale_token.order_version != receipt.version
                or time.time() - sale_token.created_at > TOKEN_TTL_SECONDS):
            return {'status': 'blocked', 'message': 'Sale edit button belongs to a different chat or tenant.'}
        feedback = receipt.feedback_text
        receipt_key = receipt.token
        sale_token_key = sale_token.token
        chat_id = row.requester_chat_id
        sale_name = sale.name
        sale_odoo_uid = sale.odoo_uid
        expected_version = sale_token.order_version
    order = _read_order_for_token(ctx, order_id, receipt.company_id)
    adapter = QuotationApproval(ctx.service.client, ctx.user.odoo_uid, ctx.secret, receipt.company_id)
    sale_assignment = adapter.call('sale.order', 'read', [[order_id]], fields=['id', 'user_id', 'company_id'])
    if (order.get('name') != row.order_name or order.get('state') not in ('draft', 'sent')
            or _order_version(order) != expected_version
            or len(sale_assignment) != 1 or sale_assignment[0].get('id') != order_id
            or _m2o(sale_assignment[0].get('company_id')) != receipt.company_id
            or _m2o(sale_assignment[0].get('user_id')) != sale_odoo_uid):
        return {'status': 'blocked', 'message': 'Odoo order, version, or sale assignment changed.'}
    note_id = _verified_feedback_note(adapter, receipt, order, ctx.user.name)
    if note_id is None:
        return {'status': 'blocked', 'message': 'The original Odoo feedback note is not uniquely verified.'}
    if not request.app.state.settings.TELEGRAM_BOT_TOKEN:
        return {'status': 'blocked', 'message': 'Telegram bot token is not configured.'}
    if not execute:
        return {'status': 'ready', 'order_id': order_id, 'order_name': order['name'],
                'sale_user_id': sale.id, 'sale_name': sale_name, 'note_id': note_id}
    with sf() as db:
        claimed = db.query(QuoteApprovalDelivery).filter_by(
            token=receipt_key, status='delivery_unknown').update({'status': 'manual_delivering'})
        db.commit()
    if claimed != 1:
        return {'status': 'blocked', 'message': 'Another recovery attempt claimed this feedback.'}
    logger.warning('Manual feedback recovery claimed order_id=%s operator=%s reason=%s',
                   order_id, operator[:80], reason[:200])
    caption = f"💬 Góp ý chỉnh sửa báo giá {order['name']} từ {ctx.user.name}:\n{feedback}"
    keyboard = sale_pdf_keyboard(sale_token_key, can_request_approval=False)
    try:
        sent = TelegramClient(request.app.state.settings.TELEGRAM_BOT_TOKEN).send_message(
            chat_id, caption, inline_keyboard=keyboard, preserve_text=True)
        message_id = sent.get('message_id') if isinstance(sent, dict) else None
        if type(message_id) is not int:
            raise TelegramDeliveryUnknownError('Telegram did not confirm a message ID')
    except TelegramDeliveryUnknownError as exc:
        logger.warning('Manual feedback delivery unknown order_id=%s cause=%s',
                       order_id, type(exc.__cause__).__name__ if exc.__cause__ else type(exc).__name__)
        with sf() as db:
            db.query(QuoteApprovalDelivery).filter_by(
                token=receipt_key, status='manual_delivering').update({'status': 'manual_unknown'})
            db.commit()
        return {'status': 'delivery_unknown', 'message': 'Telegram result remains unknown; no further automatic send.'}
    except TelegramError as exc:
        logger.warning('Manual feedback delivery rejected order_id=%s error=%s', order_id, type(exc).__name__)
        with sf() as db:
            db.query(QuoteApprovalDelivery).filter_by(
                token=receipt_key, status='manual_delivering').update({'status': 'manual_failed'})
            db.commit()
        return {'status': 'recorded_not_delivered', 'message': 'Telegram rejected the manual delivery.'}
    with sf() as db:
        token_row = db.get(QuotationPdfToken, sale_token_key)
        receipt_row = db.get(QuoteApprovalDelivery, receipt_key)
        if (not token_row or token_row.message_id is not None or not token_row.active
                or not receipt_row or receipt_row.status != 'manual_delivering'):
            return {'status': 'delivery_unknown', 'message': 'Telegram confirmed delivery, but local state needs reconciliation.'}
        token_row.message_id = message_id
        receipt_row.message_id = message_id
        receipt_row.status = 'delivered'
        db.commit()
    return {'status': 'delivered', 'order_id': order_id, 'order_name': order['name'],
            'sale_name': sale_name, 'telegram_message_id': message_id, 'note_id': note_id}


def _rejection_progress(request, ctx, row, receipt, adapter):
    """Reconcile one Studio rejection without repeating set_approval."""
    sf = request.app.state.session_factory
    order = _read_order_for_token(ctx, row.order_id, row.company_id)
    if order.get('state') != 'draft':
        return {'status': 'stale', 'message':
                f"Báo giá {row.order_name} không còn là bản nháp; cần đối soát quyết định trên Odoo."}
    state = adapter.inspect(row.order_id)
    own_entries = [entry for entry in state.get('entries') or []
                   if entry.get('rule_id', [None])[0] == receipt.rule_id
                   and entry.get('approved') is False
                   and isinstance(entry.get('user_id'), (list, tuple))
                   and entry['user_id'][0] == receipt.approver_user_id
                   and type(entry.get('id')) is int]
    if state.get('status') != 'rejected' or len(own_entries) != 1:
        return {'status': 'reject_unknown', 'message':
                f"Chưa xác minh được quyết định từ chối báo giá {row.order_name} trên Odoo; không gửi lại thao tác ghi."}
    with sf() as db:
        db.query(QuoteApprovalDelivery).filter_by(token=receipt.token).update({
            'status': 'rejected', 'odoo_entry_id': own_entries[0]['id']})
        db.query(QuotationPdfToken).filter_by(
            role='approver', tenant=row.tenant, database=row.database,
            order_id=row.order_id, active=1).update({'active': 0})
        db.commit()
    return {'status': 'rejected', 'message':
            f"Đã từ chối lượt duyệt báo giá {row.order_name} trên Odoo. Báo giá vẫn là bản nháp; người tạo cần kiểm tra, sửa và chủ động gửi duyệt lại."}


def reject_approval_pdf(request, ctx, user_id: int, scope: TelegramScope, *, token: str):
    sf = request.app.state.session_factory
    receipt_key = _approval_receipt_key(token)
    with sf() as db:
        receipt = db.get(QuoteApprovalDelivery, receipt_key)
        saved = db.get(QuotationPdfToken, token)
        if receipt:
            if (not saved or saved.role != 'approver' or saved.user_id != user_id
                    or saved.tenant != ctx.user.tenant or saved.database != ctx.user.database
                    or saved.chat_id != scope.chat_id
                    or saved.telegram_binding_id != scope.telegram_binding_id
                    or receipt.approver_user_id != ctx.user.odoo_uid):
                return {'status': 'stale', 'message': 'Nút duyệt không thuộc đúng người hoặc phiên Telegram.'}
            if receipt.status not in ('rejecting', 'reject_unknown', 'rejected'):
                return {'status': 'stale', 'message': 'Lượt duyệt này đã có quyết định khác.'}
    if receipt:
        adapter = QuotationApproval(ctx.service.client, ctx.user.odoo_uid, ctx.secret,
                                    saved.company_id)
        result = _rejection_progress(request, ctx, saved, receipt, adapter)
        _notify_sale_approval_result(request, saved, result)
        return result
    row = _load_valid_token(sf, token=token, role='approver', user_id=user_id,
                            tenant=ctx.user.tenant, database=ctx.user.database, scope=scope)
    if not row:
        return {'status': 'stale', 'message': 'Nút duyệt cũ hoặc không còn hiệu lực.'}
    order = _read_order_for_token(ctx, row.order_id, row.company_id)
    if order.get('state') != 'draft' or _order_version(order) != row.order_version:
        return {'status': 'stale', 'message': 'PDF duyệt đã cũ hoặc báo giá không còn là bản nháp.'}
    business = BusinessService(ctx)
    business.company_id = row.company_id
    from app.business.quotation_approval import require_review
    try:
        require_review(business, order)
    except BusinessError as exc:
        return {'status': 'stale', 'message': str(exc)}
    adapter = QuotationApproval(ctx.service.client, ctx.user.odoo_uid, ctx.secret, row.company_id)
    state = adapter.inspect(order['id'])
    candidates = [rule for rule in state.get('rules') or []
                  if rule.get('can_validate') is True
                  and not any(entry.get('rule_id', [None])[0] == rule['id']
                              for entry in state.get('entries') or [])]
    if state.get('status') != 'pending' or len(candidates) != 1:
        return {'status': 'stale', 'message': 'Không còn đúng một bước duyệt hiện hành có quyền từ chối.'}
    receipt = QuoteApprovalDelivery(
        token=receipt_key, pdf_token=token, rule_id=candidates[0]['id'],
        approver_user_id=ctx.user.odoo_uid, order_id=order['id'],
        company_id=row.company_id, version=row.order_version,
        chat_id=scope.chat_id, telegram_user_id=scope.telegram_user_id,
        binding_id=scope.telegram_binding_id, status='rejecting', created_at=time.time())
    try:
        with sf() as db:
            db.add(receipt)
            db.commit()
    except IntegrityError:
        return {'status': 'in_progress', 'message': 'Lượt duyệt đang được xử lý; chưa ghi quyết định thứ hai.'}
    try:
        adapter.decide(order['id'], candidates[0]['id'], False)
    except OdooError as exc:
        logger.warning('Studio rejection needs reconciliation order_id=%s cause=%s', order['id'], type(exc).__name__)
    with sf() as db:
        receipt = db.get(QuoteApprovalDelivery, receipt_key)
    result = _rejection_progress(request, ctx, row, receipt, adapter)
    _notify_sale_approval_result(request, row, result)
    return result


def decide_approval_pdf(
    request,
    ctx,
    user_id: int,
    scope: TelegramScope,
    *,
    token: str,
    feedback: str | None = None,
    feedback_id: str | None = None,
    reject: bool = False,
) -> dict[str, Any]:
    if reject:
        if feedback is not None:
            return {'status': 'error', 'message': 'Không thể vừa từ chối duyệt vừa ghi góp ý trong một thao tác.'}
        return reject_approval_pdf(request, ctx, user_id, scope, token=token)
    settings = request.app.state.settings
    sf = request.app.state.session_factory
    if feedback is not None:
        with sf() as db:
            if db.get(QuoteApprovalDelivery, _approval_receipt_key(token)):
                return {'status': 'stale', 'message': 'Lượt duyệt đã có quyết định; nút góp ý cũ không còn hiệu lực.'}
    if feedback is None:
        with sf() as db:
            if db.query(QuoteApprovalDelivery).filter(
                    QuoteApprovalDelivery.pdf_token == token,
                    QuoteApprovalDelivery.token.like('qfb_%')).first():
                return {'status': 'stale', 'message':
                        'Vòng duyệt này đã nhận yêu cầu góp ý hoặc đang đối soát góp ý; nút phê duyệt cũ không còn hiệu lực.'}
            approval_receipt = db.get(QuoteApprovalDelivery, _approval_receipt_key(token))
            if approval_receipt:
                if approval_receipt.status in ('rejecting', 'reject_unknown', 'rejected'):
                    return {'status': 'stale', 'message': 'Lượt duyệt đã từ chối hoặc đang đối soát từ chối; không thể phê duyệt bằng nút cũ.'}
                saved_row = db.get(QuotationPdfToken, token)
                if (not saved_row or saved_row.role != 'approver' or saved_row.user_id != user_id
                        or saved_row.tenant != ctx.user.tenant or saved_row.database != ctx.user.database
                        or saved_row.chat_id != scope.chat_id
                        or saved_row.telegram_binding_id != scope.telegram_binding_id
                        or approval_receipt.approver_user_id != ctx.user.odoo_uid
                        or approval_receipt.order_id != saved_row.order_id
                        or approval_receipt.company_id != saved_row.company_id):
                    return {'status': 'stale', 'message': 'Nút duyệt không thuộc đúng người hoặc phiên Telegram.'}
        if approval_receipt:
            adapter = QuotationApproval(ctx.service.client, ctx.user.odoo_uid, ctx.secret,
                                        saved_row.company_id)
            try:
                result = _approval_progress(request, ctx, saved_row, approval_receipt, adapter)
            except OdooError as exc:
                return {
                    'status': 'in_progress',
                    'message': f'Chưa xác minh được quyết định duyệt trên Odoo: {exc}. Bấm nút bên dưới để kiểm tra lại và hoàn tất.',
                    'retry_button': {'text': 'Kiểm tra & hoàn tất duyệt', 'callback_data': f'qgrant:{token}'},
                }
            if result.get('status') in ('approved', 'approved_pending'):
                with sf() as db:
                    db.query(QuotationPdfToken).filter_by(token=token).update({"active": 0})
                    if result.get('status') == 'approved':
                        db.query(QuotationPdfToken).filter_by(
                            role="approver", tenant=ctx.user.tenant, database=ctx.user.database,
                            order_id=saved_row.order_id, active=1,
                        ).update({"active": 0})
                    db.commit()
            elif result.get('status') in ('in_progress', 'confirm_error', 'confirm_unknown'):
                result = {
                    **result,
                    'retry_button': {'text': 'Kiểm tra & hoàn tất duyệt', 'callback_data': f'qgrant:{token}'},
                }
            _notify_sale_approval_result(request, saved_row, result)
            return result
    receipt = None
    if feedback is not None:
        feedback_key = _feedback_receipt_key(token, feedback_id)
        with sf() as db:
            receipt = db.get(QuoteApprovalDelivery, feedback_key)
            first_feedback = db.query(QuoteApprovalDelivery).filter(
                QuoteApprovalDelivery.pdf_token == token,
                QuoteApprovalDelivery.token.like('qfb_%'),
                QuoteApprovalDelivery.status.in_(('delivered', 'recorded')),
            ).order_by(QuoteApprovalDelivery.created_at.asc()).first()
        if feedback_id and first_feedback and first_feedback.token != feedback_key:
            return _continue_feedback_thread(
                request, ctx, user_id, scope, token, feedback, feedback_id)
        if receipt:
            with sf() as db:
                row = db.get(QuotationPdfToken, token)
                if (not row or row.role != 'approver' or row.user_id != user_id
                        or row.tenant != ctx.user.tenant or row.database != ctx.user.database
                        or row.chat_id != scope.chat_id or row.telegram_binding_id != scope.telegram_binding_id):
                    return {'status': 'stale', 'message': 'Góp ý này không thuộc nút PDF hoặc phiên của bạn.'}
                if receipt.feedback_text != feedback:
                    return {'status': 'feedback_mismatch', 'message':
                            'Góp ý trước đã được ghi. Hãy gửi lại đúng nguyên văn để thử chuyển Telegram; không ghi góp ý mới trên nút này.'}
        if receipt:
            if receipt.status == 'posting':
                order = _read_order_for_token(ctx, row.order_id, row.company_id)
                if _order_version(order) != row.order_version:
                    return {'status': 'stale', 'message':
                            f"Báo giá {order['name']} đã thay đổi; cần đối soát góp ý trước khi tiếp tục."}
                adapter = QuotationApproval(ctx.service.client, ctx.user.odoo_uid, ctx.secret, row.company_id)
                try:
                    note_id = _verified_feedback_note(adapter, receipt, order, ctx.user.name)
                    if note_id is None:
                        return {'status': 'in_progress', 'message':
                                'Chưa xác minh được ghi chú góp ý trên Odoo. Không tự ghi lại để tránh trùng.'}
                    state = adapter.inspect(order['id'])
                    return _finish_verified_feedback(request, ctx, row, receipt, order, adapter, state)
                except OdooError as exc:
                    return {'status': 'in_progress', 'message':
                            f'Chưa đối soát xong góp ý trên Odoo: {exc}. Không ghi chú lần hai.'}
            order = _read_order_for_token(ctx, row.order_id, row.company_id)
            return _deliver_recorded_feedback(request, ctx, row, receipt, order)
    row = _load_valid_token(
        sf, token=token, role="approver", user_id=user_id,
        tenant=ctx.user.tenant, database=ctx.user.database, scope=scope,
    )
    if not row:
        return {"status": "stale", "message": "Bản duyệt này đã cũ hoặc đã được xử lý."}
    order = _read_order_for_token(ctx, row.order_id, row.company_id)
    if _order_version(order) != row.order_version:
        return {"status": "stale", "message": f"Báo giá {order['name']} đã thay đổi kể từ lúc gửi duyệt."}

    business = BusinessService(ctx)
    business.company_id = row.company_id
    from app.business.quotation_approval import require_review
    try:
        require_review(business, order)
    except BusinessError as exc:
        return {"status": "stale", "message": str(exc)}

    adapter = QuotationApproval(ctx.service.client, ctx.user.odoo_uid, ctx.secret, row.company_id)
    state = adapter.inspect(order["id"])
    candidates = [
        rule for rule in state["rules"]
        if rule.get("can_validate") is True
        and not any(e.get("rule_id", [None])[0] == rule["id"] for e in state["entries"])
    ]
    if state["status"] != "pending" or not candidates:
        return {"status": "stale", "message": f"Báo giá {order['name']} không còn chờ duyệt ở bước của bạn."}

    rule_id = candidates[0]["id"]

    if feedback is None:
        receipt_key = _approval_receipt_key(token)
        receipt = QuoteApprovalDelivery(
            token=receipt_key, pdf_token=token, rule_id=rule_id,
            approver_user_id=ctx.user.odoo_uid, order_id=order['id'],
            company_id=row.company_id, version=row.order_version,
            chat_id=scope.chat_id, telegram_user_id=scope.telegram_user_id,
            binding_id=scope.telegram_binding_id, status='deciding', created_at=time.time(),
        )
        try:
            with sf() as db:
                db.add(receipt)
                db.commit()
        except IntegrityError:
            return {
                'status': 'in_progress',
                'message': 'Quyết định duyệt đang được xử lý; hãy chờ kết quả hoặc bấm kiểm tra lại.',
                'retry_button': {'text': 'Kiểm tra & hoàn tất duyệt', 'callback_data': f'qgrant:{token}'},
            }
        try:
            result_state = adapter.decide(order["id"], rule_id, True)
        except OdooError as exc:
            return {
                'status': 'in_progress',
                'message': f'Chưa xác minh được quyết định duyệt trên Odoo: {exc}. Không duyệt lại tự động — bấm nút bên dưới sau vài giây để kiểm tra & hoàn tất.',
                'retry_button': {'text': 'Kiểm tra & hoàn tất duyệt', 'callback_data': f'qgrant:{token}'},
            }
        with sf() as db:
            receipt = db.get(QuoteApprovalDelivery, receipt_key)
        decision_result = _approval_progress(request, ctx, row, receipt, adapter)
        if decision_result.get('status') in ('in_progress', 'confirm_error', 'confirm_unknown'):
            decision_result = {
                **decision_result,
                'retry_button': {'text': 'Kiểm tra & hoàn tất duyệt', 'callback_data': f'qgrant:{token}'},
            }
        elif decision_result.get('status') in ('approved', 'approved_pending'):
            with sf() as db:
                db.query(QuotationPdfToken).filter_by(token=token).update({"active": 0})
                if result_state.get("status") == "approved":
                    db.query(QuotationPdfToken).filter_by(
                        role="approver", tenant=ctx.user.tenant, database=ctx.user.database,
                        order_id=order["id"], active=1,
                    ).update({"active": 0})
                db.commit()
        next_stage_count = 0
        if decision_result['status'] == "approved_pending":
            refreshed = _read_order_for_token(ctx, order["id"], row.company_id)
            with sf() as db:
                requester = db.get(User, row.requester_user_id) if row.requester_user_id else None
                requester_name = requester.name if requester else "người gửi"
            next_stage_count, _, _, _, _, _, _ = _deliver_pending_approval_pdfs(
                request, ctx, adapter, result_state, refreshed,
                row.requester_user_id, row.requester_chat_id,
                row.requester_binding_id, requester_name,
            )
        if (decision_result['status'] == 'approved_pending' and settings.TELEGRAM_BOT_TOKEN
                and row.requester_user_id and row.requester_chat_id and row.requester_binding_id):
            event_token = None
            try:
                req_scope = TelegramScope(
                    telegram_user_id=row.requester_chat_id,
                    chat_id=row.requester_chat_id,
                    telegram_binding_id=row.requester_binding_id,
                )
                with sf() as db:
                    tg = db.query(TelegramConnection).filter_by(
                        user_id=row.requester_user_id,
                        private_chat_id=row.requester_chat_id,
                        binding_id=row.requester_binding_id,
                        status="connected",
                    ).first()
                if tg:
                    step_note = (f" Đã gửi PDF cho {next_stage_count} người duyệt ở bước kế tiếp."
                                 if decision_result['status'] == "approved_pending" else "")
                    from app.quotations.approval_sync import _event_token, _mark_delivery, _reserve
                    with sf() as db:
                        sale_pdf = db.query(QuotationPdfToken).filter_by(
                            role="sale", user_id=row.requester_user_id,
                            tenant=ctx.user.tenant, database=ctx.user.database,
                            order_id=order["id"], order_version=row.order_version,
                            chat_id=row.requester_chat_id,
                            telegram_binding_id=row.requester_binding_id,
                        ).order_by(QuotationPdfToken.created_at.desc()).first()
                    entries = [entry for entry in result_state.get("entries") or []
                               if entry.get("rule_id", [None])[0] == rule_id
                               and type(entry.get("id")) is int]
                    event_token = _event_token(sale_pdf, entries[-1]) if sale_pdf and entries else None
                    if event_token is None or _reserve(sf, sale_pdf, event_token):
                        sent = TelegramClient(settings.TELEGRAM_BOT_TOKEN).send_message(
                            row.requester_chat_id,
                            (f"✅ {decision_result['message']}" if decision_result['status'] == 'approved'
                             else f"✅ {ctx.user.name} đã phê duyệt bước của mình cho báo giá {order['name']}.{step_note}"
                             if decision_result['status'] == 'approved_pending'
                             else f"⚠️ {decision_result['message']}"),
                        )
                        if event_token:
                            _mark_delivery(sf, event_token, sent)
            except Exception as exc:
                if event_token and isinstance(exc, TelegramError) and not isinstance(exc, TelegramDeliveryUnknownError):
                    with sf() as db:
                        db.query(QuotationPdfToken).filter_by(token=event_token, role="sync",
                                                               message_id=None).delete()
                        db.commit()
                logger.warning("Could not notify requester of approval: %s", type(exc).__name__)
        if decision_result['status'] == "approved_pending":
            return {"status": "approved_pending", "message":
                    f"Đã phê duyệt bước hiện tại của {order['name']}; Odoo còn bước duyệt tiếp theo. "
                    f"Đã xác nhận gửi PDF cho {next_stage_count} người duyệt ở bước này."}
        _notify_sale_approval_result(request, row, decision_result)
        return decision_result

    if not feedback.strip():
        return {"status": "error", "message": "Nội dung góp ý không được để trống."}
    if len(feedback) > 2000:
        return {"status": "error", "message": "Góp ý quá dài (tối đa 2000 ký tự); hãy rút ngắn trước khi gửi."}
    clean_feedback = feedback

    receipt_key = _feedback_receipt_key(token, feedback_id)
    receipt = QuoteApprovalDelivery(
        token=receipt_key, pdf_token=token, rule_id=rule_id,
        approver_user_id=ctx.user.odoo_uid, order_id=order['id'],
        company_id=row.company_id, version=row.order_version,
        chat_id=scope.chat_id, telegram_user_id=scope.telegram_user_id,
        binding_id=scope.telegram_binding_id, status='posting',
        feedback_text=clean_feedback, created_at=time.time(),
    )
    try:
        with sf() as db:
            db.add(receipt)
            db.commit()
    except IntegrityError:
        return {'status': 'in_progress', 'message': 'Góp ý này đang được xử lý. Hãy chờ kết quả.'}
    with sf() as db:
        receipt = db.get(QuoteApprovalDelivery, receipt_key)

    # Verify the Odoo note before reporting feedback as recorded or notifying the sale.
    try:
        adapter.call(
            "sale.order", "message_post", [[order["id"]]],
            body=_feedback_note_body(ctx.user.name, clean_feedback), body_is_html=True,
            message_type="comment", subtype_xmlid="mail.mt_note", partner_ids=[],
            context={"mail_notify_force_send": False, "mail_post_autofollow": False},
        )
    except OdooAccessError:
        with sf() as db:
            db.query(QuoteApprovalDelivery).filter_by(token=receipt_key, status='posting').delete()
            db.commit()
        raise
    try:
        note_id = _verified_feedback_note(adapter, receipt, order, ctx.user.name)
        if note_id is None:
            return {'status': 'in_progress', 'message':
                    f"Odoo chưa xác minh ghi chú góp ý trên báo giá {order['name']}. Không tự ghi lại để tránh trùng."}
        return _finish_verified_feedback(request, ctx, row, receipt, order, adapter, state)
    except OdooError as exc:
        return {'status': 'in_progress', 'message':
                f"Góp ý báo giá {order['name']} chưa hoàn tất đối soát trên Odoo: {exc}. Không ghi chú lần hai."}


def accept_reconciliation_pdf(request, ctx, user_id: int, scope: TelegramScope, token: str) -> dict[str, Any]:
    """Accept Odoo's actual quotation values after reviewing the diff; never auto-submit approval."""
    from app.quotations.reconciliation import (
        build_snapshot_from_order,
        compare_snapshots,
        format_reconciliation_diff,
        get_order_reconciliation,
        record_reconciliation_result,
        save_confirmed_snapshot,
    )

    settings = request.app.state.settings
    sf = request.app.state.session_factory
    row = _load_valid_token(
        sf, token=token, role="sale", user_id=user_id,
        tenant=ctx.user.tenant, database=ctx.user.database, scope=scope,
    )
    if not row:
        return {"status": "stale", "message": "Nút xác nhận chênh lệch này đã cũ hoặc không còn hiệu lực. Hãy gửi lại PDF mới."}
    rec_state = get_order_reconciliation(
        sf, tenant=row.tenant, database=row.database,
        order_id=row.order_id, company_id=row.company_id,
    )
    if not rec_state:
        return {"status": "error", "message": "Không tìm thấy hồ sơ đối chiếu của báo giá này."}
    order = _read_order_for_token(ctx, row.order_id, row.company_id)
    current_ver = _order_version(order)
    if current_ver != row.order_version:
        baseline = rec_state.get("confirmed_snapshot") or rec_state.get("actual_snapshot") or {}
        new_diffs = compare_snapshots(baseline, order)
        record_reconciliation_result(
            sf, rec_state["user_id"], rec_state["operation_id"],
            status="mismatch" if new_diffs else "check_pending",
            diffs=new_diffs, actual_order=order, order_version=current_ver,
        )
        order["reconciliation_status"] = "mismatch" if new_diffs else "check_pending"
        order["reconciliation_diffs"] = new_diffs
        try:
            filename, content = render_quotation_pdf(ctx, order)
            new_token = issue_sale_pdf_token(
                sf, user_id=user_id, tenant=ctx.user.tenant, database=ctx.user.database,
                scope=scope, order=order, company_id=row.company_id,
            )
            kb = sale_pdf_keyboard(new_token, can_request_approval=False,
                                   reconciliation_status=order["reconciliation_status"], order_url=order.get("url"))
            sent = TelegramClient(settings.TELEGRAM_BOT_TOKEN).send_document(
                scope.chat_id, filename, content,
                caption=_pdf_caption(order, prefix=f"Báo giá {order['name']} vừa thay đổi thêm trên Odoo. Hãy kiểm tra lại chênh lệch mới."),
                content_type="application/pdf", inline_keyboard=kb,
            )
            mark_pdf_token_delivered(sf, new_token, sent)
        except Exception as exc:
            logger.warning("Reconciliation re-diff PDF send failed: %s", type(exc).__name__)
        return {
            "status": "stale",
            "message": f"Báo giá {order['name']} vừa thay đổi thêm trên Odoo.\n{format_reconciliation_diff(new_diffs)}",
        }
    if rec_state.get("actual_snapshot") and compare_snapshots(rec_state["actual_snapshot"], order):
        baseline = rec_state.get("confirmed_snapshot") or rec_state["actual_snapshot"]
        new_diffs = compare_snapshots(baseline, order)
        record_reconciliation_result(
            sf, rec_state["user_id"], rec_state["operation_id"],
            status="mismatch", diffs=new_diffs, actual_order=order, order_version=current_ver,
        )
        return {
            "status": "stale",
            "message": f"Dữ liệu Odoo của {order['name']} đã thay đổi so với cảnh báo trước đó.\n{format_reconciliation_diff(new_diffs)}",
        }
    if rec_state["status"] == "accepted":
        return {"status": "accepted", "message": f"Báo giá {order['name']} đã được xác nhận chấp nhận bản Odoo trước đó."}
    save_confirmed_snapshot(sf, rec_state["user_id"], rec_state["operation_id"], build_snapshot_from_order(order))
    record_reconciliation_result(
        sf, rec_state["user_id"], rec_state["operation_id"],
        status="accepted", diffs=[], actual_order=order, order_version=current_ver, accepted_by=user_id,
    )
    order["reconciliation_status"] = "accepted"
    order["reconciliation_diffs"] = []
    if getattr(settings, "ENABLE_QUOTATION_APPROVAL_FLOW", False):
        order["approval"] = read_approval_status(ctx, order)
    try:
        filename, content = render_quotation_pdf(ctx, order)
        new_token = issue_sale_pdf_token(
            sf, user_id=user_id, tenant=ctx.user.tenant, database=ctx.user.database,
            scope=scope, order=order, company_id=row.company_id,
        )
        kb = sale_pdf_keyboard(new_token, can_request_approval=_can_request_approval(settings, order))
        sent = TelegramClient(settings.TELEGRAM_BOT_TOKEN).send_document(
            scope.chat_id, filename, content,
            caption=_pdf_caption(order, prefix=f"Đã ghi nhận chấp nhận bản Odoo cho báo giá {order['name']}. Bạn có thể bấm Xác nhận gửi duyệt nếu cần."),
            content_type="application/pdf", inline_keyboard=kb,
        )
        mark_pdf_token_delivered(sf, new_token, sent)
    except Exception as exc:
        logger.warning("Reconciliation accepted PDF send failed: %s", type(exc).__name__)
    return {
        "status": "accepted",
        "order_id": order["id"],
        "name": order["name"],
        "message": f"Đã ghi nhận chấp nhận bản Odoo cho báo giá {order['name']} và cập nhật mốc đối chiếu. Chưa tự gửi duyệt hay xác nhận đơn bán.",
    }


def recheck_reconciliation_pdf(request, ctx, user_id: int, scope: TelegramScope, token: str) -> dict[str, Any]:
    """Read-only retry to read back Odoo order and compare with confirmed snapshot."""
    from app.quotations.reconciliation import (
        compare_snapshots,
        format_reconciliation_diff,
        get_order_reconciliation,
        record_reconciliation_result,
    )

    settings = request.app.state.settings
    sf = request.app.state.session_factory
    row = _load_valid_token(
        sf, token=token, role="sale", user_id=user_id,
        tenant=ctx.user.tenant, database=ctx.user.database, scope=scope,
    )
    if not row:
        return {"status": "stale", "message": "Nút kiểm tra lại này đã cũ. Hãy nhắn gửi lại PDF mới."}
    rec_state = get_order_reconciliation(
        sf, tenant=row.tenant, database=row.database,
        order_id=row.order_id, company_id=row.company_id,
    )
    if not rec_state:
        return {"status": "error", "message": "Không tìm thấy hồ sơ đối chiếu của báo giá này."}
    order = _read_order_for_token(ctx, row.order_id, row.company_id)
    baseline = rec_state.get("confirmed_snapshot")
    if not baseline:
        return {"status": "check_pending", "message": "Chưa có mốc xác nhận gốc để đối chiếu. Vui lòng kiểm tra trên Odoo."}
    diffs = compare_snapshots(baseline, order)
    new_status = "mismatch" if diffs else "matched"
    record_reconciliation_result(
        sf, rec_state["user_id"], rec_state["operation_id"],
        status=new_status, diffs=diffs, actual_order=order, order_version=_order_version(order),
    )
    order["reconciliation_status"] = new_status
    order["reconciliation_diffs"] = diffs
    if getattr(settings, "ENABLE_QUOTATION_APPROVAL_FLOW", False):
        order["approval"] = read_approval_status(ctx, order)
    try:
        filename, content = render_quotation_pdf(ctx, order)
        new_token = issue_sale_pdf_token(
            sf, user_id=user_id, tenant=ctx.user.tenant, database=ctx.user.database,
            scope=scope, order=order, company_id=row.company_id,
        )
        kb = sale_pdf_keyboard(new_token, can_request_approval=_can_request_approval(settings, order),
                               reconciliation_status=new_status, order_url=order.get("url"))
        prefix = (f"Đã đọc lại báo giá {order['name']} và phát hiện chênh lệch." if diffs
                  else f"Đã đọc lại báo giá {order['name']}: khớp với bản đã xác nhận.")
        sent = TelegramClient(settings.TELEGRAM_BOT_TOKEN).send_document(
            scope.chat_id, filename, content, caption=_pdf_caption(order, prefix=prefix),
            content_type="application/pdf", inline_keyboard=kb,
        )
        mark_pdf_token_delivered(sf, new_token, sent)
    except Exception as exc:
        logger.warning("Reconciliation recheck PDF send failed: %s", type(exc).__name__)
    return {
        "status": new_status,
        "order_id": order["id"],
        "name": order["name"],
        "message": format_reconciliation_diff(diffs) if diffs else f"Báo giá {order['name']} khớp với bản đã xác nhận.",
    }

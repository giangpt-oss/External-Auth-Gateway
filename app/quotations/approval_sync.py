"""Reconcile Studio decisions made outside Telegram for reviewed quotations.

The existing PDF-token table stores a deterministic delivery marker. Reserving
it before sending prevents a timeout or process restart from duplicating a
notification. An unconfirmed marker requires manual reconciliation.
"""
import hashlib
import json
import logging
import secrets
import time
from datetime import datetime, timedelta, timezone
from threading import Event, Thread
from types import SimpleNamespace

from fastapi import HTTPException
from sqlalchemy.exc import IntegrityError

from app.business.models import QuotationApprovalReview
from app.business.quotation_approval import commercial_snapshot
from app.business.service import BusinessService
from app.models import TelegramConnection, User
from app.odoo.client import OdooError, OdooNetworkError
from app.quotations.approval import APPROVAL_METHOD, QuotationApproval
from app.quotations.interaction import QuoteApprovalDelivery
from app.quotations.pdf_review import (
    QuotationPdfToken, _deliver_pending_approval_pdfs, _find_approver_uids,
    _m2o, _order_version, _read_order_for_token,
)
from app.reporting.context import authenticated_context
from app.reporting.schemas import TelegramScope
from app.telegram.client import TelegramClient, TelegramDeliveryUnknownError, TelegramError

logger = logging.getLogger(__name__)


def _review_key(row):
    return hashlib.sha256(json.dumps([
        row.tenant, row.database, row.company_id, row.order_id,
    ]).encode()).hexdigest()


def _event_token(row, entry):
    return hashlib.sha256(json.dumps([
        "odoo-approval-notice-v1", row.tenant, row.database,
        row.order_id, row.order_version, entry["id"], row.user_id,
    ]).encode()).hexdigest()[:24]


def _reserve(sf, row, token):
    with sf() as db:
        if db.get(QuotationPdfToken, token):
            return False
        db.add(QuotationPdfToken(
            token=token, role="sync", user_id=row.user_id,
            tenant=row.tenant, database=row.database,
            chat_id=row.chat_id, telegram_binding_id=row.telegram_binding_id,
            order_id=row.order_id, order_name=row.order_name,
            company_id=row.company_id, order_version=row.order_version,
            active=1, created_at=time.time(),
        ))
        try:
            db.commit()
            return True
        except IntegrityError:
            db.rollback()
            return False


def _mark_delivery(sf, token, sent):
    message_id = sent.get("message_id") if isinstance(sent, dict) else None
    if type(message_id) is not int:
        return
    with sf() as db:
        db.query(QuotationPdfToken).filter_by(token=token).update({"message_id": message_id})
        db.commit()


def _confirm_event_token(row):
    return hashlib.sha256(json.dumps([
        "odoo-confirm-notice-v1", row.tenant, row.database,
        row.order_id, row.user_id,
    ]).encode()).hexdigest()[:24]


def _already_decided_via_telegram(sf, row, entry) -> bool:
    rule = entry.get("rule_id")
    actor = entry.get("user_id")
    rule_id = rule[0] if isinstance(rule, (list, tuple)) and rule else None
    actor_uid = actor[0] if isinstance(actor, (list, tuple)) and actor else None
    if not isinstance(rule_id, int) or not isinstance(actor_uid, int):
        return False
    with sf() as db:
        return db.query(QuoteApprovalDelivery).filter(
            QuoteApprovalDelivery.order_id == row.order_id,
            QuoteApprovalDelivery.company_id == row.company_id,
            QuoteApprovalDelivery.rule_id == rule_id,
            QuoteApprovalDelivery.approver_user_id == actor_uid,
            QuoteApprovalDelivery.status.in_((
                "deciding", "approved", "approved_pending", "confirming",
                "confirmed", "confirm_error", "confirm_unknown",
            )),
        ).first() is not None


def _already_confirmed_via_telegram(sf, row) -> bool:
    with sf() as db:
        return db.query(QuoteApprovalDelivery).filter(
            QuoteApprovalDelivery.order_id == row.order_id,
            QuoteApprovalDelivery.company_id == row.company_id,
            QuoteApprovalDelivery.status == "confirmed",
        ).first() is not None


def reconcile_once(settings, sf, *, telegram_client=None, context_factory=None):
    """Poll only requests verified by Gateway; never write to Odoo."""
    client = telegram_client or TelegramClient(settings.TELEGRAM_BOT_TOKEN)
    request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(
        settings=settings, session_factory=sf,
    )))
    context_factory = context_factory or authenticated_context
    with sf() as db:
        sale_rows = db.query(QuotationPdfToken).filter_by(role="sale").order_by(
            QuotationPdfToken.created_at.desc()).all()
        candidates = []
        seen = set()
        sync_tokens = {
            r[0] for r in db.query(QuotationPdfToken.token).filter_by(role="sync").all()
        }
        finished_pdf_tokens = {
            r[0] for r in db.query(QuoteApprovalDelivery.pdf_token).filter(
                QuoteApprovalDelivery.status.in_(("confirmed", "rejected"))
            ).all()
        }
        confirmed_order_keys = {
            (t.tenant, t.database, t.order_id, t.company_id)
            for t in db.query(QuotationPdfToken).filter(
                QuotationPdfToken.token.in_(finished_pdf_tokens)
            ).all()
        } if finished_pdf_tokens else set()
        for row in sale_rows:
            key = (row.tenant, row.database, row.order_id, row.company_id, row.user_id)
            if key in seen:
                continue
            seen.add(key)
            if (row.tenant, row.database, row.order_id, row.company_id) in confirmed_order_keys:
                continue
            if _confirm_event_token(row) in sync_tokens:
                continue
            review = db.get(QuotationApprovalReview, _review_key(row))
            if review and review.verified and review.requester_id == row.user_id:
                candidates.append({column.name: getattr(row, column.name)
                                   for column in QuotationPdfToken.__table__.columns})
                if len(candidates) >= 10:
                    break

    notified_user_orders: set[tuple[str, str, int, int]] = set()
    for values in candidates:
        row = SimpleNamespace(**values)
        notified_user_orders.add((row.tenant, row.database, row.order_id, row.user_id))
        with sf() as db:
            owner = db.get(User, row.user_id)
            conn = db.query(TelegramConnection).filter_by(
                user_id=row.user_id, private_chat_id=row.chat_id,
                binding_id=row.telegram_binding_id, status="connected",
            ).first()
            if not owner or not owner.active or not conn or (
                owner.tenant != row.tenant or owner.database != row.database
            ):
                continue
            scope = TelegramScope(telegram_user_id=conn.telegram_user_id,
                                  chat_id=row.chat_id,
                                  telegram_binding_id=row.telegram_binding_id)
        try:
            with context_factory(request, row.user_id, scope) as ctx:
                order = _read_order_for_token(ctx, row.order_id, row.company_id)
                order_state = order.get("state")
                if order_state not in ("draft", "sent", "sale", "done"):
                    continue
                adapter = QuotationApproval(ctx.service.client, ctx.user.odoo_uid,
                                            ctx.secret, row.company_id)
                state = adapter.inspect(row.order_id)
                entries = sorted(state.get("entries") or [], key=lambda item: item.get("id", 0))
                sent_combined_confirm = False
                for entry in entries:
                    if type(entry.get("id")) is not int or type(entry.get("approved")) is not bool:
                        continue
                    if _already_decided_via_telegram(sf, row, entry):
                        continue
                    token = _event_token(row, entry)
                    if not _reserve(sf, row, token):
                        continue
                    actor = entry.get("user_id") or []
                    actor_name = actor[1] if isinstance(actor, (list, tuple)) and len(actor) > 1 else "Người duyệt"
                    final = state["status"] == "approved" and entry is entries[-1]
                    if entry["approved"] is False:
                        message = f"❌ {actor_name} đã từ chối duyệt báo giá {row.order_name} trên Odoo."
                    elif final and order_state in ("sale", "done"):
                        message = f"✅ {actor_name} đã phê duyệt và xác nhận báo giá {row.order_name} thành đơn bán hàng trên Odoo."
                        sent_combined_confirm = True
                    elif final:
                        message = f"✅ {actor_name} đã phê duyệt báo giá {row.order_name} trên Odoo."
                    else:
                        message = f"✅ {actor_name} đã phê duyệt một bước của báo giá {row.order_name} trên Odoo; còn bước tiếp theo."
                    try:
                        sent = client.send_message(row.chat_id, message)
                        _mark_delivery(sf, token, sent)
                        if sent_combined_confirm:
                            confirm_token = _confirm_event_token(row)
                            if _reserve(sf, row, confirm_token):
                                _mark_delivery(sf, confirm_token, sent)
                    except TelegramDeliveryUnknownError:
                        if sent_combined_confirm:
                            _reserve(sf, row, _confirm_event_token(row))
                        logger.warning("Approval notification delivery uncertain for order %s", row.order_id)
                    except TelegramError as exc:
                        with sf() as db:
                            db.query(QuotationPdfToken).filter_by(token=token).delete()
                            db.commit()
                        logger.warning("Approval notification failed for order %s: %s",
                                       row.order_id, type(exc).__name__)
                if (
                    order_state in ("sale", "done")
                    and not sent_combined_confirm
                    and not _already_confirmed_via_telegram(sf, row)
                ):
                    confirm_token = _confirm_event_token(row)
                    if _reserve(sf, row, confirm_token):
                        try:
                            sent = client.send_message(
                                row.chat_id,
                                f"✅ Báo giá {row.order_name} đã được xác nhận thành đơn bán hàng trên Odoo.",
                            )
                            _mark_delivery(sf, confirm_token, sent)
                        except TelegramDeliveryUnknownError:
                            logger.warning("Confirm notification delivery uncertain for order %s", row.order_id)
                        except TelegramError as exc:
                            with sf() as db:
                                db.query(QuotationPdfToken).filter_by(token=confirm_token).delete()
                                db.commit()
                            logger.warning("Confirm notification failed for order %s: %s",
                                           row.order_id, type(exc).__name__)
                with sf() as db:
                    decided = {entry["rule_id"][0] for entry in entries
                               if entry.get("rule_id")}
                    if state.get("status") in ("approved", "rejected") or order_state in ("sale", "done"):
                        db.query(QuotationPdfToken).filter_by(
                            role="approver", tenant=row.tenant, database=row.database,
                            order_id=row.order_id, active=1,
                        ).update({"active": 0})
                    db.commit()
                if state.get("status") == "pending" and decided and order_state in ("draft", "sent"):
                    _deliver_pending_approval_pdfs(
                        request, ctx, adapter, state, order, row.user_id,
                        row.chat_id, row.telegram_binding_id, ctx.user.name,
                        telegram_client=client,
                    )
        except HTTPException as exc:
            logger.warning("Approval reconciliation aborted tick on order %s: HTTP %s",
                           row.order_id, exc.status_code)
            if exc.status_code in (429, 503):
                return
        except OdooNetworkError as exc:
            logger.warning("Approval reconciliation paused on order %s: %s",
                           row.order_id, type(exc).__name__)
            return
        except Exception as exc:
            logger.warning("Approval reconciliation failed for order %s: %s",
                           row.order_id, type(exc).__name__)

    # Also reconcile active approver PDFs whose order was decided manually on Odoo
    # (for example, when the Odoo creator has not linked Telegram).
    with sf() as db:
        approver_rows = db.query(QuotationPdfToken).filter_by(role="approver", active=1).order_by(
            QuotationPdfToken.created_at.desc()).all()
        approver_candidates = []
        seen_appr = set()
        for row in approver_rows:
            u_key = (row.tenant, row.database, row.order_id, row.user_id)
            if u_key in notified_user_orders or u_key in seen_appr:
                continue
            seen_appr.add(u_key)
            approver_candidates.append({column.name: getattr(row, column.name)
                                        for column in QuotationPdfToken.__table__.columns})
            if len(approver_candidates) >= 10:
                break

    for values in approver_candidates:
        row = SimpleNamespace(**values)
        with sf() as db:
            owner = db.get(User, row.user_id)
            conn = db.query(TelegramConnection).filter_by(
                user_id=row.user_id, private_chat_id=row.chat_id,
                binding_id=row.telegram_binding_id, status="connected",
            ).first()
            if not owner or not owner.active or not conn or (
                owner.tenant != row.tenant or owner.database != row.database
            ):
                continue
            scope = TelegramScope(telegram_user_id=conn.telegram_user_id,
                                  chat_id=row.chat_id,
                                  telegram_binding_id=row.telegram_binding_id)
        try:
            with context_factory(request, row.user_id, scope) as ctx:
                order = _read_order_for_token(ctx, row.order_id, row.company_id)
                order_state = order.get("state")
                adapter = QuotationApproval(ctx.service.client, ctx.user.odoo_uid,
                                            ctx.secret, row.company_id)
                state = adapter.inspect(row.order_id)
                if state.get("status") not in ("approved", "rejected") and order_state not in ("sale", "done", "cancel"):
                    continue
                entries = sorted(state.get("entries") or [], key=lambda item: item.get("id", 0))
                sent_combined_confirm = False
                for entry in entries:
                    if type(entry.get("id")) is not int or type(entry.get("approved")) is not bool:
                        continue
                    if _already_decided_via_telegram(sf, row, entry):
                        continue
                    token = _event_token(row, entry)
                    if not _reserve(sf, row, token):
                        continue
                    actor = entry.get("user_id") or []
                    actor_name = actor[1] if isinstance(actor, (list, tuple)) and len(actor) > 1 else "Người duyệt"
                    final = state.get("status") == "approved" and entry is entries[-1]
                    if entry["approved"] is False:
                        message = f"❌ {actor_name} đã từ chối duyệt báo giá {row.order_name} trên Odoo."
                    elif final and order_state in ("sale", "done"):
                        message = f"✅ {actor_name} đã phê duyệt và xác nhận báo giá {row.order_name} thành đơn bán hàng trên Odoo."
                        sent_combined_confirm = True
                    elif final:
                        message = f"✅ {actor_name} đã phê duyệt báo giá {row.order_name} trên Odoo."
                    else:
                        message = f"✅ {actor_name} đã phê duyệt một bước của báo giá {row.order_name} trên Odoo."
                    try:
                        sent = client.send_message(row.chat_id, message)
                        _mark_delivery(sf, token, sent)
                        if sent_combined_confirm:
                            confirm_token = _confirm_event_token(row)
                            if _reserve(sf, row, confirm_token):
                                _mark_delivery(sf, confirm_token, sent)
                    except TelegramDeliveryUnknownError:
                        if sent_combined_confirm:
                            _reserve(sf, row, _confirm_event_token(row))
                        logger.warning("Approver sync notification uncertain for order %s", row.order_id)
                    except TelegramError as exc:
                        with sf() as db:
                            db.query(QuotationPdfToken).filter_by(token=token).delete()
                            db.commit()
                        logger.warning("Approver sync notification failed for order %s: %s",
                                       row.order_id, type(exc).__name__)
                if (
                    order_state in ("sale", "done")
                    and not sent_combined_confirm
                    and not _already_confirmed_via_telegram(sf, row)
                ):
                    confirm_token = _confirm_event_token(row)
                    if _reserve(sf, row, confirm_token):
                        try:
                            sent = client.send_message(
                                row.chat_id,
                                f"✅ Báo giá {row.order_name} đã được xác nhận thành đơn bán hàng trên Odoo.",
                            )
                            _mark_delivery(sf, confirm_token, sent)
                        except TelegramDeliveryUnknownError:
                            logger.warning("Approver confirm notification uncertain for order %s", row.order_id)
                        except TelegramError as exc:
                            with sf() as db:
                                db.query(QuotationPdfToken).filter_by(token=confirm_token).delete()
                                db.commit()
                            logger.warning("Approver confirm notification failed for order %s: %s",
                                           row.order_id, type(exc).__name__)
                with sf() as db:
                    db.query(QuotationPdfToken).filter_by(
                        role="approver", tenant=row.tenant, database=row.database,
                        order_id=row.order_id, active=1,
                    ).update({"active": 0})
                    db.commit()
        except HTTPException as exc:
            logger.warning("Approver reconciliation aborted tick on order %s: HTTP %s",
                           row.order_id, exc.status_code)
            if exc.status_code in (429, 503):
                return
        except OdooNetworkError as exc:
            logger.warning("Approver reconciliation paused on order %s: %s",
                           row.order_id, type(exc).__name__)
            return
        except Exception as exc:
            logger.warning("Approver reconciliation failed for order %s: %s",
                           row.order_id, type(exc).__name__)


def reconcile_odoo_pending_approvals(settings, sf, *, telegram_client=None, context_factory=None):
    """Discover quotations submitted for Studio approval on Odoo web and deliver PDFs to Telegram approvers."""
    if not getattr(settings, "ENABLE_QUOTATION_APPROVAL_FLOW", False) or not settings.TELEGRAM_BOT_TOKEN:
        return
    client = telegram_client or TelegramClient(settings.TELEGRAM_BOT_TOKEN)
    request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(
        settings=settings, session_factory=sf,
    )))
    context_factory = context_factory or authenticated_context

    with sf() as db:
        connected = (
            db.query(User, TelegramConnection)
            .join(TelegramConnection, TelegramConnection.user_id == User.id)
            .filter(User.active.is_(True), TelegramConnection.status == "connected")
            .all()
        )
        scanners = [
            (
                user.id,
                user.tenant,
                user.database,
                conn.telegram_user_id,
                conn.private_chat_id,
                conn.binding_id,
            )
            for user, conn in connected
            if conn.private_chat_id and conn.binding_id
        ]

    processed_orders: set[tuple[str, str, int]] = set()
    for user_id, tenant, database, tg_uid, chat_id, binding_id in scanners:
        scope = TelegramScope(
            telegram_user_id=tg_uid,
            chat_id=chat_id,
            telegram_binding_id=binding_id,
        )
        try:
            with context_factory(request, user_id, scope) as ctx:
                rules = ctx.call(
                    "studio.approval.rule",
                    "search_read",
                    [[("model_id.model", "=", "sale.order"), ("method", "=", APPROVAL_METHOD), ("active", "=", True)]],
                    {"fields": ["id"], "limit": 50},
                )
                rule_ids = [r["id"] for r in (rules or []) if isinstance(r.get("id"), int)]
                if not rule_ids:
                    continue
                cutoff_str = (datetime.now(timezone.utc) - timedelta(hours=24)).strftime("%Y-%m-%d %H:%M:%S")
                reqs = ctx.call(
                    "studio.approval.request",
                    "search_read",
                    [[("rule_id", "in", rule_ids), ("res_id", "!=", False), ("create_date", ">=", cutoff_str)]],
                    {"fields": ["id", "res_id", "rule_id"], "limit": 20, "order": "id desc"},
                )
                order_ids: list[int] = []
                for req in reqs or []:
                    res_id = req.get("res_id")
                    if isinstance(res_id, int) and res_id not in order_ids:
                        order_ids.append(res_id)

                for order_id in order_ids:
                    order_key = (tenant, database, order_id)
                    if order_key in processed_orders:
                        continue
                    try:
                        headers = ctx.call(
                            "sale.order",
                            "search_read",
                            [[("id", "=", order_id)]],
                            {"fields": ["id", "name", "state", "company_id", "user_id", "create_uid", "write_date"], "limit": 1},
                        )
                        if not headers:
                            continue
                        raw_order = headers[0]
                        processed_orders.add(order_key)
                        if raw_order.get("state") not in ("draft", "sent"):
                            continue
                        company_id = _m2o(raw_order.get("company_id")) or ctx.default_company_id
                        order = _read_order_for_token(ctx, order_id, company_id)
                        version = _order_version(order)
                        adapter = QuotationApproval(ctx.service.client, ctx.user.odoo_uid, ctx.secret, company_id)
                        state = adapter.inspect(order_id)
                        if state.get("status") != "pending":
                            continue
                        approver_uids = _find_approver_uids(adapter, state)
                        if not approver_uids:
                            continue
                        with sf() as db:
                            linked_approvers = (
                                db.query(User.id)
                                .join(TelegramConnection, TelegramConnection.user_id == User.id)
                                .filter(
                                    User.active.is_(True),
                                    User.tenant == tenant,
                                    User.database == database,
                                    User.odoo_uid.in_(list(approver_uids)),
                                    TelegramConnection.status == "connected",
                                )
                                .all()
                            )
                            approver_user_ids = {row_id for (row_id,) in linked_approvers}
                            if not approver_user_ids:
                                continue
                            already_sent = {
                                row_uid for (row_uid,) in db.query(QuotationPdfToken.user_id).filter(
                                    QuotationPdfToken.role == "approver",
                                    QuotationPdfToken.tenant == tenant,
                                    QuotationPdfToken.database == database,
                                    QuotationPdfToken.order_id == order_id,
                                    QuotationPdfToken.order_version == version,
                                    QuotationPdfToken.active == 1,
                                    QuotationPdfToken.user_id.in_(list(approver_user_ids)),
                                ).all()
                            }
                            if approver_user_ids.issubset(already_sent):
                                continue

                        # Resolve Odoo creator/salesperson to a linked Telegram user if available.
                        requester_user_id = None
                        requester_chat_id = None
                        requester_binding_id = None
                        salesperson_m2o = raw_order.get("user_id")
                        creator_m2o = raw_order.get("create_uid")
                        requester_name = (
                            salesperson_m2o[1]
                            if isinstance(salesperson_m2o, (list, tuple)) and len(salesperson_m2o) > 1
                            else (
                                creator_m2o[1]
                                if isinstance(creator_m2o, (list, tuple)) and len(creator_m2o) > 1
                                else "Odoo"
                            )
                        )
                        candidate_uids = [uid for uid in (_m2o(salesperson_m2o), _m2o(creator_m2o)) if isinstance(uid, int)]
                        if candidate_uids:
                            with sf() as db:
                                req_matches = (
                                    db.query(User, TelegramConnection)
                                    .join(TelegramConnection, TelegramConnection.user_id == User.id)
                                    .filter(
                                        User.active.is_(True),
                                        User.tenant == tenant,
                                        User.database == database,
                                        User.odoo_uid.in_(candidate_uids),
                                        TelegramConnection.status == "connected",
                                    )
                                    .all()
                                )
                                by_odoo_uid = {u.odoo_uid: (u, c) for u, c in req_matches if c.private_chat_id and c.binding_id}
                                for cand_uid in candidate_uids:
                                    if cand_uid in by_odoo_uid:
                                        req_u, req_c = by_odoo_uid[cand_uid]
                                        requester_user_id = req_u.id
                                        requester_chat_id = req_c.private_chat_id
                                        requester_binding_id = req_c.binding_id
                                        requester_name = req_u.name or requester_name
                                        break

                        # Record verified commercial snapshot so approver buttons pass require_review().
                        business = BusinessService(ctx)
                        business.company_id = company_id
                        digest = commercial_snapshot(business, order)
                        rkey = hashlib.sha256(json.dumps([tenant, database, company_id, order_id]).encode()).hexdigest()
                        with sf() as db:
                            existing_review = db.get(QuotationApprovalReview, rkey)
                            if existing_review is None:
                                db.add(QuotationApprovalReview(
                                    key=rkey,
                                    digest=digest,
                                    operation_id=f"odoo-web-{order_id}",
                                    requester_id=requester_user_id or 0,
                                    created_at=time.time(),
                                    verified=1,
                                ))
                            else:
                                existing_review.digest = digest
                                existing_review.verified = 1
                                if requester_user_id and not existing_review.requester_id:
                                    existing_review.requester_id = requester_user_id
                            if requester_user_id and requester_chat_id and requester_binding_id:
                                existing_sale = db.query(QuotationPdfToken).filter_by(
                                    role="sale",
                                    user_id=requester_user_id,
                                    tenant=tenant,
                                    database=database,
                                    order_id=order_id,
                                    company_id=company_id,
                                ).first()
                                if existing_sale is None:
                                    db.add(QuotationPdfToken(
                                        token=secrets.token_hex(12),
                                        role="sale",
                                        user_id=requester_user_id,
                                        tenant=tenant,
                                        database=database,
                                        chat_id=requester_chat_id,
                                        telegram_binding_id=requester_binding_id,
                                        order_id=order_id,
                                        order_name=order["name"],
                                        company_id=company_id,
                                        order_version=version,
                                        active=0,
                                        created_at=time.time(),
                                    ))
                            db.commit()

                        _deliver_pending_approval_pdfs(
                            request, ctx, adapter, state, order,
                            requester_user_id, requester_chat_id,
                            requester_binding_id, requester_name,
                            telegram_client=client,
                        )
                    except OdooError as exc:
                        logger.warning("Odoo pending quotation approval sync failed for order %s: %s",
                                       order_id, type(exc).__name__)
                    except Exception as exc:
                        logger.warning("Odoo pending quotation approval delivery failed for order %s: %s",
                                       order_id, type(exc).__name__)
        except Exception as exc:
            logger.warning("Odoo pending quotation approval scan failed for user %s: %s",
                           user_id, type(exc).__name__)


class ApprovalSyncWorker:
    def __init__(self, settings, sf):
        self.settings, self.sf = settings, sf
        self.stop_event = Event()
        self.thread = Thread(target=self._run, daemon=True, name="ApprovalSync")

    def start(self):
        self.thread.start()

    def stop(self):
        self.stop_event.set()
        self.thread.join(timeout=5)

    def _run(self):
        while not self.stop_event.wait(60):
            reconcile_once(self.settings, self.sf)
            try:
                reconcile_odoo_pending_approvals(self.settings, self.sf)
            except Exception as exc:
                logger.warning("Odoo pending quotation approval sync failed: %s", type(exc).__name__)
            try:
                from app.business.purchase_approval import reconcile_purchase_approvals
                reconcile_purchase_approvals(self.settings, self.sf)
            except Exception as exc:
                logger.warning("Purchase approval sync failed: %s", type(exc).__name__)

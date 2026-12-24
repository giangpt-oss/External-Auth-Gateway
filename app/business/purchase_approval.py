"""Versioned Telegram approval buttons & notifications for Odoo Purchase Orders (RFQ -> to approve -> purchase)."""
from __future__ import annotations

import base64
from datetime import date
import hashlib
import json
import logging
import re
import secrets
import time
from typing import Any

from sqlalchemy.exc import IntegrityError

from app.business.models import BusinessPreparation, PurchaseApprovalToken
from app.business.service import BusinessError, BusinessService
from app.models import ActionOperation, TelegramConnection, User
from app.odoo.client import OdooAccessError, OdooError, OdooNetworkError
from app.reporting.schemas import TelegramScope
from app.telegram.client import TelegramClient, TelegramDeliveryUnknownError

logger = logging.getLogger(__name__)

TOKEN_RE = re.compile(r"^[0-9a-f]{24}$")
TOKEN_TTL_SECONDS = 7 * 24 * 3600
MAX_PDF_BYTES = 49 * 1024 * 1024
COMPOSER = "mail.compose.message"


def render_purchase_pdf(ctx, record: dict[str, Any]) -> tuple[str, bytes]:
    """Render Odoo RFQ / Purchase Order PDF via Odoo's transient mail composer attachment."""
    order_id = record["id"]
    company = record.get("company_id")
    company_id = company[0] if isinstance(company, (list, tuple)) and company else ctx.default_company_id
    ctx.selected_companies([company_id])
    orders = ctx.call(
        "purchase.order",
        "search_read",
        [[("id", "=", order_id), ("company_id", "=", company_id)]],
        {"fields": ["name", "state", "order_line"], "limit": 1},
    )
    if not orders:
        raise OdooAccessError("Không có quyền đọc đơn mua trong công ty này.")
    order = orders[0]
    lines = order.get("order_line") or []
    if lines and ctx.call("purchase.order.line", "search_count", [[("id", "in", lines)]]) != len(lines):
        raise OdooAccessError("Không có quyền đọc đầy đủ các dòng đơn mua.")

    is_confirmed = order.get("state") in ("purchase", "done")
    report_xml = ("purchase", "action_report_purchase_order") if is_confirmed else ("purchase", "report_purchase_quotation")
    tmpl_xml = ("purchase", "email_template_edi_purchase_done") if is_confirmed else ("purchase", "email_template_edi_purchase")

    model, report_id = ctx.call("ir.model.data", "check_object_reference", list(report_xml))
    if model != "ir.actions.report" or not report_id:
        raise OdooAccessError("Không tìm thấy mẫu in PDF đơn mua trên Odoo.")
    reports = ctx.call(
        model,
        "search_read",
        [[("id", "=", report_id), ("model", "=", "purchase.order"), ("report_type", "=", "qweb-pdf")]],
        {"fields": ["group_ids"]},
    )
    if not reports:
        raise OdooError("Mẫu in đơn mua không phải định dạng PDF.")
    groups = reports[0].get("group_ids") or []
    if groups:
        profile = ctx.call("res.users", "read", [[ctx.user.odoo_uid]], {"fields": ["all_group_ids"]})
        if not profile or not set(groups).intersection(profile[0].get("all_group_ids") or []):
            raise OdooAccessError("Tài khoản không thuộc nhóm được phép in đơn mua.")

    t_model, template_id = ctx.call("ir.model.data", "check_object_reference", list(tmpl_xml))
    if t_model != "mail.template" or not template_id:
        raise OdooAccessError("Không tìm thấy mẫu email đơn mua trên Odoo.")
    templates = ctx.call(t_model, "read", [[template_id]], {"fields": ["model", "report_template_ids", "attachment_ids"]})
    if not templates or templates[0].get("model") != "purchase.order" or report_id not in (templates[0].get("report_template_ids") or []):
        raise OdooError("Mẫu email đơn mua chưa gắn báo cáo PDF tương ứng.")

    composer_id = ctx.call(
        COMPOSER,
        "create",
        [{
            "model": "purchase.order",
            "res_ids": repr([order_id]),
            "composition_mode": "comment",
            "template_id": template_id,
            "body": False,
        }],
    )
    composers = ctx.call(COMPOSER, "read", [[composer_id]], {"fields": ["attachment_ids"]})
    static_ids = set(templates[0].get("attachment_ids") or [])
    generated_ids = [item for item in (composers[0].get("attachment_ids") or []) if item not in static_ids] if composers else []
    attachments = ctx.call(
        "ir.attachment",
        "search_read",
        [[
            ("id", "in", generated_ids),
            ("res_model", "=", COMPOSER),
            ("res_id", "=", 0),
            ("create_uid", "=", ctx.user.odoo_uid),
            ("type", "=", "binary"),
            ("mimetype", "=", "application/pdf"),
            ("file_size", "<=", MAX_PDF_BYTES),
        ]],
        {"fields": ["name", "datas"], "limit": 2, "context": {"bin_size": False}},
    )
    if len(attachments) != 1 or not attachments[0].get("datas"):
        raise OdooError("Odoo không trả về file PDF đơn mua hợp lệ.")
    attachment = attachments[0]
    content = base64.b64decode(attachment["datas"], validate=True)
    if not content.startswith(b"%PDF-") or len(content) > MAX_PDF_BYTES:
        raise OdooError("Dữ liệu trả về không phải file PDF đơn mua hợp lệ.")
    filename = attachment.get("name") or f"{order.get('name') or record.get('name') or order_id}.pdf"
    if not filename.lower().endswith(".pdf"):
        filename += ".pdf"
    return filename, content


class PurchaseStudioApproval:
    """Native Odoo Studio approval rules protecting purchase.order.button_confirm."""

    METHOD = "button_confirm"

    def __init__(self, ctx, company_id: int):
        self.ctx = ctx
        self.company_id = company_id
        self.client = ctx.service.client
        self.uid = ctx.user.odoo_uid
        self.secret = ctx.secret

    def _call(self, model: str, method: str, args: list, **kwargs):
        context = kwargs.get("context") or {}
        kwargs["context"] = {**context, "allowed_company_ids": [self.company_id], "force_company": self.company_id}
        return self.client.execute(self.uid, self.secret, model, method, args, kwargs)

    def inspect(self, record_id: int) -> dict[str, Any]:
        rows = self._call(
            "purchase.order",
            "search_read",
            [[("id", "=", record_id), ("company_id", "=", self.company_id)]],
            fields=["id", "name", "state"],
            limit=1,
        )
        if len(rows) != 1:
            raise OdooAccessError("Không có quyền xem đơn mua trong công ty đã chọn.")
        raw = self.client.studio_approval_spec(
            self.uid, self.secret, record_id, self.METHOD, self.company_id, model="purchase.order"
        )
        if not isinstance(raw, dict) or not isinstance(raw.get("purchase.order"), list) or not isinstance(raw.get("all_rules"), dict):
            raise OdooError("Phản hồi kiểm tra quy tắc phê duyệt Studio không hợp lệ.")
        matches = [val for key, val in raw.get("purchase.order", []) if key == [record_id, self.METHOD, False]]
        if not matches:
            return {"status": "no_rules", "record": rows[0], "rules": [], "entries": [], "requests": []}
        data = matches[0]
        if not isinstance(data, dict):
            raise OdooError("Dữ liệu quy tắc phê duyệt Studio không hợp lệ.")
        rules = []
        for rule_id in data.get("rules", []):
            rule = raw.get("all_rules", {}).get(str(rule_id)) or raw.get("all_rules", {}).get(rule_id)
            if rule and rule.get("method") == self.METHOD and not rule.get("action_id"):
                rules.append(rule)
        rules.sort(key=lambda r: (r.get("sequence", 0) or 0, r.get("id", 0)))
        if not rules:
            return {"status": "no_rules", "record": rows[0], "rules": [], "entries": [], "requests": []}
        entries = data.get("entries", [])
        approved = {item["rule_id"][0] for item in entries if item.get("approved") is True}
        rejected = {item["rule_id"][0] for item in entries if item.get("approved") is False}
        requests = self._call(
            "studio.approval.request",
            "search_read",
            [[("res_id", "=", record_id), ("rule_id", "in", [r["id"] for r in rules])]],
            fields=["id", "rule_id", "res_id"],
        )
        if all(r["id"] in approved for r in rules):
            status = "approved"
        elif any(r["id"] in rejected for r in rules):
            status = "rejected"
        elif requests:
            status = "pending"
        else:
            status = "not_requested"
        return {"status": status, "record": rows[0], "rules": rules, "entries": entries, "requests": requests}

    def require_approved(self, record_id: int) -> dict[str, Any]:
        state = self.inspect(record_id)
        if state["rules"] and state["status"] != "approved":
            raise OdooAccessError("Đơn mua chưa được phê duyệt đủ các bước trên Odoo.")
        return state

    def _rule_approver_uids(self, rule: dict[str, Any]) -> list[int]:
        uids: set[int] = set()
        for uid in rule.get("approver_ids") or []:
            if type(uid) is int:
                uids.add(uid)
        group = rule.get("approval_group_id")
        gid = group[0] if isinstance(group, list | tuple) and group else group
        if type(gid) is int:
            try:
                gfields = self.ctx.read_fields("res.groups")
                rel = next((name for name in ("user_ids", "users") if name in gfields), "users")
                groups = self._call("res.groups", "read", [[gid]], fields=[rel])
                if groups:
                    uids.update(u for u in (groups[0].get(rel) or []) if type(u) is int)
            except OdooError:
                pass
        return sorted(uids)

    def active_approver_uids(self, state: dict[str, Any]) -> list[int]:
        """Return approver UIDs for ONLY the next pending Studio rule in sequence order."""
        ordered_rules = sorted(state.get("rules") or [], key=lambda r: (r.get("sequence", 0) or 0, r.get("id", 0)))
        decided_ids = {e["rule_id"][0] for e in state.get("entries") or [] if e.get("rule_id")}
        pending_rules = [r for r in ordered_rules if r["id"] not in decided_ids]
        if not pending_rules:
            return []
        return self._rule_approver_uids(pending_rules[0])

    def approver_uids(self, state: dict[str, Any]) -> list[int]:
        approved = {e["rule_id"][0] for e in state.get("entries") or [] if e.get("approved") is True}
        remaining = [r for r in state.get("rules") or [] if r["id"] not in approved] or (state.get("rules") or [])
        uids: set[int] = set()
        for rule in remaining:
            uids.update(self._rule_approver_uids(rule))
        return sorted(uids)

    def request(self, record_id: int) -> dict[str, Any]:
        state = self.inspect(record_id)
        if not state["rules"]:
            return state
        if state["status"] in ("approved", "rejected"):
            raise OdooAccessError("Đơn mua đã có kết quả phê duyệt; không tạo lại yêu cầu.")
        if state["status"] == "not_requested":
            if any(rule.get("can_validate") is True for rule in state["rules"]):
                activities = self._ensure_activities(record_id, state) or {}
                default_activity_id = next(iter(activities.values()), None)
                for rule in state["rules"]:
                    activity_id = next(
                        (activities[uid] for uid in (rule.get("approver_ids") or []) if uid in activities),
                        default_activity_id,
                    )
                    vals: dict[str, Any] = {"rule_id": rule["id"], "res_id": record_id}
                    if activity_id is not None:
                        vals["mail_activity_id"] = activity_id
                    self._call("studio.approval.request", "create", [vals])
            else:
                self._call("studio.approval.rule", "check_approval", ["purchase.order", record_id, self.METHOD, False])
            state = self.inspect(record_id)
        if state["status"] != "pending" or not state["requests"]:
            raise OdooError("Odoo chưa xác nhận yêu cầu duyệt Studio đang chờ.")
        self._ensure_activities(record_id, state)
        return self.inspect(record_id)

    def _ensure_activities(self, record_id: int, state: dict[str, Any]) -> dict[int, int]:
        recipients = self.approver_uids(state)
        if not recipients:
            return {}
        try:
            existing = self._call(
                "mail.activity",
                "search_read",
                [[("res_model", "=", "purchase.order"), ("res_id", "=", record_id), ("user_id", "in", recipients)]],
                fields=["id", "user_id", "summary"],
            )
            by_user = {
                r["user_id"][0]: r["id"]
                for r in existing
                if "grant" in str(r.get("summary") or "").casefold()
            }
            missing = set(recipients) - set(by_user)
            if not missing:
                return by_user
            model = self._call("ir.model", "search_read", [[("model", "=", "purchase.order")]], fields=["id"], limit=1)
            todo = self._call(
                "ir.model.data",
                "search_read",
                [[("module", "=", "mail"), ("name", "=", "mail_activity_data_todo"), ("model", "=", "mail.activity.type")]],
                fields=["res_id"],
                limit=1,
            )
            if len(model) == 1 and len(todo) == 1:
                for uid in sorted(missing):
                    created_id = self._call("mail.activity", "create", [{
                        "res_model_id": model[0]["id"],
                        "res_id": record_id,
                        "activity_type_id": todo[0]["res_id"],
                        "user_id": uid,
                        "summary": "Grant Approval",
                        "date_deadline": date.today().isoformat(),
                    }])
                    if isinstance(created_id, int):
                        by_user[uid] = created_id
            return by_user
        except OdooError as exc:
            logger.warning("Could not ensure PO approval activities: %s", type(exc).__name__)
            return {}

    def decide(self, record_id: int, *, approved: bool) -> dict[str, Any]:
        state = self.inspect(record_id)
        if not state["rules"]:
            raise OdooAccessError("Đơn mua không có quy tắc duyệt Studio.")
        if not state["requests"]:
            raise OdooAccessError("Đơn mua chưa được gửi yêu cầu phê duyệt.")
        if state["status"] in ("approved", "rejected"):
            raise OdooAccessError("Đơn mua đã có kết quả phê duyệt cuối cùng.")
        ordered_rules = sorted(state["rules"], key=lambda r: (r.get("sequence", 0) or 0, r.get("id", 0)))
        decided_ids = {e["rule_id"][0] for e in state["entries"] if e.get("rule_id")}
        pending_rules = [r for r in ordered_rules if r["id"] not in decided_ids]
        if not pending_rules:
            raise OdooAccessError("Đơn mua không còn bước phê duyệt nào đang chờ.")
        active_rule = pending_rules[0]
        if active_rule.get("can_validate") is not True:
            raise OdooAccessError("Đơn mua đang chờ cấp duyệt trước đó hoặc tài khoản của bạn không có quyền ở bước duyệt hiện tại.")
        self._call("studio.approval.rule", "set_approval", [[active_rule["id"]]], res_id=record_id, approved=approved)
        return self.inspect(record_id)



def _ensure_table(sf) -> None:
    try:
        with sf() as db:
            PurchaseApprovalToken.__table__.create(bind=db.get_bind(), checkfirst=True)
    except Exception:
        logger.exception("Could not initialize purchase approval storage")
        raise


def requester_po_keyboard(token: str) -> list[list[dict[str, str]]]:
    return [[
        {"text": "Chỉnh sửa", "callback_data": f"pedit:{token}"},
        {"text": "Xác nhận gửi duyệt", "callback_data": f"pappr:{token}"},
    ]]


def approver_po_keyboard(token: str) -> list[list[dict[str, str]]]:
    return [
        [
            {"text": "Xác nhận duyệt", "callback_data": f"pgrant:{token}"},
            {"text": "Từ chối", "callback_data": f"prej:{token}"},
        ],
        [
            {"text": "Yêu cầu chỉnh sửa", "callback_data": f"pfeed:{token}"},
        ],
    ]


def _load_valid_token(
    sf,
    *,
    token: str,
    role: str,
    user_id: int,
    tenant: str,
    database: str,
    scope: TelegramScope,
) -> PurchaseApprovalToken | None:
    if not isinstance(token, str) or not TOKEN_RE.fullmatch(token):
        return None
    _ensure_table(sf)
    with sf() as db:
        row = db.get(PurchaseApprovalToken, token)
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


def _find_purchase_manager_uids(ctx) -> set[int]:
    """Resolve the membership field from the schema for the deployed Odoo version."""
    try:
        ref = ctx.call("ir.model.data", "search_read",
                       [[("module", "=", "purchase"), ("name", "=", "group_purchase_manager")]],
                       {"fields": ["res_id"], "limit": 1})
        if not ref or not ref[0].get("res_id"):
            return set()
        fields = ctx.read_fields("res.groups")
        relation = next((name for name in ("user_ids", "users") if name in fields), None)
        if not relation:
            return set()
        groups = ctx.call("res.groups", "read", [[ref[0]["res_id"]]], {"fields": [relation]})
        return {uid for uid in groups[0].get(relation, []) if type(uid) is int} if groups else set()
    except OdooError as exc:
        logger.warning("Could not query purchase managers: %s", type(exc).__name__)
        return set()


def _m2o_id(value: Any) -> Any:
    if isinstance(value, list | tuple) and value:
        return value[0]
    return value or None


def _norm_num(value: Any) -> str:
    if value is None or value is False:
        return "0"
    return f"{float(value):.6f}"


def _compute_commercial_snapshot(ctx, order_id: int, company_id: int) -> tuple[str, dict[str, Any]]:
    """Compute a commercial-only snapshot & SHA-256 fingerprint (excludes chatter/approval activities/write_date)."""
    service = BusinessService(ctx)
    service.company_id = ctx.selected_companies([company_id])[0]
    order_fields_meta = ctx.read_fields("purchase.order")
    header_fields = [f for f in ("partner_id", "currency_id", "company_id", "date_planned", "order_line") if f in order_fields_meta]
    record = service.record("purchase.order", order_id, header_fields, track=False)

    line_ids = record.get("order_line") or []
    line_items = []
    if line_ids:
        line_meta = ctx.read_fields("purchase.order.line")
        uom_field = "product_uom_id" if "product_uom_id" in line_meta else ("product_uom" if "product_uom" in line_meta else None)
        tax_field = "tax_ids" if "tax_ids" in line_meta else ("taxes_id" if "taxes_id" in line_meta else None)
        req_line_fields = [f for f in ("id", "sequence", "product_id", "product_qty", uom_field, "price_unit", tax_field, "discount", "date_planned") if f and f in line_meta]
        raw_lines = ctx.call(
            "purchase.order.line",
            "search_read",
            [[("id", "in", line_ids)]],
            {"fields": req_line_fields},
        )
        for ln in sorted(raw_lines, key=lambda r: (r.get("sequence") or 0, r.get("id") or 0)):
            taxes = sorted(int(t) for t in (ln.get(tax_field) or []) if isinstance(t, int)) if tax_field else []
            line_items.append({
                "id": ln.get("id"),
                "product_id": _m2o_id(ln.get("product_id")),
                "product_qty": _norm_num(ln.get("product_qty")),
                "uom_id": _m2o_id(ln.get(uom_field)) if uom_field else None,
                "price_unit": _norm_num(ln.get("price_unit")),
                "taxes": taxes,
                "discount": _norm_num(ln.get("discount")),
                "date_planned": str(ln.get("date_planned") or ""),
            })
    snapshot_payload = {
        "order_id": order_id,
        "company_id": _m2o_id(record.get("company_id")) or company_id,
        "partner_id": _m2o_id(record.get("partner_id")),
        "currency_id": _m2o_id(record.get("currency_id")),
        "date_planned": str(record.get("date_planned") or ""),
        "lines": line_items,
    }
    canonical = json.dumps(snapshot_payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    fingerprint = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
    return fingerprint, snapshot_payload


def _save_review(db, ctx, *, token, user_id, scope, order_id, company_id):
    fingerprint, snapshot_payload = _compute_commercial_snapshot(ctx, order_id, company_id)
    now = time.time()
    db.add(BusinessPreparation(
        id="pr_" + token, user_id=user_id, tenant=ctx.user.tenant, database=ctx.user.database,
        binding_id=scope.telegram_binding_id, chat_id=str(scope.chat_id), action="purchase.review",
        data_json=json.dumps({
            "commercial_fingerprint": fingerprint,
            "commercial_snapshot": snapshot_payload,
        }, ensure_ascii=False, sort_keys=True),
        created_at=now, expires_at=now + TOKEN_TTL_SECONDS,
    ))


def _verify_commercial_snapshot(sf, ctx, row: PurchaseApprovalToken, scope: TelegramScope) -> tuple[dict[str, Any] | None, str | None]:
    """Verify commercial snapshot exists, matches principal, and has not changed since PDF preview."""
    from app.business.routes import principal

    with sf() as db:
        review = db.get(BusinessPreparation, "pr_" + row.token)
        if not review or review.expires_at <= time.time():
            return {"status": "stale", "message": "Bản xem trước đã hết hiệu lực. Vui lòng tạo lại bản xem trước mới."}, None
        principal(review, ctx, scope)
        saved_raw = json.loads(review.data_json)
    if not isinstance(saved_raw, dict) or not saved_raw.get("commercial_fingerprint"):
        return {
            "status": "stale",
            "message": "Token xem trước cũ thiếu dấu phiên bản thương mại. Vui lòng tạo lại bản xem trước PDF mới.",
        }, None
    saved_fp = str(saved_raw["commercial_fingerprint"])
    live_fp, _ = _compute_commercial_snapshot(ctx, row.order_id, row.company_id)
    if live_fp != saved_fp:
        return {
            "status": "stale",
            "message": "Nội dung thương mại đơn mua đã thay đổi sau khi tạo bản xem trước PDF. Nút cũ đã hết hiệu lực; vui lòng tạo bản xem trước mới.",
        }, None
    return None, saved_fp


def _token_operation_id(token: str) -> str:
    return f"purchase_token:{token}"


def _check_existing_token_operation(sf, user_id: int, token: str, expected_action: str) -> dict[str, Any] | None:
    op_id = _token_operation_id(token)
    with sf() as db:
        existing = db.query(ActionOperation).filter_by(user_id=user_id, operation_id=op_id).first()
        if not existing:
            return None
        if existing.action != expected_action:
            return {
                "status": "conflict",
                "operation_id": op_id,
                "message": "Token phê duyệt này đã được sử dụng cho một quyết định khác; không thể thực hiện quyết định đối nghịch.",
            }
        if existing.status == "completed":
            saved = json.loads(existing.result_json) if existing.result_json else {"status": "completed", "message": "Quyết định đã được xử lý trước đó."}
            saved["operation_id"] = op_id
            return saved
        if existing.status in ("in_progress", "unknown_result"):
            return {
                "status": existing.status,
                "operation_id": op_id,
                "message": existing.error_message or "Thao tác đang được xử lý hoặc chưa xác định kết quả trên Odoo. Giữ mã thao tác để đối soát, không tự gửi lại.",
            }
        return None


def _claim_token_operation(sf, user_id: int, token: str, action: str, payload_hash: str, binding_id: str) -> tuple[str | None, dict[str, Any] | None]:
    op_id = _token_operation_id(token)
    existing = _check_existing_token_operation(sf, user_id, token, action)
    if existing is not None:
        return None, existing
    with sf() as db:
        db.add(ActionOperation(
            operation_id=op_id,
            user_id=user_id,
            action=action,
            payload_hash=payload_hash,
            telegram_binding_id=binding_id,
            status="in_progress",
        ))
        try:
            db.commit()
            return op_id, None
        except IntegrityError:
            db.rollback()
    return None, _check_existing_token_operation(sf, user_id, token, action) or {
        "status": "in_progress",
        "operation_id": op_id,
        "message": "Thao tác đang được xử lý ở yêu cầu khác.",
    }


def _finish_token_operation(sf, user_id: int, op_id: str, *, status: str, result: dict[str, Any] | None = None, error_message: str | None = None) -> None:
    with sf() as db:
        op = db.query(ActionOperation).filter_by(user_id=user_id, operation_id=op_id).first()
        if not op:
            return
        op.status = status
        if result is not None:
            op.result_json = json.dumps(result, ensure_ascii=False, default=str)
        if error_message is not None:
            op.error_message = error_message
        db.commit()


def _release_pre_dispatch_operation(sf, user_id: int, op_id: str) -> None:
    with sf() as db:
        db.query(ActionOperation).filter_by(user_id=user_id, operation_id=op_id, status="in_progress").delete()
        db.commit()


def _execute_review(request, ctx, row, scope, action):
    """Use the same permission checks, document lock and durable ledger as Business actions."""
    from app.business.routes import execute_business_action, gate, principal
    from app.internal.actions import UserActionRequest

    gate(request.app.state.settings, action)
    sf = request.app.state.session_factory
    service = BusinessService(ctx)
    service.company_id = ctx.selected_companies([row.company_id])[0]
    prepared_id = "bp_" + row.token + "_" + action.rsplit(".", 1)[1]
    with sf() as db:
        prepared = db.get(BusinessPreparation, prepared_id)
        if not prepared:
            review = db.get(BusinessPreparation, "pr_" + row.token)
            if not review or review.expires_at <= time.time():
                return {"status": "stale", "message": "Bản xem trước đã hết hiệu lực. Hãy lấy lại thông tin đơn mua."}
            principal(review, ctx, scope)
            saved_raw = json.loads(review.data_json)
            if isinstance(saved_raw, dict) and saved_raw.get("commercial_fingerprint"):
                live_fp, _ = _compute_commercial_snapshot(ctx, row.order_id, row.company_id)
                if live_fp != str(saved_raw["commercial_fingerprint"]):
                    return {
                        "status": "stale",
                        "message": "Nội dung thương mại đơn mua đã thay đổi sau khi tạo bản xem trước PDF. Nút cũ đã hết hiệu lực; vui lòng tạo bản xem trước mới.",
                    }
            else:
                service.verify_snapshot(saved_raw)
            payload = {"company_id": row.company_id, "target_id": row.order_id}
            result = service.prepare(action, payload)
            if not (isinstance(saved_raw, dict) and saved_raw.get("commercial_fingerprint")):
                service.verify_snapshot(saved_raw)
            if result["status"] != "ready":
                return result
            result.pop("_values", None)
            now = time.time()
            db.add(BusinessPreparation(
                id=prepared_id, user_id=row.user_id, tenant=row.tenant, database=row.database,
                binding_id=row.telegram_binding_id, chat_id=str(row.chat_id), action=action,
                data_json=json.dumps(result, ensure_ascii=False), created_at=now, expires_at=now + 300,
            ))
            try:
                db.commit()
            except IntegrityError:
                db.rollback()  # A simultaneous click prepared the same deterministic operation.
    op_id = "purchase_" + row.token
    response = execute_business_action(row.user_id, UserActionRequest(
        operation_id=op_id, action=action,
        telegram_user_id=scope.telegram_user_id, chat_id=scope.chat_id,
        telegram_binding_id=scope.telegram_binding_id, arguments={"prepared_id": prepared_id},
    ), request)
    out = response.get("result") or response
    if isinstance(out, dict):
        out.setdefault("operation_id", op_id)
    return out


def _format_po_summary(record: dict[str, Any], prefix: str | None = None) -> str:
    state_map = {
        "draft": "RFQ nháp",
        "sent": "RFQ đã gửi",
        "to approve": "Chờ phê duyệt",
        "purchase": "Đơn mua đã xác nhận",
        "done": "Đơn mua đã khóa",
        "cancel": "Đã hủy",
    }
    lines = [prefix] if prefix else []
    name = record.get("name") or f"PO #{record.get('id')}"
    st = state_map.get(record.get("state"), str(record.get("state") or ""))
    lines.append(f"Đơn mua {name} · {st}")
    partner = record.get("partner_id")
    if isinstance(partner, list | tuple) and len(partner) > 1:
        lines.append(f"Nhà cung cấp: {partner[1]}")
    if record.get("amount_total") is not None:
        cur = record.get("currency_id")
        cur_lbl = cur[1] if isinstance(cur, list | tuple) and len(cur) > 1 else ""
        lines.append(f"Tổng tiền: {record['amount_total']} {cur_lbl}".strip())
    if record.get("url"):
        lines.append(record["url"])
    return "\n".join(lines)


def send_requester_approval_prompt(
    request,
    ctx,
    *,
    user_id: int,
    scope: TelegramScope,
    record: dict[str, Any],
    company_id: int,
) -> str | None:
    """Issue a requester approval-submit token and send an inline-button prompt on Telegram."""
    settings = request.app.state.settings
    sf = request.app.state.session_factory
    if not record or not record.get("id") or record.get("state") not in ("draft", "sent"):
        return None
    if not settings.TELEGRAM_BOT_TOKEN or not scope.chat_id:
        return None
    _ensure_table(sf)
    token = secrets.token_hex(12)
    order_name = str(record.get("name") or record["id"])
    with sf() as db:
        db.query(PurchaseApprovalToken).filter_by(
            role="requester",
            user_id=user_id,
            tenant=ctx.user.tenant,
            database=ctx.user.database,
            order_id=record["id"],
            active=1,
        ).update({"active": 0})
        db.add(
            PurchaseApprovalToken(
                token=token,
                role="requester",
                user_id=user_id,
                tenant=ctx.user.tenant,
                database=ctx.user.database,
                chat_id=scope.chat_id,
                telegram_binding_id=scope.telegram_binding_id,
                order_id=record["id"],
                order_name=order_name,
                company_id=company_id,
                active=1,
                created_at=time.time(),
            )
        )
        _save_review(db, ctx, token=token, user_id=user_id, scope=scope,
                     order_id=record["id"], company_id=company_id)
        db.commit()

    if settings.TELEGRAM_BOT_TOKEN and scope.chat_id:
        try:
            client = TelegramClient(settings.TELEGRAM_BOT_TOKEN)
            caption = (
                f"📄 Bản xem trước PDF đơn mua {order_name}.\n"
                f"Vui lòng kiểm tra lại nội dung, sau đó bấm nút bên dưới để gửi yêu cầu phê duyệt lên cấp trên."
            )
            try:
                filename, pdf_bytes = render_purchase_pdf(ctx, record)
                sent = client.send_document(
                    scope.chat_id,
                    filename,
                    pdf_bytes,
                    caption=caption,
                    inline_keyboard=requester_po_keyboard(token),
                )
            except TelegramDeliveryUnknownError:
                raise
            except Exception as pdf_exc:
                logger.warning("Could not render/send PO PDF for %s (%s); falling back to text prompt", order_name, type(pdf_exc).__name__)
                msg = (
                    f"📋 Bạn có muốn xác nhận & gửi phê duyệt cho đơn mua {order_name} không?\n"
                    f"Bấm nút bên dưới để chuyển đơn mua lên bước phê duyệt trên Odoo."
                )
                sent = client.send_message(
                    scope.chat_id,
                    msg,
                    inline_keyboard=requester_po_keyboard(token),
                )
            from app.telegram.results import remember
            remember(sf, scope.chat_id, scope.telegram_binding_id, "po-" + token, sent,
                     {"inline_keyboard": requester_po_keyboard(token)})
            return token
        except Exception as exc:
            logger.warning("Could not send PO requester approval prompt: %s", type(exc).__name__)
    return None


def _notify_po_approvers(
    sf,
    ctx,
    *,
    settings,
    user_id: int,
    scope: TelegramScope,
    refreshed: dict[str, Any],
    company_id: int,
    target_uids: list[int],
    requester_user_id: int | None = None,
    requester_chat_id: int | None = None,
    requester_binding_id: str | None = None,
    prefix: str | None = None,
) -> int:
    """Issue approver tokens and deliver PDF + [Xác nhận duyệt]/[Từ chối] buttons via Telegram."""
    delivered_count = 0
    if not settings.TELEGRAM_BOT_TOKEN or not target_uids:
        return 0
    po_name = str(refreshed.get("name") or refreshed.get("id"))
    req_uid = user_id if requester_user_id is None else requester_user_id
    req_chat = scope.chat_id if requester_chat_id is None else requester_chat_id
    req_bind = scope.telegram_binding_id if requester_binding_id is None else requester_binding_id
    summary_prefix = prefix or f"📋 Yêu cầu phê duyệt đơn mua {po_name} từ {ctx.user.name}."
    client = TelegramClient(settings.TELEGRAM_BOT_TOKEN)
    pdf_pair: tuple[str, bytes] | None = None
    try:
        pdf_pair = render_purchase_pdf(ctx, refreshed)
    except Exception as exc:
        logger.warning("Could not render PO PDF for approvers (%s): %s", po_name, type(exc).__name__)

    with sf() as db:
        targets = (
            db.query(User, TelegramConnection)
            .join(TelegramConnection, TelegramConnection.user_id == User.id)
            .filter(
                User.active.is_(True),
                User.tenant == ctx.user.tenant,
                User.database == ctx.user.database,
                User.odoo_uid.in_(list(target_uids)),
                TelegramConnection.status == "connected",
            )
            .all()
        )
    for approver_user, tg_conn in targets:
        if not tg_conn.binding_id or not tg_conn.private_chat_id:
            continue
        appr_token = secrets.token_hex(12)
        with sf() as db:
            db.query(PurchaseApprovalToken).filter_by(
                role="approver",
                user_id=approver_user.id,
                tenant=ctx.user.tenant,
                database=ctx.user.database,
                order_id=refreshed["id"],
                active=1,
            ).update({"active": 0})
            db.add(
                PurchaseApprovalToken(
                    token=appr_token,
                    role="approver",
                    user_id=approver_user.id,
                    tenant=ctx.user.tenant,
                    database=ctx.user.database,
                    chat_id=tg_conn.private_chat_id,
                    telegram_binding_id=tg_conn.binding_id,
                    order_id=refreshed["id"],
                    order_name=po_name,
                    company_id=company_id,
                    requester_user_id=req_uid,
                    requester_chat_id=req_chat,
                    requester_binding_id=req_bind,
                    active=1,
                    created_at=time.time(),
                )
            )
            _save_review(
                db, ctx, token=appr_token, user_id=approver_user.id,
                scope=TelegramScope(
                    telegram_user_id=tg_conn.telegram_user_id,
                    chat_id=tg_conn.private_chat_id,
                    telegram_binding_id=tg_conn.binding_id,
                ),
                order_id=refreshed["id"], company_id=company_id,
            )
            db.commit()
        try:
            text = _format_po_summary(
                refreshed,
                prefix=summary_prefix,
            )
            if pdf_pair:
                sent = client.send_document(
                    tg_conn.private_chat_id,
                    pdf_pair[0],
                    pdf_pair[1],
                    caption=text[:1024],
                    inline_keyboard=approver_po_keyboard(appr_token),
                )
            else:
                sent = client.send_message(
                    tg_conn.private_chat_id,
                    text,
                    inline_keyboard=approver_po_keyboard(appr_token),
                )
            from app.telegram.results import remember
            remember(sf, tg_conn.private_chat_id, tg_conn.binding_id, "po-" + appr_token, sent,
                     {"inline_keyboard": approver_po_keyboard(appr_token)})
            delivered_count += 1
        except Exception as exc:
            logger.warning("Could not notify PO approver %s: %s", approver_user.id, type(exc).__name__)
    return delivered_count


def submit_purchase_approval(
    request,
    ctx,
    *,
    user_id: int,
    scope: TelegramScope,
    token: str,
) -> dict[str, Any]:
    """Requester clicks [Xác nhận gửi duyệt]: submits Studio approval (if configured) or runs button_confirm."""
    from app.business.routes import gate

    settings = request.app.state.settings
    sf = request.app.state.session_factory
    gate(settings, "business.purchases.confirm")

    if isinstance(token, str) and TOKEN_RE.fullmatch(token):
        existing = _check_existing_token_operation(sf, user_id, token, "business.purchases.submit")
        if existing is not None:
            return existing

    row = _load_valid_token(
        sf, token=token, role="requester", user_id=user_id,
        tenant=ctx.user.tenant, database=ctx.user.database, scope=scope,
    )
    if not row:
        return {"status": "stale", "message": "Nút gửi duyệt đơn mua này đã cũ hoặc đã được xử lý."}

    svc = BusinessService(ctx)
    svc.company_id = ctx.selected_companies([row.company_id])[0]
    stale, fp = _verify_commercial_snapshot(sf, ctx, row, scope)
    if stale:
        return stale
    try:
        po = svc.record("purchase.order", row.order_id, ["name", "state", "partner_id", "amount_total", "currency_id", "company_id"], track=False)
    except (BusinessError, OdooError) as exc:
        return {"status": "error", "message": str(exc)}

    if po.get("state") not in ("draft", "sent"):
        return {"status": "stale", "message": f"Đơn mua {po.get('name')} hiện ở trạng thái “{po.get('state')}”, không thể gửi duyệt lại."}

    # Check if Odoo Studio approval rules govern purchase.order.button_confirm
    studio_adapter = PurchaseStudioApproval(ctx, row.company_id)
    try:
        studio_state = studio_adapter.inspect(row.order_id)
    except (BusinessError, OdooError) as exc:
        return {"status": "error", "message": f"Không thể kiểm tra quy tắc duyệt đơn mua {po.get('name')}: {exc}"}

    if studio_state["rules"] and studio_state["status"] != "approved":
        op_id, prior = _claim_token_operation(
            sf, user_id, row.token, "business.purchases.submit", fp or "", scope.telegram_binding_id
        )
        if prior is not None:
            return prior
        try:
            requested_state = studio_adapter.request(row.order_id)
        except (OdooNetworkError, TimeoutError, ConnectionError):
            msg = f"Kết quả gửi duyệt đơn mua {po.get('name')} chưa xác định do lỗi mạng/timeout. Giữ mã thao tác {op_id} để đối soát, không tự gửi lại."
            _finish_token_operation(sf, user_id, op_id, status="unknown_result", error_message=msg)
            return {"status": "unknown_result", "operation_id": op_id, "message": msg}
        except (BusinessError, OdooError) as exc:
            _release_pre_dispatch_operation(sf, user_id, op_id)
            return {"status": "error", "message": f"Không thể gửi yêu cầu phê duyệt đơn mua {po.get('name')}: {exc}"}

        po_name = str(po.get("name") or row.order_name)
        po_with_url = {**po, "url": f"{ctx.user.tenant.rstrip('/')}/web#id={row.order_id}&model=purchase.order&view_type=form"}
        with sf() as db:
            db.query(PurchaseApprovalToken).filter_by(
                role="requester", tenant=ctx.user.tenant, database=ctx.user.database, order_id=row.order_id, active=1,
            ).update({"active": 0})
            db.commit()

        approver_uids = studio_adapter.active_approver_uids(requested_state)
        approver_names: list[str] = []
        if approver_uids:
            try:
                people = ctx.call("res.users", "search_read", [[("id", "in", approver_uids)]], {"fields": ["name"]})
                approver_names = [p["name"] for p in people if p.get("name")]
            except OdooError:
                pass
        delivered_count = _notify_po_approvers(
            sf, ctx, settings=settings, user_id=user_id, scope=scope,
            refreshed=po_with_url, company_id=row.company_id, target_uids=approver_uids,
        )
        names_str = f" ({', '.join(approver_names)})" if approver_names else ""
        suffix = (
            f" Đã gửi file PDF và nút duyệt tới {delivered_count} cấp trên qua Telegram."
            if delivered_count
            else " Đã tạo yêu cầu duyệt trên Odoo (cấp trên chưa liên kết Telegram sẽ duyệt trực tiếp trên Odoo)."
        )
        final_result = {
            "status": "awaiting_approval",
            "operation_id": op_id,
            "message": f"Đã gửi yêu cầu phê duyệt đơn mua {po_name}{names_str}.{suffix}",
            "record": po_with_url,
        }
        _finish_token_operation(sf, user_id, op_id, status="completed", result=final_result)
        return final_result

    try:
        result = _execute_review(request, ctx, row, scope, "business.purchases.confirm")
        if result.get("status") not in ("completed", "awaiting_approval"):
            return result
    except (BusinessError, OdooError) as exc:
        return {"status": "error", "message": f"Không thể xác nhận/gửi duyệt đơn mua {po.get('name')}: {exc}"}

    refreshed = result["record"]
    with sf() as db:
        db.query(PurchaseApprovalToken).filter_by(
            tenant=ctx.user.tenant, database=ctx.user.database, order_id=row.order_id, active=1,
        ).update({"active": 0})
        db.commit()

    new_state = refreshed.get("state")
    po_name = str(refreshed.get("name") or row.order_name)

    if new_state == "to approve":
        manager_uids = _find_purchase_manager_uids(ctx)
        other_managers = manager_uids - {ctx.user.odoo_uid}
        target_uids = sorted(other_managers or manager_uids)
        delivered_count = _notify_po_approvers(
            sf, ctx, settings=settings, user_id=user_id, scope=scope,
            refreshed=refreshed, company_id=row.company_id, target_uids=target_uids,
        )
        suffix = (
            f" Đã gửi yêu cầu duyệt tới {delivered_count} cấp trên qua Telegram."
            if delivered_count
            else " Đơn đã chuyển sang Chờ phê duyệt trên Odoo (cấp trên chưa liên kết Telegram sẽ duyệt trực tiếp trên Odoo)."
        )
        return {"status": "awaiting_approval", "operation_id": result.get("operation_id"), "message": f"Đã gửi yêu cầu phê duyệt đơn mua {po_name}.{suffix}", "record": refreshed}

    if new_state == "purchase":
        return {
            "status": "completed",
            "operation_id": result.get("operation_id"),
            "message": f"Đơn mua {po_name} đã được Odoo xác nhận trực tiếp thành Đơn mua.\n{refreshed.get('url', '')}".strip(),
            "record": refreshed,
        }

    return {
        "status": "completed",
        "operation_id": result.get("operation_id"),
        "message": f"Đơn mua {po_name} đã chuyển sang trạng thái “{new_state}”.",
        "record": refreshed,
    }


def decide_purchase_approval(
    request,
    ctx,
    *,
    user_id: int,
    scope: TelegramScope,
    token: str,
    decision: str,
) -> dict[str, Any]:
    """Approver clicks [Xác nhận duyệt] or [Từ chối]: runs Studio set_approval or native button_approve/button_cancel."""
    from app.business.routes import gate

    settings = request.app.state.settings
    sf = request.app.state.session_factory
    if decision not in ("approve", "reject"):
        return {"status": "error", "message": "Quyết định phê duyệt không hợp lệ."}
    action = "business.purchases.approve" if decision == "approve" else "business.purchases.reject"
    gate(settings, action)

    if isinstance(token, str) and TOKEN_RE.fullmatch(token):
        existing = _check_existing_token_operation(sf, user_id, token, action)
        if existing is not None:
            return existing

    row = _load_valid_token(
        sf, token=token, role="approver", user_id=user_id,
        tenant=ctx.user.tenant, database=ctx.user.database, scope=scope,
    )
    if not row:
        return {"status": "stale", "message": "Yêu cầu duyệt đơn mua này đã cũ hoặc đã được xử lý."}

    svc = BusinessService(ctx)
    svc.company_id = ctx.selected_companies([row.company_id])[0]
    stale, fp = _verify_commercial_snapshot(sf, ctx, row, scope)
    if stale:
        return stale
    studio_adapter = PurchaseStudioApproval(ctx, row.company_id)
    try:
        studio_state = studio_adapter.inspect(row.order_id)
    except (BusinessError, OdooError) as exc:
        return {"status": "error", "message": str(exc)}

    if studio_state["rules"]:
        op_id, prior = _claim_token_operation(
            sf, user_id, row.token, action, fp or "", scope.telegram_binding_id
        )
        if prior is not None:
            return prior
        try:
            updated_state = studio_adapter.decide(row.order_id, approved=(decision == "approve"))
        except (OdooNetworkError, TimeoutError, ConnectionError):
            msg = f"Kết quả phê duyệt đơn mua {row.order_name} chưa xác định do lỗi mạng/timeout. Giữ mã thao tác {op_id} để đối soát, không tự gửi lại."
            _finish_token_operation(sf, user_id, op_id, status="unknown_result", error_message=msg)
            return {"status": "unknown_result", "operation_id": op_id, "message": msg}
        except (BusinessError, OdooError) as exc:
            _release_pre_dispatch_operation(sf, user_id, op_id)
            return {"status": "error", "message": str(exc)}

        po_name = str(updated_state["record"].get("name") or row.order_name)
        po_url = f"{ctx.user.tenant.rstrip('/')}/web#id={row.order_id}&model=purchase.order&view_type=form"
        refreshed = {**updated_state["record"], "url": po_url}
        with sf() as db:
            db.query(PurchaseApprovalToken).filter_by(token=row.token).update({"active": 0})
            if updated_state["status"] in ("approved", "rejected"):
                db.query(PurchaseApprovalToken).filter_by(
                    tenant=ctx.user.tenant, database=ctx.user.database, order_id=row.order_id, active=1,
                ).update({"active": 0})
            else:
                db.query(PurchaseApprovalToken).filter_by(
                    role="approver", tenant=ctx.user.tenant, database=ctx.user.database, order_id=row.order_id, active=1,
                ).update({"active": 0})
            db.commit()

        next_delivered = 0
        if decision == "approve" and updated_state["status"] == "pending":
            next_uids = studio_adapter.active_approver_uids(updated_state)
            if next_uids:
                next_delivered = _notify_po_approvers(
                    sf, ctx, settings=settings, user_id=user_id, scope=scope,
                    refreshed=refreshed, company_id=row.company_id, target_uids=next_uids,
                    requester_user_id=row.requester_user_id,
                    requester_chat_id=row.requester_chat_id,
                    requester_binding_id=row.requester_binding_id,
                    prefix=f"📋 Yêu cầu phê duyệt cấp tiếp theo cho đơn mua {po_name} (cấp trước {ctx.user.name} đã phê duyệt).",
                )

        if settings.TELEGRAM_BOT_TOKEN and row.requester_chat_id and row.requester_chat_id != scope.chat_id:
            try:
                with sf() as db:
                    connection = db.query(TelegramConnection).filter_by(
                        user_id=row.requester_user_id, status="connected",
                        private_chat_id=row.requester_chat_id, binding_id=row.requester_binding_id,
                    ).first()
                if connection:
                    client = TelegramClient(settings.TELEGRAM_BOT_TOKEN)
                    verb = "✅ đã phê duyệt" if decision == "approve" else "❌ đã từ chối"
                    if decision == "approve" and updated_state["status"] == "approved":
                        extra = " (Đã phê duyệt đủ các cấp — đủ điều kiện xác nhận đơn mua trên Odoo)"
                    elif decision == "approve" and updated_state["status"] == "pending":
                        extra = " (Đã ghi nhận bước hiện tại; đang chờ cấp duyệt tiếp theo)"
                    else:
                        extra = ""
                    client.send_message(
                        row.requester_chat_id,
                        f"Cấp trên {ctx.user.name} {verb} đơn mua {po_name}{extra}.\n{po_url}",
                    )
            except Exception as exc:
                logger.warning("Could not notify PO requester: %s", type(exc).__name__)

        if decision == "reject":
            final_result = {"status": "completed", "operation_id": op_id, "message": f"Đã từ chối phê duyệt đơn mua {po_name}.", "record": refreshed}
        elif updated_state["status"] == "approved":
            final_result = {"status": "completed", "operation_id": op_id, "message": f"Đã phê duyệt đơn mua {po_name} (đủ các bước duyệt).", "record": refreshed}
        else:
            next_note = (
                f" Đã gửi yêu cầu duyệt tới {next_delivered} người duyệt cấp tiếp theo qua Telegram."
                if next_delivered
                else " Đang chờ cấp duyệt tiếp theo trên Odoo."
            )
            final_result = {"status": "completed", "operation_id": op_id, "message": f"Đã ghi nhận phê duyệt của bạn cho đơn mua {po_name}.{next_note}", "record": refreshed}
        _finish_token_operation(sf, user_id, op_id, status="completed", result=final_result)
        return final_result

    try:
        if not svc.group("purchase.group_purchase_manager"):
            raise OdooAccessError("Tài khoản của bạn không có quyền Quản lý mua hàng để duyệt đơn này.")
        po = svc.record("purchase.order", row.order_id, ["name", "state"], track=False)
        if po.get("state") != "to approve":
            return {"status": "stale", "message": f"Đơn mua {po.get('name')} không còn ở trạng thái Chờ phê duyệt."}
        result = _execute_review(request, ctx, row, scope, action)
        if result.get("status") != "completed":
            return result
    except (BusinessError, OdooError) as exc:
        return {"status": "error", "message": str(exc)}

    refreshed = result["record"]
    po_name = str(refreshed.get("name") or row.order_name)
    with sf() as db:
        db.query(PurchaseApprovalToken).filter_by(
            tenant=ctx.user.tenant, database=ctx.user.database, order_id=row.order_id, active=1,
        ).update({"active": 0})
        db.commit()

    if settings.TELEGRAM_BOT_TOKEN and row.requester_chat_id and row.requester_chat_id != scope.chat_id:
        try:
            with sf() as db:
                connection = db.query(TelegramConnection).filter_by(
                    user_id=row.requester_user_id, status="connected",
                    private_chat_id=row.requester_chat_id, binding_id=row.requester_binding_id,
                ).first()
            if not connection:
                return {"status": "completed", "operation_id": result.get("operation_id"), "message": "Odoo đã xử lý quyết định duyệt; liên kết người tạo đã thay đổi.", "record": refreshed}
            client = TelegramClient(settings.TELEGRAM_BOT_TOKEN)
            verb = "✅ đã phê duyệt" if decision == "approve" else "❌ đã từ chối"
            client.send_message(
                row.requester_chat_id,
                f"Cấp trên {ctx.user.name} {verb} đơn mua {po_name}.\n{refreshed.get('url', '')}".strip(),
            )
        except Exception as exc:
            logger.warning("Could not notify PO requester: %s", type(exc).__name__)

    if decision == "approve":
        return {"status": "completed", "operation_id": result.get("operation_id"), "message": f"Đã phê duyệt đơn mua {po_name}.", "record": refreshed}
    return {"status": "completed", "operation_id": result.get("operation_id"), "message": f"Đã từ chối đơn mua {po_name}.", "record": refreshed}


def start_purchase_edit(
    request,
    ctx,
    *,
    user_id: int,
    scope: TelegramScope,
    token: str,
) -> dict[str, Any]:
    """Requester clicks [Chỉnh sửa]: validate token and return PO context so Agent opens edit menu."""
    sf = request.app.state.session_factory
    row = _load_valid_token(
        sf, token=token, role="requester", user_id=user_id,
        tenant=ctx.user.tenant, database=ctx.user.database, scope=scope,
    )
    if not row:
        return {"status": "stale", "message": "Nút chỉnh sửa đơn mua này đã cũ hoặc đã hết hiệu lực."}

    svc = BusinessService(ctx)
    svc.company_id = ctx.selected_companies([row.company_id])[0]
    try:
        po = svc.record(
            "purchase.order",
            row.order_id,
            ["name", "state", "partner_id", "currency_id", "date_order", "date_planned", "picking_type_id", "payment_term_id", "partner_ref", "notes"],
            track=False,
        )
    except (BusinessError, OdooError) as exc:
        return {"status": "error", "message": str(exc)}

    if po.get("state") not in ("draft", "sent"):
        return {"status": "stale", "message": f"Đơn mua {po.get('name')} hiện ở trạng thái “{po.get('state')}”, không thể chỉnh sửa qua nút này."}

    return {
        "status": "ok",
        "order_id": row.order_id,
        "order_name": str(po.get("name") or row.order_name),
        "company_id": row.company_id,
        "record": po,
    }


def request_purchase_feedback_context(
    request,
    ctx,
    *,
    user_id: int,
    scope: TelegramScope,
    token: str,
) -> dict[str, Any]:
    """Approver clicks [Yêu cầu chỉnh sửa]: validate token and return PO context so Agent asks for feedback."""
    sf = request.app.state.session_factory
    row = _load_valid_token(
        sf, token=token, role="approver", user_id=user_id,
        tenant=ctx.user.tenant, database=ctx.user.database, scope=scope,
    )
    if not row:
        return {"status": "stale", "message": "Yêu cầu duyệt đơn mua này đã cũ hoặc đã được xử lý."}
    return {
        "status": "ok",
        "order_id": row.order_id,
        "order_name": row.order_name,
        "company_id": row.company_id,
        "token": row.token,
    }


def submit_purchase_feedback(
    request,
    ctx,
    *,
    user_id: int,
    scope: TelegramScope,
    token: str,
    feedback_text: str,
) -> dict[str, Any]:
    """Approver submits revision feedback: post note on Odoo (best-effort) and notify requester with [Chỉnh sửa]."""
    settings = request.app.state.settings
    sf = request.app.state.session_factory
    clean_feedback = (feedback_text or "").strip()
    if not clean_feedback:
        return {"status": "error", "message": "Vui lòng nhập nội dung góp ý chỉnh sửa."}

    row = _load_valid_token(
        sf, token=token, role="approver", user_id=user_id,
        tenant=ctx.user.tenant, database=ctx.user.database, scope=scope,
    )
    if not row:
        return {"status": "stale", "message": "Yêu cầu duyệt đơn mua này đã cũ hoặc đã được xử lý."}

    po_name = row.order_name
    po_url = f"{ctx.user.tenant.rstrip('/')}/web#id={row.order_id}&model=purchase.order&view_type=form"
    try:
        ctx.selected_companies([row.company_id])
        current_rows = ctx.call("purchase.order", "read", [[row.order_id]], {"fields": ["state"]}) or []
        if current_rows and current_rows[0].get("state") == "to approve":
            ctx.call("purchase.order", "button_cancel", [[row.order_id]])
            ctx.call("purchase.order", "button_draft", [[row.order_id]])
        ctx.call(
            "purchase.order",
            "message_post",
            [[row.order_id]],
            {"body": f"Yêu cầu chỉnh sửa từ {ctx.user.name}: {clean_feedback}"},
        )
    except OdooError as exc:
        logger.warning("Could not reset/post PO feedback chatter note: %s", type(exc).__name__)

    with sf() as db:
        db.query(PurchaseApprovalToken).filter_by(token=row.token).update({"active": 0})
        db.commit()

    delivered = False
    if settings.TELEGRAM_BOT_TOKEN and row.requester_user_id and row.requester_chat_id and row.requester_binding_id:
        try:
            with sf() as db:
                conn = db.query(TelegramConnection).filter_by(
                    user_id=row.requester_user_id,
                    status="connected",
                    private_chat_id=row.requester_chat_id,
                    binding_id=row.requester_binding_id,
                ).first()
            if conn:
                new_req_token = secrets.token_hex(12)
                with sf() as db:
                    db.query(PurchaseApprovalToken).filter_by(
                        role="requester",
                        user_id=row.requester_user_id,
                        tenant=row.tenant,
                        database=row.database,
                        order_id=row.order_id,
                        active=1,
                    ).update({"active": 0})
                    db.add(
                        PurchaseApprovalToken(
                            token=new_req_token,
                            role="requester",
                            user_id=row.requester_user_id,
                            tenant=row.tenant,
                            database=row.database,
                            chat_id=row.requester_chat_id,
                            telegram_binding_id=row.requester_binding_id,
                            order_id=row.order_id,
                            order_name=po_name,
                            company_id=row.company_id,
                            active=1,
                            created_at=time.time(),
                        )
                    )
                    _save_review(
                        db, ctx, token=new_req_token, user_id=row.requester_user_id,
                        scope=TelegramScope(
                            telegram_user_id=conn.telegram_user_id,
                            chat_id=row.requester_chat_id,
                            telegram_binding_id=row.requester_binding_id,
                        ),
                        order_id=row.order_id, company_id=row.company_id,
                    )
                    db.commit()
                client = TelegramClient(settings.TELEGRAM_BOT_TOKEN)
                sent = client.send_message(
                    row.requester_chat_id,
                    f"📝 Cấp trên {ctx.user.name} yêu cầu chỉnh sửa đơn mua {po_name}:\n"
                    f"“{clean_feedback}”\n\n"
                    f"Bấm Chỉnh sửa bên dưới để cập nhật đơn mua và gửi duyệt lại.\n{po_url}",
                    inline_keyboard=requester_po_keyboard(new_req_token),
                )
                from app.telegram.results import remember
                remember(sf, row.requester_chat_id, row.requester_binding_id, "po-" + new_req_token, sent,
                         {"inline_keyboard": requester_po_keyboard(new_req_token)})
                delivered = True
        except Exception as exc:
            logger.warning("Could not deliver PO feedback to requester: %s", type(exc).__name__)

    if delivered:
        return {"status": "completed", "message": f"Đã gửi yêu cầu chỉnh sửa đơn mua {po_name} tới người tạo qua Telegram."}
    return {"status": "completed", "message": f"Đã ghi nhận yêu cầu chỉnh sửa đơn mua {po_name} trên Odoo."}


def _po_sync_token(row: PurchaseApprovalToken, event_key: str) -> str:
    return hashlib.sha256(
        json.dumps([
            "po-approval-notice-v1", row.tenant, row.database,
            row.order_id, event_key, row.user_id,
        ]).encode()
    ).hexdigest()[:24]


def _reserve_po_sync_notice(sf, row: PurchaseApprovalToken, sync_token: str) -> bool:
    with sf() as db:
        if db.get(PurchaseApprovalToken, sync_token):
            return False
        db.add(
            PurchaseApprovalToken(
                token=sync_token,
                role="sync",
                user_id=row.user_id,
                tenant=row.tenant,
                database=row.database,
                chat_id=row.chat_id,
                telegram_binding_id=row.telegram_binding_id,
                order_id=row.order_id,
                order_name=row.order_name,
                company_id=row.company_id,
                active=1,
                created_at=time.time(),
            )
        )
        try:
            db.commit()
            return True
        except IntegrityError:
            db.rollback()
            return False


def reconcile_purchase_approvals(settings, sf, *, telegram_client=None, context_factory=None) -> None:
    """Poll Odoo Studio decisions made outside Telegram for submitted POs and notify requester."""
    from datetime import UTC, datetime
    from types import SimpleNamespace

    from app.calendar.reminders import ReminderService, enqueue_approval_notice
    from app.reporting.context import authenticated_context

    if not settings.TELEGRAM_BOT_TOKEN:
        return
    client = telegram_client or TelegramClient(settings.TELEGRAM_BOT_TOKEN)
    request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(settings=settings, session_factory=sf)))
    context_factory = context_factory or authenticated_context
    cutoff = time.time() - TOKEN_TTL_SECONDS
    enqueued_any = False

    with sf() as db:
        _ensure_table(sf)
        rows = (
            db.query(PurchaseApprovalToken)
            .filter(
                PurchaseApprovalToken.role == "requester",
                PurchaseApprovalToken.active == 0,
                PurchaseApprovalToken.created_at >= cutoff,
            )
            .order_by(PurchaseApprovalToken.created_at.desc())
            .all()
        )
        candidates: list[PurchaseApprovalToken] = []
        seen: set[tuple] = set()
        for row in rows:
            key = (row.tenant, row.database, row.order_id, row.company_id, row.user_id)
            if key in seen:
                continue
            seen.add(key)
            candidates.append(row)

    for row in candidates:
        with sf() as db:
            conn = db.query(TelegramConnection).filter_by(
                user_id=row.user_id,
                private_chat_id=row.chat_id,
                binding_id=row.telegram_binding_id,
                status="connected",
            ).first()
            user = db.get(User, row.user_id)
        if not conn or not user or not user.active:
            continue
        scope = TelegramScope(
            telegram_user_id=conn.telegram_user_id,
            chat_id=row.chat_id,
            telegram_binding_id=row.telegram_binding_id,
        )
        try:
            with context_factory(request, row.user_id, scope) as ctx:
                adapter = PurchaseStudioApproval(ctx, row.company_id)
                state = adapter.inspect(row.order_id)
                po = state["record"]
                po_name = str(po.get("name") or row.order_name)
                po_url = f"{row.tenant.rstrip('/')}/web#id={row.order_id}&model=purchase.order&view_type=form"
                for entry in state.get("entries") or []:
                    if entry.get("approved") not in (True, False):
                        continue
                    event_key = _po_sync_token(row, f"entry:{entry['id']}")
                    who = entry.get("user_id")
                    approver_name = who[1] if isinstance(who, (list, tuple)) and len(who) > 1 else "Cấp trên"
                    if entry["approved"]:
                        tail = " (Đã đủ tất cả các bước duyệt)" if state["status"] == "approved" else " (Đang chờ cấp duyệt còn lại)"
                        msg = f"✅ {approver_name} đã phê duyệt đơn mua {po_name} trên Odoo{tail}.\n{po_url}"
                    else:
                        msg = f"❌ {approver_name} đã từ chối phê duyệt đơn mua {po_name} trên Odoo.\n{po_url}"
                    if enqueue_approval_notice(
                        sf, user_id=row.user_id, event_key=event_key,
                        payload=msg, binding_id=row.telegram_binding_id,
                    ):
                        enqueued_any = True
                if po.get("state") == "purchase":
                    event_key = _po_sync_token(row, "state:purchase")
                    if enqueue_approval_notice(
                        sf, user_id=row.user_id, event_key=event_key,
                        payload=f"✅ Đơn mua {po_name} đã được xác nhận thành Đơn mua hàng trên Odoo.\n{po_url}",
                        binding_id=row.telegram_binding_id,
                    ):
                        enqueued_any = True
        except Exception as exc:
            logger.warning("PO approval sync failed for order %s: %s", row.order_id, type(exc).__name__)

    if enqueued_any:
        ReminderService(sf, client, encryption_key="").deliver_due(datetime.now(UTC))

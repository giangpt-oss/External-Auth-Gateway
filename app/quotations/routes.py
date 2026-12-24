"""Authenticated read/prepare APIs. Creation uses the existing action ledger."""
import json
import secrets
import time
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import Field

from app.internal.security import verify_agent_secret
from app.odoo.client import OdooAccessError, OdooError, OdooNetworkError, OdooRateLimitError
from app.internal.dependencies import rate_limit_response
from app.quotations.approval import read_approval_status
from app.quotations.service import QuotationService, QuotationValidationError
from app.reporting.context import authenticated_context
from app.reporting.schemas import TelegramScope

router = APIRouter(prefix="/internal/v1/users/{user_id}/quotations",
                   dependencies=[Depends(verify_agent_secret)])


class PrepareRequest(TelegramScope):
    payload: dict[str, Any] = Field(default_factory=dict)


class PdfTokenRequest(TelegramScope):
    token: str = Field(..., min_length=24, max_length=24)


class PdfRetryRequest(TelegramScope):
    order_id: int | None = None
    name: str | None = None
    company_id: int | None = None


class PdfEditRequest(TelegramScope):
    token: str = Field(..., min_length=24, max_length=24)
    line_id: int | None = None
    quantity: float | None = None
    price_unit: float | None = None
    payment_term_id: int | None = None
    pricelist_id: int | None = None
    validity_date: str | None = None
    optional_fields: dict[str, Any] | None = None


class ApprovalDecisionRequest(TelegramScope):
    token: str = Field(..., min_length=24, max_length=24)
    feedback: str | None = None
    feedback_id: str | None = Field(default=None, min_length=3, max_length=128)
    reject: bool = False


def enabled(request):
    if not request.app.state.settings.ENABLE_QUOTATIONS:
        raise HTTPException(409, "Chức năng báo giá chưa được bật trên Gateway.")


def query_scope(telegram_user_id: int = Query(...), chat_id: int = Query(...),
                telegram_binding_id: str = Query(...)) -> TelegramScope:
    return TelegramScope(telegram_user_id=telegram_user_id, chat_id=chat_id,
                         telegram_binding_id=telegram_binding_id)


@router.get("/metadata")
def metadata(user_id: int, request: Request, company_id: int | None = None,
             binding: TelegramScope = Depends(query_scope)):
    enabled(request)
    with authenticated_context(request, user_id, binding) as ctx:
        try:
            return QuotationService(ctx.service.client, ctx.user.odoo_uid, ctx.secret).metadata(company_id)
        except OdooAccessError as exc:
            raise HTTPException(403, str(exc)) from exc
        except OdooNetworkError as exc:
            raise HTTPException(503, "Không thể kết nối Odoo.") from exc
        except QuotationValidationError as exc:
            raise HTTPException(400, str(exc)) from exc


@router.get('/status')
def quotation_status(user_id: int, request: Request, name: str = Query(..., min_length=1, max_length=100),
                     company_id: int | None = None, binding: TelegramScope = Depends(query_scope)):
    enabled(request)
    with authenticated_context(request, user_id, binding) as ctx:
        try:
            response = QuotationService(ctx.service.client, ctx.user.odoo_uid, ctx.secret).status_by_name(name, company_id)
            result = response.get('result')
            if result and getattr(request.app.state.settings, 'ENABLE_QUOTATION_APPROVAL_FLOW', False):
                result['approval'] = read_approval_status(ctx, result)
            return response
        except OdooAccessError as exc:
            raise HTTPException(403, 'Tài khoản không có quyền xem báo giá này.') from exc
        except OdooNetworkError as exc:
            raise HTTPException(503, 'Chưa đọc được trạng thái hiện tại từ Odoo.') from exc
        except QuotationValidationError as exc:
            raise HTTPException(400, str(exc)) from exc


@router.get("/lookup")
def lookup(user_id: int, request: Request, kind: str, query: str = "", company_id: int | None = None,
           limit: int = Query(10, ge=1, le=50), offset: int = Query(0, ge=0),
           binding: TelegramScope = Depends(query_scope)):
    enabled(request)
    with authenticated_context(request, user_id, binding) as ctx:
        try:
            return QuotationService(ctx.service.client, ctx.user.odoo_uid, ctx.secret).lookup(
                kind, query, company_id, limit=limit, offset=offset)
        except OdooAccessError as exc:
            raise HTTPException(403, str(exc)) from exc
        except OdooRateLimitError as exc:
            raise rate_limit_response(exc) from exc
        except OdooNetworkError as exc:
            raise HTTPException(503, "Không thể kết nối Odoo.") from exc
        except QuotationValidationError as exc:
            raise HTTPException(400, str(exc)) from exc


@router.get("/approval-feedback-context")
def approval_feedback_context(user_id: int, request: Request,
                              binding: TelegramScope = Depends(query_scope)):
    """Only indicate whether this bound chat has a current approver PDF button."""
    from app.quotations.pdf_review import QuotationPdfToken, TOKEN_TTL_SECONDS
    from app.reporting.context import bound_telegram_user
    import time

    enabled(request)
    with request.app.state.session_factory() as db:
        user = bound_telegram_user(db, user_id, binding)
        count = db.query(QuotationPdfToken).filter_by(
            role="approver", user_id=user_id, tenant=user.tenant,
            database=user.database, chat_id=binding.chat_id,
            telegram_binding_id=binding.telegram_binding_id, active=1,
        ).filter(QuotationPdfToken.message_id.is_not(None),
                 QuotationPdfToken.created_at >= time.time() - TOKEN_TTL_SECONDS).count()
    return {"has_approver_pdf": count > 0}


@router.get('/approval-context')
def approval_context(user_id: int, request: Request, name: str | None = None,
                     reply_to_message_id: int | None = None,
                     binding: TelegramScope = Depends(query_scope)):
    from app.quotations.pdf_review import resolve_approver_pdf_context

    enabled(request)
    with authenticated_context(request, user_id, binding) as ctx:
        try:
            return resolve_approver_pdf_context(request, ctx, user_id, binding,
                name=name, reply_to_message_id=reply_to_message_id)
        except OdooAccessError as exc:
            raise HTTPException(403, str(exc)) from exc
        except OdooNetworkError as exc:
            raise HTTPException(503, "Không thể kết nối Odoo.") from exc
        except QuotationValidationError as exc:
            raise HTTPException(400, str(exc)) from exc
        except OdooError as exc:
            raise HTTPException(502, str(exc)) from exc


@router.post("/preview")
def preview_form(user_id: int, body: PrepareRequest, request: Request):
    enabled(request)
    with authenticated_context(request, user_id, body) as ctx:
        try:
            return QuotationService(ctx.service.client, ctx.user.odoo_uid, ctx.secret).preview_form(body.payload)
        except OdooAccessError as exc:
            raise HTTPException(403, str(exc)) from exc
        except OdooRateLimitError as exc:
            raise rate_limit_response(exc) from exc
        except OdooNetworkError as exc:
            raise HTTPException(503, "Không thể kết nối Odoo.") from exc
        except QuotationValidationError as exc:
            raise HTTPException(400, str(exc)) from exc
        except OdooError as exc:
            raise HTTPException(502, "Odoo trả lỗi khi tính toán báo giá xem trước.") from exc


@router.post("/prepare")
def prepare(user_id: int, body: PrepareRequest, request: Request):
    enabled(request)
    with authenticated_context(request, user_id, body) as ctx:
        try:
            result = QuotationService(ctx.service.client, ctx.user.odoo_uid, ctx.secret).prepare(body.payload)
            result.pop("values", None)
            return result
        except OdooAccessError as exc:
            raise HTTPException(403, str(exc)) from exc
        except OdooNetworkError as exc:
            raise HTTPException(503, "Không thể kết nối Odoo.") from exc
        except QuotationValidationError as exc:
            raise HTTPException(400, str(exc)) from exc


@router.post('/prepare-jobs')
def start_prepare_job(user_id: int, body: PrepareRequest, request: Request):
    from app.quotations.jobs import QuotePreparationJob
    enabled(request)
    if len(json.dumps(body.payload)) > 150000:
        raise HTTPException(413, 'Nháp quá lớn.')
    with authenticated_context(request, user_id, body) as ctx:
        job_id = 'qprep_' + secrets.token_hex(16)
        scope = TelegramScope(telegram_user_id=body.telegram_user_id, chat_id=body.chat_id, telegram_binding_id=body.telegram_binding_id)
        with request.app.state.session_factory() as db:
            db.add(QuotePreparationJob(id=job_id, user_id=user_id, tenant=ctx.user.tenant, database=ctx.user.database,
                scope_json=scope.model_dump_json(), payload_json=json.dumps(body.payload, ensure_ascii=False), created_at=time.time()))
            db.commit()
        return {'status': 'queued', 'job_id': job_id}


@router.get('/prepare-jobs/{job_id}')
def get_prepare_job(user_id: int, job_id: str, request: Request, binding: TelegramScope = Depends(query_scope)):
    from app.quotations.jobs import load_result
    enabled(request)
    with authenticated_context(request, user_id, binding) as ctx:
        return load_result(request, ctx, user_id, binding, job_id)


@router.get("/optional-metadata")
def optional_metadata(
    user_id: int,
    request: Request,
    field: str = Query(..., min_length=1, max_length=100),
    company_id: int | None = None,
    binding: TelegramScope = Depends(query_scope),
):
    enabled(request)
    with authenticated_context(request, user_id, binding) as ctx:
        try:
            return QuotationService(ctx.service.client, ctx.user.odoo_uid, ctx.secret).optional_metadata(field, company_id)
        except OdooAccessError as exc:
            raise HTTPException(403, str(exc)) from exc
        except OdooNetworkError as exc:
            raise HTTPException(503, "Không thể kết nối Odoo.") from exc
        except QuotationValidationError as exc:
            raise HTTPException(400, str(exc)) from exc


@router.get("/optional-candidates")
def optional_candidates(
    user_id: int,
    request: Request,
    field: str = Query(..., min_length=1, max_length=100),
    query: str = "",
    company_id: int | None = None,
    binding: TelegramScope = Depends(query_scope),
):
    enabled(request)
    with authenticated_context(request, user_id, binding) as ctx:
        try:
            return QuotationService(ctx.service.client, ctx.user.odoo_uid, ctx.secret).optional_candidates(
                field, query, company_id
            )
        except OdooAccessError as exc:
            raise HTTPException(403, str(exc)) from exc
        except OdooNetworkError as exc:
            raise HTTPException(503, "Không thể kết nối Odoo.") from exc
        except QuotationValidationError as exc:
            raise HTTPException(400, str(exc)) from exc


@router.get('/salesperson')
def salesperson(user_id: int, request: Request, selected_user_id: int | None = None,
                company_id: int | None = None, binding: TelegramScope = Depends(query_scope)):
    enabled(request)
    with authenticated_context(request, user_id, binding) as ctx:
        try:
            return QuotationService(ctx.service.client, ctx.user.odoo_uid, ctx.secret).salesperson(
                selected_user_id, company_id)
        except OdooAccessError as exc:
            raise HTTPException(403, str(exc)) from exc
        except OdooNetworkError as exc:
            raise HTTPException(503, 'Không thể kết nối Odoo.') from exc
        except QuotationValidationError as exc:
            raise HTTPException(400, str(exc)) from exc


@router.get('/optional-defaults')
def optional_defaults(user_id: int, request: Request, company_id: int | None = None,
                      selected_user_id: int | None = None,
                      partner_id: int | None = None, pricelist_id: int | None = None,
                      payment_term_id: int | None = None, fiscal_position_id: int | None = None,
                      binding: TelegramScope = Depends(query_scope)):
    enabled(request)
    with authenticated_context(request, user_id, binding) as ctx:
        try:
            return QuotationService(ctx.service.client, ctx.user.odoo_uid, ctx.secret).optional_defaults(
                company_id, selected_user_id, partner_id, pricelist_id, payment_term_id,
                fiscal_position_id)
        except OdooAccessError as exc:
            raise HTTPException(403, str(exc)) from exc
        except OdooNetworkError as exc:
            raise HTTPException(503, 'Không thể kết nối Odoo.') from exc
        except QuotationValidationError as exc:
            raise HTTPException(400, str(exc)) from exc


@router.post("/pdf-retry")
def pdf_retry(user_id: int, body: PdfRetryRequest, request: Request):
    from app.quotations.pdf_review import retry_sale_pdf

    enabled(request)
    with authenticated_context(request, user_id, body) as ctx:
        try:
            return retry_sale_pdf(
                request, ctx, user_id, body,
                order_id=body.order_id, name=body.name, company_id=body.company_id,
            )
        except OdooAccessError as exc:
            raise HTTPException(403, str(exc)) from exc
        except OdooNetworkError as exc:
            raise HTTPException(503, "Không thể kết nối Odoo.") from exc
        except QuotationValidationError as exc:
            raise HTTPException(400, str(exc)) from exc
        except OdooError as exc:
            raise HTTPException(502, str(exc)) from exc


@router.get('/pdf-context')
def pdf_context(user_id: int, request: Request, name: str | None = None,
                reply_to_message_id: int | None = None,
                binding: TelegramScope = Depends(query_scope)):
    from app.quotations.pdf_review import resolve_sale_pdf_context

    enabled(request)
    with authenticated_context(request, user_id, binding) as ctx:
        try:
            return resolve_sale_pdf_context(request, ctx, user_id, binding,
                name=name, reply_to_message_id=reply_to_message_id)
        except OdooAccessError as exc:
            raise HTTPException(403, str(exc)) from exc
        except OdooNetworkError as exc:
            raise HTTPException(503, "Không thể kết nối Odoo.") from exc
        except QuotationValidationError as exc:
            raise HTTPException(400, str(exc)) from exc
        except OdooError as exc:
            raise HTTPException(502, str(exc)) from exc


@router.post("/pdf-open")
def pdf_open(user_id: int, body: PdfTokenRequest, request: Request):
    from app.quotations.pdf_review import open_sale_pdf

    enabled(request)
    with authenticated_context(request, user_id, body) as ctx:
        try:
            return open_sale_pdf(request, ctx, user_id, body, body.token)
        except OdooAccessError as exc:
            raise HTTPException(403, str(exc)) from exc
        except OdooNetworkError as exc:
            raise HTTPException(503, "Không thể kết nối Odoo.") from exc
        except QuotationValidationError as exc:
            raise HTTPException(400, str(exc)) from exc
        except OdooError as exc:
            raise HTTPException(502, str(exc)) from exc


@router.post("/pdf-edit")
def pdf_edit(user_id: int, body: PdfEditRequest, request: Request):
    from app.quotations.pdf_review import edit_sale_pdf

    enabled(request)
    with authenticated_context(request, user_id, body) as ctx:
        try:
            return edit_sale_pdf(
                request,
                ctx,
                user_id,
                body,
                token=body.token,
                line_id=body.line_id,
                quantity=body.quantity,
                price_unit=body.price_unit,
                payment_term_id=body.payment_term_id,
                pricelist_id=body.pricelist_id,
                validity_date=body.validity_date,
                optional_fields=body.optional_fields,
            )
        except OdooAccessError as exc:
            raise HTTPException(403, str(exc)) from exc
        except OdooNetworkError as exc:
            raise HTTPException(503, "Không thể kết nối Odoo.") from exc
        except QuotationValidationError as exc:
            raise HTTPException(400, str(exc)) from exc
        except OdooError as exc:
            raise HTTPException(502, str(exc)) from exc


@router.post("/reconciliation-accept")
def reconciliation_accept(user_id: int, body: PdfTokenRequest, request: Request):
    from app.quotations.pdf_review import accept_reconciliation_pdf

    enabled(request)
    with authenticated_context(request, user_id, body) as ctx:
        try:
            return accept_reconciliation_pdf(request, ctx, user_id, body, body.token)
        except OdooAccessError as exc:
            raise HTTPException(403, str(exc)) from exc
        except OdooNetworkError as exc:
            raise HTTPException(503, "Không thể kết nối Odoo.") from exc
        except QuotationValidationError as exc:
            raise HTTPException(400, str(exc)) from exc
        except OdooError as exc:
            raise HTTPException(502, str(exc)) from exc


@router.post("/reconciliation-recheck")
def reconciliation_recheck(user_id: int, body: PdfTokenRequest, request: Request):
    from app.quotations.pdf_review import recheck_reconciliation_pdf

    enabled(request)
    with authenticated_context(request, user_id, body) as ctx:
        try:
            return recheck_reconciliation_pdf(request, ctx, user_id, body, body.token)
        except OdooAccessError as exc:
            raise HTTPException(403, str(exc)) from exc
        except OdooNetworkError as exc:
            raise HTTPException(503, "Không thể kết nối Odoo.") from exc
        except QuotationValidationError as exc:
            raise HTTPException(400, str(exc)) from exc
        except OdooError as exc:
            raise HTTPException(502, str(exc)) from exc


@router.post("/approval-submit")
def approval_submit(user_id: int, body: PdfTokenRequest, request: Request):
    from app.quotations.pdf_review import submit_pdf_approval

    enabled(request)
    with authenticated_context(request, user_id, body) as ctx:
        try:
            return submit_pdf_approval(request, ctx, user_id, body, body.token)
        except OdooAccessError as exc:
            raise HTTPException(403, str(exc)) from exc
        except OdooNetworkError as exc:
            raise HTTPException(503, "Không thể kết nối Odoo.") from exc
        except QuotationValidationError as exc:
            raise HTTPException(400, str(exc)) from exc
        except OdooError as exc:
            raise HTTPException(502, str(exc)) from exc


@router.post("/approval-open")
def approval_open(user_id: int, body: PdfTokenRequest, request: Request):
    from app.quotations.pdf_review import open_approval_pdf

    enabled(request)
    with authenticated_context(request, user_id, body) as ctx:
        try:
            return open_approval_pdf(request, ctx, user_id, body, body.token)
        except OdooAccessError as exc:
            raise HTTPException(403, str(exc)) from exc
        except OdooNetworkError as exc:
            raise HTTPException(503, "Không thể kết nối Odoo.") from exc
        except QuotationValidationError as exc:
            raise HTTPException(400, str(exc)) from exc
        except OdooError as exc:
            raise HTTPException(502, str(exc)) from exc


@router.post("/approval-decision")
def approval_decision(user_id: int, body: ApprovalDecisionRequest, request: Request):
    from app.quotations.pdf_review import decide_approval_pdf

    enabled(request)
    with authenticated_context(request, user_id, body) as ctx:
        try:
            return decide_approval_pdf(
                request, ctx, user_id, body, token=body.token,
                feedback=body.feedback, feedback_id=body.feedback_id,
                reject=body.reject
            )
        except OdooAccessError as exc:
            raise HTTPException(403, str(exc)) from exc
        except OdooNetworkError as exc:
            raise HTTPException(503, "Không thể kết nối Odoo.") from exc
        except QuotationValidationError as exc:
            raise HTTPException(400, str(exc)) from exc
        except OdooError as exc:
            raise HTTPException(502, str(exc)) from exc

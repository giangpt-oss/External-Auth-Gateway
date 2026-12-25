"""Internal read-only FastAPI routes for CRM search, detail, options and timeline."""
from __future__ import annotations

from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel, ConfigDict, Field

from app.business.crm_query import crm_options, crm_timeline, detail_crm, search_crm
from app.business.crm_schemas import (
    CrmDetailRequest,
    CrmOptionsRequest,
    CrmSearchRequest,
    CrmTimelineRequest,
)
from app.business.routes import error_response
from app.business.service import BusinessError, BusinessService
from app.internal.security import verify_agent_secret
from app.odoo.client import OdooError
from app.reporting.context import authenticated_context

router = APIRouter(
    prefix='/internal/v1/users/{user_id}/business/crm',
    dependencies=[Depends(verify_agent_secret)],
)


def _check_crm_read_enabled(request: Request):
    settings = request.app.state.settings
    if not (getattr(settings, 'ENABLE_BUSINESS_ACTIONS', False) and getattr(settings, 'ENABLE_BUSINESS_CRM', False)):
        return False
    return True


@router.post('/search')
def crm_search_route(user_id: int, body: CrmSearchRequest, request: Request):
    if not _check_crm_read_enabled(request):
        return {'status': 'UNSUPPORTED', 'message': 'Chức năng CRM chưa được bật để nghiệm thu.'}
    with authenticated_context(request, user_id, body) as ctx:
        try:
            return search_crm(BusinessService(ctx), body)
        except (BusinessError, OdooError) as exc:
            return error_response(exc)


@router.post('/detail')
def crm_detail_route(user_id: int, body: CrmDetailRequest, request: Request):
    if not _check_crm_read_enabled(request):
        return {'status': 'UNSUPPORTED', 'message': 'Chức năng CRM chưa được bật để nghiệm thu.'}
    with authenticated_context(request, user_id, body) as ctx:
        try:
            return detail_crm(BusinessService(ctx), body.lead_id, body.company_id, settings=request.app.state.settings)
        except (BusinessError, OdooError) as exc:
            return error_response(exc)


@router.post('/options')
def crm_options_route(user_id: int, body: CrmOptionsRequest, request: Request):
    if not _check_crm_read_enabled(request):
        return {'status': 'UNSUPPORTED', 'message': 'Chức năng CRM chưa được bật để nghiệm thu.'}
    with authenticated_context(request, user_id, body) as ctx:
        try:
            return crm_options(BusinessService(ctx), body)
        except (BusinessError, OdooError) as exc:
            return error_response(exc)


@router.post('/timeline')
def crm_timeline_route(user_id: int, body: CrmTimelineRequest, request: Request):
    if not _check_crm_read_enabled(request):
        return {'status': 'UNSUPPORTED', 'message': 'Chức năng CRM chưa được bật để nghiệm thu.'}
    with authenticated_context(request, user_id, body) as ctx:
        try:
            return crm_timeline(BusinessService(ctx), body)
        except (BusinessError, OdooError) as exc:
            return error_response(exc)


class CrmRentalOptionsRequest(BaseModel):
    model_config = ConfigDict(extra='forbid')
    telegram_user_id: int
    chat_id: int
    telegram_binding_id: str
    kind: str = Field(..., pattern='^(products|pricelists)$')
    query: str = ''
    limit: int = Field(default=10, ge=1, le=25)
    company_id: int | None = None


class CrmRentalPreviewRequest(BaseModel):
    model_config = ConfigDict(extra='forbid')
    telegram_user_id: int
    chat_id: int
    telegram_binding_id: str
    opportunity_id: int
    partner_id: int
    pricelist_id: int
    rental_start_date: str
    rental_return_date: str
    lines: list[dict]
    company_id: int | None = None


@router.post('/rental/options')
def crm_rental_options_route(user_id: int, body: CrmRentalOptionsRequest, request: Request):
    settings = request.app.state.settings
    if not (getattr(settings, 'ENABLE_BUSINESS_ACTIONS', False) and getattr(settings, 'ENABLE_BUSINESS_RENTAL', False)):
        return {'status': 'UNSUPPORTED', 'message': 'Chức năng Báo giá cho thuê chưa được bật.'}
    from app.quotations.rental import lookup_rental_options
    with authenticated_context(request, user_id, body) as ctx:
        try:
            svc = BusinessService(ctx)
            if body.company_id:
                svc.company_id = ctx.selected_companies([body.company_id])[0]
            return lookup_rental_options(svc, body.kind, body.query, body.limit)
        except (BusinessError, OdooError) as exc:
            return error_response(exc)


@router.post('/rental/preview')
def crm_rental_preview_route(user_id: int, body: CrmRentalPreviewRequest, request: Request):
    settings = request.app.state.settings
    if not (getattr(settings, 'ENABLE_BUSINESS_ACTIONS', False) and getattr(settings, 'ENABLE_BUSINESS_RENTAL', False)):
        return {'status': 'UNSUPPORTED', 'message': 'Chức năng Báo giá cho thuê chưa được bật.'}
    from app.quotations.rental import RentalUnavailableError, build_rental_order_values_and_preview
    with authenticated_context(request, user_id, body) as ctx:
        try:
            svc = BusinessService(ctx)
            if body.company_id:
                svc.company_id = ctx.selected_companies([body.company_id])[0]
            bundle = build_rental_order_values_and_preview(
                svc,
                opportunity_id=body.opportunity_id,
                partner_id=body.partner_id,
                pricelist_id=body.pricelist_id,
                rental_start=body.rental_start_date,
                rental_return=body.rental_return_date,
                lines=body.lines,
            )
            return {'status': 'ok', 'preview': bundle['preview']}
        except (RentalUnavailableError, BusinessError, OdooError) as exc:
            return error_response(exc)

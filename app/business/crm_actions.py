"""CRM-specific preparation, policy enforcement and readback verification rules."""
from __future__ import annotations

from typing import Any

from app.business.crm_query import detail_crm, discover_crm_custom_fields, _stages_map
from app.business.service import BusinessError, Unsupported, identity, positive_id


ALLOWED_PRIORITIES = {'0', '1', '2', '3'}


def _stage_is_won(service, stage_id: int) -> bool:
    sinfo = _stages_map(service, {stage_id})
    row = sinfo.get(stage_id)
    if not row:
        raise BusinessError(f'Không tìm thấy hoặc không có quyền đọc giai đoạn #{stage_id}.')
    return bool(row.get('is_won'))


def _lead_field(service, row: dict[str, Any] | None, field: str) -> Any:
    """Read a crm.lead guard field safely when the caller's snapshot row omitted it."""
    if not row:
        return None
    if field in row:
        return row[field]
    rid = row.get('id')
    if rid and hasattr(service, 'record'):
        fetched = service.record('crm.lead', rid, [field], track=False)
        return fetched.get(field)
    return None


def resolve_custom_crm_fields(service, incoming_options: dict[str, Any]) -> tuple[dict[str, Any], list[str]]:
    """Map optional Vietnamese 'Phân loại' and 'Loại' choices strictly against live Odoo schema.

    Never maps 'Loại' to crm.lead.type or 'Phân loại' to tag_ids; refuses clearly if unavailable.
    """
    extra_vals: dict[str, Any] = {}
    warnings: list[str] = []
    if not incoming_options:
        return extra_vals, warnings
    defs = discover_crm_custom_fields(service)
    for opt_key, label_vi in (('classification', 'Phân loại'), ('deal_type', 'Loại')):
        if opt_key not in incoming_options:
            continue
        wanted = incoming_options[opt_key]
        if wanted in (None, ''):
            continue
        fname, fmeta = defs.get(opt_key, (None, None))
        if not fname or not fmeta:
            raise Unsupported(f'Chưa xác minh được trường "{label_vi}" trên biểu mẫu CRM của Odoo.')
        sel = fmeta.get('selection') or []
        match_code = None
        w_cf = str(wanted).strip().casefold()
        for item in sel:
            if isinstance(item, (list, tuple)) and len(item) >= 2:
                if str(item[0]).casefold() == w_cf or str(item[1]).strip().casefold() == w_cf:
                    match_code = item[0]
                    break
        if match_code is None:
            raise BusinessError(f'Giá trị "{wanted}" không hợp lệ cho trường "{label_vi}" trên Odoo.')
        extra_vals[fname] = match_code
    return extra_vals, warnings


def validate_crm_prepare(service, definition, payload: dict[str, Any], row: dict[str, Any] | None, values: dict[str, Any]) -> tuple[dict[str, Any], list[str]]:
    """Enforce agreed CRM business invariants before generating a confirmation preview."""
    warnings: list[str] = []
    action = definition.name
    incoming_vals = payload.get('values') or {}
    incoming_opts = payload.get('options') or {}

    if action == 'business.crm.create' and 'priority' in values:
        p = str(values['priority'])
        if p not in ALLOWED_PRIORITIES:
            raise BusinessError('Mức ưu tiên phải từ 0 đến 3 sao.')
        values['priority'] = p
    elif action == 'business.crm.update' and 'priority' in values:
        p = str(values['priority'])
        if p not in ALLOWED_PRIORITIES:
            raise BusinessError('Mức ưu tiên phải từ 0 đến 3 sao.')
        values['priority'] = p

    # Block using create/update/stage/probability to bypass the explicit [Đạt] or [Mất] buttons.
    if action in ('business.crm.create', 'business.crm.update'):
        if 'probability' in incoming_vals and incoming_vals['probability'] in (0, 100, 0.0, 100.0):
            raise Unsupported('Không dùng xác suất 0% hoặc 100% để thay nút Đạt/Mất.')
        if 'stage_id' in values and values['stage_id']:
            if _stage_is_won(service, positive_id(values['stage_id'])):
                raise Unsupported('Chỉ được chuyển sang giai đoạn Đạt khi nhân viên bấm nút [Đạt] cho đúng cơ hội.')
        # Map optional Phân loại / Loại choices strictly from live schema.
        custom_opts = {k: incoming_opts[k] for k in ('classification', 'deal_type') if k in incoming_opts}
        if custom_opts:
            cvals, cwarns = resolve_custom_crm_fields(service, custom_opts)
            values.update(cvals)
            warnings.extend(cwarns)

    if action == 'business.crm.stage':
        stage_id = values.get('stage_id')
        if not stage_id:
            return values, warnings
        if _stage_is_won(service, positive_id(stage_id)):
            raise Unsupported('Chỉ được chuyển sang giai đoạn Đạt khi nhân viên bấm nút [Đạt] cho đúng cơ hội.')
        if row and _lead_field(service, row, 'type') == 'lead':
            raise Unsupported('Không chuyển lead qua giai đoạn cơ hội khi chưa chuyển đổi.')
        sinfo = _stages_map(service, {positive_id(stage_id)})
        srow = sinfo.get(positive_id(stage_id)) or {}
        stage_team = identity(srow.get('team_id'))
        row_team = identity(_lead_field(service, row, 'team_id'))
        if stage_team and row_team and stage_team != row_team:
            raise BusinessError('Giai đoạn được chọn không thuộc đội kinh doanh của cơ hội này.')

    if action == 'business.crm.won':
        if row:
            if _lead_field(service, row, 'type') != 'opportunity':
                raise Unsupported('Chỉ đánh dấu Đạt cho cơ hội, không áp dụng trực tiếp cho lead.')
            if _lead_field(service, row, 'active') is False:
                raise BusinessError('Cơ hội đang được lưu trữ; cần khôi phục trước khi đánh dấu Đạt.')
            sid = identity(_lead_field(service, row, 'stage_id'))
            if sid and _stage_is_won(service, sid):
                raise BusinessError('Cơ hội này đã ở giai đoạn Đạt.')

    if action == 'business.crm.lost':
        if row and _lead_field(service, row, 'type') != 'opportunity':
            raise Unsupported('Chỉ đánh dấu Mất cho cơ hội.')
        if row and _lead_field(service, row, 'active') is False:
            raise BusinessError('Cơ hội đang được lưu trữ/Mất.')

    if action == 'business.crm.archive' and row:
        prob = _lead_field(service, row, 'probability')
        if prob == 0 or prob == 0.0:
            warnings.append('Lưu ý Odoo: hồ sơ đang có xác suất 0%, khi lưu trữ giao diện có thể hiển thị nhãn Mất dù bạn không bấm Mất.')

    if action == 'business.crm.update' and row and set(incoming_vals) & {'email_from', 'phone'}:
        if identity(_lead_field(service, row, 'partner_id')):
            warnings.append('Lưu ý: chỉ cập nhật email/điện thoại trên cơ hội này, không tự ghi ngược vào danh bạ liên hệ dùng chung.')

    return values, warnings


def crm_readback_bundle(service, lead_id: int, settings=None) -> dict[str, Any]:
    """Return full ALEXANDAVE detail card, restricted_fields, and permission-checked buttons from Odoo."""
    data = detail_crm(service, lead_id, company_id=service.company_id, settings=settings)
    return {
        'record': data['record'],
        'restricted_fields': data.get('restricted_fields') or [],
        'available_actions': data.get('available_actions') or {},
    }


def crm_readback_detail(service, lead_id: int, settings=None) -> dict[str, Any]:
    """Return full ALEXANDAVE detail card fields read back from Odoo after a CRM write."""
    return crm_readback_bundle(service, lead_id, settings=settings)['record']

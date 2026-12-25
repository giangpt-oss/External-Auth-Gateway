"""Read-only, authorization-verified CRM query, detail, options and timeline logic."""
from __future__ import annotations

import html as html_lib
import re
import unicodedata
from datetime import date
from html.parser import HTMLParser
from typing import Any

from app.business.service import BusinessError, Unsupported, identity, positive_id
from app.odoo.client import OdooAccessError, OdooError


def _norm(value: str) -> str:
    s = unicodedata.normalize('NFD', str(value or '').casefold().replace('đ', 'd'))
    return re.sub(r'\s+', ' ', ''.join(c for c in s if unicodedata.category(c) != 'Mn')).strip()


class _PlainTextParser(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self._skip_depth = 0

    def handle_starttag(self, tag: str, attrs):
        t = tag.lower()
        if t in ('script', 'style'):
            self._skip_depth += 1
        elif t in ('br', 'p', 'div', 'li', 'tr', 'h1', 'h2', 'h3', 'h4'):
            if self.parts and not self.parts[-1].endswith('\n'):
                self.parts.append('\n')

    def handle_endtag(self, tag: str):
        t = tag.lower()
        if t in ('script', 'style') and self._skip_depth > 0:
            self._skip_depth -= 1
        elif t in ('p', 'div', 'li', 'tr'):
            if self.parts and not self.parts[-1].endswith('\n'):
                self.parts.append('\n')

    def handle_data(self, data: str):
        if self._skip_depth == 0:
            self.parts.append(data)


def html_to_plain_text(value: Any, *, max_len: int = 2000) -> str:
    if not value or not isinstance(value, str):
        return ''
    parser = _PlainTextParser()
    try:
        parser.feed(value)
        text = ''.join(parser.parts)
    except Exception:
        text = html_lib.unescape(re.sub(r'<[^>]+>', ' ', value))
    lines = [re.sub(r'[ \t]+', ' ', ln).strip() for ln in text.splitlines()]
    cleaned = '\n'.join(ln for ln in lines if ln).strip()
    if len(cleaned) > max_len:
        return cleaned[:max_len - 1].rstrip() + '…'
    return cleaned


def _pair_label(value: Any) -> dict[str, Any] | None:
    if isinstance(value, (list, tuple)) and len(value) >= 2:
        return {'id': value[0], 'name': str(value[1])}
    if isinstance(value, int) and not isinstance(value, bool) and value > 0:
        return {'id': value, 'name': str(value)}
    return None


def _detect_custom_selection_field(meta: dict[str, Any], target_labels: tuple[str, ...], option_hints: tuple[str, ...]) -> tuple[str | None, dict[str, Any] | None]:
    """Discover optional custom fields (e.g. 'Phân loại', 'Loại') strictly from Odoo fields_get.

    Never hardcodes field names or selection codes; returns (field_name, field_meta) or (None, None).
    """
    label_keys = {_norm(lbl) for lbl in target_labels}
    hint_keys = {_norm(h) for h in option_hints}
    for fname, fmeta in meta.items():
        if not isinstance(fmeta, dict) or fmeta.get('type') != 'selection':
            continue
        if fname in ('type', 'state', 'priority', 'won_status'):
            continue
        lbl = _norm(fmeta.get('string') or '').rstrip(':： ')
        sel = fmeta.get('selection') or []
        sel_labels = {_norm(item[1]).rstrip(':： ') for item in sel if isinstance(item, (list, tuple)) and len(item) >= 2}
        if lbl in label_keys and (not hint_keys or bool(sel_labels & hint_keys)):
            return fname, fmeta
    return None, None


def _detect_labeled_field(meta: dict[str, Any], target_labels: tuple[str, ...]) -> str | None:
    """Discover a readable char/many2one display field by its live Odoo label (never hardcoded names)."""
    label_keys = {_norm(lbl).rstrip(':： ') for lbl in target_labels}
    for fname, fmeta in meta.items():
        if not isinstance(fmeta, dict) or fmeta.get('type') not in ('char', 'many2one'):
            continue
        if _norm(fmeta.get('string') or '').rstrip(':： ') in label_keys:
            return fname
    return None


def discover_crm_custom_fields(service) -> dict[str, tuple[str | None, dict[str, Any] | None]]:
    meta = service.schema('crm.lead')
    return {
        'classification': _detect_custom_selection_field(
            meta,
            ('phân loại', 'phan loai', 'classification'),
            ('đã có ngân sách', 'chưa có ngân sách', 'da co ngan sach', 'chua co ngan sach'),
        ),
        'deal_type': _detect_custom_selection_field(
            meta,
            ('loại', 'loai', 'loại cơ hội', 'deal type'),
            ('dự án', 'bán lẻ', 'du an', 'ban le'),
        ),
    }


def discover_crm_display_fields(service) -> dict[str, str | None]:
    """Discover custom Studio display fields mirroring Odoo's opportunity form ('Tên người', 'Tên công ty')."""
    meta = service.schema('crm.lead')
    return {
        'display_person_name': _detect_labeled_field(meta, ('tên người', 'ten nguoi')),
        'display_company_name': _detect_labeled_field(meta, ('tên công ty', 'ten cong ty')),
    }


def _selection_display(value: Any, fmeta: dict[str, Any] | None) -> str | None:
    if value in (None, False, ''):
        return None
    if fmeta and isinstance(fmeta.get('selection'), list):
        for item in fmeta['selection']:
            if isinstance(item, (list, tuple)) and len(item) >= 2 and item[0] == value:
                return str(item[1])
    return str(value)


def _derive_outcome(row: dict[str, Any], stage_is_won: bool | None) -> str:
    won_status = str(row.get('won_status') or '').strip().lower()
    if won_status in ('won', 'lost', 'pending'):
        return won_status
    prob = row.get('probability')
    active = row.get('active', True)
    if stage_is_won is True or prob == 100:
        return 'won'
    if active is False and (row.get('lost_reason_id') or prob == 0):
        return 'lost'
    return 'pending'


def _readable_fields(meta: dict[str, Any], wanted: list[str]) -> tuple[list[str], list[str]]:
    readable = [f for f in wanted if f == 'id' or f in meta]
    restricted = [f for f in wanted if f != 'id' and f not in meta]
    return readable, restricted


def _safe_tags(service, tag_ids: Any) -> list[dict[str, Any]]:
    if not isinstance(tag_ids, list) or not tag_ids:
        return []
    ids = [i for i in tag_ids if type(i) is int and i > 0][:50]
    if not ids:
        return []
    try:
        service.access('crm.tag', 'read')
        rows = service.ctx.call('crm.tag', 'search_read', [[('id', 'in', ids)]], {'fields': ['id', 'name'], 'limit': len(ids)}) or []
        return [{'id': r['id'], 'name': str(r.get('name') or '')} for r in rows if r.get('id')]
    except OdooError:
        return []


def _stages_map(service, stage_ids: set[int]) -> dict[int, dict[str, Any]]:
    if not stage_ids:
        return {}
    try:
        service.access('crm.stage', 'read')
        smeta = service.schema('crm.stage')
        fields = [f for f in ('id', 'name', 'is_won', 'team_id', 'sequence') if f == 'id' or f in smeta]
        rows = service.ctx.call('crm.stage', 'search_read', [[('id', 'in', sorted(stage_ids))]], {'fields': fields, 'limit': len(stage_ids)}) or []
        return {r['id']: r for r in rows if r.get('id')}
    except OdooError:
        return {}


def _stage_visibility_status(service, team_id: int | None = None) -> dict[str, Any]:
    """Check visible crm.stage records to avoid misleading 'No stages yet' UX."""
    try:
        service.access('crm.stage', 'read')
        smeta = service.schema('crm.stage')
        dom: list[Any] = []
        if team_id and 'team_id' in smeta:
            dom = ['|', ('team_id', '=', False), ('team_id', '=', team_id)]
        cnt = service.ctx.call('crm.stage', 'search_count', [dom])
        return {'status': 'ok' if cnt else 'empty', 'count': int(cnt) if type(cnt) is int else 0}
    except OdooError:
        return {'status': 'unreadable', 'count': None}


def _linked_quote_count(service, lead_id: int) -> int | None:
    try:
        service.access('sale.order', 'read')
        smeta = service.schema('sale.order')
        if 'opportunity_id' not in smeta:
            return None
        dom: list[Any] = [('opportunity_id', '=', lead_id)]
        if 'company_id' in smeta:
            dom += ['|', ('company_id', '=', False), ('company_id', '=', service.company_id)]
        cnt = service.ctx.call('sale.order', 'search_count', [dom])
        return int(cnt) if type(cnt) is int else None
    except OdooError:
        return None


def _project_lead(service, row: dict[str, Any], *, stage_info: dict[int, dict[str, Any]], custom_defs: dict[str, tuple[str | None, dict[str, Any] | None]], detailed: bool = False) -> dict[str, Any]:
    sid = identity(row.get('stage_id'))
    srow = stage_info.get(sid) if sid else None
    stage_is_won = bool(srow.get('is_won')) if srow and 'is_won' in srow else None
    active = row.get('active', True)
    outcome = _derive_outcome(row, stage_is_won)
    out: dict[str, Any] = {
        'id': row['id'],
        'name': row.get('name') or '',
        'type': row.get('type') or 'opportunity',
        'partner': _pair_label(row.get('partner_id')),
        'commercial_partner': _pair_label(row.get('commercial_partner_id')),
        'contact_name': row.get('contact_name') or None,
        'partner_name': row.get('partner_name') or None,
        'email_from': row.get('email_from') or None,
        'phone': row.get('phone') or None,
        'user': _pair_label(row.get('user_id')),
        'team': _pair_label(row.get('team_id')),
        'stage': _pair_label(row.get('stage_id')),
        'stage_is_won': stage_is_won,
        'active': active,
        'outcome': outcome,
        'won_status': row.get('won_status') or None,
        'probability': row.get('probability') if row.get('probability') is not None else None,
        'expected_revenue': row.get('expected_revenue') if row.get('expected_revenue') is not None else None,
        'currency': _pair_label(row.get('currency_id')),
        'date_deadline': row.get('date_deadline') or None,
        'priority': str(row.get('priority')) if row.get('priority') not in (None, False, '') else '0',
        'lost_reason': _pair_label(row.get('lost_reason_id')),
        'write_date': row.get('write_date') or None,
    }
    for key, (fname, fmeta) in custom_defs.items():
        if fname:
            out[key] = _selection_display(row.get(fname), fmeta)
            out[f'{key}_code'] = row.get(fname) or None
        else:
            out[key] = None
            out[f'{key}_available'] = False
    if detailed:
        display_defs = discover_crm_display_fields(service)
        for dkey, dfname in display_defs.items():
            if dfname and dfname in row:
                raw_val = row.get(dfname)
                if isinstance(raw_val, (list, tuple)) and len(raw_val) >= 2:
                    out[dkey] = str(raw_val[1])
                elif raw_val in (None, False, ''):
                    out[dkey] = None
                else:
                    out[dkey] = str(raw_val)
        out['tags'] = _safe_tags(service, row.get('tag_ids'))
        out['description_text'] = html_to_plain_text(row.get('description')) if row.get('description') else None
        out['linked_quote_count'] = _linked_quote_count(service, row['id'])
        out['url'] = f"{service.ctx.service.client.url}/odoo/crm/{row['id']}"
    return out


def _available_actions(service, lead_row: dict[str, Any], settings=None) -> dict[str, Any]:
    active = lead_row.get('active', True)
    stage_won = lead_row.get('stage_is_won') is True or lead_row.get('outcome') == 'won'
    is_lost = lead_row.get('outcome') == 'lost'
    is_opp = lead_row.get('type') == 'opportunity'

    def _can(model: str, op: str) -> bool:
        try:
            service.access(model, op)
            return True
        except OdooError:
            return False

    can_write = _can('crm.lead', 'write')
    can_sale = _can('sale.order', 'create')
    rental_enabled = bool(getattr(settings, 'ENABLE_BUSINESS_RENTAL', False)) if settings is not None else False
    return {
        'can_update': can_write,
        'can_create_quote': bool(is_opp and can_sale and active),
        'can_create_rental': bool(is_opp and rental_enabled and can_sale and active),
        'can_mark_won': bool(is_opp and can_write and active and not stage_won),
        'can_mark_lost': bool(is_opp and can_write and active and not is_lost and not stage_won),
        'can_reopen': bool(is_opp and can_write and (is_lost or active is False)),
        'can_archive': bool(can_write and active),
        'can_restore': bool(can_write and active is False),
    }


def _user_team_ids(service) -> list[int]:
    uid = getattr(getattr(service.ctx, 'user', None), 'odoo_uid', None)
    if not uid:
        return []
    try:
        service.access('crm.team', 'read')
        tmeta = service.schema('crm.team')
        clauses: list[Any] = []
        if 'member_ids' in tmeta:
            clauses.append(('member_ids', 'in', [uid]))
        if 'user_id' in tmeta:
            clauses.append(('user_id', '=', uid))
        if not clauses:
            return []
        dom = ['|'] * (len(clauses) - 1) + clauses
        rows = service.ctx.call('crm.team', 'search_read', [dom], {'fields': ['id'], 'limit': 50}) or []
        return [r['id'] for r in rows if type(r.get('id')) is int]
    except OdooError:
        return []


def search_crm(service, req) -> dict[str, Any]:
    service.company_id = service.ctx.selected_companies([positive_id(req.company_id)] if req.company_id else None)[0]
    service.access('crm.lead', 'read')
    meta = service.schema('crm.lead')
    custom_defs = discover_crm_custom_fields(service)

    wanted = [
        'id', 'name', 'type', 'partner_id', 'commercial_partner_id', 'contact_name', 'partner_name',
        'email_from', 'phone', 'user_id', 'team_id', 'stage_id', 'active', 'won_status',
        'probability', 'expected_revenue', 'currency_id', 'date_deadline', 'priority',
        'lost_reason_id', 'write_date',
    ] + [fn for fn, _ in custom_defs.values() if fn]
    fields, restricted = _readable_fields(meta, wanted)

    domain: list[Any] = []
    if 'company_id' in meta:
        domain += ['|', ('company_id', '=', False), ('company_id', '=', service.company_id)]
    if req.record_type != 'all' and 'type' in meta:
        domain.append(('type', '=', req.record_type))

    # Active/archived separation (auto-include archived when searching lost records without explicit mode)
    effective_active = req.active_mode
    if effective_active is None:
        effective_active = 'all' if req.outcome == 'lost' else 'active'
    if effective_active == 'active' and 'active' in meta:
        domain.append(('active', '=', True))
    elif effective_active == 'archived' and 'active' in meta:
        domain.append(('active', '=', False))

    if req.scope == 'mine' and 'user_id' in meta:
        domain.append(('user_id', '=', service.ctx.user.odoo_uid))
    elif req.scope == 'team' and 'team_id' in meta:
        team_ids = [req.team_id] if req.team_id else _user_team_ids(service)
        if not team_ids:
            return {
                'status': 'ok', 'company_id': service.company_id, 'scope_used': req.scope,
                'active_mode': effective_active, 'outcome': req.outcome, 'items': [],
                'has_more': False, 'next_offset': None, 'total_count': 0,
                'stages': _stage_visibility_status(service, req.team_id),
                'restricted_fields': restricted,
                'message': 'Chưa xác định được đội kinh doanh của bạn trong Odoo.',
            }
        domain.append(('team_id', 'in', team_ids))
    if req.team_id and req.scope != 'team' and 'team_id' in meta:
        domain.append(('team_id', '=', req.team_id))
    if req.owner_id and 'user_id' in meta:
        domain.append(('user_id', '=', req.owner_id))
    if req.partner_id and 'partner_id' in meta:
        domain.append(('partner_id', '=', req.partner_id))
    elif req.partner_query:
        pq = req.partner_query.strip()
        if pq and 'partner_id' in meta:
            domain += ['|', ('partner_id.display_name', 'ilike', pq), ('partner_name', 'ilike', pq)]
    if req.stage_id and 'stage_id' in meta:
        domain.append(('stage_id', '=', req.stage_id))
    elif req.stage_query and 'stage_id' in meta:
        domain.append(('stage_id.name', 'ilike', req.stage_query.strip()))
    if req.deadline_from and 'date_deadline' in meta:
        domain.append(('date_deadline', '>=', req.deadline_from))
    if req.deadline_to and 'date_deadline' in meta:
        domain.append(('date_deadline', '<=', req.deadline_to))

    if req.outcome == 'won':
        if 'won_status' in meta:
            domain.append(('won_status', '=', 'won'))
        elif 'probability' in meta:
            domain.append(('probability', '=', 100))
    elif req.outcome == 'lost':
        if 'won_status' in meta:
            domain.append(('won_status', '=', 'lost'))
        else:
            if 'active' in meta:
                domain.append(('active', '=', False))
            if 'probability' in meta:
                domain.append(('probability', '=', 0))
    elif req.outcome == 'pending':
        if 'won_status' in meta:
            domain.append(('won_status', '=', 'pending'))
        elif 'probability' in meta:
            domain += [('probability', '<', 100), ('probability', '>', 0)]

    if req.query.strip():
        q = req.query.strip()
        sub = [('name', 'ilike', q)]
        if 'partner_name' in meta:
            sub.append(('partner_name', 'ilike', q))
        if 'contact_name' in meta:
            sub.append(('contact_name', 'ilike', q))
        if len(sub) > 1:
            domain += ['|'] * (len(sub) - 1) + sub
        else:
            domain += sub

    ctx_opts = {'active_test': False}
    rows = service.ctx.call(
        'crm.lead', 'search_read', [domain],
        {'fields': fields, 'order': 'write_date desc, id desc', 'limit': req.limit + 1, 'offset': req.offset, 'context': ctx_opts},
    ) or []
    has_more = len(rows) > req.limit
    page = rows[:req.limit]
    total_count = None
    try:
        total_count = service.ctx.call('crm.lead', 'search_count', [domain], {'context': ctx_opts})
    except OdooError:
        total_count = None

    stage_ids = {identity(r.get('stage_id')) for r in page if identity(r.get('stage_id'))}
    stage_info = _stages_map(service, stage_ids)
    items = [_project_lead(service, r, stage_info=stage_info, custom_defs=custom_defs, detailed=False) for r in page]
    return {
        'status': 'ok',
        'company_id': service.company_id,
        'scope_used': req.scope,
        'record_type': req.record_type,
        'active_mode': effective_active,
        'outcome': req.outcome,
        'offset': req.offset,
        'limit': req.limit,
        'has_more': has_more,
        'next_offset': (req.offset + len(items)) if has_more else None,
        'total_count': total_count if type(total_count) is int else None,
        'stages': _stage_visibility_status(service, req.team_id),
        'restricted_fields': restricted,
        'items': items,
        'empty_message': 'Không có cơ hội khớp bộ lọc này.' if not items else None,
    }


def detail_crm(service, lead_id: int, company_id: int | None = None, *, settings=None) -> dict[str, Any]:
    service.company_id = service.ctx.selected_companies([positive_id(company_id)] if company_id else None)[0]
    service.access('crm.lead', 'read')
    meta = service.schema('crm.lead')
    custom_defs = discover_crm_custom_fields(service)
    display_defs = discover_crm_display_fields(service)

    wanted = [
        'id', 'name', 'type', 'partner_id', 'commercial_partner_id', 'contact_name', 'partner_name',
        'email_from', 'phone', 'user_id', 'team_id', 'stage_id', 'active', 'won_status',
        'probability', 'expected_revenue', 'currency_id', 'date_deadline', 'priority',
        'tag_ids', 'description', 'lost_reason_id', 'write_date',
    ] + [fn for fn, _ in custom_defs.values() if fn] + [fn for fn in display_defs.values() if fn]
    fields, restricted = _readable_fields(meta, wanted)
    row = service.record('crm.lead', positive_id(lead_id), fields, track=False)
    sid = identity(row.get('stage_id'))
    stage_info = _stages_map(service, {sid} if sid else set())
    record = _project_lead(service, row, stage_info=stage_info, custom_defs=custom_defs, detailed=True)
    return {
        'status': 'ok',
        'company_id': service.company_id,
        'record': record,
        'restricted_fields': restricted,
        'available_actions': _available_actions(service, record, settings=settings),
    }


def crm_options(service, req) -> dict[str, Any]:
    service.company_id = service.ctx.selected_companies([positive_id(req.company_id)] if req.company_id else None)[0]
    model_map = {
        'partners': 'res.partner',
        'contacts': 'res.partner',
        'teams': 'crm.team',
        'users': 'res.users',
        'stages': 'crm.stage',
        'lost_reasons': 'crm.lost.reason',
        'activity_types': 'mail.activity.type',
        'tags': 'crm.tag',
    }
    model = model_map[req.kind]
    service.access(model, 'read')
    meta = service.schema(model)
    dom: list[Any] = []
    if 'company_id' in meta:
        dom += ['|', ('company_id', '=', False), ('company_id', '=', service.company_id)]
    if 'active' in meta:
        dom.append(('active', '=', True))
    if req.kind == 'partners' and 'is_company' in meta:
        dom.append(('is_company', '=', True))
    elif req.kind == 'contacts' and req.parent_partner_id and 'parent_id' in meta:
        dom.append(('parent_id', '=', req.parent_partner_id))
    elif req.kind == 'stages' and 'team_id' in meta:
        team_id = req.team_id
        if not team_id and req.lead_id:
            lead = service.record('crm.lead', req.lead_id, ['team_id'], track=False)
            team_id = identity(lead.get('team_id'))
        if team_id:
            dom += ['|', ('team_id', '=', False), ('team_id', '=', team_id)]
    elif req.kind == 'activity_types' and 'res_model' in meta:
        dom += ['|', ('res_model', '=', False), ('res_model', '=', 'crm.lead')]

    q = req.query.strip()
    if q:
        field_name = 'display_name' if 'display_name' in meta else 'name'
        dom.append((field_name, 'ilike', q))

    extra = {
        'partners': ('email', 'phone', 'is_company'),
        'contacts': ('email', 'phone', 'function', 'parent_id'),
        'stages': ('is_won', 'team_id', 'sequence'),
        'activity_types': ('category', 'delay_count'),
    }.get(req.kind, ())
    fields = [f for f in ('id', 'name', 'display_name', *extra) if f == 'id' or f in meta]
    order = 'sequence asc, id asc' if req.kind == 'stages' and 'sequence' in meta else 'id asc'
    rows = service.ctx.call(model, 'search_read', [dom], {'fields': fields, 'order': order, 'limit': req.limit + 1, 'offset': req.offset}) or []
    has_more = len(rows) > req.limit
    page = rows[:req.limit]
    return {
        'status': 'ok',
        'kind': req.kind,
        'company_id': service.company_id,
        'offset': req.offset,
        'limit': req.limit,
        'has_more': has_more,
        'next_offset': (req.offset + len(page)) if has_more else None,
        'items': page,
    }


def crm_timeline(service, req) -> dict[str, Any]:
    service.company_id = service.ctx.selected_companies([positive_id(req.company_id)] if req.company_id else None)[0]
    service.access('crm.lead', 'read')
    lead = service.record('crm.lead', req.lead_id, ['id', 'name', 'company_id'], track=False)
    today_iso = date.today().isoformat()
    result: dict[str, Any] = {
        'status': 'ok',
        'lead_id': lead['id'],
        'company_id': service.company_id,
        'section': req.section,
        'activities': None,
        'chatter': None,
        'warnings': [],
    }
    if req.section in ('activities', 'all'):
        try:
            service.access('mail.activity', 'read')
            ameta = service.schema('mail.activity')
            afields = [f for f in ('id', 'activity_type_id', 'user_id', 'date_deadline', 'summary', 'note', 'state', 'res_model', 'res_id') if f == 'id' or f in ameta]
            adom = [('res_model', '=', 'crm.lead'), ('res_id', '=', lead['id'])]
            arows = service.ctx.call('mail.activity', 'search_read', [adom], {'fields': afields, 'order': 'date_deadline asc, id asc', 'limit': req.limit + 1, 'offset': req.offset}) or []
            a_has_more = len(arows) > req.limit
            items = []
            for r in arows[:req.limit]:
                dl = r.get('date_deadline')
                items.append({
                    'id': r['id'],
                    'type': _pair_label(r.get('activity_type_id')),
                    'user': _pair_label(r.get('user_id')),
                    'date_deadline': dl or None,
                    'summary': r.get('summary') or None,
                    'note_text': html_to_plain_text(r.get('note'), max_len=500) if r.get('note') else None,
                    'state': r.get('state') or None,
                    'overdue': bool(dl and str(dl) < today_iso),
                })
            result['activities'] = {
                'items': items,
                'has_more': a_has_more,
                'next_offset': (req.offset + len(items)) if a_has_more else None,
            }
        except OdooAccessError:
            result['warnings'].append('Không đủ quyền xem danh sách hoạt động.')
        except OdooError:
            result['warnings'].append('Chưa đọc được danh sách hoạt động từ Odoo.')

    if req.section in ('chatter', 'all'):
        try:
            service.access('mail.message', 'read')
            mmeta = service.schema('mail.message')
            mfields = [f for f in ('id', 'author_id', 'date', 'message_type', 'subtype_id', 'body', 'model', 'res_id', 'is_internal') if f == 'id' or f in mmeta]
            mdom = [('model', '=', 'crm.lead'), ('res_id', '=', lead['id'])]
            mrows = service.ctx.call('mail.message', 'search_read', [mdom], {'fields': mfields, 'order': 'date desc, id desc', 'limit': req.limit + 1, 'offset': req.offset}) or []
            m_has_more = len(mrows) > req.limit
            items = []
            for r in mrows[:req.limit]:
                # Never leak restricted HTML, attachments, external emails or recipients.
                body_text = html_to_plain_text(r.get('body'), max_len=600)
                items.append({
                    'id': r['id'],
                    'author': _pair_label(r.get('author_id')),
                    'date': r.get('date') or None,
                    'message_type': r.get('message_type') or None,
                    'subtype': _pair_label(r.get('subtype_id')),
                    'is_internal': bool(r.get('is_internal')) if 'is_internal' in r else None,
                    'body_text': body_text,
                })
            result['chatter'] = {
                'items': items,
                'has_more': m_has_more,
                'next_offset': (req.offset + len(items)) if m_has_more else None,
            }
        except OdooAccessError:
            result['warnings'].append('Không đủ quyền xem lịch sử trao đổi (chatter).')
        except OdooError:
            result['warnings'].append('Chưa đọc được lịch sử trao đổi từ Odoo.')
    return result

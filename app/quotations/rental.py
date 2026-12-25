"""Read-only capability verification, onchange pricing preview, and safe rental quotation helpers.

Matches Odoo 19 sale_renting fields verified on test-dryrun-haiminhtsc.odoo.com:
- sale.order: is_rental_order, rental_start_date, rental_return_date, duration_days, opportunity_id, pricelist_id
- sale.order.line: product_id, product_uom_qty, price_unit, tax_ids
- product.product: rent_ok

Never approximates rental pricing from sale list_price * days and never substitutes a regular sale quotation.
"""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from app.odoo.client import OdooError


class RentalUnavailableError(ValueError):
    """Raised when rental module/fields/pricing cannot be verified on Odoo."""


def _call(service, model: str, method: str, args: list[Any], kwargs: dict[str, Any] | None = None) -> Any:
    kwargs = kwargs or {}
    if hasattr(service, 'ctx') and hasattr(service.ctx, 'call'):
        return service.ctx.call(model, method, args, kwargs)
    if hasattr(service, '_rpc'):
        fields = kwargs.pop('fields', None)
        limit = kwargs.pop('limit', None)
        return service._rpc(
            model, method, args,
            getattr(service, 'company_id', None),
            fields=fields, limit=limit,
        )
    raise RentalUnavailableError('Không xác định được kênh gọi Odoo cho module Cho thuê.')


def _schema(service, model: str) -> dict[str, Any]:
    return service._schema(model) if hasattr(service, '_schema') else service.schema(model)


def _pair_id(val: Any) -> int | None:
    if isinstance(val, (list, tuple)) and val and type(val[0]) is int:
        return val[0]
    if type(val) is int and val > 0:
        return val
    return None


def _pair_label(val: Any) -> str | None:
    if isinstance(val, (list, tuple)) and len(val) >= 2:
        return str(val[1])
    return None


def normalize_odoo_utc_dt(value: str) -> tuple[datetime, str]:
    """Parse ISO or 'YYYY-MM-DD HH:MM:SS' timestamp and return (aware UTC datetime, Odoo UTC string)."""
    raw = str(value or '').strip()
    if not raw:
        raise RentalUnavailableError('Thiếu ngày giờ cho thuê.')
    iso = raw.replace('Z', '+00:00')
    try:
        dt = datetime.fromisoformat(iso)
    except ValueError as exc:
        raise RentalUnavailableError(f'Định dạng ngày giờ cho thuê không hợp lệ: {raw}') from exc
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    dt_utc = dt.astimezone(timezone.utc)
    return dt_utc, dt_utc.strftime('%Y-%m-%d %H:%M:%S')


def verify_rental_capability(service) -> dict[str, Any]:
    """Verify whether this Odoo instance supports rental quotations via sale.order."""
    try:
        modules = _call(
            service, 'ir.module.module', 'search_read',
            [[('name', '=', 'sale_renting'), ('state', '=', 'installed')]],
            {'fields': ['id', 'name', 'state'], 'limit': 1},
        ) or []
    except OdooError as exc:
        return {'available': False, 'reason': f'Chưa kiểm tra được module Cho thuê trên Odoo: {exc}'}
    if not modules:
        return {
            'available': False,
            'reason': 'Module Cho thuê (sale_renting) chưa được cài hoặc chưa xác minh trên Odoo. Chưa thể tạo báo giá cho thuê; không tự thay bằng báo giá bán.',
        }
    order_schema = _schema(service, 'sale.order')
    required_order_fields = {'is_rental_order', 'rental_start_date', 'rental_return_date'}
    missing = sorted(f for f in required_order_fields if f not in order_schema)
    if missing:
        return {
            'available': False,
            'reason': f"Biểu mẫu báo giá cho thuê thiếu trường đã xác minh: {', '.join(missing)}.",
        }
    return {
        'available': True,
        'order_fields': sorted(required_order_fields),
        'duration_field': 'duration_days' if 'duration_days' in order_schema else None,
        'product_rental_flag': 'rent_ok',
    }


def validate_rental_period(start_iso: str, end_iso: str) -> tuple[datetime, datetime]:
    """Validate rental period timestamps strictly (end must be strictly after start)."""
    if not start_iso or not end_iso:
        raise RentalUnavailableError('Cần cả thời điểm bắt đầu và kết thúc cho giai đoạn cho thuê.')
    start_dt, _ = normalize_odoo_utc_dt(start_iso)
    end_dt, _ = normalize_odoo_utc_dt(end_iso)
    if end_dt <= start_dt:
        raise RentalUnavailableError('Thời điểm kết thúc cho thuê phải sau thời điểm bắt đầu.')
    return start_dt, end_dt


def lookup_rental_options(service, kind: str, query: str = '', limit: int = 10) -> dict[str, Any]:
    cap = verify_rental_capability(service)
    if not cap.get('available'):
        return {'status': 'UNSUPPORTED', 'message': cap['reason']}
    lim = max(1, min(int(limit or 10), 25))
    q = str(query or '').strip()
    if kind == 'products':
        service.access('product.product', 'read')
        meta = _schema(service, 'product.product')
        dom: list[Any] = [('active', '=', True)]
        if 'rent_ok' in meta:
            dom.append(('rent_ok', '=', True))
        if 'company_id' in meta:
            dom += ['|', ('company_id', '=', False), ('company_id', '=', service.company_id)]
        if q:
            dom.append(('display_name', 'ilike', q))
        fields = [f for f in ('id', 'name', 'display_name', 'default_code', 'uom_id', 'taxes_id', 'rent_ok') if f == 'id' or f in meta]
        rows = _call(service, 'product.product', 'search_read', [dom], {'fields': fields, 'limit': lim + 1}) or []
        return {'status': 'ok', 'kind': kind, 'items': rows[:lim], 'has_more': len(rows) > lim}
    if kind == 'pricelists':
        service.access('product.pricelist', 'read')
        meta = _schema(service, 'product.pricelist')
        dom = []
        if 'active' in meta:
            dom.append(('active', '=', True))
        if 'company_id' in meta:
            dom += ['|', ('company_id', '=', False), ('company_id', '=', service.company_id)]
        if q:
            dom.append(('name', 'ilike', q))
        fields = [f for f in ('id', 'name', 'display_name', 'currency_id') if f == 'id' or f in meta]
        rows = _call(service, 'product.pricelist', 'search_read', [dom], {'fields': fields, 'limit': lim + 1}) or []
        return {'status': 'ok', 'kind': kind, 'items': rows[:lim], 'has_more': len(rows) > lim}
    return {'status': 'SERVICE_ERROR', 'message': 'Loại tra cứu cho thuê không hợp lệ.'}


def build_rental_order_values_and_preview(
    service,
    *,
    opportunity_id: int,
    partner_id: int,
    pricelist_id: int,
    rental_start: str,
    rental_return: str,
    lines: list[dict[str, Any]],
) -> dict[str, Any]:
    """Validate all rental fields and compute authoritative pricing/taxes via Odoo sale.order.onchange (read-only)."""
    cap = verify_rental_capability(service)
    if not cap.get('available'):
        raise RentalUnavailableError(cap['reason'])
    start_dt, start_str = normalize_odoo_utc_dt(rental_start)
    end_dt, end_str = normalize_odoo_utc_dt(rental_return)
    if end_dt <= start_dt:
        raise RentalUnavailableError('Thời điểm kết thúc cho thuê phải sau thời điểm bắt đầu.')
    if not isinstance(lines, list) or not lines:
        raise RentalUnavailableError('Cần ít nhất một sản phẩm cho thuê.')

    service.access('sale.order', 'create')
    lead = service.record('crm.lead', opportunity_id, ['id', 'name', 'type', 'partner_id', 'stage_id', 'active'], track=False)
    if lead.get('type') != 'opportunity':
        raise RentalUnavailableError('Chỉ tạo báo giá cho thuê từ cơ hội, không áp dụng trực tiếp cho lead.')
    partner = service.record('res.partner', partner_id, ['id', 'display_name', 'name'], track=False)
    pricelist = service.record('product.pricelist', pricelist_id, ['id', 'name', 'display_name', 'currency_id'], track=False)

    order_line_cmds: list[Any] = []
    line_meta: list[dict[str, Any]] = []
    for raw_ln in lines:
        pid = int(raw_ln.get('product_id') or 0)
        qty = raw_ln.get('quantity')
        if pid <= 0 or type(qty) not in (int, float) or qty <= 0 or int(qty) != qty:
            raise RentalUnavailableError('Sản phẩm hoặc số lượng cho thuê không hợp lệ (cần số nguyên dương).')
        prod = service.record('product.product', pid, ['id', 'display_name', 'name', 'rent_ok', 'uom_id', 'taxes_id'], track=False)
        if prod.get('rent_ok') is not True:
            raise RentalUnavailableError(f"Sản phẩm “{prod.get('display_name') or prod.get('name')}” không bật cờ Cho thuê trên Odoo.")
        line_vals: dict[str, Any] = {'product_id': prod['id'], 'product_uom_qty': int(qty)}
        if raw_ln.get('price_unit') is not None:
            pu = float(raw_ln['price_unit'])
            if pu < 0:
                raise RentalUnavailableError('Đơn giá cho thuê không được âm.')
            line_vals['price_unit'] = pu
        if prod.get('taxes_id'):
            line_vals['tax_ids'] = [(6, 0, list(prod['taxes_id']))]
        order_line_cmds.append((0, 0, line_vals))
        line_meta.append({
            'product_id': prod['id'],
            'product_name': prod.get('display_name') or prod.get('name'),
            'quantity': int(qty),
            'uom_name': _pair_label(prod.get('uom_id')) or '',
            'manual_price_unit': raw_ln.get('price_unit'),
        })

    # Compute duration (fallback only when Odoo onchange doesn't populate duration_days)
    seconds = (end_dt - start_dt).total_seconds()
    computed_days = max(1, int((seconds + 86399) // 86400))

    order_vals: dict[str, Any] = {
        'partner_id': partner['id'],
        'opportunity_id': lead['id'],
        'pricelist_id': pricelist['id'],
        'is_rental_order': True,
        'rental_start_date': start_str,
        'rental_return_date': end_str,
        'company_id': service.company_id,
        'order_line': order_line_cmds,
    }

    # Authoritative Odoo tax/total calculation via read-only sale.order.onchange (ZERO writes!)
    amount_untaxed = None
    amount_tax = None
    amount_total = None
    duration_days = computed_days
    preview_lines: list[dict[str, Any]] = []
    try:
        oc = _call(
            service, 'sale.order', 'onchange',
            [[], order_vals, [], {
                'partner_id': {}, 'pricelist_id': {}, 'is_rental_order': {},
                'rental_start_date': {}, 'rental_return_date': {}, 'duration_days': {},
                'amount_untaxed': {}, 'amount_tax': {}, 'amount_total': {},
                'currency_id': {},
                'order_line': {'fields': {'product_id': {}, 'name': {}, 'product_uom_qty': {}, 'price_unit': {}, 'price_subtotal': {}, 'price_total': {}, 'tax_ids': {}}},
            }],
            {'context': {'default_is_rental_order': True}},
        ) or {}
        oc_vals = oc.get('value') or {}
        if oc_vals.get('duration_days'):
            duration_days = int(oc_vals['duration_days'])
        if oc_vals.get('amount_untaxed') is not None:
            amount_untaxed = float(oc_vals['amount_untaxed'])
        if oc_vals.get('amount_tax') is not None:
            amount_tax = float(oc_vals['amount_tax'])
        if oc_vals.get('amount_total') is not None:
            amount_total = float(oc_vals['amount_total'])
        oc_lines = oc_vals.get('order_line') or []
        for idx, meta_ln in enumerate(line_meta):
            oc_ln = oc_lines[idx][2] if idx < len(oc_lines) and isinstance(oc_lines[idx], (list, tuple)) and len(oc_lines[idx]) >= 3 and isinstance(oc_lines[idx][2], dict) else {}
            pu = meta_ln['manual_price_unit'] if meta_ln['manual_price_unit'] is not None else oc_ln.get('price_unit')
            preview_lines.append({
                **meta_ln,
                'price_unit': float(pu) if pu is not None else None,
                'price_subtotal': float(oc_ln['price_subtotal']) if oc_ln.get('price_subtotal') is not None else None,
                'price_total': float(oc_ln['price_total']) if oc_ln.get('price_total') is not None else None,
            })
    except OdooError as exc:
        raise RentalUnavailableError(f'Chưa tính được giá thuê từ Odoo: {exc}') from exc

    if amount_total is None or any(ln.get('price_unit') is None for ln in preview_lines):
        raise RentalUnavailableError('Chưa nhận được đầy đủ đơn giá hoặc tổng tiền cho thuê từ Odoo.')

    # Inject explicit manual price_unit into create cmds cleanly
    for idx, meta_ln in enumerate(line_meta):
        if meta_ln['manual_price_unit'] is not None:
            order_line_cmds[idx][2]['price_unit'] = float(meta_ln['manual_price_unit'])
        elif preview_lines[idx].get('price_unit') is not None:
            order_line_cmds[idx][2]['price_unit'] = float(preview_lines[idx]['price_unit'])

    return {
        'create_values': order_vals,
        'preview': {
            'is_rental_order': True,
            'opportunity_id': lead['id'],
            'opportunity_name': lead.get('name'),
            'partner_id': partner['id'],
            'partner_name': partner.get('display_name') or partner.get('name'),
            'pricelist_id': pricelist['id'],
            'pricelist_name': pricelist.get('display_name') or pricelist.get('name'),
            'currency': _pair_label(pricelist.get('currency_id')) or 'VND',
            'rental_start_date': start_str,
            'rental_return_date': end_str,
            'duration_days': duration_days,
            'lines': preview_lines,
            'amount_untaxed': amount_untaxed,
            'amount_tax': amount_tax,
            'amount_total': amount_total,
        },
    }

"""Regression tests for Gateway quotation pagination, Default/Mặc định matching, and unsaved onchange preview."""
from unittest.mock import MagicMock

import pytest

from app.quotations.service import QuotationService


def _make_service(rpc_handler):
    client = MagicMock()
    client.execute.side_effect = rpc_handler
    svc = QuotationService(client, uid=19, secret='sec')
    return svc


def _base_schema(model):
    if model == 'sale.order':
        return {
            'partner_id': {'type': 'many2one', 'relation': 'res.partner'},
            'pricelist_id': {'type': 'many2one', 'relation': 'product.pricelist'},
            'payment_term_id': {'type': 'many2one', 'relation': 'account.payment.term'},
            'validity_date': {'type': 'date'},
            'currency_id': {'type': 'many2one', 'relation': 'res.currency'},
            'fiscal_position_id': {'type': 'many2one', 'relation': 'account.fiscal.position'},
            'company_id': {'type': 'many2one', 'relation': 'res.company'},
            'user_id': {'type': 'many2one', 'relation': 'res.users'},
            'amount_untaxed': {'type': 'monetary', 'readonly': True},
            'amount_tax': {'type': 'monetary', 'readonly': True},
            'amount_total': {'type': 'monetary', 'readonly': True},
            'order_line': {'type': 'one2many', 'relation': 'sale.order.line'},
        }
    if model == 'sale.order.line':
        return {
            'product_id': {'type': 'many2one', 'relation': 'product.product'},
            'name': {'type': 'text'},
            'product_uom_qty': {'type': 'float'},
            'product_uom_id': {'type': 'many2one', 'relation': 'uom.uom'},
            'price_unit': {'type': 'float', 'readonly': False},
            'tax_ids': {'type': 'many2many', 'relation': 'account.tax'},
            'discount': {'type': 'float'},
            'price_subtotal': {'type': 'monetary', 'readonly': True},
            'price_tax': {'type': 'monetary', 'readonly': True},
            'price_total': {'type': 'monetary', 'readonly': True},
        }
    if model == 'product.pricelist':
        return {
            'id': {'type': 'integer'},
            'name': {'type': 'char'},
            'display_name': {'type': 'char'},
            'currency_id': {'type': 'many2one', 'relation': 'res.currency'},
            'company_id': {'type': 'many2one', 'relation': 'res.company'},
        }
    if model == 'res.partner':
        return {'id': {'type': 'integer'}, 'name': {'type': 'char'}, 'display_name': {'type': 'char'},
                'property_product_pricelist': {'type': 'many2one'}, 'property_payment_term_id': {'type': 'many2one'},
                'property_account_position_id': {'type': 'many2one'}}
    if model == 'product.product':
        return {'id': {'type': 'integer'}, 'name': {'type': 'char'}, 'display_name': {'type': 'char'},
                'uom_id': {'type': 'many2one'}, 'taxes_id': {'type': 'many2many'},
                'sale_ok': {'type': 'boolean'}, 'list_price': {'type': 'float'}, 'currency_id': {'type': 'many2one'}}
    if model == 'uom.uom':
        return {'id': {'type': 'integer'}, 'display_name': {'type': 'char'}, 'category_id': {'type': 'many2one'}}
    if model == 'account.tax':
        return {'id': {'type': 'integer'}, 'display_name': {'type': 'char'}, 'type_tax_use': {'type': 'selection'}}
    if model == 'account.payment.term':
        return {'id': {'type': 'integer'}, 'name': {'type': 'char'}, 'display_name': {'type': 'char'}}
    if model == 'res.currency':
        return {'id': {'type': 'integer'}, 'name': {'type': 'char'}, 'display_name': {'type': 'char'}}
    if model == 'res.company':
        return {'id': {'type': 'integer'}, 'currency_id': {'type': 'many2one'}}
    return {'id': {'type': 'integer'}, 'name': {'type': 'char'}, 'display_name': {'type': 'char'}}


def test_lookup_pricelists_supports_pagination_and_has_more():
    all_pls = [{'id': i, 'name': f'Bảng giá {i}', 'display_name': f'Bảng giá {i} (VND)', 'company_id': [1, 'C']}
               for i in range(1, 13)]

    def rpc(uid, secret, model, method, args, kwargs=None):
        kwargs = kwargs or {}
        if model == 'res.users' and method == 'read':
            return [{'id': 19, 'company_id': [1, 'C'], 'company_ids': [1], 'lang': 'vi_VN'}]
        if method == 'fields_get':
            return _base_schema(model)
        if model == 'product.pricelist' and method == 'search_count':
            return len(all_pls)
        if model == 'product.pricelist' and method == 'search_read':
            off = kwargs.get('offset', 0)
            lim = kwargs.get('limit', 10)
            return all_pls[off:off + lim]
        return []

    svc = _make_service(rpc)
    page1 = svc.lookup('pricelists', '', company_id=1, limit=5, offset=0)
    assert len(page1['items']) == 5
    assert page1['has_more'] is True
    assert page1['next_offset'] == 5
    assert page1['total_candidates'] == 12

    page3 = svc.lookup('pricelists', '', company_id=1, limit=5, offset=10)
    assert [r['id'] for r in page3['items']] == [11, 12]
    assert page3['has_more'] is False
    assert page3['next_offset'] is None


def test_lookup_pricelists_matches_mac_dinh_against_default():
    pls = [
        {'id': 1, 'name': 'Default', 'display_name': 'Default (VND)', 'currency_id': [23, 'VND'], 'company_id': [1, 'C']},
        {'id': 2, 'name': 'Giá cho KH bệnh viện', 'display_name': 'Giá cho KH bệnh viện (VND)', 'currency_id': [23, 'VND'], 'company_id': [1, 'C']},
    ]

    def rpc(uid, secret, model, method, args, kwargs=None):
        if model == 'res.users' and method == 'read':
            return [{'id': 19, 'company_id': [1, 'C'], 'company_ids': [1], 'lang': 'vi_VN'}]
        if method == 'fields_get':
            return _base_schema(model)
        if model == 'product.pricelist' and method == 'search_read':
            return pls if (args and args[0] and not any(isinstance(t, tuple) and t[0] in ('name', 'display_name') for t in args[0])) else []
        if model == 'product.pricelist' and method == 'search_count':
            return len(pls)
        return []

    svc = _make_service(rpc)
    res = svc.lookup('pricelists', 'Mặc định', company_id=1)
    assert [r['id'] for r in res['items']] == [1]
    assert res['exact_match_unique'] is True


def test_preview_form_uses_odoo_onchange_without_writing_or_fabricating():
    def rpc(uid, secret, model, method, args, kwargs=None):
        if model == 'res.users' and method == 'read':
            return [{'id': 19, 'name': 'Giang', 'company_id': [1, 'C'], 'company_ids': [1], 'lang': 'vi_VN'}]
        if method == 'fields_get':
            return _base_schema(model)
        if method == 'check_access_rights':
            return True
        if model == 'res.partner' and method == 'search_read':
            return [{'id': 11, 'display_name': 'ABC', 'property_product_pricelist': [2, 'BV'],
                     'property_payment_term_id': [7, '30 ngày'], 'property_account_position_id': False}]
        if model == 'product.pricelist' and method == 'search_read':
            return [{'id': 3, 'display_name': 'Thương mại (VND)', 'currency_id': [23, 'VND']}]
        if model == 'product.product' and method == 'search_read':
            pid = args[0][-1][2] if args and args[0] else 101
            return [{'id': pid, 'display_name': 'X200' if pid == 101 else 'Ghế nhựa',
                     'uom_id': [1, 'Cái'], 'taxes_id': [16], 'sale_ok': True,
                     'list_price': 1.0, 'currency_id': [23, 'VND']}]
        if model == 'uom.uom' and method == 'search_read':
            return [{'id': 1, 'display_name': 'Cái', 'category_id': [1, 'Unit']}]
        if model == 'account.tax' and method == 'search_read':
            return [{'id': 16, 'display_name': 'VAT 8%'}]
        if model == 'account.payment.term' and method == 'search_read':
            return [{'id': 7, 'display_name': '30 ngày'}]
        if model == 'res.currency' and method == 'search_read':
            return [{'id': 23, 'display_name': 'VND', 'name': 'VND'}]
        if model == 'sale.order' and method == 'default_get':
            return {'validity_date': '2027-01-23', 'payment_term_id': 7}
        if model == 'sale.order.line' and method == 'onchange':
            form = args[1]
            assert form['order_id']['pricelist_id'] == 3
            if form['product_id'] == 101:
                return {'value': {'name': 'X200', 'product_uom_id': 1, 'price_unit': 9_000_000.0,
                                  'tax_ids': [[4, 16, {'id': 16}]], 'price_subtotal': 9_000_000.0,
                                  'price_tax': 720_000.0, 'price_total': 9_720_000.0}}
            return {'value': {'name': 'Ghế nhựa', 'product_uom_id': 1, 'price_unit': 200_000.0,
                              'tax_ids': [[4, 16, {'id': 16}]], 'price_subtotal': 2_000_000.0,
                              'price_tax': 160_000.0, 'price_total': 2_160_000.0}}
        if model == 'sale.order' and method == 'onchange':
            return {'value': {'validity_date': '2027-01-23', 'payment_term_id': 7,
                              'currency_id': 23, 'amount_untaxed': 11_000_000.0,
                              'amount_tax': 880_000.0, 'amount_total': 11_880_000.0}}
        if method in ('create', 'write', 'unlink'):
            raise AssertionError(f'preview_form must never write to Odoo: {model}.{method}')
        return []

    svc = _make_service(rpc)
    res = svc.preview_form({
        'company_id': 1,
        'partner_id': 11,
        'pricelist_id': 3,
        'lines': [
            {'product_id': 101, 'quantity': 1},
            {'product_id': 102, 'quantity': 10},
        ],
    })
    assert res['status'] == 'ready'
    assert res['validity_date'] == '2027-01-23'
    assert res['payment_term_id'] == 7
    assert res['amount_untaxed'] == 11_000_000.0
    assert res['amount_tax'] == 880_000.0
    assert res['amount_total'] == 11_880_000.0
    assert res['lines'][0]['price_unit'] == 9_000_000.0
    assert res['lines'][0]['price_source'] == 'odoo_pricelist'
    assert res['lines'][0]['tax_labels'] == ['VAT 8%']
    assert res['lines'][1]['price_unit'] == 200_000.0
    assert res['can_edit_price_unit'] is True
    assert res['preview_digest']


def test_preview_form_never_substitutes_list_price_when_onchange_omits_price():
    def rpc(uid, secret, model, method, args, kwargs=None):
        if model == 'res.users' and method == 'read':
            return [{'id': 19, 'name': 'Giang', 'company_id': [1, 'C'], 'company_ids': [1], 'lang': 'vi_VN'}]
        if method == 'fields_get':
            return _base_schema(model)
        if method == 'check_access_rights':
            return True
        if model == 'res.partner' and method == 'search_read':
            return [{'id': 11, 'display_name': 'ABC'}]
        if model == 'product.pricelist' and method == 'search_read':
            return [{'id': 3, 'display_name': 'TM (VND)', 'currency_id': [23, 'VND']}]
        if model == 'product.product' and method == 'search_read':
            return [{'id': 101, 'display_name': 'X200', 'uom_id': [1, 'Cái'], 'taxes_id': [16],
                     'sale_ok': True, 'list_price': 7_777_777.0, 'currency_id': [23, 'VND']}]
        if model == 'uom.uom' and method == 'search_read':
            return [{'id': 1, 'display_name': 'Cái', 'category_id': [1, 'Unit']}]
        if model == 'res.currency' and method == 'search_read':
            return [{'id': 23, 'display_name': 'VND', 'name': 'VND'}]
        if model == 'sale.order.line' and method == 'onchange':
            return {'value': {'name': 'X200', 'product_uom_id': 1}}
        if model == 'sale.order' and method == 'onchange':
            return {'value': {}}
        return []

    svc = _make_service(rpc)
    res = svc.preview_form({
        'company_id': 1,
        'partner_id': 11,
        'pricelist_id': 3,
        'lines': [{'product_id': 101, 'quantity': 1}],
    })
    assert res['status'] == 'pricing_incomplete'
    assert res['pricing_incomplete'] is True
    assert res['lines'][0]['price_unit'] is None
    assert 0 in res['uncomputed_lines']
    assert res['preview_digest'] is None


def test_preview_form_accepts_explicit_zero_price_and_rejects_missing_totals():
    def rpc_zero(uid, secret, model, method, args, kwargs=None):
        if model == 'res.users' and method == 'read':
            return [{'id': 19, 'name': 'Giang', 'company_id': [1, 'C'], 'company_ids': [1], 'lang': 'vi_VN'}]
        if method == 'fields_get':
            return _base_schema(model)
        if method == 'check_access_rights':
            return True
        if model == 'res.partner' and method == 'search_read':
            return [{'id': 11, 'display_name': 'ABC'}]
        if model == 'product.pricelist' and method == 'search_read':
            return [{'id': 2, 'display_name': 'BV (VND)', 'currency_id': [23, 'VND']}]
        if model == 'product.product' and method == 'search_read':
            return [{'id': 101, 'display_name': 'Phụ kiện', 'uom_id': [1, 'Cái'], 'taxes_id': [16],
                     'sale_ok': True, 'list_price': 50_000.0, 'currency_id': [23, 'VND']}]
        if model == 'uom.uom' and method == 'search_read':
            return [{'id': 1, 'display_name': 'Cái', 'category_id': [1, 'Unit']}]
        if model == 'account.tax' and method == 'search_read':
            return [{'id': 16, 'display_name': '8%'}]
        if model == 'res.currency' and method == 'search_read':
            return [{'id': 23, 'display_name': 'VND', 'name': 'VND'}]
        if model == 'sale.order.line' and method == 'onchange':
            return {'value': {'name': 'Phụ kiện', 'product_uom_id': 1, 'price_unit': 0.0,
                              'tax_ids': [[4, 16, {'id': 16}]], 'price_subtotal': 0.0,
                              'price_tax': 0.0, 'price_total': 0.0}}
        if model == 'sale.order' and method == 'onchange':
            return {'value': {'currency_id': 23, 'amount_untaxed': 0.0, 'amount_tax': 0.0, 'amount_total': 0.0}}
        return []

    svc_zero = _make_service(rpc_zero)
    res_zero = svc_zero.preview_form({'company_id': 1, 'partner_id': 11, 'pricelist_id': 2, 'lines': [{'product_id': 101, 'quantity': 1}]})
    assert res_zero['status'] == 'ready'
    assert res_zero['pricing_incomplete'] is False
    assert res_zero['lines'][0]['price_unit'] == 0.0
    assert res_zero['amount_total'] == 0.0
    assert res_zero['preview_digest']

    def rpc_missing_totals(uid, secret, model, method, args, kwargs=None):
        if model == 'sale.order' and method == 'onchange':
            return {'value': {'currency_id': 23}}
        return rpc_zero(uid, secret, model, method, args, kwargs)

    svc_bad = _make_service(rpc_missing_totals)
    res_bad = svc_bad.preview_form({'company_id': 1, 'partner_id': 11, 'pricelist_id': 2, 'lines': [{'product_id': 101, 'quantity': 1}]})
    assert res_bad['status'] == 'pricing_incomplete'
    assert res_bad['pricing_incomplete'] is True
    assert 'amount_total' in res_bad['missing_fields']
    assert res_bad['preview_digest'] is None


def test_zero_price_inline_buttons_allowed_by_gateway_telegram_validator():
    from app.telegram.client import normalize_agent_response
    tok = 'a' * 24
    normalized = normalize_agent_response({
        'messages': ['Bạn muốn đặt đơn giá 0 đồng cho 1 bộ phụ kiện ở dòng 2?'],
        'inline_buttons': {
            '0': [[
                {'text': 'Áp dụng 0 đồng', 'callback_data': f'qzok:{tok}'},
                {'text': 'Nhập lại giá', 'callback_data': f'qzno:{tok}'},
            ]],
        },
    })
    assert normalized['inline_buttons']['0'][0][0]['text'] == 'Áp dụng 0 đồng'
    assert normalized['inline_buttons']['0'][0][1]['callback_data'] == f'qzno:{tok}'

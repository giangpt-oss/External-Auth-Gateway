"""Optional quotation fields never infer IDs or write in these tests."""
from unittest.mock import Mock

import pytest

from app.odoo.client import OdooAccessError
from app.quotations.optional import OPTIONAL_FIELDS
from app.quotations.service import QuotationService, QuotationValidationError


def fixture_service(monkeypatch):
    service = QuotationService(None, 29, 'fixture')
    monkeypatch.setattr(service, '_companies', lambda company_id=None: (3, [3]))
    def schema(model):
        if model == 'sale.order':
            return {field: {'type': kind, 'relation': relation, 'readonly': False,
                    'selection': [('3 tháng', '3 tháng'), ('12 tháng', '12 tháng')]
                    if field == 'x_studio_thoi_gian_bao_tri' else
                    [('direct', 'Càng sớm càng tốt'), ('one', 'Khi tất cả sản phẩm đã sẵn sàng')]
                    if field == 'picking_policy' else []}
                    for field, (_, kind, relation) in OPTIONAL_FIELDS.items()}
        return {'id': {}, 'display_name': {}, 'name': {}, 'company_id': {}, 'active': {}}
    monkeypatch.setattr(service, '_schema', schema)
    monkeypatch.setattr(service, '_rpc', Mock(side_effect=lambda model, method, args, *a, **kw:
        True if method == 'check_access_rights' else [{'id': 8, 'display_name': 'Được phép'}]))
    return service


def test_all_nineteen_fields_match_live_verified_technical_types(monkeypatch):
    service = fixture_service(monkeypatch)
    assert len(OPTIONAL_FIELDS) == 19
    for field, (label, kind, relation) in OPTIONAL_FIELDS.items():
        spec = service.optional_spec(field, 3)
        assert spec['available'] is True
        assert (spec['label'], spec['type'], spec['relation']) == (label, kind, relation)


def test_boolean_false_selection_datetime_and_missing_field(monkeypatch):
    service = fixture_service(monkeypatch)
    result = service.optional_values({'require_signature': False, 'require_payment': True,
        'x_studio_thoi_gian_bao_tri': '12 tháng', 'picking_policy': 'one',
        'commitment_date': '2026-12-20 07:30:00'}, 3)
    assert result['require_signature'] is False and result['require_payment'] is True
    assert result['commitment_date'] == '2026-12-20 07:30:00'
    with pytest.raises(QuotationValidationError):
        service.optional_values({'x_studio_thoi_gian_bao_tri': '24 tháng'}, 3)
    with pytest.raises(QuotationValidationError):
        service.optional_values({'require_signature': None}, 3)
    service._schema = lambda model: {} if model == 'sale.order' else {'id': {}}
    assert service.optional_spec('require_signature', 3)['available'] is False
    with pytest.raises(QuotationValidationError):
        service.optional_values({'require_signature': True}, 3)


def test_relation_id_must_be_visible_in_selected_company(monkeypatch):
    service = fixture_service(monkeypatch)
    calls = []
    def rpc(model, method, args, *a, **kw):
        if method == 'check_access_rights':
            return True
        calls.append((model, args[0]))
        return [] if args[0][-1] == ('id', '=', 99) else [{'id': 8, 'display_name': 'Được phép'}]
    service._rpc = rpc
    assert service.optional_values({'team_id': 8, 'tag_ids': [8]}, 3) == {
        'team_id': 8, 'tag_ids': [[6, 0, [8]]]}
    assert ('company_id', '=', 3) in calls[0][1]
    with pytest.raises(OdooAccessError):
        service.optional_values({'team_id': 99}, 3)
    with pytest.raises(QuotationValidationError):
        service.optional_values({'tag_ids': [8, 8]}, 3)
    with pytest.raises(QuotationValidationError):
        service.optional_values({'incoterm_location': 'Hà Nội'}, 3)


def test_optional_catalog_uses_sale_company_and_never_guesses_id(monkeypatch):
    service = fixture_service(monkeypatch)
    observed = []
    def rpc(model, method, args, *a, **kw):
        if method == 'check_access_rights':
            return True
        observed.append((model, args[0], kw.get('context')))
        return [{'id': 52, 'name': 'Miền Nam', 'display_name': 'Miền Nam'}]
    service._rpc = rpc
    result = service.optional_candidates('team_id', 'Miền Nam', 3)
    assert result['items'][0]['id'] == 52 and result['exact_match_unique'] is True
    assert ('company_id', '=', 3) in observed[0][1]
    assert observed[0][2]['lang'] == 'vi_VN'


def test_optional_defaults_are_read_only_and_validated(monkeypatch):
    service = fixture_service(monkeypatch)
    calls = []
    def rpc(model, method, args, *a, **kw):
        calls.append((model, method))
        if method == 'fields_get':
            return {}
        if method == 'default_get':
            return {'team_id': 8, 'warehouse_id': False,
                    'require_signature': True, 'require_payment': False,
                    'picking_policy': 'direct', 'tag_ids': [[6, 0, [8]]]}
        if method == 'check_access_rights':
            return True
        return [{'id': 8, 'display_name': 'Được phép'}]
    service._rpc = rpc
    result = service.optional_defaults(3)
    assert result['items']['team_id'] == {'value': 8, 'label': 'Được phép', 'source': 'default'}
    assert result['items']['require_payment'] == {'value': False, 'label': False, 'source': 'default'}
    assert result['items']['picking_policy']['label'] == 'Càng sớm càng tốt'
    assert 'warehouse_id' not in result['items']
    assert result['items']['tag_ids'] == {'value': [8], 'label': 'Được phép', 'source': 'default'}
    assert all(method not in ('create', 'write') for _, method in calls)
    assert 'team_id' not in service.optional_defaults(3, selected_user_id=27)['items']


def test_explicit_optional_clear_is_preserved_in_create_values(monkeypatch):
    service = fixture_service(monkeypatch)
    assert service.optional_values({'team_id': False, 'tag_ids': [],
                                    'client_order_ref': False}, 3) == {
        'team_id': False, 'tag_ids': [[6, 0, []]], 'client_order_ref': False}


def test_optional_defaults_use_company_settings_and_draft_context_without_create(monkeypatch):
    service = fixture_service(monkeypatch)
    base_schema = service._schema
    def schema(model):
        if model == 'res.company':
            return {'id': {}, 'portal_confirmation_sign': {'type': 'boolean'},
                    'portal_confirmation_pay': {'type': 'boolean'}}
        if model == 'res.users':
            return {'id': {}, 'name': {}, 'sale_team_id': {}, 'property_warehouse_id': {},
                    'company_ids': {}, 'share': {}}
        if model == 'res.partner':
            return {'id': {}, 'property_account_position_id': {}}
        return base_schema(model)
    service._schema = schema
    calls = []
    user_defaults = {'sale_team_id': False, 'property_warehouse_id': False}
    def rpc(model, method, args, *a, **kw):
        calls.append((model, method, kw.get('context')))
        if method == 'fields_get':
            return {}
        if method == 'check_access_rights':
            return True
        if method == 'default_get':
            return {'picking_policy': 'direct'}
        if model == 'res.users' and method == 'read':
            return [{'id': 29, **user_defaults}]
        if model == 'res.company':
            return [{'id': 3, 'portal_confirmation_sign': True,
                     'portal_confirmation_pay': False}]
        if model == 'res.partner':
            return [{'id': 11, 'property_account_position_id': False}]
        if model == 'res.users':
            return [{'id': 29, 'name': 'Sale'}]
        return [{'id': 8, 'display_name': 'Allowed'}]
    service._rpc = rpc
    result = service.optional_defaults(3, 29, 11, 5, 6)
    assert result['items']['require_signature'] == {'value': True, 'label': True, 'source': 'default'}
    assert result['items']['require_payment'] == {'value': False, 'label': False, 'source': 'default'}
    assert 'team_id' not in result['items'] and 'warehouse_id' not in result['items']
    default_context = next(ctx for model, method, ctx in calls if model == 'sale.order' and method == 'default_get')
    assert default_context == {'default_company_id': 3, 'default_user_id': 29,
        'default_partner_id': 11, 'default_pricelist_id': 5,
        'default_payment_term_id': 6}
    assert all(method not in ('create', 'write') for _, method, _ in calls)
    user_defaults.update(sale_team_id=[8, 'Team'], property_warehouse_id=[10, 'Warehouse'])
    with_user_defaults = service.optional_defaults(3, 29, 11, 5, 6)
    assert with_user_defaults['items']['team_id']['value'] == 8
    assert with_user_defaults['items']['warehouse_id']['value'] == 10


def test_computed_form_defaults_use_unsaved_onchange_and_selected_sale(monkeypatch):
    service = fixture_service(monkeypatch)
    monkeypatch.setattr(service, 'salesperson', lambda selected_user_id=None, company_id=None:
                        {'id': selected_user_id or 29, 'name': 'Sale'})
    monkeypatch.setattr(service, '_record', lambda model, record_id, company_id, fields=None:
                        {'id': record_id, 'display_name': {8: 'Team from Odoo',
                                                        10: 'Warehouse from Odoo'}.get(record_id, 'Record')})
    calls = []

    def rpc(model, method, args, *a, **kw):
        calls.append((model, method, args, kw))
        if method == 'default_get':
            return {'picking_policy': 'direct'}
        if method == 'fields_get':
            return {'team_id': {'depends': ['user_id']},
                    'warehouse_id': {'depends': ['user_id', 'company_id']}}
        if method == 'onchange':
            assert args[0] == []
            assert args[1]['user_id'] == 27
            assert args[1]['team_id'] is False and args[1]['warehouse_id'] is False
            assert args[2] == ['company_id', 'user_id', 'partner_id',
                               'pricelist_id', 'payment_term_id']
            return {'value': {'team_id': 8, 'warehouse_id': 10}}
        if method == 'check_access_rights':
            return True
        if model == 'res.users':
            return [{'id': 27, 'sale_team_id': False, 'property_warehouse_id': False}]
        if model == 'res.company':
            return [{'id': 3}]
        if model in ('crm.team', 'stock.warehouse') and method == 'search_read':
            record_id = args[0][-1][2]
            return [{'id': record_id, 'display_name': {8: 'Team from Odoo',
                                                       10: 'Warehouse from Odoo'}[record_id]}]
        return []

    service._rpc = rpc
    result = service.optional_defaults(3, 27, 11, 5, 6)
    assert result['items']['team_id']['value'] == 8
    assert result['items']['team_id']['label'] == 'Team from Odoo'
    assert result['items']['warehouse_id']['value'] == 10
    assert result['items']['warehouse_id']['label'] == 'Warehouse from Odoo'
    assert all(method not in ('create', 'write') for _, method, _, _ in calls)

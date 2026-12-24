"""Regression coverage at the quotation RPC boundary; never contact live Odoo."""
import copy
import json
from contextlib import contextmanager
from types import SimpleNamespace

import pytest
from fastapi import HTTPException
from sqlalchemy.orm import sessionmaker

from app.db import create_sqlite_engine
from app.models import Base
from app.quotations import jobs, routes
from app.quotations.service import QuotationService, QuotationValidationError
from app.odoo.client import OdooAccessError
from app.reporting.schemas import TelegramScope


class QuotationFixture(QuotationService):
    def __init__(self, *args):
        super().__init__(None, 1, 'fixture')
        self.calls = []

    def _companies(self, company_id=None):
        return 1, [1]

    def _check_create(self):
        pass

    def _schema(self, model):
        fields = {
            'sale.order': {'company_id': 'many2one', 'partner_id': 'many2one', 'currency_id': 'many2one', 'origin': 'char', 'user_id': 'many2one'},
            'sale.order.line': {'product_id': 'many2one', 'name': 'char', 'product_uom_qty': 'float', 'product_uom_id': 'many2one', 'price_unit': 'float', 'tax_id': 'many2many', 'customer_lead': 'float'},
            'res.users': {'id': 'integer', 'name': 'char', 'display_name': 'char', 'company_ids': 'many2many', 'active': 'boolean', 'share': 'boolean'},
        }[model]
        relations = {'product_id': 'product.product', 'company_id': 'res.company', 'partner_id': 'res.partner', 'currency_id': 'res.currency', 'product_uom_id': 'uom.uom', 'user_id': 'res.users'}
        return {name: {'type': kind, 'required': name == 'customer_lead', 'readonly': False, 'string': name, 'relation': relations.get(name)} for name, kind in fields.items()}

    def _rpc(self, model, method, args, company_id=None, **kwargs):
        self.calls.append((model, method, copy.deepcopy(args)))
        if method == 'default_get':
            return {}
        if method == 'check_access_rights':
            return True
        if method == 'search_read' and model == 'res.users':
            selected = next(value for field, _op, value in args[0] if field == 'id')
            return [{'id': selected, 'name': 'Sale', 'display_name': 'Sale'}] if selected == self.uid else []
        if method == 'address_get':
            return {'invoice': 1, 'delivery': 1}
        if method == 'create' and model == 'sale.order':
            return 99
        raise AssertionError((model, method))

    def _record(self, model, record_id, company_id, fields=None):
        return {'res.partner': {'id': record_id, 'display_name': 'Customer'},
                'res.company': {'id': record_id, 'currency_id': [1, 'VND']},
                'product.product': {'id': record_id, 'display_name': 'Product', 'uom_id': [3, 'Unit'], 'sale_ok': True, 'list_price': 100},
                'uom.uom': {'id': record_id, 'category_id': [1, 'Unit']}}.get(model, {'id': record_id})

    def _readback(self, order_id, company_id):
        values = next(args[0] for model, method, args in self.calls if method == 'create')
        return {'id': order_id, 'state': 'draft', 'partner_id': [values['partner_id'], 'Customer'], 'company_id': [company_id, 'Company'],
                'user_id': [values['user_id'], 'Sale'],
                'lines': [dict(values['order_line'][0][2], product_id=[2, 'Product'], product_uom_id=[3, 'Unit'], tax_id=[])]}


@pytest.fixture
def payload():
    return {'partner_id': 1, 'lines': [{'product_id': 2, 'quantity': 1, 'price_unit': 100, 'price_confirmed': True, 'tax_ids': [], 'customer_lead': 10}]}


def test_pricelist_must_be_chosen_even_if_odoo_has_a_default(payload):
    class WithPricelist(QuotationFixture):
        def _schema(self, model):
            schema = super()._schema(model)
            if model == 'sale.order':
                schema['pricelist_id'] = {'type': 'many2one', 'required': False, 'relation': 'product.pricelist'}
            return schema
    result = WithPricelist().prepare(payload)
    assert result['status'] == 'needs_information'
    assert 'pricelist_id' in result['missing_fields']


def test_selected_pricelist_is_passed_to_odoo_to_compute_price(payload):
    class WithPricelist(QuotationFixture):
        def _schema(self, model):
            schema = super()._schema(model)
            if model == 'sale.order':
                schema['pricelist_id'] = {'type': 'many2one', 'required': False, 'relation': 'product.pricelist'}
            return schema
        def _record(self, model, record_id, company_id, fields=None):
            if model == 'product.pricelist':
                return {'id': record_id, 'display_name': 'Bảng giá bệnh viện', 'currency_id': [1, 'VND']}
            return super()._record(model, record_id, company_id, fields)
    payload['pricelist_id'] = 7
    payload['lines'][0].pop('price_unit')
    payload['lines'][0].pop('price_confirmed')
    result = WithPricelist().prepare(payload)
    assert result['status'] == 'ready'
    assert result['values']['pricelist_id'] == 7
    assert 'price_unit' not in result['values']['order_line'][0][2]


@pytest.mark.parametrize('days', [0, 1, 10, 2.5])
def test_delivery_duration_is_supported_and_frozen(payload, days):
    service = QuotationFixture()
    payload['lines'][0]['customer_lead'] = days
    result = service.prepare(payload)
    assert result['status'] == 'ready'
    assert result['values']['order_line'][0][2]['customer_lead'] == days
    assert result['payload']['lines'][0]['customer_lead'] == days
    assert result['preview']['lines'][0]['customer_lead'] == days
    assert not result['metadata']['models']['sale.order.line']['unsupported_required_fields']
    assert all(method in {'default_get', 'address_get', 'check_access_rights', 'search_read'} for _, method, _ in service.calls)


@pytest.mark.parametrize('days', ['2026-11-03', '10 ngày', -1, True, float('nan'), float('inf')])
def test_calendar_or_invalid_duration_cannot_reach_create(payload, days):
    service = QuotationFixture()
    payload['lines'][0]['customer_lead'] = days
    with pytest.raises(QuotationValidationError):
        service.prepare(payload)
    assert not any(method == 'create' for _, method, _ in service.calls)


def test_computed_duration_is_not_a_required_user_input(payload):
    payload['lines'][0].pop('customer_lead')
    result = QuotationFixture().prepare(payload)
    assert result['status'] == 'ready'
    assert 'customer_lead' not in result['values']['order_line'][0][2]


def test_explicit_catalog_price_is_resolved_and_frozen(payload):
    payload['lines'][0].pop('price_unit')
    payload['lines'][0].pop('customer_lead')
    payload['lines'][0]['use_catalog_price'] = True
    result = QuotationFixture().prepare(payload)
    assert result['status'] == 'ready'
    assert result['payload']['lines'][0]['price_unit'] == 100
    assert result['payload']['lines'][0]['price_confirmed'] is True
    assert 'use_catalog_price' not in result['payload']['lines'][0]


def test_catalog_price_does_not_silently_convert_units(payload):
    payload['lines'][0]['use_catalog_price'] = True
    payload['lines'][0]['uom_id'] = 4
    with pytest.raises(QuotationValidationError, match='đơn vị'):
        QuotationFixture().prepare(payload)


def test_create_serializes_and_checks_duration(payload):
    service = QuotationFixture()
    result = service.create('op_fixture_123', payload)
    creates = [args for _, method, args in service.calls if method == 'create']
    assert len(creates) == 1
    assert creates[0][0]['order_line'][0][2]['customer_lead'] == 10
    assert result['verification'] == 'matched'


class SaleUserFixture(QuotationFixture):
    def __init__(self):
        super().__init__()
        self.uid = 29  # Odoo ID for the authenticated creator, not the Gateway ID.

    def _rpc(self, model, method, args, company_id=None, **kwargs):
        if model == 'res.users' and method == 'search_read':
            selected = next(value for field, _op, value in args[0] if field == 'id')
            self.calls.append((model, method, copy.deepcopy(args)))
            names = {29: 'Trúc', 27: 'Giang'}
            return [{'id': selected, 'name': names[selected], 'display_name': names[selected]}] if selected in names else []
        return super()._rpc(model, method, args, company_id, **kwargs)


def test_creator_sale_is_frozen_in_preview_create_and_readback(payload):
    service = SaleUserFixture()
    prepared = service.prepare(payload)
    assert prepared['payload']['optional_fields']['user_id'] == 29
    assert prepared['values']['user_id'] == 29
    assert any(field['name'] == 'user_id' and field['value'] == 'Trúc'
               for field in prepared['preview']['fields'])
    result = service.create('op_sale_creator', payload)
    created = next(args[0] for model, method, args in service.calls if model == 'sale.order' and method == 'create')
    assert created['user_id'] == 29
    assert result['verification'] == 'matched'


def test_explicit_valid_sale_is_preserved_and_invalid_sale_blocks_create(payload):
    service = SaleUserFixture()
    payload['optional_fields'] = {'user_id': 27}
    assert service.prepare(payload)['values']['user_id'] == 27
    assert service.create('op_sale_selected', payload)['verification'] == 'matched'
    created = next(args[0] for model, method, args in service.calls if model == 'sale.order' and method == 'create')
    assert created['user_id'] == 27
    invalid = SaleUserFixture()
    payload['optional_fields'] = {'user_id': 999}
    with pytest.raises(OdooAccessError, match='chọn lại'):
        invalid.create('op_sale_invalid', payload)
    assert not any(method == 'create' for _, method, _ in invalid.calls)
    payload['optional_fields'] = {'user_id': None}
    with pytest.raises(QuotationValidationError):
        invalid.prepare(payload)


def test_missing_creator_identity_and_mismatched_readback_are_not_silently_accepted(payload):
    missing = SaleUserFixture()
    missing.uid = None
    with pytest.raises(QuotationValidationError, match='Odoo user ID'):
        missing.create('op_sale_no_identity', payload)
    assert not any(method == 'create' for _, method, _ in missing.calls)

    class ChangedOnReadback(SaleUserFixture):
        def _readback(self, order_id, company_id):
            result = super()._readback(order_id, company_id)
            result['user_id'] = [27, 'Giang']
            return result
    result = ChangedOnReadback().create('op_sale_mismatch', payload)
    assert result['verification'] == 'check_required'
    assert 'user_id' in result['differences']


def test_odoo19_uses_tax_ids_in_create_and_readback(payload):
    class Odoo19(QuotationFixture):
        def _schema(self, model):
            schema = super()._schema(model)
            if model == 'sale.order.line':
                schema['tax_ids'] = schema.pop('tax_id')
            return schema

        def _readback(self, order_id, company_id):
            result = super()._readback(order_id, company_id)
            result['lines'][0].pop('tax_id', None)
            result['lines'][0]['tax_ids'] = []
            return result
    service = Odoo19()
    result = service.create('op_fixture_odoo19', payload)
    values = next(args[0] for _, method, args in service.calls if method == 'create')
    assert values['order_line'][0][2]['tax_ids'] == [[6, 0, []]]
    assert 'tax_id' not in values['order_line'][0][2]
    assert result['verification'] == 'matched'


def test_internal_operation_never_populates_business_origin(payload):
    service = QuotationFixture()
    service.create('op_internal_only', payload)
    values = next(args[0] for _, method, args in service.calls if method == 'create')
    assert not values.get('origin')


def test_record_identity_is_saved_before_readback_can_fail(payload):
    from app.odoo.client import OdooNetworkError

    class BrokenReadback(QuotationFixture):
        def _readback(self, order_id, company_id):
            raise OdooNetworkError('read timeout')

    saved = []
    service = BrokenReadback()
    with pytest.raises(OdooNetworkError):
        service.create('op_callback', payload, on_created=lambda order_id, company_id: saved.append((order_id, company_id)))
    assert saved == [(99, 1)]
    assert len([call for call in service.calls if call[1] == 'create']) == 1


def test_optional_fields_and_custom_defaults_are_not_silently_filled(payload):
    class Defaults(QuotationFixture):
        def _schema(self, model):
            schema = super()._schema(model)
            if model == 'sale.order':
                for name in ('note', 'validity_date', 'client_order_ref', 'x_comment'):
                    schema[name] = {'type': 'date' if name == 'validity_date' else 'char', 'string': name, 'required': False, 'readonly': False}
                schema['payment_term_id'] = {'type': 'many2one', 'relation': 'account.payment.term', 'string': 'Payment', 'required': False}
            return schema

        def _rpc(self, model, method, args, company_id=None, **kwargs):
            if method == 'default_get' and model == 'sale.order':
                return {'payment_term_id': 55, 'note': 'Unrequested terms', 'x_comment': 'Unrequested custom value'}
            return super()._rpc(model, method, args, company_id, **kwargs)

    prepared = Defaults().prepare(payload)
    for name in ('payment_term_id', 'note', 'validity_date', 'client_order_ref', 'x_comment'):
        assert not prepared['values'].get(name)
    fields = {row['name']: row for row in prepared['preview']['fields']}
    assert fields['payment_term_id']['value'] is None
    assert fields['validity_date']['value'] is None


def test_background_validation_is_readonly_and_scoped(payload, monkeypatch, tmp_path):
    import threading
    from app.telegram import client as tg_client_module

    engine = create_sqlite_engine(f"sqlite:///{tmp_path / 'p11_prep.db'}")
    Base.metadata.create_all(engine)
    sf = sessionmaker(bind=engine)
    now_box = [1_700_000_000.0]
    monkeypatch.setattr(jobs.time, 'time', lambda: now_box[0])
    monkeypatch.setattr(routes.time, 'time', lambda: now_box[0])

    sent_messages: list[tuple[int, str]] = []
    send_gate = threading.Event()
    fail_send = [False]

    class FakeTelegramClient:
        def __init__(self, token):
            assert token == 'fake-bot-token'

        def send_message(self, chat_id, text):
            sent_messages.append((chat_id, text))
            if fail_send[0]:
                raise TimeoutError('Simulated Telegram read timeout PRIVATE_FIXTURE_42')
            return {'ok': True}

    # Mock TelegramClient BEFORE enabling fake token
    monkeypatch.setattr(tg_client_module, 'TelegramClient', FakeTelegramClient)
    settings = SimpleNamespace(TELEGRAM_BOT_TOKEN='fake-bot-token', ENABLE_QUOTATIONS=True)
    scope = TelegramScope(telegram_user_id=7, chat_id=7, telegram_binding_id='fixture-binding')
    ctx = SimpleNamespace(
        user=SimpleNamespace(tenant='https://odoo.invalid', database='fixture', odoo_uid=1),
        service=SimpleNamespace(client=None),
        secret='fixture',
    )

    @contextmanager
    def authenticated(*args):
        yield ctx

    created_calls: list[str] = []

    class TrackingQuotationFixture(QuotationFixture):
        def create(self, *args, **kwargs):
            created_calls.append('create')
            return super().create(*args, **kwargs)

    monkeypatch.setattr(jobs, 'authenticated_context', authenticated)
    monkeypatch.setattr(jobs, 'QuotationService', TrackingQuotationFixture)
    monkeypatch.setattr(routes, 'authenticated_context', authenticated)
    request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(settings=settings, session_factory=sf)))
    try:
        # 1. Completed validation: read-only, scoped, distinct completed notification
        body = routes.PrepareRequest(**scope.model_dump(), payload=payload)
        queued = routes.start_prepare_job(1, body, request)
        job_id = queued['job_id']
        assert queued['status'] == 'queued' and job_id.startswith('qprep_')
        worker = jobs.QuotePreparationWorker(settings, sf)
        worker.tick()
        result = routes.get_prepare_job(1, job_id, request, scope)
        assert result['status'] == 'completed'
        assert result['result']['payload']['lines'][0]['customer_lead'] == 10
        assert len(sent_messages) == 1
        assert sent_messages[0] == (7, 'Đã kiểm tra nháp báo giá. Bạn có thể mở lại nháp để xem kết quả.')

        # Wrong binding receives 403
        bad_scope = scope.model_copy(update={'telegram_binding_id': 'another-binding'})
        with pytest.raises(HTTPException) as error:
            routes.get_prepare_job(1, job_id, request, bad_scope)
        assert error.value.status_code == 403

        # 2. Failed validation with RuntimeError containing PRIVATE_FIXTURE_42: sanitized GET + failed notification
        class FailingPrepareService(TrackingQuotationFixture):
            def prepare(self, _payload):
                raise RuntimeError('Internal SQL/RPC leak PRIVATE_FIXTURE_42')

        monkeypatch.setattr(jobs, 'QuotationService', FailingPrepareService)
        queued_fail = routes.start_prepare_job(1, body, request)
        fail_job_id = queued_fail['job_id']
        worker.tick()
        fail_res = routes.get_prepare_job(1, fail_job_id, request, scope)
        assert fail_res['status'] == 'failed'
        assert 'PRIVATE_FIXTURE_42' not in json.dumps(fail_res, ensure_ascii=False)
        assert fail_res['result']['status'] == 'error'
        assert 'thử' in fail_res['result']['message'].lower() or 'kiểm tra lại' in fail_res['result']['message'].lower()
        assert len(sent_messages) == 2
        assert sent_messages[1] == (7, 'Chưa kiểm tra được nháp báo giá. Hãy mở lại nháp và thử kiểm tra lại.')
        assert sent_messages[1][1] != sent_messages[0][1]
        assert 'PRIVATE_FIXTURE_42' not in sent_messages[1][1]

        # 3. Over 30 minutes via fake clock -> 404
        now_box[0] += 1801.0
        with pytest.raises(HTTPException) as expired_err:
            routes.get_prepare_job(1, job_id, request, scope)
        assert expired_err.value.status_code == 404

        # 4. Two concurrent workers notify on same job + Telegram timeout -> at most 1 attempt, no duplicate, no create
        monkeypatch.setattr(jobs, 'QuotationService', TrackingQuotationFixture)
        settings.TELEGRAM_BOT_TOKEN = ''
        queued_race = routes.start_prepare_job(1, body, request)
        race_job_id = queued_race['job_id']
        worker.tick()
        sent_messages.clear()
        settings.TELEGRAM_BOT_TOKEN = 'fake-bot-token'
        fail_send[0] = True

        worker1 = jobs.QuotePreparationWorker(settings, sf)
        worker2 = jobs.QuotePreparationWorker(settings, sf)
        barrier = threading.Barrier(2)
        errors: list[Exception] = []

        def run_notify(w):
            try:
                barrier.wait(timeout=5)
                w.notify(race_job_id, 1, scope)
            except Exception as exc:
                errors.append(exc)

        t1 = threading.Thread(target=run_notify, args=(worker1,))
        t2 = threading.Thread(target=run_notify, args=(worker2,))
        t1.start()
        t2.start()
        t1.join(timeout=10)
        t2.join(timeout=10)
        assert not errors
        assert len(sent_messages) == 1
        with sf() as db:
            race_row = db.get(jobs.QuotePreparationJob, race_job_id)
            assert race_row.notified == 'unknown'

        # Calling notify again after timeout MUST NOT replay
        fail_send[0] = False
        worker1.notify(race_job_id, 1, scope)
        assert len(sent_messages) == 1
        assert created_calls == []
    finally:
        engine.dispose()


@pytest.mark.parametrize('fails', [False, True])
def test_execution_outbox_persists_result_and_never_replays(payload, monkeypatch, fails):
    from app.models import ActionOperation, User
    from app.quotations import execution
    engine = create_sqlite_engine('sqlite:///:memory:')
    Base.metadata.create_all(engine)
    sf = sessionmaker(bind=engine)
    ctx = SimpleNamespace(user=SimpleNamespace(tenant='https://odoo.invalid', database='fixture', odoo_uid=1), service=SimpleNamespace(client=None), secret='fixture')
    calls = []
    class Fixture(QuotationFixture):
        def create(self, op_id, data, on_created=None, on_create_started=None):
            calls.append(op_id)
            if fails:
                raise QuotationValidationError('Invalid field: tax_id')
            if on_create_started:
                on_create_started()
            if on_created:
                on_created(99, 1)
            return {'id': 99, 'name': 'S0099', 'state': 'draft', 'verification': 'matched'}
    @contextmanager
    def auth(*args):
        yield ctx
    monkeypatch.setattr(execution, 'authenticated_context', auth)
    monkeypatch.setattr(execution, 'QuotationService', Fixture)
    scope = TelegramScope(telegram_user_id=7, chat_id=7, telegram_binding_id='fixture-binding')
    with sf() as db:
        db.add(User(id=1, tenant='https://odoo.invalid', database='fixture', odoo_uid=1, login='fixture', name='Fixture'))
        db.flush()
        db.add(ActionOperation(user_id=1, operation_id='op_fixture_worker', action='sales.quotation.create', payload_hash='fixture', status='in_progress'))
        db.add(execution.QuoteExecutionJob(user_id=1, operation_id='op_fixture_worker', tenant=ctx.user.tenant, database='fixture', scope_json=scope.model_dump_json(), payload_json=json.dumps(payload)))
        db.commit()
    worker = execution.QuoteExecutionWorker(SimpleNamespace(TELEGRAM_BOT_TOKEN=''), sf)
    worker.tick()
    worker.tick()
    assert calls == ['op_fixture_worker']
    with sf() as db:
        op = db.query(ActionOperation).one()
        assert op.status == ('failed' if fails else 'completed')
        if not fails:
            assert json.loads(op.result_json)['result']['name'] == 'S0099'
    engine.dispose()
def test_missing_price_and_tax_are_left_for_odoo(payload):
    line = payload['lines'][0]
    for name in ('price_unit', 'price_confirmed', 'tax_ids'):
        line.pop(name)
    result = QuotationFixture().prepare(payload)
    assert result['status'] == 'ready'
    values = result['values']['order_line'][0][2]
    assert 'price_unit' not in values and 'tax_id' not in values


def test_customer_addresses_are_left_to_odoo_when_not_supplied(payload):
    class RequiredAddresses(QuotationFixture):
        def _schema(self, model):
            fields = super()._schema(model)
            if model == 'sale.order':
                for field in ('partner_invoice_id', 'partner_shipping_id'):
                    fields[field] = {'type': 'many2one', 'relation': 'res.partner',
                                     'string': field, 'required': True, 'readonly': False}
            return fields

    result = RequiredAddresses().prepare(payload)
    assert result['status'] == 'ready'
    assert 'partner_invoice_id' not in result['values']
    assert 'partner_shipping_id' not in result['values']


def test_create_reports_the_exact_required_studio_field(payload):
    from app.odoo.client import OdooError
    from app.quotations.service import QuotationMissingFields

    class StudioFixture(QuotationFixture):
        def _schema(self, model):
            fields = super()._schema(model)
            if model == 'sale.order':
                fields['x_reference'] = {'type': 'char', 'string': 'Mã nội bộ'}
            return fields

        def _rpc(self, model, method, args, company_id=None, **kwargs):
            if model == 'sale.order' and method == 'create':
                raise OdooError('A mandatory field is not set.\nModel: Sales Order (sale.order)\nField: Reference (x_reference)')
            return super()._rpc(model, method, args, company_id, **kwargs)

    with pytest.raises(QuotationMissingFields) as exc:
        StudioFixture().create('op_missing', payload)
    assert exc.value.details == {'missing_fields': ['custom_fields.x_reference'],
                                 'field_labels': {'custom_fields.x_reference': 'Mã nội bộ'}}


@pytest.mark.parametrize("field,invalid", [
    ("scope_json", "{"),
    ("scope_json", "{}"),
    ("payload_json", "{"),
    ("payload_json", "[]"),
])
def test_preparation_worker_isolates_corrupted_job_before_valid_job(payload, monkeypatch, field, invalid):
    import time
    engine = create_sqlite_engine('sqlite:///:memory:')
    Base.metadata.create_all(engine)
    sf = sessionmaker(bind=engine)
    settings = SimpleNamespace(TELEGRAM_BOT_TOKEN='fake-token')
    scope = TelegramScope(telegram_user_id=7, chat_id=7, telegram_binding_id='fixture-binding')
    ctx = SimpleNamespace(
        user=SimpleNamespace(tenant='https://odoo.invalid', database='fixture', odoo_uid=1),
        service=SimpleNamespace(client=None),
        secret='fixture',
    )
    prepare_calls = []
    sent_messages = []

    class TrackedPrep(QuotationFixture):
        def prepare(self, data):
            prepare_calls.append(copy.deepcopy(data))
            return super().prepare(data)

    class FakeTelegram:
        def __init__(self, token):
            self.token = token

        def send_message(self, chat_id, text, **kwargs):
            sent_messages.append((chat_id, text))
            return {"message_id": 1}

    @contextmanager
    def authenticated(*args):
        yield ctx

    monkeypatch.setattr(jobs, 'authenticated_context', authenticated)
    monkeypatch.setattr(jobs, 'QuotationService', TrackedPrep)
    monkeypatch.setattr('app.telegram.client.TelegramClient', FakeTelegram)

    now = time.time()
    bad_scope = invalid if field == 'scope_json' else scope.model_dump_json()
    bad_payload = invalid if field == 'payload_json' else json.dumps(payload)
    try:
        with sf() as db:
            db.add(jobs.QuotePreparationJob(
                id='qprep_00_bad', user_id=1, tenant=ctx.user.tenant, database='fixture',
                scope_json=bad_scope, payload_json=bad_payload, status='queued', created_at=now - 20,
            ))
            db.add(jobs.QuotePreparationJob(
                id='qprep_01_good', user_id=1, tenant=ctx.user.tenant, database='fixture',
                scope_json=scope.model_dump_json(), payload_json=json.dumps(payload), status='queued', created_at=now - 10,
            ))
            db.commit()

        worker = jobs.QuotePreparationWorker(settings, sf)
        for _ in range(3):
            worker.tick()

        with sf() as db:
            bad = db.get(jobs.QuotePreparationJob, 'qprep_00_bad')
            good = db.get(jobs.QuotePreparationJob, 'qprep_01_good')
            assert bad.status == 'failed'
            bad_res = json.loads(bad.result_json)
            assert bad_res['status'] == 'error'
            assert bad_res['message']
            assert 'Traceback' not in bad_res['message'] and 'JSONDecodeError' not in bad_res['message']
            assert 'ValidationError' not in bad_res['message'] and 'fake-token' not in bad_res['message']
            if field == 'scope_json':
                assert bad.notified == 'blocked'
            assert good.status == 'completed'
        assert len(prepare_calls) == 1
        if field == 'scope_json':
            assert len(sent_messages) == 1
    finally:
        engine.dispose()


def test_p11_prepare_jobs_api_rejects_corrupted_scope_and_result_json_without_500_or_masking_db(payload, monkeypatch, tmp_path):
    """P1.1: GET /prepare-jobs/{job_id} must return 403/404 cleanly on corrupted scope_json/result_json and never mask DB errors."""
    import time

    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from sqlalchemy.exc import OperationalError

    engine = create_sqlite_engine(f"sqlite:///{tmp_path / 'p11_api.db'}")
    Base.metadata.create_all(engine)
    sf = sessionmaker(bind=engine)
    scope = TelegramScope(telegram_user_id=7, chat_id=7, telegram_binding_id='fixture-binding')
    ctx = SimpleNamespace(
        user=SimpleNamespace(tenant='https://odoo.invalid', database='fixture', odoo_uid=1),
        service=SimpleNamespace(client=None),
        secret='fixture',
    )

    @contextmanager
    def authenticated(*args):
        yield ctx

    monkeypatch.setattr(jobs, 'authenticated_context', authenticated)
    monkeypatch.setattr(routes, 'authenticated_context', authenticated)
    monkeypatch.setattr(jobs, 'QuotationService', QuotationFixture)

    app = FastAPI()
    app.include_router(routes.router)
    app.dependency_overrides[routes.verify_agent_secret] = lambda: None
    app.state.settings = SimpleNamespace(ENABLE_QUOTATIONS=True, TELEGRAM_BOT_TOKEN='')
    app.state.session_factory = sf
    client = TestClient(app, raise_server_exceptions=False)
    params = {'telegram_user_id': 7, 'chat_id': 7, 'telegram_binding_id': 'fixture-binding'}
    now = time.time()

    try:
        with sf() as db:
            # 1. Truncated scope_json '{'
            db.add(jobs.QuotePreparationJob(
                id='qprep_bad_scope_trunc', user_id=1, tenant=ctx.user.tenant, database='fixture',
                scope_json='{', payload_json=json.dumps(payload), status='queued', created_at=now - 30,
            ))
            # 2. Wrong-type scope_json '[]'
            db.add(jobs.QuotePreparationJob(
                id='qprep_bad_scope_type', user_id=1, tenant=ctx.user.tenant, database='fixture',
                scope_json='[]', payload_json=json.dumps(payload), status='completed',
                result_json=json.dumps({'status': 'ready'}), created_at=now - 25,
            ))
            # 3. Wrong binding scope
            other_scope = TelegramScope(telegram_user_id=7, chat_id=7, telegram_binding_id='other-binding')
            db.add(jobs.QuotePreparationJob(
                id='qprep_wrong_binding', user_id=1, tenant=ctx.user.tenant, database='fixture',
                scope_json=other_scope.model_dump_json(), payload_json=json.dumps(payload),
                status='completed', result_json=json.dumps({'status': 'ready'}), created_at=now - 20,
            ))
            # 4. Expired job (> 1800s)
            db.add(jobs.QuotePreparationJob(
                id='qprep_expired', user_id=1, tenant=ctx.user.tenant, database='fixture',
                scope_json=scope.model_dump_json(), payload_json=json.dumps(payload),
                status='completed', result_json=json.dumps({'status': 'ready'}), created_at=now - 2000,
            ))
            # 5. Corrupted result_json '{' and wrong-type result_json '[]'
            db.add(jobs.QuotePreparationJob(
                id='qprep_bad_res_trunc', user_id=1, tenant=ctx.user.tenant, database='fixture',
                scope_json=scope.model_dump_json(), payload_json=json.dumps(payload),
                status='completed', result_json='{', created_at=now - 15,
            ))
            db.add(jobs.QuotePreparationJob(
                id='qprep_bad_res_type', user_id=1, tenant=ctx.user.tenant, database='fixture',
                scope_json=scope.model_dump_json(), payload_json=json.dumps(payload),
                status='completed', result_json='[]', created_at=now - 12,
            ))
            # 6. Next valid queued job that worker must still complete cleanly
            db.add(jobs.QuotePreparationJob(
                id='qprep_valid_next', user_id=1, tenant=ctx.user.tenant, database='fixture',
                scope_json=scope.model_dump_json(), payload_json=json.dumps(payload),
                status='queued', created_at=now - 5,
            ))
            db.commit()

        # Run worker so truncated queued job is isolated and next valid job completes
        worker = jobs.QuotePreparationWorker(app.state.settings, sf)
        worker.tick()
        worker.tick()

        for job_id, expected_codes in [
            ('qprep_bad_scope_trunc', (403, 404)),
            ('qprep_bad_scope_type', (403, 404)),
            ('qprep_wrong_binding', (403,)),
            ('qprep_expired', (404,)),
            ('qprep_bad_res_trunc', (403, 404)),
            ('qprep_bad_res_type', (403, 404)),
        ]:
            resp = client.get(f'/internal/v1/users/1/quotations/prepare-jobs/{job_id}', params=params)
            assert resp.status_code in expected_codes, f"{job_id} returned {resp.status_code}: {resp.text}"
            assert 'Traceback' not in resp.text
            assert 'JSONDecodeError' not in resp.text
            assert 'ValidationError' not in resp.text

        # Next valid job succeeds via API
        ok_resp = client.get('/internal/v1/users/1/quotations/prepare-jobs/qprep_valid_next', params=params)
        assert ok_resp.status_code == 200, ok_resp.text
        assert ok_resp.json()['status'] == 'completed'
        assert ok_resp.json()['result']['status'] == 'ready'

        # DB errors must NOT be swallowed as 403/404
        class BrokenSession:
            def __enter__(self):
                raise OperationalError('SELECT 1', {}, Exception('disk I/O error'))
            def __exit__(self, *args):
                return False

        bad_req = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(session_factory=BrokenSession)))
        with pytest.raises(OperationalError):
            jobs.load_result(bad_req, ctx, 1, scope, 'qprep_valid_next')
    finally:
        engine.dispose()


@pytest.mark.parametrize("field,invalid", [
    ("scope_json", "{"),
    ("scope_json", "{}"),
    ("payload_json", "{"),
    ("payload_json", "[]"),
])
def test_execution_worker_isolates_corrupted_job_and_syncs_action_operation(payload, monkeypatch, field, invalid):
    from datetime import UTC, datetime, timedelta
    from app.models import ActionOperation, TelegramConnection, User
    from app.quotations import execution

    engine = create_sqlite_engine('sqlite:///:memory:')
    Base.metadata.create_all(engine)
    sf = sessionmaker(bind=engine)
    ctx = SimpleNamespace(
        user=SimpleNamespace(tenant='https://odoo.invalid', database='fixture', odoo_uid=1),
        service=SimpleNamespace(client=None),
        secret='fixture',
    )
    calls = []
    sent_messages = []

    class Fixture(QuotationFixture):
        def create(self, op_id, data, on_created=None, on_create_started=None):
            calls.append(op_id)
            if on_create_started:
                on_create_started()
            if on_created:
                on_created(99, 1)
            return {'id': 99, 'name': 'S0099', 'state': 'draft', 'company_id': [1, 'Company'], 'verification': 'matched'}

        def _readback(self, order_id, company_id):
            return {'id': order_id, 'name': 'S0099', 'state': 'draft', 'company_id': [company_id, 'Company']}

    class FakeTelegram:
        def __init__(self, token):
            self.token = token

        def send_message(self, chat_id, text, **kwargs):
            sent_messages.append((chat_id, text))
            return {"message_id": 1}

    @contextmanager
    def auth(*args):
        yield ctx

    monkeypatch.setattr(execution, 'authenticated_context', auth)
    monkeypatch.setattr(execution, 'QuotationService', Fixture)
    monkeypatch.setattr(execution, 'render_quotation_pdf', lambda *a, **kw: None)
    monkeypatch.setattr('app.telegram.client.TelegramClient', FakeTelegram)

    scope = TelegramScope(telegram_user_id=7, chat_id=7, telegram_binding_id='fixture-binding')
    bad_scope = invalid if field == 'scope_json' else scope.model_dump_json()
    bad_payload = invalid if field == 'payload_json' else json.dumps(payload)
    base_time = datetime.now(UTC) - timedelta(seconds=30)
    try:
        with sf() as db:
            db.add(User(id=1, tenant=ctx.user.tenant, database='fixture', odoo_uid=1, login='fixture', name='Fixture'))
            db.flush()
            db.add(TelegramConnection(user_id=1, telegram_user_id=7, private_chat_id=7, binding_id='fixture-binding', status='connected'))
            db.add(ActionOperation(
                user_id=1, operation_id='op_00_bad', action='sales.quotation.create',
                payload_hash='h-bad', status='in_progress', created_at=base_time,
            ))
            db.add(execution.QuoteExecutionJob(
                user_id=1, operation_id='op_00_bad', tenant=ctx.user.tenant, database='fixture',
                scope_json=bad_scope, payload_json=bad_payload, status='queued',
            ))
            db.add(ActionOperation(
                user_id=1, operation_id='op_01_good', action='sales.quotation.create',
                payload_hash='h-good', status='in_progress', created_at=base_time + timedelta(seconds=10),
            ))
            db.add(execution.QuoteExecutionJob(
                user_id=1, operation_id='op_01_good', tenant=ctx.user.tenant, database='fixture',
                scope_json=scope.model_dump_json(), payload_json=json.dumps(payload), status='queued',
            ))
            db.commit()

        worker = execution.QuoteExecutionWorker(SimpleNamespace(TELEGRAM_BOT_TOKEN='fake-token'), sf)
        for _ in range(3):
            worker.tick()

        with sf() as db:
            bad_job = db.get(execution.QuoteExecutionJob, ('op_00_bad', 1))
            bad_op = db.query(ActionOperation).filter_by(user_id=1, operation_id='op_00_bad').one()
            good_job = db.get(execution.QuoteExecutionJob, ('op_01_good', 1))
            good_op = db.query(ActionOperation).filter_by(user_id=1, operation_id='op_01_good').one()
            assert bad_job.status == 'failed'
            assert bad_op.status == 'failed'
            assert bad_op.error_message
            assert 'JSONDecodeError' not in bad_op.error_message
            assert 'ValidationError' not in bad_op.error_message
            assert 'fake-token' not in bad_op.error_message
            if field == 'scope_json':
                assert bad_job.notified == 'blocked'
            assert good_job.status == 'completed'
            assert good_op.status == 'completed'
        assert calls == ['op_01_good']
        if field == 'scope_json':
            assert len(sent_messages) == 1
            assert 'S0099' in sent_messages[0][1]
    finally:
        engine.dispose()


@pytest.mark.parametrize("broken_kind", ["missing_operation", "bad_scope"])
def test_execution_notify_pending_failure_does_not_block_next_notification_or_queue(payload, monkeypatch, broken_kind):
    from app.models import ActionOperation, TelegramConnection, User
    from app.quotations import execution

    engine = create_sqlite_engine('sqlite:///:memory:')
    Base.metadata.create_all(engine)
    sf = sessionmaker(bind=engine)
    ctx = SimpleNamespace(
        user=SimpleNamespace(tenant='https://odoo.invalid', database='fixture', odoo_uid=1),
        service=SimpleNamespace(client=None),
        secret='fixture',
    )
    calls = []
    sent_messages = []

    class Fixture(QuotationFixture):
        def create(self, op_id, data, on_created=None, on_create_started=None):
            calls.append(op_id)
            if on_create_started:
                on_create_started()
            if on_created:
                on_created(105, 1)
            return {'id': 105, 'name': 'S0105', 'state': 'draft', 'company_id': [1, 'Company'], 'verification': 'matched'}

        def _readback(self, order_id, company_id):
            return {'id': order_id, 'name': f'S0{order_id}', 'state': 'draft', 'company_id': [company_id, 'Company']}

    class FakeTelegram:
        def __init__(self, token):
            self.token = token

        def send_message(self, chat_id, text, **kwargs):
            sent_messages.append((chat_id, text))
            return {"message_id": 1}

    @contextmanager
    def auth(*args):
        yield ctx

    monkeypatch.setattr(execution, 'authenticated_context', auth)
    monkeypatch.setattr(execution, 'QuotationService', Fixture)
    monkeypatch.setattr(execution, 'render_quotation_pdf', lambda *a, **kw: None)
    monkeypatch.setattr('app.telegram.client.TelegramClient', FakeTelegram)

    scope = TelegramScope(telegram_user_id=7, chat_id=7, telegram_binding_id='fixture-binding')
    try:
        with sf() as db:
            db.add(User(id=1, tenant=ctx.user.tenant, database='fixture', odoo_uid=1, login='fixture', name='Fixture'))
            db.flush()
            db.add(TelegramConnection(user_id=1, telegram_user_id=7, private_chat_id=7, binding_id='fixture-binding', status='connected'))
            # 1. Broken terminal job waiting notification
            db.add(execution.QuoteExecutionJob(
                user_id=1, operation_id='op_00_broken_notify', tenant=ctx.user.tenant, database='fixture',
                scope_json='{' if broken_kind == 'bad_scope' else scope.model_dump_json(),
                payload_json=json.dumps(payload), status='completed', notified='pending',
            ))
            if broken_kind == 'bad_scope':
                db.add(ActionOperation(
                    user_id=1, operation_id='op_00_broken_notify', action='sales.quotation.create',
                    payload_hash='h0', status='completed',
                    result_json=json.dumps({'status': 'completed', 'result': {'id': 98, 'name': 'S0098', 'state': 'draft', 'company_id': [1, 'Company']}}),
                ))
            # 2. Valid terminal job waiting notification
            db.add(ActionOperation(
                user_id=1, operation_id='op_01_valid_notify', action='sales.quotation.create',
                payload_hash='h1', status='completed',
                result_json=json.dumps({'status': 'completed', 'result': {'id': 101, 'name': 'S0101', 'state': 'draft', 'company_id': [1, 'Company']}}),
            ))
            db.add(execution.QuoteExecutionJob(
                user_id=1, operation_id='op_01_valid_notify', tenant=ctx.user.tenant, database='fixture',
                scope_json=scope.model_dump_json(), payload_json=json.dumps(payload),
                status='completed', notified='pending',
            ))
            # 3. Queued job that must still be picked up and completed
            db.add(ActionOperation(
                user_id=1, operation_id='op_02_queued', action='sales.quotation.create',
                payload_hash='h2', status='in_progress',
            ))
            db.add(execution.QuoteExecutionJob(
                user_id=1, operation_id='op_02_queued', tenant=ctx.user.tenant, database='fixture',
                scope_json=scope.model_dump_json(), payload_json=json.dumps(payload), status='queued',
            ))
            db.commit()

        worker = execution.QuoteExecutionWorker(SimpleNamespace(TELEGRAM_BOT_TOKEN='fake-token'), sf)
        for _ in range(3):
            worker.tick()

        with sf() as db:
            broken = db.get(execution.QuoteExecutionJob, ('op_00_broken_notify', 1))
            valid_n = db.get(execution.QuoteExecutionJob, ('op_01_valid_notify', 1))
            queued = db.get(execution.QuoteExecutionJob, ('op_02_queued', 1))
            assert broken.notified == 'blocked'
            assert valid_n.notified == 'delivered'
            assert queued.status == 'completed'
            assert queued.notified == 'delivered'
        assert calls == ['op_02_queued']
        assert any('S0101' in text for _, text in sent_messages)
        assert any('S0105' in text for _, text in sent_messages)
        assert not any('S0098' in text for _, text in sent_messages)
    finally:
        engine.dispose()


@pytest.mark.parametrize("record_order_id", [True, False])
def test_execution_outbox_network_drop_after_create_preserves_id_and_never_replays(payload, monkeypatch, record_order_id):
    from app.models import ActionOperation, User
    from app.odoo.client import OdooNetworkError
    from app.quotations import execution
    from app.quotations.tracking import QuotationRecordLink

    engine = create_sqlite_engine('sqlite:///:memory:')
    Base.metadata.create_all(engine)
    sf = sessionmaker(bind=engine)
    ctx = SimpleNamespace(
        user=SimpleNamespace(tenant='https://odoo.invalid', database='fixture', odoo_uid=1),
        service=SimpleNamespace(client=None),
        secret='fixture',
    )
    create_calls = []

    class DroppingFixture(QuotationFixture):
        def create(self, op_id, data, on_created=None, on_create_started=None):
            create_calls.append(op_id)
            if on_create_started:
                on_create_started()
            if record_order_id and on_created:
                on_created(99, 1)
            raise OdooNetworkError('Connection reset after create dispatch')

    @contextmanager
    def auth(*args):
        yield ctx

    monkeypatch.setattr(execution, 'authenticated_context', auth)
    monkeypatch.setattr(execution, 'QuotationService', DroppingFixture)
    scope = TelegramScope(telegram_user_id=7, chat_id=7, telegram_binding_id='fixture-binding')
    try:
        with sf() as db:
            db.add(User(id=1, tenant=ctx.user.tenant, database='fixture', odoo_uid=1, login='fixture', name='Fixture'))
            db.flush()
            db.add(ActionOperation(
                user_id=1, operation_id='op_drop_after_create', action='sales.quotation.create',
                payload_hash='fixture', status='in_progress',
            ))
            db.add(execution.QuoteExecutionJob(
                user_id=1, operation_id='op_drop_after_create', tenant=ctx.user.tenant, database='fixture',
                scope_json=scope.model_dump_json(), payload_json=json.dumps(payload), status='queued',
            ))
            db.commit()

        # Worker #1 dispatches create and drops connection.
        worker1 = execution.QuoteExecutionWorker(SimpleNamespace(TELEGRAM_BOT_TOKEN=''), sf)
        worker1.tick()

        # Worker #2 simulates full restart + repeated ticks + simulated button replay check.
        worker2 = execution.QuoteExecutionWorker(SimpleNamespace(TELEGRAM_BOT_TOKEN=''), sf)
        worker2.tick()
        worker2.tick()

        # Simulate replayed confirm button hitting Gateway's action execution endpoint with same operation_id.
        import hashlib
        from app.internal import actions as internal_actions
        from app.models import TelegramConnection
        payload_hash = hashlib.sha256(
            json.dumps({'action': 'sales.quotation.create', 'arguments': payload}, sort_keys=True).encode('utf-8')
        ).hexdigest()
        with sf() as db:
            db.add(TelegramConnection(
                user_id=1, telegram_user_id=7, private_chat_id=7, binding_id='fixture-binding', status='connected',
            ))
            op_row = db.query(ActionOperation).filter_by(user_id=1, operation_id='op_drop_after_create').one()
            op_row.payload_hash = payload_hash
            op_row.telegram_binding_id = 'fixture-binding'
            db.commit()

        fake_settings = SimpleNamespace(ENABLE_QUOTATIONS=True, ENCRYPTION_KEY='')
        fake_req = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(settings=fake_settings, session_factory=sf)))
        monkeypatch.setattr('app.internal.routes._get_odoo_service', lambda *a, **kw: SimpleNamespace(
            compute_permissions=lambda **kw: ['sales.create'],
        ))
        monkeypatch.setattr('app.internal.routes._verify_odoo_account', lambda *a, **kw: None)
        replay_res = internal_actions.execute_user_action(
            1,
            internal_actions.UserActionRequest(
                operation_id='op_drop_after_create',
                telegram_user_id=7,
                chat_id=7,
                telegram_binding_id='fixture-binding',
                action='sales.quotation.create',
                arguments=payload,
            ),
            fake_req,
        )
        assert replay_res['status'] == 'UNKNOWN_RESULT'
        worker2.tick()

        assert create_calls == ['op_drop_after_create']
        with sf() as db:
            job = db.get(execution.QuoteExecutionJob, ('op_drop_after_create', 1))
            op = db.query(ActionOperation).filter_by(user_id=1, operation_id='op_drop_after_create').one()
            link = db.get(QuotationRecordLink, (1, 'op_drop_after_create'))
            assert job.status == 'unknown_result'
            assert op.status == 'unknown_result'
            assert link is not None
            if record_order_id:
                assert link.order_id == 99 and link.company_id == 1
            else:
                assert link.order_id is None
    finally:
        engine.dispose()


@pytest.mark.parametrize("case", [
    "completed",
    "unknown_result",
    "failed",
    "manual_closed_unknown",
    "missing",
    "wrong_action",
    "existing_order_link",
])
def test_p02_execution_worker_blocks_inconsistent_queued_jobs_and_processes_next_valid(payload, monkeypatch, case):
    """P0.2: queued job inconsistent with ActionOperation or existing QuotationRecordLink must NEVER call create."""
    from app.models import ActionOperation, User
    from app.quotations import execution
    from app.quotations.tracking import QuotationRecordLink

    engine = create_sqlite_engine('sqlite:///:memory:')
    Base.metadata.create_all(engine)
    sf = sessionmaker(bind=engine)
    ctx = SimpleNamespace(
        user=SimpleNamespace(tenant='https://odoo.invalid', database='fixture', odoo_uid=1),
        service=SimpleNamespace(client=None),
        secret='fixture',
    )
    create_calls = []

    class TrackedFixture(QuotationFixture):
        def create(self, op_id, data, on_created=None, on_create_started=None):
            create_calls.append(op_id)
            if on_create_started:
                on_create_started()
            if on_created:
                on_created(109, 1)
            return {'id': 109, 'name': 'S0109', 'state': 'draft', 'company_id': [1, 'Company'], 'verification': 'matched'}

    @contextmanager
    def auth(*args):
        yield ctx

    monkeypatch.setattr(execution, 'authenticated_context', auth)
    monkeypatch.setattr(execution, 'QuotationService', TrackedFixture)
    scope = TelegramScope(telegram_user_id=7, chat_id=7, telegram_binding_id='fixture-binding')
    saved_result_json = json.dumps({'status': 'completed', 'result': {'id': 77, 'name': 'S0077'}})
    try:
        with sf() as db:
            db.add(User(id=1, tenant=ctx.user.tenant, database='fixture', odoo_uid=1, login='fixture', name='Fixture'))
            db.flush()
            if case == "completed":
                db.add(ActionOperation(
                    user_id=1, operation_id='op_00_inconsistent', action='sales.quotation.create',
                    payload_hash='h0', status='completed', result_json=saved_result_json, error_message=None,
                ))
            elif case in ("unknown_result", "failed", "manual_closed_unknown"):
                db.add(ActionOperation(
                    user_id=1, operation_id='op_00_inconsistent', action='sales.quotation.create',
                    payload_hash='h0', status=case, result_json=None, error_message=f'saved-{case}',
                ))
            elif case == "wrong_action":
                db.add(ActionOperation(
                    user_id=1, operation_id='op_00_inconsistent', action='calendar.create',
                    payload_hash='h0', status='in_progress', error_message='calendar-op',
                ))
            elif case == "existing_order_link":
                db.add(ActionOperation(
                    user_id=1, operation_id='op_00_inconsistent', action='sales.quotation.create',
                    payload_hash='h0', status='in_progress', error_message='stage: id_saved',
                ))
                db.add(QuotationRecordLink(
                    user_id=1, operation_id='op_00_inconsistent', tenant=ctx.user.tenant,
                    database='fixture', order_id=88, company_id=1, created_at=1.0,
                ))
            # Queued job for the inconsistent case
            db.add(execution.QuoteExecutionJob(
                user_id=1, operation_id='op_00_inconsistent', tenant=ctx.user.tenant, database='fixture',
                scope_json=scope.model_dump_json(), payload_json=json.dumps(payload), status='queued',
            ))
            # Next valid queued job that MUST still run without being blocked
            db.add(ActionOperation(
                user_id=1, operation_id='op_01_valid_next', action='sales.quotation.create',
                payload_hash='h1', status='in_progress',
            ))
            db.add(execution.QuoteExecutionJob(
                user_id=1, operation_id='op_01_valid_next', tenant=ctx.user.tenant, database='fixture',
                scope_json=scope.model_dump_json(), payload_json=json.dumps(payload), status='queued',
            ))
            db.commit()

        worker = execution.QuoteExecutionWorker(SimpleNamespace(TELEGRAM_BOT_TOKEN=''), sf)
        worker.tick()
        worker.tick()

        assert create_calls == ['op_01_valid_next'], f"case={case} called create unexpectedly: {create_calls}"
        with sf() as db:
            bad_job = db.get(execution.QuoteExecutionJob, ('op_00_inconsistent', 1))
            good_job = db.get(execution.QuoteExecutionJob, ('op_01_valid_next', 1))
            good_op = db.query(ActionOperation).filter_by(user_id=1, operation_id='op_01_valid_next').one()
            assert bad_job.status == 'reconcile_required'
            assert bad_job.notified == 'blocked'
            assert good_job.status == 'completed'
            assert good_op.status == 'completed'
            if case == "completed":
                op = db.query(ActionOperation).filter_by(user_id=1, operation_id='op_00_inconsistent').one()
                assert op.status == 'completed'
                assert op.result_json == saved_result_json
            elif case in ("unknown_result", "failed", "manual_closed_unknown"):
                op = db.query(ActionOperation).filter_by(user_id=1, operation_id='op_00_inconsistent').one()
                assert op.status == case
                assert op.error_message == f'saved-{case}'
            elif case == "wrong_action":
                op = db.query(ActionOperation).filter_by(user_id=1, operation_id='op_00_inconsistent').one()
                assert op.action == 'calendar.create'
                assert op.status == 'in_progress'
                assert op.error_message == 'calendar-op'
            elif case == "existing_order_link":
                link = db.get(QuotationRecordLink, (1, 'op_00_inconsistent'))
                assert link.order_id == 88
    finally:
        engine.dispose()


def test_p02_competing_workers_single_create_and_pre_rpc_stage_permission_guards(tmp_path, payload, monkeypatch):
    """P0.2: 2 competing workers produce 1 create; 0-row _stage or revoked permission right before RPC aborts create."""
    import threading

    from app.models import ActionOperation, User
    from app.quotations import execution

    db_url = f"sqlite:///{tmp_path / 'p02_race.db'}"
    engine = create_sqlite_engine(db_url)
    Base.metadata.create_all(engine)
    sf = sessionmaker(bind=engine)
    ctx = SimpleNamespace(
        user=SimpleNamespace(tenant='https://odoo.invalid', database='fixture', odoo_uid=1),
        service=SimpleNamespace(client=None),
        secret='fixture',
    )
    scope = TelegramScope(telegram_user_id=7, chat_id=7, telegram_binding_id='fixture-binding')
    create_calls = []

    class CountingFixture(QuotationFixture):
        def _rpc(self, model, method, args, company_id=None, **kwargs):
            if model == 'sale.order' and method == 'create':
                create_calls.append('rpc_create')
            return super()._rpc(model, method, args, company_id, **kwargs)

    @contextmanager
    def auth(*args):
        yield ctx

    monkeypatch.setattr(execution, 'authenticated_context', auth)
    monkeypatch.setattr(execution, 'QuotationService', CountingFixture)
    try:
        # 1. Two competing workers racing on 1 valid queued job -> exactly 1 create
        with sf() as db:
            db.add(User(id=1, tenant=ctx.user.tenant, database='fixture', odoo_uid=1, login='fixture', name='Fixture'))
            db.flush()
            db.add(ActionOperation(
                user_id=1, operation_id='op_race', action='sales.quotation.create',
                payload_hash='h-race', status='in_progress',
            ))
            db.add(execution.QuoteExecutionJob(
                user_id=1, operation_id='op_race', tenant=ctx.user.tenant, database='fixture',
                scope_json=scope.model_dump_json(), payload_json=json.dumps(payload), status='queued',
            ))
            db.commit()

        barrier = threading.Barrier(2)
        errors = []

        def run_worker():
            try:
                w = execution.QuoteExecutionWorker(SimpleNamespace(TELEGRAM_BOT_TOKEN=''), sf)
                barrier.wait(timeout=5)
                w.tick()
            except Exception as exc:
                errors.append(exc)

        t1 = threading.Thread(target=run_worker)
        t2 = threading.Thread(target=run_worker)
        t1.start()
        t2.start()
        t1.join(timeout=10)
        t2.join(timeout=10)
        assert not errors
        assert len(create_calls) == 1

        # 2. ActionOperation flips to unknown_result right before on_create_started -> 0 RPC creates!
        create_calls.clear()

        class RaceFlipFixture(CountingFixture):
            def prepare(self, data):
                res = super().prepare(data)
                with sf() as db:
                    db.query(ActionOperation).filter_by(user_id=1, operation_id='op_stage_zero').update({
                        'status': 'unknown_result', 'error_message': 'external-timeout',
                    })
                    db.commit()
                return res

        monkeypatch.setattr(execution, 'QuotationService', RaceFlipFixture)
        with sf() as db:
            db.add(ActionOperation(
                user_id=1, operation_id='op_stage_zero', action='sales.quotation.create',
                payload_hash='h-stage', status='in_progress',
            ))
            db.add(execution.QuoteExecutionJob(
                user_id=1, operation_id='op_stage_zero', tenant=ctx.user.tenant, database='fixture',
                scope_json=scope.model_dump_json(), payload_json=json.dumps(payload), status='queued',
            ))
            db.commit()

        execution.QuoteExecutionWorker(SimpleNamespace(TELEGRAM_BOT_TOKEN=''), sf).tick()
        assert create_calls == []
        with sf() as db:
            op = db.query(ActionOperation).filter_by(user_id=1, operation_id='op_stage_zero').one()
            job = db.get(execution.QuoteExecutionJob, ('op_stage_zero', 1))
            assert op.status == 'unknown_result'
            assert op.error_message == 'external-timeout'
            assert job.status == 'reconcile_required'
            assert job.notified == 'blocked'

        # 3. Permission revoked right before RPC create -> 0 RPC creates, failed cleanly
        create_calls.clear()

        class RevokedBeforeWriteFixture(CountingFixture):
            def __init__(self, *args):
                super().__init__(*args)
                self._checks = 0

            def _check_create(self):
                self._checks += 1
                if self._checks >= 2:
                    raise OdooAccessError('sales.create revoked immediately before RPC')

        monkeypatch.setattr(execution, 'QuotationService', RevokedBeforeWriteFixture)
        with sf() as db:
            db.add(ActionOperation(
                user_id=1, operation_id='op_perm_revoked', action='sales.quotation.create',
                payload_hash='h-perm', status='in_progress',
            ))
            db.add(execution.QuoteExecutionJob(
                user_id=1, operation_id='op_perm_revoked', tenant=ctx.user.tenant, database='fixture',
                scope_json=scope.model_dump_json(), payload_json=json.dumps(payload), status='queued',
            ))
            db.commit()

        execution.QuoteExecutionWorker(SimpleNamespace(TELEGRAM_BOT_TOKEN=''), sf).tick()
        assert create_calls == []
        with sf() as db:
            op = db.query(ActionOperation).filter_by(user_id=1, operation_id='op_perm_revoked').one()
            assert op.status == 'failed'
            assert 'revoked' in (op.error_message or '')
    finally:
        engine.dispose()

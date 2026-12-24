"""Quotation Telegram presentation across the Gateway queue and Agent contract."""
import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import httpx
import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.models import Base, TelegramConnection, TelegramUpdate, User
from app.telegram.client import (TelegramClient, TelegramDeliveryUnknownError,
                                 TelegramError, agent_delivery_chunks, normalize_agent_response)
from app.telegram.service import TelegramService
from app.telegram.worker import TelegramAIWorker


class FakeTelegram:
    def __init__(self):
        self.events = []

    def send_message(self, chat_id, text, **kwargs):
        self.events.append(('send', chat_id, text, kwargs))
        return {'message_id': 900 + len(self.events)}

    def edit_message_text(self, chat_id, message_id, text, **kwargs):
        self.events.append(('edit', chat_id, message_id, text, kwargs))
        return True

    def send_document(self, chat_id, filename, content, **kwargs):
        self.events.append(('document', chat_id, filename, content, kwargs))
        return {'message_id': 900 + len(self.events)}

    def answer_callback_query(self, callback_id, text=None):
        self.events.append(('answer', callback_id, text))

    def clear_inline_keyboard(self, chat_id, message_id):
        self.events.append(('clear', chat_id, message_id))


def setup_queue():
    sf = sessionmaker(bind=create_engine('sqlite://'))
    Base.metadata.create_all(sf.kw['bind'])
    with sf() as db:
        db.add(User(id=1, tenant='https://odoo.invalid', database='db', odoo_uid=10,
                    login='sale', name='Sale', active=True))
        db.add(TelegramConnection(user_id=1, telegram_user_id=101, private_chat_id=101,
                                  binding_id='bind-sale', status='connected'))
        db.commit()
    telegram = FakeTelegram()
    service = TelegramService(sf, telegram, 'TestBot', 'secret', enable_ai_forwarding=True)
    settings = SimpleNamespace(TELEGRAM_BOT_TOKEN='fake', AI_AGENT_BASE_URL='http://agent.invalid',
                               GATEWAY_TO_AGENT_SECRET='mock-secret')
    return sf, telegram, service, TelegramAIWorker(settings, sf, telegram)


def test_wait_precedes_agent_result_and_duplicate_update_has_one_wait(monkeypatch):
    sf, telegram, service, worker = setup_queue()
    update = {'update_id': 501, 'message': {'chat': {'id': 101, 'type': 'private'},
              'from': {'id': 101, 'is_bot': False}, 'text': 'tạo báo giá'}}
    assert service.ingest_update(update)['status'] == 'ok'
    assert service.ingest_update(update)['duplicate'] is True

    class Response:
        status_code = 200
        def json(self):
            return {'request_id': 'tg-501', 'messages': ['CẦN BỔ SUNG:\n- BẢNG GIÁ']}

    def call_agent(*_args, **_kwargs):
        assert len([event for event in telegram.events if event[0] == 'send']) == 1
        assert telegram.events[0][2] == 'Đang xử lý yêu cầu, bạn vui lòng đợi trong giây lát…'
        return Response()

    monkeypatch.setattr('app.telegram.worker.httpx.post', call_agent)
    assert worker.process_pending_once() == 1
    assert [event[0] for event in telegram.events] == ['send', 'edit']
    assert telegram.events[1][3] == 'CẦN BỔ SUNG:\n- BẢNG GIÁ'
    with sf() as db:
        row = db.query(TelegramUpdate).filter_by(update_id=501).one()
        assert row.status == 'processed' and row.delivery_status == 'delivered'
        assert json.loads(row.payload)['_progress_message_id'] == 901


def test_reply_to_pdf_message_id_reaches_agent(monkeypatch):
    _, _, service, worker = setup_queue()
    service.ingest_update({'update_id': 520, 'message': {
        'chat': {'id': 101, 'type': 'private'},
        'from': {'id': 101, 'is_bot': False},
        'text': 'Chỉnh đơn giá lên 1000000',
        'reply_to_message': {'message_id': 701, 'caption': 'Báo giá S00179'},
    }})
    captured = []
    class Response:
        status_code = 200
        def json(self):
            return {'request_id': 'tg-520', 'messages': ['Đã sửa báo giá S00179.']}
    def call_agent(*_args, **kwargs):
        captured.append(kwargs['json'])
        return Response()
    monkeypatch.setattr('app.telegram.worker.httpx.post', call_agent)
    assert worker.process_pending_once() == 1
    assert captured[0]['reply_to_message_id'] == 701
    assert captured[0]['reply_to_text'] == 'Báo giá S00179'


def test_optional_callback_acknowledges_before_queue_and_stays_private(monkeypatch):
    sf, telegram, service, worker = setup_queue()
    service.ingest_update({'update_id': 501, 'message': {
        'chat': {'id': 101, 'type': 'private'},
        'from': {'id': 101, 'is_bot': False}, 'text': 'xem menu tùy chọn'}})
    class Response:
        status_code = 200
        def json(self):
            return {**_optional_response(), 'request_id': 'tg-501'}
    monkeypatch.setattr('app.telegram.worker.httpx.post', lambda *_args, **_kwargs: Response())
    assert worker.process_pending_once() == 1
    # A restart must retain provenance in the Gateway database.
    service = TelegramService(sf, telegram, 'TestBot', 'secret', enable_ai_forwarding=True)
    worker._executor.shutdown(wait=True)
    worker = TelegramAIWorker(worker.settings, sf, telegram)
    callback = {'update_id': 502, 'callback_query': {
        'id': 'callback-1', 'data': 'qskip:' + 'a' * 24,
        'from': {'id': 101, 'is_bot': False},
        'message': {'message_id': 901, 'chat': {'id': 101, 'type': 'private'}}}}
    assert service.ingest_update(callback)['status'] == 'ok'
    assert next(event for event in telegram.events if event[0] == 'answer')[1] == 'callback-1'
    with sf() as db:
        row = db.query(TelegramUpdate).filter_by(update_id=502).one()
        payload = json.loads(row.payload)
        assert payload['message']['text'] == '/quote_skip ' + 'a' * 24
        assert payload['_verified_event']['source_request_id'] == 'tg-501'
        assert payload['_verified_event']['message_id'] == 901
    forwarded = []
    class ClickResponse:
        status_code = 200
        def json(self):
            return {'request_id': 'tg-502', 'messages': ['Đã chuyển tới bản tổng hợp.'],
                    'telegram_binding_id': 'bind-sale'}
    def forward_click(*_args, **kwargs):
        forwarded.append(kwargs['json'])
        return ClickResponse()
    monkeypatch.setattr('app.telegram.worker.httpx.post', forward_click)
    assert worker.process_pending_once() == 1
    assert forwarded[0]['verified_event'] == payload['_verified_event']
    assert forwarded[0]['text'] == '/quote_skip ' + 'a' * 24
    wrong = {**callback, 'update_id': 503, 'callback_query': {
        **callback['callback_query'], 'from': {'id': 202, 'is_bot': False}}}
    assert service.ingest_update(wrong)['status'] == 'ignored'
    with sf() as db:
        assert db.query(TelegramUpdate).filter_by(update_id=503).count() == 0


def _optional_response():
    return {'messages': ['Đã đủ dữ kiện. Chọn các mục tùy chọn.'],
            'inline_buttons': {'0': [[{'text': 'Bỏ qua', 'callback_data': 'qskip:' + 'a' * 24}]]},
            'telegram_binding_id': 'bind-sale'}


def test_pre_upgrade_progress_menu_is_still_verifiable():
    sf, telegram, service, worker = setup_queue()
    with sf() as db:
        db.add(TelegramUpdate(update_id=637, user_id=1, status='processed', attempts=1,
            delivery_status='delivered', delivery_index=1,
            payload=json.dumps({'update_id': 637, 'message': {
                'chat': {'id': 101, 'type': 'private'}, 'from': {'id': 101},
                'text': 'xem menu tùy chọn'}, '_progress_message_id': 947}),
            ai_response=json.dumps(_optional_response(), ensure_ascii=False),
            delivery_chunks=json.dumps([{'type': 'inline', 'text': 'menu',
                'inline_keyboard': _optional_response()['inline_buttons']['0']}], ensure_ascii=False)))
        db.commit()
    callback = {'update_id': 638, 'callback_query': {
        'id': 'legacy-click', 'data': 'qskip:' + 'a' * 24,
        'from': {'id': 101, 'is_bot': False},
        'message': {'message_id': 947, 'chat': {'id': 101, 'type': 'private'}}}}
    assert service.ingest_update(callback)['status'] == 'ok'
    with sf() as db:
        event = json.loads(db.query(TelegramUpdate).filter_by(update_id=638).one().payload)['_verified_event']
    assert event['source_request_id'] == 'tg-637'
    assert event['command'] == 'quote_skip'
    stale = {**callback, 'update_id': 639, 'callback_query': {
        **callback['callback_query'], 'id': 'stale-click',
        'message': {'message_id': 948, 'chat': {'id': 101, 'type': 'private'}}}}
    assert service.ingest_update(stale)['status'] == 'ignored'
    worker._executor.shutdown(wait=True)


def test_optional_menu_inline_chunk_edits_wait_without_artifact_lookup(monkeypatch):
    sf, telegram, service, worker = setup_queue()
    service.ingest_update({'update_id': 507, 'message': {'chat': {'id': 101, 'type': 'private'},
        'from': {'id': 101, 'is_bot': False}, 'text': 'thông tin báo giá'}})

    class Response:
        status_code = 200
        def json(self):
            return {**_optional_response(), 'request_id': 'tg-507'}

    monkeypatch.setattr('app.telegram.worker.httpx.post', lambda *_args, **_kwargs: Response())
    assert worker.process_pending_once() == 1
    assert [event[0] for event in telegram.events] == ['send', 'edit']
    assert telegram.events[1][4]['inline_keyboard'][0][0]['callback_data'] == 'qskip:' + 'a' * 24
    with sf() as db:
        row = db.query(TelegramUpdate).filter_by(update_id=507).one()
        assert row.status == 'processed' and row.delivery_status == 'delivered'


def test_known_inline_edit_rejection_sends_new_menu_without_reprocessing(monkeypatch):
    sf, telegram, service, worker = setup_queue()
    service.ingest_update({'update_id': 508, 'message': {'chat': {'id': 101, 'type': 'private'},
        'from': {'id': 101, 'is_bot': False}, 'text': 'thông tin báo giá'}})

    class Response:
        status_code = 200
        def json(self):
            return {**_optional_response(), 'request_id': 'tg-508'}

    edits = [False, True]
    def edit(chat_id, message_id, text, **kwargs):
        telegram.events.append(('edit', chat_id, message_id, text, kwargs))
        return edits.pop(0)
    telegram.edit_message_text = edit
    monkeypatch.setattr('app.telegram.worker.httpx.post', lambda *_args, **_kwargs: Response())
    assert worker.process_pending_once() == 1
    assert [event[0] for event in telegram.events] == ['send', 'edit', 'send', 'edit']
    assert telegram.events[2][3]['inline_keyboard'][0][0]['text'] == 'Bỏ qua'
    assert worker.process_pending_once() == 0


def test_unknown_inline_edit_result_never_sends_second_menu(monkeypatch):
    sf, telegram, service, worker = setup_queue()
    service.ingest_update({'update_id': 509, 'message': {'chat': {'id': 101, 'type': 'private'},
        'from': {'id': 101, 'is_bot': False}, 'text': 'thông tin báo giá'}})

    class Response:
        status_code = 200
        def json(self):
            return {**_optional_response(), 'request_id': 'tg-509'}

    def unknown_edit(*_args, **_kwargs):
        raise TelegramDeliveryUnknownError('mock edit timeout')
    telegram.edit_message_text = unknown_edit
    monkeypatch.setattr('app.telegram.worker.httpx.post', lambda *_args, **_kwargs: Response())
    assert worker.process_pending_once() == 1
    assert len([event for event in telegram.events if event[0] == 'send']) == 1
    with sf() as db:
        row = db.query(TelegramUpdate).filter_by(update_id=509).one()
        assert row.status == 'failed' and row.delivery_status == 'delivery_unknown'
    assert worker.process_pending_once() == 0


def test_known_inline_send_failure_says_draft_saved_and_no_odoo_quote(monkeypatch):
    sf, telegram, service, worker = setup_queue()
    service.ingest_update({'update_id': 510, 'message': {'chat': {'id': 101, 'type': 'private'},
        'from': {'id': 101, 'is_bot': False}, 'text': 'thông tin báo giá'}})

    class Response:
        status_code = 200
        def json(self):
            return {**_optional_response(), 'request_id': 'tg-510'}

    sends = 0
    def send(chat_id, text, **kwargs):
        nonlocal sends
        sends += 1
        if sends == 2:
            raise TelegramError('HTTP 400 rejected')
        return FakeTelegram.send_message(telegram, chat_id, text, **kwargs)
    edits = 0
    def edit(chat_id, message_id, text, **kwargs):
        nonlocal edits
        edits += 1
        telegram.events.append(('edit', chat_id, message_id, text, kwargs))
        return edits != 1
    telegram.send_message = send
    telegram.edit_message_text = edit
    monkeypatch.setattr('app.telegram.worker.httpx.post', lambda *_args, **_kwargs: Response())
    assert worker.process_pending_once() == 1
    assert 'Chưa tạo báo giá trên Odoo' in telegram.events[-1][3]
    with sf() as db:
        row = db.query(TelegramUpdate).filter_by(update_id=510).one()
        assert row.status == 'failed' and row.delivery_status == 'failed'


def test_inline_edit_http_rejection_is_known_but_timeout_is_unknown(monkeypatch):
    payloads = []
    class Rejected:
        status_code = 400
        def json(self):
            return {'ok': False, 'error_code': 400, 'description': 'Bad Request: message to edit not found'}
    def reject(_url, json, **_kwargs):
        payloads.append(json)
        return Rejected()
    client = TelegramClient('mock-token')
    button = [[{'text': 'Bỏ qua', 'callback_data': 'qskip:' + 'a' * 24}]]
    monkeypatch.setattr('app.telegram.client.httpx.post', reject)
    assert client.edit_message_text(101, 901, 'Menu', inline_keyboard=button) is False
    assert payloads[0]['reply_markup']['inline_keyboard'] == button
    def timeout(*_args, **_kwargs):
        raise httpx.ReadTimeout('mock timeout')
    monkeypatch.setattr('app.telegram.client.httpx.post', timeout)
    with pytest.raises(TelegramDeliveryUnknownError):
        client.edit_message_text(101, 901, 'Menu', inline_keyboard=button)


def test_confirmation_labels_and_optional_button_preserve_callback_contract():
    confirmation = normalize_agent_response({
        'messages': ['Chờ xác nhận tạo báo giá'],
        'confirmation_buttons': {'0': 'c_abcdef12'},
        'confirmation_labels': {'0': ['Tạo báo giá này', 'Huỷ tạo báo giá']},
    })
    chunk = agent_delivery_chunks(confirmation, lambda text: [text])[0]
    assert chunk['confirmation_id'] == 'c_abcdef12'
    assert chunk['confirmation_labels'] == ['Tạo báo giá này', 'Huỷ tạo báo giá']
    optional = normalize_agent_response({'messages': ['Chọn các mục muốn bổ sung'],
        'confirmation_buttons': {}, 'inline_buttons': {'0': [[
            {'text': 'Bỏ qua', 'callback_data': 'qskip:' + 'b' * 24}]]}})
    assert agent_delivery_chunks(optional, lambda text: [text])[0]['inline_keyboard'][0][0]['callback_data'] == 'qskip:' + 'b' * 24


def test_timeout_finishes_wait_message_without_sending_second_wait(monkeypatch):
    sf, telegram, service, worker = setup_queue()
    update = {'update_id': 504, 'message': {'chat': {'id': 101, 'type': 'private'},
              'from': {'id': 101, 'is_bot': False}, 'text': 'kiểm tra báo giá'}}
    service.ingest_update(update)

    def timeout(*_args, **_kwargs):
        raise httpx.ReadTimeout('mock timeout')

    monkeypatch.setattr('app.telegram.worker.httpx.post', timeout)
    for attempt in range(3):
        assert worker.process_pending_once() == 1
        if attempt < 2:
            with sf() as db:
                row = db.query(TelegramUpdate).filter_by(update_id=504).one()
                assert row.status == 'retry_wait'
                row.retry_at = datetime.now(UTC) - timedelta(seconds=1)
                db.commit()
    with sf() as db:
        row = db.query(TelegramUpdate).filter_by(update_id=504).one()
        assert row.status == 'failed'
    waits = [event for event in telegram.events if event[0] == 'send' and
             event[2] == 'Đang xử lý yêu cầu, bạn vui lòng đợi trong giây lát…']
    assert len(waits) == 1
    assert any(event[0] == 'edit' and 'quá thời gian chờ' in event[3] for event in telegram.events)


def test_pdf_result_sends_file_then_updates_wait_message(monkeypatch):
    sf, telegram, service, worker = setup_queue()
    service.ingest_update({'update_id': 505, 'message': {'chat': {'id': 101, 'type': 'private'},
        'from': {'id': 101, 'is_bot': False}, 'text': 'xem PDF báo giá'}})

    class Response:
        status_code = 200
        def json(self):
            return {'request_id': 'tg-505', 'messages': [],
                    'attachments': [{'artifact_id': 'mock-artifact', 'filename': 'S00097.pdf',
                                     'content_type': 'application/pdf'}]}

    monkeypatch.setattr('app.telegram.worker.httpx.post', lambda *_args, **_kwargs: Response())
    monkeypatch.setattr('app.reporting.artifacts.revalidate_for_delivery', lambda *_args, **_kwargs: None)
    monkeypatch.setattr('app.reporting.artifacts.load_artifact', lambda *_args, **_kwargs:
                        {'filename': 'S00097.pdf', 'content': b'%PDF-1.7', 'content_type': 'application/pdf'})
    assert worker.process_pending_once() == 1
    assert [event[0] for event in telegram.events] == ['send', 'document', 'edit']
    assert telegram.events[-1][3] == 'Đã xử lý yêu cầu. File đã được gửi bên dưới.'


def test_failed_text_edit_sends_result_and_closes_wait_when_retry_edit_succeeds(monkeypatch):
    sf, telegram, service, worker = setup_queue()
    service.ingest_update({'update_id': 506, 'message': {'chat': {'id': 101, 'type': 'private'},
        'from': {'id': 101, 'is_bot': False}, 'text': 'trạng thái báo giá'}})
    edits = [False, True]

    def edit(chat_id, message_id, text, **kwargs):
        telegram.events.append(('edit', chat_id, message_id, text, kwargs))
        return edits.pop(0)

    telegram.edit_message_text = edit

    class Response:
        status_code = 200
        def json(self):
            return {'request_id': 'tg-506', 'messages': ['Báo giá đang ở trạng thái nháp.']}

    monkeypatch.setattr('app.telegram.worker.httpx.post', lambda *_args, **_kwargs: Response())
    assert worker.process_pending_once() == 1
    assert [event[0] for event in telegram.events] == ['send', 'edit', 'send', 'edit']
    assert telegram.events[-1][3] == 'Đã xử lý yêu cầu. Kết quả được gửi ở tin tiếp theo.'


def test_quotation_confirmation_transport_changes_only_its_two_labels(monkeypatch):
    payloads = []

    class Response:
        status_code = 200
        def json(self):
            return {'ok': True, 'result': {'message_id': len(payloads)}}

    def send(_url, json, **_kwargs):
        payloads.append(json)
        return Response()

    monkeypatch.setattr('app.telegram.client.httpx.post', send)
    client = TelegramClient('mock-token')
    client.send_message(101, 'Xem trước', confirmation_id='c_abcdef12',
                        confirmation_labels=['Tạo báo giá này', 'Huỷ tạo báo giá'])
    client.send_message(101, 'Hành động khác', confirmation_id='c_abcdef34')
    first, second = [item['reply_markup']['inline_keyboard'][0] for item in payloads]
    assert [button['text'] for button in first] == ['Tạo báo giá này', 'Huỷ tạo báo giá']
    assert [button['callback_data'] for button in first] == ['confirm:c_abcdef12', 'cancel:c_abcdef12']
    assert [button['text'] for button in second] == ['Xác nhận', 'Từ chối']

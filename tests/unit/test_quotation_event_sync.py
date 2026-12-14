"""Quotation event polling and Telegram delivery use only mocked I/O."""
import json
import time
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.models import Base, TelegramConnection, User
from app.quotations import event_sync
from app.quotations.event_sync import (
    QuotationSyncCheckpoint, QuotationSyncNotice, deliver_notices, event_key,
    note_mentions, poll_note_mentions, poll_pending_requests,
    poll_approval_decisions, poll_sale_conversions,
    queue_notice, quotation_changes,
    quotation_snapshot,
)
from app.quotations.pdf_review import QuotationPdfToken
from app.quotations.tracking import QuotationRecordLink
from app.telegram.client import TelegramDeliveryUnknownError, TelegramError


def database():
    sf = sessionmaker(bind=create_engine('sqlite://'))
    Base.metadata.create_all(sf.kw['bind'])
    return sf


def test_mention_requires_odoo_partner_anchor_and_notification_recipient():
    body = ('<p>Hãy xem <a class="o_mail_redirect" data-oe-model="res.partner" '
            'data-oe-id="5863">@Giang</a> về số lượng.</p>')
    message = {'model': 'sale.order', 'message_type': 'comment',
               'body': body, 'partner_ids': [5863]}
    assert note_mentions(message) == ({5863}, 'Hãy xem @Giang về số lượng.')
    assert note_mentions({**message, 'partner_ids': []})[0] == set()
    assert note_mentions({**message, 'body': '<p>@Giang xem giúp</p>'})[0] == set()
    assert note_mentions({**message, 'model': 'purchase.order'})[0] == set()


def test_feedback_note_with_html_entities_is_verified_without_reposting():
    from app.quotations.pdf_review import _verified_feedback_note
    receipt = SimpleNamespace(created_at=time.time(), approver_user_id=27,
                              feedback_text='Giữ A & B, không dùng <mẫu>')
    expected_body = ('<p><b>Góp ý duyệt từ Giang:</b> '
                     'Giữ A &amp; B, không dùng &lt;mẫu&gt;</p>')
    adapter = SimpleNamespace(call=Mock(return_value=[{'id': 55, 'body': expected_body}]))
    assert _verified_feedback_note(adapter, receipt, {'id': 7}, 'Giang') == 55
    adapter.call.assert_called_once()


def test_odoo_note_intent_requires_explicit_edit_instruction():
    assert event_sync.explicit_change_request(
        '@Creator Yêu cầu chỉnh sửa: đổi số lượng lên 3')
    assert event_sync.explicit_change_request(
        'Đề nghị chỉnh sửa: đổi ngày giao hàng')
    assert event_sync.explicit_change_request('@Creator Chỉnh số lượng lên 6')
    assert not event_sync.explicit_change_request('Xem lại số lượng giúp tôi')
    assert not event_sync.explicit_change_request('Không cần chỉnh số lượng')


def test_snapshot_diff_reports_only_proven_old_and_new_values():
    before = quotation_snapshot({'partner_id': [11, 'Customer'], 'lines': [
        {'id': 7, 'product_id': [22, 'Bao tay'], 'product_uom_qty': 2, 'price_unit': 10}]})
    after = quotation_snapshot({'partner_id': [11, 'Customer'], 'lines': [
        {'id': 7, 'product_id': [22, 'Bao tay'], 'product_uom_qty': 3, 'price_unit': 10}]})
    assert quotation_changes(before, after) == [('Số lượng dòng #7', 2, 3)]


def test_old_approval_button_checks_odoo_line_version_before_polling(monkeypatch):
    from app.quotations import pdf_review
    from app.reporting.schemas import TelegramScope
    sf = database()
    token = 'v' * 24
    old_order = {'id': 7, 'name': 'S00007', 'state': 'draft',
                 'write_date': 'same-header', 'lines': [
                     {'id': 8, 'write_date': 'old-line', 'product_uom_qty': 2}]}
    changed_order = {**old_order, 'lines': [
        {'id': 8, 'write_date': 'new-line', 'product_uom_qty': 3}]}
    with sf() as db:
        db.add(QuotationPdfToken(token=token, role='approver', user_id=2,
            tenant='tenant', database='db', chat_id=202,
            telegram_binding_id='reviewer', order_id=7, order_name='S00007',
            company_id=3, order_version=pdf_review._order_version(old_order),
            message_id=50, active=1, created_at=time.time()))
        db.commit()
    monkeypatch.setattr(pdf_review, '_read_order_for_token', lambda *a: changed_order)
    ctx = SimpleNamespace(user=SimpleNamespace(id=2, tenant='tenant', database='db'))
    request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(
        settings=SimpleNamespace(), session_factory=sf)))
    scope = TelegramScope(telegram_user_id=202, chat_id=202,
                          telegram_binding_id='reviewer')
    assert pdf_review.decide_approval_pdf(request, ctx, 2,
        scope, token=token)['status'] == 'stale'


def test_notice_receipt_deduplicates_and_unknown_delivery_is_not_retried():
    sf = database()
    key = event_key('note', 1, 2)
    assert queue_notice(sf, key, 2, 200, 'Note')
    assert not queue_notice(sf, key, 2, 200, 'Note')
    client = Mock()
    client.send_message.side_effect = TelegramDeliveryUnknownError('timeout')
    assert deliver_notices(sf, client, now=100) == 0
    assert deliver_notices(sf, client, now=1000) == 0
    client.send_message.assert_called_once()
    with sf() as db:
        assert db.get(QuotationSyncNotice, key).status == 'unknown'


def test_edit_button_unknown_telegram_result_keeps_token_without_resend():
    sf = database()
    token = 'z' * 24
    with sf() as db:
        db.add(QuotationPdfToken(token=token, role='sale', user_id=1,
            tenant='tenant', database='db', chat_id=101,
            telegram_binding_id='creator', order_id=7, order_name='S00007',
            company_id=3, order_version='v1', active=1,
            created_at=time.time()))
        db.commit()
    key = event_key('odoo-note', 7, 101)
    assert queue_notice(sf, key, 1, 101, 'Yêu cầu chỉnh sửa: số lượng 3',
        tenant='tenant', database='db', order_id=7, company_id=3,
        keyboard=[[{'text': 'Chỉnh sửa', 'callback_data': 'qedit:' + token}]],
        preserve_text=True)
    telegram = Mock()
    telegram.send_message.side_effect = TelegramDeliveryUnknownError('timeout')
    assert deliver_notices(sf, telegram) == 0
    assert deliver_notices(sf, telegram) == 0
    telegram.send_message.assert_called_once()
    with sf() as db:
        assert db.get(QuotationSyncNotice, key).status == 'unknown'
        assert db.get(QuotationPdfToken, token).message_id is None


def test_definite_telegram_failure_retries_same_notice_without_second_event():
    sf = database()
    key = event_key('note', 3)
    assert queue_notice(sf, key, 2, 200, 'Note')
    client = Mock()
    client.send_message.side_effect = [TelegramError('rejected'), {'message_id': 81}]
    assert deliver_notices(sf, client, now=100) == 0
    assert deliver_notices(sf, client, now=120) == 0
    assert deliver_notices(sf, client, now=161) == 1
    with sf() as db:
        notice = db.get(QuotationSyncNotice, key)
        assert notice.status == 'sent' and notice.message_id == 81
    assert client.send_message.call_count == 2


def test_revoked_odoo_read_access_blocks_queued_mention_before_delivery(monkeypatch):
    sf = database()
    with sf() as db:
        db.add_all([
            User(id=2, tenant='tenant', database='db', odoo_uid=27,
                 login='reviewer', name='Reviewer'),
            TelegramConnection(user_id=2, telegram_user_id=202,
                               private_chat_id=202, binding_id='reviewer', status='connected'),
        ])
        db.commit()
    key = event_key('mention', 2)
    assert queue_notice(sf, key, 2, 202, 'Confidential note',
                        tenant='tenant', database='db', order_id=7, company_id=3)
    monkeypatch.setattr(event_sync, '_credentialed_service', lambda *a: Mock())
    monkeypatch.setattr(event_sync, '_can_read_order', lambda *a: False)
    telegram = Mock()
    assert deliver_notices(sf, telegram, settings=SimpleNamespace()) == 0
    telegram.send_message.assert_not_called()
    with sf() as db:
        assert db.get(QuotationSyncNotice, key).status == 'blocked'


def test_new_odoo_mention_reaches_only_linked_authorized_target_once(monkeypatch):
    sf = database()
    with sf() as db:
        db.add_all([
            User(id=1, tenant='tenant', database='db', odoo_uid=29,
                 partner_id=131505, login='sale', name='Sale'),
            User(id=2, tenant='tenant', database='db', odoo_uid=2,
                 partner_id=3, login='tagged', name='Phương'),
            TelegramConnection(user_id=1, telegram_user_id=101,
                               private_chat_id=101, binding_id='sale', status='connected'),
            TelegramConnection(user_id=2, telegram_user_id=202,
                               private_chat_id=202, binding_id='tagged', status='connected'),
        ])
        db.commit()
    source = SimpleNamespace(id=1, tenant='tenant', database='db')
    settings = SimpleNamespace()
    body = ('<p>Kiểm tra <a class="o_mail_redirect" data-oe-model="res.partner" '
            'data-oe-id="3">@Phương</a></p>')
    calls = []

    def rpc(model, method, args, *a, **kw):
        calls.append((model, method))
        if model == 'mail.message':
            if kw.get('order') == 'id desc':
                return [{'id': 100}]
            return ([{'id': 101, 'model': 'sale.order', 'res_id': 7,
                      'body': body, 'partner_ids': [3],
                      'message_type': 'comment', 'author_id': [131505, 'Sale']}]
                    if args[0][-1] == ('id', '>', 100) else [])
        if model == 'sale.order':
            return [{'id': 7, 'name': 'S00007', 'company_id': [3, 'Company'],
                     'create_uid': [29, 'Sale']}]
        raise AssertionError((model, method))

    service = SimpleNamespace(_rpc=rpc)
    target = SimpleNamespace(_rpc=lambda *a, **kw: [{'partner_id': [3, 'Phương']}])
    monkeypatch.setattr(event_sync, '_credentialed_service', lambda *a: target)
    monkeypatch.setattr(event_sync, '_can_read_order', lambda *a: True)
    assert poll_note_mentions(sf, settings, source, service) == 0  # baseline
    assert poll_note_mentions(sf, settings, source, service) == 1
    assert poll_note_mentions(sf, settings, source, service) == 0
    client = Mock()
    client.send_message.return_value = {'message_id': 555}
    assert deliver_notices(sf, client) == 1
    client.send_message.assert_called_once()
    assert client.send_message.call_args.args[0] == 202
    assert 'S00007' in client.send_message.call_args.args[1]


def test_unlinked_tag_is_reported_to_linked_sale_once(monkeypatch):
    sf = database()
    source = SimpleNamespace(id=1, tenant='tenant', database='db')
    body = ('<p>Xem <a class="o_mail_redirect" data-oe-model="res.partner" '
            'data-oe-id="3">@Phương</a></p>')

    def rpc(model, method, args, *a, **kw):
        if model == 'mail.message':
            if kw.get('order') == 'id desc':
                return [{'id': 100}]
            return [{'id': 101, 'model': 'sale.order', 'res_id': 7,
                     'body': body, 'partner_ids': [3],
                     'message_type': 'comment'}] if args[0][-1] == ('id', '>', 100) else []
        if model == 'sale.order':
            return [{'id': 7, 'name': 'S00007', 'company_id': [3, 'Company'],
                     'create_uid': [29, 'Sale']}]
        if model == 'res.partner':
            assert args == [[('id', 'in', [3])]]
            return [{'id': 3, 'display_name': 'Nguyễn Thiên Phương'}]
        raise AssertionError(model)

    monkeypatch.setattr(event_sync, '_local_recipient',
                        lambda *a, **kw: (None if kw.get('partner_id') else
                        {'id': 1, 'name': 'Sale', 'chat_id': 101}))
    service = SimpleNamespace(_rpc=rpc)
    assert poll_note_mentions(sf, SimpleNamespace(), source, service) == 0
    assert poll_note_mentions(sf, SimpleNamespace(), source, service) == 0
    assert poll_note_mentions(sf, SimpleNamespace(), source, service) == 0
    with sf() as db:
        notices = db.query(QuotationSyncNotice).all()
        assert len(notices) == 1
        assert notices[0].chat_id == 101
        assert 'chưa chuyển Telegram' in notices[0].text
        assert 'Nguyễn Thiên Phương' in notices[0].text
        assert 'chưa có tài khoản Gateway' in notices[0].text
        assert 'Odoo partner #3' not in notices[0].text


def test_odoo_web_request_sends_one_pdf_to_current_reviewer_and_binds_creator(monkeypatch):
    from app.business import quotation_approval
    from app.quotations import approval, pdf_review
    sf = database()
    with sf() as db:
        db.add_all([
            User(id=1, tenant='tenant', database='db', odoo_uid=5,
                 login='creator', name='Creator'),
            User(id=2, tenant='tenant', database='db', odoo_uid=11,
                 login='reviewer', name='Reviewer'),
            TelegramConnection(user_id=1, telegram_user_id=101,
                               private_chat_id=101, binding_id='creator', status='connected'),
            TelegramConnection(user_id=2, telegram_user_id=202,
                               private_chat_id=202, binding_id='reviewer', status='connected'),
        ])
        db.commit()
    order = {'id': 7, 'name': 'S00007', 'state': 'draft',
             'write_date': 'v1', 'company_id': [3, 'Company'],
             'create_uid': [5, 'Creator'], 'lines': []}
    state = {'status': 'pending', 'rules': [{'id': 14, 'notification_order': 1,
              'approver_ids': [11], 'can_validate': True}], 'entries': [],
             'requests': [{'id': 99, 'rule_id': [14, 'Step 1'], 'res_id': 7}]}
    adapter = Mock()
    adapter.inspect.return_value = state
    adapter.call.return_value = [{'id': 11, 'name': 'Reviewer'}]
    monkeypatch.setattr(approval, 'QuotationApproval', lambda *a: adapter)
    monkeypatch.setattr(pdf_review, '_read_order_for_token', lambda *a: order)
    monkeypatch.setattr(pdf_review, '_can_receive_approval', lambda *a: True)
    monkeypatch.setattr(pdf_review, 'render_quotation_pdf',
                        lambda *a: ('S00007.pdf', b'%PDF-mock'))
    monkeypatch.setattr(quotation_approval, 'commercial_snapshot', lambda *a: 'digest')
    monkeypatch.setattr(event_sync, '_credentialed_service', lambda *a: Mock())
    monkeypatch.setattr(event_sync, '_can_read_order', lambda *a: True)
    calls = []

    def rpc(uid, secret, model, method, args, kwargs):
        calls.append((model, method))
        assert method == 'search_read'
        if model == 'studio.approval.request':
            return ([{'id': 98}] if kwargs.get('order') == 'id desc' else
                    [{'id': 99, 'res_id': 7, 'rule_id': [14, 'Step 1']}]
                    if args[0][0][2] < 99 else [])
        if model == 'studio.approval.rule':
            return [{'id': 14}]
        if model == 'sale.order':
            return [{**order, 'user_id': [99, 'Different salesperson']}]
        raise AssertionError(model)

    client = SimpleNamespace(execute=rpc)
    user = SimpleNamespace(id=1, tenant='tenant', database='db', odoo_uid=5,
                           name='Creator')
    ctx = SimpleNamespace(user=user, service=SimpleNamespace(client=client),
                          secret='mock', session_factory=sf, default_company_id=3,
                          call=lambda model, method, args, kwargs:
                              rpc(5, 'mock', model, method, args, kwargs))
    telegram = Mock()
    telegram.send_document.return_value = {'message_id': 55}
    settings = SimpleNamespace(TELEGRAM_BOT_TOKEN='mock',
                               ENABLE_QUOTATION_APPROVAL_FLOW=True)
    request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(
        settings=settings, session_factory=sf)))
    assert poll_pending_requests(request, ctx, sf, telegram) == 0
    assert poll_pending_requests(request, ctx, sf, telegram) == 1
    assert poll_pending_requests(request, ctx, sf, telegram) == 0
    telegram.send_document.assert_called_once()
    assert telegram.send_document.call_args.args[0] == 202
    buttons = telegram.send_document.call_args.kwargs['inline_keyboard'][0]
    assert [button['text'] for button in buttons] == ['Phê duyệt', 'Huỷ duyệt']
    with sf() as db:
        reviewer = db.query(QuotationPdfToken).filter_by(role='approver', order_id=7).one()
        assert reviewer.requester_user_id == 1 and reviewer.requester_chat_id == 101
        assert db.query(QuotationPdfToken).filter_by(role='sale', order_id=7,
                                                     user_id=1).count() == 1
    assert all(method == 'search_read' for _, method in calls)


@pytest.mark.parametrize('explicit', [True, False])
def test_odoo_mention_request_edit_buttons_only_creator_and_withdraws_on_click(monkeypatch, explicit):
    from app.quotations import approval, pdf_review
    sf = database()
    with sf() as db:
        db.add_all([
            User(id=1, tenant='tenant', database='db', odoo_uid=5,
                 partner_id=111, login='creator', name='Creator'),
            User(id=2, tenant='tenant', database='db', odoo_uid=11,
                 partner_id=222, login='reviewer', name='Reviewer'),
            TelegramConnection(user_id=1, telegram_user_id=101,
                               private_chat_id=101, binding_id='creator', status='connected'),
            TelegramConnection(user_id=2, telegram_user_id=202,
                               private_chat_id=202, binding_id='reviewer', status='connected'),
            QuotationPdfToken(token='a'*24, role='approver', user_id=2,
                tenant='tenant', database='db', chat_id=202,
                telegram_binding_id='reviewer', order_id=7, order_name='S00007',
                company_id=3, order_version='v1', message_id=50,
                active=1, created_at=time.time()),
        ])
        db.commit()
    instruction = ('Yêu cầu chỉnh sửa: đổi số lượng lên 3' if explicit
                   else 'Xem lại số lượng giúp tôi')
    body = ('<p><a class="o_mail_redirect" data-oe-model="res.partner" '
            'data-oe-id="111">@Creator</a> ' + instruction + '</p>')
    order = {'id': 7, 'name': 'S00007', 'state': 'draft',
             'write_date': 'v1', 'company_id': [3, 'Company'],
             'create_uid': [5, 'Creator'], 'lines': []}
    source = SimpleNamespace(id=2, odoo_uid=11, tenant='tenant', database='db')
    current = {'pending': True}

    def rpc(model, method, args, *a, **kw):
        if model == 'mail.message':
            return ([{'id': 100}] if kw.get('order') == 'id desc' else
                    [{'id': 101, 'model': 'sale.order', 'res_id': 7,
                      'body': body, 'partner_ids': [111], 'message_type': 'comment',
                      'author_id': [222, 'Reviewer'],
                      'create_uid': [11, 'Reviewer']}]
                    if args[0][-1] == ('id', '>', 100) else [])
        if model == 'sale.order':
            return [order]
        raise AssertionError(model)

    class Studio:
        def inspect(self, *a):
            return {'status': 'pending' if current['pending'] else 'not_requested',
                    'rules': [{'id': 14, 'notification_order': 1,
                               'approver_ids': [11], 'can_validate': True}],
                    'entries': [], 'requests': [{'id': 99}] if current['pending'] else []}

        def call(self, model, method, args):
            assert (model, method, args) == ('studio.approval.request', 'unlink', [[99]])
            current['pending'] = False
            return True

    studio = Studio()
    monkeypatch.setattr(approval, 'QuotationApproval', lambda *a: studio)
    monkeypatch.setattr(pdf_review, '_read_order_for_token', lambda *a: order)
    monkeypatch.setattr(event_sync, '_credentialed_service',
                        lambda *a: SimpleNamespace(_rpc=lambda *x, **kw: [
                            {'partner_id': [111, 'Creator']}]))
    monkeypatch.setattr(event_sync, '_can_read_order', lambda *a: True)
    service = SimpleNamespace(_rpc=rpc, client=Mock())
    ctx = SimpleNamespace(user=source, service=service, secret='mock')
    settings = SimpleNamespace()
    assert poll_note_mentions(sf, settings, source, service, ctx=ctx) == 0
    assert poll_note_mentions(sf, settings, source, service, ctx=ctx) == 1
    with sf() as db:
        notice = db.query(QuotationSyncNotice).one()
        assert instruction in notice.text
        assert bool(notice.keyboard_json) is explicit
        assert db.get(QuotationPdfToken, 'a'*24).active == (0 if explicit else 1)
    telegram = Mock()
    telegram.send_message.return_value = {'message_id': 60}
    assert deliver_notices(sf, telegram) == 1
    if not explicit:
        assert 'inline_keyboard' not in telegram.send_message.call_args.kwargs
        with sf() as db:
            assert db.query(event_sync.QuotationOdooEditRequest).count() == 0
        return
    button = telegram.send_message.call_args.kwargs['inline_keyboard'][0][0]
    token = button['callback_data'].split(':', 1)[1]
    with sf() as db:
        row = db.get(QuotationPdfToken, token)
        assert row.message_id == 60 and row.user_id == 1
    creator_ctx = SimpleNamespace(user=SimpleNamespace(id=1, odoo_uid=5,
        tenant='tenant', database='db'), service=SimpleNamespace(client=Mock()),
        secret='mock')
    monkeypatch.setattr(pdf_review, 'QuotationService', lambda *a: Mock())
    monkeypatch.setattr(pdf_review, 'read_approval_status',
                        lambda *a: {'status': 'pending'})
    request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(
        settings=SimpleNamespace(ENABLE_QUOTATION_APPROVAL_FLOW=True),
        session_factory=sf)))
    from app.reporting.schemas import TelegramScope
    with pytest.raises(pdf_review.QuotationValidationError):
        pdf_review.edit_sale_pdf(request, creator_ctx, 1,
            TelegramScope(telegram_user_id=101, chat_id=101,
                          telegram_binding_id='creator'),
            token=token, line_id=999, quantity=3)
    assert current['pending'] is True
    assert event_sync.open_odoo_note_edit_request(sf, creator_ctx, row, order)['status'] == 'ready'
    assert current['pending'] is False


def test_external_edit_pdf_allows_creator_to_edit_again_without_duplicate_pdf(monkeypatch):
    from app.quotations import approval, pdf_review
    sf = database()
    order = {'id': 7, 'name': 'S00007', 'state': 'draft',
             'write_date': 'new', 'create_uid': [5, 'Creator'], 'lines': []}
    version = pdf_review._order_version(order)
    with sf() as db:
        db.add_all([
            QuotationPdfToken(token='s'*24, role='sale', user_id=1,
                tenant='tenant', database='db', chat_id=101,
                telegram_binding_id='creator', order_id=7, order_name='S00007',
                company_id=3, order_version=version, message_id=80,
                active=1, created_at=time.time()),
            QuotationPdfToken(token='m'*24, role='odoo_edit', user_id=1,
                tenant='tenant', database='db', chat_id=101,
                telegram_binding_id='creator', order_id=7, order_name='S00007',
                company_id=3, order_version=version, message_id=80,
                active=0, created_at=time.time()),
        ])
        db.commit()
    state = {'pending': True}

    class Studio:
        def inspect(self, *a):
            return {'status': 'pending' if state['pending'] else 'not_requested',
                    'entries': [], 'requests': [{'id': 99}] if state['pending'] else []}

        def call(self, model, method, args):
            assert (model, method, args) == ('studio.approval.request', 'unlink', [[99]])
            state['pending'] = False
            return True

    monkeypatch.setattr(approval, 'QuotationApproval', lambda *a: Studio())
    ctx = SimpleNamespace(user=SimpleNamespace(id=1, odoo_uid=5,
        tenant='tenant', database='db'), service=SimpleNamespace(client=Mock()),
        secret='mock')
    with sf() as db:
        sale = db.get(QuotationPdfToken, 's'*24)
        assert event_sync.open_odoo_note_edit_request(sf, ctx, sale, order)['status'] == 'ready'
        event_sync.record_odoo_note_telegram_edit(sf, sale, order)
    assert state['pending'] is False
    with sf() as db:
        checkpoint = db.get(QuotationSyncCheckpoint,
            event_key('quote-edit-checkpoint-v1', 'tenant', 'db', 7))
        assert checkpoint.order_version == version


@pytest.mark.parametrize('current_reviewer', [True, False])
@pytest.mark.parametrize('note_request', [True, False])
def test_direct_edit_invalidates_old_review_and_sends_new_sale_pdf(monkeypatch, current_reviewer, note_request):
    from app.quotations import pdf_review
    sf = database()
    with sf() as db:
        db.add_all([
            User(id=1, tenant='tenant', database='db', odoo_uid=29,
                 partner_id=131505, login='sale', name='Sale'),
            User(id=2, tenant='tenant', database='db', odoo_uid=27,
                 partner_id=5863, login='reviewer', name='Reviewer'),
            TelegramConnection(user_id=1, telegram_user_id=101,
                               private_chat_id=101, binding_id='sale', status='connected'),
            TelegramConnection(user_id=2, telegram_user_id=202,
                               private_chat_id=202, binding_id='reviewer', status='connected'),
            QuotationPdfToken(token='a'*24, role='sale', user_id=1,
                tenant='tenant', database='db', chat_id=101,
                telegram_binding_id='sale', order_id=7, order_name='S00007',
                company_id=3, order_version='old', message_id=50,
                active=1, created_at=100),
            QuotationPdfToken(token='b'*24, role='approver', user_id=2,
                tenant='tenant', database='db', chat_id=202,
                telegram_binding_id='reviewer', order_id=7, order_name='S00007',
                company_id=3, order_version='old', message_id=51,
                active=0 if note_request else 1, created_at=101),
        ])
        if note_request:
            db.add(event_sync.QuotationOdooEditRequest(
                key=event_key('manual-note', 7), tenant='tenant', database='db',
                order_id=7, company_id=3, creator_user_id=1, note_id=105,
                author_uid=27, order_version='old', request_ids_json='[99]',
                sale_token='a'*24, status='pending', created_at=101))
        db.commit()
    old = {'id': 7, 'name': 'S00007', 'state': 'draft', 'write_date': 'old',
           'lines': [{'id': 8, 'write_date': 'old', 'product_id': [22, 'Bao tay'],
                      'product_uom_qty': 2, 'price_unit': 10,
                      'write_uid': [29, 'Sale']}]}
    current = {'id': 7, 'name': 'S00007', 'state': 'draft', 'write_date': 'new',
               'lines': [{'id': 8, 'write_date': 'new', 'product_id': [22, 'Bao tay'],
                          'product_uom_qty': 3, 'price_unit': 10,
                          'write_uid': [27, 'Reviewer']}]}
    with sf() as db:
        db.add(QuotationSyncCheckpoint(key=event_key('quote-edit-checkpoint-v1',
            'tenant', 'db', 7), tenant='tenant', database='db', user_id=1,
            order_id=7, order_version='old',
            snapshot_json=json.dumps(quotation_snapshot(old)),
            message_cursor=0, entry_cursor=0, initialized_at=100))
        db.commit()
    user = SimpleNamespace(id=1, odoo_uid=29, tenant='tenant', database='db',
                           telegram_connection=SimpleNamespace(
                               telegram_user_id=101, private_chat_id=101,
                               binding_id='sale'))
    ctx = SimpleNamespace(user=user, service=SimpleNamespace(client=Mock()), secret='secret')
    request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(
        settings=SimpleNamespace(), session_factory=sf)))
    monkeypatch.setattr(pdf_review, '_read_order_for_token', lambda *a: current)
    monkeypatch.setattr(event_sync, '_can_read_order', lambda *a: True)
    monkeypatch.setattr(event_sync, '_credentialed_service', lambda *a: Mock())
    monkeypatch.setattr('app.quotations.approval.QuotationApproval',
                        lambda *a: SimpleNamespace(inspect=lambda *a: {
                            'status': 'pending', 'entries': [], 'rules': [{
                                'id': 14, 'notification_order': 1,
                                'approver_ids': [27] if current_reviewer else [30],
                                'approval_group_id': False}]}))
    monkeypatch.setattr('app.quotations.pdf.render_quotation_pdf',
                        lambda *a: ('S00007.pdf', b'%PDF-mock'))
    monkeypatch.setattr(pdf_review, 'issue_sale_pdf_token', lambda *a, **kw: 'c'*24)
    monkeypatch.setattr(pdf_review, 'mark_pdf_token_delivered', lambda *a: None)
    client = Mock()
    client.send_document.return_value = {'message_id': 80}
    assert event_sync.poll_external_edits(request, ctx, sf, client) == 1
    assert client.send_document.call_count == 1
    keyboard = client.send_document.call_args.kwargs['inline_keyboard']
    assert [button['text'] for button in keyboard[0]] == ['Xác nhận gửi duyệt']
    with sf() as db:
        assert db.get(QuotationPdfToken, 'b'*24).active == 0
        notices = db.query(QuotationSyncNotice).all()
        assert len(notices) == (1 if current_reviewer else 0)
        if current_reviewer:
            assert '2 → 3' in notices[0].text
            assert 'Reviewer' in notices[0].text
    assert event_sync.poll_external_edits(request, ctx, sf, client) == 0
    client.send_document.assert_called_once()
    from app.reporting.schemas import TelegramScope
    assert pdf_review.decide_approval_pdf(request, ctx, 2,
        TelegramScope(telegram_user_id=202, chat_id=202,
                      telegram_binding_id='reviewer'), token='b'*24)['status'] == 'stale'


def test_direct_odoo_decision_distinguishes_step_approved_and_sale(monkeypatch):
    from app.quotations import approval as approval_module
    sf = database()
    with sf() as db:
        db.add_all([
            User(id=1, tenant='tenant', database='db', odoo_uid=29,
                 login='sale', name='Sale'),
            TelegramConnection(user_id=1, telegram_user_id=101,
                               private_chat_id=101, binding_id='sale', status='connected'),
        ])
        db.commit()
    source = SimpleNamespace(id=1, tenant='tenant', database='db')
    current = {'entry': 100, 'state': 'pending', 'order_state': 'draft'}

    def rpc(model, method, args, *a, **kw):
        if model == 'studio.approval.entry':
            if kw.get('order') == 'id desc':
                return [{'id': 99}]
            return ([{'id': current['entry'], 'res_id': 7,
                      'rule_id': [14, 'Step 1'], 'user_id': [27, 'Giang'],
                      'approved': True}]
                    if args[0][-1][2] < current['entry'] else [])
        if model == 'studio.approval.rule':
            return [{'id': 14}]
        if model == 'sale.order':
            return [{'name': 'S00007', 'state': current['order_state'],
                     'company_id': [3, 'Company'], 'create_uid': [29, 'Sale'],
                     'user_id': [88, 'Different salesperson']}]
        raise AssertionError((model, method))

    class FakeApproval:
        def __init__(self, *a):
            pass

        def inspect(self, *a):
            return {'status': current['state']}

    monkeypatch.setattr(approval_module, 'QuotationApproval', FakeApproval)
    service = SimpleNamespace(_rpc=rpc, client=Mock(), uid=29, secret='secret')
    assert poll_approval_decisions(sf, source, service) == 0
    assert poll_approval_decisions(sf, source, service) == 1
    current.update(entry=101, state='approved')
    assert poll_approval_decisions(sf, source, service) == 1
    current.update(entry=102, order_state='sale')
    assert poll_approval_decisions(sf, source, service) == 1
    with sf() as db:
        texts = [item.text for item in db.query(QuotationSyncNotice).order_by(
            QuotationSyncNotice.created_at, QuotationSyncNotice.key)]
    assert any('một bước' in text for text in texts)
    assert any('đủ bước' in text and 'chưa xác nhận đơn bán' in text for text in texts)
    assert any('đơn bán' in text and 'đã thành' in text for text in texts)
    from app.quotations.interaction import QuoteApprovalDelivery
    with sf() as db:
        db.add(QuotationPdfToken(token='x'*24, role='approver', user_id=2,
            tenant='tenant', database='db', chat_id=202,
            telegram_binding_id='reviewer', order_id=7, order_name='S00007',
            company_id=3, order_version='v1', active=0,
            created_at=time.time()))
        db.add(QuoteApprovalDelivery(token='qac_' + 'x'*24,
            pdf_token='x'*24, rule_id=14, approver_user_id=27,
            order_id=7, company_id=3, version='v1', chat_id=202,
            telegram_user_id=202, binding_id='reviewer', status='approved',
            odoo_entry_id=103, created_at=time.time()))
        db.commit()
    current.update(entry=103, order_state='draft')
    assert poll_approval_decisions(sf, source, service) == 0


def test_later_odoo_sale_conversion_notifies_once_without_replaying_history():
    sf = database()
    with sf() as db:
        db.add(QuotationPdfToken(token='e'*24, role='sale', user_id=1,
            tenant='tenant', database='db', chat_id=101,
            telegram_binding_id='sale', order_id=7, order_name='S00007',
            company_id=3, order_version='v1', message_id=50,
            active=1, created_at=100))
        db.commit()
    source = SimpleNamespace(id=1, tenant='tenant', database='db')
    state = {'value': 'draft'}
    service = SimpleNamespace(_rpc=lambda *a, **kw: [
        {'id': 7, 'name': 'S00007', 'state': state['value']}])
    assert poll_sale_conversions(sf, source, service) == 0
    with sf() as db:
        db.add(QuotationSyncCheckpoint(key=event_key('quote-edit-checkpoint-v1',
            'tenant', 'db', 7), tenant='tenant', database='db', user_id=1,
            order_id=7, order_version='v1',
            snapshot_json=json.dumps({'header': {'state': 'draft'}, 'lines': {}}),
            message_cursor=0, entry_cursor=0, initialized_at=100))
        db.commit()
    state['value'] = 'sale'
    assert poll_sale_conversions(sf, source, service) == 1
    assert poll_sale_conversions(sf, source, service) == 0
    with sf() as db:
        notices = db.query(QuotationSyncNotice).all()
        assert len(notices) == 1 and 'đơn bán' in notices[0].text


def test_sale_click_on_new_pdf_reopens_old_studio_request_once(monkeypatch):
    from app.quotations import pdf_review
    from app.reporting.schemas import TelegramScope
    sf = database()
    with sf() as db:
        db.add_all([
            QuotationPdfToken(token='f'*24, role='sale', user_id=1,
                tenant='tenant', database='db', chat_id=101,
                telegram_binding_id='sale', order_id=7, order_name='S00007',
                company_id=3, order_version='new', message_id=80,
                active=1, created_at=time.time()),
            QuotationPdfToken(token='e'*24, role='odoo_edit', user_id=1,
                tenant='tenant', database='db', chat_id=101,
                telegram_binding_id='sale', order_id=7, order_name='S00007',
                company_id=3, order_version='new', message_id=80,
                active=0, created_at=time.time()),
        ])
        db.commit()
    order = {'id': 7, 'name': 'S00007', 'state': 'draft', 'write_date': 'new',
             'lines': [], 'company_id': [3, 'Company']}
    monkeypatch.setattr(pdf_review, '_read_order_for_token', lambda *a: order)
    monkeypatch.setattr(pdf_review, '_order_version', lambda *a: 'new')
    monkeypatch.setattr(pdf_review, '_feedback_edit_required', lambda *a: False)
    monkeypatch.setattr(pdf_review, 'review_key', lambda *a: 'review-key')
    monkeypatch.setattr(pdf_review, 'commercial_snapshot', lambda *a: 'digest')
    monkeypatch.setattr(pdf_review, '_deliver_pending_approval_pdfs',
                        lambda *a, **kw: (1, 0, [], [], ['Giang'], [], []))

    class Studio:
        pending = True
        unlinks = 0

        def __init__(self, *a):
            pass

        def inspect(self, *a):
            return {'status': 'pending' if self.pending else 'not_requested',
                    'entries': [],
                    'requests': [{'id': 91}] if self.pending else []}

        def call(self, model, method, args):
            assert (model, method, args) == ('studio.approval.request', 'unlink', [[91]])
            self.pending = False
            self.unlinks += 1
            return True

        def request(self, *a):
            self.pending = True
            return self.inspect()

    studio = Studio()
    monkeypatch.setattr(pdf_review, 'QuotationApproval', lambda *a: studio)
    monkeypatch.setattr(pdf_review, 'BusinessService', lambda *a: SimpleNamespace(company_id=3))
    settings = SimpleNamespace(ENABLE_QUOTATION_APPROVAL_FLOW=True,
                               ENABLE_QUOTATION_EVENT_SYNC=False,
                               TELEGRAM_BOT_TOKEN='mock')
    request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(
        settings=settings, session_factory=sf)))
    ctx = SimpleNamespace(user=SimpleNamespace(id=1, tenant='tenant',
        database='db', odoo_uid=29, name='Sale'),
        service=SimpleNamespace(client=Mock()), secret='secret')
    scope = TelegramScope(telegram_user_id=101, chat_id=101,
                          telegram_binding_id='sale')
    assert pdf_review.submit_pdf_approval(request, ctx, 1, scope, 'f'*24)['status'] == 'sent'
    assert studio.unlinks == 1
    with sf() as db:
        assert db.get(QuotationPdfToken, 'e'*24).active == 1


def test_direct_edit_pdf_definite_failure_keeps_recovery_marker(monkeypatch):
    from app.quotations import pdf_review
    sf = database()
    with sf() as db:
        db.add_all([
            User(id=1, tenant='tenant', database='db', odoo_uid=29,
                 login='sale', name='Sale'),
            TelegramConnection(user_id=1, telegram_user_id=101,
                               private_chat_id=101, binding_id='sale', status='connected'),
            QuotationPdfToken(token='a'*24, role='sale', user_id=1,
                tenant='tenant', database='db', chat_id=101,
                telegram_binding_id='sale', order_id=7, order_name='S00007',
                company_id=3, order_version='old', message_id=50,
                active=1, created_at=100),
            QuotationPdfToken(token='b'*24, role='approver', user_id=2,
                tenant='tenant', database='db', chat_id=202,
                telegram_binding_id='reviewer', order_id=7, order_name='S00007',
                company_id=3, order_version='old', message_id=51,
                active=1, created_at=101),
        ])
        db.add(QuotationSyncCheckpoint(key=event_key('quote-edit-checkpoint-v1',
            'tenant', 'db', 7), tenant='tenant', database='db', user_id=1,
            order_id=7, order_version='old', snapshot_json=json.dumps(
                quotation_snapshot({'state': 'draft', 'lines': [
                    {'id': 8, 'product_uom_qty': 2}]})),
            message_cursor=0, entry_cursor=0, initialized_at=100))
        db.commit()
    current = {'id': 7, 'name': 'S00007', 'state': 'draft', 'write_date': 'new',
               'lines': [{'id': 8, 'write_date': 'new', 'product_uom_qty': 3,
                          'write_uid': [29, 'Sale']}]}
    ctx = SimpleNamespace(user=SimpleNamespace(id=1, odoo_uid=29, tenant='tenant',
        database='db', telegram_connection=SimpleNamespace(telegram_user_id=101,
            private_chat_id=101, binding_id='sale')),
        service=SimpleNamespace(client=Mock()), secret='secret')
    request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(
        settings=SimpleNamespace(), session_factory=sf)))
    monkeypatch.setattr(pdf_review, '_read_order_for_token', lambda *a: current)
    monkeypatch.setattr('app.quotations.approval.QuotationApproval',
                        lambda *a: SimpleNamespace(inspect=lambda *a: {'status': 'pending'}))
    monkeypatch.setattr('app.quotations.pdf.render_quotation_pdf',
                        lambda *a: ('S00007.pdf', b'%PDF-mock'))
    monkeypatch.setattr(pdf_review, 'issue_sale_pdf_token', lambda *a, **kw: 'c'*24)
    client = Mock()
    client.send_document.side_effect = TelegramError('rejected')
    assert event_sync.poll_external_edits(request, ctx, sf, client) == 0
    marker = event_key('quote-external-pdf-v1', 'tenant', 'db', 7,
                       pdf_review._order_version(current))[:24]
    with sf() as db:
        assert db.get(QuotationPdfToken, marker).active == 2
        assert db.get(QuotationPdfToken, 'b'*24).active == 0
        assert any('Gửi lại PDF' in n.text for n in db.query(QuotationSyncNotice).all())
    assert event_sync.poll_external_edits(request, ctx, sf, client) == 0
    client.send_document.assert_called_once()


def test_manual_pdf_recovery_keeps_approval_button_without_odoo_write(monkeypatch):
    from app.quotations import pdf_review
    from app.reporting.schemas import TelegramScope
    sf = database()
    current = {'id': 7, 'name': 'S00007', 'state': 'draft',
               'write_date': 'new', 'lines': []}
    version = pdf_review._order_version(current)
    marker_key = 'e'*24
    with sf() as db:
        db.add(User(id=1, tenant='tenant', database='db', odoo_uid=29,
                    login='sale', name='Sale'))
        db.add(TelegramConnection(user_id=1, telegram_user_id=101,
                                  private_chat_id=101, binding_id='sale',
                                  status='connected'))
        db.add(QuotationRecordLink(user_id=1, operation_id='op_7',
            tenant='tenant', database='db', order_id=7, company_id=3,
            created_at=100))
        db.add(QuotationPdfToken(token=marker_key, role='odoo_edit', user_id=1,
            tenant='tenant', database='db', chat_id=101,
            telegram_binding_id='sale', order_id=7, order_name='S00007',
            company_id=3, order_version=version, message_id=None,
            active=2, created_at=100))
        db.commit()
    service = Mock()
    service._companies.return_value = (3, [3])
    monkeypatch.setattr(pdf_review, 'QuotationService', lambda *a: service)
    monkeypatch.setattr(pdf_review, '_read_order_for_token', lambda *a: current)
    monkeypatch.setattr(pdf_review, 'read_approval_status',
                        lambda *a: {'status': 'pending'})
    monkeypatch.setattr(pdf_review, '_feedback_edit_required', lambda *a: False)
    monkeypatch.setattr(pdf_review, 'render_quotation_pdf',
                        lambda *a: ('S00007.pdf', b'%PDF-mock'))
    monkeypatch.setattr(pdf_review, 'issue_sale_pdf_token', lambda *a, **kw: 'c'*24)
    monkeypatch.setattr(pdf_review, 'mark_pdf_token_delivered', lambda *a: None)
    client = Mock()
    client.send_document.return_value = {'message_id': 82}
    monkeypatch.setattr(pdf_review, 'TelegramClient', lambda *a: client)
    ctx = SimpleNamespace(user=SimpleNamespace(id=1, tenant='tenant',
        database='db', odoo_uid=29), service=SimpleNamespace(client=Mock()),
        secret='secret')
    request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(
        settings=SimpleNamespace(TELEGRAM_BOT_TOKEN='mock',
                                 ENABLE_QUOTATION_APPROVAL_FLOW=True),
        session_factory=sf)))
    scope = TelegramScope(telegram_user_id=101, chat_id=101,
                          telegram_binding_id='sale')
    result = pdf_review.retry_sale_pdf(request, ctx, 1, scope,
                                       order_id=7, company_id=3)
    assert result['status'] == 'sent'
    assert [button['text'] for button in client.send_document.call_args.kwargs['inline_keyboard'][0]] == ['Xác nhận gửi duyệt']
    with sf() as db:
        marker = db.get(QuotationPdfToken, marker_key)
        assert marker.active == 0 and marker.message_id == 82
        marker.active = 3
        db.commit()
    assert pdf_review.retry_sale_pdf(request, ctx, 1, scope,
        order_id=7, company_id=3)['status'] == 'delivery_unknown'
    client.send_document.assert_called_once()
    service._rpc.assert_not_called()

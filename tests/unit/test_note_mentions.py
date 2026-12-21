"""Unit tests for Odoo chatter note @mentions."""
from __future__ import annotations

from types import SimpleNamespace

import pytest

from app.business import adapters, note_mentions, quotation_chatter
from app.business.service import BusinessError


class _FakeCtx:
    def __init__(self, users=None, partners=None):
        self.users = list(users or [])
        self.partners = dict(partners or {})
        self.calls: list[tuple[str, str, list, dict]] = []

    def call(self, model, method, args, kwargs=None):
        self.calls.append((model, method, args, kwargs or {}))
        domain = args[0] if args and isinstance(args[0], list) else []
        ilike_terms = [
            str(term[2]).casefold()
            for term in domain
            if isinstance(term, (list, tuple)) and len(term) == 3 and term[1] == 'ilike'
        ]
        if model == 'res.users' and method == 'search_read':
            if not ilike_terms:
                return list(self.users)
            return [
                u for u in self.users
                if any(t in str(u.get('name', '')).casefold() or t in str(u.get('login', '')).casefold() for t in ilike_terms)
            ]
        if model == 'res.partner' and method == 'search_read':
            if not ilike_terms:
                return list(self.partners.values())
            return [
                p for p in self.partners.values()
                if any(t in str(p.get('name', '')).casefold() or t in str(p.get('email', '')).casefold() for t in ilike_terms)
            ]
        if method == 'message_post':
            return 9001
        return []


class _FakeService:
    def __init__(self, users=None, partners=None):
        self.ctx = _FakeCtx(users=users, partners=partners)
        self.partners = dict(partners or {})

    def record(self, model, record_id, fields=None):
        if model == 'res.partner':
            return dict(self.partners[record_id])
        if model == 'mail.message':
            return {'id': record_id, 'model': 'crm.lead' if record_id == 9001 and any(c[0] == 'crm.lead' for c in self.ctx.calls) else 'sale.order', 'res_id': 77}
        return {'id': record_id}

    def readback(self, model, record_id):
        return {'model': model, 'id': record_id, 'name': 'S00157'}


def _sample_service():
    return _FakeService(
        users=[
            {'id': 5, 'name': 'Nguyễn Văn Minh', 'login': 'minh@example.com', 'partner_id': [42, 'Nguyễn Văn Minh']},
            {'id': 8, 'name': 'Giang Phạm Trường', 'login': 'giang@example.com', 'partner_id': [88, 'Giang Phạm Trường']},
        ],
        partners={
            42: {'id': 42, 'name': 'Nguyễn Văn Minh', 'display_name': 'Nguyễn Văn Minh', 'active': True},
            88: {'id': 88, 'name': 'Giang Phạm Trường', 'display_name': 'Giang Phạm Trường', 'active': True},
            99: {'id': 99, 'name': 'Nhân sự đã nghỉ', 'display_name': 'Nhân sự đã nghỉ', 'active': False},
        },
    )


def test_quotation_chatter_note_with_mention_queries_and_html_anchor():
    service = _sample_service()
    payload = {
        'options': {
            'body': '@Nguyễn Văn Minh kiểm tra giúp đơn này & <gấp>',
            'mention_queries': ['Nguyễn Văn Minh'],
        }
    }

    prepared = quotation_chatter.prepare(service, 'note', payload, {'id': 77})

    assert prepared['preview']['mentions'] == ['Nguyễn Văn Minh']
    assert 'thông báo cho người được tag' in prepared['preview']['notice']
    assert payload['options']['mention_ids'] == [42]
    assert 'mention_queries' not in payload['options']

    checkpoints = []
    result = quotation_chatter.execute(
        service,
        'note',
        payload,
        {'id': 77},
        lambda step, detail: checkpoints.append((step, detail)),
    )

    assert result['status'] == 'completed'
    post_call = next(c for c in service.ctx.calls if c[0] == 'sale.order' and c[1] == 'message_post')
    kwargs = post_call[3]
    assert kwargs['partner_ids'] == [42]
    assert kwargs['body_is_html'] is True
    assert kwargs['subtype_xmlid'] == 'mail.mt_note'
    assert 'data-oe-model="res.partner"' in kwargs['body']
    assert 'data-oe-id="42"' in kwargs['body']
    assert 'class="o_mail_redirect">@Nguyễn Văn Minh</a>' in kwargs['body']
    assert '&amp; &lt;gấp&gt;' in kwargs['body']


def test_quotation_chatter_note_auto_extracts_at_mention_from_body():
    service = _sample_service()
    payload = {'options': {'body': 'Nhờ @Giang Pham Truong duyệt gấp đơn này'}}

    prepared = quotation_chatter.prepare(service, 'note', payload, {'id': 77})

    assert prepared['preview']['mentions'] == ['Giang Phạm Trường']
    assert payload['options']['mention_ids'] == [88]

    kwargs = note_mentions.build_note_message_kwargs(payload['options'])
    assert kwargs['partner_ids'] == [88]
    assert kwargs['body_is_html'] is True
    assert '@Giang Phạm Trường</a>' in kwargs['body']


def test_quotation_chatter_note_preserves_legacy_kwargs_when_no_mentions():
    service = _sample_service()
    payload = {'options': {'body': 'Ghi chú thường không tag ai'}}

    prepared = quotation_chatter.prepare(service, 'note', payload, {'id': 77})
    assert 'mentions' not in prepared['preview']

    quotation_chatter.execute(service, 'note', payload, {'id': 77}, lambda *_args: None)
    post_call = next(c for c in service.ctx.calls if c[0] == 'sale.order' and c[1] == 'message_post')
    kwargs = post_call[3]
    assert kwargs['body'] == 'Ghi chú thường không tag ai'
    assert kwargs['partner_ids'] == []
    assert 'body_is_html' not in kwargs


def test_prepare_note_mentions_rejects_ambiguous_and_inactive():
    ambiguous_service = _FakeService(
        users=[
            {'id': 1, 'name': 'Anh Nguyễn', 'login': 'anh1@example.com', 'partner_id': [11, 'Anh Nguyễn']},
            {'id': 2, 'name': 'Anh Trần', 'login': 'anh2@example.com', 'partner_id': [12, 'Anh Trần']},
        ],
        partners={
            11: {'id': 11, 'name': 'Anh Nguyễn', 'active': True},
            12: {'id': 12, 'name': 'Anh Trần', 'active': True},
        },
    )
    with pytest.raises(BusinessError, match='Có nhiều người dùng khớp'):
        note_mentions.prepare_note_mentions(ambiguous_service, {'body': 'test', 'mention_queries': ['Anh']})

    inactive_service = _sample_service()
    with pytest.raises(BusinessError, match='lưu trữ'):
        note_mentions.prepare_note_mentions(inactive_service, {'body': 'test', 'mention_ids': [99]})


def test_adapters_note_with_mentions():
    service = _sample_service()
    definition = SimpleNamespace(kind='note', name='business.notes.create', module='notes', model='crm.lead')
    payload = {
        'target_kind': 'crm',
        'target_id': 77,
        'options': {'body': 'Theo dõi cơ hội @Nguyễn Văn Minh', 'mention_queries': ['Minh']},
    }

    prepared = adapters.prepare(service, definition, payload, {'id': 77})
    assert prepared['preview']['mentions'] == ['Nguyễn Văn Minh']
    assert payload['options']['mention_ids'] == [42]

    result = adapters.execute(service, definition, payload, {'id': 77}, 'op-1', lambda *_args: None)
    assert result['status'] == 'completed'
    post_call = next(c for c in service.ctx.calls if c[0] == 'crm.lead' and c[1] == 'message_post')
    assert post_call[3]['partner_ids'] == [42]
    assert post_call[3]['body_is_html'] is True
    assert 'data-oe-id="42"' in post_call[3]['body']


def test_mention_query_accent_insensitive_fallback_and_fuzzy_anchor():
    service = _FakeService(
        users=[
            {'id': 15, 'name': 'Trần Minh Trúc', 'login': 'tructm@example.com', 'partner_id': [150, 'Trần Minh Trúc']},
        ],
        partners={
            150: {'id': 150, 'name': 'Trần Minh Trúc', 'display_name': 'Trần Minh Trúc', 'active': True},
        },
    )
    payload = {
        'options': {
            'body': '@Trần Minh Trức hello',
            'mention_queries': ['Trần Minh Trức'],
        }
    }

    prepared = quotation_chatter.prepare(service, 'note', payload, {'id': 188})
    assert prepared['preview']['mentions'] == ['Trần Minh Trúc']
    assert payload['options']['mention_ids'] == [150]

    kwargs = note_mentions.build_note_message_kwargs(payload['options'])
    assert kwargs['partner_ids'] == [150]
    assert kwargs['body'].count('o_mail_redirect') == 1
    assert '@Trần Minh Trúc</a> hello' in kwargs['body']
    assert 'Trức' not in kwargs['body']

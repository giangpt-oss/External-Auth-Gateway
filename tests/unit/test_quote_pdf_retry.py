from contextlib import nullcontext
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from fastapi import HTTPException
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.models import Base, TelegramConnection, User
from app.quotations import pdf_review, routes
from app.quotations.pdf_review import QuotationPdfToken
from app.quotations.tracking import QuotationRecordLink
from app.quotations.service import QuotationService


def test_pdf_retry_only_uses_linked_draft(monkeypatch):
    native_request = Mock(side_effect=AssertionError('PDF retry must not request approval'))
    monkeypatch.setattr('app.quotations.approval.QuotationApproval.request', native_request)
    sf = sessionmaker(bind=create_engine('sqlite://'))
    Base.metadata.create_all(sf.kw['bind'])
    with sf() as db:
        db.add(User(id=1, tenant='fixture', database='db', odoo_uid=5,
                    login='sale', name='Sale', active=True))
        db.add(TelegramConnection(user_id=1, telegram_user_id=7, private_chat_id=7,
                                  binding_id='fixture', status='connected'))
        db.add(QuotationRecordLink(user_id=1, operation_id='op_fixture', tenant='fixture',
            database='db', order_id=83, company_id=3))
        db.commit()
    request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(
        settings=SimpleNamespace(ENABLE_QUOTATIONS=True, TELEGRAM_BOT_TOKEN='fixture'),
        session_factory=sf)))
    ctx = SimpleNamespace(user=SimpleNamespace(id=1, tenant='fixture', database='db', odoo_uid=5),
        service=SimpleNamespace(client=Mock()), secret='fixture')
    monkeypatch.setattr(routes, 'authenticated_context', lambda *args: nullcontext(ctx))
    monkeypatch.setattr(QuotationService, '_companies', lambda self, company_id: (3, [3]))
    read = Mock(return_value={'id': 83, 'name': 'S00084', 'state': 'draft',
                              'write_date': '2026-11-16 12:00:00', 'company_id': [3, 'Company']})
    monkeypatch.setattr(pdf_review, '_read_order_for_token', lambda *args: read(*args))
    render = Mock(return_value=('S00084.pdf', b'%PDF-1.7\n%%EOF'))
    monkeypatch.setattr(pdf_review, 'render_quotation_pdf', render)
    send = Mock(return_value={'message_id': 88})
    monkeypatch.setattr(pdf_review, 'TelegramClient', lambda token: SimpleNamespace(send_document=send))
    body = routes.PdfRetryRequest(telegram_user_id=7, chat_id=7, telegram_binding_id='fixture', order_id=83)
    assert routes.pdf_retry(1, body, request)['status'] == 'sent'
    read.assert_called_once_with(ctx, 83, 3)
    send.assert_called_once()
    native_request.assert_not_called()
    with sf() as db:
        assert db.query(QuotationPdfToken).filter_by(role='sale', message_id=88).count() == 1
        assert db.query(QuotationPdfToken).filter_by(role='approver').count() == 0
    with pytest.raises(HTTPException) as error:
        routes.pdf_retry(2, body, request)
    assert error.value.status_code == 404
    assert read.call_count == 1
    unlinked = routes.PdfRetryRequest(telegram_user_id=7, chat_id=7,
                                     telegram_binding_id='fixture', order_id=84)
    assert routes.pdf_retry(1, unlinked, request)['status'] == 'stale'
    send.assert_called_once()
    read.return_value = {**read.return_value, 'state': 'sale'}
    assert routes.pdf_retry(1, body, request)['status'] == 'locked'
    send.assert_called_once()


def test_payment_term_lookup_resolves_only_unique_exact_match(monkeypatch):
    service = QuotationService.__new__(QuotationService)
    service.uid, service.secret = 29, 'fixture'
    monkeypatch.setattr(service, '_companies', lambda company_id: (3, [3]))
    monkeypatch.setattr(service, '_schema', lambda model: {'id': {}, 'display_name': {}, 'name': {}})
    rpc = Mock(return_value=[{'lang': 'vi_VN'}])
    monkeypatch.setattr(service, '_rpc', rpc)
    vi = ['Thanh toán ngay', '15 ngày', '21 ngày', '30 ngày', '45 ngày',
          'Cuối tháng kế tiếp', '10 ngày sau ngày cuối tháng kế tiếp',
          '30% trả ngay, còn lại trả trong 60 ngày',
          'Trong 30 ngày, giảm 2% trong 7 ngày', '90 ngày, vào ngày 10']
    en = ['Immediate Payment', '15 Days', '21 Days', '30 Days', '45 Days',
          'End of Following Month', '10 Days after End of Next Month',
          '30% Now, Balance 60 Days', '2/7 Net 30', '90 days, on the 10th']
    def execute(_uid, _secret, _model, _method, _args, kwargs):
        names = vi if kwargs['context']['lang'] == 'vi_VN' else en
        return [{'id': index, 'name': name, 'display_name': name}
                for index, name in enumerate(names, 1)]
    service.client = Mock(execute=Mock(side_effect=execute))
    for index, name in enumerate(vi, 1):
        result = service.lookup('payment_terms', name, 3)
        assert result['exact_match_unique'] is True
        assert [row['id'] for row in result['items']] == [index]
    for index, name in enumerate(en, 1):
        result = service.lookup('payment_terms', name, 3)
        assert result['exact_match_unique'] is True
        assert [row['id'] for row in result['items']] == [index]
    assert service.lookup('payment_terms', 'Thanh toan ngay', 3)['items'][0]['id'] == 1
    assert service.lookup('payment_terms', 'tra ngay', 3)['exact_match_unique'] is False
    assert service.lookup('payment_terms', 'tra ngay', 3)['items'][0]['id'] == 1
    assert service.lookup('payment_terms', 'khong ton tai', 3)['exact_match_unique'] is False


def test_partial_pricelist_query_reports_unique_visible_match(monkeypatch):
    service = QuotationService.__new__(QuotationService)
    monkeypatch.setattr(service, '_companies', lambda company_id: (3, [3]))
    monkeypatch.setattr(service, '_schema', lambda model: {'id': {}, 'display_name': {}, 'name': {}})
    monkeypatch.setattr(service, '_rpc', Mock(side_effect=[[], [
        {'id': 33, 'display_name': 'KH thương mại (VND)'}]]))
    result = service.lookup('pricelists', 'Thương mại', 3)
    assert result['unique_query_match'] is True
    assert result['items'][0]['id'] == 33


def test_pricelist_lookup_falls_back_to_normalized_tokens(monkeypatch):
    service = QuotationService.__new__(QuotationService)
    monkeypatch.setattr(service, '_companies', lambda company_id: (3, [3]))
    monkeypatch.setattr(service, '_schema', lambda model: {'id': {}, 'display_name': {}, 'name': {}})
    catalog = [
        {'id': 1, 'name': 'Mặc định', 'display_name': 'Mặc định (VND)'},
        {'id': 2, 'name': 'Giá cho KH thương mại', 'display_name': 'Giá cho KH thương mại (VND)'},
        {'id': 3, 'name': 'Giá cho KH bệnh viện', 'display_name': 'Giá cho KH bệnh viện (VND)'},
    ]
    monkeypatch.setattr(service, '_rpc', Mock(side_effect=[[], [], catalog]))
    result = service.lookup('pricelists', 'Bảng giá KH thương mại', 3)
    assert result['unique_query_match'] is True
    assert [row['id'] for row in result['items']] == [2]

    monkeypatch.setattr(service, '_rpc', Mock(side_effect=[[], [], catalog]))
    alias = service.lookup('pricelists', 'Bảng giá cho khách hàng bệnh viện', 3)
    assert alias['unique_query_match'] is True
    assert [row['id'] for row in alias['items']] == [3]

    monkeypatch.setattr(service, '_rpc', Mock(side_effect=[[], [], catalog]))
    missing = service.lookup('pricelists', 'Bảng giá VIP đặc biệt', 3)
    assert missing['items'] == []


def test_payment_term_lookup_handles_synonyms_prefixes_spacing_and_typos(monkeypatch):
    service = QuotationService.__new__(QuotationService)
    service.uid, service.secret = 29, 'fixture'
    monkeypatch.setattr(service, '_companies', lambda company_id: (3, [3]))
    monkeypatch.setattr(service, '_schema', lambda model: {'id': {}, 'display_name': {}, 'name': {}})
    monkeypatch.setattr(service, '_rpc', Mock(return_value=[{'lang': 'vi_VN'}]))
    vi = ['Thanh toán ngay', '15 ngày', '21 ngày', '30 ngày', '45 ngày',
          'Cuối tháng kế tiếp', '10 ngày sau ngày cuối tháng kế tiếp',
          '30% trả ngay, còn lại trả trong 60 ngày',
          'Trong 30 ngày, giảm 2% trong 7 ngày', '90 ngày, vào ngày 10']
    en = ['Immediate Payment', '15 Days', '21 Days', '30 Days', '45 Days',
          'End of Following Month', '10 Days after End of Next Month',
          '30% Now, Balance 60 Days', '2/7 Net 30', '90 days, on the 10th']

    def execute(_uid, _secret, _model, _method, _args, kwargs):
        names = vi if kwargs['context']['lang'] == 'vi_VN' else en
        return [{'id': index, 'name': name, 'display_name': name}
                for index, name in enumerate(names, 1)]

    service.client = Mock(execute=Mock(side_effect=execute))

    cases = [
        ('Ngay lập tức', 1),
        ('ngay lap tuc', 1),
        ('THANH TOAN NGAY', 1),
        ('Thanh toán ngay lập tức', 1),
        ('Điều khoản thanh toán: Thanh toán ngay', 1),
        ('tt ngay', 1),
        ('Thanh toan ngya', 1),
        ('30ngày', 4),
        ('net 30', 4),
        ('trong 30 ngày', 4),
        ('thanh toán 30d', 4),
        ('45 ngay', 5),
        ('cuối tháng sau', 6),
        ('cuoi thang ke tiep', 6),
        ('10 ngày sau cuối tháng', 7),
        ('30% tra ngay con lai 60 ngay', 8),
        ('30 ngay giam 2% trong 7 ngay', 9),
        ('90 ngay vao ngay 10', 10),
    ]
    for query, expected_id in cases:
        res = service.lookup('payment_terms', query, 3)
        assert res['exact_match_unique'] is True, f'Failed unique match for {query!r}: {res}'
        assert [r['id'] for r in res['items']] == [expected_id], f'Wrong ID for {query!r}: {res}'

    # Numeric mismatch must never fuzzy-match a different day count
    assert service.lookup('payment_terms', '60 ngày', 3)['exact_match_unique'] is False


def test_partner_product_and_pricelist_lookup_handles_messy_vietnamese_variants(monkeypatch):
    service = QuotationService.__new__(QuotationService)
    service.uid, service.secret = 29, 'fixture'
    monkeypatch.setattr(service, '_companies', lambda company_id: (1, [1]))
    monkeypatch.setattr(service, '_schema', lambda model: {'id': {}, 'display_name': {}, 'name': {}, 'default_code': {}})

    partner_catalog = [
        {'id': 135622, 'name': 'Ban bảo vệ chăm sóc sức khỏe cán bộ tỉnh An Giang', 'display_name': 'Ban bảo vệ chăm sóc sức khỏe cán bộ tỉnh An Giang'},
        {'id': 135623, 'name': 'Ban bảo vệ chăm sóc sức khỏe cán bộ tỉnh Bắc Giang', 'display_name': 'Ban bảo vệ chăm sóc sức khỏe cán bộ tỉnh Bắc Giang'},
        {'id': 135624, 'name': 'Ban bảo vệ chăm sóc sức khỏe cán bộ tỉnh Bắc Ninh', 'display_name': 'Ban bảo vệ chăm sóc sức khỏe cán bộ tỉnh Bắc Ninh'},
        {'id': 135627, 'name': 'Ban bảo vệ chăm sóc sức khỏe cán bộ tỉnh Hà Giang', 'display_name': 'Ban bảo vệ chăm sóc sức khỏe cán bộ tỉnh Hà Giang'},
        {'id': 135634, 'name': 'Ban bảo vệ chăm sóc sức khỏe cán bộ tỉnh Quảng Trị', 'display_name': 'Ban bảo vệ chăm sóc sức khỏe cán bộ tỉnh Quảng Trị'},
        {'id': 170611, 'name': 'Trường', 'display_name': 'Ban bảo vệ chăm sóc sức khỏe cán bộ tỉnh Bắc Giang, Trường'},
        {'id': 170612, 'name': 'Hùng', 'display_name': 'Bệnh viện Đa khoa tỉnh Bắc Ninh, Hùng'},
    ]

    def _fake_ilike_rpc(_model, _method, args, _company_id, **_kwargs):
        """Simulate PostgreSQL accent-sensitive ILIKE with SQL '_' wildcard support."""
        import re as _re
        dom = args[0] if args else []
        rows_pool = list(partner_catalog)

        def _match_leaf(row, field, op, val):
            text = str(row.get(field) or '')
            if op == '=ilike':
                pat = '^' + _re.escape(val).replace(r'\_', '.').replace(r'\%', '.*') + '$'
                return bool(_re.match(pat, text, _re.I))
            if op == 'ilike':
                pat = _re.escape(val).replace(r'\_', '.').replace(r'\%', '.*')
                return bool(_re.search(pat, text, _re.I))
            return True

        def _eval(row, tokens):
            # Evaluate Odoo Polish prefix domain ('|' and implicit '&')
            idx = 0

            def _parse():
                nonlocal idx
                tok = tokens[idx]
                idx += 1
                if tok == '|':
                    return _parse() or _parse()
                if tok == '&':
                    return _parse() and _parse()
                return _match_leaf(row, tok[0], tok[1], tok[2])

            results = []
            while idx < len(tokens):
                results.append(_parse())
            return all(results)

        return [r for r in rows_pool if _eval(r, dom)]

    for variant in [
        'Ban bảo vệ chăm sóc sức khoẻ cán bộ tỉnh Bắc Giang, Trường',
        'ban bao ve cham soc suc khoe can bo tinh bac giang,truong',
        'ban bao ve cham soc suc khoe can bo tinh bac giang truong',
        'Ban bảo vệ chăm sóc sức khỏe cán bộ tỉnh Bắc Giang - Trường',
        'Ban bảo vệ chắm sóc sức khỏe cán bộ tỉnh Bắc Giang, Trường',
    ]:
        monkeypatch.setattr(service, '_rpc', _fake_ilike_rpc)
        res = service.lookup('partners', variant, 1)
        assert res['unique_query_match'] is True, f'Partner variant failed: {variant!r} -> {res}'
        assert res['items'][0]['id'] == 170611

    # Partial province query must rank ONLY Bắc Giang rows and drop unrelated provinces (An Giang, Quảng Trị, ...)
    monkeypatch.setattr(service, '_rpc', _fake_ilike_rpc)
    partial_bg = service.lookup('partners', 'ban bao ve bac giang', 1)
    assert [r['id'] for r in partial_bg['items']] == [135623, 170611]

    # Broad query matching >10 records must return top-10 ranked by relevance and flag has_more=True
    many_hospitals = [
        {'id': 2000 + i, 'name': f'Bệnh viện Đa khoa số {i}', 'display_name': f'Bệnh viện Đa khoa số {i}'}
        for i in range(1, 16)
    ]
    many_hospitals.append({'id': 9999, 'name': 'Bệnh viện Đa khoa', 'display_name': 'Bệnh viện Đa khoa'})
    monkeypatch.setattr(service, '_rpc', Mock(side_effect=[[], many_hospitals]))
    broad = service.lookup('partners', 'Bệnh viện Đa khoa', 1, limit=10)
    assert broad['exact_match_unique'] is True
    assert broad['items'][0]['id'] == 9999

    monkeypatch.setattr(service, '_rpc', Mock(side_effect=[[], many_hospitals]))
    broad_sub = service.lookup('partners', 'Bệnh viện', 1, limit=10)
    assert len(broad_sub['items']) == 10
    assert broad_sub['has_more'] is True
    assert broad_sub['total_candidates'] == 16
    assert broad_sub['items'][0]['id'] == 9999  # Shortest / closest match ranked #1, not cut off at #16!

    product_catalog = [
        {'id': 619, 'name': 'Dụng cụ tập cơ bàn, ngón tay Model: SY-HR03E', 'display_name': 'Dụng cụ tập cơ bàn, ngón tay Model: SY-HR03E', 'default_code': 'SY-HR03E'},
        {'id': 620, 'name': 'Máy kéo giãn cột sống Model: ET800', 'display_name': 'Máy kéo giãn cột sống Model: ET800', 'default_code': 'ET800'},
    ]
    for variant in [
        'Dụng cụ tập cơ bàn ngón tay model:SY-HR03E',
        'dung cu tap co ban, ngon tay SY-HR03E',
        'dung cu tap co ban ngon tay model sy hr03e',
        'Dụng cụ tập cơ bàn, ngón tay. Model: SY HR03E',
        'Dụng cụ tập cơ ban, ngón tay Model: SY-HR03E',
    ]:
        # exact=ilike [], sub ilike [], code ilike [], wildcard AND [], wildcard OR [], catalog scan
        monkeypatch.setattr(service, '_rpc', Mock(side_effect=[[], [], [], [], [], product_catalog]))
        res = service.lookup('products', variant, 1)
        assert res['unique_query_match'] is True, f'Product variant failed: {variant!r} -> {res}'
        assert res['items'][0]['id'] == 619

    # Distinct model code must NEVER match SY-HR03E
    monkeypatch.setattr(service, '_rpc', Mock(side_effect=[[], [], [], [], [], product_catalog]))
    wrong_code = service.lookup('products', 'Dụng cụ tập cơ bàn, ngón tay Model: SY-HR04E', 1)
    assert wrong_code['items'] == []

    pl_catalog = [
        {'id': 1, 'name': 'Mặc định', 'display_name': 'Mặc định (VND)'},
        {'id': 2, 'name': 'Giá cho KH thương mại', 'display_name': 'Giá cho KH thương mại (VND)'},
        {'id': 3, 'name': 'Giá cho KH bệnh viện', 'display_name': 'Giá cho KH bệnh viện (VND)'},
    ]
    for variant in ['BG KH thương mại', 'bg thuong mai', 'KH thương mại', 'Bảng giá KH thương mạ']:
        monkeypatch.setattr(service, '_rpc', Mock(side_effect=[[], [], pl_catalog]))
        res = service.lookup('pricelists', variant, 1)
        assert res['unique_query_match'] is True, f'Pricelist variant failed: {variant!r} -> {res}'
        assert res['items'][0]['id'] == 2

"""Unit tests for post-create quotation reconciliation (Situation 17)."""
from __future__ import annotations

import json
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from app.db import init_db
from app.models import TelegramConnection, User
from app.quotations import pdf_review
from app.quotations.reconciliation import (
    build_snapshot_from_order,
    build_snapshot_from_preview,
    compare_snapshots,
    format_reconciliation_diff,
    get_order_reconciliation,
    record_reconciliation_result,
    save_confirmed_snapshot,
)
from app.quotations.service import QuotationService
from app.quotations.tracking import begin_tracking, record_created
from app.reporting.schemas import TelegramScope


def _base_preview():
    return {
        "status": "ready",
        "company_id": 1,
        "partner_id": 10,
        "partner_label": "Công ty ABC",
        "pricelist_id": 1,
        "pricelist_label": "Default (VND)",
        "currency_id": 23,
        "currency_label": "VND",
        "validity_date": "2026-01-31",
        "payment_term_id": 4,
        "payment_term_label": "30 ngày",
        "amount_untaxed": 400_000.0,
        "amount_tax": 0.0,
        "amount_total": 400_000.0,
        "lines": [
            {
                "product_id": 20,
                "product": "Ghế nhựa",
                "quantity": 2,
                "uom_id": 1,
                "price_unit": 200_000.0,
                "tax_ids": [],
                "discount": 0.0,
                "price_subtotal": 400_000.0,
                "price_tax": 0.0,
                "price_total": 400_000.0,
            }
        ],
    }


def _base_order(**overrides):
    order = {
        "id": 99,
        "name": "S00099",
        "state": "draft",
        "write_date": "2026-12-24 09:00:00",
        "company_id": [1, "Công ty"],
        "partner_id": [10, "Công ty ABC"],
        "pricelist_id": [1, "Default (VND)"],
        "currency_id": [23, "VND"],
        "validity_date": "2026-01-31",
        "payment_term_id": [4, "30 ngày"],
        "user_id": [19, "Sales"],
        "amount_untaxed": 400_000.0,
        "amount_tax": 0.0,
        "amount_total": 400_000.0,
        "order_line": [1001],
        "lines": [
            {
                "id": 1001,
                "write_date": "2026-12-24 09:00:00",
                "product_id": [20, "Ghế nhựa"],
                "name": "Ghế nhựa",
                "product_uom_qty": 2.0,
                "product_uom_id": [1, "Cái"],
                "price_unit": 200_000.0,
                "tax_ids": [],
                "discount": 0.0,
                "price_subtotal": 400_000.0,
                "price_total": 400_000.0,
            }
        ],
        "url": "https://odoo.test/web#id=99&model=sale.order&view_type=form",
    }
    order.update(overrides)
    return order


def test_reconciliation_matched_control():
    snap = build_snapshot_from_preview(_base_preview(), {"optional_fields": {"user_id": 19}})
    assert compare_snapshots(snap, _base_order()) == []


@pytest.mark.parametrize("field,order_overrides,expected_field", [
    ("validity_date", {"validity_date": "2026-01-01"}, "validity_date"),
    ("payment_term_id", {"payment_term_id": [1, "Thanh toán ngay"]}, "payment_term_id"),
    ("amount_total", {"amount_total": 900_000.0}, "amount_total"),
    ("qty", {
        "amount_untaxed": 1_000_000.0,
        "amount_total": 1_000_000.0,
        "lines": [{**_base_order()["lines"][0], "product_uom_qty": 5.0, "price_subtotal": 1_000_000.0, "price_total": 1_000_000.0}],
    }, "lines.0.product_uom_qty"),
    ("price_unit", {
        "amount_untaxed": 300_000.0,
        "amount_total": 300_000.0,
        "lines": [{**_base_order()["lines"][0], "price_unit": 150_000.0, "price_subtotal": 300_000.0, "price_total": 300_000.0}],
    }, "lines.0.price_unit"),
])
def test_reconciliation_detects_each_drift(field, order_overrides, expected_field):
    snap = build_snapshot_from_preview(_base_preview(), {"optional_fields": {"user_id": 19}})
    diffs = compare_snapshots(snap, _base_order(**order_overrides))
    assert any(d["field"] == expected_field for d in diffs), f"Missing {expected_field} in {diffs}"
    text = format_reconciliation_diff(diffs)
    assert "chênh lệch" in text.lower()
    assert "tạm khóa gửi duyệt" in text.lower()


def test_reconciliation_locks_approval_and_accept_handles_changed_again(tmp_path, monkeypatch):
    engine, sf = init_db(f"sqlite:///{tmp_path / 'rec.db'}")
    try:
        with sf() as db:
            db.add(User(id=1, odoo_uid=19, login="sales@test.invalid", tenant="https://odoo.test", database="db", name="Sales", active=True))
            db.add(TelegramConnection(user_id=1, telegram_user_id=7, private_chat_id=7, binding_id="bind1", status="connected"))
            db.commit()
        begin_tracking(sf, 1, "op_rec_12345", "https://odoo.test", "db")
        record_created(sf, 1, "op_rec_12345", 99, 1)
        snap = build_snapshot_from_preview(_base_preview(), {"optional_fields": {"user_id": 19}})
        save_confirmed_snapshot(sf, 1, "op_rec_12345", snap)
        mismatched = _base_order(payment_term_id=[1, "Thanh toán ngay"], amount_total=900_000.0)
        diffs = compare_snapshots(snap, mismatched)
        assert diffs
        record_reconciliation_result(
            sf, 1, "op_rec_12345",
            status="mismatch", diffs=diffs, actual_order=mismatched,
            order_version=pdf_review._order_version(mismatched),
        )

        # Approval button MUST be locked while reconciliation_status == 'mismatch'.
        assert not pdf_review._can_request_approval(
            SimpleNamespace(ENABLE_QUOTATION_APPROVAL_FLOW=True),
            {**mismatched, "reconciliation_status": "mismatch"},
        )
        kb = pdf_review.sale_pdf_keyboard("a" * 24, can_request_approval=True, reconciliation_status="mismatch", order_url=mismatched["url"])
        assert kb[0][0]["callback_data"].startswith("qacc:")
        assert all(btn.get("callback_data", "").startswith("qappr:") is False for row in kb for btn in row)

        # Server-side submit_pdf_approval MUST refuse even with a valid sale PDF token.
        scope = TelegramScope(telegram_user_id=7, chat_id=7, telegram_binding_id="bind1")
        token = pdf_review.issue_sale_pdf_token(sf, user_id=1, tenant="https://odoo.test", database="db", scope=scope, order=mismatched, company_id=1)
        pdf_review.mark_pdf_token_delivered(sf, token, {"message_id": 10})
        monkeypatch.setattr(pdf_review, "_read_order_for_token", lambda ctx, oid, cid: mismatched)
        req = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(
            settings=SimpleNamespace(ENABLE_QUOTATION_APPROVAL_FLOW=True, TELEGRAM_BOT_TOKEN=""),
            session_factory=sf,
        )))
        ctx = SimpleNamespace(
            user=SimpleNamespace(tenant="https://odoo.test", database="db", odoo_uid=19, name="Sales"),
            service=SimpleNamespace(client=MagicMock()), secret="sec",
        )
        blocked = pdf_review.submit_pdf_approval(req, ctx, 1, scope, token)
        assert blocked["status"] == "reconciliation_required"

        # Accept while Odoo still matches shown mismatch -> unlocks approval WITHOUT auto-submitting!
        monkeypatch.setattr(pdf_review, "render_quotation_pdf", lambda ctx, o: ("S00099.pdf", b"%PDF-1.4"))
        monkeypatch.setattr(pdf_review, "read_approval_status", lambda ctx, o: {"status": "not_requested"})
        monkeypatch.setattr(pdf_review, "TelegramClient", lambda tok: MagicMock(send_document=lambda *a, **kw: {"message_id": 11}))
        accepted = pdf_review.accept_reconciliation_pdf(req, ctx, 1, scope, token)
        assert accepted["status"] == "accepted"
        assert "Chưa tự gửi duyệt" in accepted["message"]
        rec = get_order_reconciliation(sf, tenant="https://odoo.test", database="db", order_id=99, company_id=1)
        assert rec["status"] == "accepted"
        assert rec["accepted_by"] == 1
        assert rec["accepted_at"] is not None

        # If Odoo changes again before accepting another mismatch -> stays locked and re-diffs!
        save_confirmed_snapshot(sf, 1, "op_rec_12345", snap)
        record_reconciliation_result(
            sf, 1, "op_rec_12345", status="mismatch", diffs=diffs, actual_order=mismatched,
            order_version=pdf_review._order_version(mismatched),
        )
        token2 = pdf_review.issue_sale_pdf_token(sf, user_id=1, tenant="https://odoo.test", database="db", scope=scope, order=mismatched, company_id=1)
        pdf_review.mark_pdf_token_delivered(sf, token2, {"message_id": 12})
        drifted_again = _base_order(write_date="2026-12-24 10:00:00", amount_total=1_200_000.0)
        monkeypatch.setattr(pdf_review, "_read_order_for_token", lambda ctx, oid, cid: drifted_again)
        stale_res = pdf_review.accept_reconciliation_pdf(req, ctx, 1, scope, token2)
        assert stale_res["status"] == "stale"
        rec2 = get_order_reconciliation(sf, tenant="https://odoo.test", database="db", order_id=99, company_id=1)
        assert rec2["status"] == "mismatch"
    finally:
        engine.dispose()

"""U3: CRM timeline (activities & chatter) scoping, HTML sanitization and ACL warnings."""
from __future__ import annotations

from types import SimpleNamespace

from app.business.crm_query import crm_timeline, html_to_plain_text
from app.business.crm_schemas import CrmTimelineRequest
from app.odoo.client import OdooAccessError


def test_html_to_plain_text_strips_scripts_and_tags():
    raw = "<div>Xin chào <b>anh Trường</b><script>alert(1)</script><br/>Nội dung</div>"
    out = html_to_plain_text(raw)
    assert "alert" not in out and "<" not in out
    assert "Xin chào anh Trường" in out and "Nội dung" in out


def test_timeline_separates_models_same_res_id_and_warns_on_restricted_chatter():
    def call(model, method, args=None, kwargs=None):
        dom = args[0]
        if model == "mail.activity":
            assert ("res_model", "=", "crm.lead") in dom and ("res_id", "=", 42) in dom
            return [{"id": 1, "activity_type_id": [2, "Gọi"], "user_id": [10, "Sale"], "date_deadline": "2020-01-01", "summary": "Gọi lại", "note": "<p>Test</p>"}]
        if model == "mail.message":
            raise OdooAccessError("Restricted chatter")
        return []

    svc = SimpleNamespace(
        company_id=1,
        ctx=SimpleNamespace(selected_companies=lambda req=None: [1], call=call),
        schema=lambda m: {"id": {}, "activity_type_id": {}, "user_id": {}, "date_deadline": {}, "summary": {}, "note": {}, "res_model": {}, "res_id": {}},
        access=lambda m, op: (_ for _ in ()).throw(OdooAccessError("denied")) if m == "mail.message" else True,
        record=lambda m, rid, fields=None, track=False: {"id": 42, "name": "Opp 42"},
    )
    res = crm_timeline(svc, CrmTimelineRequest(telegram_user_id=1, chat_id=1, telegram_binding_id="b", lead_id=42))
    assert len(res["activities"]["items"]) == 1
    assert res["activities"]["items"][0]["overdue"] is True
    assert res["chatter"] is None
    assert any("chatter" in w.lower() for w in res["warnings"])

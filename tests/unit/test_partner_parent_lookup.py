"""B3b / B3c regression tests: Odoo-identical parent-child res.partner lookup."""
from __future__ import annotations

import copy
from typing import Any

import pytest

from app.quotations.service import QuotationService


def _match(rec: dict[str, Any], domain: list[Any]) -> bool:
    if not domain:
        return True
    i = 0

    def leaf(field: str, op: str, val: Any) -> bool:
        actual = rec.get(field)
        if isinstance(actual, (list, tuple)) and actual and op in ("=", "!=", "in", "not in") and not isinstance(val, (list, tuple)):
            actual = actual[0]
        if op == "=":
            return actual == val
        if op == "!=":
            return actual != val
        if op == "in":
            return actual in (val or [])
        if op == "ilike":
            return str(val or "").casefold() in str(actual or "").casefold()
        if op == "=ilike":
            return str(val or "").casefold() == str(actual or "").casefold()
        return True

    def parse() -> bool:
        nonlocal i
        tok = domain[i]
        i += 1
        if tok == "|":
            a = parse()
            b = parse()
            return a or b
        if tok == "&":
            a = parse()
            b = parse()
            return a and b
        return leaf(tok[0], tok[1], tok[2])

    out = []
    while i < len(domain):
        out.append(parse())
    return all(out)


def _make_service(partners: list[dict[str, Any]]) -> QuotationService:
    svc = QuotationService.__new__(QuotationService)
    svc._user_lang = "vi_VN"
    svc._companies = lambda company_id=None: (1, [1])
    svc._schema = lambda model: {
        "id": {"type": "integer"},
        "name": {"type": "char"},
        "display_name": {"type": "char"},
        "parent_id": {"type": "many2one"},
        "is_company": {"type": "boolean"},
        "email": {"type": "char"},
        "phone": {"type": "char"},
        "function": {"type": "char"},
        "company_id": {"type": "many2one"},
        "active": {"type": "boolean"},
    }

    def fake_rpc(model: str, method: str, args: list[Any], company_id: int, **kwargs):
        assert model == "res.partner"
        dom = args[0] if args else []
        rows = [copy.deepcopy(r) for r in partners if _match(r, dom)]
        if method == "search_count":
            return len(rows)
        fields = kwargs.get("fields")
        off = int(kwargs.get("offset") or 0)
        lim = kwargs.get("limit")
        rows = rows[off:off + lim] if lim else rows[off:]
        if fields:
            return [{f: r[f] for f in fields if f in r} for r in rows]
        return rows

    svc._rpc = fake_rpc
    return svc


def _base_partners() -> list[dict[str, Any]]:
    bg = "Ban bảo vệ chăm sóc sức khỏe cán bộ tỉnh Bắc Giang"
    bn = "Ban bảo vệ chăm sóc sức khỏe cán bộ tỉnh Bắc Ninh"
    hg = "Ban bảo vệ chăm sóc sức khỏe cán bộ tỉnh Hậu Giang"
    bv_dn = "Bệnh viện Đa khoa Đông Nam"
    bv_tn = "Bệnh viện Đa khoa Tây Nam"
    return [
        {"id": 60, "name": bg, "display_name": bg, "parent_id": False, "is_company": True, "company_id": False, "active": True},
        {"id": 61, "name": "Trường", "display_name": f"{bg}, Trường", "parent_id": [60, bg], "is_company": False, "email": "truong.bg@example.invalid", "phone": "0911000001", "function": "Chuyên viên", "company_id": False, "active": True},
        {"id": 62, "name": "Lan", "display_name": f"{bg}, Lan", "parent_id": [60, bg], "is_company": False, "email": "lan.bg@example.invalid", "phone": "0911000002", "function": "Kế toán", "company_id": False, "active": True},
        {"id": 70, "name": bn, "display_name": bn, "parent_id": False, "is_company": True, "company_id": False, "active": True},
        {"id": 71, "name": "Trường", "display_name": f"{bn}, Trường", "parent_id": [70, bn], "is_company": False, "email": "truong.bn@example.invalid", "company_id": False, "active": True},
        {"id": 80, "name": hg, "display_name": hg, "parent_id": False, "is_company": True, "company_id": False, "active": True},
        {"id": 81, "name": "Trường", "display_name": f"{hg}, Trường", "parent_id": [80, hg], "is_company": False, "email": "truong.hg@example.invalid", "company_id": False, "active": True},
        {"id": 90, "name": bv_dn, "display_name": bv_dn, "parent_id": False, "is_company": True, "company_id": False, "active": True},
        {"id": 91, "name": "Hoa", "display_name": f"{bv_dn}, Hoa", "parent_id": [90, bv_dn], "is_company": False, "email": "hoa.dn@example.invalid", "phone": "0988000001", "function": "Trưởng khoa", "company_id": False, "active": True},
        {"id": 95, "name": bv_tn, "display_name": bv_tn, "parent_id": False, "is_company": True, "company_id": False, "active": True},
        {"id": 96, "name": "Hoa", "display_name": f"{bv_tn}, Hoa", "parent_id": [95, bv_tn], "is_company": False, "email": "hoa.tn@example.invalid", "company_id": False, "active": True},
    ]


@pytest.mark.parametrize("query,expected_id", [
    ("Ban bảo vệ chăm sóc sức khỏe cán bộ tỉnh Bắc Giang, Trường", 61),
    ("ban bao ve cham soc suc khoe can bo tinh bac giang , truong", 61),
    ("Bệnh viện Đa khoa Đông Nam, Hoa", 91),
    ("benh vien da khoa dong nam, hoa", 91),
    ("Ban bảo vệ chăm sóc sức khỏe cán bộ tỉnh Bắc Giang", 60),
])
def test_partner_parent_child_exact_and_org_only(query, expected_id):
    svc = _make_service(_base_partners())
    res = svc.lookup("partners", query, limit=10)
    assert [row["id"] for row in res["items"]] == [expected_id]
    assert res["exact_match_unique"] is True


def test_duplicate_contacts_in_same_org_return_only_that_org_with_metadata():
    partners = _base_partners()
    bg = "Ban bảo vệ chăm sóc sức khỏe cán bộ tỉnh Bắc Giang"
    partners.append({
        "id": 64, "name": "Trường", "display_name": f"{bg}, Trường",
        "parent_id": [60, bg], "is_company": False,
        "email": "truong.kt@example.invalid", "phone": "0911000004", "function": "Phó phòng",
        "company_id": False, "active": True,
    })
    svc = _make_service(partners)
    res = svc.lookup("partners", f"{bg}, Trường", limit=10)
    assert [row["id"] for row in res["items"]] == [61, 64]
    assert res["exact_match_unique"] is False
    assert res["unique_query_match"] is False
    emails = {row["email"] for row in res["items"]}
    assert emails == {"truong.bg@example.invalid", "truong.kt@example.invalid"}
    # Never leaks parent org 60 or other provinces 71 / 81.
    assert {60, 71, 81}.isdisjoint({row["id"] for row in res["items"]})


@pytest.mark.parametrize("query", [
    "Ban bảo vệ chăm sóc sức khỏe cán bộ tỉnh Bắc Giang, Minh",
    "Ban bảo vệ chăm sóc sức khỏe cán bộ tỉnh Bắc Giang, Trưởng",
    "Ban bảo vệ chăm sóc sức khỏe cán bộ tỉnh Bắc Giang, Trương",
    "Ban bảo vệ chăm sóc sức khỏe cán bộ tỉnh Bắc Kạn, Trường",
    "Bệnh viện Đa khoa Đông Nam, Hằng",
])
def test_missing_or_near_match_contact_never_selects_parent_or_other_province(query):
    svc = _make_service(_base_partners())
    res = svc.lookup("partners", query, limit=10)
    assert res["items"] == []
    assert res["exact_match_unique"] is False
    assert res["unique_query_match"] is False

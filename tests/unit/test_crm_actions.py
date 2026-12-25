"""U2: CRM business rules (won guard, lost reason, archive prob=0 warning, custom fields, rental fail-closed)."""
from __future__ import annotations

from types import SimpleNamespace

import pytest

from app.business.catalog import ACTIONS
from app.business.crm_actions import validate_crm_prepare
from app.business.service import BusinessError, Unsupported
from app.quotations.rental import RentalUnavailableError, validate_rental_period, verify_rental_capability


class _Svc:
    def __init__(self, stages, custom_fields=None):
        self.stages = stages
        self._schema = {
            "id": {"type": "integer"},
            "type": {"type": "selection"},
            "priority": {"type": "selection"},
            **(custom_fields or {}),
        }
        self.company_id = 1
        self.ctx = SimpleNamespace(
            call=lambda model, method, args, kwargs=None: [
                s for s in self.stages if s["id"] in args[0][0][2]
            ] if model == "crm.stage" else [],
        )

    def schema(self, model):
        if model == "crm.stage":
            return {"id": {}, "name": {}, "is_won": {}, "team_id": {}}
        return self._schema

    def access(self, model, op):
        return True


def test_blocks_direct_won_stage_via_create_update_stage_and_probability():
    stages = [
        {"id": 1, "name": "Mới", "is_won": False, "team_id": False},
        {"id": 3, "name": "Trúng thầu", "is_won": True, "team_id": False},
    ]
    svc = _Svc(stages)
    for act in ("business.crm.create", "business.crm.update", "business.crm.stage"):
        with pytest.raises(Unsupported):
            validate_crm_prepare(svc, ACTIONS[act], {"values": {"stage_id": 3}}, {"type": "opportunity"}, {"stage_id": 3})
    for prob in (0, 100):
        with pytest.raises(Unsupported):
            validate_crm_prepare(svc, ACTIONS["business.crm.update"], {"values": {"probability": prob}}, {"type": "opportunity"}, {"probability": prob})


def test_archive_with_zero_probability_emits_warning():
    svc = _Svc([])
    _, warnings = validate_crm_prepare(svc, ACTIONS["business.crm.archive"], {}, {"type": "opportunity", "active": True, "probability": 0.0}, {"active": False})
    assert warnings and "xác suất 0%" in warnings[0]


def test_custom_classification_and_deal_type_mapping_and_refusal():
    custom = {
        "x_phan_loai": {"type": "selection", "string": "Phân loại", "selection": [("yes", "Đã có ngân sách"), ("no", "Chưa có ngân sách")]},
        "x_loai": {"type": "selection", "string": "Loại", "selection": [("prj", "Dự án"), ("ret", "Bán lẻ")]},
    }
    svc = _Svc([], custom_fields=custom)
    vals, _ = validate_crm_prepare(svc, ACTIONS["business.crm.create"], {"options": {"classification": "Chưa có ngân sách", "deal_type": "Dự án"}}, None, {})
    assert vals["x_phan_loai"] == "no" and vals["x_loai"] == "prj"

    svc_no_custom = _Svc([], custom_fields={})
    with pytest.raises(Unsupported):
        validate_crm_prepare(svc_no_custom, ACTIONS["business.crm.create"], {"options": {"classification": "Đã có ngân sách"}}, None, {})


def test_rental_capability_fails_closed_when_module_absent():
    fake_svc = SimpleNamespace(
        company_id=1,
        _rpc=lambda *args, **kwargs: [],
        _schema=lambda model: {},
    )
    cap = verify_rental_capability(fake_svc)
    assert cap["available"] is False
    assert "sale_renting" in cap["reason"]

    with pytest.raises(RentalUnavailableError):
        validate_rental_period("2026-12-26T15:00:00+07:00", "2026-12-25T15:00:00+07:00")

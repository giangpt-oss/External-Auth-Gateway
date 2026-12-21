from copy import deepcopy
from types import SimpleNamespace

import pytest

from app.business.service import BusinessError, BusinessService, Conflict


class StockContext:
    default_company_id = 1
    user = SimpleNamespace(odoo_uid=2)
    service = SimpleNamespace(client=SimpleNamespace(url="https://odoo.invalid"))

    def __init__(self):
        self.records = {
            "stock.picking": {18: dict(id=18, state="assigned", name="WH/OUT/00018", move_ids=[81],
                                       move_line_ids=[71], picking_type_id=4, backorder_ids=[], location_id=12)},
            "stock.move": {81: dict(id=81, picking_id=18, state="assigned", product_uom=1, product_uom_qty=10,
                                    quantity=7, product_id=5, move_line_ids=[71], returned_move_ids=[])},
            "stock.move.line": {71: dict(id=71, picking_id=18, move_id=81, product_id=5,
                                         quantity=7, product_uom_id=1, lot_id=False)},
            "stock.picking.type": {4: dict(id=4, create_backorder="ask")},
            "product.product": {5: dict(id=5, tracking="none", uom_id=1)},
            "uom.uom": {1: dict(id=1, rounding=0.01, category_id=1, factor=1)},
            "stock.location": {12: dict(id=12)},
            "stock.return.picking": {1: dict(id=1, picking_id=18, product_return_moves=[], location_id=12)},
        }
        self.writes = []
        self.wizard = None
        self.mutate = False
        self.child_quantity = None

    def selected_companies(self, _):
        return [1]

    def read_fields(self, model):
        return {key: {} for row in self.records[model].values() for key in row}

    def call(self, model, method, args=None, kwargs=None):
        if method in ("check_access_rights", "check_access_rule", "has_group", "has_access"):
            return True
        if method == "search_read":
            row = self.records[model].get(args[0][0][2])
            return [deepcopy({k: row[k] for k in kwargs["fields"] if k in row})] if row else []
        self.writes.append((model, method, args))
        if method == "write":
            self.records[model][args[0][0]].update(args[1])
        elif method == "button_validate" and self.wizard:
            return {"type": "ir.actions.act_window", "res_model": self.wizard}
        elif method in ("button_validate", "process_cancel_backorder"):
            self.records["stock.picking"][18]["state"] = "done"
            if self.child_quantity is not None:
                self.records["stock.picking"][18]["backorder_ids"] = [19]
                self.records["stock.picking"][19] = dict(id=19, state="assigned", backorder_id=18, move_ids=[82])
                self.records["stock.move"][82] = dict(id=82, state="assigned", picking_id=19, product_id=5,
                                                      product_uom=1, product_uom_qty=self.child_quantity)
            if self.mutate:
                self.records["stock.move.line"][71]["quantity"] = 4
        elif method == "create":
            return 100
        elif method == "action_create_returns":
            self.records["stock.picking"][19] = dict(id=19, state="draft", move_ids=[82], location_dest_id=12)
            self.records["stock.move"][82] = dict(id=82, picking_id=19, product_id=5, product_uom=1,
                                                  origin_returned_move_id=81, product_uom_qty=2, state="draft")
            return {"res_model": "stock.picking", "res_id": 19}
        else:
            raise AssertionError(method)
        return True


@pytest.fixture
def stock(monkeypatch):
    monkeypatch.setattr(BusinessService, "button", lambda *args: None)
    return StockContext()


def validate(ctx, qty=3, **options):
    return BusinessService(ctx).prepare("business.stock.validate", {
        "target_id": 18, "lines": [{"id": 71, "quantity": qty}], "options": options,
    })


def execute(ctx, prep):
    return BusinessService(ctx).execute(prep["action"], prep["payload"], prep["snapshot"], "stock-op")


def test_remainder_is_computed_from_demand(stock):
    prep = validate(stock)
    assert prep["status"] == "needs_information" and "7 còn lại" in prep["preview"]["notice"]
    assert stock.writes == []
    prep = validate(stock, 10)
    assert prep["status"] == "ready" and not prep["payload"]["options"]
    assert execute(stock, prep)["status"] == "completed"


def test_preview_and_readback_mismatch(stock):
    prep = validate(stock, backorder="cancel")
    assert prep["preview"]["execution_lines"] == [{"id": 71, "quantity": 3}]
    stock.mutate = True
    assert execute(stock, prep)["status"] == "check_required"
    assert stock.writes[0] == ("stock.move.line", "write", [[71], {"quantity": 3}])


def test_reject_unmentioned_move_and_changed_unit(stock):
    prep = validate(stock, backorder="cancel")
    stock.records["uom.uom"][1]["rounding"] = 1
    with pytest.raises(Conflict):
        execute(stock, prep)
    stock.records["stock.picking"][18]["move_ids"].append(82)
    stock.records["stock.move"][82] = dict(stock.records["stock.move"][81], id=82, move_line_ids=[])
    with pytest.raises(BusinessError):
        validate(stock, backorder="cancel")
    assert stock.writes == []


def test_conversion_and_policy(stock):
    stock.records["uom.uom"][2] = dict(id=2, category_id=1, factor=0.1, rounding=0.1)
    stock.records["stock.move.line"][71]["product_uom_id"] = 2
    assert validate(stock, 1)["status"] == "ready"
    stock.records["stock.picking.type"][4]["create_backorder"] = "never"
    assert "Odoo" in validate(stock, 0.5)["preview"]["notice"]
    with pytest.raises(BusinessError):
        validate(stock, 0.5, backorder="create")
    stock.records["uom.uom"][2]["category_id"] = 2
    with pytest.raises(BusinessError):
        validate(stock, 1)
    assert not stock.writes


def test_return_and_changed_availability(stock):
    stock.records["stock.picking"][18]["state"] = "done"
    stock.records["stock.move"][81].update(state="done", quantity=10)
    payload = {"target_id": 18, "lines": [{"move_id": 81, "quantity": 2}], "options": {"location_id": 12}}
    prep = BusinessService(stock).prepare("business.stock.return", payload)
    assert prep["preview"]["return_lines"] == payload["lines"]
    stock.records["stock.move"][81]["quantity"] = 1
    with pytest.raises(Conflict):
        execute(stock, prep)
    assert not stock.writes
    stock.records["stock.move"][81]["quantity"] = 10
    assert execute(stock, prep)["status"] == "completed"
    assert stock.writes[0][2][0]["product_return_moves"] == [(0, 0, {"product_id": 5, "move_id": 81, "quantity": 2})]


def test_continuation_is_bound_to_saved_lines(stock):
    stock.wizard = "stock.backorder.confirmation"
    result = execute(stock, validate(stock, backorder="cancel"))
    payload = {"target_id": 18, "_continuation": result["continuation"]}
    stock.records["stock.move.line"][71]["quantity"] = 4
    with pytest.raises(BusinessError):
        BusinessService(stock).prepare("business.stock.backorder", payload)
    stock.records["stock.move.line"][71]["quantity"] = 3
    prep = BusinessService(stock).prepare("business.stock.backorder", payload)
    assert execute(stock, prep)["status"] == "completed"
    assert [m for _, m, _ in stock.writes].count("button_validate") == 1


def test_unrecognized_wizard_stops(stock):
    stock.wizard = "stock.unrecognized"
    result = execute(stock, validate(stock, backorder="cancel"))
    assert result["status"] == "check_required" and "continuation" not in result
    assert len(stock.writes) == 2


@pytest.mark.parametrize("qty, expected", [(None, "check_required"), (6, "check_required"), (7, "completed")])
def test_backorder_readback(stock, qty, expected):
    stock.child_quantity = qty
    result = execute(stock, validate(stock, backorder="create"))
    assert result["status"] == expected


def test_pending_returns_reserve_quantity_and_zero_is_preserved(stock):
    stock.records["stock.picking"][18]["state"] = "done"
    stock.records["stock.move"][81].update(state="done", quantity=10, returned_move_ids=[82])
    stock.records["stock.move"][82] = dict(id=82, state="assigned", product_uom=1, quantity=0, product_uom_qty=9)
    payload = {"target_id": 18, "lines": [{"move_id": 81, "quantity": 2}], "options": {"location_id": 12}}
    with pytest.raises(BusinessError):
        BusinessService(stock).prepare("business.stock.return", payload)
    stock.records["stock.move"][82]["state"] = "done"
    assert BusinessService(stock).prepare("business.stock.return", payload)["status"] == "ready"
    assert not stock.writes

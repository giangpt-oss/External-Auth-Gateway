"""Post-create quotation reconciliation against the employee-confirmed snapshot."""
from __future__ import annotations

import json
import math
import time
from typing import Any

from app.quotations.tracking import QuotationRecordLink


def _m2o_id(value: Any) -> int | None:
    if isinstance(value, (list, tuple)) and value:
        first = value[0]
        return int(first) if isinstance(first, int) and not isinstance(first, bool) else None
    if isinstance(value, int) and not isinstance(value, bool) and value > 0:
        return value
    return None


def _m2o_label(value: Any) -> str:
    if isinstance(value, (list, tuple)) and len(value) > 1 and value[1]:
        return str(value[1])
    return str(value) if value not in (None, False, "") else ""


def _tax_id_list(value: Any) -> list[int]:
    if not value:
        return []
    if isinstance(value, (list, tuple)):
        if len(value) == 1 and isinstance(value[0], (list, tuple)) and len(value[0]) >= 3 and value[0][0] == 6:
            return sorted({int(x) for x in (value[0][2] or []) if isinstance(x, int) and not isinstance(x, bool)})
        out: list[int] = []
        for item in value:
            if isinstance(item, int) and not isinstance(item, bool):
                out.append(item)
            elif isinstance(item, (list, tuple)) and item:
                if item[0] == 6 and len(item) >= 3 and isinstance(item[2], list):
                    out.extend(int(x) for x in item[2] if isinstance(x, int) and not isinstance(x, bool))
                elif item[0] == 4 and len(item) >= 2 and isinstance(item[1], int):
                    out.append(item[1])
        return sorted(set(out))
    return []


def _to_float(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        num = float(value)
    except (TypeError, ValueError):
        return None
    return num if math.isfinite(num) else None


def _fmt_num(value: Any, currency: str = "") -> str:
    num = _to_float(value)
    if num is None:
        return "trống" if value in (None, False, "") else str(value)
    text = f"{num:,.0f}".replace(",", ".") if num.is_integer() else f"{num:,.2f}".replace(",", "X").replace(".", ",").replace("X", ".")
    return f"{text} {currency}".strip() if currency else text


def _fmt_delta(expected: float | None, actual: float | None, currency: str = "") -> str | None:
    if expected is None or actual is None:
        return None
    diff = actual - expected
    if abs(diff) <= 1e-4:
        return None
    sign = "+" if diff > 0 else "-"
    return f"{sign}{_fmt_num(abs(diff), currency)}"


def _close(a: Any, b: Any, abs_tol: float = 1e-4) -> bool:
    fa, fb = _to_float(a), _to_float(b)
    if fa is None and fb is None:
        return True
    if fa is None or fb is None:
        return False
    return math.isclose(fa, fb, rel_tol=1e-9, abs_tol=abs_tol)


def build_snapshot_from_preview(
    preview: dict[str, Any],
    payload: dict[str, Any] | None = None,
    values: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Build canonical confirmed snapshot from Gateway preview_form response."""
    payload = payload or {}
    values = values or {}
    lines = []
    for ln in preview.get("lines") or []:
        lines.append({
            "product_id": ln.get("product_id"),
            "product_label": ln.get("product") or ln.get("name") or str(ln.get("product_id") or ""),
            "quantity": _to_float(ln.get("quantity")),
            "uom_id": ln.get("uom_id"),
            "price_unit": _to_float(ln.get("price_unit")),
            "tax_ids": _tax_id_list(ln.get("tax_ids")),
            "discount": _to_float(ln.get("discount")) or 0.0,
            "customer_lead": _to_float(ln.get("customer_lead")),
            "price_subtotal": _to_float(ln.get("price_subtotal")),
            "price_tax": _to_float(ln.get("price_tax")),
            "price_total": _to_float(ln.get("price_total")),
        })
    return {
        "source": "preview_form",
        "state": "draft",
        "company_id": preview.get("company_id") or values.get("company_id"),
        "partner_id": preview.get("partner_id") or values.get("partner_id"),
        "partner_label": preview.get("partner_label") or "",
        "pricelist_id": preview.get("pricelist_id") or values.get("pricelist_id"),
        "pricelist_label": preview.get("pricelist_label") or "",
        "currency_id": preview.get("currency_id") or values.get("currency_id"),
        "currency_label": preview.get("currency_label") or "",
        "validity_date": preview.get("validity_date") or values.get("validity_date") or None,
        "payment_term_id": preview.get("payment_term_id") or values.get("payment_term_id"),
        "payment_term_label": preview.get("payment_term_label") or "",
        "user_id": values.get("user_id") or (payload.get("optional_fields") or {}).get("user_id"),
        "optional_fields": dict(payload.get("optional_fields") or {}),
        "amount_untaxed": _to_float(preview.get("amount_untaxed")),
        "amount_tax": _to_float(preview.get("amount_tax")),
        "amount_total": _to_float(preview.get("amount_total")),
        "rounding": _to_float(preview.get("currency_rounding")) or 1e-4,
        "lines": lines,
    }


def build_snapshot_from_prepared(values: dict[str, Any], payload: dict[str, Any] | None = None) -> dict[str, Any]:
    """Fallback snapshot built from prepared create values when no preview_form snapshot exists."""
    payload = payload or {}
    lines = []
    for cmd in values.get("order_line") or []:
        if not (isinstance(cmd, (list, tuple)) and len(cmd) >= 3 and isinstance(cmd[2], dict)):
            continue
        exp = cmd[2]
        uom_val = exp.get("product_uom_id") if "product_uom_id" in exp else exp.get("product_uom")
        tax_val = exp.get("tax_ids") if "tax_ids" in exp else exp.get("tax_id")
        lines.append({
            "product_id": exp.get("product_id"),
            "product_label": exp.get("name") or str(exp.get("product_id") or ""),
            "quantity": _to_float(exp.get("product_uom_qty")),
            "uom_id": uom_val,
            "price_unit": _to_float(exp.get("price_unit")),
            "tax_ids": _tax_id_list(tax_val) if tax_val is not None else None,
            "discount": _to_float(exp.get("discount")) if "discount" in exp else None,
            "customer_lead": _to_float(exp.get("customer_lead")) if "customer_lead" in exp else None,
            "price_subtotal": None,
            "price_tax": None,
            "price_total": None,
        })
    return {
        "source": "prepared_values",
        "state": "draft",
        "company_id": values.get("company_id"),
        "partner_id": values.get("partner_id"),
        "pricelist_id": values.get("pricelist_id"),
        "currency_id": values.get("currency_id"),
        "validity_date": values.get("validity_date") or None,
        "payment_term_id": values.get("payment_term_id"),
        "user_id": values.get("user_id"),
        "optional_fields": dict(payload.get("optional_fields") or {}),
        "amount_untaxed": None,
        "amount_tax": None,
        "amount_total": None,
        "rounding": 1e-4,
        "lines": lines,
    }


def build_snapshot_from_order(order: dict[str, Any]) -> dict[str, Any]:
    """Extract canonical comparison snapshot from an Odoo sale.order _readback dict."""
    lines = []
    for ln in order.get("lines") or []:
        uom_raw = ln.get("product_uom_id") if "product_uom_id" in ln else ln.get("product_uom")
        tax_raw = ln.get("tax_ids") if "tax_ids" in ln else ln.get("tax_id")
        lines.append({
            "product_id": _m2o_id(ln.get("product_id")),
            "product_label": _m2o_label(ln.get("product_id")) or str(ln.get("name") or ""),
            "quantity": _to_float(ln.get("product_uom_qty")),
            "uom_id": _m2o_id(uom_raw),
            "price_unit": _to_float(ln.get("price_unit")),
            "tax_ids": _tax_id_list(tax_raw),
            "discount": _to_float(ln.get("discount")) or 0.0,
            "customer_lead": _to_float(ln.get("customer_lead")),
            "price_subtotal": _to_float(ln.get("price_subtotal")),
            "price_tax": _to_float(ln.get("price_tax")),
            "price_total": _to_float(ln.get("price_total")),
        })
    return {
        "source": "odoo_readback",
        "state": order.get("state"),
        "company_id": _m2o_id(order.get("company_id")),
        "partner_id": _m2o_id(order.get("partner_id")),
        "partner_label": _m2o_label(order.get("partner_id")),
        "pricelist_id": _m2o_id(order.get("pricelist_id")),
        "pricelist_label": _m2o_label(order.get("pricelist_id")),
        "currency_id": _m2o_id(order.get("currency_id")),
        "currency_label": _m2o_label(order.get("currency_id")),
        "validity_date": str(order.get("validity_date")) if order.get("validity_date") not in (None, False, "") else None,
        "payment_term_id": _m2o_id(order.get("payment_term_id")),
        "payment_term_label": _m2o_label(order.get("payment_term_id")),
        "user_id": _m2o_id(order.get("user_id")),
        "amount_untaxed": _to_float(order.get("amount_untaxed")),
        "amount_tax": _to_float(order.get("amount_tax")),
        "amount_total": _to_float(order.get("amount_total")),
        "lines": lines,
    }


def compare_snapshots(expected: dict[str, Any], actual_order: dict[str, Any]) -> list[dict[str, Any]]:
    """Compare employee-confirmed snapshot against actual Odoo sale.order readback."""
    if not isinstance(expected, dict) or not isinstance(actual_order, dict):
        return [{"field": "snapshot", "label": "Dữ liệu đối chiếu", "expected": "hợp lệ", "actual": "thiếu"}]
    actual = build_snapshot_from_order(actual_order)
    cur = expected.get("currency_label") or actual.get("currency_label") or ""
    tol = max(1e-4, (_to_float(expected.get("rounding")) or 0.0) / 2.0)
    diffs: list[dict[str, Any]] = []

    def _add(field: str, label: str, exp_val: Any, act_val: Any, delta: str | None = None):
        item = {"field": field, "label": label, "expected": exp_val, "actual": act_val}
        if delta:
            item["delta"] = delta
        diffs.append(item)

    if expected.get("state") and actual.get("state") != expected["state"]:
        _add("state", "Trạng thái", expected["state"], actual.get("state"))
    for key, label, lbl_key in (
        ("partner_id", "Khách hàng", "partner_label"),
        ("company_id", "Công ty", None),
        ("pricelist_id", "Bảng giá", "pricelist_label"),
        ("currency_id", "Tiền tệ", "currency_label"),
        ("payment_term_id", "Điều khoản thanh toán", "payment_term_label"),
        ("user_id", "Nhân viên phụ trách", None),
    ):
        if expected.get(key) not in (None, False) and actual.get(key) != expected[key]:
            exp_disp = expected.get(lbl_key) or expected[key] if lbl_key else expected[key]
            act_disp = actual.get(lbl_key) or actual.get(key) if lbl_key else actual.get(key)
            _add(key, label, exp_disp, act_disp)

    if expected.get("validity_date") not in (None, False, ""):
        if str(actual.get("validity_date") or "") != str(expected["validity_date"]):
            _add("validity_date", "Ngày hết hạn", expected["validity_date"], actual.get("validity_date") or "trống")

    for name, supplied in (expected.get("optional_fields") or {}).items():
        if name in {"partner_id", "company_id", "pricelist_id", "currency_id", "payment_term_id", "user_id", "validity_date"}:
            continue
        raw_act = actual_order.get(name)
        if isinstance(raw_act, (list, tuple)) and len(raw_act) >= 1 and isinstance(raw_act[0], int) and not isinstance(supplied, list):
            cmp_act = raw_act[0]
        elif isinstance(supplied, list):
            cmp_act = sorted(raw_act or [])
            supplied = sorted(supplied)
        else:
            cmp_act = raw_act
        if cmp_act != supplied:
            _add(f"optional_fields.{name}", name, supplied, cmp_act)

    for key, label in (
        ("amount_untaxed", "Tiền hàng trước thuế"),
        ("amount_tax", "Tiền thuế"),
        ("amount_total", "Tổng tiền"),
    ):
        exp_v = expected.get(key)
        if exp_v is not None and not _close(exp_v, actual.get(key), abs_tol=tol):
            _add(
                key,
                label,
                _fmt_num(exp_v, cur),
                _fmt_num(actual.get(key), cur),
                _fmt_delta(_to_float(exp_v), _to_float(actual.get(key)), cur),
            )

    exp_lines = expected.get("lines") or []
    act_lines = actual.get("lines") or []
    if len(exp_lines) != len(act_lines):
        _add("line_count", "Số dòng sản phẩm", len(exp_lines), len(act_lines))
        return diffs

    for idx, (exp_ln, act_ln) in enumerate(zip(exp_lines, act_lines, strict=True)):
        pname = exp_ln.get("product_label") or act_ln.get("product_label") or f"Dòng {idx + 1}"
        if exp_ln.get("product_id") is not None and act_ln.get("product_id") != exp_ln["product_id"]:
            _add(f"lines.{idx}.product_id", f"Dòng {idx + 1} - Sản phẩm", exp_ln.get("product_label") or exp_ln["product_id"], act_ln.get("product_label") or act_ln.get("product_id"))
        if exp_ln.get("quantity") is not None and not _close(exp_ln["quantity"], act_ln.get("quantity"), abs_tol=1e-6):
            _add(f"lines.{idx}.product_uom_qty", f"Dòng {idx + 1} ({pname}) - Số lượng", _fmt_num(exp_ln["quantity"]), _fmt_num(act_ln.get("quantity")))
        if exp_ln.get("uom_id") is not None and act_ln.get("uom_id") != exp_ln["uom_id"]:
            _add(f"lines.{idx}.uom_id", f"Dòng {idx + 1} ({pname}) - Đơn vị", exp_ln["uom_id"], act_ln.get("uom_id"))
        if exp_ln.get("price_unit") is not None and not _close(exp_ln["price_unit"], act_ln.get("price_unit"), abs_tol=1e-4):
            _add(
                f"lines.{idx}.price_unit",
                f"Dòng {idx + 1} ({pname}) - Đơn giá",
                _fmt_num(exp_ln["price_unit"], cur),
                _fmt_num(act_ln.get("price_unit"), cur),
                _fmt_delta(_to_float(exp_ln["price_unit"]), _to_float(act_ln.get("price_unit")), cur),
            )
        if exp_ln.get("tax_ids") is not None and _tax_id_list(act_ln.get("tax_ids")) != _tax_id_list(exp_ln["tax_ids"]):
            _add(f"lines.{idx}.tax_ids", f"Dòng {idx + 1} ({pname}) - Thuế", _tax_id_list(exp_ln["tax_ids"]), _tax_id_list(act_ln.get("tax_ids")))
        if exp_ln.get("discount") is not None and not _close(exp_ln["discount"], act_ln.get("discount"), abs_tol=1e-4):
            _add(f"lines.{idx}.discount", f"Dòng {idx + 1} ({pname}) - Chiết khấu (%)", exp_ln["discount"], act_ln.get("discount"))
        if exp_ln.get("customer_lead") is not None and not _close(exp_ln["customer_lead"], act_ln.get("customer_lead"), abs_tol=1e-4):
            _add(f"lines.{idx}.customer_lead", f"Dòng {idx + 1} ({pname}) - Thời gian giao hàng", exp_ln["customer_lead"], act_ln.get("customer_lead"))
        if exp_ln.get("price_subtotal") is not None and not _close(exp_ln["price_subtotal"], act_ln.get("price_subtotal"), abs_tol=tol):
            _add(
                f"lines.{idx}.price_subtotal",
                f"Dòng {idx + 1} ({pname}) - Tiền hàng",
                _fmt_num(exp_ln["price_subtotal"], cur),
                _fmt_num(act_ln.get("price_subtotal"), cur),
                _fmt_delta(_to_float(exp_ln["price_subtotal"]), _to_float(act_ln.get("price_subtotal")), cur),
            )
        if exp_ln.get("price_total") is not None and not _close(exp_ln["price_total"], act_ln.get("price_total"), abs_tol=tol):
            _add(
                f"lines.{idx}.price_total",
                f"Dòng {idx + 1} ({pname}) - Thành tiền gồm thuế",
                _fmt_num(exp_ln["price_total"], cur),
                _fmt_num(act_ln.get("price_total"), cur),
                _fmt_delta(_to_float(exp_ln["price_total"]), _to_float(act_ln.get("price_total")), cur),
            )
    return diffs


def format_reconciliation_diff(diffs: list[dict[str, Any]]) -> str:
    if not diffs:
        return ""
    lines = ["⚠️ Phát hiện chênh lệch giữa bản đã xác nhận và báo giá Odoo vừa tạo:"]
    for item in diffs:
        delta_str = f" ({item['delta']})" if item.get("delta") else ""
        lines.append(f"• {item['label']}: {item['expected']} → {item['actual']}{delta_str}")
    lines.append("Đã tạm khóa gửi duyệt cho đến khi bạn chấp nhận bản Odoo hoặc chỉnh sửa xong.")
    return "\n".join(lines)


def save_confirmed_snapshot(sf, user_id: int, operation_id: str, snapshot: dict[str, Any]) -> None:
    with sf() as db:
        row = db.get(QuotationRecordLink, (user_id, operation_id))
        if not row:
            return
        row.confirmed_snapshot_json = json.dumps(snapshot, ensure_ascii=False)
        db.commit()


def record_reconciliation_result(
    sf,
    user_id: int,
    operation_id: str,
    *,
    status: str,
    diffs: list[dict[str, Any]] | None = None,
    actual_order: dict[str, Any] | None = None,
    order_version: str | None = None,
    accepted_by: int | None = None,
) -> None:
    with sf() as db:
        row = db.get(QuotationRecordLink, (user_id, operation_id))
        if not row:
            return
        row.reconciliation_status = status
        row.reconciliation_diff_json = json.dumps(diffs or [], ensure_ascii=False)
        if actual_order is not None:
            row.reconciliation_actual_json = json.dumps(build_snapshot_from_order(actual_order), ensure_ascii=False)
        if order_version is not None:
            row.reconciliation_order_version = order_version
        if accepted_by is not None:
            row.reconciliation_accepted_by = accepted_by
            row.reconciliation_accepted_at = time.time()
        db.commit()


def get_order_reconciliation(sf, *, tenant: str, database: str, order_id: int, company_id: int) -> dict[str, Any] | None:
    with sf() as db:
        row = (
            db.query(QuotationRecordLink)
            .filter_by(tenant=tenant, database=database, order_id=order_id, company_id=company_id)
            .order_by(QuotationRecordLink.created_at.desc())
            .first()
        )
        if not row or not row.reconciliation_status:
            return None
        try:
            diffs = json.loads(row.reconciliation_diff_json) if row.reconciliation_diff_json else []
        except (TypeError, ValueError):
            diffs = []
        try:
            confirmed = json.loads(row.confirmed_snapshot_json) if row.confirmed_snapshot_json else None
        except (TypeError, ValueError):
            confirmed = None
        try:
            actual = json.loads(row.reconciliation_actual_json) if row.reconciliation_actual_json else None
        except (TypeError, ValueError):
            actual = None
        return {
            "user_id": row.user_id,
            "operation_id": row.operation_id,
            "status": row.reconciliation_status,
            "diffs": diffs,
            "confirmed_snapshot": confirmed,
            "actual_snapshot": actual,
            "order_version": row.reconciliation_order_version,
            "accepted_by": row.reconciliation_accepted_by,
            "accepted_at": row.reconciliation_accepted_at,
        }

"""Quotation RPC boundary for validated quotation reads and writes."""

import math
import re
import unicodedata
from datetime import date, datetime
from typing import Any

from app.odoo.client import OdooAccessError, OdooClient, OdooError, OdooNetworkError
from app.quotations.approval import approval_control
from app.quotations.optional import OPTIONAL_FIELDS


class QuotationValidationError(ValueError):
    """The submitted quotation cannot be safely prepared or created."""


class QuotationMissingFields(QuotationValidationError):
    def __init__(self, fields, labels=None):
        super().__init__('Odoo cần bổ sung thông tin báo giá.')
        self.details = {'missing_fields': fields, 'field_labels': labels or {}}


LOOKUPS = {
    "partners": "res.partner",
    "products": "product.product",
    "taxes": "account.tax",
    "companies": "res.company",
    "currencies": "res.currency",
    "pricelists": "product.pricelist",
    "payment_terms": "account.payment.term",
    "uoms": "uom.uom",
    "fiscal_positions": "account.fiscal.position",
}


def _term_key(value: str) -> str:
    value = unicodedata.normalize('NFD', str(value or '').casefold().replace('đ', 'd'))
    return ' '.join(''.join(c if c.isalnum() else ' ' for c in value if unicodedata.category(c) != 'Mn').split())


def _pricelist_tokens(value: str) -> list[str]:
    norm = _term_key(re.sub(r'\s*\([A-Za-z]{3}\)\s*$', '', str(value or '')))
    norm = re.sub(r'\bkhach hang\b', 'kh', norm)
    stop = {'bang', 'gia', 'cho', 'ap', 'dung', 'muc', 'loai'}
    return [tok for tok in norm.split() if tok not in stop]
BASE_ORDER_FIELDS = {
    "partner_id", "partner_invoice_id", "partner_shipping_id", "company_id",
    "currency_id", "pricelist_id", "payment_term_id", "validity_date", "note",
    "fiscal_position_id", "client_order_ref", "origin",
}
ORDER_FIELDS = BASE_ORDER_FIELDS | set(OPTIONAL_FIELDS)
LINE_FIELDS = {"product_id", "name", "product_uom_qty", "product_uom", "product_uom_id", "price_unit", "tax_id", "tax_ids", "customer_lead"}
SAFE_TYPES = {"char", "text", "html", "integer", "float", "monetary", "boolean", "date", "datetime", "selection", "many2one", "many2many"}
ATTRIBUTES = ["string", "type", "required", "readonly", "store", "selection", "relation", "compute"]


def _id(value: Any, label: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise QuotationValidationError(f"{label} phải là ID số nguyên dương đã được tra cứu.")
    return value


def _number(value: Any, label: str, positive: bool = False) -> float:
    if isinstance(value, bool) or not isinstance(value, float | int) or not math.isfinite(value):
        raise QuotationValidationError(f"{label} phải là số hữu hạn.")
    if value < 0 or (positive and value == 0):
        raise QuotationValidationError(f"{label} không hợp lệ.")
    return float(value)


def _m2o(value: Any) -> int | None:
    return value[0] if isinstance(value, list | tuple) and value else None


class QuotationService:
    def __init__(self, client: OdooClient, uid: int, secret: str):
        self.client, self.uid, self.secret = client, uid, secret
        self.on_rpc_started = None
        self._schemas: dict[str, dict] = {}
        self._records: dict = {}
        self._company_cache: dict = {}
        self._user_lang: str | None = None
        self._create_checked = False

    def _rpc(self, model: str, method: str, args: list, company_id: int | None = None, **kwargs):
        ctx = dict(kwargs.get("context") or {})
        if company_id:
            ctx.update({"allowed_company_ids": [company_id], "force_company": company_id})
        user_lang = getattr(self, "_user_lang", None)
        if user_lang and "lang" not in ctx:
            ctx["lang"] = user_lang
        if ctx:
            kwargs["context"] = ctx
        if self.on_rpc_started:
            self.on_rpc_started(model, method)
        return self.client.execute(self.uid, self.secret, model, method, args, kwargs)

    def _schema(self, model: str) -> dict:
        if model not in self._schemas:
            self._schemas[model] = self._rpc(model, "fields_get", [], attributes=ATTRIBUTES)
        return self._schemas[model]

    def _companies(self, company_id: int | None = None) -> tuple[int, list[int]]:
        if company_id in self._company_cache:
            return self._company_cache[company_id]
        rows = self._rpc("res.users", "read", [[self.uid]], fields=["company_id", "company_ids", "lang"])
        if not rows:
            raise OdooAccessError("Không đọc được công ty của tài khoản.")
        if isinstance(rows[0].get("lang"), str) and rows[0]["lang"]:
            self._user_lang = rows[0]["lang"]
        allowed = rows[0].get("company_ids") or []
        chosen = _id(company_id, "company_id") if company_id is not None else _m2o(rows[0].get("company_id"))
        if not chosen or chosen not in allowed:
            raise OdooAccessError("Công ty không thuộc phạm vi tài khoản.")
        self._company_cache[company_id] = (chosen, allowed)
        return chosen, allowed

    def _record(self, model: str, record_id: int, company_id: int, fields: list[str] | None = None) -> dict:
        record_id = _id(record_id, model)
        if model == "res.company" and record_id != company_id:
            raise OdooAccessError("Quan hệ công ty phải trùng công ty của báo giá.")
        schema = self._schema(model)
        requested = [f for f in (fields or ["id", "display_name", "company_id", "active"]) if f in schema or f == "id"]
        for f in ("company_id", "active"):
            if f in schema and f not in requested:
                requested.append(f)
        cached = self._records.get((model, record_id, company_id))
        if cached and set(requested).issubset(cached):
            return dict(cached)
        rows = self._rpc(model, "search_read", [[("id", "=", record_id)]], company_id, fields=requested, limit=1)
        if not rows:
            raise OdooAccessError(f"Không tìm thấy hoặc không có quyền đọc {model} #{record_id}.")
        row = rows[0]
        if row.get("active") is False:
            raise QuotationValidationError(f"{model} #{record_id} đã bị lưu trữ.")
        if row.get("company_id") and _m2o(row["company_id"]) != company_id:
            raise OdooAccessError(f"{model} #{record_id} thuộc công ty khác.")
        self._records[(model, record_id, company_id)] = row
        return row

    def _check_create(self):
        if self._create_checked:
            return
        for model in ("sale.order", "sale.order.line"):
            for operation in ("read", "create"):
                if not self._rpc(model, "check_access_rights", [operation, False]):
                    raise OdooAccessError(f"Không có quyền {operation} {model}.")
        self._create_checked = True

    def _editable(self, model: str) -> dict:
        base = ORDER_FIELDS if model == "sale.order" else LINE_FIELDS
        return {name: spec for name, spec in self._schema(model).items()
                if (name in base or name.startswith("x_")) and not spec.get("readonly")
                and not spec.get("compute") and not approval_control(name)}

    def optional_spec(self, field: str, company_id: int | None = None) -> dict:
        company_id, _ = self._companies(company_id)
        if field not in OPTIONAL_FIELDS:
            raise QuotationValidationError('Mục tùy chọn không được hỗ trợ.')
        label, kind, relation = OPTIONAL_FIELDS[field]
        spec = self._schema('sale.order').get(field) or {}
        available = (spec.get('type') == kind and spec.get('relation') == relation
                     and not spec.get('readonly') and not spec.get('compute')
                     and bool(self._rpc('sale.order', 'check_access_rights', ['write', False], company_id)))
        return {'field': field, 'label': label, 'type': kind, 'relation': relation,
                'available': bool(available), 'company_id': company_id,
                'options': [{'value': item[0], 'label': item[1]}
                            for item in spec.get('selection', [])] if kind == 'selection' else [],
                'message': '' if available else f'{label} không có trường phù hợp hoặc tài khoản không có quyền sửa trên Odoo.'}

    def _optional_domain(self, model: str, company_id: int) -> list:
        schema = self._schema(model)
        domain = []
        if model == 'res.users':
            domain.append(('company_ids', 'in', [company_id]))
            if 'share' in schema:
                domain.append(('share', '=', False))
        elif 'company_id' in schema:
            domain += ['|', ('company_id', '=', False), ('company_id', '=', company_id)]
        if 'active' in schema:
            domain.append(('active', '=', True))
        if model == 'crm.lead' and 'type' in schema:
            domain.append(('type', '=', 'opportunity'))
        return domain

    def optional_candidates(self, field: str, query: str = '', company_id: int | None = None) -> dict:
        spec = self.optional_spec(field, company_id)
        if not spec['available'] or spec['type'] not in ('many2one', 'many2many'):
            raise QuotationValidationError(spec['message'] or 'Mục này không phải danh mục Odoo.')
        model, company_id = spec['relation'], spec['company_id']
        schema = self._schema(model)
        fields = [name for name in ('id', 'name', 'display_name', 'company_id') if name in schema or name == 'id']
        domain = self._optional_domain(model, company_id)
        term = query.strip()[:150]
        if term:
            domain.append(('display_name', 'ilike', term))
        rows = self._rpc(model, 'search_read', [domain], company_id, fields=fields,
                         order='id asc', limit=20, context={'lang': 'vi_VN'})
        if term and not rows:
            domain[-1] = ('display_name', 'ilike', term)
            rows = self._rpc(model, 'search_read', [domain], company_id, fields=fields,
                             order='id asc', limit=20, context={'lang': 'en_US'})
        if not rows and term:
            rows = self._rpc(model, 'search_read', [self._optional_domain(model, company_id)],
                             company_id, fields=fields, order='id asc', limit=10,
                             context={'lang': 'vi_VN'})
        exact = [row for row in rows if term and _term_key(term) in
                 {_term_key(row.get('name')), _term_key(row.get('display_name'))}]
        return {'field': field, 'company_id': company_id, 'items': rows,
                'exact_match_unique': len(exact) == 1 and len(rows) == 1}

    def _optional_record(self, model: str, record_id: int, company_id: int) -> dict:
        domain = self._optional_domain(model, company_id) + [('id', '=', _id(record_id, model))]
        schema = self._schema(model)
        fields = [name for name in ('id', 'name', 'display_name') if name in schema or name == 'id']
        rows = self._rpc(model, 'search_read', [domain], company_id, fields=fields,
                         limit=1, context={'lang': 'vi_VN'})
        if not rows:
            raise OdooAccessError(f'Không đọc được bản ghi {model} trong công ty được phép.')
        return rows[0]

    def optional_values(self, supplied: dict, company_id: int, existing: dict | None = None) -> dict:
        if not isinstance(supplied, dict) or set(supplied) - set(OPTIONAL_FIELDS):
            raise QuotationValidationError('Mục tùy chọn chưa được hỗ trợ.')
        result = {}
        for field, value in supplied.items():
            spec = self.optional_spec(field, company_id)
            if not spec['available']:
                raise QuotationValidationError(spec['message'])
            kind = spec['type']
            if value is False and kind != 'boolean' and field != 'user_id':
                result[field] = [[6, 0, []]] if kind == 'many2many' else False
                continue
            if value == [] and kind == 'many2many':
                result[field] = [[6, 0, []]]
                continue
            if kind == 'boolean':
                if not isinstance(value, bool):
                    raise QuotationValidationError(f"{spec['label']} phải là Có hoặc Không.")
                result[field] = value
            elif kind == 'selection':
                if not isinstance(value, str) or value not in {item['value'] for item in spec['options']}:
                    raise QuotationValidationError(f"Giá trị {spec['label']} không có trong lựa chọn Odoo.")
                result[field] = value
            elif kind == 'char':
                if not isinstance(value, str) or not value.strip() or len(value) > 255:
                    raise QuotationValidationError(f"{spec['label']} phải là văn bản không rỗng, tối đa 255 ký tự.")
                result[field] = value.strip()
            elif kind == 'datetime':
                try:
                    parsed = datetime.strptime(value, '%Y-%m-%d %H:%M:%S')
                except (TypeError, ValueError) as exc:
                    raise QuotationValidationError(f"{spec['label']} phải có dạng YYYY-MM-DD HH:MM:SS theo UTC.") from exc
                result[field] = parsed.strftime('%Y-%m-%d %H:%M:%S')
            elif kind == 'many2one':
                self._optional_record(spec['relation'], value, company_id)
                result[field] = value
            elif kind == 'many2many':
                if (not isinstance(value, list) or not value or len(value) > 30
                        or any(type(item) is not int or item <= 0 for item in value)
                        or len(set(value)) != len(value)):
                    raise QuotationValidationError(f"{spec['label']} cần danh sách ID hợp lệ, không trùng.")
                for record_id in value:
                    self._optional_record(spec['relation'], record_id, company_id)
                result[field] = [[6, 0, value]]
        if (result.get('incoterm_location') not in (None, False)
                and not (supplied.get('incoterm') or (existing or {}).get('incoterm'))):
            raise QuotationValidationError('Địa điểm Incoterm cần chọn Incoterm trước.')
        return result

    def salesperson(self, selected_user_id: int | None = None, company_id: int | None = None) -> dict:
        """Resolve a sale user under the authenticated Odoo identity and company."""
        company_id, _ = self._companies(company_id)
        odoo_uid = _id(self.uid, 'Odoo user ID của người tạo')
        target = _id(selected_user_id, 'Nhân viên sales') if selected_user_id is not None else odoo_uid
        spec = self.optional_spec('user_id', company_id)
        if not spec['available']:
            raise QuotationValidationError(spec['message'])
        try:
            row = self._optional_record('res.users', target, company_id)
        except OdooAccessError as exc:
            label = 'Nhân viên sales đã chọn' if selected_user_id is not None else 'Tài khoản Odoo của người tạo'
            raise OdooAccessError(f'{label} không hợp lệ hoặc không thuộc công ty được phép; hãy kiểm tra/chọn lại.') from exc
        return {'id': row['id'], 'name': row.get('display_name') or row.get('name') or str(row['id']),
                'source': 'selected' if selected_user_id is not None else 'creator'}

    def optional_defaults(self, company_id: int | None = None, selected_user_id: int | None = None,
                          partner_id: int | None = None, pricelist_id: int | None = None,
                          payment_term_id: int | None = None,
                          fiscal_position_id: int | None = None) -> dict:
        """Read Odoo's company/user defaults without creating a sale order.

        Only return defaults that can also be validated and sent explicitly in
        the eventual create payload. Read safe company and user defaults when
        default_get omits them.
        """
        company_id, _ = self._companies(company_id)
        sale = self.salesperson(selected_user_id, company_id)
        context = {'default_company_id': company_id, 'default_user_id': sale['id']}
        partner = None
        for field, model, value in (
            ('partner_id', 'res.partner', partner_id),
            ('pricelist_id', 'product.pricelist', pricelist_id),
            ('payment_term_id', 'account.payment.term', payment_term_id),
        ):
            if value is not None:
                record = self._record(model, value, company_id, ['id', 'property_account_position_id']
                                      if field == 'partner_id' else ['id'])
                if field == 'partner_id':
                    partner = record
                context['default_' + field] = value
        if fiscal_position_id is not None:
            self._optional_record('account.fiscal.position', fiscal_position_id, company_id)
            context['default_fiscal_position_id'] = fiscal_position_id
        fields = [field for field in OPTIONAL_FIELDS if field not in
                  ('user_id', 'client_order_ref', 'origin')]
        raw = self._rpc('sale.order', 'default_get', [fields], company_id, context=context)
        # Odoo 19 computes several editable sale.order fields after form inputs
        # are applied. default_get alone omits team_id and warehouse_id even
        # though the quotation form and the eventual create compute them.
        # onchange operates on an unsaved pseudo-record: it does not create an
        # order. Include empty computed fields so Odoo actually evaluates them.
        form_inputs = {'company_id': company_id, 'user_id': sale['id']}
        for field, value in (('partner_id', partner_id), ('pricelist_id', pricelist_id),
                             ('payment_term_id', payment_term_id)):
            if value is not None:
                form_inputs[field] = value
        computed_meta = self._rpc('sale.order', 'fields_get',
                                  [fields], company_id, attributes=['depends'])
        computed = [field for field in fields
                    if computed_meta.get(field, {}).get('depends')]
        form = dict(form_inputs)
        for field in computed:
            if field not in form:
                form[field] = raw.get(field, False)
        spec = {field: {} for field in (*form_inputs, *computed)}
        changed = [field for field in ('company_id', 'user_id', 'partner_id',
                                       'pricelist_id', 'payment_term_id') if field in form_inputs]
        onchange_fields = set()
        if computed:
            response = self._rpc('sale.order', 'onchange', [[], form, changed, spec],
                                 company_id, context=context)
            if not isinstance(response, dict) or not isinstance(response.get('value'), dict):
                raise QuotationValidationError('Odoo không trả giá trị mặc định hợp lệ cho báo giá.')
            for field in computed:
                if field in response['value']:
                    raw[field] = response['value'][field]
                    onchange_fields.add(field)
        if fiscal_position_id is not None:
            raw['fiscal_position_id'] = fiscal_position_id
        elif 'fiscal_position_id' not in raw and partner:
            position = partner.get('property_account_position_id')
            if isinstance(position, (list, tuple)) and position:
                raw['fiscal_position_id'] = position[0]
        company_schema = self._schema('res.company')
        company_fields = [field for field in ('portal_confirmation_sign', 'portal_confirmation_pay')
                          if field in company_schema]
        company = self._record('res.company', company_id, company_id, ['id', *company_fields])
        for order_field, setting_field in (
            ('require_signature', 'portal_confirmation_sign'),
            ('require_payment', 'portal_confirmation_pay'),
        ):
            if (order_field not in raw and setting_field in company
                    and type(company[setting_field]) is bool):
                raw[order_field] = company[setting_field]
        user_schema = self._schema('res.users')
        user_fields = [field for field in ('sale_team_id', 'property_warehouse_id') if field in user_schema]
        user = self._rpc('res.users', 'read', [[sale['id']]], company_id, fields=user_fields)
        if user:
            for order_field, user_field in (('team_id', 'sale_team_id'),
                                            ('warehouse_id', 'property_warehouse_id')):
                relation = user[0].get(user_field)
                if order_field not in raw and isinstance(relation, (list, tuple)) and relation:
                    raw[order_field] = relation[0]
        items = {}
        for field in fields:
            if field not in raw:
                continue
            value = raw[field]
            kind = OPTIONAL_FIELDS[field][1]
            if kind == 'many2one' and type(value) is not int:
                continue
            if kind == 'boolean' and type(value) is not bool:
                continue
            if kind == 'many2many':
                if (isinstance(value, list) and len(value) == 1
                        and isinstance(value[0], (list, tuple)) and len(value[0]) == 3
                        and value[0][0] == 6 and value[0][1] == 0):
                    value = value[0][2]
                if not isinstance(value, list) or not value:
                    continue
            if kind not in ('boolean', 'many2one') and value in (False, None, ''):
                continue
            if (field == 'team_id' and selected_user_id not in (None, self.uid)
                    and field not in onchange_fields):
                continue
            try:
                self.optional_values({field: value}, company_id)
                spec = self.optional_spec(field, company_id)
                if kind == 'many2one':
                    row = self._optional_record(spec['relation'], value, company_id)
                    label = row.get('display_name') or row.get('name')
                elif kind == 'many2many':
                    rows = [self._optional_record(spec['relation'], item, company_id) for item in value]
                    label = ', '.join(row.get('display_name') or row.get('name') or '' for row in rows)
                elif kind == 'selection':
                    label = next(item['label'] for item in spec['options'] if item['value'] == value)
                else:
                    label = value
                if label is not None:
                    items[field] = {'value': value, 'label': label,
                                    'source': 'explicit' if field == 'fiscal_position_id'
                                    and fiscal_position_id is not None else 'default'}
            except (OdooAccessError, QuotationValidationError, StopIteration, TypeError, ValueError):
                continue
        return {'company_id': company_id, 'items': items}

    def optional_current(self, order_id: int, company_id: int) -> dict:
        """Read optional values from the exact saved quotation under the sale user's rights."""
        company_id, _ = self._companies(company_id)
        schema = self._schema('sale.order')
        fields = [field for field in OPTIONAL_FIELDS if field in schema]
        rows = self._rpc('sale.order', 'search_read',
                         [[('id', '=', _id(order_id, 'order_id')), ('company_id', '=', company_id)]],
                         company_id, fields=fields, limit=1)
        if len(rows) != 1:
            raise OdooAccessError('Không đọc được báo giá trong công ty được phép.')
        items = {}
        for field in fields:
            value = rows[0].get(field)
            kind, relation = OPTIONAL_FIELDS[field][1:]
            if kind == 'boolean':
                if type(value) is bool:
                    items[field] = {'value': value, 'label': value}
                continue
            if value in (None, False, '', []):
                continue
            if kind == 'many2one':
                if not isinstance(value, (list, tuple)) or len(value) < 2:
                    continue
                items[field] = {'value': value[0], 'label': value[1]}
            elif kind == 'many2many':
                if not isinstance(value, list):
                    continue
                try:
                    names = [self._optional_record(relation, item, company_id).get('display_name') or ''
                             for item in value]
                except OdooAccessError:
                    continue
                if all(names):
                    items[field] = {'value': value, 'label': ', '.join(names)}
            elif kind == 'selection':
                options = self.optional_spec(field, company_id)['options']
                label = next((item['label'] for item in options if item['value'] == value), None)
                if label:
                    items[field] = {'value': value, 'label': label}
            else:
                items[field] = {'value': value, 'label': value}
        return items

    def metadata(self, company_id: int | None = None) -> dict:
        company_id, allowed = self._companies(company_id)
        self._check_create()
        result = {"company_id": company_id, "allowed_company_ids": allowed, "models": {},
                  "pricing": "odoo_default_or_explicit", "totals": "Odoo tính chính thức sau khi tạo nháp."}
        for model in ("sale.order", "sale.order.line"):
            editable = self._editable(model)
            defaults = self._rpc(model, "default_get", [list(editable)], company_id)
            fields, unsupported = {}, []
            for name, spec in editable.items():
                supported = spec.get("type") in SAFE_TYPES or name == "tax_id"
                if spec.get("type") in ("many2one", "many2many") and spec.get("relation") not in (set(LOOKUPS.values()) | {item[2] for item in OPTIONAL_FIELDS.values() if item[2]}):
                    supported = False
                fields[name] = {k: v for k, v in spec.items() if k != "compute"}
                fields[name]["supported"] = supported
                if spec.get("required") and not supported and not defaults.get(name):
                    unsupported.append(name)
            # Unknown mandatory writable standard fields cannot silently disappear.
            extra = [name for name, spec in self._schema(model).items()
                     if spec.get("required") and not spec.get("readonly") and not spec.get("compute")
                     and name not in editable and name not in {"order_id", "order_line", "name", "state", "date_order", "user_id"}]
            extra_defaults = self._rpc(model, "default_get", [extra], company_id) if extra else {}
            unsupported.extend(name for name in extra if not extra_defaults.get(name))
            result["models"][model] = {"fields": fields, "defaults": defaults, "unsupported_required_fields": unsupported}
        return result

    def lookup(self, kind: str, query: str = "", company_id: int | None = None, limit: int = 10) -> dict:
        company_id, allowed = self._companies(company_id)
        if kind not in LOOKUPS:
            raise QuotationValidationError("Loại tra cứu báo giá không được hỗ trợ.")
        if kind == 'payment_terms':
            return self._lookup_payment_terms(query, company_id)
        model = LOOKUPS[kind]
        schema = self._schema(model)
        fields = [f for f in ["id", "display_name", "name", "default_code", "list_price", "uom_id", "currency_id", "company_id", "amount", "amount_type", "price_include", "type_tax_use"] if f in schema or f == "id"]
        domain = []
        if "company_id" in schema:
            domain += ["|", ("company_id", "=", False), ("company_id", "=", company_id)]
        if kind == "companies":
            domain.append(("id", "in", allowed))
        if kind == "taxes":
            domain.append(("type_tax_use", "in", ["sale", "none"]))
        if kind == "products" and "sale_ok" in schema:
            domain.append(("sale_ok", "=", True))
        if query.strip() and kind in ('partners', 'products', 'pricelists', 'payment_terms'):
            term = query.strip()[:150].replace('\\', '\\\\').replace('%', '\\%').replace('_', '\\_')
            searchable = [field for field in ('display_name', 'name', 'default_code') if field in schema]
            if searchable:
                exact_domain = domain + ['|'] * (len(searchable) - 1) + [(field, '=ilike', term) for field in searchable]
                user_lang = getattr(self, "_user_lang", None)
                langs_to_try = [user_lang]
                if kind == 'payment_terms':
                    for fallback_lang in ('vi_VN', 'en_US'):
                        if fallback_lang not in langs_to_try:
                            langs_to_try.append(fallback_lang)
                for try_lang in langs_to_try:
                    extra_ctx = {'context': {'lang': try_lang}} if try_lang else {}
                    exact = self._rpc(model, 'search_read', [exact_domain], company_id, fields=fields, order='id asc', limit=2, **extra_ctx)
                    if len(exact) == 1:
                        return {'kind': kind, 'company_id': company_id, 'items': exact, 'exact_match_unique': True}
        if query.strip():
            term = query.strip()[:150]
            if kind == 'products' and 'default_code' in schema:
                sub_domain = domain + ['|', ('display_name', 'ilike', term), ('default_code', 'ilike', term)]
            else:
                sub_domain = domain + [('display_name', 'ilike', term)]
            rows = self._rpc(model, "search_read", [sub_domain], company_id, fields=fields, order="id asc", limit=max(1, min(int(limit), 20)))
            if not rows and kind == 'pricelists':
                q_tokens = set(_pricelist_tokens(query))
                if q_tokens:
                    catalog = self._rpc(model, "search_read", [domain], company_id, fields=fields, order="id asc", limit=50)
                    matched = [
                        row for row in (catalog or [])
                        if q_tokens.issubset(
                            set(_pricelist_tokens(row.get('display_name') or ''))
                            | set(_pricelist_tokens(row.get('name') or ''))
                        )
                    ]
                    if matched:
                        rows = matched[:max(1, min(int(limit), 20))]
            if not rows and kind == 'payment_terms':
                user_lang = getattr(self, "_user_lang", None)
                for alt_lang in ('vi_VN', 'en_US'):
                    if alt_lang == user_lang:
                        continue
                    rows = self._rpc(model, "search_read", [sub_domain], company_id, fields=fields, order="id asc", limit=max(1, min(int(limit), 20)), context={'lang': alt_lang})
                    if rows:
                        break
            return {"kind": kind, "company_id": company_id, "items": rows,
                    "unique_query_match": bool(query.strip() and len(rows) == 1)}
        rows = self._rpc(model, "search_read", [domain], company_id, fields=fields, order="id asc", limit=max(1, min(int(limit), 20)))
        return {"kind": kind, "company_id": company_id, "items": rows,
                "unique_query_match": bool(query.strip() and len(rows) == 1)}

    def _lookup_payment_terms(self, query: str, company_id: int) -> dict:
        model = 'account.payment.term'
        schema = self._schema(model)
        domain = ['|', ('company_id', '=', False), ('company_id', '=', company_id)] if 'company_id' in schema else []
        fields = [field for field in ('id', 'name', 'display_name', 'company_id') if field in schema or field == 'id']
        user = self._rpc('res.users', 'read', [[self.uid]], fields=['lang'])
        user_lang = (user[0].get('lang') if user else None) or 'vi_VN'
        def catalog(lang):
            return self.client.execute(self.uid, self.secret, model, 'search_read', [domain],
                {'fields': fields, 'order': 'id asc', 'limit': 200,
                 'context': {'lang': lang, 'allowed_company_ids': [company_id], 'force_company': company_id}})
        visible = catalog(user_lang)
        english = {row['id']: row for row in catalog('en_US')}
        key = _term_key(query)
        for row in visible:
            source = english.get(row['id'], {})
            row['api_name'] = source.get('name') or source.get('display_name') or ''
        exact = [row for row in visible if key and key in {
            _term_key(row.get('name')), _term_key(row.get('display_name')), _term_key(row.get('api_name'))}]
        if exact:
            rows = exact
        else:
            words = set(key.split())
            def score(row):
                names = (_term_key(row.get('name')), _term_key(row.get('api_name')))
                overlap = max((len(words.intersection(name.split())) for name in names), default=0)
                # A short request for immediate payment must not favor a partial-payment term.
                complexity = bool(re.search(r'\d|%|/', ' '.join(names)))
                penalty = 2 if complexity and not any(word.isdigit() for word in words) else 0
                return (overlap - penalty, -int(complexity), -row['id'])
            rows = sorted(visible, key=score, reverse=True)
        return {'kind': 'payment_terms', 'company_id': company_id, 'items': rows[:20],
                'exact_match_unique': len(exact) == 1, 'unique_query_match': False}

    def optional_metadata(self, field: str, company_id: int | None = None) -> dict:
        company_id, _ = self._companies(company_id)
        if field not in OPTIONAL_FIELDS or approval_control(field):
            return {"available": False, "message": "Trường tùy chọn không thuộc danh mục hỗ trợ."}
        spec = self._schema("sale.order").get(field)
        if not spec or spec.get("readonly"):
            return {"available": False, "message": f"Trường {field} hiện không khả dụng hoặc chỉ đọc trên Odoo."}
        kind = spec.get("type")
        if kind == "boolean":
            return {"available": True, "type": "boolean", "options": []}
        if kind == "selection":
            options = [{"value": val, "label": lbl} for val, lbl in (spec.get("selection") or [])]
            return {"available": bool(options), "type": "selection", "options": options}
        if kind == "datetime":
            return {"available": True, "type": "datetime", "options": []}
        if kind in ("many2one", "many2many"):
            relation = spec.get("relation")
            if not relation or not self._rpc(relation, "check_access_rights", ["read", False]):
                return {"available": False, "message": f"Tài khoản chưa có quyền tra cứu {field} trên Odoo."}
            return {"available": True, "type": kind, "relation": relation, "options": []}
        if kind in ("char", "text"):
            return {"available": True, "type": "char", "options": []}
        return {"available": False, "message": f"Kiểu dữ liệu {kind} của {field} chưa được hỗ trợ."}

    def _optional_candidates_simple(self, field: str, query: str = "", company_id: int | None = None, limit: int = 10) -> dict:
        company_id, _ = self._companies(company_id)
        meta = self.optional_metadata(field, company_id)
        if not meta.get("available") or meta.get("type") not in ("many2one", "many2many"):
            raise QuotationValidationError(meta.get("message") or "Trường này không hỗ trợ tra cứu danh mục.")
        relation = meta["relation"]
        rel_schema = self._schema(relation)
        fields = [f for f in ("id", "display_name", "name", "company_id") if f in rel_schema or f == "id"]
        domain: list[Any] = []
        if "company_id" in rel_schema:
            domain += ["|", ("company_id", "=", False), ("company_id", "=", company_id)]
        if "active" in rel_schema:
            domain.append(("active", "=", True))
        if relation == "res.users" and "share" in rel_schema:
            domain.append(("share", "=", False))
        term = (query or "").strip()[:150]
        if term:
            escaped = term.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
            searchable = [f for f in ("display_name", "name") if f in rel_schema]
            if searchable:
                exact_dom = domain + ["|"] * (len(searchable) - 1) + [(f, "=ilike", escaped) for f in searchable]
                exact = self._rpc(relation, "search_read", [exact_dom], company_id, fields=fields, order="id asc", limit=2)
                if len(exact) == 1:
                    return {"field": field, "company_id": company_id, "items": exact, "exact_match_unique": True}
            domain.append(("display_name" if "display_name" in rel_schema else "name", "ilike", term))
        rows = self._rpc(relation, "search_read", [domain], company_id, fields=fields, order="id asc", limit=max(1, min(int(limit), 20)))
        return {"field": field, "company_id": company_id, "items": rows, "exact_match_unique": False}

    def _optional_values(self, data: Any, company_id: int) -> dict:
        if not isinstance(data, dict):
            raise QuotationValidationError("optional_fields phải là một object.")
        from datetime import datetime

        order_schema = self._schema("sale.order")
        clean: dict[str, Any] = {}
        for name, value in data.items():
            if name not in OPTIONAL_FIELDS or approval_control(name):
                raise QuotationValidationError(f"Trường tùy chọn {name} không được phép ghi.")
            spec = order_schema.get(name)
            if not spec or spec.get("readonly"):
                raise QuotationValidationError(f"Trường {name} hiện không khả dụng trên Odoo.")
            kind = spec.get("type")
            if kind == "boolean":
                if not isinstance(value, bool):
                    raise QuotationValidationError(f"{name} phải là boolean.")
                clean[name] = value
            elif kind == "selection":
                allowed_vals = [s[0] for s in (spec.get("selection") or [])]
                if value not in allowed_vals:
                    raise QuotationValidationError(f"Giá trị lựa chọn của {name} không hợp lệ.")
                clean[name] = value
            elif kind == "datetime":
                if not isinstance(value, str):
                    raise QuotationValidationError(f"{name} phải là chuỗi ngày giờ.")
                try:
                    datetime.strptime(value, "%Y-%m-%d %H:%M:%S")
                except ValueError as exc:
                    raise QuotationValidationError(f"{name} phải có định dạng YYYY-MM-DD HH:MM:SS.") from exc
                clean[name] = value
            elif kind == "many2one":
                relation = spec.get("relation")
                if not relation:
                    raise QuotationValidationError(f"Quan hệ {name} không hợp lệ.")
                rec_id = _id(value, name)
                self._record(relation, rec_id, company_id)
                clean[name] = rec_id
            elif kind == "many2many":
                relation = spec.get("relation")
                if not relation or not isinstance(value, list) or not value or len(value) > 50:
                    raise QuotationValidationError(f"{name} phải là danh sách ID hợp lệ.")
                ids = [_id(item, name) for item in value]
                for rec_id in ids:
                    self._record(relation, rec_id, company_id)
                clean[name] = [[6, 0, list(dict.fromkeys(ids))]]
            elif kind in ("char", "text"):
                if not isinstance(value, str) or not value.strip() or len(value.strip()) > 255:
                    raise QuotationValidationError(f"{name} phải là văn bản không rỗng (tối đa 255 ký tự).")
                clean[name] = value.strip()
            else:
                raise QuotationValidationError(f"Kiểu dữ liệu của {name} chưa được hỗ trợ.")
        return clean

    def _custom(self, model: str, data: Any, company_id: int) -> dict:
        if not isinstance(data, dict):
            raise QuotationValidationError("custom_fields phải là một object.")
        editable = self._editable(model)
        clean = {}
        for name, value in data.items():
            if approval_control(name):
                raise QuotationValidationError('Trường phê duyệt phải được xử lý bằng thao tác duyệt riêng, không được điền trong báo giá.')
            spec = editable.get(name)
            if not name.startswith("x_") or not spec:
                raise QuotationValidationError(f"Không được ghi trường {name}.")
            kind = spec.get("type")
            if kind not in SAFE_TYPES:
                raise QuotationValidationError(f"Chưa hỗ trợ kiểu trường {name} ({kind}).")
            if kind == "many2one":
                relation = spec.get("relation")
                if relation not in LOOKUPS.values():
                    raise QuotationValidationError(f"Chưa hỗ trợ quan hệ {name}.")
                self._record(relation, _id(value, name), company_id)
            elif kind == "boolean":
                if not isinstance(value, bool):
                    raise QuotationValidationError(f"{name} phải là true/false.")
            elif kind == "integer":
                if isinstance(value, bool) or not isinstance(value, int):
                    raise QuotationValidationError(f"{name} phải là số nguyên.")
            elif kind in {"float", "monetary"}:
                if isinstance(value, bool) or not isinstance(value, int | float) or not math.isfinite(value):
                    raise QuotationValidationError(f"{name} phải là số hữu hạn.")
            elif kind == "selection":
                if value not in [s[0] for s in spec.get("selection", [])]:
                    raise QuotationValidationError(f"Lựa chọn {name} không hợp lệ.")
            elif kind == "date":
                try:
                    date.fromisoformat(value)
                except (TypeError, ValueError) as exc:
                    raise QuotationValidationError(f"{name} phải có dạng YYYY-MM-DD.") from exc
            elif not isinstance(value, str) or len(value) > 10000:
                raise QuotationValidationError(f"{name} phải là văn bản tối đa 10000 ký tự.")
            clean[name] = value
        return clean

    def prepare(self, payload: dict) -> dict:
        if not isinstance(payload, dict):
            raise QuotationValidationError("Dữ liệu báo giá không hợp lệ.")
        unknown = set(payload) - BASE_ORDER_FIELDS - {"lines", "custom_fields", "optional_fields"}
        if unknown:
            raise QuotationValidationError("Trường báo giá chưa hỗ trợ: " + ", ".join(sorted(unknown)))
        raw_lines = payload.get('lines', [])
        if not isinstance(raw_lines, list) or len(raw_lines) > 100:
            raise QuotationValidationError('Báo giá phải có tối đa 100 dòng hàng.')
        company_id, _ = self._companies(payload.get("company_id"))
        meta = self.metadata(company_id)
        missing, values = [], {"company_id": company_id}
        unsupported = {m: d["unsupported_required_fields"] for m, d in meta["models"].items() if d["unsupported_required_fields"]}
        if unsupported:
            raise QuotationValidationError(f"Odoo yêu cầu trường chưa hỗ trợ: {unsupported}.")
        order_fields = self._schema("sale.order")
        if 'pricelist_id' in order_fields and not payload.get('pricelist_id'):
            missing.append('pricelist_id')
        partner = None
        if not payload.get("partner_id"):
            missing.append("partner_id")
        else:
            partner = self._record("res.partner", payload["partner_id"], company_id,
                                   ["id", "display_name", "property_product_pricelist", "property_payment_term_id", "property_account_position_id"])
            values["partner_id"] = partner["id"]
            for field in ('partner_invoice_id', 'partner_shipping_id'):
                if field in order_fields:
                    if payload.get(field):
                        self._record('res.partner', payload[field], company_id)
                        values[field] = payload[field]
        relations = {"pricelist_id": ("product.pricelist", "property_product_pricelist"),
                     "payment_term_id": ("account.payment.term", "property_payment_term_id"),
                     "fiscal_position_id": ("account.fiscal.position", "property_account_position_id")}
        for field, (model, _partner_field) in relations.items():
            if field not in order_fields:
                continue
            value = payload.get(field)
            if value:
                record = self._record(model, value, company_id, ["id", "display_name", "currency_id", "tax_ids"])
                values[field] = value
                if field == "pricelist_id":
                    currency_id = _m2o(record.get("currency_id"))
                    if payload.get("currency_id") and payload["currency_id"] != currency_id:
                        raise QuotationValidationError("Tiền tệ không khớp bảng giá. Chọn bảng giá có tiền tệ mong muốn.")
                    if currency_id:
                        values["currency_id"] = currency_id
        catalog_price = any(isinstance(line, dict) and line.get('use_catalog_price') is True
                            for line in raw_lines)
        if not values.get("currency_id") and (payload.get('currency_id') or catalog_price):
            company = self._record("res.company", company_id, company_id, ["id", "currency_id"])
            pricelist_id = _m2o((partner or {}).get('property_product_pricelist'))
            pricelist = self._record('product.pricelist', pricelist_id, company_id, ['id', 'currency_id']) if pricelist_id else {}
            currency_id = _m2o(pricelist.get('currency_id')) or _m2o(company.get("currency_id"))
            if payload.get("currency_id") and payload["currency_id"] != currency_id:
                raise QuotationValidationError("Tiền tệ không khớp công ty; hãy chọn bảng giá có tiền tệ mong muốn.")
            if currency_id:
                values["currency_id"] = currency_id
        for name in ['validity_date', 'note', 'client_order_ref', 'origin']:
            if payload.get(name) not in (None, '', False):
                if name not in order_fields or not isinstance(payload[name], str):
                    raise QuotationValidationError(f"Trường {name} không hợp lệ.")
                if name == "validity_date":
                    try:
                        date.fromisoformat(payload[name])
                    except ValueError as exc:
                        raise QuotationValidationError("Hiệu lực báo giá phải có dạng YYYY-MM-DD.") from exc
                elif len(payload[name]) > 10000:
                    raise QuotationValidationError("Ghi chú quá dài.")
                values[name] = payload[name]
        custom_input = payload.get("custom_fields", {})
        if not isinstance(custom_input, dict):
            raise QuotationValidationError("custom_fields phải là một object.")
        values.update(self._custom('sale.order', custom_input, company_id))
        optional = payload.get('optional_fields', {})
        if not isinstance(optional, dict):
            raise QuotationValidationError('optional_fields phải là một object.')
        optional = dict(optional)
        selected_sale = _id(optional['user_id'], 'Nhân viên sales') if 'user_id' in optional else None
        sale = self.salesperson(selected_sale, company_id)
        optional['user_id'] = sale['id']
        values.update(self.optional_values(optional, company_id, payload))
        if not raw_lines:
            missing.append("lines")
        commands, preview_lines, normalized_lines = [], [], []
        line_schema = self._schema("sale.order.line")
        tax_field = 'tax_ids' if 'tax_ids' in line_schema else 'tax_id'
        if tax_field not in line_schema:
            raise QuotationValidationError('Không xác minh được trường thuế dòng báo giá trên Odoo.')
        uom_field = "product_uom_id" if "product_uom_id" in line_schema else "product_uom"
        for index, line in enumerate(raw_lines):
            prefix = f"lines.{index}"
            if not isinstance(line, dict):
                raise QuotationValidationError(f"Dòng {index + 1} không hợp lệ.")
            unknown = set(line) - {"product_id", "name", "quantity", "price_unit", "price_confirmed", "use_catalog_price", "tax_ids", "uom_id", "custom_fields", "customer_lead"}
            if unknown:
                raise QuotationValidationError(f"Trường dòng hàng chưa hỗ trợ: {', '.join(sorted(unknown))}")
            if not line.get("product_id"):
                missing.append(f"{prefix}.product_id")
                continue
            product = self._record("product.product", line["product_id"], company_id,
                                   ["id", "display_name", "uom_id", "taxes_id", "sale_ok", "list_price", "currency_id"])
            if product.get("sale_ok") is False:
                raise QuotationValidationError("Sản phẩm không được phép bán.")
            vals = {"product_id": product["id"], "name": str(line.get("name") or product.get("display_name") or product["id"])[:2000]}
            if line.get('quantity') is not None:
                vals["product_uom_qty"] = _number(line["quantity"], "Số lượng", True)
            if "customer_lead" in line:
                if "customer_lead" not in meta["models"]["sale.order.line"]["fields"]:
                    raise QuotationValidationError('Odoo không hỗ trợ thời gian giao hàng trên dòng báo giá.')
                vals['customer_lead'] = _number(line['customer_lead'], 'Thời gian giao hàng (số ngày, không phải ngày lịch)')
            if 'use_catalog_price' in line and not isinstance(line['use_catalog_price'], bool):
                raise QuotationValidationError('Lựa chọn giá niêm yết phải là boolean.')
            if line.get('use_catalog_price') is True:
                if line.get('uom_id') and line['uom_id'] != _m2o(product.get('uom_id')):
                    raise QuotationValidationError('Giá niêm yết chỉ dùng trực tiếp với đơn vị gốc của sản phẩm.')
                product_currency = _m2o(product.get('currency_id'))
                if product_currency and product_currency != values.get('currency_id'):
                    raise QuotationValidationError('Giá niêm yết khác tiền tệ báo giá; cần chốt giá quy đổi trước.')
                vals['price_unit'] = _number(product.get('list_price'), 'Giá niêm yết')
            elif line.get("price_unit") is not None:
                vals["price_unit"] = _number(line["price_unit"], "Đơn giá")
            uom_id = line.get("uom_id") or _m2o(product.get("uom_id"))
            if uom_id:
                selected_uom = self._record('uom.uom', uom_id, company_id, ['id', 'category_id', 'display_name'])
                product_uom = self._record("uom.uom", _m2o(product.get("uom_id")), company_id, ["id", "category_id"])
                if (selected_uom.get("category_id") != product_uom.get("category_id")
                        or (uom_id != _m2o(product.get("uom_id")) and not selected_uom.get("category_id"))):
                    raise QuotationValidationError("Đơn vị tính khác nhóm đơn vị của sản phẩm.")
                vals[uom_field] = uom_id
            else:
                missing.append(f"{prefix}.uom_id")
            tax_ids = line.get('tax_ids')
            tax_labels = []
            # Explicit [] means the user selected no tax. Never guess a fiscal-position mapping.
            if tax_ids is not None and (not isinstance(tax_ids, list) or len(tax_ids) > 20):
                raise QuotationValidationError("Danh sách thuế không hợp lệ.")
            if tax_ids is not None:
                for tax_id in tax_ids:
                    tax = self._record('account.tax', tax_id, company_id, ['id', 'type_tax_use', 'display_name'])
                    tax_labels.append(tax.get('display_name') or str(tax_id))
                    if tax.get("type_tax_use") not in {"sale", "none"}:
                        raise QuotationValidationError("Thuế không áp dụng cho bán hàng.")
                vals[tax_field] = [[6, 0, list(dict.fromkeys(tax_ids))]]
            line_custom = line.get("custom_fields", {})
            if not isinstance(line_custom, dict):
                raise QuotationValidationError("custom_fields của dòng hàng phải là một object.")
            vals.update(self._custom('sale.order.line', line_custom, company_id))
            for name, spec in meta['models']['sale.order.line']['fields'].items():
                if name.startswith('x_') and spec.get('supported') and not spec.get('required') and name not in vals:
                    vals[name] = False
            for name, spec in meta["models"]["sale.order.line"]["fields"].items():
                # Standard Odoo computes this on creation; required ORM metadata
                # does not make it a mandatory user input (nor an expiry date).
                if name in ('customer_lead', 'product_uom_qty', 'product_uom', 'product_uom_id', 'price_unit', 'tax_id', 'tax_ids'):
                    continue
                if spec.get('required') and name not in vals and name not in meta['models']['sale.order.line']['defaults']:
                    missing.append(f"{prefix}.custom_fields.{name}" if name.startswith("x_") else f"{prefix}.{name}")
            commands.append([0, 0, vals])
            normalized_lines.append(dict(line, uom_id=uom_id, **({'customer_lead': vals['customer_lead']} if 'customer_lead' in vals else {}),
                                         custom_fields=dict(line_custom)))
            if line.get('use_catalog_price') is True:
                normalized_lines[-1].pop('use_catalog_price', None)
                normalized_lines[-1].update(price_unit=vals['price_unit'], price_confirmed=True)
            preview_lines.append({'name': vals.get('name'), "product": product.get("display_name"), "quantity": vals.get("product_uom_qty"),
                                  "price_unit": vals.get("price_unit"), "uom_id": uom_id, "tax_ids": tax_ids,
                                  'tax_labels': tax_labels, 'uom_name': selected_uom.get('display_name') if uom_id else None,
                                  'custom_fields': [{'label': spec.get('string') or name, 'value': line_custom.get(name)} for name, spec in meta['models']['sale.order.line']['fields'].items() if name.startswith('x_')],
                                  "suggested_price": product.get("list_price"), "customer_lead": vals.get('customer_lead')})
        for name, spec in meta["models"]["sale.order"]["fields"].items():
            if (spec.get('required') and name not in values and name not in meta['models']['sale.order']['defaults']
                    and name not in ('partner_invoice_id', 'partner_shipping_id', 'currency_id')):
                missing.append(f"custom_fields.{name}" if name.startswith("x_") else name)
        values["order_line"] = commands
        normalized = dict(payload, company_id=company_id, optional_fields=optional)
        # Preserve blanks; only technical context and explicitly requested data are frozen.
        normalized.update({k: v for k, v in values.items() if k in BASE_ORDER_FIELDS and (v is not False or k in payload.get('optional_fields', {}))})
        normalized['custom_fields'] = dict(custom_input)
        if len(normalized_lines) == len(raw_lines):
            normalized["lines"] = normalized_lines
        fields = self.preview_fields(normalized, values, company_id, meta)
        return {"status": "needs_information" if missing else "ready", "payload": normalized,
                "missing_fields": list(dict.fromkeys(missing)), "values": values, "metadata": meta,
                "preview": {"fields": fields, "customer": partner.get("display_name") if partner else None,
                            "company_id": company_id, "currency_id": values.get("currency_id"), "lines": preview_lines,
                            "totals_provisional": True, "notice": "Odoo tính các giá trị mặc định và tổng chính thức khi tạo báo giá."}}

    def preview_fields(self, payload, values, company_id, meta):
        labels = {'name': 'Số báo giá', 'company_id': 'Công ty', 'partner_id': 'Khách hàng',
            'partner_invoice_id': 'Địa chỉ xuất hóa đơn', 'partner_shipping_id': 'Địa chỉ giao hàng',
            'date_order': 'Ngày báo giá', 'validity_date': 'Ngày hết hạn', 'pricelist_id': 'Bảng giá',
            'currency_id': 'Tiền tệ', 'payment_term_id': 'Điều khoản thanh toán',
            'fiscal_position_id': 'Vị thế tài chính', 'client_order_ref': 'Tham chiếu khách hàng',
            'origin': 'Chứng từ gốc', 'note': 'Điều khoản và ghi chú'}
        relations = {'partner_id': 'res.partner', 'partner_invoice_id': 'res.partner', 'partner_shipping_id': 'res.partner',
            'company_id': 'res.company', 'currency_id': 'res.currency', 'pricelist_id': 'product.pricelist',
            'payment_term_id': 'account.payment.term', 'fiscal_position_id': 'account.fiscal.position'}
        rows = []
        custom = payload.get('custom_fields', {})
        for name in [*labels, *sorted(k for k in meta['models']['sale.order']['fields'] if k.startswith('x_') and k in payload.get('custom_fields', {}))]:
            value = custom.get(name) if name.startswith('x_') else values.get(name)
            explicit_boolean = name in custom and meta['models']['sale.order']['fields'].get(name, {}).get('type') == 'boolean'
            if value is None or (value is False and not explicit_boolean):
                value = None
            elif name in relations:
                record = self._record(relations[name], value, company_id, ['id', 'display_name'])
                value = record.get('display_name') or str(record['id'])
            rows.append({'name': name, 'label': labels.get(name) or meta['models']['sale.order']['fields'][name].get('string', name),
                'value': value, 'source': 'context' if name in ('company_id', 'currency_id') and name not in payload else 'user' if value is not None else 'blank'})
        for name, raw in payload.get('optional_fields', {}).items():
            if name in labels:
                continue
            label, kind, relation = OPTIONAL_FIELDS[name]
            if raw is False or raw == []:
                value = None
            elif kind == 'many2one':
                value = self._optional_record(relation, raw, company_id).get('display_name') or str(raw)
            elif kind == 'many2many':
                value = ', '.join(self._optional_record(relation, item, company_id).get('display_name') or str(item) for item in raw)
            elif kind == 'selection':
                value = next((item['label'] for item in self.optional_spec(name, company_id)['options'] if item['value'] == raw), str(raw))
            else:
                value = raw
            rows.append({'name': name, 'label': label, 'value': value, 'source': 'user'})
        return rows

    def _readback(self, order_id: int, company_id: int) -> dict:
        fields = [f for f in dict.fromkeys(['id', 'name', 'state', 'write_date', *sorted(ORDER_FIELDS), 'date_order', 'amount_untaxed', 'amount_tax', 'amount_total', 'order_line']) if f in self._schema('sale.order') or f == 'id']
        order = self._record("sale.order", order_id, company_id, fields)
        line_fields = [f for f in ["id", "write_date", "product_id", "name", "product_uom_qty", "price_unit", "tax_id", "tax_ids", "price_subtotal", "price_total", "product_uom", "product_uom_id", "customer_lead"] if f in self._schema("sale.order.line") or f == "id"]
        order["lines"] = self._rpc("sale.order.line", "read", [order.get("order_line", [])], company_id, fields=line_fields) if order.get("order_line") else []
        order["url"] = f"{self.client.url}/web#id={order_id}&model=sale.order&view_type=form"
        return order

    def status_by_name(self, name, company_id=None):
        if not isinstance(name, str) or not name.strip() or len(name) > 100:
            raise QuotationValidationError('Số báo giá không hợp lệ.')
        company_id, _ = self._companies(company_id)
        rows = self._rpc('sale.order', 'search_read', [[('name', '=', name.strip()), ('company_id', '=', company_id)]],
            company_id, fields=['id', 'name', 'company_id', 'state', 'amount_total', 'currency_id'], limit=2)
        if not rows:
            return {'status': 'not_found', 'message': 'Không tìm thấy báo giá trong công ty và phạm vi tài khoản được phép xem.'}
        if len(rows) != 1:
            return {'status': 'needs_selection', 'message': 'Có nhiều chứng từ cùng số; cần xác định chính xác chứng từ trước.', 'items': rows}
        result = dict(rows[0])
        if getattr(self.client, 'url', None):
            result['url'] = f"{self.client.url}/web#id={result['id']}&model=sale.order&view_type=form"
        return {'status': 'OK', 'result': result}

    def reconcile(self, operation_id: str) -> dict:
        self._operation(operation_id)
        _, allowed = self._companies()
        rows = self.client.execute(self.uid, self.secret, "sale.order", "search_read",
                                   [[("origin", "=", f"AGENT:{operation_id}"), ("company_id", "in", allowed)]],
                                   {"fields": ["id", "company_id"], "limit": 2,
                                    "context": {"allowed_company_ids": allowed}})
        if len(rows) != 1:
            return {"status": "unknown_result", "message": "Chưa tìm thấy một báo giá duy nhất; không tự tạo lại, cần kiểm tra Odoo."}
        result = self._readback(rows[0]["id"], _m2o(rows[0]["company_id"]))
        result["verification"] = "check_required"
        result["notice"] = "Đã tìm thấy chứng từ theo mã thao tác. Hãy đối chiếu trạng thái và dòng hàng với bản xem trước trước khi gửi khách hàng."
        return {"status": "completed", "result": result}

    @staticmethod
    def _operation(operation_id):
        if not isinstance(operation_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]{6,128}", operation_id):
            raise QuotationValidationError("operation_id không hợp lệ.")

    def create(self, operation_id: str, payload: dict, on_created=None, on_create_started=None) -> dict:
        self._operation(operation_id)
        prepared = self.prepare(payload)
        if prepared["status"] != "ready":
            fields = prepared['missing_fields']
            models = prepared['metadata']['models']
            labels = {path: models['sale.order.line' if path.startswith('lines.') else 'sale.order']['fields']
                      .get(path.split('.')[-1], {}).get('string') for path in fields}
            raise QuotationMissingFields(fields, labels)
        values = prepared["values"]
        values["state"] = "draft"
        company_id = values["company_id"]
        if on_create_started:
            on_create_started()
        try:
            order_id = self._rpc("sale.order", "create", [values], company_id)
        except (OdooAccessError, OdooNetworkError):
            raise
        except OdooError as exc:
            missing = self._missing_from_create_error(str(exc), payload)
            if missing:
                raise missing from exc
            raise
        self._records.clear()  # Read-back must observe fresh provider state after the write.
        if not isinstance(order_id, int) or isinstance(order_id, bool):
            raise OdooNetworkError("Odoo không trả ID rõ ràng sau create; phải đối soát trước khi thử lại.")
        if on_created:
            try:
                on_created(order_id, company_id)
            except Exception as exc:
                raise OdooNetworkError('Odoo đã trả ID nhưng chưa lưu được liên kết theo dõi; không tự tạo lại.') from exc
        try:
            result = self._readback(order_id, company_id)
        except (OdooError, ValueError) as exc:
            raise OdooNetworkError("Đã gửi create nhưng chưa đọc lại được báo giá; cần đối soát.") from exc
        differences = []
        if result.get("state") != "draft":
            differences.append("state")
        if _m2o(result.get("partner_id")) != values["partner_id"]:
            differences.append("partner_id")
        if _m2o(result.get("company_id")) != company_id:
            differences.append("company_id")
        if values.get('pricelist_id') and _m2o(result.get('pricelist_id')) != values['pricelist_id']:
            differences.append('pricelist_id')
        if _m2o(result.get('user_id')) != values['user_id']:
            differences.append('user_id')
        for name, supplied in payload.get('optional_fields', {}).items():
            actual = result.get(name)
            if OPTIONAL_FIELDS[name][1] == 'many2one':
                actual = _m2o(actual)
            elif OPTIONAL_FIELDS[name][1] == 'many2many':
                actual, supplied = sorted(actual or []), sorted(supplied)
            if actual != supplied:
                differences.append('optional_fields.' + name)
        actual_lines = result.get("lines", [])
        if len(actual_lines) != len(values["order_line"]):
            differences.append("line_count")
        else:
            for index, (actual, command) in enumerate(zip(actual_lines, values["order_line"], strict=True)):
                expected = command[2]
                uom_field = "product_uom_id" if "product_uom_id" in expected else "product_uom"
                tax_field = 'tax_ids' if 'tax_ids' in expected else 'tax_id'
                for name in ("product_id", "product_uom_qty", "price_unit", tax_field, uom_field, *(['customer_lead'] if 'customer_lead' in expected else [])):
                    if name not in expected:
                        continue
                    actual_value = actual.get(name)
                    expected_value = expected.get(name)
                    if name in {"product_id", "product_uom", "product_uom_id"}:
                        actual_value = _m2o(actual_value)
                    elif name in {"tax_id", "tax_ids"}:
                        actual_value = sorted(actual_value or [])
                        expected_value = sorted(expected_value[0][2])
                    elif name in {"price_unit", "product_uom_qty", "customer_lead"}:
                        if math.isclose(float(actual_value or 0), expected_value, rel_tol=1e-9, abs_tol=1e-6):
                            continue
                    if actual_value != expected_value:
                        differences.append(f"lines.{index}.{name}")
        result["verification"] = "check_required" if differences else "matched"
        result["differences"] = differences
        result["notice"] = (
            "Báo giá nháp đã tạo; tổng tiền chính thức lấy từ Odoo. Kiểm tra khác biệt trước khi gửi khách hàng."
            if result.get("state") == "draft" else
            "Chứng từ đã được tạo nhưng trạng thái đọc lại không phải nháp. Hãy kiểm tra trên Odoo trước khi thực hiện tiếp."
        )
        return result

    def _missing_from_create_error(self, message, payload):
        # A field must be explicitly named in a mandatory-field error and be writable in this workflow.
        if not re.search(r'mandatory|required|not.null|bắt buộc', message, re.I):
            return None
        if not re.search(r'\bsale[._]order\b|\bsale_order_line\b', message):
            return None
        model = 'sale.order.line' if re.search(r'\bsale\.order\.line\b|\bsale_order_line\b', message) else 'sale.order'
        match = re.search(r'(?:Field|Trường)[^\n]*?\(([a-z][a-z0-9_]*)\)|column "([a-z][a-z0-9_]*)"', message, re.I)
        if not match:
            return None
        field = match[1] or match[2]
        spec = self._schema(model).get(field, {})
        if not spec or spec.get('readonly') or approval_control(field):
            return None
        aliases = {'product_uom_qty': 'quantity', 'product_uom': 'uom_id', 'product_uom_id': 'uom_id', 'tax_id': 'tax_ids'}
        key = 'custom_fields.' + field if field.startswith('x_') and field in self._editable(model) else aliases.get(field, field)
        if model == 'sale.order.line':
            if field not in LINE_FIELDS and not key.startswith('custom_fields.'):
                return None
            paths = [f'lines.{i}.{key}' for i, line in enumerate(payload.get('lines', []))
                     if (line.get('custom_fields', {}) if key.startswith('custom_fields.') else line).get(key.split('.')[-1]) is None]
        else:
            paths = [key] if field in ORDER_FIELDS or key.startswith('custom_fields.') else []
        return QuotationMissingFields(paths, dict.fromkeys(paths, spec.get('string'))) if paths else None

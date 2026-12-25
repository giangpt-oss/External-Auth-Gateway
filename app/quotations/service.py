"""Quotation RPC boundary for validated quotation reads and writes."""

import difflib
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
    folded = ''.join(c for c in value if unicodedata.category(c) != 'Mn')
    # Separate stuck digit-letter boundaries like "30ngay" / "30d" while keeping "%" distinct.
    folded = re.sub(r'(\d)([a-z])', r'\1 \2', folded)
    folded = re.sub(r'([a-z])(\d)', r'\1 \2', folded)
    folded = re.sub(r'%', ' % ', folded)
    cleaned = ''.join(c if (c.isalnum() or c == '%') else ' ' for c in folded)
    return ' '.join(cleaned.split())


def _norm_text(value: str) -> str:
    value = unicodedata.normalize('NFD', str(value or '').casefold().replace('đ', 'd'))
    folded = ''.join(c for c in value if unicodedata.category(c) != 'Mn')
    return ' '.join(''.join(c if c.isalnum() else ' ' for c in folded).split())


def _compact_alnum(value: str) -> str:
    return ''.join(c for c in _norm_text(value) if c.isalnum())


def _extract_alnum_codes(value: str) -> set[str]:
    """Extract model/SKU-like codes containing both letters and digits (e.g. SY-HR03E, ET800)."""
    codes: set[str] = set()
    for match in re.finditer(r'(?<![A-Za-z0-9])[A-Za-z0-9]+(?:[-_/][A-Za-z0-9]+)*(?![A-Za-z0-9])', str(value or '')):
        raw = match.group(0)
        compact = _compact_alnum(raw)
        if len(compact) >= 3 and any(ch.isalpha() for ch in compact) and any(ch.isdigit() for ch in compact):
            codes.add(compact)
    return codes


def _pricelist_tokens(value: str) -> list[str]:
    norm = _norm_text(re.sub(r'\s*\([A-Za-z]{3}\)\s*$', '', str(value or '')))
    norm = re.sub(r'\bkhach hang\b', 'kh', norm)
    stop = {'bang', 'gia', 'bg', 'cho', 'ap', 'dung', 'muc', 'loai'}
    return [tok for tok in norm.split() if tok not in stop]


_GENERIC_LOOKUP_TOKENS = frozenset({
    'cong', 'ty', 'tnhh', 'co', 'phan', 'cp', 'cty', 'ctcp', 'mtv',
    'ban', 'bao', 've', 'cham', 'soc', 'suc', 'khoe', 'can', 'bo', 'tinh', 'tp', 'thanh', 'pho',
    'benh', 'vien', 'da', 'khoa', 'trung', 'tam', 'phong', 'kham', 'so', 'y', 'te', 'chi', 'nhanh',
    'dung', 'cu', 'may', 'thiet', 'bi', 'model', 'loai', 'san', 'pham',
})


def _vowel_wildcard(token: str) -> str | None:
    """Convert an accent-folded Vietnamese token into a PostgreSQL ILIKE wildcard pattern
    that matches NFC-accented equivalents (e.g. 'truong' -> 'tr__ng', 'bac' -> 'b_c', 'nguyen' -> 'ng___n').
    """
    t = _norm_text(token).replace(' ', '')
    if len(t) < 3:
        return None
    pattern = ''.join('_' if ch in 'aeiouyd' else ch for ch in t)
    consonants = sum(1 for ch in pattern if ch != '_')
    if consonants == 0 or (len(t) == 3 and consonants < 2):
        return None
    return pattern


def _selective_wildcard_patterns(query: str, max_patterns: int = 4) -> list[str]:
    """Pick up to max_patterns selective PostgreSQL ILIKE wildcard patterns from query,
    prioritizing distinctive (non-boilerplate), alphanumeric, tail-position, and consonant-rich tokens.
    """
    tokens = [tok for tok in _norm_text(query).split() if tok]
    if not tokens:
        return []
    indexed: list[tuple[tuple[int, int, int, int, int], str]] = []
    seen_pats: set[str] = set()
    for pos, tok in enumerate(tokens):
        pat = _vowel_wildcard(tok)
        if not pat or pat in seen_pats:
            continue
        seen_pats.add(pat)
        has_digit = int(any(ch.isdigit() for ch in tok))
        is_distinctive = int(tok not in _GENERIC_LOOKUP_TOKENS)
        consonants = sum(1 for ch in pat if ch != '_')
        # Prefer alphanumeric codes, then non-generic tokens, then tokens later in the phrase (province/contact/model), then more consonants
        key = (has_digit, is_distinctive, pos, consonants, len(pat))
        indexed.append((key, pat))
    indexed.sort(key=lambda item: item[0], reverse=True)
    return [pat for _, pat in indexed[:max_patterns]]


def _match_catalog_rows(kind: str, query: str, catalog: list[dict], limit: int) -> tuple[list[dict], bool, int]:
    """Accent-, punctuation-, spacing- and minor-typo-resilient matcher with IDF-weighted relevance ranking.

    Returns (matched_rows[:limit], is_exact_unique, total_matched). Never auto-resolves genuinely ambiguous matches.
    """
    q_norm = _norm_text(query)
    q_compact = _compact_alnum(query)
    if not q_norm or not catalog:
        return [], False, 0

    if kind == 'pricelists':
        q_tokens = _pricelist_tokens(query)
        q_set = set(q_tokens)
        if not q_set:
            return [], False, 0
        exact_tok = []
        subset_tok = []
        for row in catalog:
            r_tokens = set(_pricelist_tokens(row.get('display_name') or '')) | set(_pricelist_tokens(row.get('name') or ''))
            if not r_tokens:
                continue
            if q_set == r_tokens or q_norm in {_norm_text(row.get('display_name') or ''), _norm_text(row.get('name') or '')}:
                exact_tok.append(row)
            elif q_set.issubset(r_tokens):
                subset_tok.append(row)
        if exact_tok:
            return exact_tok[:limit], len(exact_tok) == 1, len(exact_tok)
        if subset_tok:
            subset_tok.sort(key=lambda r: len(set(_pricelist_tokens(r.get('display_name') or ''))))
            return subset_tok[:limit], len(subset_tok) == 1, len(subset_tok)
        scored_pl: list[tuple[float, dict]] = []
        for row in catalog:
            r_list = list(set(_pricelist_tokens(row.get('display_name') or '')) | set(_pricelist_tokens(row.get('name') or '')))
            if not r_list:
                continue
            token_scores = [max(difflib.SequenceMatcher(None, qt, rt).ratio() for rt in r_list) for qt in q_tokens]
            min_tok = min(token_scores)
            avg_tok = sum(token_scores) / len(token_scores)
            if min_tok >= 0.78 and avg_tok >= 0.84:
                scored_pl.append((avg_tok, row))
        scored_pl.sort(key=lambda item: item[0], reverse=True)
        if scored_pl:
            if len(scored_pl) == 1 or scored_pl[0][0] - scored_pl[1][0] >= 0.08:
                return [scored_pl[0][1]], True, 1
            return [r for _, r in scored_pl[:limit]], False, len(scored_pl)
        return [], False, 0

    # Partners & products: Tier 1 exact normalized / compact / default_code match
    exact_rows: list[dict] = []
    for row in catalog:
        candidates = [
            row.get('display_name') or '',
            row.get('name') or '',
            *([] if kind != 'products' else [row.get('default_code') or '']),
        ]
        if any(c and (_norm_text(c) == q_norm or _compact_alnum(c) == q_compact) for c in candidates):
            exact_rows.append(row)
    if exact_rows:
        return exact_rows[:limit], len(exact_rows) == 1, len(exact_rows)

    q_codes = _extract_alnum_codes(query) if kind == 'products' else set()
    noise_tokens = {'model', 'ma', 'code', 'sku', 'sp', 'san', 'pham'} if kind == 'products' else {'kh', 'khach', 'hang'}
    q_tokens = [t for t in q_norm.split() if t and t not in noise_tokens]
    if not q_tokens:
        q_tokens = q_norm.split()
    q_token_set = set(q_tokens)

    # Tier 2: Token subset / model-code anchored match (ranked by closeness & specificity, NOT id asc)
    tier2_exact_set: list[tuple[float, dict]] = []
    tier2_subset: list[tuple[tuple[float, int, float], dict]] = []
    tier2_code_anchored: list[tuple[float, dict]] = []
    for row in catalog:
        primary = str(row.get('display_name') or row.get('name') or '')
        combined = f"{primary} {row.get('name') or ''} {row.get('default_code') or ''}"
        r_norm = _norm_text(combined)
        p_norm = _norm_text(primary)
        r_compact = _compact_alnum(combined)
        r_tokens = set(r_norm.split())
        if q_codes and not all(code in r_compact for code in q_codes):
            continue
        if q_token_set and q_token_set.issubset(r_tokens):
            r_clean_tokens = r_tokens - noise_tokens
            ratio = difflib.SequenceMatcher(None, q_norm, p_norm).ratio()
            if q_token_set == r_clean_tokens:
                tier2_exact_set.append((ratio, row))
            else:
                coverage = len(q_token_set) / max(1, len(r_clean_tokens))
                starts = int(p_norm.startswith(q_norm))
                tier2_subset.append(((coverage, starts, ratio), row))
        elif q_codes:
            non_code_tokens = [t for t in q_tokens if not any(ch.isdigit() for ch in t)]
            if not non_code_tokens:
                tier2_code_anchored.append((1.0, row))
            else:
                hit_ratio = sum(1 for t in non_code_tokens if t in r_tokens) / len(non_code_tokens)
                if hit_ratio >= 0.5:
                    tier2_code_anchored.append((hit_ratio, row))

    if tier2_exact_set:
        tier2_exact_set.sort(key=lambda item: item[0], reverse=True)
        out = [r for _, r in tier2_exact_set]
        return out[:limit], len(out) == 1, len(out)
    if tier2_subset:
        tier2_subset.sort(key=lambda item: item[0], reverse=True)
        out = [r for _, r in tier2_subset]
        return out[:limit], len(out) == 1, len(out)
    if tier2_code_anchored:
        tier2_code_anchored.sort(key=lambda item: item[0], reverse=True)
        out = [r for _, r in tier2_code_anchored]
        return out[:limit], len(out) == 1, len(out)

    # Tier 3: IDF-weighted distinctive-token + conservative fuzzy ranking (drops unrelated boilerplate collisions!)
    q_digits = re.findall(r'\d+', q_norm)
    distinctive_q = [t for t in q_tokens if t not in _GENERIC_LOOKUP_TOKENS] or q_tokens

    # Pre-normalize catalog rows and compute token document frequency across the pool
    prepared_rows: list[tuple[dict, str, list[str], set[str]]] = []
    doc_freq: dict[str, int] = {qt: 0 for qt in q_tokens}
    for row in catalog:
        primary = str(row.get('display_name') or row.get('name') or '')
        r_norm = _norm_text(primary)
        if not r_norm:
            continue
        r_compact = _compact_alnum(f"{primary} {row.get('default_code') or ''}")
        if q_codes and not all(code in r_compact for code in q_codes):
            continue
        if q_digits and not all(d in r_norm for d in q_digits):
            continue
        r_tokens = r_norm.split()
        if not r_tokens:
            continue
        r_set = set(r_tokens)
        prepared_rows.append((row, r_norm, r_tokens, r_set))
        for qt in doc_freq:
            if qt in r_set:
                doc_freq[qt] += 1

    if not prepared_rows:
        return [], False, 0

    total_docs = len(prepared_rows)
    idf: dict[str, float] = {
        qt: math.log((total_docs + 1.0) / (doc_freq[qt] + 1.0)) + (1.5 if qt not in _GENERIC_LOOKUP_TOKENS else 0.5)
        for qt in q_tokens
    }
    total_idf = sum(idf[qt] for qt in q_tokens) or 1.0

    scored: list[tuple[float, dict]] = []
    for row, r_norm, r_tokens, r_set in prepared_rows:
        weighted_sum = 0.0
        dist_hits = 0.0
        for qt in q_tokens:
            if qt in r_set:
                sim = 1.0
            else:
                sim = max(difflib.SequenceMatcher(None, qt, rt).ratio() for rt in r_tokens)
                if sim < 0.72:
                    sim = 0.0
            weighted_sum += idf[qt] * sim
            if qt in distinctive_q and sim >= 0.80:
                dist_hits += 1.0
        weighted_tok = weighted_sum / total_idf
        dist_ratio = dist_hits / max(1, len(distinctive_q))
        full_ratio = difflib.SequenceMatcher(None, q_norm, r_norm).ratio()
        # Require at least one distinctive token match (or very high full string match for short queries)
        if dist_ratio == 0.0 and full_ratio < 0.80:
            continue
        score = 0.55 * weighted_tok + 0.30 * dist_ratio + 0.15 * full_ratio
        if score >= 0.65:
            scored.append((score, row))

    scored.sort(key=lambda item: item[0], reverse=True)
    if not scored:
        return [], False, 0
    best_score = scored[0][0]
    if best_score >= 0.85 and (len(scored) == 1 or best_score - scored[1][0] >= 0.08):
        return [scored[0][1]], True, 1
    # Dynamic cutoff: exclude weak tail candidates far below the top candidate
    floor = max(0.65, best_score - 0.18) if best_score >= 0.78 else 0.65
    filtered = [r for s, r in scored if s >= floor]
    return filtered[:limit], False, len(filtered)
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
        self._optional_records: dict = {}
        self._company_cache: dict = {}
        self._write_access: dict[int, bool] = {}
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
        if company_id not in self._write_access:
            self._write_access[company_id] = bool(
                self._rpc('sale.order', 'check_access_rights', ['write', False], company_id)
            )
        available = (spec.get('type') == kind and spec.get('relation') == relation
                     and not spec.get('readonly') and not spec.get('compute')
                     and self._write_access[company_id])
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
        rec_id = _id(record_id, model)
        cache_key = (model, rec_id, company_id)
        if cache_key in self._optional_records:
            return self._optional_records[cache_key]
        domain = self._optional_domain(model, company_id) + [('id', '=', rec_id)]
        schema = self._schema(model)
        fields = [name for name in ('id', 'name', 'display_name') if name in schema or name == 'id']
        rows = self._rpc(model, 'search_read', [domain], company_id, fields=fields,
                         limit=1, context={'lang': 'vi_VN'})
        if not rows:
            raise OdooAccessError(f'Không đọc được bản ghi {model} trong công ty được phép.')
        self._optional_records[cache_key] = rows[0]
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

    def lookup(self, kind: str, query: str = "", company_id: int | None = None,
               limit: int = 10, offset: int = 0) -> dict:
        company_id, allowed = self._companies(company_id)
        if kind not in LOOKUPS:
            raise QuotationValidationError("Loại tra cứu báo giá không được hỗ trợ.")
        cap = max(1, min(int(limit), 50))
        off = max(0, int(offset))
        if kind == 'payment_terms':
            return self._lookup_payment_terms(query, company_id, limit=cap, offset=off)
        model = LOOKUPS[kind]
        schema = self._schema(model)
        fields = [f for f in (
            ["id", "display_name", "name", "parent_id", "is_company", "email", "phone", "mobile", "function", "company_id"]
            if kind == "partners"
            else ["id", "display_name", "name", "default_code", "list_price", "uom_id", "currency_id", "company_id", "amount", "amount_type", "price_include", "type_tax_use"]
        ) if f in schema or f == "id"]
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
                        return {'kind': kind, 'company_id': company_id, 'items': exact, 'exact_match_unique': True,
                                'offset': 0, 'limit': cap, 'has_more': False, 'next_offset': None, 'total_candidates': 1}
        if kind == 'partners' and ',' in query:
            comma_parts = [p.strip() for p in query.split(',')]
            if len(comma_parts) == 2 and all(comma_parts):
                hierarchical = self._partner_display_matches(comma_parts[0], comma_parts[1], domain, company_id, fields, off, cap)
                if hierarchical is not None:
                    return hierarchical
        if query.strip():
            term = query.strip()[:150]
            pool_cap = max(100, off + cap + 1) if kind in ('partners', 'products') else max(50, off + cap + 1)
            if kind == 'products' and 'default_code' in schema:
                sub_domain = domain + ['|', ('display_name', 'ilike', term), ('default_code', 'ilike', term)]
            else:
                sub_domain = domain + [('display_name', 'ilike', term)]
            raw_rows = self._rpc(model, "search_read", [sub_domain], company_id, fields=fields, order="id asc", limit=pool_cap) or []
            rows = list(raw_rows)
            exact_unique = False
            total_candidates = len(rows)
            has_more = len(raw_rows) >= pool_cap
            if not rows and kind == 'pricelists':
                catalog = self._rpc(model, "search_read", [domain], company_id, fields=fields, order="id asc", limit=max(200, off + cap + 1)) or []
                q_norm = _norm_text(re.sub(r'\s*\([a-z]{3}\)\s*$', '', str(query or ''), flags=re.I))
                q_norm = re.sub(r'^(?:bang\s*gia|bg|gia)(?:\s+(?:cho|ap\s+dung))?\s+', '', q_norm).strip()
                if q_norm in {'mac dinh', 'default'}:
                    def _is_default_pl(r):
                        nm = _norm_text(re.sub(r'\s*\([a-z]{3}\)\s*$', '', str(r.get('name') or r.get('display_name') or ''), flags=re.I))
                        return nm in {'default', 'mac dinh'}
                    matched = [r for r in catalog if _is_default_pl(r)]
                    if matched:
                        total_candidates = len(matched)
                        rows = matched[off:off + cap]
                        exact_unique = len(matched) == 1
                        has_more = (off + len(rows)) < total_candidates
                    else:
                        rows, exact_unique, total_candidates = _match_catalog_rows('pricelists', query, catalog, off + cap)
                        rows = rows[off:off + cap]
                        has_more = (off + len(rows)) < total_candidates
                else:
                    rows, exact_unique, total_candidates = _match_catalog_rows('pricelists', query, catalog, off + cap)
                    rows = rows[off:off + cap]
                    has_more = (off + len(rows)) < total_candidates
            elif not rows and kind in ('partners', 'products'):
                collapsed = re.sub(r'\s+', ' ', term).strip()
                if collapsed != term:
                    c_dom = (domain + ['|', ('display_name', 'ilike', collapsed), ('default_code', 'ilike', collapsed)]
                             if kind == 'products' and 'default_code' in schema
                             else domain + [('display_name', 'ilike', collapsed)])
                    rows = self._rpc(model, "search_read", [c_dom], company_id, fields=fields, order="id asc", limit=pool_cap) or []
                    total_candidates = len(rows)
                    rows = rows[off:off + cap]
                    has_more = (off + len(rows)) < total_candidates
                if not rows and kind == 'products':
                    codes = sorted(_extract_alnum_codes(query), key=len, reverse=True)
                    if codes:
                        raw_codes = re.findall(r'[A-Za-z0-9]+(?:[-_/][A-Za-z0-9]+)*', query)
                        raw_code = next((rc for rc in raw_codes if _compact_alnum(rc) == codes[0]), codes[0])
                        code_dom = (domain + ['|', ('display_name', 'ilike', raw_code), ('default_code', 'ilike', raw_code)]
                                    if 'default_code' in schema else domain + [('display_name', 'ilike', raw_code)])
                        code_rows = self._rpc(model, "search_read", [code_dom], company_id, fields=fields, order="id asc", limit=100) or []
                        if code_rows:
                            ranked, exact_unique, total_candidates = _match_catalog_rows('products', query, code_rows, off + cap)
                            rows = ranked[off:off + cap]
                            has_more = (off + len(rows)) < total_candidates or len(code_rows) >= 100
                if not rows:
                    wildcards = _selective_wildcard_patterns(query, max_patterns=4)
                    if wildcards:
                        and_dom = domain + [('display_name', 'ilike', pat) for pat in wildcards]
                        wc_rows = self._rpc(model, "search_read", [and_dom], company_id, fields=fields, order="id asc", limit=150) or []
                        if wc_rows:
                            ranked, exact_unique, total_candidates = _match_catalog_rows(kind, query, wc_rows, off + cap)
                            rows = ranked[off:off + cap]
                            has_more = (off + len(rows)) < total_candidates or len(wc_rows) >= 150
                    if not rows and len(wildcards) >= 2:
                        or_clauses: list = ['|'] * (len(wildcards) - 1) + [('display_name', 'ilike', pat) for pat in wildcards]
                        or_rows = self._rpc(model, "search_read", [domain + or_clauses], company_id, fields=fields, order="id asc", limit=300) or []
                        if or_rows:
                            ranked, exact_unique, total_candidates = _match_catalog_rows(kind, query, or_rows, off + cap)
                            rows = ranked[off:off + cap]
                            has_more = (off + len(rows)) < total_candidates or len(or_rows) >= 300
                if not rows:
                    catalog = self._rpc(model, "search_read", [domain], company_id, fields=fields, order="id asc", limit=2000) or []
                    ranked, exact_unique, total_candidates = _match_catalog_rows(kind, query, catalog, off + cap)
                    rows = ranked[off:off + cap]
                    has_more = (off + len(rows)) < total_candidates
            elif rows and len(rows) > 1 and kind in ('partners', 'products', 'pricelists'):
                ranked, ranked_exact, total_candidates = _match_catalog_rows(kind, query, rows, off + cap)
                if ranked:
                    rows, exact_unique = ranked[off:off + cap], ranked_exact
                    has_more = has_more or (off + len(rows)) < total_candidates
                else:
                    total_candidates = len(rows)
                    rows = rows[off:off + cap]
                    has_more = has_more or (off + len(rows)) < total_candidates
            else:
                rows = rows[off:off + cap]
                has_more = has_more or (off + len(rows)) < total_candidates
            if not rows and kind == 'payment_terms':
                user_lang = getattr(self, "_user_lang", None)
                for alt_lang in ('vi_VN', 'en_US'):
                    if alt_lang == user_lang:
                        continue
                    rows = self._rpc(model, "search_read", [sub_domain], company_id, fields=fields, order="id asc", limit=cap, offset=off, context={'lang': alt_lang}) or []
                    if rows:
                        total_candidates = off + len(rows)
                        break
            has_more_flag = bool(has_more and not exact_unique)
            return {"kind": kind, "company_id": company_id, "items": rows,
                    "exact_match_unique": exact_unique,
                    "unique_query_match": bool(query.strip() and len(rows) == 1 and off == 0 and not has_more_flag),
                    "offset": off, "limit": cap,
                    "has_more": has_more_flag,
                    "next_offset": (off + len(rows)) if has_more_flag else None,
                    "total_candidates": total_candidates}
        # Empty query: return full company-allowed catalog paginated deterministically by id asc (no frequency filter).
        total_count = self._rpc(model, "search_count", [domain], company_id)
        rows = self._rpc(model, "search_read", [domain], company_id, fields=fields, order="id asc", limit=cap, offset=off) or []
        if isinstance(total_count, int) and not isinstance(total_count, bool):
            total_candidates = total_count
            has_more_flag = (off + len(rows)) < total_candidates
        else:
            total_candidates = off + len(rows)
            has_more_flag = len(rows) >= cap
        return {"kind": kind, "company_id": company_id, "items": rows,
                "offset": off, "limit": cap,
                "has_more": has_more_flag,
                "next_offset": (off + len(rows)) if has_more_flag else None,
                "total_candidates": total_candidates,
                "unique_query_match": False}

    def _partner_display_matches(self, org_query: str, contact_query: str, domain: list, company_id: int, fields: list[str], off: int, cap: int) -> dict | None:
        """Resolve '<org>, <contact>' like manual Odoo parent-child partner selection.

        Only auto-selects when BOTH the parent org and child contact match uniquely.
        Never falls back to the parent org or contacts from other organizations.
        """
        org_norm = _norm_text(org_query)
        contact_norm = _norm_text(contact_query)
        if not org_norm or not contact_norm:
            return None
        org_schema = self._schema("res.partner")
        if "parent_id" not in org_schema:
            return None
        org_fields = [f for f in ("id", "display_name", "name", "parent_id", "is_company", "company_id") if f in org_schema or f == "id"]
        org_term = org_query.strip()[:150].replace('\\', '\\\\').replace('%', '\\%').replace('_', '\\_')
        org_rows = self._rpc(
            "res.partner", "search_read",
            [domain + ["|", ("name", "=ilike", org_term), ("display_name", "=ilike", org_term)]],
            company_id, fields=org_fields, order="id asc", limit=50,
        ) or []
        if not org_rows:
            wc = _selective_wildcard_patterns(org_query, max_patterns=4)
            if wc:
                org_rows = self._rpc(
                    "res.partner", "search_read",
                    [domain + [("name", "ilike", p) for p in wc]],
                    company_id, fields=org_fields, order="id asc", limit=100,
                ) or []
        if not org_rows:
            scan_dom = domain + ([("parent_id", "=", False)] if "parent_id" in org_schema else [])
            org_rows = self._rpc("res.partner", "search_read", [scan_dom], company_id, fields=org_fields, order="id asc", limit=1000) or []
        exact_orgs = [
            r for r in org_rows
            if _norm_text(r.get("name") or "") == org_norm or _norm_text(r.get("display_name") or "") == org_norm
        ]
        if len(exact_orgs) > 1:
            top_orgs = [r for r in exact_orgs if not r.get("parent_id") or r.get("is_company") is True]
            if top_orgs:
                exact_orgs = top_orgs
        if exact_orgs:
            matched_orgs = exact_orgs
        else:
            q_tokens = set(org_norm.split())
            matched_orgs = [
                r for r in org_rows
                if q_tokens and q_tokens.issubset(set(_norm_text(r.get("name") or r.get("display_name") or "").split()))
                and (not r.get("parent_id") or r.get("is_company") is True or "parent_id" not in org_schema)
            ]
        empty_result = {
            "kind": "partners", "company_id": company_id, "items": [],
            "exact_match_unique": False, "unique_query_match": False,
            "offset": off, "limit": cap, "has_more": False, "next_offset": None,
            "total_candidates": 0,
        }
        if len(matched_orgs) != 1 or "parent_id" not in org_schema:
            return empty_result
        org = matched_orgs[0]
        org_id = org["id"]
        children = self._rpc(
            "res.partner", "search_read",
            [domain + [("parent_id", "=", org_id)]],
            company_id, fields=fields, order="id asc", limit=200,
        ) or []
        org_name = org.get("name") or org.get("display_name") or ""
        contact_cf = re.sub(r"\s+", " ", contact_query.casefold()).strip()
        has_tone = contact_cf != contact_norm
        if has_tone:
            exact_children = [
                c for c in children
                if re.sub(r"\s+", " ", str(c.get("name") or "").casefold()).strip() == contact_cf
                or re.sub(r"\s+", " ", str(c.get("display_name") or "").casefold()).strip()
                == re.sub(r"\s+", " ", f"{org_name}, {contact_query}".casefold()).strip()
            ]
        else:
            exact_children = [
                c for c in children
                if _norm_text(c.get("name") or "") == contact_norm
                or _norm_text(c.get("display_name") or "") == _norm_text(f"{org_name}, {contact_query}")
            ]
        if not exact_children:
            return empty_result
        total = len(exact_children)
        page = exact_children[off:off + cap]
        has_more_flag = (off + len(page)) < total
        return {
            "kind": "partners", "company_id": company_id, "items": page,
            "exact_match_unique": total == 1 and off == 0,
            "unique_query_match": total == 1 and off == 0,
            "offset": off, "limit": cap,
            "has_more": has_more_flag,
            "next_offset": (off + len(page)) if has_more_flag else None,
            "total_candidates": total,
        }

    def preview_form(self, payload: dict) -> dict:
        """Read unsaved Odoo sale.order & sale.order.line values via onchange without writing any record."""
        import hashlib
        import json as _json

        if not isinstance(payload, dict):
            raise QuotationValidationError("Dữ liệu xem trước báo giá không hợp lệ.")
        company_id, _ = self._companies(payload.get("company_id"))
        order_schema = self._schema("sale.order")
        line_schema = self._schema("sale.order.line")
        tax_field = 'tax_ids' if 'tax_ids' in line_schema else 'tax_id'
        uom_field = 'product_uom_id' if 'product_uom_id' in line_schema else 'product_uom'

        missing: list[str] = []
        if not payload.get("partner_id"):
            missing.append("partner_id")
        if "pricelist_id" in order_schema and not payload.get("pricelist_id"):
            missing.append("pricelist_id")
        raw_lines = payload.get("lines") or []
        if not isinstance(raw_lines, list) or not raw_lines:
            missing.append("lines")
        if missing:
            return {"status": "needs_information", "company_id": company_id, "missing_fields": missing,
                    "pricing_incomplete": True, "uncomputed_lines": [], "lines": []}

        partner = self._record("res.partner", payload["partner_id"], company_id,
                               ["id", "display_name", "property_product_pricelist", "property_payment_term_id", "property_account_position_id"])
        pricelist = self._record("product.pricelist", payload["pricelist_id"], company_id, ["id", "display_name", "currency_id"])
        currency_id = _m2o(pricelist.get("currency_id"))

        # Check user's permission to edit unit price on sale.order.line
        price_spec = line_schema.get("price_unit") or {}
        if company_id not in self._write_access:
            self._write_access[company_id] = bool(
                self._rpc("sale.order", "check_access_rights", ["write", False], company_id)
            )
        can_edit_price_unit = (not price_spec.get("readonly")) and self._write_access[company_id]

        for idx, line in enumerate(raw_lines):
            if line.get("price_unit") is not None and not can_edit_price_unit:
                raise OdooAccessError("Tài khoản không có quyền nhập hoặc sửa đơn giá trên báo giá Odoo.")

        ctx_defaults = {"default_company_id": company_id, "default_partner_id": partner["id"]}
        default_keys = [k for k in ("validity_date", "payment_term_id", "fiscal_position_id") if k in order_schema]
        so_defaults = self._rpc("sale.order", "default_get", [default_keys], company_id, context=ctx_defaults) or {}

        validity_date = payload.get("validity_date") or so_defaults.get("validity_date") or None
        payment_term_id = payload.get("payment_term_id") or _m2o(so_defaults.get("payment_term_id")) or _m2o(partner.get("property_payment_term_id"))
        fiscal_position_id = payload.get("fiscal_position_id") or _m2o(so_defaults.get("fiscal_position_id")) or _m2o(partner.get("property_account_position_id"))

        header_for_line = {
            "company_id": company_id,
            "partner_id": partner["id"],
            "pricelist_id": pricelist["id"],
            **({"fiscal_position_id": fiscal_position_id} if fiscal_position_id else {}),
            **({"payment_term_id": payment_term_id} if payment_term_id else {}),
            **({"validity_date": validity_date} if validity_date else {}),
            **({"currency_id": currency_id} if currency_id else {}),
        }
        line_spec_keys = [k for k in ("product_id", "name", "product_uom_qty", uom_field, "price_unit", tax_field, "discount", "price_subtotal", "price_tax", "price_total") if k in line_schema]
        line_spec = {k: {} for k in line_spec_keys}

        computed_lines = []
        order_line_cmds = []
        uncomputed_lines: list[int] = []
        tax_label_cache: dict[int, str] = {}

        for idx, line in enumerate(raw_lines):
            if not isinstance(line, dict) or not line.get("product_id"):
                uncomputed_lines.append(idx)
                computed_lines.append({"line_index": idx + 1, "product_id": None, "price_unit": None, "price_source": "missing"})
                continue
            qty_raw = line.get("quantity")
            if qty_raw is None or isinstance(qty_raw, bool) or not isinstance(qty_raw, (int, float)) or qty_raw <= 0 or float(qty_raw) != int(qty_raw):
                raise QuotationValidationError(f"Dòng {idx + 1}: Số lượng phải là số nguyên dương.")
            qty = int(qty_raw)
            product = self._record("product.product", line["product_id"], company_id,
                                   ["id", "display_name", "uom_id", "taxes_id", "sale_ok", "list_price", "currency_id"])
            if product.get("sale_ok") is False:
                raise QuotationValidationError("Sản phẩm không được phép bán.")
            uom_id = line.get("uom_id") or _m2o(product.get("uom_id"))
            selected_uom = self._record("uom.uom", uom_id, company_id, ["id", "display_name", "category_id"]) if uom_id else {}
            manual_price = line.get("price_unit")
            has_manual_price = manual_price is not None
            if has_manual_price:
                manual_price = _number(manual_price, "Đơn giá")

            line_form = {
                "order_id": header_for_line,
                "product_id": product["id"],
                "product_uom_qty": qty,
                **({uom_field: uom_id} if uom_id else {}),
            }
            # Odoo 19 omits fields whose computed value equals default 0.0 unless field_names is [].
            res_sol = self._rpc("sale.order.line", "onchange", [[], line_form, [], line_spec], company_id) or {}
            sol_val = res_sol.get("value") if isinstance(res_sol, dict) else {}
            if not isinstance(sol_val, dict):
                sol_val = {}

            # Parse taxes from explicit override or Odoo onchange commands (never substitute [] on missing data).
            tax_ids: list[int] | None
            if line.get("tax_ids") is not None:
                tax_ids = list(dict.fromkeys(int(t) for t in line["tax_ids"]))
            elif tax_field in sol_val and isinstance(sol_val.get(tax_field), list):
                parsed_taxes: list[int] = []
                for cmd in sol_val[tax_field]:
                    if isinstance(cmd, (list, tuple)) and cmd:
                        if cmd[0] == 6 and len(cmd) >= 3 and isinstance(cmd[2], list):
                            parsed_taxes = [int(t) for t in cmd[2]]
                        elif cmd[0] == 4 and len(cmd) >= 2 and isinstance(cmd[1], int):
                            parsed_taxes.append(cmd[1])
                    elif isinstance(cmd, int):
                        parsed_taxes.append(cmd)
                tax_ids = list(dict.fromkeys(parsed_taxes))
            else:
                tax_ids = None

            resolved_uom_id = _m2o(sol_val.get(uom_field)) or uom_id

            # Strict no-fabrication: never fall back to product.list_price or 0 when Odoo omits price_unit.
            if has_manual_price:
                price_unit = manual_price
                price_source = "manual"
                step2_form = {
                    **line_form,
                    **({uom_field: resolved_uom_id} if resolved_uom_id else {}),
                    **({tax_field: sol_val[tax_field]} if line.get("tax_ids") is None and isinstance(sol_val.get(tax_field), list)
                       else ({tax_field: [[6, 0, tax_ids]]} if tax_ids is not None else {})),
                    "price_unit": manual_price,
                }
                res_step2 = self._rpc("sale.order.line", "onchange", [[], step2_form, [], line_spec], company_id) or {}
                if isinstance(res_step2, dict) and isinstance(res_step2.get("value"), dict):
                    sol_val = {**sol_val, **res_step2["value"]}
            elif "price_unit" in sol_val and sol_val.get("price_unit") is not None and not isinstance(sol_val.get("price_unit"), bool):
                price_unit = float(sol_val["price_unit"])
                price_source = "odoo_pricelist"
            else:
                price_unit = None
                price_source = "missing"
                uncomputed_lines.append(idx)

            tax_labels: list[str] = []
            if tax_ids:
                for tid in tax_ids:
                    if tid not in tax_label_cache:
                        trec = self._record("account.tax", tid, company_id, ["id", "display_name"])
                        tax_label_cache[tid] = trec.get("display_name") or str(tid)
                    tax_labels.append(tax_label_cache[tid])

            subtotal = float(sol_val["price_subtotal"]) if sol_val.get("price_subtotal") is not None else None
            price_tax = float(sol_val["price_tax"]) if sol_val.get("price_tax") is not None else None
            price_total = float(sol_val["price_total"]) if sol_val.get("price_total") is not None else None
            line_name = str(line.get("name") or sol_val.get("name") or product.get("display_name") or product["id"])

            cmd_vals = {
                "product_id": product["id"],
                "name": line_name,
                "product_uom_qty": qty,
                **({uom_field: resolved_uom_id} if resolved_uom_id else {}),
                **({"price_unit": price_unit} if price_unit is not None else {}),
                **({tax_field: [[6, 0, tax_ids]]} if tax_ids is not None else {}),
            }
            order_line_cmds.append([0, 0, cmd_vals])
            computed_lines.append({
                "line_index": idx + 1,
                "product_id": product["id"],
                "product": product.get("display_name") or str(product["id"]),
                "name": line_name,
                "quantity": qty,
                "uom_id": resolved_uom_id,
                "uom_name": selected_uom.get("display_name"),
                "price_unit": price_unit,
                "price_source": price_source,
                "tax_ids": tax_ids,
                "tax_labels": tax_labels,
                "price_subtotal": subtotal,
                "price_tax": price_tax,
                "price_total": price_total,
            })

        so_spec = {k: {} for k in ("partner_id", "pricelist_id", "payment_term_id", "validity_date", "currency_id", "fiscal_position_id", "amount_untaxed", "amount_tax", "amount_total") if k in order_schema}
        if "order_line" in order_schema:
            so_spec["order_line"] = {"fields": line_spec}
        so_form = {**header_for_line, "order_line": order_line_cmds}
        # Empty field_names returns full computed snapshot on Odoo 19 (including legitimate 0.0 totals).
        res_so = self._rpc("sale.order", "onchange", [[], so_form, [], so_spec], company_id) or {}
        so_val = res_so.get("value") if isinstance(res_so, dict) else {}
        if not isinstance(so_val, dict):
            so_val = {}

        validity_date = payload.get("validity_date") or so_val.get("validity_date") or validity_date
        payment_term_id = payload.get("payment_term_id") or _m2o(so_val.get("payment_term_id")) or payment_term_id
        fiscal_position_id = payload.get("fiscal_position_id") or _m2o(so_val.get("fiscal_position_id")) or fiscal_position_id
        currency_id = _m2o(so_val.get("currency_id")) or currency_id

        payment_term_label = None
        if payment_term_id:
            ptrec = self._record("account.payment.term", payment_term_id, company_id, ["id", "display_name"])
            payment_term_label = ptrec.get("display_name") or str(payment_term_id)
        currency_label = None
        if currency_id:
            crec = self._record("res.currency", currency_id, company_id, ["id", "display_name", "name"])
            currency_label = crec.get("name") or crec.get("display_name") or str(currency_id)

        def _finite_num(value: Any) -> float | None:
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                return None
            num = float(value)
            return num if math.isfinite(num) else None

        amount_untaxed = _finite_num(so_val.get("amount_untaxed"))
        amount_tax = _finite_num(so_val.get("amount_tax"))
        amount_total = _finite_num(so_val.get("amount_total"))

        missing_preview_fields: list[str] = []
        if not computed_lines or len(computed_lines) != len(raw_lines):
            missing_preview_fields.append("lines")
        if not (isinstance(currency_id, int) and not isinstance(currency_id, bool) and currency_id > 0 and currency_label):
            missing_preview_fields.append("currency_id")
        for idx, ln in enumerate(computed_lines):
            if not ln.get("product_id"):
                if idx not in uncomputed_lines:
                    uncomputed_lines.append(idx)
                continue
            pu = _finite_num(ln.get("price_unit"))
            if pu is None or pu < 0 or ln.get("price_source") not in ("manual", "odoo_pricelist"):
                if idx not in uncomputed_lines:
                    uncomputed_lines.append(idx)
            if not isinstance(ln.get("tax_ids"), list):
                missing_preview_fields.append(f"lines.{idx}.tax_ids")
                if idx not in uncomputed_lines:
                    uncomputed_lines.append(idx)
            for total_key in ("price_subtotal", "price_tax", "price_total"):
                if _finite_num(ln.get(total_key)) is None:
                    missing_preview_fields.append(f"lines.{idx}.{total_key}")
                    if idx not in uncomputed_lines:
                        uncomputed_lines.append(idx)
        for total_key, val in (
            ("amount_untaxed", amount_untaxed),
            ("amount_tax", amount_tax),
            ("amount_total", amount_total),
        ):
            if val is None:
                missing_preview_fields.append(total_key)

        uncomputed_lines = sorted(set(uncomputed_lines))
        pricing_incomplete = bool(uncomputed_lines or missing_preview_fields)
        digest_payload = {
            "company_id": company_id,
            "partner_id": partner["id"],
            "pricelist_id": pricelist["id"],
            "currency_id": currency_id,
            "payment_term_id": payment_term_id,
            "validity_date": validity_date,
            "fiscal_position_id": fiscal_position_id,
            "lines": [
                {
                    "product_id": ln["product_id"],
                    "quantity": ln.get("quantity"),
                    "uom_id": ln.get("uom_id"),
                    "price_unit": ln.get("price_unit"),
                    "price_source": ln.get("price_source"),
                    "tax_ids": ln.get("tax_ids"),
                    "price_subtotal": ln.get("price_subtotal"),
                    "price_tax": ln.get("price_tax"),
                    "price_total": ln.get("price_total"),
                }
                for ln in computed_lines
            ],
            "amount_untaxed": amount_untaxed,
            "amount_tax": amount_tax,
            "amount_total": amount_total,
        }
        preview_digest = hashlib.sha256(
            _json.dumps(digest_payload, sort_keys=True, ensure_ascii=False).encode("utf-8")
        ).hexdigest()

        return {
            "status": "pricing_incomplete" if pricing_incomplete else "ready",
            "pricing_incomplete": pricing_incomplete,
            "uncomputed_lines": uncomputed_lines,
            "company_id": company_id,
            "partner_id": partner["id"],
            "partner_label": partner.get("display_name"),
            "pricelist_id": pricelist["id"],
            "pricelist_label": pricelist.get("display_name"),
            "currency_id": currency_id,
            "currency_label": currency_label,
            "payment_term_id": payment_term_id,
            "payment_term_label": payment_term_label,
            "validity_date": validity_date,
            "fiscal_position_id": fiscal_position_id,
            "can_edit_price_unit": can_edit_price_unit,
            "lines": computed_lines,
            "amount_untaxed": amount_untaxed,
            "amount_tax": amount_tax,
            "amount_total": amount_total,
            "missing_fields": missing_preview_fields,
            "preview_digest": None if pricing_incomplete else preview_digest,
        }

    def _lookup_payment_terms(self, query: str, company_id: int, limit: int = 20, offset: int = 0) -> dict:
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
        if not exact and key:
            # Strip common wrapper prefixes like "dieu khoan thanh toan", "thanh toan trong", "payment term"
            stripped = re.sub(
                r'^(?:dieu khoan(?:\s+thanh toan)?|dktt|phuong thuc(?:\s+thanh toan)?|payment\s+term)\s*(?:la\s+)?',
                '',
                key,
            ).strip()
            stripped_verb = re.sub(
                r'^(?:thanh toan|tra(?:\s+tien)?|tt)\s*(?:trong|sau|la)?\s*',
                '',
                stripped,
            ).strip()
            candidate_keys = {k for k in (stripped, stripped_verb) if k and k != key}
            exact = [row for row in visible if candidate_keys.intersection({
                _term_key(row.get('name')), _term_key(row.get('display_name')), _term_key(row.get('api_name'))
            })]
        if not exact and key:
            stripped = re.sub(
                r'^(?:dieu khoan(?:\s+thanh toan)?|dktt|phuong thuc(?:\s+thanh toan)?|payment\s+term)\s*(?:la\s+)?',
                '',
                key,
            ).strip()
            # 1. Unambiguous immediate-payment synonyms (excluding bare "tra ngay" which overlaps "30% tra ngay...").
            immediate_aliases = {
                'ngay lap tuc', 'thanh toan ngay lap tuc', 'thanh toan ngay',
                'tt ngay', 'tt ngay lap tuc', 'thanh toan luon', 'tra ngay lap tuc',
                'immediate', 'immediate payment', 'pay now', 'now',
            }
            if stripped in immediate_aliases or key in immediate_aliases:
                exact = [row for row in visible if (
                    _term_key(row.get('name')) in {'thanh toan ngay', 'ngay lap tuc'}
                    or _term_key(row.get('api_name')) in {'immediate payment', 'immediate'}
                )]
            # 2. Pure N-day terms: "30 ngay", "30ngay", "30 d", "30 days", "net 30", "trong 30 ngay", "sau 30 ngay"
            elif (
                '%' not in stripped
                and not any(tok in stripped for tok in ('giam', 'discount', 'cuoi thang', 'end of', 'vao ngay', 'sau ngay', 'con lai'))
                and (m_days := re.fullmatch(
                    r'(?:(?:thanh toan|tra(?:\s+tien)?|tt|trong|sau|net)\s+)*(\d+)\s*(?:ngay|days?|d)\b',
                    stripped,
                ) or re.fullmatch(r'net\s+(\d+)', stripped))
            ):
                n_days = m_days.group(1)
                pure_keys = {f'{n_days} ngay', f'{n_days} days', f'{n_days} day'}
                exact = [row for row in visible if (
                    _term_key(row.get('name')) in pure_keys
                    or _term_key(row.get('display_name')) in pure_keys
                    or _term_key(row.get('api_name')) in pure_keys
                )]
            # 3. End-of-following-month synonyms (no digits)
            elif stripped in {
                'cuoi thang ke tiep', 'cuoi thang sau', 'cuoi thang toi', 'het thang sau',
                'end of following month', 'end of next month',
            }:
                exact = [row for row in visible if (
                    not re.search(r'\d', _term_key(row.get('name')) + ' ' + _term_key(row.get('api_name')))
                    and (
                        'cuoi thang' in _term_key(row.get('name'))
                        or 'end of following month' in _term_key(row.get('api_name'))
                    )
                )]
            # 4. Compound terms with explicit numbers / percentages (e.g. "30% tra ngay 60 ngay", "90 ngay ngay 10")
            else:
                q_nums = re.findall(r'\d+(?:\s*%)?', stripped)
                if len(q_nums) >= 2 or (len(q_nums) == 1 and ('cuoi thang' in stripped or 'end of' in stripped)):
                    q_sig = [re.sub(r'\s+', '', n) for n in q_nums]
                    matched_compound = []
                    for row in visible:
                        r_keys = (_term_key(row.get('name')), _term_key(row.get('api_name')))
                        for rk in r_keys:
                            r_sig = [re.sub(r'\s+', '', n) for n in re.findall(r'\d+(?:\s*%)?', rk)]
                            if r_sig == q_sig and (
                                ('cuoi thang' in stripped) == ('cuoi thang' in rk or 'end of' in rk)
                            ):
                                matched_compound.append(row)
                                break
                    if len(matched_compound) == 1:
                        exact = matched_compound
        if not exact and key:
            # 5. Conservative typo tolerance on full payment term name (identical digits, >= 0.86, clear margin)
            q_digits = re.findall(r'\d+', key)
            scored_pt: list[tuple[float, dict]] = []
            for row in visible:
                names = [_term_key(row.get('name')), _term_key(row.get('display_name')), _term_key(row.get('api_name'))]
                best_r = 0.0
                for nm in names:
                    if not nm or re.findall(r'\d+', nm) != q_digits:
                        continue
                    ratio = difflib.SequenceMatcher(None, key, nm).ratio()
                    if ratio > best_r:
                        best_r = ratio
                if best_r >= 0.86:
                    scored_pt.append((best_r, row))
            scored_pt.sort(key=lambda item: item[0], reverse=True)
            if scored_pt and (len(scored_pt) == 1 or scored_pt[0][0] - scored_pt[1][0] >= 0.08):
                exact = [scored_pt[0][1]]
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
        total_candidates = len(rows)
        page = rows[offset:offset + limit]
        has_more = (offset + len(page)) < total_candidates and len(exact) != 1
        return {'kind': 'payment_terms', 'company_id': company_id, 'items': page,
                'exact_match_unique': len(exact) == 1, 'unique_query_match': False,
                'offset': offset, 'limit': limit, 'has_more': has_more,
                'next_offset': (offset + len(page)) if has_more else None,
                'total_candidates': total_candidates}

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
        line_fields = [f for f in ["id", "write_date", "product_id", "name", "product_uom_qty", "price_unit", "discount", "tax_id", "tax_ids", "price_subtotal", "price_tax", "price_total", "product_uom", "product_uom_id", "customer_lead"] if f in self._schema("sale.order.line") or f == "id"]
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

    def create(self, operation_id: str, payload: dict, on_created=None, on_create_started=None,
               confirmed_snapshot: dict | None = None) -> dict:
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
        from app.quotations.reconciliation import (
            build_snapshot_from_prepared,
            compare_snapshots,
            format_reconciliation_diff,
        )
        baseline_snapshot = confirmed_snapshot if isinstance(confirmed_snapshot, dict) else build_snapshot_from_prepared(values, payload)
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
        diffs = compare_snapshots(baseline_snapshot, result)
        differences = [item["field"] for item in diffs]
        result["reconciliation_status"] = "mismatch" if diffs else "matched"
        result["reconciliation_diffs"] = diffs
        result["verification"] = "check_required" if diffs else "matched"
        result["differences"] = differences
        if result.get("state") != "draft":
            result["notice"] = "Chứng từ đã được tạo nhưng trạng thái đọc lại không phải nháp. Hãy kiểm tra trên Odoo trước khi thực hiện tiếp."
        elif diffs:
            result["notice"] = format_reconciliation_diff(diffs)
        else:
            result["notice"] = "Báo giá nháp đã tạo và khớp với bản đã xác nhận."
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

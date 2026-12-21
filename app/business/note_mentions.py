"""Resolve and format Odoo chatter @mentions (partner_ids + o_mail_redirect anchors)."""
from __future__ import annotations

import html
import re
import unicodedata
from typing import Any

from app.business.service import BusinessError

MAX_NOTE_MENTIONS = 20
_LEADING_AT_RE = re.compile(r"(?<!\S)@")


def _plain(text: str) -> str:
    decomposed = unicodedata.normalize("NFD", str(text or "").casefold().replace("đ", "d"))
    return re.sub(r"\s+", " ", "".join(ch for ch in decomposed if unicodedata.category(ch) != "Mn")).strip()


def _extract_at_mentions_from_body(service, body: str) -> list[int]:
    """Match @Name prefixes in body against active internal Odoo users."""
    if not _LEADING_AT_RE.search(body):
        return []
    users = service.ctx.call(
        "res.users",
        "search_read",
        [[("active", "=", True), ("share", "=", False)]],
        {"fields": ["id", "name", "login", "partner_id"], "limit": 200},
    ) or []
    candidates: list[tuple[str, str, int, str]] = []
    for user in users:
        partner = user.get("partner_id")
        pid = partner[0] if isinstance(partner, (list, tuple)) and partner else None
        uname = str(user.get("name") or "").strip()
        if isinstance(pid, int) and pid > 0 and uname:
            candidates.append((uname.casefold(), _plain(uname), pid, uname))
    candidates.sort(key=lambda item: -len(item[0]))
    if not candidates:
        return []

    found_pids: list[int] = []
    seen_pids: set[int] = set()
    for match in _LEADING_AT_RE.finditer(body):
        tail = body[match.end():]
        if not tail or tail[0].isspace():
            continue
        tail_cf = tail.casefold()
        tail_plain = _plain(tail[:120])
        matched_pid: int | None = None
        # Pass 1: exact accent-preserving prefix match at a boundary.
        for name_cf, _, pid, _ in candidates:
            if tail_cf.startswith(name_cf):
                after = tail[len(name_cf):len(name_cf) + 1]
                if not after or not after.isalnum():
                    matched_pid = pid
                    break
        # Pass 2: accent-insensitive fallback prefix match.
        if matched_pid is None:
            for _, name_pl, pid, _ in candidates:
                if name_pl and tail_plain.startswith(name_pl):
                    after = tail_plain[len(name_pl):len(name_pl) + 1]
                    if not after or not after.isalnum():
                        matched_pid = pid
                        break
        if matched_pid is not None and matched_pid not in seen_pids:
            seen_pids.add(matched_pid)
            found_pids.append(matched_pid)
    return found_pids


def _resolve_mention_query(service, query: str) -> int:
    q = str(query or "").strip()
    if not q:
        raise BusinessError("Tên người được tag không được để trống.")
    users = service.ctx.call(
        "res.users",
        "search_read",
        [[("active", "=", True), ("share", "=", False), "|", ("name", "ilike", q), ("login", "ilike", q)]],
        {"fields": ["id", "name", "login", "partner_id"], "limit": 10},
    ) or []
    user_matches: list[tuple[int, str]] = []
    q_cf = q.casefold()
    q_plain = _plain(q)
    for u in users:
        partner = u.get("partner_id")
        pid = partner[0] if isinstance(partner, (list, tuple)) and partner else None
        uname = str(u.get("name") or "").strip()
        if isinstance(pid, int) and pid > 0:
            user_matches.append((pid, uname))
    exact = [m for m in user_matches if m[1].casefold() == q_cf or _plain(m[1]) == q_plain]
    chosen = exact if len(exact) == 1 else user_matches
    if len(chosen) == 1:
        return chosen[0][0]
    if len(chosen) > 1:
        names = ", ".join(m[1] for m in chosen[:5])
        raise BusinessError(f"Có nhiều người dùng khớp '{q}': {names}. Hãy nêu tên đầy đủ hơn.")

    if q_plain:
        all_users = service.ctx.call(
            "res.users",
            "search_read",
            [[("active", "=", True), ("share", "=", False)]],
            {"fields": ["id", "name", "login", "partner_id"], "limit": 200},
        ) or []
        folded_exact: list[tuple[int, str]] = []
        folded_partial: list[tuple[int, str]] = []
        q_tokens = [tok for tok in q_plain.split() if tok]
        for u in all_users:
            partner = u.get("partner_id")
            pid = partner[0] if isinstance(partner, (list, tuple)) and partner else None
            uname = str(u.get("name") or "").strip()
            ulogin = _plain(str(u.get("login") or ""))
            uplain = _plain(uname)
            if not (isinstance(pid, int) and pid > 0 and uname):
                continue
            if uplain == q_plain or (ulogin and ulogin == q_plain):
                folded_exact.append((pid, uname))
            elif q_tokens and (
                (len(q_tokens) >= 2 and all(tok in uplain.split() for tok in q_tokens))
                or (len(q_plain) >= 3 and q_plain in uplain)
            ):
                folded_partial.append((pid, uname))
        folded_chosen = folded_exact if folded_exact else folded_partial
        if len(folded_chosen) == 1:
            return folded_chosen[0][0]
        if len(folded_chosen) > 1:
            names = ", ".join(m[1] for m in folded_chosen[:5])
            raise BusinessError(f"Có nhiều người dùng khớp '{q}': {names}. Hãy nêu tên đầy đủ hơn.")

    partners = service.ctx.call(
        "res.partner",
        "search_read",
        [[("active", "=", True), "|", ("name", "ilike", q), ("email", "ilike", q)]],
        {"fields": ["id", "name", "display_name"], "limit": 10},
    ) or []
    p_exact = [
        p for p in partners
        if str(p.get("name") or "").casefold() == q_cf or _plain(str(p.get("name") or "")) == q_plain
    ]
    p_chosen = p_exact if len(p_exact) == 1 else partners
    if len(p_chosen) == 1 and isinstance(p_chosen[0].get("id"), int):
        return p_chosen[0]["id"]
    if len(p_chosen) > 1:
        names = ", ".join(str(p.get("display_name") or p.get("name") or p["id"]) for p in p_chosen[:5])
        raise BusinessError(f"Có nhiều liên hệ khớp '{q}': {names}. Hãy nêu tên đầy đủ hơn.")
    raise BusinessError(f"Không tìm thấy người cần tag '{q}' trên Odoo.")


def prepare_note_mentions(service, opts: dict[str, Any]) -> None:
    """Resolve and verify res.partner mention IDs on note options."""
    raw_ids = opts.get("mention_ids")
    raw_queries = opts.pop("mention_queries", None)
    body = str(opts.get("body") or "")

    if raw_ids is not None:
        if not isinstance(raw_ids, list) or len(raw_ids) > MAX_NOTE_MENTIONS or any(type(item) is not int or item <= 0 for item in raw_ids):
            raise BusinessError("Danh sách người được tag không hợp lệ.")
    if raw_queries is not None:
        if not isinstance(raw_queries, list) or len(raw_queries) > MAX_NOTE_MENTIONS or any(not isinstance(item, str) for item in raw_queries):
            raise BusinessError("Danh sách tên người được tag không hợp lệ.")

    resolved_ids: list[int] = list(dict.fromkeys(raw_ids or []))
    for q in (raw_queries or []):
        pid = _resolve_mention_query(service, q)
        if pid not in resolved_ids:
            resolved_ids.append(pid)

    if not resolved_ids and not raw_queries and _LEADING_AT_RE.search(body):
        for pid in _extract_at_mentions_from_body(service, body):
            if pid not in resolved_ids:
                resolved_ids.append(pid)

    if len(resolved_ids) > MAX_NOTE_MENTIONS:
        raise BusinessError(f"Chỉ tag tối đa {MAX_NOTE_MENTIONS} người trong một ghi chú.")

    if not resolved_ids:
        opts.pop("mention_ids", None)
        opts.pop("mention_partners", None)
        return

    partners: list[dict[str, Any]] = []
    for pid in resolved_ids:
        person = service.record("res.partner", pid, ["name", "display_name", "active"])
        if person.get("active") is False:
            raise BusinessError("Người được tag đã bị lưu trữ trên Odoo.")
        pname = str(person.get("name") or person.get("display_name") or f"Partner #{pid}").strip()
        partners.append({"id": pid, "name": pname})

    opts["mention_ids"] = resolved_ids
    opts["mention_partners"] = partners


def build_note_message_kwargs(
    opts: dict[str, Any],
    *,
    subtype_xmlid: str = "mail.mt_note",
    include_autofollow: bool = True,
    escape_plain: bool = False,
) -> dict[str, Any]:
    """Build Odoo message_post kwargs, rendering real @mention HTML anchors when mention_ids exist."""
    raw_body = str(opts.get("body") or "")
    mention_ids = [pid for pid in (opts.get("mention_ids") or []) if type(pid) is int and pid > 0]
    mention_partners = [
        p for p in (opts.get("mention_partners") or [])
        if isinstance(p, dict) and type(p.get("id")) is int and p.get("name")
    ]
    context = {"mail_notify_force_send": False}
    if include_autofollow:
        context["mail_post_autofollow"] = False

    if not mention_ids:
        return {
            "body": html.escape(raw_body) if escape_plain else raw_body,
            "message_type": "comment",
            "partner_ids": [],
            "subtype_xmlid": subtype_xmlid,
            "context": context,
        }

    if not mention_partners:
        mention_partners = [{"id": pid, "name": f"User #{pid}"} for pid in mention_ids]

    # Replace @Name tokens in raw_body with placeholder tokens first so surrounding text can be HTML-escaped safely.
    rendered = raw_body
    used_pids: set[int] = set()
    placeholders: dict[str, str] = {}
    sorted_partners = sorted(mention_partners, key=lambda p: -len(str(p["name"])))
    for idx, partner in enumerate(sorted_partners):
        pid = partner["id"]
        pname = str(partner["name"]).strip()
        anchor = (
            f'<a href="#" data-oe-model="res.partner" data-oe-id="{pid}" '
            f'data-oe-version="0" class="o_mail_redirect">@{html.escape(pname)}</a>'
        )
        token = f"__ODOO_MENTION_{idx}_{pid}__"
        pattern = re.compile(r"(?<!\S)@" + re.escape(pname) + r"(?![\wÀ-ỹ])", re.IGNORECASE)
        if pattern.search(rendered):
            rendered = pattern.sub(token, rendered)
            placeholders[token] = anchor
            used_pids.add(pid)
        else:
            pname_plain = _plain(pname)
            pname_words = pname_plain.split()
            if pname_words:
                fuzzy_pat = re.compile(
                    r"(?<!\S)@(" + r"\s+".join(r"[\wÀ-ỹ]+" for _ in pname_words) + r")(?![\wÀ-ỹ])",
                    re.IGNORECASE,
                )
                matched_fuzzy = False

                def _replace_fuzzy(m: re.Match[str], *, pname_plain=pname_plain, token=token) -> str:
                    nonlocal matched_fuzzy
                    if _plain(m.group(1)) == pname_plain:
                        matched_fuzzy = True
                        return token
                    return m.group(0)

                new_rendered = fuzzy_pat.sub(_replace_fuzzy, rendered)
                if matched_fuzzy:
                    rendered = new_rendered
                    placeholders[token] = anchor
                    used_pids.add(pid)

    safe_html = html.escape(rendered).replace("\r\n", "\n").replace("\r", "\n").replace("\n", "<br/>")
    for token, anchor in placeholders.items():
        safe_html = safe_html.replace(token, anchor)

    missing_anchors = [
        f'<a href="#" data-oe-model="res.partner" data-oe-id="{p["id"]}" '
        f'data-oe-version="0" class="o_mail_redirect">@{html.escape(str(p["name"]).strip())}</a>'
        for p in mention_partners
        if p["id"] not in used_pids
    ]
    if missing_anchors:
        safe_html = " ".join(missing_anchors) + ("<br/>" + safe_html if safe_html else "")

    return {
        "body": f"<p>{safe_html}</p>",
        "body_is_html": True,
        "message_type": "comment",
        "partner_ids": mention_ids,
        "subtype_xmlid": subtype_xmlid,
        "context": context,
    }

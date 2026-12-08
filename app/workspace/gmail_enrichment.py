"""Gmail request normalization and response enrichment for WorkspaceService.

Keeps all original Google Gmail REST fields intact while adding clean,
human-readable metadata and decoded MIME bodies so the AI Agent can display
inbox lists, search results, full messages, drafts, and threads without raw
base64 or bare IDs.
"""
from __future__ import annotations

import base64
import html
import re
from typing import Any

from app.workspace.catalog import validate_call

_HTML_TAG_RE = re.compile(r"<[^>]+>")
_WHITESPACE_RE = re.compile(r"[ \t]+\n|\n{3,}")
_MAX_ENRICH_LIST_ITEMS = 10
_MAX_BODY_CHARS = 8000


def normalize_gmail_request(
    method: str,
    params: dict[str, Any] | None,
    body: dict[str, Any],
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Fill sensible Gmail defaults and fix common LLM parameter placements."""
    clean_params = dict(params or {})
    clean_body = dict(body or {})

    # Every Gmail users.* endpoint requires userId; default to "me".
    if method.startswith("users.") and not clean_params.get("userId"):
        clean_params["userId"] = "me"

    # Gmail drafts.send expects {"id": "<draft_id>"} in body, not in path/query params.
    if method == "users.drafts.send" and "id" in clean_params and "id" not in clean_body:
        clean_body["id"] = clean_params.pop("id")

    # Gmail drafts.create / drafts.update expect threadId inside body.message.
    if method in {"users.drafts.create", "users.drafts.update"} and "threadId" in clean_body:
        thread_id = clean_body.pop("threadId")
        if thread_id:
            clean_body.setdefault("message", {})
            if isinstance(clean_body["message"], dict):
                clean_body["message"].setdefault("threadId", thread_id)

    return clean_params, clean_body


def _decode_b64url(data: str) -> str:
    if not isinstance(data, str) or not data:
        return ""
    try:
        padded = data + "=" * (-len(data) % 4)
        return base64.urlsafe_b64decode(padded.encode("ascii")).decode("utf-8", errors="replace")
    except Exception:
        return ""


def _strip_html(raw_html: str) -> str:
    text = re.sub(r"(?is)<(script|style)[^>]*>.*?</\1>", " ", raw_html)
    text = re.sub(r"(?i)<br\s*/?>|</p>|</div>|</tr>|</li>", "\n", text)
    text = _HTML_TAG_RE.sub("", text)
    text = html.unescape(text)
    text = _WHITESPACE_RE.sub("\n\n", text)
    return text.strip()


def _extract_headers(payload: dict[str, Any]) -> dict[str, str]:
    headers: dict[str, str] = {}
    for h in payload.get("headers") or []:
        if isinstance(h, dict) and h.get("name"):
            headers[str(h["name"]).lower()] = str(h.get("value") or "")
    return headers


def _extract_body_and_attachments(payload: dict[str, Any]) -> tuple[str, list[dict[str, Any]]]:
    plain_parts: list[str] = []
    html_parts: list[str] = []
    attachments: list[dict[str, Any]] = []

    def _walk(part: dict[str, Any]) -> None:
        if not isinstance(part, dict):
            return
        mime = str(part.get("mimeType") or "").lower()
        filename = str(part.get("filename") or "").strip()
        body_obj = part.get("body") or {}
        att_id = body_obj.get("attachmentId")
        if filename or att_id:
            attachments.append({
                "filename": filename or "attachment",
                "mimeType": mime or "application/octet-stream",
                "attachmentId": att_id or "",
                "size": body_obj.get("size", 0),
            })
        data = body_obj.get("data")
        if isinstance(data, str) and data and not filename:
            if mime == "text/plain":
                plain_parts.append(_decode_b64url(data))
            elif mime == "text/html":
                html_parts.append(_decode_b64url(data))
        for child in part.get("parts") or []:
            _walk(child)

    _walk(payload)
    if plain_parts:
        text = "\n".join(p.strip() for p in plain_parts if p.strip()).strip()
    elif html_parts:
        text = _strip_html("\n".join(html_parts))
    else:
        text = ""
    if len(text) > _MAX_BODY_CHARS:
        text = text[:_MAX_BODY_CHARS] + "\n… (nội dung đã rút gọn)"
    return text, attachments


def enrich_message_dict(msg: dict[str, Any]) -> dict[str, Any]:
    """Return a copy of a Gmail Message dict enriched with decoded headers/body."""
    if not isinstance(msg, dict):
        return msg
    payload = msg.get("payload")
    if not isinstance(payload, dict):
        return msg
    headers = _extract_headers(payload)
    body_text, attachments = _extract_body_and_attachments(payload)
    label_ids = msg.get("labelIds") or []
    enriched = dict(msg)
    enriched.setdefault("subject", headers.get("subject") or "(Không có tiêu đề)")
    enriched.setdefault("from", headers.get("from") or "")
    enriched.setdefault("to", headers.get("to") or "")
    if headers.get("cc"):
        enriched.setdefault("cc", headers["cc"])
    enriched.setdefault("date", headers.get("date") or "")
    if headers.get("message-id"):
        enriched.setdefault("message_id_header", headers["message-id"])
    if headers.get("references"):
        enriched.setdefault("references", headers["references"])
    if body_text:
        enriched.setdefault("body_text", body_text)
    if attachments:
        enriched.setdefault("attachments", attachments)
    enriched.setdefault("is_unread", "UNREAD" in label_ids)
    return enriched


def enrich_gmail_read_result(
    workspace_service: Any,
    user_id: int,
    method: str,
    data: Any,
    *,
    account_id: int | None = None,
    force_rest: bool = False,
) -> Any:
    """Enrich Gmail read responses (messages.list, drafts.list, messages.get, drafts.get, threads.get)."""
    if not isinstance(data, dict):
        return data

    if method == "users.messages.get":
        return enrich_message_dict(data)

    if method == "users.drafts.get":
        enriched = dict(data)
        if isinstance(enriched.get("message"), dict):
            enriched["message"] = enrich_message_dict(enriched["message"])
            msg = enriched["message"]
            enriched.setdefault("subject", msg.get("subject", "(Không có tiêu đề)"))
            enriched.setdefault("to", msg.get("to", ""))
            enriched.setdefault("body_text", msg.get("body_text") or msg.get("snippet", ""))
        return enriched

    if method == "users.threads.get" and isinstance(data.get("messages"), list):
        return {
            **data,
            "messages": [enrich_message_dict(m) if isinstance(m, dict) else m for m in data["messages"]],
        }

    if method == "users.messages.list" and isinstance(data.get("messages"), list):
        raw_msgs = data["messages"]
        if not raw_msgs or any(isinstance(m, dict) and ("subject" in m or "payload" in m) for m in raw_msgs[:3]):
            return data
        enriched_msgs: list[dict[str, Any]] = []
        for idx, m in enumerate(raw_msgs):
            if not isinstance(m, dict) or not m.get("id") or idx >= _MAX_ENRICH_LIST_ITEMS:
                enriched_msgs.append(m)
                continue
            try:
                meta_params = {
                    "userId": "me",
                    "id": m["id"],
                    "format": "metadata",
                    "metadataHeaders": ["Subject", "From", "To", "Date"],
                }
                meta_spec, valid_params, valid_body = validate_call("gmail", "read", "users.messages.get", meta_params, {})
                detail = workspace_service._send(
                    user_id, "gmail", "users.messages.get", meta_spec, valid_params, valid_body,
                    account_id=account_id, force_rest=True if force_rest else False,
                )
                if isinstance(detail, dict):
                    item = enrich_message_dict(detail)
                    enriched_msgs.append({
                        "id": item.get("id", m["id"]),
                        "threadId": item.get("threadId", m.get("threadId", "")),
                        "subject": item.get("subject", "(Không có tiêu đề)"),
                        "from": item.get("from", ""),
                        "to": item.get("to", ""),
                        "date": item.get("date", ""),
                        "snippet": item.get("snippet", ""),
                        "labelIds": item.get("labelIds", []),
                        "is_unread": item.get("is_unread", False),
                    })
                else:
                    enriched_msgs.append(m)
            except Exception:
                enriched_msgs.append(m)
        return {**data, "messages": enriched_msgs}

    if method == "users.drafts.list" and isinstance(data.get("drafts"), list):
        raw_drafts = data["drafts"]
        if not raw_drafts or any(isinstance(d, dict) and "subject" in d for d in raw_drafts[:3]):
            return data
        enriched_drafts: list[dict[str, Any]] = []
        for idx, d in enumerate(raw_drafts):
            if not isinstance(d, dict) or not d.get("id") or idx >= _MAX_ENRICH_LIST_ITEMS:
                enriched_drafts.append(d)
                continue
            try:
                draft_params = {"userId": "me", "id": d["id"], "format": "metadata"}
                draft_spec, valid_params, valid_body = validate_call("gmail", "read", "users.drafts.get", draft_params, {})
                detail = workspace_service._send(
                    user_id, "gmail", "users.drafts.get", draft_spec, valid_params, valid_body,
                    account_id=account_id, force_rest=True if force_rest else False,
                )
                if isinstance(detail, dict) and isinstance(detail.get("message"), dict):
                    msg = enrich_message_dict(detail["message"])
                    enriched_drafts.append({
                        "id": d["id"],
                        "message": {
                            "id": msg.get("id", ""),
                            "threadId": msg.get("threadId", ""),
                            "snippet": msg.get("snippet", ""),
                        },
                        "subject": msg.get("subject", "(Không có tiêu đề)"),
                        "to": msg.get("to", ""),
                        "date": msg.get("date", ""),
                        "snippet": msg.get("snippet", ""),
                    })
                else:
                    enriched_drafts.append(d)
            except Exception:
                enriched_drafts.append(d)
        return {**data, "drafts": enriched_drafts}

    return data

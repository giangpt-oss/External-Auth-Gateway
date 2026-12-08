"""Unit tests for Gmail request normalization and read response enrichment."""
import base64
from unittest.mock import Mock

from app.workspace.gmail_enrichment import (
    enrich_gmail_read_result,
    enrich_message_dict,
    normalize_gmail_request,
)


def _b64(text: str) -> str:
    return base64.urlsafe_b64encode(text.encode("utf-8")).decode("ascii").rstrip("=")


def test_normalize_gmail_request_defaults_and_placements():
    params, body = normalize_gmail_request("users.messages.list", {"q": "is:unread"}, {})
    assert params == {"q": "is:unread", "userId": "me"}

    params, body = normalize_gmail_request("users.drafts.send", {"id": "r123"}, {})
    assert params == {"userId": "me"}
    assert body == {"id": "r123"}

    params, body = normalize_gmail_request("users.drafts.create", {}, {"threadId": "t99", "message": {"raw": "abc"}})
    assert params == {"userId": "me"}
    assert body == {"message": {"raw": "abc", "threadId": "t99"}}


def test_enrich_message_dict_decodes_headers_body_and_attachments():
    msg = {
        "id": "m1",
        "threadId": "t1",
        "labelIds": ["INBOX", "UNREAD"],
        "snippet": "Xin chào",
        "payload": {
            "headers": [
                {"name": "Subject", "value": "Báo giá thiết bị"},
                {"name": "From", "value": "Minh <minh@hopita.vn>"},
                {"name": "To", "value": "giang@hopita.vn"},
                {"name": "Date", "value": "Mon, 7 Dec 2026 08:00:00 +0700"},
                {"name": "Message-ID", "value": "<msg-1@hopita.vn>"},
            ],
            "parts": [
                {"mimeType": "text/plain", "body": {"data": _b64("Chào anh Giang, gửi anh báo giá.")}},
                {"mimeType": "application/pdf", "filename": "baogia.pdf", "body": {"attachmentId": "att-1", "size": 2048}},
            ],
        },
    }
    enriched = enrich_message_dict(msg)
    assert enriched["subject"] == "Báo giá thiết bị"
    assert enriched["from"] == "Minh <minh@hopita.vn>"
    assert enriched["body_text"] == "Chào anh Giang, gửi anh báo giá."
    assert enriched["is_unread"] is True
    assert enriched["attachments"] == [{"filename": "baogia.pdf", "mimeType": "application/pdf", "attachmentId": "att-1", "size": 2048}]


def test_enrich_message_dict_strips_html_when_no_plain_part():
    msg = {
        "id": "m2",
        "labelIds": ["INBOX"],
        "payload": {
            "headers": [{"name": "Subject", "value": "HTML mail"}],
            "mimeType": "text/html",
            "body": {"data": _b64("<div><p>Xin chào <b>Giang</b></p><script>alert(1)</script></div>")},
        },
    }
    enriched = enrich_message_dict(msg)
    assert enriched["body_text"] == "Xin chào Giang"
    assert enriched["is_unread"] is False


def test_enrich_gmail_messages_list_fetches_metadata():
    svc = Mock()
    svc._send.return_value = {
        "id": "m1",
        "threadId": "t1",
        "labelIds": ["INBOX", "UNREAD"],
        "snippet": "Nội dung ngắn",
        "payload": {
            "headers": [
                {"name": "Subject", "value": "Họp sáng thứ 2"},
                {"name": "From", "value": "sếp@hopita.vn"},
                {"name": "Date", "value": "Mon, 7 Dec 2026 07:30:00 +0700"},
            ]
        },
    }
    out = enrich_gmail_read_result(svc, 2, "users.messages.list", {"messages": [{"id": "m1", "threadId": "t1"}]})
    assert out["messages"][0]["subject"] == "Họp sáng thứ 2"
    assert out["messages"][0]["from"] == "sếp@hopita.vn"
    assert out["messages"][0]["is_unread"] is True

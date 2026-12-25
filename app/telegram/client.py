import json
import logging
import re
from typing import Any

import httpx

from app.telegram.text import plain_text

_logger = logging.getLogger(__name__)
CONFIRMATION_ID = r"c_[0-9a-f]{8}"


class TelegramError(Exception):
    pass


class TelegramDeliveryUnknownError(TelegramError):
    pass


class BotBlockedError(TelegramError):
    pass


class RateLimitError(TelegramError):
    def __init__(self, message: str, retry_after: int = 5):
        super().__init__(message)
        self.retry_after = retry_after


def normalize_agent_response(payload: Any) -> dict[str, Any]:
    """Validate the delivery contract without accepting paths or remote file URLs."""
    if isinstance(payload, list):
        payload = {"messages": payload}
    if not isinstance(payload, dict):
        raise ValueError("AI response must be an object or a legacy message list")
    messages = payload.get("messages", [])
    attachments = payload.get("attachments", [])
    if not isinstance(messages, list) or not all(isinstance(m, str) for m in messages):
        raise ValueError("AI response messages must be a list of strings")
    if not isinstance(attachments, list) or len(attachments) > 10:
        raise ValueError("AI response attachments must be a list of at most 10 artifacts")
    normalized = []
    for attachment in attachments:
        if not isinstance(attachment, dict):
            raise ValueError("Invalid attachment descriptor")
        artifact_id = attachment.get("artifact_id")
        if not isinstance(artifact_id, str) or not artifact_id or len(artifact_id) > 128:
            raise ValueError("Attachment requires an internal artifact_id")
        if set(attachment) - {"artifact_id", "filename", "content_type"}:
            raise ValueError("Attachment accepts only an internal artifact reference")
        normalized.append({"artifact_id": artifact_id})
    buttons = payload.get("confirmation_buttons", {})
    message_indices = {str(index) for index in range(len(messages))}
    if not isinstance(buttons, dict) or any(
        index not in message_indices
        or not isinstance(cid, str) or not re.fullmatch(CONFIRMATION_ID, cid)
        for index, cid in buttons.items()
    ):
        raise ValueError("Invalid confirmation button descriptor")
    labels = payload.get('confirmation_labels') or {}
    if not isinstance(labels, dict) or any(
        str(index) not in buttons or pair not in (
            ['Tạo báo giá này', 'Huỷ tạo báo giá'],
            ['Thêm', 'Chỉnh sửa'],
            ['Thêm', 'Chỉnh sửa', 'Hủy'],
            ['Thêm', 'Chỉnh sửa', '🗑️ Hủy'],
            ['Tạo báo giá', 'Chỉnh sửa', 'Hủy'],
            ['Tạo báo giá cho thuê', 'Chỉnh sửa', 'Hủy'],
            ['Thêm', 'Hủy'],
            ['Đạt', 'Hủy'],
            ['Mất', 'Hủy'],
            ['Xác nhận', 'Hủy'],
            ['Tạo báo giá cho thuê', 'Hủy'],
        )
        for index, pair in labels.items()
    ):
        raise ValueError('Invalid confirmation labels')
    inline = payload.get('inline_buttons') or {}
    def _valid_inline_button(btn: Any) -> bool:
        if not isinstance(btn, dict):
            return False
        txt = btn.get('text')
        cb = str(btn.get('callback_data') or '')
        if txt in ('Bỏ qua', 'Bỏ qua mục này') and re.fullmatch(r'qskip:[0-9a-f]{24}', cb):
            return True
        if txt == 'Kiểm tra & hoàn tất duyệt' and re.fullmatch(r'qgrant:[0-9a-f]{24}', cb):
            return True
        if txt == 'Áp dụng 0 đồng' and re.fullmatch(r'qzok:[0-9a-f]{24}', cb):
            return True
        if txt == 'Nhập lại giá' and re.fullmatch(r'qzno:[0-9a-f]{24}', cb):
            return True
        if txt == 'Báo giá mới' and re.fullmatch(r'crmq:[0-9a-f]{24}', cb):
            return True
        if txt == 'Cho thuê mới' and re.fullmatch(r'crmr:[0-9a-f]{24}', cb):
            return True
        if txt == 'Đạt' and re.fullmatch(r'crmw:[0-9a-f]{24}', cb):
            return True
        if txt == 'Mất' and re.fullmatch(r'crml:[0-9a-f]{24}', cb):
            return True
        if txt == 'Mở trên Odoo' and isinstance(btn.get('url'), str) and btn['url'].startswith(('https://', 'http://')):
            return True
        return False

    if not isinstance(inline, dict) or any(
        str(index) not in message_indices
        or not isinstance(rows, list) or not (1 <= len(rows) <= 3)
        or any(not isinstance(r, list) or not (1 <= len(r) <= 2) or not all(_valid_inline_button(btn) for btn in r) for r in rows)
        for index, rows in inline.items()
    ):
        raise ValueError('Invalid inline button descriptor')
    raw_option_buttons = payload.get("option_buttons", {})
    option_buttons: dict[str, list[str]] = {}
    if isinstance(raw_option_buttons, dict):
        for index, opts in raw_option_buttons.items():
            idx_key = str(index)
            if idx_key in message_indices and isinstance(opts, list):
                cleaned_opts = [str(o).strip() for o in opts if str(o).strip()][:4]
                if cleaned_opts:
                    option_buttons[idx_key] = cleaned_opts
    return {
        "messages": [plain_text(message) for message in messages],
        "attachments": normalized,
        "confirmation_buttons": buttons,
        **({'confirmation_labels': labels} if labels else {}),
        **({'inline_buttons': inline} if inline else {}),
        **({"option_buttons": option_buttons} if option_buttons else {}),
    }


def agent_delivery_chunks(delivery, split_text):
    chunks = []
    option_map = delivery.get("option_buttons") or {}
    inline_map = delivery.get('inline_buttons') or {}
    label_map = delivery.get('confirmation_labels') or {}
    for index, message in enumerate(delivery["messages"]):
        parts = split_text(message)
        confirmation_id = delivery["confirmation_buttons"].get(str(index))
        options = option_map.get(str(index))
        if parts and confirmation_id:
            chunks.extend(parts[:-1])
            chunks.append({"type": "confirmation", "text": parts[-1], "confirmation_id": confirmation_id,
                           **({'confirmation_labels': label_map[str(index)]} if str(index) in label_map else {})})
        elif parts and str(index) in inline_map:
            chunks.extend(parts[:-1])
            chunks.append({'type': 'inline', 'text': parts[-1], 'inline_keyboard': inline_map[str(index)]})
        elif parts and options:
            chunks.extend(parts[:-1])
            chunks.append({"type": "options", "text": parts[-1], "option_buttons": options})
        else:
            chunks.extend(parts)
    chunks.extend({"type": "document", **item} for item in delivery["attachments"])
    return chunks


def _encode_option_callback(label: str) -> str:
    import hashlib
    return "opt:" + hashlib.sha256(label.encode("utf-8")).hexdigest()[:32]


class TelegramClient:
    API_BASE = "https://api.telegram.org"

    def __init__(self, bot_token: str):
        self.bot_token = bot_token.strip() if bot_token else ""

    def _get_url(self, method: str) -> str:
        return f"{self.API_BASE}/bot{self.bot_token}/{method}"

    def send_message(
        self,
        chat_id: int | str,
        text: str,
        parse_mode: str = "",
        disable_web_page_preview: bool = True,
        confirmation_id: str | None = None,
        confirmation_labels: list[str] | None = None,
        preserve_text: bool = False,
        reply_markup: dict[str, Any] | None = None,
        option_buttons: list[str] | None = None,
        inline_keyboard: list[list[dict[str, str]]] | None = None,
    ) -> dict[str, Any]:
        if not self.bot_token:
            _logger.warning("Telegram Bot Token is not configured. Skipping send_message.")
            return {}

        # Retain parse_mode in the signature for old callers; all transport text is plain.
        url = self._get_url("sendMessage")
        payload = {
            "chat_id": chat_id,
            "text": text if preserve_text else plain_text(text),
            "disable_web_page_preview": disable_web_page_preview,
        }
        if inline_keyboard:
            payload["reply_markup"] = {"inline_keyboard": inline_keyboard}
        elif confirmation_id:
            labels = confirmation_labels or ['Xác nhận', 'Từ chối']
            if len(labels) == 3:
                payload["reply_markup"] = {"inline_keyboard": [
                    [
                        {"text": labels[0], "callback_data": f"confirm:{confirmation_id}"},
                        {"text": labels[1], "callback_data": f"edit:{confirmation_id}"},
                    ],
                    [
                        {"text": labels[2], "callback_data": f"cancel:{confirmation_id}"},
                    ],
                ]}
            else:
                payload["reply_markup"] = {"inline_keyboard": [[
                    {"text": labels[0], "callback_data": f"confirm:{confirmation_id}"},
                    {"text": labels[1], "callback_data": f"cancel:{confirmation_id}"},
                ]]}
        elif reply_markup is not None:
            payload["reply_markup"] = reply_markup
        elif option_buttons:
            rows = [
                [{"text": opt, "callback_data": _encode_option_callback(opt)}]
                for opt in option_buttons[:4]
                if opt
            ]
            if rows:
                payload["reply_markup"] = {"inline_keyboard": rows}

        try:
            resp = httpx.post(url, json=payload, timeout=15.0)
            try:
                data = resp.json()
            except ValueError as exc:
                raise TelegramDeliveryUnknownError("Telegram returned an unreadable message result") from exc
            if not isinstance(data, dict):
                raise TelegramDeliveryUnknownError("Telegram returned an invalid message result")

            if resp.status_code == 403:
                raise BotBlockedError(
                    f"Bot was blocked by user {chat_id}: {data.get('description')}"
                )
            if resp.status_code == 429:
                retry_after = data.get("parameters", {}).get("retry_after", 5)
                raise RateLimitError(
                    f"Telegram rate limited: {data.get('description')}", retry_after=retry_after
                )

            if not data.get("ok"):
                raise TelegramError(
                    f"Telegram API Error: {data.get('description', 'Unknown error')}"
                )

            result = data.get("result")
            if not isinstance(result, dict) or not result.get("message_id"):
                raise TelegramDeliveryUnknownError("Telegram message lacks a confirmed identifier")
            return result
        except httpx.TransportError as e:
            raise TelegramDeliveryUnknownError(f"Network error connecting to Telegram: {e}") from e

    def download_file(self, file_id: str, *, max_bytes: int = 10 * 1024 * 1024) -> tuple[bytes, str]:
        """Fetch and download a Telegram document safely within size bounds."""
        if not self.bot_token:
            raise TelegramError("Telegram Bot Token is not configured")
        if not isinstance(file_id, str) or not file_id.strip():
            raise TelegramError("Missing Telegram file_id")
        try:
            meta_resp = httpx.get(
                self._get_url("getFile"),
                params={"file_id": file_id.strip()},
                timeout=15.0,
            )
            meta_data = meta_resp.json()
        except (httpx.HTTPError, ValueError) as exc:
            raise TelegramError(f"Could not inspect Telegram file: {exc}") from exc
        if not isinstance(meta_data, dict) or not meta_data.get("ok"):
            desc = meta_data.get("description") if isinstance(meta_data, dict) else "Unknown error"
            raise TelegramError(f"Telegram getFile rejected: {desc}")
        result = meta_data.get("result") or {}
        file_path = str(result.get("file_path") or "").strip().lstrip("/")
        if not file_path or ".." in file_path.split("/"):
            raise TelegramError("Invalid Telegram file_path")
        file_size = result.get("file_size")
        if isinstance(file_size, int) and file_size > max_bytes:
            raise TelegramError("Telegram file exceeds maximum allowed size")
        file_url = f"{self.API_BASE}/file/bot{self.bot_token}/{file_path}"
        try:
            with httpx.stream("GET", file_url, timeout=30.0) as dl_resp:
                if dl_resp.status_code != 200:
                    raise TelegramError(f"Telegram file download failed ({dl_resp.status_code})")
                chunks: list[bytes] = []
                total = 0
                for chunk in dl_resp.iter_bytes():
                    total += len(chunk)
                    if total > max_bytes:
                        raise TelegramError("Telegram file exceeds maximum allowed size")
                    chunks.append(chunk)
                return b"".join(chunks), file_path
        except httpx.HTTPError as exc:
            raise TelegramError(f"Network error downloading Telegram file: {exc}") from exc

    def answer_callback_query(self, callback_id: str, text: str | None = None) -> None:
        payload = {"callback_query_id": callback_id}
        if text:
            payload["text"] = text
        self._update_callback_ui("answerCallbackQuery", payload)

    def clear_inline_keyboard(self, chat_id: int, message_id: int) -> None:
        self._update_callback_ui("editMessageReplyMarkup", {
            "chat_id": chat_id, "message_id": message_id, "reply_markup": {"inline_keyboard": []},
        })

    def _update_callback_ui(self, method: str, payload: dict) -> None:
        if self.bot_token:
            try:
                response = httpx.post(self._get_url(method), json=payload, timeout=3.0)
                result = response.json()
                if not response.is_success or not isinstance(result, dict) or not result.get("ok"):
                    _logger.debug("Telegram rejected %s", method)
            except (httpx.HTTPError, ValueError):
                _logger.debug("Telegram callback UI update failed for %s", method)

    def send_document(
        self,
        chat_id: int | str,
        filename: str,
        content: bytes,
        caption: str = "",
        content_type: str = "application/octet-stream",
        reply_markup: dict[str, Any] | None = None,
        inline_keyboard: list[list[dict[str, str]]] | None = None,
    ) -> dict[str, Any]:
        """Upload trusted artifact bytes; never ask Telegram to fetch a URL or path."""
        if not self.bot_token:
            raise TelegramError("Telegram Bot Token is not configured")
        if not isinstance(content, bytes) or not content or len(content) > 49 * 1024 * 1024:
            raise TelegramError("Document must contain between 1 byte and 49 MiB")
        safe_name = filename.replace("\\", "/").split("/")[-1]
        safe_name = "".join(ch for ch in safe_name if ch.isprintable())[:200] or "report.xlsx"
        form_data = {"chat_id": str(chat_id), "caption": plain_text(caption)[:1024]}
        if reply_markup is not None:
            form_data["reply_markup"] = json.dumps(reply_markup, ensure_ascii=False)
        elif inline_keyboard:
            form_data["reply_markup"] = json.dumps({"inline_keyboard": inline_keyboard}, ensure_ascii=False)
        try:
            response = httpx.post(
                self._get_url("sendDocument"),
                data=form_data,
                files={"document": (safe_name, content, content_type)},
                timeout=30.0,
            )
            try:
                data = response.json()
            except ValueError as exc:
                raise TelegramDeliveryUnknownError("Telegram returned an unreadable upload result") from exc
            if not isinstance(data, dict):
                raise TelegramDeliveryUnknownError("Telegram returned an invalid upload result")
            if response.status_code == 403:
                raise BotBlockedError("Bot was blocked during document delivery")
            if response.status_code == 429:
                raise RateLimitError(
                    "Telegram rate limited document delivery",
                    retry_after=data.get("parameters", {}).get("retry_after", 5),
                )
            if not data.get("ok"):
                raise TelegramError(f"Telegram document delivery rejected: {data.get('description', 'Unknown error')}")
            result = data.get("result")
            if not isinstance(result, dict) or not result.get("message_id"):
                raise TelegramDeliveryUnknownError("Telegram upload lacks a confirmed message identifier")
            return result
        except httpx.TransportError as exc:
            raise TelegramDeliveryUnknownError("Network error during document delivery") from exc

    def send_chat_action(
        self,
        chat_id: int | str,
        action: str = "typing",
    ) -> bool:
        if not self.bot_token:
            return False
        url = self._get_url("sendChatAction")
        payload = {"chat_id": chat_id, "action": action}
        try:
            resp = httpx.post(url, json=payload, timeout=5.0)
            data = resp.json()
            return bool(data.get("ok"))
        except Exception as e:
            _logger.debug("Failed to sendChatAction %s to chat %s: %s", action, chat_id, e)
            return False

    def edit_message_text(
        self,
        chat_id: int | str,
        message_id: int,
        text: str,
        disable_web_page_preview: bool = True,
        confirmation_id: str | None = None,
        confirmation_labels: list[str] | None = None,
        inline_keyboard: list[list[dict[str, str]]] | None = None,
        option_buttons: list[str] | None = None,
    ) -> bool:
        if not self.bot_token:
            return False
        url = self._get_url("editMessageText")
        payload = {
            "chat_id": chat_id,
            "message_id": message_id,
            "text": plain_text(text),
            "disable_web_page_preview": disable_web_page_preview,
        }
        if confirmation_id:
            labels = confirmation_labels or ['Xác nhận', 'Từ chối']
            if len(labels) == 3:
                payload['reply_markup'] = {'inline_keyboard': [
                    [
                        {'text': labels[0], 'callback_data': f'confirm:{confirmation_id}'},
                        {'text': labels[1], 'callback_data': f'edit:{confirmation_id}'},
                    ],
                    [
                        {'text': labels[2], 'callback_data': f'cancel:{confirmation_id}'},
                    ],
                ]}
            else:
                payload['reply_markup'] = {'inline_keyboard': [[
                    {'text': labels[0], 'callback_data': f'confirm:{confirmation_id}'},
                    {'text': labels[1], 'callback_data': f'cancel:{confirmation_id}'},
                ]]}
        elif inline_keyboard:
            payload['reply_markup'] = {'inline_keyboard': inline_keyboard}
        elif option_buttons:
            payload['reply_markup'] = {'inline_keyboard': [[
                {'text': opt, 'callback_data': _encode_option_callback(opt)}]
                for opt in option_buttons[:4] if opt]}
        try:
            resp = httpx.post(url, json=payload, timeout=5.0)
        except httpx.TransportError as exc:
            raise TelegramDeliveryUnknownError("Telegram editMessageText result is unknown") from exc
        try:
            data = resp.json()
        except ValueError as exc:
            raise TelegramDeliveryUnknownError("Telegram editMessageText returned unreadable JSON") from exc
        if not isinstance(data, dict):
            raise TelegramDeliveryUnknownError("Telegram editMessageText returned invalid JSON")
        if data.get("ok") or data.get('description') == 'Bad Request: message is not modified':
            return True
        if resp.status_code >= 500:
            raise TelegramDeliveryUnknownError(f"Telegram editMessageText HTTP {resp.status_code} result is unknown")
        _logger.warning("Telegram editMessageText rejected: HTTP %s, %s",
                        resp.status_code, str(data.get('description') or 'unknown error')[:160])
        return False

    def delete_message(
        self,
        chat_id: int | str,
        message_id: int,
    ) -> bool:
        if not self.bot_token:
            return False
        url = self._get_url("deleteMessage")
        payload = {"chat_id": chat_id, "message_id": message_id}
        try:
            resp = httpx.post(url, json=payload, timeout=5.0)
            data = resp.json()
            return bool(data.get("ok"))
        except Exception as e:
            _logger.debug("Failed to deleteMessage %s/%s: %s", chat_id, message_id, e)
            return False


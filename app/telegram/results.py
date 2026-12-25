"""Only a server-recorded delivery may authorize a Telegram callback."""
import json
import time

from app.models import TelegramConnection, TelegramResult
from app.telegram.client import _encode_option_callback


def remember(sf, chat_id, binding, request_id, sent, chunk):
    message_id = sent.get("message_id") if isinstance(sent, dict) else None
    if type(message_id) is not int or not binding:
        return
    buttons = {}
    if isinstance(chunk, dict):
        if cid := chunk.get("confirmation_id"):
            verbs = ("confirm", "edit", "cancel") if len(chunk.get("confirmation_labels") or []) == 3 else ("confirm", "cancel")
            buttons = {f"{verb}:{cid}": cid for verb in verbs}
        for label in chunk.get("option_buttons", []):
            buttons[_encode_option_callback(label)] = label
        for row in chunk.get("inline_keyboard", []):
            for button in row:
                if isinstance(button, dict) and (data := button.get("callback_data")):
                    buttons[data] = data.partition(":")[2]
    now = int(time.time())
    with sf() as db:
        db.query(TelegramResult).filter(TelegramResult.expires <= now).delete()
        existing = db.get(TelegramResult, (chat_id, message_id))
        if existing is not None:
            existing.binding_id = binding
            existing.request_id = request_id
            existing.choices = json.dumps(buttons)
            existing.expires = now + 86400
        else:
            db.add(TelegramResult(chat_id=chat_id, message_id=message_id, binding_id=binding,
                request_id=request_id, choices=json.dumps(buttons), expires=now + 86400))
        db.commit()


def attach_source(sf, req, update):
    if event := update.get("_verified_event"):
        req["verified_event"] = event
    if mid := req.get("reply_to_message_id"):
        with sf() as db:
            row = db.get(TelegramResult, (req["chat_id"], mid))
            if row and row.binding_id == req["telegram_binding_id"] and row.expires > time.time():
                req["reply_to_result_key"] = row.request_id


def resolve(sf, chat_id, mid, data):
    with sf() as db:
        row = db.get(TelegramResult, (chat_id, mid))
        if not row or row.expires <= time.time():
            return None
        conn = db.query(TelegramConnection).filter_by(private_chat_id=chat_id,
            telegram_user_id=chat_id, binding_id=row.binding_id, status="connected").first()
        target = json.loads(row.choices).get(data)
        if not conn or not target:
            return None
        if data.startswith(("opt:", "qskip:", "qzok:", "qzno:")) and db.query(TelegramResult).filter(
            TelegramResult.chat_id == chat_id, TelegramResult.binding_id == row.binding_id,
            TelegramResult.message_id > mid, TelegramResult.request_id != row.request_id,
        ).first():
            return None
        if data.startswith(("pedit:", "pappr:", "pgrant:", "pfeed:", "prej:")):
            from app.business.models import PurchaseApprovalToken
            token = db.get(PurchaseApprovalToken, target)
            role = "requester" if data.startswith(("pedit:", "pappr:")) else "approver"
            if not (token and token.active and token.role == role and token.chat_id == chat_id
                    and token.user_id == conn.user_id and token.telegram_binding_id == row.binding_id):
                return None
        return dict(binding_id=row.binding_id, source_request_id=row.request_id,
                    target=target, expires_at=row.expires)

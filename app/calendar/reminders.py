import hashlib
import html
import logging
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import urlparse
from zoneinfo import ZoneInfo

from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import sessionmaker

from app.models import CalendarPair, OdooCredential, Outbox, TelegramConnection, User
from app.odoo.client import OdooClient
from app.security import decrypt_secret, ensure_utc
from app.telegram.client import BotBlockedError, RateLimitError, TelegramClient

_logger = logging.getLogger(__name__)
OUTBOX_SENDING_LEASE_SECONDS = 120


def _normalize_odoo_origin(url: str) -> str:
    parsed = urlparse(url)
    if parsed.scheme and parsed.netloc:
        return f"{parsed.scheme.lower()}://{parsed.netloc.lower()}"
    return url.rstrip("/")


def _client_matches_user(odoo_client: Any, user: User) -> bool:
    client_url = getattr(odoo_client, "url", None)
    client_db = getattr(odoo_client, "db", None)
    if not isinstance(client_url, str) or not isinstance(client_db, str):
        return True
    if not client_url or not client_db:
        return True
    if user.tenant and _normalize_odoo_origin(user.tenant) != _normalize_odoo_origin(client_url):
        return False
    if user.database and user.database != client_db:
        return False
    return True


def enqueue_approval_notice(
    session_factory: sessionmaker,
    *,
    user_id: int,
    event_key: str,
    payload: str,
    binding_id: str | None = None,
    now_utc: datetime | None = None,
) -> bool:
    """Enqueue a durable approval notification with unique event_key deduplication."""
    now = ensure_utc(now_utc or datetime.now(UTC))
    dedup_key = f"approval:{event_key}"
    with session_factory() as db:
        if db.query(Outbox).filter_by(dedup_key=dedup_key).first():
            return False
        db.add(Outbox(
            user_id=user_id,
            dedup_key=dedup_key,
            message_type="approval_notice",
            binding_id=binding_id,
            payload=payload,
            status="pending",
            attempts=0,
            next_attempt_at=now,
        ))
        try:
            db.commit()
            return True
        except IntegrityError:
            db.rollback()
            return False


class ReminderService:
    def __init__(
        self,
        session_factory: sessionmaker,
        telegram_client: TelegramClient,
        encryption_key: str,
        odoo_client: OdooClient | None = None,
        odoo_base_url: str = "",
    ):
        self.session_factory = session_factory
        self.telegram_client = telegram_client
        self.encryption_key = encryption_key
        self.odoo_client = odoo_client
        self.odoo_base_url = odoo_base_url.rstrip("/")

    def enqueue_due(
        self,
        now_utc: datetime,
        mock_odoo_events: dict[int, dict[str, Any]] | None = None,
    ) -> int:
        now_utc = ensure_utc(now_utc)
        fifteen_mins_ahead = now_utc + timedelta(minutes=15)
        enqueued_count = 0

        with self.session_factory() as db:
            active_pairs = db.query(CalendarPair).filter(CalendarPair.status == "synced").all()
            seen_keys: set[str] = set()
            skipped_tenant_users: set[int] = set()

            for pair in active_pairs:
                user = db.query(User).filter_by(id=pair.user_id, active=True).first()
                if not user:
                    continue

                # Get event data
                event_data = None
                if mock_odoo_events and pair.odoo_event_id in mock_odoo_events:
                    event_data = mock_odoo_events[pair.odoo_event_id]
                elif self.odoo_client:
                    if not _client_matches_user(self.odoo_client, user):
                        if user.id not in skipped_tenant_users:
                            skipped_tenant_users.add(user.id)
                            _logger.debug(
                                "Skipping calendar reminder read for user %s: tenant/db mismatch with reminder Odoo client",
                                user.id,
                            )
                        continue
                    cred = db.query(OdooCredential).filter_by(user_id=user.id).first()
                    if cred and cred.encrypted_secret:
                        secret = decrypt_secret(cred.encrypted_secret, self.encryption_key)
                        try:
                            recs = self.odoo_client.execute(
                                user.odoo_uid,
                                secret,
                                "calendar.event",
                                "read",
                                [[pair.odoo_event_id]],
                                {"fields": ["id", "name", "start", "stop", "allday", "location"]},
                            )
                            if recs:
                                event_data = recs[0]
                        except Exception as e:
                            _logger.warning(f"Failed to read Odoo event {pair.odoo_event_id}: {e}")

                if not event_data:
                    continue

                # Skip all-day events
                if event_data.get("allday", False):
                    continue

                start_str = event_data.get("start", "")
                if not start_str:
                    continue

                try:
                    start_naive = datetime.strptime(start_str, "%Y-%m-%d %H:%M:%S")
                    start_dt_utc = start_naive.replace(tzinfo=UTC)
                except ValueError:
                    continue

                # Condition: now_utc <= start_dt_utc <= fifteen_mins_ahead
                if now_utc <= start_dt_utc <= fifteen_mins_ahead:
                    norm_title = " ".join((event_data.get("name") or "Cuộc họp").casefold().split())
                    title_sig = hashlib.sha256(norm_title.encode("utf-8")).hexdigest()[:12]
                    dedup_key = (
                        f"reminder_{user.id}_{title_sig}_{start_dt_utc.strftime('%Y%m%d%H%M')}"
                    )
                    if dedup_key in seen_keys:
                        continue
                    seen_keys.add(dedup_key)
                    existing_out = db.query(Outbox).filter_by(dedup_key=dedup_key).first()
                    if existing_out:
                        continue

                    # Format message using user's timezone
                    tz_name = user.tz or "Asia/Bangkok"
                    try:
                        user_tz = ZoneInfo(tz_name)
                    except Exception:
                        user_tz = ZoneInfo("Asia/Bangkok")

                    local_start = start_dt_utc.astimezone(user_tz)
                    meeting_name = html.escape(event_data.get("name") or "Cuộc họp")
                    location = html.escape(event_data.get("location") or "Trực tuyến / Chưa ghi")
                    odoo_link = f"{self.odoo_base_url}/web#id={pair.odoo_event_id}&model=calendar.event&view_type=form"

                    msg_text = (
                        f"⏰ <b>NHẮC HỌP (còn 15 phút):</b>\n\n"
                        f"📌 <b>{meeting_name}</b>\n"
                        f"🕒 Giờ: <b>{local_start.strftime('%H:%M, ngày %d/%m/%Y')}</b> ({tz_name})\n"
                        f"📍 Địa điểm: <b>{location}</b>\n"
                        f"🔗 <a href=\"{odoo_link}\">Xem chi tiết trên Odoo</a>"
                    )

                    outbox_item = Outbox(
                        user_id=user.id,
                        dedup_key=dedup_key,
                        message_type="reminder",
                        payload=msg_text,
                        status="pending",
                        next_attempt_at=now_utc,
                    )
                    db.add(outbox_item)
                    enqueued_count += 1

            if enqueued_count > 0:
                db.commit()

        return enqueued_count

    def deliver_due(self, now_utc: datetime) -> int:
        now_utc = ensure_utc(now_utc)
        delivered_count = 0
        stale_cutoff = now_utc - timedelta(seconds=OUTBOX_SENDING_LEASE_SECONDS)

        with self.session_factory() as db:
            # 1. Sweep crashed/stale in-flight 'sending' rows to 'delivery_unknown' (never blindly resend).
            db.query(Outbox).filter(
                Outbox.status == "sending",
                Outbox.updated_at <= stale_cutoff,
            ).update({"status": "delivery_unknown", "updated_at": now_utc}, synchronize_session=False)
            db.commit()

            candidate_ids = [
                row[0]
                for row in db.query(Outbox.id)
                .filter(
                    Outbox.status == "pending",
                    Outbox.next_attempt_at <= now_utc,
                )
                .order_by(Outbox.next_attempt_at.asc(), Outbox.id.asc())
                .limit(50)
                .all()
            ]

        for item_id in candidate_ids:
            # 2. Conditional UPDATE claim so at most one worker ever sends a given outbox row.
            with self.session_factory() as db:
                claimed = (
                    db.query(Outbox)
                    .filter(Outbox.id == item_id, Outbox.status == "pending")
                    .update({"status": "sending", "updated_at": now_utc}, synchronize_session=False)
                )
                db.commit()
                if not claimed:
                    continue
                item = db.get(Outbox, item_id)
                if not item:
                    continue
                # 3. Re-verify recipient Telegram connection & binding right before delivery.
                conn = (
                    db.query(TelegramConnection)
                    .filter_by(user_id=item.user_id, status="connected")
                    .first()
                )
                if not conn or not conn.private_chat_id or (item.binding_id and conn.binding_id != item.binding_id):
                    item.status = "failed"
                    item.updated_at = now_utc
                    db.commit()
                    continue
                chat_id = conn.private_chat_id
                payload_text = item.payload
                user_id = item.user_id

            # 4. Dispatch outside DB lock; handle outcomes strictly without blind retries.
            try:
                self.telegram_client.send_message(
                    chat_id=chat_id,
                    text=payload_text,
                )
                with self.session_factory() as db:
                    db.query(Outbox).filter(Outbox.id == item_id, Outbox.status == "sending").update(
                        {"status": "sent", "updated_at": now_utc}, synchronize_session=False
                    )
                    db.commit()
                delivered_count += 1
            except BotBlockedError:
                _logger.warning(f"Bot blocked by user {user_id}. Marking connection blocked.")
                with self.session_factory() as db:
                    db.query(TelegramConnection).filter_by(user_id=user_id).update(
                        {"status": "blocked"}, synchronize_session=False
                    )
                    db.query(Outbox).filter(Outbox.id == item_id, Outbox.status == "sending").update(
                        {"status": "failed", "updated_at": now_utc}, synchronize_session=False
                    )
                    db.commit()
            except RateLimitError as e:
                with self.session_factory() as db:
                    row = db.get(Outbox, item_id)
                    if row and row.status == "sending":
                        row.status = "pending"
                        row.attempts += 1
                        row.next_attempt_at = now_utc + timedelta(seconds=e.retry_after)
                        row.updated_at = now_utc
                        db.commit()
            except Exception as e:
                _logger.error(f"Error sending outbox item {item_id}: {e}")
                with self.session_factory() as db:
                    row = db.get(Outbox, item_id)
                    if row and row.status == "sending":
                        row.attempts += 1
                        row.status = "delivery_unknown"
                        row.updated_at = now_utc
                        db.commit()

        return delivered_count

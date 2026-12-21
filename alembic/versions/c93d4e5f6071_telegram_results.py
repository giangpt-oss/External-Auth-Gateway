"""Correlate Telegram replies and buttons with actual deliveries."""
from alembic import op
from app.models import TelegramResult

revision = "c93d4e5f6071"
down_revision = "b92c3d4e5f61"


def upgrade():
    TelegramResult.__table__.create(op.get_bind(), checkfirst=True)


def downgrade():
    TelegramResult.__table__.drop(op.get_bind(), checkfirst=True)

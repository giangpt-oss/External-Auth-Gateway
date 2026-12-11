"""Persistent baselines and delivery receipts for Odoo quotation events."""

from alembic import op
import sqlalchemy as sa

revision = 'a91b2c3d4e50'
down_revision = 'f74b1c2d3e40'
branch_labels = None
depends_on = None


def upgrade():
    op.create_table('quotation_sync_checkpoints',
        sa.Column('key', sa.String(64), primary_key=True),
        sa.Column('tenant', sa.String(500), nullable=False),
        sa.Column('database', sa.String(250), nullable=False),
        sa.Column('user_id', sa.Integer(), nullable=False),
        sa.Column('order_id', sa.Integer(), nullable=False),
        sa.Column('message_cursor', sa.Integer(), nullable=False),
        sa.Column('entry_cursor', sa.Integer(), nullable=False),
        sa.Column('order_version', sa.String(128)),
        sa.Column('snapshot_json', sa.Text()),
        sa.Column('initialized_at', sa.Float(), nullable=False))
    op.create_table('quotation_sync_notices',
        sa.Column('key', sa.String(64), primary_key=True),
        sa.Column('recipient_user_id', sa.Integer(), nullable=False),
        sa.Column('chat_id', sa.BigInteger(), nullable=False),
        sa.Column('tenant', sa.String(500)),
        sa.Column('database', sa.String(250)),
        sa.Column('order_id', sa.Integer()),
        sa.Column('company_id', sa.Integer()),
        sa.Column('text', sa.Text(), nullable=False),
        sa.Column('status', sa.String(24), nullable=False),
        sa.Column('message_id', sa.Integer()),
        sa.Column('attempts', sa.Integer(), nullable=False),
        sa.Column('next_retry_at', sa.Float(), nullable=False),
        sa.Column('created_at', sa.Float(), nullable=False))


def downgrade():
    op.drop_table('quotation_sync_notices')
    op.drop_table('quotation_sync_checkpoints')

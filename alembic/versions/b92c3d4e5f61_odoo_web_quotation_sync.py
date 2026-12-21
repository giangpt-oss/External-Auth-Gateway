"""Keep Odoo entry identity and Telegram inline notice buttons."""

from alembic import op
import sqlalchemy as sa

revision = 'b92c3d4e5f61'
down_revision = 'a91b2c3d4e50'
branch_labels = None
depends_on = None


def upgrade():
    op.add_column('quote_approval_deliveries', sa.Column('odoo_entry_id', sa.Integer()))
    op.add_column('quotation_sync_notices', sa.Column('keyboard_json', sa.Text()))
    op.add_column('quotation_sync_notices', sa.Column('preserve_text', sa.Integer(), nullable=False, server_default='0'))
    op.create_table('quotation_odoo_edit_requests',
        sa.Column('key', sa.String(64), primary_key=True),
        sa.Column('tenant', sa.String(500), nullable=False),
        sa.Column('database', sa.String(250), nullable=False),
        sa.Column('order_id', sa.Integer(), nullable=False),
        sa.Column('company_id', sa.Integer(), nullable=False),
        sa.Column('creator_user_id', sa.Integer(), nullable=False),
        sa.Column('note_id', sa.Integer(), nullable=False),
        sa.Column('author_uid', sa.Integer(), nullable=False),
        sa.Column('order_version', sa.String(128), nullable=False),
        sa.Column('request_ids_json', sa.Text(), nullable=False),
        sa.Column('sale_token', sa.String(32), nullable=False),
        sa.Column('status', sa.String(24), nullable=False),
        sa.Column('created_at', sa.Float(), nullable=False))


def downgrade():
    op.drop_table('quotation_odoo_edit_requests')
    op.drop_column('quotation_sync_notices', 'keyboard_json')
    op.drop_column('quotation_sync_notices', 'preserve_text')
    op.drop_column('quote_approval_deliveries', 'odoo_entry_id')

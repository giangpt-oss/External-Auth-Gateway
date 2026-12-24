"""Persist quotation reconciliation snapshot and status on quotation_record_links."""

from alembic import op
import sqlalchemy as sa

revision = 'c03d4e5f6a72'
down_revision = 'b92c3d4e5f61'
branch_labels = None
depends_on = None


def upgrade():
    op.add_column('quotation_record_links', sa.Column('confirmed_snapshot_json', sa.Text(), nullable=True))
    op.add_column('quotation_record_links', sa.Column('reconciliation_status', sa.String(32), nullable=True))
    op.add_column('quotation_record_links', sa.Column('reconciliation_diff_json', sa.Text(), nullable=True))
    op.add_column('quotation_record_links', sa.Column('reconciliation_actual_json', sa.Text(), nullable=True))
    op.add_column('quotation_record_links', sa.Column('reconciliation_order_version', sa.String(128), nullable=True))
    op.add_column('quotation_record_links', sa.Column('reconciliation_accepted_by', sa.Integer(), nullable=True))
    op.add_column('quotation_record_links', sa.Column('reconciliation_accepted_at', sa.Float(), nullable=True))


def downgrade():
    op.drop_column('quotation_record_links', 'reconciliation_accepted_at')
    op.drop_column('quotation_record_links', 'reconciliation_accepted_by')
    op.drop_column('quotation_record_links', 'reconciliation_order_version')
    op.drop_column('quotation_record_links', 'reconciliation_actual_json')
    op.drop_column('quotation_record_links', 'reconciliation_diff_json')
    op.drop_column('quotation_record_links', 'reconciliation_status')
    op.drop_column('quotation_record_links', 'confirmed_snapshot_json')

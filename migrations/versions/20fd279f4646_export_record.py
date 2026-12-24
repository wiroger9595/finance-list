"""export record

匯出紀錄。需求第 6 節 crm_batch 的地基：編號、內容雜湊、筆數、總金額、
產生時間與人工確認上傳。每一列綁定來源資料的防重還沒有，等 crm_movement。

手寫而非 autogenerate：models.py 裡還有 MT5 兩張表，autogenerate 會把
它們的差異一起寫進來。

Revision ID: 20fd279f4646
Revises: b5e2c8a71f04
Create Date: 2026-12-23
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = '20fd279f4646'
down_revision: Union[str, None] = 'b5e2c8a71f04'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        'export_record',
        sa.Column('id', sa.Integer(), nullable=False),
        sa.Column('code', sa.String(length=32), nullable=False),
        sa.Column('kind', sa.String(length=16), nullable=False),
        sa.Column('source', sa.String(length=32), nullable=False),
        sa.Column('file_format', sa.String(length=8), nullable=False),
        sa.Column('amount_field', sa.String(length=32), nullable=True),
        sa.Column('row_count', sa.Integer(), nullable=False),
        sa.Column('total_micros', sa.BigInteger(), nullable=True),
        sa.Column('content_sha256', sa.String(length=64), nullable=False),
        sa.Column('filters', sa.JSON(), nullable=True),
        sa.Column('status', sa.String(length=16), nullable=False),
        sa.Column('created_at', sa.DateTime(), nullable=False),
        sa.Column('created_by', sa.String(length=64), nullable=False),
        sa.Column('confirmed_at', sa.DateTime(), nullable=True),
        sa.Column('confirmed_by', sa.String(length=64), nullable=True),
        sa.PrimaryKeyConstraint('id'),
        sa.UniqueConstraint('code'),
    )
    op.create_index(op.f('ix_export_record_kind'), 'export_record', ['kind'])
    op.create_index(op.f('ix_export_record_status'), 'export_record', ['status'])
    op.create_index(op.f('ix_export_record_created_at'), 'export_record', ['created_at'])
    op.create_index(
        op.f('ix_export_record_content_sha256'), 'export_record', ['content_sha256']
    )


def downgrade() -> None:
    op.drop_index(op.f('ix_export_record_content_sha256'), table_name='export_record')
    op.drop_index(op.f('ix_export_record_created_at'), table_name='export_record')
    op.drop_index(op.f('ix_export_record_status'), table_name='export_record')
    op.drop_index(op.f('ix_export_record_kind'), table_name='export_record')
    op.drop_table('export_record')

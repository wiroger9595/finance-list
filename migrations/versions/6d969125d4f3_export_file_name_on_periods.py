"""export file name on periods

週表的每一列記下自己出現在哪一份 CRM 檔裡（空的 = 還沒匯出過），
export_record 則記下實際送出去的檔名。

server_default='' 只是為了滿足 SQLite「ADD COLUMN NOT NULL 必須有預設值」
這條規則 —— export_record 目前是空表，而之後每次寫入都會明確給 file_name，
這個預設值不會被用到。models.py 裡刻意不寫這個 default：它屬於 migration
的權宜，不是欄位語意的一部分。

手寫而非 autogenerate：models.py 裡的 MT5 兩張表會被一併寫進來。

Revision ID: 6d969125d4f3
Revises: 20fd279f4646
Create Date: 2026-12-23
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = '6d969125d4f3'
down_revision: Union[str, None] = '20fd279f4646'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column(
        'export_record',
        sa.Column('file_name', sa.String(length=128), nullable=False, server_default=''),
    )
    op.create_index(
        op.f('ix_export_record_file_name'), 'export_record', ['file_name'], unique=True
    )

    op.add_column(
        'bonus_period',
        sa.Column('export_file_name', sa.String(length=128), nullable=True),
    )
    op.create_index(
        op.f('ix_bonus_period_export_file_name'), 'bonus_period', ['export_file_name']
    )


def downgrade() -> None:
    op.drop_index(op.f('ix_bonus_period_export_file_name'), table_name='bonus_period')
    op.drop_column('bonus_period', 'export_file_name')
    op.drop_index(op.f('ix_export_record_file_name'), table_name='export_record')
    op.drop_column('export_record', 'file_name')

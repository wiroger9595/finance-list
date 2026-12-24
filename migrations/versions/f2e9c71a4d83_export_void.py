"""export void

作廢一份匯出：它帶走的列回到「尚未匯出」可以重出。只有 generated 能作廢，
confirmed 禁止 —— CRM 那邊已經入帳，重出就是第二次入帳（2026-12-24 Robert 拍板）。

status 是 String(16) 沒有 constraint，多一個 'voided' 值不用改欄位，
只需要記下誰作廢、何時、為什麼。

Revision ID: f2e9c71a4d83
Revises: d4a1b6e85c37
Create Date: 2026-12-24
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = 'f2e9c71a4d83'
down_revision: Union[str, None] = 'd4a1b6e85c37'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column('export_record', sa.Column('voided_at', sa.DateTime(), nullable=True))
    op.add_column('export_record', sa.Column('voided_by', sa.String(length=64), nullable=True))
    op.add_column('export_record', sa.Column('void_reason', sa.String(length=255), nullable=True))


def downgrade() -> None:
    op.drop_column('export_record', 'void_reason')
    op.drop_column('export_record', 'voided_by')
    op.drop_column('export_record', 'voided_at')

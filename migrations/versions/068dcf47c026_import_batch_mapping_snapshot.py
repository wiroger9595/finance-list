"""import batch mapping snapshot

每批匯入記下自己當時用的欄位對照。nullable 是刻意的：這道閘門之前的
批次沒有快照，顯示時退回讀 profile —— 回填等於編造「它當時用了什麼」。

手寫而非 autogenerate：models.py 裡還有其他未套用的表會被一併寫進來。

Revision ID: 068dcf47c026
Revises: f2e9c71a4d83
Create Date: 2026-12-24
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = '068dcf47c026'
down_revision: Union[str, None] = 'f2e9c71a4d83'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column('import_batch', sa.Column('mapping_snapshot', sa.JSON(), nullable=True))


def downgrade() -> None:
    op.drop_column('import_batch', 'mapping_snapshot')

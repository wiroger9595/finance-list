"""export stamp on contract

總表也記下自己出現在哪一次匯出裡，與 bonus_period 對稱。

一樣不加 DB 層的 FK 約束，理由見 09fbbdb624a3：SQLite 不支援對既有表
ALTER 加 FK，只能整張重建，而 libsql 的 DDL 不在交易裡。

Revision ID: c40dbc74d497
Revises: 09fbbdb624a3
Create Date: 2026-12-23
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = 'c40dbc74d497'
down_revision: Union[str, None] = '09fbbdb624a3'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column('contract', sa.Column('export_code', sa.String(length=32), nullable=True))
    op.add_column(
        'contract', sa.Column('export_file_name', sa.String(length=128), nullable=True)
    )
    op.create_index(op.f('ix_contract_export_code'), 'contract', ['export_code'])
    op.create_index(op.f('ix_contract_export_file_name'), 'contract', ['export_file_name'])


def downgrade() -> None:
    op.drop_index(op.f('ix_contract_export_file_name'), table_name='contract')
    op.drop_index(op.f('ix_contract_export_code'), table_name='contract')
    op.drop_column('contract', 'export_file_name')
    op.drop_column('contract', 'export_code')

"""export line

一次匯出裡的每一列：(匯出編號, 來源列, 金額欄)。

bonus_period / contract 上的 export_code 只放得下一次匯出，先用小計再用
MT 扣帳匯出會互相覆蓋，而且「只匯沒出過的」會把另一個金額欄該出的列濾掉。
這張表讓「出過沒」變成針對 (來源列, 金額欄) 的問題。

既有資料的回填：把 bonus_period / contract 上已經有的 export_code 補成
export_line。部署當下兩張表都還沒有人匯出過，所以實際上是空的；寫出來是
為了讓這個 migration 在任何時間點套用都不會遺漏已有的關聯。
bonus_period 的 amount_field 補 NULL —— 舊欄位沒記是哪個金額欄，猜不出來。

Revision ID: 50c39dcaecac
Revises: c40dbc74d497
Create Date: 2026-12-23
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = '50c39dcaecac'
down_revision: Union[str, None] = 'c40dbc74d497'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        'export_line',
        sa.Column('id', sa.Integer(), nullable=False),
        sa.Column('export_code', sa.String(length=32), nullable=False),
        sa.Column('source_kind', sa.String(length=16), nullable=False),
        sa.Column('source_id', sa.Integer(), nullable=False),
        sa.Column('amount_field', sa.String(length=32), nullable=True),
        sa.Column('created_at', sa.DateTime(), nullable=False),
        sa.PrimaryKeyConstraint('id'),
    )
    op.create_index(op.f('ix_export_line_export_code'), 'export_line', ['export_code'])
    op.create_index(
        'ix_export_line_source', 'export_line', ['source_kind', 'source_id', 'amount_field']
    )

    op.execute("""
        insert into export_line (export_code, source_kind, source_id, amount_field, created_at)
        select export_code, 'period', id, null, current_timestamp
        from bonus_period where export_code is not null
    """)
    op.execute("""
        insert into export_line (export_code, source_kind, source_id, amount_field, created_at)
        select export_code, 'contract', id, null, current_timestamp
        from contract where export_code is not null
    """)


def downgrade() -> None:
    op.drop_index('ix_export_line_source', table_name='export_line')
    op.drop_index(op.f('ix_export_line_export_code'), table_name='export_line')
    op.drop_table('export_line')

"""link period to export record

週表的每一列指回 export_record.code（EX-20261223-002），而不是只有檔名。
有了這個 FK 就能直接 join 出那次匯出的筆數、總額與確認狀態。

既有資料的 export_file_name 可能已經有值而 export_code 是 NULL —— 這裡
不回填：檔名裡沒有編號，猜不出來，寧可讓它留空也不要填一個假的關聯。
（部署時 bonus_period 的 53 列都還沒匯出過，所以實際上沒有這種列。）

刻意不加 DB 層的 FK 約束：SQLite 不支援對既有表 ALTER 加 FK，alembic 只能
用 batch mode 整張重建，而 libsql 的 DDL 不在交易裡 —— 重建到一半失敗會留下
壞掉的表。這張表有真實資料，不值得為了約束冒這個險。

Revision ID: 09fbbdb624a3
Revises: 6d969125d4f3
Create Date: 2026-12-23
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = '09fbbdb624a3'
down_revision: Union[str, None] = '6d969125d4f3'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column(
        'bonus_period',
        sa.Column('export_code', sa.String(length=32), nullable=True),
    )
    op.create_index(op.f('ix_bonus_period_export_code'), 'bonus_period', ['export_code'])


def downgrade() -> None:
    op.drop_index(op.f('ix_bonus_period_export_code'), table_name='bonus_period')
    op.drop_column('bonus_period', 'export_code')

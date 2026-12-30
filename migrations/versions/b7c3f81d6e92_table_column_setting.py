"""table column setting

總表／週表各區要藏哪幾欄。全站共用一份，只有系統管理與財務操作改得動
（權限 column.manage），由 /settings/columns 寫入。

不預先塞任何一列：沒有列的時候 app/table_columns.hidden_for() 回的是預設值
（總表那 10 欄、週表全開），跟這個功能上線前的畫面一模一樣。先塞一列反而會
把當下的預設值凍起來，日後改預設值時已經跑過這支的環境不會跟著變。

Revision ID: b7c3f81d6e92
Revises: a4d9e62b7f10
Create Date: 2026-12-30
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op


revision: str = 'b7c3f81d6e92'
down_revision: Union[str, None] = 'a4d9e62b7f10'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "table_column_setting",
        # 一張表一列。值是 app/table_columns.py 裡那三個常數之一
        sa.Column("table_key", sa.String(length=32), primary_key=True),
        sa.Column("hidden", sa.JSON(), nullable=False),
        sa.Column("updated_by", sa.String(length=64), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
    )


def downgrade() -> None:
    # 設定沒了就回到預設值，不會有資料對不回來 —— 這張表不存任何錢
    op.drop_table("table_column_setting")

"""repair: contract_lots missing on production

正式庫（Turso）上 contract_lots 整張表不見了，而 alembic 停在 head、
upgrade 路徑上沒有任何一支會 drop 它（8cca9d8b7462 只在 downgrade 裡刪）。
跟 35f73e7d069c 修 raw_record 是同一種環境漂移，修法也一樣。

**症狀**：Contract.lots 這個 relationship 一被碰到就

    SQLite error: no such table: contract_lots

所以 /contracts 開不起來，匯入寫到 _lots_payload 那一步也 500 ——
importing/writing.py 仍然正常地讀寫這張表，程式面沒有問題。

怎麼不見的查不出來。2026-12-31 當天在它上面跑過好幾支 migration，而 libsql
的 DDL 不在交易裡（見 models.SourceProfile.record_kind 的註解），中途失敗會留下
半套結果。沒有資料損失：手數是總表帶進來的，重匯就回來。

必須可重入：全新環境上 8cca9d8b7462 已經建過這張表，這支仍然會跑到。
所以先問 sqlite_master，有就整個跳過。

Revision ID: c8a3e71f45d0
Revises: d2f41b8c90ae
Create Date: 2026-12-31
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = 'c8a3e71f45d0'
down_revision: Union[str, None] = 'd2f41b8c90ae'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def _has_contract_lots() -> bool:
    return bool(
        op.get_bind()
        .execute(
            sa.text(
                "select 1 from sqlite_master where type='table' and name='contract_lots'"
            )
        )
        .first()
    )


def upgrade() -> None:
    if _has_contract_lots():
        return

    # 欄位照 8cca9d8b7462 原本建的那一份，一欄不差 —— 這支修的是「表該在」，
    # 不是順便改結構
    op.create_table(
        'contract_lots',
        sa.Column('contract_id', sa.Integer(), nullable=False),
        sa.Column('system_date', sa.Date(), nullable=True),
        sa.Column('lots', sa.String(length=32), nullable=True),
        sa.Column('lot_days', sa.Integer(), nullable=True),
        sa.Column('lots_subtotal', sa.String(length=32), nullable=True),
        sa.Column('compound_date', sa.Date(), nullable=True),
        sa.Column('compound_monthly', sa.String(length=32), nullable=True),
        sa.Column('compound_days', sa.Integer(), nullable=True),
        sa.Column('compound_lots_subtotal', sa.String(length=32), nullable=True),
        sa.ForeignKeyConstraint(['contract_id'], ['contract.id'], ondelete='CASCADE'),
        sa.PrimaryKeyConstraint('contract_id'),
    )


def downgrade() -> None:
    # 不刪：這支修的是「表本來就該在」，往回走不該把它拿掉。
    pass

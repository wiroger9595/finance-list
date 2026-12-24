"""repair: raw_record missing on production

正式庫（Turso）上沒有 raw_record 這張表，但 edddbfa6d819_initial_schema 有建它、
之後也沒有任何 migration drop 過它 —— 它就是從來沒在那個環境上被建起來。

為什麼到現在才發現：匯入一直卡在更前面的「檔案缺少對照設定需要的欄位」，
根本走不到寫 raw_record 那一步。欄位對照閘門讓流程走得過去之後才撞上來。
當時正式庫是 0 張合約、0 筆期間、沒有任何 committed 批次，所以沒有資料損失。

必須可重入：全新環境上 initial_schema 已經建過這張表，這個 migration 仍然
會跑到。所以先問 sqlite_master，有就整個跳過。

Revision ID: 35f73e7d069c
Revises: 068dcf47c026
Create Date: 2026-12-24
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = '35f73e7d069c'
down_revision: Union[str, None] = '068dcf47c026'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def _has_raw_record() -> bool:
    return bool(
        op.get_bind()
        .execute(
            sa.text("select 1 from sqlite_master where type='table' and name='raw_record'")
        )
        .first()
    )


def upgrade() -> None:
    if _has_raw_record():
        return

    op.create_table(
        'raw_record',
        sa.Column('id', sa.Integer(), nullable=False),
        sa.Column('batch_id', sa.Integer(), nullable=False),
        sa.Column('source_row_number', sa.Integer(), nullable=False),
        sa.Column('normalized', sa.JSON(), nullable=False),
        sa.Column('raw', sa.JSON(), nullable=False),
        sa.ForeignKeyConstraint(['batch_id'], ['import_batch.id'], ondelete='CASCADE'),
        sa.PrimaryKeyConstraint('id'),
        sa.UniqueConstraint('batch_id', 'source_row_number', name='uq_raw_batch_row'),
    )
    op.create_index(op.f('ix_raw_record_batch_id'), 'raw_record', ['batch_id'])


def downgrade() -> None:
    # 不刪：這個 migration 修的是「表本來就該在」，往回走不該把它拿掉。
    # 真要重建整個 schema 請走 initial_schema 的 downgrade。
    pass

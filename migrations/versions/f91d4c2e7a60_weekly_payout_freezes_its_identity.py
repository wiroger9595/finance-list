"""weekly payout freezes its identity

週表快照原本只存錢，「這筆錢是誰的」是即時 join contract 撈的
（routes/data.py 的註解：「一次把合約撈進來：快照上只有金額，看不出是誰的」）。

兩個後果：

1. 它不是真的快照。Eda 在總表改一個姓名或金額，上個月已經發出去、可能已經
   上傳 CRM 的錢，在畫面上就跟著變樣 —— 對帳時看到的不是當初發放的那一份。

2. 合約一重建，整段週表歷史就沒了（contract_id 是 NOT NULL + CASCADE），
   所以匯入得被擋住才安全。擋的是症狀。

這支把身分凍進快照：產生當下從合約抄六欄，contract_id 改成可為空、FK 改成
SET NULL。合約沒了就斷開，錢跟「是誰的」都留著。

欄名刻意跟 Contract 上的一樣：週表的查詢 models 寫成 (WeeklyPayout, Contract)，
同名時先解析到快照這一份，所以畫面、篩選、排序、表格匯出會自動改吃凍起來的值。

既有列從它們現在掛著的合約回填。contract_id 已經是 NULL 的填不了，留空 ——
那種列本來就查不出是誰的，硬塞一個值只是把問題藏起來。

Revision ID: f91d4c2e7a60
Revises: e3b7c05a4821
Create Date: 2026-12-31
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = 'f91d4c2e7a60'
down_revision: Union[str, None] = 'e3b7c05a4821'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

_FROZEN = ("buy_account", "client_name", "client_code", "trade_date",
           "amount_usd", "bonus_day_of_month")


def _target(ondelete: str, nullable: bool) -> sa.Table:
    """重建後該長的樣子。

    SQLite 改不了 FK，batch_alter_table 只能整張重建 —— 而它預設拿「反射出來
    的舊定義」去重建，所以不給 copy_from 的話 ondelete 會原封不動留著。
    這裡寫全，不 import app.models：migration 要釘住的是當下這一刻的 schema，
    跟著 model 漂會讓它日後重跑出不一樣的結果。
    """
    return sa.Table(
        'weekly_payout', sa.MetaData(),
        sa.Column('id', sa.Integer(), nullable=False),
        sa.Column('contract_id', sa.Integer(), nullable=nullable),
        sa.Column('buy_account', sa.String(length=64), nullable=True),
        sa.Column('client_name', sa.String(length=128), nullable=True),
        sa.Column('client_code', sa.String(length=16), nullable=True),
        sa.Column('trade_date', sa.Date(), nullable=True),
        sa.Column('amount_usd', sa.BigInteger(), nullable=True),
        sa.Column('bonus_day_of_month', sa.Integer(), nullable=True),
        sa.Column('period_start', sa.Date(), nullable=False),
        sa.Column('period_end', sa.Date(), nullable=False),
        sa.Column('section', sa.String(length=16), nullable=False),
        sa.Column('payout_date', sa.Date(), nullable=False),
        sa.Column('bonus', sa.BigInteger(), nullable=True),
        sa.Column('bonus_3pct', sa.BigInteger(), nullable=True),
        sa.Column('bonus_3pct_third', sa.BigInteger(), nullable=True),
        sa.Column('entry_cost', sa.BigInteger(), nullable=True),
        sa.Column('subtotal', sa.BigInteger(), nullable=False),
        sa.Column('mt_debit', sa.BigInteger(), nullable=True),
        sa.Column('used_fx_rate', sa.String(length=32), nullable=False),
        sa.Column('used_rate_coefficient', sa.String(length=32), nullable=True),
        sa.Column('report_id', sa.Integer(), nullable=False),
        sa.Column('created_at', sa.DateTime(), nullable=False),
        sa.Column('updated_at', sa.DateTime(), nullable=False),
        sa.Column('export_code', sa.String(length=32), nullable=True),
        sa.Column('export_file_name', sa.String(length=128), nullable=True),
        sa.PrimaryKeyConstraint('id'),
        sa.ForeignKeyConstraint(['contract_id'], ['contract.id'], ondelete=ondelete),
        sa.ForeignKeyConstraint(['report_id'], ['weekly_report.id']),
        sa.UniqueConstraint('contract_id', 'period_start', name='uq_weekly_payout'),
    )


def upgrade() -> None:
    with op.batch_alter_table('weekly_payout', schema=None) as batch:
        batch.add_column(sa.Column('buy_account', sa.String(length=64), nullable=True))
        batch.add_column(sa.Column('client_name', sa.String(length=128), nullable=True))
        batch.add_column(sa.Column('client_code', sa.String(length=16), nullable=True))
        batch.add_column(sa.Column('trade_date', sa.Date(), nullable=True))
        batch.add_column(sa.Column('amount_usd', sa.BigInteger(), nullable=True))
        batch.add_column(sa.Column('bonus_day_of_month', sa.Integer(), nullable=True))

    # 回填在改 FK 之前：下面那次 batch_alter_table 會整張重建再搬資料，先填好
    # 就只搬一次
    op.execute(
        "UPDATE weekly_payout SET " + ", ".join(
            f"{c} = (SELECT c.{c} FROM contract c WHERE c.id = weekly_payout.contract_id)"
            for c in _FROZEN
        ) + " WHERE contract_id IS NOT NULL"
    )

    # contract_id 改成可為空 + SET NULL。SQLite 不能 ALTER CONSTRAINT，
    # batch_alter_table 會照 models 的定義整張重建
    with op.batch_alter_table('weekly_payout', schema=None,
                              copy_from=_target('SET NULL', True)) as batch:
        # 區塊裡要有一個操作，batch_alter_table 才會真的重建整張表
        batch.alter_column('contract_id', existing_type=sa.Integer(), nullable=True)


def downgrade() -> None:
    # 斷開過的快照回不去 NOT NULL —— 它們的合約已經不存在了。先讓人決定要
    # 刪掉還是重新接上，不要在 migration 裡靜靜丟掉已經發出去的錢。
    orphans = op.get_bind().execute(sa.text(
        "SELECT count(*) FROM weekly_payout WHERE contract_id IS NULL"
    )).scalar_one()
    if orphans:
        raise RuntimeError(
            f"有 {orphans} 筆快照已經跟合約斷開，無法還原 NOT NULL。"
            "請先決定這些列要刪除還是重新接上合約。"
        )
    with op.batch_alter_table('weekly_payout', schema=None,
                              copy_from=_target('CASCADE', False)) as batch:
        batch.alter_column('contract_id', existing_type=sa.Integer(), nullable=False)
        for column in reversed(_FROZEN):
            batch.drop_column(column)

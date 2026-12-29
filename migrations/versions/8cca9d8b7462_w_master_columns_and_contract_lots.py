"""W 總表欄位擴充 + contract_lots，並清掉舊資料準備重匯

設計見 docs/superpowers/specs/2026-12-28-W週報表第一段-總表欄位擴充-design.md §3。

這支 migration **會刪資料** —— contract、bonus_period、import_batch 全部的列。
那是使用者 2026-12-28 的決定：舊資料是 W專案-測試.xlsx 匯進來的測試資料，
而總表要新增 15 個欄位、紅利日還要拆成兩欄，回填不如重匯乾淨。

contract 走 DROP + CREATE 而不是十六次 ADD COLUMN：
- SQLite 的 batch_alter_table 本來就是「建新表→搬資料→改名」，在 libsql 上
  （DDL 不在交易裡）搬到一半失敗會留下壞掉的表。models.py 那段註解不敢重建表
  的理由是「這張表有真實資料」—— 資料既然要丟，那個理由就不成立了。
- 順便讓 bonus_day 直接消失，不必賭 libsql 的 DROP COLUMN 支援度。

import_file 刻意不動：它的主鍵是內容雜湊 sha256，沒有指向 import_batch 的 FK
（一份 xlsm 的總表與週表是兩個批次、同一份內容）。清掉批次之後那幾列會暫時
沒有批次指向它，但重匯的就是同一份檔、同一個 sha256，馬上又會被用到。

Revision ID: 8cca9d8b7462
Revises: 35f73e7d069c
Create Date: 2026-12-28 22:17:54.603980
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = '8cca9d8b7462'
down_revision: Union[str, None] = '35f73e7d069c'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    # 0. 先清匯出。export_line.source_id 是裸 Integer 沒有 FK，不清的話它會指到
    #    重匯後剛好拿到同一個 id 的另一張合約 —— contract 與 bonus_period 的 id
    #    都是 rowid alias，清空後重新從 1 發。
    #
    #    後果不只是「編號顯示錯了」：操作者照提示選「只匯沒出過的」，
    #    _apply_exported 會用 ~id.in_(exported_ids(...)) 把這些從未匯出過的
    #    bonus_period 整批濾掉，錢就漏發了。那正是 ExportLine 的 docstring
    #    自己寫明最怕的那個情境。
    #
    #    export_record 跟著走：它帶走的列就是下面要刪的那些。留一份 row_count
    #    對不上任何一列的 generated 紀錄，只會讓人在匯出頁點進一份空檔，還能
    #    對它按「確認已上傳 CRM」。
    op.execute(sa.text("DELETE FROM export_line"))
    op.execute(sa.text("DELETE FROM export_record"))

    # 1. 先清期間發放 —— 它的 FK 指向 contract，不清就 DROP 不掉
    op.execute(sa.text("DELETE FROM bonus_period"))

    # 2. 再清合約。必須排在 import_batch 前面：contract 的 first_seen_batch_id /
    #    last_seen_batch_id 指向 import_batch，而且是 NO ACTION 不是 CASCADE，
    #    批次先被刪就會留下指不到父列的合約，Turso 當場丟
    #    FOREIGN KEY constraint failed。第 4 步的 DROP TABLE 救不了這件事。
    op.execute(sa.text("DELETE FROM contract"))

    # 3. 清掉匯入批次。cascade 帶走 raw_record 與 import_error（兩者的 FK 都是
    #    ondelete CASCADE）。這一步是「同一份檔能再匯一次」的前提：防重索引是
    #    (file_sha256, profile_code) where status='committed'。
    op.execute(sa.text("DELETE FROM import_batch"))

    # 4-5. 重建 contract
    op.drop_table('contract')
    op.create_table(
        'contract',
        sa.Column('id', sa.Integer(), nullable=False),
        sa.Column('buy_account', sa.String(length=64), nullable=False),
        sa.Column('trade_date', sa.Date(), nullable=False),
        sa.Column('sell_account', sa.String(length=64), nullable=True),
        sa.Column('client_name', sa.String(length=128), nullable=True),
        sa.Column('amount_usd', sa.BigInteger(), nullable=True),
        sa.Column('bonus_day_of_month', sa.Integer(), nullable=True),
        sa.Column('bonus_status', sa.String(length=64), nullable=True),
        sa.Column('fx_rate', sa.String(length=32), nullable=True),
        sa.Column('rate_coefficient', sa.String(length=32), nullable=True),
        sa.Column('bonus_days', sa.Integer(), nullable=True),
        sa.Column('receipt_note', sa.String(length=128), nullable=True),
        sa.Column('bonus', sa.BigInteger(), nullable=True),
        sa.Column('bonus_3pct', sa.BigInteger(), nullable=True),
        sa.Column('bonus_3pct_third', sa.BigInteger(), nullable=True),
        sa.Column('entry_cost', sa.BigInteger(), nullable=True),
        sa.Column('subtotal', sa.BigInteger(), nullable=True),
        sa.Column('amount_twd', sa.BigInteger(), nullable=True),
        sa.Column('override_fx_rate', sa.String(length=32), nullable=True),
        sa.Column('override_rate_coefficient', sa.String(length=32), nullable=True),
        sa.Column('override_reason', sa.Text(), nullable=True),
        sa.Column('doc_no', sa.String(length=32), nullable=True),
        sa.Column('remark', sa.Text(), nullable=True),
        sa.Column('first_seen_batch_id', sa.Integer(), nullable=True),
        sa.Column('last_seen_batch_id', sa.Integer(), nullable=True),
        sa.Column('export_code', sa.String(length=32), nullable=True),
        sa.Column('export_file_name', sa.String(length=128), nullable=True),
        sa.Column('created_at', sa.DateTime(), nullable=False),
        sa.Column('updated_at', sa.DateTime(), nullable=False),
        sa.ForeignKeyConstraint(['first_seen_batch_id'], ['import_batch.id']),
        sa.ForeignKeyConstraint(['last_seen_batch_id'], ['import_batch.id']),
        sa.PrimaryKeyConstraint('id'),
        sa.UniqueConstraint('buy_account', 'trade_date', name='uq_contract_identity'),
    )
    op.create_index(op.f('ix_contract_buy_account'), 'contract', ['buy_account'])
    op.create_index(op.f('ix_contract_trade_date'), 'contract', ['trade_date'])
    op.create_index(op.f('ix_contract_bonus_day_of_month'), 'contract', ['bonus_day_of_month'])
    op.create_index(op.f('ix_contract_bonus_status'), 'contract', ['bonus_status'])
    op.create_index(op.f('ix_contract_export_code'), 'contract', ['export_code'])
    op.create_index(op.f('ix_contract_export_file_name'), 'contract', ['export_file_name'])

    # 6. 手數／複利（總表 P～W）。一對一，contract_id 直接當主鍵。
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
    # 往回走拿不回被刪的 contract / bonus_period / import_batch —— 那些列在
    # upgrade 就已經不在了。這裡只把表的形狀還原，真要從頭重建整個 schema
    # 請走 initial_schema 的 downgrade。
    op.drop_table('contract_lots')
    op.drop_index(op.f('ix_contract_export_file_name'), table_name='contract')
    op.drop_index(op.f('ix_contract_export_code'), table_name='contract')
    op.drop_index(op.f('ix_contract_bonus_status'), table_name='contract')
    op.drop_index(op.f('ix_contract_bonus_day_of_month'), table_name='contract')
    op.drop_index(op.f('ix_contract_trade_date'), table_name='contract')
    op.drop_index(op.f('ix_contract_buy_account'), table_name='contract')
    op.drop_table('contract')
    op.create_table(
        'contract',
        sa.Column('id', sa.Integer(), nullable=False),
        sa.Column('buy_account', sa.String(length=64), nullable=False),
        sa.Column('trade_date', sa.Date(), nullable=False),
        sa.Column('sell_account', sa.String(length=64), nullable=True),
        sa.Column('client_name', sa.String(length=128), nullable=True),
        sa.Column('amount_usd', sa.BigInteger(), nullable=True),
        sa.Column('bonus_day', sa.String(length=64), nullable=True),
        sa.Column('fx_rate', sa.String(length=32), nullable=True),
        sa.Column('first_seen_batch_id', sa.Integer(), nullable=True),
        sa.Column('last_seen_batch_id', sa.Integer(), nullable=True),
        sa.Column('export_code', sa.String(length=32), nullable=True),
        sa.Column('export_file_name', sa.String(length=128), nullable=True),
        sa.Column('created_at', sa.DateTime(), nullable=False),
        sa.Column('updated_at', sa.DateTime(), nullable=False),
        sa.ForeignKeyConstraint(['first_seen_batch_id'], ['import_batch.id']),
        sa.ForeignKeyConstraint(['last_seen_batch_id'], ['import_batch.id']),
        sa.PrimaryKeyConstraint('id'),
        sa.UniqueConstraint('buy_account', 'trade_date', name='uq_contract_identity'),
    )
    op.create_index(op.f('ix_contract_buy_account'), 'contract', ['buy_account'])
    op.create_index(op.f('ix_contract_trade_date'), 'contract', ['trade_date'])
    op.create_index(op.f('ix_contract_export_code'), 'contract', ['export_code'])
    op.create_index(op.f('ix_contract_export_file_name'), 'contract', ['export_file_name'])

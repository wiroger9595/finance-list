"""relate contract by client code

合約改用客戶編號（BKS-A3F9K2）關聯，取代上一版的整數 client_id。

這是使用者定案的方向（2026-12-30）。理由站得住腳：Eda 的檔案日後只要帶上
客戶編號，匯入就能直接對上正確的那一位 —— 用姓名對的話，兩位同名客戶在匯入
時永遠分不開，而那正是整套客戶主檔要解決的問題。

代價記在這裡，日後要回頭時才知道當初權衡過什麼：
  * 字串外鍵比整數大、比對慢。350 張合約無感，百萬張時要重新量
  * 編號格式之後若要調整（換前綴、加長），contract 整張表要跟著改

**client.code 從可為空改成 NOT NULL。** 關聯鍵不能有空值 —— 可為空的話，
「這張合約沒指定客戶」與「這位客戶還沒發編號」會變成同一種狀態。

contract.client_name 仍然保留：那是匯入檔上的原文，對帳時要能逐格比對。

Revision ID: f2a61c84de95
Revises: e5c7a91d3b08
Create Date: 2026-12-30
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = 'f2a61c84de95'
down_revision: Union[str, None] = 'e5c7a91d3b08'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    # 1. 新欄位 + 回填。**順序很重要，踩過一次：**
    #
    # 回填一定要在重建 client 表之前，而且條件要用 client_name 不是 client_id。
    # 重建 client 表（下面那步把 code 改成 NOT NULL）會 drop 掉舊表，而
    # app/db.py 把 PRAGMA foreign_keys=ON 掛在 Engine 上 —— 舊表一消失，
    # contract.client_id 的 ON DELETE SET NULL 就被觸發，整欄瞬間變成 NULL。
    # 照 client_id 回填的話，這時候一筆都對不到，而且不會報錯。
    with op.batch_alter_table('contract', schema=None) as batch:
        batch.add_column(sa.Column('client_code', sa.String(length=16), nullable=True))
    op.execute(
        "UPDATE contract SET client_code = ("
        "  SELECT code FROM client WHERE client.name = contract.client_name"
        ") WHERE client_name IS NOT NULL"
    )

    # 2. 關聯鍵不能有空值。前一支 migration 已經把 105 位全部填上編號，
    #    所以這一步不會卡在既有資料上
    with op.batch_alter_table('client', schema=None) as batch:
        batch.alter_column('code', existing_type=sa.String(length=16), nullable=False)

    # 3. 舊的整數關聯整組拆掉，換成編號關聯。
    #    一次 batch 做完：SQLite 的 batch_alter_table 每次都要重建整張表，
    #    拆成兩次就是重建兩次
    with op.batch_alter_table('contract', schema=None) as batch:
        batch.drop_constraint('fk_contract_client', type_='foreignkey')
        batch.drop_index('ix_contract_client_id')
        batch.drop_column('client_id')
        batch.create_index('ix_contract_client_code', ['client_code'])
        batch.create_foreign_key(
            'fk_contract_client_code', 'client', ['client_code'], ['code'],
            ondelete='SET NULL',
        )


def downgrade() -> None:
    with op.batch_alter_table('contract', schema=None) as batch:
        batch.add_column(sa.Column('client_id', sa.Integer(), nullable=True))
    op.execute(
        "UPDATE contract SET client_id = ("
        "  SELECT id FROM client WHERE client.code = contract.client_code"
        ") WHERE client_code IS NOT NULL"
    )
    with op.batch_alter_table('contract', schema=None) as batch:
        batch.drop_constraint('fk_contract_client_code', type_='foreignkey')
        batch.drop_index('ix_contract_client_code')
        batch.drop_column('client_code')
        batch.create_index('ix_contract_client_id', ['client_id'])
        batch.create_foreign_key(
            'fk_contract_client', 'client', ['client_id'], ['id'], ondelete='SET NULL'
        )

    with op.batch_alter_table('client', schema=None) as batch:
        batch.alter_column('code', existing_type=sa.String(length=16), nullable=True)

"""client id on contract

合約改用 client.id 關聯客戶，不再靠姓名字串。

為什麼：姓名不是身分。兩位「王小明」在名稱關聯下只能有一位進得了名單
（uq_client_name 擋著），硬要建第二位就得把名字寫成「王小明2」—— 那是把人
的身分塞進顯示用的欄位。

三件事：

1. **拿掉 client.name 的唯一約束。** 不拿掉就建不了同名的第二個人，而那正是
   這支 migration 要解決的事。身分從此由 id 擔任。SQLite 不能直接 drop
   constraint，所以用 batch_alter_table 重建整張表（105 列）。

2. **contract 加 client_id，可為空。** 不設 NOT NULL 是刻意的：匯入的檔案裡
   只有姓名，對到兩個同名客戶時沒有人能決定是哪一個 —— 那種列要進得來、
   但標示成未關聯等人處理，不是整列擋在門外（跟 weekly 的 Blocked 同精神）。

3. **client_name 保留。** 它是匯入檔的原文，匯出與既有篩選都在用。
   client_id 回答「這張合約屬於誰」，client_name 回答「檔案上那一格寫什麼」。

回填：現有 105 位客戶的名字兩兩互異（migration c9d2e40f1a76 就是從合約的
distinct 名字建出來的），所以姓名對 id 是一對一，對得乾淨。

Revision ID: d1b83f05ae27
Revises: c9d2e40f1a76
Create Date: 2026-12-30
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = 'd1b83f05ae27'
down_revision: Union[str, None] = 'c9d2e40f1a76'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    # 1. 同名的人要進得來。先做這一步 —— contract 的 FK 指向 client.id，
    #    表重建完成後再建 FK 才不會指到一張馬上要被換掉的表
    with op.batch_alter_table('client', schema=None) as batch:
        batch.drop_constraint('uq_client_name', type_='unique')

    # 2. 關聯欄位。index 是因為客戶明細頁、名單頁的張數統計都會用它當條件
    with op.batch_alter_table('contract', schema=None) as batch:
        batch.add_column(sa.Column('client_id', sa.Integer(), nullable=True))
        batch.create_index('ix_contract_client_id', ['client_id'])
        batch.create_foreign_key(
            'fk_contract_client', 'client', ['client_id'], ['id'], ondelete='SET NULL'
        )

    # 3. 回填。一個 statement，不逐列 —— Turso 每個 statement 一次網路往返
    op.execute(
        "UPDATE contract SET client_id = ("
        "  SELECT id FROM client WHERE client.name = contract.client_name"
        ") WHERE client_name IS NOT NULL"
    )


def downgrade() -> None:
    with op.batch_alter_table('contract', schema=None) as batch:
        batch.drop_constraint('fk_contract_client', type_='foreignkey')
        batch.drop_index('ix_contract_client_id')
        batch.drop_column('client_id')

    # 唯一約束要裝回去，但此時名單裡可能已經有同名的人 —— 那樣就裝不回去。
    # 這是刻意的：downgrade 失敗比悄悄砍掉重複的客戶好。
    with op.batch_alter_table('client', schema=None) as batch:
        batch.create_unique_constraint('uq_client_name', ['name'])

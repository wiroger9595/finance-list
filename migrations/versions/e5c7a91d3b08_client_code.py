"""client code

客戶編號：BKS-A3F9K2。對外講得出口的識別碼。

為什麼不用 id：自增主鍵寫在單據上等於告訴對方「我們總共有幾個客戶」，下一號
是什麼也人人都猜得到。

**編號不取代 id 當關聯鍵。** contract.client_id 仍然指向整數主鍵 —— 整數外鍵
比字串小、比對快，而且編號的格式日後想調整（換前綴、加長）時不必動 contract
整張表。編號負責「人看得懂、講得出口」，id 負責「機器關聯」。

字元集去掉 0 O 1 I L U：編號會被電話報出去、手抄到單據上，這幾個字是抄錯的
大宗。30 個字元 × 6 碼 ≈ 7.3 億組。

回填用 Python 逐筆產生（105 筆）：SQLite 沒有能產生這種字串的內建函式，而且
產生時要逐筆檢查沒撞到 —— 這是一次性的，105 次往返可以接受。

Revision ID: e5c7a91d3b08
Revises: d1b83f05ae27
Create Date: 2026-12-30
"""
import secrets
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = 'e5c7a91d3b08'
down_revision: Union[str, None] = 'd1b83f05ae27'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

# 跟 app/clients.py 同一組設定。這裡不 import 它 —— migration 要能在未來任何
# 版本的程式碼下重跑，跟著應用程式走的話，哪天那些常數改了，歷史 migration
# 產出的編號就跟當初不一樣了
ALPHABET = "23456789ABCDEFGHJKMNPQRSTVWXYZ"
PREFIX = "BKS"
LENGTH = 6


def upgrade() -> None:
    with op.batch_alter_table('client', schema=None) as batch:
        batch.add_column(sa.Column('code', sa.String(length=16), nullable=True))
        batch.create_unique_constraint('uq_client_code', ['code'])
        batch.create_index('ix_client_code', ['code'])

    conn = op.get_bind()
    ids = [row[0] for row in conn.execute(sa.text("SELECT id FROM client WHERE code IS NULL"))]
    used: set[str] = {
        row[0] for row in conn.execute(sa.text("SELECT code FROM client WHERE code IS NOT NULL"))
    }
    for client_id in ids:
        while True:
            code = PREFIX + "-" + "".join(secrets.choice(ALPHABET) for _ in range(LENGTH))
            if code not in used:
                used.add(code)
                break
        conn.execute(
            sa.text("UPDATE client SET code = :code WHERE id = :id"),
            {"code": code, "id": client_id},
        )


def downgrade() -> None:
    with op.batch_alter_table('client', schema=None) as batch:
        batch.drop_index('ix_client_code')
        batch.drop_constraint('uq_client_code', type_='unique')
        batch.drop_column('code')

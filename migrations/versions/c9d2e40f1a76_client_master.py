"""client master

客戶變成獨立的主檔。在這之前「客戶」只是 contract.client_name 這個字串欄位，
誰也不能先建一位客戶 —— 要有客戶就得先有合約，而新簽約時順序正好相反。

**contract.client_name 刻意不動，仍然是字串。** 改成外鍵的話，匯入那一側
（Eda 的檔案裡只有名字）每一列都要先查表，對不到就整列進不來；而
CONTRACT_COMPARE_FIELDS 那份清單同時決定比對、新增、覆蓋三件事，欄位型別一
換，整套衝突判定都要跟著重寫。這張表先回答「可以選的客戶有哪些」，正規化是
另一件事。

回填：現有合約裡出現過的名字就是現有的客戶（正式庫 350 張合約 → 105 位）。

Revision ID: c9d2e40f1a76
Revises: b7e4d1a2f903
Create Date: 2026-12-30
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = 'c9d2e40f1a76'
down_revision: Union[str, None] = 'b7e4d1a2f903'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        'client',
        sa.Column('id', sa.Integer(), nullable=False),
        sa.Column('name', sa.String(length=128), nullable=False),
        sa.Column('note', sa.Text(), nullable=True),
        sa.Column('created_at', sa.DateTime(), nullable=False),
        sa.Column('updated_at', sa.DateTime(), nullable=False),
        sa.PrimaryKeyConstraint('id'),
        sa.UniqueConstraint('name', name='uq_client_name'),
    )
    # 現有合約裡的名字就是現有的客戶。回填是一個 statement，不要為了 105 列
    # 往返 105 次（Turso 每個 statement 一次網路往返）
    op.execute(
        "INSERT INTO client (name, created_at, updated_at) "
        "SELECT DISTINCT client_name, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP "
        "FROM contract WHERE client_name IS NOT NULL AND client_name <> ''"
    )


def downgrade() -> None:
    op.drop_table('client')

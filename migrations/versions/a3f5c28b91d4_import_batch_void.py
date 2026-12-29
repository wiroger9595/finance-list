"""import batch void

作廢一批已匯入：唯一索引 uq_import_sha_committed 的條件是 status = 'committed'，
改成 'voided' 就釋放了「同檔案同格式只能匯入一次」佔住的名額，同一個檔可以用
修好的欄位對照重匯一次。

不回滾資料：合約是跨批次累積的，哪一欄是哪一批寫的沒有記錄，假裝回滾得了
比不回滾危險。重匯時由 writing 的既有邏輯覆蓋同一張合約。

status 是 String(16) 沒有 constraint，多一個 'voided' 值不用改欄位，
只需要記下誰作廢、何時、為什麼 —— 與 export_record 的作廢同一套。

Revision ID: a3f5c28b91d4
Revises: c71f20a93b4e
Create Date: 2026-12-29
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = 'a3f5c28b91d4'
down_revision: Union[str, None] = 'c71f20a93b4e'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column('import_batch', sa.Column('voided_at', sa.DateTime(), nullable=True))
    op.add_column('import_batch', sa.Column('voided_by', sa.String(length=64), nullable=True))
    op.add_column('import_batch', sa.Column('void_reason', sa.String(length=255), nullable=True))


def downgrade() -> None:
    op.drop_column('import_batch', 'void_reason')
    op.drop_column('import_batch', 'voided_by')
    op.drop_column('import_batch', 'voided_at')

"""防重鍵加上 profile_code

一個 xlsm 檔裡有總表與週表兩張工作表，各自是一個 source profile、各自是一批
不同的資料。原本的唯一索引只有 file_sha256，於是第二張工作表上傳時會被當成
「這個檔案匯過了」而擋下來 —— 使用者只看到一行 flash，匯入紀錄裡什麼都沒有。

同一個檔案配同一個來源格式才算重複。

Revision ID: a1c7f3e9b204
Revises: be8bb9de0cf4
Create Date: 2026-12-23
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = 'a1c7f3e9b204'
down_revision: Union[str, None] = 'be8bb9de0cf4'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.drop_index('uq_import_sha_committed', table_name='import_batch')
    op.create_index(
        'uq_import_sha_committed',
        'import_batch',
        ['file_sha256', 'profile_code'],
        unique=True,
        sqlite_where=sa.text("status = 'committed'"),
        postgresql_where=sa.text("status = 'committed'"),
    )


def downgrade() -> None:
    op.drop_index('uq_import_sha_committed', table_name='import_batch')
    op.create_index(
        'uq_import_sha_committed',
        'import_batch',
        ['file_sha256'],
        unique=True,
        sqlite_where=sa.text("status = 'committed'"),
        postgresql_where=sa.text("status = 'committed'"),
    )

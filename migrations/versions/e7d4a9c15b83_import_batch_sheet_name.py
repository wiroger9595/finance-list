"""import_batch 記下來源工作表名稱

週表的期間寫在工作表名稱裡（如 20261212-20261218），而表名是人取的、會忘記改。
系統以上傳當下的日期推算期間，表名留著是為了在預覽頁比對示警 ——
「複製上週的檔忘記改表名」與「下週才補匯上週的檔」這兩種情況，都會把整期
資料記到錯的期間，而且資料本身看不出來。

Revision ID: e7d4a9c15b83
Revises: c3f81a62d90e
Create Date: 2026-12-23
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = 'e7d4a9c15b83'
down_revision: Union[str, None] = 'c3f81a62d90e'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    with op.batch_alter_table('import_batch') as batch_op:
        batch_op.add_column(sa.Column('sheet_name', sa.String(length=128), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table('import_batch') as batch_op:
        batch_op.drop_column('sheet_name')

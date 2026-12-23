"""sheet_index and display_name

對應 docs/superpowers/specs/2026-12-21-匯入預覽篩選-design.md 的 §1.3 與 §1.4，
spec 指定兩者合併為同一支 migration。

手寫而非照單全收 autogenerate 的輸出：MT5 的 model 已經在 models.py 裡，但它的
migration 刻意還沒套用（放在 migrations/pending/），所以 autogenerate 會誤判那
兩張表「尚未建立」而一併寫進來。這裡只留本次該做的兩個欄位。

Revision ID: be8bb9de0cf4
Revises: 7154b50d4c59
Create Date: 2026-12-22 11:33:38.277210
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = 'be8bb9de0cf4'
down_revision: Union[str, None] = '7154b50d4c59'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    # 畫面上的欄頭文字；normalized 的 key 仍是 target_field
    with op.batch_alter_table('field_mapping', schema=None) as batch_op:
        batch_op.add_column(sa.Column('display_name', sa.String(length=128), nullable=True))

    # 用位置取工作表（-1 = 最後一張），給名稱每期都變的週報表用
    with op.batch_alter_table('source_profile', schema=None) as batch_op:
        batch_op.add_column(sa.Column('sheet_index', sa.Integer(), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table('source_profile', schema=None) as batch_op:
        batch_op.drop_column('sheet_index')

    with op.batch_alter_table('field_mapping', schema=None) as batch_op:
        batch_op.drop_column('display_name')

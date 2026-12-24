"""user email

重設密碼改成寄一次性連結（docs/superpowers/specs/2026-12-24-重設密碼寄信-design.md），
所以要有地方放使用者的信箱。

nullable：既有帳號還沒有 email，不能擋著 migration 跑不過。新建帳號由
app/users.py 擋必填，舊帳號在帳號管理頁會被標成「未填 email」等人補。

Revision ID: b8c3f47d1e29
Revises: a7f2e91c3b05
Create Date: 2026-12-24
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = 'b8c3f47d1e29'
down_revision: Union[str, None] = 'a7f2e91c3b05'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column('user', sa.Column('email', sa.String(length=255), nullable=True))


def downgrade() -> None:
    op.drop_column('user', 'email')

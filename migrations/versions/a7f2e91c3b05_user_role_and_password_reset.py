"""user role and forced password reset

角色權限分級（docs/superpowers/specs/2026-12-24-角色權限分級-design.md）。

兩個欄位都帶 server_default，所以既有的列不必回填就是合法狀態：
role 預設 viewer 是 fail-closed —— 漏掉的帳號會是最小權限，不是最大。

robert 必須在這裡升成 admin：權責分離擋掉「自己確認自己上傳的批次」而且
連 admin 都擋，升級後他才能用 /users 開出第二個有審核權的帳號。沒有這一步，
上線後第一批資料就沒有任何人能確認匯入。

Revision ID: a7f2e91c3b05
Revises: 50c39dcaecac
Create Date: 2026-12-24
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = 'a7f2e91c3b05'
down_revision: Union[str, None] = '50c39dcaecac'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column(
        'user',
        sa.Column('role', sa.String(length=16), nullable=False, server_default='viewer'),
    )
    op.add_column(
        'user',
        sa.Column(
            'must_change_password',
            sa.Boolean(),
            nullable=False,
            server_default=sa.text('0'),
        ),
    )
    op.execute("UPDATE \"user\" SET role = 'admin' WHERE username = 'robert'")


def downgrade() -> None:
    op.drop_column('user', 'must_change_password')
    op.drop_column('user', 'role')

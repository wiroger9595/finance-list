"""user avatar

頭像存 DB 而不是磁碟：Render 免費方案沒有持久磁碟，重新部署就沒了。
獨立一張表而不是在 user 上加 BLOB 欄位 —— 每個請求都要撈 user，BLOB 在
同一張表上的話每次都會把圖片一起拉回來（與 import_file 同一套理由）。

user.avatar_token 是圖片內容的雜湊前 16 碼，拿來當網址上的版本；NULL 代表
沒有頭像。一個欄位同時回答「有沒有」與「是哪一張」——用流水號的話，移除頭像
要讓舊網址失效就得往上加，可是那又讓「有沒有」永遠是真。

Revision ID: b7e4d1a2f903
Revises: a3f5c28b91d4
Create Date: 2026-12-30
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = 'b7e4d1a2f903'
down_revision: Union[str, None] = 'a3f5c28b91d4'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column('user', sa.Column('avatar_token', sa.String(length=16), nullable=True))
    op.create_table(
        'user_avatar',
        sa.Column('user_id', sa.Integer(), nullable=False),
        sa.Column('content', sa.LargeBinary(), nullable=False),
        sa.Column('content_type', sa.String(length=64), nullable=False),
        sa.Column('updated_at', sa.DateTime(), nullable=False),
        sa.ForeignKeyConstraint(['user_id'], ['user.id'], ondelete='CASCADE'),
        sa.PrimaryKeyConstraint('user_id'),
    )


def downgrade() -> None:
    op.drop_table('user_avatar')
    op.drop_column('user', 'avatar_token')

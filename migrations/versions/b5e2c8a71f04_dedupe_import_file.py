"""import_file 改以內容雜湊為主鍵，同一份檔案只存一次

一個 xlsm 裡有總表與週表兩張工作表，各自用一個來源格式匯入 —— 那是兩個批次、
同一份內容。原本主鍵是 batch_id，於是 59 KB 的檔案存了兩遍。

搬資料的規則：同一個 sha256 取最小的 batch_id 那一筆（內容一樣，取誰都可以，
固定取法只是為了可重現）。

Revision ID: b5e2c8a71f04
Revises: 297372c4f525
Create Date: 2026-12-23
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = 'b5e2c8a71f04'
down_revision: Union[str, None] = '297372c4f525'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        'import_file_new',
        sa.Column('sha256', sa.String(length=64), nullable=False),
        sa.Column('content', sa.LargeBinary(), nullable=False),
        sa.Column('content_type', sa.String(length=128), nullable=True),
        sa.Column('created_at', sa.DateTime(), nullable=False),
        sa.PrimaryKeyConstraint('sha256'),
    )
    op.execute(
        """
        INSERT INTO import_file_new (sha256, content, content_type, created_at)
        SELECT b.file_sha256, f.content, f.content_type, b.uploaded_at
        FROM import_file f
        JOIN import_batch b ON b.id = f.batch_id
        WHERE f.batch_id = (
            SELECT MIN(f2.batch_id) FROM import_file f2
            JOIN import_batch b2 ON b2.id = f2.batch_id
            WHERE b2.file_sha256 = b.file_sha256
        )
        """
    )
    op.drop_table('import_file')
    op.rename_table('import_file_new', 'import_file')


def downgrade() -> None:
    op.create_table(
        'import_file_old',
        sa.Column('batch_id', sa.Integer(), nullable=False),
        sa.Column('content', sa.LargeBinary(), nullable=False),
        sa.Column('content_type', sa.String(length=128), nullable=True),
        sa.ForeignKeyConstraint(['batch_id'], ['import_batch.id'], ondelete='CASCADE'),
        sa.PrimaryKeyConstraint('batch_id'),
    )
    # 退回去就是把同一份內容再複製給每一個批次
    op.execute(
        """
        INSERT INTO import_file_old (batch_id, content, content_type)
        SELECT b.id, f.content, f.content_type
        FROM import_batch b JOIN import_file f ON f.sha256 = b.file_sha256
        """
    )
    op.drop_table('import_file')
    op.rename_table('import_file_old', 'import_file')

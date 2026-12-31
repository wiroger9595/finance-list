"""contract amount raw and override

總表的金額欄有非美元的寫法（'HK30' 是港幣），而 money transform 解不出來就
整列進不去 —— 不只是金額空白，是客戶、進場日、紅利日跟著消失（見
importing/service.py：map_row 失敗的列只寫 import_error_row）。

所以金額那一格改走 money_text：解得出照舊存 amount_usd，解不出把原文存進
amount_raw，列照常進來。倍數不猜（HK30 是 30 還是 300 只有 Eda 知道），
美元金額由人填進 override_amount_usd，與 override_fx_rate 同一條線。

**既有資料要重匯一次**：先前被擋掉的那些列從來沒有寫進 contract，這支
migration 只開欄位，不會把它們變出來。

Revision ID: a4f72c9b015e
Revises: b7c3f81d6e92
Create Date: 2026-12-31
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = 'a4f72c9b015e'
down_revision: Union[str, None] = 'b7c3f81d6e92'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    with op.batch_alter_table('contract', schema=None) as batch:
        batch.add_column(sa.Column('amount_raw', sa.String(length=32), nullable=True))
        batch.add_column(sa.Column('override_amount_usd', sa.BigInteger(), nullable=True))

    # 對照設定是資料不是程式，不動的話新的 transform 永遠不會被用到 ——
    # 下一次匯入還是會把 'HK30' 那列擋掉，而且沒有人會知道為什麼沒生效。
    # 只動金額那一欄，其他 money 欄位（紅利、小計…）維持嚴格報錯。
    op.execute(
        "UPDATE field_mapping SET transform = 'money_text' "
        "WHERE target_field = 'amount_usd' AND transform = 'money'"
    )


def downgrade() -> None:
    op.execute(
        "UPDATE field_mapping SET transform = 'money' "
        "WHERE target_field = 'amount_usd' AND transform = 'money_text'"
    )
    with op.batch_alter_table('contract', schema=None) as batch:
        batch.drop_column('override_amount_usd')
        batch.drop_column('amount_raw')

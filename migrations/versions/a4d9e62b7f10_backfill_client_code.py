"""backfill client code

補 f2a61c84de95 沒填成功的 contract.client_code。

那支 migration 的順序錯了：它先重建 client 表（把 code 改成 NOT NULL），
再照 contract.client_id 回填。但 app/db.py 把 PRAGMA foreign_keys=ON 掛在
Engine 上，重建時舊的 client 表一被 drop，contract.client_id 的
ON DELETE SET NULL 就整欄清空 —— 回填語句於是一筆都對不到，而且不報錯。
（f2a61c84de95 的順序已經修好，新環境不會再踩到；這一支是給已經跑過它的
資料庫補資料。）

靠 client_name 對回去：那是匯入檔上的原文，從頭到尾沒有被動過。現有 105 位
客戶的姓名兩兩互異，所以對得乾淨。

只補 client_code 還是空的那些列，已經有值的不碰 —— 這支 migration 要能重跑。

Revision ID: a4d9e62b7f10
Revises: f2a61c84de95
Create Date: 2026-12-30
"""
from typing import Sequence, Union

from alembic import op


revision: str = 'a4d9e62b7f10'
down_revision: Union[str, None] = 'f2a61c84de95'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.execute(
        "UPDATE contract SET client_code = ("
        "  SELECT code FROM client WHERE client.name = contract.client_name"
        ") WHERE client_code IS NULL AND client_name IS NOT NULL"
    )


def downgrade() -> None:
    # 補資料沒有「退回去」可言：把它清空反而會把 f2a61c84de95 之後正常建立的
    # 關聯一起砍掉。
    pass

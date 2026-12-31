"""export line remembers the payout date

週表快照（weekly_report / weekly_payout）2026-12-31 拔掉，發放改成每次從總表
現算。少了快照就少了主鍵 —— export_line.source_id 原本指的是 weekly_payout
的一列，那一列自己帶著期別，所以「這筆出過沒」只問 (來源列, 金額欄) 就夠。

現在 source_id 只能放合約，而同一張合約每個月都發一次。不把發放日一起存起來
的話，第一期匯出之後往後每一期都會被當成「已匯出」，被「只匯沒出過的」整批
濾掉 —— 錢就漏發了。

存發放日而不是期別起日：期間可以手動指定成跨月的長區間，那時同一張合約在
同一個區間裡會同時有紅利列與業績3% 列。兩者的發放日永遠不同（紅利要進場滿
一個月，業績是進場滿七天），所以 (合約, 發放日) 分得開，(合約, 期別) 分不開。

**既有的 98 列不回填。** 它們的 source_id 是舊快照的 id，而快照已經沒了，
對應關係救不回來（export_record 只存 sha256，推不回原本的內容）。留成
payout_date IS NULL：新的查詢一律帶發放日，所以它們永遠不會被誤判成某張
合約已匯出 —— 這是刻意的，寧可 12/29 那三份檔少一次重複提醒，也不能讓
某張合約因為撞到舊 id 而被當成已發過。

兩張快照表在這支一起 drop。正式資料庫上它們已經被手動刪掉了，所以用
reflection 確認存在才 drop —— 直接 drop 會在正式環境炸在「表不存在」。

Revision ID: d2f41b8c90ae
Revises: f91d4c2e7a60
Create Date: 2026-12-31
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = 'd2f41b8c90ae'
down_revision: Union[str, None] = 'f91d4c2e7a60'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

_OLD_INDEX = ("source_kind", "source_id", "amount_field")
_NEW_INDEX = ("source_kind", "source_id", "payout_date", "amount_field")
_SNAPSHOT_TABLES = ("weekly_payout", "weekly_report")   # payout 先走，它有 FK 指向 report


def _existing() -> set[str]:
    return set(sa.inspect(op.get_bind()).get_table_names())


def upgrade() -> None:
    op.add_column("export_line", sa.Column("payout_date", sa.Date(), nullable=True))
    op.drop_index("ix_export_line_source", table_name="export_line")
    op.create_index("ix_export_line_source", "export_line", list(_NEW_INDEX))

    tables = _existing()
    for name in _SNAPSHOT_TABLES:
        if name in tables:
            op.drop_table(name)


def downgrade() -> None:
    """快照表不還原 —— 裡面的資料回不來，空殼比沒有更糟。

    還原成空表的話，週表頁會以為每一期都「還沒定案」，而那份程式已經不存在了。
    降版只把 export_line 退回去，兩張表留給 c71f20a93b4e 那支負責。
    """
    op.drop_index("ix_export_line_source", table_name="export_line")
    op.create_index("ix_export_line_source", "export_line", list(_OLD_INDEX))
    op.drop_column("export_line", "payout_date")

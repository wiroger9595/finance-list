"""contract identity is the id

拿掉 uq_contract_identity (buy_account, trade_date)。

Eda 的總表同一個買入帳號、同一個進場日會有好幾列：分批進場（50183 在
2026-10-21 有四筆，5/14/2/3 萬美元各一筆），以及出金列與它對應的入金列共用
那一天。這條約束把 372 列的總表擋成 350 張合約，21 列靜靜消失 —— 匯入回報
「成功」，而那 21 列連一行錯誤訊息都沒有。

不改成更寬的自然鍵，是因為檔案裡根本沒有：
    (帳號, 進場日)              相異 350 / 重複 13 組
    (帳號, 進場日, 單號)         相異 360 / 重複  7 組   ← 29 列沒有單號
    (帳號, 進場日, 金額)         相異 363 / 重複  6 組
    (帳號, 進場日, 單號, 金額)    相異 367 / 重複  3 組
身分因此由自增的 contract.id 承擔，重匯改成全量重建（見
importing/writing.write_records）。

**這支只拿掉約束，不會把那 21 列變出來** —— 要重匯一次才有。

Revision ID: e3b7c05a4821
Revises: a4f72c9b015e
Create Date: 2026-12-31
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = 'e3b7c05a4821'
down_revision: Union[str, None] = 'a4f72c9b015e'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    # SQLite 不能 DROP CONSTRAINT，batch_alter_table 會照 models 的定義重建整張
    # 表再把資料搬過去。後來用 ALTER 加的三欄（client_code / amount_raw /
    # override_amount_usd）也在 models 上，會跟著過去 —— test_schema 的
    # 「head 之後沒有 pending」那條會釘住這件事。
    # batch_alter_table 在 SQLite 上是「建新表→搬資料→**DROP 舊表**→改名」，
    # 而 contract_lots 與 weekly_payout 掛的是 ON DELETE CASCADE —— 那個 DROP
    # 會把它們整批帶走。2026-12-31 在正式庫上實際發生過：308 筆手數與 106 筆
    # 週表快照就是這樣沒的。
    op.execute("PRAGMA foreign_keys=OFF")
    with op.batch_alter_table('contract', schema=None) as batch:
        batch.drop_constraint('uq_contract_identity', type_='unique')
    op.execute("PRAGMA foreign_keys=ON")


def downgrade() -> None:
    # 回頭時同帳號同日可能已經有多列，建不回唯一索引 —— 先留著那幾列，由人
    # 決定每組保留哪一列。靜靜刪掉是在丟錢。
    duplicates = op.get_bind().execute(sa.text(
        "SELECT count(*) FROM (SELECT 1 FROM contract"
        " GROUP BY buy_account, trade_date HAVING count(*) > 1)"
    )).scalar_one()
    if duplicates:
        raise RuntimeError(
            f"有 {duplicates} 組 (買入帳號, 進場日) 重複，無法還原唯一約束。"
            "請先決定每組要留哪一列再 downgrade。"
        )
    with op.batch_alter_table('contract', schema=None) as batch:
        batch.create_unique_constraint('uq_contract_identity',
                                       ['buy_account', 'trade_date'])

"""backfill export lines for pre-tracking exports

逐列追蹤（export_line）是 2026-12-23 傍晚才加的，但那天早上已經做過 5 次匯出。
那些匯出只寫了 export_record —— 當時的程式還不會在來源列上蓋 export_code，
也沒有 export_line。於是 50c39dcaecac 的回填（它讀的是 export_code）掃到零筆，
總表與週表至今顯示「尚未匯出」，即使 /exports 上看得到紀錄。

這支從 export_record 這一端回填。推定的依據是 row_count 等於該來源表的
總筆數 —— 也就是那次匯出帶走了全部的列。對不上的紀錄一律跳過，寧可少回填
也不要編造出錯誤的對應：export_line 會讓「排除已匯出」把列濾掉，填錯等於
讓真的該出的錢出不去。

amount_field 取自 export_record 自己記的值，不是補 NULL。50c39dcaecac 在這裡
補了 NULL，而週表列表頁查的是 DEFAULT_AMOUNT_FIELD —— NULL 永遠對不上，
回填出來的資料查不到。那支已經套用過，改它不會重跑，所以在這裡一併解決。

Revision ID: d4a1b6e85c37
Revises: b8c3f47d1e29
Create Date: 2026-12-24
"""
from typing import Sequence, Union

from alembic import op


revision: str = 'd4a1b6e85c37'
down_revision: Union[str, None] = 'b8c3f47d1e29'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


# created_at 沿用 export_record 的時間，不用 current_timestamp：這些列代表的是
# 當初那次匯出，不是今天這支 migration。downgrade 也靠這個特徵認出它們 ——
# 正常流程寫入時 export_line 的時間是 record_lines 當下算的，跟 export_record
# 的建立時間不會相同。
_BACKFILL = """
    insert into export_line (export_code, source_kind, source_id, amount_field, created_at)
    select r.code, '{kind}', s.id, r.amount_field, r.created_at
    from export_record r
    cross join {table} s
    where r.source = '{source}'
      and r.row_count = (select count(*) from {table})
      and not exists (
          select 1 from export_line l where l.export_code = r.code
      )
"""


def upgrade() -> None:
    op.execute(_BACKFILL.format(kind='contract', table='contract', source='contracts'))
    op.execute(_BACKFILL.format(kind='period', table='bonus_period', source='periods'))


def downgrade() -> None:
    op.execute("""
        delete from export_line
        where id in (
            select l.id from export_line l
            join export_record r on r.code = l.export_code
            where l.created_at = r.created_at
        )
    """)

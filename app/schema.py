"""開機時檢查資料表是不是最新的。

起因：`--reload` 只重載 Python 程式碼，不會重跑 run.sh 裡的 alembic upgrade。
開著 server 的期間新增了 migration，程式碼會比資料表新，然後在某個人點到
某一頁時爆 `no such column`——錯誤訊息跟真正的原因差了十萬八千里。

寧可開不起來也不要半殘地跑：schema 對不上的服務，健康檢查通過只是在騙人。
"""

from __future__ import annotations

from alembic.config import Config
from alembic.runtime.migration import MigrationContext
from alembic.script import ScriptDirectory
from sqlalchemy import create_engine, inspect
from sqlalchemy.engine import Engine

from app.config import BASE_DIR, get_settings


def pending_revisions(engine: Engine | None = None) -> list[str]:
    """資料表落後的 migration，新到舊。最新就是空的。

    拿不到「基準」就回空的，不擋啟動：

    - 沒有 alembic_version 表 → 這個 DB 不是 alembic 建的（測試用
      Base.metadata.create_all），拿不到基準就無從比較。
    - 連線失敗 → 那是另一個問題，讓它用原本的方式報錯，不要被包裝成
      「版本落後」誤導人。

    但**讀不到 migration 腳本就讓它炸**。回空的在呼叫端的意思是「版本是最新
    的」，而這個情況是確定有基準、只是拿不到 head —— 那是設定壞了。原本連這個
    也一起吞掉，於是正式環境（最需要這道檢查的地方）反而最可能靜悄悄關掉它。
    """
    # 不用 app.db.engine：那個在 import 當下就綁死了連線字串，而測試是在
    # 之後才把 settings 指到自己的暫存 DB —— 用它會變成每個測試都去連正式庫。
    # 開機只檢查一次，為此開一條連線不值得心疼。
    if engine is None:
        settings = get_settings()
        engine = create_engine(settings.database_url, connect_args=settings.connect_args)
    try:
        with engine.connect() as conn:
            if not inspect(conn).has_table("alembic_version"):
                return []
            current = MigrationContext.configure(conn).get_current_revision()
    except Exception:
        return []

    if current is None:
        return []

    config = Config(str(BASE_DIR / "alembic.ini"))
    # ini 裡已經是 %(here)s/migrations，這裡再明寫一次絕對路徑：這道檢查壞掉的
    # 方式是回報「版本是最新的」，不值得再賭一次路徑解析
    config.set_main_option("script_location", str(BASE_DIR / "migrations"))
    script = ScriptDirectory.from_config(config)
    head = script.get_current_head()
    if head is None or head == current:
        return []

    # iterate_revisions 從 head 往回走到 current，含 head 不含 current
    return [rev.revision for rev in script.iterate_revisions(head, current)]


def describe_pending(revisions: list[str]) -> str:
    listed = "\n".join(f"  - {rev}" for rev in revisions)
    return (
        f"資料表落後 {len(revisions)} 支 migration，拒絕啟動：\n"
        f"{listed}\n\n"
        "程式碼比資料表新，硬跑下去會在某個頁面爆 no such column。\n"
        "執行 ./run.sh dev（它會自己套用），或直接跑：\n"
        "  .venv/bin/python -m alembic upgrade head"
    )

"""真的把 migration 跑起來，驗它有沒有把該清的清乾淨。

只有這一組測試會執行 migrations/ 底下的 SQL —— 其餘測試都靠
Base.metadata.create_all 建表，那條路徑永遠看不到「清資料」這一類步驟做對沒有。

為什麼值得花這個時間：8cca9d8b7462 刻意刪掉 contract 與 bonus_period 的所有列，
而兩張表的 id 都是 SQLite 的 rowid alias，清空後重新從 1 發。export_line.source_id
是裸 Integer 沒有 FK（見 models.ExportLine），指不到的列不會被任何約束擋下 ——
它只會靜靜地指到重匯後剛好拿到同一個 id 的另一張合約。
"""

from __future__ import annotations

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, text

from app.config import BASE_DIR

# 這支就是會清資料的那一支，以及它的前一支
REVISION = "8cca9d8b7462"
PARENT = "35f73e7d069c"


@pytest.fixture
def at_parent(tmp_path, monkeypatch):
    """一個停在前一支 revision 的 DB，連同 alembic 設定一起給出去。

    env.py 抓的是 app.db.engine（模組層，import 時就建好了），不換掉的話
    migration 會跑到前一個測試的 DB 去。
    """
    import app.db

    engine = create_engine(f"sqlite:///{tmp_path}/migrate.db", future=True)
    monkeypatch.setattr(app.db, "engine", engine)

    config = Config(str(BASE_DIR / "alembic.ini"))
    # ini 裡是相對路徑，而 alembic 解析它是相對 cwd 不是 ini 自己的位置
    config.set_main_option("script_location", str(BASE_DIR / "migrations"))
    command.upgrade(config, PARENT)

    yield engine, config
    engine.dispose()


def _seed_an_exported_contract(engine) -> None:
    """一張合約、一次匯出、一列綁在那張合約上的 export_line。"""
    with engine.begin() as conn:
        conn.execute(text(
            "INSERT INTO contract (id, buy_account, trade_date, created_at, updated_at)"
            " VALUES (1, '0012345', '2026-04-01', '2026-04-01 00:00:00',"
            " '2026-04-01 00:00:00')"
        ))
        conn.execute(text(
            "INSERT INTO export_record (id, code, file_name, kind, source, file_format,"
            " row_count, content_sha256, status, created_at, created_by)"
            " VALUES (1, 'EX-20260401-001', 'data-20260401-120000-001.csv', 'data',"
            " 'contract', 'csv', 1, 'deadbeef', 'generated', '2026-04-01 12:00:00',"
            " 'robert')"
        ))
        conn.execute(text(
            "INSERT INTO export_line (id, export_code, source_kind, source_id,"
            " amount_field, created_at)"
            " VALUES (1, 'EX-20260401-001', 'contract', 1, NULL,"
            " '2026-04-01 12:00:00')"
        ))


def _count(engine, table: str) -> int:
    with engine.connect() as conn:
        return conn.execute(text(f"SELECT count(*) FROM {table}")).scalar_one()


def test_clearing_contracts_also_clears_the_export_lines_pointing_at_them(at_parent):
    """合約被清掉，指著它們的匯出列不能留下來。

    留下來的話重匯之後新的 contract id=1 會對上這列，exported_lookup 回報
    「已匯出 + 舊編號」。週表那一側更糟：操作者照提示選「只匯沒出過的」，
    _apply_exported 會把這些從未匯出過的列整批濾掉，錢就漏發了 —— 正是
    ExportLine 的 docstring 自己寫明最怕的那個情境。
    """
    engine, config = at_parent
    _seed_an_exported_contract(engine)

    command.upgrade(config, REVISION)

    assert _count(engine, "export_line") == 0, "合約清光了，指著它們的 export_line 卻還在"


def test_the_matching_export_records_go_too(at_parent):
    """匯出紀錄說它帶走了 N 列，回頭就得查得到 N 列。

    留著一份 row_count=1 卻一列也查不到的 generated 紀錄，操作者在匯出頁還是會
    看到一份可以「確認已上傳 CRM」的檔，點進去卻是空的。這批紀錄帶走的本來就是
    這支 migration 要丟掉的測試資料，沒有留著的意義。
    """
    engine, config = at_parent
    _seed_an_exported_contract(engine)

    command.upgrade(config, REVISION)

    assert _count(engine, "export_record") == 0

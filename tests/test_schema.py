"""開機時的 schema 版本檢查。

這東西的價值在於「不確定時不要擋」與「確定落後時一定要擋」兩邊都成立 ——
擋太兇會讓測試與全新環境起不來，擋太鬆就回到原本那個「點到某頁才爆
no such column」的狀況。
"""

from __future__ import annotations

import pytest
from sqlalchemy import create_engine, text

from app.schema import describe_pending, pending_revisions

# 實際存在於 migrations/versions 的一支舊 revision（export_line）
OLD_REVISION = "50c39dcaecac"


def _engine_at(tmp_path, revision: str | None):
    """建一個假裝停在某個 revision 的空 DB。

    不跑真的 migration：這裡要驗的是「比對版本」這件事，不是 migration 本身
    跑不跑得起來，塞一張 alembic_version 就夠，而且快得多。
    """
    engine = create_engine(f"sqlite:///{tmp_path}/schema.db")
    with engine.begin() as conn:
        if revision is not None:
            conn.execute(
                text("create table alembic_version (version_num varchar(32) not null)")
            )
            conn.execute(text("insert into alembic_version values (:r)"), {"r": revision})
    return engine


def test_a_database_without_alembic_version_is_not_blocked(tmp_path):
    """測試用 Base.metadata.create_all 建表，沒有基準可比 —— 不能擋。

    這條顧的是全套測試：擋下去的話每個用到 client fixture 的測試都會起不來。
    """
    assert pending_revisions(_engine_at(tmp_path, None)) == []


def test_a_database_behind_head_lists_what_is_missing(tmp_path):
    pending = pending_revisions(_engine_at(tmp_path, OLD_REVISION))

    assert pending, "停在舊 revision 就該回報落後"
    assert OLD_REVISION not in pending, "落後清單是「還沒套的」，不含目前這支"


def test_a_database_at_head_has_nothing_pending(tmp_path):
    from alembic.config import Config
    from alembic.script import ScriptDirectory

    from app.config import BASE_DIR

    head = ScriptDirectory.from_config(
        Config(str(BASE_DIR / "alembic.ini"))
    ).get_current_head()

    assert pending_revisions(_engine_at(tmp_path, head)) == []


def test_an_unreadable_database_is_not_blocked(tmp_path):
    """連不上是另一個問題，讓它用原本的方式報錯，不要被包裝成「版本落後」。"""
    broken = create_engine("sqlite:///file:nope?mode=ro&uri=true")
    assert pending_revisions(broken) == []


def test_the_message_says_how_many_and_how_to_fix_it():
    message = describe_pending(["aaa111", "bbb222"])

    assert "2 支" in message
    assert "aaa111" in message and "bbb222" in message
    # 光說壞了沒用，要講下一步怎麼做
    assert "alembic upgrade head" in message


def test_the_check_does_not_depend_on_the_working_directory(tmp_path, monkeypatch):
    """換個工作目錄起服務，這道閘門不能就這樣關掉。

    alembic.ini 寫的是 script_location = migrations，而 alembic 解析相對路徑是
    相對 cwd 不是 ini 自己的位置。run.sh 有 cd 所以本機沒事，但 Render 的 start
    command、沒設 WorkingDirectory 的 systemd 都不在 repo root —— 那裡正是最
    需要這道檢查的地方。
    """
    engine = _engine_at(tmp_path, OLD_REVISION)
    monkeypatch.chdir(tmp_path)

    assert pending_revisions(engine), "換個 cwd 就查不出落後，等於這道閘門沒開"


def test_unreadable_migration_scripts_are_not_reported_as_up_to_date(
    tmp_path, monkeypatch
):
    """讀不到腳本就讓它炸，不要回報「版本是最新的」。

    回空的代表「不確定，不擋」，而這裡是確定有基準（DB 裡有 alembic_version）
    卻拿不到 head —— 那是設定壞了，不是版本沒落後。
    """
    import app.schema

    monkeypatch.setattr(app.schema, "BASE_DIR", tmp_path / "沒有這個目錄")

    with pytest.raises(Exception):
        pending_revisions(_engine_at(tmp_path, OLD_REVISION))

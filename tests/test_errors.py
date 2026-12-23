"""釘住兩種後端的錯誤訊息格式。

這些字串是從真實的 SQLite 與 Turso 實際跑出來的。libsql 哪天改了訊息格式，
這裡會先掛掉 —— 那比在正式環境看到「重複匯入變成 500 錯誤」好得多。
"""

from __future__ import annotations

import pytest
from sqlalchemy.exc import IntegrityError

from app.errors import is_foreign_key_violation, is_unique_violation

# 本機 SQLite（stdlib sqlite3）
SQLITE_UNIQUE = "UNIQUE constraint failed: import_batch.file_sha256"
# Turso（libsql_experimental，裸 ValueError，Hrana 協定包了兩層）
TURSO_UNIQUE = (
    'Hrana: `stream error: `Error { message: "SQLite error: UNIQUE constraint '
    'failed: import_batch.file_sha256", code: "SQLITE_CONSTRAINT" }`'
)


def as_integrity_error(message: str) -> IntegrityError:
    return IntegrityError("INSERT ...", {}, Exception(message))


def test_sqlite_integrity_error_is_recognised():
    assert is_unique_violation(as_integrity_error(SQLITE_UNIQUE))


def test_turso_bare_value_error_is_recognised():
    # 關鍵案例：libsql 沒有 DBAPI 例外階層，SQLAlchemy 包不成 IntegrityError
    assert is_unique_violation(ValueError(TURSO_UNIQUE))


def test_foreign_key_violation_is_told_apart():
    assert is_foreign_key_violation(ValueError("FOREIGN KEY constraint failed"))
    assert not is_unique_violation(ValueError("FOREIGN KEY constraint failed"))


@pytest.mark.parametrize(
    "exc",
    [
        ValueError("金額無法解析：'abc'"),       # mapper 丟的，跟 DB 無關
        ValueError("Hrana: connection closed"),  # 連線問題，不是約束違反
        RuntimeError(SQLITE_UNIQUE),             # 訊息像但型別不對
        TypeError("UNIQUE constraint failed"),
    ],
)
def test_unrelated_errors_are_not_mistaken_for_constraint_violations(exc):
    # ValueError 太通用，不能見到就當資料庫錯誤
    assert not is_unique_violation(exc)

"""跨後端的資料庫錯誤判斷。

本機 SQLite 和 Turso 對同一個違反唯一約束的情況會丟出完全不同的東西：

    SQLite : sqlalchemy.exc.IntegrityError
             'UNIQUE constraint failed: import_batch.file_sha256'
    Turso  : builtins.ValueError
             Hrana: `stream error: `Error { message: "SQLite error: UNIQUE
             constraint failed: import_batch.file_sha256" ...

原因是 libsql_experimental 只有一個 Error 類別，沒有實作 DBAPI 2.0 的例外
階層，SQLAlchemy 因此無從把它包成 IntegrityError。

所以只能認訊息字串。這是技術債：libsql 改了訊息格式就會失效，
tests/test_errors.py 用兩種後端的真實訊息釘住這件事，改壞了會有測試掛掉。
"""

from __future__ import annotations

from sqlalchemy.exc import IntegrityError

UNIQUE_MARKER = "UNIQUE constraint failed"
FOREIGN_KEY_MARKER = "FOREIGN KEY constraint failed"


def _message_of(exc: BaseException) -> str:
    # IntegrityError 的細節在 orig 裡，裸 ValueError 則是自己的 str
    parts = [str(exc)]
    orig = getattr(exc, "orig", None)
    if orig is not None:
        parts.append(str(orig))
    return " ".join(parts)


def _looks_like_db_error(exc: BaseException) -> bool:
    # ValueError 太通用，不能見到就當資料庫錯誤 —— 必須配合訊息標記一起判斷
    return isinstance(exc, (IntegrityError, ValueError))


def is_unique_violation(exc: BaseException) -> bool:
    """這個例外是不是「違反唯一約束」？兩種後端都認得。"""
    return _looks_like_db_error(exc) and UNIQUE_MARKER in _message_of(exc)


def is_foreign_key_violation(exc: BaseException) -> bool:
    return _looks_like_db_error(exc) and FOREIGN_KEY_MARKER in _message_of(exc)

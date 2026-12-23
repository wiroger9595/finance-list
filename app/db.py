"""SQLAlchemy engine 與 session。

本機 SQLite 的兩個預設值對這個系統是錯的，每條連線都要改掉：
foreign_keys 預設關閉（外鍵約束形同虛設），journal_mode 預設 delete
（讀寫互鎖，匯入大檔時網頁會卡住）。

Turso 不走這段：那邊的 connection 不是 sqlite3 模組的，而且伺服器端本來就
已經是 foreign_keys=1 / journal_mode=wal，PRAGMA 由我們這邊設也沒有意義。
"""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path

from sqlalchemy import create_engine, event
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session, sessionmaker

from app.config import get_settings


def _build_engine() -> Engine:
    settings = get_settings()
    if settings.is_local_sqlite:
        path = settings.database_url.removeprefix("sqlite:///")
        if path != ":memory:":
            Path(path).parent.mkdir(parents=True, exist_ok=True)
    return create_engine(
        settings.database_url, connect_args=settings.connect_args, future=True
    )


engine = _build_engine()
SessionLocal = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)


@event.listens_for(Engine, "connect")
def _sqlite_pragmas(dbapi_connection, connection_record) -> None:
    # 只認 stdlib sqlite3 的連線；libsql 的 connection 模組不同，會略過
    if not type(dbapi_connection).__module__.startswith("sqlite3"):
        return
    cur = dbapi_connection.cursor()
    cur.execute("PRAGMA foreign_keys=ON")
    cur.execute("PRAGMA journal_mode=WAL")
    cur.execute("PRAGMA busy_timeout=5000")
    cur.close()


def get_session() -> Iterator[Session]:
    """FastAPI dependency。"""
    session = SessionLocal()
    try:
        yield session
    finally:
        session.close()

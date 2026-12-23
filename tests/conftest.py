from __future__ import annotations

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker

from app.config import get_settings
from app.models import Base, User


@pytest.fixture(autouse=True)
def _isolated_settings(tmp_path, monkeypatch):
    """每個測試用自己的本機 DB，不碰開發用的 data/，也不碰 Turso。"""
    monkeypatch.setenv("FL_SECRET_KEY", "test-secret-not-for-production")
    monkeypatch.setenv("FL_DATABASE_URL", f"sqlite:///{tmp_path}/test.db")
    # 開發機的 .env 有 Turso 設定，不擋掉的話整套測試會打到雲端：慢又吃額度
    monkeypatch.delenv("DB_URL", raising=False)
    monkeypatch.delenv("DB_TOKEN", raising=False)
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


@pytest.fixture
def engine(tmp_path):
    eng = create_engine(f"sqlite:///{tmp_path}/test.db", future=True)
    Base.metadata.create_all(eng)
    yield eng
    eng.dispose()


@pytest.fixture
def session(engine) -> Session:
    maker = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
    with maker() as s:
        yield s


@pytest.fixture
def client(session, monkeypatch):
    from fastapi.testclient import TestClient

    from app.db import get_session
    from app.main import app

    app.dependency_overrides[get_session] = lambda: session
    with TestClient(app) as c:
        yield c
    app.dependency_overrides.clear()


@pytest.fixture
def user(session) -> User:
    from app.auth import hash_password

    u = User(username="robert", password_hash=hash_password("correct-horse-battery"),
             display_name="Robert")
    session.add(u)
    session.commit()
    return u

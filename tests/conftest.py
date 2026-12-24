from __future__ import annotations

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker

from app.config import get_settings
from app.models import Base, User

# 既有測試各自寫死這組密碼在自己的 login() helper 裡，別改
PASSWORD = "correct-horse-battery"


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
    # app.db 把 PRAGMA foreign_keys=ON 掛在 Engine 類別上，所以它對這裡建的
    # engine 也生效 —— 但要它先被 import 過。不 import 的話，單獨跑某個檔時
    # FK 是關的、全套跑時是開的，同一個測試的約束強度會隨執行順序變動
    import app.db  # noqa: F401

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
def make_user(session):
    """建一個指定角色的帳號。密碼一律是 PASSWORD。"""
    from app.auth import hash_password

    def _make(username: str, role: str = "admin", **kwargs) -> User:
        u = User(
            username=username,
            password_hash=hash_password(PASSWORD),
            display_name=username.title(),
            role=role,
            **kwargs,
        )
        session.add(u)
        session.commit()
        return u

    return _make


@pytest.fixture
def user(make_user) -> User:
    # 預設是 admin：絕大多數既有測試只是要「有人登入」，不是要測權限。
    # 權限本身由 test_permissions.py 與 test_rbac_routes.py 負責
    return make_user("robert")

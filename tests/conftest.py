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


@pytest.fixture
def outbox(monkeypatch):
    """攔下寄出去的信。測試要能斷言「寄了什麼給誰」，而不是只看有沒有爆炸。"""
    from app.mailer import get_mailer
    from app.main import app

    sent: list[dict] = []

    class Collecting:
        def send(self, *, to: str, subject: str, body: str) -> None:
            sent.append({"to": to, "subject": subject, "body": body})

    app.dependency_overrides[get_mailer] = lambda: Collecting()
    yield sent
    app.dependency_overrides.pop(get_mailer, None)


@pytest.fixture
def apply_default_mapping():
    """用 profile 的預設配對直接走完對照那一步。

    多數既有測試要測的不是對照本身，而是對照之後的事 —— 這個 helper 讓它們
    不用在每個測試裡重寫一次配對。
    """
    from app.importing.service import apply_mapping, default_pairs

    def _apply(session, staged, actor: str = "robert"):
        profile = staged.batch.profile
        pairs, _ = default_pairs(session, profile, staged.columns)
        return apply_mapping(session, staged.batch.id, pairs=pairs, actor=actor)

    return _apply

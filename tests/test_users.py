"""帳號管理、兩道護欄，以及強制改密碼。

密碼相關的測試也放這裡而不是另開 test_auth.py：強制改密碼是 admin 重設
密碼的配套，兩件事分開看都講不完整。
"""

from __future__ import annotations

import pytest
from sqlalchemy import select

from app import users
from app.auth import verify_password
from app.models import AuditLog, User
from tests.conftest import PASSWORD

NEW_PASSWORD = "another-correct-horse"


def login(client, username="robert", password=PASSWORD):
    return client.post(
        "/login", data={"username": username, "password": password},
        follow_redirects=False,
    )


# ---- service 層 ----


def _create(session, actor, **kwargs):
    kwargs.setdefault("username", "wendy")
    kwargs.setdefault("display_name", "Wendy")
    kwargs.setdefault("email", "wendy@bksmarkets.com")
    kwargs.setdefault("role", "reviewer")
    return users.create_user(session, actor=actor, **kwargs)


def test_create_user_sets_no_password_anyone_knows(session, user):
    created = _create(session, user.username)
    session.commit()

    assert created.role == "reviewer"
    # 密碼是隨機的，沒有人知道 —— 本人要靠寄出去的連結自己設
    assert created.must_change_password is True
    assert created.password_hash

    log = session.scalar(select(AuditLog).where(AuditLog.action == "user.created"))
    assert log.detail == {"username": "wendy", "role": "reviewer"}


def test_create_user_rejects_a_duplicate_username(session, user):
    with pytest.raises(users.UserRejected, match="已經存在"):
        _create(session, user.username, username="robert", display_name="冒牌")


def test_create_user_rejects_an_unknown_role(session, user):
    with pytest.raises(users.UserRejected, match="沒有"):
        _create(session, user.username, role="president")


def test_create_user_requires_an_email(session, user):
    # 沒有 email 就收不到設定密碼的連結，這個帳號永遠登不進來
    with pytest.raises(users.UserRejected, match="email"):
        _create(session, user.username, email="  ")


def test_role_change_is_recorded_with_both_values(session, user, make_user):
    target = make_user("wendy", role="viewer")
    users.change_role(session, target, "reviewer", actor=user.username)
    session.commit()

    log = session.scalar(select(AuditLog).where(AuditLog.action == "user.role_changed"))
    assert log.detail["from"] == "viewer"
    assert log.detail["to"] == "reviewer"


# ---- 兩道護欄 ----


def test_admin_cannot_demote_themselves(session, user, make_user):
    make_user("second", role="admin")  # 就算還有別的 admin 也不行
    with pytest.raises(users.UserRejected, match="自己降級"):
        users.change_role(session, user, "viewer", actor=user.username)


def test_admin_cannot_deactivate_themselves(session, user, make_user):
    make_user("second", role="admin")
    with pytest.raises(users.UserRejected, match="停用自己"):
        users.set_active(session, user, False, actor=user.username)


def test_demoting_another_admin_is_fine_while_one_remains(session, user, make_user):
    """兩個 admin 時降級其中一個沒問題 —— 擋的是「降到零」，不是「降級」。

    降級最後一個啟用中的 admin 走不到 _guard_last_admin：有資格操作的人
    必定是啟用中的 admin，目標若是最後一個，那目標就是操作者自己，
    上面那道自我降級的護欄會先擋下來。
    """
    other = make_user("boss", role="admin")
    users.change_role(session, other, "viewer", actor=user.username)
    session.commit()
    assert other.role == "viewer"


def test_the_last_admin_cannot_be_deactivated(session, user, make_user):
    other = make_user("boss", role="admin")
    users.set_active(session, other, False, actor=user.username)
    session.commit()

    with pytest.raises(users.UserRejected, match="至少要留一個"):
        users.set_active(session, user, False, actor=other.username)


def test_a_non_admin_can_be_deactivated_freely(session, user, make_user):
    target = make_user("wendy", role="operator")
    users.set_active(session, target, False, actor=user.username)
    session.commit()
    assert target.is_active is False


# ---- 自助改密碼 ----


def test_changing_own_password_clears_the_flag(session, make_user):
    target = make_user("wendy", role="viewer", must_change_password=True)
    users.change_own_password(session, target, old=PASSWORD, new=NEW_PASSWORD)
    session.commit()

    assert target.must_change_password is False
    assert verify_password(target.password_hash, NEW_PASSWORD)


def test_wrong_current_password_is_rejected(session, make_user):
    target = make_user("wendy", role="viewer")
    with pytest.raises(users.UserRejected, match="目前的密碼"):
        users.change_own_password(session, target, old="wrong-one", new=NEW_PASSWORD)


def test_new_password_cannot_be_the_old_one(session, make_user):
    target = make_user("wendy", role="viewer")
    with pytest.raises(users.UserRejected, match="不能跟舊的一樣"):
        users.change_own_password(session, target, old=PASSWORD, new=PASSWORD)


# ---- HTTP 層 ----


def test_only_admin_sees_the_accounts_page(client, make_user):
    make_user("wendy", role="reviewer")
    login(client, "wendy")
    assert client.get("/users", follow_redirects=False).status_code == 403


def test_admin_creates_an_account_through_the_page(client, user, session, outbox):
    login(client)
    response = client.post(
        "/users",
        data={"username": "wendy", "display_name": "Wendy",
              "email": "wendy@bksmarkets.com", "role": "reviewer"},
        follow_redirects=True,
    )
    assert "已建立 wendy" in response.text
    assert "w***@bksmarkets.com" in response.text
    assert session.scalar(select(User).where(User.username == "wendy")) is not None
    # 信裡不能有密碼 —— 連 admin 自己都不知道那組隨機密碼，但還是要釘住
    assert NEW_PASSWORD not in outbox[0]["body"]


def test_reset_link_is_mailed_to_the_owner(client, user, session, make_user, outbox):
    target = make_user("wendy", role="reviewer", email="wendy@bksmarkets.com")
    login(client)
    response = client.post(f"/users/{target.id}/reset", follow_redirects=True)

    assert "已寄到 w***@bksmarkets.com" in response.text
    assert len(outbox) == 1
    assert outbox[0]["to"] == "wendy@bksmarkets.com"
    assert "/reset/" in outbox[0]["body"]

    log = session.scalar(select(AuditLog).where(AuditLog.action == "user.reset_link_sent"))
    assert log.detail["username"] == "wendy"


def test_reset_link_needs_an_email_address(client, user, session, make_user, outbox):
    target = make_user("wendy", role="reviewer")  # 沒有 email
    login(client)
    response = client.post(f"/users/{target.id}/reset", follow_redirects=True)

    assert "還沒有 email" in response.text
    assert outbox == []
    # 沒寄出去就不該留下「已寄出」的稽核紀錄
    assert session.scalar(
        select(AuditLog).where(AuditLog.action == "user.reset_link_sent")
    ) is None


def test_admin_cannot_send_a_reset_link_to_themselves(client, user, outbox):
    login(client)
    response = client.post(f"/users/{user.id}/reset", follow_redirects=True)

    assert "改密碼" in response.text
    assert outbox == []


def test_the_whole_link_flow(client, user, session, outbox):
    """開帳號 → 收信 → 點連結設密碼 → 登入。連結不能用第二次。"""
    login(client)
    client.post("/users", data={
        "username": "wendy", "display_name": "Wendy",
        "email": "wendy@bksmarkets.com", "role": "reviewer",
    })
    assert len(outbox) == 1
    url = [w for w in outbox[0]["body"].split() if "/reset/" in w][0]
    path = url[url.index("/reset/"):]

    client.post("/logout")
    assert client.get(path).status_code == 200

    response = client.post(path, data={"new_password": NEW_PASSWORD},
                           follow_redirects=False)
    assert response.headers["location"] == "/login"

    # 設好的密碼真的能登入，而且不再被要求改密碼
    assert login(client, "wendy", NEW_PASSWORD).headers["location"] == "/"
    assert client.get("/periods", follow_redirects=False).status_code == 200

    # 同一條連結不能再用 —— 密碼換了，指紋就對不上
    client.post("/logout")
    assert client.get(path, follow_redirects=False).headers["location"] == "/login"


def test_mail_failure_does_not_create_a_half_dead_account(client, user, session, monkeypatch):
    """信寄不出去就整筆退掉，不要留一個誰都登不進去的帳號。"""
    from app.mailer import MailFailed, get_mailer
    from app.main import app
    from app.models import User as UserModel

    class Broken:
        def send(self, **kwargs):
            raise MailFailed("SMTP 連不上")

    app.dependency_overrides[get_mailer] = lambda: Broken()
    try:
        login(client)
        response = client.post("/users", data={
            "username": "wendy", "display_name": "Wendy",
            "email": "wendy@bksmarkets.com", "role": "reviewer",
        }, follow_redirects=True)
    finally:
        app.dependency_overrides.pop(get_mailer, None)

    assert "帳號沒有建立" in response.text
    assert session.scalar(select(UserModel).where(UserModel.username == "wendy")) is None


def test_a_flagged_user_is_pushed_to_the_password_page(client, make_user):
    make_user("wendy", role="reviewer", must_change_password=True)

    # 連登入都直接落到改密碼頁，而不是原本要去的地方
    assert login(client, "wendy").headers["location"] == "/password"
    # 其他頁一律被推回來
    assert client.get("/periods", follow_redirects=False).headers["location"] == "/password"
    # 改密碼頁本身不能被自己攔住，否則就是無窮迴圈
    assert client.get("/password").status_code == 200


def test_changing_the_password_releases_the_user(client, make_user, session):
    target = make_user("wendy", role="reviewer", must_change_password=True)
    login(client, "wendy")

    response = client.post(
        "/password",
        data={"old_password": PASSWORD, "new_password": NEW_PASSWORD},
        follow_redirects=False,
    )
    assert response.headers["location"] == "/"
    session.refresh(target)
    assert target.must_change_password is False
    assert client.get("/periods", follow_redirects=False).status_code == 200


def test_logout_works_even_when_flagged(client, make_user):
    make_user("wendy", role="reviewer", must_change_password=True)
    login(client, "wendy")
    assert client.post("/logout", follow_redirects=False).headers["location"] == "/login"

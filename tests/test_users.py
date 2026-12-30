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

    # 連登入都直接落到帳號設定頁，而不是原本要去的地方
    assert login(client, "wendy").headers["location"] == "/account"
    # 其他頁一律被推回來
    assert client.get("/periods", follow_redirects=False).headers["location"] == "/account"
    # 那一頁本身不能被自己攔住，否則就是無窮迴圈
    page = client.get("/account")
    assert page.status_code == 200
    assert "被系統管理員重設過" in page.text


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


# ─── 帳號設定（點導覽列上自己的名字）────────────────────────────────────

def test_the_account_page_shows_who_you_are(client, make_user):
    # make_user 會把 display_name 設成 username.title()，也就是 Wendy
    make_user("wendy", role="reviewer", email="wendy@example.com")
    login(client, "wendy")

    page = client.get("/account").text
    assert "帳號設定" in page
    assert "wendy" in page and "Wendy" in page
    assert "wendy@example.com" in page
    assert "審核主管" in page          # 角色寫中文，不是 reviewer


def test_the_account_page_does_not_let_you_edit_your_own_email(client, make_user):
    """email 是重設密碼連結的收件地址 —— 自己改得了就等於自己接管得了帳號。"""
    make_user("wendy", role="reviewer", email="wendy@example.com")
    login(client, "wendy")

    page = client.get("/account").text
    assert 'name="email"' not in page
    # 唯讀要講出理由，否則看到的人只會以為是還沒做
    assert "找系統管理員" in page


def test_your_own_name_in_the_nav_goes_to_the_account_page(client, user):
    login(client)
    assert 'href="/account"' in client.get("/contracts").text


# ─── 自己改名稱與頭像 ────────────────────────────────────────────────────

def _png(size=(400, 400), color="red") -> bytes:
    import io

    from PIL import Image

    buf = io.BytesIO()
    Image.new("RGB", size, color).save(buf, "PNG")
    return buf.getvalue()


def _upload_avatar(client, data=None):
    return client.post(
        "/account/avatar",
        files={"avatar": ("me.png", data if data is not None else _png(), "image/png")},
        follow_redirects=False,
    )


def test_you_can_rename_yourself(client, user, session):
    login(client)
    response = client.post("/account/name", data={"display_name": "羅伯特"},
                           follow_redirects=False)
    assert response.headers["location"] == "/account"

    session.expire_all()
    assert session.get(User, user.id).display_name == "羅伯特"
    # 導覽列立刻跟著改 —— 那是使用者唯一會注意到的地方
    assert "羅伯特" in client.get("/contracts").text


def test_a_blank_name_is_refused(client, user, session):
    login(client)
    client.post("/account/name", data={"display_name": "   "})
    session.expire_all()
    assert session.get(User, user.id).display_name == "Robert"


def test_renaming_yourself_is_audited(client, user, session):
    """留痕記的是 username，名字改掉之後畫面上的人名會對不起來。"""
    login(client)
    client.post("/account/name", data={"display_name": "羅伯特"})

    logged = session.scalars(
        select(AuditLog).where(AuditLog.action == "user.display_name_changed")
    ).one()
    assert logged.detail == {"from": "Robert", "to": "羅伯特"}


def test_you_cannot_rename_your_login_or_your_email(client, user, session):
    """username 是登入身分、email 是重設連結的收件地址 —— 都不該自己改得了。"""
    login(client)
    client.post("/account/name",
                data={"display_name": "羅伯特", "username": "someone_else",
                      "email": "attacker@example.com"})

    session.expire_all()
    fresh = session.get(User, user.id)
    assert fresh.username == "robert"
    assert fresh.email != "attacker@example.com"


def test_uploading_an_avatar_stores_it_and_bumps_the_version(client, user, session):
    from app.models import UserAvatar

    login(client)
    assert _upload_avatar(client).headers["location"] == "/account"

    session.expire_all()
    fresh = session.get(User, user.id)
    assert fresh.has_avatar
    assert len(fresh.avatar_token) == 16
    stored = session.get(UserAvatar, user.id)
    assert stored.content_type == "image/png"
    assert len(stored.content) > 0


def test_the_avatar_shows_up_in_the_nav(client, user, session):
    login(client)
    _upload_avatar(client)
    session.expire_all()

    token = session.get(User, user.id).avatar_token
    assert f'src="/account/avatar/{user.id}/{token}"' in client.get("/contracts").text


def test_the_url_changes_when_the_picture_does(client, user, session):
    """固定網址配瀏覽器 cache 的話，換完圖看到的還是舊的那張。"""
    login(client)
    _upload_avatar(client)
    session.expire_all()
    first = session.get(User, user.id).avatar_token

    _upload_avatar(client, _png(color="blue"))
    session.expire_all()
    assert session.get(User, user.id).avatar_token != first


def test_the_url_stays_put_when_the_picture_does_not(client, user, session):
    """同一張圖重傳就不該換網址 —— 換了等於叫每個人再抓一次一樣的東西。"""
    same = _png()
    login(client)
    _upload_avatar(client, same)
    session.expire_all()
    first = session.get(User, user.id).avatar_token

    _upload_avatar(client, same)
    session.expire_all()
    assert session.get(User, user.id).avatar_token == first


def test_the_image_itself_comes_back_as_a_png(client, user, session):
    login(client)
    _upload_avatar(client)
    session.expire_all()
    token = session.get(User, user.id).avatar_token

    response = client.get(f"/account/avatar/{user.id}/{token}")
    assert response.status_code == 200
    assert response.headers["content-type"] == "image/png"
    assert response.content.startswith(b"\x89PNG")


def test_an_avatar_needs_a_login(client, user, session):
    """頭像是人臉，跟姓名帳號一樣是個資，不該是公開網址。"""
    login(client)
    _upload_avatar(client)
    session.expire_all()
    token = session.get(User, user.id).avatar_token
    client.post("/logout")

    response = client.get(f"/account/avatar/{user.id}/{token}",
                          follow_redirects=False)
    assert response.status_code == 303
    assert response.headers["location"].startswith("/login")


def test_asking_for_an_avatar_nobody_uploaded_is_a_404(client, user):
    """404 而不是 200 的空身體 —— 後者會讓 <img> 畫成破圖。"""
    login(client)
    assert client.get(f"/account/avatar/{user.id}/whatever").status_code == 404


def test_a_bad_upload_says_why_and_changes_nothing(client, user, session):
    login(client)
    response = client.post(
        "/account/avatar",
        files={"avatar": ("notes.txt", b"this is not a picture", "text/plain")},
    )
    assert "不是圖片" in response.text

    session.expire_all()
    assert session.get(User, user.id).avatar_token is None


def test_removing_an_avatar_falls_back_to_the_initials(client, user, session):
    from app.models import UserAvatar

    login(client)
    _upload_avatar(client)
    client.post("/account/avatar/clear")

    session.expire_all()
    fresh = session.get(User, user.id)
    assert not fresh.has_avatar
    assert session.get(UserAvatar, user.id) is None
    assert fresh.initials == "R"
    assert ">R<" in client.get("/contracts").text


def test_someone_without_a_picture_gets_their_first_letter(client, make_user):
    make_user("wendy", role="reviewer")
    login(client, "wendy")
    page = client.get("/contracts").text
    assert "avatar initials" in page
    assert ">W<" in page


def test_clearing_an_avatar_nobody_uploaded_leaves_no_trace(client, user, session):
    """稽核記的是「發生過的事」。本來就沒有頭像，按下移除什麼也沒改，
    寫一筆 avatar_cleared 只會讓日後翻紀錄的人去找一張不存在的圖。
    """
    from app.models import AuditLog

    login(client)
    client.post("/account/avatar/clear")

    actions = [a.action for a in session.scalars(select(AuditLog))]
    assert "user.avatar_cleared" not in actions

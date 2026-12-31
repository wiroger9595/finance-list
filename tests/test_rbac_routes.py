"""每個路由都掛了權限，而且擋的是對的人。

這裡有兩件事：
1. 覆蓋率 —— 掃過 app 上所有路由，沒宣告權限的就是漏網，測試會點名它。
   這是「新增端點忘了擋」的唯一防線，A 方案（權限寫在路由上）的代價就靠
   它補起來。
2. 行為 —— 拿每個路由宣告的權限，找一個沒有它的角色去打，必須是 403。

路徑參數一律塞不存在的 id：權限檢查發生在路由本體之前，所以 403 會比
404／422 先回來。有權限的那一側只斷言「不是 403」，因為後面會因為缺表單
欄位或找不到資料而失敗，那不是這份測試要管的事。
"""

from __future__ import annotations

import pytest
from fastapi.routing import APIRoute

from app.main import app
from app.permissions import ROLE_PERMS, has_perm
from tests.conftest import PASSWORD

# 這些端點刻意不掛權限：登入前就要能用，或是登入後人人都要能用
UNGUARDED = {
    "/",
    "/healthz",
    "/login",
    "/logout",
    # 自己的帳號。每個登入的人都要能看、能改自己的名字與頭像 —— 掛任何
    # 權限都會變成「某些角色不能改自己的密碼」
    "/account",
    "/account/name",
    "/account/avatar",
    "/account/avatar/clear",
    # 頭像圖檔。導覽列與帳號管理都要畫別人的，所以不是只能看自己那張；
    # 但仍要登入才拿得到 —— 人臉跟姓名帳號一樣是個資
    "/account/avatar/{user_id}/{token}",
    "/password",
    "/reset/{token}",  # 收到連結的人正是登不進來的那個人，不能要求先登入
    "/openapi.json",
}

# 路徑參數填什麼都行 —— 權限擋在路由本體之前，根本走不到查資料那一步
PATH_VALUES = {"batch_id": "999", "code": "nope", "field_id": "999", "user_id": "999",
               "token": "not-a-real-token"}


def _perms_of(dependant) -> set[str]:
    found = set()
    for dep in dependant.dependencies:
        perm = getattr(dep.call, "required_perm", None)
        if perm is not None:
            found.add(perm)
        found |= _perms_of(dep)
    return found


def _all_routes(router):
    """攤平 app.routes。

    include_router 進來的東西在這個 FastAPI 版本是 _IncludedRouter，不是
    直接把 APIRoute 放到 app.routes 上，所以要自己往下走一層。
    """
    nested = getattr(router, "routes", None)
    if nested is None:
        # _IncludedRouter 把真正的 router 收在 original_router 底下
        nested = getattr(getattr(router, "original_router", None), "routes", [])
    for route in nested:
        if isinstance(route, APIRoute):
            yield route
        else:
            yield from _all_routes(route)


def _guarded_routes() -> list[tuple[str, str, str]]:
    """(method, path, perm)，每個受保護的端點一筆。"""
    out = []
    for route in _all_routes(app):
        if route.path in UNGUARDED:
            continue
        perms = _perms_of(route.dependant)
        for method in sorted(route.methods - {"HEAD", "OPTIONS"}):
            out.append((method, route.path, next(iter(perms), None)))
    return out


def _fill(path: str) -> str:
    for name, value in PATH_VALUES.items():
        path = path.replace("{" + name + "}", value)
    return path


def login(client, username):
    return client.post(
        "/login", data={"username": username, "password": PASSWORD},
        follow_redirects=False,
    )


def test_every_route_declares_a_permission():
    missing = [(m, p) for m, p, perm in _guarded_routes() if perm is None]
    assert missing == [], f"這些端點沒有掛權限：{missing}"


def test_the_guarded_route_count_matches_the_spec():
    # spec §1 的 19 個既有端點，加上帳號管理自己的 5 個，再加上匯入的欄位
    # 對照閘門兩個（GET/POST /imports/{batch_id}/mapping），再加上週報表產生器
    # 兩個（GET/POST /periods/generate），再加上作廢已匯入批次一個
    # （POST /imports/{batch_id}/void）。多了少了都該有人看一眼，不是默默通過
    routes = _guarded_routes()
    # 29 = 31 − /periods/generate 的 GET+POST（定案併進匯出，2026-12-29）
    # 33 = 29 + 人工建檔四個（GET /contracts/new、POST /contracts、
    #      GET/POST /contracts/{id}/edit，2026-12-30）
    # 38 = 33 + 客戶主檔五個（GET /clients、GET /clients/new、POST /clients、
    #      GET/POST /clients/{id}/edit，2026-12-30）
    # 40 = 38 + 欄位顯示設定兩個（GET/POST /settings/columns，2026-12-30）
    # 42 = 40 + 統計頁兩個（GET /stats、GET /stats/panel/{name}，2026-12-30）
    # 44 = 42 + 週表表格匯出兩個（GET/POST /periods/table-export，2026-12-31）
    #      權限沿用 CRM 匯出那兩個：export.preview 看確認頁、export.run 產檔
    assert len(routes) == 44
    # 數權限不數路徑前綴：/contracts 底下還有總表列表與匯出那三個，它們是
    # data.view / export.preview，不是建檔的端點。
    # 八個 = 人工建合約四個 + 客戶主檔四個（名單本身是 data.view）
    assert len([r for r in routes if r[2] == "contract.edit"]) == 8
    assert len([r for r in routes if r[1].startswith("/users")]) == 6


@pytest.mark.parametrize(
    "method,path,perm", _guarded_routes(), ids=lambda v: str(v).replace("/", "_")
)
def test_route_is_blocked_for_roles_without_the_permission(
    client, make_user, method, path, perm
):
    for role in sorted(ROLE_PERMS):
        make_user(f"u_{role}", role=role)

    url = _fill(path)
    for role in sorted(ROLE_PERMS):
        client.post("/logout")
        login(client, f"u_{role}")
        response = client.request(method, url, follow_redirects=False)

        if has_perm(role, perm):
            assert response.status_code != 403, f"{role} 應該能進 {method} {url}"
        else:
            assert response.status_code == 403, (
                f"{role} 不該能進 {method} {url}（需要 {perm}），"
                f"實際是 {response.status_code}"
            )


def test_denied_attempt_is_recorded_in_the_audit_log(client, make_user, session):
    from sqlalchemy import select

    from app.models import AuditLog

    make_user("vera", role="viewer")
    login(client, "vera")
    assert client.post("/imports/999/commit", follow_redirects=False).status_code == 403

    log = session.scalar(select(AuditLog).where(AuditLog.action == "perm.denied"))
    assert log is not None, "被擋下來要留痕，否則查不出是誰想做不該做的事"
    assert log.actor == "vera"
    assert log.detail["perm"] == "import.commit"
    assert log.detail["path"] == "/imports/999/commit"


def test_unauthenticated_still_goes_to_login_not_403(client):
    """未登入要先導去登入頁 —— 權限檢查是登入之後的事。"""
    response = client.get("/mappings", follow_redirects=False)
    assert response.status_code == 303
    assert response.headers["location"].startswith("/login")


# ---- 畫面上看不看得到那顆按鈕 ----
# 這不是防線（防線是 require_perm），但按了才被打回票很糟


def test_nav_hides_what_the_role_cannot_reach(client, make_user):
    make_user("vera", role="viewer")
    login(client, "vera")
    page = client.get("/periods").text

    assert "對照設定" not in page
    assert "帳號管理" not in page
    assert "週表" in page  # 唯讀看得到的還在


def test_admin_nav_has_everything(client, make_user):
    make_user("adam", role="admin")
    login(client, "adam")
    page = client.get("/periods").text

    assert "對照設定" in page
    assert "帳號管理" in page


def _staged_batch(session, uploaded_by):
    from app.models import ImportBatch, SourceProfile

    if session.get(SourceProfile, "w") is None:
        session.add(SourceProfile(code="w", name="W", file_kind="csv", header_row=1))
        session.flush()
    batch = ImportBatch(
        filename="w.csv", file_sha256="y" * 64, file_size=1, profile_code="w",
        status="parsed", uploaded_by=uploaded_by, ok_rows=1, error_rows=0,
    )
    session.add(batch)
    session.commit()
    return batch


def test_admin_can_commit_their_own_batch(client, session, make_user):
    """系統管理不受權責分離限制。

    按鈕要在，但旁邊一定要寫明這批沒有第二個人看過 —— 少了那句，自審和
    正常審核在畫面上長得一模一樣。
    """
    make_user("adam", role="admin")
    batch = _staged_batch(session, uploaded_by="adam")
    login(client, "adam")

    page = client.get(f"/imports/{batch.id}").text
    assert 'id="commit-form"' in page
    assert "沒有第二個人" in page
    assert "丟棄這批" in page


def test_reviewer_still_cannot_commit_their_own_batch(client, session, make_user):
    """豁免只給系統管理：審核主管看自己上傳的批次，仍要被告知原因。"""
    make_user("rita", role="reviewer")
    batch = _staged_batch(session, uploaded_by="rita")
    login(client, "rita")

    page = client.get(f"/imports/{batch.id}").text
    assert "你自己上傳的" in page
    assert 'id="commit-form"' not in page


def test_operator_is_told_commit_belongs_to_someone_else(client, session, make_user):
    """財務操作看到的理由不是權責分離，是他這個角色本來就不負責審核。"""
    make_user("olga", role="operator")
    batch = _staged_batch(session, uploaded_by="rita")
    login(client, "olga")

    page = client.get(f"/imports/{batch.id}").text
    assert "有審核權限的人" in page
    assert 'id="commit-form"' not in page
    assert "丟棄這批" in page


def test_reviewer_can_commit_someone_elses_batch_but_not_discard_it(
    client, session, make_user
):
    make_user("rita", role="reviewer")
    batch = _staged_batch(session, uploaded_by="olga")
    login(client, "rita")

    page = client.get(f"/imports/{batch.id}").text
    assert 'id="commit-form"' in page
    assert "丟棄這批" not in page

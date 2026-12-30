"""權限矩陣。

這份測試就是 spec 裡那張表的可執行版本：四個角色 × 十二個權限，每一格都
明寫出來。改權限時這裡一定要跟著改 —— 那正是重點，誰能做什麼不該是改一行
程式就悄悄變掉的事。
"""

from __future__ import annotations

import pytest

from app.models import User
from app.permissions import (
    ADMIN,
    ALL_PERMS,
    OPERATOR,
    REVIEWER,
    ROLE_NAMES,
    ROLE_PERMS,
    VIEWER,
    has_perm,
)

# 權限 → 哪些角色有它。沒列到的角色就是沒有
MATRIX: dict[str, set[str]] = {
    "data.view": {ADMIN, OPERATOR, REVIEWER, VIEWER},
    "import.view": {ADMIN, OPERATOR, REVIEWER, VIEWER},
    "export.view": {ADMIN, OPERATOR, REVIEWER, VIEWER},
    "export.preview": {ADMIN, OPERATOR, REVIEWER, VIEWER},
    "mapping.view": {ADMIN, OPERATOR, REVIEWER},
    "export.run": {ADMIN, OPERATOR, REVIEWER},
    "import.upload": {ADMIN, OPERATOR},
    "import.discard": {ADMIN, OPERATOR},
    "mapping.edit": {ADMIN, OPERATOR},
    # 人工建檔不走兩段式確認，所以它在財務手上就能完成 —— 但只改得動還沒被
    # 任何批次寫過的合約，而且每次都留稽核
    "contract.edit": {ADMIN, OPERATOR},
    # 總表／週表要印哪幾欄。會計（財務操作）自己的工作檯面，但設定是全站
    # 共用的，所以不給審核主管與唯讀
    "column.manage": {ADMIN, OPERATOR},
    "import.commit": {ADMIN, REVIEWER},
    "import.void": {ADMIN, REVIEWER},
    "export.confirm": {ADMIN, REVIEWER},
    "export.void": {ADMIN, REVIEWER},
    "user.manage": {ADMIN},
    # 產生週表會寫快照，重算還會改掉既有的金額 —— 不是唯讀，也不是審核動作
}


@pytest.mark.parametrize("perm", sorted(MATRIX))
@pytest.mark.parametrize("role", sorted(ROLE_PERMS))
def test_matrix(role, perm):
    assert has_perm(role, perm) is (role in MATRIX[perm])


def test_matrix_covers_every_permission():
    """矩陣與實際權限表是同一組權限 —— 新增權限時這裡會先叫。"""
    assert set(MATRIX) == set(ALL_PERMS)


def test_every_role_has_a_display_name():
    assert set(ROLE_NAMES) == set(ROLE_PERMS)


def test_unknown_role_can_do_nothing():
    # DB 裡出現沒定義的角色字串時要 fail closed，不是爆炸也不是放行
    for perm in ALL_PERMS:
        assert has_perm("president", perm) is False


def test_viewer_cannot_run_an_export():
    """產檔會寫 ExportRecord、在來源列蓋章，蓋過的列之後會被篩掉 —— 不是唯讀。"""
    assert has_perm(VIEWER, "export.preview") is True
    assert has_perm(VIEWER, "export.run") is False


def test_operator_cannot_confirm_anything():
    """「審核主管」要有意義，確認匯入與標記上傳就不能落在財務操作手上。"""
    assert has_perm(OPERATOR, "import.commit") is False
    assert has_perm(OPERATOR, "export.confirm") is False


def test_user_can_delegates_to_the_table():
    user = User(username="x", password_hash="x", display_name="X", role=REVIEWER)
    assert user.can("import.commit") is True
    assert user.can("import.upload") is False

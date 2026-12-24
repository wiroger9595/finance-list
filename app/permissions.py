"""角色與權限的唯一真相來源。

這裡只有資料和純函式 —— 不碰 DB、不碰 request。權限矩陣是這套系統最需要
被一眼看懂、也最需要被測試釘死的東西，混進任何框架相依都會讓它變難讀。

角色在 DB 裡存英文 slug，中文名只在 UI 出現。
"""

from __future__ import annotations

ADMIN = "admin"
OPERATOR = "operator"
REVIEWER = "reviewer"
VIEWER = "viewer"

ROLE_NAMES: dict[str, str] = {
    ADMIN: "系統管理",
    OPERATOR: "財務操作",
    REVIEWER: "審核主管",
    VIEWER: "唯讀",
}

# 四個角色都有的：看資料、看紀錄、看匯出確認頁。不含任何會寫入的動作
_VIEW = frozenset(
    {
        "data.view",  # 總表、週表
        "import.view",  # 匯入紀錄與批次預覽
        "export.view",  # 匯出紀錄
        "export.preview",  # 匯出確認頁（GET，不產檔）
    }
)

ROLE_PERMS: dict[str, frozenset[str]] = {
    ADMIN: _VIEW
    | frozenset(
        {
            "mapping.view",
            "export.run",
            "import.upload",
            "import.discard",
            "mapping.edit",
            "import.commit",
            "export.confirm",
            "export.void",
            "user.manage",
        }
    ),
    OPERATOR: _VIEW
    | frozenset(
        {
            "mapping.view",
            "export.run",
            "import.upload",
            "import.discard",
            "mapping.edit",
        }
    ),
    # 審核主管不上傳、不改設定 —— 他只負責按下那兩個不可逆的確認
    REVIEWER: _VIEW
    | frozenset(
        {
            "mapping.view",
            "export.run",
            "import.commit",
            "export.confirm",
            "export.void",
        }
    ),
    # export.run 不給唯讀：產檔會寫 ExportRecord、在來源列蓋章，蓋過的列之後
    # 會被「排除已匯出」篩掉 —— 那會影響別人下次撈到什麼，不是唯讀
    VIEWER: _VIEW,
}

ALL_PERMS: frozenset[str] = ROLE_PERMS[ADMIN]


def has_perm(role: str, perm: str) -> bool:
    """這個角色有沒有這個權限？

    用 .get 不用 []：DB 裡出現沒定義的角色字串時（手改資料、日後刪角色沒清
    乾淨），結果要是「什麼都不能做」，不是 KeyError 爆 500，更不是放行。
    """
    return perm in ROLE_PERMS.get(role, frozenset())

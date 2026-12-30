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
            "import.void",
            "export.confirm",
            "export.void",
            "user.manage",
            "contract.edit",
            "column.manage",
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
            # 新簽約在總表帶到之前先建檔，是財務的日常。不走兩段式確認 ——
            # 但它會直接決定週報表發多少錢，所以每一次新增與修改都寫稽核，
            # 而且下一次重匯時這張合約會以 CONFLICT 出現在審核主管面前
            "contract.edit",
            # 總表／週表要印哪幾欄。這是會計自己的工作檯面 —— 哪幾欄要看
            # 她比誰都清楚，每次都來找系統管理改只會變成沒人改。
            #
            # 不給審核主管與唯讀：這份設定是全站共用的，一個人關掉一欄，
            # 所有人的畫面與總表匯出檔都會少一欄
            "column.manage",
        }
    ),
    # 審核主管不上傳、不改設定 —— 他只負責按下那幾個不可逆的確認
    REVIEWER: _VIEW
    | frozenset(
        {
            "mapping.view",
            "export.run",
            "import.commit",
            # 作廢已匯入的批次跟確認匯入是同一類：不可逆、而且會讓同一個檔能
            # 重匯覆蓋現有資料，所以歸審核主管，不給財務操作
            "import.void",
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


def can_self_commit(role: str | None) -> bool:
    """這個角色能不能確認自己上傳的批次（繞過權責分離）？

    只有系統管理可以。他本來就能開帳號、改密碼、改角色，想繞永遠繞得過去 ——
    逼他為此多開一個帳號只是把同一個人換件衣服再按一次，不是真的第二雙眼睛。
    其他角色繞不過去，所以閘門對他們是真的。

    角色不明（None、或 DB 裡留著已刪除的角色字串）時回 False：這道閘門的
    失敗方向必須是「擋住」。
    """
    return role == ADMIN

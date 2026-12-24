"""設定一律走環境變數／.env，讓本機與 server 用同一份程式碼。

資料庫後端有兩種：本機 SQLite 檔，或 Turso（libSQL）。
解析優先序刻意是這樣：

1. `FL_DATABASE_URL` 明確指定 → 照它（測試與臨時覆寫靠這個）
2. 有 `DB_URL` / `DB_TOKEN` → Turso
3. 都沒有 → 本機 data/finance.db

`DB_URL` / `DB_TOKEN` 不帶 FL_ 前綴，是為了直接吃 Turso CLI 產出的那兩個名字，
不用為了我們的命名習慣去改 .env。
"""

from __future__ import annotations

from functools import lru_cache
from pathlib import Path
from typing import Any

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict

BASE_DIR = Path(__file__).resolve().parent.parent
LOCAL_SQLITE_URL = f"sqlite:///{BASE_DIR / 'data' / 'finance.db'}"


class Settings(BaseSettings):
    # env_file 用絕對路徑：相對路徑是相對於當前工作目錄，從別的資料夾
    # 執行 manage.py 就會整份 .env 讀不到，錯誤還會變成看不懂的 ValidationError
    model_config = SettingsConfigDict(
        env_file=BASE_DIR / ".env", env_prefix="FL_", extra="ignore"
    )

    # None = 沒有明確指定，交給下面的 database_url 去決定要連哪裡
    database_url_override: str | None = Field(default=None, validation_alias="FL_DATABASE_URL")

    # Turso。validation_alias 讓這兩個不吃 FL_ 前綴
    turso_url: str | None = Field(default=None, validation_alias="DB_URL")
    turso_token: str | None = Field(default=None, validation_alias="DB_TOKEN")

    # 沒有預設值：少設定時要在啟動時就炸掉，不要用一把人人都知道的 key 上線
    secret_key: str

    # DB 一律存 UTC，只有畫面顯示時轉成這個時區 —— 操作者看到的時間要跟他手錶
    # 上的一致，否則「這批是幾點匯入的」會對不上
    display_timezone: str = "Asia/Taipei"

    session_max_age: int = 8 * 60 * 60  # 8 小時，約一個上班日
    secure_cookie: bool = False  # 上 HTTPS 的 server 後設為 true
    debug: bool = False

    # MT5 加減款連續幾筆沒成功就熔斷。連續失敗通常是認證過期或權限問題，不是
    # 資料問題 —— 再送下去只是把幾百筆都變成要人工處理的爛攤子
    mt5_circuit_break_after: int = 3

    # 寄信。log = 只寫進 log 不真的寄（預設），接上真實服務前就是這個。
    mail_backend: str = "log"
    mail_from: str = "finance-list@bksmarkets.com"
    # 重設密碼的連結要絕對網址 —— 信裡的相對路徑點不開。部署時一定要改，
    # 不然寄出去的連結會指向收信者自己的電腦
    base_url: str = "http://127.0.0.1:8000"

    # 重設連結的有效期。要等管理員用別的管道通知到人，太短會變成一直重寄
    reset_token_max_age: int = 24 * 60 * 60

    @property
    def uses_turso(self) -> bool:
        return self.database_url_override is None and bool(self.turso_url and self.turso_token)

    @property
    def database_url(self) -> str:
        if self.database_url_override:
            return self.database_url_override
        if self.uses_turso:
            # secure=true 讓 dialect 走 https 而不是 http
            return f"sqlite+libsql://{self._turso_host}?secure=true"
        return LOCAL_SQLITE_URL

    @property
    def connect_args(self) -> dict[str, Any]:
        """Turso 的 token 一定要走 connect_args。

        sqlalchemy-libsql 0.2.0 會把 URL 上的 ?authToken= 編進連線字串，但從來
        不傳給 libsql_experimental.connect() 的 auth_token 參數 —— 結果是
        401 Unauthorized: empty JWT token。只有 connect_args 這條路會到。
        """
        if self.uses_turso:
            return {"auth_token": self.turso_token}
        return {}

    @property
    def _turso_host(self) -> str:
        return (self.turso_url or "").removeprefix("libsql://").removeprefix("https://").strip("/")

    @property
    def is_local_sqlite(self) -> bool:
        """本機 SQLite 檔。Turso 與 libsql 都不算。"""
        url = self.database_url
        return url.startswith("sqlite:") and "+libsql" not in url

    @property
    def backend_label(self) -> str:
        if self.uses_turso:
            return f"Turso ({self._turso_host})"
        return f"本機 SQLite ({self.database_url.removeprefix('sqlite:///')})"


@lru_cache
def get_settings() -> Settings:
    return Settings()

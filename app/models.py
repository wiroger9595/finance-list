"""資料表：使用者、稽核、欄位對照、匯入，以及 MT5 加減款指令。

報表計算（cash_movement）與 CRM 批次（crm_batch）屬於 Phase 4、6，等規則確認
後再加 migration，這裡先不預留空表。

mt5_dispatch / mt5_operation 已經先長出來：它們不依賴 Phase 4 的計算規則，只
依賴「有一批算好的加減款要送」這個介面。狀態與轉移規則不在這裡，在
app/mt5/states.py。
"""

from __future__ import annotations

from datetime import date, datetime, timezone
from typing import Any

from sqlalchemy import (
    JSON,
    BigInteger,
    Boolean,
    Date,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    LargeBinary,
    String,
    Text,
    UniqueConstraint,
    text,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship
from sqlalchemy.types import TypeDecorator

from app.permissions import VIEWER, can_self_commit, has_perm


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


class Blob(TypeDecorator):
    """二進位欄位，兩種後端都吃得下。

    SQLAlchemy 的 LargeBinary 會去拿 driver 的 DBAPI Binary 建構子，但
    libsql_experimental 沒有實作 DBAPI 2.0 的那一塊（跟它不提供 IntegrityError
    是同一個原因，見 app/errors.py），於是 Turso 上寫 BLOB 會炸在

        AttributeError: module 'libsql_experimental' has no attribute 'Binary'

    缺 Binary 時就不要做轉換，直接把 bytes 交給 driver；stdlib sqlite3 有
    Binary，仍走原本的路徑。
    """

    impl = LargeBinary
    cache_ok = True

    def bind_processor(self, dialect):
        if dialect.dbapi is not None and not hasattr(dialect.dbapi, "Binary"):
            return None
        return super().bind_processor(dialect)


class Base(DeclarativeBase):
    type_annotation_map = {dict[str, Any]: JSON}


class User(Base):
    __tablename__ = "user"

    id: Mapped[int] = mapped_column(primary_key=True)
    username: Mapped[str] = mapped_column(String(64), unique=True)
    password_hash: Mapped[str] = mapped_column(String(255))
    display_name: Mapped[str] = mapped_column(String(128))
    # 可為空只是為了讓既有帳號能先存在；新建帳號時 app/users.py 會擋空值。
    # 沒有 email 就收不到設定密碼的連結，等於這個帳號永遠登不進來
    email: Mapped[str | None] = mapped_column(String(255))
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)
    # 預設是最小權限而不是最大：任何途徑塞進來的帳號，忘了指定角色也不會
    # 一上來就能按下確認匯入
    role: Mapped[str] = mapped_column(String(16), default=VIEWER, server_default=VIEWER)
    # admin 重設別人密碼就等於能冒用那個人繞過權責分離。擋不住，但可以讓
    # 真正的持有者下次登入必定發現密碼被動過
    must_change_password: Mapped[bool] = mapped_column(
        Boolean, default=False, server_default=text("0")
    )
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)

    # 頭像內容的雜湊前 16 碼，None = 沒有頭像。
    #
    # 一個欄位同時回答「有沒有」與「是哪一張」：網址帶著它
    # （/account/avatar/7/a1b2…），所以換了圖網址必換、沒換圖網址不變，
    # 瀏覽器那邊 cache 得住又不會看到舊的。用流水號版本的話，「移除頭像」
    # 要讓舊網址失效就得往上加，可是那又讓「有沒有」永遠是真。
    avatar_token: Mapped[str | None] = mapped_column(String(16))

    def can(self, perm: str) -> bool:
        return has_perm(self.role, perm)

    @property
    def has_avatar(self) -> bool:
        return self.avatar_token is not None

    @property
    def initials(self) -> str:
        """沒上傳頭像時畫的字。取第一個字 —— 中文名取姓，英文名取首字母。"""
        name = (self.display_name or self.username).strip()
        return name[0].upper() if name else "?"

    @property
    def can_self_commit(self) -> bool:
        """能不能確認自己上傳的批次。模板用它決定畫不畫按鈕。"""
        return can_self_commit(self.role)


class UserAvatar(Base):
    """使用者的頭像。

    跟 user 分成兩張表而不是在 user 上加一個 BLOB 欄位，理由與 ImportFile
    一樣：登入每一個請求都要撈 user，BLOB 在同一張表上的話每次都會把圖片
    一起拉回來。分開之後只有 /account/avatar 那一條路徑碰得到它。

    存 DB 而不是磁碟：Render 免費方案沒有持久磁碟，重新部署就沒了。上傳時
    已經縮成 256×256 的 PNG（見 app/avatars.py），一張約 50 KB。
    """

    __tablename__ = "user_avatar"

    user_id: Mapped[int] = mapped_column(
        ForeignKey("user.id", ondelete="CASCADE"), primary_key=True
    )
    content: Mapped[bytes] = mapped_column(Blob)
    content_type: Mapped[str] = mapped_column(String(64))
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class AuditLog(Base):
    """誰在什麼時候對什麼做了什麼。

    匯入、作廢、確認上傳這類不可逆的動作都要留痕，日後對帳有爭議時這是唯一
    能回答「是誰按的」的地方。
    """

    __tablename__ = "audit_log"

    id: Mapped[int] = mapped_column(primary_key=True)
    at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, index=True)
    actor: Mapped[str] = mapped_column(String(64))
    action: Mapped[str] = mapped_column(String(64), index=True)
    object_type: Mapped[str | None] = mapped_column(String(64))
    object_id: Mapped[str | None] = mapped_column(String(64))
    detail: Mapped[dict[str, Any] | None] = mapped_column(JSON)


class SourceProfile(Base):
    """一種 Eda 交付格式。

    Eda 改欄位時新增一個 profile（或改這個 profile 的 mapping），計算邏輯
    不動 —— 這是第 4 節「格式變動不改計算邏輯」的落點。
    """

    __tablename__ = "source_profile"

    code: Mapped[str] = mapped_column(String(64), primary_key=True)
    name: Mapped[str] = mapped_column(String(128))
    file_kind: Mapped[str] = mapped_column(String(8))  # csv | xlsx
    sheet_name: Mapped[str | None] = mapped_column(String(128))  # None = 第一個工作表
    # 用位置取工作表，Python 負索引語意（-1 = 最後一張）。表名每期都不同的
    # 檔案（例如 20261212-20261218）寫死名字必壞，但位置固定。
    # sheet_name 有值時優先用名字，兩個都沒有才取第一張。
    sheet_index: Mapped[int | None] = mapped_column(Integer)
    header_row: Mapped[int] = mapped_column(Integer, default=1)
    # 匯入的每一列是什麼。曾經有 bonus_period（週表）那條路，2026-12-30 拔掉之後
    # 只剩 contract，程式沒有任何一處再讀它。欄位留著不做 migration —— 拿掉要
    # 整張表重建，而 libsql 的 DDL 不在交易裡（見 BonusPeriod.export_code 的說明）。
    record_kind: Mapped[str] = mapped_column(String(16), default="contract")
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)
    notes: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)

    mappings: Mapped[list["FieldMapping"]] = relationship(
        back_populates="profile", cascade="all, delete-orphan", order_by="FieldMapping.sort_order"
    )


class FieldMapping(Base):
    """來源欄名 → 內部欄位名 + 型別轉換。純設定，不含程式邏輯。"""

    __tablename__ = "field_mapping"
    __table_args__ = (
        UniqueConstraint("profile_code", "target_field", name="uq_mapping_target"),
        UniqueConstraint("profile_code", "source_column", name="uq_mapping_source"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    profile_code: Mapped[str] = mapped_column(
        ForeignKey("source_profile.code", ondelete="CASCADE"), index=True
    )
    source_column: Mapped[str] = mapped_column(String(128))
    target_field: Mapped[str] = mapped_column(String(64))
    # 畫面上的欄頭文字。normalized 的 key 仍是 target_field —— 鍵名維持英文
    # snake_case（之後 MT5 匯出好接），只有顯示是中文。None 就退回顯示 target_field
    display_name: Mapped[str | None] = mapped_column(String(128))
    transform: Mapped[str] = mapped_column(String(32), default="text")
    required: Mapped[bool] = mapped_column(Boolean, default=False)
    sort_order: Mapped[int] = mapped_column(Integer, default=0)

    profile: Mapped[SourceProfile] = relationship(back_populates="mappings")


class ImportBatch(Base):
    """一次匯入。

    兩段式：上傳解析後是 parsed，使用者確認後才 committed。
    重複檔案的防線是下面那道 partial unique index，不是應用層的比對 ——
    兩個分頁同時送出同一個檔時，只有一個能 commit 成功。
    """

    __tablename__ = "import_batch"
    __table_args__ = (
        Index(
            "uq_import_sha_committed",
            "file_sha256",
            "profile_code",
            unique=True,
            sqlite_where=text("status = 'committed'"),
            postgresql_where=text("status = 'committed'"),
        ),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    filename: Mapped[str] = mapped_column(String(255))
    file_sha256: Mapped[str] = mapped_column(String(64), index=True)
    file_size: Mapped[int] = mapped_column(Integer)
    profile_code: Mapped[str] = mapped_column(ForeignKey("source_profile.code"))
    status: Mapped[str] = mapped_column(String(16), default="parsed", index=True)
    uploaded_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    uploaded_by: Mapped[str] = mapped_column(String(64))
    # 週表匯入那條路留下的欄位，一律 NULL（見 SourceProfile.record_kind）
    period_start: Mapped[date | None] = mapped_column(Date)
    period_end: Mapped[date | None] = mapped_column(Date)
    # 來源工作表的名稱。批次頁靠它講得出這批是從哪一張表讀的
    sheet_name: Mapped[str | None] = mapped_column(String(128))
    # 這批實際用的欄位對照，確認當下從 profile 複製的完整快照。不是指向
    # field_mapping —— profile 之後怎麼改，都不該改變「這批資料當時是怎麼
    # 讀進來的」。None = 這道閘門之前就存在的舊批次，顯示時退回讀 profile
    mapping_snapshot: Mapped[list[dict[str, Any]] | None] = mapped_column(JSON)
    committed_at: Mapped[datetime | None] = mapped_column(DateTime)
    committed_by: Mapped[str | None] = mapped_column(String(64))
    # 作廢：釋放上面那道 partial unique index 佔住的名額，讓同一個檔能重匯。
    # 不回滾已經寫進去的資料 —— 合約是跨批次累積的，哪一欄是哪一批寫的沒人
    # 知道，所以作廢的是「這次匯入」這件事，不是它寫出來的那些數字
    voided_at: Mapped[datetime | None] = mapped_column(DateTime)
    voided_by: Mapped[str | None] = mapped_column(String(64))
    void_reason: Mapped[str | None] = mapped_column(String(255))
    total_rows: Mapped[int] = mapped_column(Integer, default=0)
    ok_rows: Mapped[int] = mapped_column(Integer, default=0)
    error_rows: Mapped[int] = mapped_column(Integer, default=0)

    # 只有 FK 欄位、沒有 relationship 的話，unit of work 不知道兩張表有先後，
    # 同一個 flush 裡會先插 import_batch 再插 source_profile —— 正式環境
    # （PRAGMA foreign_keys=ON）就是 FOREIGN KEY constraint failed
    profile: Mapped[SourceProfile] = relationship()

    errors: Mapped[list["ImportError"]] = relationship(
        back_populates="batch", cascade="all, delete-orphan", order_by="ImportError.row_number"
    )
    records: Mapped[list["RawRecord"]] = relationship(
        back_populates="batch", cascade="all, delete-orphan"
    )


class ImportFile(Base):
    """匯入檔案的原始內容。

    刻意跟 import_batch 分成兩張表，而不是在 batch 上加一個 BLOB 欄位：
    匯入紀錄列表一次撈兩百筆，若 BLOB 在同一張表上，每次列表都會把幾百 MB
    的檔案內容一起拉回來。分開之後列表頁永遠碰不到它。

    存進 DB 而不是本機磁碟，是因為 DB 在 Turso 上而程式可能換機器跑 ——
    檔案留在磁碟的話 server 一重建就回溯不到來源檔了。xlsx 本身是 zip，
    三千列實測只有 61 KB，存 DB 不是負擔。

    主鍵是內容雜湊而不是批次：同一個 xlsm 可以用不同的來源格式各匯一次，
    是兩個批次、同一份內容。以批次為鍵會把同樣的 59 KB 存兩遍。
    """

    __tablename__ = "import_file"

    sha256: Mapped[str] = mapped_column(String(64), primary_key=True)
    content: Mapped[bytes] = mapped_column(Blob)
    content_type: Mapped[str | None] = mapped_column(String(128))
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class ImportError(Base):
    """解析失敗的列。保留列號與原始內容，讓使用者能回原檔去改。"""

    __tablename__ = "import_error"

    id: Mapped[int] = mapped_column(primary_key=True)
    batch_id: Mapped[int] = mapped_column(
        ForeignKey("import_batch.id", ondelete="CASCADE"), index=True
    )
    row_number: Mapped[int] = mapped_column(Integer)
    column_name: Mapped[str | None] = mapped_column(String(128))
    reason: Mapped[str] = mapped_column(Text)
    raw_text: Mapped[str | None] = mapped_column(Text)

    batch: Mapped[ImportBatch] = relationship(back_populates="errors")


class RawRecord(Base):
    """一列原始資料。

    normalized 是 mapper 轉出來的結果，raw 是原檔那一列的原樣備份 ——
    兩個都留，日後規則改了可以用 raw 重跑，不必請 Eda 重寄檔案。
    具體的索引欄位等 Phase 4 計算規則定案後再加。
    """

    __tablename__ = "raw_record"
    __table_args__ = (
        UniqueConstraint("batch_id", "source_row_number", name="uq_raw_batch_row"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    batch_id: Mapped[int] = mapped_column(
        ForeignKey("import_batch.id", ondelete="CASCADE"), index=True
    )
    source_row_number: Mapped[int] = mapped_column(Integer)
    normalized: Mapped[dict[str, Any]] = mapped_column(JSON)
    raw: Mapped[dict[str, Any]] = mapped_column(JSON)

    batch: Mapped[ImportBatch] = relationship(back_populates="records")


class Client(Base):
    """一位客戶。

    在這張表出現之前，「客戶」只是 contract.client_name 這個字串 —— 於是沒有
    合約的客戶不存在，而新簽約時順序正好相反：人先來，合約才建。

    **身分是 id，不是姓名。** 姓名刻意沒有唯一約束 —— 兩位「王小明」是會發生
    的事，擋住的話使用者只能把第二位寫成「王小明2」，那是把身分塞進顯示用的
    欄位（見 migration d1b83f05ae27）。

    合約經 contract.client_code 指過來，所以改名不必動合約的關聯。
    contract.client_name 仍然留著，那是匯入檔上的原文。
    """

    __tablename__ = "client"

    id: Mapped[int] = mapped_column(primary_key=True)
    # 對外講得出口的編號（BKS-A3F9K2），同時是合約關聯的鍵（contract.client_code）。
    #
    # NOT NULL 是因為它是關聯鍵：可為空的話，「這張合約沒指定客戶」與「這位
    # 客戶還沒發編號」會變成同一種狀態，查不出是哪一種。
    # 唯一約束在這裡，不只靠 clients.generate_code 的查詢（那擋不住並行）
    code: Mapped[str] = mapped_column(String(16), unique=True, index=True)
    name: Mapped[str] = mapped_column(String(128), index=True)
    note: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, onupdate=utcnow)


class Contract(Base):
    """一張合約。

    身分是「買入帳號 + 進場日期」—— 一個帳號會有多張合約（不同進場日、不同
    金額、不同紅利日），所以帳號本身不是身分。

    來源是 Eda 的總表 —— 累積清單，每週在底部追加新簽的，舊列留著。
    """

    __tablename__ = "contract"
    __table_args__ = (
        UniqueConstraint("buy_account", "trade_date", name="uq_contract_identity"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    buy_account: Mapped[str] = mapped_column(String(64), index=True)
    trade_date: Mapped[date] = mapped_column(Date, index=True)
    sell_account: Mapped[str | None] = mapped_column(String(64))
    # 檔案上那一格寫什麼。保留原文，不因為客戶改名就跟著變 —— 對帳時要能
    # 拿它跟手上那份 Excel 逐格比對
    client_name: Mapped[str | None] = mapped_column(String(128))
    # 這張合約屬於誰，存客戶編號（BKS-A3F9K2）。
    #
    # 可為空：匯入的檔案目前只有姓名，對到兩位同名客戶時沒有人能決定是哪一位，
    # 那種列要進得來但標示成未關聯等人處理（見 migration f2a61c84de95）。
    client_code: Mapped[str | None] = mapped_column(
        ForeignKey("client.code", ondelete="SET NULL"), index=True
    )
    amount_usd: Mapped[int | None] = mapped_column(BigInteger)
    # 金額那一格解不出美元時的原文。總表有 'HK30' 這種港幣寫法 —— 倍數只有
    # Eda 知道，系統不猜（猜錯是一筆不會報錯的錯帳），所以 amount_usd 留 None、
    # 原文存這裡，等人工指定 override_amount_usd。見 mapper 的 money_text。
    amount_raw: Mapped[str | None] = mapped_column(String(32))

    # 紅利日拆成兩欄（來源檔 F 欄一格同時裝著兩件事，見 mapper 的 bonus_day）。
    # 號數存整數不存「每月 02 號」原文：週報表就是按號數分組，而且「該週含月底
    # 時要補發當月沒有的日期」那條規則是在比整數。
    bonus_day_of_month: Mapped[int | None] = mapped_column(Integer, index=True)
    # 出金／平倉／周年(已平倉)。存原文不做 enum —— Eda 哪天多寫一種狀態，
    # 整批資料不該因此進不來
    bonus_status: Mapped[str | None] = mapped_column(String(64), index=True)

    # 匯率存 Decimal 原文字串，與 mapper 的 decimal transform 一致，不轉 float。
    # 這裡也可能是非數字：總表列 86 是 'HKD7.83651'，那是 Eda 標記「要人工指定
    # 匯率」的寫法。算報表時解不出 Decimal 就擋住不發，見 override_fx_rate。
    fx_rate: Mapped[str | None] = mapped_column(String(32))
    # 總表 H 欄「日」。存 Decimal 原文不存整數 —— 實測只有 20／18，但總表 X2 的
    # 註解寫「9/27MT扣帳17.4」，係數會有小數
    rate_coefficient: Mapped[str | None] = mapped_column(String(32))
    # 總表 I 欄。實測 345 列全是 30，但它是輸入欄不是常數 —— 不存的話哪天 Eda
    # 改成別的值，紅利會錯得很安靜
    bonus_days: Mapped[int | None] = mapped_column(Integer)
    # 總表 Y 欄附註：月領／出金／複利滾存…，是領取方式不是 bonus_status
    receipt_note: Mapped[str | None] = mapped_column(String(128))

    # 總表 J～O，Eda 在檔案裡用公式算好的值。收進來不是為了拿去用 ——
    # 系統自己算完要能逐列跟它對帳，差異才看得出來。可為 null：3%、3%/3、
    # 進場耗損在條件不成立時來源檔就是空白。
    bonus: Mapped[int | None] = mapped_column(BigInteger)
    bonus_3pct: Mapped[int | None] = mapped_column(BigInteger)
    bonus_3pct_third: Mapped[int | None] = mapped_column(BigInteger)
    entry_cost: Mapped[int | None] = mapped_column(BigInteger)
    subtotal: Mapped[int | None] = mapped_column(BigInteger)
    amount_twd: Mapped[int | None] = mapped_column(BigInteger)

    # 人工指定的匯率與係數。**不在 CONTRACT_COMPARE_FIELDS 裡** —— 它們是人在
    # 網頁上填的、不在 Eda 的檔案裡，進了那份清單的話下一次重匯會把它們寫回
    # None，列 86 指定的 33.1 就這樣靜悄悄消失。
    #
    # 算報表時：匯率先看 override_fx_rate，沒有才用 fx_rate；係數同理；
    # 金額先看 override_amount_usd，沒有才用 amount_usd。
    override_fx_rate: Mapped[str | None] = mapped_column(String(32))
    # 非美元那幾列的美元金額，由人填。存 micros 與 amount_usd 同單位 ——
    # 兩欄會在同一個 coalesce 裡被加總，單位不同會錯 100 萬倍。
    override_amount_usd: Mapped[int | None] = mapped_column(BigInteger)
    override_rate_coefficient: Mapped[str | None] = mapped_column(String(32))
    override_reason: Mapped[str | None] = mapped_column(Text)

    # 總表 Z 欄合約帳號（WV 1392 / WI 1043）與備註。備註在來源檔散在 AA/AB/AC
    # 三欄且互不重疊，請 Eda 併成一欄 —— 一個內部欄位只能對到一個來源欄。
    doc_no: Mapped[str | None] = mapped_column(String(32))
    remark: Mapped[str | None] = mapped_column(Text)
    first_seen_batch_id: Mapped[int | None] = mapped_column(ForeignKey("import_batch.id"))
    last_seen_batch_id: Mapped[int | None] = mapped_column(ForeignKey("import_batch.id"))
    # 這張合約【最近一次】出現在哪一次匯出裡（與 BonusPeriod 同一套語意）。
    # 總表匯出的是合約本身的資料，不是出入金 —— 這兩欄回答的是「這些客戶資料
    # 被誰帶走過」，不是「這筆錢付過了沒」。
    export_code: Mapped[str | None] = mapped_column(String(32), index=True)
    export_file_name: Mapped[str | None] = mapped_column(String(128), index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, onupdate=utcnow)

    periods: Mapped[list["BonusPeriod"]] = relationship(
        back_populates="contract", cascade="all, delete-orphan"
    )
    lots: Mapped["ContractLots | None"] = relationship(
        back_populates="contract", cascade="all, delete-orphan", uselist=False
    )
    payouts: Mapped[list["WeeklyPayout"]] = relationship(
        back_populates="contract", cascade="all, delete-orphan"
    )
    client: Mapped["Client | None"] = relationship(lazy="joined")

    @property
    def display_client(self) -> str:
        """畫面上要顯示哪個名字。

        關聯得到客戶就用客戶當下的名字（客戶改名，所有合約跟著顯示新名字，
        不必去改每一列）；關聯不到就退回檔案原文，那至少還看得出這張合約
        是誰的 —— 顯示空白會讓人以為資料掉了。
        """
        if self.client is not None:
            return self.client.name
        return self.client_name or "—"

    @property
    def is_manual(self) -> bool:
        """這張合約目前的值有沒有任何批次背書。

        問的不是「誰建的」而是「能不能放心讓人改」—— 兩個 batch_id 都空，
        表示沒有任何一份 Eda 的檔案寫過這幾欄，人工改它不會蓋掉對過帳的資料。

        手動建的合約被總表覆蓋時，writing.py 會寫上 last_seen_batch_id，
        於是它自動變成唯讀，不需要另一套狀態欄位。

        邊角：總表帶到這張合約、而且每一欄都跟人填的一模一樣（判成 SEEN）時，
        writing.py 刻意整列不動、連 last_seen_batch_id 都不寫，所以它會繼續
        算「手動」。金額不受影響，只是編輯權多留一陣子。
        """
        return self.first_seen_batch_id is None and self.last_seen_batch_id is None


class ContractLots(Base):
    """一張合約的手數與複利（總表 P～W）。

    跟 contract 分成兩張表，是照規格自己劃的那條線：「截止日只影響手數，不影響
    週報表的紅利和業績 3%」。手數有自己的時間基準（當月截止日、系統日期、複利
    入帳日），跟紅利那一套完全不交集 —— 分開之後算週報表的那一側不必認識它。

    一對一，所以 contract_id 直接當主鍵，不另外發一個 id。

    金額型欄位（手數、手數小計、當月複利、複利手數小計）存 Decimal 原文字串，
    **不走 micro-USD** —— 它們是口數不是錢，money.py 那一套不適用。實測有 -2.5、
    0.25、0.03 這種值，而 W 複利手數小計 = U 當月複利 × V 複利天數（0.03 × 666
    = 19.98）也驗得過。
    """

    __tablename__ = "contract_lots"

    contract_id: Mapped[int] = mapped_column(
        ForeignKey("contract.id", ondelete="CASCADE"), primary_key=True
    )
    system_date: Mapped[date | None] = mapped_column(Date)
    lots: Mapped[str | None] = mapped_column(String(32))
    lot_days: Mapped[int | None] = mapped_column(Integer)
    lots_subtotal: Mapped[str | None] = mapped_column(String(32))
    compound_date: Mapped[date | None] = mapped_column(Date)
    compound_monthly: Mapped[str | None] = mapped_column(String(32))
    # 複利天數沒有 30 天上限（手數的 R 欄才有）—— 實測是 666 天
    compound_days: Mapped[int | None] = mapped_column(Integer)
    compound_lots_subtotal: Mapped[str | None] = mapped_column(String(32))

    contract: Mapped[Contract] = relationship(back_populates="lots")


class BonusPeriod(Base):
    """Eda 的週表工作表匯進來的那一期發放。**已停用。**

    2026-12-30 拔掉週表匯入（匯入只走總表），這張表不再有任何寫入，程式也
    沒有一處讀它。表留著不做 migration：拔掉時它是 0 列，而 libsql 的 DDL
    不在交易裡，drop 到一半失敗的代價大於留一張空表。

    要發的錢一律看 WeeklyPayout —— 系統自己從總表算出來的那一份。
    """

    __tablename__ = "bonus_period"
    __table_args__ = (
        UniqueConstraint("contract_id", "period_start", name="uq_period_contract"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    contract_id: Mapped[int] = mapped_column(
        ForeignKey("contract.id", ondelete="CASCADE"), index=True
    )
    period_start: Mapped[date] = mapped_column(Date, index=True)
    period_end: Mapped[date] = mapped_column(Date)
    bonus: Mapped[int | None] = mapped_column(BigInteger)
    bonus_7day: Mapped[int | None] = mapped_column(BigInteger)
    bonus_3pct: Mapped[int | None] = mapped_column(BigInteger)
    entry_cost: Mapped[int | None] = mapped_column(BigInteger)
    subtotal: Mapped[int | None] = mapped_column(BigInteger)
    mt_debit: Mapped[int | None] = mapped_column(BigInteger)
    batch_id: Mapped[int] = mapped_column(ForeignKey("import_batch.id"), index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)

    # 這一期【最近一次】出現在哪一次匯出裡。「出過沒」要問 ExportLine ——
    # 這兩欄放不下第二次（見 ExportLine 的說明），只用來在畫面上快速顯示。
    #
    # 標記放在這一層而不是 contract：同一張合約每個月都會再有一期，寫在合約上
    # 第二期就會蓋掉第一期，之後再也分不出哪一期出過。
    #
    # 兩欄並存是刻意的：export_code 指向 export_record.code，join 得到那次匯出的
    # 筆數、總額、有沒有確認上傳；export_file_name 是人手上真正拿到的那個檔名，
    # 拿著檔案回頭查是哪一批時靠它。
    #
    # 沒有 DB 層的 FK 約束：SQLite 不支援對既有表 ALTER 加 FK，只能整張重建，
    # 而 libsql 的 DDL 不在交易裡 —— 重建到一半失敗會留下壞掉的表。這張表有
    # 真實資料，不值得為了約束冒這個險。關聯的正確性由 app/routes/data.py
    # 那一處寫入負責：兩欄一起寫，來源都是同一個 ExportRecord。
    export_code: Mapped[str | None] = mapped_column(String(32), index=True)
    export_file_name: Mapped[str | None] = mapped_column(String(128), index=True)

    contract: Mapped[Contract] = relationship(back_populates="periods")


class WeeklyReport(Base):
    """一次「產生這一期的週表」。

    系統自己從總表算出來的那一份。（曾經有另一條線 bonus_period，是 Eda 的
    週表工作表匯進來的，2026-12-30 拔掉。）

    同一期可以有很多筆（每重算一次一筆），WeeklyPayout.report_id 指向最近一次。
    """

    __tablename__ = "weekly_report"

    id: Mapped[int] = mapped_column(primary_key=True)
    period_start: Mapped[date] = mapped_column(Date, index=True)
    period_end: Mapped[date] = mapped_column(Date)

    # 算這一期時用的是哪一版規則。MT 扣帳係數與捨入在來源檔裡本來就不一致，
    # 系統取了多數決的那一套；Eda 回覆後會有 v2，而已經發出去的那幾期必須
    # 還能說出自己是用哪一版算的
    rule_version: Mapped[str] = mapped_column(String(16))

    generated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    generated_by: Mapped[str] = mapped_column(String(64))

    line_count: Mapped[int] = mapped_column(Integer, default=0)
    blocked_count: Mapped[int] = mapped_column(Integer, default=0)
    # 小計合計（台幣 micros）。畫面要的數字，每次都重算一遍沒有意義
    subtotal_twd: Mapped[int] = mapped_column(BigInteger, default=0)

    # 因為「買入帳號 + 進場日」撞號而被合併掉的合約數（docs/eda-問題清單.md A0）。
    # 合併掉的是不同的錢，所以這一期會少發 —— 數字為 0 之前，這份報表不能
    # 當成「全部」看待，畫面與匯出確認頁都要把它講出來
    collision_contracts: Mapped[int] = mapped_column(Integer, default=0)
    collision_note: Mapped[str | None] = mapped_column(Text)

    payouts: Mapped[list["WeeklyPayout"]] = relationship(back_populates="report")


class WeeklyPayout(Base):
    """這一期這張合約要發的錢（系統算的）。

    身分跟 bonus_period 同構，是刻意的：對帳就是一個 join。

    **id 必須穩定。** export_line.source_id 是整數，「這筆錢出過沒」靠它問。
    重算若是刪掉重建一批新列，已匯出的那些會回到「尚未匯出」，操作者照提示
    用「只匯沒出過的」再匯一次，同一筆錢就上傳 CRM 兩次。所以重算是 upsert
    同一列，不是新增一批。

    **一張表裡有兩種幣別**：bonus / bonus_3pct / bonus_3pct_third / entry_cost /
    subtotal 都乘過匯率，是台幣；mt_debit 沒乘匯率，是美元。見
    app/weekly.py 的 TWD_FIELDS。
    """

    __tablename__ = "weekly_payout"
    __table_args__ = (
        UniqueConstraint("contract_id", "period_start", name="uq_weekly_payout"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    contract_id: Mapped[int] = mapped_column(
        ForeignKey("contract.id", ondelete="CASCADE"), index=True
    )
    period_start: Mapped[date] = mapped_column(Date, index=True)
    period_end: Mapped[date] = mapped_column(Date)

    # bonus = 紅利區（紅利日落在本期）；perf3 = 業績 3% 區（進場滿 7 天落在本期）。
    # 實測六期兩區互斥，所以它不進唯一鍵，只說明這一列為什麼會在這裡
    section: Mapped[str] = mapped_column(String(16), index=True)
    # 這一列實際發放的那一天。月底補發時它不等於紅利日號數（11 月沒有 31 號，
    # 那幾列發在 11/30），所以不能從號數反推，要存
    payout_date: Mapped[date] = mapped_column(Date, index=True)

    bonus: Mapped[int | None] = mapped_column(BigInteger)
    bonus_3pct: Mapped[int | None] = mapped_column(BigInteger)
    bonus_3pct_third: Mapped[int | None] = mapped_column(BigInteger)
    entry_cost: Mapped[int | None] = mapped_column(BigInteger)
    subtotal: Mapped[int] = mapped_column(BigInteger)
    mt_debit: Mapped[int | None] = mapped_column(BigInteger)

    # 這一次實際用的匯率與係數。人工指定生效後它跟 contract.fx_rate 不同，
    # 而發出去的錢是照這個算的 —— 不存就再也說不清當時是用什麼算的
    used_fx_rate: Mapped[str] = mapped_column(String(32))
    used_rate_coefficient: Mapped[str | None] = mapped_column(String(32))

    report_id: Mapped[int] = mapped_column(ForeignKey("weekly_report.id"), index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, onupdate=utcnow)

    # 與 BonusPeriod 同一套語意：最近一次出現在哪一份匯出裡。「出過沒」要問
    # ExportLine，這兩欄只是畫面上的快速顯示
    export_code: Mapped[str | None] = mapped_column(String(32), index=True)
    export_file_name: Mapped[str | None] = mapped_column(String(128), index=True)

    contract: Mapped[Contract] = relationship(back_populates="payouts")
    report: Mapped[WeeklyReport] = relationship(back_populates="payouts")


class ExportRecord(Base):
    """一次匯出。

    匯入有 import_batch，匯出也要有對應的紀錄 —— 資料帶走的是客戶帳號與金額，
    「誰、什麼時候、帶走了哪一批、多少錢」必須在畫面上問得出來，而不是去翻
    audit_log 的 JSON。

    這張表是需求第 6 節 crm_batch 的地基：編號、內容雜湊、筆數、總金額、
    產生時間都在這裡了。還沒有的是「每一列綁定來源資料」與據此而來的跨批次
    防重 —— 那要等 crm_movement，所以現在 confirmed 只是一個人工註記，
    不會阻止任何人再匯出一次同樣的錢。
    """

    __tablename__ = "export_record"

    id: Mapped[int] = mapped_column(primary_key=True)
    # EX-20261223-001。日期與序號都在裡面
    code: Mapped[str] = mapped_column(String(32), unique=True)
    # 實際送出去的檔名，帶到秒的 timestamp：crm-20261223-174512-001.csv。
    # 唯一 —— 週表的每一列靠它指回「我是在哪一份檔裡被送出去的」
    file_name: Mapped[str] = mapped_column(String(128), unique=True)
    # crm = 七欄的 CRM 出入金格式；data = 給人看的資料匯出
    kind: Mapped[str] = mapped_column(String(16), index=True)
    source: Mapped[str] = mapped_column(String(32))
    file_format: Mapped[str] = mapped_column(String(8))
    # 只有 crm 有意義：這批錢取的是週表的哪一欄
    amount_field: Mapped[str | None] = mapped_column(String(32))
    row_count: Mapped[int] = mapped_column(Integer, default=0)
    total_micros: Mapped[int | None] = mapped_column(BigInteger)
    # 內容雜湊而不是內容本身：要能回答「我手上這份檔是不是這筆紀錄產的」。
    # 存內容是重複下載才需要的，等 crm_batch 再說
    content_sha256: Mapped[str] = mapped_column(String(64), index=True)
    filters: Mapped[dict[str, Any] | None] = mapped_column(JSON)

    status: Mapped[str] = mapped_column(String(16), default="generated", index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, index=True)
    created_by: Mapped[str] = mapped_column(String(64))
    # 人工確認「這份已經上傳到 CRM 了」。需求第 6 節要求記下是誰、什麼時候
    confirmed_at: Mapped[datetime | None] = mapped_column(DateTime)
    confirmed_by: Mapped[str | None] = mapped_column(String(64))
    # 作廢：這份不算數了，它帶走的列回到「尚未匯出」。只有 generated 能作廢，
    # confirmed 代表 CRM 已經入帳，重出就是重複入帳
    voided_at: Mapped[datetime | None] = mapped_column(DateTime)
    voided_by: Mapped[str | None] = mapped_column(String(64))
    void_reason: Mapped[str | None] = mapped_column(String(255))


class ExportLine(Base):
    """一次匯出裡的一列：哪一次匯出、帶走了哪一筆來源資料的哪一個金額欄。

    為什麼不能只靠 bonus_period 上那兩個欄位：那裡只放得下一次匯出。先用
    「小計」匯出、再用「MT扣帳」匯出，第二次會把第一次的編號蓋掉 —— 第一批
    的 ExportRecord 說它有 N 列，回頭卻一列也查不到。更糟的是反過來：小計
    匯出後那些列已經是「已匯出」，操作者照提示用「只匯沒出過的」再匯 MT 扣帳，
    那些列會被整批濾掉，錢就漏發了。

    有了這張表，「出過沒」是針對 (來源列, 金額欄) 問的，兩個金額欄互不干擾。
    這也是需求第 6 節「每一列綁定來源資料」的落點。
    """

    __tablename__ = "export_line"
    __table_args__ = (
        Index("ix_export_line_source", "source_kind", "source_id", "amount_field"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    export_code: Mapped[str] = mapped_column(String(32), index=True)
    # period = bonus_period 的一列；contract = contract 的一列
    source_kind: Mapped[str] = mapped_column(String(16))
    source_id: Mapped[int] = mapped_column(Integer)
    # 取的是哪個金額欄。總表匯出沒有金額欄的概念，是 NULL
    amount_field: Mapped[str | None] = mapped_column(String(32))
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class Mt5Dispatch(Base):
    """一次「審核 + 送出」的單位。

    審核粒度是整批：操作者看總額與筆數、剔除有問題的幾筆，其餘一次通過。通過
    之後才由背景推進器逐筆送 —— 審核與送出刻意分開，是因為 MT5 一筆一個 API
    呼叫，幾百筆跑不完一個 HTTP request，而審核者按下去必須馬上得到回應。
    """

    __tablename__ = "mt5_dispatch"

    id: Mapped[int] = mapped_column(primary_key=True)
    period: Mapped[str] = mapped_column(String(32), index=True)
    status: Mapped[str] = mapped_column(String(16), default="pending_review", index=True)
    note: Mapped[str | None] = mapped_column(Text)

    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    created_by: Mapped[str] = mapped_column(String(64))
    reviewed_at: Mapped[datetime | None] = mapped_column(DateTime)
    reviewed_by: Mapped[str | None] = mapped_column(String(64))

    # 計數反正規化，照 ImportBatch 的慣例：列表頁一次撈幾十批，不要每批都去聚合。
    # 真相仍在 mt5_operation.status，這些只是快取，對帳時以逐筆為準。
    total_ops: Mapped[int] = mapped_column(Integer, default=0)
    sent_ops: Mapped[int] = mapped_column(Integer, default=0)
    failed_ops: Mapped[int] = mapped_column(Integer, default=0)
    in_doubt_ops: Mapped[int] = mapped_column(Integer, default=0)

    halted_reason: Mapped[str | None] = mapped_column(Text)

    # 刻意沒有 cascade="all, delete-orphan"（其他表都有）：動錢的紀錄不該因為
    # 上游被刪就跟著消失。要刪 dispatch 必須先明確處理掉底下每一筆。
    operations: Mapped[list["Mt5Operation"]] = relationship(
        back_populates="dispatch", order_by="Mt5Operation.id"
    )


class Mt5Operation(Base):
    """一筆要打進 MT5 的加減款指令。

    狀態與轉移規則見 app/mt5/states.py —— 這張表只負責存，不負責判斷。
    """

    __tablename__ = "mt5_operation"
    __table_args__ = (
        # 防重真正的防線，而且要擋的是「跨批次」的重複：同一份 Eda 檔案重新
        # 匯入、產生一個新 dispatch 時，同一筆返佣不能再送一次。靠應用層比對
        # 擋不住兩個分頁同時送出，只有 DB 的 index 擋得住。
        #
        # where 條件必須跟 states.OCCUPIES_IDEM_KEY 一致：excluded 不佔名額，
        # 否則審核剔除過一次就永遠不能再送同一筆。
        Index(
            "uq_mt5_idem_live",
            "idem_key",
            unique=True,
            sqlite_where=text("status != 'excluded'"),
            postgresql_where=text("status != 'excluded'"),
        ),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    # 不給 ondelete：預設的 NO ACTION 會讓「刪掉還有指令掛著的 dispatch」直接
    # 失敗，這正是我們要的保護
    dispatch_id: Mapped[int] = mapped_column(ForeignKey("mt5_dispatch.id"), index=True)

    idem_key: Mapped[str] = mapped_column(String(128))
    mt5_login: Mapped[str] = mapped_column(String(32), index=True)

    # 正數加錢、負數扣錢。整數 micros，只有在呼叫 Web API 的那一行才換型別 ——
    # 換算與驗證規則見 app/mt5/client.py
    amount_micros: Mapped[int] = mapped_column(BigInteger)

    kind: Mapped[str] = mapped_column(String(32))
    status: Mapped[str] = mapped_column(String(16), default="pending_review", index=True)

    # 回溯到產生這筆指令的原始資料列。同樣不給 ondelete：還有指令掛著的
    # raw_record 不准被刪掉
    source_record_id: Mapped[int | None] = mapped_column(
        ForeignKey("raw_record.id"), index=True
    )

    deal_ticket: Mapped[str | None] = mapped_column(String(32))

    # 從 MT5 回讀的實際金額。跟 amount_micros 不符就不算成功 —— 前面整套
    # 整數運算的意義全在這一步兌現，不比對等於白做
    confirmed_amount_micros: Mapped[int | None] = mapped_column(BigInteger)

    attempt_count: Mapped[int] = mapped_column(Integer, default=0)
    last_error: Mapped[str | None] = mapped_column(Text)

    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    # 最後一次「開始嘗試送出」的時間，成功與否都會寫。對帳查 MT5 deal 歷史
    # 時要用它當時間窗的錨點 —— sent_at 只有確認成功才有值，兼任不了
    last_attempt_at: Mapped[datetime | None] = mapped_column(DateTime)
    sent_at: Mapped[datetime | None] = mapped_column(DateTime)

    dispatch: Mapped[Mt5Dispatch] = relationship(back_populates="operations")

    @property
    def reference(self) -> str:
        """寫進 MT5 deal 註記欄的短 reference。

        刻意用 property 而不是存一個欄位：它完全由主鍵決定，存起來只是多一個
        會跟 id 不同步的機會。解除 in_doubt 時就是靠它從 MT5 的 deal 註記反查
        回這一筆 —— 註記欄長度有限（暫定 32），放不下完整的 idem_key。
        """
        return f"FL-{self.dispatch_id}-{self.id}"


class TableColumnSetting(Base):
    """總表／週表各區要藏哪幾欄。全站共用一份，不是個人偏好。

    只有系統管理與財務操作改得動（權限 column.manage）—— 它同時決定所有人的
    畫面與總表匯出帶哪幾欄，不是「我自己的檢視」。每次存檔寫一筆稽核。

    存「藏起來的」而不是「要顯示的」：日後加新欄位時預設是出現，不是靜悄悄
    消失。欄位的定義與預設值在 app/table_columns.py。
    """

    __tablename__ = "table_column_setting"

    # 一張表一列。值是 table_columns 裡那三個常數之一
    table_key: Mapped[str] = mapped_column(String(32), primary_key=True)
    hidden: Mapped[list[str]] = mapped_column(JSON, default=list)
    updated_by: Mapped[str] = mapped_column(String(64))
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)

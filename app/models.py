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

from app.permissions import VIEWER, has_perm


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

    def can(self, perm: str) -> bool:
        return has_perm(self.role, perm)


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
    # 用位置取工作表，Python 負索引語意（-1 = 最後一張）。W 專案週表的名稱每週
    # 都不同（20261212-20261218），寫死名字必壞，但位置固定。
    # sheet_name 有值時優先用名字，兩個都沒有才取第一張。
    sheet_index: Mapped[int | None] = mapped_column(Integer)
    header_row: Mapped[int] = mapped_column(Integer, default=1)
    # 這個來源的每一列是什麼：contract = 一張合約（總表）、
    # bonus_period = 某合約在這期的發放（週表）。commit 要靠它決定往哪張表寫。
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
    # 期間在 preview 當下算好就凍結：週五上傳、隔天週六才按確認匯入時，
    # 不能讓同一批資料落到下一期（spec §3）
    period_start: Mapped[date | None] = mapped_column(Date)
    period_end: Mapped[date | None] = mapped_column(Date)
    # 來源工作表的名稱。週表的期間寫在表名裡，而表名是人取的、會忘記改 ——
    # 留著它，預覽頁才講得出「表名寫的是上一期」
    sheet_name: Mapped[str | None] = mapped_column(String(128))
    # 這批實際用的欄位對照，確認當下從 profile 複製的完整快照。不是指向
    # field_mapping —— profile 之後怎麼改，都不該改變「這批資料當時是怎麼
    # 讀進來的」。None = 這道閘門之前就存在的舊批次，顯示時退回讀 profile
    mapping_snapshot: Mapped[list[dict[str, Any]] | None] = mapped_column(JSON)
    committed_at: Mapped[datetime | None] = mapped_column(DateTime)
    committed_by: Mapped[str | None] = mapped_column(String(64))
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

    主鍵是內容雜湊而不是批次：一個 xlsm 裡有總表與週表兩張工作表，各自用一個
    來源格式匯入，是兩個批次、同一份內容。以批次為鍵會把同樣的 59 KB 存兩遍。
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


class Contract(Base):
    """一張合約。

    身分是「買入帳號 + 進場日期」—— 一個帳號會有多張合約（不同進場日、不同
    金額、不同紅利日），所以帳號本身不是身分。

    總表是累積清單（每週在底部追加新簽的，舊列留著），週表則是紅利日落在該週
    的合約；兩邊的列都可能是這張表的來源，所以兩種 record_kind 都會寫到這裡。
    """

    __tablename__ = "contract"
    __table_args__ = (
        UniqueConstraint("buy_account", "trade_date", name="uq_contract_identity"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    buy_account: Mapped[str] = mapped_column(String(64), index=True)
    trade_date: Mapped[date] = mapped_column(Date, index=True)
    sell_account: Mapped[str | None] = mapped_column(String(64))
    client_name: Mapped[str | None] = mapped_column(String(128))
    amount_usd: Mapped[int | None] = mapped_column(BigInteger)
    bonus_day: Mapped[str | None] = mapped_column(String(64))
    # 匯率存 Decimal 原文字串，與 mapper 的 decimal transform 一致，不轉 float
    fx_rate: Mapped[str | None] = mapped_column(String(32))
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


class BonusPeriod(Base):
    """一張合約在某一期（週六～週五）的發放。

    同一張合約每個月都會在週表再出現一次，所以期間是身分的一部分。
    金額可為 null：0.03 / 3%/3 / 進場耗損 在條件不成立時，來源檔就是空白。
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

from __future__ import annotations

from datetime import date, datetime, timezone

import pytest
from sqlalchemy import select, text

from app.contracts import RowStatus
from app.permissions import ADMIN as ADMIN_ROLE, OPERATOR as OPERATOR_ROLE, REVIEWER as REVIEWER_ROLE
from app.importing.service import (
    DuplicateImport,
    ImportRejected,
    apply_mapping,
    begin_import,
    commit_import,
    default_pairs,
    discard_import,
    void_import,
)
from app.models import (
    ContractLots,
    AuditLog,
    BonusPeriod,
    Contract,
    FieldMapping,
    ImportBatch,
    ImportError,
    RawRecord,
    SourceProfile,
)

UPLOADER = "robert"
# 權責分離：確認匯入的必須是另一個人
REVIEWER = "wendy"

CSV_OK = "客戶信箱,帳號,金額,日期\nalice@example.com,0012345,100.00,2026-04-01\nbob@example.com,0012346,50.5,2026-04-02\n"
CSV_WITH_BAD_ROWS = (
    "客戶信箱,帳號,金額,日期\n"
    "alice@example.com,0012345,100.00,2026-04-01\n"
    "not-an-email,0012346,50.5,2026-04-02\n"
    "carol@example.com,0012347,abc,2026-04-03\n"
)


@pytest.fixture
def profile(session) -> SourceProfile:
    p = SourceProfile(code="eda_daily", name="Eda 日檔", file_kind="csv", header_row=1)
    session.add(p)
    session.flush()
    session.add_all(
        [
            FieldMapping(profile_code=p.code, source_column="客戶信箱", target_field="email",
                         transform="email", required=True, sort_order=0),
            FieldMapping(profile_code=p.code, source_column="帳號", target_field="buy_account",
                         transform="account_no", sort_order=1),
            FieldMapping(profile_code=p.code, source_column="金額", target_field="amount_usd",
                         transform="money", required=True, sort_order=2),
            FieldMapping(profile_code=p.code, source_column="日期", target_field="trade_date",
                         transform="date", sort_order=3),
        ]
    )
    session.commit()
    session.refresh(p)
    return p


def do_preview(session, text, filename="eda.csv", profile_code="eda_daily"):
    """上傳 + 用預設配對確認對照。

    多數測試要驗的是對照之後的事，不是對照本身 —— 對照本身的測試在
    test_rows_are_read_only_after_the_mapping_is_confirmed 那一組。
    """
    staged = begin_import(
        session, data=text.encode("utf-8"), filename=filename,
        profile_code=profile_code, actor=UPLOADER,
    )
    pairs, _ = default_pairs(session, staged.batch.profile, staged.columns)
    return apply_mapping(session, staged.batch.id, pairs=pairs, actor=UPLOADER)


def test_preview_does_not_commit_anything(session, profile):
    result = do_preview(session, CSV_OK)
    assert result.batch.status == "parsed"
    assert result.batch.ok_rows == 2
    assert result.batch.error_rows == 0
    # 資料已經解析進來，但還沒算「已匯入」
    assert session.scalar(select(ImportBatch.status).where(ImportBatch.id == result.batch.id)) == "parsed"


def test_committed_import_records_who_and_when(session, profile):
    batch = do_preview(session, CSV_OK).batch
    committed = commit_import(session, batch.id, actor=REVIEWER, accept_errors=False)

    assert committed.status == "committed"
    assert committed.committed_by == REVIEWER
    assert committed.committed_at is not None

    log = session.scalar(select(AuditLog).where(AuditLog.action == "import.commit"))
    assert log.actor == REVIEWER
    assert log.detail["sha256"] == committed.file_sha256


def test_same_file_cannot_be_imported_twice(session, profile):
    batch = do_preview(session, CSV_OK).batch
    commit_import(session, batch.id, actor=REVIEWER, accept_errors=False)

    with pytest.raises(DuplicateImport) as exc:
        do_preview(session, CSV_OK, filename="重新寄一次.csv")
    assert f"#{batch.id}" in str(exc.value)


def test_duplicate_is_blocked_at_commit_even_if_both_were_staged_first(session, profile):
    """兩個分頁各自上傳同一個檔，兩個都還是 parsed —— 只有一個能 commit。

    這道防線在 DB（partial unique index），不是應用層的比對，所以搶在同一
    瞬間也擋得住。
    """
    first = do_preview(session, CSV_OK, filename="a.csv").batch
    second = do_preview(session, CSV_OK, filename="b.csv").batch
    assert first.id != second.id

    commit_import(session, first.id, actor=REVIEWER, accept_errors=False)
    with pytest.raises(DuplicateImport):
        commit_import(session, second.id, actor="eda", accept_errors=False)

    assert session.get(ImportBatch, second.id).status == "parsed"


def test_failed_rows_are_listed_not_dropped(session, profile):
    result = do_preview(session, CSV_WITH_BAD_ROWS)
    batch = result.batch

    assert batch.total_rows == 3
    assert batch.ok_rows == 1
    assert batch.error_rows == 2

    errors = session.scalars(
        select(ImportError).where(ImportError.batch_id == batch.id).order_by(ImportError.row_number)
    ).all()
    # 列號要對得上使用者在原檔看到的位置
    assert [e.row_number for e in errors] == [3, 4]
    assert [e.column_name for e in errors] == ["客戶信箱", "金額"]
    assert errors[0].raw_text == "not-an-email"


def test_rows_with_errors_block_commit_until_explicitly_accepted(session, profile):
    batch = do_preview(session, CSV_WITH_BAD_ROWS).batch

    with pytest.raises(ImportRejected, match="2 列解析失敗"):
        commit_import(session, batch.id, actor=REVIEWER, accept_errors=False)
    assert session.get(ImportBatch, batch.id).status == "parsed"

    committed = commit_import(session, batch.id, actor=REVIEWER, accept_errors=True)
    assert committed.status == "committed"
    assert committed.ok_rows == 1
    # 錯誤列即使在匯入後也留著，日後查得到當初漏了什麼
    assert session.scalar(
        select(ImportError).where(ImportError.batch_id == batch.id)
    ) is not None


def test_nothing_parsed_cannot_be_committed(session, profile):
    batch = do_preview(session, "客戶信箱,帳號,金額,日期\nbad,x,y,z\n").batch
    with pytest.raises(ImportRejected, match="沒有任何一列解析成功"):
        commit_import(session, batch.id, actor=REVIEWER, accept_errors=True)


def test_every_record_traces_back_to_its_source_row(session, profile):
    batch = do_preview(session, CSV_OK).batch
    records = session.scalars(
        select(RawRecord).where(RawRecord.batch_id == batch.id).order_by(RawRecord.source_row_number)
    ).all()

    assert [r.source_row_number for r in records] == [2, 3]
    assert records[0].normalized["email"] == "alice@example.com"
    assert records[0].normalized["buy_account"] == "0012345"
    assert records[0].normalized["amount_usd"] == 100_000_000
    # raw 保留原樣，規則改了可以重跑，不必回頭跟 Eda 要檔案
    assert records[0].raw["金額"] == "100.00"


def test_missing_columns_no_longer_reject_the_file_they_default_to_unmapped(
    session, profile
):
    """欄名對不上不再整批拒絕 —— 那變成對照畫面要解決的事。

    缺的那幾欄預設成「不匯入」，使用者可以當場指到別欄；真的沒有就讓它
    進來是空值。身分欄位缺了還是會擋，那在
    test_identity_field_left_unmapped_is_rejected。
    """
    staged = begin_import(
        session, data="客戶信箱,帳號\nalice@example.com,1\n".encode("utf-8"),
        filename="eda.csv", profile_code="eda_daily", actor=UPLOADER,
    )

    pairs, _ = default_pairs(session, staged.batch.profile, staged.columns)

    assert pairs["amount_usd"] is None
    assert pairs["trade_date"] is None
    assert pairs["email"] == "客戶信箱"


def test_profile_without_mappings_cannot_be_used(session):
    session.add(SourceProfile(code="empty", name="沒設定", file_kind="csv"))
    session.commit()
    with pytest.raises(ImportRejected, match="還沒有欄位對照設定"):
        do_preview(session, CSV_OK, profile_code="empty")


def test_discarding_a_staged_batch_removes_its_rows(session, profile):
    batch = do_preview(session, CSV_OK).batch
    discard_import(session, batch.id, actor="robert")

    assert session.get(ImportBatch, batch.id) is None
    assert session.scalars(select(RawRecord).where(RawRecord.batch_id == batch.id)).all() == []
    assert session.scalar(select(AuditLog).where(AuditLog.action == "import.discard")) is not None


def test_committed_batch_cannot_be_discarded(session, profile):
    batch = do_preview(session, CSV_OK).batch
    commit_import(session, batch.id, actor=REVIEWER, accept_errors=False)

    with pytest.raises(ImportRejected, match="不能直接丟棄"):
        discard_import(session, batch.id, actor="robert")
    assert session.get(ImportBatch, batch.id) is not None


def test_discarded_file_can_be_uploaded_again(session, profile):
    # 丟棄不應該佔用「同檔案只能匯入一次」的名額
    batch = do_preview(session, CSV_OK).batch
    discard_import(session, batch.id, actor="robert")
    again = do_preview(session, CSV_OK).batch
    assert again.status == "parsed"


def test_source_file_is_stored_in_the_database(session, profile):
    from app.models import ImportFile

    batch = begin_import(
        session, data=CSV_OK.encode("utf-8"), filename="eda.csv",
        profile_code="eda_daily", actor="robert", content_type="text/csv",
    ).batch

    # 主鍵是內容雜湊，不是批次 —— 同一份內容只存一次
    stored = session.get(ImportFile, batch.file_sha256)
    # 原始檔跟著 DB 走：換機器、重建 server 都還回溯得到來源
    assert stored.content.decode("utf-8") == CSV_OK
    assert stored.content_type == "text/csv"
    assert batch.file_size == len(CSV_OK.encode("utf-8"))


def test_discarding_a_batch_removes_the_stored_file_too(session, profile):
    from app.models import ImportFile

    batch = do_preview(session, CSV_OK).batch
    discard_import(session, batch.id, actor="robert")
    assert session.get(ImportFile, batch.id) is None


def test_large_import_uses_batched_inserts(session, profile):
    """五千列要能一次匯入完，而且每批 INSERT 是一個 statement。

    在 Turso 上每個 statement 是一次網路往返，逐筆寫入五千列要跑七分鐘。
    """
    from sqlalchemy import event

    from app.importing.service import INSERT_CHUNK

    header = "客戶信箱,帳號,金額,日期\n"
    rows = "".join(
        f"user{i}@example.com,00{i:05d},{i}.50,2026-04-01\n" for i in range(5000)
    )

    statements: list[str] = []

    @event.listens_for(session.bind, "before_cursor_execute")
    def _capture(conn, cursor, statement, params, context, executemany):
        if "INSERT INTO raw_record" in statement:
            statements.append(statement)

    batch = do_preview(session, header + rows, filename="big.csv").batch
    event.remove(session.bind, "before_cursor_execute", _capture)

    assert batch.ok_rows == 5000
    # 5000 列 ÷ 每批 500 = 10 個 statement，不是 5000 個
    assert len(statements) == 5000 // INSERT_CHUNK
    assert statements[0].count("(?, ?, ?, ?)") == INSERT_CHUNK


@pytest.fixture
def weekly_profile(session) -> SourceProfile:
    """同一個檔案的另一張工作表。欄位對照一樣，但是不同的來源格式。"""
    p = SourceProfile(code="eda_weekly", name="Eda 週檔", file_kind="csv", header_row=1)
    session.add(p)
    session.flush()
    session.add_all(
        [
            FieldMapping(profile_code=p.code, source_column="客戶信箱", target_field="email",
                         transform="email", required=True, sort_order=0),
            FieldMapping(profile_code=p.code, source_column="帳號", target_field="buy_account",
                         transform="account_no", sort_order=1),
            FieldMapping(profile_code=p.code, source_column="金額", target_field="amount_usd",
                         transform="money", required=True, sort_order=2),
            FieldMapping(profile_code=p.code, source_column="日期", target_field="trade_date",
                         transform="date", sort_order=3),
        ]
    )
    session.commit()
    session.refresh(p)
    return p


def test_same_file_with_another_profile_is_not_a_duplicate(session, profile, weekly_profile):
    """一個 xlsm 檔裡有總表與週表，各自對應一個 profile —— 那是兩批不同的資料。

    防重鍵若只有 sha256，第二張工作表會被當成「這個檔案匯過了」而擋下來，
    而且使用者只會看到一行 flash、匯入紀錄裡什麼都沒有。
    """
    first = do_preview(session, CSV_OK).batch
    commit_import(session, first.id, actor=REVIEWER, accept_errors=False)

    second = do_preview(session, CSV_OK, profile_code="eda_weekly").batch
    commit_import(session, second.id, actor=REVIEWER, accept_errors=False)

    assert session.get(ImportBatch, second.id).status == "committed"


def test_same_file_same_profile_is_still_a_duplicate(session, profile, weekly_profile):
    """放寬防重鍵之後，原本的防線不能跟著鬆掉。"""
    first = do_preview(session, CSV_OK).batch
    commit_import(session, first.id, actor=REVIEWER, accept_errors=False)

    with pytest.raises(DuplicateImport):
        do_preview(session, CSV_OK, filename="再寄一次.csv")


CSV_WEEK_TWO = CSV_OK + "carol@example.com,0012347,80.00,2026-04-03\n"


def test_preview_freezes_the_period_on_the_batch(session, profile, monkeypatch):
    profile.record_kind = "bonus_period"
    session.commit()
    # 2026-12-15（週二）上傳 → 期間是 12/12（六）～12/18（五）
    monkeypatch.setattr("app.importing.service.utcnow",
                        lambda: datetime(2026, 12, 15, 2, 0, tzinfo=timezone.utc))
    result = do_preview(session, CSV_OK)
    assert result.batch.period_start == date(2026, 12, 12)
    assert result.batch.period_end == date(2026, 12, 18)


def test_contract_profile_has_no_period(session, profile):
    profile.record_kind = "contract"
    session.commit()
    result = do_preview(session, CSV_OK)
    assert result.batch.period_start is None


def _xlsx_with_sheet(sheet_name: str) -> bytes:
    """產生一張指定表名的 xlsx，用來測表名與推算期間的比對。"""
    import io

    import openpyxl

    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = sheet_name
    ws.append(["客戶信箱", "帳號", "金額", "日期"])
    ws.append(["alice@example.com", "0012345", "100.00", "2026-04-01"])
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def _stage_xlsx(session, profile, sheet_name, monkeypatch, filename="w.xlsx"):
    profile.record_kind = "bonus_period"
    profile.file_kind = "xlsx"
    profile.sheet_index = -1
    session.commit()
    monkeypatch.setattr("app.importing.service.utcnow",
                        lambda: datetime(2026, 12, 15, 2, 0, tzinfo=timezone.utc))
    return begin_import(session, data=_xlsx_with_sheet(sheet_name), filename=filename,
                        profile_code=profile.code, actor="robert")


def test_sheet_name_matching_the_period_does_not_warn(session, profile, monkeypatch):
    result = _stage_xlsx(session, profile, "20261212-20261218", monkeypatch)
    assert result.period_mismatch is None


def test_sheet_name_from_another_week_is_reported(session, profile, monkeypatch):
    # Eda 複製上週的檔忘記改表名，或是下週才補匯上週的檔
    result = _stage_xlsx(session, profile, "20261205-20261211", monkeypatch)
    assert result.period_mismatch == (date(2026, 12, 5), date(2026, 12, 11))
    assert result.batch.period_start == date(2026, 12, 12)  # 仍以推算為準


def test_unparseable_sheet_name_is_not_a_mismatch(session, profile, monkeypatch):
    result = _stage_xlsx(session, profile, "總表", monkeypatch)
    assert result.period_mismatch is None


def test_commit_writes_contracts(session, profile):
    result = do_preview(session, CSV_OK)
    commit_import(session, result.batch.id, actor=REVIEWER, accept_errors=False)
    assert session.query(Contract).count() == 2


def test_accumulating_list_marks_old_rows_seen_and_new_row_new(session, profile):
    """累積清單：第二週的檔含著第一週那些列，再追加這週新簽的。

    不能直接重送 CSV_OK —— 內容相同 sha256 就相同，會先被檔案層級的
    DuplicateImport 擋下，根本測不到列層級的判定。
    """
    first = do_preview(session, CSV_OK)
    commit_import(session, first.batch.id, actor=REVIEWER, accept_errors=False)
    second = do_preview(session, CSV_WEEK_TWO, filename="eda-w2.csv")
    assert [d.status for d in second.decisions] == [
        RowStatus.SEEN, RowStatus.SEEN, RowStatus.NEW,
    ]


def test_accumulating_list_does_not_duplicate_contracts(session, profile):
    first = do_preview(session, CSV_OK)
    commit_import(session, first.batch.id, actor=REVIEWER, accept_errors=False)
    second = do_preview(session, CSV_WEEK_TWO, filename="w2.csv")
    commit_import(session, second.batch.id, actor=REVIEWER, accept_errors=False)
    # 重送的兩列不得再長出合約，只有新的那列會
    assert session.query(Contract).count() == 3


def test_conflict_is_not_overwritten_by_default(session, profile):
    first = do_preview(session, CSV_OK)
    commit_import(session, first.batch.id, actor=REVIEWER, accept_errors=False)
    changed = CSV_OK.replace("100.00", "999.00")
    second = do_preview(session, changed, filename="changed.csv")
    commit_import(session, second.batch.id, actor=REVIEWER, accept_errors=False)
    assert 999_000_000 not in {c.amount_usd for c in session.query(Contract).all()}


def test_conflict_overwrites_when_key_is_selected(session, profile):
    first = do_preview(session, CSV_OK)
    commit_import(session, first.batch.id, actor=REVIEWER, accept_errors=False)
    changed = CSV_OK.replace("100.00", "999.00")
    second = do_preview(session, changed, filename="changed2.csv")
    commit_import(session, second.batch.id, actor=REVIEWER, accept_errors=False,
                  overwrite_keys={("0012345", "2026-04-01")})
    assert 999_000_000 in {c.amount_usd for c in session.query(Contract).all()}
    # 覆蓋要留痕
    assert "contract.overwrite" in {a.action for a in session.query(AuditLog).all()}


def test_weekly_row_creates_its_contract(session, profile):
    # 週表有合約不在總表裡（範本有 24 個這樣的帳號），
    # 不得因為找不到合約就寫不進去
    profile.record_kind = "bonus_period"
    session.commit()
    result = do_preview(session, CSV_OK)
    commit_import(session, result.batch.id, actor=REVIEWER, accept_errors=False)
    assert session.query(Contract).count() == 2
    assert session.query(BonusPeriod).count() == 2


def test_profile_without_record_kind_is_rejected(session, profile):
    profile.record_kind = ""
    session.commit()
    result = do_preview(session, CSV_OK)
    with pytest.raises(ImportRejected, match="record_kind"):
        commit_import(session, result.batch.id, actor=REVIEWER, accept_errors=False)


# --- 週表（record_kind = bonus_period）的身分是「合約 + 期間」，不是合約 ---

WEEKLY_CSV = (
    "客戶信箱,帳號,金額,日期,紅利\n"
    "alice@example.com,0012345,100.00,2026-04-01,10.00\n"
    "bob@example.com,0012346,50.5,2026-04-02,20.00\n"
)


@pytest.fixture
def period_profile(session) -> SourceProfile:
    """週表：每列是某張合約在這一期的發放。"""
    p = SourceProfile(code="eda_period", name="Eda 週表", file_kind="csv",
                      header_row=1, record_kind="bonus_period")
    session.add(p)
    session.flush()
    session.add_all(
        [
            FieldMapping(profile_code=p.code, source_column="客戶信箱", target_field="email",
                         transform="email", required=True, sort_order=0),
            FieldMapping(profile_code=p.code, source_column="帳號", target_field="buy_account",
                         transform="account_no", sort_order=1),
            FieldMapping(profile_code=p.code, source_column="金額", target_field="amount_usd",
                         transform="money", required=True, sort_order=2),
            FieldMapping(profile_code=p.code, source_column="日期", target_field="trade_date",
                         transform="date", sort_order=3),
            FieldMapping(profile_code=p.code, source_column="紅利", target_field="bonus",
                         transform="money", sort_order=4),
        ]
    )
    session.commit()
    session.refresh(p)
    return p


def _frozen(monkeypatch, day=15):
    monkeypatch.setattr("app.importing.service.utcnow",
                        lambda: datetime(2026, 12, day, 2, 0, tzinfo=timezone.utc))


def test_weekly_same_period_same_values_is_seen_not_conflict(session, period_profile, monkeypatch):
    """週表第二次匯入同一期同樣的數字，應該是「已收過」。

    比對的基準必須是 bonus_period 裡既有的那一筆；拿只裝合約欄位的 baseline
    去比金額欄，每一列都會變成假衝突，操作者會被訓練成無視衝突。
    """
    _frozen(monkeypatch)
    first = do_preview(session, WEEKLY_CSV, profile_code="eda_period")
    commit_import(session, first.batch.id, actor=REVIEWER, accept_errors=False)

    again = do_preview(session, WEEKLY_CSV + "\n", filename="w-again.csv",
                       profile_code="eda_period")
    assert [d.status for d in again.decisions] == [RowStatus.SEEN, RowStatus.SEEN]


def test_weekly_changed_amount_is_conflict(session, period_profile, monkeypatch):
    _frozen(monkeypatch)
    first = do_preview(session, WEEKLY_CSV, profile_code="eda_period")
    commit_import(session, first.batch.id, actor=REVIEWER, accept_errors=False)

    changed = WEEKLY_CSV.replace(",10.00", ",11.00")
    second = do_preview(session, changed, filename="w-fix.csv", profile_code="eda_period")
    assert second.decisions[0].status is RowStatus.CONFLICT
    assert second.decisions[0].differences == {"bonus": (10_000_000, 11_000_000)}


def test_weekly_amount_correction_is_silently_dropped_unless_overwritten(
    session, period_profile, monkeypatch
):
    """Eda 更正金額重寄：沒勾選就保留舊值，勾了就要真的寫進去。

    原本的實作是「這期已經有就 continue」，更正永遠進不來而畫面回報成功。
    """
    _frozen(monkeypatch)
    first = do_preview(session, WEEKLY_CSV, profile_code="eda_period")
    commit_import(session, first.batch.id, actor=REVIEWER, accept_errors=False)

    changed = WEEKLY_CSV.replace(",10.00", ",11.00")
    second = do_preview(session, changed, filename="w-fix2.csv", profile_code="eda_period")
    commit_import(session, second.batch.id, actor=REVIEWER, accept_errors=False)
    assert {p.bonus for p in session.query(BonusPeriod).all()} == {10_000_000, 20_000_000}

    third = do_preview(session, changed + "\n", filename="w-fix3.csv", profile_code="eda_period")
    commit_import(session, third.batch.id, actor=REVIEWER, accept_errors=False,
                  overwrite_keys={("0012345", "2026-04-01", "2026-12-12")})
    assert {p.bonus for p in session.query(BonusPeriod).all()} == {11_000_000, 20_000_000}
    assert "bonus_period.overwrite" in {a.action for a in session.query(AuditLog).all()}


def test_weekly_overwrite_does_not_duplicate_the_period_row(session, period_profile, monkeypatch):
    _frozen(monkeypatch)
    first = do_preview(session, WEEKLY_CSV, profile_code="eda_period")
    commit_import(session, first.batch.id, actor=REVIEWER, accept_errors=False)
    changed = WEEKLY_CSV.replace(",10.00", ",11.00")
    second = do_preview(session, changed, filename="w-fix4.csv", profile_code="eda_period")
    commit_import(session, second.batch.id, actor=REVIEWER, accept_errors=False,
                  overwrite_keys={("0012345", "2026-04-01", "2026-12-12")})
    assert session.query(BonusPeriod).count() == 2


def test_commit_counts_are_reported_for_periods(session, period_profile, monkeypatch):
    _frozen(monkeypatch)
    first = do_preview(session, WEEKLY_CSV, profile_code="eda_period")
    commit_import(session, first.batch.id, actor=REVIEWER, accept_errors=False)
    again = do_preview(session, WEEKLY_CSV + "\n", filename="w5.csv", profile_code="eda_period")
    batch = commit_import(session, again.batch.id, actor=REVIEWER, accept_errors=False)
    log = session.scalars(
        select(AuditLog).where(AuditLog.object_id == str(batch.id),
                               AuditLog.action == "import.commit")).one()
    assert log.detail["rows"]["seen"] == 2


def test_contract_inserts_are_batched(session, profile):
    """新合約不得逐列 INSERT。

    Turso 每個 statement 一次網路往返（92ms），300 列逐筆就是 27 秒卡在一個
    HTTP request 裡。而總表是累積清單，只會越來越長。
    """
    rows = "".join(
        f"user{i}@example.com,{10000 + i},100.00,2026-04-01\n" for i in range(300)
    )
    batch = do_preview(session, "客戶信箱,帳號,金額,日期\n" + rows, filename="big.csv").batch

    from sqlalchemy import event

    from app.importing.service import INSERT_CHUNK

    statements: list[str] = []

    def record(conn, cursor, statement, params, context, many):
        if statement.strip().upper().startswith("INSERT INTO CONTRACT"):
            statements.append(statement)

    event.listen(session.get_bind(), "before_cursor_execute", record)
    try:
        commit_import(session, batch.id, actor=REVIEWER, accept_errors=False)
    finally:
        event.remove(session.get_bind(), "before_cursor_execute", record)

    assert session.query(Contract).count() == 300
    # 300 ÷ 每批 500 = 1 個 statement，不是 300 個
    assert len(statements) <= 300 // INSERT_CHUNK + 1, f"{len(statements)} 個 INSERT statement"


def test_weekly_batch_without_a_period_is_rejected_not_500(session, profile):
    """migration 之前就存在的 parsed 批次沒有 period_start。

    原本會撞 NOT NULL constraint 丟裸 IntegrityError，使用者看到 500。
    """
    batch = do_preview(session, CSV_OK).batch
    profile.record_kind = "bonus_period"
    session.execute(text("UPDATE import_batch SET period_start = NULL WHERE id = :i"),
                    {"i": batch.id})
    session.commit()
    with pytest.raises(ImportRejected, match="期間"):
        commit_import(session, batch.id, actor=REVIEWER, accept_errors=False)


def test_flash_counts_exclude_unidentifiable_rows(session, profile):
    """缺 trade_date 的列進不了合約表，不能算在「收進 N 列」裡。"""
    text_csv = CSV_OK + "dan@example.com,0012348,70.00,\n"
    batch = do_preview(session, text_csv, filename="partial.csv").batch
    commit_import(session, batch.id, actor=REVIEWER, accept_errors=False)
    log = session.scalars(
        select(AuditLog).where(AuditLog.object_id == str(batch.id),
                               AuditLog.action == "import.commit")).one()
    assert log.detail["rows"]["unidentifiable"] == 1
    assert log.detail["rows"]["new"] == 2


def test_duplicate_new_contract_in_one_batch_is_counted(session, profile):
    """同一個檔裡同一張還沒入庫的合約出現兩次，第二列不能無聲消失。

    預覽頁會報「衝突 1 列」，commit 的計數卻是 {new:1, conflict:0}，
    已匯入的批次頁因此顯示「衝突 0 列」—— 數字自相矛盾。
    """
    text = (
        "客戶信箱,帳號,金額,日期\n"
        "a@example.com,0012345,100.00,2026-04-01\n"
        "b@example.com,0012345,999.00,2026-04-01\n"
    )
    batch = do_preview(session, text, filename="dup.csv").batch
    commit_import(session, batch.id, actor=REVIEWER, accept_errors=False)
    log = session.scalars(
        select(AuditLog).where(AuditLog.object_id == str(batch.id),
                               AuditLog.action == "import.commit")).one()
    assert log.detail["rows"]["new"] == 1
    assert log.detail["rows"]["conflict"] == 1
    assert session.query(Contract).count() == 1


def test_same_file_is_stored_once_across_profiles(session, profile, weekly_profile):
    """同一個檔用兩個來源格式各匯一次，內容只存一份。

    原本主鍵是 batch_id，所以 59KB 的 xlsm 會存兩遍 —— 每週匯一次就多浪費一份。
    """
    from app.models import ImportFile

    first = do_preview(session, CSV_OK).batch
    second = do_preview(session, CSV_OK, profile_code="eda_weekly").batch
    assert first.file_sha256 == second.file_sha256
    assert session.query(ImportFile).count() == 1


def test_discarding_one_batch_keeps_a_file_another_batch_still_needs(session, profile,
                                                                     weekly_profile):
    from app.models import ImportFile

    first = do_preview(session, CSV_OK).batch
    second = do_preview(session, CSV_OK, profile_code="eda_weekly").batch
    discard_import(session, first.id, actor="robert")
    # 另一批還指著同一份內容，不能跟著消失
    assert session.get(ImportFile, second.file_sha256) is not None


def test_discarding_the_last_batch_removes_the_file(session, profile):
    from app.models import ImportFile

    batch = do_preview(session, CSV_OK).batch
    sha = batch.file_sha256
    discard_import(session, batch.id, actor="robert")
    assert session.get(ImportFile, sha) is None


def test_uploader_cannot_commit_their_own_batch(session, profile):
    """權責分離：一個人從頭到尾把數字推進正式資料，這是唯一的閘門。"""
    batch = do_preview(session, CSV_OK).batch

    with pytest.raises(ImportRejected) as exc:
        commit_import(session, batch.id, actor=UPLOADER, accept_errors=False)
    assert "自己上傳的" in str(exc.value)
    assert session.get(ImportBatch, batch.id).status == "parsed"


def test_admin_can_commit_their_own_batch(session, profile):
    """系統管理不受權責分離限制。

    決定權在 service 層而不是只在模板上：模板只管畫不畫按鈕，擋得住誤按、
    擋不住直接 POST。
    """
    batch = do_preview(session, CSV_OK, filename="admin.csv").batch

    committed = commit_import(
        session, batch.id, actor=UPLOADER, actor_role=ADMIN_ROLE, accept_errors=False
    )
    assert committed.status == "committed"
    assert committed.committed_by == UPLOADER


def test_reviewer_still_cannot_commit_their_own_batch(session, profile):
    """豁免只給系統管理 —— 審核主管自己上傳的還是要另一個人按。"""
    batch = do_preview(session, CSV_OK, filename="rita.csv").batch

    with pytest.raises(ImportRejected) as exc:
        commit_import(session, batch.id, actor=UPLOADER, actor_role=REVIEWER_ROLE,
                      accept_errors=False)
    assert "自己上傳的" in str(exc.value)
    assert session.get(ImportBatch, batch.id).status == "parsed"


def test_unknown_actor_role_is_blocked_not_waved_through(session, profile):
    """沒帶角色進來時要擋。失敗方向是「擋住」—— 放行會是安靜地少一道閘門。"""
    batch = do_preview(session, CSV_OK, filename="nobody.csv").batch

    for role in (None, OPERATOR_ROLE, "role-that-no-longer-exists"):
        with pytest.raises(ImportRejected):
            commit_import(session, batch.id, actor=UPLOADER, actor_role=role,
                          accept_errors=False)


def test_uploader_can_still_discard_their_own_batch(session, profile):
    """丟棄的是還沒入帳的解析結果，沒有重複入帳的風險，不該擋。

    擋了反而是檔傳錯的人自己收不回來。
    """
    batch = do_preview(session, CSV_OK, filename="oops.csv").batch
    discard_import(session, batch.id, actor=UPLOADER)
    assert session.get(ImportBatch, batch.id) is None


def do_begin(session, text, filename="eda.csv", profile_code="eda_daily"):
    from app.importing.service import begin_import

    return begin_import(
        session, data=text.encode("utf-8"), filename=filename,
        profile_code=profile_code, actor=UPLOADER,
    )


def test_upload_stages_the_batch_without_reading_any_row(session, profile):
    """上傳只看標題列 —— 對照還沒確認，不知道該怎麼讀資料列。"""
    staged = do_begin(session, CSV_OK)

    assert staged.batch.status == "awaiting_mapping"
    assert session.scalars(select(RawRecord)).all() == []
    assert staged.batch.ok_rows == 0


def test_upload_reports_the_columns_the_file_actually_has(session, profile):
    staged = do_begin(session, CSV_OK)

    assert staged.columns == ["客戶信箱", "帳號", "金額", "日期"]


def test_staged_upload_stores_the_source_file(session, profile):
    """檔案一上傳就落地，對照畫面隔天再回來也不用重傳。"""
    from app.models import ImportFile

    staged = do_begin(session, CSV_OK)

    stored = session.get(ImportFile, staged.batch.file_sha256)
    assert stored is not None
    assert stored.content.decode("utf-8") == CSV_OK


def test_duplicate_file_is_blocked_before_a_batch_is_even_staged(
    session, profile, apply_default_mapping
):
    """已經匯過的檔案要立刻擋，不該先叫人對照半天再說收過了。"""
    staged = do_begin(session, CSV_OK)
    apply_default_mapping(session, staged)
    commit_import(session, staged.batch.id, actor=REVIEWER, accept_errors=False)

    before = len(session.scalars(select(ImportBatch)).all())
    with pytest.raises(DuplicateImport):
        do_begin(session, CSV_OK)

    assert len(session.scalars(select(ImportBatch)).all()) == before


def test_profile_without_mappings_cannot_be_staged(session):
    """沒有欄位對照設定的話，對照畫面是空的 —— 上傳當下就擋。"""
    session.add(SourceProfile(code="empty", name="空的", file_kind="csv", header_row=1))
    session.commit()

    with pytest.raises(ImportRejected, match="還沒有欄位對照設定"):
        do_begin(session, CSV_OK, profile_code="empty")


PAIRS_OK = {"email": "客戶信箱", "buy_account": "帳號",
            "amount_usd": "金額", "trade_date": "日期"}


def do_apply(session, batch_id, pairs=None, actor=UPLOADER):
    from app.importing.service import apply_mapping

    return apply_mapping(session, batch_id, pairs=pairs or dict(PAIRS_OK), actor=actor)


def test_rows_are_read_only_after_the_mapping_is_confirmed(session, profile):
    staged = do_begin(session, CSV_OK)
    result = do_apply(session, staged.batch.id)

    assert result.batch.status == "parsed"
    assert result.batch.ok_rows == 2
    assert len(session.scalars(select(RawRecord)).all()) == 2


def test_the_mapping_used_is_frozen_on_the_batch(session, profile):
    """profile 之後怎麼改，都不該改變這批當時是怎麼讀的。"""
    staged = do_begin(session, CSV_OK)
    do_apply(session, staged.batch.id)

    mapping = session.scalar(
        select(FieldMapping).where(FieldMapping.target_field == "buy_account")
    )
    mapping.source_column = "完全不同的欄名"
    session.commit()
    session.expire_all()

    snapshot = session.get(ImportBatch, staged.batch.id).mapping_snapshot
    row = next(r for r in snapshot if r["target_field"] == "buy_account")
    assert row["source_column"] == "帳號"


def test_remapping_a_column_changes_what_gets_read(session, profile):
    """這是整個功能的重點：Eda 改了欄名，匯入當下就能改對照。"""
    moved = "客戶信箱,另一個帳號欄,金額,日期\nalice@example.com,0012345,100.00,2026-04-01\n"
    staged = do_begin(session, moved)

    do_apply(session, staged.batch.id, pairs={**PAIRS_OK, "buy_account": "另一個帳號欄"})

    record = session.scalars(select(RawRecord)).one()
    assert record.normalized["buy_account"] == "0012345"


def test_identity_field_left_unmapped_is_rejected(session, profile):
    staged = do_begin(session, CSV_OK)

    with pytest.raises(ImportRejected, match="buy_account"):
        do_apply(session, staged.batch.id, pairs={**PAIRS_OK, "buy_account": None})


def test_two_fields_on_one_column_is_rejected(session, profile):
    staged = do_begin(session, CSV_OK)

    with pytest.raises(ImportRejected, match="金額"):
        do_apply(session, staged.batch.id, pairs={**PAIRS_OK, "email": "金額"})


def test_unmapped_optional_field_becomes_none_not_an_error(session, profile):
    """沒對到的非身分欄位寫空值，不是錯誤列 —— Eda 某週少給一欄不該整批進不來。"""
    staged = do_begin(session, CSV_OK)

    result = do_apply(session, staged.batch.id, pairs={**PAIRS_OK, "email": None})

    assert result.batch.error_rows == 0
    record = session.scalars(select(RawRecord)).first()
    assert record.normalized.get("email") is None


def test_confirming_the_mapping_twice_replaces_the_rows(session, profile):
    """兩個分頁各按一次，不能變成兩倍列數。"""
    staged = do_begin(session, CSV_OK)
    do_apply(session, staged.batch.id)
    do_apply(session, staged.batch.id)

    assert len(session.scalars(select(RawRecord)).all()) == 2
    assert session.get(ImportBatch, staged.batch.id).ok_rows == 2


def test_mapping_does_not_recalculate_the_period(session, weekly_profile, monkeypatch):
    """週五上傳、週六才做對照時，這批仍然屬於上傳當下那一週。"""
    import app.importing.service as service

    weekly_profile.record_kind = "bonus_period"
    session.commit()

    monkeypatch.setattr(
        service, "utcnow", lambda: datetime(2026, 12, 18, 10, 0, tzinfo=timezone.utc)
    )
    staged = do_begin(session, CSV_OK, filename="w.csv", profile_code=weekly_profile.code)
    frozen = (staged.batch.period_start, staged.batch.period_end)

    monkeypatch.setattr(
        service, "utcnow", lambda: datetime(2026, 12, 19, 10, 0, tzinfo=timezone.utc)
    )
    do_apply(session, staged.batch.id)

    batch = session.get(ImportBatch, staged.batch.id)
    assert (batch.period_start, batch.period_end) == frozen


def test_identity_column_that_is_entirely_blank_does_not_crash(session, profile):
    """整欄空白的來源欄被選成身分欄位 —— 不擋，但每一列都是無法識別。"""
    blank = "客戶信箱,帳號,金額,日期\nalice@example.com,,100.00,2026-04-01\n"
    staged = do_begin(session, blank)

    result = do_apply(session, staged.batch.id)

    assert result.batch.error_rows == 0
    assert [d.status for d in result.decisions] == [RowStatus.UNIDENTIFIABLE]


def test_mapping_ignores_a_field_the_profile_no_longer_has(session, profile):
    """上傳後 profile 被改掉，使用者才回來按對照。"""
    staged = do_begin(session, CSV_OK)
    mapping = session.scalar(
        select(FieldMapping).where(FieldMapping.target_field == "email")
    )
    session.delete(mapping)
    session.commit()
    # 正式環境每個 request 一個新 session，profile.mappings 必然是重新查的。
    # 測試共用同一個 session 且 expire_on_commit=False，不 expire 的話父層
    # collection 還留著剛刪掉的那筆 —— 那是測試的人工產物，不是程式行為。
    session.expire(profile)

    result = do_apply(session, staged.batch.id, pairs={k: v for k, v in PAIRS_OK.items()
                                                       if k != "email"})

    assert [r["target_field"] for r in result.batch.mapping_snapshot] == [
        "buy_account", "amount_usd", "trade_date"
    ]


def test_committed_batch_cannot_be_remapped(session, profile):
    staged = do_begin(session, CSV_OK)
    do_apply(session, staged.batch.id)
    commit_import(session, staged.batch.id, actor=REVIEWER, accept_errors=False)

    with pytest.raises(ImportRejected, match="已經匯入"):
        do_apply(session, staged.batch.id)


def test_mapping_without_the_source_file_is_rejected(session, profile):
    from app.models import ImportFile

    staged = do_begin(session, CSV_OK)
    session.delete(session.get(ImportFile, staged.batch.file_sha256))
    session.commit()

    with pytest.raises(ImportRejected, match="原始檔"):
        do_apply(session, staged.batch.id)


def test_mapping_is_recorded_in_the_audit_log(session, profile):
    staged = do_begin(session, CSV_OK)
    do_apply(session, staged.batch.id)

    log = session.scalar(
        select(AuditLog).where(AuditLog.action == "import.mapping")
    )
    assert log.actor == UPLOADER
    assert log.detail["pairs"]["buy_account"] == "帳號"


def test_remapping_loses_to_a_commit_that_lands_mid_flight(session, profile, monkeypatch):
    """解析檔案的空檔裡別人按了確認匯入 —— 這次重做對照要整個放棄。

    窗很寬：apply_mapping 讀完狀態之後要從 DB 拉整份原始檔再解析幾千列，
    這期間另一個 request 可以把同一批 commit 掉。沒有這道防線的話，已匯入
    批次的 raw_record 與 mapping_snapshot 會被換成一份從來沒寫進正式資料
    的對照 —— 稽核紀錄就是假的。
    """
    import app.importing.service as service

    staged = do_begin(session, CSV_OK)
    do_apply(session, staged.batch.id)
    before = session.get(ImportBatch, staged.batch.id).mapping_snapshot

    real_parse = service.parse_file

    def commit_behind_our_back(*args, **kwargs):
        session.execute(
            text("update import_batch set status='committed' where id=:i"),
            {"i": staged.batch.id},
        )
        session.commit()
        return real_parse(*args, **kwargs)

    monkeypatch.setattr(service, "parse_file", commit_behind_our_back)

    with pytest.raises(ImportRejected, match="已經被確認匯入"):
        do_apply(session, staged.batch.id, pairs={**PAIRS_OK, "email": None})

    session.expire_all()
    batch = session.get(ImportBatch, staged.batch.id)
    assert batch.status == "committed"
    assert batch.mapping_snapshot == before, "已匯入批次的快照不能被覆寫"
    assert len(session.scalars(select(RawRecord)).all()) == 2, "原始列不能被換掉"


def test_an_unmapped_batch_cannot_be_committed(session, profile):
    """新狀態要落在 commit 那道閘門的外側。

    commit_import 的判斷式沒有為了這個功能改過 —— 它「天然」就擋住了
    awaiting_mapping，正因為如此才更需要測試釘住：哪天有人放寬那個判斷
    式，沒有這條就沒人會發現未對照的批次可以直接入帳。
    """
    staged = do_begin(session, CSV_OK)

    with pytest.raises(ImportRejected, match="還沒確認欄位對照"):
        commit_import(session, staged.batch.id, actor=REVIEWER, accept_errors=False)

    assert session.get(ImportBatch, staged.batch.id).status == "awaiting_mapping"


def test_an_unmapped_batch_can_be_discarded_with_its_file(session, profile):
    """對照對到一半不想要了，要丟得掉，而且原始檔跟著走。"""
    from app.models import ImportFile

    staged = do_begin(session, CSV_OK)
    sha = staged.batch.file_sha256
    batch_id = staged.batch.id

    discard_import(session, batch_id, actor=UPLOADER)

    assert session.get(ImportBatch, batch_id) is None
    assert session.get(ImportFile, sha) is None


# ─── 手數／複利寫進 contract_lots（spec 2026-12-28 §1／§2）────────────────

W_MASTER_CSV = (
    "日 期,帳 號A,帳 號B,姓 名,金額(US$),紅利日,匯率,日,天數,系統日期,手數,天數B,手數小計\n"
    "2026-12-21,50025,50026,客戶GD,-50000,出金,32.19,18,30,2026-12-14,-2.5,16,-40\n"
    "2026-12-28,50062,50063,客戶BA5,2500,每月 29 號,33.08,20,30,,,,\n"
)


@pytest.fixture
def w_master(session) -> SourceProfile:
    """總表的欄位對照（只放這幾個測試用得到的欄）。"""
    p = SourceProfile(code="w_master", name="W 總表", file_kind="csv", header_row=1)
    session.add(p)
    session.flush()
    session.add_all([
        FieldMapping(profile_code=p.code, source_column="帳 號A",
                     target_field="buy_account", transform="account_no", sort_order=0),
        FieldMapping(profile_code=p.code, source_column="帳 號B",
                     target_field="sell_account", transform="account_no", sort_order=1),
        FieldMapping(profile_code=p.code, source_column="日 期",
                     target_field="trade_date", transform="date", sort_order=2),
        FieldMapping(profile_code=p.code, source_column="姓 名",
                     target_field="client_name", transform="text", sort_order=3),
        FieldMapping(profile_code=p.code, source_column="金額(US$)",
                     target_field="amount_usd", transform="money", sort_order=4),
        FieldMapping(profile_code=p.code, source_column="紅利日",
                     target_field="bonus_day", transform="bonus_day", sort_order=5),
        FieldMapping(profile_code=p.code, source_column="匯率",
                     target_field="fx_rate", transform="decimal_text", sort_order=6),
        FieldMapping(profile_code=p.code, source_column="日",
                     target_field="rate_coefficient", transform="decimal", sort_order=7),
        FieldMapping(profile_code=p.code, source_column="天數",
                     target_field="bonus_days", transform="int", sort_order=8),
        FieldMapping(profile_code=p.code, source_column="系統日期",
                     target_field="system_date", transform="date", sort_order=9),
        FieldMapping(profile_code=p.code, source_column="手數",
                     target_field="lots", transform="decimal", sort_order=10),
        FieldMapping(profile_code=p.code, source_column="天數B",
                     target_field="lot_days", transform="int", sort_order=11),
        FieldMapping(profile_code=p.code, source_column="手數小計",
                     target_field="lots_subtotal", transform="decimal", sort_order=12),
    ])
    session.commit()
    session.refresh(p)
    return p


def test_lots_land_in_their_own_table(session, w_master):
    from app.models import ContractLots

    batch = do_preview(session, W_MASTER_CSV, filename="w.csv",
                       profile_code="w_master").batch
    commit_import(session, batch.id, actor=REVIEWER, accept_errors=False)

    gd = session.scalars(select(Contract).where(Contract.buy_account == "50025")).one()
    assert gd.lots.lots == "-2.5"
    assert gd.lots.lot_days == 16
    assert gd.lots.system_date == date(2026, 12, 14)
    assert session.query(ContractLots).count() == 1   # 第二列整組手數都是空的


def test_bonus_day_is_split_on_the_way_in(session, w_master):
    batch = do_preview(session, W_MASTER_CSV, filename="w.csv",
                       profile_code="w_master").batch
    commit_import(session, batch.id, actor=REVIEWER, accept_errors=False)

    gd = session.scalars(select(Contract).where(Contract.buy_account == "50025")).one()
    assert (gd.bonus_day_of_month, gd.bonus_status) == (None, "出金")
    ba5 = session.scalars(select(Contract).where(Contract.buy_account == "50062")).one()
    assert (ba5.bonus_day_of_month, ba5.bonus_status) == (29, None)


def test_reimport_never_clears_a_manual_override(session, w_master):
    """spec §2 點名的坑：重匯不能把人工指定的匯率洗掉。"""
    batch = do_preview(session, W_MASTER_CSV, filename="w.csv",
                       profile_code="w_master").batch
    commit_import(session, batch.id, actor=REVIEWER, accept_errors=False)

    ba5 = session.scalars(select(Contract).where(Contract.buy_account == "50062")).one()
    ba5.override_fx_rate = "33.1"
    ba5.override_reason = "依週領當日匯率"
    session.commit()

    # 同一份內容、不同檔名：防重看的是 sha256，換檔名也擋不住，所以改一個字
    again = do_preview(session, W_MASTER_CSV.replace("客戶BA5", "客戶BA5改"),
                       filename="w2.csv", profile_code="w_master").batch
    commit_import(session, again.id, actor=REVIEWER, accept_errors=False,
                  overwrite_keys={("50062", "2026-12-28")})

    session.refresh(ba5)
    assert ba5.client_name == "客戶BA5改"      # 檔案裡的欄位確實被更新了
    assert ba5.override_fx_rate == "33.1"      # 人工填的沒被動到
    assert ba5.override_reason == "依週領當日匯率"


# --- 手數（contract_lots）跟合約欄位走同一道覆蓋閘門 ---

CSV_WITH_LOTS = (
    "客戶信箱,帳號,金額,日期,手數\n"
    "alice@example.com,0012345,100.00,2026-04-01,12\n"
)


@pytest.fixture
def lots_profile(session, profile) -> SourceProfile:
    session.add(
        FieldMapping(profile_code=profile.code, source_column="手數",
                     target_field="lots", transform="decimal", sort_order=4)
    )
    session.commit()
    session.refresh(profile)
    return profile


def _reimport_with_changed_lots(session, **commit_kwargs):
    """同一張合約重匯一次，金額與手數都變了 —— 整列會被判 CONFLICT。"""
    first = do_preview(session, CSV_WITH_LOTS, filename="lots.csv")
    commit_import(session, first.batch.id, actor=REVIEWER, accept_errors=False)
    changed = CSV_WITH_LOTS.replace("100.00", "999.00").replace(",12\n", ",0.25\n")
    second = do_preview(session, changed, filename="lots-changed.csv")
    assert [d.status for d in second.decisions] == [RowStatus.CONFLICT]
    commit_import(session, second.batch.id, actor=REVIEWER, accept_errors=False,
                  **commit_kwargs)
    return session.scalars(select(ContractLots)).one()


def test_lots_conflict_keeps_the_old_value_unless_overwritten(session, lots_profile):
    """沒勾覆蓋就保留舊手數。

    合約欄位照規則保留舊值、手數卻被原地蓋掉的話，「衝突預設保留舊值」這條就
    只對了一半 —— 而被蓋掉的那一半沒有任何痕跡，手數報表會靜悄悄換一個數字。
    """
    assert _reimport_with_changed_lots(session).lots == "12"


def test_lots_overwrite_writes_the_new_value_when_selected(session, lots_profile):
    lots = _reimport_with_changed_lots(
        session, overwrite_keys={("0012345", "2026-04-01")}
    )
    assert lots.lots == "0.25"


def test_lots_added_later_do_not_land_on_an_existing_contract(session, lots_profile):
    """總表一半的列沒有手數，Eda 之後補上去 —— 那一次補登寫不進來。

    合約欄位沒變，所以是 SEEN，預覽頁只給「已收過」標籤、沒有勾選框可以勾
    （detail.html 的 pick 欄只對 conflict 列渲染 checkbox）。「既有鍵就整列不動」
    的代價就在這裡：補登的手數只能靠作廢整批重匯才進得來。

    這是刻意的取捨，不是漏掉的 case。要讓它進得來，得把 LOTS_FIELDS 納入比對，
    讓手數不同的列判成 CONFLICT、在畫面上勾得到。
    """
    no_lots = CSV_WITH_LOTS.replace(",12\n", ",\n")
    first = do_preview(session, no_lots, filename="no-lots.csv")
    commit_import(session, first.batch.id, actor=REVIEWER, accept_errors=False)
    second = do_preview(session, CSV_WITH_LOTS, filename="filled-in.csv")
    assert [d.status for d in second.decisions] == [RowStatus.SEEN]
    commit_import(session, second.batch.id, actor=REVIEWER, accept_errors=False)

    # 第一批整組手數都是空的，照 _write_lots 的規則連列都沒建
    assert session.scalars(select(ContractLots)).all() == []


# --- 週表建立的合約不得帶著「這一週的發放金額」 ---

def test_weekly_row_does_not_write_its_payout_into_the_contract(
    session, period_profile, monkeypatch
):
    """bonus / bonus_3pct / entry_cost / subtotal 兩張表都有，意思不一樣。

    contract 上那幾欄是總表算好的對帳值，bonus_period 上那幾欄是這一期實際發的
    錢。週表建立合約時照著 CONTRACT_COMPARE_FIELDS 全塞，合約列表的「小計」與
    總表匯出的「紅利」就直接是這一週的發放金額 —— 畫面上看不出哪裡不對。
    """
    _frozen(monkeypatch)
    result = do_preview(session, WEEKLY_CSV, profile_code="eda_period")
    commit_import(session, result.batch.id, actor=REVIEWER, accept_errors=False)

    contract = session.scalars(
        select(Contract).where(Contract.buy_account == "0012345")
    ).one()
    period = session.scalars(
        select(BonusPeriod).where(BonusPeriod.contract_id == contract.id)
    ).one()

    assert period.bonus == 10_000_000, "這一期的發放金額該落在 bonus_period"
    assert contract.bonus is None, "合約的對帳欄只有總表填得起，週表填的是別的東西"


def test_weekly_row_still_contributes_the_fields_only_it_has(
    session, period_profile, monkeypatch
):
    """排除的只有兩張表同名的那幾欄，週表自己獨有的欄位照寫。

    一律不寫的話，週表有而總表沒有的合約會變成只有身分、什麼都查不到。
    """
    _frozen(monkeypatch)
    result = do_preview(session, WEEKLY_CSV, profile_code="eda_period")
    commit_import(session, result.batch.id, actor=REVIEWER, accept_errors=False)

    contract = session.scalars(
        select(Contract).where(Contract.buy_account == "0012345")
    ).one()
    assert contract.amount_usd == 100_000_000


def test_clearing_the_lots_needs_the_overwrite_box(session, lots_profile):
    """平倉後手數欄被清空 —— 只有勾了覆蓋才歸零。

    ⚠ 沒勾的話舊手數原封不動留著，手數報表會繼續把一筆已經不存在的手數算進去。
    這是「既有鍵就整列不動」最貴的一個代價：平倉那一列如果合約欄位也沒變，
    它是 SEEN，畫面上根本勾不到，手數就永遠歸不了零。

    下面用的是合約欄位也一起變的情形（CONFLICT），那是唯一勾得到的那條路。
    """
    first = do_preview(session, CSV_WITH_LOTS, filename="lots-a.csv")
    commit_import(session, first.batch.id, actor=REVIEWER, accept_errors=False)
    cleared = CSV_WITH_LOTS.replace("100.00", "999.00").replace(",12\n", ",\n")
    second = do_preview(session, cleared, filename="lots-cleared.csv")
    assert [d.status for d in second.decisions] == [RowStatus.CONFLICT]

    commit_import(session, second.batch.id, actor=REVIEWER, accept_errors=False)
    assert session.scalars(select(ContractLots)).one().lots == "12", "沒勾就不動"

    # 同一份內容重送會先被檔案雜湊防重擋掉；email 不在比對欄位裡，改它不影響判定
    again = cleared.replace("alice@", "alice2@")
    third = do_preview(session, again, filename="lots-cleared-again.csv")
    commit_import(session, third.batch.id, actor=REVIEWER, accept_errors=False,
                  overwrite_keys={("0012345", "2026-04-01")})
    assert session.scalars(select(ContractLots)).one().lots is None


def test_a_row_with_no_lots_at_all_does_not_get_an_empty_row(session, lots_profile):
    """從頭到尾都沒有手數就不要建列 —— 總表 371 列裡只有一半有手數。"""
    no_lots = CSV_WITH_LOTS.replace(",12\n", ",\n")
    result = do_preview(session, no_lots, filename="never-had-lots.csv")
    commit_import(session, result.batch.id, actor=REVIEWER, accept_errors=False)

    assert session.scalars(select(ContractLots)).all() == []


# ─── 作廢已匯入的批次（釋放防重名額，資料不動）──────────────────────────

VOID_REASON = "欄位對照漏了係數與天數，要用修好的對照重匯"


def test_voiding_frees_the_duplicate_slot_so_the_same_file_can_come_back(session, profile):
    """作廢的用途就這一個：同一個檔能再匯一次。"""
    batch = do_preview(session, CSV_OK).batch
    commit_import(session, batch.id, actor=REVIEWER, accept_errors=False)
    with pytest.raises(DuplicateImport):
        begin_import(session, data=CSV_OK.encode("utf-8"), filename="eda.csv",
                     profile_code="eda_daily", actor=UPLOADER)

    void_import(session, batch.id, actor=REVIEWER, reason=VOID_REASON)
    session.commit()

    staged = begin_import(session, data=CSV_OK.encode("utf-8"), filename="eda.csv",
                          profile_code="eda_daily", actor=UPLOADER)
    assert staged.batch.id != batch.id


def test_voiding_leaves_the_imported_rows_alone(session, profile):
    """作廢的是「這次匯入」，不是它寫出來的數字 —— 畫面上也是這樣講的。"""
    batch = do_preview(session, CSV_OK).batch
    commit_import(session, batch.id, actor=REVIEWER, accept_errors=False)
    before = session.scalars(select(Contract)).all()
    assert before

    void_import(session, batch.id, actor=REVIEWER, reason=VOID_REASON)
    session.commit()

    assert len(session.scalars(select(Contract)).all()) == len(before)
    # 原始列也留著：那是「當時讀進來的是什麼」的唯一紀錄
    assert session.scalars(select(RawRecord).where(RawRecord.batch_id == batch.id)).all()


def test_voiding_records_who_and_why(session, profile):
    batch = do_preview(session, CSV_OK).batch
    commit_import(session, batch.id, actor=REVIEWER, accept_errors=False)
    void_import(session, batch.id, actor=REVIEWER, reason=VOID_REASON)
    session.commit()

    session.refresh(batch)
    assert batch.status == "voided"
    assert (batch.voided_by, batch.void_reason) == (REVIEWER, VOID_REASON)
    assert batch.voided_at is not None
    logged = session.scalars(
        select(AuditLog).where(AuditLog.action == "import.voided")
    ).one()
    assert logged.detail["reason"] == VOID_REASON


def test_a_reason_is_required(session, profile):
    """事後要回答「為什麼作廢」只剩這一欄，空白就沒有人答得出來。"""
    batch = do_preview(session, CSV_OK).batch
    commit_import(session, batch.id, actor=REVIEWER, accept_errors=False)
    with pytest.raises(ImportRejected, match="作廢原因"):
        void_import(session, batch.id, actor=REVIEWER, reason="   ")


def test_an_uncommitted_batch_is_discarded_not_voided(session, profile):
    """還沒匯入的沒有名額要釋放，走丟棄那條路。"""
    batch = do_preview(session, CSV_OK).batch
    with pytest.raises(ImportRejected, match="還沒匯入"):
        void_import(session, batch.id, actor=REVIEWER, reason=VOID_REASON)


def test_voiding_twice_says_who_did_it_first(session, profile):
    batch = do_preview(session, CSV_OK).batch
    commit_import(session, batch.id, actor=REVIEWER, accept_errors=False)
    void_import(session, batch.id, actor=REVIEWER, reason=VOID_REASON)
    session.commit()
    with pytest.raises(ImportRejected, match=REVIEWER):
        void_import(session, batch.id, actor=UPLOADER, reason=VOID_REASON)


# ─── 既有合約的列整列不動（總表重複列一律 pass）──────────────────────────
#
# 總表是累積清單，每次重匯幾乎整份都是舊列。鍵（帳號 + 進場日）已經在 DB 裡
# 的列一律不寫 —— 合約欄位、手數、last_seen_batch_id 都不動；要以這次的值為
# 準，只有在預覽頁勾覆蓋這一條路。


def test_lots_on_a_seen_row_are_not_touched(session, lots_profile):
    """合約欄位沒變、手數變了：這一列整列不動，手數留舊值。

    SEEN 列在預覽頁沒有勾選框，所以這等於「手數只能靠作廢重匯更新」。
    """
    first = do_preview(session, CSV_WITH_LOTS, filename="lots.csv")
    commit_import(session, first.batch.id, actor=REVIEWER, accept_errors=False)
    changed = CSV_WITH_LOTS.replace(",12\n", ",0.25\n")
    second = do_preview(session, changed, filename="lots-only-changed.csv")
    assert [d.status for d in second.decisions] == [RowStatus.SEEN]
    commit_import(session, second.batch.id, actor=REVIEWER, accept_errors=False)

    assert session.scalars(select(ContractLots)).one().lots == "12"


def _contract(session, account="0012345") -> Contract:
    return session.scalars(
        select(Contract).where(Contract.buy_account == account)
    ).one()


def test_a_seen_row_does_not_move_last_seen_batch_id(session, profile):
    first = do_preview(session, CSV_OK, filename="a.csv")
    commit_import(session, first.batch.id, actor=REVIEWER, accept_errors=False)
    # email 不在比對欄位裡，改它可以在不動 SEEN 判定的前提下換掉檔案雜湊 ——
    # 原封不動重送會先被 find_committed_duplicate 擋掉，測不到這裡要測的事
    second = do_preview(session, CSV_OK.replace("alice@", "alice2@"), filename="b.csv")
    assert [d.status for d in second.decisions][0] is RowStatus.SEEN
    commit_import(session, second.batch.id, actor=REVIEWER, accept_errors=False)

    assert _contract(session).last_seen_batch_id == first.batch.id


def test_a_conflicting_row_does_not_move_last_seen_batch_id(session, profile):
    first = do_preview(session, CSV_OK, filename="a.csv")
    commit_import(session, first.batch.id, actor=REVIEWER, accept_errors=False)
    second = do_preview(session, CSV_OK.replace("100.00", "999.00"), filename="b.csv")
    commit_import(session, second.batch.id, actor=REVIEWER, accept_errors=False)

    assert _contract(session).last_seen_batch_id == first.batch.id


def test_overwriting_moves_last_seen_batch_id_to_this_batch(session, profile):
    """勾了覆蓋就是真的採用這一批的值，溯源欄位要跟著指過來。"""
    first = do_preview(session, CSV_OK, filename="a.csv")
    commit_import(session, first.batch.id, actor=REVIEWER, accept_errors=False)
    second = do_preview(session, CSV_OK.replace("100.00", "999.00"), filename="b.csv")
    commit_import(session, second.batch.id, actor=REVIEWER, accept_errors=False,
                  overwrite_keys={("0012345", "2026-04-01")})

    contract = _contract(session)
    assert contract.amount_usd == 999_000_000
    assert contract.last_seen_batch_id == second.batch.id


def test_a_duplicate_row_inside_the_same_file_still_writes_its_lots(session, lots_profile):
    """同一個檔裡同一張合約出現兩次：第一列 NEW、第二列 SEEN。

    「既有鍵就擋手數」若拿 decisions 的狀態去推，第二列的 SEEN 會連這個鍵一起
    擋掉，第一列新建合約的手數就寫不進去。要擋的是 DB 本來就有的鍵。
    """
    twice = CSV_WITH_LOTS + "alice@example.com,0012345,100.00,2026-04-01,12\n"
    result = do_preview(session, twice, filename="twice.csv")
    assert [d.status for d in result.decisions] == [RowStatus.NEW, RowStatus.SEEN]
    commit_import(session, result.batch.id, actor=REVIEWER, accept_errors=False)

    assert session.scalars(select(ContractLots)).one().lots == "12"

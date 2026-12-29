"""打真實 Turso 的整合測試。

為什麼需要這一組：其餘測試跑本機 SQLite（快、不吃額度），但兩個後端的行為
確實不一樣 —— 最痛的是違反唯一約束時 Turso 丟裸 ValueError 而不是
IntegrityError。那種差異只有連真的 Turso 才測得出來。

預設跳過。要跑：

    FL_TEST_TURSO=1 .venv/bin/pytest tests/test_turso_integration.py -v

會在正式 DB 上寫入測試資料，每個測試用自己的 profile code，結束一律清乾淨。
"""

from __future__ import annotations

import os
import uuid
from pathlib import Path

import pytest
from sqlalchemy import create_engine, select, text
from sqlalchemy.orm import sessionmaker

from app.errors import is_unique_violation
from app.importing.service import (
    DuplicateImport,
    commit_import,
    discard_import,
    apply_mapping,
    begin_import,
    default_pairs,
)
from app.models import FieldMapping, ImportBatch, ImportFile, RawRecord, SourceProfile

pytestmark = pytest.mark.skipif(
    not os.environ.get("FL_TEST_TURSO"),
    reason="需要 FL_TEST_TURSO=1；這組測試會連真實 Turso",
)

CSV_OK = (
    "客戶信箱,帳號,金額,日期\n"
    "alice@example.com,0012345,\"1,234.56\",2026-04-01\n"
    "bob@example.com,0012346,50.5,2026-04-02\n"
)


@pytest.fixture
def turso_session():
    """直連 Turso。不走 app.db，因為 conftest 把 DB_URL 從環境清掉了。"""
    env = dict(
        line.split("=", 1)
        for line in Path(".env").read_text().splitlines()
        if "=" in line and not line.startswith("#")
    )
    url, token = env.get("DB_URL", "").strip(), env.get("DB_TOKEN", "").strip()
    if not url or not token:
        pytest.skip(".env 裡沒有 DB_URL / DB_TOKEN")

    host = url.removeprefix("libsql://")
    engine = create_engine(
        f"sqlite+libsql://{host}?secure=true", connect_args={"auth_token": token}
    )
    maker = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
    with maker() as session:
        yield session
    engine.dispose()


@pytest.fixture
def profile(turso_session):
    """每次用全新的 profile code，測完連同它的資料一起刪掉。"""
    code = f"_it_{uuid.uuid4().hex[:8]}"
    p = SourceProfile(code=code, name="整合測試", file_kind="csv", header_row=1)
    turso_session.add(p)
    turso_session.flush()
    turso_session.add_all(
        [
            FieldMapping(profile_code=code, source_column="客戶信箱",
                         target_field="email", transform="email", required=True, sort_order=0),
            FieldMapping(profile_code=code, source_column="帳號",
                         target_field="account_number", transform="account_no", sort_order=1),
            FieldMapping(profile_code=code, source_column="金額",
                         target_field="amount", transform="money", required=True, sort_order=2),
            FieldMapping(profile_code=code, source_column="日期",
                         target_field="trade_date", transform="date", sort_order=3),
        ]
    )
    turso_session.commit()
    turso_session.refresh(p)

    yield p

    # import_batch 對 profile 的外鍵沒有 cascade，batch 要先走
    turso_session.rollback()
    for batch in turso_session.scalars(
        select(ImportBatch).where(ImportBatch.profile_code == code)
    ).all():
        turso_session.delete(batch)
    turso_session.flush()
    turso_session.execute(text("delete from audit_log where object_type='import_batch'"))
    turso_session.delete(turso_session.get(SourceProfile, code))
    turso_session.commit()


def do_preview(session, profile, text_data=CSV_OK, filename="it.csv"):
    staged = begin_import(
        session, data=text_data.encode("utf-8"), filename=filename,
        profile_code=profile.code, actor="integration-test", content_type="text/csv",
    )
    pairs, _ = default_pairs(session, staged.batch.profile, staged.columns)
    return apply_mapping(session, staged.batch.id, pairs=pairs, actor="integration-test")


def test_import_works_end_to_end_on_turso(turso_session, profile):
    batch = do_preview(turso_session, profile).batch
    assert batch.ok_rows == 2 and batch.error_rows == 0

    records = turso_session.scalars(
        select(RawRecord).where(RawRecord.batch_id == batch.id)
        .order_by(RawRecord.source_row_number)
    ).all()
    # 金額是整數 micros、帳號保留前導零 —— 跨了一趟網路也要一模一樣
    assert records[0].normalized["amount"] == 1_234_560_000
    assert records[0].normalized["account_number"] == "0012345"

    committed = commit_import(
        turso_session, batch.id, actor="integration-test", accept_errors=False
    )
    assert committed.status == "committed"


def test_duplicate_is_blocked_by_the_partial_index_on_turso(turso_session, profile):
    """最關鍵的一條：防重在 Turso 上要真的擋得住，而且要被辨識成友善訊息。"""
    first = do_preview(turso_session, profile, filename="a.csv").batch
    second = do_preview(turso_session, profile, filename="b.csv").batch
    commit_import(turso_session, first.id, actor="integration-test", accept_errors=False)

    with pytest.raises(DuplicateImport):
        commit_import(turso_session, second.id, actor="integration-test", accept_errors=False)

    turso_session.rollback()
    assert turso_session.get(ImportBatch, second.id).status == "parsed"


def test_unique_violation_on_turso_is_a_bare_value_error(turso_session, profile):
    """釘住那個差異本身：Turso 丟的不是 IntegrityError。

    這條掛掉代表 libsql 換了例外行為 —— errors.py 的字串比對要跟著重看。
    """
    batch = do_preview(turso_session, profile).batch
    commit_import(turso_session, batch.id, actor="integration-test", accept_errors=False)

    dup = ImportBatch(
        filename="dup.csv", file_sha256=batch.file_sha256, file_size=1,
        profile_code=profile.code, status="committed", uploaded_by="integration-test",
    )
    turso_session.add(dup)
    with pytest.raises(Exception) as exc_info:
        turso_session.flush()
    turso_session.rollback()

    assert isinstance(exc_info.value, ValueError)
    assert is_unique_violation(exc_info.value)


def test_source_file_round_trips_through_turso(turso_session, profile):
    batch = do_preview(turso_session, profile).batch
    stored = turso_session.get(ImportFile, batch.id)
    assert stored.content.decode("utf-8") == CSV_OK


def test_discard_cascades_on_turso(turso_session, profile):
    batch = do_preview(turso_session, profile).batch
    batch_id = batch.id
    discard_import(turso_session, batch_id, actor="integration-test")

    assert turso_session.get(ImportBatch, batch_id) is None
    assert turso_session.get(ImportFile, batch_id) is None
    assert turso_session.scalars(
        select(RawRecord).where(RawRecord.batch_id == batch_id)
    ).all() == []


# ─── 重建表的 DDL 在 libsql 上跑得過（spec 2026-12-28 §5）──────────────────

def test_drop_and_recreate_a_table_survives_non_transactional_ddl(turso_session):
    """migration 8cca9d8b7462 把 contract 整張 DROP 掉再 CREATE 回來。

    README 寫明 libsql 的 DDL 不在交易裡 —— 本機 SQLite 過不代表 Turso 過，
    而那支 migration 跑一半失敗會留下一張不存在的 contract。這裡在用完就丟的
    表上把同一串動作走一遍：建表、塞一列、整張丟掉、重建、補索引。

    不對正式 DB 跑真的 migration：那會真的把 contract 砍掉。
    """
    name = f"_it_rebuild_{uuid.uuid4().hex[:8]}"
    try:
        turso_session.execute(text(
            f"create table {name} (id integer primary key, note text)"
        ))
        turso_session.execute(text(f"insert into {name} (note) values ('before')"))
        turso_session.commit()
        assert turso_session.execute(text(f"select note from {name}")).scalar() == "before"

        turso_session.execute(text(f"drop table {name}"))
        turso_session.execute(text(
            f"create table {name} (id integer primary key, note text, extra text)"
        ))
        turso_session.execute(text(f"create index ix_{name}_note on {name} (note)"))
        turso_session.commit()

        # 新欄位在、舊資料不在 —— 正是 DROP + CREATE 該有的結果
        turso_session.execute(text(f"insert into {name} (note, extra) values ('after', 'x')"))
        turso_session.commit()
        rows = turso_session.execute(text(f"select note, extra from {name}")).all()
        assert rows == [("after", "x")]
    finally:
        turso_session.rollback()
        turso_session.execute(text(f"drop table if exists {name}"))
        turso_session.commit()


def test_decimal_text_round_trips_through_turso(turso_session):
    """手數與匯率存 Decimal 原文字串，不能被 libsql 轉成數字。

    `-2.5` 變成 -2.5 浮點、`33.100` 掉成 `33.1`、`HKD7.83651` 被吃掉，
    三種都會讓金額或分組錯掉而且不報錯。
    """
    name = f"_it_text_{uuid.uuid4().hex[:8]}"
    values = ("-2.5", "0.03", "33.100", "HKD7.83651", "19.98")
    try:
        turso_session.execute(text(f"create table {name} (v text)"))
        for v in values:
            turso_session.execute(text(f"insert into {name} (v) values (:v)"), {"v": v})
        turso_session.commit()
        got = [r[0] for r in turso_session.execute(text(f"select v from {name}")).all()]
        assert got == list(values)
        assert all(isinstance(v, str) for v in got)
    finally:
        turso_session.rollback()
        turso_session.execute(text(f"drop table if exists {name}"))
        turso_session.commit()

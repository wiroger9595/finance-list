from __future__ import annotations

from datetime import date

import pytest
from sqlalchemy import select

from app import exports
from app.models import AuditLog, ExportRecord


def login(client, username="robert", password="correct-horse-battery"):
    return client.post("/login", data={"username": username, "password": password},
                       follow_redirects=False)


CONFIRM_BUTTON = '<button class="link">確認已上傳 CRM</button>'


def make_record(session, *, kind=exports.CRM, content=b"direction,target\n", **extra):
    fields = {
        "actor": "robert", "kind": kind, "source": "periods", "file_format": "csv",
        "content": content, "row_count": 3, "amount_field": "subtotal",
        "total_micros": 1_200_000_000, "filters": {"q": "22168"},
    }
    fields.update(extra)
    record = exports.record_export(session, **fields)
    session.commit()
    return record


def test_page_requires_login(client):
    assert client.get("/exports", follow_redirects=False).status_code == 303


def test_code_carries_the_date_and_a_daily_sequence(session):
    first = make_record(session, today=date(2026, 12, 23))
    second = make_record(session, today=date(2026, 12, 23), content=b"other")
    next_day = make_record(session, today=date(2026, 12, 24), content=b"more")
    assert first.code == "EX-20261223-001"
    assert second.code == "EX-20261223-002"
    assert next_day.code == "EX-20261224-001"      # 序號每天重頭算


def test_code_sequence_survives_a_deleted_record(session):
    """序號用 MAX 而不是 COUNT。

    用 COUNT 的話，當天中間一筆被刪掉之後算出的號已經有人用了 —— 而撞號的
    重試會再算出同一個號，當天就再也匯不出東西。
    """
    make_record(session, today=date(2026, 12, 23))
    second = make_record(session, today=date(2026, 12, 23), content=b"b")
    make_record(session, today=date(2026, 12, 23), content=b"c")

    session.delete(second)
    session.commit()

    fourth = make_record(session, today=date(2026, 12, 23), content=b"d")
    assert fourth.code == "EX-20261223-004"


def test_content_hash_identifies_the_file(session):
    """拿著一個檔來問「這是哪一次匯出的」，要比對得出來。"""
    import hashlib

    body = b"direction,target,user_email\ncredit,trading,\n"
    record = make_record(session, content=body)
    assert record.content_sha256 == hashlib.sha256(body).hexdigest()


def test_listing_shows_what_was_taken(client, user, session):
    make_record(session)
    login(client)
    page = client.get("/exports").text
    assert "EX-" in page
    assert "CRM 出入金" in page
    assert "1200.00" in page          # 總額換算回元
    assert "已產生" in page


def test_confirming_records_who_and_when(client, user, session):
    record = make_record(session)
    login(client)
    response = client.post(f"/exports/{record.code}/confirm", follow_redirects=False)
    assert response.status_code == 303

    session.expire_all()
    stored = session.scalar(select(ExportRecord).where(ExportRecord.code == record.code))
    assert stored.status == exports.CONFIRMED
    assert stored.confirmed_by == "robert"
    assert stored.confirmed_at is not None

    log = session.scalar(
        select(AuditLog).where(AuditLog.action == "export.confirm_uploaded")
    )
    assert log.object_id == record.code
    assert log.actor == "robert"


def test_confirming_twice_is_refused(client, user, session):
    """第二次確認會蓋掉原本的操作者與時間，那筆資料就再也查不回來。"""
    record = make_record(session)
    login(client)
    # follow_redirects 會吃掉 flash：導向後的那次 render 就把訊息 pop 走了
    client.post(f"/exports/{record.code}/confirm", follow_redirects=False)
    client.post(f"/exports/{record.code}/confirm", follow_redirects=False)

    page = client.get("/exports").text
    assert "已經由 robert 確認過了" in page
    assert len(session.scalars(
        select(AuditLog).where(AuditLog.action == "export.confirm_uploaded")
    ).all()) == 1


def test_confirm_button_only_on_crm_exports(client, user, session):
    make_record(session, kind=exports.DATA, source="contracts",
                amount_field=None, total_micros=None)
    login(client)
    page = client.get("/exports").text
    assert "資料匯出" in page
    assert CONFIRM_BUTTON not in page


def test_confirmed_export_loses_its_button(client, user, session):
    record = make_record(session)
    login(client)
    client.post(f"/exports/{record.code}/confirm", follow_redirects=False)
    page = client.get("/exports").text
    assert "已確認上傳" in page
    assert CONFIRM_BUTTON not in page


def test_confirming_a_data_export_is_refused(client, user, session):
    """把一份給人看的報表標成「已確認上傳 CRM」，對帳時它會被當成一個批次。"""
    from app.models import AuditLog

    record = make_record(session, kind=exports.DATA, source="contracts",
                         amount_field=None, total_micros=None)
    login(client)
    client.post(f"/exports/{record.code}/confirm", follow_redirects=False)

    session.expire_all()
    stored = session.scalar(select(ExportRecord).where(ExportRecord.code == record.code))
    assert stored.status == exports.GENERATED
    assert session.scalars(
        select(AuditLog).where(AuditLog.action == "export.confirm_uploaded")
    ).all() == []
    assert "不是 CRM 出入金匯出" in client.get("/exports").text


def test_unknown_code_says_so(client, user, session):
    login(client)
    client.post("/exports/EX-19700101-001/confirm", follow_redirects=False)
    assert "找不到匯出紀錄" in client.get("/exports").text


def test_confirm_uploaded_rejects_a_second_call(session):
    record = make_record(session)
    exports.confirm_uploaded(session, record, actor="robert")
    with pytest.raises(exports.AlreadyConfirmed):
        exports.confirm_uploaded(session, record, actor="someone-else")


# ---- 作廢 ----
# 規則（2026-12-24 Robert 拍板）：generated 可以作廢重出，confirmed 一律不行 ——
# CRM 沒有防重機制，那邊已經入帳了，重出就是第二次入帳。


def test_voiding_releases_the_rows_for_re_export(client, user, session):
    """作廢之後那些列要真的回到「尚未匯出」，否則作廢等於沒用。"""
    from app.models import BonusPeriod, Contract, ImportBatch, SourceProfile

    session.add(SourceProfile(code="w", name="W", file_kind="csv", header_row=1))
    session.flush()
    batch = ImportBatch(filename="w.csv", file_sha256="z" * 64, file_size=1,
                        profile_code="w", status="committed", uploaded_by="robert")
    contract = Contract(buy_account="22168", trade_date=date(2026, 12, 1),
                        amount_usd=100_000_000)
    session.add_all([batch, contract])
    session.flush()
    period = BonusPeriod(contract_id=contract.id, period_start=date(2026, 12, 12),
                         period_end=date(2026, 12, 18), batch_id=batch.id,
                         subtotal=50_000_000)
    session.add(period)
    session.commit()

    record = make_record(session)
    exports.record_lines(session, export_code=record.code,
                         source_kind=exports.PERIOD, source_ids=[period.id],
                         amount_field="subtotal")
    session.commit()

    seen = exports.exported_lookup(session, source_kind=exports.PERIOD,
                                   source_ids=[period.id], amount_field="subtotal")
    assert period.id in seen, "前提：作廢之前它是已匯出"

    exports.void(session, record, actor="wendy", reason="檔案傳錯給 CRM")
    session.commit()

    after = exports.exported_lookup(session, source_kind=exports.PERIOD,
                                    source_ids=[period.id], amount_field="subtotal")
    assert period.id not in after, "作廢之後要回到尚未匯出"

    # 「只匯沒出過的」那個篩選也要跟著放行，否則重出時會被整批濾掉
    released = set(session.scalars(
        exports.exported_ids(source_kind=exports.PERIOD, amount_field="subtotal")
    ))
    assert period.id not in released

    # export_line 是歷史，不該被刪掉
    from app.models import ExportLine
    assert session.scalar(select(ExportLine).where(
        ExportLine.export_code == record.code)) is not None


def test_a_confirmed_export_cannot_be_voided(session):
    record = make_record(session)
    exports.confirm_uploaded(session, record, actor="wendy")
    session.commit()

    with pytest.raises(exports.CannotVoid, match="已經確認上傳 CRM"):
        exports.void(session, record, actor="wendy", reason="想重來")
    assert record.status == exports.CONFIRMED


def test_voiding_twice_is_refused(session):
    record = make_record(session)
    exports.void(session, record, actor="wendy", reason="第一次")
    session.commit()

    with pytest.raises(exports.CannotVoid, match="已經由 wendy 作廢過了"):
        exports.void(session, record, actor="rita", reason="第二次")


def test_void_reason_is_required(session):
    record = make_record(session)
    with pytest.raises(exports.CannotVoid, match="作廢原因"):
        exports.void(session, record, actor="wendy", reason="   ")
    assert record.status == exports.GENERATED


def test_voiding_records_who_why_and_when(client, user, session):
    record = make_record(session)
    login(client)
    response = client.post(f"/exports/{record.code}/void",
                           data={"reason": "數字算錯"}, follow_redirects=True)

    session.refresh(record)
    assert record.status == exports.VOIDED
    assert record.voided_by == "robert"
    assert record.voided_at is not None
    assert record.void_reason == "數字算錯"
    assert "已作廢" in response.text

    log = session.scalar(select(AuditLog).where(AuditLog.action == "export.voided"))
    assert log.detail["reason"] == "數字算錯"


def test_confirmed_export_shows_why_it_cannot_be_voided(client, user, session):
    record = make_record(session)
    exports.confirm_uploaded(session, record, actor="robert")
    session.commit()

    login(client)
    page = client.get("/exports").text
    assert "沖銷列" in page, "要講清楚更正的唯一出路，不是把按鈕藏起來就算"
    assert f"/exports/{record.code}/void" not in page

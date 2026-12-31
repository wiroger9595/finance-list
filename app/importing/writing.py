"""把確認過的批次寫進正式資料：合約與手數。

從 service.py 拆出來的一層。service.py 管的是匯入流程（解析、預覽、確認、
丟棄），這裡管的是「這一列對應到哪張合約、哪一期，要新增、跳過還是算衝突」。
兩邊的分界線是 commit：commit_import 做完流程上的檢查後，把資料交給這裡。

查詢一律整批做 —— Turso 每個 statement 一次網路往返，逐列查寫就是幾百次。
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import date
from typing import Any

from sqlalchemy import delete, func, select
from sqlalchemy.orm import Session

from app import clients
from app.audit import record_action
from app.contracts import (
    CONTRACT_COMPARE_FIELDS,
    LOTS_FIELDS,
    RowDecision,
    classify_rows,
    contract_key,
)
from app.models import (
    BonusPeriod,
    Contract,
    ContractLots,
    ExportLine,
    ImportBatch,
    RawRecord,
    utcnow,
)

INSERT_CHUNK = 500

# export_line.source_kind 裡以合約 id 當來源的那兩種值，與 exports.CONTRACT／
# exports.WEEKLY 同一組字串。不 import 過來是因為 app.exports 反過來要
# bulk_insert，會循環相依
CONTRACT_SOURCE = "contract"
WEEKLY_SOURCE = "weekly"

# contract_lots 裡的 Date 欄位。mapper 的 date transform 回 ISO 字串，寫進去前要轉
_LOTS_DATE_FIELDS = ("system_date", "compound_date")


def bulk_insert(session: Session, model: type, rows: Sequence[dict[str, Any]]) -> None:
    """分批塞進去，每批一個 statement。"""
    from sqlalchemy import insert

    for start in range(0, len(rows), INSERT_CHUNK):
        session.execute(insert(model).values(rows[start : start + INSERT_CHUNK]))


def load_contracts(
    session: Session, keys: list[tuple[str, str]]
) -> dict[tuple[str, str], Contract]:
    """一次撈回這批用得到的現有合約。

    Turso 每個 statement 一次網路往返，逐列查 500 列就是 500 次往返；用帳號
    IN 一次撈回來，再在 Python 這邊挑出鍵相符的。比對、寫入、期間查詢三處
    共用這一份，不要各自再發一次同樣的查詢。
    """
    if not keys:
        return {}
    wanted = set(keys)
    found: dict[tuple[str, str], Contract] = {}
    for c in session.scalars(
        select(Contract).where(Contract.buy_account.in_({k[0] for k in keys}))
    ).all():
        key = (c.buy_account, c.trade_date.isoformat())
        if key in wanted:
            found[key] = c
    return found


def contract_fields(contract: Contract) -> dict[str, Any]:
    """合約拿來比對「內容有沒有變」的那幾欄。"""
    return {f: getattr(contract, f) for f in CONTRACT_COMPARE_FIELDS}


def load_existing_for(
    session: Session, keys: list[tuple[str, str]]
) -> dict[tuple[str, str], dict[str, Any]]:
    return {k: contract_fields(c) for k, c in load_contracts(session, keys).items()}


def classify_for(
    session: Session, records: Sequence[dict[str, Any]]
) -> list[RowDecision]:
    """這批每一列是新增、已收過還是衝突。

    狀態不存 DB：兩次預覽之間現有資料可能已經被別批改過，存下來就會過期。
    commit 時以當下重算的為準。
    """
    rows = [(r["source_row_number"], r["normalized"]) for r in records]
    keys = [k for k in (contract_key(v) for _, v in rows) if k is not None]
    return classify_rows(
        rows,
        existing=load_existing_for(session, keys),
        compare_fields=CONTRACT_COMPARE_FIELDS,
    )


def _ordinal_key(account: str, trade_date: str, seen: dict) -> tuple[str, str, int]:
    """身分鍵：買入帳號 + 進場日 + 同組第幾筆。

    (帳號, 進場日) 在正式庫的 350 列裡沒有任何一組撞號，但**來源檔裡有**
    （docs/eda-問題清單.md A0：同一帳號同一天分批進場的不同金額合約）。撞到的
    那幾組靠序號一對一：檔案裡第 1 筆對資料庫第 1 筆、第 2 筆對第 2 筆。

    不用 doc_no：實測 350 列裡 30 列是空的，有值的 320 列只有 291 個不重複
    （29 組各 2 列共用同一個合約帳號）。拿它當鍵會靜靜少掉 29 列。
    """
    ordinal = seen.get((account, trade_date), 0)
    seen[(account, trade_date)] = ordinal + 1
    return (account, trade_date, ordinal)


def _existing_by_key(session: Session) -> dict[tuple[str, str, int], Contract]:
    """現有的匯入合約，照身分鍵排好。人工建檔的不在裡面。

    同組的序號照 id 排：id 是遞增的，所以「資料庫第 N 筆」永遠指同一張合約，
    不會因為這次重匯而換人。
    """
    rows = session.scalars(
        select(Contract)
        .where(Contract.first_seen_batch_id.is_not(None))
        .order_by(Contract.id)
    ).all()
    seen: dict = {}
    return {
        _ordinal_key(c.buy_account, c.trade_date.isoformat(), seen): c
        for c in rows
    }


def write_records(
    session: Session,
    batch: ImportBatch,
    *,
    actor: str,
) -> dict[str, int]:
    """把這批的 RawRecord 寫進 contract 與 contract_lots：**比對後更新**。

    對得上的更新、新的新增、檔案裡沒有的才刪（使用者，2026-12-31）。

    2026-12-31 當天稍早是「整批重建」（刪光再寫），那會讓 contract.id 重配 ——
    而 export_line.source_id 指的就是合約 id，舊的匯出戳記會落到別張合約頭上。
    當時是靠「帶著未作廢匯出就不准匯入」擋住，但那不合邏輯：匯入新資料不該
    要求人先去作廢匯出。改成更新之後 id 不動，問題從根上不存在。

    **人工指定的那幾欄不碰**（override_fx_rate / override_rate_coefficient /
    override_amount_usd）：它們不在 CONTRACT_COMPARE_FIELDS 裡，而這裡只寫那
    份清單。重建那版是靠「整列重寫」把它們清成 None 的，那是 bug 不是設計。
    """
    records = session.scalars(
        select(RawRecord)
        .where(RawRecord.batch_id == batch.id)
        .order_by(RawRecord.source_row_number)
    ).all()
    rows = [(r.source_row_number, r.normalized) for r in records]
    counts = {"new": 0, "updated": 0, "unidentifiable": 0, "linked": 0, "removed": 0}

    # 姓名 → 客戶編號。來源檔只有姓名，而姓名後面那個尾碼就是為了不重複才加的
    # （使用者，2026-12-30），所以對得到唯一一位時關上去是安全的。同名的不收。
    codes = clients.codes_by_name(
        session, (values.get("client_name") or "" for _, values in rows)
    )

    existing = _existing_by_key(session)
    # id 自己配，不等資料庫回填：bulk_insert 刻意不帶 RETURNING（Turso 上每個
    # statement 一次網路往返）。
    next_id = (session.scalar(select(func.max(Contract.id))) or 0) + 1

    seen: dict = {}
    matched: set[int] = set()
    fresh: list[dict[str, Any]] = []
    lots: list[dict[str, Any]] = []
    for _, values in rows:
        key = contract_key(values)
        if key is None:
            counts["unidentifiable"] += 1
            continue
        linked = codes.get(values.get("client_name"))
        counts["linked"] += 1 if linked else 0
        payload = _lots_payload(values)
        full_key = _ordinal_key(key[0], key[1], seen)

        if (contract := existing.get(full_key)) is not None:
            for f in CONTRACT_COMPARE_FIELDS:
                setattr(contract, f, values.get(f))
            # 對不到客戶時不覆蓋成 None —— 人工關聯過的那幾張，重匯一次就
            # 回到「未關聯」的話，處理過的人要重做一遍而且看不出發生過
            if linked:
                contract.client_code = linked
            contract.last_seen_batch_id = batch.id
            contract.updated_at = utcnow()
            _replace_lots(session, contract.id, payload)
            matched.add(contract.id)
            counts["updated"] += 1
            continue

        fresh.append({
            "id": next_id,
            "buy_account": key[0],
            "trade_date": date.fromisoformat(key[1]),
            "client_code": linked,
            "first_seen_batch_id": batch.id,
            "last_seen_batch_id": batch.id,
            "created_at": utcnow(),
            "updated_at": utcnow(),
            **{f: values.get(f) for f in CONTRACT_COMPARE_FIELDS},
        })
        if payload is not None:
            lots.append({"contract_id": next_id, **payload})
        counts["new"] += 1
        next_id += 1

    if fresh:
        bulk_insert(session, Contract, fresh)
    if lots:
        bulk_insert(session, ContractLots, lots)

    # 這次檔案裡沒有的，從資料庫移掉 —— 總表就是真相
    stale = [c.id for k, c in existing.items() if c.id not in matched]
    counts["removed"] = _remove_contracts(session, stale)
    session.flush()

    record_action(
        session,
        actor=actor,
        action="contract.imported",
        object_type="import_batch",
        object_id=str(batch.id),
        detail={k: counts[k] for k in ("new", "updated", "removed", "unidentifiable")},
    )
    return counts


def _replace_lots(session: Session, contract_id: int, payload: dict | None) -> None:
    """這張合約的手數／複利換成這次檔案裡的那一份。

    整組都空就連列一起刪：留著一列全 None 的話，畫面分不出「這次沒帶手數」
    與「這次帶了但都是空的」。
    """
    session.execute(
        delete(ContractLots).where(ContractLots.contract_id == contract_id)
    )
    if payload is not None:
        bulk_insert(session, ContractLots, [{"contract_id": contract_id, **payload}])


def _remove_contracts(session: Session, ids: Sequence[int]) -> int:
    """刪掉這幾張合約與掛在上面的東西，回傳刪了幾張。

    **不靠 FK cascade。** app/db.py 的 _sqlite_pragmas 明寫跳過 libsql 連線，
    Turso 上 foreign_keys 是伺服器的預設值、不是我們設的 —— 刪資料不該建立在
    「別人的預設值沒變」上面。

    export_line 一起刪：那幾列講的是「這張合約的錢出現在哪一份 CRM 檔」，
    合約都不在了，留著只會在對帳時指向一張查不到的合約。id 不會被重用
    （新 id 一律從 max(id)+1 發），所以留著不會黏到別人身上，但也沒有用。
    """
    if not ids:
        return 0
    session.execute(
        delete(ExportLine).where(
            ExportLine.source_kind.in_((CONTRACT_SOURCE, WEEKLY_SOURCE)),
            ExportLine.source_id.in_(ids),
        )
    )
    for model, column in ((ContractLots, ContractLots.contract_id),
                          (BonusPeriod, BonusPeriod.contract_id)):
        session.execute(delete(model).where(column.in_(ids)))
    session.execute(delete(Contract).where(Contract.id.in_(ids)))
    session.flush()
    return len(ids)


def _lots_payload(values: dict[str, Any]) -> dict[str, Any] | None:
    """一列的手數／複利（總表 P～W）。整組都空就回 None。

    為空資料建一堆空列只會讓之後 join 出來的東西難讀 —— 總表 371 列裡只有
    一半有手數，複利更是只有 3 列。

    mapper 的 date transform 回的是 ISO 字串，Date 欄位只收 date 物件。不轉的話
    SQLite 會丟「only accepts Python date objects」，而 libsql 在同一個情況是
    靜靜寫進去一個字串。
    """
    payload = {f: values.get(f) for f in LOTS_FIELDS}
    if all(v is None for v in payload.values()):
        return None
    for field in _LOTS_DATE_FIELDS:
        if isinstance(payload[field], str):
            payload[field] = date.fromisoformat(payload[field])
    return payload

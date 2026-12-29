"""把確認過的批次寫進正式資料：合約與期間發放。

從 service.py 拆出來的一層。service.py 管的是匯入流程（解析、預覽、確認、
丟棄），這裡管的是「這一列對應到哪張合約、哪一期，要新增、跳過還是算衝突」。
兩邊的分界線是 commit：commit_import 做完流程上的檢查後，把資料交給這裡。

查詢一律整批做 —— Turso 每個 statement 一次網路往返，逐列查寫就是幾百次。
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import date
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.audit import record_action
from app.contracts import (
    CONTRACT_COMPARE_FIELDS,
    CONTRACT_FIELDS_FROM_PERIOD_ROW,
    LOTS_FIELDS,
    PERIOD_COMPARE_FIELDS,
    RowDecision,
    RowStatus,
    classify_rows,
    contract_key,
    period_key_of,
)
from app.models import (
    BonusPeriod,
    Contract,
    ContractLots,
    ImportBatch,
    RawRecord,
    SourceProfile,
    utcnow,
)

INSERT_CHUNK = 500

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


def load_existing_periods(
    session: Session, keys: list[tuple[str, str]], period_start: date | None
) -> dict[tuple[str, ...], dict[str, Any]]:
    """這一期既有的發放，鍵是 (帳號, 進場日, 期間起日)。

    週表要比的是金額欄，那些欄位在 contract 表裡沒有 —— 拿合約的 baseline 去比
    金額，每一列都會變成假衝突。
    """
    if not keys or period_start is None:
        return {}
    contracts = {c.id: key for key, c in load_contracts(session, keys).items()}
    if not contracts:
        return {}
    existing: dict[tuple[str, ...], dict[str, Any]] = {}
    for p in session.scalars(
        select(BonusPeriod).where(
            BonusPeriod.period_start == period_start,
            BonusPeriod.contract_id.in_(contracts),
        )
    ).all():
        base = contracts[p.contract_id]
        existing[(*base, period_start.isoformat())] = {
            f: getattr(p, f) for f in PERIOD_COMPARE_FIELDS
        }
    return existing


def classify_for(
    session: Session,
    profile: SourceProfile,
    records: Sequence[dict[str, Any]],
    period_start: date | None = None,
) -> list[RowDecision]:
    """這批每一列是新增、已收過還是衝突。

    狀態不存 DB：兩次預覽之間現有資料可能已經被別批改過，存下來就會過期。
    commit 時以當下重算的為準。
    """
    rows = [(r["source_row_number"], r["normalized"]) for r in records]
    keys = [k for k in (contract_key(v) for _, v in rows) if k is not None]
    if profile.record_kind == "bonus_period":
        return classify_rows(
            rows,
            existing=load_existing_periods(session, keys, period_start),
            compare_fields=PERIOD_COMPARE_FIELDS,
            key_of=period_key_of(period_start) if period_start else contract_key,
        )
    return classify_rows(
        rows,
        existing=load_existing_for(session, keys),
        compare_fields=CONTRACT_COMPARE_FIELDS,
    )


def write_records(
    session: Session,
    batch: ImportBatch,
    profile: SourceProfile,
    *,
    actor: str,
    overwrite_keys: set[tuple[str, str]],
) -> dict[str, int]:
    """把這批的 RawRecord 寫進 contract / bonus_period。

    狀態在 commit 當下重算，不沿用預覽時算的：預覽到確認之間，現有資料可能
    已經被別批改過。

    週表的列也會建立 contract —— 週表有合約不在總表裡，要求合約必須先由總表
    建立的話，那些列會整批寫不進去。
    """
    records = session.scalars(
        select(RawRecord)
        .where(RawRecord.batch_id == batch.id)
        .order_by(RawRecord.source_row_number)
    ).all()
    rows = [(r.source_row_number, r.normalized) for r in records]
    keys = [k for k in (contract_key(v) for _, v in rows) if k is not None]
    # 這個來源的列可以寫進 contract 的哪幾欄。週表少掉兩張表同名的那四個金額欄
    # —— 它那幾欄裝的是這一期發的錢，不是合約的對帳值
    fields = (
        CONTRACT_FIELDS_FROM_PERIOD_ROW
        if profile.record_kind == "bonus_period"
        else CONTRACT_COMPARE_FIELDS
    )
    # 查一次就好：比對要的是欄位值，寫入要的是同一批 ORM 物件
    contracts = load_contracts(session, keys)
    # 「DB 本來就有」的鍵，趁 contracts 混進這批新建的合約之前先留一份。
    # 不能拿 decisions 的狀態去推：同一個檔裡同一張合約出現兩次時，第二列是
    # SEEN，照狀態推會把這個鍵也算成既有的，連第一列新建合約的手數都擋掉。
    existing_keys = set(contracts)
    decisions = {
        d.row_number: d
        for d in classify_rows(
            rows,
            existing={k: contract_fields(c) for k, c in contracts.items()},
            compare_fields=fields,
        )
    }

    counts = {"new": 0, "seen": 0, "conflict": 0, "overwritten": 0, "unidentifiable": 0}
    new_contracts: dict[tuple[str, ...], dict[str, Any]] = {}
    for row_number, values in rows:
        decision = decisions[row_number]
        if decision.status is RowStatus.UNIDENTIFIABLE:
            counts["unidentifiable"] += 1
            continue

        contract = contracts.get(decision.key)
        if contract is None:
            # 收集起來一次 INSERT：Turso 每個 statement 一次網路往返，
            # 逐列 session.add 在累積清單變長之後會把整個 request 拖垮
            if decision.key in new_contracts:
                # 同一個檔裡同一張合約出現兩次。classify_rows 已經判好是
                # seen 還是 conflict，照它計數 —— 不計的話預覽頁說「衝突 1 列」
                # 而匯入後的批次頁說「衝突 0 列」，數字自相矛盾。
                counts[decision.status.value] += 1
                if decision.key in overwrite_keys:
                    new_contracts[decision.key].update(
                        {f: values.get(f) for f in fields}
                    )
                    counts["overwritten"] += 1
                continue
            new_contracts[decision.key] = {
                "buy_account": decision.key[0],
                "trade_date": date.fromisoformat(decision.key[1]),
                "first_seen_batch_id": batch.id,
                "last_seen_batch_id": batch.id,
                "created_at": utcnow(),
                "updated_at": utcnow(),
                **{f: values.get(f) for f in fields},
            }
            counts["new"] += 1
            continue
        # 這個鍵 DB 裡已經有了。沒勾覆蓋就整列不動 —— 合約欄位、手數、連
        # last_seen_batch_id 都不寫。總表是累積清單，每次重匯幾乎整份都是舊
        # 列；「只進新合約，要改就明確勾」比「哪幾欄會被悄悄換掉」好解釋。
        counts[decision.status.value] += 1
        if decision.key not in overwrite_keys:
            continue
        if decision.status is RowStatus.CONFLICT:
            record_action(
                session,
                actor=actor,
                action="contract.overwrite",
                object_type="contract",
                object_id=f"{decision.key[0]}@{decision.key[1]}",
                detail={"differences": {k: list(v) for k, v in decision.differences.items()}},
            )
            counts["overwritten"] += 1
        _apply_contract_fields(contract, values, fields)
        contract.last_seen_batch_id = batch.id

    if new_contracts:
        bulk_insert(session, Contract, list(new_contracts.values()))
        # 一次把 id 撈回來，期間發放要用它掛 contract_id
        contracts.update(load_contracts(session, list(new_contracts)))
    session.flush()

    # 跟合約欄位同一道閘門：DB 裡已經有這張合約、又沒勾覆蓋，手數也不動。
    # 只擋一半的話，審核者按下確認時以為自己保留了舊資料，實際上手數已經被
    # 換掉了 —— 而且 record_action 記的是合約欄位，查不到這件事。
    _write_lots(session, rows, contracts, blocked_keys=existing_keys - overwrite_keys)

    if profile.record_kind == "bonus_period":
        # 合約層的計數對週表沒有意義（週表的「新」指的是這一期的發放），
        # 直接用期間層的覆蓋掉
        counts = _write_periods(
            session, batch, rows, contracts, actor=actor, overwrite_keys=overwrite_keys
        )
    return counts


def _apply_contract_fields(
    contract: Contract, values: dict[str, Any], fields: tuple[str, ...]
) -> None:
    """比對哪幾欄就寫哪幾欄 —— 兩邊各列一次清單，遲早會有一欄只改到一邊。

    fields 由呼叫端決定，因為週表能寫的比總表少（見 write_records）。
    """
    for field in fields:
        setattr(contract, field, values.get(field))


def _write_lots(
    session: Session,
    rows: Sequence[tuple[int, dict[str, Any]]],
    contracts: dict[tuple[str, str], Contract],
    *,
    blocked_keys: set[tuple[str, ...]],
) -> None:
    """手數／複利寫進 contract_lots（總表 P～W）。

    blocked_keys 是「這次不採用」的那些列：DB 裡已經有這張合約、又沒勾覆蓋。
    手數跟合約欄位同屬一列，閘門只擋一半的話，審核者按下確認時以為自己保留了
    舊資料，實際上手數已經被換掉了 —— 而且 record_action 記的是合約欄位，
    查不到這件事。

    代價是既有合約的手數只有勾覆蓋那條路能更新（見 test_import_service.py 的
    test_lots_added_later_do_not_land_on_an_existing_contract）。

    整組都是空的就不建列 —— 總表 371 列裡只有一半有手數、複利更是只有 3 列，
    為空資料建一堆空列只會讓之後 join 出來的東西難讀。

    不回報計數：手數不是「發不發錢」的依據（規格說截止日只影響手數，不影響
    週報表），預覽頁的新增／衝突數講的是合約與發放，混進手數會讓那些數字
    對不上人在畫面上數的列數。
    """
    wanted: dict[int, dict[str, Any]] = {}
    for _, values in rows:
        key = contract_key(values)
        if key is None or key in blocked_keys:
            continue
        contract = contracts.get(key)
        if contract is None or contract.id is None:
            continue
        payload = {f: values.get(f) for f in LOTS_FIELDS}
        # mapper 的 date transform 回的是 ISO 字串，Date 欄位只收 date 物件。
        # 合約那邊是靠 date.fromisoformat(decision.key[1]) 明轉的，這裡同理 ——
        # 不轉的話 SQLite 會丟「only accepts Python date objects」，而 libsql
        # 在同一個情況是靜靜寫進去一個字串。
        for field in _LOTS_DATE_FIELDS:
            if isinstance(payload[field], str):
                payload[field] = date.fromisoformat(payload[field])
        # 同一批裡同一張合約重複出現時，後面那列覆蓋前面 —— 與合約那一層的
        # 「先出現的當基準」不同是刻意的：這一批之內的重複列沒有誰對誰錯，
        # 總表後面的列就是比較新的那一筆。
        # （跟既有資料的衝突是另一回事，那個由 blocked_keys 擋在上面。）
        wanted[contract.id] = payload

    if not wanted:
        return

    existing = {
        row.contract_id: row
        for row in session.scalars(
            select(ContractLots).where(ContractLots.contract_id.in_(wanted))
        ).all()
    }

    fresh: list[dict[str, Any]] = []
    for contract_id, payload in wanted.items():
        current = existing.get(contract_id)
        if current is None:
            # 從來沒有手數就不要建列。但既有的列整組變空是「平倉了」，那要照寫
            # 進去 —— 跳過的話舊手數原封不動留著，手數報表會繼續把一筆已經不
            # 存在的手數算進去
            if all(v is None for v in payload.values()):
                continue
            fresh.append({"contract_id": contract_id, **payload})
            continue
        for field, value in payload.items():
            setattr(current, field, value)

    if fresh:
        bulk_insert(session, ContractLots, fresh)


def _write_periods(
    session: Session,
    batch: ImportBatch,
    rows: Sequence[tuple[int, dict[str, Any]]],
    contracts: dict[tuple[str, str], Contract],
    *,
    actor: str,
    overwrite_keys: set[tuple[str, ...]],
) -> dict[str, int]:
    """寫這一期的發放。

    既有的列不是「跳過就好」：Eda 更正金額重寄是常態，無聲跳過等於把更正吞掉
    而畫面還回報成功。所以跟合約一樣分成 已收過／衝突，衝突預設保留舊值、
    勾選才覆蓋並留痕。
    """
    ids = {c.id for c in contracts.values() if c.id is not None}
    existing = {
        p.contract_id: p
        for p in session.scalars(
            select(BonusPeriod).where(
                BonusPeriod.period_start == batch.period_start,
                BonusPeriod.contract_id.in_(ids),
            )
        ).all()
    } if ids else {}

    counts = {"new": 0, "seen": 0, "conflict": 0, "overwritten": 0}
    payload: list[dict[str, Any]] = []
    written: set[int] = set()
    for _, values in rows:
        key = contract_key(values)
        if key is None:
            continue
        contract = contracts[key]
        period = existing.get(contract.id)

        if period is None:
            if contract.id in written:  # 同一批裡同一張合約重複列
                counts["seen"] += 1
                continue
            written.add(contract.id)
            counts["new"] += 1
            payload.append(
                {
                    "contract_id": contract.id,
                    "period_start": batch.period_start,
                    "period_end": batch.period_end,
                    "batch_id": batch.id,
                    **{f: values.get(f) for f in PERIOD_COMPARE_FIELDS},
                }
            )
            continue

        differences = {
            f: (getattr(period, f), values.get(f))
            for f in PERIOD_COMPARE_FIELDS
            if getattr(period, f) != values.get(f)
        }
        if not differences:
            counts["seen"] += 1
            continue

        counts["conflict"] += 1
        if (*key, batch.period_start.isoformat()) not in overwrite_keys:
            continue
        record_action(
            session,
            actor=actor,
            action="bonus_period.overwrite",
            object_type="bonus_period",
            object_id=f"{key[0]}@{key[1]}@{batch.period_start.isoformat()}",
            detail={"differences": {k: list(v) for k, v in differences.items()}},
        )
        for f in PERIOD_COMPARE_FIELDS:
            setattr(period, f, values.get(f))
        period.batch_id = batch.id
        counts["overwritten"] += 1

    bulk_insert(session, BonusPeriod, payload)
    return counts

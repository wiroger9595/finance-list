"""建立、審核、推進 MT5 加減款指令。

流程：Phase 4 算出一批 → create_dispatch 落成 pending_review → 人審核（剔除有
問題的幾筆、其餘一次通過）→ advance_dispatch 在背景逐筆送。

每一筆狀態變更都各自 commit，不是整批跑完才寫。這是重啟安全的前提：程式死在
第 37 筆時，前 36 筆的結果必須已經在 DB 裡，否則重跑會把它們再送一次。

MT5 的 balance operation 送出去就無法 rollback，所以這個模組有兩條不可違反的
規則，整份程式都繞著它們寫：

  1. 收到 Mt5Unreachable 一律進 in_doubt，絕不標 failed、絕不自動重送。
  2. 回讀金額跟送出金額不符時立刻熔斷 —— 那代表換算有問題，後面每一筆都可疑。
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from sqlalchemy import func, select, update
from sqlalchemy.orm import Session

from app.audit import record_action
from app.errors import is_unique_violation
from app.models import Mt5Dispatch, Mt5Operation, utcnow
from app.money import format_usd
from app.mt5.client import Mt5Client, Mt5Rejected, Mt5Unreachable
from app.mt5.states import (
    APPROVED,
    D_APPROVED,
    D_ATTENTION,
    D_DONE,
    D_HALTED,
    D_PENDING_REVIEW,
    D_RUNNING,
    EXCLUDED,
    FAILED,
    IN_DOUBT,
    PENDING_REVIEW,
    SENDING,
    SENT,
    ensure_dispatch_move,
    ensure_operation_move,
)

# 對帳查 MT5 deal 歷史時，時間窗往前後各放寬多少。兩邊時鐘不會完全同步，
# 窗開太緊會把真的已經送出的那筆漏掉，然後我們就會重送。
RECONCILE_SLACK = timedelta(minutes=10)


class DispatchRejected(Exception):
    """這個動作不能做。訊息直接顯示給使用者。"""


class DuplicateOperation(DispatchRejected):
    """同一筆加減款已經存在（可能在別的批次裡）。"""

    def __init__(self, idem_key: str, existing: Mt5Operation | None = None) -> None:
        where = f"批次 #{existing.dispatch_id}" if existing else "另一個批次"
        super().__init__(
            f"這筆加減款（{idem_key}）已經在 {where} 裡了，不能重複建立。"
            "若確定要重送，請到那一批去處理，不要另開新的。"
        )
        self.idem_key = idem_key
        self.existing = existing


@dataclass(frozen=True)
class PlannedOperation:
    """Phase 4 算出來、準備落成指令的一筆。

    idem_key 由計算層負責產生，格式為 <期間>:<mt5_login>:<款項類型>。實際的
    期間與款項類型詞彙等 Phase 4 定案 —— 這裡只要求它在業務上唯一，不能用
    流水號（用流水號的話重新匯入同一份檔案就擋不住了）。
    """

    idem_key: str
    mt5_login: str
    amount_micros: int
    kind: str
    source_record_id: int | None = None


@dataclass
class AdvanceReport:
    sent: int = 0
    failed: int = 0
    in_doubt: int = 0
    halted_reason: str | None = None

    @property
    def halted(self) -> bool:
        return self.halted_reason is not None


# ── 建立 ─────────────────────────────────────────────────────────────
def create_dispatch(
    session: Session,
    *,
    period: str,
    planned: Sequence[PlannedOperation],
    actor: str,
    note: str | None = None,
) -> Mt5Dispatch:
    """把一批算好的加減款落成待審核的 dispatch。"""
    if not planned:
        raise DispatchRejected("這批沒有任何一筆加減款，不用建立。")

    for p in planned:
        if p.amount_micros == 0:
            raise DispatchRejected(f"{p.mt5_login} 的金額是 0，不該產生指令（{p.idem_key}）。")

    keys = [p.idem_key for p in planned]
    if len(set(keys)) != len(keys):
        dupes = sorted({k for k in keys if keys.count(k) > 1})
        raise DispatchRejected("同一批裡有重複的 idem_key：" + "、".join(dupes))

    # 先查一次是為了給得出「在哪一批」這種有用的錯誤訊息。真正的防線是 DB 那道
    # uq_mt5_idem_live，下面 flush 時的 except 才是擋得住併發的那一道。
    if existing := _find_live(session, keys):
        raise DuplicateOperation(existing.idem_key, existing)

    dispatch = Mt5Dispatch(
        period=period,
        status=D_PENDING_REVIEW,
        note=note,
        created_by=actor,
        total_ops=len(planned),
    )
    session.add(dispatch)
    session.flush()  # 取得 dispatch.id

    session.add_all(
        Mt5Operation(
            dispatch_id=dispatch.id,
            idem_key=p.idem_key,
            mt5_login=p.mt5_login,
            amount_micros=p.amount_micros,
            kind=p.kind,
            status=PENDING_REVIEW,
            source_record_id=p.source_record_id,
        )
        for p in planned
    )

    try:
        session.flush()
    except Exception as exc:
        session.rollback()
        if not is_unique_violation(exc):
            raise
        raise DuplicateOperation(_blamed_key(exc, keys)) from exc

    record_action(
        session,
        actor=actor,
        action="mt5.dispatch.create",
        object_type="mt5_dispatch",
        object_id=str(dispatch.id),
        detail={
            "period": period,
            "ops": len(planned),
            "total_micros": sum(p.amount_micros for p in planned),
        },
    )
    session.commit()
    return dispatch


def _find_live(session: Session, keys: Sequence[str]) -> Mt5Operation | None:
    """找出這些 key 裡已經有人佔住名額的第一筆（excluded 不算佔住）。"""
    return session.scalar(
        select(Mt5Operation)
        .where(Mt5Operation.idem_key.in_(keys), Mt5Operation.status != EXCLUDED)
        .limit(1)
    )


def _blamed_key(exc: BaseException, keys: Sequence[str]) -> str:
    """從 unique violation 的訊息裡挖出是哪個 key 撞到的。挖不到就全列出來。"""
    message = str(exc) + str(getattr(exc, "orig", ""))
    for key in keys:
        if key in message:
            return key
    return "、".join(keys[:5]) + ("…" if len(keys) > 5 else "")


# ── 審核 ─────────────────────────────────────────────────────────────
def review_dispatch(
    session: Session,
    dispatch_id: int,
    *,
    actor: str,
    exclude_ids: Sequence[int] = (),
) -> Mt5Dispatch:
    """整批審核通過，順便剔除指定的幾筆。

    剔除與通過在同一個交易裡完成 —— 不能出現「剔除生效了但批次沒通過」或反過來
    的中間狀態，那會讓下一次審核看到一批已經被動過手腳的資料。
    """
    dispatch = _get_dispatch(session, dispatch_id)
    if dispatch.status != D_PENDING_REVIEW:
        raise DispatchRejected(
            f"批次 #{dispatch_id} 狀態是 {dispatch.status}，已經審核過了，不能再審一次。"
        )

    excluded = set(exclude_ids)
    pending = [op for op in dispatch.operations if op.status == PENDING_REVIEW]
    if not pending:
        raise DispatchRejected(f"批次 #{dispatch_id} 沒有待審核的指令。")

    unknown = excluded - {op.id for op in pending}
    if unknown:
        raise DispatchRejected(
            "要剔除的指令不在這批待審核的名單裡：" + "、".join(str(i) for i in sorted(unknown))
        )

    kept = [op for op in pending if op.id not in excluded]
    if not kept:
        raise DispatchRejected(
            "這批每一筆都被剔除了，沒有東西可送。要整批作廢請直接作廢，不要走審核。"
        )

    for op in pending:
        _move(op, EXCLUDED if op.id in excluded else APPROVED)

    ensure_dispatch_move(dispatch.status, D_APPROVED)
    dispatch.status = D_APPROVED
    dispatch.reviewed_at = utcnow()
    dispatch.reviewed_by = actor
    _recount(session, dispatch)

    record_action(
        session,
        actor=actor,
        action="mt5.dispatch.review",
        object_type="mt5_dispatch",
        object_id=str(dispatch.id),
        detail={
            # 匯入者與審核者可以是同一人，但要看得出來是同一人
            "created_by": dispatch.created_by,
            "approved": len(kept),
            "excluded": sorted(excluded),
            "approved_micros": sum(op.amount_micros for op in kept),
        },
    )
    session.commit()
    return dispatch


# ── 推進 ─────────────────────────────────────────────────────────────
def advance_dispatch(
    session: Session,
    dispatch_id: int,
    client: Mt5Client,
    *,
    circuit_break_after: int,
    resume: bool = False,
) -> AdvanceReport:
    """逐筆送出已審核通過的指令，直到送完或熔斷。

    可以重複呼叫：狀態都在 DB 裡，中斷後再呼叫一次就從沒送的那筆接著跑。
    """
    dispatch = _get_dispatch(session, dispatch_id)
    if dispatch.status == D_HALTED and not resume:
        raise DispatchRejected(
            f"批次 #{dispatch_id} 已熔斷（{dispatch.halted_reason}）。"
            "請先確認原因排除了，再明確選擇續跑。"
        )
    if dispatch.status in (D_APPROVED, D_HALTED, D_ATTENTION):
        ensure_dispatch_move(dispatch.status, D_RUNNING)
        dispatch.status = D_RUNNING
        dispatch.halted_reason = None
        session.commit()
    elif dispatch.status != D_RUNNING:
        raise DispatchRejected(
            f"批次 #{dispatch_id} 狀態是 {dispatch.status}，不能送出。"
        )

    report = AdvanceReport()
    consecutive = 0

    while (op := _claim_next(session, dispatch_id)) is not None:
        try:
            result = client.post_balance(
                login=op.mt5_login,
                amount_micros=op.amount_micros,
                kind=op.kind,
                comment=op.reference,
            )
        except Mt5Unreachable as exc:
            # 可能已經生效了。進 in_doubt，等對帳去查 —— 不准重送。
            _move(op, IN_DOUBT, error=str(exc))
            session.commit()
            report.in_doubt += 1
            consecutive += 1
        except Mt5Rejected as exc:
            _move(op, FAILED, error=str(exc))
            session.commit()
            report.failed += 1
            consecutive += 1
        else:
            op.deal_ticket = result.deal_ticket
            op.confirmed_amount_micros = result.confirmed_amount_micros
            # MT5 已經成交了，所以狀態是 sent 而不是 failed —— 即使金額不符。
            # 標成 failed 會是謊話，而且會誘使有人去重送，變成付兩次。
            _move(op, SENT)
            op.sent_at = utcnow()

            if result.confirmed_amount_micros != op.amount_micros:
                op.last_error = (
                    f"回讀金額 {format_usd(result.confirmed_amount_micros)} 與送出金額 "
                    f"{format_usd(op.amount_micros)} 不符，deal {result.deal_ticket}"
                )
                session.commit()
                report.sent += 1
                # 金額對不上代表換算有問題，後面每一筆都可疑 —— 不等熔斷計數，
                # 立刻停
                _halt(session, dispatch, f"指令 #{op.id} {op.last_error}")
                report.halted_reason = dispatch.halted_reason
                return report

            session.commit()
            report.sent += 1
            consecutive = 0

        if consecutive >= circuit_break_after:
            _halt(
                session,
                dispatch,
                f"連續 {consecutive} 筆沒有成功（最後一筆 #{op.id}：{op.last_error}）",
            )
            report.halted_reason = dispatch.halted_reason
            return report

    _settle(session, dispatch)
    return report


def _claim_next(session: Session, dispatch_id: int) -> Mt5Operation | None:
    """原子地把一筆 approved 搶成 sending。

    搶不到就換下一筆：同時跑兩個推進器、或推進器重啟後跟自己的舊 process 撞上
    時，rowcount 會告訴我們這筆已經被別人拿走了。
    """
    while True:
        op_id = session.scalar(
            select(Mt5Operation.id)
            .where(Mt5Operation.dispatch_id == dispatch_id, Mt5Operation.status == APPROVED)
            .order_by(Mt5Operation.id)
            .limit(1)
        )
        if op_id is None:
            return None

        claimed = session.execute(
            update(Mt5Operation)
            .where(Mt5Operation.id == op_id, Mt5Operation.status == APPROVED)
            .values(
                status=SENDING,
                attempt_count=Mt5Operation.attempt_count + 1,
                last_attempt_at=utcnow(),
            )
        )
        session.commit()
        if claimed.rowcount == 1:
            op = session.get(Mt5Operation, op_id)
            session.refresh(op)  # 剛剛那個 UPDATE 繞過了 ORM，記憶體裡還是舊的
            return op


def _halt(session: Session, dispatch: Mt5Dispatch, reason: str) -> None:
    ensure_dispatch_move(dispatch.status, D_HALTED)
    dispatch.status = D_HALTED
    dispatch.halted_reason = reason
    _recount(session, dispatch)
    session.commit()


def _settle(session: Session, dispatch: Mt5Dispatch) -> None:
    """待送的都處理完之後，決定這批現在算什麼狀態。

    每一筆都 sent 或 excluded 才叫 done。還留著 failed 或 in_doubt 就是
    attention —— 把兩者都叫 done，未解除的疑慮會消失在一個看起來沒事的狀態裡。

    熔斷過的維持 halted 不動：那要人明確確認原因排除了才續跑，不能因為底下幾筆
    被處理掉就自己復原。
    """
    counts = _recount(session, dispatch)
    unresolved = sum(n for status, n in counts.items() if status not in (SENT, EXCLUDED))

    if unresolved == 0:
        if dispatch.status != D_DONE:
            ensure_dispatch_move(dispatch.status, D_DONE)
            dispatch.status = D_DONE
    elif dispatch.status == D_RUNNING:
        ensure_dispatch_move(dispatch.status, D_ATTENTION)
        dispatch.status = D_ATTENTION
    session.commit()


# ── 重啟與對帳 ───────────────────────────────────────────────────────
def recover_orphans(session: Session, *, actor: str = "system") -> int:
    """把卡在 sending 的孤兒全部轉成 in_doubt。啟動時呼叫一次。

    卡在 sending 代表程式死在「已經呼叫 API、還沒收到回應」之間 —— 跟 timeout
    是同一種處境，操作可能已經生效。**絕不能轉回 approved**，那等於重送。
    """
    orphans = list(session.scalars(select(Mt5Operation).where(Mt5Operation.status == SENDING)))
    for op in orphans:
        _move(op, IN_DOUBT, error="程式在送出過程中中斷，結果未知")

    if orphans:
        record_action(
            session,
            actor=actor,
            action="mt5.recover_orphans",
            detail={"operation_ids": [op.id for op in orphans]},
        )
        for dispatch in {op.dispatch for op in orphans}:
            _recount(session, dispatch)
        session.commit()
    return len(orphans)


def reconcile_operation(
    session: Session, operation_id: int, client: Mt5Client, *, actor: str
) -> str:
    """查 MT5 實際狀況，解除一筆 in_doubt。回傳解除後的狀態。

    這是 in_doubt 唯一的出口。判斷依據只有一個：MT5 的 deal 歷史裡有沒有帶著
    這筆 reference 的成交。沒查到才敢放回 approved 讓它重送。
    """
    op = session.get(Mt5Operation, operation_id)
    if op is None:
        raise DispatchRejected(f"找不到指令 #{operation_id}。")
    if op.status != IN_DOUBT:
        raise DispatchRejected(
            f"指令 #{operation_id} 狀態是 {op.status}，不是待對帳的 in_doubt。"
        )

    anchor = _as_utc(op.last_attempt_at or op.created_at)
    deals = client.get_deals(op.mt5_login, anchor - RECONCILE_SLACK, utcnow() + RECONCILE_SLACK)
    match = next((d for d in deals if d.comment == op.reference), None)

    if match is not None:
        op.deal_ticket = match.ticket
        op.confirmed_amount_micros = match.amount_micros
        op.sent_at = match.at
        op.last_error = (
            None
            if match.amount_micros == op.amount_micros
            else f"回讀金額 {format_usd(match.amount_micros)} 與送出金額 "
            f"{format_usd(op.amount_micros)} 不符，deal {match.ticket}"
        )
        _move(op, SENT)
    else:
        op.last_error = "對帳確認 MT5 沒有這筆成交，已放回待送"
        _move(op, APPROVED)

    _settle(session, op.dispatch)
    record_action(
        session,
        actor=actor,
        action="mt5.reconcile",
        object_type="mt5_operation",
        object_id=str(op.id),
        detail={
            "reference": op.reference,
            "resolved_to": op.status,
            "deal_ticket": op.deal_ticket,
            "deals_scanned": len(deals),
        },
    )
    session.commit()
    return op.status


# ── 單筆人工處理 ─────────────────────────────────────────────────────
def retry_operation(session: Session, operation_id: int, *, actor: str) -> Mt5Operation:
    """把一筆 failed 放回待送。沿用同一列、同一個 idem_key，不開新的。"""
    op = _get_operation(session, operation_id)
    if op.status != FAILED:
        raise DispatchRejected(
            f"指令 #{operation_id} 狀態是 {op.status}，只有 failed 能重送。"
            + ("in_doubt 要先對帳確認。" if op.status == IN_DOUBT else "")
        )
    _move(op, APPROVED)
    _settle(session, op.dispatch)
    record_action(
        session,
        actor=actor,
        action="mt5.operation.retry",
        object_type="mt5_operation",
        object_id=str(op.id),
        detail={"attempt_count": op.attempt_count, "last_error": op.last_error},
    )
    session.commit()
    return op


def abandon_operation(session: Session, operation_id: int, *, actor: str, reason: str) -> Mt5Operation:
    """放棄一筆。只有還沒送出去的才能放棄。"""
    op = _get_operation(session, operation_id)
    if op.status == IN_DOUBT:
        raise DispatchRejected(
            f"指令 #{operation_id} 還在對帳中，不能放棄 —— "
            "它可能已經在 MT5 生效了，先查清楚再說。"
        )
    _move(op, EXCLUDED, error=reason)
    _settle(session, op.dispatch)
    record_action(
        session,
        actor=actor,
        action="mt5.operation.abandon",
        object_type="mt5_operation",
        object_id=str(op.id),
        detail={"reason": reason, "from_status": op.status},
    )
    session.commit()
    return op


# ── 內部 ─────────────────────────────────────────────────────────────
def _as_utc(dt: datetime) -> datetime:
    """DB 讀回來的時間補上 UTC 時區。

    SQLite 的 DateTime 不存時區，讀回來是 naive，但 utcnow() 是 aware，兩者
    相減會直接 TypeError。DB 裡一律是 UTC（見 app/config.py 的 display_timezone
    那段），所以補上 tzinfo 就對得起來。
    """
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def _move(op: Mt5Operation, to: str, *, error: str | None = None) -> None:
    ensure_operation_move(op.status, to)
    op.status = to
    if error is not None:
        op.last_error = error


def _recount(session: Session, dispatch: Mt5Dispatch) -> dict[str, int]:
    """重算 dispatch 上的計數。

    直接從 operation 聚合而不是加減計數器：幾百筆的聚合不值得省，而計數器漂掉
    之後要查「到底哪個數字才對」會花掉遠超過的時間。

    聚合前一定要 flush：session 是 autoflush=False（見 tests/conftest.py 與
    app/db.py），_move 改的狀態還躺在記憶體裡，不 flush 的話這個 SELECT 會
    讀到改之前的值，算出來的計數與結算狀態全是錯的。
    """
    session.flush()
    counts = dict(
        session.execute(
            select(Mt5Operation.status, func.count())
            .where(Mt5Operation.dispatch_id == dispatch.id)
            .group_by(Mt5Operation.status)
        ).all()
    )
    dispatch.total_ops = sum(counts.values())
    dispatch.sent_ops = counts.get(SENT, 0)
    dispatch.failed_ops = counts.get(FAILED, 0)
    dispatch.in_doubt_ops = counts.get(IN_DOUBT, 0)
    return counts


def _get_dispatch(session: Session, dispatch_id: int) -> Mt5Dispatch:
    dispatch = session.get(Mt5Dispatch, dispatch_id)
    if dispatch is None:
        raise DispatchRejected(f"找不到批次 #{dispatch_id}。")
    return dispatch


def _get_operation(session: Session, operation_id: int) -> Mt5Operation:
    op = session.get(Mt5Operation, operation_id)
    if op is None:
        raise DispatchRejected(f"找不到指令 #{operation_id}。")
    return op

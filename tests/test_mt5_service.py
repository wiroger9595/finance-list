"""MT5 加減款的完整流程：建立 → 審核 → 推進 → 熔斷 → 對帳。

最重要的兩條在 test_lost_response_* ：模擬「MT5 那邊錢已經動了，但我們沒收到
回應」。這是唯一會真的讓客戶被付兩次的情境，其他測試壞掉頂多是功能不能用。
"""

from __future__ import annotations

import pytest
from sqlalchemy import func, select

from app.errors import is_unique_violation
from app.models import Mt5Dispatch, Mt5Operation
from app.money import to_micros
from app.mt5.client import BalanceResult, FakeMt5Client
from app.mt5.service import (
    DispatchRejected,
    DuplicateOperation,
    PlannedOperation,
    abandon_operation,
    advance_dispatch,
    create_dispatch,
    recover_orphans,
    reconcile_operation,
    retry_operation,
    review_dispatch,
)
from app.mt5.states import (
    APPROVED,
    D_ATTENTION,
    D_DONE,
    D_HALTED,
    EXCLUDED,
    FAILED,
    IN_DOUBT,
    SENDING,
    SENT,
)

ACTOR = "robert"


def planned(login: str, usd: str, *, kind: str = "rebate") -> PlannedOperation:
    return PlannedOperation(
        idem_key=f"2026-12:{login}:{kind}",
        mt5_login=login,
        amount_micros=to_micros(usd),
        kind=kind,
    )


def make_dispatch(session, logins_amounts) -> Mt5Dispatch:
    return create_dispatch(
        session,
        period="2026-12",
        planned=[planned(login, usd) for login, usd in logins_amounts],
        actor=ACTOR,
    )


def counts_by_status(session, dispatch_id) -> dict[str, int]:
    return dict(
        session.execute(
            select(Mt5Operation.status, func.count())
            .where(Mt5Operation.dispatch_id == dispatch_id)
            .group_by(Mt5Operation.status)
        ).all()
    )


def fake_with(logins_amounts, **kwargs) -> FakeMt5Client:
    return FakeMt5Client(balances={login: 0 for login, _ in logins_amounts}, **kwargs)


# ── 建立與防重 ───────────────────────────────────────────────────────
def test_create_dispatch(session):
    d = make_dispatch(session, [("100001", "12.34"), ("100002", "-5.00")])
    assert d.total_ops == 2
    assert [op.amount_micros for op in d.operations] == [12_340_000, -5_000_000]
    assert d.operations[0].reference == f"FL-{d.id}-{d.operations[0].id}"


def test_zero_amount_rejected(session):
    with pytest.raises(DispatchRejected, match="金額是 0"):
        make_dispatch(session, [("100001", "0")])


def test_duplicate_key_within_one_batch(session):
    with pytest.raises(DispatchRejected, match="重複的 idem_key"):
        make_dispatch(session, [("100001", "1.00"), ("100001", "2.00")])


def test_duplicate_key_across_batches(session):
    """重新匯入同一份 Eda 檔案不該能把同一筆返佣再送一次。"""
    make_dispatch(session, [("100001", "12.34")])
    with pytest.raises(DuplicateOperation) as exc:
        make_dispatch(session, [("100001", "12.34")])
    assert "2026-12:100001:rebate" in str(exc.value)


def test_db_index_blocks_duplicate_even_without_precheck(session):
    """繞過應用層預檢也要擋得住 —— 真正的防線是 DB index。"""
    d = make_dispatch(session, [("100001", "12.34")])
    session.add(
        Mt5Operation(
            dispatch_id=d.id,
            idem_key="2026-12:100001:rebate",
            mt5_login="100001",
            amount_micros=1,
            kind="rebate",
        )
    )
    with pytest.raises(Exception) as exc:
        session.flush()
    assert is_unique_violation(exc.value)
    session.rollback()


def test_excluded_releases_the_idem_slot(session):
    """審核剔除過的筆不佔名額，否則剔除一次就永遠不能再送。"""
    d = make_dispatch(session, [("100001", "12.34"), ("100002", "1.00")])
    review_dispatch(session, d.id, actor=ACTOR, exclude_ids=[d.operations[0].id])
    assert d.operations[0].status == EXCLUDED

    again = make_dispatch(session, [("100001", "12.34")])
    assert again.total_ops == 1


# ── 審核 ─────────────────────────────────────────────────────────────
def test_review_approves_and_excludes(session):
    d = make_dispatch(session, [("100001", "1.00"), ("100002", "2.00"), ("100003", "3.00")])
    review_dispatch(session, d.id, actor=ACTOR, exclude_ids=[d.operations[1].id])

    assert counts_by_status(session, d.id) == {APPROVED: 2, EXCLUDED: 1}
    assert d.reviewed_by == ACTOR


def test_review_rejects_excluding_everything(session):
    d = make_dispatch(session, [("100001", "1.00")])
    with pytest.raises(DispatchRejected, match="每一筆都被剔除"):
        review_dispatch(session, d.id, actor=ACTOR, exclude_ids=[op.id for op in d.operations])


def test_review_twice_rejected(session):
    d = make_dispatch(session, [("100001", "1.00")])
    review_dispatch(session, d.id, actor=ACTOR)
    with pytest.raises(DispatchRejected, match="已經審核過"):
        review_dispatch(session, d.id, actor=ACTOR)


def test_review_records_same_person_did_both(session):
    """匯入者與審核者可以是同一人，但稽核要看得出來。"""
    from app.models import AuditLog

    d = make_dispatch(session, [("100001", "1.00")])
    review_dispatch(session, d.id, actor=ACTOR)
    entry = session.scalar(
        select(AuditLog).where(AuditLog.action == "mt5.dispatch.review")
    )
    assert entry.detail["created_by"] == ACTOR and entry.actor == ACTOR


# ── 推進 ─────────────────────────────────────────────────────────────
def test_advance_sends_everything(session):
    pairs = [("100001", "12.34"), ("100002", "-5.00")]
    d = make_dispatch(session, pairs)
    review_dispatch(session, d.id, actor=ACTOR)
    client = fake_with(pairs)

    report = advance_dispatch(session, d.id, client, circuit_break_after=3)

    assert (report.sent, report.failed, report.in_doubt) == (2, 0, 0)
    assert d.status == D_DONE
    assert client.balances == {"100001": 12_340_000, "100002": -5_000_000}
    assert all(op.deal_ticket for op in d.operations)


def test_rejected_becomes_failed(session):
    pairs = [("100001", "1.00")]
    d = make_dispatch(session, pairs)
    review_dispatch(session, d.id, actor=ACTOR)

    report = advance_dispatch(
        session, d.id, fake_with(pairs, reject_logins={"100001"}), circuit_break_after=3
    )

    assert report.failed == 1
    assert d.operations[0].status == FAILED
    assert "群組不允許" in d.operations[0].last_error


def test_lost_response_becomes_in_doubt_not_failed(session):
    """送出後失去回應 → in_doubt。標成 failed 會導致重送，也就是付兩次。"""
    pairs = [("100001", "1.00")]
    d = make_dispatch(session, pairs)
    review_dispatch(session, d.id, actor=ACTOR)
    client = fake_with(pairs, lost_response_logins={"100001"})

    report = advance_dispatch(session, d.id, client, circuit_break_after=3)

    assert report.in_doubt == 1 and report.failed == 0
    assert d.operations[0].status == IN_DOUBT
    # MT5 那邊其實成交了 —— 這正是不能當失敗處理的原因
    assert client.balances["100001"] == 1_000_000


def test_in_doubt_cannot_be_retried_directly(session):
    pairs = [("100001", "1.00")]
    d = make_dispatch(session, pairs)
    review_dispatch(session, d.id, actor=ACTOR)
    advance_dispatch(
        session, d.id, fake_with(pairs, lost_response_logins={"100001"}), circuit_break_after=3
    )

    with pytest.raises(DispatchRejected, match="先對帳"):
        retry_operation(session, d.operations[0].id, actor=ACTOR)
    with pytest.raises(DispatchRejected, match="可能已經在 MT5 生效"):
        abandon_operation(session, d.operations[0].id, actor=ACTOR, reason="懶得查")


# ── 熔斷 ─────────────────────────────────────────────────────────────
def test_circuit_breaker_stops_and_leaves_rest_approved(session):
    pairs = [(f"10000{i}", "1.00") for i in range(1, 7)]
    d = make_dispatch(session, pairs)
    review_dispatch(session, d.id, actor=ACTOR)
    client = fake_with(pairs, reject_logins={login for login, _ in pairs})

    report = advance_dispatch(session, d.id, client, circuit_break_after=3)

    assert report.halted and report.failed == 3
    assert d.status == D_HALTED and "連續 3 筆" in d.halted_reason
    # 沒送的那幾筆必須原封不動留在 approved，不能被標成失敗
    assert counts_by_status(session, d.id) == {FAILED: 3, APPROVED: 3}


def test_success_resets_the_consecutive_counter(session):
    pairs = [(f"10000{i}", "1.00") for i in range(1, 6)]
    d = make_dispatch(session, pairs)
    review_dispatch(session, d.id, actor=ACTOR)
    # 失敗、失敗、成功、失敗、失敗 —— 中間成功過就不該熔斷
    client = fake_with(pairs, reject_logins={"100001", "100002", "100004", "100005"})

    report = advance_dispatch(session, d.id, client, circuit_break_after=3)

    assert not report.halted
    assert (report.sent, report.failed) == (1, 4)
    # 跑完了，但還留著 4 筆 failed —— 這不叫 done
    assert d.status == D_ATTENTION


def test_halted_dispatch_needs_explicit_resume(session):
    pairs = [(f"10000{i}", "1.00") for i in range(1, 7)]
    d = make_dispatch(session, pairs)
    review_dispatch(session, d.id, actor=ACTOR)
    rejecting = fake_with(pairs, reject_logins={login for login, _ in pairs})
    advance_dispatch(session, d.id, rejecting, circuit_break_after=3)

    with pytest.raises(DispatchRejected, match="已熔斷"):
        advance_dispatch(session, d.id, fake_with(pairs), circuit_break_after=3)

    report = advance_dispatch(session, d.id, fake_with(pairs), circuit_break_after=3, resume=True)
    assert report.sent == 3 and d.status == D_ATTENTION


def test_amount_mismatch_halts_immediately(session):
    """回讀金額對不上代表換算有問題，後面每一筆都可疑 —— 不等熔斷計數。"""

    class SkewedClient(FakeMt5Client):
        def post_balance(self, **kwargs):
            result = super().post_balance(**kwargs)
            return BalanceResult(result.deal_ticket, result.confirmed_amount_micros - 1)

    pairs = [("100001", "1.00"), ("100002", "2.00"), ("100003", "3.00")]
    d = make_dispatch(session, pairs)
    review_dispatch(session, d.id, actor=ACTOR)

    report = advance_dispatch(
        session, d.id, SkewedClient(balances={p[0]: 0 for p in pairs}), circuit_break_after=3
    )

    assert report.halted and "不符" in report.halted_reason
    # 已經成交的那筆是 sent 而不是 failed —— 標成 failed 會誘使有人重送
    assert d.operations[0].status == SENT
    assert d.operations[0].confirmed_amount_micros != d.operations[0].amount_micros
    assert counts_by_status(session, d.id) == {SENT: 1, APPROVED: 2}


# ── 重啟與對帳 ───────────────────────────────────────────────────────
def test_recover_orphans_goes_to_in_doubt(session):
    """卡在 sending 的孤兒一律進 in_doubt，絕不退回 approved。"""
    pairs = [("100001", "1.00")]
    d = make_dispatch(session, pairs)
    review_dispatch(session, d.id, actor=ACTOR)
    op = d.operations[0]
    op.status = SENDING  # 模擬程式死在送出當下
    session.commit()

    assert recover_orphans(session) == 1
    session.refresh(op)
    assert op.status == IN_DOUBT


def test_reconcile_finds_the_lost_deal(session):
    """錢已經動了但回應掉了 —— 對帳必須把它找回來標成 sent，而不是重送。"""
    pairs = [("100001", "12.34")]
    d = make_dispatch(session, pairs)
    review_dispatch(session, d.id, actor=ACTOR)
    client = fake_with(pairs, lost_response_logins={"100001"})
    advance_dispatch(session, d.id, client, circuit_break_after=3)
    op = d.operations[0]
    assert op.status == IN_DOUBT

    assert reconcile_operation(session, op.id, client, actor=ACTOR) == SENT
    session.refresh(op)
    assert op.deal_ticket and op.confirmed_amount_micros == 12_340_000
    # 全程只動過一次錢
    assert client.balances["100001"] == 12_340_000


def test_reconcile_releases_when_nothing_was_sent(session):
    """確認 MT5 真的沒收到，才敢放回 approved 重送。"""
    pairs = [("100001", "1.00")]
    d = make_dispatch(session, pairs)
    review_dispatch(session, d.id, actor=ACTOR)
    client = fake_with(pairs, dead_logins={"100001"})
    advance_dispatch(session, d.id, client, circuit_break_after=3)
    op = d.operations[0]

    assert reconcile_operation(session, op.id, client, actor=ACTOR) == APPROVED
    assert client.balances["100001"] == 0

    client.dead_logins.clear()
    report = advance_dispatch(session, d.id, client, circuit_break_after=3, resume=True)
    assert report.sent == 1 and client.balances["100001"] == 1_000_000


def test_reconcile_rejects_non_in_doubt(session):
    pairs = [("100001", "1.00")]
    d = make_dispatch(session, pairs)
    review_dispatch(session, d.id, actor=ACTOR)
    with pytest.raises(DispatchRejected, match="不是待對帳"):
        reconcile_operation(session, d.operations[0].id, fake_with(pairs), actor=ACTOR)


# ── 單筆人工處理 ─────────────────────────────────────────────────────
def test_retry_reuses_the_same_row_and_key(session):
    pairs = [("100001", "1.00")]
    d = make_dispatch(session, pairs)
    review_dispatch(session, d.id, actor=ACTOR)
    client = fake_with(pairs, reject_logins={"100001"})
    advance_dispatch(session, d.id, client, circuit_break_after=3)
    op = d.operations[0]
    key_before = op.idem_key

    retry_operation(session, op.id, actor=ACTOR)
    assert op.status == APPROVED and op.idem_key == key_before
    assert op.attempt_count == 1

    client.reject_logins.clear()
    advance_dispatch(session, d.id, client, circuit_break_after=3, resume=True)
    session.refresh(op)
    assert op.status == SENT and op.attempt_count == 2
    # 重送沒有產生第二列
    assert session.scalar(
        select(func.count()).select_from(Mt5Operation).where(Mt5Operation.dispatch_id == d.id)
    ) == 1


def test_dispatch_only_done_when_nothing_is_outstanding(session):
    """attention → done 只在最後一筆待辦被解決時發生。"""
    pairs = [("100001", "1.00"), ("100002", "2.00")]
    d = make_dispatch(session, pairs)
    review_dispatch(session, d.id, actor=ACTOR)
    client = fake_with(pairs, reject_logins={"100002"})
    advance_dispatch(session, d.id, client, circuit_break_after=3)
    assert d.status == D_ATTENTION

    abandon_operation(session, d.operations[1].id, actor=ACTOR, reason="帳號已關閉，不補了")
    assert d.status == D_DONE
    assert counts_by_status(session, d.id) == {SENT: 1, EXCLUDED: 1}

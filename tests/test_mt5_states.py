"""狀態機的合法與非法轉移。

這些測試存在的理由：動錢不可逆，整套設計的安全保證就只有「不該發生的轉移不准
發生」。非法轉移的測試比合法的更重要 —— 合法路徑壞掉會有人抱怨功能不能用，
非法路徑壞掉沒人會抱怨，錢就靜悄悄地付出去兩次。
"""

from __future__ import annotations

import pytest

from app.mt5 import states as S

LEGAL = [
    (S.PENDING_REVIEW, S.APPROVED),
    (S.PENDING_REVIEW, S.EXCLUDED),
    (S.APPROVED, S.SENDING),
    (S.APPROVED, S.EXCLUDED),
    (S.SENDING, S.SENT),
    (S.SENDING, S.FAILED),
    (S.SENDING, S.IN_DOUBT),
    (S.FAILED, S.APPROVED),
    (S.FAILED, S.EXCLUDED),
    (S.IN_DOUBT, S.SENT),
    (S.IN_DOUBT, S.APPROVED),
]

# 每一條都附上為什麼不准，免得有人日後覺得「加上去也沒差」
FORBIDDEN = [
    (S.SENT, S.APPROVED, "sent 沒有出口：MT5 不能 rollback，更正只能送反向沖銷"),
    (S.SENT, S.FAILED, "已經成交的不能改寫成失敗"),
    (S.SENT, S.EXCLUDED, "已經成交的不能被剔除掉"),
    (S.IN_DOUBT, S.FAILED, "疑慮未解除不等於失敗，標成 failed 就會被重送"),
    (S.IN_DOUBT, S.EXCLUDED, "不准用『放棄』把未解除的疑慮掃掉"),
    (S.IN_DOUBT, S.SENDING, "必須先對帳，不能直接再送一次"),
    (S.SENDING, S.APPROVED, "送出中不能退回待送 —— 那正是重複入帳的路徑"),
    (S.SENDING, S.EXCLUDED, "送出中不能剔除，結果還不知道"),
    (S.EXCLUDED, S.APPROVED, "剔除是終態，要再送請重新建立"),
    (S.PENDING_REVIEW, S.SENDING, "沒審核過不准送"),
    (S.PENDING_REVIEW, S.SENT, "沒審核過不准送"),
    (S.APPROVED, S.SENT, "一定要經過 sending 這道認領鎖"),
]


@pytest.mark.parametrize("frm,to", LEGAL)
def test_legal_moves_allowed(frm, to):
    assert S.can_operation_move(frm, to)
    S.ensure_operation_move(frm, to)  # 不該丟例外


@pytest.mark.parametrize("frm,to,why", FORBIDDEN)
def test_forbidden_moves_blocked(frm, to, why):
    assert not S.can_operation_move(frm, to), why
    with pytest.raises(S.IllegalTransition):
        S.ensure_operation_move(frm, to)


def test_legal_table_is_exhaustive():
    """LEGAL 必須涵蓋轉移表裡的每一條，否則漏測了也看不出來。"""
    from_table = {
        (frm, to) for frm, tos in S.OPERATION_TRANSITIONS.items() for to in tos
    }
    assert from_table == set(LEGAL)


def test_terminal_states_have_no_exit():
    for state in S.OPERATION_TERMINAL:
        assert S.OPERATION_TRANSITIONS[state] == frozenset()


def test_excluded_does_not_occupy_idem_key():
    """excluded 不佔冪等名額，其餘狀態都佔。

    必須跟 Mt5Operation.__table_args__ 那道 partial unique index 的 where
    條件（status != 'excluded'）一致，改一邊沒改另一邊就會開天窗。
    """
    assert S.EXCLUDED not in S.OCCUPIES_IDEM_KEY
    assert S.OCCUPIES_IDEM_KEY == set(S.OPERATION_TRANSITIONS) - {S.EXCLUDED}


def test_in_doubt_needs_reconcile():
    assert S.IN_DOUBT in S.NEEDS_RECONCILE


@pytest.mark.parametrize(
    "frm,to",
    [
        (S.D_PENDING_REVIEW, S.D_APPROVED),
        (S.D_APPROVED, S.D_RUNNING),
        (S.D_RUNNING, S.D_DONE),
        (S.D_RUNNING, S.D_HALTED),
        (S.D_RUNNING, S.D_ATTENTION),
        (S.D_HALTED, S.D_RUNNING),
        (S.D_ATTENTION, S.D_RUNNING),
        (S.D_ATTENTION, S.D_DONE),
    ],
)
def test_dispatch_legal_moves(frm, to):
    S.ensure_dispatch_move(frm, to)


@pytest.mark.parametrize(
    "frm,to",
    [
        (S.D_PENDING_REVIEW, S.D_RUNNING),  # 沒審核過不准跑
        (S.D_DONE, S.D_RUNNING),  # 跑完就是跑完
        (S.D_APPROVED, S.D_DONE),  # 一筆都沒送不算完成
        (S.D_HALTED, S.D_ATTENTION),  # 熔斷是黏的，不會自己降級成「要注意」
    ],
)
def test_dispatch_forbidden_moves(frm, to):
    with pytest.raises(S.IllegalTransition):
        S.ensure_dispatch_move(frm, to)

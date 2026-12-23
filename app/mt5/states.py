"""mt5_operation 與 mt5_dispatch 的狀態，以及它們之間合法的轉移。

狀態機獨立成一個模組，而不是把 if 散在 service 裡：動錢不可逆，整套設計真正
的安全保證就只有「不該發生的轉移不准發生」這一條，集中在一處才能用
table-driven 測試把每條合法與非法路徑都釘住。

最關鍵的規則在 IN_DOUBT。送出後失去回應代表「可能已經成功」，所以它只能往
SENT（對帳查到 deal）或 APPROVED（對帳確認沒進去）走，而且兩條路都必須由對帳
程序決定，service 不准自己猜。IN_DOUBT 也刻意沒有通往 EXCLUDED 的路 —— 疑慮
未解除的筆不該能被「放棄」掩蓋掉，它要一直留在畫面上刺眼。

SENT 沒有出口：MT5 的 balance operation 送出去就無法 rollback，要更正只能新增
一筆反向沖銷。資料庫把 SENT 改掉只會讓我們的帳跟 MT5 對不起來。
"""

from __future__ import annotations

# ── operation ────────────────────────────────────────────────────────
PENDING_REVIEW = "pending_review"
APPROVED = "approved"
EXCLUDED = "excluded"
SENDING = "sending"
SENT = "sent"
FAILED = "failed"
IN_DOUBT = "in_doubt"

OPERATION_TRANSITIONS: dict[str, frozenset[str]] = {
    PENDING_REVIEW: frozenset({APPROVED, EXCLUDED}),
    # 審核通過後、推進器還沒認領前仍可反悔（dispatch 被 halt 時會用到）
    APPROVED: frozenset({SENDING, EXCLUDED}),
    SENDING: frozenset({SENT, FAILED, IN_DOUBT}),
    FAILED: frozenset({APPROVED, EXCLUDED}),
    IN_DOUBT: frozenset({SENT, APPROVED}),
    SENT: frozenset(),
    EXCLUDED: frozenset(),
}

OPERATION_TERMINAL = frozenset({SENT, EXCLUDED})

# 這些狀態只能由對帳程序解除，service 的一般流程不准碰
NEEDS_RECONCILE = frozenset({IN_DOUBT})

# 佔用冪等名額的狀態。EXCLUDED 不佔，否則審核剔除過一次就永遠不能再送同一筆。
# 跟 DB 那道 partial unique index 的 where 條件必須一致。
OCCUPIES_IDEM_KEY = frozenset(OPERATION_TRANSITIONS) - {EXCLUDED}

# ── dispatch ─────────────────────────────────────────────────────────
D_PENDING_REVIEW = "pending_review"
D_APPROVED = "approved"
D_RUNNING = "running"
D_ATTENTION = "attention"
D_DONE = "done"
D_HALTED = "halted"

# ATTENTION 與 DONE 的差別是刻意的：推進器把待送的都跑完之後，若還留著 failed
# 或 in_doubt，這批就不叫「完成」。把它們一起叫 done，未解除的疑慮就會消失在
# 一個看起來沒事的狀態裡 —— 而 in_doubt 本來就該一直刺眼。
#
# DONE 是真終態：每一筆都 sent 或 excluded，沒有任何待辦。
DISPATCH_TRANSITIONS: dict[str, frozenset[str]] = {
    D_PENDING_REVIEW: frozenset({D_APPROVED}),
    D_APPROVED: frozenset({D_RUNNING}),
    D_RUNNING: frozenset({D_DONE, D_HALTED, D_ATTENTION}),
    # 熔斷後要人明確確認原因排除了才續跑，所以 HALTED 是黏的：底下的筆被處理掉
    # 也不會自己變回 ATTENTION
    D_HALTED: frozenset({D_RUNNING, D_DONE}),
    D_ATTENTION: frozenset({D_RUNNING, D_HALTED, D_DONE}),
    D_DONE: frozenset(),
}


class IllegalTransition(Exception):
    """不該發生的狀態轉移。這是程式的錯，不是使用者輸入的錯。"""

    def __init__(self, kind: str, frm: str, to: str) -> None:
        super().__init__(f"{kind} 不允許從 {frm} 轉成 {to}")
        self.kind = kind
        self.frm = frm
        self.to = to


def _check(table: dict[str, frozenset[str]], kind: str, frm: str, to: str) -> None:
    allowed = table.get(frm)
    if allowed is None:
        raise IllegalTransition(kind, frm, to)
    if to not in allowed:
        raise IllegalTransition(kind, frm, to)


def can_operation_move(frm: str, to: str) -> bool:
    return to in OPERATION_TRANSITIONS.get(frm, frozenset())


def ensure_operation_move(frm: str, to: str) -> None:
    _check(OPERATION_TRANSITIONS, "operation", frm, to)


def can_dispatch_move(frm: str, to: str) -> bool:
    return to in DISPATCH_TRANSITIONS.get(frm, frozenset())


def ensure_dispatch_move(frm: str, to: str) -> None:
    _check(DISPATCH_TRANSITIONS, "dispatch", frm, to)

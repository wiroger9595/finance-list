"""週報表產生器的網頁入口。

/periods 顯示的是「系統從總表算出來的這一期」，這裡負責把它算出來並存成快照。

產生分兩步（GET 看、POST 寫），跟匯出確認頁同一套理由：這一期可能已經匯出過，
重算會把那些列的金額改掉 —— 錢已經上傳 CRM 的話，悄悄改掉快照之後就再也
對不回去。所以差異要先給人看過。
"""

from __future__ import annotations

from datetime import date, timedelta
from typing import Annotated

from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import RedirectResponse

from app import weekly, weekly_reports
from app.audit import record_action
from app.auth import DbSession, require_perm
from app.models import User
from app.web import flash, render

router = APIRouter()


def _period(start_raw: str | None, end_raw: str | None) -> tuple[date, date] | None:
    """要算哪一段的（起日, 迄日）。

    起訖都照填的用，不再限制「最近幾期」也不再吸附成週六～週五 —— 合約最早的
    進場日是三年前，而補算、對帳時的區間不保證剛好是一週。只填起日就補成七天，
    那是預設的一期。
    """
    if not start_raw:
        return None
    try:
        start = date.fromisoformat(start_raw)
        end = date.fromisoformat(end_raw) if end_raw else None
    except ValueError:
        return None
    return start, end if end is not None and end >= start else start + timedelta(days=6)


def _preview(session, start: date, end: date):
    """算一次但不寫。預覽與實際寫入共用它，畫面看到的就是會寫進去的。"""
    report = weekly.generate(
        weekly_reports.source_rows(session), period_start=start, period_end=end
    )
    collision = weekly_reports.collisions(session, period_start=start, period_end=end)
    changes = weekly_reports.changes(
        session, report,
        exported_ids=weekly_reports.exported_payout_ids(session, start),
    )
    return report, collision, changes


@router.get("/periods/generate")
async def preview_generate(
    request: Request,
    session: DbSession,
    user: Annotated[User, Depends(require_perm("weekly.generate"))],
    period: str = "",
    period_end: str = "",
):
    chosen = _period(period, period_end)
    if chosen is None:
        flash(request, "請先選一個期間。", "error")
        return RedirectResponse("/periods", status_code=303)

    start, end = chosen
    report, collision, changes = _preview(session, start, end)
    existing = weekly_reports.latest(session, start)
    return render(request, "data/weekly_generate.html", {
        "user": user,
        "period_start": start, "period_end": end,
        "report": report,
        "collision": collision,
        "changes": changes,
        # 已匯出又要被改掉的列單獨數一次 —— 那是這一頁唯一真正危險的數字
        "risky": [change for change in changes if change.exported],
        "existing": existing,
        "blocked": report.blocked[:20],
        "subtotal": sum(line.subtotal for line in report.lines),
    })


@router.post("/periods/generate")
async def run_generate(
    request: Request,
    session: DbSession,
    user: Annotated[User, Depends(require_perm("weekly.generate"))],
    period: Annotated[str, Form()] = "",
    period_end: Annotated[str, Form()] = "",
    expected_lines: Annotated[int | None, Form()] = None,
):
    chosen = _period(period, period_end)
    if chosen is None:
        flash(request, "請先選一個期間。", "error")
        return RedirectResponse("/periods", status_code=303)

    start, end = chosen
    report, collision, _ = _preview(session, start, end)

    # 看過的那一批跟現在要寫的不是同一批（中間有人完成了一次匯入）就停下來。
    # 與匯出的 _changed_since_preview 同一個理由，只是這裡改的是之後要發的錢
    if expected_lines is not None and expected_lines != len(report.lines):
        flash(
            request,
            f"資料在你確認之前變了（確認頁是 {expected_lines} 列，現在是 "
            f"{len(report.lines)} 列），已取消產生，請重新核對。",
            "error",
        )
        return RedirectResponse(
            f"/periods/generate?period={start}&period_end={end}", status_code=303
        )

    record = weekly_reports.save(session, report, actor=user.username, collision=collision)
    record_action(
        session,
        actor=user.username,
        action="weekly.generate",
        object_type="weekly_report",
        object_id=f"{start}~{end}",
        detail={
            "rule_version": report.rule_version,
            "lines": len(report.lines),
            "blocked": len(report.blocked),
            "collision_rows": collision.merged_rows,
        },
    )
    session.commit()

    flash(request, f"{start} ～ {end} 已產生 {len(report.lines)} 列。", "info")
    if report.blocked:
        flash(request, f"另有 {len(report.blocked)} 列算不出來，已擋住不發。", "error")
    if collision.merged_rows:
        flash(
            request,
            f"總表有 {collision.merged_rows} 列因為「買入帳號＋進場日」撞號被合併，"
            "這一期的金額是不完整的。",
            "error",
        )
    return RedirectResponse(f"/periods?period={start}&period_end={end}", status_code=303)

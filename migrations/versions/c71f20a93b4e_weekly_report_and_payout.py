"""週報表產生器的快照：weekly_report 與 weekly_payout

第②段（週報表產生器）的資料表。純新增，不動既有任何一張表 ——
bonus_period 那條線（Eda 的週表工作表匯進來的）原封不動留著當對帳基準。

weekly_payout.id 必須穩定：export_line.source_id 是整數，「這筆錢出過沒」
靠它問。所以重算是 upsert 同一列，不是刪掉重建一批 —— 唯一約束
(contract_id, period_start) 就是這件事的保證。

Revision ID: c71f20a93b4e
Revises: 8cca9d8b7462
Create Date: 2026-12-29 12:00:00.000000
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = 'c71f20a93b4e'
down_revision: Union[str, None] = '8cca9d8b7462'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "weekly_report",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("period_start", sa.Date(), nullable=False),
        sa.Column("period_end", sa.Date(), nullable=False),
        sa.Column("rule_version", sa.String(length=16), nullable=False),
        sa.Column("generated_at", sa.DateTime(), nullable=False),
        sa.Column("generated_by", sa.String(length=64), nullable=False),
        sa.Column("line_count", sa.Integer(), nullable=False),
        sa.Column("blocked_count", sa.Integer(), nullable=False),
        sa.Column("subtotal_twd", sa.BigInteger(), nullable=False),
        sa.Column("collision_contracts", sa.Integer(), nullable=False),
        sa.Column("collision_note", sa.Text(), nullable=True),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_weekly_report_period_start", "weekly_report", ["period_start"])

    op.create_table(
        "weekly_payout",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("contract_id", sa.Integer(), nullable=False),
        sa.Column("period_start", sa.Date(), nullable=False),
        sa.Column("period_end", sa.Date(), nullable=False),
        sa.Column("section", sa.String(length=16), nullable=False),
        sa.Column("payout_date", sa.Date(), nullable=False),
        sa.Column("bonus", sa.BigInteger(), nullable=True),
        sa.Column("bonus_3pct", sa.BigInteger(), nullable=True),
        sa.Column("bonus_3pct_third", sa.BigInteger(), nullable=True),
        sa.Column("entry_cost", sa.BigInteger(), nullable=True),
        sa.Column("subtotal", sa.BigInteger(), nullable=False),
        sa.Column("mt_debit", sa.BigInteger(), nullable=True),
        sa.Column("used_fx_rate", sa.String(length=32), nullable=False),
        sa.Column("used_rate_coefficient", sa.String(length=32), nullable=True),
        sa.Column("report_id", sa.Integer(), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
        sa.Column("export_code", sa.String(length=32), nullable=True),
        sa.Column("export_file_name", sa.String(length=128), nullable=True),
        sa.ForeignKeyConstraint(["contract_id"], ["contract.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["report_id"], ["weekly_report.id"]),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("contract_id", "period_start", name="uq_weekly_payout"),
    )
    op.create_index("ix_weekly_payout_contract_id", "weekly_payout", ["contract_id"])
    op.create_index("ix_weekly_payout_period_start", "weekly_payout", ["period_start"])
    op.create_index("ix_weekly_payout_section", "weekly_payout", ["section"])
    op.create_index("ix_weekly_payout_payout_date", "weekly_payout", ["payout_date"])
    op.create_index("ix_weekly_payout_export_code", "weekly_payout", ["export_code"])
    op.create_index("ix_weekly_payout_export_file_name", "weekly_payout", ["export_file_name"])


def downgrade() -> None:
    # 純新增的兩張表，往回走就是整個拿掉。這一段沒有「資料回不來」的顧慮：
    # 快照是算出來的，重跑產生器就有了
    op.drop_table("weekly_payout")
    op.drop_table("weekly_report")

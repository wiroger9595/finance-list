"""contract and bonus period

對應 docs/superpowers/specs/2026-12-23-合約身分與期間-design.md 的 §1、§2、§6。

手寫而非 autogenerate：MT5 的 model 已在 models.py，但它的 migration 刻意
還沒套用（migrations/pending/），autogenerate 會把那兩張表一併寫進來。

Revision ID: c3f81a62d90e
Revises: a1c7f3e9b204
Create Date: 2026-12-23
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = 'c3f81a62d90e'
down_revision: Union[str, None] = 'a1c7f3e9b204'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        'contract',
        sa.Column('id', sa.Integer(), nullable=False),
        sa.Column('buy_account', sa.String(length=64), nullable=False),
        sa.Column('trade_date', sa.Date(), nullable=False),
        sa.Column('sell_account', sa.String(length=64), nullable=True),
        sa.Column('client_name', sa.String(length=128), nullable=True),
        sa.Column('amount_usd', sa.BigInteger(), nullable=True),
        sa.Column('bonus_day', sa.String(length=64), nullable=True),
        sa.Column('fx_rate', sa.String(length=32), nullable=True),
        sa.Column('first_seen_batch_id', sa.Integer(), nullable=True),
        sa.Column('last_seen_batch_id', sa.Integer(), nullable=True),
        sa.Column('created_at', sa.DateTime(), nullable=False),
        sa.Column('updated_at', sa.DateTime(), nullable=False),
        sa.ForeignKeyConstraint(['first_seen_batch_id'], ['import_batch.id']),
        sa.ForeignKeyConstraint(['last_seen_batch_id'], ['import_batch.id']),
        sa.PrimaryKeyConstraint('id'),
        sa.UniqueConstraint('buy_account', 'trade_date', name='uq_contract_identity'),
    )
    op.create_index('ix_contract_buy_account', 'contract', ['buy_account'])
    op.create_index('ix_contract_trade_date', 'contract', ['trade_date'])

    op.create_table(
        'bonus_period',
        sa.Column('id', sa.Integer(), nullable=False),
        sa.Column('contract_id', sa.Integer(), nullable=False),
        sa.Column('period_start', sa.Date(), nullable=False),
        sa.Column('period_end', sa.Date(), nullable=False),
        sa.Column('bonus', sa.BigInteger(), nullable=True),
        sa.Column('bonus_7day', sa.BigInteger(), nullable=True),
        sa.Column('bonus_3pct', sa.BigInteger(), nullable=True),
        sa.Column('entry_cost', sa.BigInteger(), nullable=True),
        sa.Column('subtotal', sa.BigInteger(), nullable=True),
        sa.Column('mt_debit', sa.BigInteger(), nullable=True),
        sa.Column('batch_id', sa.Integer(), nullable=False),
        sa.Column('created_at', sa.DateTime(), nullable=False),
        sa.ForeignKeyConstraint(['contract_id'], ['contract.id'], ondelete='CASCADE'),
        sa.ForeignKeyConstraint(['batch_id'], ['import_batch.id']),
        sa.PrimaryKeyConstraint('id'),
        sa.UniqueConstraint('contract_id', 'period_start', name='uq_period_contract'),
    )
    op.create_index('ix_bonus_period_contract_id', 'bonus_period', ['contract_id'])
    op.create_index('ix_bonus_period_period_start', 'bonus_period', ['period_start'])

    with op.batch_alter_table('source_profile') as batch_op:
        batch_op.add_column(
            sa.Column('record_kind', sa.String(length=16), nullable=False,
                      server_default='contract')
        )
    with op.batch_alter_table('import_batch') as batch_op:
        batch_op.add_column(sa.Column('period_start', sa.Date(), nullable=True))
        batch_op.add_column(sa.Column('period_end', sa.Date(), nullable=True))

    # 現有兩個 profile 的性質：總表每列是合約，週表每列是某期的發放
    op.execute("UPDATE source_profile SET record_kind = 'bonus_period' WHERE code = 'w-weekly'")
    op.execute("UPDATE source_profile SET record_kind = 'contract' WHERE code = 'w-master'")


def downgrade() -> None:
    with op.batch_alter_table('import_batch') as batch_op:
        batch_op.drop_column('period_end')
        batch_op.drop_column('period_start')
    with op.batch_alter_table('source_profile') as batch_op:
        batch_op.drop_column('record_kind')
    op.drop_table('bonus_period')
    op.drop_table('contract')

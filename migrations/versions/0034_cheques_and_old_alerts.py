"""Cheque register, and alerts that were already there at the first check

- cheques: received and given. A cheque is not money until it clears: clearing it makes the
  ordinary deposit, repayment or expense, and `entry_kind`/`entry_id` say which one.
- alert_start: one row, written by the first alert check. What that check finds is marked
  `from_start`: old gaps to clear in time, not something new going wrong.

Revision ID: 0034
Revises: 0033
Create Date: 2026-12-31
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "0034"
down_revision: str | None = "0033"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute(
        """
        CREATE TABLE cheques (
            id              UUID PRIMARY KEY DEFAULT gen_random_uuid(),
            direction       TEXT NOT NULL CHECK (direction IN ('received','given')),
            cheque_no       TEXT NOT NULL CHECK (cheque_no ~ '^[0-9]{6}$'),
            cheque_date     DATE NOT NULL,
            entry_date      DATE NOT NULL,
            amount          NUMERIC(12,2) NOT NULL CHECK (amount > 0),
            customer_id     UUID REFERENCES customers(id),
            person_id       UUID REFERENCES people(id),
            vendor_id       UUID REFERENCES vendors(id),
            expense_item_id UUID REFERENCES expense_items(id),
            drawn_on        TEXT,
            bank_account_id UUID REFERENCES bank_accounts(id),
            note            TEXT,
            status          TEXT NOT NULL DEFAULT 'pending'
                CHECK (status IN ('pending','deposited','cleared','bounced','cancelled')),
            deposited_on    DATE,
            settled_on      DATE,
            reason          TEXT,
            entry_kind      TEXT CHECK (entry_kind IN ('transfer','customer_balance','expense')),
            entry_id        UUID UNIQUE,
            created_by      UUID NOT NULL REFERENCES users(id),
            created_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
            CHECK (num_nonnulls(customer_id, person_id, vendor_id, expense_item_id) = 1),
            CHECK (CASE direction
                WHEN 'received' THEN drawn_on IS NOT NULL
                    AND vendor_id IS NULL AND expense_item_id IS NULL
                ELSE bank_account_id IS NOT NULL AND customer_id IS NULL
                    AND status <> 'deposited' END),
            CHECK ((status = 'cleared') = (entry_id IS NOT NULL)),
            CHECK ((entry_id IS NULL) = (entry_kind IS NULL)),
            CHECK (status NOT IN ('deposited','cleared') OR bank_account_id IS NOT NULL)
        )
        """
    )
    op.execute("CREATE INDEX idx_cheques_status ON cheques(status, cheque_date)")
    op.execute(
        "CREATE UNIQUE INDEX uq_cheques_received ON cheques(lower(drawn_on), cheque_no, "
        "COALESCE(customer_id, person_id)) "
        "WHERE direction = 'received' AND status <> 'cancelled'"
    )
    op.execute(
        "CREATE UNIQUE INDEX uq_cheques_given ON cheques(bank_account_id, cheque_no) "
        "WHERE direction = 'given' AND status <> 'cancelled'"
    )
    op.execute("ALTER TABLE alerts ADD COLUMN from_start BOOLEAN NOT NULL DEFAULT FALSE")
    op.execute(
        """
        CREATE TABLE alert_start (
            only_one   BOOLEAN PRIMARY KEY DEFAULT TRUE CHECK (only_one),
            checked_at TIMESTAMPTZ NOT NULL DEFAULT now()
        )
        """
    )
    # Where alerts already ran, the first check is behind us.
    op.execute("INSERT INTO alert_start (only_one) SELECT TRUE FROM alerts LIMIT 1")


def downgrade() -> None:
    op.execute("DROP TABLE alert_start")
    op.execute("ALTER TABLE alerts DROP COLUMN from_start")
    op.execute("DROP TABLE cheques")

"""Starting cash, owner's money in and out, other income, staff advances and salaries

- staff: everyone who is paid, with or without a login.
- money_movements: money that is not a sale, expense or deposit. It moves the cashier box or
  one bank account; `money_flow` (a view) is the one place that says by how much.

Revision ID: 0032
Revises: 0031
Create Date: 2026-12-30
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "0032"
down_revision: str | None = "0031"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_ACCOUNTS = (
    ("1330", "Advances to staff", "asset"),
    ("3100", "Owner''s money put in", "equity"),
    ("3200", "Owner''s drawings", "equity"),
    ("4900", "Other income", "income"),
    ("6100", "Salaries", "expense"),
)


def upgrade() -> None:
    op.execute(
        """
        CREATE TABLE staff (
            id             UUID PRIMARY KEY DEFAULT gen_random_uuid(),
            name           TEXT NOT NULL,
            monthly_salary NUMERIC(12,2) CHECK (monthly_salary >= 0),
            is_active      BOOLEAN NOT NULL DEFAULT TRUE,
            created_at     TIMESTAMPTZ NOT NULL DEFAULT now()
        )
        """
    )
    op.execute("CREATE UNIQUE INDEX uq_staff_name ON staff (lower(name))")
    op.execute(
        """
        CREATE TABLE money_movements (
            id              UUID PRIMARY KEY DEFAULT gen_random_uuid(),
            business_date   DATE NOT NULL,
            kind            TEXT NOT NULL CHECK (kind IN
                ('opening_cash','owner_in','owner_out','other_income','advance','advance_back','salary')),
            amount          NUMERIC(12,2) NOT NULL CHECK (amount > 0),
            advance_cut     NUMERIC(12,2) NOT NULL DEFAULT 0,
            method          TEXT NOT NULL CHECK (method IN ('cash','digital')),
            bank_account_id UUID REFERENCES bank_accounts(id),
            staff_id        UUID REFERENCES staff(id),
            note            TEXT,
            created_by      UUID NOT NULL REFERENCES users(id),
            created_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
            CHECK (bank_account_id IS NULL OR (method = 'digital' AND kind <> 'opening_cash')),
            CHECK ((staff_id IS NOT NULL) = (kind IN ('advance','advance_back','salary'))),
            CHECK (advance_cut >= 0 AND advance_cut <= amount),
            CHECK (advance_cut = 0 OR kind = 'salary')
        )
        """
    )
    op.execute("CREATE INDEX idx_money_movements_date ON money_movements(business_date)")
    op.execute("CREATE INDEX idx_money_movements_staff ON money_movements(staff_id)")
    # The box had one starting amount of notes and one of UPI.
    op.execute(
        "CREATE UNIQUE INDEX uq_opening_cash ON money_movements(method) "
        "WHERE kind = 'opening_cash'"
    )
    op.execute(
        """
        CREATE VIEW money_flow AS
        SELECT id, business_date, method, bank_account_id,
               CASE WHEN kind IN ('opening_cash','owner_in','other_income','advance_back')
                    THEN amount
                    ELSE -(amount - advance_cut) END AS delta
        FROM money_movements
        """
    )
    for code, name, kind in _ACCOUNTS:
        op.execute(
            f"INSERT INTO ledger_accounts VALUES ('{code}', '{name}', '{kind}') "
            "ON CONFLICT DO NOTHING"
        )
    op.execute(
        "CREATE TRIGGER money_movements_ledger AFTER INSERT OR UPDATE OR DELETE "
        "ON money_movements FOR EACH ROW EXECUTE FUNCTION ledger_touch()"
    )


def downgrade() -> None:
    # Journal entries are kept for ever, so accounts already used cannot be dropped with them.
    op.execute("DROP VIEW money_flow")
    op.execute("DROP TABLE money_movements")
    op.execute("DROP TABLE staff")
    op.execute(
        "DELETE FROM ledger_accounts WHERE code IN ('1330','3100','3200','4900','6100') "
        "AND code NOT IN (SELECT account_code FROM journal_lines)"
    )

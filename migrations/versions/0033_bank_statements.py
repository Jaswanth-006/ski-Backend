"""Bank statements and what each line was matched to

- bank_statement_lines: what the bank says happened. `line_key` stops the same line coming in
  twice when two statements overlap.
- bank_matches: a set of bank lines and a set of the app's own entries with the same total
  (one to one, or a day's UPI against one credit). An entry is matched once per account.

Revision ID: 0033
Revises: 0032
Create Date: 2026-12-30
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "0033"
down_revision: str | None = "0032"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute(
        """
        CREATE TABLE bank_statements (
            id              UUID PRIMARY KEY DEFAULT gen_random_uuid(),
            bank_account_id UUID NOT NULL REFERENCES bank_accounts(id),
            file_name       TEXT NOT NULL,
            start_date      DATE NOT NULL,
            end_date        DATE NOT NULL,
            closing_balance NUMERIC(14,2),
            uploaded_by     UUID REFERENCES users(id) ON DELETE SET NULL,
            uploaded_at     TIMESTAMPTZ NOT NULL DEFAULT now(),
            CHECK (end_date >= start_date)
        )
        """
    )
    op.execute("CREATE INDEX idx_bank_statements_account ON bank_statements(bank_account_id)")
    op.execute(
        """
        CREATE TABLE bank_matches (
            id              UUID PRIMARY KEY DEFAULT gen_random_uuid(),
            bank_account_id UUID NOT NULL REFERENCES bank_accounts(id),
            matched_by      UUID REFERENCES users(id) ON DELETE SET NULL,
            is_auto         BOOLEAN NOT NULL,
            matched_at      TIMESTAMPTZ NOT NULL DEFAULT now()
        )
        """
    )
    op.execute("CREATE INDEX idx_bank_matches_account ON bank_matches(bank_account_id)")
    op.execute(
        """
        CREATE TABLE bank_statement_lines (
            id              UUID PRIMARY KEY DEFAULT gen_random_uuid(),
            statement_id    UUID NOT NULL REFERENCES bank_statements(id) ON DELETE CASCADE,
            bank_account_id UUID NOT NULL REFERENCES bank_accounts(id),
            position        INT NOT NULL,
            txn_date        DATE NOT NULL,
            description     TEXT NOT NULL,
            reference       TEXT,
            amount          NUMERIC(14,2) NOT NULL CHECK (amount <> 0),
            balance         NUMERIC(14,2),
            line_key        TEXT NOT NULL,
            match_id        UUID REFERENCES bank_matches(id) ON DELETE SET NULL,
            by_hand_only    BOOLEAN NOT NULL DEFAULT FALSE,
            UNIQUE (bank_account_id, line_key)
        )
        """
    )
    op.execute("CREATE INDEX idx_statement_lines_statement ON bank_statement_lines(statement_id)")
    op.execute("CREATE INDEX idx_statement_lines_match ON bank_statement_lines(match_id)")
    op.execute(
        """
        CREATE TABLE bank_match_entries (
            match_id        UUID NOT NULL REFERENCES bank_matches(id) ON DELETE CASCADE,
            bank_account_id UUID NOT NULL REFERENCES bank_accounts(id),
            entry_id        UUID NOT NULL,
            PRIMARY KEY (bank_account_id, entry_id)
        )
        """
    )
    op.execute("CREATE INDEX idx_match_entries_match ON bank_match_entries(match_id)")


def downgrade() -> None:
    for table in ("bank_match_entries", "bank_statement_lines", "bank_matches", "bank_statements"):
        op.execute(f"DROP TABLE {table}")

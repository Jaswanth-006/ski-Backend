"""Find a sale's lines, payments and notes without reading the whole table

A simulated month of 7,600 sales took ten seconds to open: PostgreSQL does not index a foreign
key by itself, so each sale searched every line ever sold.

Revision ID: 0035
Revises: 0034
Create Date: 2026-12-31
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "0035"
down_revision: str | None = "0034"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_INDEXES = (
    ("idx_sale_lines_sale", "sale_lines (sale_id)"),
    ("idx_cash_ledger_sale", "cash_ledger (sale_id)"),
    ("idx_cash_denominations_sale", "cash_denominations (sale_id)"),
    ("idx_bank_match_entries_match", "bank_match_entries (match_id)"),
    ("idx_bank_statement_lines_match", "bank_statement_lines (match_id)"),
    # The lowest stock any day reaches is worked out for every item of every sale.
    (
        "idx_stock_ledger_item_day",
        "stock_ledger (cylinder_type_id, condition, business_date) INCLUDE (delta)",
    ),
)


def upgrade() -> None:
    for name, columns in _INDEXES:
        op.execute(f"CREATE INDEX {name} ON {columns}")


def downgrade() -> None:
    for name, _ in _INDEXES:
        op.execute(f"DROP INDEX {name}")

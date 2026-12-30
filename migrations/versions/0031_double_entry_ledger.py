"""Double-entry ledger, cash counts, alerts, and expenses paid from a bank account

- ledger_accounts / journal_entries / journal_lines: every money or stock-value event as a
  balanced journal entry. Append-only (a trigger refuses UPDATE and DELETE); a change is a
  reversal plus a new entry. A deferred trigger refuses a transaction whose entry does not
  balance.
- ledger_queue: triggers on the source tables note what changed; the app posts those sources
  before it commits (services/ledger). Anything left in the queue was changed outside the app
  and is posted at the next save or alert check. Existing records are queued here.
- expenses.bank_account_id: a digital expense paid straight from a bank account.
- stock_ledger.unit_cost: what one opening-stock item cost.
- cash_counts: notes counted when a day is closed.
- alerts: problems found by the checks (services/alerts).

Revision ID: 0031
Revises: 0030
Create Date: 2026-12-30
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "0031"
down_revision: str | None = "0030"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_ACCOUNTS = (
    ("1000", "Cash in cashier box", "asset"),
    ("1010", "UPI in cashier box", "asset"),
    ("1100", "Bank accounts", "asset"),
    ("1200", "Money with vendors", "asset"),
    ("1290", "Online payments - vendor not picked", "asset"),
    ("1300", "Delivery boys owe us", "asset"),
    ("1310", "Customers owe us", "asset"),
    ("1320", "Debtors owe us", "asset"),
    ("1400", "Stock in hand", "asset"),
    ("1999", "Unexplained difference", "asset"),
    ("2000", "Creditors - we owe", "liability"),
    ("2100", "Stock received, cost not entered", "liability"),
    ("3000", "Opening balances", "equity"),
    ("3900", "Dues added by hand", "equity"),
    ("4000", "Cylinder sales", "income"),
    ("4010", "Delivery extra charge", "income"),
    ("5000", "Cost of cylinders sold", "expense"),
    ("5100", "Damaged or lost stock", "expense"),
    ("5200", "Stock count corrections", "expense"),
    ("6000", "Expenses", "expense"),
)

_FUNCTIONS = """
CREATE FUNCTION journal_is_append_only() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    RAISE EXCEPTION 'journal entries cannot be changed or deleted; post a reversal';
END $$;

CREATE FUNCTION journal_must_balance() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE d numeric; c numeric; n int;
BEGIN
    SELECT COALESCE(SUM(debit), 0), COALESCE(SUM(credit), 0), COUNT(*) INTO d, c, n
    FROM journal_lines WHERE entry_id = NEW.id;
    IF n < 2 OR d <> c THEN
        RAISE EXCEPTION 'journal entry % does not balance: debit % credit %', NEW.id, d, c;
    END IF;
    RETURN NULL;
END $$;

-- A line added later to an entry of an earlier transaction would escape the check above.
CREATE FUNCTION journal_line_same_txn() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM journal_entries WHERE id = NEW.entry_id AND posted_at = now())
    THEN
        RAISE EXCEPTION 'journal entry % is already posted', NEW.entry_id;
    END IF;
    RETURN NEW;
END $$;

CREATE FUNCTION ledger_enqueue(kind text, ref text) RETURNS void LANGUAGE sql AS
$$ INSERT INTO ledger_queue (source_kind, source_id) VALUES (kind, ref) $$;

CREATE FUNCTION ledger_touch() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE r jsonb;
BEGIN
    -- Both sides of an update: an entry can move from one sale / date to another.
    FOR r IN SELECT x FROM (VALUES
        (CASE WHEN TG_OP <> 'INSERT' THEN to_jsonb(OLD) END),
        (CASE WHEN TG_OP <> 'DELETE' THEN to_jsonb(NEW) END)) v(x) WHERE x IS NOT NULL
    LOOP
        IF TG_TABLE_NAME = 'sales' THEN
            PERFORM ledger_enqueue('sale', r->>'id');
        ELSIF TG_TABLE_NAME IN ('sale_lines', 'cash_ledger') THEN
            IF r->>'sale_id' IS NOT NULL THEN
                PERFORM ledger_enqueue('sale', r->>'sale_id');
            END IF;
        ELSIF TG_TABLE_NAME = 'stock_ledger' THEN
            PERFORM ledger_enqueue('stock', r->>'business_date');
        ELSIF TG_TABLE_NAME = 'prices' THEN
            PERFORM ledger_enqueue('stock', r->>'effective_date');
        ELSIF TG_TABLE_NAME IN ('bank_accounts', 'vendors', 'people') THEN
            PERFORM ledger_enqueue('opening', TG_TABLE_NAME || ':' || (r->>'id'));
        ELSE
            -- expenses, transfers, delivery_balances, customer_balances
            IF r->>'sale_id' IS NOT NULL THEN
                PERFORM ledger_enqueue('sale', r->>'sale_id');
            END IF;
            PERFORM ledger_enqueue(rtrim(TG_TABLE_NAME, 's'), r->>'id');
            IF r->>'stock_entry_id' IS NOT NULL THEN
                PERFORM ledger_enqueue('stock', r->>'business_date');
            END IF;
        END IF;
    END LOOP;
    RETURN NULL;
END $$;
"""

_SOURCES = (
    "sales",
    "sale_lines",
    "cash_ledger",
    "expenses",
    "transfers",
    "delivery_balances",
    "customer_balances",
    "stock_ledger",
    "prices",
    "bank_accounts",
    "vendors",
    "people",
)

_QUEUE_EXISTING = """
INSERT INTO ledger_queue (source_kind, source_id)
SELECT 'opening', 'bank_accounts:' || id FROM bank_accounts
UNION ALL SELECT 'opening', 'vendors:' || id FROM vendors
UNION ALL SELECT 'opening', 'people:' || id FROM people
UNION ALL SELECT 'sale', id::text FROM sales
UNION ALL SELECT 'expense', id::text FROM expenses
UNION ALL SELECT 'transfer', id::text FROM transfers
UNION ALL SELECT 'delivery_balance', id::text FROM delivery_balances
UNION ALL SELECT 'customer_balance', id::text FROM customer_balances
UNION ALL SELECT 'stock', MIN(business_date)::text FROM stock_ledger HAVING COUNT(*) > 0
"""


def _statements(sql: str) -> list[str]:
    """asyncpg takes one statement at a time; the functions are separated by blank lines."""
    return [s for s in sql.strip().split("\n\n") if s.strip()]


def upgrade() -> None:
    op.execute("ALTER TABLE expenses ADD COLUMN bank_account_id UUID REFERENCES bank_accounts(id)")
    op.execute(
        "ALTER TABLE expenses ADD CONSTRAINT ck_expenses_bank "
        "CHECK (bank_account_id IS NULL OR (method = 'digital' AND sale_id IS NULL))"
    )
    op.execute("ALTER TABLE stock_ledger ADD COLUMN unit_cost NUMERIC(12,2) CHECK (unit_cost >= 0)")
    op.execute(
        """
        CREATE TABLE ledger_accounts (
            code TEXT PRIMARY KEY,
            name TEXT NOT NULL UNIQUE,
            type TEXT NOT NULL
                CHECK (type IN ('asset','liability','equity','income','expense'))
        )
        """
    )
    for code, name, kind in _ACCOUNTS:
        op.execute(f"INSERT INTO ledger_accounts VALUES ('{code}', '{name}', '{kind}')")
    op.execute(
        """
        CREATE TABLE journal_entries (
            id          BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
            entry_date  DATE NOT NULL,
            source_kind TEXT NOT NULL,
            source_id   TEXT NOT NULL,
            narration   TEXT NOT NULL,
            reverses_id BIGINT UNIQUE REFERENCES journal_entries(id),
            posted_at   TIMESTAMPTZ NOT NULL DEFAULT now()
        )
        """
    )
    op.execute("CREATE INDEX idx_journal_source ON journal_entries(source_kind, source_id)")
    op.execute("CREATE INDEX idx_journal_date ON journal_entries(entry_date)")
    op.execute(
        """
        CREATE TABLE journal_lines (
            id           BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
            entry_id     BIGINT NOT NULL REFERENCES journal_entries(id),
            account_code TEXT NOT NULL REFERENCES ledger_accounts(code),
            party_id     UUID,
            debit        NUMERIC(14,2) NOT NULL DEFAULT 0 CHECK (debit >= 0),
            credit       NUMERIC(14,2) NOT NULL DEFAULT 0 CHECK (credit >= 0),
            CHECK ((debit > 0) <> (credit > 0))
        )
        """
    )
    op.execute("CREATE INDEX idx_journal_lines_entry ON journal_lines(entry_id)")
    op.execute("CREATE INDEX idx_journal_lines_account ON journal_lines(account_code, party_id)")
    op.execute(
        """
        CREATE TABLE ledger_queue (
            id          BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
            source_kind TEXT NOT NULL,
            source_id   TEXT NOT NULL,
            queued_at   TIMESTAMPTZ NOT NULL DEFAULT now()
        )
        """
    )
    op.execute(
        """
        CREATE TABLE cash_counts (
            business_date DATE PRIMARY KEY,
            counted       NUMERIC(14,2) NOT NULL CHECK (counted >= 0),
            expected      NUMERIC(14,2) NOT NULL,
            note          TEXT,
            counted_by    UUID REFERENCES users(id) ON DELETE SET NULL,
            counted_at    TIMESTAMPTZ NOT NULL DEFAULT now()
        )
        """
    )
    op.execute(
        """
        CREATE TABLE alerts (
            id            UUID PRIMARY KEY DEFAULT gen_random_uuid(),
            rule          TEXT NOT NULL,
            subject       TEXT NOT NULL,
            severity      TEXT NOT NULL CHECK (severity IN ('critical','warning','info')),
            title         TEXT NOT NULL,
            detail        TEXT NOT NULL,
            fix           TEXT NOT NULL,
            amount        NUMERIC(14,2),
            business_date DATE,
            link          TEXT,
            owner_only    BOOLEAN NOT NULL DEFAULT FALSE,
            status        TEXT NOT NULL DEFAULT 'open'
                CHECK (status IN ('open','reviewed','resolved')),
            first_seen    TIMESTAMPTZ NOT NULL DEFAULT now(),
            resolved_at   TIMESTAMPTZ,
            reviewed_by   UUID REFERENCES users(id) ON DELETE SET NULL,
            reviewed_at   TIMESTAMPTZ,
            review_note   TEXT,
            UNIQUE (rule, subject)
        )
        """
    )
    for fn in _statements(_FUNCTIONS):
        op.execute(fn)
    for table in ("journal_entries", "journal_lines"):
        op.execute(
            f"CREATE TRIGGER {table}_append_only BEFORE UPDATE OR DELETE ON {table} "
            "FOR EACH ROW EXECUTE FUNCTION journal_is_append_only()"
        )
    op.execute(
        "CREATE CONSTRAINT TRIGGER journal_balanced AFTER INSERT ON journal_entries "
        "DEFERRABLE INITIALLY DEFERRED FOR EACH ROW EXECUTE FUNCTION journal_must_balance()"
    )
    op.execute(
        "CREATE TRIGGER journal_line_open BEFORE INSERT ON journal_lines "
        "FOR EACH ROW EXECUTE FUNCTION journal_line_same_txn()"
    )
    for table in _SOURCES:
        op.execute(
            f"CREATE TRIGGER {table}_ledger AFTER INSERT OR UPDATE OR DELETE ON {table} "
            "FOR EACH ROW EXECUTE FUNCTION ledger_touch()"
        )
    op.execute(_QUEUE_EXISTING)


def downgrade() -> None:
    for table in _SOURCES:
        op.execute(f"DROP TRIGGER {table}_ledger ON {table}")
    for table in ("alerts", "cash_counts", "ledger_queue", "journal_lines", "journal_entries"):
        op.execute(f"DROP TABLE {table}")
    op.execute("DROP TABLE ledger_accounts")
    op.execute("DROP FUNCTION ledger_touch()")
    op.execute("DROP FUNCTION ledger_enqueue(text, text)")
    op.execute("DROP FUNCTION journal_line_same_txn()")
    op.execute("DROP FUNCTION journal_must_balance()")
    op.execute("DROP FUNCTION journal_is_append_only()")
    op.execute("ALTER TABLE stock_ledger DROP COLUMN unit_cost")
    op.execute("ALTER TABLE expenses DROP CONSTRAINT ck_expenses_bank")
    op.execute("ALTER TABLE expenses DROP COLUMN bank_account_id")

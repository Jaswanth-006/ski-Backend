"""What was quietly changed after the event: the ways money can be hidden by editing.

A sale lowered after it was saved, a stock count typed down by hand, and entries the office
dated days back. Honest corrections look the same, so the owner is only asked to look.
"""

from __future__ import annotations

import datetime as dt

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.services.alerts.finding import Finding, day, inr

WEEK = 7
STOCK_DAYS = 30
LATE_DAYS = 3  # entered this many days after its own date: normal catching up ends here

# The owner's own edits are left out. Edits from before the amounts were kept are not compared.
_LOWERED = text(
    """
    WITH edits AS (
        SELECT g.id, g.new_value->>'reason' AS reason, u.name AS by, s.invoice_no,
               s.business_date AS d,
               CAST(g.old_value->>'received' AS numeric) AS was,
               CAST(g.new_value->>'received' AS numeric) AS now
        FROM audit_log g
        JOIN sales s ON s.id = CAST(g.new_value->>'sale_id' AS uuid)
        LEFT JOIN users u ON u.id = g.actor_id
        WHERE g.action = 'sale.edit' AND g.created_at >= :week
          AND u.role IS DISTINCT FROM 'super_admin'
    )
    SELECT * FROM edits WHERE now < was ORDER BY id
    """
)
_COUNT_LOWERED = text(
    """
    SELECT sl.id, sl.business_date AS d, -sl.delta AS qty, ct.label, u.name AS by
    FROM stock_ledger sl JOIN cylinder_types ct ON ct.id = sl.cylinder_type_id
    LEFT JOIN users u ON u.id = sl.created_by
    WHERE sl.reason = 'adjust' AND sl.delta < 0 AND sl.business_date >= :stock_from
    """
)
_LATE = text(
    """
    WITH entered AS (
        SELECT created_by AS by, created_at, business_date AS d FROM expenses WHERE sale_id IS NULL
        UNION ALL
        SELECT created_by, created_at, business_date FROM transfers
        WHERE sale_id IS NULL AND stock_entry_id IS NULL AND balance_entry_id IS NULL
        UNION ALL
        SELECT created_by, created_at, entry_date FROM delivery_balances WHERE sale_id IS NULL
        UNION ALL
        SELECT created_by, created_at, entry_date FROM customer_balances WHERE sale_id IS NULL
        UNION ALL
        SELECT s.approved_by, s.created_at, s.business_date FROM sales s
        WHERE s.status = 'approved' AND NOT EXISTS (
            SELECT 1 FROM audit_log g WHERE g.action = 'sale.edit' AND g.entity_id = s.id::text)
    )
    SELECT u.id, u.name, COUNT(*) AS n, MIN(e.d) AS first, MAX(e.created_at) AS latest
    FROM entered e JOIN users u ON u.id = e.by
    WHERE e.created_at >= :week AND u.role <> 'super_admin'
      AND (e.created_at AT TIME ZONE 'Asia/Kolkata')::date - e.d > :late
    GROUP BY u.id, u.name
    """
)


async def _lowered_sales(db: AsyncSession, week: dt.date) -> list[Finding]:
    return [
        Finding(
            rule="sale_lowered",
            subject=str(r["id"]),
            severity="warning",
            title=f"Invoice {r['invoice_no'] or '—'} now shows {inr(r['was'] - r['now'])} "
            "less received",
            detail=f"{r['by'] or '—'} edited the sale of {day(r['d'])}: money received went from "
            f"{inr(r['was'])} to {inr(r['now'])}. Reason: {r['reason'] or '—'}.",
            fix="Ask the delivery boy or customer what they really paid.",
            amount=r["was"] - r["now"],
            business_date=r["d"],
            link=f"/corrections?tab=invoices&date={r['d']}",
            owner_only=True,
        )
        for r in (await db.execute(_LOWERED, {"week": week})).mappings()
    ]


async def _lowered_counts(db: AsyncSession, start: dt.date) -> list[Finding]:
    return [
        Finding(
            rule="stock_count_lowered",
            subject=str(r["id"]),
            severity="warning",
            title=f"{r['qty']} full {r['label']} taken off the count by hand",
            detail=f"By {r['by'] or '—'} on {day(r['d'])}, without a sale or a loss entry.",
            fix="Count the godown yourself. If they are lost, enter them as damaged or lost.",
            business_date=r["d"],
            link="/purchase",
            owner_only=True,
        )
        for r in (await db.execute(_COUNT_LOWERED, {"stock_from": start})).mappings()
    ]


async def _late_entries(db: AsyncSession, week: dt.date) -> list[Finding]:
    return [
        Finding(
            rule="entered_late",
            subject=f"{r['id']}:{r['latest']:%Y%m%d%H%M%S}",  # a new one opens the alert again
            severity="info",
            title=f"{r['name']} entered {r['n']} item(s) more than {LATE_DAYS} days late",
            detail=f"The oldest is dated {day(r['first'])}. Late entries change days you may "
            "have checked already.",
            fix="Look at that day again, and close each day so that it can't be changed.",
            business_date=r["first"],
            link=f"/day-sheet?date={r['first']}",
            owner_only=True,
        )
        for r in (await db.execute(_LATE, {"week": week, "late": LATE_DAYS})).mappings()
    ]


async def run(db: AsyncSession, today: dt.date) -> list[Finding]:
    week = today - dt.timedelta(days=WEEK)
    return [
        *await _lowered_sales(db, week),
        *await _lowered_counts(db, today - dt.timedelta(days=STOCK_DAYS)),
        *await _late_entries(db, week),
    ]

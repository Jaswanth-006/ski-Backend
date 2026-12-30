"""Stock leaks and day-to-day control: missing cylinders, missing costs, open days, undone sales."""

from __future__ import annotations

import datetime as dt
from decimal import Decimal

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.services.alerts.finding import Finding, day, inr
from app.services.ledger import accounts as a

RECENT_DAYS = 30
WEEK = 7
EMPTIES_SHORT = 5  # fewer than this is normal (new connections keep their first cylinder)

_NEGATIVE = text(
    """
    WITH daily AS (
        SELECT cylinder_type_id AS c, accessory_id AS x, condition, business_date AS d,
               SUM(delta) AS s FROM stock_ledger GROUP BY 1, 2, 3, 4
    ), running AS (
        SELECT c, x, condition, d, SUM(s) OVER (PARTITION BY c, x, condition ORDER BY d) AS q
        FROM daily
    )
    SELECT COALESCE(c, x) AS id, condition, MIN(d) AS since, MIN(q) AS lowest,
           COALESCE((SELECT label FROM cylinder_types WHERE id = c),
                    (SELECT name FROM accessories WHERE id = x)) AS name
    FROM running WHERE q < 0 GROUP BY c, x, condition
    """
)
_LOADS = text(
    """
    SELECT l.business_date AS d, u.name, ct.label, l.loaded_qty - l.returned_qty AS taken,
           l.id, COALESCE((
               SELECT SUM(sl.qty) FROM sale_lines sl JOIN sales s ON s.id = sl.sale_id
               WHERE s.status = 'approved' AND s.business_date = l.business_date
                 AND s.delivery_id = l.delivery_id
                 AND sl.cylinder_type_id = l.cylinder_type_id), 0) AS sold
    FROM stock_loads l JOIN users u ON u.id = l.delivery_id
    JOIN cylinder_types ct ON ct.id = l.cylinder_type_id
    WHERE l.business_date >= :from AND l.business_date < :today
    """
)
_NO_COST = text(
    """
    SELECT sl.entry_id AS id, MIN(sl.business_date) AS d, MIN(sl.invoice_no) AS invoice_no,
           SUM(sl.delta) AS qty
    FROM stock_ledger sl
    WHERE sl.reason IN ('ac4', 'intake') AND sl.entry_id IS NOT NULL
      AND NOT EXISTS (SELECT 1 FROM transfers t
                      WHERE t.stock_entry_id = sl.entry_id AND t.dest_kind = 'purchase')
    GROUP BY sl.entry_id
    """
)
_OPENING_NO_COST = text(
    "SELECT COALESCE(SUM(delta), 0) FROM stock_ledger WHERE reason = 'opening' "
    "AND condition IS DISTINCT FROM 'empty' AND unit_cost IS NULL"
)
_EMPTIES = text(
    """
    SELECT COALESCE(s.delivery_id, s.customer_id) AS id, COALESCE(u.name, c.name) AS name,
           SUM(sl.qty - sl.empty_qty - sl.damaged_qty) AS short
    FROM sales s JOIN sale_lines sl ON sl.sale_id = s.id
    LEFT JOIN users u ON u.id = s.delivery_id
    LEFT JOIN customers c ON c.id = s.customer_id
    WHERE s.status = 'approved' AND s.business_date >= :from
    GROUP BY 1, 2 HAVING SUM(sl.qty - sl.empty_qty - sl.damaged_qty) >= :least
    """
)
_LOST = text(
    """
    SELECT -SUM(sl.delta) AS qty, COALESCE((
        SELECT SUM(l.debit - l.credit) FROM journal_lines l
        JOIN journal_entries e ON e.id = l.entry_id
        WHERE l.account_code = :loss AND e.entry_date >= :from), 0) AS worth
    FROM stock_ledger sl WHERE sl.reason = 'return' AND sl.business_date >= :from
    """
)
_BELOW_COST = text(
    """
    SELECT ct.id, ct.label, s.qty, s.sales / s.qty AS price, c.cost / s.qty AS cost
    FROM cylinder_types ct
    JOIN (SELECT sl.cylinder_type_id AS id, SUM(sl.qty) AS qty,
                 SUM(sl.qty * (sl.unit_price + sl.other_sales_per_unit)) AS sales
          FROM sale_lines sl JOIN sales s ON s.id = sl.sale_id
          WHERE s.status = 'approved' AND s.business_date >= :from
          GROUP BY 1 HAVING SUM(sl.qty) > 0) s ON s.id = ct.id
    JOIN (SELECT l.party_id AS id, SUM(l.debit - l.credit) AS cost
          FROM journal_lines l JOIN journal_entries e ON e.id = l.entry_id
          WHERE l.account_code = :cogs AND e.entry_date >= :from GROUP BY 1) c ON c.id = ct.id
    WHERE c.cost > s.sales
    """
)
_NOT_CLOSED = text(
    """
    SELECT COUNT(*) AS n, MIN(d) AS first FROM (
        SELECT DISTINCT business_date AS d FROM sales
        WHERE status = 'approved' AND business_date >= :from AND business_date < :today) x
    WHERE NOT EXISTS (SELECT 1 FROM day_sheet_status s WHERE s.business_date = d AND s.is_closed)
    """
)
_NOT_COUNTED = text(
    """
    SELECT COUNT(*) AS n, MIN(business_date) AS first FROM day_sheet_status s
    WHERE is_closed AND business_date >= :week AND business_date < :today
      AND NOT EXISTS (SELECT 1 FROM cash_counts c WHERE c.business_date = s.business_date)
    """
)
_CANCELLED = text(
    """
    SELECT s.id, s.invoice_no, s.business_date AS d, s.cancel_reason, u.name AS by,
           (SELECT SUM(qty * (unit_price + other_sales_per_unit)) FROM sale_lines
            WHERE sale_id = s.id) AS amount
    FROM sales s LEFT JOIN users u ON u.id = s.cancelled_by
    WHERE s.status = 'cancelled' AND s.cancelled_at >= :week
      AND NOT EXISTS (SELECT 1 FROM audit_log g WHERE g.action = 'sale.edit'
                      AND g.old_value->>'sale_id' = s.id::text)
    """
)
_DELETED = text(
    """
    SELECT COUNT(*) AS n, MAX(id) AS latest FROM audit_log
    WHERE created_at >= :week AND action LIKE '%.delete'
    """
)
_FUTURE = text(
    "SELECT COUNT(DISTINCT (source_kind, source_id)) AS n, MIN(entry_date) AS first "
    "FROM journal_entries e WHERE entry_date > :today AND reverses_id IS NULL "
    "AND NOT EXISTS (SELECT 1 FROM journal_entries r WHERE r.reverses_id = e.id)"
)


async def _missing(db: AsyncSession, window: dict[str, object]) -> list[Finding]:
    found = []
    for r in (await db.execute(_NEGATIVE)).mappings():
        what = f"{r['name']}{f' ({r["condition"]})' if r['condition'] else ''}"
        found.append(
            Finding(
                rule="stock_below_zero",
                subject=f"{r['id']}:{r['condition']}",
                severity="critical",
                title=f"{what} stock went below zero",
                detail=f"It reached {r['lowest']}, first on {day(r['since'])}. More went out than "
                "ever came in.",
                fix="Enter the missing purchase or opening stock, or correct the wrong entry.",
                business_date=r["since"],
                link=f"/corrections?tab=purchase&date={r['since']}",
            )
        )
    for r in (await db.execute(_LOADS, window)).mappings():
        gap = r["taken"] - r["sold"]
        if gap == 0:
            continue
        found.append(
            Finding(
                rule="load_mismatch",
                subject=str(r["id"]),
                severity="critical" if gap > 0 else "warning",
                title=f"{r['name']}: {abs(gap)} × {r['label']} "
                f"{'missing' if gap > 0 else 'sold without being loaded'}",
                detail=f"On {day(r['d'])} {r['taken']} went out (after returns) but "
                f"{r['sold']} were sold.",
                fix="Ask where they are. Enter the missing sale, or correct the load.",
                business_date=r["d"],
                link=f"/day-sheet?date={r['d']}",
            )
        )
    for r in (await db.execute(_EMPTIES, {**window, "least": EMPTIES_SHORT})).mappings():
        found.append(
            Finding(
                rule="empties_short",
                subject=str(r["id"]),
                severity="info",
                title=f"{r['name']}: {r['short']} empties not returned",
                detail=f"In the last {RECENT_DAYS} days more full cylinders went out than empties "
                "came back.",
                fix="New connections explain some of it. Collect the rest.",
                link="/reports?tab=delivery",
            )
        )
    lost = (await db.execute(_LOST, {**window, "loss": a.STOCK_LOSS})).mappings().one()
    if lost["qty"]:
        found.append(
            Finding(
                rule="stock_lost",
                subject="all",
                severity="info",
                title=f"{lost['qty']} item(s) damaged or lost",
                detail=f"In the last {RECENT_DAYS} days, worth {inr(lost['worth'])}.",
                fix="Check that each one is real and claim it from the company where you can.",
                amount=lost["worth"],
                link="/reports?tab=stock",
            )
        )
    return found


async def _costs(db: AsyncSession, window: dict[str, object]) -> list[Finding]:
    found = []
    for r in (await db.execute(_NO_COST)).mappings():
        found.append(
            Finding(
                rule="purchase_no_cost",
                subject=str(r["id"]),
                severity="warning",
                title=f"No amount on purchase {r['invoice_no'] or '—'}",
                detail=f"{r['qty']} item(s) came in on {day(r['d'])} without a cost. Profit and "
                "the vendor's balance are wrong until it is entered.",
                fix="Edit the purchase and type in the invoice amount.",
                business_date=r["d"],
                link=f"/corrections?tab=purchase&date={r['d']}",
            )
        )
    opening = int(await db.scalar(_OPENING_NO_COST) or 0)
    if opening:
        found.append(
            Finding(
                rule="opening_no_cost",
                subject="all",
                severity="warning",
                title="Opening stock has no cost",
                detail=f"{opening} item(s) you started with count as free, so profit looks "
                "higher than it is.",
                fix="Master Catalog → Opening stock: type what one of each cost you.",
                link="/catalog",
                owner_only=True,
            )
        )
    for r in (await db.execute(_BELOW_COST, {**window, "cogs": a.COST_OF_SALES})).mappings():
        found.append(
            Finding(
                rule="below_cost",
                subject=str(r["id"]),
                severity="warning",
                title=f"{r['label']} is selling below cost",
                detail=f"In the last {RECENT_DAYS} days it sold at {inr(r['price'])} on average "
                f"but cost {inr(r['cost'])}.",
                fix="Check the price and the purchase amounts. One of them is probably wrong.",
                amount=(r["price"] - r["cost"]) * r["qty"],
                link="/catalog",
                owner_only=True,
            )
        )
    return found


async def _control(db: AsyncSession, window: dict[str, object]) -> list[Finding]:
    found = []
    late = (await db.execute(_NOT_CLOSED, window)).mappings().one()
    if late["n"]:
        found.append(
            Finding(
                rule="day_not_closed",
                subject="all",
                severity="warning",
                title=f"{late['n']} past day(s) not closed",
                detail=f"The oldest is {day(late['first'])}. An open day can still be changed by "
                "anyone in the office.",
                fix="Check each day sheet, count the cash and close the day.",
                business_date=late["first"],
                link=f"/day-sheet?date={late['first']}",
            )
        )
    uncounted = (await db.execute(_NOT_COUNTED, window)).mappings().one()
    if uncounted["n"]:
        found.append(
            Finding(
                rule="cash_not_counted",
                subject="all",
                severity="info",
                title=f"{uncounted['n']} day(s) closed without counting cash",
                detail="Missing cash can only be found by counting the notes.",
                fix="Type the counted cash each time you close a day.",
                business_date=uncounted["first"],
                link=f"/day-sheet?date={uncounted['first']}",
            )
        )
    for r in (await db.execute(_CANCELLED, window)).mappings():
        found.append(
            Finding(
                rule="sale_cancelled",
                subject=str(r["id"]),
                severity="info",
                title=f"Invoice {r['invoice_no'] or '—'} was cancelled",
                detail=f"{inr(r['amount'] or Decimal(0))} from {day(r['d'])}, by {r['by'] or '—'}. "
                f"Reason: {r['cancel_reason'] or '—'}.",
                fix="Check that the money and cylinders really came back.",
                amount=r["amount"],
                business_date=r["d"],
                link=f"/corrections?tab=invoices&date={r['d']}",
                owner_only=True,
            )
        )
    deleted = (await db.execute(_DELETED, window)).mappings().one()
    if deleted["n"]:
        found.append(
            Finding(
                rule="entries_deleted",
                subject=str(deleted["latest"]),  # one more deleted: a new alert
                severity="info",
                title=f"{deleted['n']} entries deleted this week",
                detail="Purchases, expenses, deposits or balance entries.",
                fix="Read who deleted what, and why, in the Audit Log.",
                link="/audit",
                owner_only=True,
            )
        )
    future = (await db.execute(_FUTURE, window)).mappings().one()
    if future["n"]:
        found.append(
            Finding(
                rule="future_date",
                subject="all",
                severity="warning",
                title=f"{future['n']} entries dated in the future",
                detail=f"The first is dated {day(future['first'])}, probably a typing mistake.",
                fix="Open that date in Edit entries and correct it.",
                business_date=future["first"],
                link=f"/corrections?date={future['first']}",
            )
        )
    return found


async def run(db: AsyncSession, today: dt.date) -> list[Finding]:
    window: dict[str, object] = {
        "today": today,
        "from": today - dt.timedelta(days=RECENT_DAYS),
        "week": today - dt.timedelta(days=WEEK),
    }
    return [*await _missing(db, window), *await _costs(db, window), *await _control(db, window)]

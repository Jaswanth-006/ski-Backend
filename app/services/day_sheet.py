"""Day sheet consolidation + day close/lock (Phase 4-A/B).

The day sheet aggregates every active delivery person's approved sales for a date.
Closing a day freezes it: the sale transaction rejects posts for a closed date
(see services/sales.py `_assert_day_open`), and the close is audited.
"""

from __future__ import annotations

import datetime as dt
import uuid
from decimal import Decimal

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import DaySheetStatus, User
from app.schemas.day_sheet import (
    AgencyExpense,
    DaySheetOut,
    DaySheetRow,
    DaySheetTotals,
    Denomination,
    StockSummary,
)
from app.services import audit, cashier_box, customer_balances, delivery_balances, stock_loads


class DayAlreadyClosed(Exception):
    """The day is already closed."""


class DayNotClosed(Exception):
    """The day is open, so there is nothing to reopen."""


_AGG_SQL = text(
    """
    SELECT COALESCE(s.delivery_id, s.customer_id) AS party_id,
           (s.customer_id IS NOT NULL)                                              AS is_customer,
           SUM(COALESCE((SELECT SUM(qty) FROM sale_lines WHERE sale_id = s.id), 0)) AS cylinders,
           SUM(COALESCE((SELECT SUM(empty_qty) FROM sale_lines WHERE sale_id = s.id), 0))
               AS empties,
           SUM(COALESCE((SELECT SUM(damaged_qty) FROM sale_lines WHERE sale_id = s.id), 0))
               AS damaged,
           SUM(COALESCE((SELECT SUM((unit_price + other_sales_per_unit) * qty)
                         FROM sale_lines WHERE sale_id = s.id), 0))                 AS amount,
           SUM(COALESCE((SELECT SUM(amount) FROM cash_ledger
                         WHERE sale_id = s.id AND kind = 'cash'), 0))               AS cash,
           SUM(s.upi_total)                                                          AS upi,
           SUM(s.online_total)                                                       AS online
    FROM sales s
    WHERE s.business_date = :on_date AND s.status = 'approved'
    GROUP BY party_id, is_customer
    """
)

_EXP_SQL = text("SELECT COALESCE(SUM(amount), 0) FROM expenses WHERE business_date = :on_date")

_AGENCY_EXP_SQL = text(
    "SELECT e.id, ei.name AS item_name, e.amount, e.method, e.note "
    "FROM expenses e JOIN expense_items ei ON ei.id = e.item_id "
    "WHERE e.business_date = :on_date AND e.delivery_id IS NULL "
    "ORDER BY e.created_at"
)

_EXP_BY_DRIVER_SQL = text(
    "SELECT delivery_id, COALESCE(SUM(amount), 0) AS expense, "
    "COALESCE(SUM(amount) FILTER (WHERE sale_id IS NOT NULL), 0) AS route, "
    "COALESCE(SUM(amount) FILTER (WHERE bank_account_id IS NOT NULL), 0) AS bank "
    "FROM expenses "
    "WHERE business_date = :on_date AND delivery_id IS NOT NULL GROUP BY delivery_id"
)
_NOT_FROM_BOX_SQL = text(
    "SELECT COALESCE(SUM(amount), 0) FROM expenses "
    "WHERE business_date = :on_date AND (sale_id IS NOT NULL OR bank_account_id IS NOT NULL)"
)

_DENOM_SQL = text(
    """
    SELECT COALESCE(s.delivery_id, s.customer_id) AS party_id,
           cd.note_value, SUM(cd.note_count) AS note_count
    FROM cash_denominations cd
    JOIN sales s ON s.id = cd.sale_id
    WHERE s.business_date = :on_date AND s.status = 'approved'
    GROUP BY party_id, cd.note_value
    HAVING SUM(cd.note_count) > 0
    """
)

# Customers with a sale or a balance charge that day (so the sheet matches the month sheet).
_CUSTOMERS_WITH_SALES = text(
    """
    SELECT c.id, c.name FROM customers c
    WHERE c.id IN (SELECT customer_id FROM sales
                   WHERE business_date = :on_date AND status = 'approved')
       OR c.id IN (SELECT customer_id FROM customer_balances
                   WHERE kind = 'charge' AND entry_date = :on_date)
    ORDER BY c.name
    """
)
# Only delivery staff with something on that day: a sale, a balance charge or an expense
# (active or not) — the rest would be empty rows.
_DRIVERS = text(
    """
    SELECT id, name FROM users
    WHERE role = 'delivery' AND (
        id IN (SELECT delivery_id FROM sales
               WHERE business_date = :on_date AND status = 'approved')
        OR id IN (SELECT delivery_id FROM delivery_balances
                  WHERE kind = 'charge' AND entry_date = :on_date)
        OR id IN (SELECT delivery_id FROM expenses
                  WHERE business_date = :on_date AND delivery_id IS NOT NULL)
    )
    ORDER BY name
    """
)


_CASH_COUNT = text("SELECT counted, note FROM cash_counts WHERE business_date = :on_date")
_SAVE_COUNT = text(
    """
    INSERT INTO cash_counts (business_date, counted, expected, note, counted_by)
    VALUES (:on_date, :counted, :expected, :note, :by)
    ON CONFLICT (business_date) DO UPDATE SET counted = EXCLUDED.counted,
        expected = EXCLUDED.expected, note = EXCLUDED.note,
        counted_by = EXCLUDED.counted_by, counted_at = now()
    """
)


async def get_day_sheet(db: AsyncSession, on_date: dt.date) -> DaySheetOut:
    status = await db.get(DaySheetStatus, on_date)

    agg = {
        row["party_id"]: row
        for row in (await db.execute(_AGG_SQL, {"on_date": on_date})).mappings().all()
    }
    drivers = (await db.execute(_DRIVERS, {"on_date": on_date})).mappings().all()

    # Per-party denomination breakdown: {party_id: {note_value: count}}
    denom_by_driver: dict[uuid.UUID, dict[int, int]] = {}
    for row in (await db.execute(_DENOM_SQL, {"on_date": on_date})).mappings().all():
        denom_by_driver.setdefault(row["party_id"], {})[int(row["note_value"])] = int(
            row["note_count"]
        )

    loads = await stock_loads.loads_by_driver(db, on_date)

    exp_rows = (await db.execute(_EXP_BY_DRIVER_SQL, {"on_date": on_date})).mappings().all()
    expense_by_driver = {r["delivery_id"]: Decimal(r["expense"]) for r in exp_rows}
    route_by_driver = {r["delivery_id"]: Decimal(r["route"]) for r in exp_rows}
    bank_by_driver = {r["delivery_id"]: Decimal(r["bank"]) for r in exp_rows}
    balance_by_driver = await delivery_balances.charges_on(db, on_date)

    rows: list[DaySheetRow] = []
    for d in drivers:
        a = agg.get(d["id"])
        cylinders = int(a["cylinders"]) if a else 0
        empties = int(a["empties"]) if a else 0
        cash = Decimal(a["cash"]) if a else Decimal(0)
        upi = Decimal(a["upi"]) if a else Decimal(0)
        online = Decimal(a["online"]) if a else Decimal(0)
        expense = expense_by_driver.get(d["id"], Decimal(0))
        route = route_by_driver.get(d["id"], Decimal(0))
        balance = balance_by_driver.get(d["id"], Decimal(0))
        # Route expenses were spent before handing in and bank-paid ones never touched the box.
        net = cash + upi - (expense - route - bank_by_driver.get(d["id"], Decimal(0)))
        notes = denom_by_driver.get(d["id"], {})
        loaded, returned = loads.get(d["id"], (0, 0))
        rows.append(
            DaySheetRow(
                delivery_id=d["id"],
                delivery_name=d["name"],
                party_kind="delivery",
                cylinders=cylinders,
                empties=empties,
                damaged=int(a["damaged"]) if a else 0,
                amount=Decimal(a["amount"]) if a else Decimal(0),
                loaded=loaded,
                returned=returned,
                cash=cash,
                upi=upi,
                online=online,
                total=cash + upi,
                expense=expense,
                net=net,
                balance=balance,
                handed=cash + upi,
                route_expense=route,
                denominations=[
                    Denomination(note_value=v, note_count=notes[v])
                    for v in sorted(notes, reverse=True)
                ],
            )
        )

    # Corporate customers who bought directly from the warehouse that day.
    customers = (await db.execute(_CUSTOMERS_WITH_SALES, {"on_date": on_date})).mappings().all()
    balance_by_customer = await customer_balances.charges_on(db, on_date)
    for c in customers:
        a = agg.get(c["id"])
        cash = Decimal(a["cash"]) if a else Decimal(0)
        upi = Decimal(a["upi"]) if a else Decimal(0)
        online = Decimal(a["online"]) if a else Decimal(0)
        balance = balance_by_customer.get(c["id"], Decimal(0))
        notes = denom_by_driver.get(c["id"], {})
        rows.append(
            DaySheetRow(
                delivery_id=c["id"],
                delivery_name=c["name"],
                party_kind="customer",
                cylinders=int(a["cylinders"]) if a else 0,
                empties=int(a["empties"]) if a else 0,
                damaged=int(a["damaged"]) if a else 0,
                amount=Decimal(a["amount"]) if a else Decimal(0),
                loaded=0,
                returned=0,
                cash=cash,
                upi=upi,
                online=online,
                total=cash + upi,
                expense=Decimal(0),
                net=cash + upi,
                balance=balance,
                handed=cash + upi,
                denominations=[
                    Denomination(note_value=v, note_count=notes[v])
                    for v in sorted(notes, reverse=True)
                ],
            )
        )

    # Aggregate every party's notes into a single per-value total.
    combined: dict[int, int] = {}
    for notes in denom_by_driver.values():
        for value, count in notes.items():
            combined[value] = combined.get(value, 0) + count
    denomination_totals = [
        Denomination(note_value=v, note_count=combined[v]) for v in sorted(combined, reverse=True)
    ]

    totals = DaySheetTotals(
        cylinders=sum(r.cylinders for r in rows),
        empties=sum(r.empties for r in rows),
        damaged=sum(r.damaged for r in rows),
        amount=sum((r.amount for r in rows), Decimal(0)),
        cash=sum((r.cash for r in rows), Decimal(0)),
        upi=sum((r.upi for r in rows), Decimal(0)),
        online=sum((r.online for r in rows), Decimal(0)),
        total=sum((r.total for r in rows), Decimal(0)),
        expense=sum((r.expense for r in rows), Decimal(0)),
        net=sum((r.net for r in rows), Decimal(0)),
        balance=sum((r.balance for r in rows), Decimal(0)),
        handed=sum((r.handed for r in rows), Decimal(0)),
        route_expense=sum((r.route_expense for r in rows), Decimal(0)),
    )
    expenses_total = Decimal(await db.scalar(_EXP_SQL, {"on_date": on_date}) or 0)
    not_from_box = Decimal(await db.scalar(_NOT_FROM_BOX_SQL, {"on_date": on_date}) or 0)
    box = await cashier_box.cashier_box(db, on_date)
    cash_count = (await db.execute(_CASH_COUNT, {"on_date": on_date})).first()
    opening_stock, closing_stock = await stock_loads.warehouse_opening_closing(db, on_date)
    stock = StockSummary(
        opening=opening_stock,
        loaded=sum(r.loaded for r in rows),
        sold=totals.cylinders,
        returned=sum(r.returned for r in rows),
        closing=closing_stock,
    )
    agency = [
        AgencyExpense(**r)
        for r in (await db.execute(_AGENCY_EXP_SQL, {"on_date": on_date})).mappings().all()
    ]
    return DaySheetOut(
        business_date=on_date,
        is_closed=bool(status and status.is_closed),
        closed_at=status.closed_at if status else None,
        rows=rows,
        totals=totals,
        expenses_total=expenses_total,
        net=totals.total - (expenses_total - not_from_box),
        denomination_totals=denomination_totals,
        cashier_opening=box.opening,
        cashier_closing=box.closing,
        stock=stock,
        agency_expenses=agency,
        agency_expense_total=sum((a.amount for a in agency), Decimal(0)),
        expected_cash=box.hand_cash_closing,
        counted_cash=cash_count.counted if cash_count else None,
        cash_note=cash_count.note if cash_count else None,
    )


async def close_day(
    db: AsyncSession,
    on_date: dt.date,
    actor: User,
    counted_cash: Decimal | None = None,
    note: str | None = None,
) -> DaySheetOut:
    """Lock the day. A counted amount that differs from the expected notes is saved as it is
    (nothing is written off) and raises an alert until it is explained."""
    status = await db.get(DaySheetStatus, on_date)
    if status is not None and status.is_closed:
        raise DayAlreadyClosed()

    now = dt.datetime.now(tz=dt.UTC)
    if status is None:
        db.add(
            DaySheetStatus(business_date=on_date, is_closed=True, closed_by=actor.id, closed_at=now)
        )
    else:
        status.is_closed = True
        status.closed_by = actor.id
        status.closed_at = now

    closed = {"closed_by": actor.name}
    if counted_cash is not None:
        expected = (await cashier_box.cashier_box(db, on_date)).hand_cash_closing
        await db.execute(
            _SAVE_COUNT,
            {
                "on_date": on_date,
                "counted": counted_cash,
                "expected": expected,
                "note": note,
                "by": actor.id,
            },
        )
        closed |= {"counted": str(counted_cash), "expected": str(expected), "note": note or ""}

    await audit.write(db, actor.id, "daysheet.close", "day_sheet", str(on_date), new=closed)
    await db.commit()
    return await get_day_sheet(db, on_date)


async def reopen_day(db: AsyncSession, on_date: dt.date, actor: User) -> DaySheetOut:
    """Owner undoes a close so the day can be corrected; audited like the close."""
    status = await db.get(DaySheetStatus, on_date)
    if status is None or not status.is_closed:
        raise DayNotClosed()
    status.is_closed = False
    await audit.write(
        db,
        actor.id,
        "daysheet.reopen",
        "day_sheet",
        str(on_date),
        old={"closed_at": str(status.closed_at)},
        new={"reopened_by": actor.name},
    )
    status.closed_by = None
    status.closed_at = None
    await db.commit()
    return await get_day_sheet(db, on_date)

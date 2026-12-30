"""What the stock is worth and what the cylinders sold cost: daily weighted average.

Per item and day: opening value + what came in, divided by the quantity, is the day's average
cost; everything that leaves that day (sold, damaged, corrected) leaves at that cost. A
purchase's amount covers the whole load, so it is shared between its items by sale value
(quantity × price that day). Full cylinders and accessories have a value; empties belong to
the oil company and are only counted.

Stock that arrived without a cost is held at the current average against "Stock received,
cost not entered" until its amount is typed in.
"""

from __future__ import annotations

import datetime as dt
import uuid
from collections import defaultdict
from dataclasses import dataclass, field
from decimal import ROUND_HALF_UP, Decimal

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.services.ledger import accounts as a
from app.services.ledger.sources import Posting

_PAISE = Decimal("0.01")
ZERO = Decimal(0)

_ROWS = text(
    """
    SELECT sl.business_date AS d, COALESCE(sl.cylinder_type_id, sl.accessory_id) AS item,
           sl.reason, sl.entry_id, SUM(sl.delta) AS qty,
           SUM(sl.delta * sl.unit_cost) AS opening_value,
           MAX(COALESCE(p.unit_price, 0)) AS price
    FROM stock_ledger sl
    LEFT JOIN LATERAL (
        SELECT unit_price FROM prices
        WHERE cylinder_type_id = sl.cylinder_type_id AND effective_date <= sl.business_date
        ORDER BY effective_date DESC LIMIT 1
    ) p ON sl.reason = 'ac4'
    WHERE sl.business_date >= :start AND sl.condition IS DISTINCT FROM 'empty'
    GROUP BY 1, 2, 3, 4
    ORDER BY 1, 2
    """
)
_COSTS = text(
    "SELECT stock_entry_id, SUM(amount) AS amount FROM transfers "
    "WHERE dest_kind = 'purchase' AND stock_entry_id IS NOT NULL AND business_date >= :start "
    "GROUP BY stock_entry_id"
)
_QTY_BEFORE = text(
    "SELECT COALESCE(cylinder_type_id, accessory_id) AS item, SUM(delta) AS qty "
    "FROM stock_ledger WHERE business_date < :start AND condition IS DISTINCT FROM 'empty' "
    "GROUP BY 1"
)
_VALUE_BEFORE = text(
    "SELECT l.party_id AS item, SUM(l.debit - l.credit) AS value "
    "FROM journal_lines l JOIN journal_entries e ON e.id = l.entry_id "
    "WHERE l.account_code = :stock AND e.entry_date < :start GROUP BY 1"
)


@dataclass
class _Day:
    """One item on one day."""

    costed_qty: int = 0
    costed_value: Decimal = ZERO
    opening_value: Decimal = ZERO
    uncosted_qty: int = 0
    corrected: int = 0
    out: dict[str, int] = field(default_factory=lambda: defaultdict(int))


def paise(v: Decimal) -> Decimal:
    return v.quantize(_PAISE, rounding=ROUND_HALF_UP)


def share(total: Decimal, items: list[tuple[uuid.UUID, int, Decimal]]) -> dict[uuid.UUID, Decimal]:
    """Split a load's cost over (item, qty, price) by sale value; by quantity if unpriced."""
    weights = [(item, qty * price) for item, qty, price in items]
    whole = sum((w for _, w in weights), ZERO)
    if whole == 0:
        weights = [(item, Decimal(qty)) for item, qty, _ in items]
        whole = sum((w for _, w in weights), ZERO)
    out: dict[uuid.UUID, Decimal] = {}
    left_cost, left_weight = total, whole
    for item, weight in weights:
        # Each takes its share of what is left, so the parts always add up to the total.
        part = paise(left_cost * weight / left_weight) if left_weight else ZERO
        out[item] = out.get(item, ZERO) + part
        left_cost -= part
        left_weight -= weight
    return out


async def _load(db: AsyncSession, start: dt.date) -> dict[dt.date, dict[uuid.UUID, _Day]]:
    rows = (await db.execute(_ROWS, {"start": start})).mappings().all()
    costs = {
        r["stock_entry_id"]: Decimal(r["amount"])
        for r in (await db.execute(_COSTS, {"start": start})).mappings()
    }
    loads: dict[uuid.UUID, list[tuple[uuid.UUID, int, Decimal]]] = defaultdict(list)
    for r in rows:
        if r["reason"] == "ac4" and r["entry_id"] in costs:
            loads[r["entry_id"]].append((r["item"], int(r["qty"]), Decimal(r["price"])))
    shared = {entry: share(costs[entry], items) for entry, items in loads.items()}

    days: dict[dt.date, dict[uuid.UUID, _Day]] = defaultdict(lambda: defaultdict(_Day))
    for r in rows:
        day, qty = days[r["d"]][r["item"]], int(r["qty"])
        if r["reason"] == "opening":
            day.costed_qty += qty
            day.opening_value += Decimal(r["opening_value"] or 0)
        elif r["entry_id"] in shared:
            day.costed_qty += qty
            day.costed_value += shared[r["entry_id"]][r["item"]]
        elif r["reason"] in ("ac4", "intake"):
            day.uncosted_qty += qty
        elif r["reason"] == "return":
            day.out[a.STOCK_LOSS] -= qty
        elif r["reason"] == "adjust":
            day.corrected += qty
        else:
            day.out[a.COST_OF_SALES] -= qty
    return days


def _post_item(
    lines: a.Lines, item: uuid.UUID, day: _Day, qty: int, value: Decimal
) -> tuple[int, Decimal]:
    """Adds one item's lines for one day; returns its closing (quantity, value)."""
    a.add(lines, a.STOCK, day.opening_value + day.costed_value, item)
    a.add(lines, a.OPENING, -day.opening_value)
    a.add(lines, a.COST_NOT_ENTERED, -day.costed_value)
    qty += day.costed_qty
    value += day.opening_value + day.costed_value
    average = value / qty if qty > 0 else ZERO

    # At the average, so they don't change it.
    for count, account in (
        (day.uncosted_qty, a.COST_NOT_ENTERED),
        (max(day.corrected, 0), a.STOCK_CORRECTION),
    ):
        worth = paise(average * count)
        a.add(lines, a.STOCK, worth, item)
        a.add(lines, account, -worth)
        qty += count
        value += worth

    issues = [*day.out.items(), (a.STOCK_CORRECTION, max(-day.corrected, 0))]
    for account, count in issues:
        if count == 0:
            continue
        # The last cylinder out takes the leftover paise: no stock, no value.
        worth = value if count >= qty else paise(average * count)
        a.add(lines, a.STOCK, -worth, item)
        a.add(lines, account, worth, item)
        qty -= count
        value -= worth
    return qty, value


async def postings(db: AsyncSession, start: dt.date) -> dict[dt.date, Posting]:
    """The stock-value entry of every day with movements from ``start`` on."""
    days = await _load(db, start)
    qty: dict[uuid.UUID, int] = defaultdict(int)
    value: dict[uuid.UUID, Decimal] = defaultdict(Decimal)
    for r in (await db.execute(_QTY_BEFORE, {"start": start})).mappings():
        qty[r["item"]] = int(r["qty"])
    for r in (await db.execute(_VALUE_BEFORE, {"start": start, "stock": a.STOCK})).mappings():
        value[r["item"]] = Decimal(r["value"])

    out: dict[dt.date, Posting] = {}
    for d in sorted(days):
        lines: a.Lines = {}
        for item, day in days[d].items():
            qty[item], value[item] = _post_item(lines, item, day, qty[item], value[item])
        out[d] = Posting(d, "Stock value and cost of cylinders sold", lines)
    return out

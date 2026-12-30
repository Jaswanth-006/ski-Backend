"""Year-end statements in the format ICAI prescribes for non-corporate entities.

Follows the Guidance Note on Financial Statements of Non-Corporate Entities: vertical form,
April to March, the year before alongside, nothing set off (an overdrawn bank account is a
borrowing, a supplier paid in advance is an asset). Lines that are nil in both years are left
out, as the note allows.
"""

from __future__ import annotations

import datetime as dt
import uuid
from collections import defaultdict
from collections.abc import Iterable
from decimal import Decimal

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.schemas.accounting import AnnualLine, AnnualOut, AnnualPart
from app.services.ledger import accounts as a

ZERO = Decimal(0)

_BY_PARTY = text(
    """
    SELECT c.code, c.name, c.type, l.party_id, SUM(l.debit - l.credit) AS net
    FROM journal_lines l
    JOIN journal_entries e ON e.id = l.entry_id
    JOIN ledger_accounts c ON c.code = l.account_code
    WHERE e.entry_date BETWEEN :start AND :end
    GROUP BY c.code, c.name, c.type, l.party_id
    """
)

# Balance sheet line for a debit balance, and for a credit balance, of each account.
_CASH, _RECEIVABLE = "Cash and bank balances", "Trade receivables"
_ADVANCES, _OTHER_ASSETS = "Short-term loans and advances", "Other current assets"
_BORROWINGS, _PAYABLE = "Short-term borrowings", "Trade payables"
_OTHER_DUES = "Other current liabilities"
_INVENTORIES = "Inventories"
_LINES = {
    a.CASH: (_CASH, _OTHER_DUES),
    a.UPI_IN_BOX: (_CASH, _OTHER_DUES),
    a.BANK: (_CASH, _BORROWINGS),
    a.VENDOR: (_ADVANCES, _PAYABLE),
    a.ONLINE_UNPICKED: (_OTHER_ASSETS, _OTHER_DUES),
    a.DELIVERY_DUES: (_ADVANCES, _OTHER_DUES),
    a.CUSTOMER_DUES: (_RECEIVABLE, _OTHER_DUES),
    a.DEBTORS: (_RECEIVABLE, _OTHER_DUES),
    a.STAFF_ADVANCES: (_ADVANCES, _OTHER_DUES),
    a.STOCK: (_INVENTORIES, _OTHER_DUES),
    a.CREDITORS: (_ADVANCES, _PAYABLE),
    a.COST_NOT_ENTERED: (_ADVANCES, _PAYABLE),
}
_LIABILITIES = (_BORROWINGS, _PAYABLE, _OTHER_DUES)
_ASSETS = (_INVENTORIES, _RECEIVABLE, _CASH, _ADVANCES, _OTHER_ASSETS)

_INCOME = {
    "Revenue from operations": (a.SALES, a.DELIVERY_EXTRA),
    "Other income": (a.OTHER_INCOME,),
}
_EXPENSES = {
    "Cost of goods sold": (a.COST_OF_SALES,),
    "Employee benefits expense": (a.SALARIES,),
    "Other expenses": (a.EXPENSES, a.STOCK_LOSS, a.STOCK_CORRECTION),
}

Parts = dict[tuple[str, str], Decimal]  # (account code, account name) → amount
Side = dict[str, Parts]  # statement line → its accounts
Rows = list[tuple[str, str, str, uuid.UUID | None, Decimal]]


async def _rows(db: AsyncSession, start: dt.date, end: dt.date) -> Rows:
    result = await db.execute(_BY_PARTY, {"start": start, "end": end})
    return [(r.code, r.name, r.type, r.party_id, Decimal(r.net)) for r in result]


def _balance_lines(rows: Rows) -> Side:
    out: Side = defaultdict(lambda: defaultdict(lambda: ZERO))
    for code, name, kind, _, net in rows:
        if kind not in ("asset", "liability") or not net:
            continue
        debit, credit = _LINES.get(code, (_OTHER_ASSETS, _OTHER_DUES))
        line = debit if net > 0 else credit
        out[line][(code, name)] += abs(net)
    return out


def _result_lines(rows: Rows) -> Side:
    out: Side = defaultdict(lambda: defaultdict(lambda: ZERO))
    line_of = {code: line for m in (_INCOME, _EXPENSES) for line, cs in m.items() for code in cs}
    for code, name, kind, _, net in rows:
        if kind not in ("income", "expense"):
            continue
        spare = "Other income" if kind == "income" else "Other expenses"
        out[line_of.get(code, spare)][(code, name)] += net if kind == "expense" else -net
    return out


def _capital(rows: Rows) -> dict[str, Decimal]:
    """The year's movements in the owner's capital account."""
    out = dict.fromkeys(("introduced", "withdrawn", "adjusted", "profit"), ZERO)
    for code, _, kind, _, net in rows:
        if kind in ("income", "expense"):
            out["profit"] -= net
        elif code == a.OWNER_OUT:
            out["withdrawn"] -= net
        elif code in (a.OPENING, a.OWNER_IN):
            out["introduced"] -= net
        elif kind == "equity":
            out["adjusted"] -= net
    return out


def _total(side: Side, names: Iterable[str]) -> Decimal:
    return sum((v for n in names for v in side.get(n, {}).values()), ZERO)


def _line(name: str, now: Side, before: Side) -> AnnualLine:
    here, there = now.get(name, {}), before.get(name, {})
    parts = [
        AnnualPart(
            code=code,
            name=label,
            amount=here.get((code, label), ZERO),
            previous=there.get((code, label), ZERO),
        )
        for code, label in sorted({*here, *there})
    ]
    return AnnualLine(
        name=name,
        amount=sum(here.values(), ZERO),
        previous=sum(there.values(), ZERO),
        parts=[p for p in parts if p.amount or p.previous],
    )


def _lines(names: Iterable[str], now: Side, before: Side) -> list[AnnualLine]:
    return [x for x in (_line(n, now, before) for n in names) if x.parts]


def _sum(name: str, now: Decimal, before: Decimal) -> AnnualLine:
    return AnnualLine(name=name, amount=now, previous=before, parts=[])


async def statements(db: AsyncSession, start_year: int) -> AnnualOut:
    """The financial year that begins on 1 April of `start_year`, with the one before it."""
    start, end = dt.date(start_year, 4, 1), dt.date(start_year + 1, 3, 31)
    last_start, last_end = dt.date(start_year - 1, 4, 1), start - dt.timedelta(days=1)
    ever = dt.date.min
    balance, balance_before = await _rows(db, ever, end), await _rows(db, ever, last_end)
    year, year_before = await _rows(db, start, end), await _rows(db, last_start, last_end)

    now, before = _balance_lines(balance), _balance_lines(balance_before)
    result, result_before = _result_lines(year), _result_lines(year_before)
    income, income_before = _total(result, _INCOME), _total(result_before, _INCOME)
    spent, spent_before = _total(result, _EXPENSES), _total(result_before, _EXPENSES)

    two_years_ago = await _rows(db, ever, last_start - dt.timedelta(days=1))
    opening = sum(_capital(balance_before).values(), ZERO)
    opening_before = sum(_capital(two_years_ago).values(), ZERO)
    moves, moves_before = _capital(year), _capital(year_before)
    closing = opening + sum(moves.values())
    closing_before = opening_before + sum(moves_before.values())
    capital = [
        _sum("Opening balance", opening, opening_before),
        _sum("Capital introduced", moves["introduced"], moves_before["introduced"]),
        _sum("Withdrawals", moves["withdrawn"], moves_before["withdrawn"]),
        _sum("Dues added by hand", moves["adjusted"], moves_before["adjusted"]),
        _sum("Profit or loss for the year", moves["profit"], moves_before["profit"]),
    ]
    return AnnualOut(
        start=start,
        end=end,
        previous_start=last_start,
        previous_end=last_end,
        income=_lines(_INCOME, result, result_before),
        total_income=_sum("Total income", income, income_before),
        expenses=_lines(_EXPENSES, result, result_before),
        total_expenses=_sum("Total expenses", spent, spent_before),
        profit=_sum("Profit before tax", income - spent, income_before - spent_before),
        capital=[x for x in capital if x.amount or x.previous],
        capital_closing=_sum("Owner's capital account", closing, closing_before),
        liabilities=_lines(_LIABILITIES, now, before),
        total_liabilities=_sum(
            "Total",
            closing + _total(now, _LIABILITIES),
            closing_before + _total(before, _LIABILITIES),
        ),
        assets=_lines(_ASSETS, now, before),
        total_assets=_sum("Total", _total(now, _ASSETS), _total(before, _ASSETS)),
    )

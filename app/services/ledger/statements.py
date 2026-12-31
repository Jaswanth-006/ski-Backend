"""Trial balance, profit & loss, balance sheet, account ledgers and the journal."""

from __future__ import annotations

import datetime as dt
import uuid
from decimal import Decimal
from itertools import groupby

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.schemas.accounting import (
    AccountLedgerOut,
    AccountRow,
    BalanceSheetOut,
    JournalEntryOut,
    JournalLineOut,
    LedgerRow,
    PartyBalance,
    ProfitLossOut,
    StatementRow,
    TradingOut,
    TrialBalanceOut,
)
from app.services.ledger import accounts as a

ZERO = Decimal(0)

_PARTY_NAMES = """(
    SELECT id, name FROM users
    UNION ALL SELECT id, name FROM customers
    UNION ALL SELECT id, name FROM people
    UNION ALL SELECT id, name FROM vendors
    UNION ALL SELECT id, name FROM expense_items
    UNION ALL SELECT id, name FROM accessories
    UNION ALL SELECT id, name FROM staff
    UNION ALL SELECT id, label FROM cylinder_types
    UNION ALL SELECT ba.id, b.name || ' · ' || ba.account_type
                     || COALESCE(' (' || ba.label || ')', '')
              FROM bank_accounts ba JOIN banks b ON b.id = ba.bank_id
)"""

_BALANCES = text(
    """
    SELECT c.code, c.name, c.type, COALESCE(SUM(l.debit - l.credit), 0) AS net
    FROM ledger_accounts c
    LEFT JOIN (journal_lines l JOIN journal_entries e ON e.id = l.entry_id
               AND e.entry_date BETWEEN :start AND :end) ON l.account_code = c.code
    GROUP BY c.code, c.name, c.type ORDER BY c.code
    """
)
# Stock entered as "already there" is opening stock, not a purchase.
_STOCK_PUT_IN = text(
    f"""
    SELECT SUM(l.credit - l.debit) FROM journal_lines l
    JOIN journal_entries e ON e.id = l.entry_id
    WHERE l.account_code = '{a.OPENING}' AND e.source_kind = 'stock'
      AND e.entry_date BETWEEN :start AND :end
    """
)
_BY_PARTY = text(
    f"""
    SELECT l.party_id, COALESCE(p.name, 'General') AS name, SUM(l.debit - l.credit) AS net
    FROM journal_lines l JOIN journal_entries e ON e.id = l.entry_id
    LEFT JOIN {_PARTY_NAMES} p ON p.id = l.party_id
    WHERE l.account_code = :code AND e.entry_date BETWEEN :start AND :end
    GROUP BY l.party_id, p.name HAVING SUM(l.debit - l.credit) <> 0
    ORDER BY p.name
    """
)
_LEDGER = text(
    f"""
    SELECT e.id, e.entry_date, e.narration, p.name AS party_name, l.debit, l.credit,
           e.reverses_id IS NOT NULL AS is_reversal
    FROM journal_lines l JOIN journal_entries e ON e.id = l.entry_id
    LEFT JOIN {_PARTY_NAMES} p ON p.id = l.party_id
    WHERE l.account_code = :code AND e.entry_date BETWEEN :start AND :end
      AND (CAST(:party AS uuid) IS NULL OR l.party_id = :party)
    ORDER BY e.entry_date, e.id, l.id
    """
)
_OPENING = text(
    "SELECT COALESCE(SUM(l.debit - l.credit), 0) FROM journal_lines l "
    "JOIN journal_entries e ON e.id = l.entry_id "
    "WHERE l.account_code = :code AND e.entry_date < :start "
    "AND (CAST(:party AS uuid) IS NULL OR l.party_id = :party)"
)
_JOURNAL = text(
    f"""
    SELECT e.id, e.entry_date, e.narration, e.source_kind, e.source_id, e.reverses_id,
           e.posted_at, l.account_code, c.name AS account_name, p.name AS party_name,
           l.debit, l.credit
    FROM (SELECT * FROM journal_entries
          WHERE entry_date BETWEEN :start AND :end
            AND (CAST(:before AS bigint) IS NULL OR id < :before)
          ORDER BY id DESC LIMIT :limit) e
    JOIN journal_lines l ON l.entry_id = e.id
    JOIN ledger_accounts c ON c.code = l.account_code
    LEFT JOIN {_PARTY_NAMES} p ON p.id = l.party_id
    ORDER BY e.id DESC, l.debit = 0, l.id
    """
)
_ACCOUNT = text("SELECT code, name, type FROM ledger_accounts WHERE code = :code")

_START = dt.date(1, 1, 1)


class AccountNotFound(Exception):
    pass


async def _nets(db: AsyncSession, start: dt.date, end: dt.date) -> list[AccountRow]:
    rows = (await db.execute(_BALANCES, {"start": start, "end": end})).mappings()
    return [
        AccountRow(
            code=r["code"],
            name=r["name"],
            type=r["type"],
            debit=max(Decimal(r["net"]), ZERO),
            credit=max(-Decimal(r["net"]), ZERO),
        )
        for r in rows
    ]


async def trial_balance(db: AsyncSession, as_of: dt.date) -> TrialBalanceOut:
    rows = await _nets(db, _START, as_of)
    return TrialBalanceOut(
        as_of=as_of,
        rows=rows,
        total_debit=sum((r.debit for r in rows), ZERO),
        total_credit=sum((r.credit for r in rows), ZERO),
    )


async def profit_loss(db: AsyncSession, start: dt.date, end: dt.date) -> ProfitLossOut:
    rows = await _nets(db, start, end)
    income = [
        StatementRow(code=r.code, name=r.name, amount=r.credit - r.debit)
        for r in rows
        if r.type == "income"
    ]
    cost = next((r.debit - r.credit for r in rows if r.code == a.COST_OF_SALES), ZERO)
    items = (await db.execute(_BY_PARTY, {"code": a.EXPENSES, "start": start, "end": end})).all()
    expenses = [
        StatementRow(code=a.EXPENSES, name=r.name, party_id=r.party_id, amount=r.net) for r in items
    ]
    expenses += [
        StatementRow(code=r.code, name=r.name, amount=r.debit - r.credit)
        for r in rows
        if r.code in (a.SALARIES, a.STOCK_LOSS, a.STOCK_CORRECTION) and r.debit != r.credit
    ]
    total_income = sum((r.amount for r in income), ZERO)
    sales = sum((r.amount for r in income if r.code != a.OTHER_INCOME), ZERO)
    total_expenses = sum((r.amount for r in expenses), ZERO)
    return ProfitLossOut(
        start=start,
        end=end,
        income=income,
        total_income=total_income,
        cost_of_sales=cost,
        gross_profit=sales - cost,
        expenses=expenses,
        total_expenses=total_expenses,
        net_profit=total_income - cost - total_expenses,
    )


async def _stock_value(db: AsyncSession, end: dt.date) -> Decimal:
    rows = await _nets(db, _START, end)
    return next((r.debit - r.credit for r in rows if r.code == a.STOCK), ZERO)


async def trading(db: AsyncSession, start: dt.date, end: dt.date) -> TradingOut:
    """The trading account: what the goods brought in against what they cost."""
    rows = {r.code: r.credit - r.debit for r in await _nets(db, start, end)}
    put_in = Decimal(await db.scalar(_STOCK_PUT_IN, {"start": start, "end": end}) or 0)
    opening = await _stock_value(db, start - dt.timedelta(days=1)) + put_in
    closing = await _stock_value(db, end)
    sales = rows.get(a.SALES, ZERO) + rows.get(a.DELIVERY_EXTRA, ZERO)
    cost = -rows.get(a.COST_OF_SALES, ZERO)
    # Lost and corrected stock is a loss of its own, so it must not make sales look dearer.
    lost = -rows.get(a.STOCK_LOSS, ZERO) - rows.get(a.STOCK_CORRECTION, ZERO)
    return TradingOut(
        start=start,
        end=end,
        opening_stock=opening,
        purchases=closing + cost + lost - opening,
        sales=sales,
        stock_lost=lost,
        closing_stock=closing,
        cost_of_sales=cost,
        gross_profit=sales - cost,
    )


async def balance_sheet(db: AsyncSession, as_of: dt.date) -> BalanceSheetOut:
    rows = await _nets(db, _START, as_of)

    def side(kind: str, sign: int) -> list[StatementRow]:
        return [
            StatementRow(code=r.code, name=r.name, amount=sign * (r.debit - r.credit))
            for r in rows
            if r.type == kind and r.debit != r.credit
        ]

    assets, liabilities, equity = side("asset", 1), side("liability", -1), side("equity", -1)
    profit = sum((r.credit - r.debit for r in rows if r.type in ("income", "expense")), ZERO)
    equity.append(StatementRow(code="", name="Profit so far", amount=profit))

    def total(items: list[StatementRow]) -> Decimal:
        return sum((x.amount for x in items), ZERO)

    return BalanceSheetOut(
        as_of=as_of,
        assets=assets,
        total_assets=total(assets),
        liabilities=liabilities,
        total_liabilities=total(liabilities),
        equity=equity,
        total_equity=total(equity),
    )


async def account_ledger(
    db: AsyncSession, code: str, start: dt.date, end: dt.date, party_id: uuid.UUID | None
) -> AccountLedgerOut:
    account = (await db.execute(_ACCOUNT, {"code": code})).first()
    if account is None:
        raise AccountNotFound()
    params = {"code": code, "start": start, "end": end, "party": party_id}
    opening = Decimal(
        await db.scalar(_OPENING, {"code": code, "start": start, "party": party_id}) or 0
    )
    running, rows = opening, []
    for r in (await db.execute(_LEDGER, params)).mappings():
        running += r["debit"] - r["credit"]
        rows.append(
            LedgerRow(
                entry_id=r["id"],
                entry_date=r["entry_date"],
                narration=r["narration"],
                party_name=r["party_name"],
                debit=r["debit"],
                credit=r["credit"],
                balance=running,
                is_reversal=r["is_reversal"],
            )
        )
    parties = (await db.execute(_BY_PARTY, {"code": code, "start": _START, "end": end})).all()
    return AccountLedgerOut(
        code=account.code,
        name=account.name,
        type=account.type,
        start=start,
        end=end,
        opening=opening,
        rows=rows,
        total_debit=sum((x.debit for x in rows), ZERO),
        total_credit=sum((x.credit for x in rows), ZERO),
        closing=running,
        parties=[PartyBalance(party_id=p.party_id, name=p.name, balance=p.net) for p in parties],
    )


async def journal(
    db: AsyncSession, start: dt.date, end: dt.date, limit: int, before_id: int | None
) -> list[JournalEntryOut]:
    params = {"start": start, "end": end, "limit": limit, "before": before_id}
    rows = (await db.execute(_JOURNAL, params)).mappings().all()
    out = []
    for _, group in groupby(rows, key=lambda r: r["id"]):
        lines = list(group)
        head = lines[0]
        out.append(
            JournalEntryOut(
                id=head["id"],
                entry_date=head["entry_date"],
                narration=head["narration"],
                source_kind=head["source_kind"],
                source_id=head["source_id"],
                reverses_id=head["reverses_id"],
                posted_at=head["posted_at"],
                lines=[
                    JournalLineOut(
                        account_code=x["account_code"],
                        account_name=x["account_name"],
                        party_name=x["party_name"],
                        debit=x["debit"],
                        credit=x["credit"],
                    )
                    for x in lines
                ],
            )
        )
    return out

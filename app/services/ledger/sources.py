"""What each record should have in the journal, worked out from the record itself.

Every function returns ``None`` when the record has nothing to post (deleted, cancelled, not
approved). The rules mirror how the cashier box, bank, vendor and dues balances are counted,
so the ledger and those screens must always agree (services/alerts checks that they do).
"""

from __future__ import annotations

import datetime as dt
import uuid
from dataclasses import dataclass
from decimal import Decimal

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import (
    BankAccount,
    CashLedger,
    CustomerBalance,
    DeliveryBalance,
    Expense,
    MoneyMovement,
    Person,
    Sale,
    SaleLine,
    Transfer,
    Vendor,
)
from app.services.ledger import accounts as a

# Opening balances have no date of their own: they are what was there before the app.
BEFORE_APP = dt.date(2000, 1, 1)


@dataclass(frozen=True)
class Posting:
    entry_date: dt.date
    narration: str
    lines: a.Lines


def _box(method: str | None) -> str:
    """Notes or UPI: the box counts anything that isn't 'cash' as not being notes."""
    return a.CASH if method == "cash" else a.UPI_IN_BOX


async def _person_account(db: AsyncSession, person_id: uuid.UUID | None) -> str:
    kind = await db.scalar(select(Person.kind).where(Person.id == person_id))
    return a.CREDITORS if kind == "creditor" else a.DEBTORS


async def _transfer_lines(db: AsyncSession, t: Transfer, lines: a.Lines) -> None:
    if t.dest_kind == "bank_account":
        a.add(lines, a.BANK, t.amount, t.dest_bank_account_id)
    elif t.dest_kind == "vendor":
        a.add(lines, a.VENDOR, t.amount, t.dest_vendor_id)
    elif t.dest_kind == "person":
        a.add(lines, await _person_account(db, t.dest_person_id), t.amount, t.dest_person_id)
    elif t.dest_kind == "purchase":
        a.add(lines, a.COST_NOT_ENTERED, t.amount)
    else:
        a.add(lines, _box(t.method), t.amount)

    if t.source_kind == "bank_account":
        a.add(lines, a.BANK, -t.amount, t.source_bank_account_id)
    elif t.source_kind == "vendor":
        a.add(lines, a.VENDOR, -t.amount, t.source_vendor_id)
    elif t.source_kind == "person":
        a.add(lines, await _person_account(db, t.source_person_id), -t.amount, t.source_person_id)
    elif t.source_kind == "online":
        a.add(lines, a.ONLINE_UNPICKED, -t.amount)
    else:
        a.add(lines, _box(t.method), -t.amount)


async def sale(db: AsyncSession, ref: str) -> Posting | None:
    s = await db.get(Sale, uuid.UUID(ref))
    if s is None or s.status != "approved":
        return None
    lines: a.Lines = {}
    received = await db.execute(
        select(CashLedger.kind, func.sum(CashLedger.amount))
        .where(CashLedger.sale_id == s.id)
        .group_by(CashLedger.kind)
    )
    accounts = {"cash": a.CASH, "upi": a.UPI_IN_BOX, "online": a.ONLINE_UNPICKED}
    for kind, amount in received:
        if kind in accounts:
            a.add(lines, accounts[kind], amount)
    # UPI sent to a bank account, online paid to the vendor.
    for t in await db.scalars(select(Transfer).where(Transfer.sale_id == s.id)):
        await _transfer_lines(db, t, lines)
    for e in await db.scalars(select(Expense).where(Expense.sale_id == s.id)):
        a.add(lines, a.EXPENSES, e.amount, e.item_id)
    owed = Decimal(0)
    for d in await db.scalars(select(DeliveryBalance).where(DeliveryBalance.sale_id == s.id)):
        a.add(lines, a.DELIVERY_DUES, d.amount, d.delivery_id)
        owed += d.amount
    for c in await db.scalars(select(CustomerBalance).where(CustomerBalance.sale_id == s.id)):
        a.add(lines, a.CUSTOMER_DUES, c.amount, c.customer_id)
        owed += c.amount
    # Old sales: the due exists as an entry of its own, credited to "dues added by hand".
    a.add(lines, a.DUES_BY_HAND, s.balance_total - owed)
    for ln in await db.scalars(select(SaleLine).where(SaleLine.sale_id == s.id)):
        a.add(lines, a.SALES, -ln.unit_price * ln.qty, ln.cylinder_type_id)
        a.add(lines, a.DELIVERY_EXTRA, -ln.other_sales_per_unit * ln.qty, s.delivery_id)
    # New sales always tally; an old one that doesn't is shown, never hidden.
    a.add(lines, a.UNEXPLAINED, -sum(lines.values(), Decimal(0)))
    return Posting(s.business_date, f"Sale · invoice {s.invoice_no or '—'}", lines)


async def expense(db: AsyncSession, ref: str) -> Posting | None:
    e = await db.get(Expense, uuid.UUID(ref))
    if e is None or e.sale_id is not None:
        return None  # a route expense is part of its sale
    lines: a.Lines = {}
    a.add(lines, a.EXPENSES, e.amount, e.item_id)
    if e.bank_account_id is not None:
        a.add(lines, a.BANK, -e.amount, e.bank_account_id)
    else:
        a.add(lines, _box(e.method), -e.amount)
    return Posting(e.business_date, f"Expense{f' · {e.note}' if e.note else ''}", lines)


async def transfer(db: AsyncSession, ref: str) -> Posting | None:
    t = await db.get(Transfer, uuid.UUID(ref))
    if t is None or t.sale_id is not None:
        return None  # a sale's own deposits are part of the sale
    lines: a.Lines = {}
    await _transfer_lines(db, t, lines)
    what = "Purchase" if t.dest_kind == "purchase" else "Deposit"
    return Posting(t.business_date, f"{what}{f' · {t.note}' if t.note else ''}", lines)


def _dues(
    row: DeliveryBalance | CustomerBalance, account: str, party: uuid.UUID, who: str
) -> Posting | None:
    if row.sale_id is not None:
        return None
    lines: a.Lines = {}
    charge = row.kind == "charge"
    a.add(lines, account, row.amount if charge else -row.amount, party)
    if charge:
        a.add(lines, a.DUES_BY_HAND, -row.amount)
    else:
        a.add(lines, _box(row.method), row.amount)
    return Posting(row.entry_date, f"{who} {'due added' if charge else 'paid back'}", lines)


async def delivery_balance(db: AsyncSession, ref: str) -> Posting | None:
    row = await db.get(DeliveryBalance, uuid.UUID(ref))
    return None if row is None else _dues(row, a.DELIVERY_DUES, row.delivery_id, "Delivery boy")


async def customer_balance(db: AsyncSession, ref: str) -> Posting | None:
    row = await db.get(CustomerBalance, uuid.UUID(ref))
    return None if row is None else _dues(row, a.CUSTOMER_DUES, row.customer_id, "Customer")


async def opening(db: AsyncSession, ref: str) -> Posting | None:
    table, _, raw = ref.partition(":")
    key = uuid.UUID(raw)
    lines: a.Lines = {}
    if table == "bank_accounts":
        acc = await db.get(BankAccount, key)
        if acc is None:
            return None
        a.add(lines, a.BANK, acc.opening_balance, key)
    elif table == "vendors":
        vendor = await db.get(Vendor, key)
        if vendor is None:
            return None
        a.add(lines, a.VENDOR, vendor.opening_balance, key)
    else:
        person = await db.get(Person, key)
        if person is None:
            return None
        if person.kind == "creditor":
            a.add(lines, a.CREDITORS, -person.opening_balance, key)
        else:
            a.add(lines, a.DEBTORS, person.opening_balance, key)
    a.add(lines, a.OPENING, -sum(lines.values(), Decimal(0)))
    return Posting(BEFORE_APP, "Opening balance", lines)


_MOVEMENTS = {
    "opening_cash": ("Starting cash in the box", a.OPENING),
    "owner_in": ("Owner put money in", a.OWNER_IN),
    "owner_out": ("Owner took money out", a.OWNER_OUT),
    "other_income": ("Other income", a.OTHER_INCOME),
    "advance": ("Staff advance", a.STAFF_ADVANCES),
    "advance_back": ("Staff advance paid back", a.STAFF_ADVANCES),
    "salary": ("Salary", a.SALARIES),
}
_MONEY_IN = ("opening_cash", "owner_in", "other_income", "advance_back")


async def money_movement(db: AsyncSession, ref: str) -> Posting | None:
    m = await db.get(MoneyMovement, uuid.UUID(ref))
    if m is None:
        return None
    what, account = _MOVEMENTS[m.kind]
    lines: a.Lines = {}
    place = a.BANK if m.bank_account_id else _box(m.method)
    if m.kind in _MONEY_IN:
        a.add(lines, place, m.amount, m.bank_account_id)
        a.add(lines, account, -m.amount, m.staff_id)
    else:
        a.add(lines, account, m.amount, m.staff_id)
        a.add(lines, a.STAFF_ADVANCES, -m.advance_cut, m.staff_id)
        a.add(lines, place, m.advance_cut - m.amount, m.bank_account_id)
    return Posting(m.business_date, f"{what}{f' · {m.note}' if m.note else ''}", lines)


BUILDERS = {
    "sale": sale,
    "expense": expense,
    "transfer": transfer,
    "delivery_balance": delivery_balance,
    "customer_balance": customer_balance,
    "opening": opening,
    "money_movement": money_movement,
}

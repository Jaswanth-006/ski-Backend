"""Deposit / transfer service.

Records money moving from a source (cashier box, bank account or person) to a destination
(vendor, person, bank account or cashier box). An ac4 purchase is a transfer out of the
vendor's balance (vendor → purchase). Bank-account, vendor and person balances are
derived from these rows plus each one's opening balance; the cashier box
(services/cashier_box.py) subtracts box-sourced transfers and adds transfers into it.
Insufficient balance is allowed (accounting, not real banking) — the UI simply warns.
"""

from __future__ import annotations

import datetime as dt
import uuid
from decimal import Decimal

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import Bank, BankAccount, Expense, Person, Transfer, Vendor
from app.schemas.transfers import TransferCreate, TransferOut
from app.services import audit, ledger, money_movements


class InvalidReference(Exception):
    """A referenced bank account, vendor or person does not exist."""


async def _account_label(db: AsyncSession, account_id: uuid.UUID) -> str:
    row = (
        await db.execute(
            select(Bank.name, BankAccount.account_type, BankAccount.label)
            .join(BankAccount, BankAccount.bank_id == Bank.id)
            .where(BankAccount.id == account_id)
        )
    ).first()
    if row is None:
        return "—"
    bank_name, account_type, label = row
    return f"{bank_name} · {account_type}" + (f" ({label})" if label else "")


async def _person_label(db: AsyncSession, person_id: uuid.UUID | None) -> str:
    if person_id is None:
        return "—"
    name = await db.scalar(select(Person.name).where(Person.id == person_id))
    return name or "—"


async def _source_label(db: AsyncSession, t: Transfer) -> str:
    if t.source_kind == "cashier_box":
        return "Cashier box"
    if t.source_kind == "online":
        return "Customers (online)"
    if t.source_kind == "person":
        return await _person_label(db, t.source_person_id)
    if t.source_kind == "vendor":
        name = await db.scalar(select(Vendor.name).where(Vendor.id == t.source_vendor_id))
        return name or "—"
    assert t.source_bank_account_id is not None
    return await _account_label(db, t.source_bank_account_id)


async def _dest_label(db: AsyncSession, t: Transfer) -> str:
    if t.dest_kind == "vendor":
        assert t.dest_vendor_id is not None
        name = await db.scalar(select(Vendor.name).where(Vendor.id == t.dest_vendor_id))
        return name or "—"
    if t.dest_kind == "bank_account":
        assert t.dest_bank_account_id is not None
        return await _account_label(db, t.dest_bank_account_id)
    if t.dest_kind == "cashier_box":
        return "Cashier box"
    if t.dest_kind == "purchase":
        return "Purchase"
    if t.dest_person_id is not None:
        return await _person_label(db, t.dest_person_id)
    return t.dest_person_name or "—"


async def _to_out(db: AsyncSession, t: Transfer) -> TransferOut:
    return TransferOut(
        id=t.id,
        business_date=t.business_date,
        amount=t.amount,
        source_kind=t.source_kind,
        source_label=await _source_label(db, t),
        source_person_id=t.source_person_id,
        dest_kind=t.dest_kind,
        dest_label=await _dest_label(db, t),
        dest_person_id=t.dest_person_id,
        method=t.method,
        note=t.note,
        sale_id=t.sale_id,
        balance_entry_id=t.balance_entry_id,
        stock_entry_id=t.stock_entry_id,
        created_at=t.created_at,
    )


async def create_transfer(
    db: AsyncSession, data: TransferCreate, actor_id: uuid.UUID
) -> TransferOut:
    # Validate referenced entities exist.
    if data.source_kind == "bank_account":
        if await db.get(BankAccount, data.source_bank_account_id) is None:
            raise InvalidReference("source account")
    if data.source_kind == "person" and await db.get(Person, data.source_person_id) is None:
        raise InvalidReference("person")
    if data.dest_kind == "person" and await db.get(Person, data.dest_person_id) is None:
        raise InvalidReference("person")
    if data.dest_kind == "vendor" and await db.get(Vendor, data.dest_vendor_id) is None:
        raise InvalidReference("vendor")
    if (
        data.dest_kind == "bank_account"
        and await db.get(BankAccount, data.dest_bank_account_id) is None
    ):
        raise InvalidReference("destination account")

    t = Transfer(
        business_date=data.business_date,
        amount=data.amount,
        source_kind=data.source_kind,
        source_bank_account_id=data.source_bank_account_id,
        source_person_id=data.source_person_id,
        dest_kind=data.dest_kind,
        dest_vendor_id=data.dest_vendor_id,
        dest_bank_account_id=data.dest_bank_account_id,
        dest_person_id=data.dest_person_id,
        method=data.method,
        note=data.note,
        created_by=actor_id,
    )
    db.add(t)
    await db.flush()
    await audit.write(
        db,
        actor_id,
        "transfer.create",
        "transfer",
        t.id,
        new={"amount": str(data.amount), "source": data.source_kind, "dest": data.dest_kind},
    )
    await ledger.commit(db)
    await db.refresh(t)
    return await _to_out(db, t)


async def upi_to_bank(
    db: AsyncSession,
    *,
    account_id: uuid.UUID,
    amount: Decimal,
    on: dt.date,
    note: str,
    balance_entry_id: uuid.UUID,
    created_by: uuid.UUID,
) -> None:
    """A UPI repayment counted into the cashier box, sent on to a bank account (no commit)."""
    if await db.get(BankAccount, account_id) is None:
        raise InvalidReference("bank account")
    db.add(
        Transfer(
            business_date=on,
            amount=amount,
            source_kind="cashier_box",
            dest_kind="bank_account",
            dest_bank_account_id=account_id,
            method="upi",
            note=note,
            balance_entry_id=balance_entry_id,
            created_by=created_by,
        )
    )


async def payments_for_entries(
    db: AsyncSession, entry_ids: list[uuid.UUID]
) -> dict[uuid.UUID, tuple[Decimal, str, uuid.UUID | None]]:
    """Money recorded with ac4 entries: entry id → (total, "IOC → Purchase", vendor id).
    Older entries carry a payment instead ("Cashier box → IOC")."""
    if not entry_ids:
        return {}
    rows = await db.scalars(select(Transfer).where(Transfer.stock_entry_id.in_(entry_ids)))
    out: dict[uuid.UUID, tuple[Decimal, str, uuid.UUID | None]] = {}
    for t in rows:
        assert t.stock_entry_id is not None
        label = f"{await _source_label(db, t)} → {await _dest_label(db, t)}"
        prev = out.get(t.stock_entry_id)
        total = t.amount + (prev[0] if prev else Decimal(0))
        out[t.stock_entry_id] = (total, label, t.source_vendor_id)
    return out


async def list_transfers(
    db: AsyncSession, start: dt.date | None = None, end: dt.date | None = None
) -> list[TransferOut]:
    stmt = select(Transfer)
    if start is not None:
        stmt = stmt.where(Transfer.business_date >= start)
    if end is not None:
        stmt = stmt.where(Transfer.business_date <= end)
    rows = list(await db.scalars(stmt.order_by(Transfer.created_at.desc())))
    return [await _to_out(db, t) for t in rows]


async def bank_account_balances(db: AsyncSession) -> dict[uuid.UUID, Decimal]:
    """Per-account movement = money in (transfers into it) − money out (add the opening)."""
    balances: dict[uuid.UUID, Decimal] = {}
    into = await db.execute(
        select(Transfer.dest_bank_account_id, func.sum(Transfer.amount))
        .where(Transfer.dest_kind == "bank_account")
        .group_by(Transfer.dest_bank_account_id)
    )
    for acc_id, total in into:
        if acc_id is not None:
            balances[acc_id] = Decimal(total)
    out = await db.execute(
        select(Transfer.source_bank_account_id, func.sum(Transfer.amount))
        .where(Transfer.source_kind == "bank_account")
        .group_by(Transfer.source_bank_account_id)
    )
    for acc_id, total in out:
        if acc_id is not None:
            balances[acc_id] = balances.get(acc_id, Decimal(0)) - Decimal(total)
    spent = await db.execute(
        select(Expense.bank_account_id, func.sum(Expense.amount))
        .where(Expense.bank_account_id.is_not(None))
        .group_by(Expense.bank_account_id)
    )
    for acc_id, total in spent:
        if acc_id is not None:
            balances[acc_id] = balances.get(acc_id, Decimal(0)) - Decimal(total)
    for acc_id, net in (await money_movements.bank_flows(db)).items():
        balances[acc_id] = balances.get(acc_id, Decimal(0)) + net
    return balances


async def vendor_paid(db: AsyncSession) -> dict[uuid.UUID, Decimal]:
    """Per-vendor total paid through deposits in the app (add the opening)."""
    rows = await db.execute(
        select(Transfer.dest_vendor_id, func.sum(Transfer.amount))
        .where(Transfer.dest_kind == "vendor")
        .group_by(Transfer.dest_vendor_id)
    )
    return {vid: Decimal(total) for vid, total in rows if vid is not None}


async def vendor_used(db: AsyncSession) -> dict[uuid.UUID, Decimal]:
    """Per-vendor total taken by ac4 purchases."""
    rows = await db.execute(
        select(Transfer.source_vendor_id, func.sum(Transfer.amount))
        .where(Transfer.source_kind == "vendor")
        .group_by(Transfer.source_vendor_id)
    )
    return {vid: Decimal(total) for vid, total in rows if vid is not None}


async def person_flows(db: AsyncSession) -> dict[uuid.UUID, tuple[Decimal, Decimal]]:
    """Per-person (given to them, received from them)."""
    flows: dict[uuid.UUID, tuple[Decimal, Decimal]] = {}
    given = await db.execute(
        select(Transfer.dest_person_id, func.sum(Transfer.amount))
        .where(Transfer.dest_kind == "person")
        .group_by(Transfer.dest_person_id)
    )
    for pid, total in given:
        if pid is not None:
            flows[pid] = (Decimal(total), Decimal(0))
    received = await db.execute(
        select(Transfer.source_person_id, func.sum(Transfer.amount))
        .where(Transfer.source_kind == "person")
        .group_by(Transfer.source_person_id)
    )
    for pid, total in received:
        if pid is not None:
            g, _ = flows.get(pid, (Decimal(0), Decimal(0)))
            flows[pid] = (g, Decimal(total))
    return flows

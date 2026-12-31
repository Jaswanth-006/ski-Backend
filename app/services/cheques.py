"""Cheque register: received and given, until each one clears, bounces or is cancelled.

A cheque is not money until it clears, so nothing touches the books before that. Clearing it
makes the ordinary entry (a customer's repayment, a deposit, a payment or an expense), so
balances, bank matching and the ledger need no special case. If it bounces after all, or the
step is undone, that entry is removed: the due comes back and the books keep the reversal.
"""

from __future__ import annotations

import datetime as dt
import uuid
from typing import Any

from sqlalchemy import delete, select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import (
    BankAccount,
    Cheque,
    Customer,
    CustomerBalance,
    Expense,
    ExpenseItem,
    Person,
    Transfer,
    User,
    Vendor,
)
from app.schemas.cheques import ChequeCreate, ChequeMove, ChequeOut
from app.services import audit, day_lock, ledger, transfers

_ALLOWED: dict[tuple[str, str], tuple[str, ...]] = {
    ("received", "pending"): ("deposited", "cancelled"),
    ("received", "deposited"): ("cleared", "bounced", "cancelled"),
    ("received", "cleared"): ("bounced",),
    ("given", "pending"): ("cleared", "bounced", "cancelled"),
    ("given", "cleared"): ("bounced",),
}
_COLUMN = {
    "customer": "customer_id",
    "person": "person_id",
    "vendor": "vendor_id",
    "expense": "expense_item_id",
}
_MODEL: dict[str, Any] = {
    "customer": Customer,
    "person": Person,
    "vendor": Vendor,
    "expense": ExpenseItem,
}
_ALREADY = "This cheque is already in the register. Check the cheque number."

_SELECT = """
    SELECT c.id, c.direction, c.cheque_no, c.cheque_date, c.entry_date, c.amount,
           CASE WHEN c.customer_id IS NOT NULL THEN 'customer'
                WHEN c.person_id IS NOT NULL THEN 'person'
                WHEN c.vendor_id IS NOT NULL THEN 'vendor' ELSE 'expense' END AS party_kind,
           COALESCE(c.customer_id, c.person_id, c.vendor_id, c.expense_item_id) AS party_id,
           COALESCE(cu.name, p.name, v.name, i.name) AS party_name,
           c.drawn_on, c.bank_account_id,
           b.name || ' · ' || ba.account_type || COALESCE(' (' || ba.label || ')', '')
               AS bank_account_name,
           c.note, c.status, c.deposited_on, c.settled_on, c.reason,
           (c.cheque_date + interval '3 months')::date AS valid_until
    FROM cheques c
    LEFT JOIN customers cu ON cu.id = c.customer_id
    LEFT JOIN people p ON p.id = c.person_id
    LEFT JOIN vendors v ON v.id = c.vendor_id
    LEFT JOIN expense_items i ON i.id = c.expense_item_id
    LEFT JOIN bank_accounts ba ON ba.id = c.bank_account_id
    LEFT JOIN banks b ON b.id = ba.bank_id
"""
_ONE = text(f"{_SELECT} WHERE c.id = :id")
# Everything still open, whatever its age, and what was settled in the range.
_LIST = text(
    f"""
    {_SELECT}
    WHERE c.status IN ('pending','deposited') OR c.settled_on BETWEEN :start AND :end
    ORDER BY (c.status IN ('pending','deposited')) DESC,
             CASE WHEN c.status IN ('pending','deposited') THEN c.cheque_date END,
             c.settled_on DESC, c.cheque_no
    """
)


class NotFound(Exception):
    pass


class Refused(Exception):
    """The message tells the user why."""


async def _out(db: AsyncSession, cheque_id: uuid.UUID) -> ChequeOut:
    return ChequeOut(**(await db.execute(_ONE, {"id": cheque_id})).mappings().one())


async def list_cheques(db: AsyncSession, start: dt.date, end: dt.date) -> list[ChequeOut]:
    rows = (await db.execute(_LIST, {"start": start, "end": end})).mappings()
    return [ChequeOut(**r) for r in rows]


async def create(db: AsyncSession, data: ChequeCreate, actor: User) -> ChequeOut:
    await day_lock.ensure_open(db, data.entry_date, actor)
    if await db.get(_MODEL[data.party_kind], data.party_id) is None:
        raise NotFound(f"{data.party_kind} not found")
    if data.bank_account_id and await db.get(BankAccount, data.bank_account_id) is None:
        raise NotFound("bank account not found")
    row = Cheque(
        **data.model_dump(exclude={"party_kind", "party_id"}),
        **{_COLUMN[data.party_kind]: data.party_id},
        created_by=actor.id,
    )
    db.add(row)
    try:
        await db.flush()
    except IntegrityError as exc:
        await db.rollback()
        raise Refused(_ALREADY) from exc
    out = await _out(db, row.id)
    if data.entry_date > out.valid_until:
        await db.rollback()
        raise Refused("This cheque is more than three months old. Banks don't take it any more.")
    await audit.write(
        db, actor.id, "cheque.create", "cheque", row.id, new=data.model_dump(mode="json")
    )
    await db.commit()
    return out


def _check_date(row: Cheque, move: ChequeMove, valid_until: dt.date) -> None:
    since = max(d for d in (row.entry_date, row.deposited_on) if d is not None)
    if row.status == "cleared" and row.settled_on is not None:
        since = max(since, row.settled_on)
    if move.on < since:
        raise Refused(f"The date can't be before {since:%d-%m-%Y}, the step before this one.")
    if move.status not in ("deposited", "cleared"):
        return
    if move.on < row.cheque_date:
        raise Refused(f"The bank takes this cheque only from {row.cheque_date:%d-%m-%Y}.")
    if row.status == "pending" and move.on > valid_until:
        raise Refused(
            f"This cheque was good only until {valid_until:%d-%m-%Y}. Cancel it and ask for a "
            "new one."
        )


async def _make_entry(db: AsyncSession, row: Cheque, on: dt.date, actor: uuid.UUID) -> None:
    """The ordinary entry a cleared cheque stands for."""
    assert row.bank_account_id is not None
    note = f"Cheque {row.cheque_no}" + (f" · {row.note}" if row.note else "")
    entry_id = uuid.uuid4()
    entry: CustomerBalance | Expense | Transfer
    if row.customer_id is not None:
        row.entry_kind = "customer_balance"
        entry = CustomerBalance(
            id=entry_id,
            customer_id=row.customer_id,
            amount=row.amount,
            entry_date=on,
            kind="repayment",
            method="upi",  # not notes: it goes through to the bank in the same step
            note=note,
            created_by=actor,
        )
    elif row.expense_item_id is not None:
        row.entry_kind = "expense"
        entry = Expense(
            id=entry_id,
            business_date=on,
            item_id=row.expense_item_id,
            amount=row.amount,
            method="digital",
            bank_account_id=row.bank_account_id,
            note=note,
            created_by=actor,
        )
    else:
        row.entry_kind = "transfer"
        entry = Transfer(
            id=entry_id,
            business_date=on,
            amount=row.amount,
            method="cheque",
            note=note,
            created_by=actor,
        )
        if row.direction == "received":
            entry.source_kind, entry.source_person_id = "person", row.person_id
            entry.dest_kind, entry.dest_bank_account_id = "bank_account", row.bank_account_id
        else:
            entry.source_kind, entry.source_bank_account_id = "bank_account", row.bank_account_id
            entry.dest_kind = "vendor" if row.vendor_id else "person"
            entry.dest_vendor_id, entry.dest_person_id = row.vendor_id, row.person_id
    row.entry_id = entry_id
    db.add(entry)
    if row.customer_id is not None:
        await transfers.upi_to_bank(
            db,
            account_id=row.bank_account_id,
            amount=row.amount,
            on=on,
            note=note,
            balance_entry_id=entry_id,
            created_by=actor,
        )


async def _drop_entry(db: AsyncSession, row: Cheque) -> None:
    entry_id, kind = row.entry_id, row.entry_kind
    row.entry_id = row.entry_kind = None
    with db.no_autoflush:  # "cleared" and its entry must leave the row together
        if kind == "customer_balance":
            await db.execute(delete(Transfer).where(Transfer.balance_entry_id == entry_id))
            await db.execute(delete(CustomerBalance).where(CustomerBalance.id == entry_id))
        elif kind == "expense":
            await db.execute(delete(Expense).where(Expense.id == entry_id))
        elif kind == "transfer":
            await db.execute(delete(Transfer).where(Transfer.id == entry_id))


async def _load(db: AsyncSession, cheque_id: uuid.UUID) -> Cheque:
    row = await db.scalar(select(Cheque).where(Cheque.id == cheque_id).with_for_update())
    if row is None:
        raise NotFound("cheque not found")
    return row


def _snapshot(row: Cheque) -> dict[str, Any]:
    return {
        "cheque_no": row.cheque_no,
        "amount": str(row.amount),
        "status": row.status,
        "bank_account_id": str(row.bank_account_id) if row.bank_account_id else None,
        "deposited_on": str(row.deposited_on) if row.deposited_on else None,
        "settled_on": str(row.settled_on) if row.settled_on else None,
        "reason": row.reason,
    }


async def _save(
    db: AsyncSession, row: Cheque, action: str, old: dict[str, Any], actor: User
) -> ChequeOut:
    await audit.write(db, actor.id, action, "cheque", row.id, old=old, new=_snapshot(row))
    try:
        await db.flush()
    except IntegrityError as exc:
        await db.rollback()
        raise Refused(_ALREADY) from exc
    cheque_id = row.id
    await ledger.commit(db)
    return await _out(db, cheque_id)


async def move(db: AsyncSession, cheque_id: uuid.UUID, data: ChequeMove, actor: User) -> ChequeOut:
    await day_lock.ensure_open(db, data.on, actor)
    row = await _load(db, cheque_id)
    if data.status not in _ALLOWED.get((row.direction, row.status), ()):
        raise Refused(f"This cheque is {row.status}, so it can't be marked {data.status}.")
    _check_date(row, data, (await _out(db, row.id)).valid_until)
    if data.bank_account_id and await db.get(BankAccount, data.bank_account_id) is None:
        raise NotFound("bank account not found")
    old = _snapshot(row)
    if row.status == "cleared" and row.settled_on is not None:
        await day_lock.ensure_unlocked(db, row.settled_on, actor)
        await _drop_entry(db, row)
    row.status = data.status
    row.reason = data.reason
    if data.status == "deposited":
        row.deposited_on, row.bank_account_id = data.on, data.bank_account_id
    else:
        row.settled_on = data.on
    if data.status == "cleared":
        await _make_entry(db, row, data.on, actor.id)
    return await _save(db, row, f"cheque.{data.status}", old, actor)


async def undo(db: AsyncSession, cheque_id: uuid.UUID, reason: str, actor: User) -> ChequeOut:
    """The last step was marked by mistake: put the cheque back one step."""
    row = await _load(db, cheque_id)
    if row.status == "pending":
        raise Refused("There is no step to undo. Cancel the cheque if it was entered by mistake.")
    on = row.deposited_on if row.status == "deposited" else row.settled_on
    if on is not None:
        await day_lock.ensure_unlocked(db, on, actor)
    old = _snapshot(row)
    await _drop_entry(db, row)
    if row.status == "deposited" or row.deposited_on is None:
        row.status, row.deposited_on = "pending", None
        if row.direction == "received":
            row.bank_account_id = None
    else:
        row.status = "deposited"
    row.settled_on, row.reason = None, None
    out = await _save(db, row, "cheque.undo", {**old, "undo_reason": reason}, actor)
    return out

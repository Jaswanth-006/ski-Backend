"""Starting cash, owner's money in and out, staff advances and salaries (owner only).

A mistake is edited or deleted, with a reason; the books keep a reversal of the old entry.
"""

from __future__ import annotations

import datetime as dt
import uuid
from decimal import Decimal

from sqlalchemy import case, func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import BankAccount, MoneyMovement, Staff
from app.schemas.money_movements import (
    MoneyMovementCreate,
    MoneyMovementEdit,
    MoneyMovementOut,
    StaffCreate,
    StaffOut,
    StaffUpdate,
)
from app.services import audit, ledger

ZERO = Decimal(0)


class NotFound(Exception):
    """No such entry or staff member."""


class Refused(Exception):
    """The entry would make no sense; the message says why."""


_ADVANCE_LEFT = func.coalesce(
    func.sum(
        case(
            (MoneyMovement.kind == "advance", MoneyMovement.amount),
            (MoneyMovement.kind == "advance_back", -MoneyMovement.amount),
            else_=-MoneyMovement.advance_cut,
        )
    ),
    0,
)


async def _lock_staff(db: AsyncSession, staff_id: uuid.UUID) -> Decimal:
    """Hold the staff member so two entries can't use the same advance; returns what is left."""
    if await db.scalar(select(Staff.id).where(Staff.id == staff_id).with_for_update()) is None:
        raise NotFound("staff member not found")
    left = await db.scalar(select(_ADVANCE_LEFT).where(MoneyMovement.staff_id == staff_id))
    return Decimal(left or 0)


def _out(row: MoneyMovement, staff_name: str | None) -> MoneyMovementOut:
    return MoneyMovementOut.model_validate(
        {
            **{f: getattr(row, f) for f in MoneyMovementOut.model_fields if f != "staff_name"},
            "staff_name": staff_name,
        }
    )


def _snapshot(row: MoneyMovement) -> dict[str, str | None]:
    return {
        "date": row.business_date.isoformat(),
        "kind": row.kind,
        "amount": str(row.amount),
        "advance_cut": str(row.advance_cut),
        "method": row.method,
        "bank_account_id": str(row.bank_account_id) if row.bank_account_id else None,
        "staff_id": str(row.staff_id) if row.staff_id else None,
        "note": row.note,
    }


async def create(db: AsyncSession, data: MoneyMovementCreate, actor: uuid.UUID) -> MoneyMovementOut:
    if data.bank_account_id and await db.get(BankAccount, data.bank_account_id) is None:
        raise NotFound("bank account not found")
    if data.staff_id is not None:
        left = await _lock_staff(db, data.staff_id)
        used = data.amount if data.kind == "advance_back" else data.advance_cut
        if used > left:
            raise Refused(f"Only ₹{left} of advance is left to take back.")
    row = MoneyMovement(**data.model_dump(), created_by=actor)
    db.add(row)
    try:
        await db.flush()
    except IntegrityError as exc:
        await db.rollback()
        raise Refused(
            "The starting cash is already entered. Delete it first to change it."
        ) from exc
    await audit.write(db, actor, f"money.{data.kind}", "money_movement", row.id, new=_snapshot(row))
    await ledger.commit(db)
    await db.refresh(row)
    name = await db.scalar(select(Staff.name).where(Staff.id == row.staff_id))
    return _out(row, name)


async def edit(
    db: AsyncSession, movement_id: uuid.UUID, data: MoneyMovementEdit, actor: uuid.UUID
) -> MoneyMovementOut:
    row = await db.scalar(
        select(MoneyMovement).where(MoneyMovement.id == movement_id).with_for_update()
    )
    if row is None:
        raise NotFound("entry not found")
    if data.bank_account_id and await db.get(BankAccount, data.bank_account_id) is None:
        raise NotFound("bank account not found")
    # Always in the same order, so two edits can't wait for each other for ever.
    people = sorted({s for s in (row.staff_id, data.staff_id) if s is not None})
    for staff_id in people:
        await _lock_staff(db, staff_id)
    old = _snapshot(row)
    for field, value in data.model_dump(exclude={"reason"}).items():
        setattr(row, field, value)
    try:
        await db.flush()
    except IntegrityError as exc:
        await db.rollback()
        raise Refused("The starting cash is already entered as another entry.") from exc
    for staff_id in people:
        if await _lock_staff(db, staff_id) < 0:
            await db.rollback()
            raise Refused(
                "With this change, more advance would be taken back than was given. "
                "Check the other entries of this person."
            )
    new = {**_snapshot(row), "reason": data.reason.strip()}
    await audit.write(db, actor, "money.edit", "money_movement", row.id, old=old, new=new)
    await ledger.commit(db)
    await db.refresh(row)
    name = await db.scalar(select(Staff.name).where(Staff.id == row.staff_id))
    return _out(row, name)


async def list_between(db: AsyncSession, start: dt.date, end: dt.date) -> list[MoneyMovementOut]:
    rows = await db.execute(
        select(MoneyMovement, Staff.name)
        .join(Staff, Staff.id == MoneyMovement.staff_id, isouter=True)
        .where(MoneyMovement.business_date.between(start, end))
        .order_by(MoneyMovement.business_date.desc(), MoneyMovement.created_at.desc())
    )
    return [_out(row, name) for row, name in rows]


async def delete(db: AsyncSession, movement_id: uuid.UUID, reason: str, actor: uuid.UUID) -> None:
    row = await db.scalar(
        select(MoneyMovement).where(MoneyMovement.id == movement_id).with_for_update()
    )
    if row is None:
        raise NotFound("entry not found")
    if row.kind == "advance" and row.staff_id is not None:
        left = await _lock_staff(db, row.staff_id)
        if row.amount > left:
            raise Refused(
                "Part of this advance was already cut from a salary or paid back. "
                "Delete that entry first."
            )
    old = _snapshot(row)
    await db.delete(row)
    await audit.write(
        db, actor, "money.delete", "money_movement", movement_id, old=old, new={"reason": reason}
    )
    await ledger.commit(db)


async def bank_flows(db: AsyncSession) -> dict[uuid.UUID, Decimal]:
    """Net money these entries moved through each bank account."""
    signed = case(
        (
            MoneyMovement.kind.in_(("owner_in", "other_income", "advance_back")),
            MoneyMovement.amount,
        ),
        else_=MoneyMovement.advance_cut - MoneyMovement.amount,
    )
    rows = await db.execute(
        select(MoneyMovement.bank_account_id, func.sum(signed))
        .where(MoneyMovement.bank_account_id.is_not(None))
        .group_by(MoneyMovement.bank_account_id)
    )
    return {acc: Decimal(total) for acc, total in rows if acc is not None}


# ---- Staff ----
async def list_staff(db: AsyncSession) -> list[StaffOut]:
    last_salary = func.max(case((MoneyMovement.kind == "salary", MoneyMovement.business_date)))
    rows = await db.execute(
        select(Staff, _ADVANCE_LEFT, last_salary)
        .join(MoneyMovement, MoneyMovement.staff_id == Staff.id, isouter=True)
        .group_by(Staff.id)
        .order_by(Staff.is_active.desc(), Staff.name)
    )
    return [
        StaffOut(
            id=s.id,
            name=s.name,
            monthly_salary=s.monthly_salary,
            is_active=s.is_active,
            advance_balance=Decimal(left or 0),
            last_salary_date=last,
        )
        for s, left, last in rows
    ]


async def _staff_out(db: AsyncSession, staff_id: uuid.UUID) -> StaffOut:
    return next(s for s in await list_staff(db) if s.id == staff_id)


async def _save_staff(db: AsyncSession, row: Staff, actor: uuid.UUID, action: str) -> StaffOut:
    new = {
        "name": row.name,
        "monthly_salary": None if row.monthly_salary is None else str(row.monthly_salary),
        "is_active": row.is_active,
    }
    try:
        await db.flush()
    except IntegrityError as exc:
        await db.rollback()
        raise Refused("A staff member with this name is already there.") from exc
    await audit.write(db, actor, action, "staff", row.id, new=new)
    staff_id = row.id
    await ledger.commit(db)
    return await _staff_out(db, staff_id)


async def create_staff(db: AsyncSession, data: StaffCreate, actor: uuid.UUID) -> StaffOut:
    row = Staff(name=data.name, monthly_salary=data.monthly_salary, is_active=True)
    db.add(row)
    return await _save_staff(db, row, actor, "staff.create")


async def update_staff(
    db: AsyncSession, staff_id: uuid.UUID, data: StaffUpdate, actor: uuid.UUID
) -> StaffOut:
    row = await db.get(Staff, staff_id)
    if row is None:
        raise NotFound("staff member not found")
    row.name, row.monthly_salary, row.is_active = data.name, data.monthly_salary, data.is_active
    return await _save_staff(db, row, actor, "staff.update")

"""Starting cash, owner's money, staff advances and salaries. Owner only."""

from __future__ import annotations

import datetime as dt
import uuid

from fastapi import APIRouter, Depends, Header, HTTPException, Response, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_db, require_roles
from app.db.models import User
from app.schemas.corrections import Reason
from app.schemas.money_movements import (
    MoneyMovementCreate,
    MoneyMovementEdit,
    MoneyMovementOut,
    StaffCreate,
    StaffOut,
    StaffUpdate,
)
from app.services import day_lock, idempotency
from app.services import money_movements as service

router = APIRouter(tags=["money"])
_owner = require_roles("super_admin")


def _http(exc: service.NotFound | service.Refused) -> HTTPException:
    missing = isinstance(exc, service.NotFound)
    code = status.HTTP_404_NOT_FOUND if missing else status.HTTP_409_CONFLICT
    return HTTPException(code, detail=str(exc))


@router.post(
    "/money-movements", response_model=MoneyMovementOut, status_code=status.HTTP_201_CREATED
)
async def create_money_movement(
    body: MoneyMovementCreate,
    idempotency_key: uuid.UUID | None = Header(default=None, alias="Idempotency-Key"),
    owner: User = Depends(_owner),
    db: AsyncSession = Depends(get_db),
) -> MoneyMovementOut:
    async def save() -> MoneyMovementOut:
        await day_lock.ensure_open(db, body.business_date, owner)
        try:
            return await service.create(db, body, owner.id)
        except (service.NotFound, service.Refused) as exc:
            raise _http(exc) from exc

    try:
        result: MoneyMovementOut = await idempotency.run_once(db, idempotency_key, "money", save)
    except idempotency.KeyConflict as exc:
        raise HTTPException(status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    return result


@router.get("/money-movements", response_model=list[MoneyMovementOut])
async def list_money_movements(
    start: dt.date,
    end: dt.date,
    _: User = Depends(_owner),
    db: AsyncSession = Depends(get_db),
) -> list[MoneyMovementOut]:
    return await service.list_between(db, start, end)


@router.put("/money-movements/{movement_id}", response_model=MoneyMovementOut)
async def edit_money_movement(
    movement_id: uuid.UUID,
    body: MoneyMovementEdit,
    owner: User = Depends(_owner),
    db: AsyncSession = Depends(get_db),
) -> MoneyMovementOut:
    await day_lock.ensure_open(db, body.business_date, owner)
    try:
        return await service.edit(db, movement_id, body, owner.id)
    except (service.NotFound, service.Refused) as exc:
        raise _http(exc) from exc


@router.post("/money-movements/{movement_id}/delete", status_code=status.HTTP_204_NO_CONTENT)
async def delete_money_movement(
    movement_id: uuid.UUID,
    body: Reason,
    owner: User = Depends(_owner),
    db: AsyncSession = Depends(get_db),
) -> Response:
    try:
        await service.delete(db, movement_id, body.reason, owner.id)
    except (service.NotFound, service.Refused) as exc:
        raise _http(exc) from exc
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.get("/staff", response_model=list[StaffOut])
async def list_staff(
    _: User = Depends(_owner), db: AsyncSession = Depends(get_db)
) -> list[StaffOut]:
    return await service.list_staff(db)


@router.post("/staff", response_model=StaffOut, status_code=status.HTTP_201_CREATED)
async def create_staff(
    body: StaffCreate, owner: User = Depends(_owner), db: AsyncSession = Depends(get_db)
) -> StaffOut:
    try:
        return await service.create_staff(db, body, owner.id)
    except service.Refused as exc:
        raise _http(exc) from exc


@router.put("/staff/{staff_id}", response_model=StaffOut)
async def update_staff(
    staff_id: uuid.UUID,
    body: StaffUpdate,
    owner: User = Depends(_owner),
    db: AsyncSession = Depends(get_db),
) -> StaffOut:
    try:
        return await service.update_staff(db, staff_id, body, owner.id)
    except (service.NotFound, service.Refused) as exc:
        raise _http(exc) from exc

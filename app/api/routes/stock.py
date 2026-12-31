"""Stock & inventory routes (Phase 2). Intake and the live inventory view are available
to office + owner (delivery does not manage stock)."""

from __future__ import annotations

import datetime as dt
import uuid

from fastapi import APIRouter, Depends, Header, HTTPException, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_db, require_roles
from app.core.clock import business_today
from app.db.models import User
from app.schemas.inventory import InventoryAdjust, InventoryOut, StockIntake
from app.schemas.opening_stock import OpeningStockOut, OpeningStockSet
from app.schemas.stock import Ac4Request, ErvRequest, ReturnRequest, StockOverview
from app.schemas.stock_loads import StockLoadOut, StockLoadUpsert
from app.services import day_lock, idempotency
from app.services import inventory as inventory_service
from app.services import opening_stock as opening_service
from app.services import stock as stock_service
from app.services import stock_loads as stock_loads_service

router = APIRouter(tags=["stock"])


@router.get("/stock/overview", response_model=StockOverview)
async def stock_overview(
    date: dt.date | None = None,
    _: User = Depends(require_roles("super_admin", "office_admin")),
    db: AsyncSession = Depends(get_db),
) -> StockOverview:
    """Per-day full/empty cylinder + accessory opening, movement, and closing."""
    return await stock_service.overview(db, date or business_today())


@router.get("/stock/opening", response_model=OpeningStockOut)
async def get_opening_stock(
    _: User = Depends(require_roles("super_admin", "office_admin")),
    db: AsyncSession = Depends(get_db),
) -> OpeningStockOut:
    """Opening stock per item (full / empty cylinders, accessories) and its date."""
    return await opening_service.get_opening(db)


@router.put("/stock/opening", response_model=OpeningStockOut)
async def set_opening_stock(
    body: OpeningStockSet,
    current_user: User = Depends(require_roles("super_admin")),
    db: AsyncSession = Depends(get_db),
) -> OpeningStockOut:
    """Owner: set the stock on hand at the start of ``as_of`` (replaces the saved one)."""
    day_lock.ensure_not_future(body.as_of)
    try:
        return await opening_service.set_opening(
            db, body.as_of, body.lines, current_user, body.reason
        )
    except opening_service.InvalidItem as exc:
        await db.rollback()
        raise HTTPException(status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    except opening_service.OpeningWouldGoNegative as exc:
        await db.rollback()
        raise HTTPException(status.HTTP_409_CONFLICT, detail=str(exc)) from exc


@router.post("/stock/ac4", response_model=StockOverview, status_code=status.HTTP_201_CREATED)
async def stock_ac4(
    body: Ac4Request,
    idempotency_key: uuid.UUID | None = Header(default=None, alias="Idempotency-Key"),
    current_user: User = Depends(require_roles("super_admin", "office_admin")),
    db: AsyncSession = Depends(get_db),
) -> StockOverview:
    """ac4 — stock received from the plant (full cylinders + accessories); its cost, if
    given, is taken from the vendor's balance."""

    async def save() -> StockOverview:
        await day_lock.ensure_open(db, body.business_date or business_today(), current_user)
        try:
            await stock_service.record_ac4(
                db,
                cylinders=body.cylinders,
                accessories=body.accessories,
                created_by=current_user.id,
                invoice_no=body.invoice_no,
                business_date=body.business_date,
                purchase=body.purchase,
            )
        except stock_service.InvalidReference as exc:
            raise HTTPException(status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
        return await stock_service.overview(db, body.business_date or business_today())

    try:
        result: StockOverview = await idempotency.run_once(db, idempotency_key, "ac4", save)
    except idempotency.KeyConflict as exc:
        raise HTTPException(status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    return result


@router.post("/stock/erv", response_model=StockOverview, status_code=status.HTTP_201_CREATED)
async def stock_erv(
    body: ErvRequest,
    idempotency_key: uuid.UUID | None = Header(default=None, alias="Idempotency-Key"),
    current_user: User = Depends(require_roles("super_admin", "office_admin")),
    db: AsyncSession = Depends(get_db),
) -> StockOverview:
    """erv — empty cylinders returned to the plant."""

    async def save() -> StockOverview:
        await day_lock.ensure_open(db, body.business_date or business_today(), current_user)
        try:
            await stock_service.record_erv(
                db,
                lines=body.lines,
                created_by=current_user.id,
                business_date=body.business_date,
            )
        except stock_service.InsufficientStock as exc:
            raise HTTPException(status.HTTP_409_CONFLICT, detail=str(exc)) from exc
        except stock_service.InvalidReference as exc:
            raise HTTPException(status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
        return await stock_service.overview(db, body.business_date or business_today())

    try:
        result: StockOverview = await idempotency.run_once(db, idempotency_key, "erv", save)
    except idempotency.KeyConflict as exc:
        raise HTTPException(status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    return result


@router.post("/stock/return", response_model=StockOverview, status_code=status.HTTP_201_CREATED)
async def stock_return(
    body: ReturnRequest,
    idempotency_key: uuid.UUID | None = Header(default=None, alias="Idempotency-Key"),
    current_user: User = Depends(require_roles("super_admin", "office_admin")),
    db: AsyncSession = Depends(get_db),
) -> StockOverview:
    """return — damaged or lost cylinders (full/empty) or accessories taken out of stock."""

    async def save() -> StockOverview:
        await day_lock.ensure_open(db, body.business_date or business_today(), current_user)
        try:
            await stock_service.record_return(
                db,
                lines=body.lines,
                created_by=current_user.id,
                business_date=body.business_date,
            )
        except stock_service.InsufficientStock as exc:
            raise HTTPException(status.HTTP_409_CONFLICT, detail=str(exc)) from exc
        except stock_service.InvalidReference as exc:
            raise HTTPException(status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
        return await stock_service.overview(db, body.business_date or business_today())

    try:
        result: StockOverview = await idempotency.run_once(db, idempotency_key, "return", save)
    except idempotency.KeyConflict as exc:
        raise HTTPException(status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    return result


@router.get("/inventory", response_model=list[InventoryOut])
async def get_inventory(
    _: User = Depends(require_roles("super_admin", "office_admin")),
    db: AsyncSession = Depends(get_db),
) -> list[InventoryOut]:
    return await inventory_service.list_inventory(db)


@router.post("/stock/intake", response_model=list[InventoryOut])
async def stock_intake(
    body: StockIntake,
    current_user: User = Depends(require_roles("super_admin", "office_admin")),
    db: AsyncSession = Depends(get_db),
) -> list[InventoryOut]:
    await day_lock.ensure_open(db, body.business_date or business_today(), current_user)
    try:
        await inventory_service.record_intake(db, body.lines, current_user.id, body.business_date)
    except inventory_service.InvalidCylinderType as exc:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, detail="invalid cylinder type") from exc
    return await inventory_service.list_inventory(db)


@router.post("/stock/loads", response_model=StockLoadOut, status_code=status.HTTP_201_CREATED)
async def upsert_stock_load(
    body: StockLoadUpsert,
    current_user: User = Depends(require_roles("super_admin", "office_admin")),
    db: AsyncSession = Depends(get_db),
) -> StockLoadOut:
    """Record how many cylinders a driver loaded out (and returned) for a date."""
    await day_lock.ensure_open(db, body.business_date, current_user)
    try:
        return await stock_loads_service.upsert_load(db, body, current_user.id)
    except stock_loads_service.InvalidReference as exc:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, detail=f"invalid {exc}") from exc


@router.get("/stock/loads", response_model=list[StockLoadOut])
async def list_stock_loads(
    date: dt.date,
    _: User = Depends(require_roles("super_admin", "office_admin")),
    db: AsyncSession = Depends(get_db),
) -> list[StockLoadOut]:
    return await stock_loads_service.list_loads(db, date)


@router.patch("/inventory/{cylinder_type_id}", response_model=InventoryOut)
async def adjust_inventory(
    cylinder_type_id: uuid.UUID,
    body: InventoryAdjust,
    if_match: str = Header(alias="If-Match", description="current inventory version"),
    current_user: User = Depends(require_roles("super_admin", "office_admin")),
    db: AsyncSession = Depends(get_db),
) -> InventoryOut:
    """Correct a count. Send If-Match: <version>; a stale version is rejected with 409."""
    try:
        expected_version = int(if_match)
    except ValueError as exc:
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST, detail="If-Match must be an integer version"
        ) from exc

    await day_lock.ensure_open(db, business_today(), current_user)
    try:
        row = await inventory_service.adjust_inventory(
            db, cylinder_type_id, body.quantity, expected_version, current_user.id
        )
    except inventory_service.StaleVersion as exc:
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            detail=f"stale version — refresh and retry (current version is {exc.current})",
        ) from exc
    if row is None:
        raise HTTPException(
            status.HTTP_404_NOT_FOUND, detail="no inventory for this type; record an intake first"
        )
    return row

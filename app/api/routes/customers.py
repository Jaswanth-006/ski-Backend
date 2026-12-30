"""Customer catalog routes (Phase I). Office + owner read; owner manages."""

from __future__ import annotations

import uuid

from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_db, require_roles
from app.db.models import User
from app.schemas.customer import CustomerCreate, CustomerOut, CustomerUpdate
from app.services import audit
from app.services import customers as customers_service

router = APIRouter(tags=["customers"])


@router.get("/customers", response_model=list[CustomerOut])
async def list_customers(
    active_only: bool = True,
    _: User = Depends(require_roles("super_admin", "office_admin")),
    db: AsyncSession = Depends(get_db),
) -> list[CustomerOut]:
    return await customers_service.list_customers(db, active_only=active_only)


@router.post("/customers", response_model=CustomerOut, status_code=status.HTTP_201_CREATED)
async def create_customer(
    body: CustomerCreate,
    actor: User = Depends(require_roles("super_admin", "office_admin")),
    db: AsyncSession = Depends(get_db),
) -> CustomerOut:
    try:
        result = await customers_service.create_customer(db, body.name)
    except customers_service.DuplicateCustomer as exc:
        raise HTTPException(status.HTTP_409_CONFLICT, detail="customer already exists") from exc
    await audit.record(
        db,
        actor.id,
        "customer.create",
        "customer",
        result.id,
        new=body.model_dump(mode="json", exclude_unset=True),
    )
    return result


@router.patch("/customers/{customer_id}", response_model=CustomerOut)
async def update_customer(
    customer_id: uuid.UUID,
    body: CustomerUpdate,
    actor: User = Depends(require_roles("super_admin", "office_admin")),
    db: AsyncSession = Depends(get_db),
) -> CustomerOut:
    try:
        result = await customers_service.update_customer(db, customer_id, body)
    except customers_service.CustomerNotFound as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="customer not found") from exc
    except customers_service.DuplicateCustomer as exc:
        raise HTTPException(status.HTTP_409_CONFLICT, detail="customer already exists") from exc
    await audit.record(
        db,
        actor.id,
        "customer.update",
        "customer",
        customer_id,
        new=body.model_dump(mode="json", exclude_unset=True),
    )
    return result

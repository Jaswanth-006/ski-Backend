"""Alerts: money or stock leaking, mistakes, and books that don't agree."""

from __future__ import annotations

import uuid

from fastapi import APIRouter, Depends, HTTPException, Response, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_db, require_roles
from app.db.models import User
from app.schemas.alerts import AlertsOut
from app.schemas.corrections import Reason
from app.services import alerts as service

router = APIRouter(tags=["alerts"])


@router.get("/alerts", response_model=AlertsOut)
async def list_alerts(
    actor: User = Depends(require_roles("super_admin", "office_admin")),
    db: AsyncSession = Depends(get_db),
) -> AlertsOut:
    """Runs every check now. Some alerts (profit, cancellations) are shown to the owner only."""
    return await service.check(db, actor)


@router.post("/alerts/review-old", status_code=status.HTTP_204_NO_CONTENT)
async def review_old_alerts(
    body: Reason,
    actor: User = Depends(require_roles("super_admin")),
    db: AsyncSession = Depends(get_db),
) -> Response:
    """Owner: set aside everything the first check found in old records."""
    await service.review_old(db, body.reason, actor)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.post("/alerts/{alert_id}/review", status_code=status.HTTP_204_NO_CONTENT)
async def review_alert(
    alert_id: uuid.UUID,
    body: Reason,
    actor: User = Depends(require_roles("super_admin")),
    db: AsyncSession = Depends(get_db),
) -> Response:
    """Owner: set an alert aside with a reason. It comes back if the amount changes."""
    try:
        await service.review(db, alert_id, body.reason, actor)
    except service.AlertNotFound as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="alert not found") from exc
    except service.CannotReview as exc:
        raise HTTPException(status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    return Response(status_code=status.HTTP_204_NO_CONTENT)

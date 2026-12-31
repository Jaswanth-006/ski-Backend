"""Cheque register: received and given."""

from __future__ import annotations

import datetime as dt
import uuid

from fastapi import APIRouter, Depends, Header, HTTPException, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_db, require_roles
from app.db.models import User
from app.schemas.cheques import ChequeCreate, ChequeMove, ChequeOut
from app.schemas.corrections import Reason
from app.services import cheques as service
from app.services import idempotency

router = APIRouter(tags=["cheques"])
_staff = require_roles("super_admin", "office_admin")


def _http(exc: service.NotFound | service.Refused) -> HTTPException:
    missing = isinstance(exc, service.NotFound)
    code = status.HTTP_404_NOT_FOUND if missing else status.HTTP_409_CONFLICT
    return HTTPException(code, detail=str(exc))


@router.get("/cheques", response_model=list[ChequeOut])
async def list_cheques(
    start: dt.date,
    end: dt.date,
    _: User = Depends(_staff),
    db: AsyncSession = Depends(get_db),
) -> list[ChequeOut]:
    """Every open cheque, and those cleared, bounced or cancelled in the range."""
    return await service.list_cheques(db, start, end)


@router.post("/cheques", response_model=ChequeOut, status_code=status.HTTP_201_CREATED)
async def create_cheque(
    body: ChequeCreate,
    idempotency_key: uuid.UUID | None = Header(default=None, alias="Idempotency-Key"),
    actor: User = Depends(_staff),
    db: AsyncSession = Depends(get_db),
) -> ChequeOut:
    async def save() -> ChequeOut:
        try:
            return await service.create(db, body, actor)
        except (service.NotFound, service.Refused) as exc:
            raise _http(exc) from exc

    try:
        result: ChequeOut = await idempotency.run_once(db, idempotency_key, "cheque", save)
    except idempotency.KeyConflict as exc:
        raise HTTPException(status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    return result


@router.post("/cheques/{cheque_id}/move", response_model=ChequeOut)
async def move_cheque(
    cheque_id: uuid.UUID,
    body: ChequeMove,
    actor: User = Depends(_staff),
    db: AsyncSession = Depends(get_db),
) -> ChequeOut:
    try:
        return await service.move(db, cheque_id, body, actor)
    except (service.NotFound, service.Refused) as exc:
        raise _http(exc) from exc


@router.post("/cheques/{cheque_id}/undo", response_model=ChequeOut)
async def undo_cheque(
    cheque_id: uuid.UUID,
    body: Reason,
    actor: User = Depends(_staff),
    db: AsyncSession = Depends(get_db),
) -> ChequeOut:
    """Take back the last step when it was marked by mistake."""
    try:
        return await service.undo(db, cheque_id, body.reason, actor)
    except (service.NotFound, service.Refused) as exc:
        raise _http(exc) from exc

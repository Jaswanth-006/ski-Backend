"""Bank statements and matching. Owner only."""

from __future__ import annotations

import uuid

from fastapi import APIRouter, Depends, HTTPException, Response, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_db, require_roles
from app.db.models import User
from app.schemas.bank_matching import (
    AccountDetailOut,
    AccountMatchOut,
    MatchCreate,
    StatementResult,
    StatementUpload,
)
from app.services.bank_matching import service

router = APIRouter(prefix="/bank-matching", tags=["bank-matching"])
_owner = require_roles("super_admin")
_MISSING = HTTPException(status.HTTP_404_NOT_FOUND, detail="not found")


@router.get("", response_model=list[AccountMatchOut])
async def list_accounts(
    _: User = Depends(_owner), db: AsyncSession = Depends(get_db)
) -> list[AccountMatchOut]:
    await service.refresh_all(db)
    await db.commit()
    return await service.overview(db)


@router.get("/{account_id}", response_model=AccountDetailOut)
async def get_account(
    account_id: uuid.UUID, _: User = Depends(_owner), db: AsyncSession = Depends(get_db)
) -> AccountDetailOut:
    try:
        await service.refresh_all(db, account_id)
        await db.commit()
        return await service.detail(db, account_id)
    except service.NotFound as exc:
        raise _MISSING from exc


@router.post(
    "/{account_id}/statements", response_model=StatementResult, status_code=status.HTTP_201_CREATED
)
async def upload_statement(
    account_id: uuid.UUID,
    body: StatementUpload,
    owner: User = Depends(_owner),
    db: AsyncSession = Depends(get_db),
) -> StatementResult:
    try:
        return await service.upload(db, account_id, body, owner.id)
    except service.NotFound as exc:
        raise _MISSING from exc
    except service.Refused as exc:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc


@router.post("/{account_id}/matches", status_code=status.HTTP_204_NO_CONTENT)
async def match_by_hand(
    account_id: uuid.UUID,
    body: MatchCreate,
    owner: User = Depends(_owner),
    db: AsyncSession = Depends(get_db),
) -> Response:
    try:
        await service.match_by_hand(db, account_id, body, owner.id)
    except service.NotFound as exc:
        raise _MISSING from exc
    except service.Refused as exc:
        raise HTTPException(status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.post("/matches/{match_id}/undo", status_code=status.HTTP_204_NO_CONTENT)
async def undo_match(
    match_id: uuid.UUID, owner: User = Depends(_owner), db: AsyncSession = Depends(get_db)
) -> Response:
    try:
        await service.unmatch(db, match_id, owner.id)
    except service.NotFound as exc:
        raise _MISSING from exc
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.post("/statements/{statement_id}/delete", status_code=status.HTTP_204_NO_CONTENT)
async def delete_statement(
    statement_id: uuid.UUID, owner: User = Depends(_owner), db: AsyncSession = Depends(get_db)
) -> Response:
    try:
        await service.delete_statement(db, statement_id, owner.id)
    except service.NotFound as exc:
        raise _MISSING from exc
    return Response(status_code=status.HTTP_204_NO_CONTENT)

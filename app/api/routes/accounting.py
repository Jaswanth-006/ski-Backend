"""Accounting statements — owner only (they show profit)."""

from __future__ import annotations

import datetime as dt
import uuid

from fastapi import APIRouter, Depends, HTTPException, Path, Query, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_replica_db, require_roles
from app.core.clock import business_today
from app.db.models import User
from app.schemas.accounting import (
    AccountLedgerOut,
    AnnualOut,
    BalanceSheetOut,
    JournalEntryOut,
    ProfitLossOut,
    TradingOut,
    TrialBalanceOut,
)
from app.services.ledger import annual, statements

router = APIRouter(tags=["accounting"])

_owner = require_roles("super_admin")


@router.get("/accounting/trial-balance", response_model=TrialBalanceOut)
async def trial_balance(
    as_of: dt.date | None = None,
    _: User = Depends(_owner),
    db: AsyncSession = Depends(get_replica_db),
) -> TrialBalanceOut:
    return await statements.trial_balance(db, as_of or business_today())


@router.get("/accounting/annual/{start_year}", response_model=AnnualOut)
async def annual_statements(
    start_year: int = Path(ge=2000, le=2100),
    _: User = Depends(_owner),
    db: AsyncSession = Depends(get_replica_db),
) -> AnnualOut:
    """The year from 1 April of `start_year`, in ICAI's format for non-corporate entities."""
    return await annual.statements(db, start_year)


@router.get("/accounting/profit-loss", response_model=ProfitLossOut)
async def profit_loss(
    start: dt.date,
    end: dt.date,
    _: User = Depends(_owner),
    db: AsyncSession = Depends(get_replica_db),
) -> ProfitLossOut:
    return await statements.profit_loss(db, start, end)


@router.get("/accounting/trading", response_model=TradingOut)
async def trading_account(
    start: dt.date,
    end: dt.date,
    _: User = Depends(_owner),
    db: AsyncSession = Depends(get_replica_db),
) -> TradingOut:
    return await statements.trading(db, start, end)


@router.get("/accounting/balance-sheet", response_model=BalanceSheetOut)
async def balance_sheet(
    as_of: dt.date | None = None,
    _: User = Depends(_owner),
    db: AsyncSession = Depends(get_replica_db),
) -> BalanceSheetOut:
    return await statements.balance_sheet(db, as_of or business_today())


@router.get("/accounting/ledger/{code}", response_model=AccountLedgerOut)
async def account_ledger(
    code: str,
    start: dt.date,
    end: dt.date,
    party_id: uuid.UUID | None = None,
    _: User = Depends(_owner),
    db: AsyncSession = Depends(get_replica_db),
) -> AccountLedgerOut:
    """Every posting to one account, with a running balance (optionally for one party)."""
    try:
        return await statements.account_ledger(db, code, start, end, party_id)
    except statements.AccountNotFound as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="account not found") from exc


@router.get("/accounting/journal", response_model=list[JournalEntryOut])
async def journal(
    start: dt.date,
    end: dt.date,
    limit: int = Query(default=100, ge=1, le=500),
    before_id: int | None = None,
    _: User = Depends(_owner),
    db: AsyncSession = Depends(get_replica_db),
) -> list[JournalEntryOut]:
    """Journal entries, newest first; pass the last id as ``before_id`` for the next page."""
    return await statements.journal(db, start, end, limit, before_id)

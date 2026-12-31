"""Closed-day lock shared by every entry that lands on a business date.

Once a day sheet is closed, office staff can no longer add or change anything dated that day
(sales, stock, expenses, deposits, balance entries). The owner still can, to fix mistakes.
"""

from __future__ import annotations

import datetime as dt

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.clock import business_today
from app.core.config import settings
from app.db.models import DaySheetStatus, User


class DayLocked(Exception):
    """The business date's day sheet is closed and the actor is not the owner."""

    def __init__(self, business_date: dt.date) -> None:
        self.business_date = business_date
        super().__init__(f"{business_date} is closed — only the owner can change it")


class FutureDate(Exception):
    """An entry is dated after today."""

    def __init__(self, business_date: dt.date) -> None:
        super().__init__(f"{business_date:%d-%m-%Y} is in the future; check the date")


def ensure_not_future(business_date: dt.date) -> None:
    if not settings.allow_future_dates and business_date > business_today():
        raise FutureDate(business_date)


async def is_closed(db: AsyncSession, business_date: dt.date) -> bool:
    status = await db.get(DaySheetStatus, business_date)
    return status is not None and status.is_closed


async def ensure_open(db: AsyncSession, business_date: dt.date, actor: User) -> None:
    """For a new entry: its date is not in the future and its day is not closed."""
    ensure_not_future(business_date)
    await ensure_unlocked(db, business_date, actor)


async def ensure_unlocked(db: AsyncSession, business_date: dt.date, actor: User) -> None:
    if actor.role != "super_admin" and await is_closed(db, business_date):
        raise DayLocked(business_date)

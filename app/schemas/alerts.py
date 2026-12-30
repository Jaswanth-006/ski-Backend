"""Alert schemas."""

from __future__ import annotations

import datetime as dt
import uuid
from decimal import Decimal
from typing import Literal

from pydantic import BaseModel


class AlertOut(BaseModel):
    id: uuid.UUID
    rule: str
    severity: Literal["critical", "warning", "info"]
    title: str
    detail: str
    fix: str  # what to do about it
    amount: Decimal | None
    business_date: dt.date | None
    link: str | None  # web page where it can be fixed
    owner_only: bool
    from_start: bool  # was already so at the very first check: an old gap, not a new fault
    status: Literal["open", "reviewed", "resolved"]
    first_seen: dt.datetime
    resolved_at: dt.datetime | None
    reviewed_at: dt.datetime | None
    reviewed_by: str | None
    review_note: str | None


class AlertsOut(BaseModel):
    checked_at: dt.datetime
    open_critical: int
    open_warning: int
    open_info: int
    open_old: int  # open and from the first check; not counted in the three above
    alerts: list[AlertOut]  # open and reviewed, plus those that cleared in the last 7 days

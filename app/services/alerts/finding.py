"""What a check reports."""

from __future__ import annotations

import datetime as dt
from dataclasses import dataclass
from decimal import Decimal
from typing import Literal

Severity = Literal["critical", "warning", "info"]


@dataclass(frozen=True)
class Finding:
    rule: str
    subject: str  # which record; rule + subject is the same alert from one check to the next
    severity: Severity
    title: str
    detail: str
    fix: str  # what to do about it, in plain words
    amount: Decimal | None = None
    business_date: dt.date | None = None
    link: str | None = None  # page in the web app where it can be fixed
    owner_only: bool = False


def inr(value: Decimal) -> str:
    """₹3,42,180 or ₹3,42,180.50 (Indian grouping)."""
    whole, _, part = f"{abs(value):.2f}".partition(".")
    head, tail = whole[:-3], whole[-3:]
    groups: list[str] = []
    while head:
        groups.insert(0, head[-2:])
        head = head[:-2]
    text = ",".join([*groups, tail]) + (f".{part}" if part != "00" else "")
    return f"{'-' if value < 0 else ''}₹{text}"


def day(d: dt.date) -> str:
    return f"{d:%d-%m-%Y}"

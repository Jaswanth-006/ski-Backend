"""Cheques that need someone to act before a date passes."""

from __future__ import annotations

import datetime as dt
from decimal import Decimal
from typing import Any

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.services import banking
from app.services.alerts.finding import Finding, day, inr

EXPIRY_WARNING_DAYS = 15
CLEARING_DAYS = 7
COVER_DAYS = 3
# Negotiable Instruments Act s.138: written notice within 30 days of the bank's return memo.
NOTICE_DAYS = 30
LINK = "/cheques"

_OPEN = text(
    """
    SELECT c.*, COALESCE(cu.name, p.name, v.name, i.name) AS party,
           (c.cheque_date + interval '3 months')::date AS valid_until
    FROM cheques c
    LEFT JOIN customers cu ON cu.id = c.customer_id
    LEFT JOIN people p ON p.id = c.person_id
    LEFT JOIN vendors v ON v.id = c.vendor_id
    LEFT JOIN expense_items i ON i.id = c.expense_item_id
    WHERE c.status IN ('pending','deposited') OR c.status = 'bounced'
    """
)


def _finding(row: Any, rule: str, **words: Any) -> Finding:
    severity = words.pop("severity", "warning")
    return Finding(
        rule=rule, subject=str(row.id), severity=severity, amount=row.amount, link=LINK, **words
    )


def _received(row: Any, today: dt.date) -> Finding | None:
    who = f"{row.party}'s cheque {row.cheque_no} for {inr(row.amount)}"
    if row.status == "bounced":
        last = row.settled_on + dt.timedelta(days=NOTICE_DAYS)
        in_time = today <= last
        return _finding(
            row,
            "cheque_bounced",
            severity="critical" if in_time else "warning",
            title=f"{who} bounced",
            detail=f"Bounced on {day(row.settled_on)}: {row.reason}. The money is still due.",
            fix=f"Collect it another way. If you may want to go to court, a written notice must "
            f"go out by {day(last)}; ask a lawyer."
            if in_time
            else "Collect it another way, then set this aside with a note on how it was settled.",
        )
    if row.status == "deposited":
        if (today - row.deposited_on).days <= CLEARING_DAYS:
            return None
        return _finding(
            row,
            "cheque_not_cleared",
            title=f"{who} has not cleared yet",
            detail=f"It was put in the bank on {day(row.deposited_on)}.",
            fix="Look at the bank statement and mark it cleared or bounced.",
        )
    if row.cheque_date > today:
        return None
    expired = today > row.valid_until
    return _finding(
        row,
        "cheque_to_deposit",
        severity="critical" if (row.valid_until - today).days <= EXPIRY_WARNING_DAYS else "warning",
        title=f"{who} is {'out of date' if expired else 'still in the office'}",
        detail=f"Banks take it {'only ' if expired else ''}until {day(row.valid_until)}.",
        fix="Ask for a new cheque and cancel this one."
        if expired
        else "Put it in the bank and mark it here.",
    )


def _given_expired(row: Any, today: dt.date) -> Finding | None:
    if today <= row.valid_until:
        return None
    return _finding(
        row,
        "cheque_given_expired",
        title=f"Cheque {row.cheque_no} to {row.party} was never used",
        detail=f"{inr(row.amount)}; banks took it until {day(row.valid_until)}.",
        fix="Ask them about it. Cancel it here and pay another way if it is still owed.",
    )


async def _not_covered(db: AsyncSession, given: list[Any], today: dt.date) -> list[Finding]:
    """Our own cheques that may bounce because the account is short."""
    soon = today + dt.timedelta(days=COVER_DAYS)
    due: dict[Any, Decimal] = {}
    for row in given:
        if row.cheque_date <= soon and today <= row.valid_until:
            due[row.bank_account_id] = due.get(row.bank_account_id, Decimal(0)) + row.amount
    if not due:
        return []
    return [
        Finding(
            rule="cheque_not_covered",
            subject=str(acc.id),
            severity="critical",
            title=f"{acc.bank_name} is short by {inr(due[acc.id] - acc.balance)} for cheques given",
            detail=f"Cheques due by {day(soon)} add up to {inr(due[acc.id])}; "
            f"the account has {inr(acc.balance)}.",
            fix="Put money in before they are presented. A bounced cheque can lead to a court "
            "case.",
            amount=due[acc.id] - acc.balance,
            link=LINK,
            owner_only=True,
        )
        for acc in await banking.list_bank_accounts(db, "all")
        if due.get(acc.id, Decimal(0)) > acc.balance
    ]


async def run(db: AsyncSession, today: dt.date) -> list[Finding]:
    rows = (await db.execute(_OPEN)).all()
    received = [_received(r, today) for r in rows if r.direction == "received"]
    given = [r for r in rows if r.direction == "given" and r.status == "pending"]
    expired = [_given_expired(r, today) for r in given]
    return [
        *[f for f in (*received, *expired) if f is not None],
        *await _not_covered(db, given, today),
    ]

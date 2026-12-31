"""The app against the bank's own statement, for every account that has one."""

from __future__ import annotations

from sqlalchemy.ext.asyncio import AsyncSession

from app.services.alerts.finding import Finding, day, inr
from app.services.bank_matching import service


def _count(n: int) -> str:
    return "1 entry" if n == 1 else f"{n} entries"


async def run(db: AsyncSession) -> list[Finding]:
    await service.refresh_all(db)
    found = []
    for acc in await service.overview(db):
        if acc.statement_until is None:
            continue
        link = f"/bank-matching?account={acc.account_id}"
        until = f"The statement is up to {day(acc.statement_until)}."
        if acc.not_in_bank:
            found.append(
                Finding(
                    rule="bank_missing",
                    subject=str(acc.account_id),
                    severity="critical",
                    title=f"{acc.name}: {_count(acc.not_in_bank)} never reached the bank",
                    detail=f"They add up to {inr(acc.not_in_bank_total)}. {until}",
                    fix="Ask who made the deposit or payment. If it was entered wrong, correct it.",
                    amount=acc.not_in_bank_total,
                    link=link,
                    owner_only=True,
                )
            )
        if acc.not_in_app:
            found.append(
                Finding(
                    rule="bank_not_in_app",
                    subject=str(acc.account_id),
                    severity="warning",
                    title=f"{acc.name}: {_count(acc.not_in_app)} in the bank but not in the app",
                    detail=f"They add up to {inr(acc.not_in_app_total)}. {until}",
                    fix="Enter what is missing, such as bank charges or a payment. It then "
                    "matches by itself.",
                    amount=acc.not_in_app_total,
                    link=link,
                    owner_only=True,
                )
            )
    return found

"""Run every check and keep the alert list in step with what they find.

An alert opens when a check first finds it, clears by itself when the check no longer does,
and comes back if the owner marked it reviewed and the amount has changed since.
"""

from __future__ import annotations

import datetime as dt
import uuid
from decimal import Decimal
from typing import Any

from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.clock import business_today
from app.db.models import User
from app.schemas.alerts import AlertOut, AlertsOut
from app.services import audit, ledger
from app.services.alerts import bank, books, changes, cheques, money, stock
from app.services.alerts.finding import Finding

_LOCK = text("SELECT pg_advisory_xact_lock(hashtext('alerts'))")
_SAVE = text(
    """
    INSERT INTO alerts AS old (rule, subject, severity, title, detail, fix, amount, business_date,
                               link, owner_only, from_start)
    VALUES (:rule, :subject, :severity, :title, :detail, :fix, :amount, :business_date, :link,
            :owner_only, :from_start)
    ON CONFLICT (rule, subject) DO UPDATE SET
        severity = EXCLUDED.severity, title = EXCLUDED.title, detail = EXCLUDED.detail,
        fix = EXCLUDED.fix, amount = EXCLUDED.amount, business_date = EXCLUDED.business_date,
        link = EXCLUDED.link, owner_only = EXCLUDED.owner_only, resolved_at = NULL,
        from_start = old.from_start AND old.status <> 'resolved',
        first_seen = CASE WHEN old.status = 'resolved' THEN now() ELSE old.first_seen END,
        status = CASE WHEN old.status = 'reviewed'
                       AND old.amount IS NOT DISTINCT FROM EXCLUDED.amount
                       AND old.title = EXCLUDED.title
                      THEN 'reviewed' ELSE 'open' END
    """
)
_CLEAR = text(
    "UPDATE alerts SET status = 'resolved', resolved_at = now() "
    "WHERE status <> 'resolved' AND NOT (rule || '|' || subject = ANY(:seen))"
)
_LIST = text(
    """
    SELECT al.id, al.rule, al.severity, al.title, al.detail, al.fix, al.amount, al.business_date,
           al.link, al.owner_only, al.from_start, al.status, al.first_seen,
           al.resolved_at, al.reviewed_at, al.review_note, u.name AS reviewed_by
    FROM alerts al LEFT JOIN users u ON u.id = al.reviewed_by
    WHERE (:owner OR NOT al.owner_only)
      AND (al.status <> 'resolved' OR al.resolved_at > now() - interval '7 days')
    ORDER BY CASE al.severity WHEN 'critical' THEN 0 WHEN 'warning' THEN 1 ELSE 2 END,
             abs(COALESCE(al.amount, 0)) DESC, al.first_seen DESC
    """
)
_GET = text("SELECT rule, title, status FROM alerts WHERE id = :id FOR UPDATE")
_FIRST_CHECK = text(
    "INSERT INTO alert_start (only_one) VALUES (TRUE) ON CONFLICT DO NOTHING RETURNING only_one"
)
_REVIEW = text(
    "UPDATE alerts SET status = 'reviewed', reviewed_by = :by, reviewed_at = now(), "
    "review_note = :note WHERE id = :id"
)
_REVIEW_OLD = text(
    "UPDATE alerts SET status = 'reviewed', reviewed_by = :by, reviewed_at = now(), "
    "review_note = :note WHERE from_start AND status = 'open' RETURNING title"
)


class AlertNotFound(Exception):
    pass


class CannotReview(Exception):
    pass


def _not_posted() -> Finding:
    return Finding(
        rule="books_not_posted",
        subject="all",
        severity="critical",
        title="Some records could not be put in the books",
        detail="The ledger refused a record that was changed outside the app.",
        fix="Tell whoever looks after the app. Until it is fixed the statements are incomplete.",
    )


async def _find(db: AsyncSession, today: dt.date) -> list[Finding]:
    try:
        await ledger.commit(db)  # anything changed outside the app
        unposted = []
    except DBAPIError:
        await db.rollback()
        unposted = [_not_posted()]
    return [
        *unposted,
        *await books.run(db),
        *await money.run(db, today),
        *await bank.run(db),
        *await cheques.run(db, today),
        *await stock.run(db, today),
        *await changes.run(db, today),
    ]


def _row(f: Finding, is_first: bool) -> dict[str, Any]:
    amount = None if f.amount is None else f.amount.quantize(Decimal("0.01"))
    # Books that don't agree are never "just old": the figures are wrong until it is fixed.
    from_start = is_first and not f.rule.startswith("books_")
    return {**f.__dict__, "amount": amount, "from_start": from_start}


async def check(db: AsyncSession, actor: User) -> AlertsOut:
    """Run the checks now, save what changed, and return the alerts this user may see."""
    is_owner = actor.role == "super_admin"  # read first: a rollback below would unload actor
    found = await _find(db, business_today())
    await db.execute(_LOCK)
    is_first = await db.scalar(_FIRST_CHECK) is not None
    if found:
        await db.execute(_SAVE, [_row(f, is_first) for f in found])
    await db.execute(_CLEAR, {"seen": [f"{f.rule}|{f.subject}" for f in found]})
    await db.commit()
    rows = (await db.execute(_LIST, {"owner": is_owner})).mappings()
    alerts = [AlertOut(**r) for r in rows]
    is_open = [x for x in alerts if x.status == "open" and not x.from_start]
    return AlertsOut(
        checked_at=dt.datetime.now(tz=dt.UTC),
        open_critical=sum(1 for x in is_open if x.severity == "critical"),
        open_warning=sum(1 for x in is_open if x.severity == "warning"),
        open_info=sum(1 for x in is_open if x.severity == "info"),
        open_old=sum(1 for x in alerts if x.status == "open" and x.from_start),
        alerts=alerts,
    )


async def review(db: AsyncSession, alert_id: uuid.UUID, note: str, actor: User) -> None:
    """The owner has looked at it and says why it is fine; kept in the audit log."""
    row = (await db.execute(_GET, {"id": alert_id})).first()
    if row is None or row.status == "resolved":
        raise AlertNotFound()
    if row.rule.startswith("books_"):
        raise CannotReview("this one can't be set aside: the books must agree")
    await db.execute(_REVIEW, {"id": alert_id, "by": actor.id, "note": note})
    await audit.write(
        db, actor.id, "alert.review", "alert", alert_id, new={"alert": row.title, "reason": note}
    )
    await db.commit()


async def review_old(db: AsyncSession, note: str, actor: User) -> int:
    """Set aside, in one go, everything found in the records from before the first check."""
    titles = (await db.execute(_REVIEW_OLD, {"by": actor.id, "note": note})).scalars().all()
    if titles:
        new = {"alerts": list(titles), "reason": note}
        await audit.write(db, actor.id, "alert.review_old", "alert", None, new=new)
    await db.commit()
    return len(titles)

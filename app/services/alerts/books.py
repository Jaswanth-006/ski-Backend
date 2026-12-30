"""Do the books agree with themselves? The ledger is compared with every balance the app shows.

These can only fail if something changed the database outside the app or a posting rule is
wrong, so they are always critical and can't be marked as reviewed.
"""

from __future__ import annotations

import datetime as dt
import uuid
from decimal import Decimal

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.services import banking, cashier_box, money_movements
from app.services.alerts.finding import Finding, inr
from app.services.ledger import accounts as a
from app.services.ledger.posting import stock_days_out_of_step

_FIX = (
    "Don't correct this by adding an entry. Tell whoever looks after the app: the records and "
    "the books disagree."
)
_ALL_TIME = dt.date(9999, 12, 31)
ZERO = Decimal(0)

_TOTAL = text("SELECT COALESCE(SUM(debit - credit), 0) FROM journal_lines")
_LEDGER = text(
    "SELECT account_code, party_id, SUM(debit - credit) AS net FROM journal_lines "
    "WHERE account_code = ANY(:codes) GROUP BY account_code, party_id"
)
_DUES = text(
    """
    SELECT 'delivery' AS kind, delivery_id AS id,
           SUM(CASE kind WHEN 'charge' THEN amount ELSE -amount END) AS net
    FROM delivery_balances GROUP BY delivery_id
    UNION ALL
    SELECT 'customer', customer_id,
           SUM(CASE kind WHEN 'charge' THEN amount ELSE -amount END)
    FROM customer_balances GROUP BY customer_id
    """
)
_INVENTORY = text(
    """
    SELECT ct.label, COALESCE(i.quantity, 0) AS live, COALESCE(s.qty, 0) AS ledger
    FROM cylinder_types ct
    LEFT JOIN inventory i ON i.cylinder_type_id = ct.id
    LEFT JOIN (SELECT cylinder_type_id, SUM(delta) AS qty FROM stock_ledger
               WHERE condition = 'full' GROUP BY cylinder_type_id) s ON s.cylinder_type_id = ct.id
    WHERE COALESCE(i.quantity, 0) <> COALESCE(s.qty, 0)
    """
)

Key = tuple[str, uuid.UUID | None]


def _differs(name: str, subject: str, shown: Decimal, ledger: Decimal, link: str) -> Finding:
    return Finding(
        rule="books_mismatch",
        subject=subject,
        severity="critical",
        title=f"{name}: the page and the books disagree",
        detail=f"The page shows {inr(shown)} but the books show {inr(ledger)}.",
        fix=_FIX,
        amount=shown - ledger,
        link=link,
    )


async def _shown(db: AsyncSession) -> dict[Key, tuple[str, Decimal, str]]:
    """Every balance the app shows: (account, party) → (name, amount, page)."""
    box = await cashier_box.cashier_box(db, _ALL_TIME)
    out: dict[Key, tuple[str, Decimal, str]] = {
        (a.CASH, None): ("Hand cash", box.hand_cash_closing, "/cashier-box"),
        (a.UPI_IN_BOX, None): (
            "UPI in the cashier box",
            box.closing - box.hand_cash_closing,
            "/cashier-box",
        ),
    }
    for acc in await banking.list_bank_accounts(db, "all"):
        name = f"{acc.bank_name} · {acc.account_type}"
        out[(a.BANK, acc.id)] = (name, acc.balance, "/banking")
    for vendor in await banking.list_vendors(db, "all"):
        out[(a.VENDOR, vendor.id)] = (vendor.name, vendor.balance, "/banking")
    for person in await banking.list_people(db, "all"):
        owes = person.kind == "debtor"
        key = (a.DEBTORS if owes else a.CREDITORS, person.id)
        out[key] = (person.name, person.balance if owes else -person.balance, "/people")
    for member in await money_movements.list_staff(db):
        key = (a.STAFF_ADVANCES, member.id)
        out[key] = (f"{member.name}'s advance", member.advance_balance, "/owner-money")
    for r in (await db.execute(_DUES)).mappings():
        boy = r["kind"] == "delivery"
        key = (a.DELIVERY_DUES if boy else a.CUSTOMER_DUES, r["id"])
        out[key] = ("A delivery boy's dues" if boy else "A customer's dues", r["net"], "/balance")
    return out


async def run(db: AsyncSession) -> list[Finding]:
    found: list[Finding] = []
    total = Decimal(await db.scalar(_TOTAL) or 0)
    if total:
        found.append(_differs("Total debits and credits", "total", total, ZERO, "/accounting"))

    shown = await _shown(db)
    codes = sorted({code for code, _ in shown} | {a.DELIVERY_DUES, a.CUSTOMER_DUES})
    ledger: dict[Key, Decimal] = {
        (r["account_code"], r["party_id"]): r["net"]
        for r in (await db.execute(_LEDGER, {"codes": codes})).mappings()
    }
    for key in sorted(set(shown) | set(ledger), key=str):
        name, amount, link = shown.get(key, ("A removed record", ZERO, "/accounting"))
        posted = ledger.get(key, ZERO)
        if amount != posted:
            found.append(_differs(name, f"{key[0]}:{key[1]}", amount, posted, link))

    for r in (await db.execute(_INVENTORY)).mappings():
        found.append(
            Finding(
                rule="books_stock_count",
                subject=r["label"],
                severity="critical",
                title=f"{r['label']}: two stock counts disagree",
                detail=f"Sales use a count of {r['live']}, the stock history adds up to "
                f"{r['ledger']}.",
                fix=_FIX,
                link="/purchase",
            )
        )
    wrong_days = await stock_days_out_of_step(db)
    if wrong_days:
        found.append(
            Finding(
                rule="books_stock_value",
                subject="all",
                severity="critical",
                title="Stock value in the books is out of date",
                detail=f"{len(wrong_days)} day(s) differ, the first on {wrong_days[0]}.",
                fix=_FIX,
                link="/accounting",
            )
        )
    return found

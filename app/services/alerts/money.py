"""Money leaks: missing cash, money parked in the wrong place, old dues, entries made twice."""

from __future__ import annotations

import datetime as dt
import uuid
from decimal import Decimal

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.services.alerts.finding import Finding, day, inr
from app.services.ledger import accounts as a

UPI_SETTLE_DAYS = 3
OLD_DUE_DAYS = 15
RECENT_DAYS = 30
# Income-tax limits on cash; the alert sends the owner to a CA, it does not decide anything.
CASH_EXPENSE_LIMIT = Decimal(10000)
CASH_RECEIPT_LIMIT = Decimal(200000)

_BIG_CASH_EXPENSE = text(
    """
    SELECT e.business_date AS d, e.item_id AS id, i.name, SUM(e.amount) AS total
    FROM expenses e JOIN expense_items i ON i.id = e.item_id
    WHERE e.method = 'cash' AND e.business_date >= :from
    GROUP BY e.business_date, e.item_id, i.name HAVING SUM(e.amount) > :limit
    """
)
_BIG_CASH_RECEIPT = text(
    """
    SELECT d, id, name, SUM(amount) AS total FROM (
        SELECT s.business_date AS d, c.id, c.name, cl.amount
        FROM cash_ledger cl JOIN sales s ON s.id = cl.sale_id
        JOIN customers c ON c.id = s.customer_id
        WHERE cl.kind = 'cash' AND s.status = 'approved'
        UNION ALL
        SELECT cb.entry_date, c.id, c.name, cb.amount
        FROM customer_balances cb JOIN customers c ON c.id = cb.customer_id
        WHERE cb.kind = 'repayment' AND cb.method = 'cash'
        UNION ALL
        SELECT t.business_date, p.id, p.name, t.amount
        FROM transfers t JOIN people p ON p.id = t.source_person_id
        WHERE t.source_kind = 'person' AND t.dest_kind = 'cashier_box' AND t.method = 'cash'
    ) r WHERE d >= :from GROUP BY d, id, name HAVING SUM(amount) >= :limit
    """
)

# A shortage stays in every later count until it is explained, so only what changed since the
# count before is new.
_COUNTS = text(
    """
    WITH c AS (
        SELECT business_date AS d, note, counted - (
            SELECT COALESCE(SUM(l.debit - l.credit), 0)
            FROM journal_lines l JOIN journal_entries e ON e.id = l.entry_id
            WHERE l.account_code = :cash AND e.entry_date <= business_date) AS diff
        FROM cash_counts
    ), n AS (SELECT d, note, diff, diff - COALESCE(LAG(diff) OVER (ORDER BY d), 0) AS new FROM c)
    SELECT d, note, diff, new FROM n WHERE new <> 0 ORDER BY d
    """
)
# First day each balance went below zero. A bank or vendor only counts if it still is; cash can
# never have been below zero, so an earlier dip is still a mistake.
_BELOW_ZERO = text(
    """
    WITH daily AS (
        SELECT l.account_code AS code, l.party_id, e.entry_date AS d,
               SUM(l.debit - l.credit) AS s
        FROM journal_lines l JOIN journal_entries e ON e.id = l.entry_id
        WHERE l.account_code IN (:cash, :upi, :bank, :vendor)
        GROUP BY 1, 2, 3
    ), running AS (
        SELECT code, party_id, d,
               SUM(s) OVER (PARTITION BY code, party_id ORDER BY d) AS bal FROM daily
    )
    SELECT r.code, r.party_id, MIN(r.d) FILTER (WHERE r.bal < 0) AS since, MIN(r.bal) AS lowest,
           COALESCE(v.name, b.name || ' · ' || ba.account_type) AS name
    FROM running r
    LEFT JOIN vendors v ON v.id = r.party_id
    LEFT JOIN bank_accounts ba ON ba.id = r.party_id
    LEFT JOIN banks b ON b.id = ba.bank_id
    GROUP BY r.code, r.party_id, v.name, b.name, ba.account_type
    HAVING MIN(r.bal) < 0
       AND (r.code IN (:cash, :upi) OR (array_agg(r.bal ORDER BY r.d DESC))[1] < 0)
    """
)
_PARKED = text(
    """
    SELECT l.account_code AS code, SUM(l.debit - l.credit) AS now,
           SUM(l.debit - l.credit) FILTER (WHERE e.entry_date <= :old) AS old
    FROM journal_lines l JOIN journal_entries e ON e.id = l.entry_id
    WHERE l.account_code IN (:upi, :online, :unexplained)
    GROUP BY l.account_code
    """
)
# Repayments clear the oldest due first; what is left started on the oldest unpaid charge.
_DUES = text(
    """
    WITH moves AS (
        SELECT 'delivery' AS kind, b.delivery_id AS id, u.name, b.kind AS k, b.amount,
               b.entry_date AS d, b.created_at AS t
        FROM delivery_balances b JOIN users u ON u.id = b.delivery_id
        UNION ALL
        SELECT 'customer', b.customer_id, c.name, b.kind, b.amount, b.entry_date, b.created_at
        FROM customer_balances b JOIN customers c ON c.id = b.customer_id
    ), bal AS (
        SELECT kind, id, name, SUM(CASE k WHEN 'charge' THEN amount ELSE -amount END) AS owes
        FROM moves GROUP BY kind, id, name
    ), charges AS (
        SELECT kind, id, d, amount,
               SUM(amount) OVER (PARTITION BY kind, id ORDER BY d DESC, t DESC) AS upto
        FROM moves WHERE k = 'charge'
    )
    SELECT b.kind, b.id, b.name, b.owes,
           (SELECT MIN(c.d) FROM charges c
            WHERE c.kind = b.kind AND c.id = b.id AND c.upto - c.amount < b.owes) AS since
    FROM bal b WHERE b.owes <> 0
    """
)
_HAND_DUES = text(
    """
    SELECT COUNT(*) AS n, COALESCE(SUM(amount), 0) AS total FROM (
        SELECT amount FROM delivery_balances
        WHERE kind = 'charge' AND sale_id IS NULL AND entry_date BETWEEN :from AND :today
        UNION ALL
        SELECT amount FROM customer_balances
        WHERE kind = 'charge' AND sale_id IS NULL AND entry_date BETWEEN :from AND :today) x
    """
)
_TWICE_SALE = text(
    """
    SELECT s.business_date AS d, COALESCE(u.name, c.name) AS who, COUNT(*) AS n,
           string_agg(COALESCE(s.invoice_no, '—'), ', ' ORDER BY s.created_at) AS invoices,
           MAX(l.amount) AS amount, MIN(s.id::text) AS id
    FROM sales s
    LEFT JOIN users u ON u.id = s.delivery_id
    LEFT JOIN customers c ON c.id = s.customer_id
    JOIN LATERAL (
        SELECT SUM((unit_price + other_sales_per_unit) * qty) AS amount,
               string_agg(cylinder_type_id::text || 'x' || qty, ',' ORDER BY cylinder_type_id, qty)
                 AS items
        FROM sale_lines WHERE sale_id = s.id) l ON TRUE
    WHERE s.status = 'approved' AND s.business_date >= :from
    GROUP BY s.business_date, COALESCE(s.delivery_id, s.customer_id), COALESCE(u.name, c.name),
             l.items, s.upi_total, s.online_total, s.balance_total
    HAVING COUNT(*) > 1
    """
)
_TWICE_EXPENSE = text(
    """
    SELECT e.business_date AS d, i.name, e.amount, COUNT(*) AS n, MIN(e.id::text) AS id
    FROM expenses e JOIN expense_items i ON i.id = e.item_id
    WHERE e.sale_id IS NULL AND e.business_date >= :from
    GROUP BY e.business_date, e.item_id, i.name, e.amount, e.delivery_id HAVING COUNT(*) > 1
    """
)
_TWICE_DEPOSIT = text(
    """
    SELECT business_date AS d, amount, COUNT(*) AS n, MIN(id::text) AS id
    FROM transfers
    WHERE sale_id IS NULL AND balance_entry_id IS NULL AND stock_entry_id IS NULL
      AND business_date >= :from
    GROUP BY business_date, amount, source_kind, source_bank_account_id, source_person_id,
             dest_kind, dest_bank_account_id, dest_vendor_id, dest_person_id
    HAVING COUNT(*) > 1
    """
)
_WRONG_PRICE = text(
    """
    SELECT s.id, s.business_date AS d, s.invoice_no, ct.label, sl.qty, sl.unit_price AS sold_at,
           p.unit_price AS price
    FROM sale_lines sl JOIN sales s ON s.id = sl.sale_id
    JOIN cylinder_types ct ON ct.id = sl.cylinder_type_id
    JOIN LATERAL (
        SELECT unit_price FROM prices
        WHERE cylinder_type_id = sl.cylinder_type_id AND effective_date <= s.business_date
        ORDER BY effective_date DESC LIMIT 1) p ON p.unit_price <> sl.unit_price
    WHERE s.status = 'approved' AND s.business_date >= :from
    """
)


async def _cash(db: AsyncSession) -> list[Finding]:
    found = []
    for r in (await db.execute(_COUNTS, {"cash": a.CASH})).mappings():
        short = r["new"] < 0
        kind, than = ("missing", "less") if short else ("extra", "more")
        note = f" Note: {r['note']}." if r["note"] else ""
        found.append(
            Finding(
                rule="cash_count",
                subject=str(r["d"]),
                severity="critical" if short else "warning",
                title=f"{inr(abs(r['new']))} cash {kind} on {day(r['d'])}",
                detail=f"The notes counted were {than} than the entries say.{note}",
                fix="Look for an expense, deposit or sale that day which was not entered or was "
                "entered wrong. This clears when the entries match the count.",
                amount=r["new"],
                business_date=r["d"],
                link=f"/day-sheet?date={r['d']}",
            )
        )
    names = {"cash": a.CASH, "upi": a.UPI_IN_BOX, "bank": a.BANK, "vendor": a.VENDOR}
    for r in (await db.execute(_BELOW_ZERO, names)).mappings():
        found.append(_below_zero(r["code"], r["party_id"], r["name"], r["since"], r["lowest"]))
    return found


def _below_zero(
    code: str, party: uuid.UUID | None, name: str | None, since: dt.date, amount: Decimal
) -> Finding:
    title, detail, fix, link = {
        a.CASH: (
            "Hand cash went below zero",
            "More notes were paid out than ever came in, which can't really happen.",
            "Some cash coming in was not entered, an expense or deposit is wrong, or cash was "
            "already in the box when you started using the app.",
            "/cashier-box",
        ),
        a.UPI_IN_BOX: (
            "UPI in the cashier box went below zero",
            "Digital money was spent from the box after it had already gone to the bank.",
            "Edit those digital expenses and pick the bank account they were paid from.",
            "/expenses",
        ),
        a.BANK: (
            f"{name} went below zero",
            "More was paid out of this account than the app knows was in it.",
            "Compare with the bank statement: a deposit may be missing or the opening balance "
            "wrong.",
            "/banking",
        ),
        a.VENDOR: (
            f"More bought from {name} than paid",
            "Purchases took more than the money deposited with this vendor.",
            "Enter the missing deposit, or treat it as money you still owe them.",
            "/deposits",
        ),
    }[code]
    return Finding(
        rule="below_zero",
        subject=f"{code}:{party}",
        severity="critical" if code == a.CASH else "warning",
        title=title,
        detail=f"{detail} Lowest: {inr(amount)}, first on {day(since)}.",
        fix=fix,
        amount=amount,
        business_date=since,
        link=link,
    )


async def _parked(db: AsyncSession, today: dt.date) -> list[Finding]:
    found = []
    params = {
        "upi": a.UPI_IN_BOX,
        "online": a.ONLINE_UNPICKED,
        "unexplained": a.UNEXPLAINED,
        "old": today - dt.timedelta(days=UPI_SETTLE_DAYS),
    }
    for r in (await db.execute(_PARKED, params)).mappings():
        amount: Decimal = r["now"]
        if r["code"] == a.UPI_IN_BOX:
            amount = min(amount, r["old"] or Decimal(0))
        if r["code"] == a.UPI_IN_BOX and amount > 0:
            found.append(
                Finding(
                    rule="upi_not_banked",
                    subject="all",
                    severity="warning",
                    title=f"{inr(amount)} of UPI has no bank account",
                    detail=f"It has been counted in the cashier box for over {UPI_SETTLE_DAYS} "
                    "days, but UPI money really sits in a bank.",
                    fix="Check which bank received it, then enter a deposit from the cashier box "
                    "to that account with method UPI.",
                    amount=amount,
                    link="/deposits",
                )
            )
        elif r["code"] == a.ONLINE_UNPICKED and amount:
            found.append(
                Finding(
                    rule="online_no_vendor",
                    subject="all",
                    severity="warning",
                    title=f"{inr(amount)} paid online is not with any vendor",
                    detail="Customers paid online, but the sale doesn't say which company got it, "
                    "so your balance with the vendor is too low.",
                    fix="Edit those invoices and pick who the online payment went to.",
                    amount=amount,
                    link="/corrections?tab=invoices",
                )
            )
        elif r["code"] == a.UNEXPLAINED and amount:
            found.append(
                Finding(
                    rule="sale_not_tallied",
                    subject="all",
                    severity="critical",
                    title=f"{inr(abs(amount))} of old sales doesn't tally",
                    detail="The payments on some sales don't add up to the sale value.",
                    fix="Open 'Unexplained difference' in Accounting to see which invoices, and "
                    "correct them.",
                    amount=amount,
                    link="/accounting?account=1999",
                    owner_only=True,
                )
            )
    return found


async def _dues(db: AsyncSession, today: dt.date) -> list[Finding]:
    found = []
    for r in (await db.execute(_DUES)).mappings():
        subject = f"{r['kind']}:{r['id']}"
        if r["owes"] < 0:
            found.append(
                Finding(
                    rule="overpaid",
                    subject=subject,
                    severity="warning",
                    title=f"{r['name']} has paid {inr(-r['owes'])} too much",
                    detail="They paid back more than they owed.",
                    fix="A repayment may be entered twice, or a sale's balance is missing.",
                    amount=r["owes"],
                    link="/balance",
                )
            )
        elif r["since"] and (today - r["since"]).days > OLD_DUE_DAYS:
            found.append(
                Finding(
                    rule="old_due",
                    subject=subject,
                    severity="warning",
                    title=f"{r['name']} still owes {inr(r['owes'])}",
                    detail=f"The oldest unpaid part is from {day(r['since'])}, "
                    f"{(today - r['since']).days} days ago.",
                    fix="Collect it and enter the repayment on the Balance page.",
                    amount=r["owes"],
                    business_date=r["since"],
                    link="/balance",
                )
            )
    window = {"from": today - dt.timedelta(days=RECENT_DAYS), "today": today}
    hand = (await db.execute(_HAND_DUES, window)).mappings().one()
    if hand["n"]:
        found.append(
            Finding(
                rule="dues_by_hand",
                subject="all",
                severity="info",
                title=f"{inr(hand['total'])} of dues added by hand",
                detail=f"{hand['n']} due(s) in the last {RECENT_DAYS} days did not come from a "
                "sale. They are kept out of profit.",
                fix="Check that each one has a real reason, such as an old debt or a shortage.",
                amount=hand["total"],
                link="/balance",
                owner_only=True,
            )
        )
    return found


async def _twice(db: AsyncSession, today: dt.date) -> list[Finding]:
    params = {"from": today - dt.timedelta(days=RECENT_DAYS)}
    found = []
    for r in (await db.execute(_TWICE_SALE, params)).mappings():
        found.append(
            Finding(
                rule="sale_twice",
                subject=r["id"],
                severity="warning",
                title=f"Possible double sale: {r['who']}, {day(r['d'])}",
                detail=f"{r['n']} sales with the same cylinders and payments ({inr(r['amount'])} "
                f"each). Invoices: {r['invoices']}.",
                fix="If it is the same sale entered twice, cancel one of them.",
                amount=r["amount"],
                business_date=r["d"],
                link=f"/corrections?tab=invoices&date={r['d']}",
            )
        )
    for query, rule, what, tab in (
        (_TWICE_EXPENSE, "expense_twice", "expense", "expenses"),
        (_TWICE_DEPOSIT, "deposit_twice", "deposit", "deposits"),
    ):
        for r in (await db.execute(query, params)).mappings():
            found.append(
                Finding(
                    rule=rule,
                    subject=r["id"],
                    severity="warning",
                    title=f"Possible double {what} on {day(r['d'])}",
                    detail=f"{r['n']} entries of {inr(r['amount'])} that look the same.",
                    fix=f"If the {what} was entered twice, delete one of them.",
                    amount=r["amount"],
                    business_date=r["d"],
                    link=f"/corrections?tab={tab}&date={r['d']}",
                )
            )
    for r in (await db.execute(_WRONG_PRICE, params)).mappings():
        found.append(
            Finding(
                rule="old_price",
                subject=f"{r['id']}:{r['label']}",
                severity="warning",
                title=f"Invoice {r['invoice_no'] or '—'} used a different price",
                detail=f"{r['label']} was sold at {inr(r['sold_at'])}, but the price for "
                f"{day(r['d'])} is now {inr(r['price'])}.",
                fix="If the new price is right, edit the invoice and save it again.",
                amount=(r["price"] - r["sold_at"]) * r["qty"],
                business_date=r["d"],
                link=f"/corrections?tab=invoices&date={r['d']}",
            )
        )
    return found


async def _big_cash(db: AsyncSession, today: dt.date) -> list[Finding]:
    since = today - dt.timedelta(days=RECENT_DAYS)
    found = []
    for query, limit, rule, what, fix in (
        (
            _BIG_CASH_EXPENSE,
            CASH_EXPENSE_LIMIT,
            "big_cash_expense",
            "paid in cash for",
            "Cash above ₹10,000 to one person in a day may not count as an expense for income "
            "tax. Pay by bank next time and ask your CA about this one.",
        ),
        (
            _BIG_CASH_RECEIPT,
            CASH_RECEIPT_LIMIT,
            "big_cash_receipt",
            "taken in cash from",
            "Income-tax law does not allow ₹2,00,000 or more in cash from one person in a day. "
            "Ask your CA now, and take such amounts through the bank.",
        ),
    ):
        for r in (await db.execute(query, {"from": since, "limit": limit})).mappings():
            found.append(
                Finding(
                    rule=rule,
                    subject=f"{r['id']}:{r['d']}",
                    severity="info" if rule == "big_cash_expense" else "warning",
                    title=f"{inr(r['total'])} {what} {r['name']} on {day(r['d'])}",
                    detail=f"This is over the {inr(limit)} a day limit for cash.",
                    fix=fix,
                    amount=r["total"],
                    business_date=r["d"],
                    link=f"/day-sheet?date={r['d']}",
                    owner_only=True,
                )
            )
    return found


async def run(db: AsyncSession, today: dt.date) -> list[Finding]:
    return [
        *await _cash(db),
        *await _parked(db, today),
        *await _dues(db, today),
        *await _twice(db, today),
        *await _big_cash(db, today),
    ]

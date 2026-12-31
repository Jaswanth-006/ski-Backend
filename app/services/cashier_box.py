"""Cashier box service (Phase 8-A).

The cashier box is a single running cash-in-hand balance that carries across days:
    balance = (cash + UPI collected) + balance repayments + money put into the box
              − expenses − box-sourced deposits
              ± starting cash, owner's money, staff advances and salaries.

Expenses paid straight from a bank account never touch the box. Route expenses entered with a
sale (expenses.sale_id) are left out: the delivery boy spent that cash before handing in, so it
never reached the box.
It is derived, so today's closing is automatically tomorrow's opening. Sales records stay
immutable; the box only reflects them plus deposits out.
"""

from __future__ import annotations

import datetime as dt
from decimal import Decimal

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.schemas.cashier_box import CashierBoxOut

# Collected (cash + UPI) attributed to a sale's business date.
_COLLECTED = text(
    "SELECT COALESCE(SUM(cl.amount), 0) FROM cash_ledger cl JOIN sales s ON s.id = cl.sale_id "
    "WHERE cl.kind IN ('cash','upi') AND s.status = 'approved' AND s.business_date <= :bound"
)
_EXPENSES = text(
    "SELECT COALESCE(SUM(amount), 0) FROM expenses "
    "WHERE sale_id IS NULL AND bank_account_id IS NULL AND business_date <= :bound"
)
# Money delivery boys and customers paid back on their balance.
_REPAID = text(
    """
    SELECT COALESCE(SUM(amount), 0) FROM (
        SELECT amount, method, entry_date FROM delivery_balances WHERE kind = 'repayment'
        UNION ALL
        SELECT amount, method, entry_date FROM customer_balances WHERE kind = 'repayment'
    ) r
    WHERE entry_date <= :bound AND (CAST(:method AS text) IS NULL OR method = :method)
    """
)
# Deposits out of the box that you recorded (sale-made ones are counted as UPI to bank).
_DEPOSITS = text(
    "SELECT COALESCE(SUM(amount), 0) FROM transfers "
    "WHERE source_kind = 'cashier_box' AND sale_id IS NULL AND balance_entry_id IS NULL "
    "AND business_date <= :bound "
    "AND (CAST(:method AS text) IS NULL OR method = :method)"
)
# UPI from sales and repayments sent on to a bank account: out of the box, never notes.
_SALE_UPI_OUT = text(
    "SELECT COALESCE(SUM(amount), 0) FROM transfers "
    "WHERE source_kind = 'cashier_box' "
    "AND (sale_id IS NOT NULL OR balance_entry_id IS NOT NULL) AND business_date <= :bound"
)
# Money into the box: a debtor paying back, a creditor lending, cash drawn from a bank.
_RECEIVED = text(
    "SELECT COALESCE(SUM(amount), 0) FROM transfers "
    "WHERE dest_kind = 'cashier_box' AND business_date <= :bound "
    "AND (CAST(:method AS text) IS NULL OR method = :method)"
)
# Hand cash only — physical notes: cash collected, cash-method expenses, box deposits out.
_CASH_ONLY = text(
    "SELECT COALESCE(SUM(cl.amount), 0) FROM cash_ledger cl JOIN sales s ON s.id = cl.sale_id "
    "WHERE cl.kind = 'cash' AND s.status = 'approved' AND s.business_date <= :bound"
)
_CASH_EXPENSES = text(
    "SELECT COALESCE(SUM(amount), 0) FROM expenses "
    "WHERE method = 'cash' AND sale_id IS NULL AND business_date <= :bound"
)

# Starting cash, owner's money, staff advances and salaries that went through the box.
_OTHER = text(
    "SELECT COALESCE(SUM(delta) FILTER (WHERE delta > 0), 0) AS money_in, "
    "COALESCE(-SUM(delta) FILTER (WHERE delta < 0), 0) AS money_out, "
    "COALESCE(SUM(delta) FILTER (WHERE method = 'cash'), 0) AS notes "
    "FROM money_flow WHERE bank_account_id IS NULL AND business_date <= :bound"
)


async def _cumulative(db: AsyncSession, bound: dt.date) -> dict[str, Decimal]:
    """Totals for every business date up to and including ``bound``."""
    params = {"bound": bound}
    collected = Decimal(await db.scalar(_COLLECTED, params) or 0)
    expenses = Decimal(await db.scalar(_EXPENSES, params) or 0)
    deposits = Decimal(await db.scalar(_DEPOSITS, {**params, "method": None}) or 0)
    # Only cash-method deposits take physical notes out of the box.
    cash_deposits = Decimal(await db.scalar(_DEPOSITS, {**params, "method": "cash"}) or 0)
    sale_upi_out = Decimal(await db.scalar(_SALE_UPI_OUT, params) or 0)
    cash_collected = Decimal(await db.scalar(_CASH_ONLY, params) or 0)
    cash_expenses = Decimal(await db.scalar(_CASH_EXPENSES, params) or 0)
    repaid = Decimal(await db.scalar(_REPAID, {**params, "method": None}) or 0)
    cash_repaid = Decimal(await db.scalar(_REPAID, {**params, "method": "cash"}) or 0)
    received = Decimal(await db.scalar(_RECEIVED, {**params, "method": None}) or 0)
    cash_received = Decimal(await db.scalar(_RECEIVED, {**params, "method": "cash"}) or 0)
    other = (await db.execute(_OTHER, params)).one()
    return {
        "other_in": other.money_in,
        "other_out": other.money_out,
        "collected": collected,
        "repaid": repaid,
        "expenses": expenses,
        "deposits": deposits,
        "upi_to_bank": sale_upi_out,
        "received": received,
        "closing": collected
        + repaid
        + received
        + other.money_in
        - expenses
        - deposits
        - sale_upi_out
        - other.money_out,
        "cash_collected": cash_collected,
        "cash_repaid": cash_repaid,
        "hand_cash_closing": cash_collected
        + cash_repaid
        + cash_received
        + other.notes
        - cash_expenses
        - cash_deposits,
    }


async def cashier_box(db: AsyncSession, on_date: dt.date) -> CashierBoxOut:
    prev = await _cumulative(db, on_date - dt.timedelta(days=1))
    cur = await _cumulative(db, on_date)
    return CashierBoxOut(
        business_date=on_date,
        opening=prev["closing"],
        collected=cur["collected"] - prev["collected"],
        repaid=cur["repaid"] - prev["repaid"],
        expenses=cur["expenses"] - prev["expenses"],
        deposited=cur["deposits"] - prev["deposits"],
        upi_to_bank=cur["upi_to_bank"] - prev["upi_to_bank"],
        received=cur["received"] - prev["received"],
        other_in=cur["other_in"] - prev["other_in"],
        other_out=cur["other_out"] - prev["other_out"],
        closing=cur["closing"],
        hand_cash_opening=prev["hand_cash_closing"],
        hand_cash_collected=cur["cash_collected"] - prev["cash_collected"],
        hand_cash_repaid=cur["cash_repaid"] - prev["cash_repaid"],
        hand_cash_closing=cur["hand_cash_closing"],
    )


async def opening_closing(db: AsyncSession, on_date: dt.date) -> tuple[Decimal, Decimal]:
    """Just the (opening, closing) balances for a date — used by the day sheet."""
    box = await cashier_box(db, on_date)
    return box.opening, box.closing

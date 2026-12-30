"""Cashier box schema (Phase 8-A) — persistent cash-in-hand."""

from __future__ import annotations

import datetime as dt
from decimal import Decimal

from pydantic import BaseModel


class CashierBoxOut(BaseModel):
    business_date: dt.date
    opening: Decimal  # carried from the previous day's closing
    collected: Decimal  # cash + UPI collected on this date
    repaid: Decimal  # balance repayments received on this date (cash + UPI)
    expenses: Decimal  # expenses on this date
    deposited: Decimal  # deposits out of the box recorded on this date
    upi_to_bank: Decimal = Decimal(0)  # sale / repayment UPI sent on to a bank on this date
    # Money put into the box on this date (debtor paid back, creditor lent, bank withdrawal).
    received: Decimal = Decimal(0)
    # Starting cash, owner's money, staff advances and salaries on this date.
    other_in: Decimal = Decimal(0)
    other_out: Decimal = Decimal(0)
    # opening + collected + repaid + received + other_in
    # − expenses − deposited − upi_to_bank − other_out
    closing: Decimal
    # Physical hand cash only (excludes UPI): cash collected + cash repaid + cash received
    # − cash expenses − cash deposits.
    hand_cash_opening: Decimal
    hand_cash_collected: Decimal
    hand_cash_repaid: Decimal
    hand_cash_closing: Decimal

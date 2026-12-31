"""Accounting statements read from the double-entry ledger."""

from __future__ import annotations

import datetime as dt
import uuid
from decimal import Decimal
from typing import Literal

from pydantic import BaseModel

AccountType = Literal["asset", "liability", "equity", "income", "expense"]


class AccountRow(BaseModel):
    code: str
    name: str
    type: AccountType
    debit: Decimal  # balance if it is a debit balance, else 0
    credit: Decimal


class TrialBalanceOut(BaseModel):
    as_of: dt.date
    rows: list[AccountRow]
    total_debit: Decimal
    total_credit: Decimal


class StatementRow(BaseModel):
    """One line of a statement; amounts are positive when normal for its side."""

    code: str
    name: str
    party_id: uuid.UUID | None = None
    amount: Decimal


class ProfitLossOut(BaseModel):
    start: dt.date
    end: dt.date
    income: list[StatementRow]
    total_income: Decimal
    cost_of_sales: Decimal  # what the cylinders sold in the range had cost
    gross_profit: Decimal
    expenses: list[StatementRow]  # per expense item, and stock losses
    total_expenses: Decimal
    net_profit: Decimal


class TradingOut(BaseModel):
    """opening_stock + purchases + gross_profit = sales + stock_lost + closing_stock"""

    start: dt.date
    end: dt.date
    opening_stock: Decimal
    purchases: Decimal
    sales: Decimal
    stock_lost: Decimal  # lost, damaged and corrected stock, at cost; shown in the P&L too
    closing_stock: Decimal
    cost_of_sales: Decimal
    gross_profit: Decimal


class BalanceSheetOut(BaseModel):
    as_of: dt.date
    assets: list[StatementRow]
    total_assets: Decimal
    liabilities: list[StatementRow]
    total_liabilities: Decimal
    equity: list[StatementRow]  # includes the profit made so far
    total_equity: Decimal


class PartyBalance(BaseModel):
    party_id: uuid.UUID | None
    name: str
    balance: Decimal  # debit − credit


class LedgerRow(BaseModel):
    entry_id: int
    entry_date: dt.date
    narration: str
    party_name: str | None
    debit: Decimal
    credit: Decimal
    balance: Decimal  # running, debit − credit
    is_reversal: bool


class AccountLedgerOut(BaseModel):
    code: str
    name: str
    type: AccountType
    start: dt.date
    end: dt.date
    opening: Decimal
    rows: list[LedgerRow]
    total_debit: Decimal
    total_credit: Decimal
    closing: Decimal
    parties: list[PartyBalance]  # who / what the closing balance is made of


class JournalLineOut(BaseModel):
    account_code: str
    account_name: str
    party_name: str | None
    debit: Decimal
    credit: Decimal


class JournalEntryOut(BaseModel):
    id: int
    entry_date: dt.date
    narration: str
    source_kind: str
    source_id: str
    reverses_id: int | None
    posted_at: dt.datetime
    lines: list[JournalLineOut]


class AnnualPart(BaseModel):
    """One account inside a line of the year-end statements."""

    code: str
    name: str
    amount: Decimal
    previous: Decimal


class AnnualLine(BaseModel):
    name: str
    amount: Decimal
    previous: Decimal  # the financial year before
    parts: list[AnnualPart]


class AnnualOut(BaseModel):
    """Balance sheet and statement of profit and loss in ICAI's non-corporate format."""

    start: dt.date
    end: dt.date
    previous_start: dt.date
    previous_end: dt.date
    income: list[AnnualLine]
    total_income: AnnualLine
    expenses: list[AnnualLine]
    total_expenses: AnnualLine
    profit: AnnualLine
    capital: list[AnnualLine]  # movements in the owner's capital account
    capital_closing: AnnualLine
    liabilities: list[AnnualLine]
    total_liabilities: AnnualLine  # with the owner's capital
    assets: list[AnnualLine]
    total_assets: AnnualLine

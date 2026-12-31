"""Bank statement upload and matching."""

from __future__ import annotations

import datetime as dt
import uuid
from decimal import Decimal

from pydantic import BaseModel, Field


class StatementUpload(BaseModel):
    file_name: str = Field(min_length=1, max_length=200)
    content_base64: str = Field(min_length=1, max_length=7_000_000)  # about 5 MB of file
    # Lines before this day are left out: they were before the account was kept in the app.
    ignore_before: dt.date | None = None


class StatementResult(BaseModel):
    added: int
    already_there: int
    ignored: int  # before `ignore_before`
    matched: int
    not_in_app: int  # lines of this account still without an entry


class StatementOut(BaseModel):
    id: uuid.UUID
    file_name: str
    start_date: dt.date
    end_date: dt.date
    closing_balance: Decimal | None
    lines: int
    uploaded_by: str | None
    uploaded_at: dt.datetime


class AccountMatchOut(BaseModel):
    """One bank account: how well the app and the bank agree."""

    account_id: uuid.UUID
    name: str
    first_entry: dt.date | None  # first day the app has an entry for this account
    statement_until: dt.date | None
    bank_balance: Decimal | None  # on `statement_until`, as the bank says
    app_balance: Decimal | None  # on the same day, as the app says
    not_in_app: int
    not_in_app_total: Decimal
    not_in_bank: int  # entries the statement should have shown by now
    not_in_bank_total: Decimal


class BankLineOut(BaseModel):
    id: uuid.UUID
    date: dt.date
    description: str
    reference: str | None
    amount: Decimal  # money in is positive


class AppEntryOut(BaseModel):
    id: uuid.UUID
    date: dt.date
    description: str
    amount: Decimal
    is_late: bool  # the statement covers this day but does not have it


class MatchOut(BaseModel):
    id: uuid.UUID
    is_auto: bool
    lines: list[BankLineOut]
    entries: list[AppEntryOut]


class AccountDetailOut(BaseModel):
    account: AccountMatchOut
    lines: list[BankLineOut]  # in the bank, not in the app
    entries: list[AppEntryOut]  # in the app, not in the bank
    matches: list[MatchOut]  # newest first
    statements: list[StatementOut]


class MatchCreate(BaseModel):
    line_ids: list[uuid.UUID] = Field(max_length=500)
    entry_ids: list[uuid.UUID] = Field(max_length=500)

"""Starting cash, owner's money, staff advances and salaries."""

from __future__ import annotations

import datetime as dt
import uuid
from decimal import Decimal
from typing import Literal

from pydantic import BaseModel, Field, field_validator, model_validator

from app.schemas.sales import Amount, Amount0

Kind = Literal[
    "opening_cash", "owner_in", "owner_out", "other_income", "advance", "advance_back", "salary"
]
STAFF_KINDS = ("advance", "advance_back", "salary")


class StaffCreate(BaseModel):
    name: str = Field(min_length=1, max_length=120)
    monthly_salary: Amount | None = None

    @field_validator("name")
    @classmethod
    def _strip(cls, v: str) -> str:
        if not v.strip():
            raise ValueError("name is required")
        return v.strip()


class StaffUpdate(StaffCreate):
    is_active: bool = True


class StaffOut(BaseModel):
    id: uuid.UUID
    name: str
    monthly_salary: Decimal | None
    is_active: bool
    advance_balance: Decimal  # advance still to be cut from salary or paid back
    last_salary_date: dt.date | None


class MoneyMovementCreate(BaseModel):
    business_date: dt.date
    kind: Kind
    amount: Amount  # salary: the full salary, before any advance is cut
    advance_cut: Amount0 = Decimal(0)
    method: Literal["cash", "digital"] = "cash"
    # Digital only: the bank account it went through (else the UPI in the cashier box).
    bank_account_id: uuid.UUID | None = None
    staff_id: uuid.UUID | None = None
    note: str | None = Field(default=None, max_length=280)

    @model_validator(mode="after")
    def _fits_kind(self) -> MoneyMovementCreate:
        if (self.staff_id is not None) != (self.kind in STAFF_KINDS):
            raise ValueError("choose a staff member for advances and salaries only")
        if self.advance_cut and self.kind != "salary":
            raise ValueError("only a salary can have an advance cut from it")
        if self.advance_cut > self.amount:
            raise ValueError("the advance cut is more than the salary")
        if self.method != "digital" or self.kind == "opening_cash":
            self.bank_account_id = None
        return self


class MoneyMovementEdit(MoneyMovementCreate):
    reason: str = Field(min_length=3, max_length=280)


class MoneyMovementOut(BaseModel):
    id: uuid.UUID
    business_date: dt.date
    kind: Kind
    amount: Decimal
    advance_cut: Decimal
    method: str
    bank_account_id: uuid.UUID | None
    staff_id: uuid.UUID | None
    staff_name: str | None
    note: str | None
    created_at: dt.datetime

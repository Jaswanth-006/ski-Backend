"""Expense schemas (Phase 4-C)."""

from __future__ import annotations

import datetime as dt
import uuid
from decimal import Decimal

from pydantic import BaseModel, Field, field_validator, model_validator

from app.schemas.sales import Amount


class ExpenseCreate(BaseModel):
    business_date: dt.date
    item_id: uuid.UUID
    amount: Amount
    method: str
    # Digital only: the bank account it was paid from (else it comes out of the cashier box).
    bank_account_id: uuid.UUID | None = None
    note: str | None = Field(default=None, max_length=280)
    delivery_id: uuid.UUID | None = None  # attribute this expense to a delivery boy

    @field_validator("method")
    @classmethod
    def check_method(cls, value: str) -> str:
        if value not in ("cash", "digital"):
            raise ValueError("method must be 'cash' or 'digital'")
        return value

    @model_validator(mode="after")
    def _bank(self) -> ExpenseCreate:
        if self.method != "digital":
            self.bank_account_id = None
        return self


class ExpenseOut(BaseModel):
    id: uuid.UUID
    business_date: dt.date
    item_id: uuid.UUID
    item_name: str
    amount: Decimal
    method: str
    bank_account_id: uuid.UUID | None = None
    note: str | None
    delivery_id: uuid.UUID | None
    delivery_name: str | None
    created_at: dt.datetime

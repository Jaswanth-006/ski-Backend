"""Cheques received and given."""

from __future__ import annotations

import datetime as dt
import uuid
from decimal import Decimal
from typing import Literal

from pydantic import BaseModel, Field, field_validator, model_validator

from app.schemas.sales import Amount

Direction = Literal["received", "given"]
Party = Literal["customer", "person", "vendor", "expense"]
ChequeStatus = Literal["pending", "deposited", "cleared", "bounced", "cancelled"]
PARTIES: dict[str, tuple[str, ...]] = {
    "received": ("customer", "person"),
    "given": ("person", "vendor", "expense"),
}


class ChequeCreate(BaseModel):
    direction: Direction
    cheque_no: str = Field(pattern=r"^\d{6}$")
    cheque_date: dt.date  # written on the cheque; may be later than today
    entry_date: dt.date  # the day it was received or given
    amount: Amount
    party_kind: Party
    party_id: uuid.UUID  # customer, debtor/creditor, vendor or expense item
    drawn_on: str | None = Field(default=None, max_length=80)  # received: the customer's bank
    bank_account_id: uuid.UUID | None = None  # given: our account it will be paid from
    note: str | None = Field(default=None, max_length=280)

    @field_validator("drawn_on", "note")
    @classmethod
    def _strip(cls, v: str | None) -> str | None:
        return (v or "").strip() or None

    @model_validator(mode="after")
    def _fits_direction(self) -> ChequeCreate:
        if self.party_kind not in PARTIES[self.direction]:
            raise ValueError(f"a cheque {self.direction} can't be for this kind of party")
        if self.direction == "received":
            if not self.drawn_on:
                raise ValueError("enter the bank named on the cheque")
            self.bank_account_id = None
        else:
            if self.bank_account_id is None:
                raise ValueError("choose the bank account the cheque is from")
            self.drawn_on = None
        return self


class ChequeMove(BaseModel):
    """What happened to it: put in the bank, cleared, bounced, or cancelled / handed back."""

    status: Literal["deposited", "cleared", "bounced", "cancelled"]
    on: dt.date
    bank_account_id: uuid.UUID | None = None  # deposited: into which of our accounts
    reason: str | None = Field(default=None, max_length=280)

    @model_validator(mode="after")
    def _complete(self) -> ChequeMove:
        self.reason = (self.reason or "").strip() or None
        if self.status == "deposited" and self.bank_account_id is None:
            raise ValueError("choose the bank account it was put into")
        if self.status in ("bounced", "cancelled") and not self.reason:
            raise ValueError("give the reason")
        return self


class ChequeOut(BaseModel):
    id: uuid.UUID
    direction: Direction
    cheque_no: str
    cheque_date: dt.date
    entry_date: dt.date
    amount: Decimal
    party_kind: Party
    party_id: uuid.UUID
    party_name: str
    drawn_on: str | None
    bank_account_id: uuid.UUID | None
    bank_account_name: str | None
    note: str | None
    status: ChequeStatus
    deposited_on: dt.date | None
    settled_on: dt.date | None  # cleared, bounced or cancelled on
    reason: str | None
    valid_until: dt.date  # last day a bank takes it: three months from the cheque's date

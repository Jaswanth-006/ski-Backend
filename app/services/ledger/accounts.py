"""Account codes (seeded by migration 0031)."""

from __future__ import annotations

import uuid
from decimal import Decimal

CASH = "1000"
UPI_IN_BOX = "1010"
BANK = "1100"
VENDOR = "1200"
ONLINE_UNPICKED = "1290"
DELIVERY_DUES = "1300"
CUSTOMER_DUES = "1310"
DEBTORS = "1320"
STAFF_ADVANCES = "1330"
STOCK = "1400"
UNEXPLAINED = "1999"
CREDITORS = "2000"
COST_NOT_ENTERED = "2100"
OPENING = "3000"
OWNER_IN = "3100"
OWNER_OUT = "3200"
DUES_BY_HAND = "3900"
SALES = "4000"
DELIVERY_EXTRA = "4010"
OTHER_INCOME = "4900"
COST_OF_SALES = "5000"
STOCK_LOSS = "5100"
STOCK_CORRECTION = "5200"
EXPENSES = "6000"
SALARIES = "6100"

# (account, party) → signed amount: a debit is positive, a credit negative.
Lines = dict[tuple[str, uuid.UUID | None], Decimal]


def add(lines: Lines, account: str, amount: Decimal, party: uuid.UUID | None = None) -> None:
    key = (account, party)
    lines[key] = lines.get(key, Decimal(0)) + amount

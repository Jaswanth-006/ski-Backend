"""A small agency for the ledger and alert tests: a cylinder, bank, vendor and expense item."""

from __future__ import annotations

import datetime as dt
import uuid
from decimal import Decimal
from typing import Any

from app.core.config import settings
from httpx import AsyncClient, Response
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine

from tests.conftest import (
    TEST_ADMIN_PHONE,
    TEST_DELIVERY_PHONE,
    TEST_OFFICE_PHONE,
    TEST_PASSWORD,
    SeededUsers,
)


async def sql(statement: str, **params: Any) -> list[Any]:
    engine = create_async_engine(settings.database_url)
    async with engine.begin() as conn:
        res = await conn.execute(text(statement), params)
        rows = list(res.all()) if res.returns_rows else []
    await engine.dispose()
    return rows


class World:
    def __init__(self, http: AsyncClient, users: SeededUsers, day: dt.date) -> None:
        self.http, self.users, self.day = http, users, day
        self.tag = uuid.uuid4().hex[:8]
        self.admin: dict[str, str] = {}
        self.office: dict[str, str] = {}
        self.delivery: dict[str, str] = {}
        self.type_id = self.account = self.vendor = self.item = ""

    async def _token(self, phone: str) -> dict[str, str]:
        res = await self.http.post(
            "/v1/auth/login", json={"phone": phone, "password": TEST_PASSWORD}
        )
        return {"Authorization": f"Bearer {res.json()['access_token']}"}

    async def _new(self, path: str, **body: Any) -> str:
        res = await self.http.post(f"/v1/{path}", headers=self.admin, json=body)
        assert res.status_code == 201, res.text
        return str(res.json()["id"])

    async def build(self) -> World:
        self.admin = await self._token(TEST_ADMIN_PHONE)
        self.office = await self._token(TEST_OFFICE_PHONE)
        self.delivery = await self._token(TEST_DELIVERY_PHONE)
        name = f"ZZ {self.tag}"
        self.type_id = await self._new("cylinder-types", code=name, label=name)
        res = await self.http.put(
            "/v1/prices",
            headers=self.admin,
            json={
                "cylinder_type_id": self.type_id,
                "unit_price": 1000,
                "effective_date": "2000-01-01",
            },
        )
        assert res.is_success, res.text
        bank = await self._new("banks", name=name)
        self.account = await self._new(
            "bank-accounts", bank_id=bank, account_type="current", opening_balance=5000
        )
        self.vendor = await self._new("vendors", name=name, opening_balance=50000)
        self.item = await self._new("expense-items", name=name)
        return self

    async def buy(self, qty: int, amount: int | None, day: dt.date | None = None) -> None:
        body: dict[str, Any] = {
            "invoice_no": f"P-{self.tag}",
            "business_date": (day or self.day).isoformat(),
            "cylinders": [{"cylinder_type_id": self.type_id, "qty": qty}],
        }
        if amount is not None:
            body["purchase"] = {"amount": amount, "vendor_id": self.vendor}
        res = await self.http.post("/v1/stock/ac4", headers=self.admin, json=body)
        assert res.status_code == 201, res.text

    def sale_body(self, qty: int, cash_500s: int, **extra: Any) -> dict[str, Any]:
        return {
            "invoice_no": f"S-{self.tag}",
            "delivery_id": str(self.users.delivery_id),
            "business_date": self.day.isoformat(),
            "lines": [{"cylinder_type_id": self.type_id, "qty": qty, **extra.pop("line", {})}],
            "denominations": [{"note_value": 500, "note_count": cash_500s}] if cash_500s else [],
            **extra,
        }

    async def post_sale(self, body: dict[str, Any], key: str | None = None) -> Response:
        return await self.http.post(
            "/v1/sales",
            headers={**self.office, "Idempotency-Key": key or str(uuid.uuid4())},
            json=body,
        )

    async def sell(self, qty: int, cash_500s: int, **extra: Any) -> str:
        res = await self.post_sale(self.sale_body(qty, cash_500s, **extra))
        assert res.status_code == 201, res.text
        return str(res.json()["id"])

    async def on_ledger(self, code: str, party: str | None = None) -> Decimal:
        """Balance (debit − credit) of an account on the test day, optionally for one party."""
        params = {"start": self.day.isoformat(), "end": self.day.isoformat()}
        if party:
            params["party_id"] = party
        res = await self.http.get(
            f"/v1/accounting/ledger/{code}", headers=self.admin, params=params
        )
        assert res.status_code == 200, res.text
        return Decimal(res.json()["closing"])

    async def alerts(self, headers: dict[str, str] | None = None) -> list[dict[str, Any]]:
        res = await self.http.get("/v1/alerts", headers=headers or self.admin)
        assert res.status_code == 200, res.text
        return [a for a in res.json()["alerts"] if a["status"] != "resolved"]

    async def books_problems(self) -> list[dict[str, Any]]:
        """Books alerts, leaving out stock counts that other tests' clean-up left behind."""
        name = f"ZZ {self.tag}"
        return [
            a
            for a in await self.alerts()
            if a["rule"].startswith("books_")
            and (a["rule"] != "books_stock_count" or name in a["title"])
        ]

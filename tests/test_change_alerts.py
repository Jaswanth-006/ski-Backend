"""Alerts for changes made after the event: the ways money can be hidden by editing."""

from __future__ import annotations

import datetime as dt
import uuid
from decimal import Decimal
from typing import Any

from httpx import AsyncClient

from tests.conftest import SeededUsers
from tests.ledger_world import World, sql

Client = tuple[AsyncClient, SeededUsers]


async def _edit(w: World, sale: str, who: dict[str, str], body: dict[str, Any]) -> None:
    res = await w.http.post(
        f"/v1/sales/{sale}/edit",
        headers={**who, "Idempotency-Key": str(uuid.uuid4())},
        json={"reason": "typed wrong", "sale": body},
    )
    assert res.is_success, res.text


async def _of(w: World, rule: str, word: str) -> list[dict[str, Any]]:
    return [a for a in await w.alerts() if a["rule"] == rule and word in a["title"]]


async def test_a_sale_edited_to_show_less_money_is_flagged(client: Client) -> None:
    w = await World(*client, dt.date(2089, 1, 5)).build()
    await w.buy(20, 16000)
    sale = await w.sell(4, 8)
    await _edit(w, sale, w.office, w.sale_body(4, 6, balance_total=1000))
    (alert,) = await _of(w, "sale_lowered", w.tag)
    assert Decimal(alert["amount"]) == 1000 and "₹4,000 to ₹3,000" in alert["detail"]
    diesel = [{"item_id": w.item, "amount": 500}]
    await _edit(w, await w.sell(4, 8), w.office, w.sale_body(4, 7, expenses=diesel))
    assert len(await _of(w, "sale_lowered", w.tag)) == 2  # spent on the route: less handed over
    office = [a["rule"] for a in await w.alerts(w.office)]
    assert "sale_lowered" not in office


async def test_an_equal_edit_and_the_owners_own_edit_are_not(client: Client) -> None:
    w = await World(*client, dt.date(2089, 1, 6)).build()
    await w.buy(20, 16000)
    diesel = [{"item_id": w.item, "amount": 500}]
    sale = await w.sell(4, 7, expenses=diesel)
    await _edit(w, sale, w.office, w.sale_body(4, 7, expenses=diesel))
    await _edit(w, await w.sell(3, 6), w.admin, w.sale_body(2, 4))
    assert await _of(w, "sale_lowered", w.tag) == []


async def test_a_count_lowered_by_hand_is_flagged(client: Client) -> None:
    w = await World(*client, dt.date(2089, 1, 7)).build()
    await w.buy(20, 16000)
    rows = (await w.http.get("/v1/inventory", headers=w.office)).json()
    version = next(r["version"] for r in rows if r["cylinder_type_id"] == w.type_id)
    res = await w.http.patch(
        f"/v1/inventory/{w.type_id}",
        headers={**w.office, "If-Match": str(version)},
        json={"quantity": 17},
    )
    assert res.is_success, res.text
    (alert,) = await _of(w, "stock_count_lowered", w.tag)
    assert alert["title"].startswith("3 full")


async def test_old_dates_typed_by_the_office_are_flagged(client: Client) -> None:
    today = (await sql("SELECT (now() AT TIME ZONE 'Asia/Kolkata')::date"))[0][0]
    w = await World(*client, today - dt.timedelta(days=9)).build()

    async def spend(who: dict[str, str], back: int) -> None:
        body = {
            "business_date": (today - dt.timedelta(days=back)).isoformat(),
            "item_id": w.item,
            "amount": 50,
            "method": "cash",
        }
        assert (await w.http.post("/v1/expenses", headers=who, json=body)).status_code == 201

    def late(alerts: list[dict[str, Any]]) -> set[str]:
        return {a["id"] for a in alerts if a["rule"] == "entered_late"}

    before = late(await w.alerts())
    await spend(w.office, 1)
    await spend(w.admin, 9)
    assert late(await w.alerts()) == before
    await spend(w.office, 9)
    assert late(await w.alerts()) - before


async def test_one_more_deleted_entry_opens_the_alert_again(client: Client) -> None:
    w = await World(*client, dt.date(2089, 1, 8)).build()

    async def delete_one() -> dict[str, Any]:
        body = {"business_date": "2089-01-08", "item_id": w.item, "amount": 5, "method": "cash"}
        made = await w.http.post("/v1/expenses", headers=w.admin, json=body)
        path = f"/v1/expenses/{made.json()['id']}/delete"
        await w.http.post(path, headers=w.admin, json={"reason": "wrong"})
        return next(a for a in await w.alerts() if a["rule"] == "entries_deleted")

    first = await delete_one()
    path = f"/v1/alerts/{first['id']}/review"
    await w.http.post(path, headers=w.admin, json={"reason": "seen"})
    again = await delete_one()
    assert again["id"] != first["id"] and again["status"] == "open"

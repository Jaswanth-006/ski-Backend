"""Several people saving at the same moment, and values the database can't hold."""

from __future__ import annotations

import asyncio
import datetime as dt
import uuid
from typing import Any

import pytest
from httpx import AsyncClient

from tests.conftest import SeededUsers
from tests.ledger_world import World, sql

DAY = dt.date(2088, 4, 4)
Client = tuple[AsyncClient, SeededUsers]


async def _live(w: World) -> int:
    rows = await sql("SELECT quantity FROM inventory WHERE cylinder_type_id = :t", t=w.type_id)
    return int(rows[0][0])


async def test_sales_of_the_same_cylinders_do_not_block_each_other(client: Client) -> None:
    w = await World(*client, DAY).build()
    other = await World(*client, DAY).build()
    await w.buy(50, 45000)
    await other.buy(50, 45000)
    both = [{"cylinder_type_id": t, "qty": 1} for t in (w.type_id, other.type_id)]
    body = {**w.sale_body(1, 4), "lines": both}
    bodies = [{**body, "lines": both[:: 1 if i % 2 else -1]} for i in range(8)]
    saved = await asyncio.gather(*[w.post_sale(b) for b in bodies])
    assert [r.status_code for r in saved] == [201] * 8
    assert await _live(w) == await _live(other) == 42


async def test_a_purchase_deleted_twice_at_once_leaves_the_count_right(client: Client) -> None:
    w = await World(*client, DAY).build()
    await w.buy(30, 27000)
    await w.buy(20, 18000)
    ((entry,),) = await sql(
        "SELECT entry_id FROM stock_ledger WHERE cylinder_type_id = :t AND delta = 20", t=w.type_id
    )
    path = f"/v1/stock/entries/{entry}/delete"
    tries = [w.http.post(path, headers=w.admin, json={"reason": "twice"}) for _ in range(4)]
    codes = sorted(r.status_code for r in await asyncio.gather(*tries))
    assert codes == [204, 404, 404, 404]
    assert await _live(w) == 30
    assert await w.books_problems() == []


@pytest.mark.parametrize("change", [{"amount": 10**18}, {"note": "a\x00b"}])
async def test_a_value_that_can_not_be_stored_is_refused_plainly(
    client: Client, change: dict[str, Any]
) -> None:
    w = await World(*client, DAY).build()
    body = {
        "business_date": DAY.isoformat(),
        "item_id": w.item,
        "amount": 5,
        "method": "cash",
        **change,
    }
    key = {"Idempotency-Key": str(uuid.uuid4())}
    res = await w.http.post("/v1/expenses", headers={**w.admin, **key}, json=body)
    assert res.status_code == 422 and "Not saved" in res.json()["detail"]

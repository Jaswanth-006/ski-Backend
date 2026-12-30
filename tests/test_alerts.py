"""Alerts open when something leaks or doesn't add up, clear by themselves, and can be reviewed."""

from __future__ import annotations

import datetime as dt
from decimal import Decimal
from typing import Any

from app.services.alerts.finding import inr
from httpx import AsyncClient

from tests.conftest import SeededUsers
from tests.ledger_world import World, sql

Client = tuple[AsyncClient, SeededUsers]


def _find(alerts: list[dict[str, Any]], rule: str, day: dt.date) -> list[dict[str, Any]]:
    return [a for a in alerts if a["rule"] == rule and a["business_date"] == day.isoformat()]


async def test_missing_cash_is_flagged_until_it_is_explained(client: Client) -> None:
    w = await World(*client, dt.date(2071, 3, 1)).build()
    await w.buy(5, 4000)
    await w.sell(2, 4)
    url = f"/v1/day-sheet/{w.day.isoformat()}"
    expected = Decimal((await w.http.get(url, headers=w.admin)).json()["expected_cash"])
    res = await w.http.post(
        f"{url}/close",
        headers=w.admin,
        json={"counted_cash": str(expected - 300), "note": "counted twice"},
    )
    assert res.status_code == 200, res.text
    assert Decimal(res.json()["counted_cash"]) == expected - 300
    (alert,) = _find(await w.alerts(), "cash_count", w.day)
    assert alert["severity"] == "critical" and Decimal(alert["amount"]) == -300
    assert "₹300 cash missing" in alert["title"]

    # The missing expense is found and entered: the alert clears without anyone touching it.
    res = await w.http.post(
        "/v1/expenses",
        headers=w.admin,
        json={
            "item_id": w.item,
            "amount": 300,
            "method": "cash",
            "business_date": w.day.isoformat(),
        },
    )
    assert res.status_code == 201, res.text
    assert _find(await w.alerts(), "cash_count", w.day) == []


async def test_possible_double_sale_can_be_reviewed_and_comes_back(client: Client) -> None:
    w = await World(*client, dt.date(2071, 4, 1)).build()
    await w.buy(20, 16000)
    await w.sell(2, 4)
    await w.sell(2, 4)
    (alert,) = _find(await w.alerts(w.office), "sale_twice", w.day)
    path = f"/v1/alerts/{alert['id']}/review"
    body = {"reason": "two trips"}
    assert (await w.http.post(path, headers=w.office, json=body)).status_code == 403
    assert (await w.http.post(path, headers=w.admin, json=body)).status_code == 204
    (alert,) = _find(await w.alerts(), "sale_twice", w.day)
    assert alert["status"] == "reviewed" and alert["review_note"] == "two trips"
    # Changed since: worth looking at again.
    await sql("UPDATE alerts SET amount = 1 WHERE id = :id", id=alert["id"])
    (alert,) = _find(await w.alerts(), "sale_twice", w.day)
    assert alert["status"] == "open"


async def test_changes_made_outside_the_app_are_caught(client: Client) -> None:
    w = await World(*client, dt.date(2071, 5, 1)).build()
    await w.buy(5, 4000)
    await sql(
        "UPDATE inventory SET quantity = quantity + 1 WHERE cylinder_type_id = :t", t=w.type_id
    )
    (alert,) = await w.books_problems()
    assert alert["rule"] == "books_stock_count" and alert["severity"] == "critical"
    res = await w.http.post(
        f"/v1/alerts/{alert['id']}/review", headers=w.admin, json={"reason": "ignore"}
    )
    assert res.status_code == 409
    # An amount changed straight in the database still reaches the ledger at the next check.
    await sql(
        "UPDATE transfers SET amount = 4500 WHERE business_date = :d AND dest_kind = 'purchase'",
        d=w.day,
    )
    assert [a["rule"] for a in await w.books_problems()] == ["books_stock_count"]
    assert await w.on_ledger("1400", w.type_id) == 4500


async def test_owner_only_alerts_are_hidden_from_the_office(client: Client) -> None:
    w = await World(*client, dt.date(2071, 6, 1)).build()
    await w.buy(5, 9000)  # 1800 each, sold at 1000
    sale = await w.sell(2, 4)

    def below(alerts: list[dict[str, Any]]) -> bool:
        return any(a["rule"] == "below_cost" and w.tag in a["title"] for a in alerts)

    assert below(await w.alerts()) and not below(await w.alerts(w.office))
    await w.http.post(f"/v1/sales/{sale}/cancel", headers=w.office, json={"reason": "wrong"})
    cancelled = [a for a in await w.alerts() if a["rule"] == "sale_cancelled"]
    assert any(w.tag in a["title"] for a in cancelled)
    assert not below(await w.alerts())


async def test_upi_left_in_the_box_and_old_dues(client: Client) -> None:
    w = await World(*client, dt.date(2020, 6, 1)).build()
    await w.buy(5, 4000)
    await w.sell(3, 2, upi_total=1500, balance_total=500)
    alerts = await w.alerts()
    assert any(a["rule"] == "upi_not_banked" for a in alerts)
    (due,) = _find(alerts, "old_due", w.day)
    assert Decimal(due["amount"]) == 500


async def test_load_that_does_not_match_sales(client: Client) -> None:
    yesterday = dt.date.today() - dt.timedelta(days=2)
    w = await World(*client, yesterday).build()
    await w.buy(10, 8000)
    res = await w.http.post(
        "/v1/stock/loads",
        headers=w.admin,
        json={
            "delivery_id": str(w.users.delivery_id),
            "business_date": yesterday.isoformat(),
            "cylinder_type_id": w.type_id,
            "loaded_qty": 6,
            "returned_qty": 1,
        },
    )
    assert res.status_code in (200, 201), res.text
    await w.sell(3, 6)
    found = _find(await w.alerts(), "load_mismatch", yesterday)
    assert any("2 ×" in a["title"] and "missing" in a["title"] for a in found)


def test_rupees_use_indian_grouping() -> None:
    assert inr(Decimal("342180")) == "₹3,42,180"
    assert inr(Decimal("-1234567.5")) == "-₹12,34,567.50"
    assert inr(Decimal(0)) == "₹0"


async def test_what_the_first_check_finds_is_kept_apart_as_old(client: Client) -> None:
    w = await World(*client, dt.date(2090, 11, 11)).build()
    await w.buy(10, 9000)
    body = w.sale_body(1, 2)
    assert (await w.post_sale(body)).is_success
    assert (await w.post_sale({**body, "invoice_no": f"T-{w.tag}"})).is_success
    await sql("DELETE FROM alert_start")
    await sql("DELETE FROM alerts")
    first = (await w.http.get("/v1/alerts", headers=w.admin)).json()
    (old,) = _find(first["alerts"], "sale_twice", w.day)
    assert old["from_start"] and first["open_old"] >= 1

    # Old ones are not in the counts; one that comes later is.
    again = (await w.http.get("/v1/alerts", headers=w.admin)).json()
    new = [a for a in again["alerts"] if a["status"] == "open" and not a["from_start"]]
    assert again["open_warning"] == sum(a["severity"] == "warning" for a in new)

    path = "/v1/alerts/review-old"
    why = {"reason": "before we used this"}
    assert (await w.http.post(path, headers=w.office, json=why)).status_code == 403
    assert (await w.http.post(path, headers=w.admin, json=why)).status_code == 204
    last = (await w.http.get("/v1/alerts", headers=w.admin)).json()
    assert last["open_old"] == 0
    (old,) = _find(last["alerts"], "sale_twice", w.day)
    assert old["status"] == "reviewed" and old["review_note"] == why["reason"]

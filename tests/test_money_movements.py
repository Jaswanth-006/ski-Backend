"""Starting cash, owner's money, other income, staff advances and salaries."""

from __future__ import annotations

import datetime as dt
from decimal import Decimal
from typing import Any

import pytest
from httpx import AsyncClient, Response

from tests.conftest import SeededUsers
from tests.ledger_world import World

DAY = dt.date(2091, 3, 3)
Client = tuple[AsyncClient, SeededUsers]


async def _post(w: World, kind: str, amount: Any, **extra: Any) -> Response:
    body = {"business_date": w.day.isoformat(), "kind": kind, "amount": amount, **extra}
    return await w.http.post("/v1/money-movements", headers=w.admin, json=body)


async def _ok(w: World, kind: str, amount: Any, **extra: Any) -> str:
    res = await _post(w, kind, amount, **extra)
    assert res.status_code == 201, res.text
    return str(res.json()["id"])


async def _delete(w: World, movement: str) -> Response:
    return await w.http.post(
        f"/v1/money-movements/{movement}/delete", headers=w.admin, json={"reason": "typed wrong"}
    )


async def _staff(w: World) -> dict[str, Any]:
    res = await w.http.post(
        "/v1/staff", headers=w.admin, json={"name": f"Helper {w.tag}", "monthly_salary": 12000}
    )
    assert res.status_code == 201, res.text
    return dict(res.json())


async def _get(w: World, path: str, **params: Any) -> Any:
    res = await w.http.get(f"/v1/{path}", headers=w.admin, params=params)
    assert res.status_code == 200, res.text
    return res.json()


async def _books_are_clean(w: World) -> None:
    assert await w.books_problems() == []


async def test_box_entries_reach_the_box_the_books_and_the_profit(client: Client) -> None:
    w = await World(*client, DAY).build()
    before = await _get(w, f"cashier-box/{DAY}")
    opening = await _ok(w, "opening_cash", 10000)
    await _ok(w, "owner_in", 2000, method="digital")
    await _ok(w, "owner_out", 3000)
    await _ok(w, "other_income", 150.5)

    box = await _get(w, f"cashier-box/{DAY}")
    assert Decimal(box["closing"]) - Decimal(before["closing"]) == Decimal("9150.50")
    notes = Decimal(box["hand_cash_closing"]) - Decimal(before["hand_cash_closing"])
    assert notes == Decimal("7150.50")
    into = ("collected", "repaid", "received", "other_in")
    moved = sum((Decimal(box[k]) for k in into), Decimal(0))
    moved -= sum(Decimal(box[k]) for k in ("expenses", "deposited", "upi_to_bank", "other_out"))
    assert Decimal(box["opening"]) + moved == Decimal(box["closing"])

    pl = await _get(w, "accounting/profit-loss", start=DAY, end=DAY)
    assert Decimal(pl["net_profit"]) == Decimal("150.50")  # owner's money is never profit
    sheet = await _get(w, "accounting/balance-sheet", as_of=DAY)
    assert Decimal(sheet["total_assets"]) == Decimal(sheet["total_liabilities"]) + Decimal(
        sheet["total_equity"]
    )
    await _books_are_clean(w)

    twice = await _post(w, "opening_cash", 5)
    assert twice.status_code == 409
    assert (await _delete(w, opening)).status_code == 204
    await _ok(w, "opening_cash", 8000)
    box = await _get(w, f"cashier-box/{DAY}")
    assert Decimal(box["closing"]) - Decimal(before["closing"]) == Decimal("7150.50")
    await _books_are_clean(w)


async def test_salary_takes_back_the_advance(client: Client) -> None:
    w = await World(*client, DAY + dt.timedelta(days=1)).build()
    person = await _staff(w)
    who = {"staff_id": person["id"]}
    bank = {"method": "digital", "bank_account_id": w.account}
    advance = await _ok(w, "advance", 3000, **who)
    assert await w.on_ledger("1330", person["id"]) == 3000

    too_much = await _post(w, "salary", 12000, advance_cut=3000.01, **who)
    assert too_much.status_code == 409
    await _ok(w, "salary", 12000, advance_cut=2000, note="Feb", **who, **bank)
    assert await w.on_ledger("1330", person["id"]) == 1000
    assert await w.on_ledger("6100", person["id"]) == 12000
    assert await w.on_ledger("1100", w.account) == 5000 - 10000

    # The bank statement in Reports shows the same movement and balance.
    day = w.day.isoformat()
    ledger = await _get(w, "reports/deposits/bank_account/" + w.account, start=day, end=day)
    assert Decimal(ledger["rows"][-1]["balance"]) == -5000
    assert ledger["rows"][-1]["note"] == f"Salary · Helper {w.tag} · Feb"

    # What was cut can't lose its advance; the rest can be paid back, not more.
    assert (await _delete(w, advance)).status_code == 409
    assert (await _post(w, "advance_back", 1500, **who)).status_code == 409
    await _ok(w, "advance_back", 1000, **who)
    listed = next(s for s in await _get(w, "staff") if s["id"] == person["id"])
    assert Decimal(listed["advance_balance"]) == 0
    assert listed["last_salary_date"] == day

    await _ok(w, "other_income", 200)
    report = await _get(w, "reports/sales", start=day, end=day)
    assert Decimal(report["salaries"]) == 12000
    assert Decimal(report["other_income"]) == 200
    assert Decimal(report["stock_losses"]) == 0  # other income is not a (negative) loss
    assert Decimal(report["profit"]) == -11800
    await _books_are_clean(w)


@pytest.mark.parametrize(
    ("kind", "extra"),
    [
        ("salary", {}),
        ("owner_out", {"advance_cut": 5}),
        ("owner_in", {"amount": 0}),
        ("nonsense", {}),
    ],
)
async def test_entries_that_make_no_sense_are_refused(
    client: Client, kind: str, extra: dict[str, Any]
) -> None:
    w = await World(*client, DAY).build()
    body = {"business_date": DAY.isoformat(), "kind": kind, "amount": 10, **extra}
    res = await w.http.post("/v1/money-movements", headers=w.admin, json=body)
    assert res.status_code == 422


async def test_staff_names_are_unique_and_only_the_owner_sees_pay(client: Client) -> None:
    w = await World(*client, DAY).build()
    person = await _staff(w)
    again = await w.http.post("/v1/staff", headers=w.admin, json={"name": person["name"].upper()})
    assert again.status_code == 409
    left = await w.http.put(
        f"/v1/staff/{person['id']}",
        headers=w.admin,
        json={"name": person["name"], "is_active": False},
    )
    assert left.json()["is_active"] is False
    for headers in (w.office, w.delivery):
        for path in ("/v1/staff", f"/v1/money-movements?start={DAY}&end={DAY}"):
            assert (await w.http.get(path, headers=headers)).status_code == 403


async def _edit(w: World, movement: str, **body: Any) -> Response:
    full = {"business_date": w.day.isoformat(), "reason": "typed wrong", **body}
    return await w.http.put(f"/v1/money-movements/{movement}", headers=w.admin, json=full)


async def test_an_entry_can_be_corrected_and_the_books_follow(client: Client) -> None:
    w = await World(*client, DAY).build()
    before = Decimal((await _get(w, f"cashier-box/{DAY}"))["closing"])
    movement = await _ok(w, "owner_out", 3000)
    res = await _edit(w, movement, kind="other_income", amount=250, note="scrap")
    assert res.status_code == 200 and res.json()["kind"] == "other_income", res.text
    assert Decimal((await _get(w, f"cashier-box/{DAY}"))["closing"]) - before == 250
    await _books_are_clean(w)
    no_reason = await _edit(w, movement, kind="other_income", amount=250, reason="")
    assert no_reason.status_code == 422


async def test_an_edit_can_not_take_back_more_advance_than_was_given(client: Client) -> None:
    w = await World(*client, DAY).build()
    person = (await _staff(w))["id"]
    advance = await _ok(w, "advance", 2000, staff_id=person)
    await _ok(w, "salary", 12000, staff_id=person, advance_cut=2000)
    res = await _edit(w, advance, kind="advance", amount=1500, staff_id=person)
    assert res.status_code == 409 and "advance" in res.json()["detail"]
    assert (await _edit(w, advance, kind="advance", amount=2500, staff_id=person)).is_success
    await _books_are_clean(w)

"""Cheques received and given: money moves only when one clears, and comes back if it bounces."""

from __future__ import annotations

import datetime as dt
from decimal import Decimal
from typing import Any

import pytest
from app.services.alerts import cheques as checks
from httpx import AsyncClient, Response

from tests.conftest import SeededUsers
from tests.ledger_world import World, sql

DAY = dt.date(2094, 3, 10)
Client = tuple[AsyncClient, SeededUsers]


def _on(days: int) -> str:
    return (DAY + dt.timedelta(days=days)).isoformat()


async def _customer(w: World) -> str:
    res = await w.http.post("/v1/customers", headers=w.admin, json={"name": f"Hotel {w.tag}"})
    assert res.status_code == 201, res.text
    return str(res.json()["id"])


async def _add(w: World, direction: str, kind: str, party: str, **extra: Any) -> Response:
    side = {"drawn_on": "SBI"} if direction == "received" else {"bank_account_id": w.account}
    body = {
        "direction": direction,
        "cheque_no": "000123",
        "cheque_date": _on(0),
        "entry_date": _on(0),
        "amount": 1500,
        "party_kind": kind,
        "party_id": party,
        **side,
        **extra,
    }
    return await w.http.post("/v1/cheques", headers=w.office, json=body)


async def _new(w: World, *args: Any, **extra: Any) -> str:
    res = await _add(w, *args, **extra)
    assert res.status_code == 201, res.text
    return str(res.json()["id"])


async def _move(w: World, cheque: str, status: str, days: int = 0, **extra: Any) -> Response:
    if status == "deposited":
        extra.setdefault("bank_account_id", w.account)
    if status in ("bounced", "cancelled"):
        extra.setdefault("reason", "no money in the account")
    return await w.http.post(
        f"/v1/cheques/{cheque}/move",
        headers=w.office,
        json={"status": status, "on": _on(days), **extra},
    )


async def _ok(res: Response) -> dict[str, Any]:
    assert res.status_code == 200, res.text
    return dict(res.json())


async def _bank(w: World) -> Decimal:
    rows = (await w.http.get("/v1/bank-accounts", headers=w.admin)).json()
    return next(Decimal(r["balance"]) for r in rows if r["id"] == w.account)


async def _bank_and_due(w: World, customer: str) -> list[Decimal]:
    return [await _bank(w), await _due(w, customer)]


async def _due(w: World, customer: str) -> Decimal:
    res = await w.http.get(
        "/v1/accounting/ledger/1310",
        headers=w.admin,
        params={"start": "2000-01-01", "end": "2099-12-31", "party_id": customer},
    )
    return Decimal(res.json()["closing"])


async def test_a_received_cheque_counts_only_once_it_clears(client: Client) -> None:
    w = await World(*client, DAY).build()
    customer = await _customer(w)
    cheque = await _new(w, "received", "customer", customer)
    await _ok(await _move(w, cheque, "deposited", 1))
    assert await _bank_and_due(w, customer) == [5000, 0]

    done = await _ok(await _move(w, cheque, "cleared", 3))
    assert done["status"] == "cleared" and done["party_name"] == f"Hotel {w.tag}"
    assert await _bank_and_due(w, customer) == [6500, -1500]
    assert await w.books_problems() == []

    # The bank takes it back after all: the due and the bank balance return.
    await _ok(await _move(w, cheque, "bounced", 4))
    assert await _bank_and_due(w, customer) == [5000, 0]
    assert await w.books_problems() == []


async def test_given_cheques_pay_vendors_people_and_expenses(client: Client) -> None:
    w = await World(*client, DAY).build()
    person = await w._new("people", name=f"Lender {w.tag}", kind="creditor", opening_balance=900)
    for number, (kind, party) in enumerate(
        (("vendor", w.vendor), ("expense", w.item), ("person", person))
    ):
        cheque = await _new(w, "given", kind, party, cheque_no=f"00000{number}", amount=100)
        assert await _bank(w) == 5000 - 100 * number
        await _ok(await _move(w, cheque, "cleared", 2))
    assert await _bank(w) == 4700
    assert await w.books_problems() == []


async def test_a_person_can_pay_by_cheque(client: Client) -> None:
    w = await World(*client, DAY).build()
    person = await w._new("people", name=f"Debtor {w.tag}", kind="debtor", opening_balance=2000)
    cheque = await _new(w, "received", "person", person)
    await _ok(await _move(w, cheque, "deposited"))
    await _ok(await _move(w, cheque, "cleared"))
    assert await _bank(w) == 6500
    assert await w.books_problems() == []


async def test_a_step_marked_by_mistake_is_undone(client: Client) -> None:
    w = await World(*client, DAY).build()
    cheque = await _new(w, "received", "customer", await _customer(w))
    await _ok(await _move(w, cheque, "deposited", 1))
    await _ok(await _move(w, cheque, "cleared", 2))

    async def undo() -> Response:
        return await w.http.post(
            f"/v1/cheques/{cheque}/undo", headers=w.office, json={"reason": "wrong cheque"}
        )

    back = await _ok(await undo())
    assert back["status"] == "deposited" and await _bank(w) == 5000
    back = await _ok(await undo())
    assert back["status"] == "pending" and back["bank_account_id"] is None
    assert (await undo()).status_code == 409
    assert await w.books_problems() == []


async def test_the_entry_a_cheque_made_is_changed_only_in_the_register(client: Client) -> None:
    w = await World(*client, DAY).build()
    cheque = await _new(w, "given", "expense", w.item)
    await _ok(await _move(w, cheque, "cleared"))
    ((entry,),) = await sql("SELECT entry_id FROM cheques WHERE id = :id", id=cheque)
    res = await w.http.post(
        f"/v1/expenses/{entry}/delete", headers=w.admin, json={"reason": "not needed"}
    )
    assert res.status_code == 409 and "cheque 000123" in res.text


async def test_steps_that_can_not_happen_are_refused(client: Client) -> None:
    w = await World(*client, DAY).build()
    customer = await _customer(w)
    cheque = await _new(w, "received", "customer", customer, cheque_date=_on(5))
    assert (await _move(w, cheque, "cleared", 6)).status_code == 409  # never put in the bank
    assert (await _move(w, cheque, "deposited", 2)).status_code == 409  # post-dated
    assert (await _move(w, cheque, "deposited", 120)).status_code == 409  # out of date
    await _ok(await _move(w, cheque, "deposited", 6))
    assert (await _move(w, cheque, "cleared", 5)).status_code == 409  # before the step before
    assert (await _add(w, "received", "customer", customer)).status_code == 409  # twice
    old = await _add(w, "received", "customer", customer, cheque_no="000777", cheque_date=_on(-100))
    assert old.status_code == 409 and "three months" in old.text
    # A cancelled cheque frees its number.
    await _ok(await _move(w, cheque, "cancelled", 7))
    assert (await _add(w, "received", "customer", customer)).status_code == 201


@pytest.mark.parametrize(
    ("direction", "kind", "extra"),
    [
        ("received", "vendor", {}),
        ("given", "customer", {}),
        ("received", "customer", {"drawn_on": " "}),
        ("given", "vendor", {"bank_account_id": None}),
        ("given", "vendor", {"cheque_no": "12"}),
    ],
)
async def test_incomplete_cheques_are_refused(
    client: Client, direction: str, kind: str, extra: dict[str, Any]
) -> None:
    w = await World(*client, DAY).build()
    assert (await _add(w, direction, kind, w.vendor, **extra)).status_code == 422


async def test_delivery_boys_have_no_access(client: Client) -> None:
    w = await World(*client, DAY).build()
    res = await w.http.get(f"/v1/cheques?start={DAY}&end={DAY}", headers=w.delivery)
    assert res.status_code == 403
    res = await w.http.get(f"/v1/cheques?start={DAY}&end={DAY}", headers=w.office)
    assert res.status_code == 200


async def test_alerts_follow_a_cheque_from_drawer_to_court(client: Client) -> None:
    from app.core.config import settings
    from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

    w = await World(*client, DAY).build()
    engine = create_async_engine(settings.database_url)

    async def rules(days: int) -> dict[str, str]:
        async with AsyncSession(engine) as db:
            found = await checks.run(db, DAY + dt.timedelta(days=days))
        mine = {cheque, given, w.account}
        return {f.rule: f.severity for f in found if f.subject in mine}

    given = await _new(w, "given", "vendor", w.vendor, amount=9000, cheque_date=_on(30))
    cheque = await _new(w, "received", "customer", await _customer(w))
    assert await rules(0) == {"cheque_to_deposit": "warning"}
    assert (await rules(28))["cheque_not_covered"] == "critical"
    assert (await rules(85))["cheque_to_deposit"] == "critical"
    assert (await rules(200))["cheque_given_expired"] == "warning"
    await _ok(await _move(w, cheque, "deposited", 1))
    assert await rules(8) == {}
    assert await rules(9) == {"cheque_not_cleared": "warning"}
    await _ok(await _move(w, cheque, "bounced", 10))
    assert (await rules(11))["cheque_bounced"] == "critical"
    assert (await rules(41))["cheque_bounced"] == "warning"
    await engine.dispose()

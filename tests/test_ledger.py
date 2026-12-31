"""Every transaction lands on all the accounts it touches, and undoing it undoes them all."""

from __future__ import annotations

import asyncio
import datetime as dt
import uuid
from decimal import Decimal

import pytest
from app.services.ledger.valuation import share
from app.workers import post_ledger
from httpx import AsyncClient
from sqlalchemy.exc import DBAPIError

from tests.conftest import SeededUsers
from tests.ledger_world import World, sql

Client = tuple[AsyncClient, SeededUsers]


async def test_sale_touches_every_related_account_and_cancel_undoes_it(client: Client) -> None:
    w = await World(*client, dt.date(2081, 3, 1)).build()
    boy = str(w.users.delivery_id)
    await w.buy(20, 16000)  # 800 each
    assert await w.on_ledger("1200", w.vendor) == 50000 - 16000
    assert await w.on_ledger("1400", w.type_id) == 16000
    cash = await w.on_ledger("1000")

    # 10 × 1000: 4000 cash, 3000 UPI to the bank, 2000 online to the vendor, 500 route, 500 owed.
    sale = await w.sell(
        10,
        8,
        upi_total=3000,
        online_total=2000,
        balance_total=500,
        upi_account_id=w.account,
        online_vendor_id=w.vendor,
        expenses=[{"item_id": w.item, "amount": 500}],
    )
    expected = {
        ("1000", None): cash + 4000,
        ("1100", w.account): Decimal(8000),
        ("1200", w.vendor): Decimal(36000),
        ("1300", boy): Decimal(500),
        ("1400", w.type_id): Decimal(8000),
        ("4000", w.type_id): Decimal(-10000),
        ("5000", w.type_id): Decimal(8000),
        ("6000", w.item): Decimal(500),
    }
    for (code, party), amount in expected.items():
        assert await w.on_ledger(code, party) == amount, code
    assert await w.books_problems() == []

    res = await w.http.get(
        "/v1/accounting/profit-loss",
        headers=w.admin,
        params={"start": w.day.isoformat(), "end": w.day.isoformat()},
    )
    pl = res.json()
    assert Decimal(pl["gross_profit"]) == 2000 and Decimal(pl["net_profit"]) == 1500

    res = await w.http.post(
        f"/v1/sales/{sale}/cancel", headers=w.office, json={"reason": "entered wrong"}
    )
    assert res.status_code == 200, res.text
    assert await w.on_ledger("1000") == cash
    assert await w.on_ledger("1100", w.account) == 5000
    assert await w.on_ledger("1200", w.vendor) == 34000
    assert await w.on_ledger("1300", boy) == 0
    assert await w.on_ledger("1400", w.type_id) == 16000
    assert await w.on_ledger("4000", w.type_id) == 0
    assert await w.on_ledger("6000", w.item) == 0
    assert await w.books_problems() == []


async def test_backdated_purchase_moves_the_cost_of_later_sales(client: Client) -> None:
    w = await World(*client, dt.date(2081, 4, 2)).build()
    await w.buy(10, 8000)
    await w.sell(10, 20)
    assert await w.on_ledger("5000", w.type_id) == 8000
    await w.buy(10, 10000, w.day - dt.timedelta(days=1))  # average becomes 900
    assert await w.on_ledger("5000", w.type_id) == 9000
    assert await w.on_ledger("1400", w.type_id) == 9000
    assert await w.books_problems() == []


async def test_purchase_cost_typed_in_later_reaches_profit(client: Client) -> None:
    w = await World(*client, dt.date(2081, 5, 2)).build()
    await w.buy(10, None)
    await w.sell(5, 10)
    assert await w.on_ledger("5000", w.type_id) == 0
    day = w.day.isoformat()
    (entry,) = await sql(
        "SELECT entry_id FROM stock_ledger WHERE cylinder_type_id = :t AND reason = 'ac4'",
        t=w.type_id,
    )
    mine = [a for a in await w.alerts() if a["rule"] == "purchase_no_cost"]
    assert any(w.tag in a["title"] for a in mine)
    res = await w.http.put(
        f"/v1/stock/entries/{entry.entry_id}",
        headers=w.admin,
        json={
            "reason": "add cost",
            "invoice_no": f"P-{w.tag}",
            "business_date": day,
            "lines": [{"cylinder_type_id": w.type_id, "condition": "full", "qty": 10}],
            "purchase_amount": 8000,
            "purchase_vendor_id": w.vendor,
        },
    )
    assert res.status_code in (200, 204), res.text
    assert await w.on_ledger("5000", w.type_id) == 4000
    assert await w.on_ledger("1400", w.type_id) == 4000
    assert await w.on_ledger("1200", w.vendor) == 42000
    assert not any(w.tag in a["title"] for a in await w.alerts() if a["rule"] == "purchase_no_cost")


async def test_records_from_before_the_ledger_are_brought_in_once(client: Client) -> None:
    w = await World(*client, dt.date(2081, 5, 20)).build()
    await w.buy(10, 8000)
    sale = await w.sell(4, 8)
    await sql(
        "INSERT INTO ledger_queue (source_kind, source_id) VALUES ('sale', :s), ('stock', :d)",
        s=sale,
        d=w.day.isoformat(),
    )
    (before,) = await sql("SELECT COUNT(*) AS n FROM journal_entries")
    await post_ledger.main()
    (after,) = await sql("SELECT COUNT(*) AS n FROM journal_entries")
    (queued,) = await sql("SELECT COUNT(*) AS n FROM ledger_queue")
    assert after.n == before.n and queued.n == 0  # already there: nothing posted twice


async def test_opening_stock_cost_is_used_and_kept(client: Client) -> None:
    w = await World(*client, dt.date(2081, 1, 5)).build()
    line = {"cylinder_type_id": w.type_id, "condition": "full", "qty": 10}

    async def save(**extra: object) -> None:
        res = await w.http.put(
            "/v1/stock/opening",
            headers=w.admin,
            json={"as_of": w.day.isoformat(), "lines": [{**line, **extra}], "reason": "test"},
        )
        assert res.status_code == 200, res.text

    await save(unit_cost=750)
    assert await w.on_ledger("1400", w.type_id) == 7500
    await save(qty=8)  # an older app that doesn't send the cost keeps it
    assert await w.on_ledger("1400", w.type_id) == 6000
    await w.sell(2, 4)
    assert await w.on_ledger("5000", w.type_id) == 1500
    assert await w.books_problems() == []


async def test_expense_from_a_bank_leaves_the_cashier_box_alone(client: Client) -> None:
    w = await World(*client, dt.date(2081, 6, 1)).build()
    url = f"/v1/cashier-box/{w.day.isoformat()}"
    before = (await w.http.get(url, headers=w.admin)).json()["closing"]
    body = {
        "item_id": w.item,
        "amount": 700,
        "method": "digital",
        "business_date": w.day.isoformat(),
        "bank_account_id": w.account,
    }
    res = await w.http.post("/v1/expenses", headers=w.office, json=body)
    assert res.status_code == 201, res.text
    assert (await w.http.get(url, headers=w.admin)).json()["closing"] == before
    accounts = (await w.http.get("/v1/bank-accounts?active=all", headers=w.admin)).json()
    assert Decimal(next(x for x in accounts if x["id"] == w.account)["balance"]) == 4300
    assert await w.on_ledger("1100", w.account) == 4300
    res = await w.http.post(
        "/v1/expenses", headers=w.office, json={**body, "bank_account_id": str(uuid.uuid4())}
    )
    assert res.status_code == 400
    assert await w.books_problems() == []


async def test_statements_agree_and_are_owner_only(client: Client) -> None:
    w = await World(*client, dt.date(2081, 7, 1)).build()
    await w.buy(5, 4000)
    await w.sell(2, 4)
    as_of = {"as_of": w.day.isoformat()}
    tb = (await w.http.get("/v1/accounting/trial-balance", headers=w.admin, params=as_of)).json()
    assert tb["total_debit"] == tb["total_credit"] and Decimal(tb["total_debit"]) > 0
    bs = (await w.http.get("/v1/accounting/balance-sheet", headers=w.admin, params=as_of)).json()
    assert Decimal(bs["total_assets"]) == Decimal(bs["total_liabilities"]) + Decimal(
        bs["total_equity"]
    )
    period = {"start": w.day.isoformat(), "end": w.day.isoformat()}
    entries = (await w.http.get("/v1/accounting/journal", headers=w.admin, params=period)).json()
    assert entries
    for e in entries:
        assert sum(Decimal(x["debit"]) for x in e["lines"]) == sum(
            Decimal(x["credit"]) for x in e["lines"]
        )
    for headers in (w.office, w.delivery):
        res = await w.http.get("/v1/accounting/trial-balance", headers=headers)
        assert res.status_code == 403
    missing = await w.http.get("/v1/accounting/ledger/9999", headers=w.admin, params=period)
    assert missing.status_code == 404


async def test_journal_cannot_be_changed_or_unbalanced(client: Client) -> None:
    w = await World(*client, dt.date(2081, 8, 1)).build()
    await w.buy(1, 800)
    for statement in (
        "UPDATE journal_lines SET debit = debit + 1 WHERE debit > 0",
        "DELETE FROM journal_entries",
        "WITH e AS (INSERT INTO journal_entries (entry_date, source_kind, source_id, narration) "
        "VALUES ('2081-08-01', 'expense', 'x', 'x') RETURNING id) "
        "INSERT INTO journal_lines (entry_id, account_code, debit, credit) "
        "SELECT id, '1000', 5, 0 FROM e",
    ):
        with pytest.raises(DBAPIError):
            await sql(statement)


async def test_the_same_sale_sent_twice_at_once_is_saved_once(client: Client) -> None:
    w = await World(*client, dt.date(2081, 9, 1)).build()
    await w.buy(10, 8000)
    key, body = str(uuid.uuid4()), w.sale_body(2, 4)
    first, second = await asyncio.gather(w.post_sale(body, key), w.post_sale(body, key))
    assert first.status_code == 201 and second.status_code == 201, (first.text, second.text)
    assert first.json()["id"] == second.json()["id"]
    assert await w.on_ledger("4000", w.type_id) == -2000


async def test_cancel_is_refused_once_the_empties_have_gone(client: Client) -> None:
    w = await World(*client, dt.date(2081, 10, 1)).build()
    await w.buy(5, 4000)
    sale = await w.sell(3, 6, line={"empty_qty": 3})
    res = await w.http.post(
        "/v1/stock/erv",
        headers=w.admin,
        json={
            "business_date": w.day.isoformat(),
            "erv_no": f"E-{w.tag}",
            "invoice_no": f"E-{w.tag}",
            "lines": [{"cylinder_type_id": w.type_id, "qty": 3}],
        },
    )
    assert res.status_code == 201, res.text
    res = await w.http.post(
        f"/v1/sales/{sale}/cancel", headers=w.office, json={"reason": "wrong boy"}
    )
    assert res.status_code == 409 and "empties" in res.json()["detail"]
    assert await w.on_ledger("4000", w.type_id) == -3000  # nothing changed


async def test_future_dates_are_refused(client: Client, monkeypatch: pytest.MonkeyPatch) -> None:
    from app.core.config import settings

    w = await World(*client, dt.date(2081, 11, 1)).build()
    await w.buy(5, 4000)
    monkeypatch.setattr(settings, "allow_future_dates", False)
    res = await w.post_sale(w.sale_body(1, 2))
    assert res.status_code == 400 and "future" in res.json()["detail"]
    res = await w.http.post(
        "/v1/expenses",
        headers=w.office,
        json={
            "item_id": w.item,
            "amount": 5,
            "method": "cash",
            "business_date": w.day.isoformat(),
        },
    )
    assert res.status_code == 400


async def test_delivery_login_cannot_read_agency_totals(client: Client) -> None:
    w = await World(*client, dt.date(2081, 12, 1)).build()
    day = w.day.isoformat()
    for path in ("customers", "alerts", f"analytics/eod?business_date={day}"):
        res = await w.http.get(f"/v1/{path}", headers=w.delivery)
        assert res.status_code == 403, (path, res.status_code)


def test_load_cost_is_shared_by_sale_value_to_the_paisa() -> None:
    a, b, c = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    parts = share(Decimal(1000), [(a, 1, Decimal(300)), (b, 1, Decimal(600)), (c, 4, Decimal(0))])
    assert parts == {a: Decimal("333.33"), b: Decimal("666.67"), c: Decimal(0)}
    assert share(Decimal(90), [(a, 1, Decimal(0)), (b, 2, Decimal(0))]) == {a: 30, b: 60}


async def test_year_end_statements_follow_the_icai_format(client: Client) -> None:
    w = await World(*client, dt.date(2097, 4, 1)).build()
    # The owner takes more than the account has: that is a borrowing, not minus cash.
    await w.buy(5, 4000)
    await w.sell(2, 4)
    for kind, amount in (("owner_out", 9000), ("salary", 300)):
        body = {
            "business_date": w.day.isoformat(),
            "kind": kind,
            "amount": amount,
            "method": "digital",
            "bank_account_id": w.account,
        }
        if kind == "salary":
            staff = {"name": f"S {w.tag}"}
            res = await w.http.post("/v1/staff", headers=w.admin, json=staff)
            body["staff_id"] = res.json()["id"]
        res = await w.http.post("/v1/money-movements", headers=w.admin, json=body)
        assert res.status_code == 201, res.text

    res = await w.http.get("/v1/accounting/annual/2097", headers=w.admin)
    assert res.status_code == 200, res.text
    year = res.json()
    assert (year["start"], year["end"]) == ("2097-04-01", "2098-03-31")
    for column in ("amount", "previous"):
        assert year["total_assets"][column] == year["total_liabilities"][column]
        moved = sum(Decimal(x[column]) for x in year["capital"])
        assert moved == Decimal(year["capital_closing"][column])
    lines = {x["name"]: Decimal(x["amount"]) for x in year["expenses"]}
    assert lines["Employee benefits expense"] == 300 and lines["Cost of goods sold"] > 0
    moves = {x["name"]: Decimal(x["amount"]) for x in year["capital"]}
    assert moves["Withdrawals"] == -9000  # never an expense
    assert moves["Profit or loss for the year"] == Decimal(year["profit"]["amount"])
    borrowed = {x["name"]: Decimal(x["amount"]) for x in year["liabilities"]}
    assert borrowed["Short-term borrowings"] >= 4300

    after = (await w.http.get("/v1/accounting/annual/2098", headers=w.admin)).json()
    assert after["total_assets"]["previous"] == year["total_assets"]["amount"]
    assert (await w.http.get("/v1/accounting/annual/2097", headers=w.office)).status_code == 403


async def test_the_trading_account_balances(client: tuple[AsyncClient, SeededUsers]) -> None:
    w = await World(*client, dt.date(2089, 6, 6)).build()
    await w.buy(10, 9000)
    await w.sell(2, 4)
    params = {"start": w.day.isoformat(), "end": w.day.isoformat()}
    res = await w.http.get("/v1/accounting/trading", headers=w.admin, params=params)
    assert res.status_code == 200, res.text
    t = {k: Decimal(v) for k, v in res.json().items() if k not in params}
    assert [t["purchases"], t["sales"], t["cost_of_sales"]] == [9000, 2000, 1800]
    assert t["gross_profit"] == 200 and t["closing_stock"] - t["opening_stock"] == 7200
    left = t["opening_stock"] + t["purchases"] + t["gross_profit"]
    assert left == t["sales"] + t["stock_lost"] + t["closing_stock"]

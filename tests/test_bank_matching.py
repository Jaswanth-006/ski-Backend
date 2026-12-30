"""Reading bank files, matching them to the app, and the alerts for what is left."""

from __future__ import annotations

import base64
import datetime as dt
import io
import uuid
from decimal import Decimal
from typing import Any

import pytest
from app.services.bank_matching import matcher, reader
from httpx import AsyncClient, Response
from openpyxl import Workbook

from tests.conftest import SeededUsers
from tests.ledger_world import World

Client = tuple[AsyncClient, SeededUsers]
D = dt.date(2093, 5, 1)

HDFC = b"""HDFC BANK Ltd.,,,,,,
Account No :,XXXX,,,,,
Date,Narration,Chq./Ref.No.,Value Dt,Withdrawal Amt.,Deposit Amt.,Closing Balance
01/05/26,UPI-RAVI,000012,01/05/26,,"1,000.00","6,000.00"
02/05/26,SMS CHARGES,0000000,02/05/26,17.70,,"5,982.30"
********,,,,,,
"""
SBI = (
    b"Txn Date\tValue Date\tDescription\tRef No./Cheque No.\tDebit\tCredit\tBalance\n"
    b"2 May 2093\t2 May 2093\tBY TRANSFER\tABC\t \t500.00\t700.00\n"
    b"1 May 2093\t1 May 2093\tATM WDL\t \t300.00\t \t200.00\n"
)
KOTAK = b"""Sl. No.,Transaction Date,Description,Amount,Dr / Cr,Balance,Dr / Cr
1,01-05-2093 10:15:00,NEFT,"2,00,000.00",DR,"1,00,000.00",CR
2,02-05-2093 11:15:00,RTGS,50.5,CR,"1,00,050.50",CR
"""


@pytest.mark.parametrize(
    ("content", "amounts", "closing"),
    [
        (HDFC, ["1000", "-17.70"], "5982.30"),
        (SBI, ["-300", "500"], "700"),  # newest first in the file
        (KOTAK, ["-200000", "50.50"], "100050.50"),
        (b"Tran Date,CHQNO,PARTICULARS,DR,CR,BAL\n01-05-2093,,a,,5,9\n", ["5"], "9"),  # Axis
        (b"Date,Details,Amount\n2093-05-01,a,-5\n2093-05-02,b,7\n", ["-5", "7"], None),
    ],
)
def test_bank_layouts(content: bytes, amounts: list[str], closing: str | None) -> None:
    got = reader.read(content)
    assert [x.amount for x in got.lines] == [Decimal(a) for a in amounts]
    assert (got.lines[0].date.month, got.lines[0].date.day) == (5, 1)
    assert got.lines[0].date.year in (2026, 2093)
    assert got.closing_balance == (Decimal(closing) if closing else None)


def test_excel_layout_with_real_dates_and_a_long_description() -> None:
    book = Workbook()
    sheet = book.active
    assert sheet is not None
    for row in (
        ["ICICI", None, None, None, None],
        [
            "Transaction Date",
            "Transaction Remarks",
            "Withdrawal Amount (INR )",
            "Deposit Amount (INR )",
            "Balance (INR )",
        ],
        [dt.datetime(2093, 5, 1), "UPI/", 0, 250.25, 250.25],
        [None, "from Mani", None, None, None],
    ):
        sheet.append(row)
    out = io.BytesIO()
    book.save(out)
    [line] = reader.read(out.getvalue()).lines
    assert (line.date, line.amount, line.description) == (D, Decimal("250.25"), "UPI/ from Mani")


@pytest.mark.parametrize(
    ("content", "why"),
    [
        (b"%PDF-1.7 ...", "CSV or Excel"),
        (b"\xd0\xcf\x11\xe0old excel", "CSV or Excel"),
        (b"PKnot really a workbook", "CSV or Excel"),
        (b"hello,world\n", "No table"),
        (b"Date,Details,Amount\n", "no entries"),
        (b"Date,Details,Amount\n01/05/2093,a,5\n", "came in"),
        (HDFC.replace(b"17.70", b"71.70"), "add up"),
    ],
)
def test_bad_files_say_what_to_do(content: bytes, why: str) -> None:
    with pytest.raises(reader.UnreadableStatement, match=why):
        reader.read(content)


def _items(*rows: tuple[int, str]) -> list[matcher.Item]:
    return [matcher.Item(uuid.uuid4(), D + dt.timedelta(days=d), Decimal(a)) for d, a in rows]


def test_matching_prefers_the_nearest_day_and_never_guesses() -> None:
    lines = _items((1, "500"), (3, "500"), (9, "500"), (1, "-500"), (4, "60"))
    entries = _items((1, "500"), (2, "500"), (2, "61"))
    found = {(m.lines, m.entries) for m in matcher.match(lines, entries)}
    assert found == {
        ((lines[0].id,), (entries[0].id,)),
        ((lines[1].id,), (entries[1].id,)),
    }


def test_day_totals_match_in_both_directions() -> None:
    entries = _items((0, "100"), (0, "250"), (5, "900"))
    lines = _items((1, "350"), (5, "400"), (5, "500"))
    found = matcher.match(lines, entries)
    assert [(set(m.lines), set(m.entries)) for m in found] == [
        ({lines[1].id, lines[2].id}, {entries[2].id}),
        ({lines[0].id}, {entries[0].id, entries[1].id}),
    ]


def _csv(*rows: tuple[int, str, str]) -> str:
    body = "Date,Details,Amount\n" + "".join(
        f"{D + dt.timedelta(days=d)},{text},{amount}\n" for d, text, amount in rows
    )
    return base64.b64encode(body.encode()).decode()


async def _upload(w: World, account: str, content: str, **extra: Any) -> Response:
    return await w.http.post(
        f"/v1/bank-matching/{account}/statements",
        headers=w.admin,
        json={"file_name": "may.csv", "content_base64": content, **extra},
    )


async def _detail(w: World, account: str) -> dict[str, Any]:
    res = await w.http.get(f"/v1/bank-matching/{account}", headers=w.admin)
    assert res.status_code == 200, res.text
    return dict(res.json())


async def _alerts(w: World, account: str) -> dict[str, str]:
    res = await w.http.get("/v1/alerts", headers=w.admin)
    return {
        a["rule"]: a["title"]
        for a in res.json()["alerts"]
        if account in (a["link"] or "") and a["status"] == "open"
    }


async def _money(w: World, kind: str, amount: Any, day: int, account: str) -> str:
    res = await w.http.post(
        "/v1/money-movements",
        headers=w.admin,
        json={
            "business_date": (D + dt.timedelta(days=day)).isoformat(),
            "kind": kind,
            "amount": amount,
            "method": "digital",
            "bank_account_id": account,
        },
    )
    assert res.status_code == 201, res.text
    return str(res.json()["id"])


async def test_five_accounts_each_against_its_own_statement(client: Client) -> None:
    w = await World(*client, D).build()
    accounts = [w.account]
    for i in range(4):
        bank = await w._new("banks", name=f"ZZ {w.tag} {i}")
        accounts.append(await w._new("bank-accounts", bank_id=bank, account_type="current"))
    for i, account in enumerate(accounts):
        await _money(w, "owner_in", 1000 + i, 0, account)
        res = await _upload(w, account, _csv((1, f"CASH {i}", str(1000 + i)), (9, "FEE", "-5")))
        assert res.status_code == 201, res.text
        assert res.json() == {
            "added": 2, "already_there": 0, "ignored": 0, "matched": 1, "not_in_app": 1,
        }  # fmt: skip
    listed = (await w.http.get("/v1/bank-matching", headers=w.admin)).json()
    mine = [a for a in listed if a["account_id"] in accounts]
    assert [(a["not_in_app"], a["not_in_bank"]) for a in mine] == [(1, 0)] * 5


async def test_what_is_left_raises_alerts_and_clears_when_entered(client: Client) -> None:
    w = await World(*client, D).build()
    ghost = await _money(w, "owner_in", 7000, 2, w.account)  # says deposited, never reached
    await _money(w, "owner_out", 40, 9, w.account)  # too recent to be missing
    content = _csv((0, "OLD", "3"), (1, "INTEREST", "12.5"), (10, "x", "1"), (10, "x", "-1"))
    res = await _upload(w, w.account, content, ignore_before=str(D + dt.timedelta(days=1)))
    assert (res.json()["ignored"], res.json()["not_in_app"]) == (1, 3)
    alerts = await _alerts(w, w.account)
    assert "1 entry never reached the bank" in alerts["bank_missing"]
    assert "3 entries in the bank but not in the app" in alerts["bank_not_in_app"]

    # A pair the bank took back itself; interest entered; the false deposit deleted.
    seen = await _detail(w, w.account)
    pair = [x["id"] for x in seen["lines"] if x["description"] == "x"]
    path = f"/v1/bank-matching/{w.account}/matches"
    uneven = {"line_ids": pair[:1], "entry_ids": [ghost]}
    assert (await w.http.post(path, headers=w.admin, json=uneven)).status_code == 409
    both = {"line_ids": pair, "entry_ids": []}
    assert (await w.http.post(path, headers=w.admin, json=both)).status_code == 204
    interest = await _money(w, "other_income", 12.5, 1, w.account)
    gone = {"reason": "never deposited"}
    await w.http.post(f"/v1/money-movements/{ghost}/delete", headers=w.admin, json=gone)
    assert await _alerts(w, w.account) == {}

    # Deleting a matched entry brings its bank line back.
    await w.http.post(f"/v1/money-movements/{interest}/delete", headers=w.admin, json=gone)
    assert "1 entry in the bank" in (await _alerts(w, w.account))["bank_not_in_app"]


async def test_overlap_wrong_account_undo_and_delete(client: Client) -> None:
    w = await World(*client, D).build()
    entry = await _money(w, "owner_in", 90, 0, w.account)
    first = _csv((0, f"A {w.tag}", "90"), (1, f"B {w.tag}", "-20"))
    assert (await _upload(w, w.account, first)).status_code == 201
    again = await _upload(w, w.account, first)
    assert again.status_code == 400 and "already here" in again.json()["detail"]
    longer = _csv((0, f"A {w.tag}", "90"), (1, f"B {w.tag}", "-20"), (2, "C", "-1"))
    assert (await _upload(w, w.account, longer)).json()["already_there"] == 2

    bank = await w._new("banks", name=f"YY {w.tag}")
    other = await w._new("bank-accounts", bank_id=bank, account_type="savings")
    wrong = await _upload(w, other, first)
    assert wrong.status_code == 400 and "Check the account" in wrong.json()["detail"]

    # Undone by hand, it is not put back by itself.
    [match] = (await _detail(w, w.account))["matches"]
    undo = await w.http.post(f"/v1/bank-matching/matches/{match['id']}/undo", headers=w.admin)
    assert undo.status_code == 204
    await _alerts(w, w.account)
    seen = await _detail(w, w.account)
    assert seen["matches"] == [] and seen["entries"][0]["id"] == entry

    for statement in seen["statements"]:
        path = f"/v1/bank-matching/statements/{statement['id']}/delete"
        assert (await w.http.post(path, headers=w.admin)).status_code == 204
        assert (await w.http.post(path, headers=w.admin)).status_code == 404
    seen = await _detail(w, w.account)
    assert seen["lines"] == [] and seen["account"]["statement_until"] is None


async def test_only_the_owner_and_only_real_accounts(client: Client) -> None:
    w = await World(*client, D).build()
    assert (await w.http.get("/v1/bank-matching", headers=w.office)).status_code == 403
    nobody = str(uuid.uuid4())
    assert (await _upload(w, nobody, _csv((0, "a", "-1")))).status_code == 404
    assert (await _upload(w, w.account, "not base64!")).status_code == 400
    assert (await w.http.get(f"/v1/bank-matching/{nobody}", headers=w.admin)).status_code == 404


async def test_big_cash_is_pointed_out(client: Client) -> None:
    from app.core.clock import business_today

    today = business_today()
    w = await World(*client, today).build()
    for _ in range(2):
        res = await w.http.post(
            "/v1/expenses",
            headers=w.admin,
            json={
                "business_date": today.isoformat(),
                "item_id": w.item,
                "amount": 5000.5,
                "method": "cash",
            },
        )
        assert res.status_code == 201
    alerts = (await w.http.get("/v1/alerts", headers=w.admin)).json()["alerts"]
    assert [
        a["amount"] for a in alerts if a["rule"] == "big_cash_expense" and w.tag in a["title"]
    ] == ["10001.00"]


def _old_excel() -> bytes:
    import xlwt  # type: ignore[import-untyped]

    book = xlwt.Workbook()
    sheet = book.add_sheet("Statement")
    dates = xlwt.easyxf(num_format_str="DD/MM/YYYY")
    for col, word in enumerate(("Date", "Narration", "Debit", "Credit", "Balance")):
        sheet.write(2, col, word)
    sheet.write(3, 0, dt.date(2093, 5, 1), dates)
    for col, value in ((1, "RENT"), (2, 300.5), (4, 699.5)):
        sheet.write(3, col, value)
    out = io.BytesIO()
    book.save(out)
    return out.getvalue()


WEB_PAGE = b"""<html><body><table><tr><td colspan="5">Account statement</td></tr>
<tr><th>Date</th><th>Narration</th><th>Debit</th><th>Credit</th><th>Balance</th></tr>
<tr><td>01/05/2093<td>RENT &amp; WATER<td>300.50</td><td>&nbsp;</td><td>699.50</td></tr>
</table></body></html>"""
XML_SHEET = b"""<?xml version="1.0"?><Workbook xmlns:ss="urn:x"><Worksheet><Table>
<Row><Cell><Data>Date</Data></Cell><Cell><Data>Narration</Data></Cell><Cell><Data>Debit</Data>
</Cell><Cell><Data>Credit</Data></Cell><Cell><Data>Balance</Data></Cell></Row>
<Row><Cell><Data>01/05/2093</Data></Cell><Cell><Data>RENT</Data></Cell>
<Cell><Data>300.50</Data></Cell><Cell ss:Index="5"><Data>699.50</Data></Cell></Row>
</Table></Worksheet></Workbook>"""


@pytest.mark.parametrize("make", [_old_excel, lambda: WEB_PAGE, lambda: XML_SHEET])
def test_old_excel_files_are_read(make: Any) -> None:
    statement = reader.read(make())
    (line,) = statement.lines
    assert (line.date, line.amount) == (D, Decimal("-300.50"))
    assert statement.closing_balance == Decimal("699.50")


@pytest.mark.parametrize("content", [b"\xd0\xcf\x11\xe0 broken", b"%PDF-1.7", b"<html></html>"])
def test_files_that_can_not_be_read_say_so(content: bytes) -> None:
    with pytest.raises(reader.UnreadableStatement):
        reader.read(content)

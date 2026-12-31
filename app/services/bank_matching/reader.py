"""Read a bank's CSV or Excel statement, whatever its layout.

Every Indian bank names and orders the columns differently and puts the account details above
the table, so the header row is found by its words. The running balance is then used to prove
that no line was missed or read the wrong way round.
"""

from __future__ import annotations

import csv
import datetime as dt
import io
import re
import zipfile
from collections.abc import Sequence
from dataclasses import dataclass, replace
from decimal import Decimal, InvalidOperation
from html.parser import HTMLParser

import xlrd
from openpyxl import load_workbook
from openpyxl.utils.exceptions import InvalidFileException

HEADER_ROWS = 60
MAX_ROWS = 20_000
MAX_COLUMNS = 60
MAX_AMOUNT = Decimal("1e11")

_DATE_FORMATS = (
    "%d/%m/%Y",
    "%d-%m-%Y",
    "%d.%m.%Y",
    "%d/%m/%y",
    "%d-%m-%y",
    "%d-%b-%Y",
    "%d-%b-%y",
    "%d/%b/%Y",
    "%d %b %Y",
    "%d %b %y",
    "%d %B %Y",
    "%d-%B-%Y",
    "%Y-%m-%d",
    "%Y/%m/%d",
)
_NOT_READABLE = (
    "This kind of file can't be read. On the bank's website download the statement as CSV or "
    "Excel, not PDF."
)

Row = Sequence[object]


class UnreadableStatement(Exception):
    """The message tells the user what to do."""


@dataclass(frozen=True)
class Line:
    date: dt.date
    description: str
    reference: str | None
    amount: Decimal  # money into the account is positive
    balance: Decimal | None


@dataclass(frozen=True)
class Statement:
    lines: list[Line]  # oldest first
    closing_balance: Decimal | None


def _old_excel(content: bytes) -> list[Row]:
    try:
        book = xlrd.open_workbook(file_contents=content, logfile=io.StringIO())
        sheet = book.sheet_by_index(0)
        return [
            tuple(
                xlrd.xldate_as_datetime(float(c.value), book.datemode)
                if c.ctype == xlrd.XL_CELL_DATE
                else c.value
                for c in sheet.row(i)
            )
            for i in range(min(sheet.nrows, MAX_ROWS + 1))
        ]
    except Exception as exc:  # xlrd fails in many ways on a damaged or locked file
        raise UnreadableStatement(_NOT_READABLE) from exc


class _Table(HTMLParser):
    """Rows of a web page or XML sheet, which many banks save with an .xls name."""

    def __init__(self) -> None:
        super().__init__()
        self.rows: list[list[object]] = []
        self._cell: list[str] | None = None

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in ("tr", "row", "ss:row"):
            self._close()
            self.rows.append([])
        elif tag in ("td", "th", "cell", "ss:cell") and self.rows:
            self._close()
            row, given = self.rows[-1], dict(attrs)
            at = given.get("ss:index") or ""
            if at.isdigit():  # empty cells before this one were left out of the file
                row.extend([""] * (min(int(at), MAX_COLUMNS) - 1 - len(row)))
            self._cell = []
            span = given.get("colspan") or ""
            self._extra = min(int(span), MAX_COLUMNS) - 1 if span.isdigit() else 0

    def handle_endtag(self, tag: str) -> None:
        if tag in ("td", "th", "cell", "ss:cell", "tr", "row", "ss:row", "table"):
            self._close()

    def handle_data(self, data: str) -> None:
        if self._cell is not None:
            self._cell.append(data)

    def _close(self) -> None:
        if self._cell is not None:
            self.rows[-1].extend(["".join(self._cell), *[""] * self._extra])
            self._cell = None


def _decoded(content: bytes) -> str:
    if content.startswith((b"\xff\xfe", b"\xfe\xff")):
        return content.decode("utf-16", errors="replace")
    try:
        return content.decode("utf-8-sig")
    except UnicodeDecodeError:
        return content.decode("cp1252", errors="replace")


def _web_page(text: str) -> list[Row]:
    table = _Table()
    table.feed(text)
    table.close()
    return [tuple(r) for r in table.rows]


def _rows(content: bytes) -> list[Row]:
    rows: list[Row]
    if content.startswith(b"\xd0\xcf\x11\xe0"):
        rows = _old_excel(content)
    elif content.startswith(b"PK"):
        try:
            book = load_workbook(io.BytesIO(content), read_only=True, data_only=True)
            sheet = book.worksheets[0]
            rows = [tuple(r) for r in sheet.iter_rows(max_row=MAX_ROWS + 1, values_only=True)]
        except (InvalidFileException, zipfile.BadZipFile, KeyError, ValueError, IndexError) as exc:
            raise UnreadableStatement(_NOT_READABLE) from exc
    else:
        text = _decoded(content)
        head = text[:1024].lstrip().lower()
        if head.startswith("%pdf") or "\x00" in head:
            raise UnreadableStatement(_NOT_READABLE)
        if head.startswith("<"):
            return _checked(_web_page(text))
        sample = text[:20_000]
        delimiter = max(",\t;|", key=sample.count)
        try:
            rows = [tuple(r) for r in csv.reader(io.StringIO(text), delimiter=delimiter)]
        except csv.Error as exc:
            raise UnreadableStatement(_NOT_READABLE) from exc
    return _checked(rows)


def _checked(rows: list[Row]) -> list[Row]:
    if len(rows) > MAX_ROWS:
        raise UnreadableStatement("This file is too long. Download a shorter period.")
    return rows


def _text(cell: object) -> str:
    return "" if cell is None else " ".join(str(cell).split())


def _columns(row: Row) -> dict[str, int] | None:
    """Which column is which, if this row is the table's header."""
    cols: dict[str, int] = {}
    for i, cell in enumerate(row):
        words = _text(cell).lower()
        name = re.sub(r"[^a-z]", "", words)
        is_debit = "withdraw" in name or "debit" in name or name in ("dr", "dramount", "paidout")
        is_credit = "deposit" in name or "credit" in name or name in ("cr", "cramount", "paidin")
        if (is_debit and is_credit) or name in ("drcr", "crdr", "type", "transactiontype"):
            cols.setdefault("side", i)
        elif is_debit:
            cols.setdefault("debit", i)
        elif is_credit:
            cols.setdefault("credit", i)
        elif "balance" in name or name in ("bal", "closingbal", "runningbal"):
            cols.setdefault("balance", i)
        elif "valuedate" in name or name == "valuedt":
            cols.setdefault("value_date", i)
        elif "date" in name:
            cols.setdefault("date", i)
        elif any(w in name for w in ("narration", "description", "particular", "remark", "detail")):
            cols.setdefault("description", i)
        elif "amount" in name:
            cols.setdefault("amount", i)
        elif any(w in name for w in ("ref", "chq", "cheque", "utr", "tranid", "transactionid")):
            cols.setdefault("reference", i)
    cols.setdefault("date", cols.get("value_date", -1))
    has_amount = ("debit" in cols and "credit" in cols) or "amount" in cols
    return cols if cols["date"] >= 0 and has_amount else None


def _date(cell: object) -> dt.date | None:
    if isinstance(cell, dt.datetime):
        return cell.date()
    if isinstance(cell, dt.date):
        return cell
    text = re.sub(r"[ T]\d{1,2}:\d{2}.*$", "", _text(cell))
    for fmt in _DATE_FORMATS:
        try:
            return dt.datetime.strptime(text, fmt).date()
        except ValueError:
            continue
    return None


def _money(cell: object) -> Decimal | None:
    """A signed amount; "Dr" or brackets make it negative. None when the cell is empty."""
    text = _text(cell).lower()
    number = re.sub(r"[^\d.]", "", re.sub(r"(rs\.?|inr)", "", text)).rstrip(".")
    if not number:
        return None
    try:
        value = Decimal(number).quantize(Decimal("0.01"))
    except InvalidOperation as exc:
        raise UnreadableStatement(f"The amount '{_text(cell)[:40]}' can't be read.") from exc
    if value > MAX_AMOUNT:
        raise UnreadableStatement(f"The amount '{_text(cell)[:40]}' is too big to be right.")
    negative = "dr" in text or text.startswith(("-", "(", "₹-", "₹ -")) or text.endswith("-")
    return -value if negative else value


def _amount(row: Row, cols: dict[str, int]) -> Decimal | None:
    def cell(name: str) -> object:
        i = cols.get(name)
        return row[i] if i is not None and i < len(row) else None

    if "debit" in cols and "credit" in cols:
        out, into = _money(cell("debit")), _money(cell("credit"))
        return (
            None
            if out is None and into is None
            else abs(into or Decimal(0)) - abs(out or Decimal(0))
        )
    value = _money(cell("amount"))
    if value is None or "side" not in cols:
        return value
    side = _text(cell("side")).lower()
    if not side.startswith(("d", "w", "c")):
        raise UnreadableStatement(f"'{side[:20]}' does not say if the money came in or went out.")
    return abs(value) if side.startswith("c") else -abs(value)


def _wrong_balances(lines: list[Line]) -> int:
    pairs = zip(lines, lines[1:], strict=False)
    return sum(
        1
        for a, b in pairs
        if a.balance is not None and b.balance is not None and a.balance + b.amount != b.balance
    )


def _oldest_first(lines: list[Line]) -> list[Line]:
    turned = lines[::-1]
    newest_first = lines[0].date > lines[-1].date
    if lines[0].date == lines[-1].date:
        newest_first = _wrong_balances(turned) < _wrong_balances(lines)
    return turned if newest_first else lines


def read(content: bytes) -> Statement:
    rows = _rows(content)
    found = next(((i, c) for i, r in enumerate(rows[:HEADER_ROWS]) if (c := _columns(r))), None)
    if found is None:
        raise UnreadableStatement(
            "No table with a date and amounts was found in this file. Download the statement "
            "again from the bank's website as CSV or Excel."
        )
    start, cols = found
    lines: list[Line] = []

    def cell(row: Row, name: str) -> object:
        i = cols.get(name)
        return row[i] if i is not None and i < len(row) else None

    for row in rows[start + 1 :]:
        date, text = _date(cell(row, "date")), _text(cell(row, "description"))
        if date is None:
            filled = sum(1 for c in row if _text(c))
            if lines and text and filled == 1:  # a long description that runs on
                lines[-1] = replace(lines[-1], description=f"{lines[-1].description} {text}")
            continue
        amount = _amount(row, cols)
        if not amount:
            continue  # "opening balance" and the like
        reference = _text(cell(row, "reference")).strip("-0 ") and _text(cell(row, "reference"))
        lines.append(
            Line(date, text or "—", reference or None, amount, _money(cell(row, "balance")))
        )
    if not lines:
        raise UnreadableStatement("There are no entries in this statement.")
    if "side" not in cols and "debit" not in cols and all(x.amount > 0 for x in lines):
        raise UnreadableStatement(
            "This file does not say which amounts came in and which went out. Download it in "
            "another format."
        )
    lines = _oldest_first(lines)
    if _wrong_balances(lines):
        raise UnreadableStatement(
            "The balances in this file don't add up from line to line, so some entries are "
            "missing or were changed. Download the statement again and upload it as it is."
        )
    return Statement(lines, lines[-1].balance)

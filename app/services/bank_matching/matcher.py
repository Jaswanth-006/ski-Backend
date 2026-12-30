"""Which bank lines and app entries are the same money. Pure logic, no database.

1. The same amount, on the same day or up to three days apart (nearest first).
2. The day's total: one bank credit for all of a day's UPI, or many customer payments for the
   one UPI figure entered with a sale.
Anything else is left for a person to decide.
"""

from __future__ import annotations

import datetime as dt
import uuid
from collections import defaultdict
from collections.abc import Iterable
from dataclasses import dataclass
from decimal import Decimal

MAX_GAP = 3
MAX_TOTAL_GAP = 2


@dataclass(frozen=True)
class Item:
    id: uuid.UUID
    date: dt.date
    amount: Decimal


@dataclass(frozen=True)
class Match:
    lines: tuple[uuid.UUID, ...]
    entries: tuple[uuid.UUID, ...]


def _total(items: Iterable[Item]) -> Decimal:
    return sum((x.amount for x in items), Decimal(0))


def _same_amount(lines: list[Item], entries: list[Item]) -> list[Match]:
    waiting: dict[tuple[Decimal, dt.date], list[Item]] = defaultdict(list)
    for e in entries:
        waiting[(e.amount, e.date)].append(e)
    left, found = list(lines), []
    for gap in range(MAX_GAP + 1):
        still = []
        for line in left:
            # The bank is usually the later of the two.
            for days in (-gap, gap):
                same = waiting.get((line.amount, line.date + dt.timedelta(days=days)))
                if same:
                    found.append(Match((line.id,), (same.pop(0).id,)))
                    break
            else:
                still.append(line)
        left = still
    return found


def _by_day(items: list[Item]) -> dict[tuple[dt.date, bool], list[Item]]:
    days: dict[tuple[dt.date, bool], list[Item]] = defaultdict(list)
    for x in items:
        days[(x.date, x.amount > 0)].append(x)
    return days


def _day_totals(lines: list[Item], entries: list[Item]) -> list[Match]:
    of_lines, of_entries = _by_day(lines), _by_day(entries)
    found = []
    for gap in range(MAX_TOTAL_GAP + 1):
        for (date, is_in), booked in list(of_entries.items()):
            key = (date + dt.timedelta(days=gap), is_in)
            banked = of_lines.get(key, [])
            if not banked or not booked:
                continue
            whole = _total(booked)
            one_line = next(([x] for x in banked if x.amount == whole), None)
            one_entry = next(([x] for x in booked if x.amount == _total(banked)), None)
            if one_line:
                pair = (one_line, booked)
            elif one_entry:
                pair = (banked, one_entry)
            elif _total(banked) == whole:
                pair = (banked, booked)
            else:
                continue
            found.append(Match(tuple(x.id for x in pair[0]), tuple(x.id for x in pair[1])))
            of_lines[key] = [x for x in banked if x not in pair[0]]
            of_entries[(date, is_in)] = [x for x in booked if x not in pair[1]]
    return found


def match(lines: list[Item], entries: list[Item]) -> list[Match]:
    found = _same_amount(lines, entries)
    used = {i for m in found for i in (*m.lines, *m.entries)}
    return found + _day_totals(
        [x for x in lines if x.id not in used], [x for x in entries if x.id not in used]
    )

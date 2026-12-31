"""Upload statements, match them, and say what is on one side only."""

from __future__ import annotations

import base64
import binascii
import datetime as dt
import hashlib
import re
import uuid
from collections import Counter, defaultdict
from dataclasses import dataclass
from decimal import Decimal
from typing import Any

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.schemas.bank_matching import (
    AccountDetailOut,
    AccountMatchOut,
    AppEntryOut,
    BankLineOut,
    MatchCreate,
    MatchOut,
    StatementOut,
    StatementResult,
    StatementUpload,
)
from app.services import audit
from app.services.bank_matching import matcher, reader
from app.services.reports import MOVES

ZERO = Decimal(0)
SHOWN_MATCHES = 200
# Give the bank this long before saying an entry is missing from the statement.
SETTLE_DAYS = 3

_ACCOUNTS = text(
    """
    SELECT ba.id, b.name || ' · ' || ba.account_type || COALESCE(' (' || ba.label || ')', '')
               AS name, ba.opening_balance, ba.is_active
    FROM bank_accounts ba JOIN banks b ON b.id = ba.bank_id ORDER BY b.name, ba.account_type
    """
)
_ENTRIES = text(
    f"""
    SELECT s.account_id, s.id, s.date, s.amount, s.description, me.match_id FROM (
        SELECT dest_bank_account_id AS account_id, id, business_date AS date, amount,
               COALESCE(NULLIF(note, ''), initcap(replace(source_kind, '_', ' '))) AS description
        FROM {MOVES} i WHERE dest_kind = 'bank_account'
        UNION ALL
        SELECT source_bank_account_id, id, business_date, -amount,
               COALESCE(NULLIF(note, ''), initcap(replace(dest_kind, '_', ' ')))
        FROM {MOVES} o WHERE source_kind = 'bank_account'
    ) s
    LEFT JOIN bank_match_entries me ON me.bank_account_id = s.account_id AND me.entry_id = s.id
    WHERE CAST(:account AS uuid) IS NULL OR s.account_id = :account
    ORDER BY s.date, s.id
    """
)
_LINES = text(
    "SELECT id, bank_account_id AS account_id, txn_date AS date, description, reference, amount, "
    "match_id, by_hand_only FROM bank_statement_lines "
    "WHERE CAST(:account AS uuid) IS NULL OR bank_account_id = :account "
    "ORDER BY txn_date, statement_id, position"
)
_STATEMENTS = text(
    """
    SELECT s.id, s.bank_account_id AS account_id, s.file_name, s.start_date, s.end_date,
           s.closing_balance, u.name AS uploaded_by, s.uploaded_at,
           (SELECT COUNT(*) FROM bank_statement_lines l WHERE l.statement_id = s.id) AS lines
    FROM bank_statements s LEFT JOIN users u ON u.id = s.uploaded_by
    WHERE CAST(:account AS uuid) IS NULL OR s.bank_account_id = :account
    ORDER BY s.end_date DESC, s.uploaded_at DESC
    """
)
_LOCK = text("SELECT id FROM bank_accounts WHERE id = :account FOR UPDATE")
_ELSEWHERE = text(
    """
    SELECT b.name || ' · ' || ba.account_type AS name, COUNT(DISTINCT l.line_key) AS n
    FROM bank_statement_lines l JOIN bank_accounts ba ON ba.id = l.bank_account_id
    JOIN banks b ON b.id = ba.bank_id
    WHERE l.bank_account_id <> :account AND l.line_key = ANY(:keys)
    GROUP BY b.name, ba.account_type ORDER BY n DESC LIMIT 1
    """
)
_ADD_STATEMENT = text(
    "INSERT INTO bank_statements (bank_account_id, file_name, start_date, end_date, "
    "closing_balance, uploaded_by) VALUES (:account, :file_name, :start, :end, :closing, :by) "
    "RETURNING id"
)
_ADD_LINE = text(
    "INSERT INTO bank_statement_lines (statement_id, bank_account_id, position, txn_date, "
    "description, reference, amount, balance, line_key) VALUES (:statement, :account, :position, "
    ":date, :description, :reference, :amount, :balance, :key)"
)
_KNOWN_KEYS = text(
    "SELECT line_key FROM bank_statement_lines "
    "WHERE bank_account_id = :account AND line_key = ANY(:keys)"
)
_ADD_MATCH = text(
    "INSERT INTO bank_matches (id, bank_account_id, matched_by, is_auto) "
    "VALUES (:id, :account, :by, :auto)"
)
_ADD_MATCH_ENTRY = text(
    "INSERT INTO bank_match_entries (match_id, bank_account_id, entry_id) "
    "VALUES (:match, :account, :entry)"
)
_SET_LINES = text(
    "UPDATE bank_statement_lines SET match_id = :match, by_hand_only = FALSE WHERE id = ANY(:ids)"
)
_DROP_MATCHES = text("DELETE FROM bank_matches WHERE id = ANY(:ids)")


class NotFound(Exception):
    pass


class Refused(Exception):
    """The message says why and what to do."""


@dataclass
class _Account:
    """Everything known about one account's two sides."""

    row: Any
    entries: list[Any]
    lines: list[Any]
    statements: list[Any]

    @property
    def free_entries(self) -> list[Any]:
        return [e for e in self.entries if e.match_id is None]

    @property
    def free_lines(self) -> list[Any]:
        return [x for x in self.lines if x.match_id is None]

    def is_late(self, entry: Any) -> bool:
        settled = dt.timedelta(days=SETTLE_DAYS)
        return any(s.start_date <= entry.date <= s.end_date - settled for s in self.statements)


async def _load(db: AsyncSession, account: uuid.UUID | None = None) -> list[_Account]:
    params = {"account": account}
    sides: list[dict[uuid.UUID, list[Any]]] = []
    for query in (_ENTRIES, _LINES, _STATEMENTS):
        by_account: dict[uuid.UUID, list[Any]] = defaultdict(list)
        for r in await db.execute(query, params):
            by_account[r.account_id].append(r)
        sides.append(by_account)
    entries, lines, statements = sides
    return [
        _Account(r, entries[r.id], lines[r.id], statements[r.id])
        for r in await db.execute(_ACCOUNTS)
        if account is None or r.id == account
    ]


async def _save_match(
    db: AsyncSession, account: uuid.UUID, found: matcher.Match, by: uuid.UUID | None
) -> None:
    match_id = uuid.uuid4()
    await db.execute(_ADD_MATCH, {"id": match_id, "account": account, "by": by, "auto": by is None})
    if found.entries:
        await db.execute(
            _ADD_MATCH_ENTRY,
            [{"match": match_id, "account": account, "entry": e} for e in found.entries],
        )
    await db.execute(_SET_LINES, {"match": match_id, "ids": list(found.lines)})


def _no_longer_equal(acc: _Account) -> list[uuid.UUID]:
    """Matches whose entry was edited or deleted since."""
    totals: dict[uuid.UUID, Decimal] = defaultdict(lambda: ZERO)
    for x in acc.lines:
        if x.match_id:
            totals[x.match_id] += x.amount
    for e in acc.entries:
        if e.match_id:
            totals[e.match_id] -= e.amount
    return [m for m, difference in totals.items() if difference]


async def refresh(db: AsyncSession, account: uuid.UUID) -> int:
    """Undo matches that no longer hold and match what can be; returns how many were made."""
    await db.execute(_LOCK, {"account": account})
    [acc] = await _load(db, account)
    broken = _no_longer_equal(acc)
    if broken:
        await db.execute(_DROP_MATCHES, {"ids": broken})
        [acc] = await _load(db, account)
    found = matcher.match(
        [matcher.Item(x.id, x.date, x.amount) for x in acc.free_lines if not x.by_hand_only],
        [matcher.Item(e.id, e.date, e.amount) for e in acc.free_entries],
    )
    for m in found:
        await _save_match(db, account, m, None)
    return len(found)


async def refresh_all(db: AsyncSession, account: uuid.UUID | None = None) -> None:
    """Bring the matches up to date with what was entered since; the caller commits."""
    for acc in await _load(db, account):
        if acc.statements:
            await refresh(db, acc.row.id)


def _status(acc: _Account) -> AccountMatchOut:
    last = next((s for s in acc.statements if s.closing_balance is not None), None)
    late = [e for e in acc.free_entries if acc.is_late(e)]
    app_balance = None
    if last:
        until = sum((e.amount for e in acc.entries if e.date <= last.end_date), ZERO)
        app_balance = acc.row.opening_balance + until
    return AccountMatchOut(
        account_id=acc.row.id,
        name=acc.row.name,
        first_entry=acc.entries[0].date if acc.entries else None,
        statement_until=acc.statements[0].end_date if acc.statements else None,
        bank_balance=last.closing_balance if last else None,
        app_balance=app_balance,
        not_in_app=len(acc.free_lines),
        not_in_app_total=sum((x.amount for x in acc.free_lines), ZERO),
        not_in_bank=len(late),
        not_in_bank_total=sum((e.amount for e in late), ZERO),
    )


async def overview(db: AsyncSession) -> list[AccountMatchOut]:
    """Every account in use, or with a statement."""
    return [_status(a) for a in await _load(db) if a.row.is_active or a.statements]


def _line_out(x: Any) -> BankLineOut:
    return BankLineOut(
        id=x.id, date=x.date, description=x.description, reference=x.reference, amount=x.amount
    )


async def detail(db: AsyncSession, account: uuid.UUID) -> AccountDetailOut:
    loaded = await _load(db, account)
    if not loaded:
        raise NotFound()
    [acc] = loaded

    def entry_out(e: Any) -> AppEntryOut:
        return AppEntryOut(
            id=e.id,
            date=e.date,
            description=e.description,
            amount=e.amount,
            is_late=e.match_id is None and acc.is_late(e),
        )

    pairs: dict[uuid.UUID, tuple[list[BankLineOut], list[AppEntryOut]]] = {}
    for x in acc.lines:
        if x.match_id:
            pairs.setdefault(x.match_id, ([], []))[0].append(_line_out(x))
    for e in acc.entries:
        if e.match_id:
            pairs.setdefault(e.match_id, ([], []))[1].append(entry_out(e))
    auto = {
        r.id: r.is_auto
        for r in await db.execute(
            text("SELECT id, is_auto FROM bank_matches WHERE bank_account_id = :a"), {"a": account}
        )
    }
    matches = [
        MatchOut(id=m, is_auto=auto[m], lines=lines, entries=entries)
        for m, (lines, entries) in pairs.items()
    ]
    matches.sort(
        key=lambda m: max([x.date for x in m.lines] + [e.date for e in m.entries]), reverse=True
    )
    return AccountDetailOut(
        account=_status(acc),
        lines=[_line_out(x) for x in reversed(acc.free_lines)],
        entries=[entry_out(e) for e in reversed(acc.free_entries)],
        matches=matches[:SHOWN_MATCHES],
        statements=[StatementOut.model_validate(s, from_attributes=True) for s in acc.statements],
    )


def _keys(lines: list[reader.Line]) -> list[str]:
    """One key per line that is the same in every file the bank gives for it."""
    seen: Counter[str] = Counter()
    keys = []
    for x in lines:
        words = re.sub(r"[^A-Z0-9]", "", x.description.upper())
        base = f"{x.date}|{x.amount}|{x.balance}|{words}"
        seen[base] += 1
        keys.append(hashlib.sha256(f"{base}|{seen[base]}".encode()).hexdigest())
    return keys


async def upload(
    db: AsyncSession, account: uuid.UUID, data: StatementUpload, actor: uuid.UUID
) -> StatementResult:
    if (await db.execute(_LOCK, {"account": account})).first() is None:
        raise NotFound()
    try:
        content = base64.b64decode(data.content_base64, validate=True)
    except binascii.Error as exc:
        raise Refused("The file did not arrive whole. Upload it again.") from exc
    try:
        statement = reader.read(content)
    except reader.UnreadableStatement as exc:
        raise Refused(str(exc)) from exc

    lines = [x for x in statement.lines if not data.ignore_before or x.date >= data.ignore_before]
    if not lines:
        raise Refused("Every entry in this statement is before the day you chose to start from.")
    keys = _keys(lines)
    other = (await db.execute(_ELSEWHERE, {"account": account, "keys": keys})).first()
    if other and other.n * 2 > len(keys):
        raise Refused(f"This statement was already uploaded for {other.name}. Check the account.")
    known = set(await db.scalars(_KNOWN_KEYS, {"account": account, "keys": keys}))
    fresh = [(i, x, k) for i, (x, k) in enumerate(zip(lines, keys, strict=True)) if k not in known]
    if not fresh:
        raise Refused("Every entry in this statement is already here. Nothing was added.")
    statement_id = await db.scalar(
        _ADD_STATEMENT,
        {
            "account": account,
            "file_name": data.file_name,
            "start": lines[0].date,
            "end": lines[-1].date,
            "closing": statement.closing_balance,
            "by": actor,
        },
    )
    await db.execute(
        _ADD_LINE,
        [
            {
                "statement": statement_id,
                "account": account,
                "position": i,
                "date": x.date,
                "description": x.description,
                "reference": x.reference,
                "amount": x.amount,
                "balance": x.balance,
                "key": k,
            }
            for i, x, k in fresh
        ],
    )
    matched = await refresh(db, account)
    [acc] = await _load(db, account)
    result = StatementResult(
        added=len(fresh),
        already_there=len(lines) - len(fresh),
        ignored=len(statement.lines) - len(lines),
        matched=matched,
        not_in_app=len(acc.free_lines),
    )
    await audit.write(
        db,
        actor,
        "bank_statement.upload",
        "bank_account",
        account,
        new={"file": data.file_name, **result.model_dump()},
    )
    await db.commit()
    return result


async def match_by_hand(
    db: AsyncSession, account: uuid.UUID, data: MatchCreate, actor: uuid.UUID
) -> None:
    await db.execute(_LOCK, {"account": account})
    loaded = await _load(db, account)
    if not loaded:
        raise NotFound()
    lines = {x.id: x.amount for x in loaded[0].free_lines}
    entries = {e.id: e.amount for e in loaded[0].free_entries}
    line_ids, entry_ids = set(data.line_ids), set(data.entry_ids)
    if not line_ids <= lines.keys() or not entry_ids <= entries.keys():
        raise Refused("One of these was matched or changed meanwhile. Open the page again.")
    if len(line_ids) + len(entry_ids) < 2:
        raise Refused("Choose what matches with what.")
    total = sum((lines[i] for i in line_ids), ZERO)
    booked = sum((entries[i] for i in entry_ids), ZERO)
    if total != booked:
        raise Refused(f"The two sides are not equal: bank ₹{total}, app ₹{booked}.")
    await _save_match(db, account, matcher.Match(tuple(line_ids), tuple(entry_ids)), actor)
    await audit.write(
        db,
        actor,
        "bank_statement.match",
        "bank_account",
        account,
        new={"amount": str(total), "bank_lines": len(line_ids), "entries": len(entry_ids)},
    )
    await db.commit()


async def unmatch(db: AsyncSession, match_id: uuid.UUID, actor: uuid.UUID) -> None:
    """Take a match apart; its bank lines are then left for a person to match."""
    account = await db.scalar(
        text("SELECT bank_account_id FROM bank_matches WHERE id = :id FOR UPDATE"),
        {"id": match_id},
    )
    if account is None:
        raise NotFound()
    await db.execute(
        text("UPDATE bank_statement_lines SET by_hand_only = TRUE WHERE match_id = :id"),
        {"id": match_id},
    )
    await db.execute(_DROP_MATCHES, {"ids": [match_id]})
    await audit.write(db, actor, "bank_statement.unmatch", "bank_account", account)
    await db.commit()


async def delete_statement(db: AsyncSession, statement_id: uuid.UUID, actor: uuid.UUID) -> None:
    """For a wrong upload: the statement, its lines and their matches go."""
    row = (
        await db.execute(
            text(
                "DELETE FROM bank_statements WHERE id = :id "
                "RETURNING bank_account_id, file_name, start_date, end_date"
            ),
            {"id": statement_id},
        )
    ).first()
    if row is None:
        raise NotFound()
    await refresh(db, row.bank_account_id)
    old = {"file": row.file_name, "from": str(row.start_date), "to": str(row.end_date)}
    await audit.write(
        db, actor, "bank_statement.delete", "bank_account", row.bank_account_id, old=old
    )
    await db.commit()

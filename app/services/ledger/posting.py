"""Keep the journal equal to the records: post what is missing, reverse what changed.

``settle`` takes everything the triggers queued, works out what each record should have in the
journal now, compares it with what is posted, and writes only the difference: a reversal of
the old entry and a new one. Running it twice changes nothing, so the same code posts live
entries, edits, cancellations and the records from before the ledger existed.
"""

from __future__ import annotations

import datetime as dt
import json
from dataclasses import dataclass
from decimal import Decimal

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.services.ledger import valuation
from app.services.ledger.accounts import Lines
from app.services.ledger.sources import BUILDERS, Posting

# One poster at a time: a day's average cost depends on every other stock entry.
_LOCK = text("SELECT pg_advisory_xact_lock(hashtext('ledger'))")
_ANY = text("SELECT EXISTS (SELECT 1 FROM ledger_queue)")
_TAKE = text(
    "DELETE FROM ledger_queue WHERE id IN (SELECT id FROM ledger_queue ORDER BY id LIMIT :n) "
    "RETURNING source_kind, source_id"
)
# The posted entry that has not been reversed (at most one per source).
_POSTED = text(
    """
    SELECT e.id, e.source_id, e.entry_date, l.account_code, l.party_id, l.debit - l.credit AS amount
    FROM journal_entries e JOIN journal_lines l ON l.entry_id = e.id
    WHERE e.source_kind = :kind AND e.reverses_id IS NULL
      AND (CAST(:ref AS text) IS NULL OR e.source_id = :ref)
      AND (CAST(:start AS date) IS NULL OR e.entry_date >= :start)
      AND NOT EXISTS (SELECT 1 FROM journal_entries r WHERE r.reverses_id = e.id)
    """
)
# Many at once: a back-dated purchase re-posts every later day.
_ENTRIES = text(
    """
    INSERT INTO journal_entries (entry_date, source_kind, source_id, narration, reverses_id)
    SELECT x.d, x.kind, x.ref, x.narration, x.reverses
    FROM jsonb_to_recordset(CAST(:rows AS jsonb))
        AS x(n int, d date, kind text, ref text, narration text, reverses bigint)
    ORDER BY x.n
    RETURNING id, source_kind, source_id, reverses_id
    """
)
_LINES = text(
    """
    INSERT INTO journal_lines (entry_id, account_code, party_id, debit, credit)
    SELECT x.entry, x.account, x.party, GREATEST(x.amount, 0), GREATEST(-x.amount, 0)
    FROM jsonb_to_recordset(CAST(:rows AS jsonb))
        AS x(entry bigint, account text, party uuid, amount numeric)
    """
)

_EVERYTHING = 1_000_000_000


class _Posted:
    def __init__(self, entry_id: int, entry_date: dt.date) -> None:
        self.entry_id = entry_id
        self.entry_date = entry_date
        self.lines: Lines = {}


@dataclass(frozen=True)
class _Write:
    """One journal entry to add; ``reverses`` is the entry it cancels, if any."""

    kind: str
    ref: str
    posting: Posting
    reverses: int | None


async def commit(db: AsyncSession) -> None:
    """Post what this transaction changed, then commit both together."""
    await settle(db)
    await db.commit()


async def settle(db: AsyncSession, limit: int = _EVERYTHING) -> int:
    """Post queued sources (no commit); returns how many were taken from the queue."""
    await db.flush()
    if not await db.scalar(_ANY):
        return 0
    await db.execute(_LOCK)
    taken = (await db.execute(_TAKE, {"n": limit})).all()
    refs = {(r.source_kind, r.source_id) for r in taken}
    writes: list[_Write] = []
    for kind, ref in sorted(refs):
        if kind != "stock":
            have = (await _posted(db, kind, ref)).get(ref)
            writes += _changes(kind, ref, have, await BUILDERS[kind](db, ref))
    days = [dt.date.fromisoformat(ref) for kind, ref in refs if kind == "stock"]
    if days:
        writes += await _stock_changes(db, min(days))
    await _write(db, writes)
    return len(taken)


async def _posted(
    db: AsyncSession, kind: str, ref: str | None = None, start: dt.date | None = None
) -> dict[str, _Posted]:
    out: dict[str, _Posted] = {}
    rows = await db.execute(_POSTED, {"kind": kind, "ref": ref, "start": start})
    for r in rows.mappings():
        entry = out.setdefault(r["source_id"], _Posted(r["id"], r["entry_date"]))
        entry.lines[(r["account_code"], r["party_id"])] = Decimal(r["amount"])
    return out


async def _stock_changes(db: AsyncSession, start: dt.date) -> list[_Write]:
    """A change on one day moves the average cost of every later day too."""
    have = await _posted(db, "stock", start=start)
    want = {d.isoformat(): p for d, p in (await valuation.postings(db, start)).items()}
    return [
        w
        for ref in sorted(set(have) | set(want))
        for w in _changes("stock", ref, have.get(ref), want.get(ref))
    ]


def _changes(kind: str, ref: str, have: _Posted | None, want: Posting | None) -> list[_Write]:
    """The entries that turn what is posted for one record into what should be."""
    lines = {k: v for k, v in want.lines.items() if v} if want else {}
    out: list[_Write] = []
    if have is not None:
        if want is not None and have.lines == lines and have.entry_date == want.entry_date:
            return []
        undo = {k: -v for k, v in have.lines.items()}
        note = "Correction: earlier entry reversed" if lines else "Cancelled or deleted: reversed"
        out.append(_Write(kind, ref, Posting(have.entry_date, note, undo), have.entry_id))
    if want is not None and lines:
        out.append(_Write(kind, ref, Posting(want.entry_date, want.narration, lines), None))
    return out


async def _write(db: AsyncSession, writes: list[_Write]) -> None:
    if not writes:
        return
    entries = [
        {
            "n": n,
            "d": w.posting.entry_date.isoformat(),
            "kind": w.kind,
            "ref": w.ref,
            "narration": w.posting.narration,
            "reverses": w.reverses,
        }
        for n, w in enumerate(writes)
    ]
    saved = (await db.execute(_ENTRIES, {"rows": json.dumps(entries)})).all()
    ids = {(r.source_kind, r.source_id, r.reverses_id): r.id for r in saved}
    lines = [
        {
            "entry": ids[(w.kind, w.ref, w.reverses)],
            "account": account,
            "party": str(party) if party else None,
            "amount": str(amount),
        }
        for w in writes
        for (account, party), amount in w.posting.lines.items()
    ]
    await db.execute(_LINES, {"rows": json.dumps(lines)})


async def stock_days_out_of_step(db: AsyncSession) -> list[str]:
    """Days whose posted stock value differs from a fresh calculation (should be none)."""
    have = await _posted(db, "stock")
    want = {d.isoformat(): p for d, p in (await valuation.postings(db, dt.date.min)).items()}
    wrong = []
    for ref in sorted(set(have) | set(want)):
        expected = {k: v for k, v in want[ref].lines.items() if v} if ref in want else {}
        if (have[ref].lines if ref in have else {}) != expected:
            wrong.append(ref)
    return wrong

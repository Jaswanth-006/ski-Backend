"""Double-entry ledger: every money and stock-value event, posted automatically.

Call ``await ledger.commit(db)`` instead of ``db.commit()`` wherever money, stock or prices
change. Database triggers have already noted which records changed; ``commit`` posts them to
the journal in the same transaction, so the entry and its postings are saved together or not
at all. See posting.py (how), sources.py (what each record posts) and valuation.py (stock).
"""

from app.services.ledger.posting import commit, settle

__all__ = ["commit", "settle"]

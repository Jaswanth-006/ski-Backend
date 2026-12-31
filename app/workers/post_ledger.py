"""Post every record still waiting for the ledger (run after ``alembic upgrade head``:
``python -m app.workers.post_ledger``).

The first run brings the records from before the ledger into it. Safe to run any time: it
posts only what is missing. Works in batches so a long history doesn't hold one transaction.
"""

from __future__ import annotations

import asyncio

from app.db.session import SessionLocal, engine
from app.services import ledger

BATCH = 500


async def main() -> None:
    total = 0
    async with SessionLocal() as db:
        while taken := await ledger.settle(db, BATCH):
            await db.commit()
            total += taken
    await engine.dispose()
    print(f"ledger: {total} records checked")


if __name__ == "__main__":
    asyncio.run(main())

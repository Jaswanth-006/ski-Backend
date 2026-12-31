# ski-backend

System of record for Ski — FastAPI (Python 3.12). One image serves the API process (the
Celery worker process type arrives in Phase 0-F). See the PRDs in the parent `IOC/`
workspace: `00-MAIN-PRD`, `01-BACKEND-PRD`, `04-IMPLEMENTATION-PLAN`.

> **Status:** in use. Sales, stock, cash, banking, reports, double-entry accounts, alerts and
> bank statement matching. Live setup, updates and backups: [DEPLOYMENT.md](DEPLOYMENT.md).

## Requirements
- Python 3.12

## Setup
```bash
python -m venv .venv
# Windows:  .venv\Scripts\activate    |  macOS/Linux:  source .venv/bin/activate
pip install -e ".[dev]"
cp .env.example .env
```

## Run
```bash
uvicorn app.main:app --reload
# http://127.0.0.1:8000/livez   → {"status":"ok"}
# http://127.0.0.1:8000/docs    → OpenAPI / Swagger UI
```

## Database & migrations
```bash
docker compose up -d postgres      # local Postgres 16 (see docker-compose.yml)
alembic upgrade head               # build the schema + seed cylinder types & super_admin
alembic downgrade base             # tear it all down (migrations are reversible)
```
Schema is defined as ORM models in `app/db/models.py`
and built by the Alembic migrations in `migrations/versions/`. The DB URL is read from
`DATABASE_URL` (never from `alembic.ini`). The seed creates the Indane cylinder varieties and one
`super_admin` (`SEED_ADMIN_PHONE` / `SEED_ADMIN_PASSWORD` — **rotate the password after first login**).

## Async infrastructure (workers)
```bash
docker compose up -d postgres redis minio     # dependencies
# API:
uvicorn app.main:app --reload
# Worker (all queues; --pool=solo on Windows):
celery -A app.workers.celery_app worker -Q core,ml,ai --pool=solo
```
Background work runs on **Celery** over **Redis** with three bulkheaded queues — `core`
(live: exports/notifications), `ml` and `ai` (provisioned, empty until Future Work). Every
job gets a row in `jobs`; poll it via `GET /v1/jobs/{id}`. `POST /v1/jobs/ping` is a demo
round-trip. Analytics reads use the **read replica** session (`get_replica_db`, falls back to
primary locally). Generated files go to **S3-compatible object storage** (MinIO locally) via
pre-signed URLs (`app/core/storage.py`).

## API contract
`openapi.yaml` is the canonical contract (00-MAIN-PRD §7), exported from FastAPI and
committed. Regenerate it whenever the API changes:
```bash
python scripts/export_openapi.py
```
A contract snapshot test (`tests/test_openapi_contract.py`) fails if the committed spec
drifts from the app, so it stays accurate. The web app generates its typed client from this
file (see `ski-frontend`, orval).

## Quality gates (same as CI)
```bash
ruff check .          # lint
ruff format --check . # format
mypy                  # typecheck (strict)
pytest                # tests
docker build -t ski-backend .   # build
```

## CI/CD
`.github/workflows/ci.yml` runs on every push/PR to `main`:
`quality` (lint, format, typecheck, test) → `build` (docker) → `deploy-dev` (on `main`).

**Deploy:** the `deploy-dev` job posts to a deploy hook. Set the `DEV_DEPLOY_HOOK` repo
secret (e.g. a Render/Fly deploy hook URL) under Settings → Secrets → Actions, and a `dev`
GitHub Environment. Until it's set, the step is a green no-op so `main` stays green.

## Layout
```
app/
  main.py            # FastAPI factory + /livez /readyz
  core/              # settings, security, logging
  db/                # ORM models and sessions
  api/routes/        # one file per area; roles are checked here
  schemas/           # request and response shapes
  services/          # the rules of the business
    ledger/          # double-entry accounts, statements, ICAI year-end format
    alerts/          # one file per area of checks
    bank_matching/   # reads statements and matches them
  workers/           # Celery app, post_ledger
migrations/versions/ # Alembic
tests/
```

## Phase 8 — Cash, Banking & Reporting (post-v1)

New domains (see `04-IMPLEMENTATION-PLAN.md` Phase 8):
- **Banking master** (`banks`, `bank_accounts`, `vendors`) — soft-deleted, editable.
- **Deposits/transfers** (`transfers`) — source (cashier box / bank account) → destination
  (vendor / person / own account); bank-account balances derived from transfers.
- **Cashier box** — persistent cash-in-hand (`GET /v1/cashier-box/{date}`), carries over day to day.
- **Stock loads** (`stock_loads`) + `stock_ledger.business_date` — per-driver load/return and
  warehouse opening/closing stock.
- **Reports** (8-E, upcoming) — date-range aggregations from the read replica.

Migrations `0004`–`0006`. Run `alembic upgrade head`. Regenerate the contract after any API change:
`python scripts/export_openapi.py`, then `npm run gen:api` in the frontend.

## Accounts, alerts and bank matching

- **Ledger.** Database triggers note every changed sale, expense, deposit, stock or due.
  `ledger.commit(db)` posts them to the journal in the same transaction, so a change and its accounts
  are saved together or not at all. The journal is never edited: a correction adds a reversal.
  Code that changes money must end with `ledger.commit(db)`, not `db.commit()`.
- **Money that is not a sale or expense** (`/v1/money-movements`, `/v1/staff`): starting cash, the
  owner's money in and out, other income, advances and salaries.
- **Stock lock.** Anything that changes stock calls `stock.lock(db)` before it reads what it will
  change. Two people then can't sell the last cylinder, undo one entry twice, or block each other.
- **Cheques** (`/v1/cheques`): given and received. Nothing reaches the books until a cheque clears;
  the entry it then makes can be changed only from the cheque register.
- **Alerts** (`/v1/alerts`): checked when the app is opened. Each says what is wrong and how to fix it.
  `alerts/changes.py` watches for hidden changes: a sale edited to show less money received, a stock
  count lowered by hand, and entries the office dates days back.
- **Bank matching** (`/v1/bank-matching`): reads CSV, .xlsx and old .xls statements of any number of accounts.
  Same amount within three days, then day totals; what is left is for a person.
- **Year end** (`/v1/accounting/annual/{start_year}`): balance sheet and profit and loss in the ICAI
  format for non-corporate entities. Not covered: GST, cylinder deposits, depreciation, loans, tax.

Migrations `0031`-`0035`. Existing records are posted by `python -m app.workers.post_ledger`, which the
Docker image runs on start.

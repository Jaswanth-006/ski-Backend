# Setting up, updating and backing up Ski

Plain steps for the person who looks after the live app. The live setup is: the API on Render
(`render.yaml`), the database on Neon (Postgres), the web app on Vercel.

## 1. First setup

1. **Database.** Create a Postgres 16 database on Neon. Copy its connection string and change the
   start to `postgresql+asyncpg://`, keeping `?sslmode=require` at the end.
2. **API.** On Render choose New, then Blueprint, and pick this repository. Fill in the values it asks for:

   | Setting | What to put |
   |---|---|
   | `DATABASE_URL` | the connection string from step 1 |
   | `CORS_ORIGINS` | the web app's address, for example `https://your-app.vercel.app` |
   | `SEED_ADMIN_PHONE` | the owner's login phone. Set it in the dashboard, not in a public file |
   | `SEED_ADMIN_PASSWORD` | a first password; change it after the first login |
   | `REDIS_URL` | optional. Without it, wrong passwords are still limited, but the count starts again when the API restarts |

   `JWT_SECRET` is made by Render. The API refuses to start in production with the example secret.
3. **Web app.** On Vercel import the frontend repository and set `VITE_API_BASE_URL` to the API's address.
4. Open the web app, log in, and change the password.

The free Render plan sleeps when nobody uses it. `.github/workflows/keep-warm.yml` pings a fixed
address; change it if your API's address is different. A paid plan does not sleep.

## 2. Before you update the live app

1. **Take a backup** (section 3). Do not skip this: an update changes the database.
2. Update the API first, then the web app.
3. On start the API runs `alembic upgrade head`, then `python -m app.workers.post_ledger`, which puts
   older sales, expenses, deposits and stock into the accounts. It does nothing for records already in.
4. Log in as the owner and check, in this order:
   - **Accounting, Trial Balance**: the two totals are equal.
   - **Owner & Staff**: enter the starting cash once, dated the day before the first entry.
   - **Banking**: every account's opening balance is right.
   - **Alerts**: read what it found in the old records.

To go back: put the older version of the code back and restore the backup. `alembic downgrade` also
works, but it removes the accounts, staff, owner's money and bank statements entered since.

## 3. Backups

Neon keeps a short history of its own; how long depends on the plan. Keep your own copy as well.
You need the Postgres 16 (or newer) tools. Use the connection string **without** `+asyncpg`.

Take one every day:

```bash
pg_dump "$BACKUP_DATABASE_URL" --format=custom --no-owner --file="ski-$(date +%F).dump"
```

- Keep the last 30 days and one for each month end, in a place other than Neon.
- The file holds customers' names, phones and money. Keep it private and never put it in Git.

**Test a backup once a month.** An untested backup is only a hope. Restore into a new, empty database,
never over the live one:

```bash
pg_restore --no-owner --exit-on-error --dbname="$TEST_DATABASE_URL" ski-2026-12-30.dump
```

Then start the API on that database and compare the Trial Balance with the live app.

## 4. Every month

- Upload each bank account's statement in **Bank Matching** and clear what is left.
- Clear or explain every alert. Look first at sales that now show less money, and counts lowered by hand.
- Close every day in the Day Sheet.
- Give your CA the **Year end (ICAI)** page. It does not include GST, cylinder deposits, depreciation,
  loans or income tax.

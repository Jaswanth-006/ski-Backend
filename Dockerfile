# ski-backend — single image for the API process (Celery worker process type arrives in Phase 0-F).
FROM python:3.12-slim AS base

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1

WORKDIR /app

COPY pyproject.toml README.md alembic.ini ./
COPY app ./app
COPY migrations ./migrations
RUN pip install --upgrade pip && pip install .

EXPOSE 8000

# Liveness probe target: GET /livez. Run migrations, then start the server.
# post_ledger brings records made before the ledger into it (does nothing once they are in).
# Honour $PORT (Render/Cloud Run inject it); default 8000. Baked into CMD so the host's
# own command parsing can't mangle the `&&` (Render's dockerCommand did — status 127).
CMD ["sh", "-c", "alembic upgrade head && python -m app.workers.post_ledger && uvicorn app.main:app --host 0.0.0.0 --port ${PORT:-8000}"]

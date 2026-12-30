"""FastAPI application factory.

Wires config, structured logging, Sentry, request-context middleware, health probes,
and the /v1 routers. Business routers arrive in later phases.
"""

from __future__ import annotations

import hmac

from asyncpg.exceptions import DataError  # type: ignore[import-untyped]
from fastapi import FastAPI, HTTPException, Request, Response, status
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

from app.api.middleware import RequestContextMiddleware
from app.api.routes import accessories as accessories_routes
from app.api.routes import accounting as accounting_routes
from app.api.routes import alerts as alerts_routes
from app.api.routes import analytics as analytics_routes
from app.api.routes import audit as audit_routes
from app.api.routes import auth as auth_routes
from app.api.routes import bank_matching as bank_matching_routes
from app.api.routes import banking as banking_routes
from app.api.routes import cashier_box as cashier_box_routes
from app.api.routes import catalog as catalog_routes
from app.api.routes import cheques as cheques_routes
from app.api.routes import corrections as corrections_routes
from app.api.routes import customer_balances as customer_balances_routes
from app.api.routes import customers as customers_routes
from app.api.routes import day_sheet as day_sheet_routes
from app.api.routes import delivery_balances as delivery_balances_routes
from app.api.routes import delivery_other_sales as delivery_other_sales_routes
from app.api.routes import expenses as expenses_routes
from app.api.routes import jobs as jobs_routes
from app.api.routes import money_movements as money_movements_routes
from app.api.routes import month_sheet as month_sheet_routes
from app.api.routes import pricing as pricing_routes
from app.api.routes import reports as reports_routes
from app.api.routes import sales as sales_routes
from app.api.routes import stock as stock_routes
from app.api.routes import transfers as transfers_routes
from app.api.routes import users as users_routes
from app.core import metrics as metrics_mod
from app.core.config import settings
from app.core.logging import configure_logging
from app.core.observability import init_sentry
from app.db.session import engine
from app.services import day_lock


def create_app() -> FastAPI:
    configure_logging(settings.log_level)
    init_sentry(settings)

    docs = settings.docs_enabled
    app = FastAPI(
        title="Ski — API",
        version=settings.version,
        description="System of record for an LPG distributorship. See 01-BACKEND-PRD.",
        # Not public in production: the spec is a map of every endpoint.
        docs_url="/docs" if docs else None,
        redoc_url="/redoc" if docs else None,
        openapi_url="/openapi.json" if docs else None,
    )

    @app.exception_handler(day_lock.DayLocked)
    async def _day_locked(_: Request, exc: day_lock.DayLocked) -> JSONResponse:
        return JSONResponse(status_code=status.HTTP_409_CONFLICT, content={"detail": str(exc)})

    @app.exception_handler(day_lock.FutureDate)
    async def _future_date(_: Request, exc: day_lock.FutureDate) -> JSONResponse:
        return JSONResponse(status_code=status.HTTP_400_BAD_REQUEST, content={"detail": str(exc)})

    @app.exception_handler(DBAPIError)
    async def _bad_value(_: Request, exc: DBAPIError) -> JSONResponse:
        # Class 22 = a value the database can't hold: a number with far too many digits, or
        # a hidden character in a text. Nothing was saved. Anything else is a real fault.
        state = str(getattr(exc.orig, "sqlstate", None) or "")
        if not state.startswith("22") and not isinstance(
            getattr(exc.orig, "__cause__", None), DataError
        ):
            raise exc
        return JSONResponse(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            content={
                "detail": "Not saved. A number is far too large, or a text has a character "
                "that can't be stored. Check the entry and save again."
            },
        )

    app.add_middleware(RequestContextMiddleware)
    app.add_middleware(
        CORSMiddleware,
        allow_origins=settings.cors_origin_list,
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )

    app.include_router(auth_routes.router, prefix="/v1")
    app.include_router(corrections_routes.router, prefix="/v1")
    app.include_router(users_routes.router, prefix="/v1")
    app.include_router(catalog_routes.router, prefix="/v1")
    app.include_router(pricing_routes.router, prefix="/v1")
    app.include_router(stock_routes.router, prefix="/v1")
    app.include_router(accessories_routes.router, prefix="/v1")
    app.include_router(delivery_other_sales_routes.router, prefix="/v1")
    app.include_router(delivery_balances_routes.router, prefix="/v1")
    app.include_router(customer_balances_routes.router, prefix="/v1")
    app.include_router(customers_routes.router, prefix="/v1")
    app.include_router(sales_routes.router, prefix="/v1")
    app.include_router(day_sheet_routes.router, prefix="/v1")
    app.include_router(month_sheet_routes.router, prefix="/v1")
    app.include_router(expenses_routes.router, prefix="/v1")
    app.include_router(analytics_routes.router, prefix="/v1")
    app.include_router(audit_routes.router, prefix="/v1")
    app.include_router(banking_routes.router, prefix="/v1")
    app.include_router(transfers_routes.router, prefix="/v1")
    app.include_router(cheques_routes.router, prefix="/v1")
    app.include_router(cashier_box_routes.router, prefix="/v1")
    app.include_router(reports_routes.router, prefix="/v1")
    app.include_router(accounting_routes.router, prefix="/v1")
    app.include_router(alerts_routes.router, prefix="/v1")
    app.include_router(bank_matching_routes.router, prefix="/v1")
    app.include_router(money_movements_routes.router, prefix="/v1")
    app.include_router(jobs_routes.router, prefix="/v1")

    @app.get("/livez", tags=["health"])
    async def livez() -> dict[str, str]:
        """Liveness: the process is up."""
        return {"status": "ok"}

    @app.get("/metrics", tags=["health"], include_in_schema=False)
    async def metrics(request: Request) -> Response:
        """Prometheus metrics (request rate/latency/errors) for scraping.

        In production only with ``Authorization: Bearer <METRICS_TOKEN>`` (404 otherwise).
        """
        if settings.is_production:
            token = settings.metrics_token
            given = request.headers.get("authorization", "")
            if not token or not hmac.compare_digest(given, f"Bearer {token}"):
                raise HTTPException(status.HTTP_404_NOT_FOUND, detail="Not Found")
        return Response(metrics_mod.render_latest(), media_type=metrics_mod.CONTENT_TYPE_LATEST)

    @app.get("/readyz", tags=["health"])
    async def readyz() -> dict[str, str]:
        """Readiness: the process can reach its database. 503 if not."""
        try:
            async with engine.connect() as conn:
                await conn.scalar(text("SELECT 1"))
        except Exception as exc:  # noqa: BLE001 — surface any dependency failure as not-ready
            raise HTTPException(
                status.HTTP_503_SERVICE_UNAVAILABLE, detail="database unavailable"
            ) from exc
        return {"status": "ready"}

    @app.get("/", tags=["meta"])
    async def root() -> dict[str, str]:
        return {"name": settings.app_name, "status": "ok"}

    return app


app = create_app()

"""FastAPI application: quote storage + multi-currency CNY net-value trial."""

from __future__ import annotations

import os
from contextlib import asynccontextmanager

from fastapi import FastAPI, Query, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse

from .db import Database
from .daily_routes import router as daily_router
from .day_repository import DayReportRepository
from .day_selection import VerdictCache
from .models import ValidationFailure
from .repository import (
    ConcurrentCorrection,
    NoSuchQuote,
    NothingToRevert,
    QuoteRepository,
    TicketExists,
)
from .schemas import QuoteCorrection, QuoteCreate, TrialRequest
from .solver import TrialBlocked, run_trial


def _db_path() -> str | None:
    return os.environ.get("FX_DB_PATH")


def create_app(db_path: str | None = None) -> FastAPI:
    @asynccontextmanager
    async def lifespan(app: FastAPI):
        database = Database(db_path or _db_path())
        app.state.db = database
        app.state.repo = QuoteRepository(database)
        # Quote-day archives + content-keyed group verdict cache.
        app.state.day_repo = DayReportRepository(database)
        app.state.day_cache = VerdictCache()
        try:
            yield
        finally:
            database.close()

    app = FastAPI(
        title="Group FX Closing Trial",
        version="1.1.0",
        description=(
            "Stores per-month FX quotes by ticket number and computes the minimum "
            "and maximum CNY net value of a set of multi-currency balances. "
            "Additionally accepts whole per-day quote archives and selects the "
            "nearest usable quote day for month-end closing."
        ),
        lifespan=lifespan,
    )
    app.include_router(daily_router)

    # ------------------------------------------------------------------ #
    # Error mapping: one shape for every failure.
    # ------------------------------------------------------------------ #

    def error(
        status: int, code: str, message: str, **extra
    ) -> JSONResponse:
        body = {"error": {"code": code, "message": message, **extra}}
        return JSONResponse(status_code=status, content=body)

    @app.exception_handler(ValidationFailure)
    async def _validation_failure(_: Request, exc: ValidationFailure):
        return error(
            422, "invalid_input", str(exc), field=exc.field, reason=exc.reason
        )

    @app.exception_handler(RequestValidationError)
    async def _request_validation(_: Request, exc: RequestValidationError):
        details = []
        for e in exc.errors():
            loc = ".".join(
                str(p) for p in e.get("loc", ()) if p not in ("body", "query", "path")
            )
            message = str(e.get("msg", "invalid value"))
            for prefix in ("Value error, ", "Assertion failed, "):
                if message.startswith(prefix):
                    message = message[len(prefix):]
            if not loc:
                loc = "body"  # model-level error without a single field
            details.append({"field": loc, "message": message})
        return error(422, "invalid_input", "request validation failed", details=details)

    # ------------------------------------------------------------------ #
    # Quote endpoints
    # ------------------------------------------------------------------ #

    @app.post("/quotes", status_code=201)
    def create_quote(payload: QuoteCreate):
        from .models import Quote

        quote = Quote(
            month=payload.month,
            ticket_no=payload.ticket_no,
            base_ccy=payload.base_ccy,
            quote_ccy=payload.quote_ccy,
            rate_min=payload.rate_min,
            rate_max=payload.rate_max,
        )
        try:
            repo = app.state.repo
            repo.upsert_quote(quote, expect_new=True)
        except TicketExists as exc:
            return error(
                409,
                "ticket_exists",
                exc.reason,
                field=exc.field,
                month=quote.month,
                ticket_no=quote.ticket_no,
            )
        return {"quote": quote.as_dict()}

    @app.put("/quotes/{month}/{ticket_no}")
    def correct_quote(month: str, ticket_no: str, payload: QuoteCorrection):
        from .models import Quote, validate_month, validate_ticket

        validate_month(month)
        validate_ticket(ticket_no)
        quote = Quote(
            month=month,
            ticket_no=ticket_no,
            base_ccy=payload.base_ccy,
            quote_ccy=payload.quote_ccy,
            rate_min=payload.rate_min,
            rate_max=payload.rate_max,
        )
        expected = None
        if payload.expected is not None:
            expected = Quote(
                month=month,
                ticket_no=ticket_no,
                base_ccy=payload.expected.base_ccy,
                quote_ccy=payload.expected.quote_ccy,
                rate_min=payload.expected.rate_min,
                rate_max=payload.expected.rate_max,
            )
        repo = app.state.repo
        try:
            repo.upsert_quote(quote, expected_old=expected)
        except ConcurrentCorrection:
            current = repo.get_quote(month, ticket_no)
            return error(
                409,
                "concurrent_correction",
                "the stored quote changed since 'expected' was read; "
                "nothing was written and the old value stays in force",
                month=month,
                ticket_no=ticket_no,
                current=current.as_dict() if current else None,
            )
        stored = repo.get_quote(month, ticket_no)
        return {"quote": stored.as_dict() if stored else quote.as_dict()}

    @app.get("/quotes")
    def list_quotes(month: str = Query(..., examples=["2026-06"])):
        quotes = app.state.repo.list_quotes(month)
        return {"month": month, "quotes": [q.as_dict() for q in quotes]}

    @app.get("/quotes/{month}/{ticket_no}")
    def get_quote(month: str, ticket_no: str):
        quote = app.state.repo.get_quote(month, ticket_no)
        if quote is None:
            return error(
                404,
                "quote_not_found",
                f"no quote {month}/{ticket_no}",
                month=month,
                ticket_no=ticket_no,
            )
        return {"quote": quote.as_dict()}

    @app.post("/quotes/{month}/{ticket_no}/revert")
    def revert_quote(month: str, ticket_no: str):
        try:
            quote = app.state.repo.revert_quote(month, ticket_no)
        except (NoSuchQuote, NothingToRevert) as exc:
            return error(
                409,
                "nothing_to_revert" if isinstance(exc, NothingToRevert) else "quote_not_found",
                str(exc),
                month=month,
                ticket_no=ticket_no,
            )
        return {"quote": quote.as_dict(), "reverted": True}

    @app.get("/quotes/{month}/{ticket_no}/history")
    def quote_history(month: str, ticket_no: str):
        edits = app.state.repo.list_edits().get(f"{month}/{ticket_no}", [])
        return {"month": month, "ticket_no": ticket_no, "history": edits}

    # ------------------------------------------------------------------ #
    # Trial endpoint
    # ------------------------------------------------------------------ #

    @app.post("/trials")
    def create_trial(payload: TrialRequest):
        from .models import Balance

        repo = app.state.repo
        # Exactly one read of the month's stored quotes per trial; every group
        # in this trial therefore shares one consistent snapshot.
        quotes = repo.list_quotes(payload.month)
        balances = [
            Balance(ccy=b.currency, amount=b.amount) for b in payload.balances
        ]
        try:
            result = run_trial(payload.month, quotes, balances)
        except TrialBlocked as exc:
            # Groups that did solve are reported for diagnosis only; no net
            # value is returned because the trial as a whole is paused.
            return error(
                409,
                "trial_blocked",
                "trial paused: at least one balance group cannot be valued",
                reasons=[r.as_dict() for r in exc.reasons],
                solved_groups=[
                    {"id": g.group, "currencies": g.currencies}
                    for g in exc.solved
                ],
                quotes_read=len(quotes),
            )
        body = result.as_dict()
        body["quotes_read"] = len(quotes)
        return body

    @app.get("/health")
    def health():
        return {"status": "ok"}

    return app


app = create_app()

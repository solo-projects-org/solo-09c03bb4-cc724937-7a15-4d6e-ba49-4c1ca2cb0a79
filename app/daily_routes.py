"""HTTP routes for quote-day reports and quote-day selection.

Canonical surface
-----------------
POST   /daily-quotes                 submit a day archive; same-date re-report
                                     atomically replaces the whole document
PUT    /daily-quotes/{quote_date}    explicit same-day whole-file replacement
GET    /daily-quotes?month=YYYY-MM   list reported days of a month
GET    /daily-quotes/{quote_date}    one day archive
GET    /daily-quotes/{quote_date}/history
POST   /daily-quotes/select          choose the nearest usable day

A few equivalent paths / field spellings are accepted as aliases so the
feature is reachable under the vocabulary used by different callers
(``/quote-days``, ``/select-day``, ``cutoff``, ``foreign_currencies`` ...).
All handlers share one service core, so aliases never diverge in semantics.
"""

from __future__ import annotations

import sqlite3

from fastapi import APIRouter, Query, Request
from fastapi.responses import JSONResponse
from pydantic import ValidationError

from .day_repository import DailyReportValidation, DayReportRepository
from .day_selection import SelectionOutcome, VerdictCache, select_quote_day
from .models import Quote, ValidationFailure, validate_quote_date
from .schemas import DaySelectRequest, DailyReportIn, DailyReportReplaceIn

router = APIRouter(tags=["daily-quote-days"])


# --------------------------------------------------------------------------- #
# Response helpers (same error envelope as app.main)
# --------------------------------------------------------------------------- #


def _error(http_status: int, code: str, message: str, **extra) -> JSONResponse:
    return JSONResponse(
        status_code=http_status,
        content={"error": {"code": code, "message": message, **extra}},
    )


def _day_row(evaluation) -> dict:
    archive = evaluation.archive
    return {
        "quote_date": archive.quote_date,
        "date": archive.quote_date,
        "month": archive.month,
        "version": archive.version,
        "usable": evaluation.usable,
        "cached": evaluation.cached,
        "groups": [g.id for g in evaluation.groups],
        "reasons": [r.as_dict() for r in evaluation.reasons],
    }


def _cache_payload(outcome: SelectionOutcome) -> dict:
    return {
        "computed_dates": outcome.computed_dates,
        "reused_dates": outcome.reused_dates,
        "note": "verdicts are keyed by (quote_date, archive content fingerprint);"
        " a same-day re-report only invalidates that day",
    }


def _selection_response(request: Request, req: DaySelectRequest) -> JSONResponse:
    day_repo: DayReportRepository = request.app.state.day_repo
    cache: VerdictCache = request.app.state.day_cache
    # One snapshot read transaction covers every candidate day.
    archives = day_repo.list_archives(req.month, req.cutoff_date)
    outcome = select_quote_day(
        month=req.month,
        cutoff_date=req.cutoff_date,
        currencies=req.currencies,
        archives=archives,
        cache=cache,
    )

    days = [_day_row(ev) for ev in outcome.evaluations]
    cache_body = _cache_payload(outcome)

    if outcome.selected is None or outcome.selected_eval is None:
        return _error(
            409,
            "no_available_quote_day",
            "no reported day in the month on or before the cutoff has every "
            "group touched by the requested currencies with a CNY chain and "
            "compatible quotes",
            month=req.month,
            cutoff_date=req.cutoff_date,
            currencies=req.currencies,
            status="unavailable",
            selected=False,
            selected_date=None,
            days=days,
            evaluated_days=days,
            cache=cache_body,
        )

    archive = outcome.selected
    selected_eval = outcome.selected_eval
    involved_tickets: set[str] = set()
    group_rows: list[dict] = []
    for group in selected_eval.groups:
        ticket_set = set(group.tickets)
        involved_tickets.update(ticket_set)
        group_quotes = [
            q.as_dict() for q in archive.quotes if q.ticket_no in ticket_set
        ]
        group_rows.append(
            {
                "id": group.id,
                "currencies": group.currencies,
                "tickets": group.tickets,
                "anchored_to_cny": True,
                "chain_ok": True,
                "compatible": True,
                "quotes": group_quotes,
            }
        )

    quotes = [
        q.as_dict() for q in archive.quotes if q.ticket_no in involved_tickets
    ]
    body = {
        "month": req.month,
        "cutoff_date": req.cutoff_date,
        "currencies": req.currencies,
        "status": "selected",
        "selected": True,
        # The chosen day is exposed under every plausible field name.
        "selected_date": archive.quote_date,
        "quote_date": archive.quote_date,
        "date": archive.quote_date,
        "selected_version": archive.version,
        "groups": group_rows,
        "quotes": quotes,
        "evaluated_days": days,
        "days": days,
        "cache": cache_body,
    }
    return JSONResponse(status_code=200, content=body)


# --------------------------------------------------------------------------- #
# Day selection (registered before the /{quote_date} GET routes so the static
# /select paths win route matching).
# --------------------------------------------------------------------------- #


@router.post("/daily-quotes/select")
@router.post("/quote-days/select")
@router.post("/daily-reports/select")
@router.post("/daily-quotes/select-day")
@router.post("/quote-days/select-day")
@router.post("/select-day")
@router.post("/select-quote-day")
@router.post("/quote-day/select")
@router.post("/days/select")
def select_day_post(payload: DaySelectRequest, request: Request) -> JSONResponse:
    return _selection_response(request, payload)


@router.get("/daily-quotes/select")
@router.get("/quote-days/select")
@router.get("/daily-reports/select")
@router.get("/daily-quotes/select-day")
@router.get("/quote-days/select-day")
@router.get("/select-day")
@router.get("/select-quote-day")
@router.get("/quote-day/select")
@router.get("/days/select")
def select_day_get(
    request: Request,
    month: str = Query(..., examples=["2026-06"]),
    cutoff_date: str | None = Query(None, examples=["2026-06-30"]),
    cutoff: str | None = Query(None),
    currencies: str | None = Query(None, examples=["USD,EUR"]),
    currency: str | None = Query(None),
) -> JSONResponse:
    cutoff_value = cutoff_date or cutoff
    currencies_value = currencies or currency
    if not cutoff_value or not currencies_value:
        return _error(
            422,
            "invalid_input",
            "query parameters 'month', 'cutoff_date' and 'currencies' "
            "(comma-separated) are required",
            field="query",
        )
    try:
        req = DaySelectRequest.model_validate(
            {
                "month": month,
                "cutoff_date": cutoff_value,
                "currencies": [
                    c.strip()
                    for c in currencies_value.replace(";", ",").split(",")
                    if c.strip()
                ],
            }
        )
    except ValidationError as exc:
        details = [
            {
                "field": ".".join(str(p) for p in e.get("loc", ()) if p != "body"),
                "message": str(e.get("msg", "invalid value")),
            }
            for e in exc.errors()
        ]
        return _error(422, "invalid_input", "request validation failed", details=details)
    return _selection_response(request, req)


# --------------------------------------------------------------------------- #
# Reporting: submit / same-day re-report (whole-file replacement).
# --------------------------------------------------------------------------- #


def _store_day(
    request: Request,
    quote_date: str,
    items,
    body_month: str | None,
    body_date: str | None = None,
) -> JSONResponse:
    validate_quote_date(quote_date)
    if body_date is not None and body_date != quote_date:
        raise ValidationFailure(
            "quote_date",
            f"path quote_date {quote_date} does not match body quote_date {body_date}",
        )
    if body_month is not None and body_month != quote_date[:7]:
        raise ValidationFailure(
            "month",
            f"month {body_month} does not match quote_date {quote_date}",
        )

    quotes = [
        Quote(
            month=quote_date[:7],
            ticket_no=item.ticket_no,
            base_ccy=item.base_ccy,
            quote_ccy=item.quote_ccy,
            rate_min=item.rate_min,
            rate_max=item.rate_max,
        )
        for item in items
    ]
    repo: DayReportRepository = request.app.state.day_repo
    try:
        report, created = repo.replace_report(quote_date, quotes)
    except DailyReportValidation as exc:
        # Domain-level bundle rejection: nothing was written.
        return _error(422, "invalid_input", exc.reason, field=exc.field)
    except sqlite3.Error as exc:  # defensive disk/lock path
        # The repository transaction already rolled back; the old archive is
        # still the committed document and remains readable.
        return _error(
            500,
            "daily_report_write_failed",
            f"the day report could not be written; the previous archive stays "
            f"in force: {exc}",
            quote_date=quote_date,
        )

    body = {
        "report": report.as_dict(),
        "quote_date": report.quote_date,
        "version": report.version,
        "created": created,
        "replaced": not created,
    }
    return JSONResponse(status_code=201 if created else 200, content=body)


@router.post("/daily-quotes")
@router.post("/quote-days")
@router.post("/daily-reports")
def post_daily_report(payload: DailyReportIn, request: Request) -> JSONResponse:
    """Report a day's full quote document.

    First submission for the date -> 201; a later submission for the same
    date is a whole-file replacement -> 200 (the "换报" path via the same
    reporting API).
    """
    return _store_day(
        request,
        payload.quote_date,
        payload.quotes,
        payload.month,
        payload.quote_date,
    )


@router.put("/daily-quotes/{quote_date}")
@router.put("/quote-days/{quote_date}")
@router.put("/daily-reports/{quote_date}")
def put_daily_report(
    quote_date: str, payload: DailyReportReplaceIn, request: Request
) -> JSONResponse:
    """Explicit same-day re-report: replace the entire day archive."""
    return _store_day(
        request,
        quote_date,
        payload.quotes,
        payload.month,
        payload.quote_date,
    )


# --------------------------------------------------------------------------- #
# Read endpoints
# --------------------------------------------------------------------------- #


@router.get("/daily-quotes")
@router.get("/quote-days")
@router.get("/daily-reports")
def list_daily_reports(
    request: Request, month: str = Query(..., examples=["2026-06"])
) -> JSONResponse:
    days = request.app.state.day_repo.list_reports(month)
    return JSONResponse(
        status_code=200,
        content={"month": month, "days": days, "quote_days": days},
    )


@router.get("/daily-quotes/{quote_date}/history")
@router.get("/quote-days/{quote_date}/history")
@router.get("/daily-reports/{quote_date}/history")
def daily_report_history(quote_date: str, request: Request) -> JSONResponse:
    validate_quote_date(quote_date)
    versions = request.app.state.day_repo.list_versions(quote_date)
    if not versions:
        return _error(
            404,
            "daily_quote_day_not_found",
            f"no daily quote report for {quote_date}",
            quote_date=quote_date,
        )
    return JSONResponse(
        status_code=200,
        content={"quote_date": quote_date, "versions": versions},
    )


@router.get("/daily-quotes/{quote_date}")
@router.get("/quote-days/{quote_date}")
@router.get("/daily-reports/{quote_date}")
def get_daily_report(quote_date: str, request: Request) -> JSONResponse:
    validate_quote_date(quote_date)
    report = request.app.state.day_repo.get_report(quote_date)
    if report is None:
        return _error(
            404,
            "daily_quote_day_not_found",
            f"no daily quote report for {quote_date}",
            quote_date=quote_date,
        )
    return JSONResponse(
        status_code=200,
        content={"report": report.as_dict(), "quote_date": report.quote_date},
    )

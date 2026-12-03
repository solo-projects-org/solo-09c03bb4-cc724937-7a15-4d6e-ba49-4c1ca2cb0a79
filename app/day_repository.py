"""Persistence for quote-day archives (按报价日的整份报价档).

A day archive is the complete, replacement-unit document for one
``quote_date``: every ticket reported for that day.  Re-reporting the same
date replaces the *whole* archive.  The replacement is a single
``BEGIN IMMEDIATE`` transaction (insert the new version audit row, delete
the old rows, insert the new rows, bump the version); any validation or
write failure rolls the transaction back, so the previously committed
archive stays in force and is what readers see.

Reads used by the day-selection API go through one deferred read
transaction per request, so all candidate days are viewed at one committed
snapshot even while re-reports are landing concurrently.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from decimal import Decimal

from .db import Database
from .models import (
    Quote,
    decimal_str,
    month_of_quote_date,
    validate_month,
    validate_quote_date,
)


class DailyReportValidation(ValueError):
    """A day report fails domain-level bundle validation (HTTP 422)."""

    def __init__(self, field: str, reason: str):
        self.field = field
        self.reason = reason
        super().__init__(f"{field}: {reason}")


@dataclass(frozen=True)
class DayArchive:
    """One committed day file as seen by a selection scan."""

    quote_date: str
    month: str
    version: int
    quotes: list[Quote] = field(default_factory=list)


@dataclass(frozen=True)
class DayReport:
    quote_date: str
    month: str
    version: int
    ticket_count: int
    created_at: str | None
    updated_at: str | None
    quotes: list[Quote] = field(default_factory=list)

    def summary(self) -> dict:
        return {
            "quote_date": self.quote_date,
            "date": self.quote_date,
            "month": self.month,
            "version": self.version,
            "ticket_count": self.ticket_count,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
        }

    def as_dict(self) -> dict:
        return {**self.summary(), "quotes": [q.as_dict() for q in self.quotes]}


def row_to_daily_quote(row) -> Quote:
    keys = row.keys()
    month = row["month"] if "month" in keys else month_of_quote_date(row["quote_date"])
    return Quote(
        month=month,
        ticket_no=row["ticket_no"],
        base_ccy=row["base_ccy"],
        quote_ccy=row["quote_ccy"],
        rate_min=Decimal(row["rate_min"]),
        rate_max=Decimal(row["rate_max"]),
    )


class DayReportRepository:
    def __init__(self, database: Database):
        self.db = database

    # ------------------------------------------------------------------ #
    # Write: whole-document replacement, atomic and audited.
    # ------------------------------------------------------------------ #

    def replace_report(
        self, quote_date: str, quotes: list[Quote]
    ) -> tuple[DayReport, bool]:
        """Insert the first archive for a day or replace its whole content.

        Returns ``(report, created)``.  Raises ``DailyReportValidation`` for
        an invalid bundle and lets ``sqlite3.Error`` propagate after the
        transaction has rolled back; in both cases the old archive survives.
        """
        validate_quote_date(quote_date)
        if not quotes:
            raise DailyReportValidation("quotes", "a day report must contain at least one quote")
        tickets = [q.ticket_no for q in quotes]
        if len(set(tickets)) != len(tickets):
            dup = sorted({t for t in tickets if tickets.count(t) > 1})
            raise DailyReportValidation(
                "quotes",
                "duplicate ticket_no within one day report: " + ", ".join(dup),
            )
        month = month_of_quote_date(quote_date)
        for q in quotes:
            if q.month != month:
                raise DailyReportValidation(
                    "quote_date",
                    f"quote month {q.month} does not match quote_date {quote_date}",
                )

        payload = json.dumps(
            [q.as_dict() for q in sorted(quotes, key=lambda q: q.ticket_no)],
            ensure_ascii=False,
            separators=(",", ":"),
        )

        with self.db.transaction() as c:
            existing = c.execute(
                "SELECT version FROM daily_quote_reports WHERE quote_date = ?",
                (quote_date,),
            ).fetchone()
            created = existing is None
            version = 1 if created else int(existing["version"]) + 1

            if created:
                c.execute(
                    "INSERT INTO daily_quote_reports"
                    " (quote_date, month, ticket_count, version)"
                    " VALUES (?, ?, ?, 1)",
                    (quote_date, month, len(quotes)),
                )
            else:
                c.execute(
                    "UPDATE daily_quote_reports SET month = ?,"
                    " ticket_count = ?, version = ?,"
                    " updated_at = strftime('%Y-%m-%dT%H:%M:%fZ','now')"
                    " WHERE quote_date = ?",
                    (month, len(quotes), version, quote_date),
                )

            # Audit trail: the exact submitted whole document of this version.
            c.execute(
                "INSERT INTO daily_report_versions"
                " (quote_date, version, ticket_count, payload_json)"
                " VALUES (?, ?, ?, ?)",
                (quote_date, version, len(quotes), payload),
            )

            # Whole-file replacement: drop the previous document's rows and
            # insert the new one.  Together with the statements above this is
            # one transaction, so a failure leaves the old archive untouched.
            c.execute("DELETE FROM daily_quotes WHERE quote_date = ?", (quote_date,))
            for position, q in enumerate(quotes):
                c.execute(
                    "INSERT INTO daily_quotes"
                    " (quote_date, position, ticket_no, base_ccy, quote_ccy,"
                    "  rate_min, rate_max)"
                    " VALUES (?, ?, ?, ?, ?, ?, ?)",
                    (
                        quote_date,
                        position,
                        q.ticket_no,
                        q.base_ccy,
                        q.quote_ccy,
                        decimal_str(q.rate_min),
                        decimal_str(q.rate_max),
                    ),
                )

        report = self.get_report(quote_date)
        assert report is not None  # the transaction just committed it
        return report, created

    # ------------------------------------------------------------------ #
    # Reads
    # ------------------------------------------------------------------ #

    def get_report(self, quote_date: str) -> DayReport | None:
        validate_quote_date(quote_date)
        row = self.db.conn().execute(
            "SELECT quote_date, month, version, ticket_count, created_at, updated_at"
            " FROM daily_quote_reports WHERE quote_date = ?",
            (quote_date,),
        ).fetchone()
        if row is None:
            return None
        qrows = self.db.conn().execute(
            "SELECT quote_date, ticket_no, base_ccy, quote_ccy, rate_min, rate_max"
            " FROM daily_quotes WHERE quote_date = ?"
            " ORDER BY position, ticket_no",
            (quote_date,),
        ).fetchall()
        return DayReport(
            quote_date=row["quote_date"],
            month=row["month"],
            version=int(row["version"]),
            ticket_count=int(row["ticket_count"]),
            created_at=row["created_at"],
            updated_at=row["updated_at"],
            quotes=[row_to_daily_quote(r) for r in qrows],
        )

    def list_reports(self, month: str) -> list[dict]:
        """All reported days of a month, newest first (summary rows)."""
        validate_month(month)
        rows = self.db.conn().execute(
            "SELECT quote_date, month, version, ticket_count, created_at, updated_at"
            " FROM daily_quote_reports WHERE month = ?"
            " ORDER BY quote_date DESC",
            (month,),
        ).fetchall()
        return [
            {
                "quote_date": r["quote_date"],
                "date": r["quote_date"],
                "month": r["month"],
                "version": int(r["version"]),
                "ticket_count": int(r["ticket_count"]),
                "created_at": r["created_at"],
                "updated_at": r["updated_at"],
            }
            for r in rows
        ]

    def list_archives(self, month: str, cutoff_date: str) -> list[DayArchive]:
        """All candidate day archives (month and ``quote_date <= cutoff``),
        newest date first, read inside ONE snapshot transaction."""
        validate_month(month)
        validate_quote_date(cutoff_date, "cutoff_date")
        with self.db.read_transaction() as c:
            rows = c.execute(
                "SELECT r.quote_date AS quote_date, r.month AS month,"
                " r.version AS version,"
                " q.ticket_no AS ticket_no, q.base_ccy AS base_ccy,"
                " q.quote_ccy AS quote_ccy, q.rate_min AS rate_min,"
                " q.rate_max AS rate_max"
                " FROM daily_quote_reports r"
                " LEFT JOIN daily_quotes q ON q.quote_date = r.quote_date"
                " WHERE r.month = ? AND r.quote_date <= ?"
                " ORDER BY r.quote_date DESC, q.position ASC, q.ticket_no ASC",
                (month, cutoff_date),
            ).fetchall()

        grouped: dict[str, DayArchive] = {}
        order: list[str] = []
        for r in rows:
            date = r["quote_date"]
            if date not in grouped:
                grouped[date] = DayArchive(
                    quote_date=date,
                    month=r["month"],
                    version=int(r["version"]),
                    quotes=[],
                )
                order.append(date)
            if r["ticket_no"] is not None:
                grouped[date].quotes.append(
                    Quote(
                        month=r["month"],
                        ticket_no=r["ticket_no"],
                        base_ccy=r["base_ccy"],
                        quote_ccy=r["quote_ccy"],
                        rate_min=Decimal(r["rate_min"]),
                        rate_max=Decimal(r["rate_max"]),
                    )
                )
        return [grouped[d] for d in order]

    def list_versions(self, quote_date: str) -> list[dict]:
        """Audit history of whole-day documents, oldest version first."""
        validate_quote_date(quote_date)
        rows = self.db.conn().execute(
            "SELECT version, ticket_count, payload_json, submitted_at"
            " FROM daily_report_versions WHERE quote_date = ?"
            " ORDER BY version ASC",
            (quote_date,),
        ).fetchall()
        out = []
        for r in rows:
            try:
                payload = json.loads(r["payload_json"])
            except (json.JSONDecodeError, TypeError):  # pragma: no cover
                payload = None
            out.append(
                {
                    "version": int(r["version"]),
                    "ticket_count": int(r["ticket_count"]),
                    "submitted_at": r["submitted_at"],
                    "quotes": payload,
                }
            )
        return out

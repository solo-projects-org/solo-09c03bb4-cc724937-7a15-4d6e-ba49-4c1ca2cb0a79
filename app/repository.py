"""Persistence operations for quotes."""

from __future__ import annotations

from decimal import Decimal

from .db import Database
from .models import Quote, ValidationFailure, validate_month, validate_ticket, decimal_str


def row_to_quote(row) -> Quote:
    return Quote(
        month=row["month"],
        ticket_no=row["ticket_no"],
        base_ccy=row["base_ccy"],
        quote_ccy=row["quote_ccy"],
        rate_min=Decimal(row["rate_min"]),
        rate_max=Decimal(row["rate_max"]),
    )


class QuoteRepository:
    def __init__(self, database: Database):
        self.db = database

    def list_quotes(self, month: str) -> list[Quote]:
        """One statement -> one consistent snapshot of the month's quotes."""
        validate_month(month)
        rows = self.db.conn().execute(
            "SELECT month, ticket_no, base_ccy, quote_ccy, rate_min, rate_max"
            " FROM quotes WHERE month = ? ORDER BY ticket_no",
            (month,),
        ).fetchall()
        return [row_to_quote(r) for r in rows]

    def get_quote(self, month: str, ticket_no: str) -> Quote | None:
        validate_month(month)
        validate_ticket(ticket_no)
        row = self.db.conn().execute(
            "SELECT month, ticket_no, base_ccy, quote_ccy, rate_min, rate_max"
            " FROM quotes WHERE month = ? AND ticket_no = ?",
            (month, ticket_no),
        ).fetchone()
        return row_to_quote(row) if row else None

    def upsert_quote(
        self, quote: Quote, *, expect_new: bool = False, expected_old: Quote | None = None
    ) -> Quote:
        """Insert a quote, or correct an existing (month, ticket_no) atomically.

        expect_new=True  -> TicketExists if the ticket already exists (POST).
        expected_old     -> optimistic check; a concurrent correction makes the
                            conditional UPDATE match nothing and raises.
        """
        validate_month(quote.month)
        validate_ticket(quote.ticket_no)
        with self.db.transaction() as c:
            existing = c.execute(
                "SELECT month, ticket_no, base_ccy, quote_ccy, rate_min, rate_max, revision"
                " FROM quotes WHERE month = ? AND ticket_no = ?",
                (quote.month, quote.ticket_no),
            ).fetchone()
            if expect_new and existing is not None:
                raise TicketExists(quote.month, quote.ticket_no)
            if existing is None:
                c.execute(
                    "INSERT INTO quotes (month, ticket_no, base_ccy, quote_ccy, rate_min, rate_max)"
                    " VALUES (?, ?, ?, ?, ?, ?)",
                    (
                        quote.month,
                        quote.ticket_no,
                        quote.base_ccy,
                        quote.quote_ccy,
                        decimal_str(quote.rate_min),
                        decimal_str(quote.rate_max),
                    ),
                )
                return quote

            old = row_to_quote(existing)
            if expected_old is not None and old != expected_old:
                raise ConcurrentCorrection(quote.month, quote.ticket_no)
            # Record the value being replaced so it can be reverted to.
            c.execute(
                "INSERT INTO quote_history"
                " (month, ticket_no, base_ccy, quote_ccy, rate_min, rate_max, revision)"
                " VALUES (?, ?, ?, ?, ?, ?, ?)",
                (
                    old.month,
                    old.ticket_no,
                    old.base_ccy,
                    old.quote_ccy,
                    decimal_str(old.rate_min),
                    decimal_str(old.rate_max),
                    existing["revision"],
                ),
            )
            updated = c.execute(
                "UPDATE quotes SET base_ccy = ?, quote_ccy = ?, rate_min = ?, rate_max = ?,"
                " revision = revision + 1,"
                " updated_at = strftime('%Y-%m-%dT%H:%M:%fZ','now')"
                " WHERE month = ? AND ticket_no = ? AND revision = ?",
                (
                    quote.base_ccy,
                    quote.quote_ccy,
                    decimal_str(quote.rate_min),
                    decimal_str(quote.rate_max),
                    quote.month,
                    quote.ticket_no,
                    existing["revision"],
                ),
            )
            if updated.rowcount != 1:
                raise ConcurrentCorrection(quote.month, quote.ticket_no)
            return quote


    def revert_quote(self, month: str, ticket_no: str) -> Quote:
        """Revert a quote to the newest value that has not been reverted to yet.

        This is the "退回" path: the latest correction is abandoned and the
        previous stored value comes back into force.  Repeated reverts keep
        walking backwards through the correction history (they do not toggle),
        and every revert is recorded, so the audit trail stays linear.
        """
        validate_month(month)
        validate_ticket(ticket_no)
        with self.db.transaction() as c:
            current = c.execute(
                "SELECT base_ccy, quote_ccy, rate_min, rate_max, revision"
                " FROM quotes WHERE month = ? AND ticket_no = ?",
                (month, ticket_no),
            ).fetchone()
            if current is None:
                raise NoSuchQuote(month, ticket_no)
            previous = c.execute(
                "SELECT id, base_ccy, quote_ccy, rate_min, rate_max"
                " FROM quote_history WHERE month = ? AND ticket_no = ?"
                " AND restorable = 1"
                " ORDER BY revision DESC, id DESC LIMIT 1",
                (month, ticket_no),
            ).fetchone()
            if previous is None:
                raise NothingToRevert(month, ticket_no)

            # Freeze the value being abandoned into history (not restorable,
            # otherwise the next revert would bounce straight back to it) and
            # mark the restored snapshot as consumed.
            c.execute(
                "INSERT INTO quote_history"
                " (month, ticket_no, base_ccy, quote_ccy, rate_min, rate_max,"
                "  revision, restorable)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, 0)",
                (
                    month,
                    ticket_no,
                    current["base_ccy"],
                    current["quote_ccy"],
                    current["rate_min"],
                    current["rate_max"],
                    current["revision"],
                ),
            )
            c.execute("UPDATE quote_history SET restorable = 0 WHERE id = ?", (previous["id"],))
            c.execute(
                "UPDATE quotes SET base_ccy = ?, quote_ccy = ?, rate_min = ?, rate_max = ?,"
                " revision = revision + 1,"
                " updated_at = strftime('%Y-%m-%dT%H:%M:%fZ','now')"
                " WHERE month = ? AND ticket_no = ? AND revision = ?",
                (
                    previous["base_ccy"],
                    previous["quote_ccy"],
                    previous["rate_min"],
                    previous["rate_max"],
                    month,
                    ticket_no,
                    current["revision"],
                ),
            )
            return row_to_quote(
                {
                    "month": month,
                    "ticket_no": ticket_no,
                    **{
                        k: previous[k]
                        for k in ("base_ccy", "quote_ccy", "rate_min", "rate_max")
                    },
                }
            )

    def list_edits(self) -> dict[str, list[dict]]:
        """History per (month, ticket), oldest first (for audit)."""
        rows = self.db.conn().execute(
            "SELECT month, ticket_no, base_ccy, quote_ccy, rate_min, rate_max,"
            " revision, replaced_at FROM quote_history"
            " ORDER BY month, ticket_no, revision"
        ).fetchall()
        out: dict[str, list[dict]] = {}
        for r in rows:
            out.setdefault(f"{r['month']}/{r['ticket_no']}", []).append(
                {
                    "revision": r["revision"],
                    "base_ccy": r["base_ccy"],
                    "quote_ccy": r["quote_ccy"],
                    "rate_min": r["rate_min"],
                    "rate_max": r["rate_max"],
                    "replaced_at": r["replaced_at"],
                }
            )
        return out


class NoSuchQuote(LookupError):
    def __init__(self, month: str, ticket_no: str):
        super().__init__(f"no quote {month}/{ticket_no} to revert")


class NothingToRevert(LookupError):
    def __init__(self, month: str, ticket_no: str):
        super().__init__(
            f"quote {month}/{ticket_no} has no earlier value left to revert to"
        )


class TicketExists(ValidationFailure):
    def __init__(self, month: str, ticket_no: str):
        super().__init__(
            "ticket_no",
            f"a quote for {month} / {ticket_no} already exists; use PUT to correct",
        )


class ConcurrentCorrection(RuntimeError):
    def __init__(self, month: str, ticket_no: str):
        super().__init__(
            f"quote {month}/{ticket_no} was corrected concurrently; retry with the current value"
        )

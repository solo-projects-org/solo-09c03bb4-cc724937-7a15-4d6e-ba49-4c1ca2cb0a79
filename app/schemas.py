"""Pydantic request/response schemas.

Validation is deliberately explicit (rather than relying on pydantic's
defaults) so the same rules are reused by the solver tests and every error
carries a machine-readable field + reason.
"""

from __future__ import annotations

from decimal import Decimal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from .models import (
    ValidationFailure,
    parse_decimal,
    parse_quote_rates,
    validate_ccy,
    validate_month,
    validate_quote_date,
    validate_ticket,
)


class QuoteFields(BaseModel):
    model_config = ConfigDict(extra="forbid")

    base_ccy: str = Field(..., examples=["USD"])
    quote_ccy: str = Field(..., examples=["CNY"])
    rate_min: Decimal = Field(
        ..., examples=["6.90"], description="Minimum quote_ccy per unit base_ccy"
    )
    rate_max: Decimal = Field(
        ..., examples=["7.10"], description="Maximum quote_ccy per unit base_ccy"
    )

    @field_validator("base_ccy")
    @classmethod
    def _base(cls, v: str) -> str:
        return validate_ccy(v, "base_ccy")

    @field_validator("quote_ccy")
    @classmethod
    def _quote(cls, v: str) -> str:
        return validate_ccy(v, "quote_ccy")

    @field_validator("rate_min", "rate_max", mode="before")
    @classmethod
    def _rate(cls, v: object, info) -> Decimal:
        return parse_decimal(v, info.field_name)

    @field_validator("rate_max")
    @classmethod
    def _interval(cls, v: Decimal, info) -> Decimal:
        lo = info.data.get("rate_min")
        if lo is not None:
            try:
                parse_quote_rates(lo, v)
            except ValidationFailure as exc:
                raise ValueError(exc.reason) from None
        return v


class QuoteCreate(QuoteFields):
    month: str = Field(..., examples=["2026-06"])
    ticket_no: str = Field(..., examples=["Q-1001"])

    @field_validator("month")
    @classmethod
    def _month(cls, v: str) -> str:
        return validate_month(v)

    @field_validator("ticket_no")
    @classmethod
    def _ticket(cls, v: str) -> str:
        return validate_ticket(v)


class QuoteCorrection(QuoteFields):
    """PUT body.  The (month, ticket_no) identity comes from the path; when
    ``expected`` is supplied it is an optimistic concurrency check."""

    expected: "ExpectedQuote | None" = Field(default=None)


class ExpectedQuote(QuoteFields):
    pass


class BalanceIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    currency: str = Field(..., examples=["USD"])
    amount: Decimal = Field(..., examples=["1000000"])

    @field_validator("currency")
    @classmethod
    def _ccy(cls, v: str) -> str:
        return validate_ccy(v, "currency")

    @field_validator("amount", mode="before")
    @classmethod
    def _amount(cls, v: object) -> Decimal:
        return parse_decimal(v, "amount")


class TrialRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    month: str = Field(..., examples=["2026-06"])
    balances: list[BalanceIn] = Field(..., min_length=1)

    @field_validator("month")
    @classmethod
    def _month(cls, v: str) -> str:
        return validate_month(v)


# --------------------------------------------------------------------------- #
# Quote-day reports (按报价日报送的整份日档) and quote-day selection.
# The per-ticket item reuses the exact original fields: ticket_no,
# base_ccy, quote_ccy, rate_min, rate_max.
# --------------------------------------------------------------------------- #


class DailyQuoteItem(QuoteFields):
    """One ticket inside a day archive -- same fields/rules as POST /quotes."""

    ticket_no: str = Field(..., examples=["Q-USD-20260630-01"])

    @field_validator("ticket_no")
    @classmethod
    def _ticket(cls, v: str) -> str:
        return validate_ticket(v)


def _normalize_report_keys(data: object) -> object:
    """Accept the common alternative spellings of the day identity / bundle."""
    if not isinstance(data, dict):
        return data
    out = dict(data)
    for alias in ("date", "report_date", "day", "quote_day"):
        if "quote_date" not in out and alias in out:
            out["quote_date"] = out.pop(alias)
        else:
            out.pop(alias, None)
    for alias in ("items", "quote_list", "quote_items", "quotes_list"):
        if "quotes" not in out and alias in out:
            out["quotes"] = out.pop(alias)
        else:
            out.pop(alias, None)
    return out


def _check_day_bundle(quotes: list[DailyQuoteItem]) -> None:
    """Whole-document rules that must hold before the atomic replace."""
    tickets = [q.ticket_no for q in quotes]
    duplicates = sorted({t for t in tickets if tickets.count(t) > 1})
    if duplicates:
        raise ValueError(
            "duplicate ticket_no within one day report (the whole document must "
            f"be unique per ticket): {', '.join(duplicates)}"
        )


class DailyReportIn(BaseModel):
    """POST /daily-quotes: submit (or, on the same date, fully replace) a day."""

    model_config = ConfigDict(extra="forbid")

    quote_date: str = Field(..., examples=["2026-06-30"])
    month: str | None = Field(default=None, examples=["2026-06"])
    quotes: list[DailyQuoteItem] = Field(..., min_length=1)

    @model_validator(mode="before")
    @classmethod
    def _aliases(cls, data: object) -> object:
        return _normalize_report_keys(data)

    @field_validator("quote_date")
    @classmethod
    def _date(cls, v: str) -> str:
        return validate_quote_date(v)

    @field_validator("month")
    @classmethod
    def _month(cls, v: str | None) -> str | None:
        return validate_month(v) if v is not None else v

    @model_validator(mode="after")
    def _bundle(self) -> "DailyReportIn":
        _check_day_bundle(self.quotes)
        return self


class DailyReportReplaceIn(BaseModel):
    """PUT /daily-quotes/{quote_date}: explicit same-day whole-file replacement.

    The date comes from the path; an optional body ``quote_date`` must match.
    """

    model_config = ConfigDict(extra="forbid")

    quote_date: str | None = Field(default=None)
    month: str | None = Field(default=None)
    quotes: list[DailyQuoteItem] = Field(..., min_length=1)

    @model_validator(mode="before")
    @classmethod
    def _aliases(cls, data: object) -> object:
        return _normalize_report_keys(data)

    @field_validator("quote_date")
    @classmethod
    def _date(cls, v: str | None) -> str | None:
        return validate_quote_date(v) if v is not None else v

    @field_validator("month")
    @classmethod
    def _month(cls, v: str | None) -> str | None:
        return validate_month(v) if v is not None else v

    @model_validator(mode="after")
    def _bundle(self) -> "DailyReportReplaceIn":
        # Path/body date consistency and month matching are enforced by the
        # route so the error carries the addressing field.
        _check_day_bundle(self.quotes)
        return self


class DaySelectRequest(BaseModel):
    """POST /quote-days/select: month + cutoff + foreign currencies to convert."""

    model_config = ConfigDict(extra="forbid")

    month: str = Field(..., examples=["2026-06"])
    cutoff_date: str = Field(..., examples=["2026-06-30"])
    currencies: list[str] = Field(..., min_length=1, examples=[["USD", "EUR"]])

    @model_validator(mode="before")
    @classmethod
    def _aliases(cls, data: object) -> object:
        if not isinstance(data, dict):
            return data
        out = dict(data)
        for alias in ("cutoff", "as_of_date", "as_of", "end_date", "date"):
            if "cutoff_date" not in out and alias in out:
                out["cutoff_date"] = out.pop(alias)
            else:
                out.pop(alias, None)
        for alias in ("foreign_currencies", "ccys", "currency_list", "currency"):
            if "currencies" not in out and alias in out:
                value = out.pop(alias)
                if isinstance(value, str):
                    value = [c.strip() for c in value.replace(";", ",").split(",") if c.strip()]
                out["currencies"] = value
            else:
                out.pop(alias, None)
        # A bare comma-separated string under the canonical key is accepted too.
        if isinstance(out.get("currencies"), str):
            out["currencies"] = [
                c.strip() for c in out["currencies"].replace(";", ",").split(",") if c.strip()
            ]
        return out

    @field_validator("month")
    @classmethod
    def _month(cls, v: str) -> str:
        return validate_month(v)

    @field_validator("cutoff_date")
    @classmethod
    def _cutoff(cls, v: str) -> str:
        return validate_quote_date(v, "cutoff_date")

    @field_validator("currencies", mode="after")
    @classmethod
    def _currencies(cls, v: list[str]) -> list[str]:
        seen: list[str] = []
        for raw in v:
            ccy = validate_ccy(raw, "currencies")
            if ccy not in seen:
                seen.append(ccy)
        if not seen:
            raise ValueError("currencies must contain at least one currency")
        return seen


QuoteCorrection.model_rebuild()

"""Domain types and input validation for FX quotes and balance trials."""

from __future__ import annotations

import datetime as _dt
import re
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation

CNY = "CNY"

MONTH_RE = re.compile(r"^\d{4}-(0[1-9]|1[0-2])$")
DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
CCY_RE = re.compile(r"^[A-Z]{3,8}$")
TICKET_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/-]{0,63}$")


class ValidationFailure(ValueError):
    """A single, addressable input error (turned into HTTP 422 by the API)."""

    def __init__(self, field: str, reason: str):
        self.field = field
        self.reason = reason
        super().__init__(f"{field}: {reason}")


def validate_month(value: str) -> str:
    if not isinstance(value, str) or not MONTH_RE.match(value):
        raise ValidationFailure("month", "must match YYYY-MM")
    return value


def validate_quote_date(value: str, field: str = "quote_date") -> str:
    """A real calendar day in YYYY-MM-DD (rejects 2026-02-31 etc.)."""
    if not isinstance(value, str) or not DATE_RE.match(value):
        raise ValidationFailure(field, "must match YYYY-MM-DD")
    try:
        _dt.date.fromisoformat(value)
    except ValueError:
        raise ValidationFailure(field, "must be a real calendar date") from None
    return value


def month_of_quote_date(quote_date: str) -> str:
    """The closing month (YYYY-MM) a quote day belongs to."""
    return quote_date[:7]


def validate_ticket(value: str) -> str:
    if not isinstance(value, str) or not TICKET_RE.match(value.strip()):
        raise ValidationFailure(
            "ticket_no", "must be 1-64 chars of letters, digits, '.', '_', '/' or '-'"
        )
    return value.strip()


def validate_ccy(value: str, field: str) -> str:
    if not isinstance(value, str):
        raise ValidationFailure(field, "must be a string")
    v = value.strip().upper()
    if not CCY_RE.match(v):
        raise ValidationFailure(field, "must be 3-8 letters")
    return v


def parse_decimal(value: object, field: str, *, positive: bool = False) -> Decimal:
    """Parse a finite decimal from JSON string/number without binary-float drift."""
    if isinstance(value, bool) or not isinstance(value, (str, int, float, Decimal)):
        raise ValidationFailure(field, "must be a decimal number")
    try:
        if isinstance(value, float):
            # repr() keeps the decimal the client wrote (0.1 -> "0.1"), not 0.1000000000000000055
            d = Decimal(repr(value))
        else:
            d = Decimal(str(value))
    except (InvalidOperation, ValueError):
        raise ValidationFailure(field, "must be a decimal number") from None
    if not d.is_finite():
        raise ValidationFailure(field, "must be a finite number")
    if positive and d <= 0:
        raise ValidationFailure(field, "must be greater than 0")
    return d


def parse_quote_rates(
    rate_min: Decimal, rate_max: Decimal
) -> tuple[Decimal, Decimal]:
    if rate_min <= 0:
        raise ValidationFailure("rate_min", "must be greater than 0")
    if rate_max <= 0:
        raise ValidationFailure("rate_max", "must be greater than 0")
    if rate_min > rate_max:
        raise ValidationFailure("rate_max", "must be >= rate_min (closed interval)")
    return rate_min, rate_max


def decimal_str(value: Decimal) -> str:
    """Plain decimal string (no exponent), used for every value returned by the API."""
    d = Decimal(value)
    if d == 0:
        return "0"
    if d == d.to_integral_value():
        return f"{d:.0f}"
    return format(d.normalize(), "f")


@dataclass(frozen=True)
class Quote:
    """A ticket: one unit of `base_ccy` buys between `rate_min` and `rate_max`
    units of `quote_ccy` (a positive closed interval)."""

    month: str
    ticket_no: str
    base_ccy: str
    quote_ccy: str
    rate_min: Decimal
    rate_max: Decimal

    def as_dict(self) -> dict:
        return {
            "month": self.month,
            "ticket_no": self.ticket_no,
            "base_ccy": self.base_ccy,
            "quote_ccy": self.quote_ccy,
            "rate_min": decimal_str(self.rate_min),
            "rate_max": decimal_str(self.rate_max),
        }


@dataclass(frozen=True)
class Balance:
    ccy: str
    amount: Decimal

    @property
    def is_zero(self) -> bool:
        return self.amount == 0

"""Pydantic request/response schemas.

Validation is deliberately explicit (rather than relying on pydantic's
defaults) so the same rules are reused by the solver tests and every error
carries a machine-readable field + reason.
"""

from __future__ import annotations

from decimal import Decimal

from pydantic import BaseModel, ConfigDict, Field, field_validator

from .models import (
    ValidationFailure,
    parse_decimal,
    parse_quote_rates,
    validate_ccy,
    validate_month,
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


QuoteCorrection.model_rebuild()

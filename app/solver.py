"""FX grouping, consistency checks and min/max CNY net-value solve.

Model
-----
Every quote says: 1 unit of ``base_ccy`` can be exchanged for between
``rate_min`` and ``rate_max`` units of ``quote_ccy`` (a positive closed
interval).

Let ``v[c]`` be the CNY value of one unit of currency ``c``, with
``v[CNY] = 1``.  A quote base->quote means ``v[base] / v[quote]`` lies in
``[rate_min, rate_max]``, which is two *linear* inequalities in ``v``.  The
CNY net value of the trial's balances is ``sum(amount[c] * v[c])`` -- also
linear.  Minimum and maximum are therefore linear programs, solved with
SciPy's HiGHS backend.

Grouping
--------
Currencies are grouped by the connected components of the quote graph *after
removing CNY*.  A quote with CNY on one side anchors that component's scale;
two currencies connected only through CNY are independent -- the requirement
"两个币种若只能通过人民币相连，就分属不同组".  Only components carrying a
non-zero balance are checked and solved, so a contradiction in an unrelated
component cannot block the trial.

Replayable corner rate set
--------------------------
At an LP optimum the tight quote constraints contain a spanning structure
rooted at CNY.  We read the active endpoints from the numerical vertex and
propagate them *exactly* with Fractions; currencies that the objective does
not pin are completed from a neighbouring quote.  The resulting rational rate
set is verified against *every* quote in the group and against the optimal
net value before being returned, so a caller can recompute the reported CNY
amount from the returned per-currency rates alone.
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field
from decimal import Decimal, localcontext
from fractions import Fraction
from typing import Iterable

import numpy as np
from scipy.optimize import linprog

from .models import CNY, Balance, Quote

# Relative tolerances tried, tightest first, when recognising active endpoints.
_ACTIVE_TOLERANCES = (1e-9, 1e-8, 1e-7, 1e-6, 1e-5)
# Relative tolerance when comparing the exact corner value with the LP optimum.
_VALUE_TOL = 1e-7


class TrialBlocked(Exception):
    """Trial paused: at least one involved group cannot produce a value.

    ``solved`` lists the groups that *did* solve; they are informational only,
    because a paused trial returns no net value.
    """

    def __init__(self, reasons: list["BlockReason"], solved: list["GroupSolution"]):
        self.reasons = reasons
        self.solved = solved
        super().__init__("trial blocked")


@dataclass(frozen=True)
class BlockReason:
    code: str
    message: str
    group: str | None = None
    currencies: list[str] = field(default_factory=list)
    tickets: list[str] = field(default_factory=list)

    def as_dict(self) -> dict:
        return {
            "code": self.code,
            "message": self.message,
            "group": self.group,
            "currencies": self.currencies,
            "tickets": self.tickets,
        }


@dataclass
class GroupSolution:
    group: str
    currencies: list[str]
    tickets: list[str]
    min_rates: dict[str, Fraction]
    max_rates: dict[str, Fraction]
    min_provenance: dict[str, dict]
    max_provenance: dict[str, dict]
    exact: bool


@dataclass
class TrialResult:
    month: str
    quotes: list[Quote]
    groups: list[GroupSolution]
    balance_amounts: dict[str, Decimal]

    def _merged(self, which: str) -> tuple[dict[str, Fraction], dict[str, dict]]:
        rates: dict[str, Fraction] = {CNY: Fraction(1)}
        provenance: dict[str, dict] = {CNY: {"currency": CNY, "source": "base"}}
        for g in self.groups:
            rate_source = g.min_rates if which == "min" else g.max_rates
            prov_source = g.min_provenance if which == "min" else g.max_provenance
            for ccy in g.currencies:
                rates[ccy] = rate_source[ccy]
                provenance[ccy] = prov_source[ccy]
        return rates, provenance

    def as_dict(self) -> dict:
        min_rates, min_prov = self._merged("min")
        max_rates, max_prov = self._merged("max")
        return {
            "month": self.month,
            "groups": [
                {
                    "id": g.group,
                    "currencies": g.currencies,
                    "tickets": g.tickets,
                    "anchored_to_cny": True,
                }
                for g in self.groups
            ],
            "minimum": _corner_payload(self, min_rates, min_prov),
            "maximum": _corner_payload(self, max_rates, max_prov),
        }


# --------------------------------------------------------------------------- #
# Small helpers
# --------------------------------------------------------------------------- #


def aggregate_balances(balances: Iterable[Balance]) -> dict[str, Decimal]:
    """Sum duplicate currency lines; dict order follows first appearance."""
    out: dict[str, Decimal] = {}
    for b in balances:
        out[b.ccy] = out.get(b.ccy, Decimal(0)) + b.amount
    return out


def _frac(value: Decimal | int) -> Fraction:
    return Fraction(value)


def fraction_decimal(value: Fraction) -> str:
    """Non-exponent decimal rendering of a rational.

    Rationals with a repeating decimal expansion are rounded to 40 significant
    digits; the response also carries ``numerator/denominator`` so a caller
    needing exactness can use that form.
    """
    if value == 0:
        return "0"
    with localcontext() as ctx:
        ctx.prec = 40
        d = Decimal(value.numerator) / Decimal(value.denominator)
    if d == 0:
        return "0"
    return format(d.normalize(), "f")


def fraction_text(value: Fraction) -> str:
    return f"{value.numerator}/{value.denominator}"


def _implied(quote: Quote, rates: dict[str, Fraction]) -> Fraction:
    return rates[quote.base_ccy] / rates[quote.quote_ccy]


def _quote_ok(quote: Quote, rates: dict[str, Fraction]) -> bool:
    ratio = _implied(quote, rates)
    return _frac(quote.rate_min) <= ratio <= _frac(quote.rate_max)


def _components(
    quotes: list[Quote], currencies: set[str]
) -> tuple[list[list[str]], set[str]]:
    """Connected components after removing CNY, plus explicitly CNY-anchored codes."""
    adjacency: dict[str, set[str]] = defaultdict(set)
    anchored: set[str] = set()
    for q in quotes:
        b, c = q.base_ccy, q.quote_ccy
        if b == CNY and c == CNY:
            continue
        if b == CNY:
            anchored.add(c)
        elif c == CNY:
            anchored.add(b)
        else:
            adjacency[b].add(c)
            adjacency[c].add(b)

    seen: set[str] = set()
    components: list[list[str]] = []
    for start in sorted(currencies - {CNY}):
        if start in seen:
            continue
        stack = [start]
        seen.add(start)
        comp: list[str] = []
        while stack:
            cur = stack.pop()
            comp.append(cur)
            for nxt in sorted(adjacency.get(cur, ())):
                if nxt not in seen:
                    seen.add(nxt)
                    stack.append(nxt)
        components.append(sorted(comp))
    return components, anchored


def _group_id(currencies: Iterable[str]) -> str:
    return "+".join(sorted(currencies))


class _InfeasibleGroup(Exception):
    pass


# --------------------------------------------------------------------------- #
# Linear program
# --------------------------------------------------------------------------- #


def _lp_constraints(
    index: dict[str, int], quotes: list[Quote]
) -> tuple[np.ndarray, np.ndarray]:
    """A_ub @ v <= b_ub for ``v[base]/v[quote] in [lo, hi]``; CNY fixed to 1."""
    n = len(index)
    rows: list[list[float]] = []
    rhs: list[float] = []

    def add(row: list[float], bound: float) -> None:
        rows.append(row)
        rhs.append(bound)

    for q in quotes:
        lo, hi = float(q.rate_min), float(q.rate_max)
        if q.base_ccy == q.quote_ccy:
            # The implied ratio is 1 whatever the variables do.
            if not (lo <= 1.0 <= hi):
                add([0.0] * n, -1.0)  # 0 <= -1: infeasible
            continue
        if q.base_ccy == CNY:
            # 1 / v[q] in [lo, hi]  ->  v[q] <= 1/lo,  v[q] >= 1/hi
            row = [0.0] * n
            row[index[q.quote_ccy]] = 1.0
            add(row, 1.0 / lo)
            row = [0.0] * n
            row[index[q.quote_ccy]] = -1.0
            add(row, -1.0 / hi)
        elif q.quote_ccy == CNY:
            # v[base] in [lo, hi]
            row = [0.0] * n
            row[index[q.base_ccy]] = 1.0
            add(row, hi)
            row = [0.0] * n
            row[index[q.base_ccy]] = -1.0
            add(row, -lo)
        else:
            # v[base] >= lo * v[quote]   and   v[base] <= hi * v[quote]
            row = [0.0] * n
            row[index[q.base_ccy]] = -1.0
            row[index[q.quote_ccy]] = lo
            add(row, 0.0)
            row = [0.0] * n
            row[index[q.base_ccy]] = 1.0
            row[index[q.quote_ccy]] = -hi
            add(row, 0.0)

    if not rows:
        return np.zeros((0, n)), np.zeros(0)
    return np.asarray(rows, dtype=float), np.asarray(rhs, dtype=float)


def _solve_direction(
    currencies: list[str],
    quotes: list[Quote],
    amounts: dict[str, Decimal],
    *,
    maximize: bool,
) -> tuple[np.ndarray, float, float]:
    """Return (vertex, optimal net value, objective scale factor).

    The objective is scaled by the largest balance so HiGHS sees coefficients
    of order one; the returned value is in original units.
    """
    index = {c: i for i, c in enumerate(currencies)}
    scale = max(abs(float(a)) for a in amounts.values())
    if scale == 0:
        scale = 1.0

    objective = np.zeros(len(currencies))
    for ccy, amount in amounts.items():
        objective[index[ccy]] = float(amount) / scale * (-1.0 if maximize else 1.0)

    a_ub, b_ub = _lp_constraints(index, quotes)
    res = linprog(
        objective,
        A_ub=a_ub if len(a_ub) else None,
        b_ub=b_ub if len(b_ub) else None,
        bounds=[(0.0, None)] * len(currencies),
        method="highs",
    )
    if res.status != 0 or res.x is None:
        raise _InfeasibleGroup(res.message or f"status {res.status}")
    scaled = -float(res.fun) if maximize else float(res.fun)
    return np.asarray(res.x, dtype=float), scaled * scale, scale


# --------------------------------------------------------------------------- #
# Exact corner reconstruction
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class Edge:
    """A quote endpoint used as an exact rate: 1 `base` = `rate` `quote`."""

    base: str
    quote: str
    rate: Fraction
    ticket_no: str
    endpoint: str  # "rate_min" | "rate_max"


def _tight_edges(
    x: np.ndarray, index: dict[str, int], quotes: list[Quote], tol: float
) -> list[Edge]:
    """Quote endpoints touched by the numerical vertex, tightest first."""

    def value(ccy: str) -> float:
        return 1.0 if ccy == CNY else float(x[index[ccy]])

    scored: list[tuple[float, Edge]] = []
    for q in quotes:
        vb, vq = value(q.base_ccy), value(q.quote_ccy)
        if vb <= 0.0 or vq <= 0.0:
            continue
        ratio = vb / vq
        lo_f, hi_f = _frac(q.rate_min), _frac(q.rate_max)
        lo, hi = float(lo_f), float(hi_f)
        scale = max(1.0, abs(lo), abs(hi), abs(ratio))
        if abs(ratio - lo) <= tol * scale:
            scored.append(
                (
                    abs(ratio - lo) / scale,
                    Edge(q.base_ccy, q.quote_ccy, lo_f, q.ticket_no, "rate_min"),
                )
            )
        if hi_f != lo_f and abs(ratio - hi) <= tol * scale:
            scored.append(
                (
                    abs(ratio - hi) / scale,
                    Edge(q.base_ccy, q.quote_ccy, hi_f, q.ticket_no, "rate_max"),
                )
            )
    scored.sort(key=lambda item: item[0])
    return [edge for _slack, edge in scored]


def _propagate(
    rates: dict[str, Fraction], provenance: dict[str, dict], edges: Iterable[Edge]
) -> None:
    """Spread rates across active endpoints, recording how each was derived."""
    changed = True
    while changed:
        changed = False
        for e in edges:
            if e.base in rates and e.quote not in rates:
                rates[e.quote] = rates[e.base] / e.rate
                provenance[e.quote] = {
                    "currency": e.quote,
                    "source": "quote",
                    "ticket_no": e.ticket_no,
                    "endpoint": e.endpoint,
                    "derived_from": e.base,
                    "rate": fraction_text(e.rate),
                }
                changed = True
            elif e.quote in rates and e.base not in rates:
                rates[e.base] = rates[e.quote] * e.rate
                provenance[e.base] = {
                    "currency": e.base,
                    "source": "quote",
                    "ticket_no": e.ticket_no,
                    "endpoint": e.endpoint,
                    "derived_from": e.quote,
                    "rate": fraction_text(e.rate),
                }
                changed = True


def _complete_from_quotes(
    rates: dict[str, Fraction],
    provenance: dict[str, dict],
    currencies: list[str],
    quotes: list[Quote],
    x: np.ndarray | None,
    index: dict[str, int],
    mode: str,
) -> None:
    """Fill currencies the objective left free, walking outward from solved ones.

    An unresolved currency has zero balance (otherwise the objective would have
    pinned it), so its exact value does not change the net amount -- but the
    returned set must still satisfy every quote.  Several completion policies
    are tried by the caller and the first one that verifies wins.
    """

    def numeric(ccy: str) -> float:
        return 1.0 if ccy == CNY else float(x[index[ccy]]) if x is not None else 0.0

    choices: dict[str, tuple[Fraction, str]] = {}
    for q in quotes:
        lo, hi = _frac(q.rate_min), _frac(q.rate_max)
        if mode == "mid":
            choice = ((lo + hi) / 2, "midpoint")
        elif mode == "lo":
            choice = (lo, "rate_min")
        elif mode == "hi":
            choice = (hi, "rate_max")
        else:  # "vertex": use whichever endpoint the numerical vertex sits on
            choice = ((lo + hi) / 2, "midpoint")
            if x is not None:
                vb, vq = numeric(q.base_ccy), numeric(q.quote_ccy)
                if vb > 0 and vq > 0:
                    ratio = vb / vq
                    d_lo, d_hi = abs(ratio - float(lo)), abs(ratio - float(hi))
                    scale = max(1.0, abs(ratio), abs(float(lo)), abs(float(hi)))
                    if d_lo <= d_hi and d_lo <= 1e-6 * scale:
                        choice = (lo, "rate_min")
                    elif d_hi < d_lo and d_hi <= 1e-6 * scale:
                        choice = (hi, "rate_max")
        choices[q.ticket_no] = choice

    unresolved = [c for c in currencies if c not in rates]
    while unresolved:
        progressed = False
        for q in sorted(quotes, key=lambda item: item.ticket_no):
            rate, endpoint = choices[q.ticket_no]
            b, c = q.base_ccy, q.quote_ccy
            if b in rates and c not in rates:
                rates[c] = rates[b] / rate
                provenance[c] = _completion_provenance(q, c, endpoint, b, rate)
                progressed = True
            elif c in rates and b not in rates:
                rates[b] = rates[c] * rate
                provenance[b] = _completion_provenance(q, b, endpoint, c, rate)
                progressed = True
        if not progressed:
            return
        unresolved = [c for c in unresolved if c not in rates]


def _completion_provenance(
    q: Quote, currency: str, endpoint: str, derived_from: str, rate: Fraction
) -> dict:
    return {
        "currency": currency,
        "source": "quote",
        "ticket_no": q.ticket_no,
        "endpoint": endpoint,
        "derived_from": derived_from,
        "rate": fraction_text(rate),
        "note": "currency has no balance; rate chosen to keep every quote valid",
    }


def _exact_rates(
    x: np.ndarray,
    currencies: list[str],
    quotes: list[Quote],
    amounts: dict[str, Decimal],
    target_value: float,
    tol: float,
) -> tuple[dict[str, Fraction], dict[str, dict]] | None:
    """Propagate active endpoints exactly, complete free rates, then verify:
    every quote must hold and the net value must match the LP optimum."""
    index = {c: i for i, c in enumerate(currencies)}
    edges = _tight_edges(x, index, quotes, tol)
    # `amounts` only covers this component's currencies; CNY is not a variable.
    assert CNY not in amounts

    for mode in ("vertex", "mid", "lo", "hi"):
        rates: dict[str, Fraction] = {CNY: Fraction(1)}
        provenance: dict[str, dict] = {CNY: {"currency": CNY, "source": "base"}}
        _propagate(rates, provenance, edges)
        _complete_from_quotes(
            rates,
            provenance,
            currencies,
            quotes,
            x if mode == "vertex" else None,
            index,
            mode,
        )
        if any(c not in rates for c in currencies):
            continue
        if not all(_quote_ok(q, rates) for q in quotes):
            continue
        exact_value = sum(
            _frac(amounts.get(c, Decimal(0))) * rates[c] for c in currencies
        )
        if abs(float(exact_value) - target_value) <= _VALUE_TOL * max(
            1.0, abs(target_value)
        ):
            for ccy in currencies:
                provenance[ccy]["currency"] = ccy
                provenance[ccy]["cny_per_unit"] = fraction_text(rates[ccy])
            return {c: rates[c] for c in currencies}, provenance
    return None


def _numeric_rates(x: np.ndarray, currencies: list[str]) -> dict[str, Fraction]:
    """Fallback: the floating vertex itself, as rationals (flagged inexact)."""
    rates: dict[str, Fraction] = {CNY: Fraction(1)}
    for i, c in enumerate(currencies):
        rates[c] = Fraction(Decimal(repr(float(x[i]))))
    return rates


def _numeric_provenance(
    rates: dict[str, Fraction], currencies: list[str]
) -> dict[str, dict]:
    out = {CNY: {"currency": CNY, "source": "base"}}
    for ccy in currencies:
        out[ccy] = {
            "currency": ccy,
            "source": "solver_vertex",
            "note": "no exact rational corner could be reconstructed; value is "
            "the numerical LP solution",
            "cny_per_unit": fraction_text(rates[ccy]),
        }
    return out


def _solve_group(
    component: list[str],
    quotes: list[Quote],
    amounts: dict[str, Decimal],
) -> GroupSolution:
    currencies = sorted(component)
    x_min, v_min, _ = _solve_direction(currencies, quotes, amounts, maximize=False)
    x_max, v_max, _ = _solve_direction(currencies, quotes, amounts, maximize=True)

    min_solution = max_solution = None
    for tol in _ACTIVE_TOLERANCES:
        if min_solution is None:
            min_solution = _exact_rates(
                x_min, currencies, quotes, amounts, v_min, tol
            )
        if max_solution is None:
            max_solution = _exact_rates(
                x_max, currencies, quotes, amounts, v_max, tol
            )
        if min_solution is not None and max_solution is not None:
            break

    exact = min_solution is not None and max_solution is not None
    if min_solution is None:
        min_rates = _numeric_rates(x_min, currencies)
        min_prov = _numeric_provenance(min_rates, currencies)
    else:
        min_rates, min_prov = min_solution
    if max_solution is None:
        max_rates = _numeric_rates(x_max, currencies)
        max_prov = _numeric_provenance(max_rates, currencies)
    else:
        max_rates, max_prov = max_solution

    return GroupSolution(
        group=_group_id(component),
        currencies=currencies,
        tickets=[q.ticket_no for q in quotes],
        min_rates=min_rates,
        max_rates=max_rates,
        min_provenance=min_prov,
        max_provenance=max_prov,
        exact=exact,
    )


# --------------------------------------------------------------------------- #
# Public entry point
# --------------------------------------------------------------------------- #


def run_trial(
    month: str, quotes: list[Quote], balances: list[Balance]
) -> TrialResult:
    """Group, validate and solve.  Raises ``TrialBlocked`` when the trial must pause."""
    amounts = aggregate_balances(balances)
    # Zero balances cannot change the net value and need no conversion chain.
    nonzero = {c: a for c, a in amounts.items() if a != 0}

    currencies = {q.base_ccy for q in quotes} | {q.quote_ccy for q in quotes}
    currencies |= set(nonzero)
    components, anchored = _components(quotes, currencies)

    reasons: list[BlockReason] = []
    solutions: list[GroupSolution] = []

    # A CNY->CNY ticket is vacuous unless it excludes 1 (CNY is worth 1 CNY);
    # such a ticket contradicts the base rate itself.
    for q in quotes:
        if q.base_ccy == CNY and q.quote_ccy == CNY and not (
            q.rate_min <= 1 <= q.rate_max
        ):
            reasons.append(
                BlockReason(
                    code="contradictory_quotes",
                    message=(
                        "a CNY/CNY quote must contain the rate 1 (CNY per CNY)"
                    ),
                    group="CNY",
                    currencies=[CNY],
                    tickets=[q.ticket_no],
                )
            )

    for comp in components:
        involved = [c for c in comp if c in nonzero]
        if not involved:
            # The group has no balance at stake: its quotes are irrelevant here,
            # so its numbers (or its contradictions) cannot block this trial.
            continue
        gid = _group_id(comp)
        group_quotes = sorted(
            (
                q
                for q in quotes
                if (q.base_ccy in comp or q.base_ccy == CNY)
                and (q.quote_ccy in comp or q.quote_ccy == CNY)
                and not (q.base_ccy == CNY and q.quote_ccy == CNY)
            ),
            key=lambda q: q.ticket_no,
        )
        if not any(c in anchored for c in comp):
            reasons.append(
                BlockReason(
                    code="missing_conversion_chain",
                    message=(
                        "this balance group has no quote chain to CNY, so its "
                        "balances cannot be converted"
                    ),
                    group=gid,
                    currencies=sorted(involved),
                    tickets=[q.ticket_no for q in group_quotes],
                )
            )
            continue

        group_amounts = {c: nonzero[c] for c in comp if c in nonzero}
        try:
            solutions.append(_solve_group(comp, group_quotes, group_amounts))
        except _InfeasibleGroup:
            reasons.append(
                BlockReason(
                    code="contradictory_quotes",
                    message=(
                        "the quotes in this group admit no common rate set "
                        "(empty feasible region)"
                    ),
                    group=gid,
                    currencies=sorted(comp),
                    tickets=[q.ticket_no for q in group_quotes],
                )
            )

    if reasons:
        reasons.sort(key=lambda r: (r.code, r.group or ""))
        raise TrialBlocked(reasons, solutions)

    return TrialResult(
        month=month,
        quotes=sorted(quotes, key=lambda q: q.ticket_no),
        groups=sorted(solutions, key=lambda g: g.group),
        balance_amounts=nonzero,
    )


# --------------------------------------------------------------------------- #
# Response rendering
# --------------------------------------------------------------------------- #


def _corner_payload(
    result: TrialResult, rates: dict[str, Fraction], provenance: dict[str, dict]
) -> dict:
    ordered = [CNY] + sorted(c for c in rates if c != CNY)
    rate_rows = [
        {
            "currency": c,
            "cny_per_unit": fraction_decimal(rates[c]),
            "exact": fraction_text(rates[c]),
            "basis": provenance.get(c, {"source": "unknown"}),
        }
        for c in ordered
    ]

    contributions: list[dict] = []
    total = Fraction(0)
    for ccy in sorted(result.balance_amounts):
        amount = result.balance_amounts[ccy]
        cny_amount = _frac(amount) * rates[ccy]
        total += cny_amount
        contributions.append(
            {
                "currency": ccy,
                "amount": fraction_decimal(_frac(amount)),
                "cny_per_unit": fraction_decimal(rates[ccy]),
                "cny_amount": fraction_decimal(cny_amount),
            }
        )

    return {
        "cny_net": fraction_decimal(total),
        "cny_net_exact": fraction_text(total),
        "rates": rate_rows,
        "contributions": contributions,
        "quote_checks": quote_checks(result.quotes, rates),
        "exact": all(g.exact for g in result.groups),
    }


def quote_checks(quotes: list[Quote], rates: dict[str, Fraction]) -> list[dict]:
    """Replay every quote whose two currencies have a returned rate."""
    rows = []
    for q in sorted(quotes, key=lambda x: x.ticket_no):
        if q.base_ccy not in rates or q.quote_ccy not in rates:
            continue
        implied = _implied(q, rates)
        rows.append(
            {
                "ticket_no": q.ticket_no,
                "base_ccy": q.base_ccy,
                "quote_ccy": q.quote_ccy,
                "implied_rate": fraction_decimal(implied),
                "rate_min": fraction_decimal(_frac(q.rate_min)),
                "rate_max": fraction_decimal(_frac(q.rate_max)),
                "satisfied": _frac(q.rate_min) <= implied <= _frac(q.rate_max),
            }
        )
    return rows

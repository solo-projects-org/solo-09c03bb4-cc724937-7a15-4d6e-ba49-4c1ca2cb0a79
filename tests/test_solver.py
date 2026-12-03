"""Solver-level tests: grouping, exactness and edge cases, without HTTP."""

from decimal import Decimal
from fractions import Fraction

import pytest

from app.models import Balance, Quote
from app.solver import TrialBlocked, run_trial


def q(ticket, base, quote, lo, hi):
    return Quote("2026-06", ticket, base, quote, Decimal(lo), Decimal(hi))


def solve(quotes, balances):
    return run_trial(
        "2026-06",
        quotes,
        [Balance(c, Decimal(a)) for c, a in balances],
    )


def test_inverse_quote_direction_is_respected():
    # CNY->USD says 1 CNY buys 0.14-0.15 USD, i.e. USD is worth 6.67-7.14 CNY.
    result = solve([q("I", "CNY", "USD", "0.14", "0.15")], [("USD", "10")])
    body = result.as_dict()
    assert Fraction(body["minimum"]["cny_net_exact"]) == Fraction(10) / Fraction(
        "0.15"
    )
    assert Fraction(body["maximum"]["cny_net_exact"]) == Fraction(10) / Fraction(
        "0.14"
    )


def test_closed_interval_endpoints_are_attainable():
    result = solve([q("A", "USD", "CNY", "7", "7")], [("USD", "3")])
    body = result.as_dict()
    assert body["minimum"]["cny_net"] == "21"
    assert body["maximum"]["cny_net"] == "21"
    assert body["minimum"]["rates"][1]["exact"] == "7/1"


def test_three_currency_diamond_uses_correlated_rates():
    # USD is worth 7 CNY, EUR 8 CNY, and USD/EUR is quoted 0.85-0.90.
    # 7/8 = 0.875 is inside, so 7 and 8 are jointly feasible and are the
    # tightest correlated pair for the balance signs below.
    quotes = [
        q("U", "USD", "CNY", "7", "7"),
        q("E", "EUR", "CNY", "8", "8"),
        q("X", "USD", "EUR", "0.85", "0.9"),
    ]
    body = solve(quotes, [("USD", "100"), ("EUR", "-80")]).as_dict()
    # Extremes are driven by USD, since EUR leg cancels against a fixed 8.
    assert body["minimum"]["cny_net"] == "60"    # 700 - 640
    assert body["maximum"]["cny_net"] == "60"
    for corner in ("minimum", "maximum"):
        assert all(c["satisfied"] for c in body[corner]["quote_checks"])


def test_diamond_with_opposite_signs_moves_both_legs():
    quotes = [
        q("U", "USD", "CNY", "7", "7"),
        q("E", "EUR", "CNY", "8", "8"),
        q("X", "USD", "EUR", "0.85", "0.9"),
    ]
    # USD +100, EUR +100: cross quote caps how far apart the two can move,
    # but both CNY legs are fixed, so the value is fixed at 1500.
    body = solve(quotes, [("USD", "100"), ("EUR", "100")]).as_dict()
    assert body["minimum"]["cny_net"] == "1500"
    assert body["maximum"]["cny_net"] == "1500"


def test_unbalanced_correlated_group_values_are_correlated():
    # Only EUR is quoted to CNY; USD follows via USD/EUR, so v_USD = v_EUR * r.
    # Net = 100*v_USD - 50*v_EUR = v_EUR * (100r - 50), which is positive for
    # r in [0.85, 0.9]: both ends pick the low/high end of both quotes at once.
    quotes = [
        q("E", "EUR", "CNY", "7.5", "8"),
        q("X", "USD", "EUR", "0.85", "0.9"),
    ]
    body = solve(quotes, [("USD", "100"), ("EUR", "-50")]).as_dict()
    assert Fraction(body["minimum"]["cny_net_exact"]) == Fraction("525") / 2  # 262.5
    assert Fraction(body["maximum"]["cny_net_exact"]) == Fraction("320")


def test_group_without_balance_is_ignored_even_if_contradictory():
    # EUR/CNY is quoted twice with disjoint ranges -> EUR's group is empty.
    quotes = [
        q("A", "USD", "CNY", "7", "7"),
        q("B", "EUR", "CNY", "7.5", "8.0"),
        q("C", "EUR", "CNY", "9.0", "10.0"),
    ]
    body = solve(quotes, [("USD", "1")]).as_dict()
    assert body["minimum"]["cny_net"] == "7"
    assert [g["id"] for g in body["groups"]] == ["USD"]

    with pytest.raises(TrialBlocked) as info:
        solve(quotes, [("EUR", "1")])
    assert [r.code for r in info.value.reasons] == ["contradictory_quotes"]


def test_block_reasons_report_all_involved_groups_distinctly():
    quotes = [
        # consistent USD group
        q("A", "USD", "CNY", "7", "7"),
        # contradictory EUR group
        q("B", "EUR", "CNY", "7.5", "8.0"),
        q("C", "EUR", "CNY", "9.0", "10.0"),
        # CHF group with no CNY link
        q("D", "CHF", "JPY", "170", "180"),
    ]
    with pytest.raises(TrialBlocked) as info:
        solve(quotes, [("USD", "1"), ("EUR", "1"), ("CHF", "1")])
    codes = sorted(r.code for r in info.value.reasons)
    assert codes == ["contradictory_quotes", "missing_conversion_chain"]
    assert len(info.value.solved) == 1
    assert info.value.solved[0].group == "USD"


def test_missing_chain_beats_contradiction_within_same_group():
    # EUR/GBP contradict, but neither reaches CNY, so the report must be a
    # missing chain: no CNY value can even be proposed.
    quotes = [
        q("B", "EUR", "GBP", "0.9", "1.0"),
        q("C", "GBP", "EUR", "1.2", "1.3"),
    ]
    with pytest.raises(TrialBlocked) as info:
        solve(quotes, [("EUR", "1")])
    assert [r.code for r in info.value.reasons] == ["missing_conversion_chain"]


def test_reason_tickets_locate_the_conflict():
    quotes = [
        q("A", "EUR", "CNY", "7.5", "8.0"),
        q("B", "EUR", "CNY", "9.0", "10.0"),
    ]
    with pytest.raises(TrialBlocked) as info:
        solve(quotes, [("EUR", "1")])
    reason = info.value.reasons[0]
    assert reason.code == "contradictory_quotes"
    assert reason.tickets == ["A", "B"]
    assert reason.currencies == ["EUR"]


def test_replay_every_rate_is_exact_fraction():
    quotes = [
        q("A", "USD", "CNY", "6.9", "7.1"),
        q("B", "USD", "EUR", "0.9", "0.95"),
        q("C", "EUR", "CNY", "7.4", "7.7"),
    ]
    body = solve(quotes, [("USD", "1000"), ("EUR", "-300")]).as_dict()
    for corner in ("minimum", "maximum"):
        rate_by_ccy = {
            r["currency"]: Fraction(r["exact"]) for r in body[corner]["rates"]
        }
        total = Fraction(0)
        for row in body[corner]["contributions"]:
            total += Fraction(row["amount"]) * rate_by_ccy[row["currency"]]
        assert total == Fraction(body[corner]["cny_net_exact"])
        assert body[corner]["exact"] is True

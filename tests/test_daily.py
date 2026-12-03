"""Tests for quote-day archives (报送/换报) and quote-day selection.

Covers the task's hard requirements:
* day reports reuse the original ticket/currency/interval fields;
* same-date re-report replaces the WHOLE archive atomically and a failed
  validation/write leaves the previous archive in force;
* selection takes month + cutoff + foreign currencies and picks the nearest
  reported usable day <= cutoff in the month;
* the original grouping is reused: every involved group needs a CNY chain
  and compatible quotes; unrelated-group contradictions do not block;
* no usable day -> 409 no_available_quote_day with per-day diagnostics;
* re-reporting moves the chosen day and content-keyed verdicts of other
  dates are reused;
* the original monthly /quotes + /trials interface keeps working and the
  two stores stay separate.
"""

from __future__ import annotations

import sqlite3
import threading
from decimal import Decimal

import pytest
from fastapi.testclient import TestClient

from app.day_repository import DayArchive, DayReportRepository
from app.day_selection import (
    VerdictCache,
    day_fingerprint,
    select_quote_day,
)
from app.db import Database
from app.main import create_app
from app.models import Balance, Quote
from app.solver import TrialBlocked, run_trial


# --------------------------------------------------------------------------- #
# Helpers
# --------------------------------------------------------------------------- #


def make_client(tmp_path) -> TestClient:
    return TestClient(create_app(str(tmp_path / "daily.db")))


def item(ticket, base, quote, lo, hi):
    return {
        "ticket_no": ticket,
        "base_ccy": base,
        "quote_ccy": quote,
        "rate_min": str(lo),
        "rate_max": str(hi),
    }


def report_body(date, items, month=None):
    body = {"quote_date": date, "quotes": items}
    if month is not None:
        body["month"] = month
    return body


def post_day(client, date, items, path="/daily-quotes", **kw):
    return client.post(path, json=report_body(date, items, kw.pop("month", None)), **kw)


def put_day(client, date, items, **kw):
    return client.put(f"/daily-quotes/{date}", json={"quotes": items, **kw})


def select(client, month="2026-06", cutoff="2026-06-30", currencies=("USD",), path="/daily-quotes/select"):
    return client.post(
        path,
        json={"month": month, "cutoff_date": cutoff, "currencies": list(currencies)},
    )


def usd(ticket="Q-USD", lo="7.0", hi="7.1"):
    return item(ticket, "USD", "CNY", lo, hi)


def eur(ticket="Q-EUR", lo="7.6", hi="7.9"):
    return item(ticket, "EUR", "CNY", lo, hi)


def contradictory_eur():
    return [
        item("EUR-A", "EUR", "CNY", "7.5", "8.0"),
        item("EUR-B", "EUR", "CNY", "9.0", "10.0"),
    ]


# --------------------------------------------------------------------------- #
# Reporting / re-reporting
# --------------------------------------------------------------------------- #


def test_daily_report_roundtrip_reuses_original_fields(tmp_path):
    with make_client(tmp_path) as client:
        r = post_day(client, "2026-06-30", [usd("Q-USD-30", "7.00", "7.10"), eur("Q-EUR-30")])
        assert r.status_code == 201, r.text
        body = r.json()
        assert body["created"] is True
        assert body["version"] == 1
        report = body["report"]
        assert report["quote_date"] == "2026-06-30"
        assert report["month"] == "2026-06"
        assert report["ticket_count"] == 2
        # The item field set is exactly the original quote field set.
        assert set(report["quotes"][0]) == {
            "month",
            "ticket_no",
            "base_ccy",
            "quote_ccy",
            "rate_min",
            "rate_max",
        }
        usd_row = next(q for q in report["quotes"] if q["ticket_no"] == "Q-USD-30")
        # decimal_str canonicalises trailing zeros, as the monthly API does.
        assert usd_row["rate_min"] == "7"
        assert usd_row["rate_max"] == "7.1"

        got = client.get("/daily-quotes/2026-06-30")
        assert got.status_code == 200
        assert got.json()["report"] == report

        listed = client.get("/daily-quotes", params={"month": "2026-06"})
        assert listed.status_code == 200
        assert listed.json()["days"] == [
            {
                "quote_date": "2026-06-30",
                "date": "2026-06-30",
                "month": "2026-06",
                "version": 1,
                "ticket_count": 2,
                "created_at": listed.json()["days"][0]["created_at"],
                "updated_at": listed.json()["days"][0]["updated_at"],
            }
        ]


def test_same_day_rereport_replaces_entire_archive(tmp_path):
    with make_client(tmp_path) as client:
        r = post_day(client, "2026-06-30", [usd("A"), eur("B")])
        assert r.status_code == 201

        # Same date through the reporting API: the WHOLE document is replaced
        # by the new bundle (old tickets A/B disappear).
        r = post_day(client, "2026-06-30", [item("C", "JPY", "CNY", "0.047", "0.049")])
        assert r.status_code == 200, r.text
        assert r.json()["created"] is False
        assert r.json()["replaced"] is True
        assert r.json()["version"] == 2

        got = client.get("/daily-quotes/2026-06-30").json()["report"]
        assert [q["ticket_no"] for q in got["quotes"]] == ["C"]
        assert got["version"] == 2

        # Explicit PUT re-report is the same whole-file replacement.
        r = put_day(client, "2026-06-30", [usd("D", "6.9", "6.9")])
        assert r.status_code == 200, r.text
        assert r.json()["version"] == 3
        got = client.get("/daily-quotes/2026-06-30").json()["report"]
        assert [q["ticket_no"] for q in got["quotes"]] == ["D"]

        # Every submitted whole document is retained in the audit history.
        hist = client.get("/daily-quotes/2026-06-30/history").json()["versions"]
        assert [v["version"] for v in hist] == [1, 2, 3]
        assert [q["ticket_no"] for q in hist[0]["quotes"]] == ["A", "B"]
        assert [q["ticket_no"] for q in hist[1]["quotes"]] == ["C"]
        assert [q["ticket_no"] for q in hist[2]["quotes"]] == ["D"]

        # The /quote-days alias serves the same archive.
        assert client.get("/quote-days/2026-06-30").status_code == 200


@pytest.mark.parametrize(
    "bad_items,bad_date",
    [
        ([item("BAD", "USD", "CNY", "9", "8")], "2026-06-30"),       # inverted interval
        ([item("BAD", "US", "CNY", "7", "7")], "2026-06-30"),        # bad currency
        ([item("BAD", "USD", "CNY", "0", "7")], "2026-06-30"),        # non-positive
        ([item("DUP", "USD", "CNY", "7", "7"),
          item("DUP", "EUR", "CNY", "8", "8")], "2026-06-30"),       # dup ticket
        ([usd()], "2026-02-31"),                                      # impossible date
        ([usd()], "2026-6-30"),                                        # bad format
    ],
)
def test_invalid_report_is_rejected_and_old_archive_kept(
    tmp_path, bad_items, bad_date
):
    with make_client(tmp_path) as client:
        good = [usd("GOOD", "7.0", "7.1"), eur("GOOD-EUR")]
        assert post_day(client, "2026-06-30", good).status_code == 201

        r = post_day(client, bad_date, bad_items)
        assert r.status_code == 422, r.text
        assert r.json()["error"]["code"] == "invalid_input"

        # The previously committed document is untouched and still served.
        got = client.get("/daily-quotes/2026-06-30").json()["report"]
        assert got["version"] == 1
        assert [q["ticket_no"] for q in got["quotes"]] == ["GOOD", "GOOD-EUR"]

        # A bad date on the PUT path is a 422 as well.
        r = client.put("/daily-quotes/2026-02-31", json={"quotes": [usd()]})
        assert r.status_code == 422


def test_mismatched_month_in_body_is_rejected(tmp_path):
    with make_client(tmp_path) as client:
        r = post_day(client, "2026-06-30", [usd()], month="2026-07")
        assert r.status_code == 422
        assert r.json()["error"]["field"] == "month"


def test_write_failure_via_route_keeps_old_archive(tmp_path, monkeypatch):
    with make_client(tmp_path) as client:
        assert post_day(client, "2026-06-30", [usd("A", "7", "7")]).status_code == 201

        def boom(*_args, **_kwargs):
            raise sqlite3.OperationalError("simulated disk write failure")

        monkeypatch.setattr(client.app.state.day_repo, "replace_report", boom)
        r = post_day(client, "2026-06-30", [usd("B", "8", "8")])
        assert r.status_code == 500
        assert r.json()["error"]["code"] == "daily_report_write_failed"

        # Old archive still in force.
        got = client.get("/daily-quotes/2026-06-30").json()["report"]
        assert got["version"] == 1
        assert [q["ticket_no"] for q in got["quotes"]] == ["A"]
        assert got["quotes"][0]["rate_min"] == "7"


def test_replace_transaction_rolls_back_mid_write(tmp_path):
    """A failure inside the replacement transaction rolls the DELETE/INSERT
    back, so the old rows remain exactly as committed."""
    db = Database(str(tmp_path / "rollback.db"))
    try:
        repo = DayReportRepository(db)
        repo.replace_report(
            "2026-06-30",
            [Quote("2026-06", "A", "USD", "CNY", Decimal("7"), Decimal("7"))],
        )
        assert [q.ticket_no for q in repo.get_report("2026-06-30").quotes] == ["A"]

        # A trigger makes the FIRST insert of the replacement bundle fail;
        # the transaction must roll back the preceding DELETE too.
        db.conn().execute(
            "CREATE TRIGGER fail_daily_insert BEFORE INSERT ON daily_quotes"
            " BEGIN SELECT RAISE(ABORT, 'simulated failure mid-bundle');"
            " END"
        )
        with pytest.raises(sqlite3.DatabaseError, match="simulated failure"):
            repo.replace_report(
                "2026-06-30",
                [
                    Quote("2026-06", "B", "USD", "CNY", Decimal("8"), Decimal("8")),
                    Quote("2026-06", "C", "EUR", "CNY", Decimal("9"), Decimal("9")),
                ],
            )

        after = repo.get_report("2026-06-30")
        assert after.version == 1
        assert [q.ticket_no for q in after.quotes] == ["A"]
        versions = repo.list_versions("2026-06-30")
        assert [v["version"] for v in versions] == [1]
    finally:
        db.close()


def test_get_missing_day_is_404(tmp_path):
    with make_client(tmp_path) as client:
        r = client.get("/daily-quotes/2026-06-30")
        assert r.status_code == 404
        assert r.json()["error"]["code"] == "daily_quote_day_not_found"
        assert client.get("/daily-quotes/2026-06-30/history").status_code == 404


# --------------------------------------------------------------------------- #
# Selection: day choice, grouping, isolation, missing
# --------------------------------------------------------------------------- #


def seed_three_good_days(client):
    post_day(client, "2026-06-28", [usd("USD-28", "6.8", "6.8")])
    post_day(client, "2026-06-29", [usd("USD-29", "6.9", "6.9")])
    post_day(client, "2026-06-30", [usd("USD-30", "7.0", "7.0")])


def test_select_picks_nearest_usable_day_and_only_its_quotes(tmp_path):
    with make_client(tmp_path) as client:
        seed_three_good_days(client)
        r = select(client, currencies=["USD"])
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["status"] == "selected"
        assert body["selected"] is True
        assert body["selected_date"] == "2026-06-30"
        assert body["quote_date"] == "2026-06-30"
        # Only the selected day's ticket/rates are returned -- never stitched
        # from 06-28/06-29.
        assert [q["ticket_no"] for q in body["quotes"]] == ["USD-30"]
        assert body["quotes"][0]["rate_min"] == "7"
        assert [g["id"] for g in body["groups"]] == ["USD"]
        assert body["groups"][0]["quotes"][0]["ticket_no"] == "USD-30"
        # All three candidates were evaluated, newest first.
        assert [d["quote_date"] for d in body["days"]] == [
            "2026-06-30",
            "2026-06-29",
            "2026-06-28",
        ]
        assert all(d["usable"] for d in body["days"])
        assert body["cache"]["computed_dates"] == [
            "2026-06-30",
            "2026-06-29",
            "2026-06-28",
        ]


def test_select_falls_back_when_nearest_day_contradictory(tmp_path):
    with make_client(tmp_path) as client:
        post_day(client, "2026-06-29", [usd("USD-29", "7.0", "7.1")])
        post_day(client, "2026-06-30", contradictory_eur())  # EUR, irrelevant? no: request USD
        # 06-30 has no USD quote at all -> USD singleton missing chain. Make it
        # explicitly contradictory for USD instead:
        post_day(
            client,
            "2026-06-30",
            [item("USD-A", "USD", "CNY", "6.9", "7.0"),
             item("USD-B", "USD", "CNY", "9.0", "10.0")],
        )
        r = select(client, currencies=["USD"])
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["selected_date"] == "2026-06-29"
        assert body["quotes"][0]["ticket_no"] == "USD-29"
        nearest = body["days"][0]
        assert nearest["quote_date"] == "2026-06-30"
        assert nearest["usable"] is False
        assert nearest["reasons"][0]["code"] == "contradictory_quotes"
        assert nearest["reasons"][0]["group"] == "USD"
        assert set(nearest["reasons"][0]["tickets"]) == {"USD-A", "USD-B"}


def test_select_falls_back_on_missing_chain(tmp_path):
    with make_client(tmp_path) as client:
        # 06-30 quotes CHF only to SGD, never to CNY.
        post_day(
            client,
            "2026-06-30",
            [item("CHF-1", "CHF", "SGD", "1.40", "1.50"),
             item("SGD-1", "SGD", "CHF", "0.66", "0.71")],
        )
        post_day(client, "2026-06-29", [item("CHF-CNY", "CHF", "CNY", "0.88", "0.92")])
        r = select(client, currencies=["CHF"])
        assert r.status_code == 200, r.text
        assert r.json()["selected_date"] == "2026-06-29"
        blocked = r.json()["days"][0]
        assert blocked["reasons"][0]["code"] == "missing_conversion_chain"
        assert blocked["reasons"][0]["currencies"] == ["CHF"]


def test_no_available_day_returns_409_with_diagnostics(tmp_path):
    with make_client(tmp_path) as client:
        post_day(client, "2026-06-30", [usd("USD-A", "6.9", "7.0"),
                                         usd("USD-B", "9.0", "10.0")])
        r = select(client, currencies=["USD"])
        assert r.status_code == 409
        err = r.json()["error"]
        assert err["code"] == "no_available_quote_day"
        assert err["selected"] is False
        assert err["selected_date"] is None
        assert len(err["days"]) == 1
        assert err["days"][0]["reasons"][0]["code"] == "contradictory_quotes"

        # No reports at all (fresh database) -> same code with empty days.
        empty_app = create_app(str(tmp_path / "empty.db"))
        with TestClient(empty_app) as c2:
            r2 = select(c2)
            assert r2.status_code == 409
            assert r2.json()["error"]["code"] == "no_available_quote_day"
            assert r2.json()["error"]["days"] == []


def test_unrelated_group_contradiction_does_not_block_selection(tmp_path):
    with make_client(tmp_path) as client:
        # Same day: USD group is sound; EUR group is self-contradictory.
        post_day(
            client,
            "2026-06-30",
            [usd("USD-OK", "7.0", "7.1"), *contradictory_eur()],
        )
        r = select(client, currencies=["USD"])
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["selected_date"] == "2026-06-30"
        assert [g["id"] for g in body["groups"]] == ["USD"]
        assert [q["ticket_no"] for q in body["quotes"]] == ["USD-OK"]
        day_row = body["days"][0]
        assert day_row["usable"] is True
        assert day_row["reasons"] == []  # EUR contradiction filtered out

        # Asking for EUR on the same day must surface the contradiction.
        r_eur = select(client, currencies=["EUR"])
        assert r_eur.status_code == 409
        assert r_eur.json()["error"]["days"][0]["reasons"][0]["code"] == (
            "contradictory_quotes"
        )


def test_all_involved_groups_must_have_chain_and_be_compatible(tmp_path):
    with make_client(tmp_path) as client:
        # 06-30: USD fine, EUR contradictory -> the combined request fails
        # that day even though USD alone would be selectable.
        post_day(client, "2026-06-30", [usd("USD-30"), *contradictory_eur()])
        # 06-29: both groups sound.
        post_day(client, "2026-06-29", [usd("USD-29", "6.9", "7.0"), eur("EUR-29")])
        r = select(client, currencies=["USD", "EUR"])
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["selected_date"] == "2026-06-29"
        assert [g["id"] for g in body["groups"]] == ["EUR", "USD"]
        assert {q["ticket_no"] for q in body["quotes"]} == {"USD-29", "EUR-29"}
        assert body["days"][0]["usable"] is False
        assert {x["code"] for x in body["days"][0]["reasons"]} == {
            "contradictory_quotes"
        }


def test_cutoff_and_month_filtering(tmp_path):
    with make_client(tmp_path) as client:
        post_day(client, "2026-05-31", [usd("USD-MAY", "6.0", "6.0")])
        post_day(client, "2026-06-28", [usd("USD-28", "6.8", "6.8")])
        post_day(client, "2026-06-30", [usd("USD-30", "7.0", "7.0")])
        post_day(client, "2026-07-02", [usd("USD-JUL", "7.5", "7.5")])

        r = select(client, month="2026-06", cutoff="2026-06-30")
        assert r.json()["selected_date"] == "2026-06-30"

        r = select(client, month="2026-06", cutoff="2026-06-29")
        assert r.status_code == 200
        assert r.json()["selected_date"] == "2026-06-28"

        # Cutoff before every June day (May belongs to month 2026-05).
        r = select(client, month="2026-06", cutoff="2026-06-27")
        assert r.status_code == 409

        r = select(client, month="2026-05", cutoff="2026-05-31")
        assert r.json()["selected_date"] == "2026-05-31"

        r = select(client, month="2026-07", cutoff="2026-07-31")
        assert r.json()["selected_date"] == "2026-07-02"


def test_rereport_moves_selection_and_other_days_are_reused(tmp_path):
    with make_client(tmp_path) as client:
        post_day(client, "2026-06-28", [usd("USD-28", "6.8", "6.8")])
        post_day(client, "2026-06-29", [usd("USD-29", "6.9", "6.9")])

        # Call A: nearest existing day is 06-29.
        a = select(client).json()
        assert a["selected_date"] == "2026-06-29"
        assert a["cache"]["computed_dates"] == ["2026-06-29", "2026-06-28"]
        assert a["cache"]["reused_dates"] == []

        # A new, nearer good day is reported -> selection moves later (前移).
        assert post_day(client, "2026-06-30", [usd("USD-30", "7.0", "7.0")]).status_code == 201
        b = select(client).json()
        assert b["selected_date"] == "2026-06-30"
        assert b["cache"]["computed_dates"] == ["2026-06-30"]
        assert b["cache"]["reused_dates"] == ["2026-06-29", "2026-06-28"]
        by_date = {d["quote_date"]: d for d in b["days"]}
        assert by_date["2026-06-29"]["cached"] is True
        assert by_date["2026-06-30"]["cached"] is False

        # Re-report 06-30 with contradictory quotes -> it drops out and the
        # choice rolls back (回退) to 06-29; unchanged days stay cached.
        r = post_day(client, "2026-06-30", [
            item("USD-A", "USD", "CNY", "6.9", "7.0"),
            item("USD-B", "USD", "CNY", "9.0", "10.0"),
        ])
        assert r.status_code == 200
        c = select(client).json()
        assert c["selected_date"] == "2026-06-29"
        assert c["quotes"][0]["ticket_no"] == "USD-29"
        assert c["cache"]["computed_dates"] == ["2026-06-30"]
        assert c["cache"]["reused_dates"] == ["2026-06-29", "2026-06-28"]
        by_date = {d["quote_date"]: d for d in c["days"]}
        assert by_date["2026-06-30"]["usable"] is False
        assert by_date["2026-06-30"]["cached"] is False
        assert by_date["2026-06-29"]["usable"] is True
        assert by_date["2026-06-29"]["cached"] is True


def test_selection_alias_paths_and_field_aliases(tmp_path):
    with make_client(tmp_path) as client:
        post_day(client, "2026-06-30", [usd(), eur()])
        r = client.post(
            "/quote-days/select",
            json={"month": "2026-06", "cutoff": "2026-06-30", "foreign_currencies": ["USD"]},
        )
        assert r.status_code == 200, r.text
        assert r.json()["selected_date"] == "2026-06-30"

        r = client.post(
            "/select-day",
            json={"month": "2026-06", "cutoff_date": "2026-06-30", "currencies": "USD"},
        )
        # A bare string currencies is normalized to a one-element list.
        assert r.status_code == 200, r.text

        r = client.get(
            "/daily-quotes/select",
            params={"month": "2026-06", "cutoff_date": "2026-06-30", "currencies": "USD,EUR"},
        )
        assert r.status_code == 200, r.text
        assert r.json()["currencies"] == ["USD", "EUR"]
        assert [g["id"] for g in r.json()["groups"]] == ["EUR", "USD"]

        r = client.get("/select-day", params={"month": "2026-06"})
        assert r.status_code == 422


def test_cny_cny_anchor_contradiction_blocks_day(tmp_path):
    # A CNY/CNY ticket whose interval does not contain 1 contradicts the
    # fixed CNY anchor; the monthly trial flags it unconditionally, and the
    # day selector reuses that same adjudication.
    with make_client(tmp_path) as client:
        post_day(
            client,
            "2026-06-30",
            [usd("USD-OK", "7.0", "7.1"),
             item("CNY-FAKE", "CNY", "CNY", "2", "3")],
        )
        r = select(client, currencies=["USD"])
        assert r.status_code == 409
        reason = r.json()["error"]["days"][0]["reasons"][0]
        assert reason["code"] == "contradictory_quotes"
        assert reason["group"] == "CNY"


def test_daily_store_is_separate_from_original_monthly_interface(tmp_path):
    with make_client(tmp_path) as client:
        post_day(client, "2026-06-30", [usd("DAILY-USD", "7.0", "7.0")])

        # The original monthly quote table is untouched by daily reporting.
        r = client.get("/quotes", params={"month": "2026-06"})
        assert r.status_code == 200
        assert r.json()["quotes"] == []

        # The original monthly trial still runs against the monthly table and
        # reports the missing chain (no monthly quotes were posted).
        r = client.post(
            "/trials",
            json={"month": "2026-06", "balances": [{"currency": "USD", "amount": "1"}]},
        )
        assert r.status_code == 409
        assert r.json()["error"]["code"] == "trial_blocked"
        assert r.json()["error"]["reasons"][0]["code"] == "missing_conversion_chain"

        # The daily selection independently sees the day archive.
        r = select(client)
        assert r.status_code == 200
        assert r.json()["selected_date"] == "2026-06-30"


# --------------------------------------------------------------------------- #
# Concurrency / snapshot
# --------------------------------------------------------------------------- #


def test_concurrent_same_day_rereports_end_with_one_whole_bundle(tmp_path):
    with make_client(tmp_path) as client:
        post_day(client, "2026-06-30", [usd("T1", "7.00", "7.00"),
                                       eur("T2", "7.60", "7.60")])
        barrier = threading.Barrier(6)
        statuses: list[int] = []
        lock = threading.Lock()

        def re_report(i: int) -> None:
            rates = f"8.{i + 1}"  # 8.1 .. 8.6, distinct per writer
            bundle = [
                item("T1", "USD", "CNY", rates, rates),
                item("T2", "EUR", "CNY", "7.60", "7.60"),
                item("T3", "GBP", "USD", "0.80", "0.80"),
            ]
            barrier.wait()
            r = put_day(client, "2026-06-30", bundle)
            with lock:
                statuses.append(r.status_code)

        threads = [threading.Thread(target=re_report, args=(i,)) for i in range(6)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        assert sorted(statuses) == [200] * 6
        report = client.get("/daily-quotes/2026-06-30").json()["report"]
        assert [q["ticket_no"] for q in report["quotes"]] == ["T1", "T2", "T3"]
        t1 = next(q for q in report["quotes"] if q["ticket_no"] == "T1")
        assert t1["rate_min"] in {f"8.{i + 1}" for i in range(6)}
        # Initial version 1 + six atomic replacements.
        assert report["version"] == 7
        hist = client.get("/daily-quotes/2026-06-30/history").json()["versions"]
        assert [v["version"] for v in hist] == list(range(1, 8))


def test_selection_during_rereports_always_returns_feasible_snapshot(tmp_path):
    with make_client(tmp_path) as client:
        # Stable fallback day.
        post_day(client, "2026-06-29", [usd("USD-29", "6.9", "6.9")])
        post_day(client, "2026-06-30", [usd("USD-30", "7.0", "7.1")])

        stop = threading.Event()
        bad: list[str] = []

        def selector() -> None:
            while not stop.is_set():
                r = select(client, currencies=["USD"])
                if r.status_code != 200:
                    bad.append(f"status {r.status_code}: {r.text[:200]}")
                    return
                body = r.json()
                if body["selected_date"] not in ("2026-06-29", "2026-06-30"):
                    bad.append(f"unexpected date {body['selected_date']}")
                    return
                # The returned involved quotes must themselves be a feasible
                # group under the unchanged trial engine (no mixed-day rows).
                quotes = [Quote(**q) for q in body["quotes"]]
                try:
                    run_trial(
                        "2026-06", quotes, [Balance("USD", Decimal(1))]
                    )
                except TrialBlocked as exc:
                    bad.append(f"returned quotes blocked: {[r.code for r in exc.reasons]}")

        workers = [threading.Thread(target=selector) for _ in range(3)]
        for w in workers:
            w.start()
        try:
            for i in range(12):
                if i % 2 == 0:
                    bundle = [usd("USD-30", "7.0", "7.1")]
                else:
                    bundle = [
                        item("USD-A", "USD", "CNY", "6.9", "7.0"),
                        item("USD-B", "USD", "CNY", "9.0", "10.0"),
                    ]
                post_day(client, "2026-06-30", bundle)
        finally:
            stop.set()
            for w in workers:
                w.join()

        assert not bad, bad[:5]


# --------------------------------------------------------------------------- #
# Selector / cache unit tests
# --------------------------------------------------------------------------- #


def test_fingerprint_is_order_independent_and_content_sensitive():
    q1 = [
        Quote("2026-06", "A", "USD", "CNY", Decimal("7"), Decimal("7.1")),
        Quote("2026-06", "B", "EUR", "CNY", Decimal("8"), Decimal("8")),
    ]
    q2 = list(reversed(q1))
    assert day_fingerprint(q1) == day_fingerprint(q2)
    q3 = [
        Quote("2026-06", "A", "USD", "CNY", Decimal("7.01"), Decimal("7.1")),
        Quote("2026-06", "B", "EUR", "CNY", Decimal("8"), Decimal("8")),
    ]
    assert day_fingerprint(q1) != day_fingerprint(q3)


def test_selector_cache_reuses_unchanged_days_and_invalidates_changed():
    good_28 = [Quote("2026-06", "USD-28", "USD", "CNY", Decimal("6.8"), Decimal("6.8"))]
    good_29 = [Quote("2026-06", "USD-29", "USD", "CNY", Decimal("6.9"), Decimal("6.9"))]
    a28 = DayArchive(
        "2026-06-28", "2026-06", 1, good_28
    )
    a29 = DayArchive(
        "2026-06-29", "2026-06", 1, good_29
    )
    cache = VerdictCache()
    out1 = select_quote_day(
        month="2026-06",
        cutoff_date="2026-06-30",
        currencies=["USD"],
        archives=[a29, a28],
        cache=cache,
    )
    assert out1.selected.quote_date == "2026-06-29"
    assert out1.computed_dates == ["2026-06-29", "2026-06-28"]
    assert out1.reused_dates == []

    out2 = select_quote_day(
        month="2026-06",
        cutoff_date="2026-06-30",
        currencies=["USD"],
        archives=[a29, a28],
        cache=cache,
    )
    assert out2.selected.quote_date == "2026-06-29"
    assert out2.computed_dates == []
    assert out2.reused_dates == ["2026-06-29", "2026-06-28"]

    # Re-report 06-29 with contradictory content -> its fingerprint changes,
    # it is recomputed and rejected; the older cached 06-28 is selected.
    bad_29 = [
        Quote("2026-06", "A", "USD", "CNY", Decimal("6.9"), Decimal("7.0")),
        Quote("2026-06", "B", "USD", "CNY", Decimal("9.0"), Decimal("10.0")),
    ]
    a29_new = DayArchive(
        "2026-06-29", "2026-06", 2, bad_29
    )
    out3 = select_quote_day(
        month="2026-06",
        cutoff_date="2026-06-30",
        currencies=["USD"],
        archives=[a29_new, a28],
        cache=cache,
    )
    assert out3.selected.quote_date == "2026-06-28"
    assert out3.computed_dates == ["2026-06-29"]
    assert out3.reused_dates == ["2026-06-28"]
    assert out3.evaluations[0].usable is False
    assert out3.evaluations[0].reasons[0].code == "contradictory_quotes"

"""Concurrency: corrections are atomic; every trial reads one quote snapshot."""

from __future__ import annotations

import threading

from decimal import Decimal

from fastapi.testclient import TestClient

from app.main import create_app
from app.models import Quote
from app.repository import ConcurrentCorrection


def _client(tmp_path) -> TestClient:
    return TestClient(create_app(str(tmp_path / "concurrent.db")))


def test_optimistic_correction_allows_exactly_one_writer(tmp_path):
    with _client(tmp_path) as client:
        client.post(
            "/quotes",
            json={
                "month": "2026-06",
                "ticket_no": "Q1",
                "base_ccy": "USD",
                "quote_ccy": "CNY",
                "rate_min": "7",
                "rate_max": "8",
            },
        )
        expected = client.get("/quotes/2026-06/Q1").json()["quote"]

        results: list[int] = []
        barrier = threading.Barrier(2)

        def correct(lo: str) -> None:
            barrier.wait()
            r = client.put(
                "/quotes/2026-06/Q1",
                json={
                    "base_ccy": "USD",
                    "quote_ccy": "CNY",
                    "rate_min": lo,
                    "rate_max": lo,
                    "expected": {
                        "base_ccy": "USD",
                        "quote_ccy": "CNY",
                        "rate_min": expected["rate_min"],
                        "rate_max": expected["rate_max"],
                    },
                },
            )
            results.append(r.status_code)

        threads = [threading.Thread(target=correct, args=(v,)) for v in ("9", "10")]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        # Exactly one optimistic update wins; the loser is rejected and the
        # winner's value stays in force.
        assert sorted(results) == [200, 409]
        stored = client.get("/quotes/2026-06/Q1").json()["quote"]
        assert stored["rate_min"] in ("9", "10")


def test_repository_rejects_stale_expected_value(tmp_path):
    from app.db import Database
    from app.repository import QuoteRepository

    db = Database(str(tmp_path / "repo.db"))
    try:
        repo = QuoteRepository(db)
        original = Quote(
            "2026-06", "T", "USD", "CNY", Decimal("7"), Decimal("8")
        )
        repo.upsert_quote(original, expect_new=True)
        corrected = Quote(
            "2026-06", "T", "USD", "CNY", Decimal("9"), Decimal("9.5")
        )
        repo.upsert_quote(corrected, expected_old=original)

        # Another writer still holding the pre-correction value must be refused.
        stale = Quote("2026-06", "T", "USD", "CNY", Decimal("1"), Decimal("2"))
        try:
            repo.upsert_quote(stale, expected_old=original)
        except ConcurrentCorrection:
            pass
        else:  # pragma: no cover
            raise AssertionError("stale expected value was accepted")

        assert repo.get_quote("2026-06", "T") == corrected
    finally:
        db.close()


def test_trial_never_observes_half_written_quote(tmp_path):
    """Every successful trial must produce a self-consistent min/max pair even
    while corrections are being committed concurrently."""
    with _client(tmp_path) as client:
        client.post(
            "/quotes",
            json={
                "month": "2026-06",
                "ticket_no": "A",
                "base_ccy": "USD",
                "quote_ccy": "CNY",
                "rate_min": "7",
                "rate_max": "7",
            },
        )
        client.post(
            "/quotes",
            json={
                "month": "2026-06",
                "ticket_no": "B",
                "base_ccy": "EUR",
                "quote_ccy": "CNY",
                "rate_min": "8",
                "rate_max": "8",
            },
        )

        stop = threading.Event()
        bad: list[str] = []

        def trials() -> None:
            while not stop.is_set():
                r = client.post(
                    "/trials",
                    json={
                        "month": "2026-06",
                        "balances": [
                            {"currency": "USD", "amount": "1"},
                            {"currency": "EUR", "amount": "1"},
                        ],
                    },
                )
                if r.status_code != 200:
                    bad.append(f"status {r.status_code}: {r.text[:200]}")
                    continue
                body = r.json()
                lo = float(body["minimum"]["cny_net"])
                hi = float(body["maximum"]["cny_net"])
                if lo > hi:
                    bad.append(f"min {lo} > max {hi}")
                if body["quotes_read"] != 2:
                    bad.append(f"quotes_read {body['quotes_read']}")

        workers = [threading.Thread(target=trials) for _ in range(3)]
        for w in workers:
            w.start()
        try:
            for i in range(25):
                client.put(
                    "/quotes/2026-06/A",
                    json={
                        "base_ccy": "USD",
                        "quote_ccy": "CNY",
                        "rate_min": str(6 + (i % 3)),
                        "rate_max": str(7 + (i % 3)),
                    },
                )
        finally:
            stop.set()
            for w in workers:
                w.join()

        assert not bad, bad[:5]

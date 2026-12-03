from fastapi.testclient import TestClient

from app.main import create_app


def make_client(tmp_path):
    app = create_app(str(tmp_path / "test.db"))
    return TestClient(app)


def add_quote(client, month, ticket, base, quote, lo, hi):
    r = client.post(
        "/quotes",
        json={
            "month": month,
            "ticket_no": ticket,
            "base_ccy": base,
            "quote_ccy": quote,
            "rate_min": lo,
            "rate_max": hi,
        },
    )
    assert r.status_code == 201, r.text
    return r.json()


def trial(client, month, balances):
    return client.post(
        "/trials",
        json={
            "month": month,
            "balances": [{"currency": c, "amount": a} for c, a in balances],
        },
    )


def test_single_quote_min_max(tmp_path):
    with make_client(tmp_path) as client:
        add_quote(client, "2026-06", "Q1", "USD", "CNY", "6.9", "7.1")
        r = trial(client, "2026-06", [("USD", "1000")])
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["minimum"]["cny_net"] == "6900"
        assert body["maximum"]["cny_net"] == "7100"
        assert body["quotes_read"] == 1
        for corner in ("minimum", "maximum"):
            assert body[corner]["exact"] is True
            assert all(c["satisfied"] for c in body[corner]["quote_checks"])


def test_cross_rate_range_is_interval_product(tmp_path):
    with make_client(tmp_path) as client:
        add_quote(client, "2026-06", "A", "USD", "EUR", "0.8", "0.9")
        add_quote(client, "2026-06", "B", "EUR", "CNY", "7.5", "8.0")
        r = trial(client, "2026-06", [("USD", "100"), ("EUR", "-200")])
        assert r.status_code == 200, r.text
        body = r.json()
        # The product v[USD] = r(A)*r(B) is maximised at BOTH upper ends -- a
        # corner solution even with the sign of the balance flipped.
        assert body["minimum"]["cny_net"] == "-960"
        # 100*0.8*7.5 - 200*8 = 600-1600
        assert body["maximum"]["cny_net"] == "-825"
        for corner in ("minimum", "maximum"):
            assert all(c["satisfied"] for c in body[corner]["quote_checks"])


def test_two_hop_chain_grouping_and_missing_chain(tmp_path):
    with make_client(tmp_path) as client:
        add_quote(client, "2026-06", "A", "USD", "EUR", "0.8", "0.9")
        add_quote(client, "2026-06", "B", "EUR", "CNY", "7.5", "8.0")
        r = trial(client, "2026-06", [("USD", "1")])
        assert r.status_code == 200
        assert r.json()["groups"][0]["id"] == "EUR+USD"

        # JPY has a quote only to GBP: no chain to CNY.
        add_quote(client, "2026-06", "C", "JPY", "GBP", "0.005", "0.006")
        r = trial(client, "2026-06", [("JPY", "100")])
        assert r.status_code == 409
        reasons = r.json()["error"]["reasons"]
        assert [x["code"] for x in reasons] == ["missing_conversion_chain"]
        assert reasons[0]["currencies"] == ["JPY"]


def test_cny_only_bridge_splits_groups(tmp_path):
    """USD-CNY and EUR-CNY are linked only through CNY, so they are separate
    groups, solved independently, and one group's contradiction is isolated."""
    with make_client(tmp_path) as client:
        add_quote(client, "2026-06", "A", "USD", "CNY", "6.9", "7.1")
        add_quote(client, "2026-06", "B", "EUR", "CNY", "7.5", "8.0")
        r = trial(client, "2026-06", [("USD", "100"), ("EUR", "100")])
        assert r.status_code == 200
        body = r.json()
        assert [g["id"] for g in body["groups"]] == ["EUR", "USD"]

        # Make EUR contradict itself; USD must still be solvable on its own.
        client.post(
            "/quotes",
            json={
                "month": "2026-06",
                "ticket_no": "B2",
                "base_ccy": "CNY",
                "quote_ccy": "EUR",
                "rate_min": "0.2",
                "rate_max": "0.2",
            },
        )
        r = trial(client, "2026-06", [("USD", "100")])
        assert r.status_code == 200
        assert r.json()["minimum"]["cny_net"] == "690"
        r = trial(client, "2026-06", [("EUR", "100")])
        assert r.status_code == 409
        assert r.json()["error"]["reasons"][0]["code"] == "contradictory_quotes"


def test_contradictory_group_codes_are_distinguished(tmp_path):
    with make_client(tmp_path) as client:
        # USD is directly worth 6.9-7.0 CNY, but via EUR (>=0.9 EUR per USD,
        # EUR >= 8 CNY) it is worth at least 7.2 CNY: no common rate set.
        add_quote(client, "2026-06", "A", "USD", "CNY", "6.9", "7.0")
        add_quote(client, "2026-06", "B", "USD", "EUR", "0.9", "1.0")
        add_quote(client, "2026-06", "C", "EUR", "CNY", "8.0", "8.5")
        add_quote(client, "2026-06", "D", "JPY", "CNY", "0.05", "0.06")
        r = trial(client, "2026-06", [("USD", "10")])
        assert r.status_code == 409
        err = r.json()["error"]
        assert [x["code"] for x in err["reasons"]] == ["contradictory_quotes"]
        assert err["reasons"][0]["group"] == "EUR+USD"
        assert sorted(err["reasons"][0]["tickets"]) == ["A", "B", "C"]
        # Missing chain is distinguished from contradiction.
        r = trial(client, "2026-06", [("CHF", "10")])
        assert r.status_code == 409
        assert r.json()["error"]["reasons"][0]["code"] == "missing_conversion_chain"


def test_zero_balance_needs_no_chain(tmp_path):
    with make_client(tmp_path) as client:
        add_quote(client, "2026-06", "A", "USD", "CNY", "6.9", "7.1")
        r = trial(client, "2026-06", [("USD", "0"), ("CHF", "0")])
        assert r.status_code == 200
        assert r.json()["minimum"]["cny_net"] == "0"


def test_quote_validation_rejects_nonpositive_and_inverted(tmp_path):
    with make_client(tmp_path) as client:
        for body in (
            {"base_ccy": "USD", "quote_ccy": "CNY", "rate_min": "0", "rate_max": "1"},
            {"base_ccy": "USD", "quote_ccy": "CNY", "rate_min": "7", "rate_max": "6"},
        ):
            r = client.post(
                "/quotes",
                json={"month": "2026-06", "ticket_no": "X", **body},
            )
            assert r.status_code == 422, r.text
            assert r.json()["error"]["code"] == "invalid_input"


def test_correction_switches_value_and_revert(tmp_path):
    with make_client(tmp_path) as client:
        add_quote(client, "2026-06", "Q1", "USD", "CNY", "6.9", "7.1")
        first = trial(client, "2026-06", [("USD", "1000")]).json()
        assert first["minimum"]["cny_net"] == "6900"

        stored = client.get("/quotes", params={"month": "2026-06"}).json()["quotes"][0]
        corr = client.put(
            "/quotes/2026-06/Q1",
            json={
                "base_ccy": "USD",
                "quote_ccy": "CNY",
                "rate_min": "7.0",
                "rate_max": "7.2",
                "expected": {
                    "base_ccy": stored["base_ccy"],
                    "quote_ccy": stored["quote_ccy"],
                    "rate_min": stored["rate_min"],
                    "rate_max": stored["rate_max"],
                },
            },
        )
        assert corr.status_code == 200, corr.text
        snapped = trial(client, "2026-06", [("USD", "1000")]).json()
        assert snapped["minimum"]["cny_net"] == "7000"
        assert snapped["maximum"]["cny_net"] == "7200"

        # A stale 'expected' is rejected and the stored (new) value stays.
        stale = client.put(
            "/quotes/2026-06/Q1",
            json={
                "base_ccy": "USD",
                "quote_ccy": "CNY",
                "rate_min": "1",
                "rate_max": "2",
                "expected": {
                    "base_ccy": stored["base_ccy"],
                    "quote_ccy": stored["quote_ccy"],
                    "rate_min": stored["rate_min"],
                    "rate_max": stored["rate_max"],
                },
            },
        )
        assert stale.status_code == 409
        assert stale.json()["error"]["code"] == "concurrent_correction"
        still = trial(client, "2026-06", [("USD", "1000")]).json()
        assert still["minimum"]["cny_net"] == "7000"


def test_create_conflicts_with_existing_ticket(tmp_path):
    with make_client(tmp_path) as client:
        add_quote(client, "2026-06", "Q1", "USD", "CNY", "6.9", "7.1")
        r = client.post(
            "/quotes",
            json={
                "month": "2026-06",
                "ticket_no": "Q1",
                "base_ccy": "USD",
                "quote_ccy": "CNY",
                "rate_min": "1",
                "rate_max": "2",
            },
        )
        assert r.status_code == 409
        assert r.json()["error"]["code"] == "ticket_exists"


def test_months_are_isolated(tmp_path):
    with make_client(tmp_path) as client:
        add_quote(client, "2026-05", "Q1", "USD", "CNY", "6.0", "6.0")
        add_quote(client, "2026-06", "Q1", "USD", "CNY", "7.0", "7.0")
        assert trial(client, "2026-05", [("USD", "1")]).json()["minimum"]["cny_net"] == "6"
        assert trial(client, "2026-06", [("USD", "1")]).json()["minimum"]["cny_net"] == "7"


def test_revert_walks_back_through_history(tmp_path):
    with make_client(tmp_path) as client:
        add_quote(client, "2026-06", "Q1", "USD", "CNY", "6.9", "7.1")
        original = client.get("/quotes/2026-06/Q1").json()["quote"]
        for lo in ("7.0", "7.5"):
            body = {"base_ccy": "USD", "quote_ccy": "CNY", "rate_min": lo, "rate_max": lo}
            assert client.put("/quotes/2026-06/Q1", json=body).status_code == 200
        assert trial(client, "2026-06", [("USD", "1000")]).json()["minimum"]["cny_net"] == "7500"

        first = client.post("/quotes/2026-06/Q1/revert")
        assert first.status_code == 200
        assert first.json()["quote"]["rate_min"] == "7"
        assert trial(client, "2026-06", [("USD", "1000")]).json()["minimum"]["cny_net"] == "7000"

        second = client.post("/quotes/2026-06/Q1/revert")
        assert second.status_code == 200
        assert second.json()["quote"] == original
        assert trial(client, "2026-06", [("USD", "1000")]).json()["minimum"]["cny_net"] == "6900"

        exhausted = client.post("/quotes/2026-06/Q1/revert")
        assert exhausted.status_code == 409
        assert exhausted.json()["error"]["code"] == "nothing_to_revert"
        assert trial(client, "2026-06", [("USD", "1000")]).json()["minimum"]["cny_net"] == "6900"


def test_trials_during_correction_use_one_quote_snapshot(tmp_path):
    """A trial reads the month's quotes exactly once; a correction committed
    afterwards is only visible to the *next* trial."""
    with make_client(tmp_path) as client:
        add_quote(client, "2026-06", "A", "USD", "CNY", "6.9", "7.1")
        add_quote(client, "2026-06", "B", "EUR", "CNY", "7.5", "8.0")
        r = client.post(
            "/trials",
            json={
                "month": "2026-06",
                "balances": [
                    {"currency": "USD", "amount": "1000"},
                    {"currency": "EUR", "amount": "1000"},
                ],
            },
        )
        body = r.json()
        assert body["quotes_read"] == 2
        assert body["minimum"]["cny_net"] == "14400"

        client.put(
            "/quotes/2026-06/B",
            json={"base_ccy": "EUR", "quote_ccy": "CNY", "rate_min": "8", "rate_max": "8"},
        )
        after = client.post(
            "/trials",
            json={
                "month": "2026-06",
                "balances": [
                    {"currency": "USD", "amount": "1000"},
                    {"currency": "EUR", "amount": "1000"},
                ],
            },
        ).json()
        assert after["quotes_read"] == 2
        assert after["minimum"]["cny_net"] == "14900"

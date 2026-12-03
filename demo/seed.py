"""Streamlit-free demo: seeds a running server with quotes and runs a trial.

Equivalent coverage lives in `demo/requests.sh`; this script is handy for
`python -m demo.seed` against `BASE` (default localhost:8000).
"""

from __future__ import annotations

import json
import urllib.error
import urllib.request

BASE = "http://127.0.0.1:8000"


def call(method: str, path: str, body: dict | None = None) -> tuple[int, dict]:
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(
        BASE + path,
        data=data,
        method=method,
        headers={"Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            return resp.status, json.loads(resp.read())
    except urllib.error.HTTPError as exc:  # type: ignore[attr-defined]
        return exc.code, json.loads(exc.read())


QUOTES = [
    # ticket, base, quote, min, max
    ("Q-USD-001", "USD", "CNY", "6.90", "7.10"),
    ("Q-EUR-001", "EUR", "CNY", "7.60", "7.90"),
    ("Q-GBP-001", "USD", "GBP", "0.75", "0.80"),
    ("Q-JPY-001", "JPY", "CNY", "0.047", "0.049"),
]


def main() -> None:
    for ticket, base, quote, lo, hi in QUOTES:
        status, body = call(
            "POST",
            "/quotes",
            {
                "month": "2026-06",
                "ticket_no": ticket,
                "base_ccy": base,
                "quote_ccy": quote,
                "rate_min": lo,
                "rate_max": hi,
            },
        )
        print(f"POST /quotes {ticket}: {status} {body}")

    status, body = call(
        "POST",
        "/trials",
        {
            "month": "2026-06",
            "balances": [
                {"currency": "USD", "amount": "1000000"},
                {"currency": "EUR", "amount": "-400000"},
                {"currency": "GBP", "amount": "250000"},
                {"currency": "CNY", "amount": "-1200000"},
            ],
        },
    )
    print(f"\nPOST /trials: {status}")
    print(json.dumps(body, indent=2, ensure_ascii=False))


if __name__ == "__main__":
    main()

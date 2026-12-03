#!/usr/bin/env sh
# API demo against a running server (docker compose up).
#   BASE=http://127.0.0.1:8000 sh demo/requests.sh
set -eu
BASE="${BASE:-http://127.0.0.1:8000}"
MONTH="2026-06"

post_quote() { # ticket base quote min max
  curl -sS -X POST "$BASE/quotes" -H 'Content-Type: application/json' -d "{
    \"month\": \"$MONTH\", \"ticket_no\": \"$1\", \"base_ccy\": \"$2\",
    \"quote_ccy\": \"$3\", \"rate_min\": \"$4\", \"rate_max\": \"$5\"}"
  echo
}

echo "=== 1. health"
curl -sS "$BASE/health"; echo

echo "=== 2. create quotes (one ticket per quote, keyed by month + ticket_no)"
post_quote Q-USD-001 USD CNY 6.90 7.10
post_quote Q-EUR-001 EUR CNY 7.60 7.90
post_quote Q-GBP-001 USD GBP 0.75 0.80
post_quote Q-JPY-001 JPY CNY 0.047 0.049

echo "=== 3. list month"
curl -sS "$BASE/quotes?month=$MONTH"; echo

echo "=== 4. trial: min/max CNY net value, with replayable rates at both ends"
curl -sS -X POST "$BASE/trials" -H 'Content-Type: application/json' -d "{
  \"month\": \"$MONTH\",
  \"balances\": [
    {\"currency\": \"USD\", \"amount\": \"1000000\"},
    {\"currency\": \"EUR\", \"amount\": \"-400000\"},
    {\"currency\": \"GBP\", \"amount\": \"250000\"},
    {\"currency\": \"CNY\", \"amount\": \"-1200000\"}
  ]}"
echo

echo "=== 5. correct one ticket (PUT by month + ticket_no), then trial again"
curl -sS -X PUT "$BASE/quotes/$MONTH/Q-USD-001" -H 'Content-Type: application/json' -d "{
  \"base_ccy\": \"USD\", \"quote_ccy\": \"CNY\", \"rate_min\": \"7.00\", \"rate_max\": \"7.20\"}"
echo
curl -sS -X POST "$BASE/trials" -H 'Content-Type: application/json' -d "{
  \"month\": \"$MONTH\",
  \"balances\": [{\"currency\": \"USD\", \"amount\": \"1000000\"}, {\"currency\": \"CNY\", \"amount\": \"-1200000\"}]}"
echo

echo "=== 6. revert that correction; the old rate is back in force"
curl -sS -X POST "$BASE/quotes/$MONTH/Q-USD-001/revert"; echo
curl -sS "$BASE/quotes/$MONTH/Q-USD-001/history"; echo

echo "=== 7. missing chain: CHF/SGD are quoted to each other but never to CNY"
post_quote Q-CHF-001 CHF SGD 1.40 1.50
post_quote Q-SGD-001 SGD CHF 0.66 0.71
curl -sS -X POST "$BASE/trials" -H 'Content-Type: application/json' -d "{
  \"month\": \"$MONTH\", \"balances\": [{\"currency\": \"CHF\", \"amount\": \"10\"}, {\"currency\": \"USD\", \"amount\": \"1\"}]}"
echo

echo "=== 8. contradictory quotes in one group pause the trial (409)"
post_quote Q-EUR-002 EUR CNY 9.0 10.0
curl -sS -X POST "$BASE/trials" -H 'Content-Type: application/json' -d "{
  \"month\": \"$MONTH\", \"balances\": [{\"currency\": \"EUR\", \"amount\": \"10\"}]}"
echo

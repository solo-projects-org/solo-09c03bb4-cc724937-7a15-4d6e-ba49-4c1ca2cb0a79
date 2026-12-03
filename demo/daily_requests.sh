#!/usr/bin/env sh
# 按报价日报送 / 同日换报（整份替换）/ 选日 的完整 API 演示。
#
# 用法：
#   docker compose up --build -d        # 先启动服务（仓库根目录）
#   sh demo/daily_requests.sh            # 或 BASE=http://127.0.0.1:8000 sh demo/daily_requests.sh
#
# 场景（月份 2026-06，截止日 2026-06-30，要折算 USD、EUR）：
#   06-28 / 06-29 / 06-30 各报送一份完整日档；
#   首次选日选中最近的 06-30；
#   把 06-30 整份换报成 EUR 自相矛盾的档 -> 选日回退到 06-29；
#   再次换报 06-30 为相容档 -> 选日重新回到 06-30；
#   另演示无关组矛盾不拦截、没有可用日时报缺。
set -eu
BASE="${BASE:-http://127.0.0.1:8000}"

post_day() { # date  body-json
  curl -sS -X POST "$BASE/daily-quotes" -H 'Content-Type: application/json' -d "$2"
  echo
}

put_day() { # date  body-json
  curl -sS -X PUT "$BASE/daily-quotes/$1" -H 'Content-Type: application/json' -d "$2"
  echo
}

select_day() { # body-json
  curl -sS -X POST "$BASE/daily-quotes/select" -H 'Content-Type: application/json' -d "$1"
  echo
}

echo "=== 0. 健康检查"
curl -sS "$BASE/health"; echo

echo "=== 1. 报送 2026-06-28 日档（整份：USD/EUR/GBP 三组报价）"
post_day "2026-06-28" '{
  "quote_date": "2026-06-28",
  "quotes": [
    {"ticket_no": "Q-USD-0628", "base_ccy": "USD", "quote_ccy": "CNY", "rate_min": "6.80", "rate_max": "6.90"},
    {"ticket_no": "Q-EUR-0628", "base_ccy": "EUR", "quote_ccy": "CNY", "rate_min": "7.70", "rate_max": "7.80"},
    {"ticket_no": "Q-GBP-0628", "base_ccy": "USD", "quote_ccy": "GBP", "rate_min": "0.78", "rate_max": "0.80"}
  ]}'

echo "=== 2. 报送 2026-06-29 日档"
post_day "2026-06-29" '{
  "quote_date": "2026-06-29",
  "quotes": [
    {"ticket_no": "Q-USD-0629", "base_ccy": "USD", "quote_ccy": "CNY", "rate_min": "6.90", "rate_max": "7.00"},
    {"ticket_no": "Q-EUR-0629", "base_ccy": "EUR", "quote_ccy": "CNY", "rate_min": "7.80", "rate_max": "7.90"}
  ]}'

echo "=== 3. 报送 2026-06-30 日档（最近日；含一组与本次选日无关的矛盾 CHF 报价）"
post_day "2026-06-30" '{
  "quote_date": "2026-06-30",
  "quotes": [
    {"ticket_no": "Q-USD-0630", "base_ccy": "USD", "quote_ccy": "CNY", "rate_min": "7.00", "rate_max": "7.10"},
    {"ticket_no": "Q-EUR-0630", "base_ccy": "EUR", "quote_ccy": "CNY", "rate_min": "7.90", "rate_max": "8.00"},
    {"ticket_no": "Q-CHF-0630-1", "base_ccy": "CHF", "quote_ccy": "CNY", "rate_min": "0.88", "rate_max": "0.90"},
    {"ticket_no": "Q-CHF-0630-2", "base_ccy": "CHF", "quote_ccy": "CNY", "rate_min": "0.95", "rate_max": "0.98"}
  ]}'

echo "=== 4. 选日：month=2026-06, cutoff=2026-06-30, 要折算 USD/EUR -> 应选中 2026-06-30"
select_day '{
  "month": "2026-06",
  "cutoff_date": "2026-06-30",
  "currencies": ["USD", "EUR"]
}'

echo "=== 5. 无关组矛盾不拦截：只选 USD 时，06-30 的 CHF 矛盾不影响 -> 仍选 06-30，只回 USD 组报价"
select_day '{
  "month": "2026-06",
  "cutoff_date": "2026-06-30",
  "currencies": ["USD"]
}'

echo "=== 6. 换报 2026-06-30：同日重报替换【整份】（新档里 EUR 两条区间互不相容，旧票全部消失）"
put_day "2026-06-30" '{
  "quotes": [
    {"ticket_no": "Q-USD-0630", "base_ccy": "USD", "quote_ccy": "CNY", "rate_min": "7.00", "rate_max": "7.10"},
    {"ticket_no": "Q-EUR-0630-BAD1", "base_ccy": "EUR", "quote_ccy": "CNY", "rate_min": "7.50", "rate_max": "8.00"},
    {"ticket_no": "Q-EUR-0630-BAD2", "base_ccy": "EUR", "quote_ccy": "CNY", "rate_min": "9.00", "rate_max": "10.00"}
  ]}'

echo "=== 7. 换报后选日：06-30 的 EUR 组矛盾 -> 回退选中 2026-06-29（响应 days 里有逐日原因）"
select_day '{
  "month": "2026-06",
  "cutoff_date": "2026-06-30",
  "currencies": ["USD", "EUR"]
}'

echo "=== 8. 再次换报 2026-06-30：提交相容的新整份（version 再 +1）"
put_day "2026-06-30" '{
  "quotes": [
    {"ticket_no": "Q-USD-0630-V3", "base_ccy": "USD", "quote_ccy": "CNY", "rate_min": "7.05", "rate_max": "7.15"},
    {"ticket_no": "Q-EUR-0630-V3", "base_ccy": "EUR", "quote_ccy": "CNY", "rate_min": "7.85", "rate_max": "7.95"}
  ]}'

echo "=== 9. 选日：06-30 恢复可用 -> 选日前移回 2026-06-30，返回的是 V3 报价"
select_day '{
  "month": "2026-06",
  "cutoff_date": "2026-06-30",
  "currencies": ["USD", "EUR"]
}'

echo "=== 10. 没有可用日就报缺：2026-07 月截止日前没有任何报送日档 -> HTTP 409 no_available_quote_day"
select_day '{
  "month": "2026-07",
  "cutoff_date": "2026-07-31",
  "currencies": ["USD"]
}'

echo "=== 11. 查阅日档清单与 06-30 的整份换报审计历史"
curl -sS "$BASE/daily-quotes?month=2026-06"; echo
curl -sS "$BASE/daily-quotes/2026-06-30/history"; echo

echo "=== 完成。原始月度接口 /quotes 与 /trials 保持不变，见 demo/requests.sh"

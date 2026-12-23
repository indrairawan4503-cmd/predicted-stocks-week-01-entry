# AGENT.md — Harbor Trend Capital (predicted-stocks-week-01, variant A)

- Sandbox: `main.py` copies `PREDICTED.json` to `/output` (+`$MAKEFUN_OUTPUT_DIR`). Offline, stdlib only, no secrets in repo.
- Live bot: `python/bot.py` on entrant infra vs `https://api.predicted.gg`
  (`GET /v1/account`, `GET /v1/positions`, `POST /v1/orders` only).
  Env: `PREDICTED_API_KEY` (alias `CT_API_KEY`), `RACE_COMMIT8`,
  optional `PRICE_FEED_URL` / `REFERENCE_PRICES` (venue serves no quotes).
  `--dry-run` prints the order plan without a key.
- Strategy: trend clips on SPY/AAPL/NVDA/MSFT, ≤2%/position, ≤5% gross,
  3 concurrent clips/session, flat 15 min pre-close (incl. 24 Dec early
  close), −0.30% DD brake, +0.25% profit lock, exact-qty sells,
  restart-safe `mf1.<commit8>.<n>` ids. Logic in `python/strategy.py`.
- Bind: `python/bind.py` (resting BTC-USD 0.0001 @ $1 gtc, `mf1:` nonce).
- Check: `python3 python/backtest.py` (deterministic, vs SPY buy-and-hold
  and starter-logic baselines).

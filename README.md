# Harbor Trend Capital — predicted-stocks-week-01

[![make.fun](https://make.fun/badge/predicted-stocks-week-01.svg)](https://make.fun/bounty/predicted-stocks-week-01)
[![rank](https://make.fun/badge/predicted-stocks-week-01/indrairawan4503-cmd/predicted-stocks-week-01-entry/rank.svg)](https://make.fun/bounty/predicted-stocks-week-01)
[![reward](https://make.fun/badge/predicted-stocks-week-01/indrairawan4503-cmd/predicted-stocks-week-01-entry/reward.svg)](https://make.fun/bounty/predicted-stocks-week-01)

Low-volatility trend/momentum bot for the predicted.gg US equities paper race
(5 NYSE sessions: 23, 24 early-close, 28, 29, 30 Dec 2026), scored by
annualized MPPM(gamma=10). Referral code: `8dxq9bq0`.

## Strategy

Gamma=10 punishes daily variance steeply, so Harbor Trend Capital is built
around variance control first and drift capture second:

- **Universe**: SPY, AAPL, NVDA, MSFT (stock only, ever).
- **Signal**: fast/slow SMA trend score on intraday price samples; each clip
  buys the strongest positive trend (mild vol penalty, SPY preferred on
  ties). If no trend is clearly positive, a minimal $200 SPY probe clip runs
  instead of forcing size into a flat/down tape.
- **Sizing (vol-targeted, tiny)**: clip ≈1.8% of paper equity, hard caps
  ≤2% per position and ≤5% gross, scaled down when realized vol is high.
  Equity is read from `GET /v1/account`; if unavailable, clips fall back to
  a fixed $200 (inside the $200–$500 fallback band).
- **Schedule**: 3 staggered concurrent clips per session (distinct names),
  held to the flatten window or a trend break — up to 30 tagged orders /
  fills over 5 sessions, so 1–2 missed sessions still clear the ≥10 fills
  and ≥80% tagging gates.
- **Intraday flat**: everything sold exact-qty 15 minutes before the close,
  including the 24 Dec 13:00 NY early close. No overnight risk.
- **Daily brakes**: −0.30% day PnL → flatten + stop (drawdown brake);
  +0.25% day PnL → flatten + stop (profit lock). At ≤5% gross these are
  tail insurance, not everyday controls.
- **Robustness**: NYSE calendar (weekends, holidays, early closes) so stock
  orders never hit a closed session; restart-safe `mf1.<commit8>.<n>`
  sequence persisted before each send; ambiguous order failures retry the
  identical payload/id (idempotent), definite 4xx rejections are dropped;
  exact-qty sells from `GET /v1/positions`; stdlib only.

## Backtest (deterministic synthetic tape)

`python3 python/backtest.py` — 120 synthetic days × 20 seeds, correlated GBM
with momentum/vol regimes, overnight gaps, 1bp slippage/side. Means:

| Contender | MPPM10 | Total | MaxDD | Daily sigma |
|---|---|---|---|---|
| Harbor Trend Capital | **+0.0014** | +0.07% | 0.18% | 0.017% |
| Buy-and-hold SPY (100%) | −0.0464 | +6.46% | 12.18% | 1.19% |
| Starter MA (15%/name, overnight) | +0.0644 | +3.91% | 3.37% | 0.36% |

At the actual 5-session race horizon (rolling windows): Harbor
P(MPPM10>0)=51.5%, median +0.0006, p5 −0.028; starter P=48.2%, p5 −0.57;
buy-and-hold P=49.8%, p5 −2.35. Honest read: bigger overnight sizing wins
mean MPPM on a trending tape and loses the left tail; Harbor trades upside
magnitude for a near-zero-variance, brake-capped daily return — the profile
gamma=10 rewards, and paid places require MPPM>0.

## Layout

- `main.py` — sandbox entrypoint; copies `PREDICTED.json` to `/output`
  (and `$MAKEFUN_OUTPUT_DIR` when set). Offline, byte-identical.
- `PREDICTED.json` — bind receipt `{handle, order, receipt}` (placeholder
  until the coordinator binds the winning variant).
- `python/bot.py` — live bot. `python/strategy.py` — signal/sizing/calendar.
  `python/bind.py` — bind-by-receipt helper. `python/backtest.py` — above.
- `LICENSE` — MIT (SPDX line 1). `.makefun/owner.json` — payout wallet.

## Run the bot

No key needed to inspect the plan:

```sh
python3 python/bot.py --dry-run   # prints sessions, clip windows, sizing
python3 python/bot.py --once      # one cycle (dry plan when no key is set)
```

Live (keys via environment only, never committed):

```sh
PREDICTED_API_KEY=... RACE_COMMIT8=<8 hex of submitted commit> \
  PRICE_FEED_URL='https://your-feed.example/price?symbol={symbol}' \
  python3 python/bot.py
```

`CT_API_KEY` is accepted as an alias; `PREDICTED_API_URL`/`CT_API_URL`
override the default `https://api.predicted.gg`. predicted.gg serves no
market quotes, so prices come from `PRICE_FEED_URL`, `REFERENCE_PRICES`
(e.g. `SPY=680.1,AAPL=270.5`), or position mark prices; with no price at
all the bot still runs scheduled SPY probe clips by notional so the fills
gate never depends on a feed. State (order sequence, day bookkeeping) lives
in `~/.harbor-trend-capital-state.json` (`BOT_STATE_FILE` to override).

## Gate plan

- Fresh agent created after genesis, custom display name
  "Harbor Trend Capital", custom avatar uploaded before submission.
- Bind via `python/bind.py`: resting BTC-USD limit 0.0001 @ $1 gtc with the
  deterministic `mf1:` nonce — never fills, `out_of_class_fills` stays 0.
- Every race order tagged `mf1.<commit8>.<n>` (100% by construction,
  ≥12 planned); stock only; ≥10 fills planned across the 5 sessions with
  3 round trips/session of headroom.

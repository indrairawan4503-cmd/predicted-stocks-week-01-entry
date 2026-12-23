"""Deterministic synthetic backtest for Harbor Trend Capital (stdlib only).

Same seeded synthetic tape for all three contenders:
  1. Harbor Trend Capital — 3 vol-targeted intraday trend clips/day,
     <=2% equity/position, <=5% gross, flat before close, DD brake +
     profit lock, SPY probe clip when every trend is negative.
  2. Buy-and-hold SPY at 100% of equity (overnight risk included).
  3. Starter logic — fast/slow MA target of 15% equity per symbol
     (SPY/AAPL/NVDA), held overnight, rebalanced daily.

Tape: 120 trading days x 78 five-minute bars, correlated GBM with a
persistent daily trend factor (momentum regimes), vol regimes, overnight
gaps, and 1bp slippage per side. Aggregated over 20 fixed seeds so one
lucky/unlucky path cannot decide the comparison; byte-identical output.
This is a sizing/variance sanity check, not a return forecast — the race
is 5 sessions, where daily variance, not drift, decides MPPM(gamma=10).
"""

from __future__ import annotations

import math
from pathlib import Path
import random
import sys

sys.path.insert(0, str(Path(__file__).resolve().parent))
import strategy as strat  # noqa: E402

SEEDS = tuple(20261223 + i for i in range(20))
DAYS = 120
BARS = 78                      # 5-minute bars, 09:30-16:00 NY
SLIPPAGE = 0.0001              # 1bp per side
EQUITY0 = 100_000.0            # normalization for clip sizing
# symbol: (annual drift, daily vol, market beta)
PARAMS = {
    "SPY": (0.07, 0.010, 1.00),
    "AAPL": (0.10, 0.014, 1.10),
    "NVDA": (0.14, 0.022, 1.60),
    "MSFT": (0.10, 0.013, 1.05),
}
START = {"SPY": 680.0, "AAPL": 270.0, "NVDA": 180.0, "MSFT": 500.0}
CLIP_ENTRIES = (6, 32, 58)     # bar index of each clip entry (~10:00/12:10/14:20)
FLATTEN_BAR = BARS - 3         # clips held concurrently to the flatten bar


def gen_tape(seed: int) -> dict[str, list[list[float]]]:
    """prices[symbol][day] = list of BARS+1 prices (open..close)."""
    rng = random.Random(seed)
    prices = {s: [] for s in strat.UNIVERSE}
    last = dict(START)
    trend = 0.0                # persistent daily trend factor (AR(1))
    for day in range(DAYS):
        trend = 0.75 * trend + rng.gauss(0.0, 0.55)
        vol_mult = 1.6 if (day % 30) >= 20 else 1.0   # vol regime blocks
        day_prices: dict[str, list[float]] = {}
        for sym in strat.UNIVERSE:
            drift_ann, daily_vol, beta = PARAMS[sym]
            # Intraday carries 75% of daily variance; gap carries 25%.
            sigma_bar = daily_vol * vol_mult * math.sqrt(0.75 / BARS)
            mu_bar = (drift_ann / 252.0 + trend * 0.0004 * beta) / BARS
            # overnight gap: 25% of daily variance, drift included
            gap = rng.gauss(drift_ann / 252.0 * 0.25,
                            daily_vol * vol_mult * 0.5)
            p = last[sym] * math.exp(gap)
            series = [p]
            # Variance-normalized market + idiosyncratic shocks, so each
            # name's realized daily vol matches PARAMS (x vol regime).
            norm = math.sqrt(0.64 * beta ** 2 + 0.36)
            for _ in range(BARS):
                shock = sigma_bar * (0.8 * beta * rng.gauss(0.0, 1.0)
                                     + 0.6 * rng.gauss(0.0, 1.0)) / norm
                p *= math.exp(mu_bar - 0.5 * sigma_bar ** 2 + shock)
                series.append(p)
            day_prices[sym] = series
            last[sym] = series[-1]
        for sym in strat.UNIVERSE:
            prices[sym].append(day_prices[sym])
    return prices


def run_harbor(prices: dict[str, list[list[float]]]) -> list[float]:
    daily: list[float] = []
    equity = EQUITY0
    for day in range(DAYS):
        day_start = equity
        open_clips: list[tuple[str, float, float]] = []  # symbol, notional, p_in
        braked = False
        for entry_bar in CLIP_ENTRIES:
            scores, vols = {}, {}
            for sym in strat.UNIVERSE:
                # Live bot's history deque carries yesterday's tail into
                # this morning; mirror that here.
                prior = prices[sym][day - 1][-12:] if day > 0 else []
                closes = prior + prices[sym][day][: entry_bar + 1]
                scores[sym] = strat.trend_score(closes)
                vols[sym] = strat.realized_vol(closes)
            # Trend-break exits + brake check on mark-to-market equity.
            still_open = []
            for symbol, notional, p_in in open_clips:
                mark = prices[symbol][day][entry_bar]
                if scores[symbol] < -0.004 or braked:
                    equity += notional * (mark * (1 - SLIPPAGE) / p_in - 1.0)
                else:
                    still_open.append((symbol, notional, p_in))
            open_clips = still_open
            mtm = equity + sum(
                n * (prices[s][day][entry_bar] / p - 1.0)
                for s, n, p in open_clips
            )
            if strat.day_brake(day_start, mtm):
                braked = True
                for symbol, notional, p_in in open_clips:
                    mark = prices[symbol][day][entry_bar]
                    equity += notional * (mark * (1 - SLIPPAGE) / p_in - 1.0)
                open_clips = []
                break
            held = frozenset(s for s, _, _ in open_clips)
            symbol = strat.pick_symbol(scores, vols, exclude=held)
            probe = symbol is None
            symbol = symbol or "SPY"
            if probe and symbol in held:
                continue
            gross_frac = sum(n for _, n, _ in open_clips) / equity
            notional = (strat.CLIP_MIN_USD if probe else
                        strat.clip_notional(equity, vols[symbol], gross_frac))
            if notional <= 0:
                continue
            p_in = prices[symbol][day][entry_bar] * (1 + SLIPPAGE)
            open_clips.append((symbol, notional, p_in))
        for symbol, notional, p_in in open_clips:   # flatten pre-close
            p_out = prices[symbol][day][FLATTEN_BAR] * (1 - SLIPPAGE)
            equity += notional * (p_out / p_in - 1.0)
        daily.append(equity / day_start - 1.0)
    return daily


def run_buy_hold(prices: dict[str, list[list[float]]]) -> list[float]:
    daily, prev_close = [], START["SPY"]
    for day in range(DAYS):
        close = prices["SPY"][day][-1]
        daily.append(close / prev_close - 1.0)
        prev_close = close
    return daily


def run_starter(prices: dict[str, list[list[float]]]) -> list[float]:
    """Starter logic: 15% equity target per symbol when fast MA > slow MA
    by >0.4% (checked on daily closes), else flat; held overnight."""
    symbols = ("SPY", "AAPL", "NVDA")
    closes = {s: [START[s]] for s in symbols}
    weights = {s: 0.0 for s in symbols}
    daily = []
    for day in range(DAYS):
        ret = 0.0
        for sym in symbols:
            prev = closes[sym][-1]
            close = prices[sym][day][-1]
            ret += weights[sym] * (close / prev - 1.0)
            closes[sym].append(close)
        turnover = 0.0
        for sym in symbols:
            hist = closes[sym]
            target = 0.0
            if len(hist) >= 12:
                fast = sum(hist[-4:]) / 4.0
                slow = sum(hist[-12:]) / 12.0
                if slow > 0 and (fast - slow) / slow > 0.004:
                    target = 0.15
            turnover += abs(target - weights[sym])
            weights[sym] = target
        daily.append(ret - turnover * SLIPPAGE)
    return daily


def stats(daily: list[float]) -> dict[str, float]:
    mu = sum(daily) / len(daily)
    return {
        "mppm10": strat.mppm10(daily),
        "total": math.prod(1.0 + r for r in daily) - 1.0,
        "maxdd": strat.max_drawdown(daily),
        "mu": mu,
        "sigma": math.sqrt(sum((r - mu) ** 2 for r in daily) / (len(daily) - 1)),
    }


def main() -> int:
    runners = {
        "Harbor Trend Capital": run_harbor,
        "Buy-and-hold SPY": run_buy_hold,
        "Starter MA 15%/name": run_starter,
    }
    agg: dict[str, list[dict[str, float]]] = {name: [] for name in runners}
    windows: dict[str, list[float]] = {name: [] for name in runners}
    for seed in SEEDS:
        prices = gen_tape(seed)
        for name, run in runners.items():
            daily = run(prices)
            agg[name].append(stats(daily))
            # The race is 5 sessions: distribution of 5-day MPPM10 over
            # rolling windows is the horizon that actually pays.
            for i in range(len(daily) - 4):
                windows[name].append(strat.mppm10(daily[i:i + 5]))
    print(f"Harbor Trend Capital backtest: {DAYS} synthetic days x "
          f"{len(SEEDS)} seeds, slippage={SLIPPAGE:.2%}/side (means below)")
    means: dict[str, dict[str, float]] = {}
    for name, rows in agg.items():
        means[name] = {k: sum(r[k] for r in rows) / len(rows) for k in rows[0]}
        m = means[name]
        print(f"{name:<22} MPPM10={m['mppm10']:+.4f}  total={m['total']:+.4%}  "
              f"maxDD={m['maxdd']:.4%}  daily_mu={m['mu']:+.5%}  "
              f"daily_sigma={m['sigma']:.5%}")
    harbor = agg["Harbor Trend Capital"]
    for base in ("Buy-and-hold SPY", "Starter MA 15%/name"):
        wins = sum(1 for h, b in zip(harbor, agg[base])
                   if h["mppm10"] > b["mppm10"])
        print(f"MPPM10 margin vs {base}: "
              f"{means['Harbor Trend Capital']['mppm10'] - means[base]['mppm10']:+.4f} "
              f"(ahead on {wins}/{len(SEEDS)} seeds)")
    print("5-session race horizon (rolling windows, all seeds):")
    for name in runners:
        w = sorted(windows[name])
        pos = sum(1 for x in w if x > 0) / len(w)
        print(f"{name:<22} P(MPPM10>0)={pos:.1%}  median={w[len(w) // 2]:+.4f}  "
              f"p5={w[int(len(w) * 0.05)]:+.4f}  p95={w[int(len(w) * 0.95)]:+.4f}")
    print("Note: Harbor's edge is variance control (<=5% gross intraday, "
          "flat overnight, brakes) — what gamma=10 rewards over 5 splits; "
          "bigger overnight sizing wins mean MPPM on a trending tape and "
          "loses the left tail.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

"""Harbor Trend Capital — shared strategy logic (stdlib only).

Low-volatility trend/momentum on SPY + large caps, vol-targeted tiny sizing,
intraday flat before the close, daily drawdown brake and profit lock.

Scoring context: annualized MPPM(gamma=10) over 5 NYSE daily splits. Gamma 10
penalizes variance steeply ((gamma/2)*sigma^2), so the dominant design choice
is position size as a tiny fraction of paper equity: a steady near-zero daily
return with near-zero variance beats a lottery-sized swing. Every cap below
exists to keep daily equity sigma in the low single-digit basis points.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
import math
from zoneinfo import ZoneInfo

NY = ZoneInfo("America/New_York")
UNIVERSE = ("SPY", "AAPL", "NVDA", "MSFT")

# --- Sizing caps (fractions of paper equity) --------------------------------
PER_POSITION_CAP = 0.02      # <= 2% of equity in any single name
GROSS_CAP = 0.05             # <= 5% of equity gross across all names
CLIP_FRAC = 0.018            # one scheduled clip targets ~1.8% of equity
                             # (just under the 2% cap; vol scale cuts it)
CLIP_MIN_USD = 200.0         # fallback / floor clip when equity is unknown
CLIP_MAX_USD = 500.0         # hard ceiling per clip when equity is unknown
VOL_TARGET_DAILY = 0.0008    # target daily equity sigma ~8bp at full gross

# --- Daily risk brakes (fractions of day-start equity) -----------------------
DD_BRAKE = 0.0030            # -0.30% day PnL: stop trading, flatten
PROFIT_LOCK = 0.0025         # +0.25% day PnL: flatten, lock the day
FLATTEN_BEFORE_CLOSE_MIN = 15

# --- NYSE calendar ------------------------------------------------------------
# Race sessions: Wed 23, Thu 24 (early close 13:00 NY), Mon 28, Tue 29,
# Wed 30 Dec 2026. Generic rules below also cover weekends/holidays so the
# bot never sends a stock order into a closed session (422 session_closed).
NYSE_HOLIDAYS = {
    date(2026, 12, 25), date(2027, 1, 1), date(2027, 1, 18),
    date(2027, 2, 15), date(2027, 4, 2), date(2027, 5, 31),
    date(2027, 6, 18), date(2027, 7, 5), date(2027, 9, 6),
    date(2027, 11, 25), date(2027, 12, 24),
}
NYSE_EARLY_CLOSE = {  # 13:00 NY close
    date(2026, 12, 24), date(2027, 11, 26), date(2027, 12, 23),
}
OPEN_T = time(9, 30)
CLOSE_T = time(16, 0)
EARLY_CLOSE_T = time(13, 0)


@dataclass(frozen=True)
class Session:
    day: date
    open_dt: datetime
    close_dt: datetime

    @property
    def flatten_dt(self) -> datetime:
        return self.close_dt - timedelta(minutes=FLATTEN_BEFORE_CLOSE_MIN)


def session_for(day: date) -> Session | None:
    """NYSE regular session for a date, or None on weekend/holiday."""
    if day.weekday() >= 5 or day in NYSE_HOLIDAYS:
        return None
    close_t = EARLY_CLOSE_T if day in NYSE_EARLY_CLOSE else CLOSE_T
    return Session(
        day=day,
        open_dt=datetime.combine(day, OPEN_T, tzinfo=NY),
        close_dt=datetime.combine(day, close_t, tzinfo=NY),
    )


def clip_windows(sess: Session) -> list[tuple[datetime, datetime]]:
    """Three staggered clip entries per session; exits at flatten.

    Clips are concurrent (distinct names, gross capped at 5%) and held to
    the flatten window or a trend break, so exposure-time captures intraday
    drift without overnight risk. Fills gate needs >=10 window fills and
    >=12 tagged orders over 5 sessions; 3 round trips/session = up to 30
    fills, so 1-2 missed or braked sessions still clear the gate. Entries
    scale with session length so the 24 Dec early close keeps all 3 clips.
    """
    start = sess.open_dt + timedelta(minutes=30)          # skip open auction noise
    end = sess.flatten_dt
    span = (end - start).total_seconds()
    return [
        (start + timedelta(seconds=span * (i / 3.0)), end)
        for i in range(3)
    ]


# --- Signal -------------------------------------------------------------------
def trend_score(closes: list[float]) -> float:
    """Fast/slow SMA spread, normalized. >0 uptrend, <0 downtrend."""
    if len(closes) < 12:
        return 0.0
    fast = sum(closes[-4:]) / 4.0
    slow = sum(closes[-12:]) / 12.0
    if slow <= 0.0:
        return 0.0
    return (fast - slow) / slow


def realized_vol(closes: list[float]) -> float:
    """Std-dev of log returns of the sample series (per-sample)."""
    if len(closes) < 3:
        return 0.0
    rets = [math.log(b / a) for a, b in zip(closes, closes[1:]) if a > 0 and b > 0]
    if len(rets) < 2:
        return 0.0
    mu = sum(rets) / len(rets)
    return math.sqrt(sum((r - mu) ** 2 for r in rets) / (len(rets) - 1))


def pick_symbol(scores: dict[str, float], vols: dict[str, float],
                exclude: frozenset[str] = frozenset()) -> str | None:
    """Strongest positive trend, mild vol penalty, SPY preferred on ties.

    At <=2% clip size the gamma=10 variance penalty is already negligible,
    so selection maximizes expected drift capture rather than Sharpe; vol
    only breaks near-ties. Returns None when no trend is clearly positive —
    the bot then runs a minimal SPY probe clip instead of paying turnover
    to force size into a flat/down tape.
    """
    best: str | None = None
    best_key = 0.0
    for sym in UNIVERSE:
        if sym in exclude:
            continue
        score = scores.get(sym, 0.0)
        if score <= 0.0005:
            continue
        key = score / (1.0 + 10.0 * vols.get(sym, 0.0))
        if sym == "SPY":
            key *= 1.15  # index first: lowest idiosyncratic variance
        if best is None or key > best_key:
            best, best_key = sym, key
    return best


def clip_notional(equity: float | None, vol: float, gross_used_frac: float) -> float:
    """Vol-targeted clip size in USD, hard-capped.

    With known equity: ~1.2% of equity, scaled down when realized vol is
    high, never above the 2% per-position cap, never pushing gross past 5%.
    Without equity: fixed small clip inside the $200-$500 fallback band.
    """
    if equity is None or not math.isfinite(equity) or equity <= 0:
        return CLIP_MIN_USD
    vol_scale = 1.0
    if vol > 0:
        # Per-sample vol -> rough daily vol for ~78 five-minute samples.
        daily_vol = vol * math.sqrt(78)
        if daily_vol > 0.01:
            vol_scale = max(0.25, 0.01 / daily_vol)
    notional = equity * CLIP_FRAC * vol_scale
    notional = min(notional, equity * PER_POSITION_CAP)
    room = equity * max(0.0, GROSS_CAP - gross_used_frac)
    notional = min(notional, room)
    if notional < CLIP_MIN_USD:
        # Keep clips meaningful for the fills gate, but only within caps:
        # if equity is so small that $200 breaches the gross cap, skip.
        return CLIP_MIN_USD if CLIP_MIN_USD <= room else 0.0
    return round(notional, 2)


def day_brake(day_start_equity: float, equity: float) -> str | None:
    """'dd' / 'lock' when a daily brake trips, else None."""
    if day_start_equity <= 0:
        return None
    pnl_frac = (equity - day_start_equity) / day_start_equity
    if pnl_frac <= -DD_BRAKE:
        return "dd"
    if pnl_frac >= PROFIT_LOCK:
        return "lock"
    return None


# --- Scoring proxy -------------------------------------------------------------
def mppm10(daily_returns: list[float], periods_per_year: int = 252) -> float:
    """Annualized MPPM(gamma=10) with rf=0, per the kit RULES formula."""
    if not daily_returns:
        return 0.0
    gamma = 10.0
    terms = []
    for r in daily_returns:
        if r <= -1.0:
            return -100.0  # ruin / liquidation
        terms.append((1.0 + r) ** (1.0 - gamma))
    mean_g = sum(terms) / len(terms)
    if mean_g <= 0:
        return -100.0
    return (periods_per_year / (1.0 - gamma)) * math.log(mean_g)


def max_drawdown(daily_returns: list[float]) -> float:
    equity, peak, worst = 1.0, 1.0, 0.0
    for r in daily_returns:
        equity *= 1.0 + r
        peak = max(peak, equity)
        worst = max(worst, 1.0 - equity / peak)
    return worst

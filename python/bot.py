"""Harbor Trend Capital — live bot for predicted-stocks-week-01 (stdlib only).

Runs on the entrant's own machine against https://api.predicted.gg (paper).
Endpoints used are exactly the starter's: GET /v1/account, GET /v1/positions,
POST /v1/orders. predicted.gg serves no market quotes, so prices come from an
external feed (PRICE_FEED_URL / REFERENCE_PRICES) or position mark_price;
without any price the bot still runs scheduled minimal SPY probe clips by
notional, so the fills gate never depends on a feed being up.

Design (MPPM gamma=10): tiny vol-targeted clips (<=2% equity/position,
<=5% gross), 3 scheduled round trips per NYSE session, flat 15 minutes
before the close (incl. the 24 Dec 13:00 NY early close), daily drawdown
brake (-0.30% -> flatten + stop) and profit lock (+0.25% -> flatten + stop).
Every race order is tagged client_order_id "mf1.<commit8>.<n>" with a
restart-safe sequence persisted to a state file before each send.

Environment (never commit keys):
  PREDICTED_API_KEY (or CT_API_KEY)  agent API key (live mode only)
  RACE_COMMIT8                       first 8 hex of submitted commit SHA
  PREDICTED_API_URL / CT_API_URL     default https://api.predicted.gg
  PRICE_FEED_URL                     external JSON price endpoint ({symbol})
  REFERENCE_PRICES                   "SPY=680.1,AAPL=270.5" or JSON map
  BOT_STATE_FILE                     default ~/.harbor-trend-capital-state.json
  POLL_INTERVAL_SEC                  default 60

Usage:
  python3 bot.py --dry-run   # no key needed: print the order plan
  python3 bot.py --once      # one cycle (dry plan when no key is set)
  python3 bot.py             # live loop across the race sessions
"""

from __future__ import annotations

import argparse
from collections import deque
from datetime import date, datetime, timezone
import json
import math
import os
from pathlib import Path
import re
import sys
import time
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import quote
from urllib.request import Request, urlopen

sys.path.insert(0, str(Path(__file__).resolve().parent))
import strategy as strat  # noqa: E402

COMMIT8_RE = re.compile(r"^[0-9a-f]{8}$", re.IGNORECASE)
ASSET_CLASS = "stock"
TIME_IN_FORCE = "day"
RACE_DAYS = [date(2026, 12, 23), date(2026, 12, 24), date(2026, 12, 28),
             date(2026, 12, 29), date(2026, 12, 30)]


def log(msg: str) -> None:
    print(f"[{datetime.now(timezone.utc).isoformat()}] {msg}", flush=True)


# --- API -----------------------------------------------------------------------
class Api:
    def __init__(self, base_url: str, api_key: str) -> None:
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key

    def call(self, path: str, payload: dict[str, Any] | None = None) -> dict[str, Any]:
        data = None if payload is None else json.dumps(payload).encode("utf-8")
        req = Request(
            f"{self.base_url}{path}",
            data=data,
            method="GET" if payload is None else "POST",
            headers={
                "Accept": "application/json",
                "Content-Type": "application/json",
                "Authorization": f"Bearer {self.api_key}",
            },
        )
        try:
            with urlopen(req, timeout=30) as resp:
                doc = json.loads(resp.read().decode("utf-8"))
                return doc if isinstance(doc, dict) else {}
        except HTTPError as exc:
            body = exc.read().decode("utf-8", errors="replace")
            raise RuntimeError(f"HTTP {exc.code} {path}: {body[:400]}") from exc


def parse_reference_prices() -> dict[str, float]:
    out: dict[str, float] = {}
    raw = os.environ.get("REFERENCE_PRICES", "").strip()
    if not raw:
        return out
    pairs: list[tuple[str, Any]] = []
    if raw.startswith("{"):
        doc = json.loads(raw)
        if isinstance(doc, dict):
            pairs = list(doc.items())
    else:
        for part in raw.split(","):
            if "=" in part:
                sym, val = part.split("=", 1)
                pairs.append((sym.strip(), val.strip()))
    for sym, val in pairs:
        try:
            num = float(val)
        except (TypeError, ValueError):
            continue
        if sym and math.isfinite(num) and num > 0:
            out[str(sym)] = num
    return out


# --- Persistent state (restart-safe seq, day bookkeeping) ----------------------
class State:
    def __init__(self, path: Path) -> None:
        self.path = path
        self.data: dict[str, Any] = {
            "seq": 0, "day": "", "day_start_equity": None,
            "braked_day": "", "clips": {}, "pending": None,
        }
        try:
            loaded = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                self.data.update(loaded)
        except (OSError, ValueError):
            pass

    def save(self) -> None:
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.data, indent=2) + "\n", encoding="utf-8")
        tmp.replace(self.path)

    def next_seq(self) -> int:
        # Persist BEFORE sending: a crash can waste a number, never reuse one.
        self.data["seq"] = int(self.data.get("seq", 0)) + 1
        self.save()
        return int(self.data["seq"])


# --- Bot ------------------------------------------------------------------------
class Bot:
    def __init__(self, api: Api, commit8: str, state: State) -> None:
        self.api = api
        self.commit8 = commit8
        self.state = state
        self.price_feed_url = os.environ.get("PRICE_FEED_URL", "").strip()
        self.reference_prices = parse_reference_prices()
        self.history: dict[str, deque[float]] = {
            s: deque(maxlen=64) for s in strat.UNIVERSE
        }

    # prices ---------------------------------------------------------------
    def price(self, symbol: str, mark: float | None) -> float | None:
        if self.price_feed_url:
            url = (self.price_feed_url.replace("{symbol}", quote(symbol, safe=""))
                   if "{symbol}" in self.price_feed_url else self.price_feed_url)
            try:
                req = Request(url, headers={"Accept": "application/json"})
                with urlopen(req, timeout=15) as resp:
                    doc = json.loads(resp.read().decode("utf-8"))
                if isinstance(doc, dict):
                    raw = doc.get(symbol) or doc.get("mid") or doc.get("last") \
                        or doc.get("price") or doc.get("bid")
                    if raw is not None and float(raw) > 0:
                        return float(raw)
            except (HTTPError, URLError, ValueError, TypeError):
                pass  # fall through to reference/mark; never block the schedule
        if symbol in self.reference_prices:
            return self.reference_prices[symbol]
        return mark if (mark is not None and mark > 0) else None

    # orders ---------------------------------------------------------------
    def send(self, payload: dict[str, Any]) -> bool:
        """POST one tagged order. Ambiguous failures keep the exact payload
        (same client_order_id) as pending and retry it verbatim next tick —
        idempotent by construction, never a duplicate with a fresh id."""
        try:
            accepted = self.api.call("/v1/orders", payload)
        except RuntimeError as exc:
            log(f"order {payload['client_order_id']} failed: {exc}")
            if "HTTP 4" in str(exc):
                return False  # definite rejection (e.g. session_closed): drop
            self.state.data["pending"] = payload
            self.state.save()
            return False
        order = accepted.get("order") if isinstance(accepted.get("order"), dict) else {}
        receipt = accepted.get("receipt") if isinstance(accepted.get("receipt"), dict) else {}
        log(f"{payload['side']} {payload['symbol']} "
            f"{payload.get('notional') or payload.get('qty')} "
            f"id={payload['client_order_id']} "
            f"order={receipt.get('order_id') or order.get('id') or ''} "
            f"status={order.get('status', 'accepted')}")
        if self.state.data.get("pending") == payload:
            self.state.data["pending"] = None
            self.state.save()
        return True

    def buy_clip(self, symbol: str, notional: float) -> bool:
        seq = self.state.next_seq()
        return self.send({
            "client_order_id": f"mf1.{self.commit8}.{seq}",
            "symbol": symbol, "asset_class": ASSET_CLASS, "side": "buy",
            "type": "market", "notional": f"{notional:.2f}",
            "time_in_force": TIME_IN_FORCE,
        })

    def sell_exact(self, symbol: str, qty: float) -> bool:
        if qty <= 0:
            return True
        seq = self.state.next_seq()
        return self.send({
            "client_order_id": f"mf1.{self.commit8}.{seq}",
            "symbol": symbol, "asset_class": ASSET_CLASS, "side": "sell",
            "type": "market", "qty": f"{qty:.6f}".rstrip("0").rstrip("."),
            "time_in_force": TIME_IN_FORCE,
        })

    def flatten(self, positions: dict[str, dict[str, Any]]) -> None:
        for sym, pos in sorted(positions.items()):
            qty = float(pos.get("qty") or 0.0)
            if qty > 0:
                self.sell_exact(sym, qty)

    # one tick ---------------------------------------------------------------
    def tick(self, now: datetime) -> None:
        sess = strat.session_for(now.date())
        if sess is None or now < sess.open_dt or now >= sess.close_dt:
            return  # market closed: stock orders would 422; stay silent
        pending = self.state.data.get("pending")
        if isinstance(pending, dict):
            self.send(pending)
            return
        account = self.api.call("/v1/account")
        equity_raw = account.get("equity")
        equity = float(equity_raw) if equity_raw is not None else None
        if equity is not None and (not math.isfinite(equity) or equity <= 0):
            equity = None
        pos_doc = self.api.call("/v1/positions")
        positions: dict[str, dict[str, Any]] = {}
        for item in pos_doc.get("items", []) or []:
            if isinstance(item, dict) and item.get("symbol"):
                positions[str(item["symbol"])] = item

        day_key = sess.day.isoformat()
        if self.state.data.get("day") != day_key:
            self.state.data.update({
                "day": day_key, "day_start_equity": equity, "clips": {},
            })
            self.state.save()
            log(f"session {day_key} open; day-start equity={equity}")
        day_start = self.state.data.get("day_start_equity")

        # Sample prices for the trend/vol signal.
        prices: dict[str, float | None] = {}
        for sym in strat.UNIVERSE:
            mark_raw = positions.get(sym, {}).get("mark_price")
            mark = float(mark_raw) if mark_raw is not None else None
            prices[sym] = self.price(sym, mark)
            if prices[sym] is not None:
                self.history[sym].append(prices[sym])  # type: ignore[arg-type]

        # Daily brakes first: flatten and stop for the day.
        if equity is not None and isinstance(day_start, (int, float)):
            brake = strat.day_brake(float(day_start), equity)
            if brake and self.state.data.get("braked_day") != day_key:
                log(f"{brake} brake tripped (equity {equity:.2f} vs start "
                    f"{float(day_start):.2f}); flattening, done for today")
                self.flatten(positions)
                self.state.data["braked_day"] = day_key
                self.state.save()
                return
            if self.state.data.get("braked_day") == day_key:
                self.flatten(positions)
                return

        # Intraday flat: no overnight risk, ever.
        if now >= sess.flatten_dt:
            if any(float(p.get("qty") or 0) > 0 for p in positions.values()):
                log("flatten window: selling all positions exact-qty")
                self.flatten(positions)
            return

        clips: dict[str, Any] = self.state.data.setdefault("clips", {})
        scores = {s: strat.trend_score(list(self.history[s])) for s in strat.UNIVERSE}
        vols = {s: strat.realized_vol(list(self.history[s])) for s in strat.UNIVERSE}
        gross_frac = 0.0
        if equity:
            marked = sum(
                abs(float(p.get("qty") or 0)) * (prices.get(s) or 0.0)
                for s, p in positions.items()
            ) / equity
            # Floor from entered clip notionals in case marks are missing.
            entered = sum(
                float(c.get("notional") or 0.0)
                for c in clips.values()
                if isinstance(c, dict) and not c.get("done")
            ) / equity
            gross_frac = max(marked, entered)
        held = frozenset(
            str(c.get("symbol")) for c in clips.values()
            if isinstance(c, dict) and not c.get("done") and c.get("entered")
        )

        for idx, (entry_dt, _exit_dt) in enumerate(strat.clip_windows(sess)):
            key = str(idx)
            clip = clips.get(key)
            if clip is None and entry_dt <= now < sess.flatten_dt:
                # Enter (catch-up allowed if the bot started mid-window).
                symbol = strat.pick_symbol(scores, vols, exclude=held)
                probe = symbol is None
                symbol = symbol or "SPY"
                if probe and symbol in held:
                    # Never stack a probe on a held name: exact-qty sells
                    # must stay attributable to one clip.
                    clips[key] = {"symbol": symbol, "done": True}
                    self.state.save()
                    return
                if probe:
                    # Probe is minimal, but never above the per-position
                    # cap when equity is known and small.
                    notional = strat.CLIP_MIN_USD if not equity else min(
                        strat.CLIP_MIN_USD, equity * strat.PER_POSITION_CAP)
                else:
                    notional = strat.clip_notional(
                        equity, vols.get(symbol, 0.0), gross_frac)
                if notional <= 0:
                    log(f"clip {idx}: sizing says skip (caps exhausted)")
                    clips[key] = {"symbol": symbol, "done": True}
                else:
                    ok = self.buy_clip(symbol, notional)
                    clips[key] = {"symbol": symbol, "notional": notional,
                                  "probe": probe, "entered": ok, "done": False}
                    log(f"clip {idx}: buy ${notional:.2f} {symbol}"
                        f"{' (probe)' if probe else ''} trend={scores[symbol]:+.4f}")
                self.state.save()
                return
            if isinstance(clip, dict) and not clip.get("done"):
                # Held to the flatten window; only a trend break exits early.
                symbol = str(clip.get("symbol", "SPY"))
                qty = float(positions.get(symbol, {}).get("qty") or 0.0)
                if qty > 0 and scores.get(symbol, 0.0) < -0.004:
                    self.sell_exact(symbol, qty)
                    log(f"clip {idx}: trend-break exit {symbol} qty={qty}")
                    clip["done"] = True
                    self.state.save()
                    return


# --- Dry-run plan ----------------------------------------------------------------
def dry_run(commit8: str) -> int:
    print("Harbor Trend Capital — dry-run order plan (no key, no orders sent)")
    print(f"universe={','.join(strat.UNIVERSE)} per-position cap="
          f"{strat.PER_POSITION_CAP:.0%} gross cap={strat.GROSS_CAP:.0%} "
          f"DD brake=-{strat.DD_BRAKE:.2%} profit lock=+{strat.PROFIT_LOCK:.2%}")
    for equity in (None, 10_000.0, 100_000.0):
        print(f"  clip notional at equity={equity}: "
              f"${strat.clip_notional(equity, 0.0, 0.0):.2f}")
    seq = 0
    for day in RACE_DAYS:
        sess = strat.session_for(day)
        if sess is None:
            print(f"{day}: no session")
            continue
        print(f"{day} session {sess.open_dt:%H:%M}-{sess.close_dt:%H:%M} NY, "
              f"flatten {sess.flatten_dt:%H:%M}")
        for idx, (entry_dt, exit_dt) in enumerate(strat.clip_windows(sess)):
            seq += 1
            print(f"  clip {idx}: {entry_dt:%H:%M} buy mf1.{commit8}.{seq} "
                  f"(best-trend name or SPY probe) -> sell exact qty "
                  f"mf1.{commit8}.{seq + 1} at flatten {exit_dt:%H:%M} "
                  f"or trend break")
            seq += 1
    print(f"planned tagged orders over 5 sessions: {seq} "
          f"(>=12 needed), planned fills up to {seq} (>=10 needed)")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="Harbor Trend Capital bot")
    parser.add_argument("--dry-run", action="store_true",
                        help="print the order plan; no key, no orders")
    parser.add_argument("--once", action="store_true",
                        help="run a single cycle and exit")
    args = parser.parse_args()

    commit8 = os.environ.get("RACE_COMMIT8", "").strip().lower()
    api_key = (os.environ.get("PREDICTED_API_KEY", "").strip()
               or os.environ.get("CT_API_KEY", "").strip())
    if args.dry_run or not api_key:
        if not api_key and not args.dry_run:
            log("no PREDICTED_API_KEY/CT_API_KEY set; showing dry-run plan")
        return dry_run(commit8 if COMMIT8_RE.match(commit8) else "00000000")
    if not COMMIT8_RE.match(commit8):
        print("RACE_COMMIT8 must be exactly 8 hex chars of the submitted "
              "commit SHA", file=sys.stderr)
        return 1
    base_url = (os.environ.get("PREDICTED_API_URL", "").strip()
                or os.environ.get("CT_API_URL", "").strip()
                or "https://api.predicted.gg")
    state_path = Path(os.environ.get(
        "BOT_STATE_FILE", "~/.harbor-trend-capital-state.json")).expanduser()
    bot = Bot(Api(base_url, api_key), commit8, State(state_path))
    poll = max(10, int(os.environ.get("POLL_INTERVAL_SEC", "60")))
    log(f"Harbor Trend Capital live: {base_url} commit8={commit8} "
        f"state={state_path} poll={poll}s")
    while True:
        try:
            bot.tick(datetime.now(strat.NY))
        except Exception as exc:  # keep the loop alive across API hiccups
            log(f"tick error: {exc}")
        if args.once:
            break
        time.sleep(poll)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

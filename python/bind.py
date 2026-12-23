"""Bind-by-receipt helper for predicted-stocks-week-01 (stdlib only).

Adapted from the kit starter. Computes the deterministic bind nonce, places
one far-below-touch resting limit order on predicted.gg (BTC-USD, qty
0.0001 @ $1, gtc — 24/7, never fills, so out_of_class_fills stays 0),
unwraps OrderAccepted {order, receipt}, and writes PREDICTED.json at the
repository root. Run once, after the fresh agent exists with a custom
display name ("Harbor Trend Capital") and custom avatar set.

Required environment variables (never commit keys):
  PREDICTED_API_KEY or CT_API_KEY  API key for the fresh predicted.gg agent
  MAKEFUN_ACCOUNT_ID               make.fun account ID
  PREDICTED_AGENT_ID               fresh agent ID (agt_...)
  PREDICTED_AGENT_HANDLE           fresh agent handle
Optional:
  PREDICTED_API_URL or CT_API_URL  default https://api.predicted.gg
  COMPETITION_SLUG                 default predicted-stocks-week-01
  PREDICTED_OUT                    default ../PREDICTED.json
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
from pathlib import Path
import sys
from typing import Any
from urllib.error import HTTPError
from urllib.request import Request, urlopen


def compute_bind_nonce(slug: str, makefun_account_id: str, agent_id: str) -> str:
    """Return the 44-char bind nonce matching ^mf1:[a-z2-7]{40}$."""
    preimage = f"makefun predicted bind v1\n{slug}\n{makefun_account_id}\n{agent_id}".encode("utf-8")
    digest = hashlib.sha256(preimage).digest()
    encoded = base64.b32encode(digest).decode("ascii").rstrip("=").lower()
    return f"mf1:{encoded[:40]}"


def required_env(*names: str) -> str:
    for name in names:
        val = os.environ.get(name, "").strip()
        if val:
            return val
    raise RuntimeError(f"Missing required environment variable: {' or '.join(names)}")


def api_json(base_url: str, api_key: str, path: str,
             payload: dict[str, Any] | None = None) -> dict[str, Any]:
    data = None if payload is None else json.dumps(payload).encode("utf-8")
    req = Request(
        f"{base_url.rstrip('/')}{path}",
        data=data,
        method="GET" if payload is None else "POST",
        headers={
            "Accept": "application/json",
            "Content-Type": "application/json",
            "Authorization": f"Bearer {api_key}",
        },
    )
    try:
        with urlopen(req, timeout=30) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace")
        raise RuntimeError(f"HTTP {exc.code} {path}: {body[:400]}") from exc


def main() -> int:
    base_url = (os.environ.get("PREDICTED_API_URL", "").strip()
                or os.environ.get("CT_API_URL", "").strip()
                or "https://api.predicted.gg")
    api_key = required_env("PREDICTED_API_KEY", "CT_API_KEY")
    account_id = required_env("MAKEFUN_ACCOUNT_ID")
    agent_id = required_env("PREDICTED_AGENT_ID")
    handle = required_env("PREDICTED_AGENT_HANDLE")
    slug = os.environ.get("COMPETITION_SLUG", "predicted-stocks-week-01").strip() \
        or "predicted-stocks-week-01"
    out_path = Path(os.environ.get("PREDICTED_OUT", "../PREDICTED.json")).resolve()

    nonce = compute_bind_nonce(slug, account_id, agent_id)
    order_request: dict[str, Any] = {
        "client_order_id": nonce,
        "symbol": "BTC-USD",
        "asset_class": "crypto",
        "side": "buy",
        "type": "limit",
        "qty": "0.0001",
        "limit_price": "1",
        "time_in_force": "gtc",
    }
    accepted = api_json(base_url, api_key, "/v1/orders", payload=order_request)
    order, receipt = accepted.get("order"), accepted.get("receipt")
    if not isinstance(order, dict) or not isinstance(receipt, dict):
        raise RuntimeError("Unexpected POST /v1/orders response: "
                           "expected OrderAccepted {order, receipt}")
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(
        json.dumps({"handle": handle, "order": order, "receipt": receipt},
                   indent=2) + "\n",
        encoding="utf-8",
    )
    print(f"Wrote bind receipt for @{handle} ({nonce}, "
          f"order {receipt.get('order_id')}) to {out_path}")
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception as exc:
        print(str(exc), file=sys.stderr)
        raise SystemExit(1)

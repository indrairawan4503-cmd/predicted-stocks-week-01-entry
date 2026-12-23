"""Sandbox entrypoint for predicted-stocks-week-01 (Harbor Trend Capital).

Copies PREDICTED.json from the repository root to /output/PREDICTED.json
(and to $MAKEFUN_OUTPUT_DIR/PREDICTED.json when that variable is set).
Offline, stdlib only, read-only safe, byte-identical across runs.
Live trading runs outside the sandbox via python/bot.py.
"""

from __future__ import annotations

import os
from pathlib import Path
import shutil
import sys

sys.path.insert(0, str(Path(__file__).resolve().parent))


def _source() -> Path:
    here = Path(__file__).resolve().parent
    candidate = here / "PREDICTED.json"
    if candidate.exists():
        return candidate
    bot_dir = Path(os.environ.get("MAKEFUN_BOT_DIR", "/bot"))
    return bot_dir / "PREDICTED.json"


def main() -> int:
    src = _source()
    destinations = [Path("/output")]
    env_out = os.environ.get("MAKEFUN_OUTPUT_DIR", "").strip()
    if env_out:
        destinations.append(Path(env_out))
    copied = False
    for out_dir in destinations:
        try:
            out_dir.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(src, out_dir / "PREDICTED.json")
            copied = True
        except OSError as exc:
            print(f"copy to {out_dir} failed: {exc}", file=sys.stderr)
    # Repo-root copy is a no-op safeguard; never fail the run on it.
    try:
        root_copy = Path(__file__).resolve().parent / "PREDICTED.json"
        if root_copy.resolve() != src.resolve():
            shutil.copyfile(src, root_copy)
    except OSError:
        pass
    return 0 if copied else 1


if __name__ == "__main__":
    raise SystemExit(main())

#!/usr/bin/env python3
"""
Generate per-coin live configs from live_configs/_template.ini.

Reads `eligible_coins.json` (output of check_csv_inventory.py), picks top N
by daily_volume_usd, and writes one `live_configs/<COIN>.ini` per coin with
COIN/ENV/BASE_BALANCE/LEVERAGE substituted.

Secrets are NOT written here — they're added at launch by start_live_coin.py
from live_configs/secrets.ini.

Usage:
    python scripts/generate_live_configs.py --top 20 --total-balance 500 --leverage 0.25

The defaults match the user's spec: $500 stack, 20 coins, leverage 0.25.
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
LIVE_DIR = PROJECT_ROOT / "live_configs"
TEMPLATE_PATH = LIVE_DIR / "_template.ini"


def main() -> int:
    ap = argparse.ArgumentParser(description="Generate per-coin live configs.")
    ap.add_argument("--eligible", default=str(PROJECT_ROOT / "eligible_coins.json"),
                    help="Path to eligible_coins.json")
    ap.add_argument("--top", type=int, default=20,
                    help="Top N coins by 24h volume to enable")
    ap.add_argument("--total-balance", type=float, default=500.0,
                    help="Total stack in USD")
    ap.add_argument("--leverage", type=float, default=0.25,
                    help="Per-coin leverage")
    ap.add_argument("--coins", default=None,
                    help="Comma-separated explicit list (overrides --top)")
    ap.add_argument("--out-dir", default=str(LIVE_DIR),
                    help="Output directory")
    ap.add_argument("--clean", action="store_true",
                    help="Delete previously-generated *.ini before writing")
    args = ap.parse_args()

    if not TEMPLATE_PATH.exists():
        print(f"ERROR: template not found: {TEMPLATE_PATH}")
        return 1

    template = TEMPLATE_PATH.read_text()
    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)

    # Resolve coin list
    if args.coins:
        coins = [c.strip().upper() for c in args.coins.split(",") if c.strip()]
        per_coin_balance = args.total_balance / len(coins)
    else:
        with open(args.eligible) as f:
            elig = json.load(f)
        ranked = sorted(elig["eligible"],
                        key=lambda x: x.get("daily_volume_usd", 0) or 0,
                        reverse=True)
        top = ranked[: args.top]
        coins = [c["coin"] for c in top]
        per_coin_balance = args.total_balance / max(len(coins), 1)

    if args.clean:
        # Delete old per-coin INIs (keep _template, secrets.example)
        protected = {"_template.ini", "secrets.ini", "secrets.ini.example", ".gitignore"}
        for f in out_dir.glob("*.ini"):
            if f.name not in protected:
                f.unlink()
                print(f"  removed {f.name}")

    print(f"Generating {len(coins)} live configs (per-coin balance = ${per_coin_balance:.2f}, "
          f"leverage = {args.leverage})...")

    for coin in coins:
        body = template.replace("{COIN}", coin)
        # Override numeric fields:
        body = body.replace(
            "LEVERAGE = 0.25",
            f"LEVERAGE = {args.leverage}",
        )
        body = body.replace(
            "BASE_BALANCE = 25",
            f"BASE_BALANCE = {per_coin_balance:.2f}",
        )
        out = out_dir / f"{coin}.ini"
        out.write_text(body)
        print(f"  wrote {out.name}")

    print(f"\nDone. Coins: {' '.join(coins)}")
    print(f"Per-coin balance: ${per_coin_balance:.2f}, leverage: {args.leverage}")
    return 0


if __name__ == "__main__":
    import sys
    sys.exit(main())

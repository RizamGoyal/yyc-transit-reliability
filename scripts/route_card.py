"""Print route report cards (from build_reports.py's JSON) in readable form.

Usage:
    python scripts/route_card.py MG 503 302
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path


def pct(x) -> str:
    return "  n/a" if x is None else f"{100 * x:5.1f}%"


def secs(x) -> str:
    return "n/a" if x is None else f"{x:+.0f}s"


def show(card: dict) -> None:
    o = card["overall"]
    w = card["window"]
    print(f"\n== {card['route']} {card['name'] or ''}  ({w['first']} to {w['last']}, {w['days']} days"
          f"{'' if card['ranked'] else ', NOT RANKED: too little data'})")
    print(f"  on time {pct(o.get('on_time'))} (range {pct(o.get('on_time_low')).strip()}-"
          f"{pct(o.get('on_time_high')).strip()})  early {pct(o.get('early'))}  late {pct(o.get('late'))}  "
          f"median {secs(o.get('median_delay_s'))}  p90 {secs(o.get('p90_delay_s'))}  n={o['n']:,}")
    if card.get("trips_scheduled"):
        print(f"  trips seen in GPS: {card['trips_seen']:,} of {card['trips_scheduled']:,} scheduled")
    print("  by direction:")
    for d in card["by_direction"]:
        head = str(d["headsign"] or "?")[:35]
        print(f"    {d['direction_id']} to {head:<35} on time {pct(d.get('on_time'))}  "
              f"early {pct(d.get('early'))}  late {pct(d.get('late'))}  n={d['n']:,}")
    print("  by time (weekdays unless noted):")
    for p in card["by_period"]:
        if p["n"]:
            print(f"    {p['label']:<32} on time {pct(p['on_time'])}  early {pct(p['early'])}  "
                  f"late {pct(p['late'])}  n={p['n']:,}")
    print("  worst timepoints:")
    for s in card["worst_timepoints"]:
        name = str(s["stop_name"] or "?")[:38]
        print(f"    {s['stop_id']:>6} {name:<38} on time {pct(s['on_time'])}  early {pct(s['early'])}  "
              f"late {pct(s['late'])}  median {secs(s['median_delay_s'])}  n={s['n']:,}")


def main() -> None:
    data = Path(os.environ.get("DATA_DIR", "data"))
    p = argparse.ArgumentParser()
    p.add_argument("routes", nargs="+")
    p.add_argument("--cards", type=Path, default=data / "site" / "data" / "routes")
    a = p.parse_args()
    for r in a.routes:
        f = a.cards / f"{r}.json"
        if not f.exists():
            print(f"\n== {r}: no report card (run scripts/build_reports.py first?)", file=sys.stderr)
            continue
        show(json.loads(f.read_text(encoding="utf-8")))


if __name__ == "__main__":
    main()

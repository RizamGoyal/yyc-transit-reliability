"""Build route report cards (JSON) from the nightly results, and print a check summary.

Usage:
    python scripts/build_reports.py               # last 28 complete days
    python scripts/build_reports.py --days 14

Reads data/results.db, data/results/stop_events/*.csv.gz and data/schedule.db.
Writes data/site/data/summary.json and data/site/data/routes/<route>.json.
"""

from __future__ import annotations

import argparse
import os
import sqlite3
import sys
from datetime import date
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from pipeline.reports import MIN_RANKED, WINDOW_DAYS, build_cards, load_window, write_cards


def pct(x) -> str:
    return "  n/a" if x is None else f"{100 * x:5.1f}%"


def line(r: dict) -> str:
    return (f"  {r['route']:<5} {pct(r['on_time'])}  (range {pct(r['on_time_low']).strip()}-"
            f"{pct(r['on_time_high']).strip()})  early {pct(r['early'])}  late {pct(r['late'])}  "
            f"n={r['n']:,}  {r['name'] or ''}")


def main() -> None:
    data = Path(os.environ.get("DATA_DIR", "data"))
    p = argparse.ArgumentParser()
    p.add_argument("--days", type=int, default=WINDOW_DAYS)
    p.add_argument("--until", type=date.fromisoformat, help="last service day to include (default: newest)")
    p.add_argument("--out", type=Path, default=data / "site" / "data")
    a = p.parse_args()

    results = sqlite3.connect(data / "results.db")
    sched = sqlite3.connect(data / "schedule.db")
    w = load_window(results, data / "results" / "stop_events", a.days, a.until)
    if not w.days:
        sys.exit("no complete processed days found in results.db")
    summary, cards = build_cards(w, sched)
    write_cards(summary, cards, a.out)

    s = summary["system"]
    print(f"window: {w.days[0]} to {w.days[-1]} ({len(w.days)} complete days)"
          + (f", skipped incomplete: {', '.join(w.skipped_incomplete)}" if w.skipped_incomplete else ""))
    print(f"system: {pct(s['on_time'])} on time, early {pct(s['early'])}, late {pct(s['late'])}, "
          f"{s['n']:,} timepoint departures measured")
    routes = {r["route"]: r for r in summary["routes"]}
    n_ranked = sum(r["ranked"] for r in routes.values())
    print(f"routes: {len(routes)} with data, {n_ranked} ranked (>= {MIN_RANKED} departures)")
    print("\nlowest on time (ranked):")
    for rt in summary["lowest_ranked"]:
        print(line(routes[rt]))
    print("\nhighest on time (ranked):")
    for rt in summary["highest_ranked"]:
        print(line(routes[rt]))
    print(f"\nwrote {a.out / 'summary.json'} and {len(cards)} route files")


if __name__ == "__main__":
    main()

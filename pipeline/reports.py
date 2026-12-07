"""Route report cards from the nightly results.

Measure: departures from timepoints (the stops the schedule marks timepoint=1), excluding
each trip's last stop. On time = 1 minute early to 5 minutes late. Only complete days
(no missing GPS hours) in the window are used.

Honesty rules built in:
- Every on-time % carries a 95% confidence range (Wilson interval). With few departures
  the range is wide, and the report says so instead of implying precision.
- Routes with fewer than MIN_RANKED measured departures in the window are reported but
  never ranked "best" or "worst": with little data, a bad month can be bad luck.
- "Trips seen" is trips with any GPS / trips scheduled. A trip missing from GPS could be
  cancelled OR a bus with its GPS off, so it's never called "cancelled" here.
"""

from __future__ import annotations

import json
import math
import sqlite3
from dataclasses import dataclass
from datetime import date
from pathlib import Path

import numpy as np
import pandas as pd

from pipeline.match import TZ
from pipeline.schedule import version_for

WINDOW_DAYS = 28
MIN_RANKED = 200          # measured timepoint departures needed to be ranked
MIN_STOP_DEPARTURES = 30  # for a timepoint to appear in "worst timepoints"
EARLY_S, LATE_S = -60, 300

# Scheduled departure time (Calgary local hour) -> period, for weekdays.
PERIODS = [
    ("am_peak", 6, 9, "Morning peak (6 to 9 a.m.)"),
    ("midday", 9, 15, "Midday (9 a.m. to 3 p.m.)"),
    ("pm_peak", 15, 18, "Afternoon peak (3 to 6 p.m.)"),
    ("evening", 18, 22, "Evening (6 to 10 p.m.)"),
]
OTHER_PERIOD = ("night", "Early morning & late night")

EVENT_COLS = {"service_date": "string", "route_short_name": "string", "trip_id": "string",
              "direction_id": "Int64", "stop_sequence": "Int64", "stop_id": "string", "timepoint": "Int64",
              "scheduled_dep_ts": "float64", "departure_ts": "float64"}


def wilson(k: int, n: int, z: float = 1.96) -> tuple[float | None, float | None]:
    """95% confidence range for a proportion k/n (Wilson score interval)."""
    if n == 0:
        return None, None
    p = k / n
    denom = 1 + z * z / n
    centre = (p + z * z / (2 * n)) / denom
    half = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / denom
    return max(0.0, centre - half), min(1.0, centre + half)


def otp(delays: pd.Series) -> dict:
    """On-time stats for departure delays (seconds); unmeasured (NaN) ones are ignored."""
    d = delays.dropna().to_numpy(dtype=float)
    n = len(d)
    if n == 0:
        return {"n": 0}
    early = int((d < EARLY_S).sum())
    late = int((d > LATE_S).sum())
    on = n - early - late
    lo, hi = wilson(on, n)
    return {"n": n, "on_time": on / n, "on_time_low": lo, "on_time_high": hi,
            "early": early / n, "late": late / n,
            "median_delay_s": float(np.median(d)), "p90_delay_s": float(np.percentile(d, 90))}


@dataclass
class Window:
    days: list[str]              # complete service days used, oldest first
    skipped_incomplete: list[str]
    timepoints: pd.DataFrame     # one row per timepoint departure (last stop excluded)
    route_days: pd.DataFrame     # results.db summaries for those days


def complete_days(results: sqlite3.Connection, n_days: int, until: date | None = None) -> tuple[list, list]:
    rows = results.execute("SELECT service_date, info FROM days ORDER BY service_date").fetchall()
    good, bad = [], []
    for d, info in rows:
        if until and d > until.isoformat():
            continue
        (good if json.loads(info).get("hours_missing", 1) == 0 else bad).append(d)
    good = good[-n_days:]
    bad = [d for d in bad if not good or d >= good[0]]
    return good, bad


def load_window(results: sqlite3.Connection, events_dir: Path, n_days: int = WINDOW_DAYS,
                until: date | None = None) -> Window:
    days, skipped = complete_days(results, n_days, until)
    frames = []
    for d in days:
        f = events_dir / f"{d}.csv.gz"
        if not f.exists():
            continue
        ev = pd.read_csv(f, usecols=list(EVENT_COLS), dtype=EVENT_COLS)
        last = ev.groupby("trip_id")["stop_sequence"].transform("max")
        frames.append(ev[(ev["timepoint"] == 1) & (ev["stop_sequence"] != last)])
    tp = pd.concat(frames, ignore_index=True) if frames else pd.DataFrame(columns=list(EVENT_COLS))
    tp["delay_s"] = tp["departure_ts"] - tp["scheduled_dep_ts"]
    local = pd.to_datetime(tp["scheduled_dep_ts"], unit="s", utc=True).dt.tz_convert(TZ)
    tp["hour"] = local.dt.hour
    tp["weekend"] = pd.to_datetime(tp["service_date"]).dt.day_of_week >= 5
    rd = pd.read_sql_query(
        f"SELECT * FROM route_days WHERE service_date IN ({','.join('?' * len(days))})", results, params=days
    ) if days else pd.DataFrame()
    return Window(days, skipped, tp, rd)


def _period(hour: pd.Series) -> pd.Series:
    out = pd.Series(OTHER_PERIOD[0], index=hour.index)
    for key, lo, hi, _ in PERIODS:
        out[(hour >= lo) & (hour < hi)] = key
    return out


def _schedule_labels(sched: sqlite3.Connection, day: date) -> tuple[dict, dict, dict]:
    """Route long names, stop names, and the most common headsign per (route, direction)."""
    v = version_for(sched, day)
    names = dict(sched.execute("SELECT route_short_name, route_long_name FROM routes WHERE version=?", (v,)))
    stops = dict(sched.execute("SELECT stop_id, stop_name FROM stops WHERE version=?", (v,)))
    heads = {}
    for route, direction, headsign, _ in sched.execute(
        "SELECT r.route_short_name, t.direction_id, t.trip_headsign, COUNT(*) AS n FROM trips t "
        "JOIN routes r ON r.version=t.version AND r.route_id=t.route_id WHERE t.version=? "
        "GROUP BY 1, 2, 3 ORDER BY n", (v,)):
        heads[(route, direction)] = headsign  # ordered by count: the most common wins
    return names, stops, heads


def build_cards(w: Window, sched: sqlite3.Connection) -> tuple[dict, dict[str, dict]]:
    """Returns (summary, {route: card})."""
    tp, rd = w.timepoints, w.route_days
    names, stops, heads = _schedule_labels(sched, date.fromisoformat(w.days[-1])) if w.days else ({}, {}, {})
    tp = tp.assign(period=_period(tp["hour"]))
    system = otp(tp["delay_s"])
    cards = {}
    service = rd.groupby("route")[["trips_scheduled", "trips_with_gps"]].sum() if len(rd) else pd.DataFrame()
    quality = rd.groupby("route")["loo_abs_p50"].median() if len(rd) else pd.Series(dtype=float)
    for route, g in tp.groupby("route_short_name"):
        route = str(route)
        overall = otp(g["delay_s"])
        wk = g[~g["weekend"]]
        by_period = [{"key": k, "label": label, **otp(wk.loc[wk["period"] == k, "delay_s"])}
                     for k, _, _, label in PERIODS]
        by_period.append({"key": OTHER_PERIOD[0], "label": OTHER_PERIOD[1],
                          **otp(wk.loc[wk["period"] == OTHER_PERIOD[0], "delay_s"])})
        by_period.append({"key": "weekend", "label": "Weekends (all day)",
                          **otp(g.loc[g["weekend"], "delay_s"])})
        by_dir = [{"direction_id": int(dr), "headsign": heads.get((route, int(dr))), **otp(gd["delay_s"])}
                  for dr, gd in g.groupby("direction_id") if pd.notna(dr)]
        stop_rows = []
        for stop_id, gs in g.groupby("stop_id"):
            s = otp(gs["delay_s"])
            if s["n"] >= MIN_STOP_DEPARTURES:
                stop_rows.append({"stop_id": str(stop_id), "stop_name": stops.get(str(stop_id)), **s})
        stop_rows.sort(key=lambda r: r["on_time"])
        daily = [{"date": str(d), **otp(gd["delay_s"])} for d, gd in g.groupby("service_date")]
        sv = service.loc[route] if route in service.index else None
        cards[route] = {
            "route": route, "name": names.get(route),
            "window": {"first": w.days[0], "last": w.days[-1], "days": len(w.days)},
            "ranked": overall["n"] >= MIN_RANKED,
            "timepoint_departures_scheduled": len(g),
            "measured_share": overall["n"] / len(g) if len(g) else None,
            "overall": overall, "by_period": by_period, "by_direction": by_dir,
            "worst_timepoints": stop_rows[:5], "daily": daily,
            "trips_scheduled": int(sv["trips_scheduled"]) if sv is not None else None,
            "trips_seen": int(sv["trips_with_gps"]) if sv is not None else None,
            "accuracy_median_s": float(quality[route]) if route in quality.index and pd.notna(quality[route])
            else None,
        }
    ranked = sorted((c for c in cards.values() if c["ranked"]), key=lambda c: c["overall"]["on_time"])
    summary = {
        "window": {"first": w.days[0] if w.days else None, "last": w.days[-1] if w.days else None,
                   "days": len(w.days), "skipped_incomplete_days": w.skipped_incomplete},
        "definition": "Departures from timepoints, excluding each trip's last stop; on time = 1 min early "
                      "to 5 min late. Buses only (CTrain isn't in the real-time vehicle feed).",
        "system": system,
        "min_ranked_departures": MIN_RANKED,
        "routes": [{"route": c["route"], "name": c["name"], "ranked": c["ranked"], **{
            k: c["overall"].get(k) for k in ("n", "on_time", "on_time_low", "on_time_high", "early", "late",
                                             "median_delay_s")},
            "trips_scheduled": c["trips_scheduled"], "trips_seen": c["trips_seen"]}
            for c in sorted(cards.values(), key=lambda c: (len(c["route"]), c["route"]))],
        "lowest_ranked": [c["route"] for c in ranked[:10]],
        "highest_ranked": [c["route"] for c in ranked[::-1][:10]],
    }
    return summary, cards


def _clean(o):
    """JSON-safe: NaN -> None, numpy scalars -> Python."""
    if isinstance(o, dict):
        return {k: _clean(v) for k, v in o.items()}
    if isinstance(o, list):
        return [_clean(v) for v in o]
    if isinstance(o, (np.floating, float)):
        return None if math.isnan(o) else float(o)
    if isinstance(o, np.integer):
        return int(o)
    return o


def write_cards(summary: dict, cards: dict[str, dict], out_dir: Path) -> None:
    (out_dir / "routes").mkdir(parents=True, exist_ok=True)
    for route, card in cards.items():
        (out_dir / "routes" / f"{route}.json").write_text(json.dumps(_clean(card), ensure_ascii=False))
    (out_dir / "summary.json").write_text(json.dumps(_clean(summary), ensure_ascii=False, indent=1))

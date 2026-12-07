"""Where do buses actually stand still near a stop, compared with the stop's official location?

Usage:
    python scripts/stop_dwell.py data/positions/2026-11-23 data/positions/2026-11-24 \\
        --date 2026-11-23 --stop 4589 --routes MG 503

Why: departure = "first time the bus is 30 m past the stop". If buses really wait further
along than the stop's coordinates (long platforms, terminal bays), they count as departed
while still standing there, and departures read early. A stopped bus reports the same
position repeatedly, so those repeats show where buses actually wait.

Prints a histogram of standing time by distance from the official stop point (negative =
before it, positive = after it), and the median measured departure delay at the stop.
"""

from __future__ import annotations

import argparse
import sqlite3
import sys
from collections import defaultdict
from datetime import date
from pathlib import Path

import numpy as np
import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from pipeline.arrivals import (
    DEPART_PAST_M,
    _shape,
    _stop_times,
    build_track,
    clean_vehicle_ts,
    crossing_times,
    measure_lag,
    stop_distances,
)
from pipeline.match import TZ, check_match_rate, match_trips
from pipeline.positions import load_positions

BIN_M = 20
WINDOW = (-160, 260)


def main() -> None:
    p = argparse.ArgumentParser()
    p.add_argument("days", nargs="+", type=Path)
    p.add_argument("--date", required=True, type=date.fromisoformat)
    p.add_argument("--stop", required=True)
    p.add_argument("--routes", nargs="+", required=True)
    p.add_argument("--db", type=Path, default=Path("data/schedule.db"))
    a = p.parse_args()

    db = sqlite3.connect(a.db)
    m = match_trips(load_positions(a.days), db)
    check_match_rate(m, db)
    m, _ = clean_vehicle_ts(m)
    lag_s, _ = measure_lag(m)
    sel = m[m["service_active"] & (m["service_date"] == a.date) & m["route_short_name"].isin(a.routes)].copy()
    sel["t"] = sel["vehicle_ts"].astype("Float64").fillna(
        (sel["feed_ts"].astype(float) - lag_s).astype("Float64")).astype(float)
    midnight = pd.Timestamp(a.date).tz_localize(TZ).timestamp()

    dwell = defaultdict(float)          # offset bin -> seconds standing
    per_trip_center, dep_delays, trips_at_stop, off_line = [], [], 0, None
    for (version, trip_id), g in sel.groupby(["version", "trip_id"], observed=True):
        st = _stop_times(db, str(version), str(trip_id))
        idx = np.flatnonzero(st["stop_id"].astype(str).to_numpy() == a.stop)
        if len(idx) == 0:
            continue
        line = _shape(db, str(version), str(g["shape_id"].iloc[0]))
        sd = stop_distances(st["stop_lat"], st["stop_lon"], line)
        if off_line is None:
            _, offs = line.candidates(float(st["stop_lat"].iloc[idx[0]]), float(st["stop_lon"].iloc[idx[0]]))
            off_line = float(offs.min())
        stale = g["vehicle_ts"].notna() & g.duplicated(["vehicle_id", "vehicle_ts"])
        tr = build_track(g.loc[~stale, ["t", "lat", "lon"]], line, keep_repeats=True)
        for k in idx:
            if np.isnan(sd[k]):
                continue
            trips_at_stop += 1
            dep = crossing_times(tr, np.array([sd[k] + DEPART_PAST_M]))[0]
            sched = st["departure_s"].iloc[k]
            if not np.isnan(dep) and pd.notna(sched):
                dep_delays.append(dep - (midnight + float(sched)))
            # Standing = consecutive points at the same spot; time until the bus next moves.
            weights, offsets = [], []
            for i in range(len(tr.t) - 1):
                if abs(tr.raw_d[i + 1] - tr.raw_d[i]) < 1.0:
                    off = tr.raw_d[i] - sd[k]
                    if WINDOW[0] <= off < WINDOW[1]:
                        dt = tr.t[i + 1] - tr.t[i]
                        dwell[int(np.floor(off / BIN_M)) * BIN_M] += dt
                        weights.append(dt)
                        offsets.append(off)
            if weights:
                per_trip_center.append(float(np.average(offsets, weights=weights)))

    print(f"stop {a.stop}, routes {', '.join(a.routes)}, {a.date}: {trips_at_stop} trip visits")
    if off_line is not None:
        print(f"official stop point is {off_line:.0f} m from the route line")
    total = sum(dwell.values())
    if not total:
        sys.exit("no standing time recorded near this stop")
    print(f"\nstanding time by distance from the official stop point ({BIN_M} m bins):")
    for b in range(WINDOW[0], WINDOW[1], BIN_M):
        s = dwell.get(b, 0.0)
        mark = "  <- 'departed' line" if b <= DEPART_PAST_M < b + BIN_M else ""
        print(f"  {b:+5d} to {b + BIN_M:+5d} m  {s / 60:7.1f} min  {'#' * int(60 * s / total)}{mark}")
    beyond = sum(v for b, v in dwell.items() if b >= DEPART_PAST_M)
    print(f"\nstanding time beyond the {DEPART_PAST_M:.0f} m 'departed' line: {100 * beyond / total:.0f}%")
    if per_trip_center:
        print(f"typical standing spot (median over {len(per_trip_center)} trips): "
              f"{np.median(per_trip_center):+.0f} m from the official stop point")
    if dep_delays:
        d = np.array(dep_delays)
        print(f"measured departures: {len(d)}, median {np.median(d):+.0f}s, "
              f"early (< -60 s) {100 * (d < -60).mean():.0f}%")


if __name__ == "__main__":
    main()

"""Turn GPS pings into stop arrival times, and measure how accurate that is.

Per trip:
1. Pings are sorted by time. A ping's time is the vehicle's own GPS timestamp when the
   feed provides one, otherwise the feed snapshot time (which can trail the real fix).
   Repeats of the exact same position keep only the FIRST occurrence: without a vehicle
   timestamp we can't tell a stale repeat from a bus standing still, and the first
   occurrence is the right one for *arrival*. (So we measure arrivals, not departures.)
2. Each ping is snapped onto the route shape ("metres along the route"), always at or
   ahead of the previous ping. Pings far off the line, or implying an impossible speed,
   are dropped.
3. Distance is made non-decreasing (running max), so GPS jitter backwards at a stop
   can't create a second "arrival".
4. Arrival at a stop = the moment the bus first reaches the stop's distance, linearly
   interpolated between the ping before and the ping after. If those two pings are more
   than MAX_GAP_S apart, or the trip's data starts after the stop, there's no estimate.

Departures: a second track keeps repeated positions (a bus standing at a stop reports
the same coordinates), and departure = first time the bus is DEPART_PAST_M past the stop.
For buses that send their own timestamp, stale repeats are removed first; for buses that
don't, a stale repeat looks like standing still, so their departures can read slightly
late. The report shows the two groups separately so that bias is visible.

Validation (leave-one-out): for pings that sit right at a stop, hide the ping, predict
its time from its neighbours, compare. Hiding a ping doubles the gap the interpolation
has to bridge, so this error is pessimistic compared with normal use.
"""

from __future__ import annotations

import sqlite3
from collections import defaultdict
from dataclasses import dataclass

import numpy as np
import pandas as pd

from pipeline.geometry import Polyline
from pipeline.match import TZ

MAX_OFF_M = 50.0         # ping farther than this from the route line is ignored
STOP_MAX_OFF_M = 100.0   # stops can sit a bit off the drawn line
BACK_TOL_M = 30.0        # GPS jitter allowed backwards before a ping is discarded
MAX_SPEED_MS = 35.0      # 126 km/h; anything faster between pings is a bad fix
MAX_GAP_S = 120.0        # longest gap we'll interpolate across
LOO_NEAR_STOP_M = 15.0   # a ping this close to a stop counts as "at the stop"
DEPART_PAST_M = 30.0     # "departed" = first time the bus is this far past where buses stand at the stop
CAL_BEFORE_M = 50.0      # standing within this far before a stop counts toward calibrating it...
CAL_AFTER_M = 150.0      # ...and this far after (also capped at half the distance to the next stop)
CAL_MIN_TRIPS = 5        # buses that must have stood at a stop before its standing spot is trusted
WINDOW_BEFORE_S = 1800   # pings more than 30 min before the trip's scheduled start are ignored
WINDOW_AFTER_S = 5400    # ...or more than 90 min after its scheduled end (stale trip IDs reused later)
RUN_GAP_S = 900          # silence longer than this splits a trip's pings into separate runs
DEFAULT_LAG_S = 15.0     # feed time minus GPS fix time, used if a day has too few fixes to measure
TS_MAX_AGE_S = 300       # a GPS fix may be up to 5 min older than the feed snapshot...
TS_SKEW_S = 30           # ...or up to 30 s newer (clock skew)
TS_BROKEN_S = 86400      # more than a day off (or newer than skew allows): the bus's clock is wrong


@dataclass
class Track:
    t: np.ndarray       # unix seconds
    d: np.ndarray       # metres along route, non-decreasing
    raw_d: np.ndarray   # metres along route before the running max
    dropped: int        # pings discarded (off route, backwards, too fast)


def build_track(pings: pd.DataFrame, line: Polyline, *, keep_repeats: bool = False) -> Track:
    """pings: one trip's rows with columns t, lat, lon (any order).

    keep_repeats=False (arrivals): a run of identical positions keeps only its first ping.
    keep_repeats=True (departures): identical positions are kept, so a bus standing at a
    stop stays visible until it moves. Callers should already have removed stale repeats
    they can identify (same vehicle timestamp).
    """
    p = pings.sort_values("t", kind="stable")
    if not keep_repeats:
        same = (p["lat"] == p["lat"].shift()) & (p["lon"] == p["lon"].shift())
        p = p[~same]
    ts: list[float] = []
    ds: list[float] = []
    dropped = 0  # repeats of the same position are merged, not counted as dropped
    prev_d, prev_t = -np.inf, None
    for t, lat, lon in zip(p["t"].to_numpy(float), p["lat"].to_numpy(float), p["lon"].to_numpy(float),
                           strict=True):
        if np.isnan(lat) or np.isnan(lon):
            dropped += 1
            continue
        # Only search as far ahead as the bus could physically have got since the last ping.
        reach = prev_d + MAX_SPEED_MS * (t - prev_t) if ts else None
        hit = line.locate(lat, lon, after=max(prev_d, 0.0) if ts else 0.0, max_off=MAX_OFF_M,
                          back_tol=BACK_TOL_M if ts else 0.0, until=reach)
        if hit is None:
            dropped += 1
            continue
        d = hit[0]
        if prev_t is not None and t > prev_t and (d - prev_d) / (t - prev_t) > MAX_SPEED_MS:
            dropped += 1
            continue
        if prev_t is not None and t == prev_t:
            continue
        ts.append(t)
        ds.append(d)
        prev_d, prev_t = max(prev_d, d), t
    raw = np.array(ds, dtype=float)
    return Track(np.array(ts, dtype=float), np.maximum.accumulate(raw) if len(raw) else raw, raw, dropped)


def stop_distances(stop_lat, stop_lon, line: Polyline) -> np.ndarray:
    """Distance along the line for each stop (trip order); NaN if a stop can't be placed.

    Stops are placed together, not one at a time: each stop has one candidate per pass of
    the line near it, and we choose one candidate per stop so that stops never go
    backwards (beyond BACK_TOL_M) and the total distance from the line is smallest.
    Placing greedily breaks on out-and-back routes, where a return-leg stop on the other
    side of the street is also close to the outbound leg.
    """
    cands = [line.passes(lat, lon, STOP_MAX_OFF_M) for lat, lon in zip(stop_lat, stop_lon, strict=True)]
    n = len(cands)
    out = np.full(n, np.nan)
    placed = [k for k in range(n) if len(cands[k][0])]
    if not placed:
        return out
    # cost[c] = best total offset for paths ending at candidate c of the last placed stop.
    cost = cands[placed[0]][1].copy()
    back: list[np.ndarray] = [np.full(len(cost), -1)]
    kept = [placed[0]]
    for k in placed[1:]:
        prev_along = cands[kept[-1]][0]
        along, off = cands[k]
        valid = along[:, None] >= prev_along[None, :] - BACK_TOL_M      # [cand, prev]
        total = np.where(valid, cost[None, :], np.inf)
        best_prev = np.argmin(total, axis=1)
        new_cost = total[np.arange(len(along)), best_prev] + off
        if np.isinf(new_cost).all():
            continue  # this stop can't sit in order with the others: leave it unplaced
        cost, kept = new_cost, [*kept, k]
        back.append(best_prev)
    c = int(np.argmin(cost))
    for j in range(len(kept) - 1, -1, -1):
        out[kept[j]] = cands[kept[j]][0][c]
        c = int(back[j][c])
    return out


def crossing_times(track: Track, targets: np.ndarray, max_gap: float = MAX_GAP_S) -> np.ndarray:
    """Time the track first reaches each target distance (NaN if not observable)."""
    t, d = track.t, track.d
    out = np.full(len(targets), np.nan)
    if len(t) < 2:
        return out
    for k, target in enumerate(targets):
        if np.isnan(target):
            continue
        j = int(np.searchsorted(d, target, side="left"))  # first index with d >= target
        if j == 0 or j >= len(d):
            continue  # data starts after the stop, or never reaches it
        i = j - 1
        if t[j] - t[i] > max_gap:
            continue
        out[k] = t[i] + (target - d[i]) / (d[j] - d[i]) * (t[j] - t[i])
    return out


def leave_one_out(track: Track, stop_ds: np.ndarray, max_gap: float = 2 * MAX_GAP_S) -> np.ndarray:
    """Prediction errors (seconds, predicted - actual) for pings within LOO_NEAR_STOP_M of a stop."""
    t, d = track.t, track.d
    stops = np.sort(stop_ds[~np.isnan(stop_ds)])
    errors = []
    if len(stops) == 0:
        return np.array(errors)
    for i in range(1, len(t) - 1):
        nearest = stops[np.clip(np.searchsorted(stops, d[i]), 1, len(stops)) - 1 :][:2]
        if np.min(np.abs(nearest - d[i])) > LOO_NEAR_STOP_M:
            continue
        if d[i + 1] <= d[i - 1] or t[i + 1] - t[i - 1] > max_gap:
            continue
        pred = t[i - 1] + (d[i] - d[i - 1]) / (d[i + 1] - d[i - 1]) * (t[i + 1] - t[i - 1])
        errors.append(pred - t[i])
    return np.array(errors, dtype=float)


# ---------------------------------------------------------------------------
# One route, one service day
# ---------------------------------------------------------------------------

def _shape(db: sqlite3.Connection, version: str, shape_id: str) -> Polyline:
    rows = db.execute(
        "SELECT shape_pt_lat, shape_pt_lon FROM shapes WHERE version=? AND shape_id=? "
        "ORDER BY shape_pt_sequence",
        (version, shape_id),
    ).fetchall()
    return Polyline.from_latlon([r[0] for r in rows], [r[1] for r in rows])


def _stop_times(db: sqlite3.Connection, version: str, trip_id: str) -> pd.DataFrame:
    return pd.read_sql_query(
        "SELECT st.stop_sequence, st.stop_id, st.arrival_s, st.departure_s, st.timepoint, "
        "s.stop_lat, s.stop_lon "
        "FROM stop_times st JOIN stops s ON s.version = st.version AND s.stop_id = st.stop_id "
        "WHERE st.version=? AND st.trip_id=? ORDER BY st.stop_sequence",
        db, params=(version, trip_id),
    )


def _stop_times_many(db: sqlite3.Connection, version: str, trip_ids: list[str]) -> dict[str, pd.DataFrame]:
    """Stop times for many trips in a few queries (one query per trip cost ~40 s a day)."""
    out: dict[str, pd.DataFrame] = {}
    for i in range(0, len(trip_ids), 500):  # stay under SQLite's limit on query parameters
        chunk = trip_ids[i : i + 500]
        df = pd.read_sql_query(
            "SELECT st.trip_id, st.stop_sequence, st.stop_id, st.arrival_s, st.departure_s, st.timepoint, "
            "s.stop_lat, s.stop_lon "
            "FROM stop_times st JOIN stops s ON s.version = st.version AND s.stop_id = st.stop_id "
            f"WHERE st.version=? AND st.trip_id IN ({','.join('?' * len(chunk))}) "
            "ORDER BY st.trip_id, st.stop_sequence",
            db, params=(version, *chunk),
        )
        for trip_id, g in df.groupby("trip_id", sort=False):
            out[str(trip_id)] = g.drop(columns="trip_id").reset_index(drop=True)
    return out


def best_run(track: Track, sched_mid_ts: float) -> tuple[float, float, int]:
    """Split an ON-ROUTE track wherever it has no on-route ping for more than RUN_GAP_S, and
    return the time range (lo, hi) of the part whose middle is closest to the trip's
    scheduled middle, plus how many track points fell outside it.

    Why: a bus sometimes reports an old trip ID again on a later run, or keeps the trip ID
    while off the route for a long time (garage, detour) and then comes back. Without
    this, the later pings get stitched onto the real trip and look like stops served
    hours late. Splitting on the on-route track (not raw pings) catches both cases; the
    track must keep repeated positions so a long dwell at a stop isn't mistaken for a gap.
    """
    t = track.t
    if len(t) == 0:
        return -np.inf, np.inf, 0
    run = np.concatenate([[0], np.cumsum(np.diff(t) > RUN_GAP_S)])
    if run[-1] == 0:
        return -np.inf, np.inf, 0
    best = min(range(run[-1] + 1), key=lambda r: abs(np.median(t[run == r]) - sched_mid_ts))
    keep = run == best
    return float(t[keep].min()), float(t[keep].max()), int((~keep).sum())


def clean_vehicle_ts(rows: pd.DataFrame) -> tuple[pd.DataFrame, dict]:
    """Check each bus's own GPS timestamp against the feed snapshot time.

    - 0-5 min older (up to 30 s newer for clock skew): normal, kept.
    - 5 min to 1 day older: the POSITION is stale (an old fix repeated). Row dropped:
      neither timestamp says when the bus was really there.
    - More than a day off, or newer than the skew allows: the bus's CLOCK is broken but
      the position is current. Timestamp discarded; feed time minus the lag is used.

    Why: on Nov 25 2026 the City's feed sent 1987-dated timestamps for ~14 hours on most
    buses. Trusting them put every ping decades in the past and turned the whole day's
    results into nonsense (75% "early"). Returns (cleaned rows, counts).
    """
    lag = (rows["feed_ts"].astype("float64") - rows["vehicle_ts"].astype("Float64")).astype("float64")
    has = lag.notna()
    stale = has & (lag > TS_MAX_AGE_S) & (lag <= TS_BROKEN_S)
    broken = has & ((lag > TS_BROKEN_S) | (lag < -TS_SKEW_S))
    out = rows[~stale.to_numpy()].copy()
    out.loc[broken[~stale].to_numpy(), "vehicle_ts"] = pd.NA
    counts = {"rows_with_vehicle_ts": int(has.sum()), "vehicle_ts_stale_dropped": int(stale.sum()),
              "vehicle_ts_broken": int(broken.sum())}
    return out, counts


def standing_points(track: Track) -> tuple[np.ndarray, np.ndarray]:
    """(distance along route, seconds) for each moment a bus stood still: consecutive points
    at the same spot (a stopped bus reports the same position), weighted by time until it moved."""
    if len(track.t) < 2:
        return np.array([]), np.array([])
    still = np.abs(np.diff(track.raw_d)) < 1.0
    return track.raw_d[:-1][still], np.diff(track.t)[still]


def stop_windows(sd: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    """Per stop, the stretch of route whose standing counts toward that stop."""
    gaps = np.diff(sd)
    before = np.minimum(CAL_BEFORE_M, np.r_[np.inf, gaps] / 2)
    after = np.minimum(CAL_AFTER_M, np.r_[gaps, np.inf] / 2)
    return np.nan_to_num(before, nan=CAL_BEFORE_M), np.nan_to_num(after, nan=CAL_AFTER_M)


def weighted_median(values: np.ndarray, weights: np.ndarray) -> float:
    order = np.argsort(values)
    cw = np.cumsum(weights[order])
    return float(values[order][np.searchsorted(cw, cw[-1] / 2)])


def calibrate_stops(samples: dict[str, list]) -> dict[str, float]:
    """stop_id -> metres past the official stop point where buses actually stand.

    Buses typically stop 20-55 m past a stop's official coordinate (the coordinate marks
    the pole; a 12-18 m bus pulls to the front of the bay, and its GPS antenna is somewhere
    along its length). With a fixed "30 m past the official point = departed" rule, a bus
    standing at the platform already counts as departed, so departures read early: at
    78th Avenue N Station, half of route 503's departures read 1+ minutes early that way.
    samples: stop_id -> [(offsets array, seconds array), ...] one entry per trip that stood there.
    Stops with fewer than CAL_MIN_TRIPS such trips aren't calibrated (official point used).
    """
    out = {}
    for stop_id, per_trip in samples.items():
        if len(per_trip) < CAL_MIN_TRIPS:
            continue
        off = np.concatenate([o for o, _ in per_trip])
        w = np.concatenate([x for _, x in per_trip])
        out[stop_id] = float(np.clip(weighted_median(off, w), 0.0, CAL_AFTER_M))
    return out


def measure_lag(rows: pd.DataFrame, min_fixes: int = 200) -> tuple[float, int]:
    """Median of (feed time - GPS fix time) over the first appearance of each fix.
    Returns (lag seconds, number of fixes); DEFAULT_LAG_S if there are too few."""
    has = rows[rows["vehicle_ts"].notna()]
    first = has.groupby(["vehicle_id", "vehicle_ts"], observed=True)["feed_ts"].min().reset_index()
    lag = (first["feed_ts"] - first["vehicle_ts"]).astype(float)
    lag = lag[(lag >= -TS_SKEW_S) & (lag <= TS_MAX_AGE_S)]  # only plausible fixes (see clean_vehicle_ts)
    if len(lag) < min_fixes:
        return DEFAULT_LAG_S, len(lag)
    return float(lag.median()), len(lag)


def route_day_arrivals(
    matched: pd.DataFrame, db: sqlite3.Connection, lag_s: float = 0.0
) -> tuple[pd.DataFrame, np.ndarray, dict]:
    """matched: output of match_trips filtered to the trips to process (service_active rows).
    lag_s: subtracted from feed time for pings without their own GPS timestamp.
    Returns (one row per trip stop with arrival and departure, leave-one-out errors, counters)."""
    m = matched.copy()
    feed_t = m["feed_ts"].astype(float) - lag_s
    m["t"] = m["vehicle_ts"].astype("Float64").fillna(feed_t.astype("Float64")).astype(float)
    in_window = m["service_s"].between(m["trip_start_s"] - WINDOW_BEFORE_S,
                                       m["trip_end_s"] + WINDOW_AFTER_S)
    shapes: dict[tuple[str, str], Polyline] = {}
    stop_cache: dict[tuple, np.ndarray] = {}  # trips sharing a shape + stop pattern share placements
    stats = {"trips": 0, "trips_no_shape": 0, "pings": len(m),
             "pings_outside_window": int((~in_window).sum()), "pings_other_run": 0, "trips_split": 0,
             "pings_dropped": 0, "stops_unplaced": 0}
    m = m[in_window]
    rows, loo, dep_tracks = [], [], []
    standing: dict[str, list] = defaultdict(list)  # stop_id -> per-trip standing samples
    stop_times: dict[str, dict[str, pd.DataFrame]] = {}
    for version, ids in m.groupby("version", observed=True)["trip_id"]:
        stop_times[str(version)] = _stop_times_many(db, str(version), sorted({str(t) for t in ids.dropna()}))
    groups = m.groupby(["version", "trip_id", "service_date"], sort=False, observed=True)
    for (version, trip_id, service_date), g in groups:
        stats["trips"] += 1
        shape_id = g["shape_id"].iloc[0]
        if pd.isna(shape_id):
            stats["trips_no_shape"] += 1
            continue
        key = (version, shape_id)
        if key not in shapes:
            shapes[key] = _shape(db, version, shape_id)
        line = shapes[key]

        midnight = pd.Timestamp(service_date).tz_localize(TZ).timestamp()
        stale = g["vehicle_ts"].notna() & g.duplicated(["vehicle_id", "vehicle_ts"])
        fresh = g.loc[~stale, ["t", "lat", "lon"]]
        sched_mid = midnight + (g["trip_start_s"].iloc[0] + g["trip_end_s"].iloc[0]) / 2
        dep_track = build_track(fresh, line, keep_repeats=True)
        lo, hi, n_other = best_run(dep_track, sched_mid)
        stats["pings_other_run"] += n_other
        stats["trips_split"] += int(n_other > 0)
        if n_other:  # split: rebuild the departure track from the kept run only
            g = g[g["t"].between(lo, hi)]
            fresh = fresh[fresh["t"].between(lo, hi)]
            dep_track = build_track(fresh, line, keep_repeats=True)
        # (Not split, ~97% of trips: the track used to look for splits IS the departure track.)

        track = build_track(g[["t", "lat", "lon"]], line)
        stats["pings_dropped"] += track.dropped

        st = stop_times[str(version)].get(str(trip_id))
        if st is None:
            st = _stop_times(db, str(version), str(trip_id))
        pattern = (version, shape_id, tuple(st["stop_id"]))
        if pattern not in stop_cache:
            stop_cache[pattern] = stop_distances(st["stop_lat"], st["stop_lon"], line)
        sd = stop_cache[pattern]
        stats["stops_unplaced"] += int(np.isnan(sd).sum())
        loo.append(leave_one_out(track, sd))

        # Where did this bus stand still near each stop? (for calibrating stop positions)
        pts_d, pts_w = standing_points(dep_track)
        if len(pts_d):
            before, after = stop_windows(sd)
            for k, stop_id in enumerate(st["stop_id"].astype(str)):
                if np.isnan(sd[k]):
                    continue
                near = (pts_d >= sd[k] - before[k]) & (pts_d < sd[k] + after[k])
                if near.any():
                    standing[stop_id].append((pts_d[near] - sd[k], pts_w[near]))

        arr_s = st["arrival_s"].astype("Float64").fillna(st["departure_s"].astype("Float64")).astype(float)
        dep_s = st["departure_s"].astype("Float64").fillna(st["arrival_s"].astype("Float64")).astype(float)
        rows.append(pd.DataFrame({
            "service_date": service_date, "trip_id": trip_id,
            "route_short_name": g["route_short_name"].iloc[0], "direction_id": g["direction_id"].iloc[0],
            "own_timestamp": bool(g["vehicle_ts"].notna().mean() > 0.5),
            "stop_sequence": st["stop_sequence"], "stop_id": st["stop_id"], "timepoint": st["timepoint"],
            "stop_dist_m": sd,
            "scheduled_ts": midnight + arr_s, "actual_ts": crossing_times(track, sd),
            "scheduled_dep_ts": midnight + dep_s,
        }))
        dep_tracks.append(dep_track)

    # Second pass: departures, measured past where buses actually stand at each stop.
    stand = calibrate_stops(standing)
    stats["stops_calibrated"] = len(stand)
    for frame, dep_track in zip(rows, dep_tracks, strict=True):
        offset = frame["stop_id"].astype(str).map(stand).fillna(0.0).to_numpy(dtype=float)
        frame["stop_offset_m"] = offset
        frame["departure_ts"] = crossing_times(dep_track, frame["stop_dist_m"].to_numpy(dtype=float)
                                               + offset + DEPART_PAST_M)
    out = pd.concat(rows, ignore_index=True) if rows else pd.DataFrame()
    if len(out):
        out["delay_s"] = out["actual_ts"] - out["scheduled_ts"]
        out["dep_delay_s"] = out["departure_ts"] - out["scheduled_dep_ts"]
    return out, (np.concatenate(loo) if loo else np.array([])), stats

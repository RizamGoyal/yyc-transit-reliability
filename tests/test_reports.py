import json
import sqlite3
from datetime import datetime

import pandas as pd
import pytest
from test_schedule import make_zip

from pipeline.match import TZ
from pipeline.reports import MIN_RANKED, build_cards, load_window, otp, wilson, write_cards
from pipeline.results import EVENT_COLUMNS, SCHEMA
from pipeline.schedule import load_schedule, open_db


def ts(day, h, m=0):
    y, mo, d = map(int, day.split("-"))
    return datetime(y, mo, d, h, m, tzinfo=TZ).timestamp()


def make_results(tmp_path, days):
    """days: {date: (hours_missing, [event rows])}. Event rows are dicts with EVENT_COLUMNS keys."""
    db = sqlite3.connect(tmp_path / "results.db")
    db.executescript(SCHEMA)
    out = tmp_path / "events"
    out.mkdir()
    for d, (missing, rows) in days.items():
        db.execute("INSERT INTO days VALUES (?, ?, ?)", (d, "x", json.dumps({"hours_missing": missing})))
        db.execute("INSERT INTO route_days (service_date, route, trips_scheduled, trips_with_gps, "
                   "loo_abs_p50) VALUES (?, '3', 10, 9, 15.0)", (d,))
        pd.DataFrame(rows, columns=EVENT_COLUMNS).to_csv(out / f"{d}.csv.gz", index=False)
    db.commit()
    return db, out


def trip(day, trip_id, h, delays, route="3"):
    """A trip with one timepoint per delay (seconds; None = not measured) plus a last stop."""
    rows = []
    for i, dl in enumerate([*delays, 0]):
        sched = ts(day, h, i)
        rows.append({"service_date": day, "route_short_name": route, "trip_id": trip_id, "direction_id": 0,
                     "own_timestamp": False, "stop_sequence": i + 1, "stop_id": f"{1000 + i}", "timepoint": 1,
                     "scheduled_ts": sched, "actual_ts": sched, "scheduled_dep_ts": sched,
                     "departure_ts": None if dl is None else sched + dl})
    return rows


def test_wilson_interval():
    lo, hi = wilson(80, 100)
    assert 0.70 < lo < 0.80 < hi < 0.88
    assert wilson(0, 0) == (None, None)
    assert wilson(10, 10)[1] == pytest.approx(1.0)


def test_otp_counts_bands():
    s = otp(pd.Series([-120, -60, 0, 300, 301, None]))
    assert s["n"] == 5 and s["early"] == pytest.approx(1 / 5) and s["late"] == pytest.approx(1 / 5)
    assert s["on_time"] == pytest.approx(3 / 5)


def test_window_excludes_incomplete_days_and_last_stops(tmp_path):
    db, ev = make_results(tmp_path, {
        "2026-11-23": (0, trip("2026-11-23", "A", 7, [0, 400])),     # one on time, one late (+ last stop)
        "2026-11-24": (5, trip("2026-11-24", "B", 7, [-200, -200])),  # incomplete day: ignored
        "2026-11-25": (0, trip("2026-11-25", "C", 16, [0, None])),    # second not measured
    })
    w = load_window(db, ev)
    assert w.days == ["2026-11-23", "2026-11-25"] and w.skipped_incomplete == ["2026-11-24"]
    assert len(w.timepoints) == 4                                       # last stops excluded
    assert otp(w.timepoints["delay_s"])["n"] == 3


def test_cards_periods_ranking_and_json(tmp_path):
    sched = open_db(tmp_path / "schedule.db")
    load_schedule(make_zip(tmp_path / "2026-11-19_abcd1234.zip"), sched)
    rows = []
    for k in range(MIN_RANKED // 2 + 1):  # route 3: plenty of departures, morning peak, 50% on time
        rows += trip("2026-11-23", f"M{k}", 7, [0, 400])
    rows += trip("2026-11-23", "Q1", 12, [0, 0], route="7")  # route 7: too little data to rank
    db, ev = make_results(tmp_path, {"2026-11-23": (0, rows)})
    summary, cards = build_cards(load_window(db, ev), sched)
    c3, c7 = cards["3"], cards["7"]
    assert c3["ranked"] and not c7["ranked"]
    assert c3["overall"]["on_time"] == pytest.approx(0.5)
    am = next(p for p in c3["by_period"] if p["key"] == "am_peak")
    assert am["n"] == c3["overall"]["n"]
    assert c3["name"] == "Sandstone/Elbow Drive"  # from the schedule
    assert c3["trips_scheduled"] == 10 and c3["trips_seen"] == 9
    assert summary["lowest_ranked"] == ["3"]
    write_cards(summary, cards, tmp_path / "site")
    loaded = json.loads((tmp_path / "site" / "routes" / "3.json").read_text())
    assert loaded["overall"]["n"] == c3["overall"]["n"]
    assert json.loads((tmp_path / "site" / "summary.json").read_text())["system"]["n"] > 0

"""Today view checks: run with  python -m tests.test_today  from the project root."""
import json
import os
import tempfile
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

os.environ["PLUGS_PATH"] = os.path.join(tempfile.mkdtemp(), "plugs.json")

from app import config, today            # noqa: E402
from app.db import DB                     # noqa: E402

TZ = ZoneInfo("Europe/London")


class FakeLive:
    def __init__(self, hours):
        self.today = {"hours": hours}


def main():
    json.dump({"groups": [{"key": "lab", "name": "Lab", "devices": [{"id": "sensor.nas", "name": "NAS"}]}],
               "heating": {"switch_date": None, "devices": []}}, open(os.environ["PLUGS_PATH"], "w"))
    cfg = config.load(os.path.join(os.path.dirname(__file__), "..", "config", "config.example.yaml"))
    cfg["live"] = dict(cfg["live"], grid_power="sensor.grid", heat_pump_power="sensor.hp")
    cfg["tariffs"]["electricity"] = [{"from": date(2020, 1, 1), "unit_rate": 0.25, "standing_charge": 0.48}]
    db = DB(":memory:")
    now = datetime.now(TZ)
    start_y = datetime.combine(now.date() - timedelta(days=1), datetime.min.time(), TZ)
    last_full = now.replace(minute=0, second=0, microsecond=0) - timedelta(hours=2)   # HA hasn't filed the last hour yet
    rows = {"sensor.grid": [], "sensor.hp": [], "sensor.nas": []}
    t = start_y
    while t < last_full:
        ts = int(t.timestamp())
        rows["sensor.grid"].append(("sensor.grid", ts, 500.0))
        rows["sensor.hp"].append(("sensor.hp", ts, 100.0))
        rows["sensor.nas"].append(("sensor.nas", ts, 40.0))
        t += timedelta(hours=1)
    for sid, r in rows.items():
        db.upsert_hourly(sid, "power", "W", r)
    # live buckets for the hour HA hasn't filed and the current hour
    b1 = int(last_full.timestamp())                       # filed late by HA: a full live bucket
    b_mid = b1 + 3600                                       # the previous hour, also only in live
    b2 = int(now.replace(minute=0, second=0, microsecond=0).timestamp())   # the current hour, partly done
    secs = (now - now.replace(minute=0, second=0, microsecond=0)).total_seconds()
    full = {"seconds": 3600, "house": 0.6, "heat_pump": 0.1, "rest": 0.46, "grid": 0.6, "solar": 0, "battery": 0,
            "groups": {"lab": 0.04}, "devices": {}, "has_grid": True}
    hours = {str(b1): full, str(b_mid): full,
             str(b2): {"seconds": secs, "house": 0.6 * secs / 3600, "heat_pump": 0.1 * secs / 3600, "rest": 0.46 * secs / 3600,
                       "grid": 0.6 * secs / 3600, "solar": 0, "battery": 0, "groups": {"lab": 0.04 * secs / 3600}, "devices": {}, "has_grid": True}}
    out = today.build(cfg, db, FakeLive(hours))
    T, Y = out["today"], out["yesterday_same_time"]
    elapsed_h = (now - now.replace(hour=0, minute=0, second=0, microsecond=0)).total_seconds() / 3600
    print("as of", out["as_of"], "| elapsed", round(elapsed_h, 2), "| today covered", T["covered_hours"], "| yday covered", Y["covered_hours"])
    print("today kWh", T["kwh"], "house", T["house"], "cost", T["cost"])
    print("yday  kWh", Y["kwh"], "house", Y["house"])
    srcs = [h["kwh"] is not None for h in T["hours"]]
    assert all(srcs), "every hour so far has a figure (stats or live)"
    # stats hours: 0.5 kWh house each; live hours 0.6 kWh/h
    assert abs(T["covered_hours"] - elapsed_h) < 0.05, (T["covered_hours"], elapsed_h)
    assert abs(Y["covered_hours"] - elapsed_h) < 0.05
    assert abs(Y["house"] - 0.5 * elapsed_h) < 0.01, Y["house"]
    assert abs(T["kwh"]["rest"] + T["kwh"]["lab"] + T["kwh"]["heating_elec"] - T["house"]) < 0.01
    assert abs(T["cost"]["standing"] - 0.48 * elapsed_h / 24) < 0.001
    assert len(out["yesterday"]["hours"]) == 24 or len(out["yesterday"]["hours"]) in (23, 25)
    print("ALL OK")


if __name__ == "__main__":
    main()

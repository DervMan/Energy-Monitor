"""Fill a database with a plausible two years of made-up data, to try the dashboard without
OVO or Home Assistant:

    DB_PATH=/tmp/demo/tracker.db python -m tests.demo_data
    DB_PATH=/tmp/demo/tracker.db CONFIG_PATH=config/config.example.yaml HA_TOKEN= python -m app.main

The page then runs on http://localhost:8080 (set ovo.enabled / home_assistant.enabled to
false in the config you use so the sync loop doesn't try to reach them).
"""
from __future__ import annotations

import json
import math
import os
import random
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

from app.db import DB

PLUGS = {
    "groups": [
        {"key": "home_lab", "name": "Home lab", "devices": [
            {"id": "sensor.garage_unifi_ups_real_power", "name": "Garage comms cab (UniFi UPS)", "multiplier": 1.08},
            {"id": "sensor.qnap_smart_plug_9_current_power", "name": "Den UPS (QNAP and kit)",
             "inside": "Den (entire office)"}]},
        {"key": "home_working", "name": "Home Working", "devices": [
            {"id": "sensor.den_den_entire_office_plug_3_current_consumption", "name": "Den (entire office)"}]},
        {"key": "general_stuff", "name": "General Stuff", "devices": [
            {"id": "sensor.fridge_freezer_current_power", "name": "Fridge/Freezer"},
            {"id": "sensor.sony_tv_current_power", "name": "Sony TV"},
            {"id": "sensor.bathroom_towel_rail_current_power", "name": "Bathroom Towel Rail"}]},
    ],
    "heating": {"switch_date": None,
                "devices": [{"id": "sensor.heat_pump_shelly_energy", "name": "Heat pump"}]},
}
WATTS = {"Garage comms cab (UniFi UPS)": 62, "Den UPS (QNAP and kit)": 45, "Den (entire office)": 55,
         "Fridge/Freezer": 38, "Sony TV": 20, "Bathroom Towel Rail": 35}


def main():
    db_path = os.environ.get("DB_PATH", "/tmp/demo/tracker.db")
    db = DB(db_path)
    tz = ZoneInfo("Europe/London")
    rnd = random.Random(3)
    today = datetime.now(tz).date()
    switch = today - timedelta(days=40)
    PLUGS["heating"]["switch_date"] = switch.isoformat()
    Path(db_path).parent.joinpath("plugs.json").write_text(json.dumps(PLUGS, indent=2))
    start = date(today.year - 2, 1, 1)
    plug_from = today - timedelta(days=150)
    devs = [d for g in PLUGS["groups"] for d in g["devices"]]
    weather = 0.0
    d = start
    while d <= today:
        doy = d.timetuple().tm_yday
        weather = 0.7 * weather + rnd.gauss(0, 2.0)
        t = 10.8 - 6.8 * math.cos(2 * math.pi * (doy - 18) / 365) + weather
        hdd = max(0.0, 15.5 - t)
        ds = d.isoformat()
        db.upsert_weather([(ds, t, t - 4, t + 4)])
        lab = sum(WATTS.values()) * 24 / 1000
        heat_pump = 0.0
        if d < switch:
            gas = 4.8 + 4.6 * hdd + rnd.gauss(0, 2.5)
            elec = 7.5 + lab * 0.9 + 0.05 * hdd + rnd.gauss(0, 1)
        else:
            gas = None
            heat_pump = max(0.0, 4.6 * 0.85 * hdd / 3.1 + rnd.gauss(0, 0.6))
            elec = 7.5 + lab * 0.9 + 4.8 * 0.85 + heat_pump + rnd.gauss(0, 1)
        if d < today:   # OVO publishes the next day
            rows = [(ds, "ovo", "electricity", max(0.0, elec), None)]
            if gas is not None:
                rows.append((ds, "ovo", "gas", max(0.0, gas), None))
            db.upsert_readings(rows)
            db.upsert_rates([(ds, "electricity", 0.266 if d.year > 2025 else 0.245, 0.5368, "ovo"),
                             (ds, "gas", 0.0634 if d.year > 2025 else 0.0590, 0.2982, "ovo")])
        if d >= plug_from:
            for h in range(24):
                dt = datetime(d.year, d.month, d.day, h, tzinfo=tz)
                if dt > datetime.now(tz) - timedelta(hours=1):
                    break
                ts = int(dt.astimezone(timezone.utc).timestamp())
                for dev in devs:
                    w = WATTS[dev["name"]] * (1 + rnd.gauss(0, .05))
                    if dev["name"] == "Den (entire office)":
                        w += WATTS["Den UPS (QNAP and kit)"]          # the office plug sees the QNAP too
                        w += 0 if (d.weekday() >= 5 or not 8 <= h < 18) else 60
                    db.upsert_hourly(dev["id"], "power", "W", [(dev["id"], ts, w / dev.get("multiplier", 1))])
                db.upsert_hourly("sensor.heat_pump_shelly_energy", "energy", "kWh",
                                 [("sensor.heat_pump_shelly_energy", ts, heat_pump / 24 if d >= switch else 0.00001)])
        d += timedelta(days=1)
    print(f"demo data written to {db_path} (switch {switch})")


if __name__ == "__main__":
    main()

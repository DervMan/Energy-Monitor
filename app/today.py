"""Today so far, hour by hour, against yesterday up to the same time.

OVO's meter data only arrives the next day, so this is built from what Home Assistant
measures: the grid clamp (whole house), the heat pump clamp and the plugs. Finished hours
come from the hourly statistics; hours Home Assistant hasn't filed yet (and the current
hour) come from the live engine's per-hour buckets.

Gas isn't measured live, so while the gas boiler still heats the house the totals are
electricity only, and the page says so.
"""
from __future__ import annotations

from collections import defaultdict
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

from . import analysis
from . import plugs as plug_store
from .sources.plugs import device_kwh


def _hours(start: datetime, end: datetime):
    t = start
    while t < end:
        yield t
        t += timedelta(hours=1)


def build(cfg: dict, db, live) -> dict:
    tz = ZoneInfo(cfg["timezone"])
    now = datetime.now(tz)
    today = now.date()
    yday = today - timedelta(days=1)
    lv = cfg.get("live") or {}
    state = plug_store.load(cfg)
    groups = state["groups"]
    devs = [d for g in groups for d in g["devices"]]
    children = defaultdict(list)
    for d in devs:
        if d["inside"]:
            children[d["inside"]].append(d)
    hp_id = lv.get("heat_pump_power") or next((d["id"] for d in state["heating"]["devices"]), None)
    live_ids = {k: lv.get(k) for k in ("grid_power", "solar_power", "battery_power")}
    ids = {d["id"] for d in devs} | {hp_id} | set(live_ids.values())
    kinds = db.stat_kinds()
    data = defaultdict(dict)
    since = int(datetime.combine(yday, datetime.min.time(), tz).timestamp())
    for stat, ts, v in db.hourly(sorted(i for i in ids if i)):
        if ts >= since:
            data[stat][ts] = v
    plain = {"multiplier": 1.0, "nominal_w": None}

    def kwh(dev, ts):
        v = data.get(dev["id"], {}).get(ts) if dev.get("id") else None
        return None if v is None else device_kwh(kinds.get(dev["id"]), v, 1, dev, scale_to_day=False)

    def net(dev, ts):
        v = kwh(dev, ts)
        return None if v is None else max(0.0, v - sum(kwh(c, ts) or 0 for c in children.get(dev["name"], [])))

    def sensor(key, ts, invert=False):
        sid = live_ids.get(key)
        if not sid:
            return None
        v = kwh({"id": sid, **plain}, ts)
        return -v if (v is not None and invert) else v

    has_grid = bool(live_ids["grid_power"])
    hp_outside = bool(lv.get("heat_pump_outside_grid_clamp"))
    buckets = (live.today.get("hours") or {}) if live else {}

    def hour(ts: int):
        """kWh by part for one hour: from the hourly statistics, else the live bucket, else None."""
        grid = sensor("grid_power", ts, bool(lv.get("grid_invert")))
        hp = kwh({"id": hp_id, **plain}, ts) if hp_id else None
        g = {}
        for grp in groups:
            vals = [net(d, ts) for d in grp["devices"]]
            if any(v is not None for v in vals):
                g[grp["key"]] = sum(v or 0 for v in vals)
        if grid is not None or (not has_grid and (g or hp is not None)):
            solar = sensor("solar_power", ts) or 0.0
            batt = sensor("battery_power", ts, bool(lv.get("battery_invert"))) or 0.0
            house = None if grid is None else grid + solar - batt + ((hp or 0) if hp_outside else 0)
            measured = (hp or 0) + sum(g.values())
            return {"source": "stats", "grid": grid, "heat_pump": hp or 0.0, "groups": g,
                    "house": house if house is not None else measured,
                    "rest": None if house is None else max(0.0, house - measured), "fraction": 1.0}
        b = buckets.get(str(ts))
        if b and b["seconds"] > 0:
            frac = min(1.0, b["seconds"] / 3600)
            return {"source": "live", "grid": b["grid"] if b.get("has_grid") else None, "heat_pump": b["heat_pump"],
                    "groups": dict(b["groups"]), "house": b["house"], "rest": b["rest"] if b.get("has_grid") else None,
                    "fraction": frac}
        return None

    tariffs = analysis.Tariffs(cfg["tariffs"], db.rates())

    def day(d: date, until: datetime):
        """Hours from midnight on day d up to the same clock time as `until`."""
        start = datetime.combine(d, datetime.min.time(), tz)
        end_clock = start.replace(hour=until.hour, minute=until.minute)
        unit, standing = tariffs.get("electricity", d)
        unit, standing = unit or 0.0, standing or 0.0
        exp_unit, _ = tariffs.get("export", d)
        exp_unit = exp_unit or 0.0
        hours, tot = [], defaultdict(float)
        covered = 0.0
        for t in _hours(start, end_clock + timedelta(hours=1)):
            ts = int(t.timestamp())
            h = hour(ts)
            # the hour containing `until` only counts up to that minute
            part = 1.0 if t + timedelta(hours=1) <= end_clock else max(0.0, (end_clock - t).total_seconds() / 3600)
            if part <= 0:
                break
            row = {"t": t.isoformat(), "kwh": None}
            if h:
                scale = part if (h["source"] == "stats" and part < 1) else 1.0   # stats hours are whole hours
                k = {"heating_elec": h["heat_pump"] * scale, "rest": (h["rest"] or 0) * scale}
                for key, v in h["groups"].items():
                    k[key] = v * scale
                row["kwh"] = {x: round(v, 4) for x, v in k.items()}
                row["house"] = round(h["house"] * scale, 4)
                grid = h["grid"]
                if grid is not None:
                    grid *= scale
                    tot["import"] += max(0.0, grid)
                    tot["export"] += max(0.0, -grid)
                for x, v in k.items():
                    tot["kwh:" + x] += v
                tot["house"] += h["house"] * scale
                covered += part
            hours.append(row)
        kwh_parts = {k[4:]: v for k, v in tot.items() if k.startswith("kwh:")}
        cost = {k: v * unit for k, v in kwh_parts.items()}
        if has_grid and tot["export"]:
            cost["export"] = -tot["export"] * exp_unit
        elapsed = (end_clock - start).total_seconds() / 86400
        cost["standing"] = standing * elapsed
        return {"date": d.isoformat(), "hours": hours, "kwh": {k: round(v, 4) for k, v in kwh_parts.items()},
                "cost": {k: round(v, 4) for k, v in cost.items()}, "house": round(tot["house"], 4),
                "import": round(tot["import"], 4), "export": round(tot["export"], 4),
                "covered_hours": round(covered, 2), "unit": unit}

    t_now = day(today, now)
    y_same = day(yday, now)
    y_full = day(yday, datetime.combine(yday, datetime.max.time(), tz).replace(hour=23, minute=59))
    temps = db.weather_hourly(since)
    for d in (t_now, y_full):
        for row in d["hours"]:
            row["temp"] = temps.get(int(datetime.fromisoformat(row["t"]).timestamp()))
    switch = cfg.get("heating_switch_date")
    return {
        "now": now.isoformat(), "as_of": now.strftime("%H:%M"),
        "has_grid": has_grid,
        "gas_missing": bool(cfg["gas"].get("keep_supply", True) or (switch and today < switch)),
        "today": t_now, "yesterday_same_time": y_same, "yesterday": y_full,
        "groups": [{"key": g["key"], "name": g["name"]} for g in groups],
    }

"""Where the money goes: split each day's bill into heating, hot water, plug groups and the rest.

Builds on the daily rows from analysis.build (OVO usage and each day's own rates, the gas
hot-water baseline, the air-to-air figure) and adds the hourly plug readings.

Electricity is shared out in this order, each clamped so nothing exceeds the meter:
  1. plug groups (measured), with nested plugs netted out of their parent
  2. heating electricity: the heat pump (measured or estimated) after the switch,
     the boiler's pump and fan (a share of the heating gas) before it
  3. electric hot water after the gas is disconnected (measured or estimated)
  4. the rest of the house
"""
from __future__ import annotations

from collections import defaultdict
from datetime import date, datetime
from zoneinfo import ZoneInfo

from .sources.plugs import device_kwh

HEAD = ["heating_gas", "heating_elec", "hot_water_gas", "hot_water_elec"]
TAIL = ["rest", "standing"]


def categories(groups: list[dict]) -> list[str]:
    return HEAD + [g["key"] for g in groups] + TAIL


def build(cfg: dict, rows: list[dict], state: dict, db, today: date | None = None) -> dict:
    tz = ZoneInfo(cfg["timezone"])
    today = today or datetime.now(tz).date()
    groups = state["groups"]
    aux = float(cfg.get("boiler_electric_per_gas_kwh", 0.015))
    notes: list[str] = []

    # ---- hourly plug readings -> per device per local day
    devs = [d for g in groups for d in g["devices"]]
    kinds = db.stat_kinds()
    acc = defaultdict(lambda: [0.0, 0])
    latest_today: dict = {}
    for stat, ts, v in db.hourly([d["id"] for d in devs]):
        d = datetime.fromtimestamp(ts, tz).date()
        a = acc[(stat, d)]
        a[0] += v
        a[1] += 1
        if d == today and ts > latest_today.get(stat, 0):
            latest_today[stat] = ts
    has_rows: dict = {}
    for stat, d in acc:
        if stat not in has_rows or d < has_rows[stat]:
            has_rows[stat] = d

    children: dict = defaultdict(list)
    for dev in devs:
        if dev["inside"]:
            children[dev["inside"]].append(dev["name"])

    def day_kwh(dev, d):
        a = acc.get((dev["id"], d))
        if not a:
            return None
        return device_kwh(kinds.get(dev["id"]), a[0], a[1], dev, scale_to_day=True)

    # ---- one bill row per day with an electricity reading
    first_seen, seen = {}, defaultdict(int)
    out = []
    for r in rows:
        if r.get("electricity") is None:
            continue
        d = r["d"]
        rawv = {dev["name"]: day_kwh(dev, d) for dev in devs}
        devices, gsum = {}, {}
        for g in groups:
            gsum[g["key"]] = 0.0
            for dev in g["devices"]:
                v = rawv[dev["name"]]
                if v is not None:
                    first_seen.setdefault(dev["name"], d)
                    seen[dev["name"]] += 1
                    v = max(0.0, v - sum(rawv[c] or 0 for c in children.get(dev["name"], [])))
                    gsum[g["key"]] += v
                devices[dev["name"]] = v

        gas = r.get("gas")
        heat_gas = r.get("heat_gas") or 0.0
        kwh = {"heating_gas": heat_gas if gas is not None else 0.0,
               "hot_water_gas": max(0.0, gas - heat_gas) if gas is not None else 0.0}
        remaining = r["electricity"]
        for g in groups:
            v = min(gsum[g["key"]], remaining)
            kwh[g["key"]] = v
            remaining -= v
        he = heat_gas * aux if r["era"] == "gas" else (r.get("ac_heat") or 0.0)
        kwh["heating_elec"] = min(he, remaining)
        remaining -= kwh["heating_elec"]
        hw = r.get("hw_elec_kwh") or 0.0
        kwh["hot_water_elec"] = min(hw, remaining)
        remaining -= kwh["hot_water_elec"]
        kwh["rest"] = max(0.0, remaining)

        eu, gu = r.get("eu") or 0.0, r.get("gu") or 0.0
        cost = {k: v * (gu if k.endswith("_gas") else eu) for k, v in kwh.items()}
        cost["standing"] = (r.get("es") or 0.0) + ((r.get("gs") or 0.0) if gas is not None else 0.0)
        out.append({
            "date": r["date"],
            "temp": None if r.get("temp") is None else round(r["temp"], 2),
            "hdd": None if r.get("hdd") is None else round(r["hdd"], 2),
            "era": r["era"],
            "elec_kwh": round(r["electricity"], 3),
            "gas_kwh": None if gas is None else round(gas, 3),
            "kwh": {k: round(v, 4) for k, v in kwh.items()},
            "cost": {k: round(v, 4) for k, v in cost.items()},
            "devices": {k: (None if v is None else round(v, 4)) for k, v in devices.items()},
            "heat_estimated": r["era"] == "gas" or bool(r.get("ac_estimated")),
        })

    # ---- notes about plug coverage
    last_bill_day = date.fromisoformat(out[-1]["date"]) if out else None
    for dev in devs:
        n = dev["name"]
        if n not in first_seen:
            if dev["id"] in has_rows:
                notes.append(f"{n} has readings from {has_rows[dev['id']]:%-d %b}. They'll show here once "
                             "OVO's meter data reaches that day, usually the next morning.")
            else:
                notes.append(f"{n} has no readings yet. Check the sensor id and that it has a state_class.")
            continue
        since = sum(1 for x in out if x["date"] >= first_seen[n].isoformat())
        if out and first_seen[n].isoformat() > out[0]["date"]:
            notes.append(f"{n} has readings from {first_seen[n]:%-d %b %Y}. Before that its electricity is "
                         "counted in Rest of the house.")
        if seen[n] < since * 0.95:
            notes.append(f"{n} is missing readings for {since - seen[n]} days since it was added. "
                         "Those days count it as 0 W.")

    # ---- plugs so far today, straight from Home Assistant (OVO only has yesterday)
    price_now = (rows[-1].get("eu") if rows else None) or 0.0
    prices = cfg.get("_prices_now") or {}
    price_now = prices.get("electricity") or price_now
    tdev = {}
    for dev in devs:
        a = acc.get((dev["id"], today))
        tdev[dev["name"]] = (device_kwh(kinds.get(dev["id"]), a[0], a[1], dev, scale_to_day=False), a[1]) if a else None
    today_rows, as_of = [], 0
    for g in groups:
        for dev in g["devices"]:
            t = tdev[dev["name"]]
            if t is None or t[0] is None:
                continue
            k, hrs = t
            k = max(0.0, k - sum(((tdev[c] or (0.0, 0))[0] or 0.0) for c in children.get(dev["name"], [])))
            as_of = max(as_of, latest_today.get(dev["id"], 0) + 3600)
            today_rows.append({"name": dev["name"], "group": g["key"], "inside": dev["inside"],
                               "excludes": children.get(dev["name"], []), "hours": hrs,
                               "kwh": round(k, 4), "cost": round(k * price_now, 4),
                               "avg_w": round(k / hrs * 1000, 1) if hrs else None})

    return {
        "categories": categories(groups),
        "groups": [{"key": g["key"], "name": g["name"],
                    "devices": [{"name": d["name"], "inside": d["inside"], "excludes": children.get(d["name"], []),
                                 "first": first_seen[d["name"]].isoformat() if d["name"] in first_seen else None}
                                for d in g["devices"]]} for g in groups],
        "days": out,
        "last_day": last_bill_day.isoformat() if last_bill_day else None,
        "notes": notes,
        "today": {"date": today.isoformat(),
                  "as_of": datetime.fromtimestamp(as_of, tz).strftime("%H:%M") if as_of else None,
                  "price": price_now, "devices": today_rows},
        "plugs_source": state["source"],
    }

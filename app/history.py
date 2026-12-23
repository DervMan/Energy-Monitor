"""The last 24 hours for one device, from the hourly statistics already stored for plugs and
live sensors. Used by the panel that opens when you tap a tile on the Live tab."""
from __future__ import annotations

from collections import defaultdict
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from . import plugs as plug_store
from .sources.plugs import device_kwh


def _hourly(db, ids):
    kinds = db.stat_kinds()
    out = defaultdict(dict)   # stat -> {ts: value}
    for stat, ts, v in db.hourly(sorted(i for i in ids if i)):
        out[stat][ts] = v
    return kinds, out


def build(cfg: dict, db, item: str, price: float) -> dict:
    tz = ZoneInfo(cfg["timezone"])
    now = datetime.now(tz)
    state = plug_store.load(cfg)
    lv = cfg.get("live") or {}
    devs = [d for g in state["groups"] for d in g["devices"]]
    by_name = {d["name"]: d for d in devs}
    group_of = {d["name"]: g["name"] for g in state["groups"] for d in g["devices"]}
    children = defaultdict(list)
    for d in devs:
        if d["inside"]:
            children[d["inside"]].append(d)
    hp_id = lv.get("heat_pump_power") or next((d["id"] for d in state["heating"]["devices"]), None)
    hp_dev = {"id": hp_id, "multiplier": 1.0, "nominal_w": None}
    ids = {d["id"] for d in devs} | {hp_id, lv.get("grid_power"), lv.get("solar_power"), lv.get("battery_power")}
    kinds, data = _hourly(db, ids)

    def kwh_at(dev, ts):
        v = data.get(dev["id"], {}).get(ts)
        return None if v is None else device_kwh(kinds.get(dev["id"]), v, 1, dev, scale_to_day=False)

    def net(dev, ts):
        v = kwh_at(dev, ts)
        if v is None:
            return None
        return max(0.0, v - sum(kwh_at(c, ts) or 0 for c in children.get(dev["name"], [])))

    def live_kwh(key, ts, invert=False):
        sid = lv.get(key)
        if not sid:
            return None
        v = data.get(sid, {}).get(ts)
        if v is None:
            return None
        k = device_kwh(kinds.get(sid), v, 1, {"multiplier": 1.0, "nominal_w": None}, scale_to_day=False)
        return -k if (k is not None and invert) else k

    if item == "heat_pump":
        label, group = "Heat pump", "Heating"
        series = lambda ts: kwh_at(hp_dev, ts) if hp_id else None
    elif item == "rest":
        label, group = "Rest of the house", "Everything not on a plug"
        top = [d for d in devs]

        def series(ts):
            grid = live_kwh("grid_power", ts, bool(lv.get("grid_invert")))
            if grid is None:
                return None
            house = grid + (live_kwh("solar_power", ts) or 0) - (live_kwh("battery_power", ts, bool(lv.get("battery_invert"))) or 0)
            if lv.get("heat_pump_outside_grid_clamp"):
                house += (kwh_at(hp_dev, ts) or 0) if hp_id else 0
            used = (kwh_at(hp_dev, ts) or 0 if hp_id else 0) + sum(net(d, ts) or 0 for d in top)
            return max(0.0, house - used)
    elif item.startswith("dev:") and item[4:] in by_name:
        dev = by_name[item[4:]]
        label = dev["name"]
        group = group_of[label] + (f", behind {dev['inside']}" if dev["inside"] else "")
        series = lambda ts: net(dev, ts)
    else:
        raise KeyError(item)

    # last 24 finished hours, oldest first
    end = now.replace(minute=0, second=0, microsecond=0)
    hours = []
    for i in range(24, 0, -1):
        start = end - timedelta(hours=i)
        ts = int(start.timestamp())
        v = series(ts)
        hours.append({"t": start.isoformat(), "kwh": None if v is None else round(v, 4)})

    def day_total(day):
        start = datetime.combine(day, datetime.min.time(), tz)
        tot, n = 0.0, 0
        for h in range(25):   # 23–25 hours on clock-change days
            t = start + timedelta(hours=h)
            if t.date() != day or t >= end:
                continue
            v = series(int(t.timestamp()))
            if v is not None:
                tot += v
                n += 1
        return round(tot, 4) if n else None

    got = [h for h in hours if h["kwh"] is not None]
    peak = max(got, key=lambda h: h["kwh"]) if got else None
    today = now.date()
    return {
        "item": item, "label": label, "group": group, "price": price,
        "hours": hours,
        "today_kwh": day_total(today), "yesterday_kwh": day_total(today - timedelta(days=1)),
        "avg_w": round(sum(h["kwh"] for h in got) / len(got) * 1000, 1) if got else None,
        "peak": {"t": peak["t"], "w": round(peak["kwh"] * 1000, 1)} if peak else None,
        "hours_with_data": len(got),
        "until": end.strftime("%H:%M"),
    }

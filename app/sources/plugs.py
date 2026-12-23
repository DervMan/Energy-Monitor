"""Hourly Home Assistant statistics for smart plugs, UPS readings and the heat pump meter.

The daily `homeassistant` source is enough for kWh meters, but plugs often only report
power (W) or a UPS load (%), and "today so far" needs hourly data. This source keeps one
row per sensor per hour in the `hourly` table, normalised to kWh, mean W or mean %.

The heat pump meter's whole days are also written to `readings` as metric `ac` from
source `clamp`, so the heating maths uses the measured figure.
"""
from __future__ import annotations

import asyncio
from collections import defaultdict
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import aiohttp

from .. import plugs as plug_store

ENERGY_UNITS = {"Wh", "kWh", "MWh", "GWh", "MJ", "GJ"}
POWER_UNITS = {"W", "kW", "MW", "mW"}
NORMALISE = {"energy": "kWh", "power": "W"}


def kind_for(unit):
    if unit in ENERGY_UNITS:
        return "energy"
    if unit in POWER_UNITS:
        return "power"
    if unit == "%":
        return "percent"
    return None


def _ts(v) -> int:
    if isinstance(v, (int, float)):
        return int(v / 1000) if v > 1e11 else int(v)
    return int(datetime.fromisoformat(str(v).replace("Z", "+00:00")).timestamp())


def _iso(ts: int) -> str:
    return datetime.fromtimestamp(ts, timezone.utc).isoformat()


class HAClient:
    def __init__(self, url: str, token: str):
        self.url, self.token, self.n = url.rstrip("/"), token, 0

    async def __aenter__(self):
        self.session = aiohttp.ClientSession()
        ws_url = self.url.replace("https://", "wss://").replace("http://", "ws://") + "/api/websocket"
        self.ws = await self.session.ws_connect(ws_url, heartbeat=30, max_msg_size=0)
        await self.ws.receive_json()  # auth_required
        await self.ws.send_json({"type": "auth", "access_token": self.token})
        msg = await self.ws.receive_json()
        if msg.get("type") != "auth_ok":
            await self.session.close()
            raise RuntimeError(f"Home Assistant rejected the token: {msg.get('message', '')}")
        return self

    async def __aexit__(self, *exc):
        await self.ws.close()
        await self.session.close()

    async def call(self, typ: str, **kw):
        self.n += 1
        mid = self.n
        await self.ws.send_json({"id": mid, "type": typ, **kw})
        while True:
            msg = await asyncio.wait_for(self.ws.receive_json(), 120)
            if msg.get("id") == mid:
                if not msg.get("success"):
                    raise RuntimeError(f"{typ}: {msg.get('error')}")
                return msg["result"]


def device_kwh(kind: str, total: float, hours: int, dev: dict, scale_to_day: bool):
    """kWh from summed hourly values. Power/percent rows are hourly means."""
    if kind == "energy":
        v = total
    elif kind == "power":
        v = (total / hours * 24 if scale_to_day else total) / 1000
    elif kind == "percent":
        if not dev.get("nominal_w"):
            return None
        mean_pct_hours = total / hours * 24 if scale_to_day else total
        v = mean_pct_hours / 100 * dev["nominal_w"] / 1000
    else:
        return None
    return v * dev.get("multiplier", 1.0)


async def sync(cfg: dict, db, start: date) -> str:
    token = cfg["secrets"]["ha_token"]
    state = plug_store.load(cfg)
    devices = plug_store.all_devices(state)
    lv = cfg.get("live") or {}
    live_ids = {lv.get(k) for k in ("grid_power", "heat_pump_power", "solar_power", "battery_power") if lv.get(k)}
    if not devices and not live_ids:
        return "skipped: no plugs set up"
    if not token:
        return "skipped: HA_TOKEN not set"
    # Live sensors are stored hourly too, so the device panels can show their last 24 hours.
    ids = sorted({d["id"] for d in devices} | live_ids)
    now = int(datetime.now(timezone.utc).timestamp()) // 3600 * 3600
    backfill = int(datetime.combine(start, datetime.min.time(), timezone.utc).timestamp())
    problems, rows_total = [], 0
    async with HAClient(cfg["home_assistant"]["url"], token) as ha:
        meta = {m["statistic_id"]: m for m in await ha.call("recorder/get_statistics_metadata", statistic_ids=ids)}
        for sid in ids:
            m = meta.get(sid)
            if not m:
                problems.append(f"{sid}: no long-term statistics (the sensor needs a state_class)")
                continue
            unit = m.get("statistics_unit_of_measurement")
            kind = kind_for(unit)
            if not kind:
                problems.append(f"{sid}: unit {unit!r} isn't supported (use W, kWh or %)")
                continue
            typ = "change" if kind == "energy" else "mean"
            last = db.last_hourly_ts(sid)
            cur = last - 3 * 3600 if last else backfill
            while cur < now:
                end = min(cur + 30 * 86400, now)
                kw = {"units": {kind: NORMALISE[kind]}} if kind in NORMALISE else {}
                res = await ha.call("recorder/statistics_during_period", start_time=_iso(cur), end_time=_iso(end),
                                    statistic_ids=[sid], period="hour", types=[typ], **kw)
                rows = [(sid, _ts(r["start"]), r[typ]) for r in res.get(sid, []) if r.get(typ) is not None]
                rows_total += db.upsert_hourly(sid, kind, NORMALISE.get(kind, unit), rows)
                cur = end
    rows_total += _write_heat_pump_days(cfg, db, state)
    msg = f"ok: {rows_total} hourly values"
    if problems:
        msg += ". " + "; ".join(problems)
    return msg


def _write_heat_pump_days(cfg: dict, db, state: dict) -> int:
    """Whole days from the heat pump meter become readings(metric='ac', source='clamp')."""
    devs = state["heating"]["devices"]
    if not devs:
        return 0
    tz = ZoneInfo(cfg["timezone"])
    today = datetime.now(tz).date()
    kinds = db.stat_kinds()
    acc = defaultdict(lambda: [0.0, 0])
    for stat, ts, v in db.hourly([d["id"] for d in devs]):
        a = acc[(stat, datetime.fromtimestamp(ts, tz).date())]
        a[0] += v
        a[1] += 1
    per_day = defaultdict(float)
    for (stat, d), (total, hours) in acc.items():
        if d >= today or hours < 20:   # whole days only
            continue
        dev = next(x for x in devs if x["id"] == stat)
        v = device_kwh(kinds.get(stat), total, hours, dev, scale_to_day=True)
        if v is not None:
            per_day[d] += max(0.0, v)
    return db.upsert_readings((d.isoformat(), "clamp", "ac", v, None) for d, v in per_day.items())


async def list_sensors(cfg: dict) -> list[dict]:
    """Sensors with long-term statistics that could be a plug or meter: W, kWh, or a % load."""
    async with HAClient(cfg["home_assistant"]["url"], cfg["secrets"]["ha_token"]) as ha:
        res = await ha.call("recorder/list_statistic_ids")
    out = []
    for r in res:
        sid = r.get("statistic_id", "")
        unit = r.get("statistics_unit_of_measurement") or r.get("display_unit_of_measurement")
        kind = kind_for(unit)
        if not sid.startswith("sensor.") or not kind:
            continue
        if kind == "percent" and "load" not in sid.lower():
            continue  # skip battery, humidity and the like
        out.append({"id": sid, "name": r.get("name") or sid, "unit": unit})
    order = {"W": 0, "kW": 0, "kWh": 1, "Wh": 1, "%": 2}
    out.sort(key=lambda x: (order.get(x["unit"], 3), x["id"]))
    return out

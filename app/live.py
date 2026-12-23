"""Live power from Home Assistant, pushed to the dashboard about once a second.

Subscribes to HA's `subscribe_entities` feed for the configured live sensors (grid,
solar, battery, heat pump) and every plug that reports power. Each second it works out
the house total and what's left after the measured parts, keeps the last hour in memory
for the rolling chart, adds the power up into today's totals (saved every minute, so a
restart keeps the day), and hands a snapshot to every open page.

Sign conventions after any `*_invert` setting is applied:
  grid    > 0 importing,  < 0 exporting
  battery > 0 charging,   < 0 discharging
"""
from __future__ import annotations

import asyncio
import json
import logging
import time
from collections import deque
from datetime import datetime
from zoneinfo import ZoneInfo

import urllib.parse
import urllib.request

import aiohttp

from . import plugs as plug_store

log = logging.getLogger("energy-monitor.live")
HISTORY_SECONDS = 3600
TOTAL_KEYS = ("house", "import", "export", "solar", "solar_home", "heat_pump", "rest", "battery_in", "battery_out", "cost")


def _to_watts(state: str, unit: str | None):
    try:
        v = float(state)
    except (TypeError, ValueError):
        return None   # unavailable / unknown
    u = (unit or "W").strip()
    if u == "kW":
        return v * 1000
    if u == "mW":
        return v / 1000
    if u in ("W", ""):
        return v
    return None       # an energy or other sensor: not a live power reading


class Live:
    def __init__(self, cfg: dict, db, prices):
        self.db = db
        self.prices = prices           # callable -> {"import": £/kWh, "export": £/kWh}
        self.cfg = cfg
        self.states: dict = {}         # entity_id -> watts
        self.units: dict = {}
        self.history: deque = deque(maxlen=HISTORY_SECONDS)
        self.listeners: set[asyncio.Queue] = set()
        self.connected = False
        self.error: str | None = None
        self.last_msg = 0.0
        self.today = self._load_today()
        self.snapshot: dict | None = None
        self.weather: dict | None = None
        self._task = None
        self._tick_task = None
        self._ids: tuple = ()

    # ---------------------------------------------------------------- setup
    @staticmethod
    def _sibling(eid, new_suffix):
        """sensor.x_power -> sensor.x_current, sensor.x_current_consumption -> sensor.x_current, etc."""
        if not eid:
            return None
        for suf in ("_current_consumption", "_current_power", "_real_power", "_power"):
            if eid.endswith(suf):
                return eid[: -len(suf)] + new_suffix
        return None

    def setup(self) -> dict:
        """Which entities feed which part of the picture, from config.yaml and the plug editor."""
        lv = self.cfg.get("live") or {}
        try:
            state = plug_store.load(self.cfg)
        except ValueError:
            state = {"groups": [], "heating": {"devices": []}}
        hp = lv.get("heat_pump_power")
        if not hp:   # fall back to the heat pump meter from the editor, if it's a power sensor
            for d in state["heating"]["devices"]:
                if d["id"].endswith("power") or "power" in d["id"]:
                    hp = d["id"]
                    break
        return {
            "grid": lv.get("grid_power"), "grid_invert": bool(lv.get("grid_invert")),
            "solar": lv.get("solar_power"),
            "battery": lv.get("battery_power"), "battery_invert": bool(lv.get("battery_invert")),
            "soc": lv.get("battery_soc"),
            "light": lv.get("light_sensor"),
            "outtemp": lv.get("outdoor_temp_sensor"),
            "grid_a": lv.get("grid_current") or self._sibling(lv.get("grid_power"), "_current"),
            "hp_a": lv.get("heat_pump_current") or self._sibling(hp, "_current"),
            "volts": lv.get("voltage") or self._sibling(lv.get("grid_power"), "_voltage") or self._sibling(hp, "_voltage"),
            "clamp_a": lv.get("clamp_rating_a") or 50,
            "heat_pump": hp,
            "hp_outside": bool(lv.get("heat_pump_outside_grid_clamp")),
            "groups": [{"key": g["key"], "name": g["name"], "devices": g["devices"]} for g in state["groups"]],
        }

    def entity_ids(self, s: dict) -> tuple:
        ids = {s[k] for k in ("grid", "solar", "battery", "soc", "heat_pump", "light", "outtemp", "grid_a", "hp_a", "volts") if s[k]}
        ids |= {d["id"] for g in s["groups"] for d in g["devices"]}
        ids |= {self._sibling(d["id"], "_current") for g in s["groups"] for d in g["devices"]} - {None}
        return tuple(sorted(ids))

    def start(self):
        if not self._task:
            self._task = asyncio.create_task(self._run())
            self._tick_task = asyncio.create_task(self._ticker())

    async def stop(self):
        for t in (self._task, self._tick_task):
            if t:
                t.cancel()
        self._save_today()

    def reconfigure(self, cfg: dict):
        """Called after a config reload or plug edit; reconnects if the sensor list changed."""
        self.cfg = cfg
        if self.entity_ids(self.setup()) != self._ids and self._task:
            self._task.cancel()
            self._task = asyncio.create_task(self._run())

    # ---------------------------------------------------------------- Home Assistant feed
    async def _run(self):
        backoff = 2
        while True:
            s = self.setup()
            self._ids = self.entity_ids(s)
            token = self.cfg["secrets"]["ha_token"]
            if not self._ids or not token or not self.cfg["home_assistant"]["enabled"]:
                self.connected = False
                self.error = None if self._ids else "no live sensors set up"
                await asyncio.sleep(30)
                continue
            try:
                await self._listen(token, list(self._ids))
                backoff = 2
            except asyncio.CancelledError:
                raise
            except Exception as e:   # network blips, HA restarts: try again shortly
                self.connected = False
                self.error = f"Home Assistant: {e}"
                log.warning("live feed dropped: %s", e)
            await asyncio.sleep(backoff)
            backoff = min(backoff * 2, 60)

    async def _listen(self, token: str, ids: list):
        url = self.cfg["home_assistant"]["url"].rstrip("/").replace("https://", "wss://").replace("http://", "ws://") + "/api/websocket"
        async with aiohttp.ClientSession() as session:
            async with session.ws_connect(url, heartbeat=30, max_msg_size=0) as ws:
                await ws.receive_json()
                await ws.send_json({"type": "auth", "access_token": token})
                msg = await ws.receive_json()
                if msg.get("type") != "auth_ok":
                    raise RuntimeError("token rejected")
                await ws.send_json({"id": 1, "type": "subscribe_entities", "entity_ids": ids})
                self.connected, self.error = True, None
                log.info("live feed connected (%d sensors)", len(ids))
                async for m in ws:
                    if m.type != aiohttp.WSMsgType.TEXT:
                        if m.type in (aiohttp.WSMsgType.CLOSED, aiohttp.WSMsgType.ERROR):
                            break
                        continue
                    data = json.loads(m.data)
                    if data.get("type") == "result" and not data.get("success"):
                        raise RuntimeError(str(data.get("error")))
                    if data.get("type") == "event":
                        self._apply(data.get("event") or {})
        self.connected = False

    def _apply(self, ev: dict):
        self.last_msg = time.time()
        for eid, st in (ev.get("a") or {}).items():          # full states
            self.units[eid] = (st.get("a") or {}).get("unit_of_measurement")
            self.states[eid] = st.get("s")
        for eid, ch in (ev.get("c") or {}).items():          # changes
            plus = ch.get("+") or {}
            if "a" in plus and "unit_of_measurement" in plus["a"]:
                self.units[eid] = plus["a"]["unit_of_measurement"]
            if "s" in plus:
                self.states[eid] = plus["s"]
        for eid in ev.get("r") or []:
            self.states.pop(eid, None)

    # ---------------------------------------------------------------- once a second
    def _w(self, eid):
        if not eid:
            return None
        return _to_watts(self.states.get(eid), self.units.get(eid))

    def compute(self) -> dict:
        s = self.setup()
        grid = self._w(s["grid"])
        if grid is not None and s["grid_invert"]:
            grid = -grid
        solar = self._w(s["solar"])
        if solar is not None:
            solar = max(0.0, solar)
        batt = self._w(s["battery"])
        if batt is not None and s["battery_invert"]:
            batt = -batt
        def num(eid):
            try:
                return float(self.states.get(eid)) if eid else None
            except (TypeError, ValueError):
                return None
        soc = num(s["soc"])
        light = num(s["light"])
        outtemp = num(s["outtemp"])
        hp = self._w(s["heat_pump"])
        raw = {d["name"]: self._w(d["id"]) for g in s["groups"] for d in g["devices"]}
        children: dict = {}
        for g in s["groups"]:
            for d in g["devices"]:
                if d.get("inside"):
                    children.setdefault(d["inside"], []).append(d["name"])
        groups, devices = {}, {}
        for g in s["groups"]:
            tot, seen = 0.0, False
            for d in g["devices"]:
                v = raw[d["name"]]
                if v is None:
                    continue
                v = max(0.0, v * d.get("multiplier", 1.0) - sum(raw[c] or 0 for c in children.get(d["name"], [])))
                devices[d["name"]] = round(v, 1)
                tot += v
                seen = True
            if seen:
                groups[g["key"]] = round(tot, 1)
        measured = (hp or 0) + sum(groups.values())
        if grid is not None:
            house = max(0.0, grid + (solar or 0) - (batt or 0))
            if s["hp_outside"]:
                house += hp or 0   # the heat pump's supply splits off before the grid clamp, so add it back
            partial = False
        else:
            house = measured
            partial = True
        rest = max(0.0, house - measured) if not partial else None

        # Current: measured where a current sensor exists, otherwise watts ÷ volts (marked as estimated).
        volts = num(s["volts"]) or 240.0

        def amps(eid, watts):
            a = num(eid) if eid else None
            if a is not None and self.units.get(eid, "A") in ("A", None):
                return {"a": round(a, 2), "est": False}
            if a is not None and self.units.get(eid) == "mA":
                return {"a": round(a / 1000, 3), "est": False}
            return None if watts is None else {"a": round(abs(watts) / volts, 2), "est": True}
        dev_amps = {}
        for g in s["groups"]:
            for d in g["devices"]:
                if d["name"] in devices:
                    if children.get(d["name"]):
                        # its own reading includes the plugs behind it, so estimate from its net watts
                        dev_amps[d["name"]] = {"a": round(devices[d["name"]] / volts, 2), "est": True}
                    else:
                        dev_amps[d["name"]] = amps(self._sibling(d["id"], "_current"), raw[d["name"]])
        current = {"grid": amps(s["grid_a"], grid) if grid is not None else None,
                   "heat_pump": amps(s["hp_a"], hp) if hp is not None else None,
                   "house": None, "devices": dev_amps, "volts": round(volts, 1), "clamp": s["clamp_a"]}
        if current["grid"] is not None:
            current["house"] = current["grid"] if not (solar or batt) else {"a": round(house / volts, 2), "est": True}
        return {"grid": grid, "solar": solar, "battery": batt, "soc": soc, "light": light, "outtemp": outtemp, "heat_pump": hp, "groups": groups,
                "devices": devices, "house": round(house, 1), "rest": None if rest is None else round(rest, 1),
                "partial": partial, "current": current}

    def _fetch_weather(self):
        loc = self.cfg.get("location") or {}
        if loc.get("latitude") is None:
            return None
        q = urllib.parse.urlencode({"latitude": loc["latitude"], "longitude": loc["longitude"], "timezone": self.cfg["timezone"],
                                    "current": "temperature_2m,weather_code,cloud_cover,is_day,precipitation,wind_speed_10m"})
        with urllib.request.urlopen("https://api.open-meteo.com/v1/forecast?" + q, timeout=20) as r:
            c = json.loads(r.read()).get("current") or {}
        return {"temp": c.get("temperature_2m"), "code": c.get("weather_code"), "cloud": c.get("cloud_cover"),
                "is_day": c.get("is_day"), "rain": c.get("precipitation"), "wind": c.get("wind_speed_10m"),
                "time": c.get("time")}

    async def _ticker(self):
        last = time.time()
        last_save = last
        last_wx = 0.0
        while True:
            await asyncio.sleep(1)
            now = time.time()
            dt = min(now - last, 10.0)   # don't invent energy across a long gap
            last = now
            v = self.compute()
            fresh = self.connected and now - self.last_msg < 600
            if fresh:
                self._accumulate(v, dt)
            self.history.append([round(now), v["house"], v["solar"], v["heat_pump"], v["grid"], v["battery"]])
            self.snapshot = self._snapshot(v)
            for q in list(self.listeners):
                if q.qsize() < 5:
                    q.put_nowait(self.snapshot)
            if now - last_save > 60:
                self._save_today()
                last_save = now
            if now - last_wx > 900:   # current weather every 15 minutes
                last_wx = now
                try:
                    self.weather = await asyncio.to_thread(self._fetch_weather)
                except Exception as e:
                    log.info("current weather unavailable: %s", e)

    # ---------------------------------------------------------------- today's totals
    def _today_key(self) -> str:
        return datetime.now(ZoneInfo(self.cfg["timezone"])).date().isoformat()

    def _load_today(self) -> dict:
        try:
            t = json.loads(self.db.get_kv("live_today", "{}"))
        except ValueError:
            t = {}
        if t.get("date") != self._today_key():
            t = {"date": self._today_key(), "since": datetime.now(ZoneInfo(self.cfg["timezone"])).strftime("%H:%M"),
                 "kwh": {k: 0.0 for k in TOTAL_KEYS}, "groups": {}, "hours": t.get("hours", {})}
        t.setdefault("hours", {})
        return t

    def _save_today(self):
        self.db.set_kv("live_today", json.dumps(self.today))

    def _accumulate(self, v: dict, dt: float):
        if self.today["date"] != self._today_key():   # midnight: start a new day, keep the hourly buckets
            self._save_today()
            self.today = {"date": self._today_key(), "since": "00:00", "kwh": {k: 0.0 for k in TOTAL_KEYS}, "groups": {},
                          "hours": self.today.get("hours", {})}
        k = self.today["kwh"]
        h = dt / 3600 / 1000   # W·s -> kWh
        p = self.prices() or {}
        grid = v["grid"]
        if grid is not None and self.setup()["hp_outside"]:
            grid += v["heat_pump"] or 0
        k["house"] += v["house"] * h
        if v["heat_pump"] is not None:
            k["heat_pump"] += v["heat_pump"] * h
        if v["rest"] is not None:
            k["rest"] += v["rest"] * h
        if grid is not None:
            imp, exp = max(0.0, grid) * h, max(0.0, -grid) * h
            k["import"] += imp
            k["export"] += exp
            k["cost"] += imp * (p.get("import") or 0) - exp * (p.get("export") or 0)
        if v["solar"] is not None:
            k["solar"] += v["solar"] * h
            k["solar_home"] += max(0.0, v["solar"] - max(0.0, -(grid or 0))) * h
        if v["battery"] is not None:
            k["battery_in"] += max(0.0, v["battery"]) * h
            k["battery_out"] += max(0.0, -v["battery"]) * h
        for g, w in v["groups"].items():
            self.today["groups"][g] = self.today["groups"].get(g, 0.0) + w * h
        devs = self.today.setdefault("devices", {})
        for name, w in v["devices"].items():
            devs[name] = devs.get(name, 0.0) + w * h
        # Per-hour buckets (last two days) so Today can show hours Home Assistant hasn't filed yet.
        hrs = self.today.setdefault("hours", {})
        key = str(int(time.time()) // 3600 * 3600)
        b = hrs.setdefault(key, {"seconds": 0.0, "house": 0.0, "heat_pump": 0.0, "rest": 0.0, "grid": 0.0,
                                 "solar": 0.0, "battery": 0.0, "groups": {}, "devices": {}, "has_grid": grid is not None})
        b["seconds"] += dt
        b["house"] += v["house"] * h
        b["heat_pump"] += (v["heat_pump"] or 0) * h
        b["rest"] += (v["rest"] or 0) * h
        b["grid"] += (grid or 0) * h
        b["solar"] += (v["solar"] or 0) * h
        b["battery"] += (v["battery"] or 0) * h
        for g, w in v["groups"].items():
            b["groups"][g] = b["groups"].get(g, 0.0) + w * h
        for name, w in v["devices"].items():
            b["devices"][name] = b["devices"].get(name, 0.0) + w * h
        if len(hrs) > 50:
            for old in sorted(hrs)[:-50]:
                del hrs[old]

    # ---------------------------------------------------------------- output
    def _snapshot(self, v: dict) -> dict:
        s = self.setup()
        p = self.prices() or {}
        grid = v["grid"]
        if grid is not None and s["hp_outside"]:
            grid += v["heat_pump"] or 0
        cost_h = None
        if grid is not None:
            cost_h = (grid * (p.get("import") or 0) if grid >= 0 else grid * (p.get("export") or 0)) / 1000
        return {
            "ts": round(time.time()),
            "connected": self.connected,
            "error": self.error,
            "stale_seconds": round(time.time() - self.last_msg) if self.last_msg else None,
            "configured": {k: bool(s[k]) for k in ("grid", "solar", "battery", "soc", "heat_pump", "light", "outtemp")},
            "weather": self.weather,
            "groups_meta": [{"key": g["key"], "name": g["name"]} for g in s["groups"]],
            "devices_meta": [{"name": d["name"], "group": g["key"], "inside": d.get("inside")}
                             for g in s["groups"] for d in g["devices"]],
            "now": v,
            "cost_per_hour": cost_h,
            "prices": p,
            "today": {"since": self.today.get("since"), "kwh": {k: round(x, 4) for k, x in self.today["kwh"].items()},
                      "groups": {k: round(x, 4) for k, x in self.today["groups"].items()},
                      "devices": {k: round(x, 4) for k, x in self.today.get("devices", {}).items()}},
        }

    def full(self) -> dict:
        snap = self.snapshot or self._snapshot(self.compute())
        return {**snap, "history": list(self.history)}

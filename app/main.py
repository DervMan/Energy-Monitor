"""Web server + background sync loop."""
from __future__ import annotations

import asyncio
import csv
import io
import logging
import time
from datetime import date, timedelta
from pathlib import Path

from aiohttp import web

from . import analysis, bill, config
from . import plugs as plug_store
from .db import DB
from .sources import csv_import, homeassistant, ovo, weather
from .sources import plugs as plug_source

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
log = logging.getLogger("energy-monitor")
STATIC = Path(__file__).parent / "static"


class Tracker:
    def __init__(self):
        self.cfg = config.load()
        self.db = DB(self.cfg["db_path"])
        self.lock = asyncio.Lock()
        self.last_full = 0.0
        self.sensor_cache = None
        self.background: set = set()

    def backfill_start(self) -> date:
        return self.cfg["backfill_from"] or (date.today() - timedelta(days=460))

    async def sync(self, full: bool = True) -> list[dict]:
        """full=True: every source. full=False: just the plugs and heat pump meter (hourly)."""
        if self.lock.locked():
            return [{"source": "all", "ok": False, "message": "sync already running"}]
        async with self.lock:
            self.cfg = config.load()   # pick up config edits without a restart
            start = self.backfill_start()
            results = []
            ha_on = self.cfg["home_assistant"]["enabled"]
            jobs = [("weather", weather.sync, full),
                    ("ovo", ovo.sync, full and self.cfg["ovo"]["enabled"]),
                    ("home_assistant", homeassistant.sync, full and ha_on),
                    ("plugs", plug_source.sync, ha_on)]
            for name, fn, enabled in jobs:
                if not enabled:
                    continue
                try:
                    msg = await fn(self.cfg, self.db, start)
                    ok = True
                except Exception as e:  # keep other sources running
                    log.exception("%s sync failed", name)
                    msg, ok = f"error: {e}", False
                self.db.log(name, ok, msg)
                results.append({"source": name, "ok": ok, "message": msg})
                log.info("%s: %s", name, msg)
            if full:
                self.last_full = time.time()
            return results

    async def loop(self):
        while True:
            due = time.time() - self.last_full >= float(self.cfg["sync_interval_hours"]) * 3600
            await self.sync(full=due)
            await asyncio.sleep(float(self.cfg["plug_sync_minutes"]) * 60)


routes = web.RouteTableDef()


@routes.get("/")
async def index(request):
    return web.FileResponse(STATIC / "index.html")


@routes.get("/static/plotly.min.js")
async def plotly(request):
    return web.FileResponse(STATIC / "plotly.min.js", headers={"Cache-Control": "public, max-age=604800"})


@routes.get("/favicon.ico")
@routes.get("/favicon-32.png")
@routes.get("/apple-touch-icon.png")
async def icons(request):
    return web.FileResponse(STATIC / request.path.lstrip("/"), headers={"Cache-Control": "public, max-age=86400"})


@routes.get("/api/dashboard")
async def dashboard(request):
    t: Tracker = request.app["tracker"]
    data = analysis.build(t.cfg, t.db)
    rows = data.pop("_days")
    try:
        state = plug_store.load(t.cfg)
    except ValueError as e:
        state = {"groups": [], "heating": {"switch_date": None, "devices": []}, "source": "error"}
        data["warnings"].append(f"plugs.json couldn't be read: {e}")
    cfg = dict(t.cfg, _prices_now=(data.get("projection") or {}).get("prices") or {})
    data["bill"] = bill.build(cfg, rows, state, t.db)
    data["heat_pump_meter"] = [d["name"] for d in state["heating"]["devices"]]
    data["sources"] = t.db.source_summary()
    data["sync_log"] = t.db.recent_log(12)
    return web.json_response(data)


@routes.post("/api/sync")
async def sync_now(request):
    return web.json_response(await request.app["tracker"].sync())


@routes.get("/api/plugs")
async def plugs_get(request):
    t: Tracker = request.app["tracker"]
    try:
        state = plug_store.load(t.cfg)
    except ValueError as e:
        return web.json_response({"ok": False, "message": str(e)}, status=500)
    saved = plug_store.for_saving(state["groups"], state["heating"])
    if not saved["heating"]["switch_date"] and t.cfg["heating_switch_date"]:
        saved["heating"]["switch_date"] = t.cfg["heating_switch_date"].isoformat()
    return web.json_response({**saved, "source": state["source"]})


@routes.post("/api/plugs")
async def plugs_save(request):
    t: Tracker = request.app["tracker"]
    try:
        body = await request.json()
        plug_store.save(t.cfg, body.get("groups"), body.get("heating"))
    except (ValueError, TypeError, AttributeError) as e:
        return web.json_response({"ok": False, "message": str(e)}, status=400)
    t.cfg = config.load()
    # Fetch history for new plugs now; queues behind a sync that's already running.
    task = asyncio.create_task(_plug_sync_soon(t))
    t.background.add(task)
    task.add_done_callback(t.background.discard)
    return web.json_response({"ok": True})


async def _plug_sync_soon(t):
    while t.lock.locked():
        await asyncio.sleep(2)
    await t.sync(full=False)


@routes.get("/api/ha-sensors")
async def ha_sensors(request):
    t: Tracker = request.app["tracker"]
    if t.sensor_cache and time.time() - t.sensor_cache[0] < 300:
        return web.json_response({"sensors": t.sensor_cache[1]})
    if not t.cfg["secrets"]["ha_token"]:
        return web.json_response({"sensors": [], "error": "HA_TOKEN isn't set"}, status=502)
    try:
        sensors = await plug_source.list_sensors(t.cfg)
    except Exception as e:
        log.warning("couldn't list Home Assistant sensors: %s", e)
        return web.json_response({"sensors": [], "error": f"Couldn't reach Home Assistant: {e}"}, status=502)
    t.sensor_cache = (time.time(), sensors)
    return web.json_response({"sensors": sensors})


@routes.post("/api/import")
async def import_csv(request):
    t: Tracker = request.app["tracker"]
    reader = await request.multipart()
    data, metric = None, None
    async for part in reader:
        if part.name == "file":
            data = await part.read()
        elif part.name == "metric":
            metric = (await part.text()).strip() or None
    if not data:
        return web.json_response({"ok": False, "message": "no file"}, status=400)
    try:
        rows = csv_import.parse(data, metric)
    except ValueError as e:
        return web.json_response({"ok": False, "message": str(e)}, status=400)
    n = t.db.upsert_readings(rows)
    msg = f"imported {n} days" + (f" ({rows[0][0]} to {rows[-1][0]})" if rows else "")
    t.db.log("csv", True, msg)
    return web.json_response({"ok": True, "message": msg})


@routes.get("/api/daily.csv")
async def export_csv(request):
    rows = analysis.daily_rows(request.app["tracker"].db)
    cols = sorted({k for r in rows for k in r}, key=lambda c: (c != "date", c != "temp_mean", c))
    buf = io.StringIO()
    w = csv.DictWriter(buf, fieldnames=cols)
    w.writeheader()
    w.writerows(rows)
    return web.Response(text=buf.getvalue(), content_type="text/csv",
                        headers={"Content-Disposition": "attachment; filename=heating-daily.csv"})


@routes.get("/health")
async def health(request):
    return web.json_response({"ok": True})


async def _start(app):
    app["task"] = asyncio.create_task(app["tracker"].loop())


async def _stop(app):
    app["task"].cancel()


def make_app() -> web.Application:
    app = web.Application(client_max_size=50 * 1024 * 1024)
    app["tracker"] = Tracker()
    app.add_routes(routes)
    app.on_startup.append(_start)
    app.on_cleanup.append(_stop)
    return app


if __name__ == "__main__":
    web.run_app(make_app(), port=8080)

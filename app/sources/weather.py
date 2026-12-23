"""Daily outdoor temperatures from Open-Meteo (free, no API key)."""
from __future__ import annotations

import asyncio
import json
import urllib.parse
import urllib.request
from datetime import date, datetime, timedelta, timezone

DAILY = "temperature_2m_mean,temperature_2m_min,temperature_2m_max"


def _get(url: str, params: dict) -> dict:
    """GET with a couple of retries: Open-Meteo occasionally returns 502/503 for a moment."""
    import time
    import urllib.error
    full = url + "?" + urllib.parse.urlencode(params)
    for attempt in range(3):
        try:
            with urllib.request.urlopen(full, timeout=30) as r:
                return json.loads(r.read())
        except urllib.error.HTTPError as e:
            if e.code < 500 or attempt == 2:
                raise
        except urllib.error.URLError:
            if attempt == 2:
                raise
        time.sleep(3 * (attempt + 1))


def _rows(payload: dict):
    d = payload.get("daily") or {}
    for i, day in enumerate(d.get("time", [])):
        mean = d["temperature_2m_mean"][i]
        if mean is None:
            continue
        yield (day, mean, d["temperature_2m_min"][i], d["temperature_2m_max"][i])


async def sync(cfg: dict, db, start: date) -> str:
    lat, lon = cfg["location"]["latitude"], cfg["location"]["longitude"]
    if lat is None or lon is None:
        return "skipped: location not set"
    base = {"latitude": lat, "longitude": lon, "daily": DAILY, "timezone": cfg["timezone"]}
    today = date.today()
    full_start = start
    done_from = db.get_kv("weather_backfilled_from")
    if done_from and done_from <= start.isoformat():   # already backfilled this far; just refresh recent days
        start = max(start, today - timedelta(days=14))
    n = 0
    note = ""
    archive_ok = True
    archive_end = today - timedelta(days=6)   # archive lags a few days
    if start <= archive_end:
        # The archive only matters for history; if it's briefly down, carry on and try again next sync.
        try:
            p = await asyncio.to_thread(_get, "https://archive-api.open-meteo.com/v1/archive",
                                        {**base, "start_date": start.isoformat(), "end_date": archive_end.isoformat()})
            n += db.upsert_weather(_rows(p))
        except Exception as e:
            archive_ok = False
            note = f" (history archive unavailable: {e}; will retry next sync)"
    p = await asyncio.to_thread(_get, "https://api.open-meteo.com/v1/forecast",
                                {**base, "past_days": 14, "forecast_days": 1})
    n += db.upsert_weather(r for r in _rows(p) if r[0] <= today.isoformat())
    # Hourly temperatures for the Today view's colour strip.
    try:
        h = await asyncio.to_thread(_get, "https://api.open-meteo.com/v1/forecast",
                                    {"latitude": lat, "longitude": lon, "hourly": "temperature_2m",
                                     "past_days": 2, "forecast_days": 1, "timezone": "UTC"})
        hh = h.get("hourly") or {}
        rows = []
        for t, v in zip(hh.get("time", []), hh.get("temperature_2m", [])):
            if v is not None:
                rows.append((int(datetime.fromisoformat(t).replace(tzinfo=timezone.utc).timestamp()), v))
        db.upsert_weather_hourly(rows)
    except Exception:   # nice to have; the daily figures above are what matter
        pass
    if archive_ok:
        db.set_kv("weather_backfilled_from", min(full_start.isoformat(), done_from or "9999"))
    return f"ok: {n} days{note}"

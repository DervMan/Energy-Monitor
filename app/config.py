"""Configuration: config.yaml for settings, environment variables for secrets."""
from __future__ import annotations

import copy
import os
from datetime import date

import yaml

DEFAULTS: dict = {
    "timezone": "Europe/London",
    "heating_switch_date": None,          # first day the air-to-air system heats the house
    "location": {"latitude": None, "longitude": None},
    "hdd_base_c": 15.5,                   # UK standard base temperature for heating degree days
    "cooling_threshold_c": 18.0,          # without a cooling sensor, AC use on days warmer than this counts as cooling
    "boiler_efficiency": 0.85,
    "expected_scop": 3.5,
    "expected_seer": 4.5,                 # cooling efficiency, used for the cooling estimate before real cooling data exists                 # used for the "expected" projection before real AC data exists
    "sync_interval_hours": 6,
    "plug_sync_minutes": 60,              # plugs and the heat pump meter sync more often, for "today so far"
    "boiler_electric_per_gas_kwh": 0.015, # boiler pump and fan, as a share of the gas burned for heating
    "plugs": {},
    "live": {                             # Live tab sensors (W). Plugs that report power are picked up automatically.
        "grid_power": None,               # e.g. the Shelly channel clamped on the meter tails: + importing, - exporting
        "grid_invert": False,             # true if your sensor reads the other way round
        "heat_pump_power": None,          # e.g. the Shelly channel on the heat pump
        "heat_pump_outside_grid_clamp": False,   # true if the heat pump is fed from a split before the grid clamp
        "solar_power": None,              # inverter's PV power
        "battery_power": None,            # + charging, - discharging
        "battery_invert": False,
        "battery_soc": None,              # battery charge, %
        "light_sensor": None,             # outdoor light level (lux), e.g. a garden plant sensor near the panels
        "outdoor_temp_sensor": None,      # outdoor temperature (°C) to show on the Live tab; the forecast is used if unset
        "grid_current": None,             # amps on the grid clamp; found automatically next to grid_power if unset
        "heat_pump_current": None,        # amps on the heat pump clamp; found automatically if unset
        "voltage": None,                  # mains voltage; found automatically next to grid_power if unset (else 240 V)
        "clamp_rating_a": 50,             # shown against the house current on the Live tab
    },                          # seed for the plug editor; once saved there, data/plugs.json wins
    "backfill_from": None,                # defaults to 15 months before today
    "gas": {
        "keep_supply": True,              # false = gas supply capped after switch (standing charge saved)
        "non_heating_kwh_per_day": None,  # hot water/cooking gas; None = estimate from data
        "hot_water_electric_factor": 0.85,  # electric kWh needed per gas kWh of hot water (≈ boiler efficiency)
    },
    "source_priority": {
        "electricity": ["ovo", "csv", "ha"],
        "gas": ["ovo", "csv", "ha"],
        "ac": ["clamp", "ha", "csv"],   # clamp = the heat pump meter set in the plug editor
        "ac_cooling": ["ha", "csv"],
        "hot_water": ["ha", "csv"],
        "solar": ["ha", "csv"],
        "export": ["ha", "csv"],
        "indoor_temp": ["ha"],
    },
    "ovo": {"enabled": True, "account_id": None},
    "home_assistant": {
        "enabled": True,
        "url": "http://homeassistant.local:8123",
        "gas_unit": "kWh",                # or "m3"
        "gas_calorific_value": 39.5,      # MJ/m3, only used when gas_unit is m3
        "statistics": {                   # HA statistic ids (usually sensor entity ids)
            "electricity": [],
            "gas": [],
            "ac": [],
            "ac_cooling": [],
            "hot_water": [],
            "solar": [],
            "export": [],
            "indoor_temp": [],
        },
    },
    "tariffs": {                          # £/kWh and £/day; OVO-reported daily rates win when available
        "electricity": [],
        "gas": [],
        "export": [],
    },
}


def _merge(base: dict, override: dict) -> dict:
    out = copy.deepcopy(base)
    for k, v in (override or {}).items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _merge(out[k], v)
        else:
            out[k] = v
    return out


def _as_date(v) -> date | None:
    if v is None or isinstance(v, date):
        return v
    return date.fromisoformat(str(v))


def _norm_stat(entry) -> dict:
    """A statistic entry is either 'sensor.x' or {id: sensor.x, mode: change|daily_max}."""
    if isinstance(entry, str):
        return {"id": entry, "mode": "change"}
    return {"id": entry["id"], "mode": entry.get("mode", "change")}


def load(path: str | None = None) -> dict:
    path = path or os.environ.get("CONFIG_PATH", "/config/config.yaml")
    user = {}
    if os.path.exists(path):
        with open(path) as f:
            user = yaml.safe_load(f) or {}
    cfg = _merge(DEFAULTS, user)
    cfg["heating_switch_date"] = _as_date(cfg["heating_switch_date"])
    cfg["backfill_from"] = _as_date(cfg["backfill_from"])
    for fuel, entries in cfg["tariffs"].items():
        cfg["tariffs"][fuel] = sorted(
            ({**e, "from": _as_date(e["from"])} for e in entries or []), key=lambda e: e["from"]
        )
    stats = cfg["home_assistant"]["statistics"]
    for k, v in list(stats.items()):
        if v is None:
            v = []
        if not isinstance(v, list):
            v = [v]
        stats[k] = [_norm_stat(e) for e in v]
    cfg["secrets"] = {
        "ovo_username": os.environ.get("OVO_USERNAME"),
        "ovo_password": os.environ.get("OVO_PASSWORD"),
        "ha_token": os.environ.get("HA_TOKEN"),
    }
    cfg["db_path"] = os.environ.get("DB_PATH", "/data/tracker.db")
    # The switch-on date can also be set from the plug editor (Heat pump section).
    try:
        from . import plugs
        sd = plugs.load(cfg)["heating"]["switch_date"]
        if sd:
            cfg["heating_switch_date"] = _as_date(sd)
    except Exception:   # a bad plugs.json shouldn't stop the heating maths; the editor reports it
        pass
    return cfg

"""Monitored plugs: groups of smart plugs / UPS readings, and the heat pump meter.

Plugs are edited from the dashboard and saved to plugs.json in the data volume. Until the
first save they come from the `plugs` section of config.yaml (same shape).

plugs.json:
  {"groups": [{"key": "home_lab", "name": "Home lab",
               "devices": [{"id": "sensor.x_power", "name": "QNAP", "multiplier": 1.0,
                            "nominal_w": null, "inside": "Den (entire office)"}]}],
   "heating": {"switch_date": "2027-01-11",
               "devices": [{"id": "sensor.heat_pump_energy", "name": "Heat pump", "multiplier": 1.0}]}}

`inside` names the plug or UPS a device is plugged into, so it isn't counted twice:
the parent keeps only what its children don't account for.
"""
from __future__ import annotations

import json
import os
import re
from datetime import date
from pathlib import Path

# Bill categories that aren't plug groups, so group keys can't collide with them.
RESERVED = {"heating_gas", "heating_elec", "hot_water_gas", "hot_water_elec", "rest", "standing", "price"}


def path(cfg: dict) -> Path:
    return Path(os.environ.get("PLUGS_PATH") or Path(cfg["db_path"]).parent / "plugs.json")


def slug(name: str) -> str:
    return re.sub(r"[^a-z0-9]+", "_", name.lower()).strip("_") or "group"


def _num(v, what, default=None):
    if v in (None, ""):
        return default
    try:
        return float(v)
    except (TypeError, ValueError):
        raise ValueError(f"{what} must be a number")


def device_list(items) -> list[dict]:
    out = []
    for it in items or []:
        if isinstance(it, str):
            it = {"id": it}
        sid = (it.get("id") or "").strip()
        if not sid.startswith("sensor.") or " " in sid:
            raise ValueError(f"{sid or 'A plug'} needs a Home Assistant sensor id like sensor.something_current_power")
        name = (it.get("name") or "").strip() or sid.split(".", 1)[-1].replace("_", " ")
        out.append({
            "id": sid,
            "name": name,
            "nominal_w": _num(it.get("nominal_w"), f"{name}: rated watts"),
            "multiplier": _num(it.get("multiplier"), f"{name}: multiplier", 1.0),
            "inside": it.get("inside") or None,
        })
    return out


def build_groups(raw) -> list[dict]:
    """Validate plug groups. Raises ValueError with a message fit to show on the page."""
    groups, used = [], set()
    for g in raw or []:
        name = (g.get("name") or "").strip()
        if not name:
            raise ValueError("Every group needs a name")
        key = g.get("key") or slug(name)
        if key in RESERVED:
            key += "_plugs"
        base, i = key, 2
        while key in used:
            key, i = f"{base}_{i}", i + 1
        used.add(key)
        groups.append({"key": key, "name": name, "devices": device_list(g.get("devices"))})
    names = [d["name"] for g in groups for d in g["devices"]]
    dupes = sorted({n for n in names if names.count(n) > 1})
    if dupes:
        raise ValueError(f"Plug names must be unique: {', '.join(dupes)}")
    for d in (d for g in groups for d in g["devices"]):
        if d["inside"] == d["name"]:
            raise ValueError(f"{d['name']} can't be plugged into itself")
        if d["inside"] and d["inside"] not in names:
            raise ValueError(f"{d['name']} is plugged into {d['inside']!r}, but no plug has that name")
    return groups


def build_heating(raw) -> dict:
    raw = raw or {}
    sd = (str(raw.get("switch_date") or "")).strip() or None
    if sd:
        try:
            date.fromisoformat(sd)
        except ValueError:
            raise ValueError("The heat pump switch-on date must be a date, like 2027-01-11")
    devices = device_list(raw.get("devices"))
    for d in devices:
        d["inside"] = None
    return {"switch_date": sd, "devices": devices}


def for_saving(groups: list[dict], heating: dict) -> dict:
    keep = ("id", "name", "multiplier", "nominal_w", "inside")
    return {
        "groups": [{"key": g["key"], "name": g["name"], "devices": [{k: d[k] for k in keep} for d in g["devices"]]}
                   for g in groups],
        "heating": {"switch_date": heating.get("switch_date"),
                    "devices": [{k: d[k] for k in keep if k != "inside"} for d in heating.get("devices", [])]},
    }


def load(cfg: dict) -> dict:
    """{'groups', 'heating', 'source'}; source is 'editor' once saved from the page."""
    p = path(cfg)
    if p.exists():
        saved = json.loads(p.read_text())
        return {"groups": build_groups(saved.get("groups")), "heating": build_heating(saved.get("heating")),
                "source": "editor"}
    seed = cfg.get("plugs") or {}
    if isinstance(seed, list):
        seed = {"groups": seed}
    return {"groups": build_groups(seed.get("groups")), "heating": build_heating(seed.get("heating")),
            "source": "config"}


def save(cfg: dict, groups_raw, heating_raw) -> dict:
    groups = build_groups(groups_raw)
    heating = build_heating(heating_raw)
    clash = {d["name"] for d in heating["devices"]} & {d["name"] for g in groups for d in g["devices"]}
    if clash:
        raise ValueError(f"{', '.join(sorted(clash))} is both a heat pump meter and a plug. Use it in one place only.")
    p = path(cfg)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(for_saving(groups, heating), indent=2, ensure_ascii=False))
    tmp.replace(p)
    return {"groups": groups, "heating": heating, "source": "editor"}


def all_devices(state: dict) -> list[dict]:
    return [d for g in state["groups"] for d in g["devices"]] + state["heating"]["devices"]

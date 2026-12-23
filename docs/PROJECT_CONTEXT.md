# Energy Monitor: project context

Context for continuing work on Steve's home energy dashboard. Lives in the repo at `docs/PROJECT_CONTEXT.md` and is updated with each change. Last updated 23 Dec 2026.

## What it is

A self-hosted dashboard that shows where the household's electricity and gas money goes, live power use, and whether the switch from a gas boiler to Panasonic air-to-air heat pumps pays off. It started as two projects (Heating Cost Tracker and Home Energy Tracker), now merged into one app.

- **Repo:** https://github.com/DervMan/Energy-Monitor (formerly `heating-cost-monitor`). Single branch: `main`.
- **Runs on:** Docker host `172.16.0.133` (Proxmox LXC), folder `/root/energy-monitor`, port **8099** (container listens on 8080).
- **Home Assistant:** `http://172.16.0.62:8123`.
- **Mac working copy:** `~/claude/127/Energy-Monitor`.
- **Old apps:** removed. A backup may remain at `/root/old-trackers-backup.tgz`.

## Data sources

| Source | What | How |
|---|---|---|
| OVO account | Daily electricity and gas kWh, plus each day's own unit rates and standing charges | `ovoenergy` library (unofficial API). Data arrives the next day. |
| Home Assistant, daily | Optional sensors in `home_assistant.statistics` (ac, hot_water, indoor_temp, solar, export) | Long-term statistics over WebSocket |
| Home Assistant, hourly | Smart plugs, UPS readings, the heat pump meter, and the live sensors | `app/sources/plugs.py`; synced every `plug_sync_minutes` (60) |
| Home Assistant, live | Grid, heat pump, solar, battery and plug power, about once a second | `app/live.py`, `subscribe_entities`, pushed to the page by server-sent events |
| Open-Meteo | Daily outdoor temperature (mean, min, max), hourly temperature for the Today view, current conditions for the Live tab | Free, no key |
| CSV import | Anything OVO or HA can't provide | Upload on the Bill and plugs tab |

## Hardware

- **Shelly EM Gen3** (S3EM-002CXCEU), in a waterproof box in the small roof space above the meter box, powered from a 13A plug (3A fuse). Wi-Fi from an AP in the same space.
  - Channel "House Mains Supply" is a 50A clamp on the **grey house-side tail after the supplier's 100A isolator** (the incoming cable was too thick for the clamp). Power entity: `sensor.shelly_em_gen3_house_mains_supply_power` (positive means importing).
  - Channel "Shelly-EM-Gen3-AC-Usage" is a 50A clamp for the heat pump circuit (heat pump not yet installed). Power entity: `sensor.shelly_em_gen3_ac_usage_power`.
  - The clamp extension is old speaker cable. The home-made Molex Micro-Fit 3.0 connector failed, so the fix was to cut the clamp lead, keep the factory plug on a short tail at the Shelly end, and join with Wagos or solder.
  - The EM Gen3 supports 50A and 80A clamps, but not 120A. It's accurate from 2 to 50A.
- **Smart plugs** (Tapo, and others in HA). See "Plug groups" below.
- **Heat pump:** Panasonic air-to-air, **install date 11 Jan 2027**. Gas is being disconnected (`keep_supply: false`). Hot water moves to an electric shower and undersink heaters.
- **Coming:** solar panels and a battery (inverter integration in HA, to be added under `live:`).

## Plug groups (saved from the dashboard to `data/plugs.json`)

- **Home lab:** Garage comms cab (UniFi UPS, `sensor.garage_unifi_ups_real_power`, multiplier 1.08 for UPS losses); Den UPS (QNAP and kit), plug 9 `sensor.qnap_smart_plug_9_current_power`, **plugged into Den (entire office)**.
- **Home Working:** Den (entire office), plug 3 `sensor.den_den_entire_office_plug_3_current_consumption`.
- **General Stuff:** Fridge/Freezer, Sony TV, Kitchen Water Heater, Bathroom Towel Rail, Home Office Tech (**plugged into Den (entire office)**).
- **Heat pump section:** switch-on date **2027-01-11**. This overrides `heating_switch_date` in `config.yaml`.
- "Plugged into" nets a nested plug out of its parent, so nothing is counted twice. It works across groups.
- The Live tab only shows plugs whose sensor reports **W**; kWh-only sensors still count on the other tabs.
- The Garage comms cab houses the firewall, APs, switch and an Asus Chromebox (Proxmox). Plan: put a plug on the Chromebox, move the UPS into a "Network" group, and add the Chromebox to Home lab, plugged into the comms cab.

## config.yaml highlights (`/root/energy-monitor/config/config.yaml`)

```yaml
heating_switch_date: 2027-01-11        # the plug editor's Heat pump date wins if set
gas:
  keep_supply: false
expected_scop: 3.5
expected_seer: 4.5                     # cooling estimate until real cooling data exists
boiler_electric_per_gas_kwh: 0.015
home_assistant:
  enabled: true
  url: http://172.16.0.62:8123
live:
  grid_power: sensor.shelly_em_gen3_house_mains_supply_power
  heat_pump_power: sensor.shelly_em_gen3_ac_usage_power
  # heat_pump_outside_grid_clamp: true   # set if the heat pump's supply splits off before the grid clamp
  light_sensor: sensor.plant_sensor_db64_illuminance     # garden lux, near where the panels will go
  # outdoor_temp_sensor: sensor.plant_sensor_db64_temperature   # in direct sun, so swap for a shaded sensor if you get one
  # grid_current / heat_pump_current / voltage: found automatically next to the power sensors; set them only if named differently
  # clamp_rating_a: 50
  # solar_power / battery_power / battery_soc: add when the solar and battery arrive
```

`.env` holds `OVO_USERNAME`, `OVO_PASSWORD`, `HA_TOKEN` and `PORT=8099`. `docker-compose.override.yml` (not in git) holds the Homepage labels (group Docker Prod, icon `mdi-lightning-bolt`, href uses `${PORT}`).

## The dashboard (tabs)

- **Overview:** **Today** (so far, against yesterday up to the same time, from the clamps and plugs; electricity only while gas heats the house), last month against the month before, "This month so far", "Last 30 days"; four KPI cards with sparklines; **"Where the extra money went"** (plain-English sentence, a bar split by cause, and lines that add up exactly); **timeline** of heating and the home lab with a temperature colour strip, with ranges **Today** (hourly, yesterday dotted) · 7 days · 30 days · 12 months; plugs today so far.
- **Live:** status and prices; **weather panel** (current conditions from Open-Meteo, your own outdoor temperature sensor if set, and "sunshine in the garden" from the lux sensor); **amps** alongside watts (measured from `…_current` sensors next to each power sensor, else estimated as W ÷ V and marked ≈; house current shown against the 50 A clamp); animated **flow diagram** (Solar, Grid, Battery to House to heat pump, plug groups and the rest), with a **By group / By device** switch; gauges plus "costing right now" (p/h); **Every device right now** tiles (tap one for its **last 24 hours**: hourly bars, today, yesterday, average, busiest hour; full screen on phones); rolling chart (5 minutes, 15 minutes, an hour); today so far.
- **Heating:** projection cards (typical year gas against all-electric, saving, since switching, COP, electricity baseline, hot water); **This year against last year** (each month on the same dates a year earlier, "Same weather" / "As billed", heating or whole bill, running difference); **What a day costs to heat or cool** (bars by temperature band, plus a calculator slider by the **day's high**, −5 to 30°C: heating gas against heat pump, a comfortable zone, and cooling, which gas can't do); heating cost by month; monthly detail; the degree-day maths charts tucked into a collapsed "The maths behind it".
- **Bill and plugs:** cost by month or day (stacked by category); monitored plugs table (average draw counts only days with readings); plug notes; data sources, CSV import, sync log, method notes.

## Key calculations

- **Heating maths (`app/analysis.py`):** OLS fits against heating degree days (15.5°C base). Gas era: `gas = hot water baseline + slope × HDD`. Electricity baseline in the gas era. Air-to-air fit after the switch. Typical-year costs at today's prices; effective COP. Cooling fit on days above the cooling threshold (18°C mean).
- **Bill split (`app/bill.py`):** each day's electricity is shared out in order: plugs (nested netted), then heating electricity (heat pump after the switch; boiler pump and fan at 1.5% of heating gas before it), then electric hot water, then the rest. Gas splits into heating and hot water/cooking. Each day is costed at its own rates.
- **What changed:** usage change priced at the earlier period's rates, plus a separate price-change line, so the parts add up exactly.
- **Today (`app/today.py`):** each hour today and yesterday from the hourly statistics (grid, heat pump, plugs); hours Home Assistant hasn't filed yet come from the live engine's per-hour buckets (kept for 50 hours, saved every minute). Costed at each day's rate, standing charge pro-rated.
- **Live (`app/live.py`):** house = grid + solar − battery charging (+ heat pump if `heat_pump_outside_grid_clamp`). Rest = house − heat pump − plugs. Today's totals are added up from live readings, saved every minute, and reset at midnight.

## Deploy workflow

1. Edit on the Mac in `~/claude/127/Energy-Monitor`, then `git add -A && git commit -m "…" && git push`.
2. On the server: `cd /root/energy-monitor && git pull && docker compose up -d --build --remove-orphans`.
3. Hard-refresh the browser (Cmd+Shift+R).
4. Tests: `python -m tests.test_synthetic`, `python -m tests.test_bill`, `python -m tests.test_today`. Demo data: `tests/demo_data.py`.

## Gotchas met along the way

- **Branches:** the server once checked out `main` before the merge and rebuilt the old heating tracker. Now resolved: `main` is the only branch.
- **GitHub auth on the Mac:** the default credential was the work account (SteveG-OVO). This repo uses DervMan with a fine-grained token (Contents: read/write on Energy-Monitor) stored via `git credential approve`. The repo's commit email is the noreply address `16895189+DervMan@users.noreply.github.com`, because GitHub blocks pushes that expose a private email.
- **Terminal paste:** `00~` and `01~` around pasted text are stuck bracketed-paste mode. Fix it by typing `printf '\e[?2004l'` or opening a new Terminal window.
- **Host Python** on the server has no PyYAML. Run checks inside the container: `docker compose exec energy-monitor python -c "…"`.
- **OVO timing:** data is next-day, so new plugs show "readings from <date>…" until OVO catches up.
- **Printing:** charts used to split across pages; print CSS now keeps cards whole.

## Open items and ideas

- [x] Merged into `main`; old apps and branch removed.
- [ ] 11 Jan: heat pump installed. Clamp its circuit; check whether its feed splits before the grid clamp (if House doesn't rise with the heat pump, set `heat_pump_outside_grid_clamp: true`).
- [ ] Solar and battery: add `solar_power`, `battery_power`, `battery_soc` (and an export tariff) under `live:` and `tariffs.export`.
- [ ] Chromebox plug, and a "Network" group for the comms cab.
- [ ] Optional: flatten summer "heating" blips on the timeline; leave gaps where OVO has no data.
- [x] Today view from the clamps and plugs (Overview period button and timeline range).
- [x] Weather and garden-light panel on the Live tab.
- [ ] Optional: "at this rate, about £X a day" under the live cost; expose live cost to Homepage.
- [ ] Optional: expected against actual electricity chart (option C) after the switch.

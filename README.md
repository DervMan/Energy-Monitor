# Energy Monitor

Where the household's electricity and gas money goes, and whether the switch from a gas boiler to Panasonic air-to-air heating is paying off. It runs as one Docker container next to Home Assistant.

The dashboard has three tabs:

- **Overview**: this month against last, with the reasons it changed (heating, each plug group, the rest of the house, standing charges, rate changes) as a waterfall; a 12-month timeline of heating and the home lab against the outdoor temperature; and what the monitored plugs have used so far today.
- **Heating**: gas boiler against air-to-air, weather-adjusted, at today's prices; each month against the same days a year earlier; heat needed and whole-house electricity against degree days; the monthly detail table.
- **Bill and plugs**: cost by month or day split into heating, hot water, each plug group and the rest; the monitored plugs and what they cost; data sources, CSV import and the sync log.

This merges the earlier Heating Cost Tracker and Home Energy Tracker.

## Data sources

| Source | What it gives | Notes |
|---|---|---|
| OVO account | Daily electricity and gas kWh, plus OVO's daily unit rates and standing charges | Uses the community `ovoenergy` library (OVO's unofficial API). Backfills from `backfill_from`. |
| Home Assistant | Air-to-air kWh, indoor temperature, and later solar and export | Reads long-term statistics, so it backfills as far as HA has data. |
| Home Assistant, hourly | Smart plugs, UPS readings and the heat pump meter | Set up in **Edit plugs**. W, kWh or % sensors. Synced every hour (`plug_sync_minutes`). |
| CSV import | Anything OVO or HA can't provide | Upload from the dashboard. Half-hourly files are summed into days. |
| Open-Meteo | Daily outdoor temperature for your location | Free, no key needed. |

If more than one source has the same value, the order in `source_priority` decides which one is used.

## Setup

1. Copy `.env.example` to `.env` and add your OVO login and a Home Assistant long-lived token.
2. Copy `config/config.example.yaml` to `config/config.yaml` and edit it. At minimum, set `heating_switch_date`, `location` and current `tariffs`.
3. Run `docker compose up -d --build`, then open `http://<host>:8099`. To run it on another port alongside an older tracker, put `PORT=8100` in `.env`.
4. Click **Edit plugs** to add smart plugs and the heat pump meter.

The first sync backfills about 15 months, which takes a minute or two. After that it syncs every 6 hours, or when you click **Sync now**.

To show it inside Home Assistant, add a **Webpage** dashboard card pointing at `http://<host>:8099`.

## Live tab

Power right now, pushed from Home Assistant about once a second: an animated flow diagram (solar, grid and battery into the house; heat pump, plug groups and the rest out of it), gauges with what it's costing per hour, a rolling chart of the last 5 minutes to an hour, and today's running totals.

Set the sensors under `live:` in `config.yaml` (power sensors in W; kW is converted):

- `grid_power`: a clamp on the meter tails, such as a Shelly EM's second channel. Positive is importing, negative exporting; set `grid_invert: true` if yours reads the other way. With this the house total is grid + solar − battery charging, and *Rest of the house* is whatever the plugs and heat pump don't account for.
- `heat_pump_power`: the clamp on the heat pump. If unset, a power sensor from the editor's Heat pump section is used.
- `solar_power`, `battery_power` (positive is charging), `battery_soc`: from the inverter's integration. Their boxes appear once set.

Plugs that report power (W) are included automatically, with nested plugs netted out as on the other tabs. Today's totals are added up from the live readings and saved every minute, so a restart keeps the day (time while the app is down isn't counted). The live view only needs Home Assistant; OVO's data arrives the next day.

## Monitored plugs

Click **Edit plugs** to add smart plugs, UPS readings and the heat pump meter. Pick each sensor from the list (it shows Home Assistant sensors with long-term statistics in W, kWh or %), name it and put it in a group. Each group gets its own line in the bill.

- **Plugged into**: when a plug sits behind another plug or a UPS, say so. The parent then shows only what the plugs behind it don't account for, so nothing is counted twice. It works across groups, for example a NAS in *Home lab* behind the office plug in *Home working*.
- **Multiplier**: 1 for anything measured at the wall. About 1.08 for a reading taken from a UPS's own output, to add back the UPS's conversion losses.
- **Rated W**: only for a sensor that reports load in %.
- **Heat pump**: the clamp or meter on the heat pump's own supply, and the switch-on date. Its whole days become the measured air-to-air figure (source `clamp`), and the date overrides `heating_switch_date`.

Plugs are saved to `data/plugs.json`. Until the first save they come from the `plugs` section of `config.yaml`. A plug's history starts when Home Assistant first recorded it; before that its use is counted in *Rest of the house*, and the page says so.

## Panasonic air-to-air metering

Everything depends on knowing the air-to-air's own electricity use. There are two options:

1. **Panasonic Comfort Cloud.** Install the `panasonic_cc` HACS integration and tick *Enable daily energy sensors*. It creates *Daily Heating Energy* and *Daily Cooling Energy* sensors for each unit. Put the heating sensors under `ac` and the cooling sensors under `ac_cooling`. If the sensors have no `state_class` (check in Developer tools > Statistics), use `mode: daily_max`.
2. **CT clamp** (recommended long-term). A Shelly EM or Pro EM on the air-to-air circuit is independent of Panasonic's cloud, and stays accurate once solar and battery are fitted.

Without either, the tool estimates air-to-air use from whole-house electricity minus your gas-era baseline. That estimate is rough, and it stops being reliable once solar arrives.

## How the comparison works

- **Heating degree days (HDD).** Each day's HDD is 15.5°C minus the mean outdoor temperature, or 0 if that's negative. Heating energy scales roughly linearly with HDD.
- **Electricity baseline.** Whole-house electricity in the gas era is fitted the same way (`kWh/day = fixed use + slope × HDD`). That is what the house uses without the air-to-air. After the switch, the dashboard compares actual electricity with what the baseline expects in each day's weather. The difference is the extra electricity (the air-to-air, plus electric hot water if gas is disconnected). It is shown as a card, a chart against degree days, and a monthly column. The monthly heating-cost chart also draws total grid electricity as purple lines (gas-year months dashed, air-to-air months solid, a hollow dot for the month in progress). Those lines use the rate recorded for each day, so they never re-price when your tariff changes; the bars use today's prices. Once solar arrives, whole-house import falls for reasons unrelated to heating, so rely on the air-to-air's own sensor then.
- **Gas era fit.** The gas era is fitted as `gas kWh/day = hot water baseline + slope × HDD`. The baseline is hot water and cooking.
- **Gas disconnected (`keep_supply: false`).** The headline compares everything gas used to do (heating + hot water/cooking + the gas standing charge) with its all-electric replacement (air-to-air + electric shower and undersink heaters). Hot water electricity comes from a `hot_water` sensor if you have one, otherwise it's estimated as last year's gas hot water × `hot_water_electric_factor` (0.85). If the gas were kept, the comparison would cover heating only.
- **Air-to-air era fit.** Fitted the same way on the air-to-air's electricity use.
- **Typical-year cost.** Each slope × the reference year's HDD × today's unit rate. Using one weather year and one set of prices for both systems makes it like-for-like.
- **Effective COP.** Calculated as (gas slope × boiler efficiency) ÷ air-to-air slope: the real-world heat out per kWh in.
- **Since switching.** Actual air-to-air heating cost compared with the gas-era model run on the same days' weather.
- **Solar (next year).** Air-to-air kWh covered by your own solar are costed at the export rate, the income you gave up, rather than the import rate. Add the `solar` and `export` statistics and an export tariff when it's installed.

Before any air-to-air data exists, the dashboard shows an *expected* cost based on `expected_scop`, so you have a forecast from day one.

## Bill breakdown

Each day's electricity is shared out in this order, each part capped so the total never exceeds the meter: monitored plugs, then heating electricity (the heat pump after the switch; the boiler's pump and fan before it, estimated as `boiler_electric_per_gas_kwh` of the heating gas), then electric hot water once the gas is off, then the rest of the house. Gas splits into heating and hot water/cooking using the gas-era fit. Every day is costed at that day's own rates, so history never re-prices.

The month comparison on the Overview tab prices each part's change in usage at the earlier period's rates and gives rate changes their own step, so the steps add up exactly to the change in the bill.

## Caveats

- OVO's API is unofficial and could change. If OVO sync fails, the sync log will show it. You can import a CSV instead, or point `electricity` and `gas` at Home Assistant sensors (for example a Hildebrand Glow or a meter integration).
- Hot water estimate. Without a meter on the shower circuit, the electric hot water figure is an estimate. A CT clamp on the shower circuit makes it measured; the undersink heaters are small and can stay estimated.
- A plug that powers hot water (an undersink heater, say) is counted as a plug, and the electric hot water estimate doesn't know about it. If you meter hot water with plugs, also add those sensors under `hot_water`, so the estimate is replaced by the measured figure.
- Comfort changes the result. If the air-to-air keeps the house warmer than the boiler did, it will cost more for that reason alone. Add an `indoor_temp` sensor to see this in the monthly table.
- Treat the fits as reliable only once there are several weeks of cold-weather data in each era.

## Files

```
app/main.py              web server, sync scheduler, plug editor API
app/analysis.py          the heating comparison maths
app/bill.py              the bill breakdown and plugs today so far
app/plugs.py             plug groups: validation, plugs.json
app/sources/             ovo.py, homeassistant.py, plugs.py (hourly), weather.py, csv_import.py
app/static/index.html    dashboard (Plotly, bundled locally as static/plotly.min.js)
tests/test_synthetic.py  checks the maths recovers known values: python -m tests.test_synthetic
tests/test_bill.py       checks the bill split and plug netting: python -m tests.test_bill
tests/demo_data.py       fills a database with made-up data to try the dashboard
```

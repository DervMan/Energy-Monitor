"""Bill breakdown checks: run with  python -m tests.test_bill  from the project root."""
from datetime import date, datetime, timezone
from zoneinfo import ZoneInfo

from app import bill, plugs
from app.db import DB

TZ = ZoneInfo("Europe/London")


def hours(db, sid, day, watts, kind="power"):
    rows = []
    for h in range(24):
        ts = int(datetime(day.year, day.month, day.day, h, tzinfo=TZ).astimezone(timezone.utc).timestamp())
        rows.append((sid, ts, watts))
    db.upsert_hourly(sid, kind, "W", rows)


def main():
    cfg = {"timezone": "Europe/London", "boiler_electric_per_gas_kwh": 0.015, "db_path": ":memory:"}
    state = {"groups": plugs.build_groups([
        {"name": "Home working", "devices": [{"id": "sensor.office", "name": "Office"}]},
        {"name": "Home lab", "devices": [{"id": "sensor.nas", "name": "NAS", "inside": "Office"}]},
    ]), "heating": plugs.build_heating({}), "source": "config"}
    db = DB(":memory:")
    day = date(2026, 11, 10)
    hours(db, "sensor.office", day, 100)     # 2.4 kWh, including the NAS
    hours(db, "sensor.nas", day, 40)         # 0.96 kWh
    rows = [{"date": day.isoformat(), "d": day, "era": "gas", "electricity": 10.0, "gas": 30.0, "heat_gas": 25.0,
             "eu": 0.25, "gu": 0.06, "es": 0.5, "gs": 0.3, "temp": 6.0, "hdd": 9.5}]
    out = bill.build(cfg, rows, state, db, today=date(2026, 11, 20))
    d = out["days"][0]
    k = d["kwh"]
    assert abs(k["home_lab"] - 0.96) < 1e-6, k                    # NAS counted once, in its own group
    assert abs(k["home_working"] - 1.44) < 1e-6, k                # office minus the NAS
    assert abs(k["heating_elec"] - 25 * 0.015) < 1e-6, k          # boiler pump and fan before the switch
    assert abs(sum(v for kk, v in k.items() if not kk.endswith("_gas")) - 10.0) < 1e-6, k   # shares add up to the meter
    assert abs(k["heating_gas"] - 25) < 1e-9 and abs(k["hot_water_gas"] - 5) < 1e-9
    assert abs(d["cost"]["standing"] - 0.8) < 1e-9
    # Plugs can never claim more than the meter recorded.
    rows[0]["electricity"] = 1.0
    k2 = bill.build(cfg, rows, state, db, today=date(2026, 11, 20))["days"][0]["kwh"]
    assert abs(sum(v for kk, v in k2.items() if not kk.endswith("_gas")) - 1.0) < 1e-6 and k2["rest"] == 0, k2
    # Validation messages
    for bad, msg in [([{"name": "", "devices": []}], "needs a name"),
                     ([{"name": "A", "devices": [{"id": "light.x"}]}], "sensor id"),
                     ([{"name": "A", "devices": [{"id": "sensor.a", "name": "X"}, {"id": "sensor.b", "name": "X"}]}], "unique"),
                     ([{"name": "A", "devices": [{"id": "sensor.a", "name": "X", "inside": "Y"}]}], "no plug has")]:
        try:
            plugs.build_groups(bad)
            raise AssertionError(f"accepted {bad}")
        except ValueError as e:
            assert msg in str(e), e
    print("ALL OK")


if __name__ == "__main__":
    main()

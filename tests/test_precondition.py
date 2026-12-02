"""Preconditioning: pure rules, the minute tick against fake HA/evcc objects, and the wiring into runner and API."""
from datetime import datetime, timedelta, timezone

import pytest

from evccplan import precondition as pc
from evccplan.clients import ApiError, EvccClient, HAClient
from evccplan.config import Config
from evccplan.models import Item, Route
from evccplan.runner import Runner
from evccplan.store import Store
from test_e2e import env  # noqa: F401  (fixture)

UTC = timezone.utc
NOW = datetime(2026, 12, 1, 7, 0, tzinfo=UTC)


def test_lead_inside_temp_and_extra_charge_time():
    assert pc.lead_min(0, 15, 20) == 20 and pc.lead_min(15, 15, 20) == 0 and pc.lead_min(None, 15, 20) == 0
    assert pc.lead_min(-100, 15, 20) == 60
    assert pc.inside_temp(0.0) == 3.0 and pc.inside_temp(None) is None
    cfg = Config(precond_heater_kw=3, charge_power_kw=11, charge_loss_margin=0.15)
    assert pc.charge_extra_min(0, cfg) == 0 and pc.charge_extra_min(20, cfg) == 10      # 6.4 min, steps of 5


class Car:
    """Stands in for both clients: evcc loadpoint plus HA climate entity."""
    def __init__(self):
        self.lp = {"vehicleName": "db:1", "connected": True, "charging": False, "vehicleSoc": 60.0, "mode": "pv", "limitSoc": 0}
        self.climate = {"state": "off", "modes": ["off", "auto"]}
        self.calls, self.fail_climate = [], False

    def state(self):
        return {"loadpoints": [dict(self.lp)]}

    def set_mode(self, lp, mode):
        self.calls.append(("mode", lp, mode))
        self.lp["mode"] = mode

    def set_always_charge(self, lp, value):
        self.calls.append(("always", lp, value))
        self.lp["alwaysCharge"] = value

    def set_limit_soc(self, lp, soc):
        self.calls.append(("limit", lp, soc))
        self.lp["limitSoc"] = soc

    def climate_state(self, entity):
        return dict(self.climate)

    def climate_on(self, entity, temperature, modes):
        if self.fail_climate:
            raise ApiError("boom")
        self.calls.append(("climate", entity, temperature))

    def notify(self, *a):
        pass


def setup(dry=False, outside=-3.0, depart_in=15, target=60):
    car, store, clock = Car(), Store(":memory:"), {"now": NOW}
    cfg = Config(ha_url="http://ha", ha_token="t", dry_run=dry)
    runner = Runner(cfg, store, car, car, None, lambda: clock["now"])
    store.put("climate_entities", {"db:1": "climate.car"})
    depart = (NOW + timedelta(minutes=depart_in)).strftime("%Y-%m-%dT%H:%M:%SZ")
    runner._state = {"vehicle": {"name": "db:1"}, "items": [{
        "key": "a@2026-12-01", "title": "Visit", "status": "geplant", "leg_from": None, "start": depart, "depart": depart,
        "target_chain": target, "precond": {"on": True, "outside_c": outside, "lead_min": 20}}]}
    return car, store, clock, pc.Preconditioner(runner)


def test_heats_once_keeps_charging_and_restores_when_climate_stops():
    car, store, clock, p = setup()                          # -3 outside + 3 offset = 0 inside -> 20 min lead
    p.tick()
    assert car.calls == [("climate", "climate.car", 20.0), ("mode", 1, "minpv"), ("limit", 1, 100)]
    car.climate["state"] = "auto"
    clock["now"] += timedelta(minutes=2)
    p.tick()
    car.climate["state"] = "off"                            # the car switched the heating off itself
    clock["now"] += timedelta(minutes=8)
    p.tick()
    assert car.calls[3:] == [("mode", 1, "pv"), ("limit", 1, 0)]
    p.tick()
    assert len(car.calls) == 5 and not store.get("precond_active")     # never a second time


@pytest.mark.parametrize("mode, always, expected, after", [
    ("smart", "off", [("always", 1, "once")], ("smart", "off")),
    ("off", "off", [("mode", 1, "smart"), ("always", 1, "once")], ("off", "off")),
    ("smart", "on", [], ("smart", "on")),                              # already always charging: stays
    ("now", "off", [], ("now", "off")),
])
def test_current_evcc_uses_always_charge_once(mode, always, expected, after):
    car, store, clock, p = setup()
    car.lp.update(mode=mode, alwaysCharge=always)
    p.tick()
    assert car.calls[1:] == expected + [("limit", 1, 100)]
    car.climate["state"] = "auto"
    p.tick()
    car.climate["state"] = "off"
    p.tick()
    assert (car.lp["mode"], car.lp["alwaysCharge"], car.lp["limitSoc"]) == (*after, 0)


@pytest.mark.parametrize("change", ["unplugged", "soc_rises", "timeout", "switched_off"])
def test_minimum_charging_ends(change):
    car, store, clock, p = setup()
    p.tick()
    if change == "unplugged":
        car.lp["connected"] = False
    elif change == "soc_rises":
        car.lp["vehicleSoc"] = 62.0
    elif change == "timeout":
        clock["now"] += timedelta(minutes=15 + pc.GRACE_MIN)
    else:
        pc.set_switch(store, "a@2026-12-01", False, "2026-12-01T07:15:00Z")
    p.tick()
    assert car.lp["mode"] == "pv" and car.lp["limitSoc"] == 0 and not store.get("precond_active")


def test_waits_for_plan_target_keeps_manual_changes_and_survives_restart():
    car, store, clock, p = setup(target=80)
    car.lp.update(charging=True, vehicleSoc=70.0)
    p.tick()
    assert [c[0] for c in car.calls] == ["climate"]                 # still charging to the target
    car.lp.update(charging=False, vehicleSoc=80.0)
    p.tick()
    assert car.lp["mode"] == "minpv"
    car.lp["mode"] = "now"                                          # changed by hand while heating
    car.lp["connected"] = False
    pc.Preconditioner(p.runner).tick()                              # state comes from the database
    assert car.lp["mode"] == "now" and car.lp["limitSoc"] == 0


@pytest.mark.parametrize("kwargs, prepare", [
    ({"outside": 14.0}, None),                                      # 17 inside: warm enough
    ({"outside": None}, None),                                      # no temperature at all
    ({"depart_in": 45}, None),                                      # too early
    ({}, lambda car, store: car.lp.update(connected=False)),
    ({}, lambda car, store: pc.set_switch(store, "a@2026-12-01", False, "x")),
    ({}, lambda car, store: store.put("climate_entities", {})),
    ({"dry": True}, None),
])
def test_no_writes(kwargs, prepare):
    car, store, clock, p = setup(**kwargs)
    if prepare:
        prepare(car, store)
    p.tick()
    assert car.calls == []


def test_command_is_sent_even_if_the_state_still_says_on():
    car, store, clock, p = setup()
    car.climate["state"] = "auto"                           # stale: cloud updates arrive hours late
    p.tick()
    assert car.calls[0] == ("climate", "climate.car", 20.0)


def test_late_item_keeps_its_target_and_does_not_end_while_still_charging_towards_it():
    car, store, clock, p = setup(target=None)
    p.runner._state["items"][0].update(status="zu_spaet", target_alone=80)
    car.lp.update(charging=True, vehicleSoc=24.0)
    p.tick()
    car.lp["vehicleSoc"] = 30.0                             # normal charging, not "rising despite heating"
    p.tick()
    assert [c[0] for c in car.calls] == ["climate"] and store.get("precond_active")["hold"] is None


def test_failures_give_up_after_three_tries():
    car, store, clock, p = setup()
    car.fail_climate = True
    for _ in range(5):
        p.tick()
    assert car.calls == [] and "a@2026-12-01" in store.get("precond_done")


def test_short_trips_are_off_by_default_but_can_be_switched_on():
    cfg, store = Config(min_car_km=4), Store(":memory:")
    item = lambda km, target: Item(event=None, route=Route(km, 10), target_alone=target)
    assert pc.default_on(item(40, 45), 30, cfg) and pc.default_on(Item(event=None), 30, cfg)
    assert not pc.default_on(item(2, 45), 30, cfg) and not pc.default_on(item(9, 15), 30, cfg)
    assert not pc.is_on(store, "k", False)
    pc.set_switch(store, "k", True, "x")
    assert pc.is_on(store, "k", False)
    pc.set_switch(store, "k", False, "x")
    assert not pc.is_on(store, "k", True)
    car, _, _, p = setup()
    p.runner._state["items"][0]["precond"]["on"] = False
    p.tick()
    assert car.calls == []


def test_run_adds_charging_time_and_marks_items(env):
    srv, cfg, runner, state, ors, store = env
    before = runner.run(force_dry=True)["desired"]["time"]
    cfg.precond_threshold_c, cfg.precond_target_c = 25, 40          # forecast is 12 °C: 15 inside -> 25 min lead
    store.put("climate_entities", {"db:1": "climate.car"})
    res = runner.run(force_dry=True)
    item = next(i for i in res["items"] if i["status"] == "geplant")
    assert item["precond"] == {"on": True, "outside_c": 12.0, "lead_min": 25}
    assert res["desired"]["time"] < before and res["vehicles"] == {"db:1": "Ioniq 5"}
    pc.set_switch(store, item["key"], False, item["start"])
    assert runner.run(force_dry=True)["desired"]["time"] == before


def test_evcc_write_paths(env):
    srv = env[0]
    evcc = EvccClient(srv.url, "tok")
    evcc.set_mode(1, "minpv")
    evcc.set_limit_soc(1, 100)
    evcc.set_always_charge(1, "once")
    HAClient(srv.url, "tok").climate_on("climate.car", 20, ["off", "auto"])
    assert [c[1] for c in srv.calls] == ["/api/loadpoints/1/mode/minpv", "/api/loadpoints/1/limitsoc/100",
                                         "/api/loadpoints/1/alwayscharge/once",
                                         "/api/services/climate/set_hvac_mode", "/api/services/climate/set_temperature"]

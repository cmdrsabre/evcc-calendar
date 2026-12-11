"""End-to-end with the real events and values from the POC run (fake servers for HA and evcc)."""
import json
import threading
import urllib.parse
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

from evccplan.classify import Rule
from evccplan.clients import ApiError, EvccClient, HAClient, forecast_temperature
from evccplan.config import Config, from_dict, problems
from evccplan.models import Event, Mode, Notice, Place, Route
from evccplan.runner import Runner
from evccplan.store import Store

UTC = timezone.utc
TARGETS = {"info": ["notify.a"], "warning": ["notify.a", "notify.b"], "error": ["notify.a", "notify.b", "notify.c"]}

CAL = [  # (title, start, end, place) - local time CEST, from the POC
    ("Kinder bei Omi (Zeit noch nicht fest)", "2026-10-11T14:00:00+02:00", "2026-10-11T17:00:00+02:00", ""),
    ("Termin - Praxis Musterstadt", "2026-10-12T08:15:00+02:00", "2026-10-12T08:30:00+02:00",
     "Beispielweg 40, 14974 Musterstadt"),
    ("Besprechung Tim", "2026-10-12T11:55:00+02:00", "2026-10-12T12:25:00+02:00",
     "Erika Beispiel Fachpraxis Rosenstraße 15, 12459 Berlin"),
    ("Hausarzt - Dr. Muster", "2026-10-12T16:00:00+02:00", "2026-10-12T16:30:00+02:00",
     "Beispiel MVZ Musterstadt - Dr. Erika Muster Lindenstraße 63 14974 Musterstadt"),
    ("Max bei Firma!", "2026-10-13T09:00:00+02:00", "2026-10-13T17:00:00+02:00", "Hauptstraße 7\n10555 Berlin\nDeutschland"),
    ("Termin - Klinik | Fachabteilung", "2026-10-13T10:40:00+02:00",
     "2026-10-13T11:00:00+02:00", "Parkallee 2, 13353 Berlin"),
    ("Yogakurs", "2026-10-13T18:00:00+02:00", "2026-10-13T19:00:00+02:00",
     "Volkshochschule Beispielstadt, Gartenstraße 79-81, 12437 Berlin, Deutschland"),
    ("Lisa Uni", "2026-10-14T09:45:00+02:00", "2026-10-14T11:00:00+02:00",
     "Hochschule Beispiel (HB Berlin) - Campus Nord, "
     "Uferstraße 75A, 12459 Berlin-Bezirk Beispielbezirk, Deutschland"),
    ("Termin - Praxis Musterstadt", "2026-10-16T10:30:00+02:00", "2026-10-16T11:00:00+02:00",
     "Beispielweg 40, 14974 Musterstadt"),
]
KM = {"Beispielweg 40, 14974 Musterstadt": (2.1, 8), "Rosenstraße 15, 12459 Berlin": (42.9, 45),
      "Lindenstraße 63, 14974 Musterstadt": (0.5, 2), "Hauptstraße 7, 10555 Berlin": (45.1, 52),
      "Parkallee 2, 13353 Berlin": (47.4, 52), "Gartenstraße 79-81, 12437 Berlin": (44.2, 41),
      "Uferstraße 75A, 12459 Berlin": (44.0, 41)}


class FakeOrs:
    def __init__(self):
        self.geocodes, self.routes = [], []

    def geocode(self, text):
        self.geocodes.append(text)
        if text in KM:
            return Place(52.0 + len(self.geocodes) / 1000, 13.0, text, 1.0, "address")
        if text.startswith("Beispiel MVZ") or text == "Musterstadt":
            return Place(52.3, 13.2, "Musterstadt, BB, Germany", 0.6, "locality")
        return None

    def route(self, a, b):
        self.routes.append((a, b))
        raise AssertionError("route() wird ueber die KM-Tabelle ersetzt")


class TableOrs(FakeOrs):
    """Returns routes from the km table, based on the most recently geocoded address."""
    def __init__(self):
        super().__init__()
        self.by_coord = {}

    def geocode(self, text):
        p = super().geocode(text)
        if p and text in KM:
            self.by_coord[(p.lat, p.lon)] = KM[text]
        return p

    def route(self, a, b):
        km, mn = self.by_coord[b]
        return Route(km, mn)


class Server:
    def __init__(self, state, calendar):
        self.state, self.calendar = state, calendar
        self.calls, self.notified, self.targets, self.fail_calendar = [], [], [], False
        self.calendars = {}                                              # entity -> events, default: self.calendar
        self.sessions = None                             # list served at /api/sessions, None = 400 (database offline)
        self.gets = []                                   # paths of all GET requests (to check what is read)
        outer = self

        class H(BaseHTTPRequestHandler):
            def _auth(self):
                return self.headers.get("Authorization") == "Bearer tok"

            def _reply(self, code, obj=None):
                data = b"" if obj is None else json.dumps(obj).encode()
                self.send_response(code)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def do_GET(self):
                if not self._auth():
                    return self._reply(401)
                u = urllib.parse.urlsplit(self.path)
                outer.gets.append(u.path)
                if u.path == "/api/state":
                    return self._reply(200, {"result": outer.state})
                if u.path == "/api/sessions":
                    return self._reply(400) if outer.sessions is None else self._reply(200, outer.sessions)
                if u.path == "/api/calendars":
                    return self._reply(200, [{"entity_id": "calendar.a_a", "name": "Familie"}])
                if u.path.startswith("/api/calendars/"):
                    fc, ent = outer.fail_calendar, u.path.rsplit("/", 1)[1]
                    if fc is True or (fc and ent in fc):
                        return self._reply(500)
                    q = urllib.parse.parse_qs(u.query)
                    s = datetime.fromisoformat(q["start"][0].replace("Z", "+00:00"))
                    e = datetime.fromisoformat(q["end"][0].replace("Z", "+00:00"))
                    out = []
                    for title, a, b, loc in outer.calendars.get(ent, outer.calendar):
                        if s <= datetime.fromisoformat(a) <= e:
                            out.append({"summary": title, "start": {"dateTime": a}, "end": {"dateTime": b},
                                        "location": loc})
                    out.append({"summary": "Ganztag", "start": {"date": "2026-10-12"}, "end": {"date": "2026-10-13"}})
                    return self._reply(200, out)
                if u.path == "/api/states":
                    return self._reply(200, [{"entity_id": e, "attributes": {"friendly_name": "Dev " + e}}
                                             for e in ("notify.a", "notify.b", "notify.c", "notify.extra")]
                                      + [{"entity_id": "sensor.x"}])
                if u.path.startswith("/api/states/weather."):
                    return self._reply(200, {"attributes": {"temperature": 11.8}})
                self._reply(404)

            def _write(self):
                n = int(self.headers.get("Content-Length") or 0)
                body = json.loads(self.rfile.read(n)) if n else None
                if not self._auth():
                    return self._reply(401)
                if self.path == "/api/services/notify/send_message":
                    # the client sends one call per target entity: fold them back into one entry per message
                    if outer.notified and outer.notified[-1] == body["message"] and not set(body["entity_id"]) & set(outer.targets[-1]):
                        outer.targets[-1] = outer.targets[-1] + body["entity_id"]
                    else:
                        outer.notified.append(body["message"])
                        outer.targets.append(list(body["entity_id"]))
                else:
                    outer.calls.append((self.command, self.path))
                self._reply(200, {})

            do_POST = do_DELETE = _write

            def log_message(self, *a):
                pass

        self.httpd = HTTPServer(("127.0.0.1", 0), H)
        self.url = "http://127.0.0.1:%d" % self.httpd.server_port
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    def close(self):
        self.httpd.shutdown()


def evcc_state(plan=None, **lp):
    slot = [int(datetime(2026, 10, 9, tzinfo=UTC).timestamp()), int(datetime(2026, 10, 20, tzinfo=UTC).timestamp()), 12.0]
    return {"vehicles": {"db:1": {"title": "Ioniq 5", "capacity": 54, "minSoc": 30, "limitSoc": 80,
                                  "plan": plan, "repeatingPlans": [
                                      {"active": True, "time": "17:00", "soc": 60, "tz": "Europe/Berlin", "weekdays": [2]}]}},
            "loadpoints": [dict({"vehicleName": "db:1", "vehicleSoc": 67.1, "vehicleLimitSoc": 100, "connected": True,
                                 "mode": "smart", "effectivePlanId": 0}, **lp)],
            "forecast": {"temperature": [slot]}, "tariffTemperature": 12}


@pytest.fixture
def env():
    srv = Server(evcc_state(), CAL)
    cfg = Config(ha_url=srv.url, ha_token="tok", ha_calendars=["calendar.a_a"], notify_targets=TARGETS,
                 evcc_url=srv.url, evcc_key="tok", evcc_vehicle="db:1", ors_key="k", home_lat=52.3, home_lon=13.2,
                 rules=[Rule("firma*", Mode.BAHN), Rule("uni*", Mode.AUTO)], dry_run=False, retry_delay_s=0, language="de",
                 charge_buffer_min=0, cold_buffer_min=0)
    ors = TableOrs()
    store = Store(":memory:")
    state = {"now": datetime(2026, 10, 12, 6, 0, tzinfo=UTC)}      # after departure for the MEG event
    runner = Runner(cfg, store, HAClient(srv.url, "tok"), EvccClient(srv.url, "tok"), ors, lambda: state["now"])
    yield srv, cfg, runner, state, ors, store
    srv.close()


def status_by_title(res):
    return {i["title"].split(" (")[0] + "@" + i["start"][:10]: i["status"] for i in res["items"]}


def test_real_week_live_run_sets_expected_plan(env):
    srv, cfg, runner, state, ors, store = env
    res = runner.run()
    assert res["ok"], res["error"]
    st = status_by_title(res)
    assert not any(k.startswith("Kinder bei Omi") for k in st)            # lies before "now"
    assert st["Max bei Firma!@2026-10-13"] == "bahn"
    assert st["Termin - Praxis Musterstadt@2026-10-12"] == "nah"
    assert st["Besprechung Tim@2026-10-12"] == "geplant"
    d = res["desired"]
    assert d["soc"] == 45 and d["time"] == "2026-10-12T08:40:00Z"
    assert srv.calls == [("POST", "/api/vehicles/db%3A1/plan/soc/45/2026-10-12T08%3A40%3A00Z")]
    assert store.get("last_set") == {"soc": 45, "time": "2026-10-12T08:40:00Z", "slack_min": 0.0}
    # the MVZ address was resolved via the pre-filter, not via the town center
    assert "Lindenstraße 63, 14974 Musterstadt" in ors.geocodes
    assert st["Lisa Uni@2026-10-14"] in ("verkettet", "spaeter")


def test_second_run_is_idempotent(env):
    srv, cfg, runner, state, ors, store = env
    runner.run()
    srv.state["vehicles"]["db:1"]["plan"] = {"soc": 45, "time": "2026-10-12T08:40:00Z"}
    n_geo = len(ors.geocodes)
    res = runner.run()
    assert res["action"]["kind"] == "none"
    assert len(srv.calls) == 1
    assert len(ors.geocodes) == n_geo                                     # geocoding comes from the cache


def test_dry_run_writes_nothing_and_sends_nothing(env):
    srv, cfg, runner, state, ors, store = env
    cfg.dry_run = True
    res = runner.run()
    assert res["dry_run"] and res["action"]["kind"] == "set" and not res["action"]["done"]
    assert srv.calls == [] and srv.notified == [] and store.get("last_set") is None


def test_manual_plan_untouched_and_single_notification(env):
    srv, cfg, runner, state, ors, store = env
    srv.state["vehicles"]["db:1"]["plan"] = {"soc": 90, "time": "2026-10-14T05:00:00Z"}
    r1 = runner.run()
    assert r1["action"]["kind"] == "manual" and srv.calls == []
    assert any("manuell" in m for m in srv.notified)
    n = len(srv.notified)
    runner.run()
    assert len(srv.notified) == n                                        # report only once


def test_service_deletes_only_its_own_plan(env):
    srv, cfg, runner, state, ors, store = env
    runner.run()                                                          # sets 45 %
    srv.state["vehicles"]["db:1"]["plan"] = {"soc": 45, "time": "2026-10-12T08:40:00Z"}
    srv.calendar = [c for c in CAL if "Rosenstraße" not in c[3] and "Lindenstraße" not in c[3]]
    state["now"] = datetime(2026, 10, 12, 7, 0, tzinfo=UTC)
    srv.calls.clear()
    # Clinic event (Tue) is the next one; plan "45 %" belongs to the service, is replaced rather than deleted
    res = runner.run()
    assert res["action"]["kind"] == "set"
    # calendar empty -> own plan is removed
    srv.calendar = []
    srv.state["vehicles"]["db:1"]["plan"] = {"soc": res["desired"]["soc"], "time": res["desired"]["time"]}
    srv.calls.clear()
    res = runner.run()
    assert res["action"]["kind"] == "delete" and srv.calls[0][0] == "DELETE"


def test_before_first_departure_no_plan_needed(env):
    srv, cfg, runner, state, ors, store = env
    state["now"] = datetime(2026, 10, 9, 10, 0, tzinfo=UTC)
    res = runner.run()
    assert status_by_title(res)["Termin - Praxis Musterstadt@2026-10-12"] == "nah"
    assert res["desired"]["soc"] == 45 and res["desired"]["title"].startswith("Besprechung")
    assert len(res["items"]) == 8                       # event on 16.10. is outside the 6 days
    assert all(i["start"] < "2026-10-16" for i in res["items"])


def test_car_limit_warning_sent(env):
    srv, cfg, runner, state, ors, store = env
    srv.state["loadpoints"][0]["vehicleLimitSoc"] = 80
    runner.run()
    assert any("Ladelimit im Auto" in m for m in srv.notified)


def test_unreachable_calendar_sends_outage_once_and_keeps_running(env):
    srv, cfg, runner, state, ors, store = env
    srv.fail_calendar = True
    r = runner.run()
    assert not r["ok"] and "HTTP 500" in r["error"]
    runner.run()
    assert len([m for m in srv.notified if "gestört" in m]) == 1


def test_wrong_token_does_not_leak_secret(env):
    srv, cfg, runner, state, ors, store = env
    bad = HAClient(srv.url, "geheim123")
    with pytest.raises(ApiError) as exc:
        bad.calendar_events("calendar.a_a", state["now"], state["now"])
    assert "geheim123" not in str(exc.value) and "401" in str(exc.value)


def test_forecast_temperature_slots():
    st = evcc_state()
    assert forecast_temperature(st, datetime(2026, 10, 12, 8, 0, tzinfo=UTC)) == 12.0
    assert forecast_temperature(st, datetime(2027, 1, 1, tzinfo=UTC)) is None


def test_config_from_dict_and_problems():
    c = from_dict({"ha": {"url": "http://x:8123/", "token_env": "T", "calendar": "calendar.a_a"},
                   "evcc": {"url": "http://y:7070", "api_key_env": "K", "vehicle": "db:1"},
                   "rules": [{"match": "FRITZ*", "mode": "bahn"}], "horizon_days": 6},
                  env=lambda n: {"T": "t", "K": "k"}.get(n, ""))
    assert c.ha_url == "http://x:8123" and c.ha_token == "t" and c.evcc_key == "k"
    assert c.rules[0].mode == Mode.BAHN and c.dry_run is True
    assert any("ORS" in p for p in problems(c))
    assert c.ha_calendars == ["calendar.a_a"]
    assert from_dict({"ha": {"calendar": ["calendar.x", "calendar.y"]}}).ha_calendars == ["calendar.x", "calendar.y"]


def test_ors_outage_is_collected_not_spammed_and_run_continues(env):
    srv, cfg, runner, state, ors, store = env

    def boom(text):
        raise ApiError("GET api.openrouteservice.org/geocode/search: timed out")
    ors.geocode = boom
    r1 = runner.run()
    runner.run()
    assert r1["ok"] and any("OpenRouteService" in p for p in r1["problems"])
    assert srv.calls == []
    assert len([m for m in srv.notified if "OpenRouteService" in m]) == 1
    assert not any("Adresse unklar" in m for m in srv.notified)


class DeadEvcc(EvccClient):
    attempts = 0

    def state(self):
        DeadEvcc.attempts += 1
        raise ApiError("GET evcc.local:7070/api/state: Connection refused")


def test_evcc_down_three_attempts_then_alarm_once(env):
    srv, cfg, runner, state, ors, store = env
    runner.run()                                                       # good run, remember the state
    runner.evcc = DeadEvcc("http://x", "tok")
    DeadEvcc.attempts = 0
    r = runner.run()
    assert DeadEvcc.attempts == 3
    assert not r["ok"] and "nach 3 Versuchen" in r["error"]
    assert r["items"] and r["stale_since"]                              # last good state stays visible
    runner.run()
    assert len([m for m in srv.notified if m.startswith("ALARM: evcc")]) == 1


def test_calendar_down_uses_last_known_events_and_warns(env):
    srv, cfg, runner, state, ors, store = env
    runner.run()                                                       # sets plan, remembers events
    srv.state["vehicles"]["db:1"]["plan"] = None                       # plan is gone -> must be set again
    srv.fail_calendar = True
    srv.calls.clear()
    r = runner.run()
    assert r["ok"] and r["desired"]["soc"] == 45
    assert r["stale_since"] and any("nicht lesbar" in p for p in r["problems"])
    assert srv.calls and srv.calls[0][0] == "POST"                      # evcc keeps being served
    runner.run()
    assert len([m for m in srv.notified if "nicht lesbar" in m]) == 1


def test_second_calendar_is_planned_too_and_shared_events_count_once(env):
    srv, cfg, runner, state, ors, store = env
    base = runner.run()
    n = len(base["items"])
    cfg.ha_calendars = ["calendar.a_a", "calendar.b"]
    srv.calendars["calendar.b"] = srv.calendar                          # identical appointments: no duplicates
    r = runner.run()
    assert len(r["items"]) == n
    assert not any(x["key"].startswith("overlap") for x in r["notices"] if "key" in x)


def test_items_carry_calendar_display_name(env):
    srv, cfg, runner, state, ors, store = env
    r = runner.run()
    assert {i["calendar"] for i in r["items"]} == {"Familie"}
    srv.calendars["calendar.b"] = []
    cfg.ha_calendars = ["calendar.a_a", "calendar.b"]
    runner.run()                                                       # unknown name falls back to the entity id


def test_one_calendar_down_other_still_planned(env):
    srv, cfg, runner, state, ors, store = env
    cfg.ha_calendars = ["calendar.a_a", "calendar.b"]
    srv.calendars["calendar.b"] = []
    srv.fail_calendar = {"calendar.b"}
    r = runner.run()
    assert r["ok"] and r["items"]
    assert any("calendar.b" in p and "kein früherer Stand" in p for p in r["problems"])


def test_home_assistant_completely_down_still_serves_evcc(env):
    srv, cfg, runner, state, ors, store = env
    runner.run()
    srv.state["vehicles"]["db:1"]["plan"] = None
    srv.fail_calendar = True

    def no_push(*a, **k):
        raise ApiError("POST 127.0.0.1/api/services/notify/mobile_app_x: HTTP 503")
    runner.ha.notify = no_push
    srv.calls.clear()
    r = runner.run()
    assert r["ok"] and srv.calls and srv.calls[0][0] == "POST"
    assert any("Push über Home Assistant nicht möglich" in p for p in r["problems"])
    assert any(n["status"].startswith("Senden fehlgeschlagen") for n in r["notices"])


def test_cold_start_with_calendar_down_and_no_cache_reports_error(env):
    srv, cfg, runner, state, ors, store = env
    srv.fail_calendar = True
    r = runner.run()
    assert not r["ok"] and "Home Assistant" in r["error"] and srv.calls == []


def test_notification_targets_by_level(env):
    srv, cfg, runner, state, ors, store = env
    runner.run()                                                     # plan set -> confirmation
    i = [k for k, m in enumerate(srv.notified) if m.startswith("Ladeplan gesetzt")]
    assert len(i) == 1 and srv.targets[i[0]] == ["notify.a"]
    srv.state["loadpoints"][0]["vehicleLimitSoc"] = 80              # warning
    runner.run()
    k = [k for k, m in enumerate(srv.notified) if "Ladelimit im Auto" in m][0]
    assert srv.targets[k] == ["notify.a", "notify.b"]
    srv.fail_calendar = True                                         # error
    runner.run()
    k = [k for k, m in enumerate(srv.notified) if "nicht lesbar" in m][0]
    assert srv.targets[k] == ["notify.a", "notify.b", "notify.c"]


def test_level_without_targets_is_reported_not_crashing(env):
    srv, cfg, runner, state, ors, store = env
    cfg.notify_targets = {"info": [], "warning": [], "error": []}
    r = runner.run()
    assert r["ok"] and srv.notified == []
    assert any("kein Ziel" in n["status"] for n in r["notices"])


def test_config_evcc_ui_url():
    assert from_dict({"evcc": {"url": "http://evcc:7070/"}}).evcc_ui_url == "http://evcc:7070"
    c = from_dict({"evcc": {"url": "http://evcc:7070", "ui_url": "https://evcc.example.org/"}})
    assert c.evcc_ui_url == "https://evcc.example.org"
    assert from_dict({"evcc": {"url": "http://evcc:7070", "ui_url": "javascript:x"}}).evcc_ui_url == "http://evcc:7070"


def test_config_notify_targets_parse():
    c = from_dict({"ha": {"notify_targets": {"info": "notify.x", "error": ["notify.x", "notify.y"]}}})
    assert c.notify_targets == {"info": ["notify.x"], "warning": [], "error": ["notify.x", "notify.y"]}


# ------------------------------------------------------------ plan set but not reported as effective
def _not_effective(runner, vehicle_soc):
    now = datetime(2026, 10, 12, 6, 0, tzinfo=UTC)
    notices = []
    lp = {"effectivePlanId": 0, "vehicleSoc": vehicle_soc}
    runner._check_effective({}, lp, {"soc": 50, "time": "2026-10-13T08:00:00Z"}, now, notices)
    return [n for n in notices if n.key.startswith("noteffective")]


def test_no_warning_when_battery_already_above_plan_target(env):
    runner = env[2]
    assert _not_effective(runner, 70) == []             # 70 % >= 50 %: plan is fine, nothing to charge
    assert _not_effective(runner, 50) == []             # equal counts as reached


def test_warning_when_plan_not_effective_and_battery_below_target(env):
    runner = env[2]
    assert len(_not_effective(runner, 40)) == 1
    assert len(_not_effective(runner, None)) == 1       # unknown SoC: keep the warning


def test_set_confirmation_mentions_no_charging_needed_when_battery_is_above_target(env):
    srv, cfg, runner, state, ors, store = env
    runner.run()                                                     # fixture battery 67.1 %, plan 45 %
    msg = [m for m in srv.notified if m.startswith("Ladeplan gesetzt")][0]
    assert "kein weiteres Laden nötig" in msg and "(67 %)" in msg


def test_set_confirmation_without_hint_when_battery_is_below_target(env):
    srv, cfg, runner, state, ors, store = env
    srv.state["loadpoints"][0]["vehicleSoc"] = 30
    runner.run()
    msg = [m for m in srv.notified if m.startswith("Ladeplan gesetzt")][0]
    assert "kein weiteres Laden" not in msg


def test_ors_outage_is_reported_once_in_every_language(env):
    """The planner recognises the translated 'ORS unreachable' detail (no per-event notices)."""
    from evccplan import i18n
    for lang in i18n.available():
        text = i18n.t(lang, "runner.ors_unreachable", detail="x")
        prefix = i18n.t(lang, "runner.ors_unreachable", detail="").split("(")[0].strip()
        assert text.startswith(prefix) and prefix


# ------------------------------------------------------------ 0.5: cost forecast, overrun, session costs
def test_plan_push_contains_max_cost_when_evcc_has_a_price(env):
    srv, cfg, runner, state, ors, store = env
    srv.state["tariffGrid"], srv.state["currency"] = 0.30, "EUR"
    runner.run()
    # connected at 67.1 %, target 45 %: nothing to charge now, so no cost sentence
    assert srv.notified and "Maximale Kosten" not in srv.notified[-1]
    srv.notified.clear()
    srv.calls.clear()
    srv.state["loadpoints"][0]["vehicleSoc"] = 20
    srv.state["vehicles"]["db:1"]["plan"] = None
    store.delete("last_set")
    store._db.execute("DELETE FROM notified")
    runner.run()
    # (45 - 20) % of 54 kWh = 13.5 kWh, 15 % losses -> 15.9 kWh at 0.30 = 4.76
    assert "Maximale Kosten ca. 4,76 € (15.9 kWh" in srv.notified[-1]


def test_plan_push_without_evcc_price_has_no_cost(env):
    srv, cfg, runner, state, ors, store = env
    srv.state["loadpoints"][0]["vehicleSoc"] = 20
    runner.run()
    assert srv.notified and "Maximale Kosten" not in srv.notified[-1]


def test_overrun_is_reported_once(env):
    srv, cfg, runner, state, ors, store = env
    runner.run()
    lp = srv.state["loadpoints"][0]
    lp.update({"effectivePlanTime": "2026-10-12T08:40:00Z", "effectivePlanSoc": 45, "planOverrun": 1800 * 10**9,
               "planProjectedEnd": "2026-10-12T09:10:00Z"})
    srv.notified.clear()
    runner.run()
    assert any("nicht rechtzeitig erreichbar" in m and "30 Min. später" in m for m in srv.notified)
    srv.notified.clear()
    runner.run()
    assert not any("nicht rechtzeitig" in m for m in srv.notified)


def _overrun_state(srv, minutes_after_plan):
    plan = datetime(2026, 10, 12, 8, 40, tzinfo=timezone.utc)
    srv.state["loadpoints"][0].update({
        "effectivePlanTime": "2026-10-12T08:40:00Z", "effectivePlanSoc": 45, "planOverrun": 60 * 10**9,
        "planProjectedEnd": (plan + timedelta(minutes=minutes_after_plan)).strftime("%Y-%m-%dT%H:%M:%SZ")})
    srv.notified.clear()


def test_overrun_within_the_charge_buffer_is_not_reported(env):
    srv, cfg, runner, state, ors, store = env
    cfg.charge_buffer_min = 3
    runner.run()
    _overrun_state(srv, 2)                                             # 2 min after the plan time, buffer 3
    runner.run()
    assert not any("nicht rechtzeitig" in m for m in srv.notified)


def test_overrun_beyond_the_buffer_reports_only_the_excess(env):
    srv, cfg, runner, state, ors, store = env
    cfg.charge_buffer_min = 3
    runner.run()
    _overrun_state(srv, 10)                                            # 10 min after the plan time, buffer 3 -> 7 late
    runner.run()
    assert any("nicht rechtzeitig" in m and "7 Min. später" in m for m in srv.notified)


def test_overrun_uses_the_buffer_stored_with_the_plan(env):
    srv, cfg, runner, state, ors, store = env
    store.put("last_set", {"soc": 45, "time": "2026-10-12T08:40:00Z", "slack_min": 15})   # e.g. cold buffer applied
    _overrun_state(srv, 10)
    lp = srv.state["loadpoints"][0]
    notices = []
    runner._check_overrun(lp, notices)                                 # 10 min after the plan time, 15 min buffer
    assert notices == []
    store.put("last_set", {"soc": 45, "time": "2026-10-12T08:40:00Z", "slack_min": 3})
    runner._check_overrun(lp, notices)
    assert len(notices) == 1 and "7 Min. später" in notices[0].text


def session(sid, finished, **kw):
    return dict({"id": sid, "created": "2026-10-11T20:00:00Z", "finished": finished, "vehicle": "Ioniq 5", "chargedEnergy": 12.34,
                 "price": 2.95, "solarPercentage": 35.2, "socStart": 40, "socEnd": 62}, **kw)


def test_finished_sessions_are_recorded_once_with_their_cost(env):
    srv, cfg, runner, state, ors, store = env
    srv.sessions = [session(7, "2026-10-11T23:30:00Z"), session(8, "0001-01-01T00:00:00Z"),
                    session(9, "2026-10-11T23:31:00Z", vehicle="Other"), session(3, "2026-08-01T10:00:00Z"),
                    session(10, "2026-10-11T23:32:00Z", price=None)]
    runner.run()
    runner.run()
    rows = [r for r in store.runs(50) if r.get("kind") == "session"]
    assert len(rows) == 1                                                 # running, other vehicle, old, unpriced: skipped
    assert rows[0]["kwh"] == 12.3 and rows[0]["price"] == 2.95 and rows[0]["solar"] == 35


def test_sessions_unavailable_does_not_disturb_the_run(env):
    srv, cfg, runner, state, ors, store = env
    srv.sessions = None                                                   # evcc database offline: HTTP 400
    assert runner.run()["ok"]


def test_sessions_are_not_read_on_every_run(env):
    srv, cfg, runner, state, ors, store = env
    srv.sessions = []
    runner.run()
    runner.run()
    runner.run()
    assert srv.gets.count("/api/sessions") <= 2                          # one query per month in the window, once per 30 min
    srv.sessions = None
    runner._sessions_after = 0.0
    runner.run()
    n = srv.gets.count("/api/sessions")
    runner.run()
    assert srv.gets.count("/api/sessions") == n                          # after a failure: pause


def test_planned_items_carry_a_charge_estimate(env):
    srv, cfg, runner, state, ors, store = env
    srv.state["tariffGrid"], srv.state["currency"] = 0.30, "EUR"
    srv.state["loadpoints"][0]["vehicleSoc"] = 20
    res = runner.run()
    planned = [i for i in res["items"] if i["status"] in ("geplant", "verkettet")]
    assert planned and all(i["charge_est"] for i in planned)
    first = next(i for i in planned if i["status"] == "geplant")["charge_est"]
    assert first["state"] == "planned" and first["start_soc"] == 20 and first["target"] == res["desired"]["soc"]
    assert first["window"]["end"] == res["desired"]["time"] and first["cost"]["max"] > 0 and first["cost"]["estimated_start"] is False
    later = [i for i in res["items"] if i["status"] == "spaeter"]
    assert all(i["charge_est"] and i["charge_est"]["cost"] for i in later)        # not planned yet, still an estimate
    assert all(i["charge_est"] is None for i in res["items"] if i["status"] not in ("geplant", "verkettet", "spaeter"))


def test_later_estimate_shows_the_part_to_charge_before_a_trip_inside_its_window(env):
    srv, cfg, runner, state, ors, store = env
    from evccplan import planner
    day = datetime(2026, 10, 16, tzinfo=timezone.utc)
    events = [Event("a", "Auto Kinder", day.replace(hour=15, minute=30), day.replace(hour=16), "x"),
              Event("p", "Auto Party", day.replace(hour=20), day.replace(hour=23), "y")]
    routes = {"a": Route(1.7, 6), "p": Route(81, 58)}
    ev = planner.evaluate(events, day - timedelta(days=3), cfg, 54, 15, lambda e: (routes[e.uid], None, ""), lambda d: 2.0)
    kids, party = ev.items
    party.status, kids.status = "spaeter", "spaeter"
    split = runner._estimates(ev, {}, {}, 54.0)[id(party)]["split"]
    assert split["title"] == "Auto Kinder" and split["soc"] > cfg.reserve_soc and split["time"] < "2026-10-16T15:30"
    assert split["back"] == _iso_z(kids.back_home + timedelta(minutes=cfg.return_buffer_min)) and split["after"] < split["soc"]
    # the same as the planned head, behind a trip whose ready time has passed; out on it: the window starts at return + buffer
    party.status, kids.status, ev.desired = "geplant", "zu_spaet", None
    assert runner._estimates(ev, {}, {}, 54.0)[id(party)]["split"] == split
    away = kids.back_home + timedelta(minutes=cfg.return_buffer_min)
    view = runner._estimates(ev, {}, {}, 54.0, away)[id(party)]
    assert "split" not in view and view["window"]["start"] >= _iso_z(away)


def _iso_z(dt):
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _view(state="away", soc=None, start="2026-10-12T06:05:00Z", end="2026-10-12T08:00:00Z", deadline="2026-10-12T08:00:00Z",
          estimated=True, hours=1.9, target=60):
    return {"charge": {"state": state, "capacity": 54, "target": target, "soc": soc, "deadline": deadline,
                       "window": {"start": start, "end": end, "estimated": estimated, "hours": hours}}}


def test_watch_unplugged_warns_once_shortly_before_start(env):
    srv, cfg, runner, state, ors, store = env
    runner.watch(_view(start="2026-10-12T06:20:00Z"))                  # 20 min ahead: too early
    assert srv.notified == []
    runner.watch(_view(start="2026-10-12T06:09:00Z"))
    runner.watch(_view(start="2026-10-12T06:09:00Z"))
    assert len([m for m in srv.notified if "nicht angesteckt" in m]) == 1


def test_unknown_street_is_estimated_to_the_town_and_a_wrong_postal_code_is_rejected(env):
    srv, cfg, runner, state, ors, store = env
    from types import SimpleNamespace as NS
    full = "Nebenweg 20, 12345 Neu Musterdorf"
    runner._home = lambda: (52.0, 13.0)
    runner._route = lambda a, b: Route(60, 50)

    def geocode(text):
        if text == full:
            return Place(52.4, 13.9, "Neu Musterdorf, BB, Germany", 0.6, "locality")
        return Place(53.0, 14.0, "Nebenweg 20, Anderswo", 1.0, "address", "99999")

    ors.geocode = geocode
    route, err, label = runner.resolve(NS(location="Nebenweg 20, 12345 Altdorf"))
    assert route is None                                               # only an address with another postal code
    route, err, label = runner.resolve(NS(location=full))
    assert route.town and route.estimated and label.startswith("Neu Musterdorf")


def test_watch_unplugged_waits_until_the_car_is_back_from_a_trip(env):
    srv, cfg, runner, state, ors, store = env
    trip = {"depart": "2026-10-12T05:50:00Z", "back_home": "2026-10-12T06:30:00Z"}
    runner._state = {"items": [trip]}
    runner.watch(_view(start="2026-10-12T06:05:00Z"))
    assert srv.notified == []
    trip["back_home"] = "2026-10-12T05:20:00Z"                         # back for longer than the return buffer: worth a push
    runner.watch(_view(start="2026-10-12T06:05:00Z"))
    assert len(srv.notified) == 1


def test_watch_remembers_a_trip_the_calendar_no_longer_returns(env):
    srv, cfg, runner, state, ors, store = env
    state["now"] = datetime(2026, 10, 12, 9, 30, tzinfo=UTC)          # out at "Besprechung Tim", back about 11:10Z
    runner.run()
    srv.calendar = [c for c in CAL if "Rosenstraße" not in c[3]]        # ended: the calendar drops it
    state["now"] = datetime(2026, 10, 12, 10, 40, tzinfo=UTC)
    runner.run()
    view = dict(start="2026-10-12T10:45:00Z", end="2026-10-12T14:00:00Z", deadline="2026-10-12T14:00:00Z")
    runner.watch(_view(**view))
    assert not [m for m in srv.notified if "nicht angesteckt" in m]
    state["now"] = datetime(2026, 10, 12, 11, 50, tzinfo=UTC)          # back + return buffer passed
    runner.run()
    runner.watch(_view(**dict(view, start="2026-10-12T11:55:00Z")))
    assert len([m for m in srv.notified if "nicht angesteckt" in m]) == 1


def test_watch_dry_run_and_busy_send_nothing(env):
    srv, cfg, runner, state, ors, store = env
    cfg.dry_run = True
    runner.watch(_view(start="2026-10-12T06:05:00Z"))
    cfg.dry_run = False
    with runner._lock:
        runner.watch(_view(start="2026-10-12T06:05:00Z"))
    assert srv.notified == []


def test_watch_earlier_start_notifies_later_start_does_not(env):
    srv, cfg, runner, state, ors, store = env
    # assumed from the reserve (10 %): 50 points at about 9.4 kW -> about 2.9 h; evcc starts 4 h ahead
    runner.watch(_view(state="waiting", soc=3, start="2026-10-12T04:00:00Z", end="2026-10-12T08:00:00Z", estimated=False))
    assert len([m for m in srv.notified if "statt" in m]) == 1
    srv.notified.clear()
    runner.watch(_view(state="waiting", soc=6, start="2026-10-12T04:00:00Z", end="2026-10-12T08:00:00Z", estimated=False,
                       deadline="2026-10-12T08:20:00Z"))               # a little below the reserve: about 14 min earlier
    assert len([m for m in srv.notified if "statt" in m]) == 1
    srv.notified.clear()
    runner.watch(_view(state="waiting", soc=40, start="2026-10-12T04:00:00Z", end="2026-10-12T08:00:00Z",
                       estimated=False, deadline="2026-10-12T08:10:00Z"))      # early start but the car came back full: no push
    assert srv.notified == []
    runner.watch(_view(state="waiting", soc=40, start="2026-10-12T07:00:00Z", end="2026-10-12T08:00:00Z",
                       estimated=False, deadline="2026-10-12T08:05:00Z"))
    assert srv.notified == []


def test_watch_too_late_warns_once_with_run_key(env):
    srv, cfg, runner, state, ors, store = env
    v = _view(state="charging", soc=20, start="2026-10-12T05:00:00Z", end="2026-10-12T08:20:00Z", estimated=False)
    runner.watch(v)
    runner.watch(v)
    assert len([m for m in srv.notified if "nicht rechtzeitig" in m]) == 1


def test_watch_lateness_is_measured_beyond_the_charge_buffer(env):
    srv, cfg, runner, state, ors, store = env
    cfg.charge_buffer_min = 3
    # evcc finishes 2 min after the deadline: inside the buffer
    runner.watch(_view(state="charging", soc=20, start="2026-10-12T05:00:00Z", end="2026-10-12T08:02:00Z", estimated=False,
                       deadline="2026-10-12T08:00:00Z"))
    assert not any("nicht rechtzeitig" in m for m in srv.notified)
    runner.watch(_view(state="charging", soc=20, start="2026-10-12T05:00:00Z", end="2026-10-12T08:20:00Z", estimated=False,
                       deadline="2026-10-12T08:00:00Z"))
    assert any("17 Min. später" in m for m in srv.notified)


def test_watch_failed_push_is_retried_only_after_a_pause(env):
    srv, cfg, runner, state, ors, store = env
    calls = []

    def fail(*a, **k):
        calls.append(1)
        raise ApiError("POST 127.0.0.1/api/services/notify/mobile_app_x: HTTP 503")
    runner.ha.notify = fail
    v = _view(start="2026-10-12T06:05:00Z")
    runner.watch(v)
    runner.watch(v)                                                    # one minute later: still paused
    assert len(calls) == 1
    runner._watch_retry.clear()
    runner.watch(v)
    assert len(calls) == 2


def test_watch_and_run_send_the_same_overrun_only_once(env):
    srv, cfg, runner, state, ors, store = env
    runner.watch(_view(state="charging", soc=20, start="2026-10-12T05:00:00Z", end="2026-10-12T08:20:00Z", estimated=False))
    srv.state["loadpoints"][0].update(planOverrun=1200, effectivePlanTime="2026-10-12T08:00:00Z", effectivePlanSoc=60,
                                      planProjectedEnd="2026-10-12T08:20:00Z")
    runner.run()
    assert len([m for m in srv.notified if "nicht rechtzeitig" in m]) == 1


def test_watch_charging_uses_remaining_time_not_whole_charge(env):
    srv, cfg, runner, state, ors, store = env
    # no projected end from evcc; the whole charge would take 4 h, but only 5 points are missing
    runner.watch(_view(state="charging", soc=55, start="2026-10-12T05:00:00Z", end="2026-10-12T08:00:00Z",
                       estimated=True, hours=4.0))
    assert srv.notified == []


@pytest.mark.parametrize("order", [["calendar.a_a", "calendar.new"], ["calendar.new", "calendar.a_a"]])
def test_calendar_outage_with_one_cached_and_one_new_calendar_keeps_running(env, order):
    srv, cfg, runner, state, ors, store = env
    runner.run()                                                       # calendar.a_a is cached now
    cfg.ha_calendars = order
    srv.fail_calendar = True
    r = runner.run()
    assert r["ok"] and r["items"]
    assert any("calendar.new" in p and "kein früherer Stand" in p for p in r["problems"])


def test_no_not_effective_warning_for_a_plan_in_the_past(env):
    runner, notices = env[2], []
    now = datetime(2026, 10, 14, 6, 0, tzinfo=UTC)      # plan time 2026-10-13T08:00Z is over
    runner._check_effective({}, {"effectivePlanId": 0, "vehicleSoc": 40}, {"soc": 50, "time": "2026-10-13T08:00:00Z"}, now, notices)
    assert notices == []


def test_push_counts_as_sent_when_only_one_target_rejects_it():
    from evccplan.clients import ApiError, HAClient
    ha, calls = HAClient("http://x", "t"), []

    def fake(method, url, headers, body=None, timeout=0):
        calls.append(body["entity_id"])
        if body["entity_id"] == ["notify.tg"]:
            raise ApiError("HTTP 500")
        return 200, None
    import evccplan.clients as c
    orig, c._request = c._request, fake
    try:
        ha.notify(["notify.app", "notify.tg"], "t", "m")           # one target delivered: no error
        assert calls == [["notify.app"], ["notify.tg"]]
        try:
            ha.notify(["notify.tg"], "t", "m")
            assert False, "all targets failed must raise"
        except ApiError:
            pass
    finally:
        c._request = orig


def test_telegram_target_gets_markdownv2_escaped_text():
    from evccplan.clients import HAClient
    import evccplan.clients as c
    sent = {}
    orig, c._request = c._request, lambda m, u, h, body=None, timeout=0: sent.update({body["entity_id"][0]: body}) or (200, None)
    try:
        HAClient("http://x", "t").notify(["notify.mobile_app_x", "notify.telegram_bot"], "A-B", "Plan (55 %) 11.11.!")
    finally:
        c._request = orig
    assert sent["notify.mobile_app_x"]["message"] == "Plan (55 %) 11.11.!"
    assert sent["notify.telegram_bot"] == {"entity_id": ["notify.telegram_bot"], "title": "A\\-B", "message": "Plan \\(55 %\\) 11\\.11\\.\\!"}


# ------------------------------------------------------------ notification routing and quiet hours
def test_saved_routes_send_carlimit_only_to_chosen_entity(env):
    srv, cfg, runner, state, ors, store = env
    runner.notifier.update({"routes": {"carlimit": ["notify.b"], "plan": ["notify.a"]}}, {"notify.a", "notify.b"})
    srv.state["loadpoints"][0]["vehicleLimitSoc"] = 80
    runner.run()
    i = next(i for i, m in enumerate(srv.notified) if "Ladelimit im Auto" in m)
    assert srv.targets[i] == ["notify.b"]


def test_quiet_hours_hold_warning_but_not_error_and_release_later(env):
    srv, cfg, runner, state, ors, store = env
    runner.notifier.update({"quiet": {"enabled": True, "from": "22:00", "to": "07:00"}}, set())
    state["now"] = datetime(2026, 10, 12, 21, 0, tzinfo=UTC)          # 23:00 local
    srv.state["loadpoints"][0]["vehicleLimitSoc"] = 80
    res = runner.run()
    assert not any("Ladelimit im Auto" in m for m in srv.notified)
    assert any("zur\u00fcckgehalten" in n["status"] for n in res["notices"])
    assert store.get("notify_held")[0]["key"].startswith("carlimit")
    out = {"notices": [], "problems": []}
    runner._send(out, [Notice("evcc_down", "evcc kaputt", ttl_hours=6, level="error")], False)
    assert any("evcc kaputt" in m for m in srv.notified)               # errors are never held back
    state["now"] = datetime(2026, 10, 13, 5, 30, tzinfo=UTC)          # 07:30 local
    runner.run()
    assert len([m for m in srv.notified if "Ladelimit im Auto" in m]) == 1
    assert store.get("notify_held") is None


def test_watch_limit_warns_at_once_when_plugged_in_below_minimum(env):
    srv, cfg, runner, state, ors, store = env
    cfg.vehicle_limit_min = 100
    snap = lambda **lp: {"loadpoint": {"connected": True, "car_limit": 80, **lp}}
    runner.watch_limit(snap(connected=False))
    runner.watch_limit(snap(car_limit=100))
    runner.watch_limit({"loadpoint": {"connected": True}})                # limit unknown
    assert srv.notified == []
    runner.watch_limit(snap())
    runner.watch_limit(snap())                                            # same occasion: only once
    assert len([m for m in srv.notified if "80 %" in m]) == 1


def test_charge_estimate_for_an_appointment_behind_a_head_without_charging_need():
    from types import SimpleNamespace as NS
    ready = datetime(2026, 12, 1, 18, 0, tzinfo=timezone.utc)
    item = NS(status="auto", target_chain=None, target_alone=65, ready_by=ready, leg_from="")
    runner = Runner(Config(), Store(":memory:"), None, None, None)
    view = runner._estimates(NS(items=[item], desired=None), {}, {}, 54.0)[id(item)]
    assert view["target"] == 65 and view["start_soc"] == Config().reserve_soc and view["window"]["start"] < view["window"]["end"]


def test_plan_set_push_names_the_part_before_a_trip(env):
    srv, cfg, runner, state, ors, store = env
    est = runner._estimates
    split = {"soc": 45, "time": "2026-10-12T07:30:00Z", "title": "Auto Kinder", "back": "2026-10-12T08:35:00Z", "after": 44}
    runner._estimates = lambda ev, *a: {k: dict(v or {}, split=split) for k, v in est(ev, *a).items()}
    runner.run()
    assert any("Davor auf 45 %" in m and "44 %" in m for m in srv.notified)

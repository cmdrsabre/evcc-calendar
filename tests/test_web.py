"""Web API: setup, login, per-event overrides, security rules."""
import json
import time
import urllib.error
import urllib.request

import pytest

from evccplan import auth as authmod, i18n
from evccplan.web import make_server

from test_e2e import env, status_by_title  # noqa: F401  (reuse fixture and helpers)

authmod.ITERATIONS = 1000        # fast tests


class Client:
    def __init__(self, base):
        self.base, self.cookie = base, None

    def call(self, method, path, body=None, csrf=True, headers=None, ctype="application/json"):
        data = None if body is None else json.dumps(body).encode()
        h = {"Content-Type": ctype} if data is not None else {}
        if csrf and method == "POST":
            h["X-CSRF"] = "1"
        if self.cookie:
            h["Cookie"] = self.cookie
        h.update(headers or {})
        req = urllib.request.Request(self.base + path, data=data, method=method, headers=h)
        try:
            with urllib.request.urlopen(req, timeout=10) as r:
                code, raw, hdrs = r.status, r.read(), r.headers
        except urllib.error.HTTPError as e:
            code, raw, hdrs = e.code, e.read(), e.headers
        sc = hdrs.get("Set-Cookie")
        if sc:
            self.cookie = sc.split(";")[0] if not sc.split(";")[0].endswith("=") else None
        try:
            return code, json.loads(raw), hdrs
        except ValueError:
            return code, raw, hdrs


@pytest.fixture
def web(env):
    srv, cfg, runner, state, ors, store = env
    cfg.web_host, cfg.web_port, cfg.dry_run = "127.0.0.1", 0, False
    httpd = make_server(runner, cfg)
    import threading
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    runner.run()
    c = Client("http://127.0.0.1:%d" % httpd.server_address[1])
    yield c, runner, srv, store, httpd
    httpd.shutdown()


def setup_login(c):
    code, _, _ = c.call("POST", "/api/setup", {"password": "geheim-1234"})
    assert code == 200


def wait_idle(c, timeout=15):
    end = time.time() + timeout
    while time.time() < end:
        code, st, _ = c.call("GET", "/api/status")
        if not st["busy"]:
            return st
        time.sleep(0.05)
    raise AssertionError("Lauf wurde nicht fertig")


def test_first_call_sets_password_and_logs_in(web):
    c, *_ = web
    assert c.call("GET", "/api/me")[1] == {"setup_needed": True, "authed": False, "min_password": 8,
                                           "language": "de", "languages": i18n.available()}
    assert c.call("POST", "/api/setup", {"password": "kurz"})[0] == 400
    setup_login(c)
    me = c.call("GET", "/api/me")[1]
    assert me["setup_needed"] is False and me["authed"] is True
    assert c.call("POST", "/api/setup", {"password": "nochmal-1234"})[0] == 409        # only once


def test_status_needs_login_and_wrong_password_fails(web):
    c, *_ = web
    assert c.call("GET", "/api/status")[0] == 401
    setup_login(c)
    assert c.call("GET", "/api/status")[0] == 200
    c.call("POST", "/api/logout", {})
    assert c.call("GET", "/api/status")[0] == 401
    assert c.call("POST", "/api/login", {"password": "falsch-falsch"})[0] == 401
    assert c.call("POST", "/api/login", {"password": "geheim-1234"})[0] == 200
    assert c.call("GET", "/api/status")[0] == 200


def test_password_is_not_stored_in_clear(web):
    c, runner, srv, store, _ = web
    setup_login(c)
    rec = json.dumps(store.get("auth"))
    assert "geheim-1234" not in rec and "hash" in rec


def test_login_locks_after_repeated_failures(web):
    c, *_ = web
    setup_login(c)
    c.cookie = None
    codes = [c.call("POST", "/api/login", {"password": "x" * 9})[0] for _ in range(6)]
    assert codes[:5] == [401] * 5 and codes[5] == 429
    assert c.call("POST", "/api/login", {"password": "geheim-1234"})[0] == 429           # even the correct one stays blocked


def test_csrf_and_content_type_rules(web):
    c, *_ = web
    setup_login(c)
    assert c.call("POST", "/api/run", {}, csrf=False)[0] == 403
    assert c.call("POST", "/api/run", {}, ctype="text/plain")[0] == 415
    assert c.call("POST", "/api/run", {}, headers={"Origin": "http://evil.example"})[0] == 403


def test_static_files_and_path_traversal(web):
    c, *_ = web
    code, body, hdrs = c.call("GET", "/")
    assert code == 200 and b"<html" in body.lower() and "default-src 'self'" in hdrs["Content-Security-Policy"]
    assert c.call("GET", "/../config.py")[0] == 404
    assert c.call("GET", "/%2e%2e/config.py")[0] == 404
    assert c.call("GET", "/app.js")[0] == 200


def test_override_changes_plan_and_triggers_run(web):
    c, runner, srv, store, _ = web
    setup_login(c)
    st = wait_idle(c)
    meeting = next(i for i in st["items"] if i["title"].startswith("Besprechung"))
    assert meeting["status"] == "geplant" and meeting["override_mode"] is None
    code, _, _ = c.call("POST", "/api/override", {"key": meeting["key"], "mode": None, "target": 90})
    assert code == 202
    st = wait_idle(c)
    meeting = next(i for i in st["items"] if i["title"].startswith("Besprechung"))
    assert meeting["override_target"] == 90 and meeting["target_chain"] == 90
    assert st["desired"]["soc"] == 90
    assert any("/plan/soc/90/" in p for _, p in srv.calls)                  # configured live: was written to evcc
    # reset
    c.call("POST", "/api/override", {"key": meeting["key"], "mode": None, "target": None})
    st = wait_idle(c)
    assert st["desired"]["soc"] == 45


def test_override_no_car_and_validation(web):
    c, runner, srv, store, _ = web
    setup_login(c)
    st = wait_idle(c)
    meeting = next(i for i in st["items"] if i["title"].startswith("Besprechung"))
    assert c.call("POST", "/api/override", {"key": meeting["key"], "mode": "x"})[0] == 400
    assert c.call("POST", "/api/override", {"key": meeting["key"], "mode": None, "target": 42})[0] == 400
    assert c.call("POST", "/api/override", {"key": meeting["key"], "mode": None, "target": True})[0] == 400
    assert c.call("POST", "/api/override", {"key": "gibt-es-nicht", "mode": "none"})[0] == 404
    assert c.call("POST", "/api/override", {"key": meeting["key"], "mode": "none"})[0] == 202
    st = wait_idle(c)
    assert next(i for i in st["items"] if i["key"] == meeting["key"])["status"] == "manuell_aus"
    assert st["desired"]["title"] != meeting["title"]


def test_event_without_address_can_be_planned_from_ui(web):
    from datetime import datetime, timezone
    c, runner, srv, store, _ = web
    runner.now_fn = lambda: datetime(2026, 10, 9, 10, 0, tzinfo=timezone.utc)
    runner.run()
    setup_login(c)
    st = wait_idle(c)
    omi = next(i for i in st["items"] if i["title"].startswith("Kinder bei Omi"))
    assert omi["status"] == "kein_ort" and omi["has_location"] is False
    assert c.call("POST", "/api/override", {"key": omi["key"], "mode": "car"})[0] == 202
    st = wait_idle(c)
    omi = next(i for i in st["items"] if i["key"] == omi["key"])
    assert omi["status"] == "ziel_fehlt"                                    # car without a place needs a target
    c.call("POST", "/api/override", {"key": omi["key"], "mode": "car", "target": 60})
    st = wait_idle(c)
    omi = next(i for i in st["items"] if i["key"] == omi["key"])
    assert omi["status"] == "geplant" and omi["manual"] and omi["target_chain"] == 60
    assert st["desired"]["soc"] == 60 and st["desired"]["time"] == "2026-10-11T10:45:00Z"   # 14:00 CEST = 12:00 UTC, minus 45 and 30 min


def test_personal_car_image_only_when_logged_in_and_falls_back(web, tmp_path):
    c, runner, srv, store, httpd = web
    cfg = runner.cfg
    cfg.personal_dir = str(tmp_path)
    assert c.call("GET", "/api/personal/car")[0] == 401                    # not logged in: never serve
    setup_login(c)
    assert c.call("GET", "/api/personal/car")[0] == 404                    # no custom image yet
    (tmp_path / "car.webp").write_bytes(b"RIFFxxxxWEBPfake")
    code, body, hdrs = c.call("GET", "/api/personal/car")
    assert code == 200 and hdrs["Content-Type"] == "image/webp" and body == b"RIFFxxxxWEBPfake"
    assert "private" in hdrs["Cache-Control"]
    c.call("POST", "/api/logout", {})
    assert c.call("GET", "/api/personal/car")[0] == 401


def test_personal_path_defaults_next_to_database():
    from evccplan.config import Config
    assert Config(db_path="/data/state.db").personal_path == "/data/personal"
    assert Config(db_path="/data/state.db", personal_dir="/x").personal_path == "/x"


# ------------------------------------------------------------ 0.3: settings and history
def test_settings_need_login(web):
    c, *_ = web
    assert c.call("GET", "/api/settings")[0] == 401
    assert c.call("GET", "/api/history")[0] == 401
    assert c.call("POST", "/api/settings", {"values": {"reserve_soc": 5}})[0] == 401


def test_settings_change_persist_and_reset(web):
    c, runner, srv, store, _ = web
    setup_login(c)
    code, s, _ = c.call("GET", "/api/settings")
    assert code == 200 and s["changed"] == [] and s["values"]["reserve_soc"] == s["defaults"]["reserve_soc"]
    base_reserve = s["values"]["reserve_soc"]
    code, s, _ = c.call("POST", "/api/settings", {"values": {"reserve_soc": 25, "rules": [{"match": "Firma*", "mode": "bahn"}]}})
    assert code == 200 and s["values"]["reserve_soc"] == 25 and s["changed"] == ["reserve_soc", "rules"]
    assert runner.cfg.reserve_soc == 25 and runner.cfg.rules[0].match == "Firma*"
    assert store.get("settings")["reserve_soc"] == 25                    # persisted
    wait_idle(c)
    code, s, _ = c.call("POST", "/api/settings", {"reset": True})
    assert s["changed"] == [] and runner.cfg.reserve_soc == base_reserve
    assert store.get("settings") is None
    wait_idle(c)


@pytest.mark.parametrize("values", [
    {"reserve_soc": -1}, {"reserve_soc": 99}, {"reserve_soc": "10"}, {"reserve_soc": True},
    {"unclear_cap_soc": 80.5}, {"db_path": "/tmp/x"}, {"ha_url": "http://x"}, {"rules": "fritz"},
    {"rules": [{"match": "x;y", "mode": "auto"}]}, {"rules": [{"match": "uni", "mode": "zug"}]},
    {"rules": [{"match": "***", "mode": "auto"}]}, {"rules": [{"match": "a", "mode": "auto"}] * 51},
])
def test_settings_reject_invalid_values(web, values):
    c, runner, *_ = web
    setup_login(c)
    before = runner.settings.values()
    assert c.call("POST", "/api/settings", {"values": values})[0] == 400
    assert runner.settings.values() == before


def test_settings_survive_restart(env):
    from evccplan.runner import Runner
    srv, cfg, runner, state, ors, store = env
    orig = cfg.warm
    runner.settings.update({"warm": 21.5})
    cfg.warm = orig                                  # a restart reloads config.yaml
    again = Runner(cfg, store, runner.ha, runner.evcc, runner.ors, runner.now_fn)
    assert again.cfg.warm == 21.5 and again.settings.changed() == ["warm"]


def test_history_records_runs(web):
    c, runner, *_ = web
    setup_login(c)
    code, h, _ = c.call("GET", "/api/history")
    assert code == 200 and h["runs"], "the fixture run is recorded"
    first = h["runs"][0]
    assert first["ok"] is True and set(first) >= {"time", "dry_run", "action", "soc", "title", "problems", "problem_texts"}
    n = len(h["runs"])
    runner.run(force_dry=True)
    assert len(c.call("GET", "/api/history")[1]["runs"]) == n + 1


def test_language_exposed_and_switchable(web):
    c, runner, *_ = web
    code, me, _ = c.call("GET", "/api/me")
    assert me["language"] == "de" and "en" in me["languages"] and "de" in me["languages"]
    assert c.call("GET", "/api/status")[0] == 401
    setup_login(c)
    assert c.call("GET", "/api/status")[1]["language"] == "de"
    assert "en" in c.call("GET", "/api/settings")[1]["languages"]
    assert c.call("POST", "/api/override", {"key": "x", "mode": "boese"})[1]["error"] == "Ungültige Angaben"
    code, res, _ = c.call("POST", "/api/settings", {"values": {"language": "xx"}})
    assert code == 400
    code, res, _ = c.call("POST", "/api/settings", {"values": {"language": "en"}})
    assert code == 200
    assert c.call("GET", "/api/me")[1]["language"] == "en"
    assert c.call("GET", "/api/status")[1]["language"] == "en"
    assert c.call("POST", "/api/override", {"key": "x", "mode": "boese"})[1]["error"] == "Invalid values"
    code, res, _ = c.call("POST", "/api/settings", {"values": {"warm": 1}})
    assert code == 400 and "between" in res["error"]
    code, res, _ = c.call("POST", "/api/settings", {"values": {"language": "xx"}})
    assert code == 400 and res["error"] == "language: unknown language"


def test_history_skips_unchanged_runs_and_merges_repeats(web):
    c, runner, *_ = web
    setup_login(c)
    runner.run()                                     # sets the plan (live)
    n = c.call("GET", "/api/history")[1]["total"]
    for _ in range(3):
        runner.run()                                 # "no change": nothing to report
    h = c.call("GET", "/api/history")[1]
    assert h["total"] == n and h["last"]["time"]
    runner.run(force_dry=True)
    runner.run(force_dry=True)                       # identical dry-run outcome: merged into one entry
    h = c.call("GET", "/api/history")[1]
    assert h["total"] <= n + 1
    if h["total"] == n + 1:
        assert h["runs"][0]["count"] == 2


def test_history_pagination(web):
    c, runner, *_ = web
    setup_login(c)
    for i in range(5):
        runner.store.run_add({"time": "2026-01-01T00:00:0%dZ" % i, "ok": True, "problems": 0})
    full = c.call("GET", "/api/history?limit=100")[1]
    page = c.call("GET", "/api/history?limit=2&offset=1")[1]
    assert page["runs"] == full["runs"][1:3] and page["total"] == full["total"]
    assert c.call("GET", "/api/history?limit=x")[0] == 400


# ------------------------------------------------------------ notification routing
def test_notify_api_needs_login_validates_and_resets(web):
    c, runner, srv, store, _ = web
    assert c.call("GET", "/api/notify")[0] == 401
    assert c.call("POST", "/api/notify", {"reset": True})[0] == 401
    setup_login(c)
    code, d, _ = c.call("GET", "/api/notify")
    assert code == 200 and d["custom"] is False and d["ha_error"] is None
    assert {"notify.a", "notify.extra"} <= {e["id"] for e in d["entities"]}
    assert d["routes"]["outage"] == ["notify.a", "notify.b", "notify.c"]       # derived from the YAML targets
    assert c.call("POST", "/api/notify", {"values": {"routes": {"plan": ["notify.unknown"]}}})[0] == 400
    assert c.call("POST", "/api/notify", {"values": {"quiet": {"enabled": True, "from": "25:00", "to": "07:00"}}})[0] == 400
    code, d, _ = c.call("POST", "/api/notify", {"values": {"routes": {"plan": ["notify.extra"]}, "min_late_min": 5,
                                                          "quiet": {"enabled": True, "from": "22:00", "to": "06:30"}}})
    assert code == 200 and d["custom"] and d["routes"]["plan"] == ["notify.extra"]
    assert d["min_late_min"] == 5 and d["quiet"]["to"] == "06:30" and runner.cfg.notify_min_late_min == 5
    code, d, _ = c.call("POST", "/api/notify", {"reset": True})
    assert code == 200 and d["custom"] is False and d["routes"]["outage"] == ["notify.a", "notify.b", "notify.c"]
    assert runner.cfg.notify_min_late_min == 2.0


def test_notify_test_calls_fake_ha_and_rejects_unknown_entity(web):
    c, runner, srv, store, _ = web
    setup_login(c)
    assert c.call("POST", "/api/notify/test", {"entity": "notify.nope"})[0] == 400
    n = len(srv.notified)
    assert c.call("POST", "/api/notify/test", {"entity": "notify.extra"})[0] == 200
    assert len(srv.notified) == n + 1 and srv.targets[-1] == ["notify.extra"]
    assert c.call("POST", "/api/notify/test", {"entity": "notify.extra"})[0] == 429       # rate limit


def test_climate_mapping_and_precondition_switch(web):
    c, runner, srv, store, _ = web
    assert c.call("GET", "/api/climate")[0] == 401
    assert c.call("POST", "/api/precondition", {"key": "x", "on": False})[0] == 401
    setup_login(c)
    code, d, _ = c.call("GET", "/api/climate")
    assert code == 200 and d["available"] and d["mapping"] == {} and d["vehicles"] == [{"name": "db:1", "title": "Ioniq 5"}]
    for bad in ({"db:1": "switch.heater"}, {"db:9": "climate.car"}, {"db:1": 5}, None):
        assert c.call("POST", "/api/climate", {"mapping": bad})[0] == 400
    code, d, _ = c.call("POST", "/api/climate", {"mapping": {"db:1": "climate.car"}})    # not in the list: typed in
    assert code == 200 and d["mapping"] == {"db:1": "climate.car"}
    item = next(i for i in wait_idle(c)["items"] if i["precond"])
    assert c.call("POST", "/api/precondition", {"key": item["key"], "on": "no"})[0] == 400
    assert c.call("POST", "/api/precondition", {"key": item["key"], "on": False})[0] == 202
    assert next(i for i in wait_idle(c)["items"] if i["key"] == item["key"])["precond"]["on"] is False
    code, d, _ = c.call("POST", "/api/climate", {"mapping": {"db:1": ""}})
    assert code == 200 and d["mapping"] == {}

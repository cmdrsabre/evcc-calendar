"""Optional MQTT link, one connection used in two directions:

* read: the retained evcc topics are turned back into the structure of evcc's /api/state, so the live
  status needs no polling (`MqttClient.state()` has the same contract as `EvccClient.state()`).
* publish: after every run the next plan and the next appointments are published as retained topics, with
  Home Assistant discovery. With `mqtt_control` the same connection accepts commands below `<prefix>/cmd/`.

Plain MQTT 3.1.1 with user and password. The password only comes from the environment.
"""
from __future__ import annotations

import json
import logging
import re
import threading
import time
from datetime import datetime, timedelta, timezone
from typing import Optional

from . import __version__, planner
from .clients import ApiError
from .i18n import t
from .runner import TARGETS

log = logging.getLogger("evccplan")

# evcc topics that are of no use here and may hold secrets (sponsor token, certificates, passwords)
DENY = ("site/sponsor", "site/eebus", "site/mqtt", "site/messagingEvents", "site/statistics", "site/influx",
        "site/ocpp", "site/remote", "site/network", "site/hems", "site/database", "site/modbusproxy")
SETTLE_S, SETTLE_MAX_S = 0.3, 3.0   # after connecting, wait until the retained topics stop arriving
KEEP_DICT = ("vehicles",)         # keyed by name, never turned into a list even if the name is a number
SLOTS = 3                          # appointments published for Home Assistant
DISCOVERY = "homeassistant"        # shortcut: HA's default discovery prefix, make it a setting if someone changed theirs


def _decode(payload) -> object:
    text = payload.decode("utf-8", "replace") if isinstance(payload, (bytes, bytearray)) else str(payload)
    if text == "":
        return None
    try:
        return json.loads(text)
    except ValueError:
        return text


def _listify(node, path: tuple = ()):
    """Dicts whose keys are all numbers (evcc counts lists from 1) become lists."""
    if not isinstance(node, dict):
        return node
    out = {k: _listify(v, path + (k,)) for k, v in node.items()}
    if out and path not in [(k,) for k in KEEP_DICT] and all(k.isdigit() for k in out):
        return [out[k] for k in sorted(out, key=int)]
    return out


def topics_to_state(flat: dict) -> dict:
    """{"site/pvPower": b"0", "loadpoints/1/chargePower": b"0", ...} -> the /api/state structure.

    "site/" is dropped (evcc's state has the site values at the top). A topic that has both a value and
    sub-topics is a count (`loadpoints` = 1) or an aggregate (`chargeCurrents`): the sub-topics win.
    """
    root: dict = {}
    for topic in sorted(flat, key=lambda t: t.count("/")):         # shallow topics first, deeper ones replace them
        parts = topic[5:].split("/") if topic.startswith("site/") else topic.split("/")
        if not all(parts):
            continue
        node = root
        for p in parts[:-1]:
            if not isinstance(node.get(p), dict):
                node[p] = {}
            node = node[p]
        if not isinstance(node.get(parts[-1]), dict):
            node[parts[-1]] = _decode(flat[topic])
    return _listify(root)


class MqttClient:
    def __init__(self, cfg, client_factory=None):
        self.cfg = cfg
        self._factory = client_factory
        self._client = None
        self._lock = threading.Lock()
        self._data: dict = {}
        self._connected = False
        self._was_connected = False
        self._connected_at = self._last_msg = 0.0
        self._error: Optional[str] = "MQTT is not started"
        self.changed = threading.Event()           # set on new data or a settings change (wakes the live poller)
        self.on_ready = None                       # called after connecting: publish the current state
        self.on_command = None                     # (name, appointment key, payload text)
        self._slot_keys: dict = {}                 # slot number -> appointment key as last published
        self._status_topic: Optional[str] = None   # where "online" went, also after the settings changed

    # ------------------------------------------------------------ connection
    def _active(self) -> bool:
        c = self.cfg
        return bool(c.mqtt_enabled and c.mqtt_host and (c.mqtt_read or c.mqtt_publish))

    def _prefix(self) -> str:
        return self.cfg.mqtt_topic.strip("/")

    def _pub_prefix(self) -> str:
        return self.cfg.mqtt_publish_topic.strip("/")

    def start(self) -> None:
        """Connects in the background (reconnects by itself). Without enabled and host nothing happens."""
        self.stop()
        self._was_connected = False
        if not self._active():
            self._error = "MQTT is off" if not self.cfg.mqtt_enabled else "MQTT host is missing"
            return
        c = self.cfg
        if self._factory:
            cl = self._factory()
        else:
            import paho.mqtt.client as paho
            cl = paho.Client(paho.CallbackAPIVersion.VERSION2, client_id="")
        if c.mqtt_user:
            cl.username_pw_set(c.mqtt_user, c.mqtt_password or None)
        self._status_topic = self._pub_prefix() + "/status" if c.mqtt_publish else None
        if self._status_topic:
            cl.will_set(self._status_topic, "offline", qos=1, retain=True)
        cl.on_connect, cl.on_disconnect, cl.on_message = self._on_connect, self._on_disconnect, self._on_message
        cl.on_connect_fail = self._on_connect_fail
        cl.reconnect_delay_set(1, 120)
        self._error = "connecting"
        with self._lock:
            self._client = cl
        cl.connect_async(c.mqtt_host, c.mqtt_port, keepalive=60)
        cl.loop_start()

    def stop(self) -> None:
        with self._lock:
            cl, self._client = self._client, None
            self._connected, self._data = False, {}
        if cl is not None:
            try:
                if self._status_topic and self._was_connected:
                    cl.publish(self._status_topic, "offline", qos=1, retain=True)
                cl.disconnect()
                cl.loop_stop()
            except Exception:
                log.exception("MQTT: stop failed")
        self.changed.set()

    def reconfigure(self) -> None:
        """Applies changed settings (host, user, topics, on/off) without a restart."""
        self.start()

    # ------------------------------------------------------------ callbacks (paho thread)
    def _fail(self, text: str) -> None:
        if self._error != text:
            log.warning("MQTT: %s", text)
        self._error, self._connected = text, False

    def _on_connect(self, cl, userdata, flags, rc, props=None) -> None:
        if getattr(rc, "is_failure", False) or (isinstance(rc, int) and rc != 0):
            self._fail("connection refused (%s)" % rc)
            return
        with self._lock:
            self._data, self._connected, self._error = {}, True, None
            self._connected_at = self._last_msg = time.monotonic()
        self._was_connected = True
        log.info("MQTT: connected to %s:%s", self.cfg.mqtt_host, self.cfg.mqtt_port)
        if self.cfg.mqtt_read:
            p = self._prefix()
            for sub in ("site/#", "loadpoints/#", "vehicles/#"):
                cl.subscribe("%s/%s" % (p, sub), qos=0)
            cl.subscribe(p + "/status", qos=0)
        if self.cfg.mqtt_publish:
            cl.publish(self._pub_prefix() + "/status", "online", qos=1, retain=True)
            if self.cfg.mqtt_control:
                cl.subscribe(self._pub_prefix() + "/cmd/#", qos=1)
            if self.on_ready:
                try:
                    self.on_ready()
                except Exception:
                    log.exception("MQTT: publish after connecting failed")
        self.changed.set()

    def _on_disconnect(self, cl, userdata, *args) -> None:
        if self._connected:                                    # keep a more specific reason (e.g. login refused)
            self._fail("connection lost")
        self.changed.set()

    def _on_connect_fail(self, cl, userdata) -> None:
        self._fail("broker not reachable")

    def _command(self, rel: str, msg) -> None:
        """cmd/check or cmd/slot/<n>/<name>. Retained messages are ignored, else they would replay on every start."""
        c = self.cfg
        if not (c.mqtt_publish and c.mqtt_control and self.on_command) or getattr(msg, "retain", False):
            return
        m = re.fullmatch(r"check|slot/([1-9])/(precond|target|mode)", rel)
        key = self._slot_keys.get(int(m.group(1))) if m and m.group(1) else None
        if not m or (m.group(1) and not key):
            log.warning("MQTT: unknown command or empty slot: %.60s", rel)
            return
        try:
            self.on_command(m.group(2) or "check", key, msg.payload.decode("utf-8", "replace"))
        except Exception:
            log.exception("MQTT: command failed")

    def _on_message(self, cl, userdata, msg) -> None:
        cmd = self._pub_prefix() + "/cmd/"
        if msg.topic.startswith(cmd):
            return self._command(msg.topic[len(cmd):], msg)
        p = self._prefix() + "/"
        if not msg.topic.startswith(p):
            return
        rel = msg.topic[len(p):]
        if rel.startswith(DENY):
            return
        with self._lock:
            self._data[rel] = msg.payload
            self._last_msg = time.monotonic()
        self.changed.set()

    # ------------------------------------------------------------ read
    def state(self) -> dict:
        """Same as EvccClient.state(), from the cache. ApiError without connection, data or with evcc offline."""
        while self._connected and time.monotonic() - self._connected_at < SETTLE_MAX_S \
                and time.monotonic() - self._last_msg < SETTLE_S:
            time.sleep(0.05)                                   # the initial burst of retained topics is still arriving
        with self._lock:
            ok, data, err = self._connected, dict(self._data), self._error
        if not self.cfg.mqtt_read:
            raise ApiError("reading from MQTT is off")
        if not ok:
            raise ApiError("MQTT: " + (err or "not connected"))
        status = data.pop("status", None)
        if not data:
            raise ApiError("MQTT: no data from evcc yet")
        if status is not None and _decode(status) != "online":
            raise ApiError("MQTT: evcc reports %s" % _decode(status))
        return topics_to_state(data)

    def error(self) -> Optional[str]:
        return None if self._connected else self._error

    # ------------------------------------------------------------ publish
    def publish_run(self, res: dict, heating_key: Optional[str] = None) -> None:
        """Publishes the outcome of a run as retained topics. Never raises."""
        if not (self.cfg.mqtt_publish and self._connected):
            return
        try:
            cl = self._client
            if cl is None:
                return
            prefix, lang = self._pub_prefix(), self.cfg.language
            items = slots(res, datetime.now(timezone.utc))
            self._slot_keys = {n: i["key"] for n, i in enumerate(items, 1)}
            for topic, payload in discovery(prefix, lang, self.cfg.mqtt_control).items():
                cl.publish(topic, payload, qos=1, retain=True)
            for topic, value in {**run_topics(res), **slot_topics(res, items, lang, heating_key)}.items():
                cl.publish("%s/%s" % (prefix, topic), value, qos=1, retain=True)
        except Exception:
            log.exception("MQTT: publish failed")


def run_topics(res: dict) -> dict:
    """topic (below the publish prefix) -> payload string. Plan topics are empty (clears the retained value) without a plan."""
    dz = res.get("desired") or {}
    act = res.get("action") or {}
    plan = {"title": dz.get("title"), "soc": dz.get("soc"), "time": dz.get("time"),
            "action": act.get("kind"), "dry_run": res.get("dry_run")}
    out = {"plan": json.dumps(plan, ensure_ascii=False) if dz else "",
           "plan/soc": "" if dz.get("soc") is None else str(dz["soc"]),
           "plan/time": dz.get("time") or "",
           "plan/title": dz.get("title") or "",
           "plan/action": act.get("kind") or "",
           "run/time": res.get("time") or "",
           "run/ok": "true" if res.get("ok") else "false",
           "run/dry_run": "true" if res.get("dry_run") else "false",
           "run/problems": str(len(res.get("problems") or []))}
    return out


# ---------------------------------------------------------------- Home Assistant: appointments, discovery, commands
def slots(res: dict, now: datetime) -> list:
    """The next appointments that have not started and can be influenced (a place or a choice of the user)."""
    out = [i for i in res.get("items") or []
           if (i.get("has_location") or i.get("override_mode") or i.get("override_target"))
           and (planner._parse(i.get("start")) or now) > now]
    return sorted(out, key=lambda i: planner._parse(i["start"]))[:SLOTS]


def _labels(lang: str) -> dict:
    """option text -> value, per select."""
    auto = t(lang, "mqtt.auto")
    return {"target": {auto: None, **{str(v): v for v in TARGETS}},
            "mode": {auto: None, t(lang, "mqtt.mode_car"): "car", t(lang, "mqtt.mode_none"): "none"}}


def slot_topics(res: dict, items: list, lang: str, heating_key: Optional[str] = None) -> dict:
    """topic (below the publish prefix) -> payload for the appointment slots and the problem sensor. No addresses."""
    names = {name: {v: k for k, v in opts.items()} for name, opts in _labels(lang).items()}
    out = {}
    for n in range(1, SLOTS + 1):
        i = items[n - 1] if n <= len(items) else None
        pre = (i or {}).get("precond")
        data = {}
        if i:
            depart, lead = planner._parse(i.get("depart")), (pre or {}).get("lead_min") or 0
            data = {"start": i.get("start"), "depart": i.get("depart"), "status": i.get("status"),
                    "status_text": t(lang, "ui.status.%s" % i.get("status")), "km": i.get("km"),
                    "target_soc": i.get("override_target") or i.get("target_chain") or i.get("target_alone"),
                    "ready_by": i.get("ready_by"), "outside_c": (pre or {}).get("outside_c"),
                    "heat_from": (depart - timedelta(minutes=lead)).strftime("%Y-%m-%dT%H:%M:%SZ")
                                 if depart and lead and pre.get("on") else None,
                    "heating": i["key"] == heating_key}
        p = "slot/%d/" % n
        out.update({
            p + "available": "online" if i else "offline",
            p + "title": str(i.get("title") or "")[:255] if i else "",
            p + "attributes": json.dumps(data, ensure_ascii=False) if i else "",
            p + "precond_available": "online" if pre else "offline",
            p + "precond": ("ON" if pre.get("on") else "OFF") if pre else "",
            p + "target": names["target"].get(i.get("override_target"), "") if i else "",
            p + "mode": names["mode"].get(i.get("override_mode"), "") if i else "",
        })
    problems = [str(x)[:300] for x in res.get("problems") or []]
    out["problems"] = str(len(problems))
    out["problems/attributes"] = json.dumps(
        {"problems": problems, "notices": [str(x.get("text"))[:300] for x in res.get("notices") or []]}, ensure_ascii=False)
    return out


def discovery(prefix: str, lang: str, control: bool) -> dict:
    """Full discovery topic -> JSON config. Without control the command entities are removed (empty payload)."""
    node = re.sub(r"[^A-Za-z0-9]+", "_", prefix)
    device = {"identifiers": [node], "name": "evcc calendar", "sw_version": __version__}
    online = {"topic": prefix + "/status"}
    labels, out = _labels(lang), {}

    def add(component, obj, name, extra, available=(), command=False):
        cfg = {"name": name, "unique_id": "%s_%s" % (node, obj), "device": device, "availability_mode": "all",
               "availability": [online] + [{"topic": "%s/%s" % (prefix, a)} for a in available], **extra}
        out["%s/%s/%s/%s/config" % (DISCOVERY, component, node, obj)] = \
            "" if command and not control else json.dumps(cfg, ensure_ascii=False)

    for n in range(1, SLOTS + 1):
        p, name = "%s/slot/%d/" % (prefix, n), t(lang, "mqtt.slot", n=n)
        cmd = "%s/cmd/slot/%d/" % (prefix, n)
        there = ("slot/%d/available" % n,)
        add("sensor", "slot%d" % n, name, {"state_topic": p + "title", "json_attributes_topic": p + "attributes"}, there)
        add("switch", "slot%d_precond" % n, "%s %s" % (name, t(lang, "mqtt.precond")),
            {"state_topic": p + "precond", "command_topic": cmd + "precond"},
            there + ("slot/%d/precond_available" % n,), command=True)
        for kind in ("target", "mode"):
            add("select", "slot%d_%s" % (n, kind), "%s %s" % (name, t(lang, "mqtt." + kind)),
                {"state_topic": p + kind, "command_topic": cmd + kind, "options": list(labels[kind])}, there, command=True)
    add("sensor", "problems", t(lang, "mqtt.problems"),
        {"state_topic": prefix + "/problems", "json_attributes_topic": prefix + "/problems/attributes"})
    add("button", "check", t(lang, "mqtt.check"), {"command_topic": prefix + "/cmd/check"}, command=True)
    return out


def apply_command(runner, runs, name: str, key: Optional[str], payload: str) -> None:
    """A command from Home Assistant: same checks and same follow-up run as in the web UI."""
    if name == "check":
        if payload == "PRESS":
            runs.request(force_dry=True)
        return
    error = "api.invalid_values"
    if name == "precond":
        item = next((i for i in runner.last().get("items") or [] if i.get("key") == key), None)
        if payload in ("ON", "OFF") and item and item.get("precond"):
            error = runner.choose_precondition(key, payload == "ON")
    else:
        options = _labels(runner.cfg.language)[name]
        if payload in options:
            old = runner.store.overrides().get(key)                # not the last result: it may lag behind
            mode, target = (old.mode, old.target) if old else (None, None)
            if name == "target":
                target = options[payload]
                mode = None if target is not None and mode == "none" else mode
            else:
                mode = options[payload]
                target = None if mode == "none" else target
            error = runner.choose(key, mode, target)
    if error:
        log.warning("MQTT: command %s rejected (%s)", name, error)
        return
    log.info("MQTT: command %s=%.20s", name, payload)
    runs.request(force_dry=False)

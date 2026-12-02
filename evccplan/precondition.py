"""Preconditioning: heat the car through a Home Assistant climate entity before an appointment, while it is plugged in.

The heating command is sent exactly once per appointment and never switched off (the car does that itself).
While it heats, evcc keeps charging at least at its minimum (mode "smart" with "always charge once", session limit
100 %; "minpv" on evcc versions without always charge); the previous values are restored afterwards. `Preconditioner.tick()` runs once a minute, next to `Runner.watch`.
"""
from __future__ import annotations

import logging
import math
from datetime import datetime, timedelta, timezone
from typing import Optional

from . import planner
from .clients import ApiError
from .i18n import t
from .models import Notice

log = logging.getLogger("evccplan")

ENTITY_PATTERN = r"climate\.[a-z0-9_]+"
ELIGIBLE = ("geplant", "verkettet", "spaeter", "unter_min", "zu_spaet")   # car trips that start at home
MAX_LEAD_MIN = 60
GRACE_MIN = 15                # end the minimum charging this long after the departure at the latest
SOC_RISE = 2.0                # points above the reference: charging outruns the heater, done
DEFAULT_OFFSET_K, MAX_OFFSET_K = 3.0, 8.0    # a parked car is rarely as cold as the air outside
LEARN_WINDOW_MIN = 5          # only an early reading tells how cold the car was before heating
MAX_TRIES = 3


# ---------------------------------------------------------------- Pure rules
def lead_min(temp: Optional[float], threshold: float, target: float) -> float:
    """Minutes of heating before the departure: one per degree below the target, only below the threshold."""
    if temp is None or temp >= threshold:
        return 0.0
    return min(float(MAX_LEAD_MIN), max(0.0, target - temp))


def inside_temp(current: Optional[float], outside: Optional[float], offset: float) -> Optional[float]:
    if current is not None:
        return current
    return None if outside is None else outside + offset


def learn_offset(offset: float, current: float, outside: float) -> float:
    return min(MAX_OFFSET_K, max(0.0, 0.7 * offset + 0.3 * (current - outside)))


def charge_extra_min(lead: float, cfg) -> float:
    """Extra charging time for the energy the heater takes, in steps of 5 min so the plan time does not jitter."""
    if lead <= 0:
        return 0.0
    raw = lead * cfg.precond_heater_kw / (cfg.charge_power_kw * (1.0 - min(cfg.charge_loss_margin, 0.9)))
    return 5.0 * math.ceil(raw / 5.0 - 1e-9)


def _hold_plan(lp: dict) -> dict:
    """What to change so the loadpoint charges at least at minimum power. "mode"/"always" hold the previous value
    to restore, None = leave alone (more charging is never undone).

    Since evcc has "always charge", "minpv" is only an alias that leaves the mode at "smart", so it must not be used there.
    """
    mode, ac = lp.get("mode"), lp.get("alwaysCharge")
    set_mode = "minpv" if ac is None else "smart"
    keep = (None, "now", set_mode)
    return {"set_mode": set_mode, "mode": None if mode in keep else mode,
            "always": "off" if ac == "off" and mode != "now" else None}


# ---------------------------------------------------------------- Stored choices
def entity_for(store, vehicle: str) -> str:
    return (store.get("climate_entities") or {}).get(vehicle) or ""


def offset_of(store) -> float:
    v = store.get("precond_offset")
    return float(v) if isinstance(v, (int, float)) else DEFAULT_OFFSET_K


def switched_off(store, key: str) -> bool:
    return key in (store.get("precond_off") or {})


def set_switch(store, key: str, on: bool, start: str) -> None:
    off = dict(store.get("precond_off") or {})
    if on:
        off.pop(key, None)
    else:
        off[key] = start
    store.put("precond_off", off)


def prune(store, before_iso: str) -> None:
    for name in ("precond_off", "precond_done"):
        cur = store.get(name) or {}
        keep = {k: v for k, v in cur.items() if str(v) >= before_iso}
        if keep != cur:
            store.put(name, keep)


def _num(v) -> Optional[float]:
    return float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v) else None


# ---------------------------------------------------------------- Service
class Preconditioner:
    def __init__(self, runner):
        self.runner = runner
        self._tries: dict = {}                 # appointment key -> failed climate commands

    def tick(self) -> None:
        """Never raises. Skipped while a planning run holds the lock."""
        r = self.runner
        if not (r.cfg.ha_url and r.cfg.ha_token) or not r._lock.acquire(blocking=False):
            return
        try:
            if r.store.get("precond_active"):
                self._follow(r.store.get("precond_active"))
            else:
                self._maybe_start()
        except ApiError as exc:
            log.warning("Preconditioning: %s (next try in a minute)", exc)
        except Exception:                      # must never stop the service
            log.exception("Preconditioning failed")
        finally:
            r._lock.release()

    def _notify(self, notice: Notice) -> None:
        out = {"notices": [], "problems": []}
        self.runner._send(out, [notice], self.runner.cfg.dry_run)

    def _done(self, key: str, start: str) -> None:
        done = dict(self.runner.store.get("precond_done") or {})
        done[key] = start
        self.runner.store.put("precond_done", done)

    def _due(self, items: list, now: datetime) -> list:
        done = self.runner.store.get("precond_done") or {}
        out = []
        for it in items:
            depart = planner._parse(it.get("depart"))
            if (it.get("precond") and depart and it.get("status") in ELIGIBLE and not it.get("leg_from")
                    and it["key"] not in done and not switched_off(self.runner.store, it["key"])
                    and now < depart <= now + timedelta(minutes=MAX_LEAD_MIN)):
                out.append((depart, it))
        return sorted(out, key=lambda x: x[0])

    def _maybe_start(self) -> None:
        r, cfg = self.runner, self.runner.cfg
        now, last = r.now_fn(), r.last() or {}
        vehicle = (last.get("vehicle") or {}).get("name") or ""
        entity = entity_for(r.store, vehicle)
        due = self._due(last.get("items") or [], now) if entity else []
        if not due:                            # nothing within the hour: no requests at all
            return
        loadpoints = r.evcc.state().get("loadpoints") or []
        idx = next((i for i, lp in enumerate(loadpoints) if lp.get("vehicleName") == vehicle), None)
        if idx is None or loadpoints[idx].get("connected") is not True:
            return
        climate = r.ha.climate_state(entity)
        for depart, it in due:
            outside = _num(it["precond"].get("outside_c"))
            temp = inside_temp(climate["current"], outside, offset_of(r.store))
            lead = lead_min(temp, cfg.precond_threshold_c, cfg.precond_target_c)
            if lead <= 0 or now < depart - timedelta(minutes=lead):
                continue
            self._start(it, depart, entity, vehicle, idx, climate, outside, temp)
            return

    def _start(self, it, depart, entity, vehicle, idx, climate, outside, temp) -> None:
        r, cfg = self.runner, self.runner.cfg
        key, title = it["key"], it.get("title") or ""
        text = lambda k, **kw: t(cfg.language, "runner." + k, title=title, **kw)
        if cfg.dry_run:
            self._done(key, it["start"])
            self._notify(Notice("precond:" + key, text("precond_started", temp="%.0f" % temp,
                                                       target="%g" % cfg.precond_target_c), level="info"))
            return
        was_on = climate["state"] not in ("off", None)
        if not was_on:                          # already running (switched on by hand): only keep charging
            try:
                r.ha.climate_on(entity, cfg.precond_target_c, climate["modes"])
            except ApiError as exc:
                self._tries[key] = self._tries.get(key, 0) + 1
                log.warning("Preconditioning: switching on failed (%d/%d): %s", self._tries[key], MAX_TRIES, exc)
                if self._tries[key] >= MAX_TRIES:
                    self._done(key, it["start"])
                    self._notify(Notice("precond_warn:" + key, text("precond_failed", detail=exc)))
                return
        self._done(key, it["start"])            # exactly once per appointment, whatever the car reports later
        active = {"key": key, "entity": entity, "vehicle": vehicle, "lp": idx, "depart": it["depart"],
                  "since": r.now_fn().isoformat(), "outside_c": outside, "target_soc": it.get("target_chain"),
                  "seen_on": was_on, "learned": was_on, "hold": None}
        r.store.put("precond_active", active)
        log.info("Preconditioning on for %s (about %.0f °C)", vehicle, temp)
        self._notify(Notice("precond:" + key, text("precond_started", temp="%.0f" % temp,
                                                   target="%g" % cfg.precond_target_c), level="info"))
        self._follow(active)

    def _follow(self, a: dict) -> None:
        r = self.runner
        if r.cfg.dry_run:                       # switched to dry run while heating: write nothing, forget it
            log.warning("Preconditioning: dry run is on, evcc mode and session limit are not restored")
            r.store.delete("precond_active")
            return
        now = r.now_fn()
        loadpoints = r.evcc.state().get("loadpoints") or []
        lp = loadpoints[a["lp"]] if a["lp"] < len(loadpoints) else {}
        try:
            climate = r.ha.climate_state(a["entity"])
        except ApiError as exc:
            log.warning("Preconditioning: %s", exc)
            climate = None
        heating_over = False
        if climate and climate["state"] == "off":
            heating_over = a["seen_on"]
        elif climate and climate["state"] not in (None, "unavailable", "unknown"):
            a["seen_on"] = True
            since = datetime.fromisoformat(a["since"])
            if (not a["learned"] and climate["current"] is not None and a["outside_c"] is not None
                    and now - since <= timedelta(minutes=LEARN_WINDOW_MIN)):
                r.store.put("precond_offset", round(learn_offset(offset_of(r.store), climate["current"], a["outside_c"]), 2))
                a["learned"] = True

        hold, soc, target = a["hold"], _num(lp.get("vehicleSoc")), _num(a.get("target_soc"))
        charged = bool(hold and soc is not None and hold["ref_soc"] is not None and soc >= hold["ref_soc"] + SOC_RISE
                       and (target is None or soc >= target))
        if (heating_over or charged or lp.get("connected") is not True or switched_off(r.store, a["key"])
                or now >= planner._parse(a["depart"]) + timedelta(minutes=GRACE_MIN)):
            self._restore(a, lp)
            return
        r.store.put("precond_active", a)

        if not hold:
            if lp.get("charging") is True and target is not None and soc is not None and soc < target:
                return                          # still charging towards the plan target: leave evcc alone
            hold = a["hold"] = dict(_hold_plan(lp), limit=int(_num(lp.get("limitSoc")) or 0), ref_soc=soc, engaged=False)
            r.store.put("precond_active", a)    # remember the old values before changing them
        if not hold["engaged"]:
            if hold["mode"]:
                r.evcc.set_mode(a["lp"] + 1, hold["set_mode"])
            if hold["always"]:
                r.evcc.set_always_charge(a["lp"] + 1, "once")
            r.evcc.set_limit_soc(a["lp"] + 1, 100)
            hold["engaged"] = True
            r.store.put("precond_active", a)
            log.info("Preconditioning: keep charging at minimum power")

    def _restore(self, a: dict, lp: dict) -> None:
        """Back to the old mode and session limit, but only where our value is still set. Raises to retry later."""
        hold = a["hold"]
        if hold:
            if hold["always"] and lp.get("alwaysCharge") == "once":
                self.runner.evcc.set_always_charge(a["lp"] + 1, hold["always"])
            if hold["mode"] and lp.get("mode") == hold["set_mode"]:
                self.runner.evcc.set_mode(a["lp"] + 1, hold["mode"])
            if _num(lp.get("limitSoc")) == 100 and hold["limit"] != 100:
                self.runner.evcc.set_limit_soc(a["lp"] + 1, hold["limit"])
        self.runner.store.delete("precond_active")
        log.info("Preconditioning finished")

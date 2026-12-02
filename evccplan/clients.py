"""Clients for Home Assistant, evcc, OpenRouteService and ICS calendar feeds (HTTP via the standard library)."""
from __future__ import annotations

import json
import logging
import math
import re
import urllib.error
import urllib.parse
import urllib.request
from datetime import date, datetime, timedelta, timezone
from typing import Optional
from zoneinfo import ZoneInfo

from .models import Event, Place, Route

log = logging.getLogger(__name__)


_MDV2 = re.compile(r"([_*\[\]()~`>#+\-=|{}.!\\])")


class ApiError(Exception):
    """Error from a service. The message contains neither URL parameters nor keys."""


class EvccDown(ApiError):
    """evcc does not respond even after several attempts."""


class OrsDown(ApiError):
    """OpenRouteService unreachable."""


def _request(method: str, url: str, headers: dict, body=None, timeout: float = 20.0):
    data = None
    hdrs = dict(headers)
    if body is not None:
        data = json.dumps(body).encode("utf-8")
        hdrs["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=hdrs, method=method)
    host = urllib.parse.urlsplit(url).netloc
    path = urllib.parse.urlsplit(url).path
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read()
            status = resp.status
    except urllib.error.HTTPError as exc:
        raise ApiError("%s %s%s: HTTP %s" % (method, host, path, exc.code)) from None
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        reason = getattr(exc, "reason", exc)
        raise ApiError("%s %s%s: %s" % (method, host, path, reason)) from None
    if not raw:
        return status, None
    try:
        return status, json.loads(raw.decode("utf-8"))
    except ValueError:
        raise ApiError("%s %s%s: invalid JSON response" % (method, host, path)) from None


def _utc(text: str) -> datetime:
    return datetime.fromisoformat(text.replace("Z", "+00:00")).astimezone(timezone.utc)


# ---------------------------------------------------------------- ICS feeds
ICS_MAX_BYTES = 5 * 1024 * 1024


class IcsClient:
    """Reads appointments from an ICS subscription URL (e.g. Google's secret iCal address).
    The URL is a secret: it never appears in errors or logs, only the name and the host."""

    def __init__(self, name: str, url: str, tz: str = "UTC", timeout: float = 20.0):
        self.name, self.timeout, self.tz = name, timeout, ZoneInfo(tz)
        self.url = "https://" + url[len("webcal://"):] if url.startswith("webcal://") else url

    def _fetch(self) -> str:
        where = "ICS calendar %s" % self.name
        if not self.url.startswith(("http://", "https://")):
            raise ApiError("%s: URL must start with http(s)://" % where)
        try:
            with urllib.request.urlopen(urllib.request.Request(self.url), timeout=self.timeout) as resp:
                raw = resp.read(ICS_MAX_BYTES + 1)
        except urllib.error.HTTPError as exc:
            raise ApiError("%s: HTTP %s" % (where, exc.code)) from None
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            raise ApiError("%s: %s" % (where, getattr(exc, "reason", exc))) from None
        if len(raw) > ICS_MAX_BYTES:
            raise ApiError("%s: feed larger than %d MB" % (where, ICS_MAX_BYTES // 1024 // 1024))
        return raw.decode("utf-8", "replace")

    def _dt(self, v) -> datetime:
        if v.tzinfo is None:                                    # floating time: local time of the service
            v = v.replace(tzinfo=self.tz)
        return v.astimezone(timezone.utc)

    def events(self, start: datetime, end: datetime) -> list:
        import icalendar
        import recurring_ical_events
        text = self._fetch()
        try:
            found = recurring_ical_events.of(icalendar.Calendar.from_ical(text)).between(start, end)
        except Exception:                                       # parser errors vary; the content may hold the secret, so no detail
            raise ApiError("ICS calendar %s: invalid calendar data" % self.name) from None
        out = []
        for ev in found:
            s, e = ev.start, ev.end
            if str(ev.get("STATUS", "")).upper() == "CANCELLED":
                continue
            if (isinstance(s, date) and not isinstance(s, datetime)) or not isinstance(e, datetime):   # all-day -> ignore
                continue
            title, loc = str(ev.get("SUMMARY", "")), str(ev.get("LOCATION", "")).strip()
            start_dt, end_dt = self._dt(s), self._dt(e)
            uid = str(ev.get("UID", "")) or "%s|%s|%s" % (title, start_dt.isoformat(), loc)
            out.append(Event(uid=uid, title=title, start=start_dt, end=end_dt, location=loc,
                             description=str(ev.get("DESCRIPTION", ""))))
        return out


# ---------------------------------------------------------------- Home Assistant
class HAClient:
    def __init__(self, url: str, token: str, timeout: float = 20.0):
        self.url, self.timeout = url.rstrip("/"), timeout
        self.headers = {"Authorization": "Bearer " + token}

    def calendar_names(self) -> dict:
        """entity id -> display name of all calendars."""
        _, data = _request("GET", "%s/api/calendars" % self.url, self.headers, timeout=self.timeout)
        return {c["entity_id"]: c.get("name") or c["entity_id"] for c in data or [] if isinstance(c, dict) and c.get("entity_id")}

    def calendar_events(self, entity: str, start: datetime, end: datetime) -> list:
        q = urllib.parse.urlencode({"start": start.strftime("%Y-%m-%dT%H:%M:%SZ"),
                                    "end": end.strftime("%Y-%m-%dT%H:%M:%SZ")})
        _, data = _request("GET", "%s/api/calendars/%s?%s" % (self.url, entity, q), self.headers, timeout=self.timeout)
        out = []
        for raw in data or []:
            s, e = raw.get("start") or {}, raw.get("end") or {}
            if "dateTime" not in s or "dateTime" not in e:      # all-day -> ignore
                continue
            title = raw.get("summary") or ""
            start_dt, end_dt = _utc(s["dateTime"]), _utc(e["dateTime"])
            uid = raw.get("uid") or "%s|%s|%s" % (title, start_dt.isoformat(), raw.get("location") or "")
            out.append(Event(uid=uid, title=title, start=start_dt, end=end_dt,
                             location=(raw.get("location") or "").strip(),
                             description=raw.get("description") or ""))
        return out

    def call_service(self, domain: str, service: str, data: dict) -> None:
        _request("POST", "%s/api/services/%s/%s" % (self.url, domain, service), self.headers, data, timeout=self.timeout)

    def notify_entities(self) -> list:
        """[(entity_id, friendly name)] of all notify entities (for the routing matrix)."""
        return self.entities("notify")

    def entities(self, domain: str) -> list:
        """[(entity_id, friendly name)] of all entities of one domain."""
        _, data = _request("GET", "%s/api/states" % self.url, self.headers, timeout=self.timeout)
        out = [(s["entity_id"], (s.get("attributes") or {}).get("friendly_name") or s["entity_id"])
               for s in data or [] if isinstance(s, dict) and str(s.get("entity_id", "")).startswith(domain + ".")]
        return sorted(out)

    def climate_state(self, entity: str) -> dict:
        """{"state", "current" (°C or None), "modes"} of a climate entity."""
        _, data = _request("GET", "%s/api/states/%s" % (self.url, entity), self.headers, timeout=self.timeout)
        attrs = (data or {}).get("attributes") or {}
        cur = attrs.get("current_temperature")
        return {"state": (data or {}).get("state"), "modes": attrs.get("hvac_modes") or [],
                "current": float(cur) if isinstance(cur, (int, float)) and not isinstance(cur, bool) else None}

    def climate_on(self, entity: str, temperature: float, modes: list) -> None:
        mode = next((m for m in ("auto", "heat", "heat_cool") if m in modes), None)
        if mode:
            self.call_service("climate", "set_hvac_mode", {"entity_id": entity, "hvac_mode": mode})
        else:
            self.call_service("climate", "turn_on", {"entity_id": entity})
        self.call_service("climate", "set_temperature", {"entity_id": entity, "temperature": temperature})

    def notify(self, entities: list, title: str, message: str) -> None:
        """notify.send_message with target entities (app push, Telegram, Alexa announcement ...)."""
        # one call per entity: a target that rejects the text (e.g. Telegram MarkdownV2 on "(") must not fail the others
        errors = []
        for entity in entities:
            try:
                t, m = title, message
                if "telegram" in entity.lower():            # shortcut: matched by entity id; HA parses Telegram text as MarkdownV2
                    t, m = _MDV2.sub(r"\\\1", t), _MDV2.sub(r"\\\1", m)
                self.call_service("notify", "send_message", {"entity_id": [entity], "title": t, "message": m})
            except ApiError as exc:
                errors.append("%s: %s" % (entity, exc))
        if errors and len(errors) == len(list(entities)):
            raise ApiError("; ".join(errors))
        for e in errors:
            log.warning("Push to one target failed (others delivered): %s", e)

    def set_number(self, entity: str, value) -> None:
        """number.set_value / input_number.set_value for a number or input_number entity."""
        domain = entity.split(".")[0]
        _request("POST", "%s/api/services/%s/set_value" % (self.url, domain), self.headers,
                 {"entity_id": entity, "value": value}, timeout=self.timeout)

    def weather_temperature(self, entity: str) -> Optional[float]:
        if not entity:
            return None
        _, data = _request("GET", "%s/api/states/%s" % (self.url, entity), self.headers, timeout=self.timeout)
        try:
            return float((data or {}).get("attributes", {}).get("temperature"))
        except (TypeError, ValueError):
            return None


# ---------------------------------------------------------------- evcc
class EvccClient:
    def __init__(self, url: str, api_key: str, timeout: float = 20.0):
        self.url, self.timeout = url.rstrip("/"), timeout
        self.headers = {"Authorization": "Bearer " + api_key} if api_key else {}

    def state(self) -> dict:
        _, data = _request("GET", self.url + "/api/state", self.headers, timeout=self.timeout)
        return (data or {}).get("result", data or {})

    def sessions(self, year: int, month: int) -> list:
        """Charging sessions of one month (read only; evcc must have its database enabled)."""
        _, data = _request("GET", "%s/api/sessions?year=%d&month=%d" % (self.url, year, month), self.headers,
                           timeout=self.timeout)
        data = (data or {}).get("result", data) if isinstance(data, dict) else data
        return data if isinstance(data, list) else []

    @staticmethod
    def _vq(name: str) -> str:
        return urllib.parse.quote(name, safe="")

    def set_plan(self, vehicle: str, soc: int, when: datetime) -> None:
        ts = when.astimezone(timezone.utc).replace(microsecond=0).strftime("%Y-%m-%dT%H:%M:%SZ")
        _request("POST", "%s/api/vehicles/%s/plan/soc/%d/%s" % (
            self.url, self._vq(vehicle), soc, urllib.parse.quote(ts, safe="")), self.headers, timeout=self.timeout)

    def set_mode(self, loadpoint: int, mode: str) -> None:
        """loadpoint counts from 1."""
        _request("POST", "%s/api/loadpoints/%d/mode/%s" % (self.url, loadpoint, self._vq(mode)), self.headers,
                 timeout=self.timeout)

    def set_always_charge(self, loadpoint: int, value: str) -> None:
        """off | on | once (evcc resets "once" when the car is unplugged)."""
        _request("POST", "%s/api/loadpoints/%d/alwayscharge/%s" % (self.url, loadpoint, self._vq(value)), self.headers,
                 timeout=self.timeout)

    def set_limit_soc(self, loadpoint: int, soc: int) -> None:
        """Session charge limit of a loadpoint; 0 removes it."""
        _request("POST", "%s/api/loadpoints/%d/limitsoc/%d" % (self.url, loadpoint, soc), self.headers,
                 timeout=self.timeout)

    def delete_plan(self, vehicle: str) -> None:
        _request("DELETE", "%s/api/vehicles/%s/plan/soc" % (self.url, self._vq(vehicle)),
                 self.headers, timeout=self.timeout)


def forecast_temperature(state: dict, at: datetime) -> Optional[float]:
    """Temperature from the evcc forecast (slots [start, end, value]) at time `at`."""
    slots = ((state.get("forecast") or {}).get("temperature")) or []
    best, best_d = None, None
    for s in slots:
        try:
            if isinstance(s, dict):
                a, b, v = s.get("start"), s.get("end"), s.get("value")
            else:
                a, b, v = s[0], s[1], s[2]
            a = _to_dt(a)
            b = _to_dt(b)
            if a <= at < b:
                return float(v)
            d = abs((a - at).total_seconds())
            if best_d is None or d < best_d:
                best, best_d = float(v), d
        except (TypeError, ValueError, IndexError):
            continue
    return best if best_d is not None and best_d < 3 * 3600 else None


def _to_dt(x) -> datetime:
    if isinstance(x, (int, float)):
        return datetime.fromtimestamp(x, tz=timezone.utc)
    return _utc(str(x))


# ---------------------------------------------------------------- OpenRouteService
# api.openrouteservice.org is switched off (HTTP 410, moved to api.heigit.org in 2026)
ORS_GEOCODE = "https://api.heigit.org/pelias/v1"
ORS_ROUTE = "https://api.heigit.org/openrouteservice/v2"


class OrsClient:
    def __init__(self, key: str, timeout: float = 20.0):
        self.key, self.timeout = key, timeout

    def geocode(self, text: str) -> Optional[Place]:
        q = urllib.parse.urlencode({"api_key": self.key, "text": text, "boundary.country": "DE", "size": 1})
        _, d = _request("GET", "%s/search?%s" % (ORS_GEOCODE, q), {}, timeout=self.timeout)
        feats = (d or {}).get("features") or []
        if not feats:
            return None
        f = feats[0]
        p = f.get("properties") or {}
        lon, lat = f["geometry"]["coordinates"][:2]
        return Place(lat=lat, lon=lon, label=p.get("label") or "", confidence=float(p.get("confidence") or 0),
                     layer=p.get("layer") or "")

    def route(self, a: tuple, b: tuple) -> Route:
        """a, b = (lat, lon)."""
        q = urllib.parse.urlencode({"api_key": self.key, "start": "%s,%s" % (a[1], a[0]),
                                    "end": "%s,%s" % (b[1], b[0])})
        _, d = _request("GET", "%s/directions/driving-car?%s" % (ORS_ROUTE, q), {}, timeout=self.timeout)
        try:
            sm = d["features"][0]["properties"]["summary"]
            return Route(distance_km=sm["distance"] / 1000.0, duration_min=sm["duration"] / 60.0)
        except (KeyError, IndexError, TypeError):
            raise ApiError("ORS directions: unexpected response") from None


def straight_line_route(a: tuple, b: tuple, factor: float = 1.3, speed_kmh: float = 60.0) -> Route:
    """Fallback when routing fails: straight-line distance x factor."""
    r = 6371.0
    la1, lo1, la2, lo2 = map(math.radians, (a[0], a[1], b[0], b[1]))
    h = math.sin((la2 - la1) / 2) ** 2 + math.cos(la1) * math.cos(la2) * math.sin((lo2 - lo1) / 2) ** 2
    km = 2 * r * math.asin(math.sqrt(h)) * factor
    return Route(distance_km=km, duration_min=km / speed_kmh * 60.0, estimated=True)

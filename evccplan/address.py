"""Geocoding queries for free-text location strings: the text as it is, then the address cut out of it."""
from __future__ import annotations

import re

_SUFFIX = re.compile(
    r"(stra(ß|ss)e|str\.|weg|allee|platz|damm|ring|chaussee|ufer|gasse|steig|zeile|pfad|promenade|brücke)$",
    re.IGNORECASE,
)
# the city may have several words ("Neu Musterdorf"): up to a comma, bracket, dash or the country
_PLZ_CITY = re.compile(r"\b(\d{5})\s+([A-ZÄÖÜ][^,(]*?)(?=\s*(?:,|\(|\s[-–]\s|\s(?:Deutschland|Germany)\b|$))")
_NUMBER_END = re.compile(r"(\d+\s?[a-zA-Z]?(?:\s?[-–/]\s?\d+\s?[a-zA-Z]?)?)$")


def _normalize(text: str) -> str:
    s = re.sub(r"\s*[\r\n]+\s*", ", ", (text or "").strip())
    return re.sub(r"\s+", " ", s)


def _street_from(prefix: str) -> str:
    """Last segment before the house number; street name starts at the first street word."""
    segment = re.split(r",| - | – ", prefix)[-1].strip()
    tokens = segment.split()
    if not tokens:
        return ""
    window = tokens[-4:]
    for i, tok in enumerate(window):
        word = tok.strip(",")
        if _SUFFIX.search(word):
            if _SUFFIX.fullmatch(word) and i:         # "Neue Straße": the name is in the words before it
                i = 0
            return " ".join(window[i:])
    return " ".join(window)


def plz_city(location: str) -> tuple:
    """(postal code, city) written in the location, ("", "") without one."""
    m = _PLZ_CITY.search(_normalize(location))
    return (m.group(1), m.group(2).split("-Bezirk")[0].strip("-")) if m else ("", "")


def candidates(location: str) -> list:
    """Geocoding queries, best first. Empty list if there is no location."""
    raw = _normalize(location)
    if not raw:
        return []
    out = [raw]
    m = _PLZ_CITY.search(raw)
    if m and m.start() > 0:
        city = plz_city(raw)[1]
        before = raw[: m.start()].rstrip(" ,")
        nm = _NUMBER_END.search(before)
        if nm:
            street = _street_from(before[: nm.start()].rstrip(" ,"))
            number = re.sub(r"\s+", "", nm.group(1))
            if street:
                out.append("%s %s, %s %s" % (street, number, m.group(1), city))
                if "-" in city:          # "Gemeinde-Ortsteil": the search only knows the municipality; the postal code guards
                    out.append("%s %s, %s %s" % (street, number, m.group(1), city.rsplit("-", 1)[0]))
    elif not m:
        nm = _NUMBER_END.search(raw)
        if nm:
            street = _street_from(raw[: nm.start()].rstrip(" ,"))
            if street and _SUFFIX.search(street.split()[-1] if street.split() else ""):
                out.append("%s %s" % (street, re.sub(r"\s+", "", nm.group(1))))
    return list(dict.fromkeys(out))

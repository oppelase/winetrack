"""NMEA-0183: Prüfsumme, GGA und RMC lesen, Positionen zusammensetzen."""

from __future__ import annotations

import calendar
from dataclasses import dataclass
from datetime import date, timedelta
from functools import reduce

KNOTEN_IN_MS = 0.514444


@dataclass
class Position:
    t: float            # Unix-Zeit (UTC)
    lat: float
    lon: float
    q: int              # 0 ungültig, 1 GPS, 2 DGPS, 4 RTK fix, 5 RTK float
    sats: int | None
    hdop: float | None
    v: float | None     # m/s


def pruefsumme(inhalt: str) -> str:
    return f"{reduce(lambda a, b: a ^ b, inhalt.encode('ascii', 'replace'), 0):02X}"


def zerlege(zeile: str) -> list[str] | None:
    """Liefert die Felder eines gültigen NMEA-Satzes, sonst ``None``."""
    zeile = zeile.strip()
    if not zeile.startswith("$") or "*" not in zeile:
        return None
    inhalt, _, summe = zeile[1:].rpartition("*")
    if len(summe) < 2 or pruefsumme(inhalt) != summe[:2].upper():
        return None
    return inhalt.split(",")


def _grad(wert: str, richtung: str, stellen: int) -> float:
    """Wandelt ``ddmm.mmmm`` bzw. ``dddmm.mmmm`` in Dezimalgrad."""
    if len(wert) < stellen + 2:
        raise ValueError(wert)
    grad = int(wert[:stellen]) + float(wert[stellen:]) / 60
    if richtung in ("S", "W"):
        return -grad
    if richtung in ("N", "E"):
        return grad
    raise ValueError(richtung)


def _tageszeit(wert: str) -> float:
    if len(wert) < 6:
        raise ValueError(wert)
    h, m, s = int(wert[0:2]), int(wert[2:4]), float(wert[4:])
    if not (h < 24 and m < 60 and s < 61):
        raise ValueError(wert)
    return h * 3600 + m * 60 + s


class Zusammensetzer:
    """Setzt aus RMC (Datum, Geschwindigkeit) und GGA (Position, Qualität) Positionen.

    GGA enthält kein Datum; es wird aus dem letzten RMC übernommen. Vor dem
    ersten gültigen RMC werden daher keine Positionen ausgegeben.
    """

    def __init__(self) -> None:
        self._datum: date | None = None
        self._rmc_zeit: float | None = None
        self._v: float | None = None
        self.letzte_gga: str | None = None  # für den NTRIP-Dienst (VRS braucht die Position)

    def verarbeite(self, zeile: str) -> Position | None:
        felder = zerlege(zeile)
        if not felder or len(felder[0]) < 5:
            return None
        art = felder[0][2:]
        try:
            if art == "RMC":
                self._rmc(felder)
                return None
            if art == "GGA":
                return self._gga(felder, zeile.strip())
        except (ValueError, IndexError):
            return None
        return None

    def _rmc(self, f: list[str]) -> None:
        if f[2] != "A":  # V = ungültig
            return
        tag, monat, jahr = int(f[9][0:2]), int(f[9][2:4]), 2000 + int(f[9][4:6])
        self._datum = date(jahr, monat, tag)
        self._rmc_zeit = _tageszeit(f[1])
        self._v = float(f[7]) * KNOTEN_IN_MS if f[7] else None

    def _gga(self, f: list[str], roh: str) -> Position | None:
        q = int(f[6] or 0)
        if q == 0 or self._datum is None or self._rmc_zeit is None:
            return None
        zeit = _tageszeit(f[1])
        datum = self._datum
        # Mitternacht (UTC) zwischen RMC und GGA
        if zeit - self._rmc_zeit < -43200:
            datum += timedelta(days=1)
        elif zeit - self._rmc_zeit > 43200:
            datum -= timedelta(days=1)
        t = calendar.timegm(datum.timetuple()) + zeit
        self.letzte_gga = roh
        return Position(
            t=t,
            lat=_grad(f[2], f[3], 2),
            lon=_grad(f[4], f[5], 3),
            q=q,
            sats=int(f[7]) if f[7] else None,
            hdop=float(f[8]) if f[8] else None,
            v=self._v,
        )

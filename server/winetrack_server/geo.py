"""Geometrie ohne Fremdbibliotheken: UTM-Projektion und Polygon-Operationen.

Alle Flächen werden intern in ETRS89 / UTM Zone 32N (EPSG:25832) gehalten,
also in Metern. Damit sind Abstände und Puffer direkt in Metern rechenbar.

Hinweis zum Bezugssystem: Ein RTK-Empfänger mit SAPOS-Korrektur liefert seine
Position bereits in ETRS89 und passt damit direkt zu den FIONA-Flächen. Ohne
Korrektur (WGS84) liegt der Versatz bei unter einem Meter und damit unterhalb
des Fehlers einer unkorrigierten Messung.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field

# GRS80-Ellipsoid (ETRS89)
_A = 6378137.0
_F = 1 / 298.257222101
_K0 = 0.9996
_E0 = 500000.0

Ring = list[tuple[float, float]]


def utm_vorwaerts(lat: float, lon: float, lon0: float = 9.0) -> tuple[float, float]:
    """Rechnet Breite/Länge (Grad) in UTM-Ost/Nord (Meter) um.

    Verwendet die Krüger-Reihe (Genauigkeit im Sub-Millimeter-Bereich innerhalb
    einer Zone). ``lon0`` ist der Mittelmeridian, 9° entspricht Zone 32.
    """
    if not (-90.0 <= lat <= 90.0):
        raise ValueError(f"Breite außerhalb des gültigen Bereichs: {lat}")
    n = _F / (2 - _F)
    a_quer = _A / (1 + n) * (1 + n**2 / 4 + n**4 / 64)
    alpha = (
        n / 2 - 2 * n**2 / 3 + 5 * n**3 / 16,
        13 * n**2 / 48 - 3 * n**3 / 5,
        61 * n**3 / 240,
    )
    phi = math.radians(lat)
    dlam = math.radians(lon - lon0)
    c = 2 * math.sqrt(n) / (1 + n)
    sin_phi = math.sin(phi)
    if abs(sin_phi) >= 1.0:  # Pol
        t = math.copysign(math.inf, sin_phi)
        xi = math.copysign(math.pi / 2, sin_phi)
        eta = 0.0
    else:
        t = math.sinh(math.atanh(sin_phi) - c * math.atanh(c * sin_phi))
        xi = math.atan2(t, math.cos(dlam))
        eta = math.atanh(math.sin(dlam) / math.sqrt(1 + t * t))
    ost = eta
    nord = xi
    for j, a_j in enumerate(alpha, start=1):
        ost += a_j * math.cos(2 * j * xi) * math.sinh(2 * j * eta)
        nord += a_j * math.sin(2 * j * xi) * math.cosh(2 * j * eta)
    return _E0 + _K0 * a_quer * ost, _K0 * a_quer * nord


def utm_rueckwaerts(ost: float, nord: float, lon0: float = 9.0) -> tuple[float, float]:
    """Rechnet UTM-Ost/Nord (Meter) in Breite/Länge (Grad) um (Umkehrung)."""
    n = _F / (2 - _F)
    a_quer = _A / (1 + n) * (1 + n**2 / 4 + n**4 / 64)
    beta = (
        n / 2 - 2 * n**2 / 3 + 37 * n**3 / 96,
        n**2 / 48 + n**3 / 15,
        17 * n**3 / 480,
    )
    delta = (
        2 * n - 2 * n**2 / 3 - 2 * n**3,
        7 * n**2 / 3 - 8 * n**3 / 5,
        56 * n**3 / 15,
    )
    xi = nord / (_K0 * a_quer)
    eta = (ost - _E0) / (_K0 * a_quer)
    xi_s, eta_s = xi, eta
    for j, b_j in enumerate(beta, start=1):
        xi_s -= b_j * math.sin(2 * j * xi) * math.cosh(2 * j * eta)
        eta_s -= b_j * math.cos(2 * j * xi) * math.sinh(2 * j * eta)
    chi = math.asin(math.sin(xi_s) / math.cosh(eta_s))
    phi = chi + sum(d_j * math.sin(2 * j * chi) for j, d_j in enumerate(delta, start=1))
    lam = math.atan2(math.sinh(eta_s), math.cos(xi_s))
    return math.degrees(phi), lon0 + math.degrees(lam)


def ring_flaeche(ring: Ring) -> float:
    """Vorzeichenbehaftete Fläche (positiv = gegen den Uhrzeigersinn)."""
    summe = 0.0
    for i in range(len(ring)):
        x1, y1 = ring[i]
        x2, y2 = ring[(i + 1) % len(ring)]
        summe += x1 * y2 - x2 * y1
    return summe / 2


def punkt_in_ring(x: float, y: float, ring: Ring) -> bool:
    """Strahl-Verfahren (Point in Polygon)."""
    innen = False
    j = len(ring) - 1
    for i in range(len(ring)):
        xi, yi = ring[i]
        xj, yj = ring[j]
        if (yi > y) != (yj > y) and x < (xj - xi) * (y - yi) / (yj - yi) + xi:
            innen = not innen
        j = i
    return innen


def _abstand_strecke(x: float, y: float, x1: float, y1: float, x2: float, y2: float) -> float:
    dx, dy = x2 - x1, y2 - y1
    laenge2 = dx * dx + dy * dy
    if laenge2 == 0.0:
        return math.hypot(x - x1, y - y1)
    u = max(0.0, min(1.0, ((x - x1) * dx + (y - y1) * dy) / laenge2))
    return math.hypot(x - (x1 + u * dx), y - (y1 + u * dy))


def abstand_ring(x: float, y: float, ring: Ring) -> float:
    """Kleinster Abstand eines Punktes zur Randlinie eines Rings."""
    bester = math.inf
    for i in range(len(ring)):
        x1, y1 = ring[i]
        x2, y2 = ring[(i + 1) % len(ring)]
        bester = min(bester, _abstand_strecke(x, y, x1, y1, x2, y2))
    return bester


@dataclass
class Polygon:
    """Ein Polygon mit Außenring und optionalen Löchern."""

    aussen: Ring
    loecher: list[Ring] = field(default_factory=list)

    def enthaelt(self, x: float, y: float) -> bool:
        if not punkt_in_ring(x, y, self.aussen):
            return False
        return not any(punkt_in_ring(x, y, loch) for loch in self.loecher)

    def abstand(self, x: float, y: float) -> float:
        """0, wenn der Punkt in der Fläche liegt, sonst Abstand zum Rand."""
        if self.enthaelt(x, y):
            return 0.0
        return min(abstand_ring(x, y, r) for r in [self.aussen, *self.loecher])

    def flaeche(self) -> float:
        return abs(ring_flaeche(self.aussen)) - sum(abs(ring_flaeche(r)) for r in self.loecher)

    def als_json(self) -> dict:
        return {"aussen": [list(p) for p in self.aussen],
                "loecher": [[list(p) for p in r] for r in self.loecher]}

    @classmethod
    def aus_json(cls, daten: dict) -> Polygon:
        return cls(
            aussen=[(float(p[0]), float(p[1])) for p in daten["aussen"]],
            loecher=[[(float(p[0]), float(p[1])) for p in r] for r in daten.get("loecher", [])],
        )


def polygone_aus_ringen(ringe: list[Ring]) -> list[Polygon]:
    """Ordnet Shapefile-Ringe zu Polygonen mit Löchern.

    Im Shapefile laufen Außenringe im Uhrzeigersinn, Löcher dagegen. Manche
    Programme halten sich nicht daran; ohne erkennbaren Außenring gelten daher
    alle Ringe als Außenringe.
    """
    ringe = [_ohne_schlusspunkt(r) for r in ringe]
    ringe = [r for r in ringe if len(r) >= 3]
    if not ringe:
        return []
    aussen = [r for r in ringe if ring_flaeche(r) < 0]
    innen = [r for r in ringe if ring_flaeche(r) >= 0]
    if not aussen:
        return [Polygon(aussen=r) for r in ringe]
    polygone = [Polygon(aussen=r) for r in aussen]
    for loch in innen:
        x, y = loch[0]
        for poly in polygone:
            if punkt_in_ring(x, y, poly.aussen):
                poly.loecher.append(loch)
                break
        else:  # Loch ohne umgebenden Ring: als eigene Fläche behandeln
            polygone.append(Polygon(aussen=loch))
    return polygone


def _ohne_schlusspunkt(ring: Ring) -> Ring:
    if len(ring) > 1 and ring[0] == ring[-1]:
        return ring[:-1]
    return ring


def bbox(polygone: list[Polygon]) -> tuple[float, float, float, float]:
    xs = [p[0] for poly in polygone for p in poly.aussen]
    ys = [p[1] for poly in polygone for p in poly.aussen]
    return min(xs), min(ys), max(xs), max(ys)

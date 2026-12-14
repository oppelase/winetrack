"""Flurstücke aus dem amtlichen Liegenschaftskataster und Rechnen mit Flächen.

Die Umrisse der Flurstücke stellt das Landesamt für Geoinformation und Landentwicklung
Baden-Württemberg (LGL) frei bereit (OGC API Features, Lizenz CC BY 4.0, ohne Angaben zum
Eigentümer). Geladen werden nur die Flurstücke, die in der Weinbaukartei des Betriebs
stehen. Wo Flurstücke gezeigt werden, gehört die Quellenangabe dazu (``QUELLENANGABE``).

Koordinaten kommen in ETRS89 / UTM 32N (EPSG:25832), wie alle Flächen in Wine-Track.
"""

from __future__ import annotations

import http.client
import json
import logging
import math
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable

from shapely import make_valid
from shapely.errors import ShapelyError
from shapely.geometry import LineString, Point
from shapely.geometry import Polygon as SPolygon
from shapely.geometry.base import BaseGeometry
from shapely.ops import split, unary_union

from .geo import Polygon

QUELLE = "https://ogcapi.lgl-bw.de/beta/ldproxy/flurstueck/collections/v_al_flurstueck/items"
QUELLENANGABE = "Flurstücke: © LGL Baden-Württemberg, www.lgl-bw.de (CC BY 4.0)"
_CRS = "http://www.opengis.net/def/crs/EPSG/0/25832"
_MAX_ANTWORT = 5_000_000   # Bytes je Antwort des Katasters
_MAX_ECKEN = 20_000        # Ecken je Flurstück
# ETRS89 / UTM 32N: was außerhalb liegt, ist kein Flurstück in Deutschland
_OST, _NORD = (200_000.0, 1_000_000.0), (5_000_000.0, 6_200_000.0)
log = logging.getLogger("winetrack.flurstuecke")

Holer = Callable[[str], dict]
Schluessel = tuple[int, int, int, int]  # Gemarkungsnummer, Flur, Zähler, Nenner


class FlurstueckFehler(Exception):
    """Das Flurstück ließ sich nicht laden; der Text ist für den Anwender."""


class _KeineWeiterleitung(urllib.request.HTTPRedirectHandler):
    """Weiterleitungen nicht folgen: Das Kataster soll nicht auf andere Adressen zeigen können."""

    def redirect_request(self, *args, **kwargs):  # type: ignore[no-untyped-def]
        return None


_OEFFNER = urllib.request.build_opener(_KeineWeiterleitung)


def _hole(url: str) -> dict:
    anfrage = urllib.request.Request(url, headers={"Accept": "application/geo+json",
                                                   "User-Agent": "Wine-Track"})
    with _OEFFNER.open(anfrage, timeout=20) as antwort:
        roh = antwort.read(_MAX_ANTWORT + 1)
    if len(roh) > _MAX_ANTWORT:
        raise ValueError("Antwort zu groß")
    return json.loads(roh.decode("utf-8"))


def _ring(punkte: list) -> list[tuple[float, float]]:
    ring = [(float(p[0]), float(p[1])) for p in punkte]
    for x, y in ring:
        if not (math.isfinite(x) and math.isfinite(y)
                and _OST[0] <= x <= _OST[1] and _NORD[0] <= y <= _NORD[1]):
            raise ValueError("Koordinaten außerhalb des erwarteten Bereichs")
    return ring


def lade_flurstueck(schluessel: Schluessel, basis: str = QUELLE, holer: Holer = _hole) -> dict:
    """Holt ein Flurstück mit Umriss; besteht es aus mehreren Teilen, werden sie vereint.

    Der Antwort wird nicht getraut: Größe, Aufbau und Koordinaten werden geprüft. Jeder
    Fehler wird zu ``FlurstueckFehler`` mit einem Text für den Anwender; die technische
    Einzelheit steht im Protokoll.
    """
    gemarkung_nr, flur, zaehler, nenner = schluessel
    url = basis + "?" + urllib.parse.urlencode({
        "f": "json", "gemarkung_id": gemarkung_nr, "zaehler": zaehler, "nenner": nenner,
        "crs": _CRS, "limit": 50})
    try:
        daten = holer(url)
        teile = []
        for f in daten["features"]:
            e = f["properties"]
            # die Gemarkung kommt als Zahl; vorsichtshalber auch mit Landeskennung "08…"
            if (int(str(e["gemarkung_id"])[-4:]) == gemarkung_nr
                    and int(e.get("flurnummer") or 0) == flur
                    and int(e["zaehler"]) == zaehler and int(e.get("nenner") or 0) == nenner):
                teile.append(f)
        if not teile:
            raise FlurstueckFehler(
                "im Kataster nicht gefunden (Flurstücksnummer in der Kartei prüfen)")
        flaechen, ecken = [], 0
        for f in teile:
            g = f["geometry"]
            if g["type"] not in ("Polygon", "MultiPolygon"):
                raise ValueError(f"unerwartete Geometrie {g['type']}")
            for ringe in (g["coordinates"] if g["type"] == "MultiPolygon" else [g["coordinates"]]):
                ecken += sum(len(ring) for ring in ringe)
                if ecken > _MAX_ECKEN:
                    raise ValueError("zu viele Ecken")
                flaechen.append(SPolygon(_ring(ringe[0]), [_ring(loch) for loch in ringe[1:]]))
        polygone = aus_shapely(_gueltig(unary_union([_gueltig(f) for f in flaechen])))
        if not polygone:
            raise ValueError("Umriss ohne Fläche")
        e = teile[0]["properties"]
        return {
            "kennzeichen": str(e.get("flurstueckskennzeichen") or "")[:40],
            "gemarkung": str(e.get("gemarkung_name") or "")[:100],
            "gemeinde": str(e.get("gemeinde_name") or "")[:100],
            "amtliche_flaeche_m2": sum(float(f["properties"].get("amtliche_flaeche") or 0)
                                       for f in teile),
            "polygone": polygone,
        }
    except FlurstueckFehler:
        raise
    except (urllib.error.URLError, http.client.HTTPException, OSError) as exc:
        log.warning("Kataster nicht erreichbar für %s: %s", schluessel, exc)
        raise FlurstueckFehler("Kataster zurzeit nicht erreichbar, später noch einmal "
                               "versuchen") from None
    except Exception as exc:  # noqa: BLE001 - der Antwort eines fremden Dienstes wird nicht getraut
        log.warning("Unerwartete Antwort des Katasters für %s: %r", schluessel, exc)
        raise FlurstueckFehler("unerwartete Antwort des Katasters") from None


# ------------------------------------------------------------ Rechnen mit Flächen

def _gueltig(geometrie: BaseGeometry) -> BaseGeometry:
    """Repariert sich selbst kreuzende Umrisse, ohne Fläche zu verlieren."""
    return geometrie if geometrie.is_valid else make_valid(geometrie)


def als_shapely(polygone: list[Polygon]) -> BaseGeometry:
    return _gueltig(unary_union([_gueltig(SPolygon(p.aussen, p.loecher)) for p in polygone]))


def aus_shapely(geometrie: BaseGeometry) -> list[Polygon]:
    """Die Flächen einer Geometrie; Linien und Punkte (Reste vom Reparieren) fallen weg."""
    if geometrie.is_empty:
        return []
    teile = list(getattr(geometrie, "geoms", [geometrie]))
    ergebnis = []
    for t in teile:
        if not isinstance(t, SPolygon):
            ergebnis += aus_shapely(t) if hasattr(t, "geoms") else []
            continue
        if t.area <= 0:
            continue
        ergebnis.append(Polygon(
            aussen=[(round(x, 3), round(y, 3)) for x, y in t.exterior.coords[:-1]],
            loecher=[[(round(x, 3), round(y, 3)) for x, y in r.coords[:-1]]
                     for r in t.interiors]))
    return ergebnis


def polygone_aus_text(text: str | None) -> list[Polygon]:
    """Die in der Datenbank als JSON gespeicherten Polygone."""
    return [Polygon.aus_json(p) for p in json.loads(text)] if text else []


def gestalt(r: dict) -> list[Polygon]:
    """Der Umriss einer Rebfläche: ihr Teil des Flurstücks oder das ganze Flurstück."""
    return polygone_aus_text(r["geometrie"]) or polygone_aus_text(r.get("flurstueck_geometrie"))


def flaeche_m2(polygone: list[Polygon]) -> float:
    return sum(p.flaeche() for p in polygone)


Benannt = tuple[str, BaseGeometry]


def bereite_vor(flaechen: list[tuple[str, list[Polygon]]]) -> list[Benannt]:
    """Wandelt benannte Flächen (z. B. die Schläge) einmal um, für viele Vergleiche."""
    return [(name, als_shapely(polygone)) for name, polygone in flaechen if polygone]


def anteile(polygone: list[Polygon], flaechen: list[Benannt]) -> list[tuple[str, float]]:
    """Welcher Anteil (0..1) von ``polygone`` in welcher der benannten Flächen liegt."""
    eigene = als_shapely(polygone)
    if eigene.area <= 0:
        return []
    x0, y0, x1, y1 = eigene.bounds
    ergebnis = []
    for name, andere in flaechen:
        ax0, ay0, ax1, ay1 = andere.bounds
        if ax1 < x0 or ax0 > x1 or ay1 < y0 or ay0 > y1:
            continue
        anteil = eigene.intersection(andere).area / eigene.area
        if anteil >= 0.01:
            ergebnis.append((name, anteil))
    return sorted(ergebnis, key=lambda e: -e[1])


def teile(stuecke: list[list[Polygon]], linie: tuple[tuple[float, float], tuple[float, float]]
          ) -> list[list[Polygon]]:
    """Teilt ein Stück entlang einer Geraden durch zwei Punkte.

    Die Linie wird nach beiden Seiten verlängert; es genügt also, sie ungefähr über die
    Fläche zu ziehen. Geteilt wird nur das Stück, in dem die Mitte der gezogenen Linie
    liegt (so lässt sich ein Stück auch quer zu einer früheren Linie teilen). Liegt die
    Mitte in keinem Stück, werden alle Stücke geteilt, die die Linie trifft. Splitter
    unter einem Quadratmeter werden dem größten Nachbarstück zugeschlagen.
    """
    (x1, y1), (x2, y2) = linie
    if not all(math.isfinite(w) for w in (x1, y1, x2, y2)):
        raise ValueError("Die Punkte der Trennlinie sind ungültig.")
    dx, dy = x2 - x1, y2 - y1
    laenge = (dx * dx + dy * dy) ** 0.5
    if laenge < 0.5:
        raise ValueError("Die beiden Punkte der Trennlinie liegen zu dicht beieinander.")
    weit = 5000.0 / laenge
    try:
        schnitt = LineString([(x1 - dx * weit, y1 - dy * weit),
                              (x2 + dx * weit, y2 + dy * weit)])
        geometrien = [als_shapely(stueck) for stueck in stuecke]
        mitte = Point((x1 + x2) / 2, (y1 + y2) / 2)
        ziel = next((i for i, g in enumerate(geometrien) if g.contains(mitte)), None)
        ergebnis: list[list[Polygon]] = []
        getroffen = False
        for i, (stueck, geometrie) in enumerate(zip(stuecke, geometrien, strict=True)):
            if ziel is not None and i != ziel:
                ergebnis.append(stueck)
                continue
            neue = [g for g in split(geometrie, schnitt).geoms if g.area > 0]
            grosse = [g for g in neue if g.area >= 1.0]
            if len(grosse) < 2:
                ergebnis.append(stueck)
                continue
            getroffen = True
            for klein in (g for g in neue if g.area < 1.0):
                naehe = [g.buffer(0.01).intersection(klein).area for g in grosse]
                nachbar = naehe.index(max(naehe))
                grosse[nachbar] = unary_union([grosse[nachbar], klein])
            # was auf derselben Seite der Linie liegt, bleibt ein Stück
            seiten: dict[bool, list[BaseGeometry]] = {}
            for g in grosse:
                p = g.representative_point()
                seiten.setdefault((p.x - x1) * dy - (p.y - y1) * dx > 0, []).append(g)
            ergebnis += [aus_shapely(unary_union(gs)) for gs in seiten.values()]
    except ShapelyError:
        raise ValueError("Die Punkte der Trennlinie sind ungültig.") from None
    if not getroffen:
        raise ValueError("Die Trennlinie trifft die Fläche nicht.")
    return ergebnis

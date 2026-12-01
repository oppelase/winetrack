"""Kernlogik: erkennt aus einer GPS-Spur die Einsätze je Schlag.

Die Funktion :func:`erkenne_einsaetze` ist rein rechnend (keine Datenbank,
keine Dateien) und damit vollständig testbar.

Ablauf:
1. Jeder Punkt wird dem Schlag zugeordnet, in dem er liegt, sonst dem
   nächstgelegenen innerhalb des Puffers (Vorgewende, Weg am Feldrand).
2. Eine Trägheit verhindert Flattern an der Grenze zweier eigener Schläge:
   Gewechselt wird erst, wenn der andere Schlag ``wechsel_s`` lang besser passt.
3. Zusammenhängende Abschnitte desselben Schlags werden über kurze
   Unterbrechungen hinweg zu einem Einsatz zusammengefasst.
4. Zu kurze Einsätze (Vorbeifahrt) werden verworfen.
5. Je Einsatz werden Pausen (Logger aus), Standzeit, Fahrer und Anbaugerät
   bestimmt und Auffälligkeiten markiert.

Fahrzeiten zwischen den Einsätzen werden keinem Schlag zugeordnet, sondern mit
:func:`erkenne_fahrten` getrennt ausgewiesen.
"""

from __future__ import annotations

import math
from collections import Counter
from dataclasses import dataclass, field

from .geo import Polygon, bbox

RTK_FIX, RTK_FLOAT = 4, 5


@dataclass(frozen=True)
class Parameter:
    """Stellschrauben der Auswertung (Zeiten in Sekunden, Längen in Metern)."""

    puffer_m: float = 8.0          # Rand um den Schlag, der noch dazuzählt
    min_dauer_s: float = 120.0     # kürzere Aufenthalte sind kein Einsatz
    luecke_max_s: float = 300.0    # so lange darf man die Fläche kurz verlassen
    pause_max_s: float = 3600.0    # so lange darf der Logger aus sein (Pause)
    log_luecke_s: float = 30.0     # ab hier gilt ein Zeitsprung als "Logger aus"
    wechsel_s: float = 20.0        # Trägheit beim Wechsel zwischen Schlägen
    stand_v_ms: float = 0.3        # darunter gilt der Schlepper als stehend
    stand_min_s: float = 60.0      # erst ab hier zählt Stillstand als Standzeit
    grenz_m: float = 1.5           # Abstand, unter dem zwei Schläge "gleich gut" passen
    grenz_anteil: float = 0.5      # Anteil solcher Punkte für den Hinweis "grenzfall"
    ungenau_anteil: float = 0.3    # Anteil Punkte ohne RTK für "gps_ungenau"
    beacon_anteil: float = 0.2     # Mindestanteil, damit ein Beacon zugeordnet wird
    kombi_anteil: float = 0.5      # Mindestanteil für ein zweites Anbaugerät (Kombination)
    fahrt_min_s: float = 30.0      # kürzere Bewegungen außerhalb der Schläge sind keine Fahrt


@dataclass
class Punkt:
    t: float                       # Unix-Zeit in Sekunden (UTC)
    e: float                       # Ostwert UTM32
    n: float                       # Nordwert UTM32
    q: int = 0                     # NMEA-Qualität (4 = RTK fix, 5 = RTK float)
    v: float | None = None         # Geschwindigkeit in m/s, falls geloggt
    beacons: tuple[str, ...] = ()


@dataclass
class Schlag:
    id: int
    kennung: str
    name: str
    polygone: list[Polygon]
    _bbox: tuple[float, float, float, float] = field(init=False, repr=False)

    def __post_init__(self) -> None:
        self._bbox = bbox(self.polygone)

    def abstand(self, x: float, y: float, grenze: float) -> float | None:
        """Abstand zur Fläche oder ``None``, wenn weiter weg als ``grenze``."""
        x0, y0, x1, y1 = self._bbox
        if x < x0 - grenze or x > x1 + grenze or y < y0 - grenze or y > y1 + grenze:
            return None
        d = min(p.abstand(x, y) for p in self.polygone)
        return d if d <= grenze else None


@dataclass
class Einsatz:
    schlag_id: int
    start: float
    ende: float
    brutto_s: float       # Ende minus Start
    pause_s: float        # Logger aus (Zündung aus) innerhalb des Einsatzes
    stand_s: float        # Stillstand bei laufendem Logger
    netto_s: float        # brutto - pause - stand
    fahrer: str | None
    geraet: str | None
    hinweise: list[str]
    n_punkte: int
    arbeitsgang: str = ""  # aus dem Anbaugerät abgeleitet, wird vom Server ergänzt


GERAETE_TRENNER = " + "  # mehrere Anbaugeräte gleichzeitig, z. B. "Laubschneider + Mulcher"


@dataclass
class _Gruppe:
    schlag_id: int
    a: int  # Index des ersten Punktes
    b: int  # Index des letzten Punktes
    im_schlag_s: float = 0.0  # Zeit auf dem Schlag selbst, ohne kurzes Verlassen dazwischen


def erkenne_einsaetze(
    punkte: list[Punkt],
    schlaege: list[Schlag],
    parameter: Parameter | None = None,
    beacon_namen: dict[str, tuple[str, str]] | None = None,
) -> list[Einsatz]:
    """Wertet eine Spur aus.

    ``beacon_namen`` ordnet einer Beacon-Adresse ``(typ, name)`` zu, wobei
    ``typ`` entweder ``"fahrer"`` oder ``"geraet"`` ist.
    """
    p = parameter or Parameter()
    punkte = _bereinige(punkte)
    if len(punkte) < 2 or not schlaege:
        return []
    kandidaten = [_kandidaten(pt, schlaege, p.puffer_m) for pt in punkte]
    zuordnung = _ordne_zu(punkte, kandidaten, p)
    v = _geschwindigkeiten(punkte)
    gruppen = _bilde_gruppen(punkte, zuordnung, p)
    gruppen.sort(key=lambda g: g.a)

    return [_kennzahlen(g, punkte, kandidaten, v, p, beacon_namen or {}) for g in gruppen]


@dataclass
class Fahrt:
    """Bewegung außerhalb der Einsätze (Hof, Wege, Wechsel zwischen Schlägen).

    Fahrten gehören zu keinem Schlag. Beginn und Ende sind die erste bzw. letzte
    Bewegung; Stillstand am Anfang und Ende (z. B. Warmlaufen im Hof) zählt nicht.
    """

    start: float
    ende: float
    fahrzeit_s: float     # Zeit in Bewegung
    stand_s: float        # Stillstand zwischen Beginn und Ende
    strecke_m: float
    fahrer: str | None
    geraet: str | None


def erkenne_fahrten(
    punkte: list[Punkt],
    einsaetze: list[Einsatz],
    parameter: Parameter | None = None,
    beacon_namen: dict[str, tuple[str, str]] | None = None,
) -> list[Fahrt]:
    """Fasst alle Bewegungen außerhalb der Einsätze zu Fahrten zusammen.

    Eine Fahrt endet am Beginn eines Einsatzes, an seinem Ende beginnt die
    nächste; ausgeschalteter Logger trennt ebenfalls zwei Fahrten.
    """
    p = parameter or Parameter()
    punkte = _bereinige(punkte)
    if len(punkte) < 2:
        return []
    v = _geschwindigkeiten(punkte)
    bereiche = sorted((e.start, e.ende) for e in einsaetze)

    def ausserhalb(t: float) -> bool:
        return not any(a <= t <= b for a, b in bereiche)

    fahrten: list[Fahrt] = []
    abschnitt: list[int] = []  # Indizes i der Intervalle (i, i + 1) des laufenden Abschnitts

    def abschliessen() -> None:
        bewegt = [i for i in abschnitt if v[i + 1] >= p.stand_v_ms]
        if bewegt:
            erste, letzte = bewegt[0], bewegt[-1]
            fahrzeit = sum(punkte[i + 1].t - punkte[i].t for i in bewegt)
            if fahrzeit >= p.fahrt_min_s:
                innen = [i for i in abschnitt if erste <= i <= letzte]
                zaehler: Counter[str] = Counter()
                for i in innen:
                    zaehler.update(set(punkte[i + 1].beacons))
                start, ende = punkte[erste].t, punkte[letzte + 1].t
                fahrten.append(Fahrt(
                    start=start, ende=ende, fahrzeit_s=fahrzeit,
                    stand_s=(ende - start) - fahrzeit,
                    strecke_m=sum(math.hypot(punkte[i + 1].e - punkte[i].e,
                                             punkte[i + 1].n - punkte[i].n) for i in innen),
                    fahrer=_haeufigster(zaehler, beacon_namen or {}, "fahrer", len(innen), p),
                    geraet=_haeufigster(zaehler, beacon_namen or {}, "geraet", len(innen), p),
                ))
        abschnitt.clear()

    for i in range(len(punkte) - 1):
        dt = punkte[i + 1].t - punkte[i].t
        if dt <= p.log_luecke_s and ausserhalb((punkte[i].t + punkte[i + 1].t) / 2):
            abschnitt.append(i)
        else:
            abschliessen()
    abschliessen()
    return fahrten


def _bereinige(punkte: list[Punkt]) -> list[Punkt]:
    """Sortiert nach Zeit und entfernt doppelte Zeitstempel."""
    sortiert = sorted(punkte, key=lambda pt: pt.t)
    ergebnis: list[Punkt] = []
    for pt in sortiert:
        if not (math.isfinite(pt.t) and math.isfinite(pt.e) and math.isfinite(pt.n)):
            continue
        if ergebnis and pt.t <= ergebnis[-1].t:
            continue
        ergebnis.append(pt)
    return ergebnis


def _kandidaten(pt: Punkt, schlaege: list[Schlag], puffer: float) -> list[tuple[float, int]]:
    """Alle Schläge in Reichweite als (Abstand, Schlag-ID), bester zuerst."""
    treffer = []
    for s in schlaege:
        d = s.abstand(pt.e, pt.n, puffer)
        if d is not None:
            treffer.append((d, s.id))
    treffer.sort()
    return treffer


def _ordne_zu(
    punkte: list[Punkt], kandidaten: list[list[tuple[float, int]]], p: Parameter
) -> list[int | None]:
    zuordnung: list[int | None] = [None] * len(punkte)
    aktuell: int | None = None
    serie_label: int | None = None
    serie_start = 0
    serie_aktiv = False
    for i, kand in enumerate(kandidaten):
        roh = kand[0][1] if kand else None
        if i > 0 and punkte[i].t - punkte[i - 1].t > p.log_luecke_s:
            aktuell, serie_aktiv = None, False  # nach einer Lücke neu ansetzen
        if roh == aktuell:
            zuordnung[i] = aktuell
            serie_aktiv = False
            continue
        if not serie_aktiv or serie_label != roh:
            serie_label, serie_start, serie_aktiv = roh, i, True
        noch_in_reichweite = aktuell is not None and any(sid == aktuell for _, sid in kand)
        if noch_in_reichweite and punkte[i].t - punkte[serie_start].t < p.wechsel_s:
            zuordnung[i] = aktuell
            continue
        for j in range(serie_start, i + 1):  # rückwirkend ab Beginn der Serie wechseln
            zuordnung[j] = roh
        aktuell, serie_aktiv = roh, False
    return zuordnung


def _geschwindigkeiten(punkte: list[Punkt]) -> list[float]:
    """Geschwindigkeit je Punkt; bevorzugt geloggt, sonst aus dem Weg berechnet."""
    v = [0.0] * len(punkte)
    for i in range(1, len(punkte)):
        pt = punkte[i]
        if pt.v is not None and math.isfinite(pt.v):
            v[i] = max(0.0, pt.v)
            continue
        dt = pt.t - punkte[i - 1].t
        v[i] = math.hypot(pt.e - punkte[i - 1].e, pt.n - punkte[i - 1].n) / dt if dt > 0 else 0.0
    v[0] = v[1] if len(v) > 1 else 0.0
    return v


def _zeiten_zwischen(punkte: list[Punkt], i: int, j: int, p: Parameter) -> tuple[float, float]:
    """Geloggte und nicht geloggte Zeit zwischen den Punkten i und j."""
    geloggt = ungeloggt = 0.0
    for k in range(i, j):
        dt = punkte[k + 1].t - punkte[k].t
        if dt > p.log_luecke_s:
            ungeloggt += dt
        else:
            geloggt += dt
    return geloggt, ungeloggt


def _bilde_gruppen(
    punkte: list[Punkt], zuordnung: list[int | None], p: Parameter
) -> list[_Gruppe]:
    # Läufe gleicher Zuordnung; lange Logger-Pausen trennen einen Lauf.
    laeufe: list[_Gruppe] = []
    start = 0
    for i in range(1, len(punkte) + 1):
        ende = i == len(punkte)
        if not ende:
            gleich = zuordnung[i] == zuordnung[start]
            lange_pause = punkte[i].t - punkte[i - 1].t > p.pause_max_s
            if gleich and not lange_pause:
                continue
        schlag_id = zuordnung[start]
        if schlag_id is not None:
            laeufe.append(_Gruppe(schlag_id, start, i - 1))
        start = i

    # Ob ein Aufenthalt ein Einsatz ist, entscheidet die Zeit auf dem Schlag selbst, nicht
    # die Spanne vom ersten bis zum letzten Punkt. Sonst würden zwei kurze Überfahrten über
    # die Ecke eines Nachbarschlags (Weg zum Nachfüllen und zurück) samt der Standzeit
    # dazwischen zu einem Einsatz auf dem Nachbarn und zerteilten den eigentlichen Einsatz.
    gruppen: list[_Gruppe] = []
    for lauf in laeufe:
        dauer = punkte[lauf.b].t - punkte[lauf.a].t
        ziel = None
        for g in sorted(gruppen, key=lambda g: g.b, reverse=True):
            if g.schlag_id == lauf.schlag_id:
                geloggt, ungeloggt = _zeiten_zwischen(punkte, g.b, lauf.a, p)
                if geloggt <= p.luecke_max_s and ungeloggt <= p.pause_max_s:
                    ziel = g
                break
            if g.im_schlag_s >= p.min_dauer_s:
                break  # dazwischen lag ein echter Einsatz auf einem anderen Schlag
        if ziel is None:
            gruppen.append(_Gruppe(lauf.schlag_id, lauf.a, lauf.b, dauer))
        else:
            ziel.b = lauf.b
            ziel.im_schlag_s += dauer
    return [g for g in gruppen if g.im_schlag_s >= p.min_dauer_s]


def _kennzahlen(
    g: _Gruppe,
    punkte: list[Punkt],
    kandidaten: list[list[tuple[float, int]]],
    v: list[float],
    p: Parameter,
    beacon_namen: dict[str, tuple[str, str]],
) -> Einsatz:
    start, ende = punkte[g.a].t, punkte[g.b].t
    pause = stand = serie = 0.0
    for i in range(g.a, g.b):
        dt = punkte[i + 1].t - punkte[i].t
        if dt > p.log_luecke_s:
            pause += dt
            steht = False
        else:
            steht = v[i + 1] < p.stand_v_ms
        if steht:
            serie += dt
        else:
            if serie >= p.stand_min_s:
                stand += serie
            serie = 0.0
    if serie >= p.stand_min_s:
        stand += serie

    n = g.b - g.a + 1
    grenznah = ungenau = 0
    zaehler: Counter[str] = Counter()
    for i in range(g.a, g.b + 1):
        kand = kandidaten[i]
        if len(kand) >= 2 and kand[1][0] - kand[0][0] < p.grenz_m:
            grenznah += 1
        if punkte[i].q not in (RTK_FIX, RTK_FLOAT):
            ungenau += 1
        zaehler.update(set(punkte[i].beacons))

    fahrer = _haeufigster(zaehler, beacon_namen, "fahrer", n, p)
    geraet = _geraete(zaehler, beacon_namen, n, p)
    typen = {typ for typ, _ in beacon_namen.values()}
    hinweise = []
    if grenznah / n > p.grenz_anteil:
        hinweise.append("grenzfall")
    if ungenau / n > p.ungenau_anteil:
        hinweise.append("gps_ungenau")
    if pause > 0:
        hinweise.append("mit_pause")
    # Nur melden, wenn überhaupt Beacons dieser Art eingetragen sind: Dann deutet ein
    # fehlendes Gerät auf eine leere Batterie oder einen vergessenen Beacon hin.
    if "geraet" in typen and geraet is None:
        hinweise.append("ohne_geraet")
    if "fahrer" in typen and fahrer is None:
        hinweise.append("ohne_fahrer")

    brutto = ende - start
    return Einsatz(
        schlag_id=g.schlag_id,
        start=start,
        ende=ende,
        brutto_s=brutto,
        pause_s=pause,
        stand_s=stand,
        netto_s=max(0.0, brutto - pause - stand),
        fahrer=fahrer,
        geraet=geraet,
        hinweise=hinweise,
        n_punkte=n,
    )


def kennzahlen_im_zeitraum(
    punkte: list[Punkt],
    start: float,
    ende: float,
    parameter: Parameter | None = None,
    beacon_namen: dict[str, tuple[str, str]] | None = None,
) -> Einsatz | None:
    """Pause, Standzeit, Fahrer und Gerät für einen von Hand festgelegten Zeitraum.

    Liefert ``None``, wenn im Zeitraum keine Aufzeichnung vorliegt (z. B. Handarbeit).
    """
    p = parameter or Parameter()
    punkte = _bereinige(punkte)
    innen = [i for i, pt in enumerate(punkte) if start <= pt.t <= ende]
    if len(innen) < 2:
        return None
    v = _geschwindigkeiten(punkte)
    leer: list[list[tuple[float, int]]] = [[] for _ in punkte]
    e = _kennzahlen(_Gruppe(0, innen[0], innen[-1]), punkte, leer, v, p, beacon_namen or {})
    # Zeit vor dem ersten und nach dem letzten Punkt ist nicht aufgezeichnet: als Pause werten
    rand = (punkte[innen[0]].t - start) + (ende - punkte[innen[-1]].t)
    e.pause_s += rand if rand > p.log_luecke_s else 0.0
    e.start, e.ende, e.brutto_s = start, ende, ende - start
    e.netto_s = max(0.0, e.brutto_s - e.pause_s - e.stand_s)
    return e


def _geraete(
    zaehler: Counter[str], beacon_namen: dict[str, tuple[str, str]], n: int, p: Parameter
) -> str | None:
    """Das häufigste Anbaugerät, dazu weitere, die mehr als die halbe Zeit dabei waren."""
    je_name: Counter[str] = Counter()
    for adresse, anzahl in zaehler.items():
        eintrag = beacon_namen.get(adresse.lower())
        if eintrag and eintrag[0] == "geraet":
            je_name[eintrag[1]] += anzahl
    rang = sorted(je_name.items(), key=lambda kv: (-kv[1], kv[0]))
    if not rang or rang[0][1] / n < p.beacon_anteil:
        return None
    namen = [rang[0][0]] + [name for name, anzahl in rang[1:] if anzahl / n >= p.kombi_anteil]
    return GERAETE_TRENNER.join(namen)


def _haeufigster(
    zaehler: Counter[str],
    beacon_namen: dict[str, tuple[str, str]],
    typ: str,
    n: int,
    p: Parameter,
) -> str | None:
    je_name: Counter[str] = Counter()
    for adresse, anzahl in zaehler.items():
        eintrag = beacon_namen.get(adresse.lower())
        if eintrag and eintrag[0] == typ:
            je_name[eintrag[1]] += anzahl
    if not je_name:
        return None
    name, anzahl = max(je_name.items(), key=lambda kv: (kv[1], kv[0]))
    return name if anzahl / n >= p.beacon_anteil else None

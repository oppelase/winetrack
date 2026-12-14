"""Arbeitszeit je Rebfläche: verteilt die Arbeitszeit der Einsätze auf die Rebflächen.

Die Einsätze bleiben, wie die Auswertung sie je Schlag gebildet hat; ihre Zeiten ändern
sich hier nie. Zusätzlich wird bestimmt, welcher Anteil der Arbeitszeit auf welche
Rebfläche fällt. In Frage kommen nur Rebflächen, die im Schlag des Einsatzes liegen:

- **Fahrspur** (``gps``): Jede Position des Einsatzes zählt für die Rebfläche, in der sie
  liegt (mit drei Metern Spielraum am Rand). Zeit außerhalb, etwa beim Wenden, wird den
  befahrenen Rebflächen anteilig zugeschlagen.
- **Fahrspur, Flurstück nicht geteilt** (``ungeteilt``): Tragen mehrere Rebflächen
  denselben Umriss, weil das Flurstück noch nicht geteilt ist, lässt die Fahrspur sie nicht
  unterscheiden. Die Zeit im Flurstück wird dann nach der Nettofläche aufgeteilt.
- **Gewählt** (``gewaehlt``): Bei einem Einsatz von Hand lässt sich die Rebfläche angeben.
- **Geschätzt** (``geschaetzt``): Gibt es keine Fahrspur (Handarbeit, gelöschte
  Rohpositionen), wird nach der Fläche verteilt, mit der die Rebflächen im Schlag liegen;
  unbestockte Flächen bleiben dabei außen vor, wenn es bestockte gibt.

Das Ergebnis wird gespeichert, damit nicht bei jedem Aufruf neu gerechnet wird, und neu
berechnet, sobald sich die Umrisse der Rebflächen oder die Positionen des Einsatzes ändern
(neue Kartei, Teilung, nachgelieferte Daten). Für festgeschriebene Tage bleibt eine
gespeicherte Verteilung stehen; beim Festschreiben wird sie für alle Tage bis dahin
berechnet. Sind die Rohpositionen schon gelöscht, bleibt die Verteilung aus der Fahrspur.
"""

from __future__ import annotations

import hashlib
import logging
from dataclasses import dataclass
from datetime import datetime

import numpy as np
import shapely
from shapely.errors import ShapelyError
from shapely.geometry.base import BaseGeometry

from .auswertung import Punkt
from .db import HANDARBEIT, Datenbank
from .dienste import FEST_BIS, Einstellungen
from .flurstuecke import als_shapely, gestalt

log = logging.getLogger(__name__)

RAND_M = 3.0          # so weit neben einer Rebfläche zählt eine Position noch zu ihr
MAX_SCHRITT_S = 10.0  # längere Lücken zwischen zwei Positionen zählen nicht als Arbeit
MAX_PUNKTE = 50_000   # mehr Positionen je Einsatz werden vor dem Rechnen zusammengefasst
SPLITTER = 0.01       # kleinere Anteile (Streifen am Rand) gehen in den übrigen auf
OHNE = 0              # Kennung für "keiner Rebfläche zuzuordnen"
RECHENWEG = "2"       # erhöhen, wenn sich die Rechnung ändert: dann wird neu verteilt

Spur = tuple[np.ndarray, np.ndarray, np.ndarray]   # Zeit, Ostwert, Nordwert
Teil = tuple[int, float, str]                      # Rebfläche, Anteil, Art


@dataclass(frozen=True)
class Gruppe:
    """Rebflächen mit demselben Umriss: ein Teilstück oder, solange ein Flurstück nicht
    geteilt ist, alle seine Positionen. ``mitglieder`` nennt je Rebfläche ihren Anteil an
    der Gruppe (nach Nettofläche, zusammen 1)."""

    geometrie: BaseGeometry
    mitglieder: tuple[tuple[int, float], ...]
    bestockt: bool


def kandidaten(flaechen: list[dict]) -> list[Gruppe]:
    """Die Rebflächen der Kartei, die einen Umriss haben, fertig zum Rechnen."""
    gesammelt: dict[tuple, list[dict]] = {}
    for r in flaechen:
        if not r["in_kartei"] or not gestalt(r):
            continue
        eigen = ("teil", r["id"]) if r["geometrie"] else (
            "flurstueck", r["gemarkung_nr"], r["flur"], r["zaehler"], r["nenner"])
        gesammelt.setdefault(eigen, []).append(r)
    gruppen = []
    for glieder in gesammelt.values():
        bestockte = [r for r in glieder if r["sorte"]]
        zaehlen = bestockte or glieder   # unbestockte Positionen bekommen nur allein Zeit
        gesamt = sum(r["netto_m2"] or 0.0 for r in zaehlen)
        anteile = tuple(
            (int(r["id"]), (r["netto_m2"] or 0.0) / gesamt if gesamt > 0 else 1 / len(zaehlen))
            for r in zaehlen)
        gruppen.append(Gruppe(als_shapely(gestalt(glieder[0])), anteile, bool(bestockte)))
    return gruppen


def stand_der_umrisse(flaechen: list[dict]) -> str:
    """Kennung der Umrisse: ändert sich, sobald eine Rebfläche dazukommt, wegfällt, anders
    geteilt wird oder Sorte und Nettofläche wechselt."""
    h = hashlib.sha256(RECHENWEG.encode())
    for r in sorted(flaechen, key=lambda r: r["id"]):
        if r["in_kartei"]:
            h.update(f"{r['id']}|{r['sorte'] or ''}|{r['netto_m2']}|"
                     f"{r['geometrie'] or r.get('flurstueck_geometrie') or ''}\n".encode())
    return h.hexdigest()[:16]


def spur_aus(punkte: list[Punkt]) -> Spur:
    return (np.array([p.t for p in punkte], dtype=float),
            np.array([p.e for p in punkte], dtype=float),
            np.array([p.n for p in punkte], dtype=float))


def verteile_punkte(spur: Spur, gruppen: list[Gruppe]) -> dict[int, float]:
    """Anteile der Zeit je Gruppe (Stelle in ``gruppen``) aus der Fahrspur, zusammen 1.

    Zeit außerhalb aller Gruppen (Wenden, Vorgewende) verteilt sich anteilig auf die
    befahrenen. Leer, wenn die Fahrspur keine Gruppe trifft.
    """
    zeiten, xs, ys = spur
    if not len(zeiten) or not gruppen:
        return {}
    gewicht = np.ones(len(zeiten))
    if len(zeiten) > 1:
        gewicht[:-1] = np.clip(np.diff(zeiten), 0.0, MAX_SCHRITT_S)
        gewicht[-1] = float(np.median(gewicht[:-1])) if len(zeiten) > 2 else 1.0
    if gewicht.sum() <= 0:
        gewicht = np.ones(len(zeiten))
    if len(zeiten) > MAX_PUNKTE:
        # sehr dichte Aufzeichnung: benachbarte Positionen zusammenfassen, die Zeit bleibt
        anfaenge = np.arange(0, len(zeiten), -(-len(zeiten) // MAX_PUNKTE))
        gewicht, xs, ys = np.add.reduceat(gewicht, anfaenge), xs[anfaenge], ys[anfaenge]
    abstand = np.full(len(xs), np.inf)
    zugeordnet = np.full(len(xs), -1)
    for stelle, gruppe in enumerate(gruppen):
        x0, y0, x1, y1 = gruppe.geometrie.bounds
        nahe = np.flatnonzero((xs >= x0 - RAND_M) & (xs <= x1 + RAND_M)
                              & (ys >= y0 - RAND_M) & (ys <= y1 + RAND_M))
        if not len(nahe):
            continue
        # innerhalb ist der Abstand 0; bei Gleichstand bleibt die frühere Gruppe
        entfernt = shapely.distance(gruppe.geometrie, shapely.points(xs[nahe], ys[nahe]))
        besser = (entfernt <= RAND_M) & (entfernt < abstand[nahe])
        abstand[nahe[besser]] = entfernt[besser]
        zugeordnet[nahe[besser]] = stelle
    summen = {stelle: float(gewicht[zugeordnet == stelle].sum()) for stelle in range(len(gruppen))}
    gesamt = sum(summen.values())
    return {stelle: zeit / gesamt for stelle, zeit in summen.items() if zeit > 0}


def gruppen_im_schlag(schlag: BaseGeometry | None, gruppen: list[Gruppe]
                      ) -> list[tuple[Gruppe, float]]:
    """Die Gruppen, die im Schlag liegen, mit ihrer Fläche im Schlag (m²)."""
    if schlag is None or schlag.is_empty:
        return []
    treffer = []
    for gruppe in gruppen:
        b, s = gruppe.geometrie.bounds, schlag.bounds
        if b[2] < s[0] or b[0] > s[2] or b[3] < s[1] or b[1] > s[3]:
            continue
        flaeche = schlag.intersection(gruppe.geometrie).area
        if flaeche >= 1.0 and flaeche >= 0.01 * gruppe.geometrie.area:
            treffer.append((gruppe, flaeche))
    return treffer


def verteile_nach_flaeche(treffer: list[tuple[Gruppe, float]]) -> dict[int, float]:
    """Ohne Fahrspur: nach der Fläche im Schlag (Stelle in ``treffer``). Unbestockte Flächen
    zählen nur, wenn es im Schlag keine bestockten gibt."""
    bestockt = any(gruppe.bestockt for gruppe, _ in treffer)
    flaechen = {stelle: flaeche for stelle, (gruppe, flaeche) in enumerate(treffer)
                if gruppe.bestockt or not bestockt}
    gesamt = sum(flaechen.values())
    return {stelle: f / gesamt for stelle, f in flaechen.items()} if gesamt > 0 else {}


def auf_rebflaechen(anteile: dict[int, float], gruppen: list[Gruppe], art: str) -> list[Teil]:
    """Macht aus Anteilen je Gruppe Anteile je Rebfläche (zusammen 1)."""
    if not anteile:
        return [(OHNE, 1.0, art)]
    wichtig = {s: a for s, a in anteile.items() if a >= SPLITTER} or anteile
    gesamt = sum(wichtig.values())
    teile = []
    for stelle, anteil in sorted(wichtig.items()):
        mitglieder = gruppen[stelle].mitglieder
        eigene_art = "ungeteilt" if art == "gps" and len(mitglieder) > 1 else art
        teile += [(nummer, anteil / gesamt * gewicht, eigene_art)
                  for nummer, gewicht in mitglieder if gewicht > 0]
    return sorted(teile)


def liegt_im_schlag(db: Datenbank, rebflaeche: dict, schlag_id: int) -> bool | None:
    """Ob die Rebfläche (wenigstens teilweise) in diesem Schlag liegt; ``None``: unbekannt,
    weil ein Umriss fehlt."""
    polygone, schlag = gestalt(rebflaeche), db.schlag_polygone(schlag_id)
    if not polygone or not schlag:
        return None
    eigene = als_shapely(polygone)
    return eigene.intersection(als_shapely(schlag)).area >= 0.01 * eigene.area


def haupt_schlaege(db: Datenbank, flaechen: list[dict], jahr: int) -> dict[int, int]:
    """Je Rebfläche der Schlag des Antragsjahres, in dem sie überwiegend liegt."""
    antragsjahr = db.antragsjahr_fuer(jahr)
    if antragsjahr is None:
        return {}
    schlaege = [(s.id, als_shapely(s.polygone)) for s in db.lade_schlaege(antragsjahr)]
    ergebnis = {}
    for r in flaechen:
        polygone = gestalt(r)
        if not polygone:
            continue
        eigene = als_shapely(polygone)
        bester, flaeche = None, 0.0
        for nummer, schlag in schlaege:
            b, s = eigene.bounds, schlag.bounds
            if b[2] < s[0] or b[0] > s[2] or b[3] < s[1] or b[1] > s[3]:
                continue
            gemeinsam = eigene.intersection(schlag).area
            if gemeinsam > flaeche:
                bester, flaeche = nummer, gemeinsam
        if bester is not None:
            ergebnis[int(r["id"])] = bester
    return ergebnis


def haupt_schlag(db: Datenbank, rebflaeche: dict, jahr: int) -> int | None:
    return haupt_schlaege(db, [rebflaeche], jahr).get(int(rebflaeche["id"]))


def zeiten_je_rebflaeche(db: Datenbank, cfg: Einstellungen, von: str | None, bis: str | None
                         ) -> dict:
    """Verteilt die Arbeitszeit der Einsätze eines Zeitraums auf die Rebflächen.

    Liefert je Einsatz die Teile ``{"rebflaeche_id", "sekunden", "art"}`` und die
    Rebflächen selbst. Neu Berechnetes wird gespeichert.
    """
    flaechen = db.liste_rebflaechen()
    einsaetze = db.lade_einsaetze(von, bis)
    if not einsaetze:
        return {"einsaetze": [], "rebflaechen": flaechen}
    stand = stand_der_umrisse(flaechen)
    alle = kandidaten(flaechen)
    bekannt = {int(r["id"]) for r in flaechen}
    fest = db.merker(FEST_BIS) or ""
    starts = [e["start"] for e in einsaetze]
    gespeichert = db.verteilungen(min(starts), max(starts))
    je_schlag: dict[int, tuple[list[Gruppe], list[Teil]]] = {}

    def im_schlag(schlag_id: int) -> tuple[list[Gruppe], list[Teil]]:
        """Die Gruppen im Schlag und die Schätzung nach Fläche, je Schlag nur einmal."""
        if schlag_id not in je_schlag:
            polygone = db.schlag_polygone(schlag_id)
            treffer = gruppen_im_schlag(als_shapely(polygone) if polygone else None, alle)
            gruppen = [gruppe for gruppe, _ in treffer]
            je_schlag[schlag_id] = gruppen, auf_rebflaechen(
                verteile_nach_flaeche(treffer), gruppen, "geschaetzt")
        return je_schlag[schlag_id]

    def berechne(e: dict, zeilen: list[dict]) -> list[Teil]:
        gruppen, schaetzung = im_schlag(e["schlag_id"])
        if not gruppen or e["device"] == HANDARBEIT:
            return schaetzung
        spur = db.lade_spur(e["device"], e["start"], e["ende"] + 0.001)
        if len(spur[0]):
            return auf_rebflaechen(verteile_punkte(spur, gruppen), gruppen, "gps")
        if zeilen and zeilen[0]["art"] != "geschaetzt":
            # die Rohpositionen sind schon gelöscht: Die früher aus der Fahrspur berechnete
            # Verteilung ist genauer als jede Schätzung und bleibt
            return [(int(z["rebflaeche_id"]), z["anteil"], z["art"]) for z in zeilen]
        return schaetzung

    neu: dict[tuple[str, float, float, int], tuple[int, list[Teil]]] = {}
    vorhanden = set()
    for e in einsaetze:
        arbeit = max(0.0, e["brutto_s"] - e["pause_s"])
        e["tag_text"] = datetime.fromtimestamp(e["start"], cfg.tz).strftime("%d.%m.%Y")
        schluessel = (e["device"], e["start"], e["ende"], int(e["schlag_id"]))
        vorhanden.add(schluessel)
        zeilen = gespeichert.get(schluessel, [])
        if e.get("rebflaeche_id") and int(e["rebflaeche_id"]) in bekannt:
            teile: list[Teil] = [(int(e["rebflaeche_id"]), 1.0, "gewaehlt")]
        elif zeilen and (e["tag"] <= fest or (
                zeilen[0]["stand"] == stand and zeilen[0]["n_punkte"] == e["n_punkte"])):
            teile = [(int(z["rebflaeche_id"]), z["anteil"], z["art"]) for z in zeilen]
        else:
            try:
                teile = berechne(e, zeilen)
            except ShapelyError:  # ein kranker Umriss soll nicht die ganze Seite sperren
                log.exception("Verteilung auf Rebflächen misslungen (%s, %s)",
                              e["device"], e["tag"])
                teile = [(OHNE, 1.0, "geschaetzt")]
            else:
                neu[schluessel] = (int(e["n_punkte"] or 0), teile)
        e["teile"] = [{"rebflaeche_id": nummer, "sekunden": arbeit * anteil, "art": art}
                      for nummer, anteil, art in teile]
        e["arbeit_s"] = arbeit
    verwaist = [schluessel for schluessel in gespeichert if schluessel not in vorhanden]
    if neu or verwaist:
        db.speichere_verteilungen(neu, stand, verwaist)
    return {"einsaetze": einsaetze, "rebflaechen": flaechen}

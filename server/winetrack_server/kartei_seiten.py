"""Rebflächen (Schlagkartei): die Weinbaukartei, Flurstücke auf der Karte, Pachtverträge.

- ``/kartei``: alle Rebflächen mit Sorte, Pflanzjahr und Fläche, Karte, Summen je Sorte.
  Der Chef liest hier die Weinbaukartei (PDF) ein; die Umrisse der Flurstücke holt der
  Server danach im Hintergrund aus dem Kataster. ``/kartei.csv`` für Excel.
- ``/kartei/flaeche``: eine Rebfläche mit den eigenen Angaben (Klon, Unterlage, ...).
- ``/kartei/teilen``: ein Flurstück mit mehreren Sorten auf der Karte teilen.
- ``/pacht``: Pachtverträge mit Verpächter, Laufzeit und Vertrag als PDF. Nur für den Chef;
  auch die Besitzform (Eigentum oder Pacht) sieht nur er. Was nicht für das Büro bestimmt
  ist, wird für das Büro gar nicht erst zusammengestellt.

Die Schläge aus dem Flächenantrag bleiben, wie sie sind. Die Pflanzenschutz-Aufzeichnung
und die Auswertung der Einsätze laufen weiter je Schlag.
"""

from __future__ import annotations

import csv
import io
import json
import logging
import math
import re
import threading
import time
from collections.abc import Awaitable, Callable
from datetime import date, datetime, timedelta
from urllib.parse import quote

from starlette.concurrency import run_in_threadpool
from starlette.datastructures import UploadFile
from starlette.requests import Request
from starlette.responses import JSONResponse, RedirectResponse, Response
from starlette.routing import Route

from . import __version__
from .db import Datenbank
from .dienste import Einstellungen
from .flurstuecke import (
    QUELLENANGABE,
    Benannt,
    FlurstueckFehler,
    Schluessel,
    anteile,
    bereite_vor,
    flaeche_m2,
    gestalt,
    lade_flurstueck,
    polygone_aus_text,
    teile,
)
from .geo import Polygon
from .kartei import BESITZFORMEN, MAX_PDF, KarteiFehler, flurstueck_text, lies_pdf
from .rebzeiten import zeiten_je_rebflaeche
from .shapefile_io import ShapefileFehler
from .zugang import VORLAGEN, Zugang, datum_de, stunden

MAX_VERTRAG = 15 * 1024 * 1024
PACHT_VORWARNUNG_TAGE = 183
UMSTELLUNG_MONATE = 36   # Dauerkulturen: so lange dauert die Umstellung auf Bio
MAX_FLURSTUECKE_JE_LAUF = 2000   # so viele Flurstücke holt ein Lauf höchstens vom Kataster
FARBEN = ("#7a8a50", "#b5651d", "#4f7cac", "#9b2c2c", "#8e6bbf", "#2f6b3a", "#c79a2b", "#3b8f8c",
          "#a14a76", "#6b513d", "#5b6c8f", "#88a04b", "#c2552d", "#40607a")
GRAU = ("#d9d4c5", "#b9b29a", "#a59d84", "#c9c2ad", "#8f876f", "#e4dfd0", "#9d957c", "#bfb8a2")
UNBESTOCKT = "#cfcabb"
_KLARTEXT = {"sorte": "Sorte", "netto_m2": "Nettorebfläche", "kataster_m2": "Katasterfläche",
             "besitzform": "Besitzform", "pflanzjahr": "Pflanzjahr", "pflanzdatum": "Pflanzdatum",
             "rodungsdatum": "Rodungsdatum", "pflanzrecht_bis": "Pflanzrecht",
             "ohne_pflanzrecht": "Pflanzrecht", "ort": "Lage", "los_nr": "Los-Nr.",
             "sorte_schluessel": "Sortenschlüssel"}
log = logging.getLogger("winetrack.kartei")
# PDF-Dateien auswerten kostet Speicher: immer nur eine zur selben Zeit
_PDF_SPERRE = threading.Lock()


class EingabeFehler(ValueError):
    """Eingabe bei den Rebflächen nicht möglich; der Text ist für den Anwender."""


def schluessel_von(z: dict) -> Schluessel:
    return (int(z["gemarkung_nr"]), int(z["flur"]), int(z["zaehler"]), int(z["nenner"]))


def ar(m2: float | None) -> str:
    """Fläche in Ar mit Komma, wie in der Kartei üblich."""
    return "" if m2 is None else f"{m2 / 100:.2f}".replace(".", ",")


def hektar(m2: float) -> str:
    return f"{m2 / 10000:.4f}".replace(".", ",")


def meter(wert: float | None) -> str:
    return "" if wert is None else f"{wert:g}".replace(".", ",")


def _sicher(text: object) -> str:
    """Verhindert, dass Excel einen Zellinhalt als Formel ausführt."""
    text = "" if text is None else str(text)
    return "'" + text if text[:1] in ("=", "+", "-", "@", "\t", "\r") else text


def ganzzahl(text: str | None) -> int | None:
    """Eine Nummer aus der Adresszeile; Unsinn und Überlängen ergeben nichts."""
    return int(text) if text and text.isascii() and text.isdigit() and len(text) <= 9 else None


def bio_stand(bio: object, umstellung_seit: str | None, heute: date) -> dict:
    """Ob eine Rebfläche konventionell, in Umstellung oder Bio ist.

    Mit Datum gilt die Fläche bis drei Jahre nach Beginn der Umstellung als "in Umstellung"
    (Dauerkulturen), danach als Bio. Ohne Datum ist eine markierte Fläche einfach Bio.
    Das ist eine Merkhilfe; maßgeblich ist die Bescheinigung der Kontrollstelle.
    """
    if not bio:
        return {"art": "", "text": "", "bio_ab": ""}
    try:
        seit = date.fromisoformat(umstellung_seit or "")
    except ValueError:
        return {"art": "bio", "text": "Bio", "bio_ab": ""}
    monat = seit.month - 1 + UMSTELLUNG_MONATE
    jahr, monat = seit.year + monat // 12, monat % 12 + 1
    try:
        ab = date(jahr, monat, seit.day)
    except ValueError:  # 29. Februar und Monatsenden
        ab = date(jahr, monat, 28)
    if heute < ab:
        return {"art": "umstellung", "bio_ab": ab.isoformat(),
                "text": f"in Umstellung seit {datum_de(seit)}, Bio ab "
                        f"{datum_de(ab)}"}
    return {"art": "bio", "text": f"Bio (Umstellung begonnen {datum_de(seit)})",
            "bio_ab": ab.isoformat()}


def sorten_farben(flaechen: list[dict]) -> dict[str, str]:
    sorten = sorted({f["sorte"] for f in flaechen if f["sorte"]}, key=str.casefold)
    return {s: FARBEN[i % len(FARBEN)] for i, s in enumerate(sorten)}


def karte(objekte: list[dict], hintergrund: list[list[Polygon]] | None = None,
          rand: float = 15.0) -> dict | None:
    """Rechnet Flächen in eine SVG-Zeichnung um (Meter, Norden oben).

    ``objekte``: Einträge mit ``polygone`` und beliebigen weiteren Angaben (Farbe, Titel,
    Verweis, Beschriftung), die unverändert durchgereicht werden.
    """
    ecken = [p for o in objekte for poly in o["polygone"] for p in poly.aussen]
    if not ecken or not all(math.isfinite(w) for p in ecken for w in p):
        return None
    x0, x1 = min(p[0] for p in ecken) - rand, max(p[0] for p in ecken) + rand
    y0, y1 = min(p[1] for p in ecken) - rand, max(p[1] for p in ecken) + rand

    def pfad(polygone: list[Polygon]) -> str:
        return " ".join(
            "M" + " L".join(f"{e - x0:.2f},{y1 - n:.2f}" for e, n in ring) + " Z"
            for poly in polygone for ring in (poly.aussen, *poly.loecher))

    flaechen = []
    for o in objekte:
        if not o["polygone"]:
            continue
        aussen = max(o["polygone"], key=lambda p: p.flaeche()).aussen
        flaechen.append({
            **{k: v for k, v in o.items() if k != "polygone"}, "pfad": pfad(o["polygone"]),
            "x": round(sum(p[0] for p in aussen) / len(aussen) - x0, 1),
            "y": round(y1 - sum(p[1] for p in aussen) / len(aussen), 1)})
    umrisse = []
    for polygone in hintergrund or []:
        xs = [p[0] for poly in polygone for p in poly.aussen]
        ys = [p[1] for poly in polygone for p in poly.aussen]
        if xs and max(xs) >= x0 and min(xs) <= x1 and max(ys) >= y0 and min(ys) <= y1:
            umrisse.append(pfad(polygone))
    breite, hoehe = x1 - x0, y1 - y0
    return {"breite": round(breite, 1), "hoehe": round(hoehe, 1), "flaechen": flaechen,
            "umrisse": umrisse, "x0": x0, "y1": y1,
            "schrift": round(max(breite, hoehe) / 70, 2)}


class FlurstueckLader:
    """Holt die Umrisse der Flurstücke im Hintergrund aus dem Kataster, eines nach dem anderen.

    Ein Lauf versucht jedes Flurstück höchstens einmal und sieht danach nach, ob inzwischen
    neue dazugekommen sind (zweites Einlesen während des Ladens). Ist das Kataster nicht
    erreichbar, bricht er nach wenigen Versuchen ab, statt stundenlang zu warten. Kein
    Fehler beendet den Lauf stillschweigend: Er wird beim Flurstück vermerkt.
    """

    def __init__(self, db: Datenbank, cfg: Einstellungen) -> None:
        self._db, self._cfg = db, cfg
        self._sperre = threading.Lock()
        self.laeuft = False

    def starte(self) -> bool:
        with self._sperre:
            if self.laeuft:
                return False
            self.laeuft = True
        threading.Thread(target=self._arbeite, daemon=True).start()
        return True

    def _arbeite(self) -> None:
        versucht: set[Schluessel] = set()
        netzfehler = 0
        try:
            while len(versucht) < MAX_FLURSTUECKE_JE_LAUF and netzfehler < 3:
                offen = [s for s in self._db.flurstuecke_ohne_umriss() if s not in versucht]
                if not offen:
                    break
                for schluessel in offen[:MAX_FLURSTUECKE_JE_LAUF - len(versucht)]:
                    versucht.add(schluessel)
                    try:
                        daten = lade_flurstueck(schluessel, self._cfg.flurstueck_quelle)
                        self._db.speichere_flurstueck(schluessel, daten)
                        netzfehler = 0
                    except FlurstueckFehler as exc:
                        self._db.speichere_flurstueck(schluessel, None, str(exc))
                        netzfehler = netzfehler + 1 if "nicht erreichbar" in str(exc) else 0
                    except Exception:  # noqa: BLE001 - der Lauf soll nie still enden
                        log.exception("Flurstück %s ließ sich nicht laden", schluessel)
                        self._db.speichere_flurstueck(schluessel, None, "Fehler beim Laden")
                    if netzfehler >= 3:
                        # das Kataster ist weg: die übrigen ebenso kennzeichnen und aufhören
                        for rest in offen:
                            if rest not in versucht:
                                self._db.speichere_flurstueck(
                                    rest, None, "Kataster zurzeit nicht erreichbar, später "
                                    "noch einmal versuchen")
                        break
                    time.sleep(0.05)  # das Kataster nicht mit Anfragen überrennen
        except Exception:  # noqa: BLE001
            log.exception("Laden der Flurstücke abgebrochen")
        finally:
            self.laeuft = False


def pacht_hinweise(db: Datenbank, heute: date) -> list[dict]:
    """Verträge, die abgelaufen sind oder in den nächsten Monaten enden."""
    grenze = (heute + timedelta(days=PACHT_VORWARNUNG_TAGE)).isoformat()
    hinweise = []
    for v in db.liste_pachtvertraege():
        if v["ende"] and v["ende"] <= grenze:
            hinweise.append({**v, "abgelaufen": v["ende"] < heute.isoformat()})
    return hinweise


async def lies_upload(datei: UploadFile, grenze: int) -> bytes:
    """Liest eine hochgeladene Datei in Stücken und bricht ab, sobald sie zu groß ist."""
    teile, groesse = [], 0
    while stueck := await datei.read(65536):
        groesse += len(stueck)
        if groesse > grenze:
            raise EingabeFehler(
                f"Die Datei ist zu groß (höchstens {grenze // (1024 * 1024)} MB). Tipp: beim "
                "Scannen Graustufen und 150 dpi wählen.")
        teile.append(stueck)
    return b"".join(teile)


def kartei_routen(db: Datenbank, cfg: Einstellungen, zugang: Zugang,
                  importiere_schlaege: Callable[[Request], Awaitable[dict]]) -> list[Route]:
    """``importiere_schlaege`` liest das Shapefile des Flächenantrags aus dem Formular."""
    lader = FlurstueckLader(db, cfg)

    def heute() -> date:
        return datetime.now(cfg.tz).date()

    def seite(request: Request, vorlage: str, werte: dict, status: int = 200) -> Response:
        werte.setdefault("seite", "kartei")
        werte.update(version=__version__, betriebsart=cfg.betriebsart, stunden=stunden,
                     ar=ar, hektar=hektar, meter=meter, besitzformen=BESITZFORMEN,
                     quellenangabe=QUELLENANGABE, fs=flurstueck_text)
        antwort = VORLAGEN.TemplateResponse(request, vorlage, werte, status_code=status)
        ich = zugang.benutzer(request)
        if ich is not None and ich.chef:
            # Seiten mit Pachtdaten sollen über "Zurück" nicht wieder erscheinen
            antwort.headers["Cache-Control"] = "no-store"
        return antwort

    def fehlerseite(request: Request, text: str, status: int = 404,
                    zurueck: str = "/kartei") -> Response:
        """Eine verständliche Seite statt einer nackten Fehlermeldung."""
        return seite(request, "kartei_fehler.html", {"fehler": text, "zurueck": zurueck}, status)

    def schlaege() -> list[tuple[str, list[Polygon]]]:
        jahr = db.antragsjahr_fuer(heute().year)
        return [(f"{s.kennung} {s.name}".strip(), s.polygone)
                for s in (db.lade_schlaege(jahr) if jahr is not None else [])]

    def fuer(flaechen: list[dict], ich_chef: bool) -> list[dict]:
        """Was das Büro nicht sehen soll, verlässt die Datenbank-Schicht nicht."""
        if not ich_chef:
            for r in flaechen:
                r.pop("besitzform", None)
        return flaechen

    def lies_flurstueck(q) -> Schluessel:
        werte = [ganzzahl(q.get(k)) for k in "gfzn"]
        if any(w is None for w in werte):
            raise EingabeFehler("Das Flurstück wurde nicht gefunden.")
        return (werte[0], werte[1], werte[2], werte[3])  # type: ignore[return-value]

    def teilen_adresse(flurstueck: Schluessel) -> str:
        return "/kartei/teilen?" + "&".join(f"{k}={v}" for k, v in zip("gfzn", flurstueck,
                                                                        strict=True))

    def vertraege_je_flurstueck() -> dict[Schluessel, list[dict]]:
        je: dict[Schluessel, list[dict]] = {}
        for v in db.liste_pachtvertraege():
            for s in v["flurstuecke"]:
                je.setdefault(s, []).append(v)
        return je

    # ------------------------------------------------------------ Übersicht

    def zusammenstellung(ich_chef: bool) -> dict:
        """Alle Rebflächen mit Farbe, Schlag und Hinweisen; Grundlage für Seite und CSV."""
        flaechen = fuer(db.liste_rebflaechen(), ich_chef)
        farben = sorten_farben(flaechen)
        alle_schlaege = schlaege()
        schlag_flaechen: list[Benannt] = bereite_vor(alle_schlaege)
        aktive: dict[Schluessel, list[dict]] = {}
        for r in flaechen:
            if r["in_kartei"]:
                aktive.setdefault(schluessel_von(r), []).append(r)
        pacht = vertraege_je_flurstueck() if ich_chef else {}
        for r in flaechen:
            s = schluessel_von(r)
            polygone = gestalt(r)
            r["polygone"] = polygone
            r["flurstueck"] = flurstueck_text(r["zaehler"], r["nenner"])
            r["umriss"] = bool(polygone)
            r["geteilt"] = r["geometrie"] is not None
            r["mehrere"] = len(aktive.get(s, [])) > 1
            r["erste"] = bool(aktive.get(s)) and aktive[s][0]["id"] == r["id"]
            r["zu_teilen"] = bool(r["in_kartei"] and r["mehrere"] and not r["geteilt"]
                                  and polygone)
            r["teilen"] = teilen_adresse(s)
            r["schlag"] = ", ".join(
                name + ("" if anteil > 0.9 else f" ({anteil * 100:.0f} %)")
                for name, anteil in anteile(polygone, schlag_flaechen)) if polygone else ""
            r["farbe"] = farben.get(r["sorte"], UNBESTOCKT)
            r["bio_stand"] = bio_stand(r["bio"], r["umstellung_seit"], heute())
            if ich_chef:
                r["vertraege"] = pacht.get(s, [])
        return {"flaechen": flaechen, "schlaege": alle_schlaege, "farben": farben}

    def uebersicht_werte(ich_chef: bool) -> dict:
        daten = zusammenstellung(ich_chef)
        flaechen = daten["flaechen"]
        objekte: dict[int, list[dict]] = {}
        for r in flaechen:
            # ein ungeteiltes Flurstück mit mehreren Rebflächen nur einmal zeichnen
            if not r["polygone"] or not r["in_kartei"] or (
                    r["mehrere"] and not r["geteilt"] and not r["erste"]):
                continue
            gemischt = r["mehrere"] and not r["geteilt"]
            objekte.setdefault(r["gemarkung_nr"], []).append({
                "polygone": r["polygone"], "farbe": None if gemischt else r["farbe"],
                "titel": f"{r['flurstueck']} {r['ort']}: " + (
                    "mehrere Rebflächen, noch zu teilen" if gemischt
                    else r["sorte"] or "unbestockt"),
                "verweis": r["teilen"] if gemischt and ich_chef
                else f"/kartei/flaeche?id={r['id']}",
                "text": r["flurstueck"], "sorte": "" if gemischt else r["sorte"]})
        karten = []
        for nummer, liste in sorted(objekte.items()):
            zeichnung = karte(liste, [p for _, p in daten["schlaege"]], rand=40.0)
            if zeichnung:
                name = next((r["gemarkung"] or r["ort"].split()[0] for r in flaechen
                             if r["gemarkung_nr"] == nummer), str(nummer))
                sorten = sorted({o["sorte"] for o in liste if o["sorte"]}, key=str.casefold)
                karten.append({"name": name, "nummer": nummer, **zeichnung,
                               "legende": [(s, daten["farben"][s]) for s in sorten]})
        bestockt = [r for r in flaechen if r["in_kartei"] and r["sorte"]]
        sorten_summe: dict[str, dict] = {}
        for r in bestockt:
            s = sorten_summe.setdefault(r["sorte"], {"sorte": r["sorte"], "m2": 0, "anzahl": 0,
                                                     "farbe": r["farbe"]})
            s["m2"] += r["netto_m2"]
            s["anzahl"] += 1
        for r in flaechen:
            del r["polygone"]
        werte = {
            "flaechen": flaechen, "karten": karten,
            "sorten": sorted(sorten_summe.values(), key=lambda s: -s["m2"]),
            "bestockt_m2": sum(r["netto_m2"] for r in bestockt),
            "netto_m2": sum(r["netto_m2"] for r in flaechen if r["in_kartei"]),
            "bio_m2": sum(r["netto_m2"] for r in bestockt if r["bio_stand"]["art"] == "bio"),
            "umstellung_m2": sum(r["netto_m2"] for r in bestockt
                                 if r["bio_stand"]["art"] == "umstellung"),
            "jahr": max((r["kartei_jahr"] or 0 for r in flaechen), default=0) or None,
            "stand": db.flurstueck_stand(), "laedt": lader.laeuft,
            "zu_teilen": sum(1 for r in flaechen if r["zu_teilen"] and r["erste"]),
        }
        if ich_chef:
            werte["pacht_hinweise"] = pacht_hinweise(db, heute())
            werte["pacht_m2"] = sum(r["netto_m2"] for r in bestockt if r["besitzform"] == 2)
        return werte

    def lies_kartei(inhalt: bytes | None, nur_vorschau: bool, bestaetigt: bool) -> dict:
        if not inhalt:
            raise KarteiFehler("Bitte die Weinbaukartei als PDF-Datei auswählen.")
        with _PDF_SPERRE:
            kartei = lies_pdf(inhalt)
        zeilen = [f.als_dict() for f in kartei.flaechen]
        ergebnis = db.uebernimm_kartei(zeilen, kartei.jahr, nur_vorschau=True)
        vorhanden = ergebnis["unveraendert"] + len(ergebnis["geaendert"]) + len(
            ergebnis["entfallen"])
        warnungen = []
        if kartei.summe_stimmt is False:
            warnungen.append(
                f"Die gelesene bestockte Fläche ({hektar(kartei.bestockt_m2)} ha) weicht von "
                f"der im Anschreiben genannten ab ({hektar(kartei.summe_genannt_m2 or 0)} ha). "
                "Vermutlich wurde eine Zeile nicht erkannt; bitte die Zahl der Rebflächen mit "
                "der Meldung vergleichen.")
        if vorhanden and len(ergebnis["entfallen"]) > max(2, vorhanden * 0.3):
            warnungen.append(
                f"{len(ergebnis['entfallen'])} von {vorhanden} bisherigen Rebflächen stehen in "
                "dieser Datei nicht mehr. Ist es die vollständige Kartei des Betriebs?")
        if warnungen and not nur_vorschau and not bestaetigt:
            raise KarteiFehler(
                " ".join(warnungen) + " Es wurde nichts übernommen. Stimmt die Datei trotzdem, "
                "beim Einlesen den Haken „trotz Warnung übernehmen“ setzen.")
        if not nur_vorschau:
            ergebnis = db.uebernimm_kartei(zeilen, kartei.jahr)
        for e in ergebnis["geaendert"]:
            e["klartext"] = ", ".join(dict.fromkeys(_KLARTEXT.get(k, k) for k in e["felder"]))
        ergebnis.update(jahr=kartei.jahr, zeilen=len(kartei.flaechen),
                        bestockt_m2=kartei.bestockt_m2, summe_stimmt=kartei.summe_stimmt,
                        warnungen=warnungen)
        return ergebnis

    @zugang.schutz(chef_aendert=True)
    async def uebersicht(request: Request) -> Response:
        ich = zugang.benutzer(request)
        assert ich is not None
        if request.method == "POST":  # der Knopf "Noch einmal versuchen" für die Umrisse
            lader.starte()
            return RedirectResponse("/kartei", status_code=303)
        werte = await run_in_threadpool(uebersicht_werte, ich.chef)
        werte.update(meldung=request.query_params.get("info"))
        return seite(request, "kartei.html", werte)

    # ---------------------------------------------------------- Stammdaten

    async def kartei_aus_formular(request: Request) -> tuple[dict, bool]:
        """Liest die hochgeladene Weinbaukartei; liefert das Ergebnis und ob es nur eine
        Vorschau war."""
        if int(request.headers.get("content-length") or 0) > MAX_PDF + 100_000:
            raise EingabeFehler("Die Datei ist zu groß (höchstens 20 MB).")
        async with request.form(max_files=1, max_fields=10) as f:
            datei = f.get("datei")
            inhalt = None if datei is None or isinstance(datei, str) \
                else await lies_upload(datei, MAX_PDF)
            nur_vorschau = str(f.get("vorschau") or "") == "ja"
            bestaetigt = str(f.get("bestaetigt") or "") == "ja"
        return await run_in_threadpool(lies_kartei, inhalt, nur_vorschau, bestaetigt), nur_vorschau

    @zugang.schutz(chef_aendert=True)
    async def stammdaten(request: Request) -> Response:
        """Was selten geändert wird und allem anderen zugrunde liegt: die Schläge aus dem
        Flächenantrag und die Weinbaukartei."""
        fehler = vorschau = meldung = None
        if request.method == "POST" and request.query_params.get("schlaege"):
            try:
                e = await importiere_schlaege(request)
            except (EingabeFehler, ShapefileFehler) as exc:
                fehler = str(exc)
            else:
                meldung = (
                    f"{'Vorschau' if e['vorschau'] else 'Import'}: {e['anzahl']} Schläge für "
                    f"{e['antragsjahr']}, Koordinatensystem {e['koordinatensystem']}, "
                    f"Kennung aus Feld {e['feld_kennung'] or '(Zeilennummer)'}, "
                    f"Name aus Feld {e['feld_name'] or '(wie Kennung)'}. "
                    f"Vorhandene Felder: {', '.join(e['felder'])}.")
        elif request.method == "POST":
            try:
                ergebnis, nur_vorschau = await kartei_aus_formular(request)
            except (KarteiFehler, EingabeFehler) as exc:
                fehler = str(exc)
            else:
                if nur_vorschau:
                    vorschau = ergebnis
                else:
                    lader.starte()
                    text = (f"Weinbaukartei {ergebnis['jahr'] or ''} eingelesen: "
                            f"{ergebnis['zeilen']} Rebflächen, davon {len(ergebnis['neu'])} neu, "
                            f"{len(ergebnis['geaendert'])} geändert, "
                            f"{len(ergebnis['entfallen'])} nicht mehr enthalten. Die Umrisse der "
                            "Flurstücke werden jetzt aus dem Kataster geladen.")
                    if ergebnis["teilung_entfaellt"]:
                        text += (" Die Teilung auf der Karte wurde aufgehoben bei Flurstück "
                                 + ", ".join(ergebnis["teilung_entfaellt"])
                                 + " (dort hat sich die Kartei geändert).")
                    return RedirectResponse("/kartei?info=" + quote(text), status_code=303)

        def werte() -> dict:
            flaechen = [r for r in db.liste_rebflaechen() if r["in_kartei"]]
            return {"seite": "stammdaten", "schlaege": db.liste_schlaege(),
                    "antragsjahr": heute().year, "rebflaechen_anzahl": len(flaechen),
                    "kartei_jahr": max((r["kartei_jahr"] or 0 for r in flaechen),
                                       default=0) or None,
                    "hektar": hektar,
                    "fehler": fehler, "vorschau": vorschau,
                    "meldung": meldung or request.query_params.get("info")}

        return seite(request, "stammdaten.html", await run_in_threadpool(werte),
                     400 if fehler else 200)

    @zugang.schutz()
    async def stand(request: Request) -> Response:
        return JSONResponse({**await run_in_threadpool(db.flurstueck_stand),
                             "laedt": lader.laeuft})

    @zugang.schutz()
    async def als_csv(request: Request) -> Response:
        ich = zugang.benutzer(request)
        assert ich is not None

        def erzeuge() -> str:
            flaechen = zusammenstellung(ich.chef)["flaechen"]
            puffer = io.StringIO()
            w = csv.writer(puffer, delimiter=";", lineterminator="\r\n")
            kopf = ["Gemarkung", "Flurstück", "Position", "Lage", "Name", "Sorte",
                    "Sortenschlüssel", "Pflanzjahr", "Nettorebfläche (a)", "Katasterfläche (a)",
                    "Schlag", "Klon", "Unterlage", "Zeilenbreite (m)", "Stockabstand (m)",
                    "Erziehungsart", "Bemerkung", "Rodungsdatum", "Pflanzrecht bis",
                    "in der Kartei", "Bio", "Umstellung seit", "Bio ab"]
            if ich.chef:
                kopf += ["Besitzform", "Verpächter", "Vertragsende"]
            w.writerow(kopf)
            for r in flaechen:
                zeile = [
                    _sicher(r["gemarkung"] or r["gemarkung_nr"]), _sicher(r["flurstueck"]),
                    r["position"], _sicher(r["ort"]), _sicher(r["name"]), _sicher(r["sorte"]),
                    r["sorte_schluessel"] or "", r["pflanzjahr"] or "", ar(r["netto_m2"]),
                    ar(r["kataster_m2"]), _sicher(r["schlag"]), _sicher(r["klon"]),
                    _sicher(r["unterlage"]), meter(r["zeilenbreite_m"]),
                    meter(r["stockabstand_m"]), _sicher(r["erziehung"]), _sicher(r["bemerkung"]),
                    datum_de(r["rodungsdatum"]), datum_de(r["pflanzrecht_bis"]),
                    "ja" if r["in_kartei"] else "nein",
                    {"bio": "ja", "umstellung": "in Umstellung"}.get(r["bio_stand"]["art"], "nein"),
                    datum_de(r["umstellung_seit"]) if r["bio"] else "",
                    datum_de(r["bio_stand"]["bio_ab"])]
                if ich.chef:
                    zeile += [BESITZFORMEN.get(r["besitzform"], ""),
                              _sicher(" / ".join(v["verpaechter"] for v in r["vertraege"])),
                              " / ".join(datum_de(v["ende"]) or "unbefristet"
                                         for v in r["vertraege"])]
                w.writerow(zeile)
            return puffer.getvalue()

        text = await run_in_threadpool(erzeuge)
        return Response(text.encode("utf-8-sig"), media_type="text/csv; charset=utf-8", headers={
            "Content-Disposition": 'attachment; filename="rebflaechen.csv"',
            "Cache-Control": "no-store"})

    # ------------------------------------------- Arbeitszeit je Rebfläche

    _ARTEN = {"gps": "Fahrspur", "ungeteilt": "Fahrspur, Flurstück nicht geteilt",
              "gewaehlt": "von Hand gewählt", "geschaetzt": "nach Fläche geschätzt"}
    MAX_TAGE = 1100   # längster Zeitraum einer Auswertung (drei Jahre)

    def lies_zeitraum(q) -> tuple[str, str]:
        """Von und Bis aus der Adresse; ohne Angabe das laufende Jahr bis heute."""
        tag = heute()
        von = date.fromisoformat(q.get("von") or f"{tag.year}-01-01")
        bis = date.fromisoformat(q.get("bis") or tag.isoformat())
        if bis < von:
            raise ValueError("Das Ende des Zeitraums liegt vor dem Beginn.")
        if (bis - von).days > MAX_TAGE:
            raise ValueError("Bitte höchstens drei Jahre auf einmal auswerten.")
        return von.isoformat(), bis.isoformat()

    def je_ha(sekunden: float, m2: float | None) -> float | None:
        return sekunden / 3600 / (m2 / 10000) if m2 else None

    def zeiten_werte(von: str, bis: str, nur_rebflaeche: int | None = None) -> dict:
        daten = zeiten_je_rebflaeche(db, cfg, von, bis)
        nach_id = {int(x["id"]): x for x in daten["rebflaechen"]}
        farben = sorten_farben(daten["rebflaechen"])
        sortenflaeche: dict[str, float] = {}
        for x in daten["rebflaechen"]:
            if x["in_kartei"]:
                name = x["sorte"] or "unbestockt"
                sortenflaeche[name] = sortenflaeche.get(name, 0.0) + (x["netto_m2"] or 0.0)
        je_flaeche: dict[tuple[int, str], dict] = {}
        je_sorte: dict[str, dict] = {}
        einzeln = []
        ohne_schlaege: set[str] = set()
        gesamt = ohne = geschaetzt = 0.0
        anzahl = 0
        for e in daten["einsaetze"]:
            gang = e["arbeitsgang"] or "ohne Angabe"
            schlag = f"{e['schlag_kennung']} {e['schlag_name']}".strip()
            gezaehlt = False
            for t in e["teile"]:
                if nur_rebflaeche is not None and t["rebflaeche_id"] != nur_rebflaeche:
                    continue
                gezaehlt = True
                unsicher = t["sekunden"] if t["art"] in ("geschaetzt", "ungeteilt") else 0.0
                gesamt += t["sekunden"]
                x = nach_id.get(t["rebflaeche_id"])
                if x is None:
                    ohne += t["sekunden"]
                    ohne_schlaege.add(schlag)
                else:
                    geschaetzt += unsicher
                    zeile = je_flaeche.setdefault((x["id"], gang), {
                        "id": x["id"], "flurstueck": flurstueck_text(x["zaehler"], x["nenner"]),
                        "position": x["position"], "ort": x["ort"], "name": x["name"],
                        "sorte": x["sorte"], "farbe": farben.get(x["sorte"], UNBESTOCKT),
                        "netto_m2": x["netto_m2"], "arbeitsgang": gang, "s": 0.0,
                        "geschaetzt_s": 0.0, "einsaetze": 0})
                    zeile["s"] += t["sekunden"]
                    zeile["geschaetzt_s"] += unsicher
                    zeile["einsaetze"] += 1
                    name = x["sorte"] or "unbestockt"
                    sorte = je_sorte.setdefault(name, {
                        "sorte": name, "farbe": farben.get(x["sorte"], UNBESTOCKT), "s": 0.0,
                        "geschaetzt_s": 0.0, "m2": sortenflaeche.get(name, 0.0), "gaenge": {}})
                    sorte["s"] += t["sekunden"]
                    sorte["geschaetzt_s"] += unsicher
                    teil = sorte["gaenge"].setdefault(gang, {
                        "arbeitsgang": gang, "s": 0.0, "geschaetzt_s": 0.0, "flaechen": {}})
                    teil["s"] += t["sekunden"]
                    teil["geschaetzt_s"] += unsicher
                    teil["flaechen"][x["id"]] = x["netto_m2"] or 0.0
                einzeln.append({
                    "datum": e["tag_text"], "tag": e["tag"], "device": e["device"],
                    "schlag": schlag, "arbeitsgang": gang, "fahrer": e["fahrer"] or "",
                    "s": t["sekunden"], "art": _ARTEN[t["art"]], "rebflaeche": x})
            anzahl += gezaehlt
        for zeile in je_flaeche.values():
            zeile["h_je_ha"] = je_ha(zeile["s"], zeile["netto_m2"])
        sorten = sorted(je_sorte.values(), key=lambda z: z["sorte"].casefold())
        for sorte in sorten:
            sorte["h_je_ha"] = je_ha(sorte["s"], sorte["m2"])
            sorte["gaenge"] = sorted(sorte["gaenge"].values(), key=lambda z: z["arbeitsgang"])
            for teil in sorte["gaenge"]:
                teil["m2"] = sum(teil.pop("flaechen").values())
                teil["h_je_ha"] = je_ha(teil["s"], teil["m2"])
        tag = heute()
        return {
            "von": von, "bis": bis, "gesamt_s": gesamt, "ohne_s": ohne, "geschaetzt_s": geschaetzt,
            "zugeordnet_s": gesamt - ohne, "ohne_schlaege": sorted(ohne_schlaege),
            "je_flaeche": sorted(je_flaeche.values(), key=lambda z: (
                nach_id[z["id"]]["gemarkung_nr"], nach_id[z["id"]]["zaehler"],
                nach_id[z["id"]]["nenner"], z["position"], z["arbeitsgang"])),
            "je_sorte": sorten, "einzeln": einzeln,
            "hat_rebflaechen": any(x["in_kartei"] for x in nach_id.values()),
            "einsaetze": anzahl,
            "schnell": [("dieses Jahr", f"{tag.year}-01-01", tag.isoformat()),
                        ("letztes Jahr", f"{tag.year - 1}-01-01", f"{tag.year - 1}-12-31")],
        }

    @zugang.schutz()
    async def zeiten(request: Request) -> Response:
        von, bis = lies_zeitraum(request.query_params)
        werte = await run_in_threadpool(zeiten_werte, von, bis)
        return seite(request, "kartei_zeiten.html", werte)

    @zugang.schutz()
    async def zeiten_csv(request: Request) -> Response:
        von, bis = lies_zeitraum(request.query_params)

        def erzeuge() -> str:
            puffer = io.StringIO()
            w = csv.writer(puffer, delimiter=";", lineterminator="\r\n")
            w.writerow(["Datum", "Schlepper", "Schlag", "Gemarkung", "Flur", "Flurstück",
                        "Position", "Lage", "Name", "Sorte", "Nettofläche (a)", "Arbeitsgang",
                        "Fahrer", "Arbeitszeit (h)", "Zuordnung"])
            for z in zeiten_werte(von, bis)["einzeln"]:
                x = z["rebflaeche"]
                w.writerow([
                    z["datum"], _sicher(z["device"]), _sicher(z["schlag"]),
                    *([_sicher(x["gemarkung"]), x["flur"] or "",
                       _sicher(flurstueck_text(x["zaehler"], x["nenner"])), x["position"],
                       _sicher(x["ort"]), _sicher(x["name"]), _sicher(x["sorte"] or "unbestockt"),
                       ar(x["netto_m2"])] if x else ["", "", "", "", "", "", "ohne Rebfläche", ""]),
                    _sicher(z["arbeitsgang"]), _sicher(z["fahrer"]),
                    f"{z['s'] / 3600:.2f}".replace(".", ","), z["art"]])
            return puffer.getvalue()

        text = await run_in_threadpool(erzeuge)
        return Response(text.encode("utf-8-sig"), media_type="text/csv; charset=utf-8", headers={
            "Content-Disposition": 'attachment; filename="arbeitszeit-rebflaechen.csv"',
            "Cache-Control": "no-store"})

    # ---------------------------------------------------------- Rebfläche

    def flaeche_werte(r: dict, ich_chef: bool, jahr: int) -> dict:
        alle = fuer(db.liste_rebflaechen(), ich_chef)
        nachbarn = [x for x in alle if schluessel_von(x) == schluessel_von(r)]
        farben = sorten_farben(alle)
        polygone = gestalt(r)
        alle_schlaege = schlaege()
        objekte = [{"polygone": gestalt(x), "farbe": farben.get(x["sorte"], UNBESTOCKT),
                    "titel": f"Rebfläche {x['position']}: {x['sorte'] or 'unbestockt'}",
                    "text": str(x["position"]), "hervor": x["id"] == r["id"]}
                   for x in nachbarn if x["in_kartei"] and (x["geometrie"] or x["id"] == r["id"])]
        r["flurstueck"] = flurstueck_text(r["zaehler"], r["nenner"])
        nummern = [x["id"] for x in alle]
        stelle = nummern.index(r["id"])

        def vorhandene(feld: str) -> list[str]:
            return sorted({x[feld] for x in alle if x[feld]}, key=str.casefold)

        werte = {
            "r": r, "positionen": [x for x in nachbarn if x["in_kartei"]],
            "karte": karte(objekte, [p for _, p in alle_schlaege], rand=25.0),
            "gemessen_m2": flaeche_m2(polygone) if polygone else None,
            "geteilt": r["geometrie"] is not None,
            "schlaege": anteile(polygone, bereite_vor(alle_schlaege)) if polygone else [],
            "davor": nummern[stelle - 1] if stelle > 0 else None,
            "danach": nummern[stelle + 1] if stelle + 1 < len(nummern) else None,
            "stelle": stelle + 1, "anzahl": len(nummern),
            "teilen": teilen_adresse(schluessel_von(r)),
            "bio_stand": bio_stand(r["bio"], r["umstellung_seit"], heute()),
            "zeiten": zeiten_werte(f"{jahr}-01-01", f"{jahr}-12-31", r["id"]),
            "jahr": jahr, "dieses_jahr": heute().year,
            "vorschlaege": {f: vorhandene(f) for f in ("klon", "unterlage", "erziehung")},
        }
        if ich_chef:
            werte["vertraege"] = [v for v in db.liste_pachtvertraege()
                                  if schluessel_von(r) in v["flurstuecke"]]
        return werte

    def _datum_feld(text: str, name: str) -> str:
        if not text:
            return ""
        try:
            return date.fromisoformat(text).isoformat()
        except ValueError:
            raise EingabeFehler(f"{name}: bitte ein Datum angeben.") from None

    def _zahl(text: str, name: str) -> float | None:
        text = text.strip().replace(",", ".")
        if not text:
            return None
        try:
            wert = float(text)
        except ValueError:
            wert = math.nan
        if not math.isfinite(wert) or not 0 < wert < 20:
            raise EingabeFehler(f"{name}: bitte in Metern angeben, z. B. 2,0 (nicht 200).")
        return wert

    @zugang.schutz(chef_aendert=True)
    async def flaeche(request: Request) -> Response:
        ich = zugang.benutzer(request)
        assert ich is not None
        nummer = ganzzahl(request.query_params.get("id"))
        r = await run_in_threadpool(db.rebflaeche, nummer) if nummer is not None else None
        if r is None:
            return fehlerseite(request, "Diese Rebfläche gibt es nicht (mehr).")
        if not ich.chef:
            r.pop("besitzform", None)
        fehler = None
        eingabe: dict[str, object] = {}
        if request.method == "POST":
            async with request.form(max_files=0, max_fields=20) as formular:
                f = {k: " ".join(str(v).split()) for k, v in formular.items()}
            try:
                werte: dict = {k: f.get(k, "")[:200]
                               for k in ("name", "klon", "unterlage", "erziehung")}
                werte["bemerkung"] = f.get("bemerkung", "")[:1000]
                werte["zeilenbreite_m"] = _zahl(f.get("zeilenbreite_m", ""), "Zeilenbreite")
                werte["stockabstand_m"] = _zahl(f.get("stockabstand_m", ""), "Stockabstand")
                werte["bio"] = int(f.get("bio") == "ja")
                werte["umstellung_seit"] = _datum_feld(f.get("umstellung_seit", ""),
                                                       "Umstellung begonnen am")
                if werte["umstellung_seit"] and not werte["bio"]:
                    raise EingabeFehler("Ein Umstellungsdatum gibt es nur bei einer Bio-Fläche: "
                                        "bitte den Haken bei „Bio“ setzen oder das Datum leeren.")
                await run_in_threadpool(db.aendere_rebflaeche, r["id"], werte)
                # die Bio-Angabe gilt meist für mehrere Flächen zugleich
                umfang = f.get("bio_fuer", "")
                if umfang in ("flurstueck", "alle"):
                    await run_in_threadpool(
                        db.setze_bio, bool(werte["bio"]), werte["umstellung_seit"],
                        schluessel_von(r) if umfang == "flurstueck" else None)
                ziel = ganzzahl(f.get("weiter")) or r["id"]
                return RedirectResponse(f"/kartei/flaeche?id={ziel}&info=" + quote(
                    "Gespeichert." if ziel == r["id"] else
                    f"Flurstück {flurstueck_text(r['zaehler'], r['nenner'])} gespeichert."),
                    status_code=303)
            except EingabeFehler as exc:
                fehler = str(exc)
                # das Getippte bleibt stehen, auch die Zahlen
                eingabe = {k: f.get(k, "") for k in ("name", "klon", "unterlage", "erziehung",
                                                     "bemerkung", "zeilenbreite_m",
                                                     "stockabstand_m", "umstellung_seit")}
                eingabe["bio"] = f.get("bio") == "ja"
        jahr = ganzzahl(request.query_params.get("jahr")) or heute().year
        if not 2000 <= jahr <= 2100:
            jahr = heute().year
        daten = await run_in_threadpool(flaeche_werte, r, ich.chef, jahr)
        e = {k: r[k] for k in ("name", "klon", "unterlage", "erziehung", "bemerkung", "bio",
                               "umstellung_seit")}
        e["zeilenbreite_m"], e["stockabstand_m"] = meter(r["zeilenbreite_m"]), meter(
            r["stockabstand_m"])
        e.update(eingabe)
        daten.update(fehler=fehler, meldung=request.query_params.get("info"), e=e)
        return seite(request, "kartei_flaeche.html", daten, 400 if fehler else 200)

    # ------------------------------------------------------------- Teilen
    #
    # Eine angefangene Teilung steht im Merker des Flurstücks: {"staende": [...],
    # "richtung": [dx, dy]}. ``staende`` sind die Zwischenstände nach jeder Linie (jeweils
    # eine Liste von Stücken), solange es noch weniger Stücke sind als Rebflächen. Ist die
    # Teilung fertig, stehen die Stücke bei den Rebflächen; die Zwischenstände bleiben,
    # damit sich die letzte Linie zurücknehmen lässt.

    def _lies_merker(flurstueck: Schluessel) -> dict:
        roh = db.merker(db.teilung_merker(flurstueck))
        try:
            daten = json.loads(roh) if roh else {}
        except ValueError:
            daten = {}
        if not isinstance(daten, dict):
            daten = {}
        return {"staende": [[[Polygon.aus_json(p) for p in s] for s in stand]
                            for stand in daten.get("staende", [])],
                "richtung": daten.get("richtung")}

    def _schreibe_merker(flurstueck: Schluessel, staende: list[list[list[Polygon]]],
                         richtung: list[float] | None) -> None:
        db.setze_merker(db.teilung_merker(flurstueck), json.dumps({
            "staende": [[[p.als_json() for p in s] for s in stand] for stand in staende],
            "richtung": richtung}))

    def teil_stand(flurstueck: Schluessel) -> dict:
        positionen = [r for r in db.liste_rebflaechen()
                      if schluessel_von(r) == flurstueck and r["in_kartei"]]
        if not positionen:
            raise EingabeFehler("Dieses Flurstück steht nicht in der Kartei.")
        ganz = polygone_aus_text(positionen[0].get("flurstueck_geometrie"))
        if not ganz:
            raise EingabeFehler("Für dieses Flurstück ist noch kein Umriss geladen. Teilen "
                                "geht erst, wenn der Umriss da ist.")
        merker = _lies_merker(flurstueck)
        fertig = all(p["geometrie"] for p in positionen)
        if fertig:
            stuecke = [polygone_aus_text(p["geometrie"]) for p in positionen]
            zuordnung = [p["position"] for p in positionen]
        else:
            stuecke = merker["staende"][-1] if merker["staende"] else [ganz]
            zuordnung = []
        return {"positionen": positionen, "ganz": ganz, "stuecke": stuecke,
                "zuordnung": zuordnung, "fertig": fertig, "staende": merker["staende"],
                "richtung": merker["richtung"]}

    def _weise_zu(flurstueck: Schluessel, stuecke: list[list[Polygon]],
                  positionen: list[int]) -> None:
        db.setze_teilflaechen(flurstueck, {
            pos: json.dumps([p.als_json() for p in stueck])
            for pos, stueck in zip(positionen, stuecke, strict=True)})

    def teile_flurstueck(flurstueck: Schluessel, f: dict[str, str]) -> str:
        zustand = teil_stand(flurstueck)
        positionen = zustand["positionen"]
        leer: dict[int, str | None] = {p["position"]: None for p in positionen}
        aktion = f.get("aktion", "")
        if aktion == "zuruecksetzen":
            db.setze_teilflaechen(flurstueck, leer)
            db.setze_merker(db.teilung_merker(flurstueck), None)
            return "Alle Linien sind verworfen."
        if aktion == "zurueck":
            if zustand["fertig"]:
                db.setze_teilflaechen(flurstueck, leer)
            elif zustand["staende"]:
                _schreibe_merker(flurstueck, zustand["staende"][:-1], zustand["richtung"])
            else:
                raise EingabeFehler("Es gibt keine Linie zum Zurücknehmen.")
            return "Die letzte Linie ist zurückgenommen."
        if len(positionen) < 2:
            raise EingabeFehler("Dieses Flurstück hat in der Kartei nur eine Rebfläche.")
        if aktion == "zuordnen":
            if not zustand["fertig"]:
                raise EingabeFehler("Bitte zuerst fertig teilen.")
            try:
                gewaehlt = [int(f[f"stueck{i}"]) for i in range(len(zustand["stuecke"]))]
            except (KeyError, ValueError):
                raise EingabeFehler("Bitte jedem Stück eine Rebfläche zuordnen.") from None
            if sorted(gewaehlt) != sorted(p["position"] for p in positionen):
                raise EingabeFehler("Jede Rebfläche muss genau einem Stück zugeordnet sein. "
                                    "Bitte keine doppelt wählen.")
            _weise_zu(flurstueck, zustand["stuecke"], gewaehlt)
            return "Die Zuordnung ist gespeichert."
        if aktion != "linie":
            raise EingabeFehler("Unbekannte Aktion.")
        if zustand["fertig"]:
            raise EingabeFehler("Das Flurstück ist schon geteilt. Für eine andere Teilung "
                                "zuerst die letzte Linie zurücknehmen.")
        try:
            linie = ((float(f["x1"]), float(f["y1"])), (float(f["x2"]), float(f["y2"])))
            stuecke = teile(zustand["stuecke"], linie)
        except KeyError:
            raise EingabeFehler("Bitte zwei Punkte auf der Karte anklicken.") from None
        except ValueError as exc:
            raise EingabeFehler(str(exc) if "Trennlinie" in str(exc)
                                else "Die Punkte der Trennlinie sind ungültig.") from None
        if len(stuecke) > len(positionen):
            raise EingabeFehler(
                f"Diese Linie ergäbe {len(stuecke)} Stücke, die Kartei führt hier aber nur "
                f"{len(positionen)} Rebflächen. Bitte die Linie anders ziehen.")
        (x1, y1), (x2, y2) = linie
        laenge = math.hypot(x2 - x1, y2 - y1)
        richtung = [(x2 - x1) / laenge, (y2 - y1) / laenge]
        if len(stuecke) < len(positionen):
            _schreibe_merker(flurstueck, [*zustand["staende"], stuecke], richtung)
            return (f"{len(stuecke)} von {len(positionen)} Stücken. Bitte die nächste "
                    "Trennlinie ziehen.")
        # fertig: das größte Stück zur größten Rebfläche der Kartei, und so weiter
        _schreibe_merker(flurstueck, zustand["staende"], richtung)
        nach_groesse = sorted(stuecke, key=flaeche_m2, reverse=True)
        reihenfolge = [p["position"] for p in sorted(positionen, key=lambda p: -p["netto_m2"])]
        _weise_zu(flurstueck, nach_groesse, reihenfolge)
        return ("Das Flurstück ist geteilt. Bitte prüfen: Die Stücke wurden nur nach ihrer "
                "Größe zugeordnet. Bei ähnlich großen Stücken stimmt das oft nicht; dann unten "
                "die Zuordnung ändern.")

    def teilen_werte(flurstueck: Schluessel) -> dict:
        zustand = teil_stand(flurstueck)
        alle = db.liste_rebflaechen()
        farben = sorten_farben(alle)
        positionen = zustand["positionen"]
        nach_position = {p["position"]: p for p in positionen}
        gemessen = flaeche_m2(zustand["ganz"])
        netto = sum(p["netto_m2"] for p in positionen) or 1
        for p in positionen:
            # die Kartei nennt die Nettorebfläche, gemessen wird das ganze Flurstück:
            # zum Vergleich zählt der Anteil
            p["anteil_m2"] = p["netto_m2"] / netto * gemessen
        objekte = []
        for i, stueck in enumerate(zustand["stuecke"]):
            p = nach_position.get(zustand["zuordnung"][i]) if zustand["zuordnung"] else None
            m2 = flaeche_m2(stueck)
            objekte.append({
                "polygone": stueck, "nummer": i, "m2": m2,
                "position": p["position"] if p else None,
                "farbe": farben.get(p["sorte"], UNBESTOCKT) if p else GRAU[i % len(GRAU)],
                "text": (f"{p['position']}: {p['sorte'] or 'unbestockt'}" if p
                         else f"Stück {i + 1}"),
                "abweichung": p is not None
                and abs(m2 - p["anteil_m2"]) > 0.1 * p["anteil_m2"],
                "ringe": [[list(x) for x in poly.aussen] for poly in stueck]})
        erste = positionen[0]
        offene = [r for r in alle if r["in_kartei"] and r["geometrie"] is None
                  and r.get("flurstueck_geometrie") and schluessel_von(r) != flurstueck]
        zaehlung: dict[Schluessel, int] = {}
        for r in offene:
            zaehlung[schluessel_von(r)] = zaehlung.get(schluessel_von(r), 0) + 1
        naechstes = next((s for s, n in sorted(zaehlung.items()) if n > 1), None)
        return {
            "positionen": positionen, "fertig": zustand["fertig"],
            "stuecke": objekte, "karte": karte(objekte, rand=20.0),
            "flurstueck": flurstueck_text(flurstueck[2], flurstueck[3]),
            "ort": erste["ort"], "adresse": teilen_adresse(flurstueck),
            "kataster_m2": erste["kataster_m2"], "gemessen_m2": gemessen,
            "linien": len(zustand["staende"]) + (1 if zustand["fertig"] else 0),
            "richtung": zustand["richtung"],
            "sollwerte": [{"text": f"{p['position']}: {p['sorte'] or 'unbestockt'}",
                           "m2": p["anteil_m2"]} for p in positionen],
            "naechstes": teilen_adresse(naechstes) if naechstes else None,
            "naechstes_text": flurstueck_text(naechstes[2], naechstes[3]) if naechstes else "",
        }

    @zugang.schutz(nur_chef=True)
    async def teilen(request: Request) -> Response:
        fehler = None
        try:
            flurstueck = lies_flurstueck(request.query_params)
            if request.method == "POST":
                async with request.form(max_files=0, max_fields=60) as formular:
                    f = {k: str(v) for k, v in formular.items()}
                try:
                    text = await run_in_threadpool(teile_flurstueck, flurstueck, f)
                    return RedirectResponse(
                        teilen_adresse(flurstueck) + "&info=" + quote(text), status_code=303)
                except EingabeFehler as exc:
                    fehler = str(exc)
            werte = await run_in_threadpool(teilen_werte, flurstueck)
        except EingabeFehler as exc:
            return fehlerseite(request, str(exc))
        werte.update(fehler=fehler, meldung=request.query_params.get("info"))
        return seite(request, "kartei_teilen.html", werte, 400 if fehler else 200)

    # -------------------------------------------------------------- Pacht

    def flurstueck_liste(ausser_vertrag: int | None = None) -> list[dict]:
        """Alle Flurstücke der Kartei für die Auswahl im Vertrag, Pachtflächen zuerst."""
        andere = {s: [v["verpaechter"] for v in vs if v["id"] != ausser_vertrag]
                  for s, vs in vertraege_je_flurstueck().items()}
        liste: dict[Schluessel, dict] = {}
        for r in db.liste_rebflaechen():
            s = schluessel_von(r)
            e = liste.setdefault(s, {
                "schluessel": s, "wert": "-".join(map(str, s)),
                "flurstueck": flurstueck_text(r["zaehler"], r["nenner"]), "ort": r["ort"],
                "kataster_m2": r["kataster_m2"], "besitzform": r["besitzform"], "sorten": [],
                "andere": andere.get(s, [])})
            if r["sorte"] and r["sorte"] not in e["sorten"]:
                e["sorten"].append(r["sorte"])
        return sorted(liste.values(), key=lambda e: (e["besitzform"] != 2, e["schluessel"]))

    def pacht_werte() -> dict:
        flurstuecke = {e["schluessel"]: e for e in flurstueck_liste()}
        vertraege = db.liste_pachtvertraege()
        tag, grenze = heute().isoformat(), (heute() + timedelta(
            days=PACHT_VORWARNUNG_TAGE)).isoformat()
        belegt = set()
        for v in vertraege:
            v["flaechen"] = [flurstuecke[s] for s in v["flurstuecke"] if s in flurstuecke]
            v["m2"] = sum(e["kataster_m2"] for e in v["flaechen"])
            v["zustand"] = ("abgelaufen" if v["ende"] and v["ende"] < tag else
                            "endet bald" if v["ende"] and v["ende"] <= grenze else "")
            belegt.update(v["flurstuecke"])
        gepachtet = [e for e in flurstuecke.values() if e["besitzform"] == 2]
        return {"vertraege": vertraege, "seite": "kartei", "gepachtet": len(gepachtet),
                "ohne_vertrag": [e for e in gepachtet if e["schluessel"] not in belegt]}

    @zugang.schutz(nur_chef=True)
    async def pacht(request: Request) -> Response:
        werte = await run_in_threadpool(pacht_werte)
        werte["meldung"] = request.query_params.get("info")
        return seite(request, "pacht.html", werte)

    def _datum(text: str, name: str) -> str:
        if not text:
            return ""
        try:
            return date.fromisoformat(text).isoformat()
        except ValueError:
            raise EingabeFehler(f"{name}: bitte ein Datum angeben.") from None

    @zugang.schutz(nur_chef=True)
    async def vertrag(request: Request) -> Response:
        q = request.query_params
        vertrag_id = ganzzahl(q.get("id"))
        if q.get("id") and vertrag_id is None:
            return fehlerseite(request, "Diesen Vertrag gibt es nicht (mehr).", zurueck="/pacht")
        v: dict | None = await run_in_threadpool(db.pachtvertrag, vertrag_id) \
            if vertrag_id else None
        if vertrag_id is not None and v is None:
            return fehlerseite(request, "Diesen Vertrag gibt es nicht (mehr).", zurueck="/pacht")
        zurueck = ganzzahl(q.get("zurueck"))  # die Rebfläche, von der man kam
        fehler = None
        gewaehlt: list[str] | None = None
        if request.method == "POST":
            if int(request.headers.get("content-length") or 0) > MAX_VERTRAG + 200_000:
                return fehlerseite(
                    request, "Die Datei ist zu groß (höchstens 15 MB). Tipp: beim Scannen "
                    "Graustufen und 150 dpi wählen. Bitte zurückgehen; das Getippte steht "
                    "dann noch im Formular.", 413, zurueck="/pacht")
            datei = None
            fehler_datei = None
            async with request.form(max_files=1, max_fields=3000) as formular:
                f = {k: " ".join(str(w).split()) for k, w in formular.items()
                     if isinstance(w, str) and k != "flurstueck"}
                gewaehlt = [str(w) for w in formular.getlist("flurstueck")]
                hochgeladen = formular.get("datei")
                if hochgeladen is not None and not isinstance(hochgeladen, str):
                    try:
                        inhalt = await lies_upload(hochgeladen, MAX_VERTRAG)
                    except EingabeFehler as exc:
                        fehler_datei = str(exc)
                    else:
                        if inhalt:
                            datei = (hochgeladen.filename or "vertrag.pdf", inhalt)

            def speichere() -> str:
                if f.get("aktion") == "loeschen":
                    if vertrag_id is None:
                        raise EingabeFehler("Der Vertrag wurde nicht gefunden.")
                    db.loesche_pachtvertrag(vertrag_id)
                    return "Der Vertrag ist gelöscht."
                if fehler_datei:
                    raise EingabeFehler(fehler_datei)
                if len(f.get("verpaechter", "")) < 2:
                    raise EingabeFehler("Bitte den Namen des Verpächters angeben.")
                werte = {k: f.get(k, "")[:300] for k in ("verpaechter", "anschrift", "telefon",
                                                         "email", "kuendigung", "pachtpreis")}
                werte["bemerkung"] = f.get("bemerkung", "")[:2000]
                werte["beginn"] = _datum(f.get("beginn", ""), "Beginn")
                werte["ende"] = _datum(f.get("ende", ""), "Ende")
                if werte["beginn"] and werte["ende"] and werte["ende"] < werte["beginn"]:
                    raise EingabeFehler("Das Ende liegt vor dem Beginn.")
                bekannt = {e["wert"]: e["schluessel"] for e in flurstueck_liste()}
                if any(w not in bekannt for w in gewaehlt or []):
                    raise EingabeFehler("Ein gewähltes Flurstück steht nicht in der Kartei.")
                neu = None
                if datei is not None:
                    name, inhalt = datei
                    if not inhalt.startswith(b"%PDF"):
                        raise EingabeFehler("Bitte den Vertrag als PDF-Datei hochladen.")
                    neu = (re.sub(r"[^\w .()-]", "_", name)[-120:] or "vertrag.pdf", inhalt)
                gespeichert = db.speichere_pachtvertrag(
                    vertrag_id, werte, [bekannt[w] for w in gewaehlt or []], neu)
                if f.get("datei_loeschen") == "ja" and neu is None:
                    db.loesche_pacht_datei(gespeichert)
                return "Der Vertrag ist gespeichert."

            try:
                text = await run_in_threadpool(speichere)
                ziel = f"/kartei/flaeche?id={zurueck}&info=" if zurueck else "/pacht?info="
                return RedirectResponse(ziel + quote(text), status_code=303)
            except ValueError as exc:
                fehler = str(exc)
                if datei is not None or fehler_datei:
                    fehler += " Bitte die PDF-Datei noch einmal auswählen."
                # das Getippte und die angekreuzten Flurstücke bleiben stehen
                v = {**(v or {}), **{k: w for k, w in f.items() if k != "aktion"}}

        def auswahl() -> dict:
            flurstuecke = flurstueck_liste(vertrag_id)
            if gewaehlt is not None:
                angekreuzt = set(gewaehlt)
            else:
                bisher = set(v["flurstuecke"]) if v and "flurstuecke" in v else set()
                angekreuzt = {e["wert"] for e in flurstuecke
                              if e["schluessel"] in bisher or e["wert"] == q.get("flurstueck")}
            vorlage = None
            wie = ganzzahl(q.get("wie"))
            if vertrag_id is None and wie is not None and request.method == "GET":
                vorlage = db.pachtvertrag(wie)
            return {"flurstuecke": flurstuecke, "gewaehlt": angekreuzt, "vorlage": vorlage,
                    "verpaechter_namen": sorted({x["verpaechter"]
                                                 for x in db.liste_pachtvertraege()})}

        daten = await run_in_threadpool(auswahl)
        if daten["vorlage"]:
            v = {k: daten["vorlage"][k] for k in ("verpaechter", "anschrift", "telefon", "email")}
        return seite(request, "pacht_vertrag.html", {
            "v": v or {}, "fehler": fehler, "zurueck": zurueck, **daten,
        }, 400 if fehler else 200)

    @zugang.schutz(nur_chef=True)
    async def vertrag_datei(request: Request) -> Response:
        nummer = ganzzahl(request.query_params.get("id"))
        datei = await run_in_threadpool(db.pacht_datei, nummer) if nummer is not None else None
        if datei is None:
            return fehlerseite(request, "Zu diesem Vertrag ist keine Datei hinterlegt.",
                               zurueck="/pacht")
        name, inhalt = datei
        return Response(inhalt, media_type="application/pdf", headers={
            "Content-Disposition": f"attachment; filename*=UTF-8''{quote(name)}",
            "X-Content-Type-Options": "nosniff", "Cache-Control": "no-store"})

    return [
        Route("/kartei", uebersicht, methods=["GET", "POST"]),
        Route("/stammdaten", stammdaten, methods=["GET", "POST"]),
        Route("/kartei.csv", als_csv),
        Route("/kartei/zeiten", zeiten),
        Route("/kartei/zeiten.csv", zeiten_csv),
        Route("/kartei/status", stand),
        Route("/kartei/flaeche", flaeche, methods=["GET", "POST"]),
        Route("/kartei/teilen", teilen, methods=["GET", "POST"]),
        Route("/pacht", pacht),
        Route("/pacht/vertrag", vertrag, methods=["GET", "POST"]),
        Route("/pacht/datei", vertrag_datei),
    ]

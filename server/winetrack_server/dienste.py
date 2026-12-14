"""Anwendungslogik zwischen Web-Schnittstelle, Datenbank und Auswertung."""

from __future__ import annotations

import gzip
import hashlib
import json
import math
import time
import zlib
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from datetime import time as Uhrzeit
from pathlib import Path
from zoneinfo import ZoneInfo

from .auswertung import (
    GERAETE_TRENNER,
    Einsatz,
    Parameter,
    erkenne_einsaetze,
    erkenne_fahrten,
    kennzahlen_im_zeitraum,
)
from .avv import AvvAngaben
from .bvl import QUELLE as BVL_QUELLE
from .db import HANDARBEIT, Datenbank
from .flurstuecke import QUELLE as FLURSTUECK_QUELLE
from .geo import utm_vorwaerts
from .shapefile_io import Shapefile

MAX_UPLOAD = 50 * 1024 * 1024
MAX_ENTPACKT = 400 * 1024 * 1024

# Feldnamen, unter denen die Kennung bzw. der Name eines Schlags vermutet wird.
KENNUNG_FELDER = ("SCHLAGNR", "SCHLAG_NR", "SCHLAGNUMMER", "SCHLAG", "NUMMER", "NR", "ID")
NAME_FELDER = ("SCHLAGBEZ", "SCHLAGNAME", "BEZEICHNUNG", "BEZ", "NAME")


class EingabeFehler(ValueError):
    """Fehlerhafte Eingabe; die Meldung wird dem Aufrufer angezeigt."""


@dataclass
class Einstellungen:
    daten_verzeichnis: Path
    geraete_schluessel: dict[str, str]          # Logger-Name -> API-Schlüssel
    admin_token: str
    zeitzone: str = "Europe/Berlin"
    parameter: Parameter = field(default_factory=Parameter)
    betriebsart: str = "konventionell"          # "bio" oder "konventionell"
    kupfer_max_kg_ha: float | None = 3.0        # Warngrenze Reinkupfer je ha und Jahr
    rohdaten_tage: int | None = None            # Rohpositionen nach so vielen Tagen löschen
    sicherung_verzeichnis: Path | None = None   # None = keine automatische Sicherung
    sicherung_uhrzeit: Uhrzeit = Uhrzeit(2, 30)      # ab dieser Uhrzeit (Ortszeit) täglich
    sicherung_tage: int = 30                    # alle Sicherungen dieser Tage behalten
    sicherung_monate: int = 36                  # danach die erste jedes Monats behalten
    bvl_quelle: str = BVL_QUELLE                # Pflanzenschutzmittel-Verzeichnis des BVL
    avv: AvvAngaben | None = None               # Vertrag zur Auftragsverarbeitung nötig
    flurstueck_quelle: str = FLURSTUECK_QUELLE  # Umrisse der Flurstücke (Kataster)

    @property
    def tz(self) -> ZoneInfo:
        return ZoneInfo(self.zeitzone)


# ------------------------------------------------------------------ Upload

def verarbeite_upload(db: Datenbank, cfg: Einstellungen, device: str, roh: bytes) -> dict:
    """Speichert einen Log-Upload und wertet die betroffenen Tage neu aus.

    Derselbe Inhalt wird nur einmal verarbeitet; der Logger darf also nach
    einem Verbindungsabbruch gefahrlos erneut senden.
    """
    if len(roh) > MAX_UPLOAD:
        raise EingabeFehler("Der Upload ist zu groß.")
    if roh[:2] == b"\x1f\x8b":
        try:
            entpacker = zlib.decompressobj(16 + zlib.MAX_WBITS)
            text = entpacker.decompress(roh, MAX_ENTPACKT)
            if entpacker.unconsumed_tail:
                raise EingabeFehler("Der Upload ist entpackt zu groß.")
        except zlib.error as exc:
            raise EingabeFehler("Der Upload ist kein gültiges gzip.") from exc
    else:
        text = roh
    sha = hashlib.sha256(text).hexdigest()
    if db.upload_bekannt(sha):
        return {"status": "duplikat", "punkte": 0, "verworfen": 0, "tage": []}

    zeilen, verworfen = _lies_punkte(device, text)
    if not zeilen and verworfen == 0 and not text.strip():
        raise EingabeFehler("Der Upload ist leer.")

    ablage = cfg.daten_verzeichnis / "roh" / device
    ablage.mkdir(parents=True, exist_ok=True)
    with gzip.open(ablage / f"{sha}.jsonl.gz", "wb") as datei:
        datei.write(text)

    db.schreibe_upload(device, sha, time.time(), zeilen, verworfen)
    tage = sorted({_tag(z[1], cfg) for z in zeilen})
    # Neue Daten werden auch für festgeschriebene Tage ausgewertet, sonst gingen sie
    # verloren. Von Hand korrigierte Tage bleiben, wie sie sind; das Büro bekommt
    # dann einen Hinweis und entscheidet selbst.
    for tag in tage:
        if db.ist_tag_manuell(device, tag):
            db.merke_neue_daten(device, tag, time.time())
    # in zeitlicher Reihenfolge: ein gesperrter Vortag bestimmt, wo der nächste Tag beginnt
    for tag in tage_mit_nachbarn(db, cfg, device, tage):
        werte_tag_aus(db, cfg, device, tag)
    raeume_auf(db, cfg)
    return {"status": "ok", "punkte": len(zeilen), "verworfen": verworfen, "tage": tage}


def _lies_punkte(device: str, text: bytes) -> tuple[list[tuple], int]:
    """Liest JSON-Zeilen; unlesbare oder unplausible Zeilen werden gezählt und verworfen."""
    zeilen, verworfen = [], 0
    jetzt = time.time()
    for zeile in text.splitlines():
        zeile = zeile.strip()
        if not zeile:
            continue
        try:
            d = json.loads(zeile)
            if not isinstance(d, dict):
                raise ValueError
            if d.get("typ") == "kopf":
                continue
            t, lat, lon = float(d["t"]), float(d["lat"]), float(d["lon"])
            q = int(d.get("q", 0))
            v = d.get("v")
            v = float(v) if v is not None else None
            beacons = d.get("b") or []
            if not isinstance(beacons, list):
                raise ValueError
        except (ValueError, KeyError, TypeError):
            verworfen += 1
            continue
        plausibel = (
            all(math.isfinite(x) for x in (t, lat, lon))
            and 946684800 < t < jetzt + 86400       # nach 2000, nicht in der Zukunft
            and -80 <= lat <= 84 and 0 <= lon <= 18  # Gültigkeitsbereich um Zone 32
            and (v is None or (math.isfinite(v) and 0 <= v < 100))
        )
        if not plausibel:
            verworfen += 1
            continue
        e, n = utm_vorwaerts(lat, lon)
        marken = ",".join(sorted({str(b).lower() for b in beacons}))
        zeilen.append((device, t, lat, lon, e, n, q, v, marken))
    return zeilen, verworfen


# -------------------------------------------------------------- Auswertung

def _tag(t: float, cfg: Einstellungen) -> str:
    return datetime.fromtimestamp(t, cfg.tz).date().isoformat()


FEST_BIS = "festgeschrieben_bis"  # Merker: bis zu diesem Tag wird nicht mehr neu ausgewertet


def _grenzen(tag: str, cfg: Einstellungen) -> tuple[float, float]:
    d = date.fromisoformat(tag)
    morgen = d + timedelta(days=1)
    return (datetime(d.year, d.month, d.day, tzinfo=cfg.tz).timestamp(),
            datetime(morgen.year, morgen.month, morgen.day, tzinfo=cfg.tz).timestamp())


def arbeitsgang_fuer(geraet: str | None, beacons: dict[str, tuple[str, str, str]]) -> str:
    """Arbeitsgang aus dem Anbaugerät, bei Kombinationen mehrere (z. B. "Laubarbeit + Mulchen")."""
    je_geraet = {name: gang for typ, name, gang in beacons.values() if typ == "geraet"}
    gaenge: list[str] = []
    for name in (geraet or "").split(GERAETE_TRENNER):
        gang = je_geraet.get(name, "")
        if gang and gang not in gaenge:
            gaenge.append(gang)
    return GERAETE_TRENNER.join(gaenge)


# So weit wird über Mitternacht hinaus mitgerechnet, wenn dort durchgearbeitet wurde.
UEBER_MITTERNACHT_S = 24 * 3600.0


def _tag_gesperrt(db: Datenbank, device: str, tag: str) -> bool:
    """Festgeschrieben oder von Hand korrigiert: Dieser Tag wird nicht neu berechnet."""
    return tag <= (db.merker(FEST_BIS) or "") or db.ist_tag_manuell(device, tag)


def _nachbar(tag: str, tage: int) -> str:
    return (date.fromisoformat(tag) + timedelta(days=tage)).isoformat()


def _ueber_mitternacht(db: Datenbank, cfg: Einstellungen, device: str, grenze: float) -> bool:
    """Wurde über diese Mitternacht hinweg aufgezeichnet?

    Nur dann kann ein Einsatz oder eine Fahrt über die Tagesgrenze reichen: Eine Lücke,
    die länger ist als die erlaubte Pause, trennt ohnehin.
    """
    p = cfg.parameter
    naehe = max(p.pause_max_s, p.luecke_max_s, p.log_luecke_s)
    return (db.hat_punkte(device, grenze - naehe, grenze)
            and db.hat_punkte(device, grenze, grenze + naehe))


def _auswertefenster(db: Datenbank, cfg: Einstellungen, device: str,
                     tag: str) -> tuple[float, float, float, float]:
    """Zeitraum der Positionen für die Auswertung eines Tages, dazu die Tagesgrenzen.

    Ein Einsatz gehört ganz zu dem Tag, an dem er beginnt. Wurde über Mitternacht
    gearbeitet, werden deshalb die Positionen des Nachbartages mitgerechnet; behalten
    wird am Ende nur, was an diesem Tag beginnt.

    Ist der Nachbartag festgeschrieben oder von Hand korrigiert, wird er nicht mehr neu
    berechnet. Dann richtet sich dieser Tag nach dem, was dort schon steht: Er beginnt
    erst nach dem letzten Einsatz des Vortags bzw. endet vor dem ersten des Folgetags.
    So wird keine Zeit doppelt gezählt und keine geht verloren.
    """
    d0, d1 = _grenzen(tag, cfg)
    von, bis = d0, d1
    if _ueber_mitternacht(db, cfg, device, d0):
        gestern = _nachbar(tag, -1)
        if _tag_gesperrt(db, device, gestern):
            spanne = db.spanne_der_ergebnisse(device, gestern)
            # ab der letzten dort gezählten Position (sie gehört zu beiden Abschnitten)
            von = max(d0, spanne[1]) if spanne else d0
        else:
            von = d0 - UEBER_MITTERNACHT_S
    if _ueber_mitternacht(db, cfg, device, d1):
        morgen = _nachbar(tag, 1)
        bis = d1 + UEBER_MITTERNACHT_S
        if _tag_gesperrt(db, device, morgen):
            spanne = db.spanne_der_ergebnisse(device, morgen)
            # bis einschließlich der ersten dort gezählten Position
            bis = max(d1, min(bis, spanne[0] + 0.001)) if spanne else bis
    return von, bis, d0, d1


def werte_tag_aus(db: Datenbank, cfg: Einstellungen, device: str, tag: str) -> int:
    """Wertet einen Kalendertag (Ortszeit) eines Loggers neu aus.

    Zum Tag gehören die Einsätze und Fahrten, die an ihm beginnen, auch wenn sie erst
    nach Mitternacht enden. Von Hand korrigierte Tage werden nicht angefasst.
    """
    if db.ist_tag_manuell(device, tag):
        return 0
    von, bis, d0, d1 = _auswertefenster(db, cfg, device, tag)
    jahr = db.antragsjahr_fuer(date.fromisoformat(tag).year)
    schlaege = db.lade_schlaege(jahr) if jahr is not None else []
    punkte = db.lade_punkte(device, von, bis)
    voll = db.beacons_am(tag)
    beacons = {a: (typ, name) for a, (typ, name, _) in voll.items()}
    alle = erkenne_einsaetze(punkte, schlaege, cfg.parameter, beacons)
    # Fahrten aus allen Einsätzen des Zeitraums bestimmen, damit die Zeit eines Einsatzes,
    # der zum Nachbartag gehört, hier nicht als Fahrt auftaucht
    fahrten = [f for f in erkenne_fahrten(punkte, alle, cfg.parameter, beacons)
               if d0 <= f.start < d1]
    einsaetze = [e for e in alle if d0 <= e.start < d1]
    for e in einsaetze:
        e.arbeitsgang = arbeitsgang_fuer(e.geraet, voll)
    if not db.ersetze_ergebnis(device, tag, einsaetze, fahrten):
        return 0  # während der Berechnung von Hand korrigiert: die Korrektur gilt
    return len(einsaetze)


def tage_mit_nachbarn(db: Datenbank, cfg: Einstellungen, device: str,
                      tage: list[str]) -> list[str]:
    """Die Tage und dazu jeder Nachbartag, in den über Mitternacht hineingearbeitet wurde.

    Kommen Positionen von kurz nach Mitternacht, gehört der Einsatz oft zum Vortag;
    der muss dann mit neu ausgewertet werden.
    """
    alle = set(tage)
    for tag in tage:
        d0, d1 = _grenzen(tag, cfg)
        if _ueber_mitternacht(db, cfg, device, d0):
            alle.add(_nachbar(tag, -1))
        if _ueber_mitternacht(db, cfg, device, d1):
            alle.add(_nachbar(tag, 1))
    return sorted(alle)


def tage_im_zeitraum(
    db: Datenbank, cfg: Einstellungen, von: str | None, bis: str | None
) -> list[tuple[str, str]]:
    """Alle Tage (je Logger), die im Zeitraum neu ausgewertet werden dürfen; ``None`` = unbegrenzt.

    Tage ohne einen einzigen Punkt fehlen; dort gibt es nichts auszuwerten. Ebenso
    fehlen festgeschriebene und von Hand korrigierte Tage: Sie bleiben, wie sie sind.
    """
    fest_bis = db.merker(FEST_BIS) or ""
    manuell = db.manuelle_tage()
    auftraege = []
    for device in db.devices():
        tage = set()
        for stunde in db.stunden_mit_daten(device):
            # Anfang und Ende der Stunde, falls sie über Mitternacht (Ortszeit) reicht
            tage.add(_tag(stunde * 3600.0, cfg))
            tage.add(_tag(stunde * 3600.0 + 3599.999, cfg))
        for tag in sorted(tage):
            if tag <= fest_bis or (device, tag) in manuell:
                continue
            if (von is None or tag >= von) and (bis is None or tag <= bis):
                auftraege.append((device, tag))
    return auftraege


def zeitraum_fuer_antragsjahr(db: Datenbank, antragsjahr: int) -> tuple[str | None, str | None]:
    """Zeitraum, dessen Auswertung von den Flächen eines Antragsjahres abhängt.

    Ein Tag wird mit dem jüngsten Antragsjahr bis zu seinem Jahr ausgewertet;
    Tage vor dem ältesten Antragsjahr ersatzweise mit dem ältesten.
    """
    jahre = db.antragsjahre()
    von = None if not jahre or antragsjahr <= jahre[0] else f"{antragsjahr}-01-01"
    spaetere = [j for j in jahre if j > antragsjahr]
    bis = f"{spaetere[0] - 1}-12-31" if spaetere else None
    return von, bis


def raeume_auf(db: Datenbank, cfg: Einstellungen) -> int:
    """Löscht höchstens einmal täglich Rohpositionen, die älter sind als eingestellt.

    Einsätze, Fahrten und Pflanzenschutz-Aufzeichnungen bleiben erhalten; gelöschte
    Tage lassen sich danach aber nicht mehr neu auswerten.
    """
    if not cfg.rohdaten_tage:
        return 0
    heute = datetime.now(cfg.tz).date()
    if db.merker("aufgeraeumt") == heute.isoformat():
        return 0
    grenze = _grenzen((heute - timedelta(days=cfg.rohdaten_tage)).isoformat(), cfg)[0]
    geloescht = db.loesche_punkte_vor(grenze)
    for datei in (cfg.daten_verzeichnis / "roh").glob("*/*.jsonl.gz"):
        if datei.stat().st_mtime < grenze:
            datei.unlink(missing_ok=True)
    db.setze_merker("aufgeraeumt", heute.isoformat())
    return geloescht


# ------------------------------------------------------- Einsätze von Hand

def _fahrten_neu(db: Datenbank, cfg: Einstellungen, device: str, tag: str) -> None:
    """Berechnet die Fahrten eines Tages passend zu den (geänderten) Einsätzen neu."""
    von, bis = _grenzen(tag, cfg)
    einsaetze = [Einsatz(z["schlag_id"], z["start"], z["ende"], z["brutto_s"], z["pause_s"],
                         z["stand_s"], z["netto_s"], z["fahrer"], z["geraet"], [], z["n_punkte"])
                 for z in db.lade_einsaetze(tag, tag, device)]
    # reicht ein Einsatz über Mitternacht, gehören auch die Positionen bis zu seinem Ende dazu
    ende = max([bis, *(e.ende + 0.001 for e in einsaetze)])
    punkte = db.lade_punkte(device, von, ende)
    db.ersetze_fahrten(device, tag, [
        f for f in erkenne_fahrten(punkte, einsaetze, cfg.parameter, db.lade_beacons(tag))
        if von <= f.start < bis])


def speichere_einsatz_von_hand(
    db: Datenbank, cfg: Einstellungen, *, device: str, tag: str, schlag_id: int, start: float,
    ende: float, fahrer: str = "", geraet: str = "", arbeitsgang: str = "", bemerkung: str = "",
    bisher: float | None = None, rebflaeche_id: int | None = None,
) -> int:
    """Legt einen Einsatz von Hand an oder ändert den, der zum Zeitpunkt ``bisher`` lief.

    Pause, Standzeit, Fahrer und Gerät kommen weiter aus der Aufzeichnung, soweit sie
    für den Zeitraum vorliegt; eingetragene Angaben gehen vor. Der Tag wird damit von
    der automatischen Auswertung ausgenommen, sonst ginge die Korrektur wieder verloren.
    """
    if db.schlag(schlag_id) is None:
        raise EingabeFehler("Bitte einen Schlag auswählen.")
    if ende <= start:
        raise EingabeFehler("Das Ende muss nach dem Beginn liegen.")
    alt = db.finde_einsatz(device, bisher) if bisher is not None else None
    if device != HANDARBEIT:  # bei Handarbeit arbeiten mehrere Leute gleichzeitig
        for z in db.einsaetze_im_zeitraum(device, start, ende):
            if alt is not None and z["id"] == alt["id"]:
                continue  # der Einsatz, der gerade geändert wird
            von, bis = (datetime.fromtimestamp(z[k], cfg.tz).strftime("%H:%M")
                        for k in ("start", "ende"))
            raise EingabeFehler(
                f"In dieser Zeit hat {device} schon einen Einsatz auf Schlag "
                f"{z['schlag_kennung']} ({von}–{bis}). Ein Schlepper kann nicht an zwei "
                "Stellen zugleich sein: bitte die Zeiten anpassen oder zuerst den anderen "
                "Einsatz ändern.")
    db.setze_tag_manuell(device, tag)
    voll = db.beacons_am(tag)
    punkte = [] if device == HANDARBEIT else db.lade_punkte(device, start, ende + 0.001)
    e = kennzahlen_im_zeitraum(punkte, start, ende, cfg.parameter,
                               {a: (typ, name) for a, (typ, name, _) in voll.items()})
    if e is None:  # keine Aufzeichnung im Zeitraum
        e = Einsatz(schlag_id, start, ende, ende - start, 0.0, 0.0, ende - start, None, None,
                    [], 0)
    e.schlag_id = schlag_id
    e.fahrer = fahrer or e.fahrer
    e.geraet = geraet or e.geraet
    e.arbeitsgang = arbeitsgang or arbeitsgang_fuer(e.geraet, voll)
    # Fehlende Beacons sind bei einem von Hand geprüften Einsatz kein Hinweis mehr wert.
    e.hinweise = [h for h in e.hinweise if not h.startswith("ohne_")] + ["von_hand"]
    einsatz_id = db.speichere_einsatz(alt["id"] if alt else None, device, tag, e, bemerkung,
                                      rebflaeche_id)
    if alt and alt["tag"] != tag:
        _fahrten_neu(db, cfg, device, alt["tag"])
    _fahrten_neu(db, cfg, device, tag)
    return einsatz_id


def loesche_einsatz_von_hand(db: Datenbank, cfg: Einstellungen, device: str, zeit: float) -> bool:
    alt = db.finde_einsatz(device, zeit)
    if alt is None:
        return False
    db.setze_tag_manuell(device, alt["tag"])
    db.loesche_einsatz(alt["id"])
    _fahrten_neu(db, cfg, device, alt["tag"])
    return True


def wieder_automatisch(db: Datenbank, cfg: Einstellungen, device: str, tag: str) -> None:
    """Hebt die Handkorrektur eines Tages auf und wertet ihn neu aus."""
    db.setze_tag_manuell(device, tag, False)
    if device == HANDARBEIT:
        return
    werte_tag_aus(db, cfg, device, tag)


# ------------------------------------------------------------------ Import

def _finde_feld(felder: list[str], wunsch: str | None, kandidaten: tuple[str, ...]) -> str | None:
    nach_gross = {f.upper(): f for f in felder}
    if wunsch:
        if wunsch.upper() not in nach_gross:
            raise EingabeFehler(
                f"Das Feld '{wunsch}' gibt es nicht. Vorhanden: {', '.join(felder) or '-'}"
            )
        return nach_gross[wunsch.upper()]
    for k in kandidaten:
        if k in nach_gross:
            return nach_gross[k]
    return None


def _kennung_text(wert: object) -> str:
    """Schlagnummer als Text. Steht sie im Shapefile als Kommazahl, wird aus 14.0 die 14."""
    if wert is None:
        return ""
    if isinstance(wert, float) and wert.is_integer():
        return str(int(wert))
    return str(wert).strip()


def importiere_schlaege(
    db: Datenbank,
    shp: Shapefile,
    antragsjahr: int,
    feld_kennung: str | None = None,
    feld_name: str | None = None,
    nur_vorschau: bool = False,
) -> dict:
    """Übernimmt die Flächen eines Shapefiles als Schläge eines Antragsjahres."""
    if not 2000 <= antragsjahr <= 2100:
        raise EingabeFehler("Das Antragsjahr ist nicht plausibel.")
    f_kennung = _finde_feld(shp.felder, feld_kennung, KENNUNG_FELDER)
    f_name = _finde_feld(shp.felder, feld_name, NAME_FELDER)
    schlaege, ohne_geometrie = [], 0
    gesehen: dict[str, int] = {}
    for nummer, ds in enumerate(shp.datensaetze, start=1):
        if not ds.polygone:
            ohne_geometrie += 1
            continue
        kennung = _kennung_text(ds.attribute.get(f_kennung)) if f_kennung else ""
        kennung = kennung or f"Zeile{nummer}"
        gesehen[kennung] = gesehen.get(kennung, 0) + 1
        if gesehen[kennung] > 1:  # Kennung mehrfach: eindeutig machen statt überschreiben
            kennung = f"{kennung}#{gesehen[kennung]}"
        name = str(ds.attribute.get(f_name, "")).strip() if f_name else ""
        schlaege.append({
            "kennung": kennung,
            "name": name or kennung,
            "flaeche_ha": round(sum(p.flaeche() for p in ds.polygone) / 10000, 4),
            "polygone": ds.polygone,
            "attribute": ds.attribute,
        })
    ergebnis: dict = {
        "antragsjahr": antragsjahr,
        "koordinatensystem": shp.krs,
        "felder": shp.felder,
        "feld_kennung": f_kennung,
        "feld_name": f_name,
        "anzahl": len(schlaege),
        "ohne_geometrie": ohne_geometrie,
        "doppelte_kennungen": sorted(k for k, n in gesehen.items() if n > 1),
        "beispiele": [
            {"kennung": s["kennung"], "name": s["name"], "flaeche_ha": s["flaeche_ha"]}
            for s in schlaege[:5]
        ],
        "vorschau": nur_vorschau,
    }
    if not nur_vorschau:
        if not schlaege:
            raise EingabeFehler("Das Shapefile enthält keine Flächen.")
        ergebnis.update(db.schreibe_schlaege(antragsjahr, schlaege))
    return ergebnis

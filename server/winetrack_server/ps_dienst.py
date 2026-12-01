"""Pflanzenschutz im Büro: Formulare lesen, Vorschläge machen, speichern, exportieren."""

from __future__ import annotations

import json
import math
import threading
from datetime import date, datetime, time, timedelta
from typing import TYPE_CHECKING

from . import bvl
from .db import Datenbank
from .pflanzenschutz import (
    EINHEITEN,
    EPPO_WEINREBE,
    KULTUR,
    Anwendung,
    Meldung,
    Mittel,
    Posten,
    aufwand_vorschlag,
    bbch_vorschlag,
    hat_fehler,
    kupfer_kg_ha,
    lies_faktoren,
    pruefe,
)

if TYPE_CHECKING:
    from .dienste import Einstellungen

ZEILEN_MITTEL = 5  # so viele Mittel kann eine Tankmischung im Formular enthalten
NACHT_MAX_H = 12   # so lange darf ein Eintrag über Mitternacht höchstens dauern


class FormFehler(ValueError):
    pass


def zahl(text: str | None, name: str, ganz: bool = False) -> float | None:
    """Liest eine Zahl aus einem Formularfeld (Komma oder Punkt); leer = ``None``."""
    text = (text or "").strip().replace(",", ".")
    if not text:
        return None
    try:
        wert = float(text)
    except ValueError:
        raise FormFehler(f"{name}: '{text}' ist keine Zahl.") from None
    if wert != wert or wert in (float("inf"), float("-inf")) or wert < 0:
        raise FormFehler(f"{name}: '{text}' ist nicht zulässig.")
    if ganz:
        if wert != int(wert):
            raise FormFehler(f"{name}: '{text}' muss eine ganze Zahl sein.")
        return int(wert)
    return wert


def _datum(text: str | None, name: str) -> date:
    try:
        return date.fromisoformat((text or "").strip())
    except ValueError:
        raise FormFehler(f"{name}: bitte ein Datum angeben.") from None


def _uhrzeit(text: str | None, name: str) -> time:
    try:
        return time.fromisoformat((text or "").strip())
    except ValueError:
        raise FormFehler(f"{name}: bitte eine Uhrzeit angeben (SS:MM).") from None


# ------------------------------------------------------------------ Mittel

def mittel_aus_formular(f: dict[str, str]) -> Mittel:
    name = (f.get("name") or "").strip()
    if not name:
        raise FormFehler("Der Name des Mittels fehlt.")
    einheit = f.get("einheit") or "l"
    if einheit not in EINHEITEN:
        raise FormFehler("Die Einheit muss l oder kg sein.")
    bio = f.get("bio") in ("1", "on", "ja", "true")
    try:
        faktoren = lies_faktoren(f.get("faktoren") or "")
    except ValueError as exc:
        raise FormFehler(f"Faktoren: {exc}") from None
    zulassung_bis = (f.get("zulassung_bis") or "").strip()
    max_anw = zahl(f.get("max_anwendungen"), "Max. Anwendungen", ganz=True)
    wartezeit = zahl(f.get("wartezeit_tage"), "Wartezeit", ganz=True)
    return Mittel(
        id=int(f["id"]) if (f.get("id") or "").isdigit() else 0,
        name=name,
        zulassungsnr=(f.get("zulassungsnr") or "").strip(),
        einheit=einheit,
        grundaufwand_je_ha=zahl(f.get("grundaufwand_je_ha"), "Aufwand je ha"),
        faktoren=faktoren,
        max_anwendungen=int(max_anw) if max_anw is not None else None,
        wartezeit_tage=int(wartezeit) if wartezeit is not None else None,
        zulassung_bis=_datum(zulassung_bis, "Zulassung bis") if zulassung_bis else None,
        bio=bio,
        kupfer_g_je_einheit=zahl(f.get("kupfer_g_je_einheit"), "Reinkupfer"),
        aktiv=f.get("aktiv") in ("1", "on", "ja", "true"),
        bemerkung=(f.get("bemerkung") or "").strip(),
    )


def waehlbare_mittel(db: Datenbank, cfg: Einstellungen, ausgewaehlt: set[int]) -> list[Mittel]:
    """Aktive Mittel (im Bio-Betrieb nur Bio-Mittel) plus bereits ausgewählte."""
    return [m for m in db.liste_mittel()
            if m.id in ausgewaehlt or (m.aktiv and (cfg.betriebsart != "bio" or m.bio))]


# --------------------------------------------------------------- Anwendung

def leeres_formular() -> dict[str, str]:
    werte = {k: "" for k in ("id", "device", "schlag_id", "datum", "beginn", "ende",
                             "flaeche_ha", "anwender", "bbch", "bemerkung")}
    for i in range(1, ZEILEN_MITTEL + 1):
        werte[f"mittel_{i}"] = ""
        werte[f"aufwand_{i}"] = ""
    return werte


def formular_aus_einsatz(db: Datenbank, cfg: Einstellungen, einsatz: dict) -> dict[str, str]:
    werte = leeres_formular()
    start = datetime.fromtimestamp(einsatz["start"], cfg.tz)
    ende = datetime.fromtimestamp(einsatz["ende"], cfg.tz)
    werte.update(
        device=einsatz["device"], schlag_id=str(einsatz["schlag_id"]),
        datum=start.date().isoformat(), beginn=start.strftime("%H:%M"),
        ende=ende.strftime("%H:%M"), flaeche_ha=f"{einsatz['schlag_flaeche_ha']:g}",
        anwender=einsatz.get("fahrer") or "",
    )
    bbch, _ = bbch_vorschlag(db.bbch_eintraege(einsatz["schlag_id"]), einsatz["schlag_id"],
                             start.date())
    if bbch is not None:
        werte["bbch"] = str(bbch)
    return werte


def formular_aus_anwendung(a: dict) -> dict[str, str]:
    werte = leeres_formular()
    werte.update(
        id=str(a["id"]), device=a["device"] or "", schlag_id=str(a["schlag_id"]),
        datum=a["datum"], flaeche_ha=f"{a['flaeche_ha']:g}", anwender=a["anwender"],
        bbch="" if a["bbch"] is None else str(a["bbch"]), bemerkung=a["bemerkung"],
    )
    werte["beginn"] = a["_beginn"]
    werte["ende"] = a["_ende"]
    for i, p in enumerate(a["posten"][:ZEILEN_MITTEL], start=1):
        werte[f"mittel_{i}"] = str(p["mittel_id"])
        werte[f"aufwand_{i}"] = f"{p['aufwand_je_ha']:g}" if p["aufwand_je_ha"] else ""
    return werte


class Bewertung:
    """Ergebnis von :func:`bewerte`: gelesene Werte, Vorschläge und Meldungen."""

    def __init__(self) -> None:
        self.daten: dict = {}
        self.posten: list[dict] = []
        self.meldungen: list[Meldung] = []
        self.bbch_hinweis = ""
        self.formular: dict[str, str] = {}

    @property
    def bestaetigbar(self) -> bool:
        return not hat_fehler(self.meldungen)


def bewerte(db: Datenbank, cfg: Einstellungen, f: dict[str, str]) -> Bewertung:
    """Liest das Formular, ergänzt leere Aufwandmengen um Vorschläge und prüft."""
    b = Bewertung()
    b.formular = {k: (f.get(k) or "").strip() for k in leeres_formular()}
    werte = b.formular
    if not werte["schlag_id"].isdigit():
        raise FormFehler("Bitte einen Schlag auswählen.")
    tag = _datum(werte["datum"], "Datum")
    beginn = datetime.combine(tag, _uhrzeit(werte["beginn"], "Beginn"), cfg.tz)
    ende = datetime.combine(tag, _uhrzeit(werte["ende"], "Ende"), cfg.tz)
    if ende < beginn:  # Spritzen über Mitternacht: das Ende liegt am Folgetag
        ende = datetime.combine(tag + timedelta(days=1), ende.time(), cfg.tz)
        if ende - beginn > timedelta(hours=NACHT_MAX_H):
            raise FormFehler("Das Ende muss nach dem Beginn liegen (über Mitternacht höchstens "
                             f"{NACHT_MAX_H} Stunden).")
    if ende <= beginn:
        raise FormFehler("Das Ende muss nach dem Beginn liegen.")
    flaeche = zahl(werte["flaeche_ha"], "Fläche") or 0.0
    bbch_wert = zahl(werte["bbch"], "BBCH", ganz=True)
    bbch = int(bbch_wert) if bbch_wert is not None else None
    schlag_id = int(werte["schlag_id"])
    if db.schlag(schlag_id) is None:
        raise FormFehler("Den gewählten Schlag gibt es nicht (mehr). Bitte neu auswählen.")

    vorschlag, quelle = bbch_vorschlag(db.bbch_eintraege(schlag_id), schlag_id, tag)
    if vorschlag is not None:
        b.bbch_hinweis = f"Vorschlag: BBCH {vorschlag} ({quelle})"
    else:
        b.bbch_hinweis = "Kein BBCH-Stand eingetragen."

    alle = {m.id: m for m in db.liste_mittel()}
    posten: list[Posten] = []
    for i in range(1, ZEILEN_MITTEL + 1):
        mittel_text = werte[f"mittel_{i}"]
        if not mittel_text:
            werte[f"aufwand_{i}"] = ""
            continue
        if not mittel_text.isdigit() or int(mittel_text) not in alle:
            raise FormFehler(f"Zeile {i}: unbekanntes Mittel.")
        m = alle[int(mittel_text)]
        aufwand = zahl(werte[f"aufwand_{i}"], f"Aufwand {m.name}")
        if aufwand is None:
            aufwand = aufwand_vorschlag(m, bbch)
            if aufwand is not None:
                werte[f"aufwand_{i}"] = f"{aufwand:g}"
        posten.append(Posten(m.id, aufwand or 0.0))
        b.posten.append({
            "mittel_id": m.id, "name": m.name, "zulassungsnr": m.zulassungsnr,
            "einheit": m.einheit, "aufwand_je_ha": aufwand or 0.0,
            "menge_gesamt": round((aufwand or 0.0) * flaeche, 4),
        })

    anwendung_id = int(werte["id"]) if werte["id"].isdigit() else None
    anwendung = Anwendung(schlag_id, tag, flaeche, werte["anwender"], bbch, posten, anwendung_id)
    historie = db.historie(tag.year, anwendung_id, alle, schlag_id)
    b.meldungen = pruefe(anwendung, alle, cfg.betriebsart, historie, cfg.kupfer_max_kg_ha)
    b.daten = {
        "id": anwendung_id, "device": werte["device"] or None, "schlag_id": schlag_id,
        "datum": tag.isoformat(), "start": beginn.timestamp(), "ende": ende.timestamp(),
        "flaeche_ha": flaeche, "anwender": werte["anwender"], "bbch": bbch,
        "bemerkung": werte["bemerkung"],
    }
    return b


def speichere(db: Datenbank, b: Bewertung, bestaetigen: bool, wer: str = "") -> int:
    if bestaetigen and not b.bestaetigbar:
        raise FormFehler("Bitte zuerst die rot markierten Punkte beheben.")
    try:
        return db.speichere_anwendung(b.daten, b.posten,
                                      "bestaetigt" if bestaetigen else "entwurf", wer)
    except KeyError:
        raise FormFehler("Der Entwurf wurde inzwischen gelöscht. Bitte neu erfassen.") from None


# -------------------------------------------------------- Sammelerfassung

def gruppen_schluessel(gruppe: dict) -> str:
    """Kennzeichnet eine offene Spritzung unabhängig von den Nummern der Einsätze."""
    return f"{gruppe['device']}|{math.ceil(gruppe['start'])}"


def finde_spritzung(db: Datenbank, device: str, zeit: float) -> dict | None:
    """Die offene Spritzung eines Schleppers zu einem Zeitpunkt, sonst der einzelne Einsatz."""
    for g in db.offene_spritzeinsaetze(None, None):
        if g["device"] == device and g["start"] <= zeit <= g["ende"]:
            return g
    return db.finde_einsatz(device, zeit)


def sammel_bewertung(
    db: Datenbank, cfg: Einstellungen, auswahl: list[str], f: dict[str, str]
) -> list[tuple[dict, Bewertung | None, str]]:
    """Wendet eine Tankmischung auf mehrere offene Spritzungen an.

    Liefert je ausgewählter Spritzung (Spritzung, Bewertung, Fehlertext). Fläche,
    Anwender und BBCH kommen je Schlag aus dem Einsatz bzw. dem BBCH-Stand, die
    Mittel und Aufwandmengen aus dem gemeinsamen Formular.
    """
    offen = {gruppen_schluessel(g): g for g in db.offene_spritzeinsaetze(None, None)}
    ergebnis: list[tuple[dict, Bewertung | None, str]] = []
    for schluessel in auswahl:
        gruppe = offen.get(schluessel)
        if gruppe is None:
            continue  # inzwischen erfasst oder neu ausgewertet
        werte = formular_aus_einsatz(db, cfg, gruppe)
        if (f.get("bbch") or "").strip():
            werte["bbch"] = f["bbch"].strip()
        if (f.get("anwender") or "").strip():
            werte["anwender"] = f["anwender"].strip()
        werte["bemerkung"] = (f.get("bemerkung") or "").strip()
        for i in range(1, ZEILEN_MITTEL + 1):
            werte[f"mittel_{i}"] = f.get(f"mittel_{i}") or ""
            werte[f"aufwand_{i}"] = f.get(f"aufwand_{i}") or ""
        try:
            ergebnis.append((gruppe, bewerte(db, cfg, werte), ""))
        except FormFehler as exc:
            ergebnis.append((gruppe, None, str(exc)))
    return ergebnis


# ------------------------------------------------------------ Jahresbilanz

def jahresbilanz(db: Datenbank, cfg: Einstellungen, jahr: int) -> list[dict]:
    """Je Schlag: Anwendungen, Reinkupfer und frühestes Lesedatum eines Jahres."""
    mittel = {m.id: m for m in db.liste_mittel()}
    je_schlag: dict[str, dict] = {}
    for a in db.liste_anwendungen(f"{jahr}-01-01", f"{jahr}-12-31", nur_bestaetigt=True):
        z = je_schlag.setdefault(a["schlag_kennung"], {
            "kennung": a["schlag_kennung"], "name": a["schlag_name"], "anwendungen": 0,
            "kupfer_kg_ha": 0.0, "letzte": "", "lese_ab": None, "mittel": {}})
        z["name"] = a["schlag_name"]
        z["anwendungen"] += 1
        z["letzte"] = max(z["letzte"], a["datum"])
        for p in a["posten"]:
            z["mittel"][p["name"]] = z["mittel"].get(p["name"], 0) + 1
            m = mittel.get(p["mittel_id"])
            if m is None:
                continue
            z["kupfer_kg_ha"] += kupfer_kg_ha(m, p["aufwand_je_ha"])
            if m.wartezeit_tage is not None:
                ab = date.fromisoformat(a["datum"]) + timedelta(days=m.wartezeit_tage)
                z["lese_ab"] = ab if z["lese_ab"] is None else max(z["lese_ab"], ab)
    for z in je_schlag.values():
        z["ueber_grenze"] = (cfg.kupfer_max_kg_ha is not None
                             and z["kupfer_kg_ha"] > cfg.kupfer_max_kg_ha)
        z["mittel_text"] = ", ".join(f"{n}× {name}" for name, n in sorted(z["mittel"].items()))
    return sorted(je_schlag.values(), key=lambda z: z["kennung"])


def mit_uhrzeiten(anwendungen: list[dict], cfg: Einstellungen) -> list[dict]:
    for a in anwendungen:
        a["_beginn"] = datetime.fromtimestamp(a["start"], cfg.tz).strftime("%H:%M")
        a["_ende"] = datetime.fromtimestamp(a["ende"], cfg.tz).strftime("%H:%M")
    return anwendungen


# ------------------------------------------------------------------ Export

def _flik(attribute_json: str) -> str:
    try:
        attribute = json.loads(attribute_json)
    except (TypeError, ValueError):
        return ""
    for schluessel, wert in attribute.items():
        if "FLIK" in str(schluessel).upper() and wert:
            return str(wert)
    return ""


def export_datensaetze(
    db: Datenbank, cfg: Einstellungen, von: str | None, bis: str | None
) -> list[dict]:
    """Bestätigte Anwendungen als Datensätze, einer je Anwendung mit ihren Mitteln."""
    ergebnis = []
    for a in mit_uhrzeiten(db.liste_anwendungen(von, bis, nur_bestaetigt=True), cfg):
        ergebnis.append({
            "id": a["id"],
            "datum": a["datum"],
            "beginn": a["_beginn"],
            "ende": a["_ende"],
            "anwender": a["anwender"],
            "schlag": a["schlag_kennung"],
            "schlagname": a["schlag_name"],
            "flik": _flik(a["schlag_attribute"]),
            "kultur": KULTUR,
            "eppo_code": EPPO_WEINREBE,
            "bbch": a["bbch"],
            "behandelte_flaeche_ha": a["flaeche_ha"],
            "betriebsart": cfg.betriebsart,
            "bemerkung": a["bemerkung"],
            "bestaetigt": datetime.fromtimestamp(a["bestaetigt"], cfg.tz).isoformat(
                timespec="seconds") if a["bestaetigt"] else None,
            "bestaetigt_von": a["bestaetigt_von"],
            "mittel": [{
                "name": p["name"], "zulassungsnummer": p["zulassungsnr"],
                "aufwand_je_ha": p["aufwand_je_ha"], "einheit": p["einheit"],
                "menge_gesamt": p["menge_gesamt"],
            } for p in a["posten"]],
        })
    return ergebnis


# ------------------------------------------- BVL-Pflanzenschutzmittelverzeichnis

_BVL_SPERRE = threading.Lock()


def aktualisiere_bvl(db: Datenbank, cfg: Einstellungen, holer: bvl.Holer | None = None) -> dict:
    """Lädt das Verzeichnis neu (dauert etwa eine halbe Minute).

    Schlägt etwas fehl, bleibt der bisherige Katalog unverändert.
    """
    if not _BVL_SPERRE.acquire(blocking=False):
        raise bvl.BvlFehler("Das Verzeichnis wird gerade schon geladen.")
    try:
        tabellen = bvl.lade_alles(cfg.bvl_quelle, holer) if holer else bvl.lade_alles(
            cfg.bvl_quelle)
        try:
            katalog = bvl.weinbau_katalog(tabellen, cfg.tz)
        except (KeyError, TypeError, ValueError, IndexError) as exc:
            raise bvl.BvlFehler(f"Das BVL-Verzeichnis hat einen unerwarteten Aufbau ({exc}).") \
                from None
        anzahl = sum(not e["abgelaufen"] for e in katalog["mittel"])
        if anzahl == 0:
            raise bvl.BvlFehler("Das BVL-Verzeichnis enthielt keine Mittel für die Weinrebe; "
                                "der bisherige Stand bleibt.")
        db.ersetze_bvl_katalog(katalog["mittel"], katalog["stand"])
        return {"stand": katalog["stand"], "anzahl": anzahl}
    finally:
        _BVL_SPERRE.release()


def bvl_auswahl(db: Datenbank, awg_id: str) -> tuple[dict, dict] | None:
    """Mittel und Anwendung zu einer Anwendungsnummer wie ``006895-00/00-006``."""
    eintrag = db.bvl_mittel(awg_id.split("/")[0])
    if eintrag is None:
        return None
    for anwendung in eintrag["anwendungen"]:
        if anwendung["awg_id"] == awg_id:
            return eintrag, anwendung
    return None


def bvl_hinweise(db: Datenbank, cfg: Einstellungen, mittel: list[Mittel]) -> dict[int, str]:
    """Hinweis je eigenem Mittel, wenn es nicht zum BVL-Verzeichnis passt."""
    if db.bvl_anzahl() == 0:
        return {}
    heute = datetime.now(cfg.tz).date()
    hinweise = {}
    for m in mittel:
        text = bvl.abgleich(m.zulassungsnr, m.zulassung_bis,
                            db.bvl_mittel(m.zulassungsnr) if m.zulassungsnr else None, heute)
        if text:
            hinweise[m.id] = text
    return hinweise


"""Pflanzenschutzmittel-Verzeichnis des BVL: laden und für den Weinbau aufbereiten.

Das Bundesamt für Verbraucherschutz und Lebensmittelsicherheit (BVL) stellt das
Verzeichnis der zugelassenen Pflanzenschutzmittel als offene Schnittstelle bereit
(https://psm-api.bvl.bund.de). Hier wird nur gelesen, ohne Anmeldung.

Aus dem Verzeichnis entsteht ein kleiner Katalog: alle Mittel mit einer Anwendung in
der Weinrebe für berufliche Anwender, je Anwendung mit Schaderreger, Aufwand nach
Entwicklungsstadium, Wartezeit, Höchstzahl der Anwendungen und Wirkstoffgehalten.
Dazu die abgelaufenen Mittel mit Aufbrauchfrist, damit eingetragene Mittel
abgeglichen werden können. Aus einer Anwendung wird ein Vorschlag für das
Mittel-Formular; gespeichert wird erst nach Kontrolle im Büro.

Diese Datei rechnet ohne Datenbank. Rechtlich verbindlich bleiben Zulassung und
Gebrauchsanleitung.
"""

from __future__ import annotations

import json
import urllib.error
import urllib.parse
import urllib.request
from collections import defaultdict
from collections.abc import Callable
from datetime import date, datetime
from zoneinfo import ZoneInfo

QUELLE = "https://psm-api.bvl.bund.de/ords/psm/api-v1/"
EPPO_WEINREBE = "VITVI"
SEITE = 10000          # Zeilen je Abruf (Höchstwert der Schnittstelle)
SEITEN_MAX = 100       # Schutz gegen eine Endlosschleife bei fehlerhaften Antworten

TABELLEN = ("stand", "mittel", "mittel_abgelaufen", "awg", "awg_kultur", "awg_aufwand",
            "awg_wartezeit", "awg_schadorg", "wirkstoff", "wirkstoff_gehalt")
# Kodelisten: Einheiten, Aufwandbedingungen, Bemerkung Wartezeit, Erläuterung Wartezeit,
# Schadorganismen, Anwendungsbereich, Erläuterung Kultur, Formulierung
KODELISTEN = (25, 28, 89, 235, 947, 4, 35, 22)

# Anwendungen, die ein Betrieb mit Ertragsanlagen für Keltertrauben meist nicht braucht.
# Sie stehen im Katalog, werden in der Suche aber erst auf Wunsch gezeigt.
NEBEN_KULTUR = {"PMGXX", "PRSXX", "PPRXX", "PJPRX"}  # Muttergärten, Rebschulen, Pfropfreben,
# Jungpflanzen in Pflanzröhren
NEBEN_BEREICH = {"UG", "UR", "FL"}  # Gewächshaus, Räume, Lager

# Anteil Kupfer an der Masse des Wirkstoffs, für den Reinkupfergehalt
# (Atommasse Cu 63,546 durch Molmasse der Verbindung).
KUPFER_ANTEIL = {
    "Kupferhydroxid": 63.546 / 97.561,                 # Cu(OH)2
    "Kupferoxychlorid": 2 * 63.546 / 213.565,          # Cu2(OH)3Cl
    "Kupfersulfat, dreibasisch": 4 * 63.546 / 452.286,  # Cu4(OH)6SO4
    "Kupferoktanoat": 63.546 / 349.95,                 # Cu(C8H15O2)2
}

# Mengeneinheiten je ha, die sich auf l bzw. kg je ha umrechnen lassen
_EINHEIT_JE_HA = {"LH": ("l", 1.0), "KH": ("kg", 1.0), "CH": ("l", 0.001), "GH": ("kg", 0.001)}
_GEHALT = {"GL": "l", "GK": "kg"}  # g/l, g/kg
_TRAUBEN_KELTER = ("EWK", "EWTK")  # Erläuterung Wartezeit: Keltertrauben, Tafel- und Keltertrauben

Holer = Callable[[str], bytes]


class BvlFehler(Exception):
    """Das Verzeichnis ließ sich nicht laden; der Text ist für den Anwender."""


def _hole(url: str) -> bytes:
    anfrage = urllib.request.Request(url, headers={"Accept": "application/json",
                                                   "User-Agent": "Wine-Track"})
    with urllib.request.urlopen(anfrage, timeout=120) as antwort:
        return antwort.read()


def lade_tabelle(basis: str, name: str, parameter: dict | None = None,
                 holer: Holer = _hole) -> list[dict]:
    """Holt eine Tabelle vollständig, Seite für Seite."""
    zeilen: list[dict] = []
    for _ in range(SEITEN_MAX):
        abfrage = urllib.parse.urlencode({**(parameter or {}), "limit": SEITE,
                                          "offset": len(zeilen)})
        url = f"{basis.rstrip('/')}/{name}/?{abfrage}"
        try:
            daten = json.loads(holer(url))
        except (OSError, urllib.error.URLError) as exc:
            raise BvlFehler(f"Das BVL-Verzeichnis ist nicht erreichbar ({exc}).") from None
        except ValueError:
            raise BvlFehler(f"Das BVL-Verzeichnis lieferte für '{name}' keine gültigen Daten.") \
                from None
        if not isinstance(daten, dict) or not isinstance(daten.get("items"), list):
            raise BvlFehler(f"Das BVL-Verzeichnis lieferte für '{name}' keine gültigen Daten.")
        zeilen.extend(daten["items"])
        if not daten.get("hasMore") or not daten["items"]:
            return zeilen
    raise BvlFehler(f"Die Tabelle '{name}' des BVL-Verzeichnisses endet nicht.")


def lade_alles(basis: str = QUELLE, holer: Holer = _hole) -> dict[str, list[dict]]:
    tabellen = {name: lade_tabelle(basis, name, holer=holer) for name in TABELLEN}
    tabellen["kode"] = [z for liste in KODELISTEN
                        for z in lade_tabelle(basis, "kode", {"kodeliste": liste}, holer)]
    return tabellen


# ------------------------------------------------------------- Aufbereitung

def _datum(text: str | None, tz: ZoneInfo) -> str | None:
    """Die Schnittstelle liefert Mitternacht deutscher Zeit in UTC ("…T22:00:00Z")."""
    if not text:
        return None
    zeit = datetime.fromisoformat(text.replace("Z", "+00:00"))
    return zeit.astimezone(tz).date().isoformat()


def _zahl(wert: object) -> float | None:
    try:
        return None if wert is None else float(wert)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None


def _komma(wert: float | None) -> str:
    return "" if wert is None else f"{wert:g}".replace(".", ",")


def kupfer_g_je_einheit(gehalte: list[dict]) -> tuple[float | None, str | None]:
    """Reinkupfer in g je l bzw. kg Mittel und die Einheit des Mittels ("l"/"kg")."""
    summe, einheit = 0.0, None
    for g in gehalte:
        anteil = KUPFER_ANTEIL.get(g["wirkstoff"])
        if anteil is None:
            continue
        if g["einheit"] not in _GEHALT or g["gehalt"] is None:
            return None, None  # unbekannte Angabe: lieber keinen Wert als einen falschen
        einheit = _GEHALT[g["einheit"]]
        summe += g["gehalt"] * anteil
    return (round(summe, 1), einheit) if einheit else (None, None)


def _vorschlag(aufwand: list[dict]) -> dict | None:
    """Grundaufwand und Faktoren nach BBCH, so wie Wine-Track sie führt.

    Beispiel: Basisaufwand 0,4 l/ha, ab ES 61 0,8, ab ES 71 1,2, ab ES 75 1,6
    ergibt Grundaufwand 0,4 und Faktoren 0:1, 61:2, 71:3, 75:4. Lässt sich der
    Aufwand nicht so ausdrücken (z. B. nach Laubwandfläche), gibt es keinen Vorschlag.
    """
    stufen: dict[int, float] = {}
    einheiten = set()
    for a in aufwand:
        bedingung = (a["bedingung"] or "").strip()
        if a["einheit"] not in _EINHEIT_JE_HA or a["menge"] is None:
            continue
        einheit, faktor = _EINHEIT_JE_HA[a["einheit"]]
        menge = a["menge"] * faktor
        if bedingung in ("", "BAW", "AMA"):  # fest, Basisaufwand, höchstens je Behandlung
            stufen.setdefault(0, menge)
        elif bedingung.startswith("ES") and bedingung[2:].isdigit():
            stufen[int(bedingung[2:])] = menge
        else:
            continue
        einheiten.add(einheit)
    if not stufen or len(einheiten) != 1:
        return None
    reihe = sorted(stufen.items())
    grund = reihe[0][1]
    if grund <= 0:
        return None
    faktoren = [] if len(reihe) == 1 else [
        (0 if i == 0 else bbch, round(menge / grund, 3)) for i, (bbch, menge) in enumerate(reihe)]
    return {"einheit": einheiten.pop(), "grundaufwand": round(grund, 4), "faktoren": faktoren}


def _wartezeit(eintraege: list[dict]) -> tuple[int | None, str]:
    """Wartezeit für Keltertrauben in Tagen und ein Text dazu."""
    passend = [w for w in eintraege if w["kultur"] == EPPO_WEINREBE]
    kelter = [w for w in passend if (w["erlaeuterung"] or "") in ("", *_TRAUBEN_KELTER)]
    auswahl = kelter or passend
    tage = [w["tage"] for w in auswahl if w["tage"] is not None]
    if tage:
        text = "; ".join(sorted({f"{w['tage']} Tage" + (f" ({w['erlaeuterung_text']})"
                                                       if w["erlaeuterung_text"] else "")
                                 for w in passend if w["tage"] is not None}))
        return max(tage), text
    if any(w["bemerkung"] == "XF" for w in auswahl):
        return None, "durch Anwendungsbedingungen bzw. Vegetationszeit abgedeckt"
    return None, ""


def weinbau_katalog(t: dict[str, list[dict]], tz: ZoneInfo | None = None) -> dict:
    """Baut aus den Tabellen den Katalog: ``{"stand": …, "mittel": [eintrag, …]}``."""
    tz = tz or ZoneInfo("Europe/Berlin")
    kode: dict[tuple[int, str], str] = {
        (int(k["kodeliste"]), k["kode"]): k["kodetext"] for k in t["kode"]
        if k.get("sprache", "DE") == "DE"}

    def text(liste: int, wert: str | None) -> str:
        return kode.get((liste, wert or ""), wert or "")

    rebe = {k["awg_id"] for k in t["awg_kultur"]
            if k["kultur"] == EPPO_WEINREBE and k.get("ausgenommen") != "J"}
    awg = [a for a in t["awg"] if a["awg_id"] in rebe and a["anwenderkategorie"] == "Beruflich"]
    ids = {a["awg_id"] for a in awg}

    aufwand: dict[str, list[dict]] = defaultdict(list)
    wasser: dict[str, list[float]] = defaultdict(list)
    for z in sorted(t["awg_aufwand"], key=lambda z: z.get("sortier_nr") or 0):
        if z["awg_id"] in ids:
            if z.get("w_aufwand_einheit", "LH") == "LH":
                wasser[z["awg_id"]] += [w for w in (_zahl(z.get("w_aufwand_von")),
                                                     _zahl(z.get("w_aufwand_bis"))) if w]
            aufwand[z["awg_id"]].append({
                "bedingung": z["aufwandbedingung"], "menge": _zahl(z["m_aufwand"]),
                "einheit": z["m_aufwand_einheit"],
                "text": " ".join(x for x in (
                    text(28, z["aufwandbedingung"]).rstrip(":").strip(),
                    _komma(_zahl(z["m_aufwand"])),
                    text(25, z["m_aufwand_einheit"])) if x)})
    wartezeit: dict[str, list[dict]] = defaultdict(list)
    for z in t["awg_wartezeit"]:
        if z["awg_id"] in ids:
            wartezeit[z["awg_id"]].append({
                "kultur": z["kultur"], "tage": z["gesetzt_wartezeit"],
                "bemerkung": z["gesetzt_wartezeit_bem"], "erlaeuterung": z["erlaeuterung"],
                "erlaeuterung_text": text(235, z["erlaeuterung"]) if z["erlaeuterung"] else ""})
    schadorg: dict[str, list[str]] = defaultdict(list)
    for z in sorted(t["awg_schadorg"], key=lambda z: z.get("sortier_nr") or 0):
        if z["awg_id"] in ids and z.get("ausgenommen") != "J":
            schadorg[z["awg_id"]].append(text(947, z["schadorg"]))

    wirkstoff = {w["wirknr"]: w["wirkstoffname"] for w in t["wirkstoff"]}
    gehalte: dict[str, list[dict]] = defaultdict(list)
    for g in t["wirkstoff_gehalt"]:
        gehalte[g["kennr"]].append({
            "wirkstoff": wirkstoff.get(g["wirknr"], g["wirknr"]),
            "gehalt": _zahl(g["gehalt_rein_grundstruktur"]) or _zahl(g["gehalt_rein"]),
            "einheit": g["gehalt_einheit"]})

    anwendungen: dict[str, list[dict]] = defaultdict(list)
    for a in sorted(awg, key=lambda a: a["awg_id"]):
        tage, wz_text = _wartezeit(wartezeit[a["awg_id"]])
        stadium = ""
        if a["stadium_kultur_von"] is not None or a["stadium_kultur_bis"] is not None:
            stadium = f"BBCH {a['stadium_kultur_von'] or ''}–{a['stadium_kultur_bis'] or ''}"
        abstand = ""
        if a["aw_abstand_von"] is not None:
            bis = a["aw_abstand_bis"]
            abstand = (f"{a['aw_abstand_von']}–{bis} Tage" if bis not in (None, a["aw_abstand_von"])
                       else f"{a['aw_abstand_von']} Tage")
        w = wasser[a["awg_id"]]
        nur_tafel = bool(wartezeit[a["awg_id"]]) and all(
            x["erlaeuterung"] == "EWT" for x in wartezeit[a["awg_id"]]
            if x["kultur"] == EPPO_WEINREBE)
        anwendungen[a["kennr"]].append({
            "awg_id": a["awg_id"],
            "schadorganismen": schadorg[a["awg_id"]],
            "bereich": text(4, a["anwendungsbereich"]),
            # was diese Anwendung von einer ähnlichen desselben Mittels unterscheidet
            "nutzung": ("Nutzung als Tafeltraube" if nur_tafel and not a.get("kultur_erl")
                        else text(35, a.get("kultur_erl")) if a.get("kultur_erl") else ""),
            "wasser": "" if not w else (f"{_komma(min(w))}–{_komma(max(w))} l Wasser/ha"
                                        if min(w) != max(w) else f"{_komma(w[0])} l Wasser/ha"),
            "hinweis": (a.get("stadium_schadorg_bem") or "").strip(),
            "geringfuegig": a.get("genehmigung") == "J",
            "ausgeblendet": (nur_tafel or a.get("kultur_erl") in NEBEN_KULTUR
                             or a["anwendungsbereich"] in NEBEN_BEREICH),
            "max_anwendungen": a["anwendungen_max_je_vegetation"],
            "max_je_befall": a["anwendungen_anz_je_befall"],
            "abstand": abstand, "stadium": stadium,
            "aufwand": [x["text"] for x in aufwand[a["awg_id"]]],
            "vorschlag": _vorschlag(aufwand[a["awg_id"]]),
            "wartezeit_tage": tage, "wartezeit_text": wz_text,
        })

    eintraege = []
    for m in t["mittel"]:
        if m["kennr"] not in anwendungen:
            continue
        kupfer, kupfer_einheit = kupfer_g_je_einheit(gehalte[m["kennr"]])
        eintraege.append({
            "kennr": m["kennr"], "name": m["mittelname"], "formulierung": m["formulierung_art"],
            "formulierung_text": text(22, m["formulierung_art"]),
            "zulassung_bis": _datum(m["zul_ende"], tz), "aufbrauchfrist": None,
            "abgelaufen": False,
            "wirkstoffe": [f"{g['wirkstoff']} {_komma(g['gehalt'])} {text(25, g['einheit'])}"
                           if g["gehalt"] is not None else g["wirkstoff"]
                           for g in gehalte[m["kennr"]]],
            "kupfer_g_je_einheit": kupfer, "kupfer_einheit": kupfer_einheit,
            "anwendungen": anwendungen[m["kennr"]],
        })
    # Weitere Handelsnamen: gleiche Zulassungsnummer, Endung 60, 61 … statt 00
    gruppen: dict[str, list[dict]] = defaultdict(list)
    for e in eintraege:
        gruppen[e["kennr"][:6]].append(e)
    for gruppe in gruppen.values():
        for e in gruppe:
            andere = sorted((x for x in gruppe if x is not e), key=lambda x: x["kennr"])
            e["gleiches_mittel"] = [f"{x['name']} ({x['kennr']})" for x in andere]
            original = [x for x in andere if x["kennr"].endswith("-00")]
            e["vertriebsname_von"] = original[0]["name"] if original else ""
    aktuell = {e["kennr"] for e in eintraege}
    for m in t["mittel_abgelaufen"]:
        if m["kennr"] in aktuell:
            continue
        eintraege.append({
            "kennr": m["kennr"], "name": m["mittelname"], "formulierung": m["formulierung_art"],
            "zulassung_bis": _datum(m["zul_ende"], tz),
            "aufbrauchfrist": _datum(m.get("aufbrauchfrist"), tz), "abgelaufen": True,
            "wirkstoffe": [], "kupfer_g_je_einheit": None, "kupfer_einheit": None,
            "anwendungen": [],
        })
    stand = _datum(t["stand"][0]["datum"], tz) if t["stand"] else None
    return {"stand": stand, "mittel": sorted(eintraege, key=lambda e: e["name"].casefold())}


# ------------------------------------------------------ Formular und Abgleich

def formular_aus_anwendung(eintrag: dict, anwendung: dict, stand: str | None) -> dict:
    """Werte für das Mittel-Formular aus einer Anwendung des Katalogs."""
    v = anwendung.get("vorschlag")
    einheit = (v or {}).get("einheit") or eintrag.get("kupfer_einheit") or "l"
    kupfer = eintrag.get("kupfer_g_je_einheit")
    if kupfer is not None and eintrag.get("kupfer_einheit") not in (None, einheit):
        kupfer = None  # Gehalt je l, Aufwand in kg (oder umgekehrt): nicht umrechenbar
    gegen = ", ".join(anwendung["schadorganismen"][:3])
    zusatz = "; ".join(x for x in (anwendung.get("nutzung"), anwendung.get("hinweis")) if x)
    return {
        "name": eintrag["name"], "zulassungsnr": eintrag["kennr"], "einheit": einheit,
        "grundaufwand_je_ha": f"{v['grundaufwand']:g}" if v else "",
        "faktoren": ", ".join(f"{b}:{f:g}" for b, f in v["faktoren"]) if v else "",
        "max_anwendungen": "" if anwendung["max_anwendungen"] is None
        else str(anwendung["max_anwendungen"]),
        "wartezeit_tage": "" if anwendung["wartezeit_tage"] is None
        else str(anwendung["wartezeit_tage"]),
        "zulassung_bis": eintrag.get("zulassung_bis") or "",
        "kupfer_g_je_einheit": f"{kupfer:g}" if kupfer is not None else "",
        "bemerkung": (f"BVL {anwendung['awg_id']}" + (f" gegen {gegen}" if gegen else "")
                      + (f" ({zusatz})" if zusatz else "")
                      + (f", Stand {stand}" if stand else "")),
    }


def abgleich(zulassungsnr: str, zulassung_bis: date | None, eintrag: dict | None,
             heute: date) -> str | None:
    """Hinweis, wenn ein eingetragenes Mittel nicht zum Verzeichnis passt."""
    if not zulassungsnr:
        return None
    if eintrag is None:
        return "nicht im BVL-Verzeichnis (Zulassungsnummer prüfen)"
    if eintrag["abgelaufen"]:
        frist = eintrag.get("aufbrauchfrist")
        if frist and frist >= heute.isoformat():
            return f"Zulassung erloschen, Aufbrauchfrist bis {date.fromisoformat(frist):%d.%m.%Y}"
        return "Zulassung erloschen" + (
            f", Aufbrauchfrist endete {date.fromisoformat(frist):%d.%m.%Y}" if frist else "")
    bvl_bis = eintrag.get("zulassung_bis")
    if bvl_bis and (zulassung_bis is None or zulassung_bis.isoformat() != bvl_bis):
        return f"laut BVL zugelassen bis {date.fromisoformat(bvl_bis):%d.%m.%Y}"
    return None

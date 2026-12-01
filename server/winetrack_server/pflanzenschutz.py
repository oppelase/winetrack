"""Pflanzenschutz-Dokumentation: Vorschläge und Prüfungen (reine Logik, ohne Datenbank).

Der Server schlägt je Spritzeinsatz BBCH-Stadium und Aufwandmenge vor; im Büro
wird ergänzt und bestätigt. Die Prüfungen unterscheiden:

* ``fehler``: verhindert das Bestätigen (z. B. fehlender Anwender, ein nicht
  für den Ökolandbau gekennzeichnetes Mittel im Bio-Betrieb)
* ``warnung``: wird angezeigt, blockiert aber nicht (z. B. abgelaufene
  Zulassung, wegen möglicher Aufbrauchfristen)
* ``info``: z. B. das früheste Lesedatum nach Wartezeit

Rechtlich verbindlich sind Gebrauchsanleitung und Zulassung des Mittels. Die
Prüfungen sind eine Hilfe gegen Tippfehler und Vergessenes, kein Ersatz dafür.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import date, timedelta

BETRIEBSARTEN = ("bio", "konventionell")
EINHEITEN = ("l", "kg")
KULTUR = "Weinrebe"
EPPO_WEINREBE = "VITVI"  # EPPO-Code für Vitis vinifera


@dataclass
class Mittel:
    id: int
    name: str
    zulassungsnr: str = ""
    einheit: str = "l"
    grundaufwand_je_ha: float | None = None  # ohne Faktoren die feste Aufwandmenge je ha
    # Stufen (ab BBCH, Faktor), Aufwand = Grundaufwand × Faktor der höchsten erreichten
    # Stufe; wie in der Zulassung, auch bei Bio-Mitteln (z. B. Kupfer nach Laubwand).
    faktoren: list[tuple[int, float]] = field(default_factory=list)
    max_anwendungen: int | None = None
    wartezeit_tage: int | None = None
    zulassung_bis: date | None = None
    bio: bool = False
    kupfer_g_je_einheit: float | None = None  # Reinkupfer je kg bzw. l Mittel
    aktiv: bool = True
    bemerkung: str = ""


@dataclass
class Posten:
    mittel_id: int
    aufwand_je_ha: float


@dataclass
class Anwendung:
    schlag_id: int
    datum: date
    flaeche_ha: float
    anwender: str
    bbch: int | None
    posten: list[Posten]
    id: int | None = None


@dataclass
class Meldung:
    stufe: str  # "fehler" | "warnung" | "info"
    text: str


@dataclass
class BbchEintrag:
    schlag_id: int | None  # None = gilt für alle Schläge
    datum: date
    bbch: int


def lies_faktoren(text: str) -> list[tuple[int, float]]:
    """Liest Stufen wie ``"0:1, 61:2, 71:2,5"`` (ab BBCH : Faktor).

    Dezimalkomma ist erlaubt; die Stufen werden durch Komma, Semikolon oder
    Leerzeichen getrennt.
    """
    paar = re.compile(r"\s*(\d+)\s*:\s*(-?\d+(?:[.,]\d+)?)\s*(?:[,;]|$)")
    stufen: dict[int, float] = {}
    pos, text = 0, text.strip()
    while pos < len(text):
        treffer = paar.match(text, pos)
        if not treffer or treffer.end() == pos:
            raise ValueError(f"'{text[pos:].strip()}' hat nicht die Form BBCH:Faktor")
        bbch, faktor = int(treffer.group(1)), float(treffer.group(2).replace(",", "."))
        if not 0 <= bbch <= 99 or faktor <= 0:
            raise ValueError(f"Stufe {bbch}:{faktor:g} ist nicht plausibel")
        if bbch in stufen:
            raise ValueError(f"BBCH {bbch} ist doppelt angegeben")
        stufen[bbch] = faktor
        pos = treffer.end()
    return sorted(stufen.items())


def faktoren_text(faktoren: list[tuple[int, float]]) -> str:
    return ", ".join(f"{b}:{f:g}" for b, f in faktoren)


def faktor_fuer(mittel: Mittel, bbch: int | None) -> float | None:
    """Faktor für das Stadium; ``None``, wenn er ohne BBCH nicht bestimmbar ist.

    Ohne Stufen ist der Faktor 1 (feste Aufwandmenge je ha).
    """
    if not mittel.faktoren:
        return 1.0
    if bbch is None:
        return None
    passend = [f for ab, f in mittel.faktoren if ab <= bbch]
    return passend[-1] if passend else mittel.faktoren[0][1]


def aufwand_vorschlag(mittel: Mittel, bbch: int | None) -> float | None:
    if mittel.grundaufwand_je_ha is None:
        return None
    faktor = faktor_fuer(mittel, bbch)
    return None if faktor is None else round(mittel.grundaufwand_je_ha * faktor, 4)


def bbch_vorschlag(
    eintraege: list[BbchEintrag], schlag_id: int, datum: date
) -> tuple[int | None, str]:
    """Schlägt das BBCH-Stadium für einen Schlag an einem Tag vor.

    Reihenfolge: letzter Eintrag dieses Jahres für den Schlag, dann für den
    ganzen Betrieb (jeweils höchstens 14 Tage alt), dann der Stand am selben
    Kalendertag des Vorjahres. Liefert (Stadium, Quelle).
    """
    frist = datum - timedelta(days=14)

    def letzter(kandidaten: list[BbchEintrag]) -> BbchEintrag | None:
        passend = [e for e in kandidaten if frist <= e.datum <= datum]
        return max(passend, key=lambda e: e.datum) if passend else None

    eigener = letzter([e for e in eintraege if e.schlag_id == schlag_id])
    if eigener:
        return eigener.bbch, f"Eintrag für den Schlag vom {eigener.datum:%d.%m.}"
    betrieb = letzter([e for e in eintraege if e.schlag_id is None])
    if betrieb:
        return betrieb.bbch, f"Eintrag für den Betrieb vom {betrieb.datum:%d.%m.}"

    for jahre_zurueck in (1, 2, 3):
        try:
            gleicher_tag = datum.replace(year=datum.year - jahre_zurueck)
        except ValueError:  # 29. Februar
            gleicher_tag = datum.replace(year=datum.year - jahre_zurueck, day=28)
        frueher = [e for e in eintraege
                   if e.datum.year == gleicher_tag.year and e.datum <= gleicher_tag
                   and e.schlag_id in (schlag_id, None)]
        if frueher:
            beste = max(frueher, key=lambda e: (e.datum, e.schlag_id is not None))
            return beste.bbch, f"Stand am selben Tag {gleicher_tag.year} (bitte prüfen)"
    return None, "kein Eintrag vorhanden"


@dataclass
class Historie:
    """Bereits bestätigte Anwendungen im selben Jahr (ohne die geprüfte)."""

    # (mittel_id, schlag_id) -> Anzahl Anwendungen
    anwendungen: dict[tuple[int, int], int] = field(default_factory=dict)
    # schlag_id -> Reinkupfer in kg/ha
    kupfer_kg_ha: dict[int, float] = field(default_factory=dict)


def kupfer_kg_ha(mittel: Mittel, aufwand_je_ha: float) -> float:
    if not mittel.kupfer_g_je_einheit:
        return 0.0
    return aufwand_je_ha * mittel.kupfer_g_je_einheit / 1000.0


def pruefe(
    anwendung: Anwendung,
    mittel: dict[int, Mittel],
    betriebsart: str,
    historie: Historie,
    kupfer_max_kg_ha: float | None,
) -> list[Meldung]:
    meldungen: list[Meldung] = []

    def fehler(text: str) -> None:
        meldungen.append(Meldung("fehler", text))

    def warnung(text: str) -> None:
        meldungen.append(Meldung("warnung", text))

    if not anwendung.anwender.strip():
        fehler("Der Anwender fehlt.")
    if not anwendung.flaeche_ha > 0:
        fehler("Die behandelte Fläche muss größer als 0 sein.")
    if not anwendung.posten:
        fehler("Es ist kein Mittel eingetragen.")
    if anwendung.bbch is None:
        warnung("Das BBCH-Stadium fehlt.")
    elif not 0 <= anwendung.bbch <= 99:
        fehler("Das BBCH-Stadium muss zwischen 0 und 99 liegen.")

    gesehen: set[int] = set()
    kupfer = 0.0
    lese_ab: date | None = None
    for p in anwendung.posten:
        m = mittel.get(p.mittel_id)
        if m is None:
            fehler(f"Unbekanntes Mittel (Nr. {p.mittel_id}).")
            continue
        if p.mittel_id in gesehen:
            fehler(f"{m.name} ist doppelt eingetragen.")
        gesehen.add(p.mittel_id)
        if not p.aufwand_je_ha > 0:
            fehler(f"Für {m.name} fehlt die Aufwandmenge.")
            continue
        if betriebsart == "bio" and not m.bio:
            fehler(f"{m.name} ist nicht als zulässig für den Ökolandbau gekennzeichnet.")
        if not m.zulassungsnr:
            warnung(f"Für {m.name} ist keine Zulassungsnummer hinterlegt.")
        if m.zulassung_bis and anwendung.datum > m.zulassung_bis:
            warnung(f"Die Zulassung von {m.name} endete am {m.zulassung_bis:%d.%m.%Y} "
                    "(Aufbrauchfrist prüfen).")
        vorschlag = aufwand_vorschlag(m, anwendung.bbch)
        if vorschlag and p.aufwand_je_ha > vorschlag * 1.05:
            warnung(f"{m.name}: {p.aufwand_je_ha:g} {m.einheit}/ha liegt über der "
                    f"hinterlegten Menge von {vorschlag:g} {m.einheit}/ha.")
        if m.max_anwendungen is not None:
            nummer = historie.anwendungen.get((m.id, anwendung.schlag_id), 0) + 1
            if nummer > m.max_anwendungen:
                warnung(f"{m.name}: Das ist die {nummer}. Anwendung auf diesem Schlag "
                        f"in diesem Jahr, erlaubt sind {m.max_anwendungen}.")
        kupfer += kupfer_kg_ha(m, p.aufwand_je_ha)
        if m.wartezeit_tage is not None:
            ab = anwendung.datum + timedelta(days=m.wartezeit_tage)
            lese_ab = ab if lese_ab is None else max(lese_ab, ab)

    if kupfer > 0:
        summe = historie.kupfer_kg_ha.get(anwendung.schlag_id, 0.0) + kupfer
        text = (f"Reinkupfer: {kupfer:.3f} kg/ha, im Jahr damit {summe:.3f} kg/ha auf diesem "
                "Schlag")
        if kupfer_max_kg_ha is not None and summe > kupfer_max_kg_ha:
            warnung(f"{text}, mehr als die eingestellte Grenze von {kupfer_max_kg_ha:g} kg/ha.")
        else:
            meldungen.append(Meldung("info", text + "."))
    if lese_ab:
        meldungen.append(Meldung("info", f"Wartezeit: Lese frühestens ab {lese_ab:%d.%m.%Y}."))
    return meldungen


def hat_fehler(meldungen: list[Meldung]) -> bool:
    return any(m.stufe == "fehler" for m in meldungen)

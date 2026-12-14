"""Weinbaukartei einlesen: die "Änderungsmeldung zur Fortführung der gemeinschaftlichen
Weinbaukartei" (Baden-Württemberg) als PDF.

Die Kartei gibt es nur als PDF. Es enthält echten Text (kein Bild), je Rebfläche eine Zeile:

    Musterdorf Ölberg 1234 000 00010/000 001 20 44 218 Bl. Spätburgunder 2002 15 64 2A

also Gemarkung und Lage, Gemarkungsnummer, Flur, Flurstück/Unternummer, Position,
Katasterfläche (ha a qm, ha fehlt oft), Sortenschlüssel und Sorte, Rodungs- und
Pflanzdatum (Jahr oder Tag), Nettorebfläche und Besitzform (1 Eigentum, 2 Pacht,
3 Sonstiges). Ein Flurstück mit mehreren Sorten oder Pflanzjahren steht mehrfach da, mit
fortlaufender Position. Gerodete Flächen haben keine Sorte.

Gespeichert wird das PDF nicht, nur die gelesenen Zeilen.
"""

from __future__ import annotations

import io
import re
from dataclasses import asdict, dataclass

BESITZFORMEN = {1: "Eigentum", 2: "Pacht", 3: "Sonstiges"}
MAX_PDF = 20 * 1024 * 1024

# Der feste Kern jeder Zeile: Gemarkungsnummer, Flur, Flurstück/Unternummer, Position
_KERN = re.compile(r"(?<!\d)(\d{4}) (\d{3}) (\d{5})/(\d{3}) (\d{3}) ")
# so sieht eine Zeile aus, die eine Rebfläche sein will, auch wenn sie nicht ganz passt
_KERN_LOCKER = re.compile(r"(?<!\d)\d{4} \d{1,3} \d{3,6}/\d{1,3} \d{1,3}(?: |$)")
_BESITZ = re.compile(r"([123])[A-Za-z]?")
_DATUM = re.compile(r"\d{2}\.\d{2}\.\d{4}")
_JAHR = re.compile(r"(?:19|20)\d{2}")
_PFLANZRECHT = re.compile(r"Pflanzrecht gültig bis (\d{2}\.\d{2}\.\d{4})")
_OHNE = "OHNE PFLANZRECHT"
MAX_ZEILE = 300        # echte Zeilen haben rund 90 Zeichen
MAX_TEXT = 2_000_000   # Zeichen im ganzen PDF
MAX_FLAECHEN = 3000    # mehr Rebflächen hat kein Betrieb


class KarteiFehler(ValueError):
    """Die Datei ließ sich nicht als Weinbaukartei lesen; der Text ist für den Anwender."""


@dataclass
class Rebflaeche:
    """Eine Zeile der Weinbaukartei: eine Position auf einem Flurstück."""
    gemarkung_nr: int
    flur: int
    zaehler: int
    nenner: int
    position: int
    ort: str                      # Gemarkung und Lage, wie sie in der Kartei stehen
    kataster_m2: int
    netto_m2: int
    besitzform: int
    sorte_schluessel: int | None = None
    sorte: str = ""
    los_nr: str = ""
    pflanzjahr: int | None = None
    pflanzdatum: str = ""         # JJJJ-MM-TT, wenn tagesgenau gemeldet
    rodungsdatum: str = ""
    pflanzrecht_bis: str = ""
    ohne_pflanzrecht: bool = False

    @property
    def flurstueck(self) -> str:
        """Flurstücksnummer, wie man sie spricht: 10 oder 11/2."""
        return f"{self.zaehler}/{self.nenner}" if self.nenner else str(self.zaehler)

    def als_dict(self) -> dict:
        return asdict(self)


@dataclass
class Kartei:
    jahr: int | None
    flaechen: list[Rebflaeche]
    # ob die Summe der bestockten Flächen zur im Anschreiben genannten Rebfläche passt
    # (None: im Text stand keine Summe)
    summe_stimmt: bool | None = None
    summe_genannt_m2: int | None = None

    @property
    def bestockt_m2(self) -> int:
        return sum(f.netto_m2 for f in self.flaechen if f.sorte)


def flurstueck_text(zaehler: int, nenner: int) -> str:
    return f"{zaehler}/{nenner}" if nenner else str(zaehler)


def _iso(datum: str) -> str:
    tag, monat, jahr = datum.split(".")
    return f"{jahr}-{monat}-{tag}"


def _flaeche(teile: list[str]) -> int:
    """ha a qm in Quadratmeter; ha fehlt, wenn die Fläche kleiner als ein Hektar ist."""
    zahlen = [int(t) for t in teile]
    if len(zahlen) == 2:
        zahlen = [0, *zahlen]
    ha, a, qm = zahlen
    if ha > 999 or a > 99 or qm > 99:
        raise ValueError("Fläche außerhalb des Möglichen")
    return ha * 10000 + a * 100 + qm


def _deute(kopf: dict, teile: list[str], netto_stellen: int) -> Rebflaeche:
    """Deutet die Spalten hinter der Position; ``netto_stellen``: Nettofläche mit oder ohne ha."""
    teile = list(teile)
    if len(teile) < netto_stellen + 2 or not all(t.isdigit() for t in teile[-netto_stellen:]):
        raise ValueError("Nettorebfläche fehlt")
    netto = teile[-netto_stellen:]
    teile = teile[:-netto_stellen]
    # davor: Pflanzdatum (Jahr oder Tag), davor gegebenenfalls das Rodungsdatum
    daten: list[str] = []
    while teile and (_DATUM.fullmatch(teile[-1]) or _JAHR.fullmatch(teile[-1])) and len(daten) < 2:
        daten.insert(0, teile.pop())
    # von vorn: Katasterfläche, dann Sortenschlüssel und Sorte oder ein Vermerk
    zahlen = []
    while teile and teile[0].isdigit():
        zahlen.append(teile.pop(0))
    text = " ".join(teile)
    ohne = text == _OHNE
    schluessel, sorte, los = None, "", ""
    if text and not ohne and len(teile) > 1 and teile[-1].isdigit():
        # hinter der Sorte steht die Los-Nr. (Spalte 6), wenn eine vergeben ist
        los, teile = teile[-1], teile[:-1]
        text = " ".join(teile)
    if text and not ohne:
        if len(zahlen) < 3:
            raise ValueError("Sortenschlüssel fehlt")
        if any(t.isdigit() for t in teile):
            raise ValueError("Zahl mitten im Sortennamen")
        schluessel, sorte = int(zahlen.pop()), text
        if not 0 < schluessel < 1000:
            raise ValueError("Sortenschlüssel außerhalb des Möglichen")
    if len(zahlen) not in (2, 3):
        raise ValueError("Katasterfläche nicht erkannt")
    f = Rebflaeche(
        **kopf, kataster_m2=_flaeche(zahlen), netto_m2=_flaeche(netto),
        sorte_schluessel=schluessel, sorte=sorte, los_nr=los, ohne_pflanzrecht=ohne)
    if sorte or ohne:
        pflanz = daten[-1] if daten else ""
        if len(daten) == 2:
            f.rodungsdatum = _iso(daten[0]) if _DATUM.fullmatch(daten[0]) else daten[0]
    else:  # keine Sorte: gerodet, das Datum ist das der Rodung
        pflanz = ""
        if len(daten) > 1:
            raise ValueError("zwei Daten ohne Sorte")
        if daten:
            f.rodungsdatum = _iso(daten[-1]) if _DATUM.fullmatch(daten[-1]) else daten[-1]
    if pflanz:
        if _DATUM.fullmatch(pflanz):
            f.pflanzdatum, f.pflanzjahr = _iso(pflanz), int(pflanz[-4:])
        else:
            f.pflanzjahr = int(pflanz)
    return f


def _lies_zeile(zeile: str) -> Rebflaeche:
    """Liest eine Zeile; ``ValueError``, wenn sie sich nicht eindeutig deuten lässt.

    Ob eine Fläche mit oder ohne Hektar dasteht, sagt die Zeile nicht ausdrücklich. Gibt
    es zwei Deutungen, gilt die, bei der die Nettorebfläche nicht größer ist als die
    Katasterfläche; bleibt es mehrdeutig, wird die Zeile abgelehnt statt geraten.
    """
    kern = _KERN.search(zeile)
    if kern is None:
        raise ValueError("Flurstückskennzeichen nicht erkannt")
    ort = zeile[:kern.start()].strip()
    teile = zeile[kern.end():].split()
    besitz = _BESITZ.fullmatch(teile[-1]) if teile else None
    if not ort or besitz is None:
        raise ValueError("Gemarkung oder Besitzform fehlt")
    kopf = {"gemarkung_nr": int(kern[1]), "flur": int(kern[2]), "zaehler": int(kern[3]),
            "nenner": int(kern[4]), "position": int(kern[5]), "ort": ort,
            "besitzform": int(besitz[1])}
    deutungen: list[Rebflaeche] = []
    for netto_stellen in (2, 3):
        try:
            deutungen.append(_deute(kopf, teile[:-1], netto_stellen))
        except ValueError:
            pass
    if len(deutungen) > 1:
        deutungen = [f for f in deutungen if f.netto_m2 <= f.kataster_m2]
    if len(deutungen) != 1:
        raise ValueError("nicht eindeutig lesbar")
    return deutungen[0]


def lies_text(text: str) -> Kartei:
    """Liest die Zeilen der Kartei aus dem Text des PDF.

    Jede Zeile, die wie eine Rebfläche aussieht, muss sich vollständig lesen lassen; sonst
    wird nichts übernommen. So fehlt nie unbemerkt eine Fläche.
    """
    if len(text) > MAX_TEXT:
        raise KarteiFehler("Die Datei enthält zu viel Text für eine Weinbaukartei.")
    zeilen = [" ".join(z.split()) for z in text.splitlines()]
    flaechen: dict[tuple[int, int, int, int, int], Rebflaeche] = {}
    letzte: Rebflaeche | None = None
    unlesbar: list[str] = []
    doppelt: list[str] = []
    i = 0
    while i < len(zeilen):
        zeile = zeilen[i]
        i += 1
        if len(zeile) > MAX_ZEILE:
            if _KERN_LOCKER.search(zeile[:MAX_ZEILE]):
                unlesbar.append(zeile)
            continue
        if _KERN_LOCKER.search(zeile):
            try:
                flaeche = _lies_zeile(zeile)
            except ValueError:
                # manchmal bricht das PDF eine Zeile um: mit der nächsten zusammen versuchen
                folge = zeilen[i] if i < len(zeilen) else ""
                try:
                    if not folge or len(folge) > MAX_ZEILE or _KERN_LOCKER.search(folge):
                        raise ValueError from None
                    flaeche = _lies_zeile(f"{zeile} {folge}")
                    i += 1
                except ValueError:
                    unlesbar.append(zeile)
                    letzte = None
                    continue
            schluessel = (flaeche.gemarkung_nr, flaeche.flur, flaeche.zaehler, flaeche.nenner,
                          flaeche.position)
            if schluessel in flaechen:
                doppelt.append(f"{flaeche.flurstueck} Pos. {flaeche.position}")
            flaechen[schluessel] = letzte = flaeche
            if len(flaechen) > MAX_FLAECHEN:
                raise KarteiFehler(f"Die Datei enthält mehr als {MAX_FLAECHEN} Rebflächen; "
                                   "das ist keine Weinbaukartei eines Betriebs.")
            continue
        recht = _PFLANZRECHT.search(zeile)
        if recht and letzte is not None:
            letzte.pflanzrecht_bis = _iso(recht[1])
    hilfe = (" An Ihren Daten wurde nichts geändert. Bitte die Datei an den Betreuer von "
             "Wine-Track weitergeben, damit das Einlesen angepasst wird.")
    if unlesbar:
        raise KarteiFehler(
            f"{len(unlesbar)} Zeile(n) der Kartei ließen sich nicht sicher lesen, zum Beispiel: "
            f"„{unlesbar[0][:120]}“." + hilfe)
    if doppelt:
        raise KarteiFehler(
            f"In der Kartei steht dieselbe Rebfläche mehrfach ({', '.join(doppelt[:5])})." + hilfe)
    if not flaechen:
        raise KarteiFehler(
            "In der Datei wurden keine Rebflächen gefunden. Erwartet wird die "
            "„Änderungsmeldung zur Fortführung der gemeinschaftlichen Weinbaukartei“ als PDF, "
            "so wie sie vom Weinbauinstitut kommt (nicht eingescannt).")
    jahr = re.search(r"Weinbaukartei\s+((?:19|20)\d{2})", text)
    kartei = Kartei(jahr=int(jahr[1]) if jahr else None,
                    flaechen=sorted(flaechen.values(), key=lambda f: (
                        f.gemarkung_nr, f.flur, f.zaehler, f.nenner, f.position)))
    # das Anschreiben nennt die bestockte Rebfläche: eine Probe, ob alles gelesen wurde
    genannt = sorted({int(ha) * 10000 + int(a) * 100 + int(qm)
                      for ha, a, qm in re.findall(r"(\d{1,3}) ha (\d{1,2}) a (\d{1,2}) qm",
                                                  text[:20000])})
    if genannt:
        kartei.summe_stimmt = kartei.bestockt_m2 in genannt
        kartei.summe_genannt_m2 = min(genannt, key=lambda g: abs(g - kartei.bestockt_m2))
    return kartei


def lies_pdf(inhalt: bytes) -> Kartei:
    if len(inhalt) > MAX_PDF:
        raise KarteiFehler("Die Datei ist zu groß.")
    if not inhalt.startswith(b"%PDF"):
        raise KarteiFehler("Das ist keine PDF-Datei.")
    from pypdf import PdfReader

    try:
        seiten = PdfReader(io.BytesIO(inhalt)).pages
        if len(seiten) > 200:
            raise KarteiFehler("Die Datei hat zu viele Seiten.")
        stuecke, laenge = [], 0
        for seite in seiten:
            stueck = seite.extract_text() or ""
            laenge += len(stueck)
            if laenge > MAX_TEXT:
                raise KarteiFehler("Die Datei enthält zu viel Text für eine Weinbaukartei.")
            stuecke.append(stueck)
    except KarteiFehler:
        raise
    except Exception:  # noqa: BLE001 - beschädigte PDF-Dateien scheitern auf viele Arten
        raise KarteiFehler(
            "Die PDF-Datei ließ sich nicht lesen. Ist es die Datei, wie sie vom "
            "Weinbauinstitut kam (nicht eingescannt, nicht beschädigt)?") from None
    return lies_text("\n".join(stuecke))

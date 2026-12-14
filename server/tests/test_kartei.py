"""Schlagkartei: Weinbaukartei einlesen, Flurstücke laden, teilen, Pachtverträge.

Gegen den echten Server; das Kataster ist ein Ersatz auf dem eigenen Rechner, die Kartei
eine kleine, für den Test erzeugte PDF-Datei mit erfundenen Flächen.
"""

from __future__ import annotations

import time
from datetime import date

import pytest
import requests

from testhilfen import (
    ADMIN,
    OST0,
    RING_A,
    kartei_pdf,
    rechteck,
    starte_kataster,
    starte_server,
)
from winetrack_server.asgi import einstellungen_aus_umgebung
from winetrack_server.db import Datenbank
from winetrack_server.flurstuecke import (
    QUELLE,
    FlurstueckFehler,
    anteile,
    bereite_vor,
    flaeche_m2,
    lade_flurstueck,
    teile,
)
from winetrack_server.geo import Polygon
from winetrack_server.kartei import KarteiFehler, lies_pdf, lies_text
from winetrack_server.kartei_seiten import pacht_hinweise
from winetrack_server.shapefile_io import schreibe_zip

TOKEN = {"X-Admin-Token": ADMIN}
G = 1234  # Gemarkungsnummer der erfundenen Flurstücke
ZEILEN = [
    "Musterdorf Ölberg 1234 000 00010/000 001 20 00 218 Bl. Spätburgunder 2002 15 00 2A",
    "B",
    "Musterdorf Ölberg 1234 000 00010/000 002 20 00 218 Bl. Spätburgunder 2014 5 00 2A",
    "Musterdorf Ölberg 1234 000 00011/002 001 10 00 3 Chardonnay 11.05.2022 10 00 1A",
    "Musterdorf Hang 1234 000 00012/000 001 8 83 05.05.2025 3 00 1A",
    "B",
    "Pflanzrecht gültig bis 31.07.2033*",
]
BESTOCKT = "0 ha 30 a 00 qm"
# Flurstück 10 und 11/2 liegen im Testschlag "12 Am Berg"; 12 kennt das Kataster nicht
KATASTER = {(G, 10, 0): rechteck(0, 0, 50, 40), (G, 11, 2): rechteck(50, 0, 100, 20)}
F10 = {"g": G, "f": 0, "z": 10, "n": 0}


@pytest.fixture
def kataster():
    with starte_kataster(KATASTER) as k:
        yield k


@pytest.fixture
def url(tmp_path, kataster):
    with starte_server(tmp_path, flurstueck_quelle=kataster.url) as adresse:
        antwort = requests.post(
            f"{adresse}/api/v1/schlaege/import", headers=TOKEN, timeout=20,
            files={"datei": ("s.zip", schreibe_zip([([RING_A], {"SCHLAGNR": "12",
                                                                "SCHLAGBEZ": "Am Berg"})]))},
            data={"antragsjahr": "2025"})
        assert antwort.ok, antwort.text
        yield adresse


def lies_ein(url, zeilen=ZEILEN, bestockt=BESTOCKT, vorschau=False, sitzung=None, jahr=2026):
    daten = {"aktion": "einlesen", **({"vorschau": "ja"} if vorschau else {})}
    return (sitzung or requests).post(
        f"{url}/kartei", data=daten, timeout=30, allow_redirects=False,
        files={"datei": ("kartei.pdf", kartei_pdf(zeilen, jahr, bestockt), "application/pdf")},
        **({} if sitzung else {"headers": TOKEN}))


def warte_auf_flurstuecke(url):
    for _ in range(300):
        stand = requests.get(f"{url}/kartei/status", headers=TOKEN, timeout=10).json()
        if not stand["laedt"]:
            return stand
        time.sleep(0.05)
    raise AssertionError("Flurstücke werden nicht fertig geladen")


@pytest.fixture
def eingelesen(url):
    assert lies_ein(url).status_code == 303
    assert warte_auf_flurstuecke(url) == {"gesamt": 3, "geladen": 2, "fehler": 1, "laedt": False}
    return url


def rebflaechen(tmp_path) -> dict[tuple[int, int, int], dict]:
    return {(r["zaehler"], r["nenner"], r["position"]): r
            for r in Datenbank(tmp_path / "winetrack.sqlite").liste_rebflaechen()}


def buero(url) -> requests.Session:
    for name, rolle in (("Anna", "chef"), ("Bernd", "buero")):
        requests.post(f"{url}/benutzer", headers=TOKEN, timeout=10, data={
            "aktion": "anlegen", "name": name, "rolle": rolle, "passwort": "passwort-123"})
    sitzung = requests.Session()
    antwort = sitzung.post(f"{url}/anmelden", timeout=10, allow_redirects=False,
                           data={"name": "Bernd", "passwort": "passwort-123"})
    assert antwort.status_code == 303
    return sitzung


# ------------------------------------------------- Weinbaukartei lesen

def test_zeilen_der_kartei():
    k = lies_text("\n".join([
        "Weinbaukartei 2026. Rebflächenstand",
        "- eine bestockte Rebfläche von 1 ha 53 a 41 qm",
        *ZEILEN,
        "Musterdorf Ölberg 1234 000 00020/000 001 3 98 OHNE PFLANZRECHT 2001 3 98 2A",
        "Musterdorf Am Hang (Süd) 1234 000 00021/000 001 1 19 66 285 Cabernet Cortis 17 2002 1 16 46 3A",
        "Andernorts Ölberg 5678 003 00007/001 004 9 58 53 Weißer Burgunder 2001 01.04.2022 6 95 1",
    ]))
    assert k.jahr == 2026 and len(k.flaechen) == 7 and k.summe_stimmt is True
    f = {(x.gemarkung_nr, x.zaehler, x.nenner, x.position): x for x in k.flaechen}
    a = f[(G, 10, 0, 1)]
    assert (a.ort, a.flurstueck, a.kataster_m2, a.netto_m2) == ("Musterdorf Ölberg", "10", 2000, 1500)
    assert (a.sorte_schluessel, a.sorte, a.pflanzjahr, a.besitzform) == (218, "Bl. Spätburgunder", 2002, 2)
    assert f[(G, 10, 0, 2)].netto_m2 == 500
    b = f[(G, 11, 2, 1)]
    assert (b.flurstueck, b.sorte, b.pflanzjahr, b.pflanzdatum, b.besitzform) == (
        "11/2", "Chardonnay", 2022, "2022-05-11", 1)
    gerodet = f[(G, 12, 0, 1)]  # keine Sorte: das Datum ist das der Rodung
    assert (gerodet.sorte, gerodet.rodungsdatum, gerodet.pflanzjahr, gerodet.pflanzrecht_bis,
            gerodet.kataster_m2, gerodet.netto_m2) == ("", "2025-05-05", None, "2033-07-31", 883, 300)
    ohne = f[(G, 20, 0, 1)]
    assert ohne.ohne_pflanzrecht and ohne.sorte == "" and ohne.pflanzjahr == 2001
    gross = f[(G, 21, 0, 1)]  # Flächen über einem Hektar, Los-Nr. hinter der Sorte
    assert (gross.kataster_m2, gross.netto_m2, gross.sorte, gross.los_nr, gross.besitzform) == (
        11966, 11646, "Cabernet Cortis", "17", 3)
    zwei = f[(5678, 7, 1, 4)]  # Rodungs- und Pflanzdatum, Flur 3
    assert (zwei.flur, zwei.flurstueck, zwei.rodungsdatum, zwei.pflanzdatum, zwei.pflanzjahr) == (
        3, "7/1", "2001", "2022-04-01", 2022)


def test_kartei_aus_pdf_und_was_abgelehnt_wird():
    k = lies_pdf(kartei_pdf(ZEILEN, bestockt=BESTOCKT))
    assert [x.sorte for x in k.flaechen] == ["Bl. Spätburgunder", "Bl. Spätburgunder",
                                             "Chardonnay", ""]
    assert k.summe_stimmt is True and k.bestockt_m2 == 3000
    assert lies_pdf(kartei_pdf(ZEILEN, bestockt="9 ha 99 a 99 qm")).summe_stimmt is False
    assert lies_pdf(kartei_pdf(ZEILEN)).summe_stimmt is None
    for inhalt, text in ((b"kein pdf", "keine PDF-Datei"), (b"%PDF-1.4 kaputt", "nicht lesen"),
                         (kartei_pdf(["nur Text"]), "keine Rebflächen"),
                         (kartei_pdf(["Musterdorf Ölberg 1234 000 00010/000 001 x y 2A"]),
                          "ließen sich nicht sicher lesen")):
        with pytest.raises(KarteiFehler, match=text):
            lies_pdf(inhalt)


# ------------------------------------------------------ Flächen rechnen

def test_teilen_und_anteile():
    quadrat = [Polygon(rechteck(0, 0, 40, 50))]
    a, b = sorted(teile([quadrat], ((OST0 + 10, 5400010.0), (OST0 + 10.0, 5400012.0))),
                  key=flaeche_m2)
    assert round(flaeche_m2(a)) == 500 and round(flaeche_m2(b)) == 1500
    # ein zweiter Schnitt teilt nur das Stück, in dem die Mitte der Linie liegt
    drei = teile([a, b], ((OST0 + 25, 5400000.0), (OST0 + 25, 5400001.0)))
    assert sorted(round(flaeche_m2(s)) for s in drei) == [500, 750, 750]
    # auch quer zur ersten Linie: links bleibt ganz, rechts wird oben und unten geteilt
    quer = teile([a, b], ((OST0 + 20, 5400020.0), (OST0 + 30, 5400020.0)))
    assert sorted(round(flaeche_m2(s)) for s in quer) == [500, 600, 900]
    # liegt die Mitte außerhalb, werden alle Stücke geteilt, die die Linie trifft
    alle = teile([a, b], ((OST0 - 30, 5400020.0), (OST0 - 20, 5400020.0)))
    assert len(alle) == 4
    for unsinn in (float("nan"), float("inf")):
        with pytest.raises(ValueError, match="ungültig"):
            teile([quadrat], ((unsinn, 5400000.0), (OST0 + 10, 5400010.0)))
    with pytest.raises(ValueError, match="trifft die Fläche nicht"):
        teile([quadrat], ((OST0 + 500, 5400000.0), (OST0 + 500, 5400010.0)))
    with pytest.raises(ValueError, match="zu dicht"):
        teile([quadrat], ((OST0 + 10, 5400000.0), (OST0 + 10.1, 5400000.0)))
    teile_von = anteile(quadrat, bereite_vor([("A", [Polygon(rechteck(0, 0, 10, 50))]),
                                              ("fern", [Polygon(rechteck(500, 0, 600, 50))])]))
    assert [(n, round(x, 2)) for n, x in teile_von] == [("A", 0.25)]


# --------------------------------------------------- Einlesen im Server

def test_vorschau_speichert_nichts(url, tmp_path, kataster):
    antwort = lies_ein(url, vorschau=True)
    assert antwort.status_code == 200
    assert "Vorschau, noch nichts übernommen" in antwort.text and "4 Rebflächen" in antwort.text
    assert "stimmt mit der im Anschreiben genannten" in antwort.text and "4 neu" in antwort.text
    assert rebflaechen(tmp_path) == {} and kataster.anfragen == []
    abweichend = lies_ein(url, bestockt="5 ha 00 a 00 qm", vorschau=True)
    assert "weicht von der im Anschreiben genannten ab (5,0000 ha)" in abweichend.text
    assert "trotz Warnung übernehmen" in abweichend.text
    # ohne Vorschau wird eine Kartei mit abweichender Summe nicht einfach übernommen
    abgelehnt = lies_ein(url, bestockt="5 ha 00 a 00 qm")
    assert abgelehnt.status_code == 400 and "Es wurde nichts übernommen" in abgelehnt.text
    assert rebflaechen(tmp_path) == {}
    bestaetigt = requests.post(
        f"{url}/kartei", headers=TOKEN, timeout=30, allow_redirects=False,
        data={"aktion": "einlesen", "bestaetigt": "ja"},
        files={"datei": ("k.pdf", kartei_pdf(ZEILEN, bestockt="5 ha 00 a 00 qm"))})
    assert bestaetigt.status_code == 303 and len(rebflaechen(tmp_path)) == 4


def test_einlesen_laedt_flurstuecke_und_ordnet_schlaege_zu(eingelesen, tmp_path, kataster):
    url = eingelesen
    assert sorted(kataster.anfragen) == [(G, 10, 0), (G, 11, 2), (G, 12, 0)]
    seite = requests.get(f"{url}/kartei", headers=TOKEN, timeout=20).text
    for text in ("Bl. Spätburgunder", "Chardonnay", "11/2", "12 Am Berg", "0,3000 ha",
                 "LGL Baden-Württemberg", "im Kataster nicht gefunden", "Pflanzrecht bis 31.07.2033",
                 "gerodet 05.05.2025", "1 Flurstück hat", "Pachtverträge", "<th>Besitz</th>",
                 "Vertrag fehlt", "Summe der gezeigten Rebflächen", "33,00"):
        assert text in seite, text
    r = rebflaechen(tmp_path)
    assert r[(10, 0, 1)]["gemarkung"] == "Musterdorf" and r[(10, 0, 1)]["flurstueck_geometrie"]
    assert r[(12, 0, 1)]["flurstueck_geometrie"] is None
    # noch einmal einlesen: nichts neu, schon geladene Flurstücke werden nicht noch einmal geholt
    kataster.anfragen.clear()
    antwort = lies_ein(url)
    assert "davon 0 neu, 0 geändert" in requests.utils.unquote(antwort.headers["location"])
    warte_auf_flurstuecke(url)
    assert kataster.anfragen == [(G, 12, 0)]
    einzeln = requests.get(f"{url}/kartei/flaeche", params={"id": r[(11, 2, 1)]["id"]},
                           headers=TOKEN, timeout=20).text
    assert "12 Am Berg (100 %)" in einzeln and "11.05.2022" in einzeln and "Eigentum" in einzeln


def test_eigene_angaben_bleiben_beim_erneuten_einlesen(eingelesen, tmp_path):
    url = eingelesen
    nummer = rebflaechen(tmp_path)[(10, 0, 1)]["id"]
    ziel = f"{url}/kartei/flaeche?id={nummer}"
    falsch = requests.post(ziel, headers=TOKEN, timeout=10, data={"zeilenbreite_m": "breit"})
    assert falsch.status_code == 400 and "Zeilenbreite" in falsch.text
    antwort = requests.post(ziel, headers=TOKEN, timeout=10, allow_redirects=False, data={
        "name": "Ölberg oben", "klon": "FR 52-86", "unterlage": "SO4", "zeilenbreite_m": "2,0",
        "stockabstand_m": "1,25", "erziehung": "Flachbogen", "bemerkung": "steil"})
    assert antwort.status_code == 303
    seite = requests.get(ziel, headers=TOKEN, timeout=10).text
    assert "Ölberg oben" in seite and "etwa 600 Stöcke" in seite  # 1500 m² / (2,0 × 1,25)
    # neue Kartei: Position 2 entfällt, die Sorte von 11/2 ist eine andere
    neu = ["Musterdorf Ölberg 1234 000 00010/000 001 20 00 218 Bl. Spätburgunder 2002 20 00 2A",
           "Musterdorf Ölberg 1234 000 00011/002 001 10 00 53 Weißer Burgunder 2027 10 00 1A"]
    antwort = lies_ein(url, neu, jahr=2027, bestockt=None)
    meldung = requests.utils.unquote(antwort.headers["location"])
    assert "0 neu, 2 geändert, 2 nicht mehr enthalten" in meldung
    r = rebflaechen(tmp_path)
    assert (r[(10, 0, 1)]["name"], r[(10, 0, 1)]["klon"], r[(10, 0, 1)]["netto_m2"]) == (
        "Ölberg oben", "FR 52-86", 2000)
    assert r[(11, 2, 1)]["sorte"] == "Weißer Burgunder" and r[(11, 2, 1)]["kartei_jahr"] == 2027
    assert r[(10, 0, 2)]["in_kartei"] == 0 and r[(12, 0, 1)]["in_kartei"] == 0
    assert "nicht mehr in der Kartei" in requests.get(f"{url}/kartei", headers=TOKEN,
                                                      timeout=20).text


def test_buero_sieht_die_kartei_aber_keine_pacht_und_aendert_nichts(eingelesen, tmp_path):
    url = eingelesen
    b = buero(url)
    seite = b.get(f"{url}/kartei", timeout=20)
    assert seite.status_code == 200 and "Bl. Spätburgunder" in seite.text
    for text in ("<th>Besitz</th>", "Pachtverträge", "Weinbaukartei einlesen", ">Pacht<",
                 ">Eigentum<"):
        assert text not in seite.text, text
    nummer = rebflaechen(tmp_path)[(10, 0, 1)]["id"]
    einzeln = b.get(f"{url}/kartei/flaeche?id={nummer}", timeout=20)
    assert einzeln.status_code == 200 and "Besitzform" not in einzeln.text
    assert "Vertrag anlegen" not in einzeln.text
    assert lies_ein(url, sitzung=b).status_code == 403
    assert b.post(f"{url}/kartei/flaeche?id={nummer}", data={"name": "x"},
                  timeout=10).status_code == 403
    for pfad in ("/pacht", "/pacht/vertrag", "/pacht/datei?id=1", "/kartei/teilen?g=1234&f=0&z=10&n=0"):
        assert b.get(url + pfad, timeout=10).status_code == 403, pfad
    assert requests.get(f"{url}/kartei", timeout=10).status_code == 401


# ------------------------------------------------------------- Teilen

def linie(x: float) -> dict:
    """Eine senkrechte Trennlinie bei ``x`` Metern (Flurstück 10 ist 50 m breit, 40 m hoch)."""
    return {"aktion": "linie", "x1": OST0 + x, "y1": 5400005.0, "x2": OST0 + x, "y2": 5400030.0}


def teile_auf(url, daten):
    return requests.post(f"{url}/kartei/teilen", params=F10, headers=TOKEN, data=daten,
                         timeout=20, allow_redirects=False)


def test_flurstueck_mit_zwei_sorten_teilen(eingelesen, tmp_path):
    url = eingelesen
    seite = requests.get(f"{url}/kartei/teilen", params=F10, headers=TOKEN, timeout=20).text
    assert "zwei Punkte antippen" in seite and "15,00" in seite and "5,00" in seite
    assert "Anteil auf der Karte" in seite and "Linie verschieben" in seite
    daneben = teile_auf(url, linie(300))
    assert daneben.status_code == 400 and "trifft die Fläche nicht" in daneben.text
    assert teile_auf(url, {"aktion": "linie"}).status_code == 400
    assert teile_auf(url, {"aktion": "zuordnen"}).status_code == 400

    assert teile_auf(url, linie(37.5)).status_code == 303
    r = rebflaechen(tmp_path)
    # das größere Stück gehört zur größeren Rebfläche der Kartei
    flaechen = {pos: round(sum(Polygon.aus_json(p).flaeche() for p in __import__("json").loads(
        r[(10, 0, pos)]["geometrie"]))) for pos in (1, 2)}
    assert flaechen == {1: 1500, 2: 500}
    seite = requests.get(f"{url}/kartei/teilen", params=F10, headers=TOKEN, timeout=20).text
    assert "Zuordnung speichern" in seite and "Hier teilen" not in seite
    assert "1: Bl. Spätburgunder" in seite  # die Karte nennt die Sorte, nicht "Stück 1"
    assert "noch nicht geteilt" not in requests.get(f"{url}/kartei", headers=TOKEN, timeout=20).text
    einzeln = requests.get(f"{url}/kartei/flaeche", params={"id": r[(10, 0, 2)]["id"]},
                           headers=TOKEN, timeout=20).text
    assert "auf der Karte gemessen 5,00 a" in einzeln

    # schon geteilt: keine weitere Linie; Zuordnung tauschen geht, Unsinn nicht
    assert teile_auf(url, linie(20)).status_code == 400
    assert teile_auf(url, {"aktion": "zuordnen", "stueck0": "1", "stueck1": "1"}).status_code == 400
    assert teile_auf(url, {"aktion": "zuordnen", "stueck0": "2", "stueck1": "1"}).status_code == 303
    getauscht = rebflaechen(tmp_path)
    assert getauscht[(10, 0, 1)]["geometrie"] == r[(10, 0, 2)]["geometrie"]

    # die letzte Linie zurücknehmen, neu ziehen, dann alles verwerfen
    assert teile_auf(url, {"aktion": "zurueck"}).status_code == 303
    assert rebflaechen(tmp_path)[(10, 0, 1)]["geometrie"] is None
    assert teile_auf(url, {"aktion": "zurueck"}).status_code == 400  # keine Linie mehr da
    assert teile_auf(url, linie(25)).status_code == 303
    assert teile_auf(url, {"aktion": "zuruecksetzen"}).status_code == 303
    assert rebflaechen(tmp_path)[(10, 0, 1)]["geometrie"] is None
    for unsinn in ("nan", "inf", "x"):
        assert teile_auf(url, {**linie(25), "x1": unsinn}).status_code == 400, unsinn


def test_drei_rebflaechen_brauchen_zwei_linien(url, tmp_path):
    drei = [
        "Musterdorf Ölberg 1234 000 00010/000 001 20 00 218 Bl. Spätburgunder 2002 10 00 2A",
        "Musterdorf Ölberg 1234 000 00010/000 002 20 00 3 Chardonnay 2014 6 00 2A",
        "Musterdorf Ölberg 1234 000 00010/000 003 20 00 41 Ruländer 2016 4 00 2A",
    ]
    assert lies_ein(url, drei, bestockt=None).status_code == 303
    warte_auf_flurstuecke(url)
    erste = teile_auf(url, linie(25))
    assert "1 von" not in erste.text and "2 von 3 Stücken" in requests.utils.unquote(
        erste.headers["location"])
    assert rebflaechen(tmp_path)[(10, 0, 1)]["geometrie"] is None  # noch nicht fertig
    seite = requests.get(f"{url}/kartei/teilen", params=F10, headers=TOKEN, timeout=20).text
    assert "Von vorn beginnen" in seite and "Letzte Linie zurücknehmen" in seite
    assert "gleichlaufend zur letzten Linie" in seite
    # eine falsche zweite Linie fertigstellen, zurücknehmen: der Stand nach der ersten bleibt
    assert teile_auf(url, linie(10)).status_code == 303
    assert rebflaechen(tmp_path)[(10, 0, 1)]["geometrie"] is not None
    assert teile_auf(url, {"aktion": "zurueck"}).status_code == 303
    assert rebflaechen(tmp_path)[(10, 0, 1)]["geometrie"] is None
    assert "2 von" not in seite and "1 ist gezogen" in requests.get(
        f"{url}/kartei/teilen", params=F10, headers=TOKEN, timeout=20).text
    assert teile_auf(url, linie(40)).status_code == 303
    r = rebflaechen(tmp_path)
    groessen = {pos: round(sum(Polygon.aus_json(p).flaeche() for p in __import__("json").loads(
        r[(10, 0, pos)]["geometrie"]))) for pos in (1, 2, 3)}
    assert groessen == {1: 1000, 2: 600, 3: 400}
    # ändert sich in der Kartei die Zahl der Rebflächen, gilt die alte Teilung nicht mehr
    assert lies_ein(url, drei[:2], bestockt=None).status_code == 303
    assert all(x["geometrie"] is None for x in rebflaechen(tmp_path).values())


def test_flurstueck_mit_einer_rebflaeche_wird_nicht_geteilt(eingelesen):
    antwort = requests.post(f"{eingelesen}/kartei/teilen", headers=TOKEN, timeout=10,
                            params={"g": G, "f": 0, "z": 11, "n": 2}, data=linie(75))
    assert antwort.status_code == 400 and "nur eine Rebfläche" in antwort.text
    assert requests.get(f"{eingelesen}/kartei/teilen", headers=TOKEN, timeout=10,
                        params={"g": G, "f": 0, "z": 99, "n": 0}).status_code == 404
    ohne = requests.get(f"{eingelesen}/kartei/teilen", headers=TOKEN, timeout=10,
                        params={"g": G, "f": 0, "z": 12, "n": 0})  # kein Umriss
    # eine verständliche Seite mit Rückweg, kein nacktes JSON
    assert ohne.status_code == 404 and "noch kein Umriss geladen" in ohne.text
    assert "◀ Zurück" in ohne.text and "<nav>" in ohne.text


# -------------------------------------------------------------- Pacht

VERTRAG = {"verpaechter": "Erika Mustermann", "anschrift": "Weg 1, 12345 Musterdorf",
           "telefon": "01234 5678", "email": "erika@example.org", "beginn": "1995-11-11",
           "ende": "2000-01-01", "kuendigung": "12 Monate", "pachtpreis": "8 € je Ar",
           "flurstueck": "1234-0-10-0", "aktion": "speichern"}


def speichere_vertrag(url, daten, datei=None, vertrag_id=None):
    return requests.post(f"{url}/pacht/vertrag", headers=TOKEN, data=daten, timeout=20,
                         params={"id": vertrag_id} if vertrag_id else None, allow_redirects=False,
                         files={"datei": datei} if datei else {"leer": ("", b"")})


def test_pachtvertrag_mit_datei(eingelesen, tmp_path):
    url = eingelesen
    seite = requests.get(f"{url}/pacht", headers=TOKEN, timeout=10).text
    assert "Pachtflächen ohne Vertrag" in seite and "flurstueck=1234-0-10-0" in seite
    pdf = kartei_pdf(["Pachtvertrag"])
    for falsch, text in (({"verpaechter": ""}, "Namen des Verpächters"),
                         ({"beginn": "2015-11-11", "ende": "2010-01-01"}, "vor dem Beginn"),
                         ({"flurstueck": "9-9-9-9"}, "nicht in der Kartei")):
        antwort = speichere_vertrag(url, {**VERTRAG, **falsch})
        assert antwort.status_code == 400 and text in antwort.text
    kein_pdf = speichere_vertrag(url, {**VERTRAG, "ende": ""}, ("v.pdf", b"<html>", "application/pdf"))
    assert kein_pdf.status_code == 400 and "als PDF-Datei" in kein_pdf.text
    # nach einer Fehlermeldung bleiben das Getippte und die angekreuzten Flurstücke stehen
    assert "noch einmal auswählen" in kein_pdf.text and 'value="Erika Mustermann"' in kein_pdf.text
    assert 'value="1234-0-10-0" checked' in kein_pdf.text
    assert Datenbank(tmp_path / "winetrack.sqlite").liste_pachtvertraege() == []

    assert speichere_vertrag(url, VERTRAG, ("Vertrag Mustermann.pdf", pdf, "application/pdf")
                             ).status_code == 303
    (v,) = Datenbank(tmp_path / "winetrack.sqlite").liste_pachtvertraege()
    assert v["flurstuecke"] == [(G, 0, 10, 0)] and v["datei_name"] == "Vertrag Mustermann.pdf"
    seite = requests.get(f"{url}/pacht", headers=TOKEN, timeout=10).text
    assert "Erika Mustermann" in seite and "abgelaufen" in seite and "01.01.2000" in seite
    assert "Pachtflächen ohne Vertrag" not in seite
    assert "no-store" in requests.get(f"{url}/pacht", headers=TOKEN, timeout=10).headers[
        "cache-control"]
    # ein Fehler beim Ändern löscht die Zuordnung der Flurstücke nicht
    falsch = speichere_vertrag(url, {**VERTRAG, "ende": "1990-01-01"}, vertrag_id=v["id"])
    assert falsch.status_code == 400 and 'value="1234-0-10-0" checked' in falsch.text
    assert Datenbank(tmp_path / "winetrack.sqlite").liste_pachtvertraege()[0]["flurstuecke"] == [
        (G, 0, 10, 0)]
    # weiterer Vertrag mit demselben Verpächter: Name und Anschrift sind vorbelegt
    kopie = requests.get(f"{url}/pacht/vertrag", params={"wie": v["id"]}, headers=TOKEN,
                         timeout=10).text
    assert 'value="Erika Mustermann"' in kopie and "Weg 1, 12345 Musterdorf" in kopie
    assert "schon im Vertrag mit Erika Mustermann" in kopie and "Neuer Pachtvertrag" in kopie
    datei = requests.get(f"{url}/pacht/datei", params={"id": v["id"]}, headers=TOKEN, timeout=10)
    assert datei.content == pdf and "attachment" in datei.headers["content-disposition"]
    assert datei.headers["content-type"] == "application/pdf"
    # in der Rebfläche und auf der Startseite steht der Vertrag, aber nur für den Chef
    nummer = rebflaechen(tmp_path)[(10, 0, 1)]["id"]
    assert "Pachtvertrag mit <b>Erika Mustermann</b>" in requests.get(
        f"{url}/kartei/flaeche?id={nummer}", headers=TOKEN, timeout=10).text
    start = requests.get(f"{url}/", headers={**TOKEN, "Accept": "text/html"}, timeout=20).text
    assert "Pachtvertrag mit <b>Erika Mustermann</b> ist am 01.01.2000 abgelaufen" in start
    b = buero(url)
    for pfad in ("/", "/kartei", f"/kartei/flaeche?id={nummer}"):
        assert "Mustermann" not in b.get(url + pfad, timeout=20).text, pfad
    assert b.get(f"{url}/pacht/datei?id={v['id']}", timeout=10).status_code == 403

    # ändern ohne neue Datei behält die alte; entfernen und löschen
    assert speichere_vertrag(url, {**VERTRAG, "ende": "", "flurstueck": "1234-0-11-2"},
                             vertrag_id=v["id"]).status_code == 303
    (v2,) = Datenbank(tmp_path / "winetrack.sqlite").liste_pachtvertraege()
    assert v2["datei_name"] and v2["ende"] == "" and v2["flurstuecke"] == [(G, 0, 11, 2)]
    assert "unbefristet" in requests.get(f"{url}/pacht", headers=TOKEN, timeout=10).text
    assert speichere_vertrag(url, {**VERTRAG, "datei_loeschen": "ja"},
                             vertrag_id=v["id"]).status_code == 303
    assert requests.get(f"{url}/pacht/datei", params={"id": v["id"]}, headers=TOKEN,
                        timeout=10).status_code == 404
    for unsinn in ("9" * 30, "abc", "-1"):
        assert requests.get(f"{url}/pacht/datei", params={"id": unsinn}, headers=TOKEN,
                            timeout=10).status_code == 404, unsinn
        assert requests.get(f"{url}/kartei/flaeche", params={"id": unsinn}, headers=TOKEN,
                            timeout=10).status_code == 404, unsinn
    assert speichere_vertrag(url, {"aktion": "loeschen", "verpaechter": "x"},
                             vertrag_id=v["id"]).status_code == 303
    assert Datenbank(tmp_path / "winetrack.sqlite").liste_pachtvertraege() == []
    assert requests.get(f"{url}/pacht/vertrag?id={v['id']}", headers=TOKEN,
                        timeout=10).status_code == 404


def test_hinweis_ein_halbes_jahr_vor_dem_ende(tmp_path):
    db = Datenbank(tmp_path / "w.sqlite")
    for name, ende in (("bald", "2027-03-01"), ("spaeter", "2028-01-01"), ("vorbei", "2026-11-30"),
                       ("unbefristet", "")):
        db.speichere_pachtvertrag(None, {"verpaechter": name, "ende": ende}, [])
    hinweise = pacht_hinweise(db, date(2026, 12, 14))
    assert [(v["verpaechter"], v["abgelaufen"]) for v in hinweise] == [("vorbei", True),
                                                                      ("bald", False)]


# ------------------------------------------------- Einstellung, Datenbank

def test_quelle_der_flurstuecke_aus_umgebung(tmp_path):
    basis = {"WINETRACK_ADMIN_TOKEN": "x" * 16, "WINETRACK_DATEN": str(tmp_path)}
    assert einstellungen_aus_umgebung(basis).flurstueck_quelle == QUELLE
    assert einstellungen_aus_umgebung({**basis, "WINETRACK_FLURSTUECK_QUELLE": "http://k/items"}
                                      ).flurstueck_quelle == "http://k/items"


def test_kataster_nicht_erreichbar_laesst_die_kartei_stehen(tmp_path):
    with starte_server(tmp_path) as url:  # Kataster zeigt ins Leere
        assert lies_ein(url).status_code == 303
        assert warte_auf_flurstuecke(url)["fehler"] == 3
        seite = requests.get(f"{url}/kartei", headers=TOKEN, timeout=20).text
        assert "Kataster zurzeit nicht erreichbar" in seite and "Noch einmal versuchen" in seite
        assert "urlopen" not in seite  # die technische Einzelheit steht nur im Protokoll
        assert "Bl. Spätburgunder" in seite


# ------------------------------------------- Strenge beim Lesen, Grenzen

K = "Musterdorf Ölberg 1234 000 00010/000 001 "


@pytest.mark.parametrize("zeile", [
    K + "20 00 218 Bl. Spätburgunder 2002 15 00",          # Besitzform fehlt
    K + "20 00 218 Bl. Spätburgunder 2002 15 00 4A",       # Besitzform gibt es nicht
    "Musterdorf Ölberg 1234 00 00010/000 001 20 00 218 Bl. Spätburgunder 2002 15 00 2A",  # Flur
    K + "20 00 Bl. Spätburgunder 2002 15 00 2A",           # Sortenschlüssel fehlt
    K + "20 00 218 Bl. Spätburgunder 2002 150 00 2A",      # 150 a gibt es nicht
    K + "20 00 05.05.2025 01.06.2025 3 00 1A",             # zwei Daten ohne Sorte
])
def test_zeile_die_nicht_ganz_passt_bricht_das_einlesen_ab(zeile):
    """Sonst fehlte eine Fläche unbemerkt und gälte als "nicht mehr in der Kartei"."""
    with pytest.raises(KarteiFehler, match="nicht sicher lesen.*nichts geändert"):
        lies_text(K + "20 00 3 Chardonnay 2002 15 00 2A".replace("001", "002") + "\n" + zeile)


def test_mehrdeutige_flaechen_werden_ueber_die_katasterflaeche_entschieden():
    def eine(rest):
        (f,) = lies_text(K + rest).flaechen
        return f

    # unbestockt ohne Datum: die Katasterfläche hat Hektar, die Nettofläche nicht
    f = eine("1 20 44 15 64 1A")
    assert (f.kataster_m2, f.netto_m2) == (12044, 1564)
    f = eine("8 83 3 00 1A")
    assert (f.kataster_m2, f.netto_m2) == (883, 300)
    # Los-Nr. ohne Pflanzjahr ist keine Hektarzahl
    f = eine("20 44 218 Bl. Spätburgunder 17 15 00 2A")
    assert (f.netto_m2, f.los_nr, f.sorte) == (1500, "17", "Bl. Spätburgunder")
    # eine vom PDF umbrochene Zeile wird wieder zusammengesetzt
    (g,) = lies_text(K + "20 00 218 Bl.\nSpätburgunder 2002 15 00 1A").flaechen
    assert (g.sorte, g.netto_m2, g.besitzform) == ("Bl. Spätburgunder", 1500, 1)


def test_doppelte_und_uebergrosse_karteien_werden_abgelehnt():
    with pytest.raises(KarteiFehler, match="mehrfach"):
        lies_text((K + "20 00 3 Chardonnay 2002 15 00 2A\n") * 2)
    viele = "\n".join(f"Musterdorf Ölberg 1234 000 {i:05d}/000 001 20 00 3 Chardonnay 2002 15 00 2A"
                      for i in range(1, 3200))
    with pytest.raises(KarteiFehler, match="mehr als 3000"):
        lies_text(viele)
    # eine sehr lange Zeile darf den Server nicht aufhalten
    beginn = time.monotonic()
    with pytest.raises(KarteiFehler):
        lies_text("x " + "1234 000 00010/000 001 " * 20000)
    assert time.monotonic() - beginn < 2
    with pytest.raises(KarteiFehler, match="zu viel Text"):
        lies_text("x" * 2_100_000)


def test_antwort_des_katasters_wird_nicht_getraut():
    ring = [list(p) for p in rechteck(0, 0, 10, 10)]

    def antwort(eigenschaften, geometrie=None):
        return lambda url: {"features": [{"properties": eigenschaften, "geometry": geometrie or {
            "type": "Polygon", "coordinates": [ring]}}]}

    basis = {"gemarkung_id": G, "zaehler": 10, "nenner": 0, "flurnummer": 0}
    assert round(flaeche_m2(lade_flurstueck((G, 0, 10, 0), "x", antwort(basis))["polygone"])) == 100
    # Gemarkung mit Landeskennung, Flurstück aus zwei Teilen
    zwei = {"type": "MultiPolygon", "coordinates": [[ring], [[list(p) for p in rechteck(20, 0, 30, 10)]]]}
    f = lade_flurstueck((G, 0, 10, 0), "x", antwort({**basis, "gemarkung_id": "081234"}, zwei))
    assert round(flaeche_m2(f["polygone"])) == 200
    schlecht = [
        antwort([]),                                                    # kein Verzeichnis
        antwort({**basis, "zaehler": 1e999}),                           # unendlich
        antwort(basis, {"type": "Point", "coordinates": [1, 2]}),      # keine Fläche
        antwort(basis, {"type": "Polygon", "coordinates": [[[float("nan"), 1], [2, 3], [4, 5]]]}),
        antwort(basis, {"type": "Polygon", "coordinates": [[[1, 1], [2, 2], [3, 3]]]}),  # nicht UTM
        antwort({**basis, "flurnummer": 7}),                            # andere Flur
        lambda url: {"type": "FeatureCollection"},
    ]
    for holer in schlecht:
        with pytest.raises(FlurstueckFehler):
            lade_flurstueck((G, 0, 10, 0), "x", holer)

    def abgebrochen(url):
        import http.client
        raise http.client.IncompleteRead(b"")

    with pytest.raises(FlurstueckFehler, match="nicht erreichbar"):
        lade_flurstueck((G, 0, 10, 0), "x", abgebrochen)


def test_geaenderte_sorte_hebt_die_teilung_auf_und_die_vorschau_sagt_es(eingelesen, tmp_path):
    url = eingelesen
    assert teile_auf(url, linie(37.5)).status_code == 303
    andere = [ZEILEN[0], ZEILEN[2].replace("218 Bl. Spätburgunder 2014", "3 Chardonnay 2027"),
              *ZEILEN[3:]]
    vorschau = lies_ein(url, andere, bestockt=None, vorschau=True)
    assert "Die Teilung auf der Karte wird dort aufgehoben" in vorschau.text
    assert "Sorte bisher Bl. Spätburgunder" in vorschau.text
    assert rebflaechen(tmp_path)[(10, 0, 1)]["geometrie"] is not None  # Vorschau ändert nichts
    antwort = lies_ein(url, andere, bestockt=None)
    assert "Teilung auf der Karte wurde aufgehoben bei Flurstück 10" in requests.utils.unquote(
        antwort.headers["location"])
    assert rebflaechen(tmp_path)[(10, 0, 1)]["geometrie"] is None


def test_unvollstaendige_datei_wird_nicht_einfach_uebernommen(eingelesen, tmp_path):
    """Eine Datei, in der die meisten bisherigen Rebflächen fehlen, ist wohl die falsche."""
    antwort = lies_ein(eingelesen, ZEILEN[3:4], bestockt=None)
    assert antwort.status_code == 400 and "3 von 4 bisherigen Rebflächen" in antwort.text
    assert all(r["in_kartei"] for r in rebflaechen(tmp_path).values())


def test_csv_und_buero_ohne_besitzform(eingelesen):
    url = eingelesen
    chef = requests.get(f"{url}/kartei.csv", headers=TOKEN, timeout=20)
    text = chef.content.decode("utf-8-sig")
    kopf, erste = text.splitlines()[0], text.splitlines()[1]
    assert kopf.endswith("Besitzform;Verpächter;Vertragsende") and "Pacht" in erste
    assert "Bl. Spätburgunder" in erste and "15,00" in erste and "12 Am Berg" in erste
    b = buero(url).get(f"{url}/kartei.csv", timeout=20).content.decode("utf-8-sig")
    assert "Besitzform" not in b and "Pacht" not in b and "Eigentum" not in b
    assert "Bl. Spätburgunder" in b


def test_speichern_und_weiter_und_getipptes_bleibt(eingelesen, tmp_path):
    url = eingelesen
    r = rebflaechen(tmp_path)
    erste, zweite = r[(10, 0, 1)]["id"], r[(10, 0, 2)]["id"]
    falsch = requests.post(f"{url}/kartei/flaeche?id={erste}", headers=TOKEN, timeout=10,
                           data={"name": "Oben", "zeilenbreite_m": "200", "klon": "FR 52-86"})
    assert falsch.status_code == 400 and "nicht 200" in falsch.text
    assert 'value="200"' in falsch.text and 'value="FR 52-86"' in falsch.text
    weiter = requests.post(f"{url}/kartei/flaeche?id={erste}", headers=TOKEN, timeout=10,
                           allow_redirects=False,
                           data={"klon": "FR 52-86", "zeilenbreite_m": "2,0", "weiter": zweite})
    assert weiter.status_code == 303 and f"id={zweite}&" in weiter.headers["location"]
    seite = requests.get(f"{url}/kartei/flaeche?id={zweite}", headers=TOKEN, timeout=10).text
    assert '<option value="FR 52-86">' in seite and "Rebfläche 2 von 4" in seite


def test_zu_grosse_datei_wird_beim_lesen_abgebrochen(url):
    """Auch ohne Angabe der Länge (stückweise gesendet) wird nicht alles in den Speicher geholt."""
    def stuecke():
        grenze = b"--g\r\n"
        yield (grenze + b'Content-Disposition: form-data; name="aktion"\r\n\r\neinlesen\r\n'
               + grenze + b'Content-Disposition: form-data; name="datei"; filename="k.pdf"\r\n'
               b"Content-Type: application/pdf\r\n\r\n%PDF-")
        for _ in range(21):
            yield b"0" * (1024 * 1024)
        yield b"\r\n--g--\r\n"

    antwort = requests.post(f"{url}/kartei", headers={
        **TOKEN, "Content-Type": "multipart/form-data; boundary=g"}, data=stuecke(), timeout=60)
    assert antwort.status_code == 400 and "Die Datei ist zu groß" in antwort.text


def test_lader_ueberlebt_fehler_und_holt_spaeter_dazugekommene(tmp_path, monkeypatch):
    from winetrack_server import kartei_seiten
    from winetrack_server.dienste import Einstellungen

    db = Datenbank(tmp_path / "w.sqlite")
    cfg = Einstellungen(daten_verzeichnis=tmp_path, geraete_schluessel={}, admin_token="x" * 16)

    def zeile(nummer):
        return {**lies_text(K.replace("00010", f"{nummer:05d}")
                            + "20 00 3 Chardonnay 2002 15 00 2A").flaechen[0].als_dict()}

    db.uebernimm_kartei([zeile(1), zeile(2), zeile(3)], 2026)
    geholt = []

    def lade(schluessel, basis):
        geholt.append(schluessel[2])
        if schluessel[2] == 1:
            # während des Ladens kommt eine weitere Kartei mit einem neuen Flurstück dazu
            db.uebernimm_kartei([zeile(1), zeile(2), zeile(3), zeile(4)], 2026)
        if schluessel[2] == 2:
            raise RuntimeError("damit rechnet niemand")
        return {"kennzeichen": "", "gemarkung": "Musterdorf", "gemeinde": "",
                "amtliche_flaeche_m2": 2000.0, "polygone": [Polygon(rechteck(0, 0, 50, 40))]}

    monkeypatch.setattr(kartei_seiten, "lade_flurstueck", lade)
    lader = kartei_seiten.FlurstueckLader(db, cfg)
    lader._arbeite()
    assert geholt == [1, 2, 3, 4] and lader.laeuft is False
    assert db.flurstueck_stand() == {"gesamt": 4, "geladen": 3, "fehler": 1}
    # ist das Kataster nicht erreichbar, hört der Lauf nach drei Versuchen auf
    db2 = Datenbank(tmp_path / "w2.sqlite")
    db2.uebernimm_kartei([zeile(n) for n in range(1, 9)], 2026)
    versuche = []

    def weg(schluessel, basis):
        versuche.append(schluessel)
        raise FlurstueckFehler("Kataster zurzeit nicht erreichbar, später noch einmal versuchen")

    monkeypatch.setattr(kartei_seiten, "lade_flurstueck", weg)
    kartei_seiten.FlurstueckLader(db2, cfg)._arbeite()
    assert len(versuche) == 3 and db2.flurstueck_stand()["fehler"] == 8


def test_menuepunkt_heisst_rebflaechen(eingelesen):
    start = requests.get(f"{eingelesen}/", headers={**TOKEN, "Accept": "text/html"}, timeout=20).text
    assert '<a href="/kartei" class="">Rebflächen</a>' in start and "Schlagkartei" not in start
    seite = requests.get(f"{eingelesen}/kartei", headers=TOKEN, timeout=20).text
    assert "<h2>Rebflächen</h2>" in seite and "Schlagkartei" not in seite
    datei = requests.get(f"{eingelesen}/kartei.csv", headers=TOKEN, timeout=20)
    assert 'filename="rebflaechen.csv"' in datei.headers["content-disposition"]


# ---------------------------------------------------------------- Bio

def test_bio_stand_mit_und_ohne_umstellungsdatum():
    from winetrack_server.kartei_seiten import bio_stand

    heute = date(2026, 12, 14)
    assert bio_stand(0, "", heute)["art"] == "" and bio_stand(0, "2020-01-01", heute)["art"] == ""
    assert bio_stand(1, "", heute) == {"art": "bio", "text": "Bio", "bio_ab": ""}
    laeuft = bio_stand(1, "2025-03-01", heute)
    assert laeuft["art"] == "umstellung" and laeuft["bio_ab"] == "2028-03-01"
    assert laeuft["text"] == "in Umstellung seit 01.03.2025, Bio ab 01.03.2028"
    fertig = bio_stand(1, "2023-12-14", heute)  # genau drei Jahre später
    assert fertig["art"] == "bio" and "Umstellung begonnen 14.12.2023" in fertig["text"]
    assert bio_stand(1, "2023-12-15", heute)["art"] == "umstellung"
    assert bio_stand(1, "2024-02-29", heute)["bio_ab"] == "2027-02-28"  # Schalttag
    assert bio_stand(1, "unsinn", heute)["art"] == "bio"


def test_bio_markierung_setzen_auch_fuer_mehrere_flaechen(eingelesen, tmp_path):
    url = eingelesen
    r = rebflaechen(tmp_path)
    erste = r[(10, 0, 1)]["id"]
    ziel = f"{url}/kartei/flaeche?id={erste}"
    # ein Umstellungsdatum ohne Bio-Haken ergibt keinen Sinn; das Getippte bleibt stehen
    falsch = requests.post(ziel, headers=TOKEN, timeout=10, data={"umstellung_seit": "2000-01-01"})
    assert falsch.status_code == 400 and "Haken bei „Bio“" in falsch.text
    assert 'value="2000-01-01"' in falsch.text
    assert requests.post(ziel, headers=TOKEN, timeout=10, data={
        "bio": "ja", "umstellung_seit": "kein Datum"}).status_code == 400

    # nur diese Rebfläche, Umstellung lange her: Bio
    assert requests.post(ziel, headers=TOKEN, timeout=10, allow_redirects=False, data={
        "bio": "ja", "umstellung_seit": "2000-01-01", "klon": "FR 52-86"}).status_code == 303
    r = rebflaechen(tmp_path)
    assert (r[(10, 0, 1)]["bio"], r[(10, 0, 1)]["umstellung_seit"], r[(10, 0, 2)]["bio"]) == (
        1, "2000-01-01", 0)
    seite = requests.get(ziel, headers=TOKEN, timeout=10).text
    assert "Bio (Umstellung begonnen 01.01.2000)" in seite and 'name="bio" value="ja" checked' in seite
    liste = requests.get(f"{url}/kartei", headers=TOKEN, timeout=20).text
    assert liste.count('<span class="bio bio"') == 1 and "· Bio 0,1500 ha" in liste
    assert 'data-filter="bio"' in liste

    # für das ganze Flurstück, ohne die übrigen eigenen Angaben der anderen zu ändern
    assert requests.post(ziel, headers=TOKEN, timeout=10, allow_redirects=False, data={
        "bio": "ja", "umstellung_seit": "2000-01-01", "klon": "FR 52-86",
        "bio_fuer": "flurstueck"}).status_code == 303
    r = rebflaechen(tmp_path)
    assert (r[(10, 0, 2)]["bio"], r[(10, 0, 2)]["klon"], r[(11, 2, 1)]["bio"]) == (1, "", 0)

    # für alle Rebflächen des Betriebs, mit einem Datum weit in der Zukunft: in Umstellung
    assert requests.post(ziel, headers=TOKEN, timeout=10, allow_redirects=False, data={
        "bio": "ja", "umstellung_seit": "2999-01-01", "bio_fuer": "alle"}).status_code == 303
    r = rebflaechen(tmp_path)
    assert {x["bio"] for x in r.values()} == {1}
    assert {x["umstellung_seit"] for x in r.values()} == {"2999-01-01"}
    liste = requests.get(f"{url}/kartei", headers=TOKEN, timeout=20).text
    assert liste.count('<span class="bio umstellung"') == 4 and "in Umstellung 0,3000 ha" in liste
    text = requests.get(f"{url}/kartei.csv", headers=TOKEN, timeout=20).content.decode("utf-8-sig")
    assert "Bio;Umstellung seit;Bio ab" in text.splitlines()[0]
    assert "in Umstellung;01.01.2999;01.01.3002" in text.splitlines()[1]

    # wieder abschalten für alle; die neue Kartei lässt die Markierung stehen (eigene Angabe)
    assert requests.post(ziel, headers=TOKEN, timeout=10, allow_redirects=False, data={
        "bio": "ja", "bio_fuer": "alle"}).status_code == 303
    assert lies_ein(url).status_code == 303
    assert {x["bio"] for x in rebflaechen(tmp_path).values()} == {1}
    assert requests.post(ziel, headers=TOKEN, timeout=10, allow_redirects=False,
                         data={"bio_fuer": "alle"}).status_code == 303
    assert {x["bio"] for x in rebflaechen(tmp_path).values()} == {0}
    # das Büro sieht die Markierung, ändert sie aber nicht
    b = buero(url)
    assert b.post(ziel, data={"bio": "ja"}, timeout=10).status_code == 403


def test_bestehende_datenbank_bekommt_die_bio_spalten(tmp_path):
    import sqlite3

    pfad = tmp_path / "alt.sqlite"
    Datenbank(pfad)
    with sqlite3.connect(pfad) as con:  # Stand vor dieser Version: ohne die beiden Spalten
        con.execute("ALTER TABLE rebflaechen DROP COLUMN bio")
        con.execute("ALTER TABLE rebflaechen DROP COLUMN umstellung_seit")
    db = Datenbank(pfad)
    db.uebernimm_kartei([lies_text(K + "20 00 3 Chardonnay 2002 15 00 2A").flaechen[0].als_dict()],
                        2026)
    (r,) = db.liste_rebflaechen()
    assert (r["bio"], r["umstellung_seit"]) == (0, "")
    assert db.setze_bio(True, "2025-01-01") == 1
    assert db.liste_rebflaechen()[0]["bio"] == 1

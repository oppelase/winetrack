"""Fälle aus dem Betriebsalltag: Nachfüllen, Flächenimport mitten in der Saison, Beacon-Wechsel,
Sammelerfassung, Korrektur von Hand, Festschreiben, Karte und Lebenszeichen."""

import csv
import io
import re
import sqlite3
import time
from pathlib import Path

import pytest
import requests

from testhilfen import (
    ADMIN,
    RING_A,
    RING_B,
    RING_C,
    SCHLUESSEL,
    T0,
    Spur,
    starte_server,
    warte_auf_auswertung,
)
from winetrack_server.auswertung import Parameter, erkenne_einsaetze
from winetrack_server.db import Datenbank
from winetrack_server.dienste import Einstellungen, raeume_auf, verarbeite_upload
from winetrack_server.shapefile_io import schreibe_zip

ANMELDUNG = ("buero", ADMIN)
SPRITZE, MULCHER, LAUB = "aa:bb:cc:00:00:09", "aa:bb:cc:00:00:08", "aa:bb:cc:00:00:07"
THOMAS = "aa:bb:cc:00:00:01"
ZEITRAUM = {"von": "2025-01-01", "bis": "2026-12-31"}
FLAECHEN = [([RING_A], {"SCHLAGNR": "12", "SCHLAGBEZ": "Am Berg"}),
            ([RING_B], {"SCHLAGNR": "13", "SCHLAGBEZ": "Im Tal"}),
            ([RING_C], {"SCHLAGNR": "20", "SCHLAGBEZ": "Hinterm Wald"})]


def post(url, pfad, daten, **zusatz):
    return requests.post(url + pfad, auth=ANMELDUNG, data=daten, timeout=20,
                         allow_redirects=False, **zusatz)


def get(url, pfad, **params):
    return requests.get(url + pfad, auth=ANMELDUNG, params=params, timeout=20)


def importiere(url, jahr=2025):
    antwort = requests.post(url + "/api/v1/schlaege/import", auth=ANMELDUNG, timeout=20,
                            files={"datei": ("s.zip", schreibe_zip(FLAECHEN))},
                            data={"antragsjahr": str(jahr)})
    assert antwort.ok, antwort.text
    return antwort.json()


def lade_hoch(url, spur, device="schlepper1"):
    antwort = requests.post(url + "/api/v1/logs", data=spur.jsonl(), timeout=20,
                            headers={"X-Device": device, "X-Api-Key": SCHLUESSEL[device]})
    assert antwort.json()["status"] == "ok", antwort.text


def einsaetze(url):
    warte_auf_auswertung(url)  # Neuauswertungen laufen im Hintergrund
    return get(url, "/api/v1/einsaetze").json()


def offen(url):
    warte_auf_auswertung(url)
    seite = get(url, "/pflanzenschutz", **ZEITRAUM).text
    return re.findall(r'name="auswahl" value="([^"]+)"', seite)


def schlag_id(url, kennung, jahr=2025):
    return str(next(s["id"] for s in get(url, "/api/v1/schlaege").json()
                    if s["kennung"] == kennung and s["antragsjahr"] == jahr))


def meldungen(antwort):
    return re.findall(r'class="m-\w+">([^<]+)', antwort.text)


_DATEN: dict[str, Path] = {}


def url_daten(url: str) -> Path:
    """Datenordner des Testservers, um in der Datenbank nachzusehen."""
    return _DATEN[url]


@pytest.fixture
def url(tmp_path):
    with starte_server(tmp_path, betriebsart="bio") as adresse:
        _DATEN[adresse] = tmp_path
        importiere(adresse)
        for beacon in ({"adresse": SPRITZE, "typ": "geraet", "name": "Spritze",
                        "arbeitsgang": "Pflanzenschutz"},
                       {"adresse": THOMAS, "typ": "fahrer", "name": "Thomas"}):
            assert post(adresse, "/beacons", beacon).status_code == 303
        assert post(adresse, "/mittel", {
            "name": "Kupfer 50", "zulassungsnr": "000000-00", "einheit": "kg",
            "grundaufwand_je_ha": "2", "max_anwendungen": "3", "wartezeit_tage": "21",
            "kupfer_g_je_einheit": "500", "bio": "1", "aktiv": "1"}).status_code == 303
        yield adresse


def kupfer_id(url):
    return re.findall(r"/mittel\?id=(\d+)", get(url, "/mittel").text)[-1]


def eintrag(url, kennung, datum, jahr=2025, **zusatz):
    return {"schlag_id": schlag_id(url, kennung, jahr), "datum": datum, "beginn": "08:00",
            "ende": "09:00", "flaeche_ha": "2", "anwender": "Thomas", "bbch": "15",
            "mittel_1": kupfer_id(url), "aufwand_1": "2", **zusatz}


# -------------------------------------------------------------- Pflanzenschutz

def test_nachfuellen_am_hof_ergibt_eine_spritzung(url):
    spur = Spur(10, -4)
    spur.beacons = (THOMAS, SPRITZE)
    spur.bearbeite(10, 20).fahre(-400, -400, v=4).stehe(400).fahre(22, -4, v=4).bearbeite(22, 32)
    lade_hoch(url, spur)
    assert len([e for e in einsaetze(url) if e["schlag_kennung"] == "12"]) == 2  # zwei Einsätze
    (schluessel,) = offen(url)                                                   # eine Spritzung
    assert "(2 Teile)" in get(url, "/pflanzenschutz", **ZEITRAUM).text

    device, zeit = schluessel.split("|")
    seite = get(url, "/pflanzenschutz/eintrag", device=device, zeit=zeit).text
    beginn, ende = (re.search(rf'name="{n}" value="(\d\d:\d\d)"', seite).group(1)
                    for n in ("beginn", "ende"))
    erster, zweiter = sorted((e for e in einsaetze(url) if e["schlag_kennung"] == "12"),
                             key=lambda e: e["start"])
    assert (beginn, ende) == (erster["start_text"], zweiter["ende_text"])  # deckt beide Teile ab
    f = eintrag(url, "12", "2025-11-12", device=device, beginn=beginn, ende=ende,
                aktion="bestaetigen")
    assert post(url, "/pflanzenschutz/eintrag", f).status_code == 303
    assert offen(url) == []
    pruefung = post(url, "/pflanzenschutz/eintrag", eintrag(url, "12", "2025-11-20"))
    assert "im Jahr damit 2.000 kg/ha" in pruefung.text  # 1 kg bisher + 1 kg jetzt, nicht 3


def test_kupfer_und_anzahl_zaehlen_ueber_den_flaechenimport_hinweg(url):
    for tag in ("2026-04-20", "2026-05-02"):  # noch mit den Flächen von 2025
        assert post(url, "/pflanzenschutz/eintrag",
                    eintrag(url, "12", tag, aktion="bestaetigen")).status_code == 303
    importiere(url, 2026)  # neuer Antrag: derselbe Schlag bekommt eine neue Nummer
    assert schlag_id(url, "12", 2026) != schlag_id(url, "12", 2025)
    for tag, erwartet in (("2026-05-20", "3.000 kg/ha"), ("2026-06-01", "4.000 kg/ha")):
        f = eintrag(url, "12", tag, 2026, aktion="bestaetigen")
        hinweise = meldungen(post(url, "/pflanzenschutz/eintrag", {**f, "aktion": "pruefen"}))
        assert any(erwartet in h for h in hinweise), hinweise
        assert post(url, "/pflanzenschutz/eintrag", f).status_code == 303
    letzte = meldungen(post(url, "/pflanzenschutz/eintrag", eintrag(url, "12", "2026-06-10", 2026)))
    assert any("5. Anwendung" in h for h in letzte), letzte
    # ein anderer Schlag zählt für sich
    andere = meldungen(post(url, "/pflanzenschutz/eintrag", eintrag(url, "13", "2026-06-10", 2026)))
    assert any("im Jahr damit 1.000 kg/ha" in h for h in andere), andere


def test_bbch_vom_schlag_gilt_auch_nach_neuem_antragsjahr(url):
    post(url, "/bbch", {"datum": "2026-05-18", "schlag_id": schlag_id(url, "12"), "bbch": "57"})
    importiere(url, 2026)
    f = eintrag(url, "12", "2026-05-20", 2026, bbch="")
    assert "Vorschlag: BBCH 57 (Eintrag für den Schlag" in post(
        url, "/pflanzenschutz/eintrag", f).text


def test_jahresbilanz_je_schlag(url):
    for kennung, tag in (("12", "2025-06-01"), ("12", "2025-06-10"), ("13", "2025-06-01")):
        assert post(url, "/pflanzenschutz/eintrag",
                    eintrag(url, kennung, tag, aktion="bestaetigen")).status_code == 303
    seite = get(url, "/bilanz", jahr="2025").text
    assert "2,000" in seite and "01.07.2025" in seite and "2× Kupfer 50" in seite
    text = get(url, "/bilanz.csv", jahr="2025").content.decode("utf-8-sig")
    zeilen = list(csv.reader(io.StringIO(text), delimiter=";"))
    assert zeilen[1][:6] == ["2025", "12", "Am Berg", "2", "2,000", "2025-06-10"]
    assert zeilen[1][6] == "2025-07-01" and len(zeilen) == 3
    assert "Keine bestätigten Anwendungen" in get(url, "/bilanz", jahr="2024").text
    assert get(url, "/bilanz", jahr="abc").status_code == 400


def test_sammelerfassung_fuer_mehrere_schlaege(url):
    post(url, "/bbch", {"datum": "2025-11-10", "schlag_id": "", "bbch": "65"})
    spur = Spur(10, -4)
    spur.beacons = (THOMAS, SPRITZE)
    spur.bearbeite(10, 30).fahre(150, -50, v=5).fahre(1010, -50, v=5).bearbeite(1010, 1030)
    lade_hoch(url, spur)
    auswahl = offen(url)
    assert len(auswahl) == 2

    assert post(url, "/pflanzenschutz/sammel", {"aktion": "pruefen"}).status_code == 400
    assert post(url, "/pflanzenschutz/sammel", {"auswahl": auswahl}).status_code == 400  # kein Mittel
    mischung = {"auswahl": auswahl, "mittel_1": kupfer_id(url), "aufwand_1": ""}
    pruefung = post(url, "/pflanzenschutz/sammel", {**mischung, "aktion": "pruefen"})
    assert pruefung.status_code == 200 and pruefung.text.count(">bereit<") == 2
    assert "Reinkupfer: 1.000 kg/ha" in pruefung.text and offen(url) == auswahl  # nur geprüft

    fertig = post(url, "/pflanzenschutz/sammel", {**mischung, "aktion": "bestaetigen"})
    assert "2 Einträge bestätigt" in fertig.text and offen(url) == []
    a, b = get(url, "/api/v1/pflanzenschutz.json").json()
    assert {a["schlag"], b["schlag"]} == {"12", "20"}
    assert a["anwender"] == "Thomas" and a["bbch"] == 65
    assert a["mittel"][0]["aufwand_je_ha"] == 2 and a["mittel"][0]["menge_gesamt"] == 4
    # erneutes Absenden derselben Auswahl legt nichts doppelt an
    post(url, "/pflanzenschutz/sammel", {**mischung, "aktion": "bestaetigen"})
    assert len(get(url, "/api/v1/pflanzenschutz.json").json()) == 2


def test_grosszuegiges_ende_verdeckt_nicht_die_spritzung_auf_dem_naechsten_schlag(url):
    """Wer das Ende aufrundet, darf damit nicht den folgenden Schlag aus der Liste nehmen."""
    spur = Spur(10, -4)
    spur.beacons = (THOMAS, SPRITZE)
    spur.bearbeite(10, 30).fahre(150, -50, v=5).fahre(1010, -50, v=5).bearbeite(1010, 1030)
    lade_hoch(url, spur)
    erster, zweiter = sorted(offen(url), key=lambda s: int(s.split("|")[1]))
    device, zeit = erster.split("|")
    seite = get(url, "/pflanzenschutz/eintrag", device=device, zeit=zeit).text
    assert "<option value=\"" + schlag_id(url, "12") + "\" selected" in seite
    beginn = re.search(r'name="beginn" value="(\d\d:\d\d)"', seite).group(1)
    f = eintrag(url, "12", "2025-11-12", device=device, beginn=beginn, ende="23:00",
                aktion="bestaetigen")
    assert post(url, "/pflanzenschutz/eintrag", f).status_code == 303
    assert offen(url) == [zweiter]  # Schlag 20 ist weiterhin zu erfassen

    # stimmt der Schlag im Eintrag nicht mit dem Einsatz überein, bleibt der Einsatz offen
    device, zeit = zweiter.split("|")
    seite = get(url, "/pflanzenschutz/eintrag", device=device, zeit=zeit).text
    beginn, ende = (re.search(rf'name="{n}" value="(\d\d:\d\d)"', seite).group(1)
                    for n in ("beginn", "ende"))
    falsch = eintrag(url, "13", "2025-11-12", device=device, beginn=beginn, ende=ende,
                     aktion="bestaetigen")
    assert post(url, "/pflanzenschutz/eintrag", falsch).status_code == 303
    assert offen(url) == [zweiter]
    assert "Stimmt der Schlag nicht" in seite


def test_sammelerfassung_mit_fehler_wird_entwurf(url):
    spur = Spur(10, -4)
    spur.beacons = (SPRITZE,)  # kein Fahrer erkannt: der Anwender fehlt
    spur.bearbeite(10, 30)
    lade_hoch(url, spur)
    mischung = {"auswahl": offen(url), "mittel_1": kupfer_id(url)}
    pruefung = post(url, "/pflanzenschutz/sammel", {**mischung, "aktion": "pruefen"})
    assert "Der Anwender fehlt" in pruefung.text and "wird Entwurf" in pruefung.text
    fertig = post(url, "/pflanzenschutz/sammel", {**mischung, "aktion": "bestaetigen"})
    assert "1 als Entwurf gespeichert" in fertig.text
    assert get(url, "/api/v1/pflanzenschutz.json").json() == []
    assert "Bearbeiten" in get(url, "/pflanzenschutz", **ZEITRAUM).text


def test_spritzen_ueber_mitternacht(url):
    f = eintrag(url, "12", "2025-06-01", beginn="22:30", ende="01:15", aktion="bestaetigen")
    assert post(url, "/pflanzenschutz/eintrag", f).status_code == 303
    (a,) = get(url, "/api/v1/pflanzenschutz.json").json()
    assert (a["datum"], a["beginn"], a["ende"]) == ("2025-06-01", "22:30", "01:15")
    zu_lang = post(url, "/pflanzenschutz/eintrag", {**f, "beginn": "10:00", "ende": "09:00"})
    assert zu_lang.status_code == 400 and "Ende muss nach dem Beginn" in zu_lang.text


def test_falsche_eingaben_geben_meldung_statt_serverfehler(url):
    unbekannt = post(url, "/pflanzenschutz/eintrag",
                     {**eintrag(url, "12", "2025-06-01"), "schlag_id": "9999", "aktion": "entwurf"})
    assert unbekannt.status_code == 400 and "Schlag gibt es nicht" in unbekannt.text
    veraltet = post(url, "/pflanzenschutz/eintrag",
                    {**eintrag(url, "12", "2025-06-01"), "id": "9999", "aktion": "entwurf"})
    assert veraltet.status_code == 400 and "inzwischen gelöscht" in veraltet.text


def test_einsatz_ohne_geraet_wird_gemeldet(url):
    spur = Spur(10, -4)
    spur.beacons = (THOMAS,)  # Batterie des Spritzen-Beacons leer
    spur.bearbeite(10, 30)
    lade_hoch(url, spur)
    (e,) = einsaetze(url)
    assert e["hinweise"] == ["ohne_geraet"] and offen(url) == []
    assert "1 Einsätze im Zeitraum ohne erkanntes Gerät" in get(
        url, "/pflanzenschutz", **ZEITRAUM).text


# ------------------------------------------------------------------- Beacons

def test_beacon_wechselt_den_besitzer_ohne_alte_einsaetze_umzuschreiben(url):
    frueher = Spur(10, -4)
    frueher.beacons = (THOMAS,)
    frueher.bearbeite(10, 30)
    spaeter = Spur(10, -4, t=T0 + 30 * 86400)
    spaeter.beacons = (THOMAS,)
    spaeter.bearbeite(10, 30)
    lade_hoch(url, frueher)
    lade_hoch(url, spaeter)
    assert post(url, "/beacons", {"adresse": THOMAS, "typ": "fahrer", "name": "Anna",
                                  "gueltig_ab": "2025-12-01"}).status_code == 303
    assert [e["fahrer"] for e in einsaetze(url)] == ["Thomas", "Anna"]
    assert post(url, "/beacons", {"adresse": THOMAS, "typ": "fahrer", "name": "Anna",
                                  "gueltig_ab": "bald"}).status_code == 400
    # die neue Zuordnung wieder löschen: der alte Name gilt weiter
    post(url, "/beacons", {"adresse": THOMAS, "gueltig_ab": "2025-12-01", "aktion": "loeschen"})
    assert [e["fahrer"] for e in einsaetze(url)] == ["Thomas", "Thomas"]


def test_logger_holt_beacon_adressen_vom_server(url):
    kopf = {"X-Device": "schlepper1", "X-Api-Key": SCHLUESSEL["schlepper1"]}
    antwort = requests.get(url + "/api/v1/logger/beacons", headers=kopf, timeout=5)
    assert antwort.json() == {"adressen": sorted([THOMAS, SPRITZE])}
    assert requests.get(url + "/api/v1/logger/beacons", timeout=5,
                        headers={**kopf, "X-Api-Key": "falsch"}).status_code == 401


def test_zwei_geraete_gleichzeitig_ergeben_beide_arbeitsgaenge(url):
    post(url, "/beacons", {"adresse": MULCHER, "typ": "geraet", "name": "Mulcher",
                           "arbeitsgang": "Mulchen"})
    post(url, "/beacons", {"adresse": LAUB, "typ": "geraet", "name": "Laubschneider",
                           "arbeitsgang": "Laubarbeit"})
    spur = Spur(10, -4)
    spur.beacons = (THOMAS, MULCHER, LAUB)
    spur.bearbeite(10, 30)
    lade_hoch(url, spur)
    (e,) = einsaetze(url)
    assert e["geraet"] == "Laubschneider + Mulcher"
    assert e["arbeitsgang"] == "Laubarbeit + Mulchen" and e["hinweise"] == []
    seite = get(url, "/", von="2025-11-01", bis="2025-11-30").text
    assert "Laubarbeit + Mulchen" in seite


def test_geraet_das_nur_kurz_in_der_naehe_war_zaehlt_nicht_als_kombination():
    spur = Spur(10, -4)
    spur.beacons = ("m", "x")       # ein Drittel der Zeit steht ein zweites Gerät daneben
    spur.bearbeite(10, 14)
    spur.beacons = ("m",)
    spur.bearbeite(16, 30)
    from testhilfen import beispiel_schlaege
    (e,) = erkenne_einsaetze(spur.punkte(), beispiel_schlaege(), Parameter(),
                             {"m": ("geraet", "Mulcher"), "x": ("geraet", "Spritze")})
    assert e.geraet == "Mulcher"


# ------------------------------------------------- Übersicht, Karte, Korrektur

def arbeitstag(url):
    spur = Spur(10, -4)
    spur.beacons = (THOMAS, SPRITZE)
    spur.bearbeite(10, 30).stehe(200).bearbeite(32, 40)
    lade_hoch(url, spur)
    return spur


def test_arbeitszeit_enthaelt_stillstand_im_schlag(url):
    arbeitstag(url)
    (e,) = einsaetze(url)
    assert e["stand_s"] >= 200 and e["arbeit_s"] == e["brutto_s"] - e["pause_s"]
    text = get(url, "/api/v1/einsaetze.csv").content.decode("utf-8-sig")
    kopf, zeile = list(csv.reader(io.StringIO(text), delimiter=";"))[:2]
    assert kopf[6:10] == ["Dauer gesamt (h)", "Arbeitszeit (h)", "davon Standzeit (h)", "Pause (h)"]
    assert zeile[6] == zeile[7] and zeile[kopf.index("Arbeitsgang")] == "Pflanzenschutz"
    seite = get(url, "/", von="2025-11-01", bis="2025-11-30").text
    assert "Summe je Schlag und Arbeitsgang" in seite and "<td>Pflanzenschutz</td>" in seite


def test_uebersicht_zeigt_lebenszeichen_der_logger(url):
    seite = get(url, "/").text
    assert seite.count("hat noch nie Daten geschickt") == 2  # schlepper1 und schlepper2
    arbeitstag(url)
    seite = get(url, "/").text
    assert seite.count("hat noch nie Daten geschickt") == 1
    assert "12.11.2025" in seite and "100 %" in seite and "in Ordnung" in seite


def test_karte_zeigt_schlaege_und_fahrspur(url):
    arbeitstag(url)
    seite = get(url, "/karte", device="schlepper1", tag="2025-11-12")
    assert seite.status_code == 200
    assert "<path " in seite.text and "<polyline " in seite.text
    assert "<title>12 Am Berg</title>" in seite.text and "Positionen von" in seite.text
    assert "keine Aufzeichnung" in get(url, "/karte", device="schlepper1", tag="2025-11-13").text
    assert get(url, "/karte").status_code == 200
    assert get(url, "/karte", tag="gestern").status_code == 400
    assert requests.get(url + "/karte", timeout=5).status_code == 401


def zeit_von(url):
    (e,) = einsaetze(url)
    return str(int(e["start"]) + 1)


def test_einsatz_von_hand_aendern_uebersteht_neuauswertung(url):
    arbeitstag(url)
    zeit = zeit_von(url)
    seite = get(url, "/einsatz", device="schlepper1", zeit=zeit).text
    beginn, ende = (re.search(rf'name="{n}" value="([\d:]+)"', seite).group(1)
                    for n in ("beginn", "ende"))
    f = {"device": "schlepper1", "bisher": zeit, "datum": "2025-11-12", "beginn": beginn,
         "ende": ende, "schlag_id": schlag_id(url, "13"), "bemerkung": "GPS lag daneben"}
    assert post(url, "/einsatz", f).status_code == 303
    (e,) = einsaetze(url)
    assert e["schlag_kennung"] == "13" and "von_hand" in e["hinweise"]
    assert e["fahrer"] == "Thomas" and e["arbeitsgang"] == "Pflanzenschutz"  # aus der Aufzeichnung
    assert e["stand_s"] >= 200 and e["bemerkung"] == "GPS lag daneben"

    # weder Neuauswertung noch ein weiterer Upload desselben Tages machen die Korrektur rückgängig
    assert post(url, "/auswertung", {"aktion": "neu"}).status_code == 303
    nachtrag = Spur(10, -4, t=T0 + 3 * 3600)
    nachtrag.bearbeite(10, 30)
    lade_hoch(url, nachtrag)
    (e,) = einsaetze(url)
    assert e["schlag_kennung"] == "13"

    # zurück zur automatischen Auswertung: jetzt zählen wieder die Positionen
    assert post(url, "/einsatz", {"device": "schlepper1", "datum": "2025-11-12",
                                  "aktion": "automatisch"}).status_code == 303
    assert [e["schlag_kennung"] for e in einsaetze(url)] == ["12", "12"]


def test_einsatz_loeschen_und_handarbeit_eintragen(url):
    arbeitstag(url)
    assert post(url, "/einsatz", {"device": "schlepper1", "bisher": zeit_von(url),
                                  "datum": "2025-11-12", "aktion": "loeschen"}).status_code == 303
    assert einsaetze(url) == []
    hand = {"device": "Handarbeit", "datum": "2025-11-14", "schlag_id": schlag_id(url, "12"),
            "beginn": "08:00", "ende": "12:30", "fahrer": "Anna", "arbeitsgang": "Rebschnitt"}
    assert post(url, "/einsatz", hand).status_code == 303
    (e,) = einsaetze(url)
    assert (e["device"], e["fahrer"], e["arbeitsgang"]) == ("Handarbeit", "Anna", "Rebschnitt")
    assert e["arbeit_s"] == 4.5 * 3600 and e["hinweise"] == ["von_hand"]
    seite = get(url, "/", von="2025-11-01", bis="2025-11-30").text
    assert "<td>Rebschnitt</td>" in seite and "2,2" in seite  # 4,5 h auf 2 ha

    for falsch, text in (({"device": "fremd"}, "Unbekannter Schlepper"),
                         ({"ende": "07:00"}, "Ende muss nach dem Beginn"),
                         ({"schlag_id": ""}, "Schlag auswählen"),
                         ({"beginn": "früh"}, "Uhrzeit")):
        antwort = post(url, "/einsatz", {**hand, **falsch})
        assert antwort.status_code == 400 and text in antwort.text
    assert get(url, "/einsatz", device="schlepper1", zeit="5").status_code == 404
    assert get(url, "/einsatz").status_code == 200


def test_festgeschriebene_tage_werden_nicht_neu_berechnet(url):
    arbeitstag(url)
    assert post(url, "/auswertung", {"aktion": "festschreiben", "bis": "2025-11-30"}
                ).status_code == 303
    assert "Bis 30.11.2025 wird nichts mehr neu berechnet" in get(url, "/").text
    post(url, "/beacons", {"adresse": THOMAS, "typ": "fahrer", "name": "Anna"})
    assert einsaetze(url)[0]["fahrer"] == "Thomas"
    antwort = requests.post(url + "/api/v1/auswertung/neu", auth=ANMELDUNG, timeout=20).json()
    assert antwort == {"eingeplant": 0}  # der festgeschriebene Tag wird nicht vorgemerkt
    post(url, "/auswertung", {"aktion": "festschreiben", "bis": ""})
    assert post(url, "/auswertung", {"aktion": "neu"}).status_code == 303
    assert einsaetze(url)[0]["fahrer"] == "Anna"
    assert post(url, "/auswertung", {"aktion": "festschreiben", "bis": "x"}).status_code == 400


def test_festgeschriebene_tage_aendert_nur_der_chef(url):
    arbeitstag(url)  # am 12.11.2025
    hand = {"device": "Handarbeit", "datum": "2025-11-14", "schlag_id": schlag_id(url, "12"),
            "beginn": "08:00", "ende": "12:30", "fahrer": "Anna", "arbeitsgang": "Rebschnitt"}
    assert post(url, "/einsatz", hand).status_code == 303
    for name, rolle in (("Anna", "chef"), ("Bernd", "buero")):
        assert post(url, "/benutzer", {"aktion": "anlegen", "name": name, "rolle": rolle,
                                       "passwort": "passwort-123"}).status_code == 303
    buero = requests.Session()
    buero.post(url + "/anmelden", data={"name": "Bernd", "passwort": "passwort-123"}, timeout=10)
    assert post(url, "/auswertung", {"aktion": "festschreiben", "bis": "2025-11-12"}
                ).status_code == 303
    zeit = zeit_von_device(url, "schlepper1")
    vorher = einsaetze(url)

    def buero_post(daten):
        return buero.post(url + "/einsatz", data=daten, timeout=20, allow_redirects=False)

    gesperrt = [
        {"device": "schlepper1", "datum": "2025-11-12", "aktion": "automatisch"},
        {"device": "schlepper1", "bisher": zeit, "datum": "2025-11-12", "aktion": "loeschen"},
        {**hand, "datum": "2025-11-12"},                       # neuer Einsatz am gesperrten Tag
        {**hand, "device": "schlepper1", "bisher": zeit},      # vom gesperrten Tag wegschieben
    ]
    for daten in gesperrt:
        antwort = buero_post(daten)
        assert antwort.status_code == 400 and "nur der Chef" in antwort.text, daten
    assert einsaetze(url) == vorher
    assert "Diesen Tag kann nur" in buero.get(url + "/einsatz", params={
        "device": "schlepper1", "zeit": zeit}, timeout=10).text

    # nach dem festgeschriebenen Tag arbeitet das Büro wie gewohnt
    assert buero_post({**hand, "beginn": "13:00", "ende": "14:00"}).status_code == 303
    # der Chef darf auch festgeschriebene Tage ändern
    assert post(url, "/einsatz", {"device": "schlepper1", "bisher": zeit, "datum": "2025-11-12",
                                  "aktion": "loeschen"}).status_code == 303
    assert [e["device"] for e in einsaetze(url)] == ["Handarbeit", "Handarbeit"]


def zeit_von_device(url, device):
    (e,) = [e for e in einsaetze(url) if e["device"] == device]
    return str(int(e["start"]) + 1)


# ------------------------------------------------------------ Betrieb, Schutz

@pytest.mark.parametrize("methode, pfad", [
    ("post", "/api/v1/auswertung/neu"), ("post", "/api/v1/schlaege/import"),
    ("put", "/api/v1/beacons"), ("post", "/auswertung"), ("post", "/einsatz"),
    ("post", "/pflanzenschutz/sammel"), ("post", "/sicherung")])
def test_aenderungen_von_fremder_seite_werden_abgelehnt(url, methode, pfad):
    for kopf in ({"Origin": "https://boese.example"}, {"Sec-Fetch-Site": "cross-site"}):
        antwort = requests.request(methode, url + pfad, auth=ANMELDUNG, headers=kopf, timeout=5)
        assert antwort.status_code == 403, (pfad, kopf)


def test_rohpositionen_werden_nach_frist_geloescht_ergebnisse_bleiben(tmp_path):
    db = Datenbank(tmp_path / "w.sqlite")
    cfg = Einstellungen(daten_verzeichnis=tmp_path, geraete_schluessel={}, admin_token="x" * 16,
                        rohdaten_tage=30)
    from winetrack_server.dienste import importiere_schlaege
    from winetrack_server.shapefile_io import lies_zip
    importiere_schlaege(db, lies_zip(schreibe_zip(FLAECHEN)), 2025)
    alt = Spur(10, -4)                                   # November 2025
    alt.bearbeite(10, 30)
    neu = Spur(10, -4, t=time.time() - 3600)             # vor einer Stunde
    neu.bearbeite(10, 20)
    for spur in (alt, neu):
        assert verarbeite_upload(db, cfg, "s1", spur.jsonl())["status"] == "ok"
    assert len(db.lade_einsaetze()) == 2
    spanne = db.zeitraum("s1")
    assert spanne[0] > time.time() - 2 * 86400            # alte Positionen sind gelöscht
    assert len(db.lade_einsaetze()) == 2                  # die Einsätze daraus nicht
    assert len(list((tmp_path / "roh" / "s1").glob("*.gz"))) == 2  # frisch empfangene Dateien bleiben
    assert raeume_auf(db, cfg) == 0                       # höchstens einmal am Tag


# ------------------------------------- Befunde aus der zweiten Prüfung

def test_aufzeichnung_nennt_wer_bestaetigt_und_storniert_hat(url):
    for name, rolle, pw in (("Anna", "chef", "chef-passwort-01"), ("Bernd", "buero", "buero-passwort-01")):
        assert post(url, "/benutzer", {"aktion": "anlegen", "name": name, "rolle": rolle,
                                       "passwort": pw}).status_code == 303
    bernd = requests.Session()
    assert bernd.post(url + "/anmelden", data={"name": "bernd", "passwort": "buero-passwort-01"},
                      timeout=10, allow_redirects=False).status_code == 303
    f = eintrag(url, "12", "2025-06-01", aktion="bestaetigen")
    assert bernd.post(url + "/pflanzenschutz/eintrag", data=f, timeout=10,
                      allow_redirects=False).status_code == 303
    (a,) = get(url, "/api/v1/pflanzenschutz.json").json()
    assert a["bestaetigt_von"] == "Bernd"
    text = get(url, "/api/v1/pflanzenschutz.csv").content.decode("utf-8-sig")
    kopf, zeile = list(csv.reader(io.StringIO(text), delimiter=";"))[:2]
    assert zeile[kopf.index("Bestätigt von")] == "Bernd"
    assert "bestätigt von Bernd" in get(url, "/pflanzenschutz", **ZEITRAUM).text

    assert post(url, "/pflanzenschutz/stornieren", {"id": str(a["id"]), "grund": "falscher Schlag"}
                ).status_code == 303  # mit dem Zugangs-Token
    seite = " ".join(get(url, "/pflanzenschutz", **ZEITRAUM).text.split())
    assert "storniert von Verwaltung: falscher Schlag" in seite
    # ein Entwurf nennt noch niemanden
    assert post(url, "/pflanzenschutz/eintrag", {**f, "aktion": "entwurf"}).status_code == 303
    with sqlite3.connect(Path(url_daten(url)) / "winetrack.sqlite") as con:
        assert [z[0] for z in con.execute(
            "SELECT bestaetigt_von FROM ps_anwendungen WHERE status = 'entwurf'")] == [""]


def test_einsatz_von_hand_darf_sich_nicht_mit_einem_anderen_ueberschneiden(url):
    spur = Spur(10, -4)
    spur.beacons = (THOMAS, SPRITZE)
    spur.bearbeite(10, 30).fahre(150, -50, v=5).fahre(1010, -50, v=5).bearbeite(1010, 1030)
    lade_hoch(url, spur)
    erster, zweiter = einsaetze(url)
    f = {"device": "schlepper1", "bisher": str(int(erster["start"]) + 1), "datum": "2025-11-12",
         "beginn": erster["start_text"] + ":00", "ende": zweiter["ende_text"] + ":00",
         "schlag_id": schlag_id(url, "12")}
    antwort = post(url, "/einsatz", f)  # Ende reicht in den Einsatz auf Schlag 20 hinein
    assert antwort.status_code == 400 and "schon einen Einsatz auf Schlag 20" in antwort.text
    assert [e["hinweise"] for e in einsaetze(url)] == [[], []]  # nichts geändert, Tag nicht gesperrt
    assert post(url, "/auswertung", {"aktion": "neu"}).status_code == 303
    # ohne Überschneidung geht es; der geänderte Einsatz steht sich nicht selbst im Weg
    f["ende"] = erster["ende_text"] + ":00"
    assert post(url, "/einsatz", f).status_code == 303
    assert "von_hand" in einsaetze(url)[0]["hinweise"]
    # Handarbeit: mehrere Leute arbeiten gleichzeitig auf demselben Schlag
    hand = {"device": "Handarbeit", "datum": "2025-11-14", "schlag_id": schlag_id(url, "12"),
            "beginn": "08:00", "ende": "12:00", "arbeitsgang": "Rebschnitt"}
    assert post(url, "/einsatz", {**hand, "fahrer": "Anna"}).status_code == 303
    assert post(url, "/einsatz", {**hand, "fahrer": "Bernd"}).status_code == 303


def test_nachgelieferte_daten_fuer_korrigierten_tag_werden_gemeldet(url):
    arbeitstag(url)
    assert "noch Daten eingegangen" not in get(url, "/").text
    assert post(url, "/einsatz", {"device": "schlepper1", "bisher": zeit_von(url),
                                  "datum": "2025-11-12", "aktion": "loeschen"}).status_code == 303
    nachtrag = Spur(10, -4, t=T0 + 3 * 3600)
    nachtrag.bearbeite(10, 30)
    lade_hoch(url, nachtrag)
    assert einsaetze(url) == []  # die Korrektur bleibt
    seite = get(url, "/").text
    assert "noch Daten eingegangen" in seite and "schlepper1 am 12.11.2025" in seite
    # Hinweis ausblenden: Korrektur bleibt, Meldung ist weg
    assert post(url, "/einsatz", {"device": "schlepper1", "datum": "2025-11-12",
                                  "aktion": "gesehen"}).status_code == 303
    assert "noch Daten eingegangen" not in get(url, "/").text and einsaetze(url) == []
    # weitere Daten melden sich wieder; "neu auswerten" verwirft die Korrektur
    noch_einer = Spur(10, -4, t=T0 + 5 * 3600)
    noch_einer.bearbeite(10, 30)
    lade_hoch(url, noch_einer)
    assert "noch Daten eingegangen" in get(url, "/").text
    assert post(url, "/einsatz", {"device": "schlepper1", "datum": "2025-11-12",
                                  "aktion": "automatisch"}).status_code == 303
    assert len(einsaetze(url)) == 3 and "noch Daten eingegangen" not in get(url, "/").text


def test_anmeldeseite_zeigt_keine_betriebsmeldungen(tmp_path):
    with starte_server(tmp_path) as adresse:  # ohne Sicherungsordner: Hinweis für Angemeldete
        angemeldet = get(adresse, "/").text
        assert "Datensicherung ist nicht eingerichtet" in angemeldet and "<nav>" in angemeldet
        fremd = requests.get(adresse + "/anmelden", timeout=5).text
        assert "Anmelden" in fremd
        for verraeterisch in ("Datensicherung", "Auswertung läuft", "<nav>", "Jetzt sichern"):
            assert verraeterisch not in fremd


def test_laufende_auswertung_ueberschreibt_keine_korrektur_von_hand(tmp_path, monkeypatch):
    """Die Auswertung rechnet schon, da wird im Büro der Tag von Hand korrigiert."""
    from winetrack_server import dienste
    from winetrack_server.dienste import importiere_schlaege, werte_tag_aus
    from winetrack_server.shapefile_io import lies_zip

    db = Datenbank(tmp_path / "w.sqlite")
    cfg = Einstellungen(daten_verzeichnis=tmp_path, geraete_schluessel={}, admin_token="x" * 16)
    importiere_schlaege(db, lies_zip(schreibe_zip(FLAECHEN)), 2025)
    spur = Spur(10, -4)
    spur.bearbeite(10, 30)
    assert verarbeite_upload(db, cfg, "s1", spur.jsonl())["status"] == "ok"
    (einsatz,) = db.lade_einsaetze()
    echt = dienste.erkenne_fahrten

    def mittendrin(*args, **kwargs):  # während die Auswertung rechnet ...
        db.setze_tag_manuell("s1", "2025-11-12")
        db.loesche_einsatz(einsatz["id"])  # ... löscht das Büro den Einsatz
        return echt(*args, **kwargs)

    monkeypatch.setattr(dienste, "erkenne_fahrten", mittendrin)
    assert werte_tag_aus(db, cfg, "s1", "2025-11-12") == 0
    assert db.lade_einsaetze() == []  # die Korrektur gilt

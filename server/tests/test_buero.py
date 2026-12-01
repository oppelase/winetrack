"""Büro-Oberfläche für Pflanzenschutz gegen den laufenden Server: vom Spritzeinsatz bis zum Export."""

import csv
import io
import re

import pytest
import requests

from testhilfen import ADMIN, RING_A, RING_B, SCHLUESSEL, Spur, starte_server, warte_auf_auswertung
from winetrack_server.shapefile_io import schreibe_zip

ANMELDUNG = ("buero", ADMIN)
SPRITZE = "aa:bb:cc:00:00:09"
FAHRER = "aa:bb:cc:00:00:01"


@pytest.fixture
def url(tmp_path):
    with starte_server(tmp_path, betriebsart="bio") as adresse:
        _einrichten(adresse)
        yield adresse


def post(url, pfad, daten, erlaube_umleitung=False):
    return requests.post(url + pfad, auth=ANMELDUNG, data=daten, timeout=10,
                         allow_redirects=erlaube_umleitung)


def get(url, pfad, **params):
    return requests.get(url + pfad, auth=ANMELDUNG, params=params, timeout=10)


def _einrichten(url):
    shp = schreibe_zip([([RING_A], {"SCHLAGNR": "12", "SCHLAGBEZ": "Am Berg", "FLIK": "DEBWLI1234"}),
                        ([RING_B], {"SCHLAGNR": "13", "SCHLAGBEZ": "Im Tal", "FLIK": "DEBWLI5678"})])
    assert requests.post(url + "/api/v1/schlaege/import", auth=ANMELDUNG, timeout=10,
                         files={"datei": ("s.zip", shp)}, data={"antragsjahr": "2025"}).ok
    assert post(url, "/beacons", {"adresse": SPRITZE.upper(), "typ": "geraet", "name": "Sprühgerät",
                                  "arbeitsgang": "Pflanzenschutz"}).status_code == 303
    assert post(url, "/beacons", {"adresse": FAHRER, "typ": "fahrer", "name": "Thomas"}
                ).status_code == 303


def mittel_anlegen(url, **felder):
    daten = {"name": "Kupfer 50", "zulassungsnr": "000000-00", "einheit": "kg",
             "grundaufwand_je_ha": "0,5", "max_anwendungen": "6",
             "wartezeit_tage": "21", "kupfer_g_je_einheit": "500", "bio": "1", "aktiv": "1"}
    daten.update(felder)
    antwort = post(url, "/mittel", daten)
    assert antwort.status_code == 303, antwort.text
    return int(re.findall(r"/mittel\?id=(\d+)", get(url, "/mittel").text)[-1])


def spritzfahrt(url, mit_spritze=True):
    """Lädt eine Fahrt hoch: 12.11.2025 auf Schlag 12, mit Fahrer- und Spritzen-Beacon."""
    spur = Spur(10, -4)
    spur.beacons = (FAHRER, SPRITZE) if mit_spritze else (FAHRER,)
    spur.bearbeite(10, 30)
    antwort = requests.post(url + "/api/v1/logs", data=spur.jsonl(), timeout=10,
                            headers={"X-Device": "schlepper1", "X-Api-Key": SCHLUESSEL["schlepper1"]})
    assert antwort.json()["status"] == "ok"


ZEITRAUM = {"von": "2025-01-01", "bis": "2026-12-31"}  # fest, damit die Tests nicht altern


def offene_einsaetze(url):
    """Je offener Spritzung die Angaben des Links "Erfassen" (Schlepper und Zeitpunkt)."""
    warte_auf_auswertung(url)
    seite = get(url, "/pflanzenschutz", **ZEITRAUM).text
    return [{"device": d, "zeit": z} for d, z in re.findall(
        r"/pflanzenschutz/eintrag\?device=([\w-]+)&amp;zeit=(\d+)\">Erfassen", seite)]


def formular_aus(html: str) -> dict[str, str]:
    """Liest die vorausgefüllten Werte des Eintragsformulars aus der Seite."""
    werte = dict(re.findall(r'<input (?:type="\w+" )?name="(\w+)"[^>]*?value="([^"]*)"', html))
    for name, auswahl in re.findall(r'<select name="(\w+)"[^>]*>(.*?)</select>', html, re.S):
        gewaehlt = re.search(r'<option value="(\d*)" selected', auswahl)
        werte[name] = gewaehlt.group(1) if gewaehlt else ""
    return werte


def test_seiten_brauchen_anmeldung(url):
    for pfad in ("/pflanzenschutz", "/pflanzenschutz/eintrag", "/mittel", "/bbch", "/beacons",
                 "/api/v1/pflanzenschutz.csv", "/api/v1/pflanzenschutz.json"):
        assert requests.get(url + pfad, timeout=5).status_code == 401
        assert get(url, pfad).status_code == 200
    for pfad in ("/pflanzenschutz/eintrag", "/pflanzenschutz/stornieren", "/mittel", "/bbch",
                 "/beacons"):
        assert requests.post(url + pfad, data={}, timeout=5).status_code == 401


def test_fremde_herkunft_wird_abgelehnt(url):
    antwort = requests.post(url + "/mittel", auth=ANMELDUNG, data={"name": "x"}, timeout=5,
                            headers={"Origin": "https://boese.example"})
    assert antwort.status_code == 403


def test_vom_spritzeinsatz_bis_zum_export(url):
    kupfer = mittel_anlegen(url)
    post(url, "/bbch", {"datum": "2025-11-10", "schlag_id": "", "bbch": "65"})
    spritzfahrt(url)

    (einsatz,) = offene_einsaetze(url)
    seite = get(url, "/pflanzenschutz/eintrag", **einsatz).text
    f = formular_aus(seite)
    assert f["device"] == "schlepper1" and f["anwender"] == "Thomas"
    assert f["datum"] == "2025-11-12" and f["bbch"] == "65"
    assert f["flaeche_ha"] == "2"  # Fläche des Schlags laut Antrag
    assert "Eintrag für den Betrieb" in seite

    f["mittel_1"] = str(kupfer)
    pruefung = post(url, "/pflanzenschutz/eintrag", {**f, "aktion": "pruefen"})
    assert pruefung.status_code == 200
    f = formular_aus(pruefung.text)
    assert f["aufwand_1"] == "0.5"  # feste Aufwandmenge des Bio-Mittels
    assert "Reinkupfer: 0.250 kg/ha" in pruefung.text
    assert "Lese frühestens ab 03.12.2025" in pruefung.text

    antwort = post(url, "/pflanzenschutz/eintrag", {**f, "aktion": "bestaetigen"})
    assert antwort.status_code == 303
    assert offene_einsaetze(url) == []

    (a,) = get(url, "/api/v1/pflanzenschutz.json").json()
    assert (a["datum"], a["schlag"], a["flik"], a["anwender"], a["bbch"]) == (
        "2025-11-12", "12", "DEBWLI1234", "Thomas", 65)
    assert (a["kultur"], a["eppo_code"], a["betriebsart"]) == ("Weinrebe", "VITVI", "bio")
    assert a["mittel"] == [{"name": "Kupfer 50", "zulassungsnummer": "000000-00",
                            "aufwand_je_ha": 0.5, "einheit": "kg", "menge_gesamt": 1.0}]

    text = get(url, "/api/v1/pflanzenschutz.csv").content.decode("utf-8-sig")
    zeilen = list(csv.reader(io.StringIO(text), delimiter=";"))
    assert zeilen[0][:4] == ["Datum", "Beginn", "Ende", "Anwender"]
    assert zeilen[1][11:16] == ["Kupfer 50", "000000-00", "0,5", "kg", "1"]


def test_bestaetigter_eintrag_bleibt_nach_neuauswertung_und_mittelaenderung(url):
    kupfer = mittel_anlegen(url)
    spritzfahrt(url)
    (einsatz,) = offene_einsaetze(url)
    f = formular_aus(get(url, "/pflanzenschutz/eintrag", **einsatz).text)
    f.update(mittel_1=str(kupfer), aufwand_1="0,4", bbch="57", aktion="bestaetigen")
    assert post(url, "/pflanzenschutz/eintrag", f).status_code == 303

    requests.post(url + "/api/v1/auswertung/neu", auth=ANMELDUNG, timeout=10)
    post(url, "/mittel", {"id": str(kupfer), "name": "Kupfer neu", "einheit": "kg", "bio": "1",
                          "aktiv": "1"})
    assert offene_einsaetze(url) == []  # Neuauswertung erzeugt keinen neuen offenen Eintrag
    (a,) = get(url, "/api/v1/pflanzenschutz.json").json()
    assert a["mittel"][0]["name"] == "Kupfer 50"  # Aufzeichnung bleibt wie bestätigt


def test_fehler_verhindern_das_bestaetigen(url):
    fremd = mittel_anlegen(url, name="Konventionell", bio="")
    spritzfahrt(url)
    (einsatz,) = offene_einsaetze(url)
    f = formular_aus(get(url, "/pflanzenschutz/eintrag", **einsatz).text)
    # im Bio-Betrieb steht das Mittel gar nicht zur Auswahl
    assert "Konventionell" not in get(url, "/pflanzenschutz/eintrag", **einsatz).text
    f.update(mittel_1=str(fremd), aufwand_1="1", anwender="", aktion="bestaetigen")
    antwort = post(url, "/pflanzenschutz/eintrag", f)
    assert antwort.status_code == 400
    assert "Ökolandbau" in antwort.text and "Der Anwender fehlt" in antwort.text
    assert get(url, "/api/v1/pflanzenschutz.json").json() == []
    # als Entwurf lässt es sich trotzdem speichern und später korrigieren
    f["aktion"] = "entwurf"
    assert post(url, "/pflanzenschutz/eintrag", f).status_code == 303
    assert offene_einsaetze(url) == []
    assert "Bearbeiten" in get(url, "/pflanzenschutz", **ZEITRAUM).text


def test_entwurf_bearbeiten_und_dann_bestaetigen(url):
    kupfer = mittel_anlegen(url)
    spritzfahrt(url)
    (einsatz,) = offene_einsaetze(url)
    f = formular_aus(get(url, "/pflanzenschutz/eintrag", **einsatz).text)
    f.update(mittel_1=str(kupfer), aufwand_1="0,3", bbch="57", aktion="entwurf")
    post(url, "/pflanzenschutz/eintrag", f)
    (entwurf_id,) = re.findall(r"eintrag\?id=(\d+)\">Bearbeiten",
                               get(url, "/pflanzenschutz", **ZEITRAUM).text)
    f = formular_aus(get(url, "/pflanzenschutz/eintrag", id=entwurf_id).text)
    assert (f["id"], f["aufwand_1"]) == (entwurf_id, "0.3")
    f.update(aufwand_1="0,25", aktion="bestaetigen")
    assert post(url, "/pflanzenschutz/eintrag", f).status_code == 303
    (a,) = get(url, "/api/v1/pflanzenschutz.json").json()
    assert a["id"] == int(entwurf_id) and a["mittel"][0]["aufwand_je_ha"] == 0.25
    # ein bestätigter Eintrag lässt sich über das Formular nicht mehr ändern
    f.update(aufwand_1="9", aktion="entwurf")
    antwort = post(url, "/pflanzenschutz/eintrag", f)
    assert antwort.status_code == 400 and "gesperrt" in antwort.text


def test_stornieren_nur_mit_grund(url):
    kupfer = mittel_anlegen(url)
    eintrag = {"schlag_id": "", "datum": "2025-11-12", "beginn": "08:00", "ende": "09:30",
               "flaeche_ha": "1,2", "anwender": "Thomas", "bbch": "57", "mittel_1": str(kupfer),
               "aufwand_1": "0,25", "aktion": "bestaetigen"}
    schlag_id = re.search(r'<option value="(\d+)"[^>]*>12 Am Berg',
                          get(url, "/pflanzenschutz/eintrag", datum="2025-11-12").text).group(1)
    eintrag["schlag_id"] = schlag_id
    assert post(url, "/pflanzenschutz/eintrag", eintrag).status_code == 303  # ohne GPS-Einsatz
    (a,) = get(url, "/api/v1/pflanzenschutz.json").json()
    assert a["behandelte_flaeche_ha"] == 1.2 and a["mittel"][0]["menge_gesamt"] == 0.3

    assert post(url, "/pflanzenschutz/stornieren", {"id": str(a["id"])}).status_code == 400
    assert post(url, "/pflanzenschutz/stornieren",
                {"id": str(a["id"]), "grund": "falscher Schlag"}).status_code == 303
    assert get(url, "/api/v1/pflanzenschutz.json").json() == []
    assert "storniert von Verwaltung: falscher Schlag" in " ".join(
        get(url, "/pflanzenschutz", **ZEITRAUM).text.split())


def test_einsatz_ohne_spritze_ist_nicht_offen(url):
    spritzfahrt(url, mit_spritze=False)
    assert offene_einsaetze(url) == []
    # lässt sich aber über die Übersicht trotzdem als Pflanzenschutz erfassen
    assert "/pflanzenschutz/eintrag?device=schlepper1&amp;zeit=" in get(
        url, "/", von="2025-11-01", bis="2025-11-30").text


def test_kupfersumme_ueber_mehrere_anwendungen(url):
    kupfer = mittel_anlegen(url, faktoren="", grundaufwand_je_ha="2", max_anwendungen="")
    schlag_id = re.search(r'<option value="(\d+)"[^>]*>12 Am Berg',
                          get(url, "/pflanzenschutz/eintrag").text).group(1)
    basis = {"schlag_id": schlag_id, "beginn": "08:00", "ende": "09:00", "flaeche_ha": "1",
             "anwender": "Thomas", "bbch": "65", "mittel_1": str(kupfer), "aufwand_1": "2"}
    for tag in ("2025-06-01", "2025-06-10", "2025-06-20"):
        assert post(url, "/pflanzenschutz/eintrag", {**basis, "datum": tag, "aktion": "bestaetigen"}
                    ).status_code == 303
    pruefung = post(url, "/pflanzenschutz/eintrag", {**basis, "datum": "2025-07-01",
                                                     "aktion": "pruefen"}).text
    assert "4.000 kg/ha" in pruefung and "Grenze von 3 kg/ha" in pruefung  # 4 × 1 kg Cu


def test_mittel_formular_prueft_eingaben(url):
    for fehlerhaft in ({"name": ""}, {"faktoren": "61"}, {"grundaufwand_je_ha": "viel"},
                       {"max_anwendungen": "2,5"}, {"einheit": "Fass"}):
        daten = {"name": "X", "einheit": "l", **fehlerhaft}
        assert post(url, "/mittel", daten).status_code == 400
    assert post(url, "/mittel", {"id": "999", "name": "X", "einheit": "l"}).status_code == 400


def test_bbch_eintragen_und_loeschen(url):
    assert post(url, "/bbch", {"datum": "2025-05-01", "bbch": "15"}).status_code == 303
    assert post(url, "/bbch", {"datum": "2025-05-01", "bbch": "16"}).status_code == 303  # ersetzt
    seite = get(url, "/bbch").text
    assert seite.count("<td>2025-05-01</td>") == 1 and "<td>16</td>" in seite
    (eintrag_id,) = re.findall(r'name="id" value="(\d+)"', seite)
    post(url, "/bbch", {"id": eintrag_id, "aktion": "loeschen"})
    assert "Noch keine Einträge" in get(url, "/bbch").text
    for falsch in ({"datum": "gestern", "bbch": "15"}, {"datum": "2025-05-01", "bbch": "100"}):
        assert post(url, "/bbch", falsch).status_code == 400


def test_beacon_loeschen_wertet_neu_aus(url):
    spritzfahrt(url)
    assert len(offene_einsaetze(url)) == 1
    post(url, "/beacons", {"adresse": SPRITZE, "aktion": "loeschen"})
    assert offene_einsaetze(url) == []
    assert post(url, "/beacons", {"adresse": "x", "typ": "auto", "name": "y"}).status_code == 400


def test_unbekannte_eintraege_und_falsche_daten(url):
    assert get(url, "/pflanzenschutz/eintrag", id="999").status_code == 404
    assert get(url, "/pflanzenschutz/eintrag", device="schlepper1", zeit="999").status_code == 404
    assert get(url, "/pflanzenschutz", von="gestern").status_code == 400
    assert get(url, "/api/v1/pflanzenschutz.csv", von="gestern").status_code == 400
    antwort = post(url, "/pflanzenschutz/eintrag", {"schlag_id": "1", "datum": "2025-11-12",
                                                    "beginn": "10:00", "ende": "09:00"})
    assert antwort.status_code == 400 and "Ende muss nach dem Beginn" in antwort.text


def test_eingaben_werden_in_html_maskiert(url):
    mittel_anlegen(url, name='<img src=x onerror="alert(1)">')
    seite = get(url, "/mittel").text
    assert "<img src=x" not in seite and "&lt;img" in seite


def test_bio_mittel_mit_faktoren_nach_bbch(url):
    mittel_id = mittel_anlegen(url, name="Kupfer gestaffelt", faktoren="0:1, 61:2, 75:4")
    seite = get(url, "/mittel", id=str(mittel_id)).text
    assert 'name="faktoren" value="0:1, 61:2, 75:4"' in seite
    spritzfahrt(url)
    (einsatz,) = offene_einsaetze(url)
    f = formular_aus(get(url, "/pflanzenschutz/eintrag", **einsatz).text)
    for bbch, erwartet in (("57", "0.5"), ("65", "1"), ("77", "2")):
        f.update(mittel_1=str(mittel_id), aufwand_1="", bbch=bbch, aktion="pruefen")
        antwort = post(url, "/pflanzenschutz/eintrag", f)
        assert formular_aus(antwort.text)["aufwand_1"] == erwartet, bbch


def test_konventionell_mit_faktoren_nach_bbch(tmp_path):
    with starte_server(tmp_path, betriebsart="konventionell") as adresse:
        _einrichten(adresse)
        mittel_id = mittel_anlegen(adresse, name="Fungizid", bio="", einheit="l",
                                   grundaufwand_je_ha="0,3", faktoren="0:1, 61:2, 71:3",
                                   kupfer_g_je_einheit="")
        spritzfahrt(adresse)
        (einsatz,) = offene_einsaetze(adresse)
        f = formular_aus(get(adresse, "/pflanzenschutz/eintrag", **einsatz).text)
        for bbch, erwartet in (("57", "0.3"), ("65", "0.6"), ("75", "0.9")):
            f.update(mittel_1=str(mittel_id), aufwand_1="", bbch=bbch, aktion="pruefen")
            antwort = post(adresse, "/pflanzenschutz/eintrag", f)
            assert formular_aus(antwort.text)["aufwand_1"] == erwartet

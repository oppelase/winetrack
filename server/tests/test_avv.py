"""Vertrag zur Auftragsverarbeitung: Sperre bis zur Zustimmung – gegen den echten Server."""

from __future__ import annotations

import sqlite3

import pytest
import requests

from testhilfen import ADMIN, SCHLUESSEL, Spur, starte_server
from winetrack_server.asgi import lies_avv
from winetrack_server.avv import VERSION, AvvAngaben
from winetrack_server.db import Datenbank

TOKEN = {"X-Admin-Token": ADMIN}
BROWSER = {"Accept": "text/html,application/xhtml+xml"}
ANGABEN = AvvAngaben("Max Betreiber", "Weinstraße 1, 12345 Rebdorf", "info@example.org",
                     ("Hetzner Online GmbH, Gunzenhausen: Server",))


def lege_an(url, name, rolle, passwort):
    antwort = requests.post(f"{url}/benutzer", headers=TOKEN, timeout=10, allow_redirects=False,
                            data={"aktion": "anlegen", "name": name, "rolle": rolle,
                                  "passwort": passwort})
    assert antwort.status_code == 303, antwort.text


def angemeldet(url, name, passwort) -> requests.Session:
    sitzung = requests.Session()
    antwort = sitzung.post(f"{url}/anmelden", data={"name": name, "passwort": passwort},
                           timeout=10, allow_redirects=False)
    assert antwort.status_code == 303, antwort.text
    return sitzung


def hochladen(url, kopf=None) -> requests.Response:
    fahrt = Spur(0, 0).fahre(10, 0).jsonl()
    return requests.post(f"{url}/api/v1/logs", data=fahrt, timeout=10, headers={
        "X-Device": "schlepper1", "X-Api-Key": SCHLUESSEL["schlepper1"], **(kopf or {})})


@pytest.fixture
def betrieb(tmp_path):
    with starte_server(tmp_path, avv=ANGABEN) as url:
        lege_an(url, "Anna", "chef", "chef-passwort-01")
        lege_an(url, "Bernd", "buero", "buero-passwort-01")
        yield url


def test_ohne_vertrag_ist_alles_gesperrt(betrieb):
    anna = angemeldet(betrieb, "Anna", "chef-passwort-01")
    seite = anna.get(f"{betrieb}/", headers=BROWSER, timeout=10, allow_redirects=False)
    assert seite.status_code == 303 and seite.headers["location"] == "/auftragsverarbeitung"
    assert anna.get(f"{betrieb}/api/v1/einsaetze", timeout=10).status_code == 403
    # Vertrag lesen und das eigene Passwort ändern geht
    vertrag = anna.get(f"{betrieb}/auftragsverarbeitung", headers=BROWSER, timeout=10)
    assert vertrag.status_code == 200 and "Max Betreiber" in vertrag.text
    assert "Hetzner Online GmbH" in vertrag.text and "Vertrag abschließen" in vertrag.text
    assert anna.get(f"{betrieb}/konto", headers=BROWSER, timeout=10).status_code == 200
    # Logger: 503, damit er die Datei behält und später noch einmal sendet
    assert hochladen(betrieb).status_code == 503
    # der Betreiber mit dem Zugangs-Token kann einrichten (z. B. Demodaten)
    assert requests.get(f"{betrieb}/api/v1/einsaetze", headers=TOKEN, timeout=10).ok
    assert hochladen(betrieb, TOKEN).status_code == 200


def test_nur_ein_chef_stimmt_zu(betrieb):
    bernd = angemeldet(betrieb, "Bernd", "buero-passwort-01")
    seite = bernd.get(f"{betrieb}/auftragsverarbeitung", headers=BROWSER, timeout=10)
    assert "Zustimmen kann nur ein Chef" in seite.text and "Vertrag abschließen" not in seite.text
    antwort = bernd.post(f"{betrieb}/auftragsverarbeitung", timeout=10, data={
        "auftraggeber": "Weingut Muster", "anschrift": "Hauptstraße 1, 12345 Rebdorf",
        "zustimmung": "ja"})
    assert antwort.status_code == 400
    assert bernd.get(f"{betrieb}/api/v1/einsaetze", timeout=10).status_code == 403


def test_zustimmen_schaltet_frei(betrieb, tmp_path):
    anna = angemeldet(betrieb, "Anna", "chef-passwort-01")
    unvollstaendig = anna.post(f"{betrieb}/auftragsverarbeitung", timeout=10, data={
        "auftraggeber": "Weingut Muster", "anschrift": "Hauptstraße 1, 12345 Rebdorf"})
    assert unvollstaendig.status_code == 400 and "bestätigen" in unvollstaendig.text
    antwort = anna.post(f"{betrieb}/auftragsverarbeitung", timeout=10, allow_redirects=False,
                        data={"auftraggeber": "Weingut <Muster>",
                              "anschrift": "Hauptstraße 1, 12345 Rebdorf", "zustimmung": "ja"})
    assert antwort.status_code == 303

    # jetzt dürfen alle Konten arbeiten, und der Logger lädt hoch
    assert anna.get(f"{betrieb}/", headers=BROWSER, timeout=10, allow_redirects=False
                    ).status_code == 200
    bernd = angemeldet(betrieb, "Bernd", "buero-passwort-01")
    assert bernd.get(f"{betrieb}/api/v1/einsaetze", timeout=10).ok
    assert hochladen(betrieb).status_code == 200

    seite = anna.get(f"{betrieb}/auftragsverarbeitung", headers=BROWSER, timeout=10).text
    assert "ist abgeschlossen" in seite and "durch\n<b>Anna</b>" in seite
    assert "Weingut &lt;Muster&gt;" in seite  # Eingaben werden nicht als HTML ausgeführt
    datei = anna.get(f"{betrieb}/auftragsverarbeitung/vertrag.html", timeout=10)
    assert "attachment" in datei.headers["content-disposition"]
    assert "Weingut &lt;Muster&gt;, Hauptstraße 1" in datei.text and "SHA-256" in datei.text

    # ein zweites Absenden legt keine zweite Zustimmung an
    anna.post(f"{betrieb}/auftragsverarbeitung", timeout=10, data={
        "auftraggeber": "Anderer Name", "anschrift": "Irgendwo 2, 99999 Anderswo",
        "zustimmung": "ja"})
    db = Datenbank(tmp_path / "winetrack.sqlite")
    with db.verbindung() as con:
        assert con.execute("SELECT COUNT(*) FROM avv_zustimmungen").fetchone()[0] == 1
    zustimmung = db.avv_zustimmung(VERSION)
    assert zustimmung and zustimmung["benutzer_name"] == "Anna"
    assert db.avv_zustimmung("neue Fassung") is None  # neue Fassung: neu zustimmen

    # die gespeicherte Zustimmung lässt sich weder ändern noch löschen
    with db.verbindung() as con, pytest.raises(sqlite3.DatabaseError, match="unveränderlich"):
        con.execute("UPDATE avv_zustimmungen SET auftraggeber = 'x'")
    with db.verbindung() as con, pytest.raises(sqlite3.DatabaseError, match="unveränderlich"):
        con.execute("DELETE FROM avv_zustimmungen")


def test_ohne_einstellung_kein_vertrag(tmp_path):
    with starte_server(tmp_path) as url:
        lege_an(url, "Anna", "chef", "chef-passwort-01")
        anna = angemeldet(url, "Anna", "chef-passwort-01")
        assert anna.get(f"{url}/", headers=BROWSER, timeout=10).status_code == 200
        assert anna.get(f"{url}/auftragsverarbeitung", timeout=10).status_code == 404
        assert hochladen(url).status_code == 200


def test_einstellungen_lesen():
    assert lies_avv({}) is None and lies_avv({"WINETRACK_AVV": "nein"}) is None
    with pytest.raises(SystemExit, match="WINETRACK_AVV_ANBIETER"):
        lies_avv({"WINETRACK_AVV": "ja", "WINETRACK_AVV_ANBIETER": "Max"})
    a = lies_avv({"WINETRACK_AVV": "ja", "WINETRACK_AVV_ANBIETER": "Max",
                  "WINETRACK_AVV_ANSCHRIFT": "Weg 1, 12345 Ort",
                  "WINETRACK_AVV_EMAIL": "a@example.org",
                  "WINETRACK_AVV_UNTERAUFTRAEGE": "Hetzner, Server | Storage Box, Sicherung |"})
    assert a == AvvAngaben("Max", "Weg 1, 12345 Ort", "a@example.org",
                           ("Hetzner, Server", "Storage Box, Sicherung"))

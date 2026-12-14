"""Benutzerkonten: Anmelden, Rollen, Sperren, Passwort ändern – gegen den echten Server."""

from __future__ import annotations

import re
import sqlite3

import pytest
import requests

from testhilfen import ADMIN, starte_server
from winetrack_server.db import Datenbank
from winetrack_server.konten import (
    ABSENDER_MAX,
    FEHLVERSUCHE_MAX,
    SPERRE_S,
    Bremse,
    KontoFehler,
    _ziel,
    passwort_pruefwert,
    passwort_stimmt,
    pruefe_name,
    pruefe_passwort,
)

TOKEN = {"X-Admin-Token": ADMIN}
BROWSER = {"Accept": "text/html,application/xhtml+xml"}
CHEF_PW, BUERO_PW = "chef-passwort-01", "buero-passwort-01"


@pytest.fixture
def url(tmp_path):
    with starte_server(tmp_path) as adresse:
        yield adresse


def lege_an(url, name, rolle, passwort):
    antwort = requests.post(f"{url}/benutzer", headers=TOKEN, timeout=10, allow_redirects=False,
                            data={"aktion": "anlegen", "name": name, "rolle": rolle,
                                  "passwort": passwort})
    assert antwort.status_code == 303, antwort.text
    return antwort


def angemeldet(url, name, passwort) -> requests.Session:
    sitzung = requests.Session()
    antwort = sitzung.post(f"{url}/anmelden", data={"name": name, "passwort": passwort},
                           timeout=10, allow_redirects=False)
    assert antwort.status_code == 303, antwort.text
    return sitzung


@pytest.fixture
def konten(url):
    lege_an(url, "Anna", "chef", CHEF_PW)
    lege_an(url, "Bernd", "buero", BUERO_PW)
    return url


# ------------------------------------------------------------ Bausteine

def test_passwort_wird_nicht_im_klartext_gespeichert():
    wert = passwort_pruefwert("ein langes Passwort")
    assert "ein langes Passwort" not in wert
    assert passwort_stimmt("ein langes Passwort", wert)
    assert not passwort_stimmt("ein anderes Passwort", wert)
    assert wert != passwort_pruefwert("ein langes Passwort")  # eigenes Salz je Konto
    assert not passwort_stimmt("egal", "kaputt")


def test_regeln_fuer_name_und_passwort():
    assert pruefe_name("  Jürgen   Müller ") == "Jürgen Müller"
    for schlecht in ("", "a" * 41, "<b>", "x;y", "-anna"):
        with pytest.raises(KontoFehler):
            pruefe_name(schlecht)
    with pytest.raises(KontoFehler):
        pruefe_passwort("zu kurz")
    with pytest.raises(KontoFehler):
        pruefe_passwort("lang genug 123", "anders geschrieben")
    assert pruefe_passwort("lang genug 123", "lang genug 123") == "lang genug 123"


def test_bremse_sperrt_nach_fehlversuchen_und_gibt_wieder_frei():
    zeit = [0.0]
    bremse = Bremse(uhr=lambda: zeit[0])
    for _ in range(FEHLVERSUCHE_MAX - 1):
        bremse.melde("Anna", "10.0.0.1", False)
    assert not bremse.gesperrt("anna", "10.0.0.1")
    bremse.melde("ANNA", "10.0.0.1", False)
    assert bremse.gesperrt("anna", "10.0.0.1")
    assert not bremse.gesperrt("bernd", "10.0.0.1")
    zeit[0] += SPERRE_S + 1
    assert not bremse.gesperrt("anna", "10.0.0.1")
    bremse.melde("anna", "10.0.0.1", False)  # nach Ablauf zählt es wieder von vorn
    assert not bremse.gesperrt("anna", "10.0.0.1")
    bremse.melde("anna", "10.0.0.1", True)
    assert not bremse.gesperrt("anna", "10.0.0.1")


def test_bremse_sperrt_nur_den_absender_der_fehlversuche():
    """Wer fremde Passwörter rät, sperrt sich selbst aus, nicht den Inhaber des Kontos."""
    bremse = Bremse(uhr=lambda: 0.0)
    for _ in range(FEHLVERSUCHE_MAX):
        bremse.melde("anna", "203.0.113.9", False)
    assert bremse.gesperrt("anna", "203.0.113.9")
    assert not bremse.gesperrt("anna", "198.51.100.7")


def test_bremse_vergisst_alte_fehlversuche():
    zeit = [0.0]
    bremse = Bremse(uhr=lambda: zeit[0])
    for _ in range(FEHLVERSUCHE_MAX - 1):
        bremse.melde("anna", "10.0.0.1", False)
    zeit[0] += SPERRE_S + 1          # vier Vertipper letzte Woche ...
    bremse.melde("anna", "10.0.0.1", False)
    assert not bremse.gesperrt("anna", "10.0.0.1")   # ... und einer heute sperren nicht


def test_bremse_begrenzt_das_durchprobieren_vieler_namen():
    bremse = Bremse(uhr=lambda: 0.0)
    for i in range(ABSENDER_MAX):
        assert not bremse.gesperrt(f"name{i}", "203.0.113.9")
        bremse.melde(f"name{i}", "203.0.113.9", False)
    assert bremse.gesperrt("noch-ein-name", "203.0.113.9")
    assert not bremse.gesperrt("noch-ein-name", "198.51.100.7")


def test_weiterleitung_nur_auf_eigene_seiten():
    assert _ziel("/bilanz?jahr=2026") == "/bilanz?jahr=2026"
    for fremd in ("https://boese.example/", "//boese.example", "/\\boese.example", "bilanz", ""):
        assert _ziel(fremd) == "/"


def test_bestehende_datenbank_bekommt_die_neuen_tabellen(tmp_path):
    pfad = tmp_path / "winetrack.sqlite"
    Datenbank(pfad)
    with sqlite3.connect(pfad) as con:  # Stand vor den Benutzerkonten nachstellen
        con.execute("DROP TABLE sitzungen")
        con.execute("DROP TABLE benutzer")
    db = Datenbank(pfad)
    assert db.liste_benutzer() == []
    db.lege_benutzer_an("Anna", "chef", "x")
    assert Datenbank(pfad).benutzer_nach_name("ANNA")["name"] == "Anna"


def test_letzter_chef_bleibt_erhalten(tmp_path):
    db = Datenbank(tmp_path / "winetrack.sqlite")
    anna = db.lege_benutzer_an("Anna", "chef", "x")
    bernd = db.lege_benutzer_an("Bernd", "buero", "x")
    with pytest.raises(ValueError):
        db.aendere_benutzer(anna, rolle="buero")
    with pytest.raises(ValueError):
        db.aendere_benutzer(anna, aktiv=False)
    assert db.benutzer_nach_id(anna)["rolle"] == "chef" and db.benutzer_nach_id(anna)["aktiv"]
    db.aendere_benutzer(bernd, rolle="chef")
    db.aendere_benutzer(anna, aktiv=False)  # jetzt gibt es einen zweiten Chef
    with pytest.raises(ValueError):
        db.lege_benutzer_an("anna", "buero", "x")  # Name ist vergeben, auch klein geschrieben


# ------------------------------------------------------------- Anmelden

def test_ohne_anmeldung_kommt_der_browser_zur_anmeldeseite(url):
    antwort = requests.get(f"{url}/bilanz?jahr=2026", headers=BROWSER, timeout=5,
                           allow_redirects=False)
    assert antwort.status_code == 303
    assert antwort.headers["location"] == "/anmelden?weiter=%2Fbilanz%3Fjahr%3D2026"
    # Programme ohne Browser bekommen weiter die klare Absage
    assert requests.get(f"{url}/bilanz", timeout=5).status_code == 401
    # ein abgelaufenes Formular führt nach der Anmeldung zur Startseite, nicht ins Leere
    antwort = requests.post(f"{url}/mittel", headers=BROWSER, data={}, timeout=5,
                            allow_redirects=False)
    assert antwort.headers["location"] == "/anmelden?weiter=%2F"


def test_ersteinrichtung_mit_dem_token(url):
    seite = requests.get(f"{url}/anmelden", timeout=5)
    assert seite.status_code == 200 and "Zugangs-Token" in seite.text
    sitzung = requests.Session()
    falsch = sitzung.post(f"{url}/anmelden", data={"passwort": "falsch"}, timeout=5)
    assert falsch.status_code == 401 and "stimmt nicht" in falsch.text
    antwort = sitzung.post(f"{url}/anmelden", data={"passwort": ADMIN}, timeout=5,
                           allow_redirects=False)
    assert antwort.status_code == 303 and antwort.headers["location"] == "/benutzer"
    keks = antwort.headers["set-cookie"]
    assert "HttpOnly" in keks and "SameSite=lax" in keks
    assert ADMIN not in keks
    # das erste Konto muss ein Chef sein
    antwort = sitzung.post(f"{url}/benutzer", timeout=10, data={
        "aktion": "anlegen", "name": "Bernd", "rolle": "buero", "passwort": BUERO_PW})
    assert antwort.status_code == 400 and "Rolle Chef" in antwort.text
    antwort = sitzung.post(f"{url}/benutzer", timeout=10, data={
        "aktion": "anlegen", "name": "Anna", "rolle": "chef", "passwort": CHEF_PW})
    assert antwort.status_code == 200 and "Konto Anna angelegt." in antwort.text
    # danach zeigt die Anmeldeseite Benutzername und Passwort
    assert "Benutzername" in requests.get(f"{url}/anmelden", timeout=5).text


def test_anmelden_und_abmelden(konten):
    url = konten
    falsch = requests.post(f"{url}/anmelden", data={"name": "Anna", "passwort": "falsch"},
                           timeout=10)
    assert falsch.status_code == 401 and "Benutzername oder Passwort" in falsch.text
    unbekannt = requests.post(f"{url}/anmelden", data={"name": "Niemand", "passwort": CHEF_PW},
                              timeout=10)
    assert unbekannt.status_code == 401
    sitzung = angemeldet(url, "anna", CHEF_PW)  # Groß- und Kleinschreibung egal
    seite = sitzung.get(f"{url}/", timeout=10)
    assert seite.status_code == 200 and "Anna (Chef)" in seite.text
    # wer schon angemeldet ist, landet von der Anmeldeseite gleich am Ziel
    weiter = sitzung.get(f"{url}/anmelden?weiter=/mittel", timeout=5, allow_redirects=False)
    assert weiter.headers["location"] == "/mittel"
    assert sitzung.post(f"{url}/abmelden", timeout=5, allow_redirects=False).status_code == 303
    assert sitzung.get(f"{url}/", timeout=5).status_code == 401


def test_anmeldung_bleibt_nach_neustart_erhalten(tmp_path):
    with starte_server(tmp_path) as url:
        lege_an(url, "Anna", "chef", CHEF_PW)
        kekse = angemeldet(url, "Anna", CHEF_PW).cookies.get_dict()
    with starte_server(tmp_path) as url:
        assert requests.get(f"{url}/", cookies=kekse, timeout=10).status_code == 200
        assert requests.get(f"{url}/", cookies={"wt_sitzung": "erfunden"},
                            timeout=5).status_code == 401


def test_zu_viele_fehlversuche_sperren_die_anmeldung(konten):
    url = konten
    for _ in range(FEHLVERSUCHE_MAX):
        assert requests.post(f"{url}/anmelden", data={"name": "Bernd", "passwort": "falsch"},
                             timeout=10).status_code == 401
    gesperrt = requests.post(f"{url}/anmelden", data={"name": "Bernd", "passwort": BUERO_PW},
                             timeout=10)
    assert gesperrt.status_code == 429 and "fünf Minuten" in gesperrt.text
    angemeldet(url, "Anna", CHEF_PW)  # andere Konten sind nicht betroffen


def test_fremde_fehlversuche_sperren_den_inhaber_nicht_aus(konten):
    """Der Angreifer kommt von einer anderen Adresse als der Chef."""
    url = konten
    fremd, eigen = {"X-Forwarded-For": "203.0.113.9"}, {"X-Forwarded-For": "198.51.100.7"}
    for name in ("Anna", ""):  # ein Konto und die Anmeldung mit dem Zugangs-Token
        for _ in range(FEHLVERSUCHE_MAX):
            assert requests.post(f"{url}/anmelden", data={"name": name, "passwort": "falsch"},
                                 headers=fremd, timeout=10).status_code == 401
        richtig = CHEF_PW if name else ADMIN
        assert requests.post(f"{url}/anmelden", data={"name": name, "passwort": richtig},
                             headers=fremd, timeout=10).status_code == 429
        assert requests.post(f"{url}/anmelden", data={"name": name, "passwort": richtig},
                             headers=eigen, timeout=10, allow_redirects=False).status_code == 303


def test_sitzung_mit_zugangs_token_endet_wenn_das_token_gewechselt_wird(tmp_path):
    """Ein Token wird gewechselt, weil es in falsche Hände kam: Dann gilt auch keine alte
    Anmeldung mehr, die damit entstanden ist."""
    neu = "neues-token-nach-dem-wechsel-0002"
    with starte_server(tmp_path) as url:
        lege_an(url, "Anna", "chef", CHEF_PW)
        mit_token = angemeldet(url, "", ADMIN).cookies.get_dict()
        mit_konto = angemeldet(url, "Anna", CHEF_PW).cookies.get_dict()
        assert requests.get(f"{url}/api/v1/schlaege", cookies=mit_token, timeout=5).ok
    with starte_server(tmp_path) as url:  # Neustart mit demselben Token: Anmeldung bleibt
        assert requests.get(f"{url}/api/v1/schlaege", cookies=mit_token, timeout=5).ok
    with starte_server(tmp_path, zugangs_token=neu) as url:
        assert requests.get(f"{url}/api/v1/schlaege", cookies=mit_token,
                            timeout=5).status_code == 401
        # Anmeldungen mit Benutzername und Passwort sind davon nicht betroffen
        assert requests.get(f"{url}/api/v1/schlaege", cookies=mit_konto, timeout=5).ok
        frisch = requests.Session()
        assert frisch.post(f"{url}/anmelden", data={"name": "", "passwort": neu}, timeout=10,
                           allow_redirects=False).status_code == 303
        assert frisch.get(f"{url}/api/v1/schlaege", timeout=5).ok


def test_alte_token_sitzung_ohne_bindung_gilt_nach_dem_update_nicht_mehr(tmp_path):
    """Sitzungen aus der Zeit vor der Bindung an das Token: einmal neu anmelden."""
    with starte_server(tmp_path) as url:
        kekse = angemeldet(url, "", ADMIN).cookies.get_dict()
    with sqlite3.connect(tmp_path / "winetrack.sqlite") as con:
        con.execute("UPDATE sitzungen SET token = NULL")
    with starte_server(tmp_path) as url:
        assert requests.get(f"{url}/api/v1/schlaege", cookies=kekse,
                            timeout=5).status_code == 401


def test_anmeldung_von_fremder_seite_wird_abgelehnt(konten):
    antwort = requests.post(f"{konten}/anmelden", headers={"Origin": "https://boese.example"},
                            data={"name": "Anna", "passwort": CHEF_PW}, timeout=10)
    assert antwort.status_code == 403


def test_token_bleibt_als_notzugang(konten):
    url = konten
    assert requests.get(f"{url}/api/v1/status", headers=TOKEN, timeout=5).status_code == 200
    assert requests.get(f"{url}/benutzer", auth=("egal", ADMIN), timeout=5).status_code == 200
    sitzung = requests.Session()
    antwort = sitzung.post(f"{url}/anmelden", data={"name": "", "passwort": ADMIN}, timeout=5,
                           allow_redirects=False)
    assert antwort.status_code == 303 and antwort.headers["location"] == "/"
    assert "Verwaltung (Chef)" in sitzung.get(f"{url}/", timeout=10).text


# --------------------------------------------------------------- Rollen

def test_buero_darf_arbeiten_aber_nicht_verwalten(konten, tmp_path):
    url = konten
    buero = angemeldet(url, "Bernd", BUERO_PW)
    for pfad in ("/", "/karte", "/pflanzenschutz", "/bilanz", "/mittel", "/bbch", "/beacons",
                 "/konto", "/api/v1/einsaetze", "/api/v1/pflanzenschutz.csv"):
        assert buero.get(url + pfad, timeout=10).status_code == 200, pfad
    start = buero.get(f"{url}/", timeout=10).text
    assert "Festschreiben" not in start
    # Stammdaten sieht das Büro, ändern kann es dort nichts
    stammdaten = buero.get(f"{url}/stammdaten", timeout=10).text
    assert "Hochladen" not in stammdaten and "Einlesen</button>" not in stammdaten
    assert 'href="/beacons"' in stammdaten and 'href="/benutzer"' not in stammdaten
    for ziel in ("/stammdaten?schlaege=1", "/stammdaten"):
        assert buero.post(url + ziel, timeout=10, headers={"Origin": url},
                          files={"datei": ("s.zip", b"x")}).status_code == 403, ziel
    assert 'href="/benutzer"' not in start
    assert "nur ein Konto mit der Rolle Chef" in buero.get(f"{url}/beacons", timeout=10).text
    # Büroarbeit geht
    antwort = buero.post(f"{url}/bbch", data={"datum": "2026-05-01", "bbch": "55"}, timeout=10,
                         allow_redirects=False)
    assert antwort.status_code == 303
    # Verwaltung nicht
    assert buero.get(f"{url}/benutzer", timeout=5).status_code == 403
    verboten = [
        ("post", "/benutzer", {"aktion": "anlegen", "name": "Neu", "rolle": "chef",
                               "passwort": CHEF_PW}),
        ("post", "/stammdaten?schlaege=1", {}),
        ("post", "/api/v1/schlaege/import", {}),
        ("post", "/api/v1/auswertung/neu", {}),
        ("post", "/auswertung", {"aktion": "festschreiben", "bis": "2026-01-31"}),
        ("post", "/beacons", {"adresse": "aa:bb:cc:dd:ee:ff", "typ": "fahrer", "name": "X"}),
        ("put", "/api/v1/beacons", None),
    ]
    for methode, pfad, daten in verboten:
        antwort = buero.request(methode, url + pfad, data=daten, timeout=10)
        assert antwort.status_code == 403, pfad
        assert "Chef" in antwort.json()["fehler"]
    assert [b["name"] for b in Datenbank(tmp_path / "winetrack.sqlite").liste_benutzer()] == ["Anna", "Bernd"]

    chef = angemeldet(url, "Anna", CHEF_PW)
    start = chef.get(f"{url}/", timeout=10).text
    assert '<a href="/stammdaten" class="">Stammdaten</a>' in start
    stammdaten = chef.get(f"{url}/stammdaten", timeout=10).text
    for text in ("Hochladen", "Einlesen</button>", 'href="/benutzer"', 'href="/schlepper"',
                 '<a href="/stammdaten" class="aktiv">Stammdaten</a>'):
        assert text in stammdaten, text
    # Fahrer & Geräte, Schlepper und Benutzer gehören zu "Stammdaten"
    for pfad in ("/beacons", "/schlepper", "/benutzer"):
        assert '<a href="/stammdaten" class="aktiv">Stammdaten</a>' in chef.get(
            url + pfad, timeout=10).text, pfad
    antwort = chef.post(f"{url}/auswertung", data={"aktion": "festschreiben",
                        "bis": "2026-01-31"}, timeout=10, allow_redirects=False)
    assert antwort.status_code == 303


# ------------------------------------------------------ Konten verwalten

def test_sperren_meldet_sofort_ab_und_freigeben_hebt_es_auf(konten, tmp_path):
    url = konten
    chef, buero = angemeldet(url, "Anna", CHEF_PW), angemeldet(url, "Bernd", BUERO_PW)
    liste = Datenbank(tmp_path / "winetrack.sqlite").liste_benutzer()
    anna, bernd = (b["id"] for b in liste)
    assert buero.get(f"{url}/mittel", timeout=5).status_code == 200
    antwort = chef.post(f"{url}/benutzer", data={"aktion": "sperren", "id": bernd}, timeout=10)
    assert "gesperrt und überall abgemeldet" in antwort.text
    assert buero.get(f"{url}/mittel", timeout=5).status_code == 401
    assert requests.post(f"{url}/anmelden", data={"name": "Bernd", "passwort": BUERO_PW},
                         timeout=10).status_code == 401
    chef.post(f"{url}/benutzer", data={"aktion": "freigeben", "id": bernd}, timeout=10)
    angemeldet(url, "Bernd", BUERO_PW)
    # sich selbst aussperren oder den letzten Chef abschaffen geht nicht
    selbst = chef.post(f"{url}/benutzer", data={"aktion": "sperren", "id": anna}, timeout=10)
    assert selbst.status_code == 400 and "eigene Konto" in selbst.text
    letzter = chef.post(f"{url}/benutzer", data={"aktion": "rolle", "id": anna,
                                                 "rolle": "buero"}, timeout=10)
    assert letzter.status_code == 400 and "mindestens ein Chef" in letzter.text
    doppelt = chef.post(f"{url}/benutzer", data={"aktion": "anlegen", "name": "BERND",
                        "rolle": "buero", "passwort": BUERO_PW}, timeout=10)
    assert doppelt.status_code == 400 and "gibt es schon" in doppelt.text
    kurz = chef.post(f"{url}/benutzer", data={"aktion": "anlegen", "name": "Clara",
                     "rolle": "buero", "passwort": "kurz"}, timeout=10)
    assert kurz.status_code == 400 and "mindestens 10 Zeichen" in kurz.text


def test_rolle_aendern_wirkt_sofort(konten, tmp_path):
    url = konten
    chef, buero = angemeldet(url, "Anna", CHEF_PW), angemeldet(url, "Bernd", BUERO_PW)
    bernd = Datenbank(tmp_path / "winetrack.sqlite").benutzer_nach_name("Bernd")["id"]
    assert buero.get(f"{url}/benutzer", timeout=5).status_code == 403
    chef.post(f"{url}/benutzer", data={"aktion": "rolle", "id": bernd, "rolle": "chef"},
              timeout=10)
    assert buero.get(f"{url}/benutzer", timeout=5).status_code == 200


def test_eigenes_passwort_aendern(konten):
    url = konten
    hier, anderswo = angemeldet(url, "Bernd", BUERO_PW), angemeldet(url, "Bernd", BUERO_PW)
    neu = "ganz-neues-passwort"
    falsch = hier.post(f"{url}/konto", data={"bisher": "falsch", "neu": neu,
                                             "wiederholung": neu}, timeout=10)
    assert falsch.status_code == 400 and "bisherige Passwort" in falsch.text
    ungleich = hier.post(f"{url}/konto", data={"bisher": BUERO_PW, "neu": neu,
                                               "wiederholung": neu + "x"}, timeout=10)
    assert ungleich.status_code == 400 and "stimmen nicht überein" in ungleich.text
    gut = hier.post(f"{url}/konto", data={"bisher": BUERO_PW, "neu": neu, "wiederholung": neu},
                    timeout=10)
    assert gut.status_code == 200 and "Passwort ist geändert" in gut.text
    assert hier.get(f"{url}/mittel", timeout=5).status_code == 200  # hier bleibt man drin
    assert anderswo.get(f"{url}/mittel", timeout=5).status_code == 401
    assert requests.post(f"{url}/anmelden", data={"name": "Bernd", "passwort": BUERO_PW},
                         timeout=10).status_code == 401
    angemeldet(url, "Bernd", neu)


def test_chef_setzt_neues_passwort(konten, tmp_path):
    url = konten
    chef, buero = angemeldet(url, "Anna", CHEF_PW), angemeldet(url, "Bernd", BUERO_PW)
    bernd = Datenbank(tmp_path / "winetrack.sqlite").benutzer_nach_name("Bernd")["id"]
    antwort = chef.post(f"{url}/benutzer", data={"aktion": "passwort", "id": bernd,
                                                 "passwort": "vom-chef-gesetzt"}, timeout=10)
    assert "Neues Passwort für Bernd gesetzt." in antwort.text
    assert buero.get(f"{url}/mittel", timeout=5).status_code == 401  # alte Sitzung beendet
    angemeldet(url, "Bernd", "vom-chef-gesetzt")
    # mit dem Token gibt es kein eigenes Passwort
    antwort = requests.post(f"{url}/konto", headers=TOKEN, timeout=10, data={
        "bisher": ADMIN, "neu": "irgendein-passwort", "wiederholung": "irgendein-passwort"})
    assert antwort.status_code == 400 and "Zugangs-Token" in antwort.text


def test_neues_passwort_ueber_den_namen(konten):
    """So setzt die Verwaltung der Betriebe ein vergessenes Chef-Passwort zurück."""
    url = konten
    alt = angemeldet(url, "Anna", CHEF_PW)
    antwort = requests.post(f"{url}/benutzer", headers=TOKEN, timeout=10, allow_redirects=False,
                            data={"aktion": "passwort", "name": "anna",
                                  "passwort": "zurueckgesetzt-1"})
    assert antwort.status_code == 303
    assert alt.get(f"{url}/mittel", timeout=5).status_code == 401  # überall abgemeldet
    angemeldet(url, "Anna", "zurueckgesetzt-1")
    antwort = requests.post(f"{url}/benutzer", headers=TOKEN, timeout=10, data={
        "aktion": "passwort", "name": "Niemand", "passwort": "zurueckgesetzt-1"})
    assert antwort.status_code == 400 and "nicht gefunden" in antwort.text


# ------------------------------------------------------------- Aussehen

def test_aussehen_wird_ohne_anmeldung_und_ohne_fremde_server_geladen(konten):
    url = konten
    anmeldeseite = requests.get(f"{url}/anmelden", timeout=5).text
    assert '<link rel="stylesheet" href="/static/stil.css' in anmeldeseite
    stil = requests.get(f"{url}/static/stil.css", timeout=5)
    assert stil.status_code == 200 and stil.headers["content-type"].startswith("text/css")
    for schrift in re.findall(r"url\(([^)]+)\)", stil.text):
        datei = requests.get(f"{url}/static/{schrift}", timeout=5)
        assert datei.status_code == 200 and datei.content[:4] == b"wOF2", schrift
    # keine Seite holt etwas von außerhalb (Datenschutz, läuft auch ohne Internet)
    seiten = [anmeldeseite, stil.text]
    chef = angemeldet(url, "Anna", CHEF_PW)
    for pfad in ("/", "/karte", "/pflanzenschutz", "/bilanz", "/mittel", "/bbch", "/beacons",
                 "/benutzer", "/konto", "/einsatz", "/pflanzenschutz/eintrag"):
        antwort = chef.get(url + pfad, timeout=10)
        assert antwort.status_code == 200, pfad
        assert "/static/stil.css" in antwort.text, pfad
        seiten.append(antwort.text)
    for text in seiten:
        assert not re.search(r"""(?:src|href|url\()\s*=?\s*["']?(?:https?:)?//""", text)
    # außerhalb des Ordners gibt es nichts zu holen
    assert requests.get(f"{url}/static/../zugang.py", timeout=5).status_code in (401, 404)
    assert requests.get(f"{url}/static/%2e%2e/zugang.py", timeout=5).status_code == 404

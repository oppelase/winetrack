"""Schlepper in der Oberfläche anlegen, Schlüssel erneuern, sperren – gegen den echten Server."""

from __future__ import annotations

import re
import sqlite3

import pytest
import requests

from testhilfen import ADMIN, SCHLUESSEL, Spur, starte_server
from winetrack_server.db import Datenbank
from winetrack_server.schlepper import SchlepperFehler, pruefe_logger_name

TOKEN = {"X-Admin-Token": ADMIN}
_SCHLUESSEL = re.compile(r"api_schluessel = \S*?([0-9a-f]{48})")


@pytest.fixture
def url(tmp_path):
    with starte_server(tmp_path) as adresse:
        yield adresse


def aktion(url, aktion, name, kopf=TOKEN, **weitere):
    return requests.post(f"{url}/schlepper", headers=kopf, timeout=10, allow_redirects=False,
                         data={"aktion": aktion, "name": name, **weitere})


def lege_an(url, name) -> str:
    antwort = aktion(url, "anlegen", name)
    assert antwort.status_code == 200, antwort.text
    treffer = _SCHLUESSEL.search(antwort.text)
    assert treffer, antwort.text
    return treffer.group(1)


def lade_hoch(url, name, schluessel, start=0.0):
    spur = Spur(start, 0.0).fahre(start + 50, 0.0)
    return requests.post(f"{url}/api/v1/logs", data=spur.jsonl(), timeout=10,
                         headers={"X-Device": name, "X-Api-Key": schluessel})


def test_regeln_fuer_den_namen():
    assert pruefe_logger_name("  fendt-209 ") == "fendt-209"
    for schlecht in ("", "a" * 41, "Fendt 209", "schlepper/1", "über", "x:y"):
        with pytest.raises(SchlepperFehler):
            pruefe_logger_name(schlecht)


def test_angelegter_schlepper_sendet_sofort(url, tmp_path):
    antwort = aktion(url, "anlegen", "fendt-209")
    assert antwort.status_code == 200
    assert antwort.headers["cache-control"] == "no-store"
    schluessel = _SCHLUESSEL.search(antwort.text).group(1)
    # fertige Zeilen für die logger.toml, mit der Adresse des Servers
    assert 'device = &#34;fendt-209&#34;' in antwort.text
    assert f"server_url = &#34;{url}&#34;" in antwort.text

    assert lade_hoch(url, "fendt-209", schluessel).status_code == 200
    beacons = requests.get(f"{url}/api/v1/logger/beacons", timeout=10,
                           headers={"X-Device": "fendt-209", "X-Api-Key": schluessel})
    assert beacons.status_code == 200

    # später nie wieder sichtbar, und in der Datenbank steht nur der Prüfwert
    seite = requests.get(f"{url}/schlepper", headers=TOKEN, timeout=10).text
    assert "fendt-209" in seite and schluessel not in seite
    roh = b"".join(p.read_bytes() for p in tmp_path.glob("winetrack.sqlite*"))
    assert schluessel.encode() not in roh


def test_falscher_schluessel_und_falscher_name(url):
    schluessel = lege_an(url, "fendt-209")
    assert lade_hoch(url, "fendt-209", "f" * 48).status_code == 401
    assert lade_hoch(url, "fendt-209", "").status_code == 401
    # Groß- und Kleinschreibung zählt: der Name im Upload muss genau stimmen
    assert lade_hoch(url, "Fendt-209", schluessel).status_code == 401
    assert lade_hoch(url, "unbekannt", schluessel).status_code == 401


def test_neuer_schluessel_macht_den_alten_ungueltig(url):
    alt = lege_an(url, "fendt-209")
    antwort = aktion(url, "schluessel", "fendt-209")
    assert antwort.status_code == 200
    neu = _SCHLUESSEL.search(antwort.text).group(1)
    assert neu != alt
    assert lade_hoch(url, "fendt-209", alt).status_code == 401
    assert lade_hoch(url, "fendt-209", neu).status_code == 200


def test_sperren_und_freigeben(url):
    schluessel = lege_an(url, "fendt-209")
    assert aktion(url, "sperren", "fendt-209").status_code == 303
    # 401: der Logger behält seine Dateien und sendet nach der Freigabe nach
    assert lade_hoch(url, "fendt-209", schluessel).status_code == 401
    assert "gesperrt" in requests.get(f"{url}/schlepper", headers=TOKEN, timeout=10).text
    assert aktion(url, "freigeben", "fendt-209").status_code == 303
    assert lade_hoch(url, "fendt-209", schluessel).status_code == 200


def test_eingaben_die_abgelehnt_werden(url):
    lege_an(url, "fendt-209")
    for name, text in (("FENDT-209", "gibt es schon"), ("Fendt 209", "nur Buchstaben"),
                       ("schlepper1", "Einstellungen des Servers"),
                       ("fehlt", "gibt es nicht")):
        art = "schluessel" if name == "fehlt" else "anlegen"
        antwort = aktion(url, art, name)
        assert antwort.status_code == 400 and text in antwort.text, (name, antwort.text)
    assert aktion(url, "unsinn", "fendt-209").status_code == 400


def test_logger_aus_den_einstellungen_bleiben_unveraendert(url):
    seite = requests.get(f"{url}/schlepper", headers=TOKEN, timeout=10).text
    assert "schlepper1" in seite and "WINETRACK_GERAETE" in seite
    for art in ("schluessel", "sperren"):
        assert aktion(url, art, "schlepper1").status_code == 400
    assert lade_hoch(url, "schlepper1", SCHLUESSEL["schlepper1"]).status_code == 200


def test_nur_der_chef_von_der_eigenen_seite(url):
    for name, rolle in (("Anna", "chef"), ("Bernd", "buero")):  # das erste Konto ist Chef
        requests.post(f"{url}/benutzer", headers=TOKEN, timeout=10, data={
            "aktion": "anlegen", "name": name, "rolle": rolle, "passwort": "buero-passwort-01"})
    buero = requests.Session()
    buero.post(f"{url}/anmelden", data={"name": "Bernd", "passwort": "buero-passwort-01"},
               timeout=10)
    assert buero.get(f"{url}/schlepper", timeout=10).status_code == 403
    assert buero.post(f"{url}/schlepper", data={"aktion": "anlegen", "name": "x"},
                      timeout=10).status_code == 403
    assert 'href="/schlepper"' not in buero.get(f"{url}/", timeout=10).text
    fremd = aktion(url, "anlegen", "fendt-209", kopf={**TOKEN, "Origin": "https://boese.example"})
    assert fremd.status_code == 403
    assert requests.get(f"{url}/schlepper", timeout=10).status_code == 401


def test_neuer_schlepper_erscheint_in_der_uebersicht(url):
    lege_an(url, "fendt-209")
    seite = requests.get(f"{url}/", headers={**TOKEN, "Accept": "text/html"}, timeout=10).text
    assert "fendt-209" in seite and "hat noch nie Daten geschickt" in seite


def test_logger_werden_nie_geloescht_und_bestehende_datenbank_wird_umgestellt(tmp_path):
    pfad = tmp_path / "alt.sqlite"
    db = Datenbank(pfad)
    with sqlite3.connect(pfad) as con:  # Stand vor dieser Version: ohne Tabelle logger
        con.execute("DROP TRIGGER logger_unloeschbar")
        con.execute("DROP TABLE logger")
    db = Datenbank(pfad)
    db.lege_logger_an("fendt-209", "pruefwert", 1.0)
    assert [z["name"] for z in db.liste_logger()] == ["fendt-209"]
    with sqlite3.connect(pfad) as con, pytest.raises(sqlite3.DatabaseError, match="gesperrt"):
        con.execute("DELETE FROM logger")

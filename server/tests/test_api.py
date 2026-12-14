"""Tests der Web-Schnittstelle gegen den echten, laufenden Server."""

import gzip
import io
import json
import zipfile

import pytest
import requests

from testhilfen import (
    ADMIN,
    RING_A,
    RING_B,
    RING_C,
    SCHLUESSEL,
    Spur,
    starte_server,
    warte_auf_auswertung,
)
from winetrack_server.asgi import einstellungen_aus_umgebung, lies_geraete, lies_parameter
from winetrack_server.shapefile_io import schreibe_zip

ADMIN_KOPF = {"X-Admin-Token": ADMIN}
LOGGER_KOPF = {"X-Device": "schlepper1", "X-Api-Key": SCHLUESSEL["schlepper1"]}
SHAPEFILE = schreibe_zip([
    ([RING_A], {"SCHLAGNR": "12", "SCHLAGBEZ": "Am Berg"}),
    ([RING_B], {"SCHLAGNR": "13", "SCHLAGBEZ": "Im Tal"}),
    ([RING_C], {"SCHLAGNR": "20", "SCHLAGBEZ": "Hinterm Wald"}),
])


@pytest.fixture
def url(tmp_path):
    with starte_server(tmp_path) as adresse:
        yield adresse


def importiere(url, daten=SHAPEFILE, **felder):
    felder.setdefault("antragsjahr", "2025")
    return requests.post(f"{url}/api/v1/schlaege/import", headers=ADMIN_KOPF,
                         files={"datei": ("schlaege.zip", daten)}, data=felder, timeout=10)


def lade_hoch(url, inhalt: bytes, kopf=LOGGER_KOPF):
    return requests.post(f"{url}/api/v1/logs", headers=kopf, data=inhalt, timeout=10)


def arbeitstag() -> Spur:
    spur = Spur(-300, -300)
    spur.fahre(10, -4, v=5).bearbeite(10, 20)
    spur.fahre(20, -50, v=5).fahre(1010, -50, v=5).bearbeite(1010, 1016)
    return spur


def einsaetze(url, **parameter):
    warte_auf_auswertung(url)
    antwort = requests.get(f"{url}/api/v1/einsaetze", headers=ADMIN_KOPF, params=parameter,
                           timeout=10)
    assert antwort.status_code == 200
    return antwort.json()


def test_health_ohne_anmeldung(url):
    assert requests.get(f"{url}/health", timeout=5).json()["status"] == "ok"


def test_import_vorschau_schreibt_nichts(url):
    antwort = importiere(url, vorschau="1")
    assert antwort.status_code == 200
    daten = antwort.json()
    assert daten["anzahl"] == 3 and daten["vorschau"] is True
    assert daten["feld_kennung"] == "SCHLAGNR" and daten["feld_name"] == "SCHLAGBEZ"
    assert requests.get(f"{url}/api/v1/schlaege", headers=ADMIN_KOPF, timeout=5).json() == []


def test_import_und_liste(url):
    daten = importiere(url).json()
    assert daten["neu"] == 3
    schlaege = requests.get(f"{url}/api/v1/schlaege", headers=ADMIN_KOPF, timeout=5).json()
    assert [s["kennung"] for s in schlaege] == ["12", "13", "20"]
    assert schlaege[0]["flaeche_ha"] == pytest.approx(2.0)


def als_zahlenfeld(shapefile: bytes, feld: str) -> bytes:
    """Macht aus einem Textfeld der DBF ein Zahlenfeld, wie es FIONA für die Schlagnummer liefert."""
    ziel = io.BytesIO()
    with zipfile.ZipFile(io.BytesIO(shapefile)) as alt, zipfile.ZipFile(ziel, "w") as neu:
        for name in alt.namelist():
            inhalt = alt.read(name)
            if name.endswith(".dbf"):
                ort = inhalt.index(feld.encode().ljust(11, b"\x00"), 32) + 11
                inhalt = inhalt[:ort] + b"N" + inhalt[ort + 1:]
            neu.writestr(name, inhalt)
    return ziel.getvalue()


def test_schlagnummer_als_kommazahl_wird_ohne_komma_null_uebernommen(url):
    daten = als_zahlenfeld(schreibe_zip([
        ([RING_A], {"SCHLAGNR": "14.0", "SCHLAGBEZ": "Am Berg"}),
        ([RING_B], {"SCHLAGNR": "7.5", "SCHLAGBEZ": "Im Tal"}),
        ([RING_C], {"SCHLAGNR": "", "SCHLAGBEZ": "Hinterm Wald"}),
    ]), "SCHLAGNR")
    assert importiere(url, daten=daten).json()["neu"] == 3
    schlaege = requests.get(f"{url}/api/v1/schlaege", headers=ADMIN_KOPF, timeout=5).json()
    assert sorted(s["kennung"] for s in schlaege) == ["14", "7.5", "Zeile3"]


def test_bestehende_kennungen_mit_komma_null_werden_beim_start_umgestellt(tmp_path):
    import sqlite3

    from winetrack_server.db import Datenbank

    pfad = tmp_path / "alt.sqlite"
    Datenbank(pfad)
    with sqlite3.connect(pfad) as con:  # Stand vor der Umstellung nachbauen
        con.execute("DELETE FROM merker")
        con.executemany(
            "INSERT INTO schlaege (id, kennung, name, antragsjahr, flaeche_ha, geometrie, attribute)"
            " VALUES (?, ?, 'x', ?, 1.0, '[]', '{}')",
            [(1, "14.0", 2026), (2, "8.0", 2026), (3, "8", 2026), (4, "14.0", 2025),
             (5, "7.5", 2026), (6, "Zeile3", 2026)])

    def kennungen():
        with sqlite3.connect(pfad) as con:
            return dict(con.execute("SELECT id, kennung FROM schlaege"))

    Datenbank(pfad)
    # IDs bleiben; "8.0" bleibt stehen, weil es "8" in diesem Jahr schon gibt
    erwartet = {1: "14", 2: "8.0", 3: "8", 4: "14", 5: "7.5", 6: "Zeile3"}
    assert kennungen() == erwartet
    with sqlite3.connect(pfad) as con:  # später bewusst so benannt: bleibt beim nächsten Start
        con.execute("UPDATE schlaege SET kennung = '99.0' WHERE id = 6")
    Datenbank(pfad)
    assert kennungen() == {**erwartet, 6: "99.0"}


def test_neuer_import_trifft_umgestellte_schlaege(tmp_path):
    import sqlite3

    zahl = als_zahlenfeld(schreibe_zip([([RING_A], {"SCHLAGNR": "14.0", "SCHLAGBEZ": "Am Berg"})]),
                          "SCHLAGNR")
    with starte_server(tmp_path) as adresse:
        assert importiere(adresse, daten=zahl).json()["neu"] == 1
    with sqlite3.connect(tmp_path / "winetrack.sqlite") as con:  # wie von Version 0.2.0 importiert
        con.execute("UPDATE schlaege SET kennung = '14.0'")
        con.execute("DELETE FROM merker")
    with starte_server(tmp_path) as adresse:
        daten = importiere(adresse, daten=zahl).json()
        assert (daten["neu"], daten["aktualisiert"], daten["entfernt"]) == (0, 1, 0)


def test_upload_ergibt_einsaetze(url):
    importiere(url)
    antwort = lade_hoch(url, gzip.compress(arbeitstag().jsonl()))
    assert antwort.status_code == 200
    assert antwort.json()["status"] == "ok"
    assert antwort.json()["tage"] == ["2025-11-12"]
    ergebnis = einsaetze(url)
    assert [(e["schlag_kennung"], e["device"]) for e in ergebnis] == [
        ("12", "schlepper1"), ("20", "schlepper1")]
    assert ergebnis[0]["start_text"] == "09:01"  # 08:00 UTC + Anfahrt, in Ortszeit
    assert all("wege_s" not in e for e in ergebnis)  # Fahrzeit gehört zu keinem Schlag


def test_upload_unkomprimiert_und_doppelt(url):
    importiere(url)
    inhalt = arbeitstag().jsonl()
    assert lade_hoch(url, inhalt).json()["status"] == "ok"
    # derselbe Inhalt, diesmal komprimiert: wird als Duplikat erkannt
    assert lade_hoch(url, gzip.compress(inhalt)).json()["status"] == "duplikat"
    assert len(einsaetze(url)) == 2


def test_upload_in_stuecken_ergibt_dasselbe(url):
    importiere(url)
    zeilen = arbeitstag().jsonl().splitlines(keepends=True)
    drittel = len(zeilen) // 3
    # absichtlich in falscher Reihenfolge hochgeladen
    for teil in (zeilen[drittel:2 * drittel], zeilen[:drittel], zeilen[2 * drittel:]):
        assert lade_hoch(url, b"".join(teil)).status_code == 200
    ergebnis = einsaetze(url)
    assert [e["schlag_kennung"] for e in ergebnis] == ["12", "20"]
    assert sum(e["n_punkte"] for e in ergebnis) > 1000


def test_upload_vor_dem_import_wird_nachtraeglich_ausgewertet(url):
    assert lade_hoch(url, arbeitstag().jsonl()).json()["status"] == "ok"
    assert einsaetze(url) == []
    assert importiere(url).json()["neu_auszuwerten"] == 1  # ein Tag mit Daten
    assert len(einsaetze(url)) == 2


def test_defekte_zeilen_werden_gezaehlt_nicht_fatal(url):
    importiere(url)
    inhalt = arbeitstag().jsonl() + b'{"t": 1, "lat": 48.7}\nkein json\n{"t":17629344'
    daten = lade_hoch(url, inhalt).json()
    assert daten["status"] == "ok" and daten["verworfen"] == 3
    assert len(einsaetze(url)) == 2


def test_unplausible_koordinaten_werden_verworfen(url):
    zeile = json.dumps({"t": 1762934400, "lat": 0.0, "lon": 0.0, "q": 1}).encode() + b"\n"
    zeile += json.dumps({"t": 1762934401, "lat": 48.75, "lon": 9.18, "q": 1, "v": 1e9}).encode()
    assert lade_hoch(url, zeile).json() == {
        "status": "ok", "punkte": 1, "verworfen": 1, "tage": ["2025-11-12"]}


def test_upload_ohne_gueltigen_schluessel(url):
    inhalt = arbeitstag().jsonl()
    assert lade_hoch(url, inhalt, {"X-Device": "schlepper1", "X-Api-Key": "falsch"}).status_code == 401
    assert lade_hoch(url, inhalt, {"X-Device": "fremd", "X-Api-Key": "x"}).status_code == 401
    # Schlüssel eines anderen Loggers gilt nicht
    assert lade_hoch(url, inhalt, {"X-Device": "schlepper1",
                                   "X-Api-Key": SCHLUESSEL["schlepper2"]}).status_code == 401
    assert lade_hoch(url, inhalt, {}).status_code == 401


def test_leerer_und_kaputter_upload(url):
    assert lade_hoch(url, b"").status_code == 400
    assert lade_hoch(url, b"\x1f\x8bkaputt").status_code == 400


@pytest.mark.parametrize("pfad", [
    "/", "/api/v1/schlaege", "/api/v1/einsaetze", "/api/v1/einsaetze.csv", "/api/v1/beacons"])
def test_abfragen_brauchen_anmeldung(url, pfad):
    assert requests.get(url + pfad, timeout=5).status_code == 401
    assert requests.get(url + pfad, headers={"X-Admin-Token": "falsch"}, timeout=5).status_code == 401
    assert requests.get(url + pfad, auth=("admin", ADMIN), timeout=5).status_code == 200


def test_schreibende_admin_aufrufe_brauchen_anmeldung(url):
    assert requests.post(f"{url}/api/v1/schlaege/import", timeout=5).status_code == 401
    assert requests.post(f"{url}/api/v1/auswertung/neu", timeout=5).status_code == 401
    assert requests.put(f"{url}/api/v1/beacons", json=[], timeout=5).status_code == 401
    # der Logger-Schlüssel ist kein Admin-Zugang
    assert requests.get(f"{url}/api/v1/einsaetze", headers=LOGGER_KOPF, timeout=5).status_code == 401


def test_import_fehlerfaelle(url):
    assert importiere(url, daten=b"kein zip").status_code == 400
    assert importiere(url, antragsjahr="abc").status_code == 400
    assert importiere(url, antragsjahr="1800").status_code == 400
    antwort = importiere(url, feld_kennung="GIBTSNICHT")
    assert antwort.status_code == 400 and "SCHLAGNR" in antwort.json()["fehler"]
    ohne_datei = requests.post(f"{url}/api/v1/schlaege/import", headers=ADMIN_KOPF,
                               data={"antragsjahr": "2025"}, timeout=5)
    assert ohne_datei.status_code == 400


def test_neuer_import_behaelt_einsaetze_und_ids(url):
    importiere(url)
    lade_hoch(url, arbeitstag().jsonl())
    vorher = einsaetze(url)
    # Neuer Stand: Schlag 13 entfällt, 12 wird umbenannt
    neu = schreibe_zip([
        ([RING_A], {"SCHLAGNR": "12", "SCHLAGBEZ": "Am Berg (neu)"}),
        ([RING_C], {"SCHLAGNR": "20", "SCHLAGBEZ": "Hinterm Wald"}),
    ])
    daten = importiere(url, daten=neu).json()
    assert (daten["neu"], daten["aktualisiert"], daten["entfernt"]) == (0, 2, 1)
    nachher = einsaetze(url)
    assert [e["schlag_id"] for e in nachher] == [e["schlag_id"] for e in vorher]
    assert nachher[0]["schlag_name"] == "Am Berg (neu)"


def test_antragsjahre_werden_getrennt_gefuehrt(url):
    importiere(url, antragsjahr="2025")
    # 2026 gibt es nur noch Schlag C; die Fahrt von 2025 muss davon unberührt bleiben
    importiere(url, daten=schreibe_zip([([RING_C], {"SCHLAGNR": "20", "SCHLAGBEZ": "C"})]),
               antragsjahr="2026")
    lade_hoch(url, arbeitstag().jsonl())
    assert [e["schlag_kennung"] for e in einsaetze(url)] == ["12", "20"]


def test_doppelte_kennungen_ueberschreiben_sich_nicht(url):
    doppelt = schreibe_zip([([RING_A], {"SCHLAGNR": "5"}), ([RING_B], {"SCHLAGNR": "5"})])
    daten = importiere(url, daten=doppelt).json()
    assert daten["anzahl"] == 2 and daten["doppelte_kennungen"] == ["5"]
    schlaege = requests.get(f"{url}/api/v1/schlaege", headers=ADMIN_KOPF, timeout=5).json()
    assert [s["kennung"] for s in schlaege] == ["5", "5#2"]


def test_filter_nach_datum_und_logger(url):
    importiere(url)
    lade_hoch(url, arbeitstag().jsonl())
    assert len(einsaetze(url, von="2025-11-12", bis="2025-11-12")) == 2
    assert einsaetze(url, von="2025-11-13") == []
    assert einsaetze(url, device="schlepper2") == []
    ungueltig = requests.get(f"{url}/api/v1/einsaetze", headers=ADMIN_KOPF,
                             params={"von": "12.11.2025"}, timeout=5)
    assert ungueltig.status_code == 400


def test_csv_export(url):
    importiere(url)
    lade_hoch(url, arbeitstag().jsonl())
    antwort = requests.get(f"{url}/api/v1/einsaetze.csv", headers=ADMIN_KOPF, timeout=5)
    text = antwort.content.decode("utf-8-sig")
    zeilen = text.strip().split("\r\n")
    assert zeilen[0].startswith("Datum;Schlepper;Schlag;Schlagname;Start;Ende")
    assert len(zeilen) == 3
    felder = zeilen[1].split(";")
    assert felder[:4] == ["2025-11-12", "schlepper1", "12", "Am Berg"]
    assert "," in felder[6]  # Dezimalkomma für Excel


def test_beacons_setzen_wertet_neu_aus(url):
    importiere(url)
    spur = Spur(10, -4)
    spur.beacons = ("AA:BB:CC:00:00:01", "aa:bb:cc:00:00:02")
    spur.bearbeite(10, 20)
    lade_hoch(url, spur.jsonl())
    assert einsaetze(url)[0]["fahrer"] is None
    antwort = requests.put(f"{url}/api/v1/beacons", headers=ADMIN_KOPF, timeout=10, json=[
        {"adresse": "aa:bb:cc:00:00:01", "typ": "fahrer", "name": "Thomas"},
        {"adresse": "AA:BB:CC:00:00:02", "typ": "geraet", "name": "Mulcher"},
    ])
    assert antwort.status_code == 200 and len(antwort.json()) == 2
    (e,) = einsaetze(url)
    assert (e["fahrer"], e["geraet"]) == ("Thomas", "Mulcher")


def test_beacons_fehlerhafte_eingabe(url):
    for koerper in ([{"adresse": "x", "typ": "auto", "name": "y"}], {"a": 1},
                    [{"adresse": "x", "typ": "fahrer", "name": "a"},
                     {"adresse": "X", "typ": "fahrer", "name": "b"}]):
        antwort = requests.put(f"{url}/api/v1/beacons", headers=ADMIN_KOPF, json=koerper, timeout=5)
        assert antwort.status_code == 400


def test_neu_auswerten_mit_geaenderten_daten(url):
    importiere(url)
    lade_hoch(url, arbeitstag().jsonl())
    antwort = requests.post(f"{url}/api/v1/auswertung/neu", headers=ADMIN_KOPF, timeout=10)
    assert antwort.json() == {"eingeplant": 1}
    assert len(einsaetze(url)) == 2


def test_oberflaeche_zeigt_einsaetze_und_importiert(url):
    anmeldung = ("admin", ADMIN)
    # importiert wird unter "Stammdaten": erst die Schläge, dann die Weinbaukartei
    stammdaten = requests.get(url + "/stammdaten", auth=anmeldung, timeout=10).text
    assert stammdaten.index("1. Schläge aus dem Flächenantrag") < stammdaten.index("2. Weinbaukartei")
    assert "Noch sind keine Schläge vorhanden" in stammdaten
    seite = requests.post(url + "/stammdaten?schlaege=1", auth=anmeldung, timeout=10,
                          files={"datei": ("s.zip", SHAPEFILE)}, data={"antragsjahr": "2025"})
    assert seite.status_code == 200 and "Import: 3 Schläge" in seite.text
    assert "Vorhandene Schläge (3)" in seite.text and "Am Berg" in seite.text
    lade_hoch(url, arbeitstag().jsonl())
    seite = requests.get(url + "/", auth=anmeldung, timeout=10,
                         params={"von": "2025-11-01", "bis": "2025-11-30"})
    assert "Am Berg" in seite.text and "schlepper1" in seite.text
    fehler = requests.post(url + "/stammdaten?schlaege=1", auth=anmeldung, timeout=10,
                           files={"datei": ("s.zip", b"x")})
    assert fehler.status_code == 400 and "kein gültiges ZIP" in fehler.text
    assert requests.post(url + "/", auth=anmeldung, timeout=10).status_code == 405


def test_oberflaeche_lehnt_fremde_herkunft_ab(url):
    antwort = requests.post(url + "/stammdaten?schlaege=1", auth=("admin", ADMIN),
                            headers={"Origin": "https://boese.example"},
                            files={"datei": ("s.zip", SHAPEFILE)}, timeout=10)
    assert antwort.status_code == 403


def test_schlagnamen_werden_in_html_maskiert(url):
    boese = schreibe_zip([([RING_A], {"SCHLAGNR": "1", "SCHLAGBEZ": "<script>x</script>"})])
    importiere(url, daten=boese)
    seite = requests.get(url + "/stammdaten", auth=("admin", ADMIN), timeout=10)
    assert "<script>x</script>" not in seite.text
    assert "&lt;script&gt;" in seite.text


def test_konfiguration_aus_umgebung(tmp_path):
    cfg = einstellungen_aus_umgebung({
        "WINETRACK_ADMIN_TOKEN": "x" * 20, "WINETRACK_DATEN": str(tmp_path),
        "WINETRACK_GERAETE": "s1:" + "a" * 16 + ", s2:" + "b" * 16,
        "WINETRACK_PUFFER_M": "10,5", "WINETRACK_MIN_DAUER_S": "60",
    })
    assert cfg.geraete_schluessel == {"s1": "a" * 16, "s2": "b" * 16}
    assert cfg.parameter.puffer_m == 10.5 and cfg.parameter.min_dauer_s == 60


@pytest.mark.parametrize("text", ["s1", "s1:kurz", "../boese:" + "a" * 16])
def test_ungueltige_logger_konfiguration(text):
    with pytest.raises(SystemExit):
        lies_geraete(text)


def test_fehlendes_admin_token_und_falsche_zahl():
    with pytest.raises(SystemExit):
        einstellungen_aus_umgebung({})
    with pytest.raises(SystemExit):
        lies_parameter({"WINETRACK_PUFFER_M": "viel"})


def test_betriebsart_und_kupfergrenze_aus_umgebung(tmp_path):
    basis = {"WINETRACK_ADMIN_TOKEN": "x" * 20, "WINETRACK_DATEN": str(tmp_path)}
    cfg = einstellungen_aus_umgebung(basis)
    assert (cfg.betriebsart, cfg.kupfer_max_kg_ha) == ("konventionell", 3.0)
    cfg = einstellungen_aus_umgebung({**basis, "WINETRACK_BETRIEBSART": "Bio",
                                      "WINETRACK_KUPFER_MAX_KG_HA": "4,0"})
    assert (cfg.betriebsart, cfg.kupfer_max_kg_ha) == ("bio", 4.0)
    assert einstellungen_aus_umgebung({**basis, "WINETRACK_KUPFER_MAX_KG_HA": ""}
                                      ).kupfer_max_kg_ha is None
    for falsch in ({"WINETRACK_BETRIEBSART": "demeter"}, {"WINETRACK_KUPFER_MAX_KG_HA": "viel"}):
        with pytest.raises(SystemExit):
            einstellungen_aus_umgebung({**basis, **falsch})


def test_datenbank_der_ersten_version_wird_ergaenzt(tmp_path):
    """Eine bestehende Datenbank ohne die neuen Spalten wird beim Start erweitert."""
    import sqlite3

    from winetrack_server.db import Datenbank

    pfad = tmp_path / "alt.sqlite"
    with sqlite3.connect(pfad) as con:
        con.execute("CREATE TABLE beacons (adresse TEXT PRIMARY KEY, typ TEXT NOT NULL, "
                    "name TEXT NOT NULL)")
        con.execute("INSERT INTO beacons VALUES ('aa:01', 'geraet', 'Spritze')")
    db = Datenbank(pfad)
    assert db.liste_beacons() == [
        {"adresse": "aa:01", "typ": "geraet", "name": "Spritze", "arbeitsgang": "",
         "gueltig_ab": ""}]
    Datenbank(pfad)  # ein zweiter Start ändert nichts mehr


def test_fahrten_getrennt_von_den_einsaetzen(url):
    importiere(url)
    lade_hoch(url, arbeitstag().jsonl())
    fahrten = requests.get(f"{url}/api/v1/fahrten", headers=ADMIN_KOPF, timeout=10).json()
    assert len(fahrten) == 2  # Hof -> Schlag 12, Schlag 12 -> Schlag 20
    assert all("schlag_id" not in f for f in fahrten)
    assert fahrten[0]["start_text"] == "09:00" and fahrten[0]["device"] == "schlepper1"
    e = einsaetze(url)
    assert fahrten[1]["start"] >= e[0]["ende"] and fahrten[1]["ende"] <= e[1]["start"]

    text = requests.get(f"{url}/api/v1/fahrten.csv", headers=ADMIN_KOPF, timeout=10
                        ).content.decode("utf-8-sig")
    zeilen = text.strip().split("\r\n")
    assert zeilen[0] == ("Datum;Schlepper;Beginn;Ende;Fahrzeit (h);Standzeit (h);Strecke (km);"
                         "Fahrer;Anbaugerät")
    assert len(zeilen) == 3
    csv_einsaetze = requests.get(f"{url}/api/v1/einsaetze.csv", headers=ADMIN_KOPF, timeout=10)
    assert "Anfahrt" not in csv_einsaetze.text

    seite = requests.get(url + "/", auth=("admin", ADMIN), timeout=10,
                         params={"von": "2025-11-12", "bis": "2025-11-12"}).text
    assert "Fahrzeiten (keinem Schlag zugeordnet)" in seite and "Anfahrt" not in seite


def test_alte_einsaetze_mit_anfahrt_werden_beim_start_neu_berechnet(tmp_path):
    import sqlite3

    with starte_server(tmp_path) as adresse:
        importiere(adresse)
        lade_hoch(adresse, arbeitstag().jsonl())
    # Zustand der Version 0.1 nachstellen: Einsätze mit Anfahrt, keine Fahrten
    with sqlite3.connect(tmp_path / "winetrack.sqlite") as con:
        con.execute("ALTER TABLE einsaetze ADD COLUMN wege_s REAL NOT NULL DEFAULT 0")
        con.execute("DELETE FROM fahrten")
    with starte_server(tmp_path) as adresse:
        assert len(einsaetze(adresse)) == 2
        assert len(requests.get(f"{adresse}/api/v1/fahrten", headers=ADMIN_KOPF,
                                timeout=10).json()) == 2
    with sqlite3.connect(tmp_path / "winetrack.sqlite") as con:
        spalten = [z[1] for z in con.execute("PRAGMA table_info(einsaetze)")]
    assert "wege_s" not in spalten


def test_datum_in_der_oberflaeche_deutsch():
    from datetime import date, datetime

    from winetrack_server.zugang import datum_de

    assert datum_de("2026-12-03") == "03.12.2026"
    assert datum_de("2026-12-03T20:31:00") == "03.12.2026 20:31"
    assert datum_de("2026-12-03T20:31:05.123") == "03.12.2026 20:31"
    assert datum_de(date(2026, 1, 5)) == "05.01.2026"
    assert datum_de(datetime(2026, 1, 5, 7, 8)) == "05.01.2026 07:08"
    assert datum_de(None) == "" and datum_de("") == ""
    assert datum_de("von Anfang an") == "von Anfang an"


def test_einsaetze_mit_deutschem_datum_csv_bleibt_iso(url):
    lade_hoch(url, arbeitstag().jsonl())
    importiere(url)
    tag = einsaetze(url)[0]["tag"]
    jahr, monat, t = tag.split("-")
    seite = requests.get(f"{url}/", headers={**ADMIN_KOPF, "Accept": "text/html"}, timeout=10,
                         params={"von": tag, "bis": tag}).text
    assert f"<td>{t}.{monat}.{jahr}</td>" in seite and f"<td>{tag}</td>" not in seite
    # Adressen und Formulare behalten das ISO-Format, ebenso CSV und JSON
    assert f"tag={tag}" in seite
    csv_text = requests.get(f"{url}/api/v1/einsaetze.csv", headers=ADMIN_KOPF, timeout=10,
                            params={"von": tag, "bis": tag}).text
    assert tag in csv_text


def test_csv_fuehrt_keine_formeln_aus():
    from winetrack_server.app import _sicher
    from winetrack_server.buero import _sicher as _sicher_bilanz

    for f in (_sicher, _sicher_bilanz):
        for gefaehrlich in ("=1+1", "+1", "-1", "@SUMME(A1)", "\t=1+1", "\r=1+1"):
            assert f(gefaehrlich).startswith("'"), gefaehrlich
        assert f("Am Berg") == "Am Berg"


def test_zahlen_mit_komma_und_menue_fuer_das_handy(url):
    from winetrack_server.zugang import komma

    assert (komma(2.5), komma(2), komma(0.25, 2), komma(1.26, 1)) == ("2,5", "2", "0,25", "1,3")
    assert komma(None) == "" and komma("") == "" and komma("abc") == "abc"
    importiere(url)
    kopf = {**ADMIN_KOPF, "Accept": "text/html"}
    stammdaten = requests.get(f"{url}/stammdaten", headers=kopf, timeout=10).text
    assert '<td class="zahl">2,00</td>' in stammdaten and "2.00" not in stammdaten
    seite = requests.get(f"{url}/", headers=kopf, timeout=10).text
    # das Menü klappt auf dem Handy auf (ohne Skript) und nennt die aktuelle Seite
    assert 'class="menue-schalter"' in seite and '<label for="menue-auf" class="menue-knopf">' in seite
    assert "<b>Einsätze</b>" in seite
    for punkt in ("Einsätze", "Karte", "Pflanzenschutz", "Jahresbilanz", "Mittel", "BBCH-Stand",
                  "Rebflächen", "Stammdaten"):
        assert f">{punkt}</a>" in seite, punkt
    # was selten gebraucht wird, steht als Unterpunkt bei den Stammdaten
    for punkt in ("Fahrer &amp; Geräte", "Schlepper", "Benutzer"):
        assert f">{punkt}</a>" not in seite and f">{punkt}</a>" in stammdaten, punkt
    assert "<b>Stammdaten</b>" in stammdaten and "<b>Schläge und Weinbaukartei</b>" in stammdaten
    kartei = requests.get(f"{url}/kartei", headers=ADMIN_KOPF, timeout=10).text
    assert "<b>Rebflächen</b>" in kartei


def test_stildatei_hat_eine_adresse_die_sich_mit_ihrem_inhalt_aendert(url):
    """Sonst zeigt der Browser nach einem Update die neue Seite mit alten Stilen."""
    import hashlib
    import re
    from pathlib import Path

    import winetrack_server

    stand = hashlib.sha256((Path(winetrack_server.__file__).parent / "static" / "stil.css"
                            ).read_bytes()).hexdigest()[:10]
    for pfad in ("/anmelden", "/"):
        seite = requests.get(url + pfad, headers={**ADMIN_KOPF, "Accept": "text/html"}, timeout=10)
        assert re.search(r'href="/static/stil\.css\?v=([0-9a-f]{10})"', seite.text).group(1) == stand
    assert requests.get(f"{url}/static/stil.css?v={stand}", timeout=10).status_code == 200

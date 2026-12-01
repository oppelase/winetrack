"""Datensicherung und Auswertung im Hintergrund."""

import gzip
import sqlite3
import threading
import time
from datetime import date, datetime
from datetime import time as Uhrzeit
from pathlib import Path

import pytest
import requests

from testhilfen import ADMIN, RING_A, SCHLUESSEL, T0, Spur, starte_server, warte_auf_auswertung
from winetrack_server import sicherung
from winetrack_server.db import Datenbank
from winetrack_server.dienste import Einstellungen, zeitraum_fuer_antragsjahr
from winetrack_server.geo import Polygon
from winetrack_server.hintergrund import Hintergrund
from winetrack_server.shapefile_io import schreibe_zip

ADMIN_KOPF = {"X-Admin-Token": ADMIN}


def datenbank(tmp_path: Path) -> Datenbank:
    db = Datenbank(tmp_path / "winetrack.sqlite")
    db.schreibe_schlaege(2025, [{"kennung": "12", "name": "Am Berg", "flaeche_ha": 2.0,
                                 "polygone": [Polygon(RING_A)], "attribute": {}}])
    return db


def einstellungen(tmp_path: Path, **kw) -> Einstellungen:
    return Einstellungen(daten_verzeichnis=tmp_path, geraete_schluessel={}, admin_token="x" * 20,
                         **kw)


# ------------------------------------------------------------- Sicherung

def test_sicherung_erstellen_und_pruefen(tmp_path):
    db = datenbank(tmp_path)
    s = sicherung.erstelle(Path(db.pfad), tmp_path / "sich", datetime(2026, 11, 11, 2, 30))
    assert s.pfad.name == "winetrack_2026-11-11_023000.sqlite.gz"
    assert sicherung.pruefe(s.pfad)["schlaege"] == 1
    assert [x.pfad for x in sicherung.liste(tmp_path / "sich")] == [s.pfad]
    # keine Arbeitsdateien bleiben liegen
    assert [p.name for p in (tmp_path / "sich").iterdir()] == [s.pfad.name]


def test_sicherung_ist_bei_laufendem_schreiben_stimmig(tmp_path):
    db = datenbank(tmp_path)
    stopp = threading.Event()

    def schreibe():
        i = 0
        while not stopp.is_set():
            db.schreibe_upload("s1", f"h{i}", 0.0, [("s1", float(i), 48.0, 9.0, 0, 0, 4, None, "")], 0)
            i += 1

    thread = threading.Thread(target=schreibe)
    thread.start()
    try:
        for minute in range(5):
            s = sicherung.erstelle(Path(db.pfad), tmp_path / "sich",
                                   datetime(2026, 11, 11, 2, minute))
            assert sicherung.pruefe(s.pfad)["schlaege"] == 1
    finally:
        stopp.set()
        thread.join()


def test_beschaedigte_sicherung_wird_erkannt(tmp_path):
    kaputt = tmp_path / "winetrack_2026-01-01_000000.sqlite.gz"
    kaputt.write_bytes(gzip.compress(b"SQLite format 3\x00" + b"\x00" * 200))
    with pytest.raises(sicherung.SicherungsFehler):
        sicherung.pruefe(kaputt)
    (tmp_path / "abgeschnitten.gz").write_bytes(gzip.compress(b"x" * 1000)[:20])
    with pytest.raises(sicherung.SicherungsFehler, match="entpacken"):
        sicherung.pruefe(tmp_path / "abgeschnitten.gz")


def test_pruefwerkzeug(tmp_path, capsys):
    db = datenbank(tmp_path)
    s = sicherung.erstelle(Path(db.pfad), tmp_path / "sich")
    assert sicherung.main(["pruefen", str(s.pfad)]) == 0
    assert "in Ordnung" in capsys.readouterr().out
    (tmp_path / "x.gz").write_bytes(b"kaputt")
    assert sicherung.main(["pruefen", str(tmp_path / "x.gz")]) == 1
    assert sicherung.main([]) == 2


def test_aufbewahrung(tmp_path):
    ziel = tmp_path / "sich"
    ziel.mkdir()
    namen = []
    # täglich vom 1.1.2023 bis 11.11.2026
    tag = date(2023, 1, 1)
    while tag <= date(2026, 11, 11):
        name = f"winetrack_{tag:%Y-%m-%d}_023000.sqlite.gz"
        (ziel / name).write_bytes(b"x")
        namen.append(name)
        tag = date.fromordinal(tag.toordinal() + 1)
    (ziel / "fremde_datei.txt").write_text("bleibt")
    sicherung.raeume_auf(ziel, behalten_tage=30, behalten_monate=36, heute=date(2026, 11, 11))
    uebrig = sorted(p.name for p in ziel.iterdir())
    taeglich = [n for n in uebrig if n.startswith("winetrack_2026-1")]
    # die letzten 30 Tage (13.10. bis 11.11.) und dazu der 1.10. als Monatssicherung
    assert taeglich[:2] == ["winetrack_2026-10-01_023000.sqlite.gz",
                            "winetrack_2026-10-13_023000.sqlite.gz"]
    assert len(taeglich) == 30 + 1
    monatlich = [n for n in uebrig if n.endswith("-01_023000.sqlite.gz")]
    assert monatlich[0] == "winetrack_2023-12-01_023000.sqlite.gz"  # 36 Monate zurück
    assert len(monatlich) == 36
    assert "fremde_datei.txt" in uebrig
    assert "winetrack_2023-11-30_023000.sqlite.gz" not in uebrig


def test_juengste_sicherung_bleibt_immer(tmp_path):
    ziel = tmp_path / "sich"
    ziel.mkdir()
    (ziel / "winetrack_2020-01-15_023000.sqlite.gz").write_bytes(b"x")
    sicherung.raeume_auf(ziel, 1, 0, heute=date(2026, 11, 11))
    assert len(sicherung.liste(ziel)) == 1


def test_sicherung_faellig_nach_uhrzeit(tmp_path):
    db = datenbank(tmp_path)
    cfg = einstellungen(tmp_path, sicherung_verzeichnis=tmp_path / "sich",
                        sicherung_uhrzeit=Uhrzeit(2, 30))
    h = Hintergrund(db, cfg)
    assert not h._sicherung_faellig(datetime(2026, 11, 11, 2, 0))
    assert h._sicherung_faellig(datetime(2026, 11, 11, 2, 30))
    sicherung.erstelle(Path(db.pfad), tmp_path / "sich", datetime(2026, 11, 11, 3, 0))
    assert not h._sicherung_faellig(datetime(2026, 11, 11, 23, 0))
    assert h._sicherung_faellig(datetime(2026, 11, 12, 2, 31))
    ohne = Hintergrund(db, einstellungen(tmp_path))
    assert not ohne._sicherung_faellig(datetime(2026, 11, 12, 3, 0))
    assert not ohne.sicherung_veraltet()


def test_veraltete_sicherung(tmp_path):
    db = datenbank(tmp_path)
    ziel = tmp_path / "sich"
    h = Hintergrund(db, einstellungen(tmp_path, sicherung_verzeichnis=ziel))
    assert h.sicherung_veraltet()  # noch keine
    sicherung.erstelle(Path(db.pfad), ziel, h.jetzt().replace(year=2020))
    assert h.sicherung_veraltet()
    h.sichere_jetzt()
    assert not h.sicherung_veraltet() and h.status()["sicherung_fehler"] is None


def test_fehlgeschlagene_sicherung_wird_gemeldet(tmp_path):
    db = datenbank(tmp_path)
    blockiert = tmp_path / "datei_statt_ordner"
    blockiert.write_text("x")
    h = Hintergrund(db, einstellungen(tmp_path, sicherung_verzeichnis=blockiert))
    with pytest.raises(sicherung.SicherungsFehler):
        h.sichere_jetzt()
    assert h.status()["sicherung_fehler"]
    assert h.status()["sicherung_veraltet"] is True


# ------------------------------------------------------------ Auswertung

def test_neu_vorgemerkter_tag_geht_waehrend_der_berechnung_nicht_verloren(tmp_path):
    db = datenbank(tmp_path)
    db.plane_auswertung([("s1", "2025-11-12")], 100.0)
    device, tag, eingeplant = db.naechster_auftrag()
    db.plane_auswertung([("s1", "2025-11-12")], 200.0)  # während der Berechnung erneut
    db.auftrag_erledigt(device, tag, eingeplant)
    assert db.anzahl_offen() == 1
    db.auftrag_erledigt(device, tag, 200.0)
    assert db.anzahl_offen() == 0


def test_fehler_an_einem_tag_blockiert_nicht(tmp_path, monkeypatch):
    db = datenbank(tmp_path)
    h = Hintergrund(db, einstellungen(tmp_path))
    import winetrack_server.hintergrund as modul

    def kaputt(db, cfg, device, tag):
        if tag == "2025-11-12":
            raise RuntimeError("Testfehler")

    monkeypatch.setattr(modul, "werte_tag_aus", kaputt)
    db.plane_auswertung([("s1", "2025-11-12"), ("s1", "2025-11-13")], 1.0)
    assert h.arbeite_ab() == 2 and db.anzahl_offen() == 0


def test_zeitraum_fuer_antragsjahr(tmp_path):
    db = datenbank(tmp_path)  # Antragsjahr 2025
    assert zeitraum_fuer_antragsjahr(db, 2025) == (None, None)
    db.schreibe_schlaege(2023, [{"kennung": "1", "name": "x", "flaeche_ha": 1.0,
                                 "polygone": [Polygon(RING_A)], "attribute": {}}])
    db.schreibe_schlaege(2027, [{"kennung": "1", "name": "x", "flaeche_ha": 1.0,
                                 "polygone": [Polygon(RING_A)], "attribute": {}}])
    assert zeitraum_fuer_antragsjahr(db, 2023) == (None, "2024-12-31")
    assert zeitraum_fuer_antragsjahr(db, 2025) == ("2025-01-01", "2026-12-31")
    assert zeitraum_fuer_antragsjahr(db, 2027) == ("2027-01-01", None)


def _lade_hoch(url, spur):
    antwort = requests.post(url + "/api/v1/logs", data=spur.jsonl(), timeout=10,
                            headers={"X-Device": "schlepper1", "X-Api-Key": SCHLUESSEL["schlepper1"]})
    assert antwort.json()["status"] == "ok"


def _importiere(url, jahr):
    return requests.post(url + "/api/v1/schlaege/import", headers=ADMIN_KOPF, timeout=10,
                         files={"datei": ("s.zip", schreibe_zip([([RING_A], {"SCHLAGNR": "12"})]))},
                         data={"antragsjahr": str(jahr)}).json()


def test_import_wertet_nur_die_betroffenen_jahre_neu_aus(tmp_path):
    with starte_server(tmp_path) as url:
        _importiere(url, 2025)
        for start in (T0, T0 + 365 * 86400):  # 12.11.2025 und 12.11.2026
            spur = Spur(10, -4, t=start)
            spur.bearbeite(10, 20)
            _lade_hoch(url, spur)
        warte_auf_auswertung(url)
        assert _importiere(url, 2026)["neu_auszuwerten"] == 1  # nur der Tag 2026
        assert _importiere(url, 2025)["neu_auszuwerten"] == 1  # nur der Tag 2025
        warte_auf_auswertung(url)
        tage = [e["tag"] for e in requests.get(url + "/api/v1/einsaetze", headers=ADMIN_KOPF,
                                               timeout=10).json()]
        assert tage == ["2025-11-12", "2026-11-12"]


def test_seiten_zeigen_laufende_auswertung_und_fehlende_sicherung(tmp_path):
    with starte_server(tmp_path) as url:
        db = Datenbank(tmp_path / "winetrack.sqlite")
        seite = requests.get(url + "/", auth=("x", ADMIN), timeout=10).text
        assert "Datensicherung ist nicht eingerichtet" in seite
        assert "Jetzt sichern" not in seite
        # Auftrag für einen Logger ohne Daten: wird abgearbeitet und verschwindet
        db.plane_auswertung([("unbekannt", "2025-01-01")], 1.0)
        assert "Auswertung läuft im Hintergrund: noch 1 Tag" in requests.get(
            url + "/mittel", auth=("x", ADMIN), timeout=10).text
        requests.post(url + "/api/v1/auswertung/neu", headers=ADMIN_KOPF, timeout=10)
        warte_auf_auswertung(url)


def test_sicherung_ueber_die_oberflaeche(tmp_path):
    ziel = tmp_path / "sicherung"
    with starte_server(tmp_path / "daten", sicherung=ziel) as url:
        # nach dem Start holt der Server eine heute noch fehlende Sicherung sofort nach
        for _ in range(100):
            status = requests.get(url + "/api/v1/status", headers=ADMIN_KOPF, timeout=10).json()
            if status["letzte_sicherung"]:
                break
            time.sleep(0.05)
        assert status["sicherung_aktiv"] and status["letzte_sicherung"]
        assert requests.post(url + "/sicherung", timeout=10).status_code == 401
        antwort = requests.post(url + "/sicherung", auth=("x", ADMIN), timeout=10,
                                allow_redirects=False)
        assert antwort.status_code == 303
        datei = sicherung.letzte(ziel)
        assert sicherung.pruefe(datei.pfad)["schlaege"] == 0
        seite = requests.get(url + "/?gesichert=1", auth=("x", ADMIN), timeout=10).text
        assert "Datensicherung erstellt" in seite and "älter als zwei Tage" not in seite


def test_sicherungs_einstellungen_aus_umgebung(tmp_path):
    from winetrack_server.asgi import einstellungen_aus_umgebung

    basis = {"WINETRACK_ADMIN_TOKEN": "x" * 20, "WINETRACK_DATEN": str(tmp_path)}
    cfg = einstellungen_aus_umgebung(basis)
    assert cfg.sicherung_verzeichnis == Path("/sicherung")
    assert (cfg.sicherung_uhrzeit, cfg.sicherung_tage, cfg.sicherung_monate) == (
        Uhrzeit(2, 30), 30, 36)
    cfg = einstellungen_aus_umgebung({**basis, "WINETRACK_SICHERUNG": "",
                                      "WINETRACK_SICHERUNG_UHRZEIT": "23:15"})
    assert cfg.sicherung_verzeichnis is None and cfg.sicherung_uhrzeit == Uhrzeit(23, 15)
    for falsch in ({"WINETRACK_SICHERUNG_UHRZEIT": "spät"}, {"WINETRACK_SICHERUNG_TAGE": "0"}):
        with pytest.raises(SystemExit):
            einstellungen_aus_umgebung({**basis, **falsch})


def test_datenbank_bleibt_waehrend_hintergrundarbeit_benutzbar(tmp_path):
    """Viele vorgemerkte Tage blockieren weder Upload noch Seiten."""
    with starte_server(tmp_path) as url:
        _importiere(url, 2025)
        spur = Spur(10, -4)
        spur.bearbeite(10, 20)
        _lade_hoch(url, spur)
        db = Datenbank(tmp_path / "winetrack.sqlite")
        db.plane_auswertung([("schlepper1", f"2025-{m:02d}-{d:02d}") for m in range(1, 13)
                             for d in range(1, 29)], 1.0)
        # Neuauswertung eines leeren Zeitraums weckt den Hintergrund-Thread
        requests.post(url + "/api/v1/auswertung/neu", headers=ADMIN_KOPF, timeout=5,
                      params={"von": "2000-01-01", "bis": "2000-01-01"})
        assert requests.get(url + "/", auth=("x", ADMIN), timeout=5).status_code == 200
        warte_auf_auswertung(url, frist_s=60)
        with sqlite3.connect(tmp_path / "winetrack.sqlite") as con:
            assert con.execute("SELECT COUNT(*) FROM einsaetze").fetchone()[0] == 1


def test_nicht_beschreibbarer_ordner_ergibt_klare_meldung(tmp_path):
    from winetrack_server.asgi import pruefe_schreibrecht

    pruefe_schreibrecht(tmp_path / "neu")
    pruefe_schreibrecht(None)
    datei = tmp_path / "datei"
    datei.write_text("x")
    with pytest.raises(SystemExit, match="chown"):
        pruefe_schreibrecht(datei / "unterordner")

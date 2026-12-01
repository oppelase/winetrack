"""Gesamtkette: Empfänger (NMEA) -> Logger -> Upload -> Server -> Einsätze.

Hier laufen der echte Logger-Code und der echte Server zusammen; nachgebaut
ist nur der Empfänger, der die NMEA-Sätze einer simulierten Fahrt liefert.
"""

import threading

import requests

from testhilfen import ADMIN, RING_A, RING_B, RING_C, SCHLUESSEL, Spur, starte_server
from winetrack_logger.config import aus_dict
from winetrack_logger.main import laufe
from winetrack_logger.recorder import Recorder
from winetrack_logger.uploader import Uploader
from winetrack_server.shapefile_io import schreibe_zip

ADMIN_KOPF = {"X-Admin-Token": ADMIN}


class Empfaenger:
    def __init__(self, zeilen, stopp):
        self.zeilen, self.stopp = list(zeilen), stopp

    def readline(self):
        if self.zeilen:
            return self.zeilen.pop(0)
        self.stopp.set()
        return b""

    def write(self, daten):
        return len(daten)


def importiere(url):
    shp = schreibe_zip([
        ([RING_A], {"SCHLAGNR": "12", "SCHLAGBEZ": "Am Berg"}),
        ([RING_B], {"SCHLAGNR": "13", "SCHLAGBEZ": "Im Tal"}),
        ([RING_C], {"SCHLAGNR": "20", "SCHLAGBEZ": "Hinterm Wald"}),
    ])
    antwort = requests.post(f"{url}/api/v1/schlaege/import", headers=ADMIN_KOPF,
                            files={"datei": ("s.zip", shp)}, data={"antragsjahr": "2025"}, timeout=10)
    assert antwort.status_code == 200


def einsaetze(url):
    return requests.get(f"{url}/api/v1/einsaetze", headers=ADMIN_KOPF, timeout=10).json()


def logger_konfig(pfad, url):
    return aus_dict({"logger": {"device": "schlepper1", "daten": str(pfad), "server_url": url,
                                "api_schluessel": SCHLUESSEL["schlepper1"], "rotation_s": 10}})


def test_von_nmea_bis_zum_einsatz(tmp_path):
    spur = Spur(-300, -300)
    spur.fahre(10, -4, v=5)
    spur.beacons = ("aa:bb:cc:00:00:01",)
    spur.bearbeite(10, 20)
    t_arbeitsende = spur.t
    spur.fahre(20, -50, v=5).fahre(-300, -300, v=5)

    with starte_server(tmp_path / "server") as url:
        importiere(url)
        requests.put(f"{url}/api/v1/beacons", headers=ADMIN_KOPF, timeout=10, json=[
            {"adresse": "AA:BB:CC:00:00:01", "typ": "fahrer", "name": "Thomas"}])

        stopp = threading.Event()
        laufe(logger_konfig(tmp_path / "logger", url), Empfaenger(spur.nmea(), stopp), stopp,
              beacons=lambda: ["aa:bb:cc:00:00:01"], abschluss_versuche=1)

        assert list((tmp_path / "logger" / "fertig").iterdir()) == []
        assert len(list((tmp_path / "logger" / "hochgeladen").iterdir())) == 1
        (e,) = einsaetze(url)
        assert e["schlag_kennung"] == "12" and e["device"] == "schlepper1"
        assert e["fahrer"] == "Thomas"
        assert abs(e["ende"] - t_arbeitsende) < 10
        assert e["hinweise"] == []
        # Lage: NMEA rundet auf 1e-7 Minuten, also weit unter einem Zentimeter
        assert e["n_punkte"] > 800


def test_server_faellt_aus_und_daten_kommen_spaeter_vollstaendig_an(tmp_path):
    """Kein Netz während der Arbeit: nichts geht verloren, nichts wird doppelt gezählt."""
    spur = Spur(10, -4)
    spur.bearbeite(10, 20)
    ordner = tmp_path / "logger"
    uhr = [0.0]
    recorder = Recorder(ordner, "schlepper1", rotation_s=300, uhr=lambda: uhr[0])
    from winetrack_logger.main import Aufzeichnung

    aufzeichnung = Aufzeichnung(recorder)
    for i, zeile in enumerate(spur.nmea()):
        uhr[0] = i / 2  # zwei NMEA-Sätze je Sekunde
        aufzeichnung.verarbeite(zeile)
    recorder.schliesse()
    dateien = len(list((ordner / "fertig").iterdir()))
    assert dateien >= 3  # mehrere Teilstücke

    tot = Uploader(ordner, "http://127.0.0.1:1", "schlepper1", SCHLUESSEL["schlepper1"], timeout_s=1)
    assert tot.lade_alle() == (0, dateien)

    with starte_server(tmp_path / "server") as url:
        importiere(url)
        uploader = Uploader(ordner, url, "schlepper1", SCHLUESSEL["schlepper1"])
        assert uploader.lade_alle() == (dateien, 0)
        (e,) = einsaetze(url)
        assert e["n_punkte"] == len(spur.daten)
        assert abs(e["brutto_s"] - (spur.t - spur.daten[0][0])) < 2

        # Der Logger schickt nach einem Absturz alles noch einmal: kein Einfluss
        for pfad in (ordner / "hochgeladen").iterdir():
            pfad.rename(ordner / "fertig" / pfad.name)
        assert uploader.lade_alle() == (dateien, 0)
        (nochmal,) = einsaetze(url)
        assert nochmal["n_punkte"] == e["n_punkte"] and nochmal["brutto_s"] == e["brutto_s"]


def test_logger_uebernimmt_die_beacons_aus_dem_buero(tmp_path):
    """Der Beacon steht nur am Server; der Logger holt die Adresse selbst und zeichnet ihn auf."""
    import time

    from winetrack_logger.geraete import BeaconSpeicher

    mulcher = "aa:bb:cc:00:00:08"
    spur = Spur(10, -4)
    spur.bearbeite(10, 30)
    with starte_server(tmp_path / "server") as url:
        importiere(url)
        antwort = requests.put(f"{url}/api/v1/beacons", headers=ADMIN_KOPF, timeout=10, json=[
            {"adresse": mulcher.upper(), "typ": "geraet", "name": "Mulcher",
             "arbeitsgang": "Mulchen"}])
        assert antwort.status_code == 200
        speicher = BeaconSpeicher([])  # in der Konfiguration des Loggers steht kein Beacon
        stopp = threading.Event()

        class WartenderEmpfaenger(Empfaenger):
            def readline(self):  # liefert erst, wenn die Liste vom Server angekommen ist
                frist = time.time() + 10
                while not speicher.aktuelle() and time.time() < frist:
                    speicher.melde(mulcher, -60)
                    time.sleep(0.02)
                speicher.melde(mulcher, -60)
                return super().readline()

        laufe(logger_konfig(tmp_path / "logger", url), WartenderEmpfaenger(spur.nmea(), stopp),
              stopp, beacons=speicher.aktuelle, beacon_liste=speicher.setze_erlaubt)
        (e,) = einsaetze(url)
        assert (e["geraet"], e["arbeitsgang"]) == ("Mulcher", "Mulchen")
    assert (tmp_path / "logger" / "beacons.json").exists()

import gzip
import json
import os
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

from winetrack_logger.nmea import Position
from winetrack_logger.recorder import Recorder
from winetrack_logger.uploader import Uploader


def pos(t: float, q: int = 4) -> Position:
    return Position(t=t, lat=48.75, lon=9.18, q=q, sats=20, hdop=0.6, v=1.5)


class Uhr:
    def __init__(self):
        self.t = 0.0

    def __call__(self):
        return self.t


def lies(pfad):
    return [json.loads(z) for z in pfad.read_text().splitlines()]


# ----------------------------------------------------------------- Recorder

def test_schreibt_kopf_und_positionen(tmp_path):
    r = Recorder(tmp_path, "schlepper1")
    assert r.schreibe(pos(1000.0), ["aa:01"])
    assert r.schreibe(pos(1001.0))
    r.schliesse()
    (datei,) = (tmp_path / "fertig").glob("*.jsonl")
    assert datei.name.startswith("schlepper1_19700101T001640Z_")
    kopf, erste, zweite = lies(datei)
    assert kopf == {"typ": "kopf", "device": "schlepper1", "version": 1, "start": 1000.0}
    assert erste == {"t": 1000.0, "lat": 48.75, "lon": 9.18, "q": 4, "v": 1.5, "s": 20, "h": 0.6,
                     "b": ["aa:01"]}
    assert "b" not in zweite
    assert list((tmp_path / "offen").iterdir()) == []


def test_doppelte_und_rueckwaertige_zeiten_werden_ausgelassen(tmp_path):
    r = Recorder(tmp_path, "s")
    assert r.schreibe(pos(1000.0))
    assert not r.schreibe(pos(1000.0))
    assert not r.schreibe(pos(999.0))
    assert r.geschrieben == 1


def test_rotation_nach_zeit(tmp_path):
    uhr = Uhr()
    r = Recorder(tmp_path, "s", rotation_s=60, uhr=uhr)
    for i in range(150):
        uhr.t = float(i)
        r.schreibe(pos(1000.0 + i))
    r.schliesse()
    dateien = sorted((tmp_path / "fertig").glob("*.jsonl"))
    assert len(dateien) == 3
    zeiten = [z["t"] for d in dateien for z in lies(d) if "t" in z]
    assert zeiten == [1000.0 + i for i in range(150)]  # nichts verloren, nichts doppelt


def test_daten_liegen_schon_vor_dem_schliessen_auf_der_platte(tmp_path):
    uhr = Uhr()
    r = Recorder(tmp_path, "s", sync_s=5, uhr=uhr)
    for i in range(10):
        uhr.t = float(i)
        r.schreibe(pos(1000.0 + i))
    (offen,) = (tmp_path / "offen").glob("*.jsonl")
    assert len(lies(offen)) >= 7  # spätestens alle 5 s gesichert


def test_reste_nach_absturz_werden_uebernommen(tmp_path):
    r = Recorder(tmp_path, "s")
    r.schreibe(pos(1000.0))
    r._datei.flush()  # Stromausfall: Datei bleibt in offen/ liegen
    (tmp_path / "offen" / "leer.jsonl").write_text("")
    neu = Recorder(tmp_path, "s")
    assert len(list((tmp_path / "fertig").glob("*.jsonl"))) == 1
    assert list((tmp_path / "offen").iterdir()) == []
    neu.schreibe(pos(2000.0))
    neu.schliesse()
    assert len(list((tmp_path / "fertig").glob("*.jsonl"))) == 2


def test_schliessen_ohne_daten_ist_harmlos(tmp_path):
    r = Recorder(tmp_path, "s")
    r.schliesse()
    r.schliesse()
    assert list((tmp_path / "fertig").iterdir()) == []


# ----------------------------------------------------------------- Uploader

class FalscherServer:
    def __init__(self):
        self.status = 200
        self.antwort = {"status": "ok"}
        self.anfragen = []
        aussen = self

        class Behandler(BaseHTTPRequestHandler):
            def do_POST(self):
                inhalt = self.rfile.read(int(self.headers["Content-Length"]))
                aussen.anfragen.append((self.path, dict(self.headers), inhalt))
                self.send_response(aussen.status)
                self.end_headers()
                self.wfile.write(json.dumps(aussen.antwort).encode())

            def log_message(self, *args):
                pass

        self.server = HTTPServer(("127.0.0.1", 0), Behandler)
        self.url = f"http://127.0.0.1:{self.server.server_port}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def stoppe(self):
        self.server.shutdown()
        self.server.server_close()


@pytest.fixture
def server():
    s = FalscherServer()
    yield s
    s.stoppe()


def lege_an(tmp_path, anzahl=2):
    r = Recorder(tmp_path, "s")
    for i in range(anzahl):
        r.schreibe(pos(1000.0 + i))
        r.schliesse()
    return sorted((tmp_path / "fertig").glob("*.jsonl"))


def test_upload_erfolgreich(tmp_path, server):
    dateien = lege_an(tmp_path)
    inhalt = dateien[0].read_bytes()
    u = Uploader(tmp_path, server.url + "/", "s", "schluessel")
    assert u.lade_alle() == (2, 0)
    pfad, kopf, gesendet = server.anfragen[0]
    assert pfad == "/api/v1/logs"
    assert kopf["X-Device"] == "s" and kopf["X-Api-Key"] == "schluessel"
    assert gzip.decompress(gesendet) == inhalt
    assert len(list((tmp_path / "hochgeladen").glob("*.jsonl"))) == 2


def test_duplikat_gilt_als_uebertragen(tmp_path, server):
    lege_an(tmp_path, 1)
    server.antwort = {"status": "duplikat"}
    assert Uploader(tmp_path, server.url, "s", "k").lade_alle() == (1, 0)


def test_serverfehler_laesst_dateien_liegen(tmp_path, server):
    lege_an(tmp_path)
    server.status = 500
    u = Uploader(tmp_path, server.url, "s", "k")
    assert u.lade_alle() == (0, 2)
    assert len(server.anfragen) == 1  # nach dem ersten Fehler abgebrochen
    server.status = 200
    assert u.lade_alle() == (2, 0)


def test_falscher_schluessel_laesst_dateien_liegen(tmp_path, server):
    lege_an(tmp_path, 1)
    server.status = 401
    assert Uploader(tmp_path, server.url, "s", "k").lade_alle() == (0, 1)


def test_abgelehnte_datei_blockiert_die_anderen_nicht(tmp_path, server):
    lege_an(tmp_path)
    server.status = 400
    u = Uploader(tmp_path, server.url, "s", "k")
    assert u.lade_alle() == (0, 0)
    assert len(list((tmp_path / "abgelehnt").glob("*.jsonl"))) == 2


def test_server_nicht_erreichbar(tmp_path):
    lege_an(tmp_path, 1)
    u = Uploader(tmp_path, "http://127.0.0.1:1", "s", "k", timeout_s=1)
    assert u.lade_alle() == (0, 1)


def test_unerwartete_antwort_gilt_nicht_als_erfolg(tmp_path, server):
    lege_an(tmp_path, 1)
    server.antwort = {"hallo": "welt"}
    assert Uploader(tmp_path, server.url, "s", "k").lade_alle() == (0, 1)


def test_alte_hochgeladene_dateien_werden_geloescht(tmp_path, server):
    lege_an(tmp_path, 1)
    u = Uploader(tmp_path, server.url, "s", "k", aufbewahren_tage=1)
    alt = tmp_path / "hochgeladen" / "alt.jsonl"
    alt.write_text("x")
    vor_drei_tagen = time.time() - 3 * 86400
    os.utime(alt, (vor_drei_tagen, vor_drei_tagen))
    u.lade_alle()
    reste = [p.name for p in (tmp_path / "hochgeladen").iterdir()]
    assert "alt.jsonl" not in reste and len(reste) == 1


def test_gleichzeitige_uploads_senden_keine_datei_doppelt(tmp_path, server):
    """Der Upload im Hintergrund und der letzte Upload beim Beenden kommen sich nicht in die Quere."""
    lege_an(tmp_path, anzahl=6)
    u = Uploader(tmp_path, server.url, "s", "k")
    fehler = []

    def lade():
        try:
            u.lade_alle()
        except Exception as exc:  # noqa: BLE001
            fehler.append(exc)

    faeden = [threading.Thread(target=lade) for _ in range(4)]
    for f in faeden:
        f.start()
    for f in faeden:
        f.join()
    assert fehler == [] and len(server.anfragen) == 6 and u.wartend() == 0


def test_beacon_liste_nicht_abrufbar(tmp_path, server):
    assert Uploader(tmp_path, server.url, "s", "k").hole_beacons() is None       # kein GET
    assert Uploader(tmp_path, "http://127.0.0.1:1", "s", "k", timeout_s=1).hole_beacons() is None


def test_weiterleitung_bekommt_den_schluessel_nicht(tmp_path, server):
    """Leitet die Adresse weiter, geht der Schlüssel nicht an das neue Ziel mit."""
    class Umleiter(BaseHTTPRequestHandler):
        def do_GET(self):
            self.do_POST()

        def do_POST(self):
            self.send_response(307)
            self.send_header("Location", server.url + self.path)
            self.end_headers()

        def log_message(self, *a):
            pass

    umleiter = HTTPServer(("127.0.0.1", 0), Umleiter)
    threading.Thread(target=umleiter.serve_forever, daemon=True).start()
    try:
        lege_an(tmp_path, 1)
        u = Uploader(tmp_path, f"http://127.0.0.1:{umleiter.server_port}", "s", "schluessel")
        assert u.lade_alle() == (0, 1)  # gilt als Fehler, die Datei bleibt für später
        assert u.hole_beacons() is None
        assert server.anfragen == []
        assert len(list((tmp_path / "fertig").glob("*.jsonl"))) == 1
    finally:
        umleiter.shutdown()

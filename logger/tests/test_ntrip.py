"""NTRIP-Client gegen einen nachgebauten Korrekturdatendienst."""

import base64
import socket
import threading
import time

import pytest

from winetrack_logger.ntrip import NtripClient, NtripFehler

GGA = "$GNGGA,083559.00,4845.0000,N,00911.0000,E,4,20,0.6,300.0,M,47.0,M,1.0,0000*5E"


class FalscherDienst:
    """Nimmt Verbindungen an und antwortet je Verbindung mit der nächsten Antwort."""

    def __init__(self, antworten: list[bytes], danach_schliessen: bool = True):
        self.sock = socket.socket()
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen(5)
        self.port = self.sock.getsockname()[1]
        self.antworten = list(antworten)
        self.anfragen: list[bytes] = []
        self.empfangen: list[bytes] = []
        self._schliessen = danach_schliessen
        threading.Thread(target=self._laufe, daemon=True).start()

    def _laufe(self):
        while self.antworten:
            try:
                verbindung, _ = self.sock.accept()
            except OSError:
                return
            with verbindung:
                verbindung.settimeout(2)
                anfrage = b""
                while b"\r\n\r\n" not in anfrage:
                    anfrage += verbindung.recv(1024)
                self.anfragen.append(anfrage)
                verbindung.sendall(self.antworten.pop(0))
                try:
                    self.empfangen.append(verbindung.recv(1024))
                except TimeoutError:
                    pass
                if not self._schliessen:
                    time.sleep(1.5)

    def schliesse(self):
        self.sock.close()


def client(dienst, senke, **kw):
    kw.setdefault("gga_intervall_s", 0.05)
    kw.setdefault("timeout_s", 1.0)
    kw.setdefault("wartezeit_max_s", 0.2)
    return NtripClient("127.0.0.1", dienst.port, "VRS_3_4G_BW", "nutzer", "pass wort",
                       rtcm_senke=senke, gga_quelle=lambda: GGA, **kw)


def laufe_kurz(c, bedingung, frist=5.0):
    thread = threading.Thread(target=c.laufe, daemon=True)
    thread.start()
    ende = time.time() + frist
    while time.time() < ende and not bedingung():
        time.sleep(0.02)
    c.stoppe()
    thread.join(timeout=5)
    assert not thread.is_alive()


def test_anmeldung_daten_und_gga():
    dienst = FalscherDienst([b"ICY 200 OK\r\n\r\n\xd3\x00\x04RTCM"])
    daten = bytearray()
    c = client(dienst, daten.extend)
    laufe_kurz(c, lambda: dienst.empfangen and daten)
    anfrage = dienst.anfragen[0].decode()
    assert anfrage.startswith("GET /VRS_3_4G_BW HTTP/1.0\r\n")
    assert "Authorization: Basic " + base64.b64encode(b"nutzer:pass wort").decode() in anfrage
    assert "User-Agent: NTRIP " in anfrage
    assert daten.endswith(b"\xd3\x00\x04RTCM")
    assert dienst.empfangen[0].startswith(GGA.encode())
    assert c.bytes_empfangen >= 7


def test_http_antwort_mit_kopfzeilen():
    dienst = FalscherDienst([b"HTTP/1.1 200 OK\r\nContent-Type: gnss/data\r\n\r\nABC"])
    daten = bytearray()
    laufe_kurz(client(dienst, daten.extend), lambda: daten)
    assert bytes(daten) == b"ABC"


def test_verbindet_nach_abbruch_neu():
    dienst = FalscherDienst([b"ICY 200 OK\r\n\r\nEINS", b"ICY 200 OK\r\n\r\nZWEI"])
    daten = bytearray()
    laufe_kurz(client(dienst, daten.extend), lambda: b"ZWEI" in daten)
    assert b"EINS" in daten and b"ZWEI" in daten
    assert len(dienst.anfragen) == 2


@pytest.mark.parametrize("antwort, meldung", [
    (b"HTTP/1.0 401 Unauthorized\r\n\r\n", "Anmeldung"),
    (b"SOURCETABLE 200 OK\r\n\r\n", "Mountpoint"),
    (b"HTTP/1.0 500 Fehler\r\n\r\n", "unerwartete Antwort"),
])
def test_fehlermeldungen(antwort, meldung):
    dienst = FalscherDienst([antwort])
    c = client(dienst, lambda daten: None)
    with pytest.raises(NtripFehler, match=meldung):
        c._sitzung()


def test_dienst_nicht_erreichbar_beendet_nicht():
    dienst = FalscherDienst([])
    dienst.schliesse()
    c = client(dienst, lambda daten: None)
    thread = threading.Thread(target=c.laufe, daemon=True)
    thread.start()
    time.sleep(0.4)
    assert thread.is_alive()  # versucht es weiter
    c.stoppe()
    thread.join(timeout=5)
    assert not thread.is_alive()


def test_stille_leitung_wird_erkannt():
    dienst = FalscherDienst([b"ICY 200 OK\r\n\r\n"], danach_schliessen=False)
    c = client(dienst, lambda daten: None, timeout_s=0.3)
    with pytest.raises(NtripFehler, match="keine Korrekturdaten"):
        c._sitzung()

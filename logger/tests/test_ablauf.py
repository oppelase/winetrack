"""Konfiguration, Beacons, Nachlauf und die Hauptschleife mit nachgebautem Empfänger."""

import json
import threading

import pytest

from testhilfen import Spur
from winetrack_logger.config import KonfigFehler, aus_dict, lies
from winetrack_logger.geraete import BeaconSpeicher
from winetrack_logger.main import (
    Aufzeichnung,
    FehlenderEmpfaenger,
    Nachlauf,
    laufe,
    oeffne_empfaenger,
)
from winetrack_logger.recorder import Recorder

MINIMAL = {"logger": {"device": "schlepper1", "daten": "/tmp/x", "server_url": "http://server:8080",
                      "api_schluessel": "geheim"}}


class Uhr:
    def __init__(self):
        self.t = 0.0

    def __call__(self):
        return self.t


# ------------------------------------------------------------ Konfiguration

def test_minimale_konfiguration():
    cfg = aus_dict(MINIMAL)
    assert cfg.device == "schlepper1" and cfg.ntrip is None and cfg.zuendung is None
    assert cfg.gnss_baud == 115200 and cfg.beacons.adressen == []


def test_vollstaendige_beispieldatei_ist_gueltig():
    from pathlib import Path

    cfg = lies(Path(__file__).parents[1] / "config.example.toml")
    assert cfg.ntrip.port == 2101 and cfg.zuendung.nachlauf_s == 600
    assert cfg.beacons.adressen == [a.lower() for a in cfg.beacons.adressen]
    assert cfg.led_pin is not None


@pytest.mark.parametrize("aenderung, meldung", [
    ({"logger": {**MINIMAL["logger"], "device": "../x"}}, "device"),
    ({"logger": {**MINIMAL["logger"], "server_url": "server:8080"}}, "http"),
    ({"logger": {k: v for k, v in MINIMAL["logger"].items() if k != "api_schluessel"}}, "api_schluessel"),
    ({**MINIMAL, "ntrip": {"host": "sapos"}}, "mountpoint"),
    ({**MINIMAL, "zuendung": {}}, "pin"),
    ({**MINIMAL, "gnss": {"baud": "schnell"}}, "Ungültig"),
    ({"logger": {**MINIMAL["logger"], "rotation_s": 1}}, "rotation_s"),
    ({}, "device"),
])
def test_fehlerhafte_konfiguration(aenderung, meldung):
    with pytest.raises(KonfigFehler, match=meldung):
        aus_dict(aenderung)


def test_kaputtes_toml(tmp_path):
    datei = tmp_path / "k.toml"
    datei.write_text("[logger\n")
    with pytest.raises(KonfigFehler, match="TOML"):
        lies(datei)


# ------------------------------------------------------------------ Beacons

def test_beacons_nur_bekannte_nahe_und_aktuelle():
    s = BeaconSpeicher(["AA:01", "aa:02"], rssi_min=-80, haltezeit_s=15)
    s.melde("aa:01", -60, jetzt=100)
    s.melde("AA:02", -90, jetzt=100)   # zu schwach
    s.melde("ff:99", -40, jetzt=100)   # fremdes Gerät: wird nie gespeichert
    assert s.aktuelle(jetzt=105) == ["aa:01"]
    assert s.aktuelle(jetzt=116) == []
    assert "ff:99" not in s._gesehen


# ----------------------------------------------------------------- Nachlauf

def test_nachlauf_ueberbrueckt_kurze_stopps():
    uhr = Uhr()
    n = Nachlauf(600, uhr)
    assert not n.beenden(True)
    uhr.t = 100
    assert not n.beenden(False)
    uhr.t = 400
    assert not n.beenden(False)
    uhr.t = 450
    assert not n.beenden(True)       # Zündung wieder an: Zähler beginnt neu
    uhr.t = 500
    assert not n.beenden(False)
    uhr.t = 1099
    assert not n.beenden(False)
    uhr.t = 1100
    assert n.beenden(False)


# ------------------------------------------------------------- Aufzeichnung

def test_aufzeichnung_schreibt_positionen_mit_beacons(tmp_path):
    uhr = Uhr()
    spur = Spur(10, -4)
    spur.fahre(10, 20)
    a = Aufzeichnung(Recorder(tmp_path, "s"), beacons=lambda: ["aa:01"], uhr=uhr)
    assert a.zustand() == "keine"
    geschrieben = sum(a.verarbeite(z) for z in spur.nmea())
    assert geschrieben == len(spur.daten)
    assert a.zustand() == "rtk"
    uhr.t = 10
    assert a.zustand() == "keine"  # seit 10 s keine Position mehr
    a._recorder.schliesse()
    (datei,) = (tmp_path / "fertig").glob("*.jsonl")
    zeilen = [json.loads(z) for z in datei.read_text().splitlines()][1:]
    assert all(z["b"] == ["aa:01"] and z["q"] == 4 for z in zeilen)


def test_aufzeichnung_uebersteht_binaerdaten(tmp_path):
    a = Aufzeichnung(Recorder(tmp_path, "s"))
    assert a.verarbeite(b"\xb5b\x01\x07\xff\xfe") is False
    assert a.verarbeite(b"") is False


def test_zustand_ohne_rtk(tmp_path):
    spur = Spur(10, -4, q=1)
    a = Aufzeichnung(Recorder(tmp_path, "s"), uhr=Uhr())
    for z in spur.fahre(10, 0).nmea():
        a.verarbeite(z)
    assert a.zustand() == "position"


# ------------------------------------------------------------ Hauptschleife

class FalscherEmpfaenger:
    def __init__(self, zeilen, stopp=None):
        self.zeilen, self.stopp = list(zeilen), stopp
        self.geschrieben = bytearray()

    def readline(self):
        if self.zeilen:
            return self.zeilen.pop(0)
        if self.stopp:
            self.stopp.set()
        return b""

    def write(self, daten):
        self.geschrieben.extend(daten)


def konfig(tmp_path, **zusatz):
    roh = {"logger": {**MINIMAL["logger"], "daten": str(tmp_path),
                      "server_url": "http://127.0.0.1:1"}, **zusatz}
    return aus_dict(roh)


def test_hauptschleife_zeichnet_auf_und_haelt_daten_bei_fehlendem_server(tmp_path):
    stopp = threading.Event()
    spur = Spur(10, -4)
    spur.fahre(10, 50)
    zustaende = []
    wegen_zuendung = laufe(konfig(tmp_path), FalscherEmpfaenger(spur.nmea(), stopp), stopp,
                           led=zustaende.append, abschluss_versuche=1)
    assert wegen_zuendung is False
    (datei,) = (tmp_path / "fertig").glob("*.jsonl")  # Server fehlt: Datei wartet
    assert len(datei.read_text().splitlines()) == len(spur.daten) + 1
    assert "rtk" in zustaende and zustaende[-1] == "keine"


def test_hauptschleife_endet_wenn_zuendung_aus(tmp_path):
    stopp = threading.Event()
    spur = Spur(10, -4)
    spur.fahre(10, 20)
    cfg = konfig(tmp_path, zuendung={"pin": 12, "nachlauf_s": 0})
    aufrufe = []

    def zuendung():
        aufrufe.append(1)
        return len(aufrufe) < 5

    assert laufe(cfg, FalscherEmpfaenger(spur.nmea()), stopp, zuendung=zuendung,
                 abschluss_versuche=1) is True
    assert stopp.is_set()
    assert len(list((tmp_path / "fertig").glob("*.jsonl"))) == 1


def test_hauptschleife_uebersteht_lesefehler(tmp_path):
    stopp = threading.Event()

    class Kaputt(FalscherEmpfaenger):
        def readline(self):
            stopp.set()
            raise OSError("USB getrennt")

    assert laufe(konfig(tmp_path), Kaputt([]), stopp, abschluss_versuche=1) is False


def test_empfaenger_wird_nach_usb_stoerung_neu_geoeffnet(tmp_path):
    """Wackelkontakt: Der alte Anschluss liefert nur noch Fehler, der neu geöffnete wieder Daten."""
    stopp = threading.Event()
    spur = Spur(10, -4)
    spur.fahre(10, 30)
    geschlossen, versuche = [], []

    class Getrennt(FalscherEmpfaenger):
        def readline(self):
            raise OSError("USB getrennt")

        def close(self):
            geschlossen.append(1)

    def neu_oeffnen():
        versuche.append(1)
        if len(versuche) < 3:
            raise OSError("noch nicht wieder da")
        return FalscherEmpfaenger(spur.nmea(), stopp)

    laufe(konfig(tmp_path), Getrennt([]), stopp, abschluss_versuche=1, neu_oeffnen=neu_oeffnen,
          wartezeit_s=0.01)
    assert len(versuche) == 3 and geschlossen
    (datei,) = (tmp_path / "fertig").glob("*.jsonl")
    assert len(datei.read_text().splitlines()) == len(spur.daten) + 1


def test_fehlender_empfaenger_beim_start_bricht_nicht_ab():
    def oeffne():
        raise OSError("could not open port /dev/serial/by-id/u-blox")

    empfaenger = oeffne_empfaenger(oeffne)
    assert isinstance(empfaenger, FehlenderEmpfaenger)
    with pytest.raises(OSError, match="could not open port"):
        empfaenger.readline()
    with pytest.raises(OSError):
        empfaenger.write(b"rtcm")
    echt = FalscherEmpfaenger([])
    assert oeffne_empfaenger(lambda: echt) is echt


def test_ohne_empfaenger_wird_bei_stromausfall_trotzdem_heruntergefahren(tmp_path):
    """Steckertest: Empfänger fehlt seit dem Start, dann fällt der Strom aus."""
    stopp = threading.Event()
    cfg = konfig(tmp_path, zuendung={"pin": 6, "nachlauf_s": 0})
    versuche = []

    def neu_oeffnen():
        versuche.append(1)
        raise OSError("immer noch nicht da")

    def zuendung():
        return len(versuche) < 3  # nach ein paar Versuchen: Strom weg

    assert laufe(cfg, FehlenderEmpfaenger("nicht angeschlossen"), stopp, zuendung=zuendung,
                 abschluss_versuche=1, neu_oeffnen=neu_oeffnen, wartezeit_s=0.01) is True
    assert len(versuche) >= 3


def test_kein_herunterfahren_wenn_die_zuendung_wieder_an_ist(tmp_path):
    """Wird während des letzten Uploads wieder gestartet, darf der Rechner nicht ausgehen."""
    stopp = threading.Event()
    cfg = konfig(tmp_path, zuendung={"pin": 12, "nachlauf_s": 0})
    aufrufe = []

    def zuendung():
        aufrufe.append(1)
        return len(aufrufe) != 3  # einmal kurz aus, danach wieder an

    assert laufe(cfg, FalscherEmpfaenger(Spur(10, -4).fahre(10, 20).nmea()), stopp,
                 zuendung=zuendung, abschluss_versuche=1) is False
    assert stopp.is_set()


def test_voller_speicher_beendet_den_logger_nicht(tmp_path, monkeypatch):
    stopp = threading.Event()
    spur = Spur(10, -4)
    spur.fahre(10, 20)

    def voll(self, pos, beacons=None):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(Recorder, "schreibe", voll)
    assert laufe(konfig(tmp_path), FalscherEmpfaenger(spur.nmea(), stopp), stopp,
                 abschluss_versuche=1, wartezeit_s=0.0) is False


def test_beacon_liste_laesst_sich_ersetzen():
    speicher = BeaconSpeicher(["AA:01"], rssi_min=-80, haltezeit_s=10)
    speicher.melde("aa:01", -60, jetzt=100.0)
    speicher.setze_erlaubt(["aa:02"])
    speicher.melde("aa:01", -60, jetzt=101.0)
    speicher.melde("AA:02", -60, jetzt=101.0)
    assert speicher.aktuelle(jetzt=102.0) == ["aa:02"]


def test_zuletzt_geholte_beacon_liste_gilt_auch_ohne_netz(tmp_path):
    (tmp_path / "beacons.json").write_text(json.dumps(["AA:09"]))
    stopp = threading.Event()
    listen = []
    cfg = konfig(tmp_path, beacons={"adressen": ["aa:01"]})
    laufe(cfg, FalscherEmpfaenger([], stopp), stopp, abschluss_versuche=1,
          beacon_liste=listen.append)
    assert listen[0] == ["aa:01", "aa:09"]  # Konfiguration und gemerkte Liste vom Server


def test_haltezeit_ueberbrueckt_verpasste_aussendungen():
    """Sendet der Beacon alle 3 s, darf der Logger viele Aussendungen in Folge verpassen."""
    cfg = aus_dict(MINIMAL)
    assert cfg.beacons.haltezeit_s == 60
    speicher = BeaconSpeicher(["aa:01"], cfg.beacons.rssi_min, cfg.beacons.haltezeit_s)
    speicher.melde("aa:01", -60, jetzt=0.0)
    assert speicher.aktuelle(jetzt=57.0) == ["aa:01"]  # 18 Aussendungen verpasst
    assert speicher.aktuelle(jetzt=61.0) == []


def test_zuendung_aktiv_low_aus_der_konfiguration():
    cfg = aus_dict({**MINIMAL, "zuendung": {"pin": 6, "aktiv": "low"}})
    assert cfg.zuendung.aktiv_low is True and cfg.zuendung.halte_pin is None
    assert aus_dict({**MINIMAL, "zuendung": {"pin": 12}}).zuendung.aktiv_low is False
    with pytest.raises(KonfigFehler, match="aktiv"):
        aus_dict({**MINIMAL, "zuendung": {"pin": 6, "aktiv": "unten"}})


def test_zuendung_aktiv_low_liest_den_pin_umgekehrt(monkeypatch):
    import sys
    import types

    from winetrack_logger.geraete import Zuendung

    pegel = {"hoch": False}

    class Eingang:
        def __init__(self, pin, pull_up=False, active_state=None):
            self.aufruf = (pin, pull_up, active_state)

        @property
        def value(self):
            # wie gpiozero: mit active_state=False ist der Wert 1, wenn der Pin auf Masse liegt
            return int(pegel["hoch"] != (self.aufruf[2] is False))

    monkeypatch.setitem(sys.modules, "gpiozero",
                        types.SimpleNamespace(DigitalInputDevice=Eingang, OutputDevice=None))
    usv = Zuendung(6, aktiv_low=True)
    assert usv._eingang.aufruf == (6, None, False)
    assert usv.an() is True      # Pin auf Masse: Strom da
    pegel["hoch"] = True
    assert usv.an() is False     # Pin hoch: Strom weg
    normal = Zuendung(12)
    assert normal._eingang.aufruf == (12, False, None) and normal.an() is True  # Pin hoch: an

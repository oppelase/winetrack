import pytest

from winetrack_logger.nmea import Zusammensetzer, pruefsumme, zerlege


def satz(inhalt: str) -> str:
    return f"${inhalt}*{pruefsumme(inhalt)}\r\n"


RMC = satz("GNRMC,083559.00,A,4845.0000,N,00911.0000,E,3.888,77.5,121125,,,R")
GGA = satz("GNGGA,083559.00,4845.0000,N,00911.0000,E,4,20,0.6,300.0,M,47.0,M,1.0,0000")


def test_pruefsumme_bekannter_satz():
    # Beispielsatz aus der NMEA-Dokumentation, Prüfsumme 47
    inhalt = "GPGGA,123519,4807.038,N,01131.000,E,1,08,0.9,545.4,M,46.9,M,,"
    assert pruefsumme(inhalt) == "47"
    assert zerlege(f"${inhalt}*47")[0] == "GPGGA"


def test_falsche_pruefsumme_wird_verworfen():
    assert zerlege(GGA.replace("4845.0000", "4845.0001")) is None


@pytest.mark.parametrize("zeile", ["", "Unsinn", "$GNGGA,ohne,stern", "$*", "$GNGGA*", "\xb5b\x01\x07"])
def test_muell_wird_verworfen(zeile):
    assert zerlege(zeile) is None
    assert Zusammensetzer().verarbeite(zeile) is None


def test_position_aus_rmc_und_gga():
    z = Zusammensetzer()
    assert z.verarbeite(RMC) is None
    pos = z.verarbeite(GGA)
    assert pos.t == 1762936559.0  # 12.11.2025 08:35:59 UTC
    assert pos.lat == pytest.approx(48.75)
    assert pos.lon == pytest.approx(9.1833333)
    assert (pos.q, pos.sats, pos.hdop) == (4, 20, 0.6)
    assert pos.v == pytest.approx(2.0, abs=0.01)  # 3,888 Knoten
    assert z.letzte_gga == GGA.strip()


def test_ohne_datum_keine_position():
    assert Zusammensetzer().verarbeite(GGA) is None


def test_ungueltiges_rmc_liefert_kein_datum():
    z = Zusammensetzer()
    z.verarbeite(satz("GNRMC,083559.00,V,,,,,,,121125,,,N"))
    assert z.verarbeite(GGA) is None


def test_gga_ohne_fix_wird_verworfen():
    z = Zusammensetzer()
    z.verarbeite(RMC)
    assert z.verarbeite(satz("GNGGA,083559.00,,,,,0,00,99.9,,,,,,")) is None
    assert z.letzte_gga is None


def test_sued_und_westhalbkugel():
    z = Zusammensetzer()
    z.verarbeite(RMC)
    pos = z.verarbeite(satz("GNGGA,083559.00,3330.0000,S,07030.0000,W,1,08,1.0,500.0,M,,M,,"))
    assert (pos.lat, pos.lon) == (pytest.approx(-33.5), pytest.approx(-70.5))


def test_mitternacht_zwischen_rmc_und_gga():
    z = Zusammensetzer()
    z.verarbeite(satz("GNRMC,235959.00,A,4845.0000,N,00911.0000,E,0.0,0.0,121125,,,R"))
    pos = z.verarbeite(satz("GNGGA,000000.00,4845.0000,N,00911.0000,E,4,20,0.6,300.0,M,47.0,M,,"))
    assert pos.t == 1762992000.0  # 13.11.2025 00:00:00 UTC


def test_verstuemmelte_felder_fuehren_nicht_zum_absturz():
    z = Zusammensetzer()
    z.verarbeite(RMC)
    for inhalt in ("GNGGA,08,4845.0,N,00911.0,E,4", "GNGGA,083559.00,48,N,009,E,4,20,0.6",
                   "GNGGA,083559.00,4845.0000,X,00911.0000,E,4,20,0.6,300.0,M,47.0,M,,",
                   "GNRMC,083559.00,A,4845.0000,N,00911.0000,E,3.8,77.5,99,,,R", "GNGGA"):
        assert z.verarbeite(satz(inhalt)) is None

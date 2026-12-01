import io
import zipfile

import pytest

from testhilfen import NORD0, OST0, RING_A, RING_B
from winetrack_server.geo import utm_rueckwaerts
from winetrack_server.shapefile_io import (
    PRJ_UTM32,
    PRJ_WGS84,
    ShapefileFehler,
    lies_zip,
    schreibe_zip,
)

FLAECHEN = [
    ([RING_A], {"SCHLAGNR": "12", "SCHLAGBEZ": "Am Berg", "FLIK": "DEBWLI0412345678"}),
    ([RING_B], {"SCHLAGNR": "13", "SCHLAGBEZ": "Im Tal (Süd)", "FLIK": "DEBWLI0412345679"}),
]


def test_utm32_wird_unveraendert_gelesen():
    shp = lies_zip(schreibe_zip(FLAECHEN))
    assert shp.krs == "ETRS89 / UTM 32N"
    assert shp.felder == ["SCHLAGNR", "SCHLAGBEZ", "FLIK"]
    assert len(shp.datensaetze) == 2
    erster = shp.datensaetze[0]
    assert erster.attribute["SCHLAGBEZ"] == "Am Berg"
    assert erster.polygone[0].flaeche() == pytest.approx(20000.0)
    assert erster.polygone[0].enthaelt(OST0 + 50, NORD0 + 100)


def test_umlaute_in_attributen():
    shp = lies_zip(schreibe_zip(FLAECHEN))
    assert shp.datensaetze[1].attribute["SCHLAGBEZ"] == "Im Tal (Süd)"


def test_geografische_koordinaten_werden_umgerechnet():
    ring_geo = [tuple(reversed(utm_rueckwaerts(x, y))) for x, y in RING_A]  # (lon, lat)
    shp = lies_zip(schreibe_zip([([ring_geo], {"NR": "1"})], prj=PRJ_WGS84))
    poly = shp.datensaetze[0].polygone[0]
    assert poly.flaeche() == pytest.approx(20000.0, rel=1e-6)
    assert poly.aussen[0][0] == pytest.approx(RING_A[0][0], abs=0.001)
    assert poly.aussen[0][1] == pytest.approx(RING_A[0][1], abs=0.001)


def test_zonenkennung_im_ostwert_wird_entfernt():
    prj = PRJ_UTM32.replace("500000.0", "32500000.0")
    ring = [(x + 32000000.0, y) for x, y in RING_A]
    shp = lies_zip(schreibe_zip([([ring], {"NR": "1"})], prj=prj))
    assert shp.datensaetze[0].polygone[0].aussen[0] == pytest.approx(RING_A[0])


def test_ohne_prj_wird_utm_am_wertebereich_erkannt():
    shp = lies_zip(schreibe_zip(FLAECHEN, prj=None))
    assert "ohne .prj" in shp.krs
    assert shp.datensaetze[0].polygone[0].flaeche() == pytest.approx(20000.0)


def test_gauss_krueger_wird_mit_klarer_meldung_abgelehnt():
    prj = (PRJ_UTM32.replace("500000.0", "3500000.0").replace("0.9996", "1.0"))
    with pytest.raises(ShapefileFehler, match="EPSG:25832"):
        lies_zip(schreibe_zip(FLAECHEN, prj=prj))


def test_flaeche_mit_loch_und_mehreren_teilen():
    loch = [(OST0 + 40, NORD0 + 40), (OST0 + 60, NORD0 + 40), (OST0 + 60, NORD0 + 60),
            (OST0 + 40, NORD0 + 60)]  # gegen den Uhrzeigersinn
    shp = lies_zip(schreibe_zip([([RING_A, loch, RING_B], {"NR": "1"})]))
    polygone = shp.datensaetze[0].polygone
    assert len(polygone) == 2
    assert len(polygone[0].loecher) == 1
    assert polygone[0].flaeche() == pytest.approx(20000.0 - 400.0)


def test_kein_zip():
    with pytest.raises(ShapefileFehler, match="ZIP"):
        lies_zip(b"das ist kein zip")


def test_dbf_fehlt():
    puffer = io.BytesIO()
    with zipfile.ZipFile(io.BytesIO(schreibe_zip(FLAECHEN))) as quelle, \
            zipfile.ZipFile(puffer, "w") as ziel:
        ziel.writestr("schlaege.shp", quelle.read("schlaege.shp"))
    with pytest.raises(ShapefileFehler, match="dbf"):
        lies_zip(puffer.getvalue())


def test_mehrere_shp_im_archiv():
    puffer = io.BytesIO()
    with zipfile.ZipFile(puffer, "w") as ziel:
        ziel.writestr("a.shp", b"")
        ziel.writestr("b.shp", b"")
    with pytest.raises(ShapefileFehler, match="genau eine"):
        lies_zip(puffer.getvalue())


def _mit_ersetzter_shp(inhalt_aendern) -> bytes:
    puffer = io.BytesIO()
    with zipfile.ZipFile(io.BytesIO(schreibe_zip(FLAECHEN))) as quelle, \
            zipfile.ZipFile(puffer, "w") as ziel:
        for name in quelle.namelist():
            daten = quelle.read(name)
            ziel.writestr(name, inhalt_aendern(daten) if name.endswith(".shp") else daten)
    return puffer.getvalue()


def test_abgeschnittene_shp():
    with pytest.raises(ShapefileFehler):
        lies_zip(_mit_ersetzter_shp(lambda d: d[:160]))


def test_punkt_shapefile_wird_abgelehnt():
    def als_punkttyp(daten: bytes) -> bytes:
        return daten[:108] + (1).to_bytes(4, "little") + daten[112:]

    with pytest.raises(ShapefileFehler, match="Polygone"):
        lies_zip(_mit_ersetzter_shp(als_punkttyp))


def test_gross_geschriebene_dateiendungen():
    puffer = io.BytesIO()
    with zipfile.ZipFile(io.BytesIO(schreibe_zip(FLAECHEN))) as quelle, \
            zipfile.ZipFile(puffer, "w") as ziel:
        for name in quelle.namelist():
            ziel.writestr("Export/" + name.upper(), quelle.read(name))
    assert len(lies_zip(puffer.getvalue()).datensaetze) == 2

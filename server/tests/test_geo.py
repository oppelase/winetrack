import math
import random

import pytest

from winetrack_server.geo import (
    Polygon,
    abstand_ring,
    polygone_aus_ringen,
    punkt_in_ring,
    ring_flaeche,
    utm_rueckwaerts,
    utm_vorwaerts,
)

QUADRAT = [(0.0, 0.0), (0.0, 10.0), (10.0, 10.0), (10.0, 0.0)]  # im Uhrzeigersinn


def test_mittelmeridian_liegt_auf_500000():
    ost, _ = utm_vorwaerts(48.5, 9.0)
    assert ost == pytest.approx(500000.0, abs=1e-6)


def test_meridianbogen_bis_zum_pol():
    # Viertelmeridian des GRS80-Ellipsoids: 10 001 965,7293 m
    _, nord = utm_vorwaerts(90.0, 9.0)
    assert nord == pytest.approx(0.9996 * 10001965.7293, abs=0.01)


def _snyder(lat: float, lon: float, lon0: float = 9.0) -> tuple[float, float]:
    """Unabhängige Vergleichsrechnung: klassische Reihenformeln nach Snyder (1987)."""
    a, f, k0 = 6378137.0, 1 / 298.257222101, 0.9996
    e2 = f * (2 - f)
    ep2 = e2 / (1 - e2)
    phi, dlam = math.radians(lat), math.radians(lon - lon0)
    n = a / math.sqrt(1 - e2 * math.sin(phi) ** 2)
    t, c, aa = math.tan(phi) ** 2, ep2 * math.cos(phi) ** 2, dlam * math.cos(phi)
    m = a * (
        (1 - e2 / 4 - 3 * e2**2 / 64 - 5 * e2**3 / 256) * phi
        - (3 * e2 / 8 + 3 * e2**2 / 32 + 45 * e2**3 / 1024) * math.sin(2 * phi)
        + (15 * e2**2 / 256 + 45 * e2**3 / 1024) * math.sin(4 * phi)
        - (35 * e2**3 / 3072) * math.sin(6 * phi)
    )
    x = k0 * n * (aa + (1 - t + c) * aa**3 / 6
                  + (5 - 18 * t + t**2 + 72 * c - 58 * ep2) * aa**5 / 120)
    y = k0 * (m + n * math.tan(phi) * (
        aa**2 / 2 + (5 - t + 9 * c + 4 * c**2) * aa**4 / 24
        + (61 - 58 * t + t**2 + 600 * c - 330 * ep2) * aa**6 / 720))
    return 500000.0 + x, y


def test_stimmt_mit_unabhaengiger_formel_ueberein():
    zufall = random.Random(11)
    for _ in range(200):
        lat, lon = zufall.uniform(47.0, 55.0), zufall.uniform(6.0, 12.0)
        ost, nord = utm_vorwaerts(lat, lon)
        ost_s, nord_s = _snyder(lat, lon)
        assert ost == pytest.approx(ost_s, abs=0.005)
        assert nord == pytest.approx(nord_s, abs=0.005)


def test_hin_und_zurueck_im_millimeterbereich():
    zufall = random.Random(7)
    for _ in range(200):
        lat, lon = zufall.uniform(47.0, 55.0), zufall.uniform(6.0, 12.0)
        lat2, lon2 = utm_rueckwaerts(*utm_vorwaerts(lat, lon))
        assert lat2 == pytest.approx(lat, abs=1e-8)  # 1e-8 Grad sind rund 1 mm
        assert lon2 == pytest.approx(lon, abs=1e-8)


def test_strecken_sind_metrisch():
    # 0,001 Grad Breite sind auf dem Ellipsoid bei 48,75° rund 111,2 m
    _, n1 = utm_vorwaerts(48.750, 9.18)
    _, n2 = utm_vorwaerts(48.751, 9.18)
    assert n2 - n1 == pytest.approx(111.2, abs=0.2)


def test_ungueltige_breite_wird_abgelehnt():
    with pytest.raises(ValueError):
        utm_vorwaerts(91.0, 9.0)


def test_punkt_in_ring():
    assert punkt_in_ring(5, 5, QUADRAT)
    assert not punkt_in_ring(15, 5, QUADRAT)
    assert not punkt_in_ring(-0.001, 5, QUADRAT)


def test_punkt_in_einspringender_flaeche():
    l_form = [(0, 0), (0, 10), (4, 10), (4, 4), (10, 4), (10, 0)]
    assert punkt_in_ring(2, 8, l_form)
    assert not punkt_in_ring(8, 8, l_form)  # in der Aussparung


def test_abstand_zum_rand():
    assert abstand_ring(15, 5, QUADRAT) == pytest.approx(5.0)
    assert abstand_ring(13, 14, QUADRAT) == pytest.approx(5.0)  # über Eck: 3-4-5


def test_polygon_mit_loch():
    loch = [(4.0, 4.0), (6.0, 4.0), (6.0, 6.0), (4.0, 6.0)]
    poly = Polygon(QUADRAT, [loch])
    assert poly.enthaelt(1, 1)
    assert not poly.enthaelt(5, 5)
    assert poly.abstand(5, 5) == pytest.approx(1.0)
    assert poly.abstand(1, 1) == 0.0
    assert poly.flaeche() == pytest.approx(96.0)


def test_ringe_werden_zu_polygonen_mit_loechern():
    loch = [(4.0, 4.0), (6.0, 4.0), (6.0, 6.0), (4.0, 6.0), (4.0, 4.0)]  # gegen den Uhrzeigersinn
    zweites = [(20.0, 0.0), (20.0, 5.0), (25.0, 5.0), (25.0, 0.0)]
    polygone = polygone_aus_ringen([QUADRAT + [QUADRAT[0]], loch, zweites])
    assert len(polygone) == 2
    assert len(polygone[0].loecher) == 1
    assert len(polygone[0].aussen) == 4  # Schlusspunkt entfernt
    assert polygone[1].loecher == []


def test_falsche_umlaufrichtung_ergibt_trotzdem_flaechen():
    gegen_uhr = list(reversed(QUADRAT))
    assert ring_flaeche(gegen_uhr) > 0
    polygone = polygone_aus_ringen([gegen_uhr])
    assert len(polygone) == 1 and polygone[0].enthaelt(5, 5)


def test_entartete_ringe_werden_verworfen():
    assert polygone_aus_ringen([[(0, 0), (1, 1)]]) == []


def test_json_hin_und_zurueck():
    poly = Polygon(QUADRAT, [[(4.0, 4.0), (6.0, 4.0), (6.0, 6.0)]])
    kopie = Polygon.aus_json(poly.als_json())
    assert kopie == poly
    assert math.isclose(kopie.flaeche(), poly.flaeche())

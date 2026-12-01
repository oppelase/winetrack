"""Szenarien für die Einsatz-Erkennung.

Testflächen (lokale Meter): A = 0..100 × 0..200, B = 100..200 × 0..200 direkt
daneben, C = 1000..1100 × 0..200. Der Hof liegt bei (-300, -300).
"""

import math
import random

import pytest

from testhilfen import T0, Spur, beispiel_schlaege
from winetrack_server.auswertung import Parameter, Punkt, erkenne_einsaetze, erkenne_fahrten

A, B, C = 1, 2, 3
HOF = (-300.0, -300.0)


def auswerten(spur: Spur, **kw):
    return erkenne_einsaetze(spur.punkte(), beispiel_schlaege(), Parameter(**kw.pop("parameter", {})),
                             **kw)


def test_ein_einsatz_mit_an_und_abfahrt():
    spur = Spur(*HOF)
    spur.fahre(10, -50, v=5).fahre(10, -8, v=5)  # Ankunft am Rand des Puffers (8 m)
    t_ankunft = spur.t
    spur.bearbeite(10, 32)  # zwölf Gassen, endet am unteren Feldrand
    t_ende = spur.t
    spur.fahre(32, -50, v=5).fahre(*HOF, v=5)

    (e,) = auswerten(spur)
    assert e.schlag_id == A
    assert e.start == pytest.approx(t_ankunft, abs=5)
    assert e.ende == pytest.approx(t_ende, abs=5)
    assert e.pause_s == 0 and e.stand_s == 0
    assert e.netto_s == pytest.approx(e.brutto_s)
    assert e.hinweise == []

    # An- und Abfahrt sind eigene Fahrten und gehören zu keinem Schlag
    hin, zurueck = erkenne_fahrten(spur.punkte(), [e])
    assert hin.start == T0 and hin.ende == pytest.approx(e.start, abs=1)
    assert zurueck.start == pytest.approx(e.ende, abs=1) and zurueck.ende == spur.t
    assert hin.fahrzeit_s + zurueck.fahrzeit_s + e.brutto_s == pytest.approx(spur.t - T0, abs=2)
    # Hof (-300,-300) -> (10,-50) -> (10,-8): 398,2 m + 42 m
    assert hin.strecke_m == pytest.approx(math.hypot(310, 250) + 42, abs=0.5)


def test_vorbeifahrt_ist_kein_einsatz():
    spur = Spur(-5, -100)
    spur.fahre(-5, 300, v=5)  # Weg direkt am Feldrand entlang, 80 s
    assert auswerten(spur) == []


def test_kurzes_streifen_einer_ecke_ist_kein_einsatz():
    spur = Spur(-50, -50)
    spur.fahre(20, 20, v=2).fahre(-50, 60, v=2)
    assert auswerten(spur) == []


def test_wenden_im_vorgewende_zerteilt_den_einsatz_nicht():
    spur = Spur(10, -6)
    spur.bearbeite(10, 40, vorgewende=6)  # Wenden 6 m außerhalb, Puffer 8 m
    einsaetze = auswerten(spur)
    assert len(einsaetze) == 1
    assert einsaetze[0].brutto_s == pytest.approx(spur.t - T0, abs=2)


def test_weites_wenden_ausserhalb_des_puffers_bleibt_ein_einsatz():
    spur = Spur(10, -20)
    spur.bearbeite(10, 30, vorgewende=20)  # je Wende etwa 30 s außerhalb
    assert len(auswerten(spur)) == 1


def test_kurzes_verlassen_zum_nachfuellen_bleibt_ein_einsatz():
    spur = Spur(10, -4)
    spur.bearbeite(10, 20)
    spur.fahre(10, -60, v=3).stehe(120).fahre(22, -4, v=3)  # rund 3 Minuten weg
    spur.bearbeite(22, 32)
    (e,) = auswerten(spur)
    assert e.schlag_id == A
    assert e.brutto_s == pytest.approx(spur.t - T0, abs=2)
    assert e.stand_s == pytest.approx(120, abs=3)


def test_nachfuellen_ueber_die_ecke_des_nachbarschlags_bleibt_ein_einsatz():
    # Der Weg zum Nachfüllplatz führt je rund 10 s über den Rand von B, gestanden wird
    # außerhalb aller Schläge. Das ist kein Einsatz auf B und zerteilt den auf A nicht.
    spur = Spur(80, -4)
    spur.bearbeite(80, 98)
    spur.fahre(140, -4, v=3).fahre(140, -60, v=3).stehe(150)
    spur.fahre(140, -4, v=3).fahre(88, -4, v=3)
    spur.bearbeite(88, 98)
    (e,) = auswerten(spur)
    assert e.schlag_id == A
    assert e.brutto_s == pytest.approx(spur.t - T0, abs=2)
    assert e.stand_s == pytest.approx(150, abs=3)


def test_zwei_kurze_ueberfahrten_mit_halt_daneben_sind_kein_einsatz():
    # zweimal 20 s über die Fläche, dazwischen 150 s Halt abseits: zusammen unter 120 s
    spur = Spur(1050, -60)
    spur.fahre(1050, 50, v=3).fahre(1050, -60, v=3).stehe(150)
    spur.fahre(1050, 50, v=3).fahre(1050, -60, v=3)
    assert auswerten(spur) == []


def test_langes_verlassen_ergibt_zwei_einsaetze():
    spur = Spur(10, -4)
    spur.bearbeite(10, 20)
    spur.fahre(10, -200, v=3).stehe(600).fahre(22, -4, v=3)
    spur.bearbeite(22, 32)
    einsaetze = auswerten(spur)
    assert [e.schlag_id for e in einsaetze] == [A, A]
    assert einsaetze[0].ende < einsaetze[1].start


def test_stillstand_zaehlt_als_standzeit():
    spur = Spur(10, -4)
    spur.fahre(10, 100).stehe(300).fahre(10, 200).fahre(12, 204).fahre(12, 0)
    (e,) = auswerten(spur)
    assert e.stand_s == pytest.approx(300, abs=2)
    assert e.netto_s == pytest.approx(e.brutto_s - 300, abs=2)


def test_kurzer_halt_zaehlt_nicht_als_standzeit():
    spur = Spur(10, -4)
    spur.fahre(10, 100).stehe(30).fahre(10, 200).fahre(12, 204).fahre(12, 0)
    (e,) = auswerten(spur)
    assert e.stand_s == 0


def test_standzeit_ohne_geloggte_geschwindigkeit():
    spur = Spur(10, -4)
    spur.fahre(10, 100).stehe(300).fahre(10, 200).fahre(12, 204).fahre(12, 0)
    punkte = [Punkt(p.t, p.e, p.n, p.q, None) for p in spur.punkte()]
    (e,) = erkenne_einsaetze(punkte, beispiel_schlaege())
    assert e.stand_s == pytest.approx(300, abs=2)


def test_zuendung_aus_auf_der_flaeche_ist_pause():
    spur = Spur(10, -4)
    spur.fahre(10, 150).aus(1200).fahre(10, 204).fahre(12, 204).fahre(12, 0)
    (e,) = auswerten(spur)
    assert e.pause_s == pytest.approx(1200, abs=2)
    assert e.netto_s == pytest.approx(e.brutto_s - 1200, abs=2)
    assert "mit_pause" in e.hinweise


def test_sehr_lange_pause_trennt_in_zwei_einsaetze():
    spur = Spur(10, -4)
    spur.fahre(10, 200).fahre(12, 204).fahre(12, 100)
    spur.aus(2 * 3600)
    spur.fahre(12, 0).fahre(14, -4).fahre(14, 200)
    einsaetze = auswerten(spur)
    assert [e.schlag_id for e in einsaetze] == [A, A]
    assert all(e.pause_s == 0 for e in einsaetze)


def test_zwei_entfernte_schlaege_nacheinander():
    spur = Spur(*HOF)
    spur.fahre(10, -4, v=5).bearbeite(10, 20)
    spur.fahre(20, -50, v=5)  # weg vom Feldrand, dann über den Weg zu C
    t_ab = spur.t
    spur.fahre(1010, -50, v=5)
    t_an = spur.t
    spur.bearbeite(1010, 1020)
    erster, zweiter = auswerten(spur)
    assert (erster.schlag_id, zweiter.schlag_id) == (A, C)
    assert erster.ende <= zweiter.start
    # Die Fahrt von A nach C liegt genau zwischen den Einsätzen und zählt zu keinem
    fahrten = erkenne_fahrten(spur.punkte(), [erster, zweiter])
    (wechsel,) = [f for f in fahrten if erster.ende <= f.start and f.ende <= zweiter.start]
    assert wechsel.fahrzeit_s >= t_an - t_ab
    assert wechsel.fahrzeit_s == pytest.approx(zweiter.start - erster.ende, abs=1)
    assert erster.brutto_s + zweiter.brutto_s + sum(f.fahrzeit_s for f in fahrten) == (
        pytest.approx(spur.t - T0, abs=2))


def test_fahrt_entlang_der_grenze_bleibt_beim_richtigen_schlag_mit_hinweis():
    spur = Spur(99.5, -4)  # 0,5 m neben der Grenze zu B, aber in A
    spur.fahre(99.5, 204).fahre(98.5, 204).fahre(98.5, -4).fahre(99.5, -4).fahre(99.5, 204)
    (e,) = auswerten(spur)
    assert e.schlag_id == A
    assert "grenzfall" in e.hinweise


def test_mitten_im_schlag_gibt_es_keinen_grenzhinweis():
    spur = Spur(50, -4)
    spur.bearbeite(50, 60)
    (e,) = auswerten(spur)
    assert "grenzfall" not in e.hinweise


def test_gps_rauschen_an_der_grenze_zerteilt_nicht():
    # 1 m neben der Grenze mit 0,6 m Rauschen: einzelne Punkte fallen nach B.
    spur = Spur(99.0, -4, rauschen=0.6, seed=3)
    for _ in range(3):
        spur.fahre(99.0, 204).fahre(97.0, 204).fahre(97.0, -4).fahre(99.0, -4)
    einsaetze = auswerten(spur)
    assert [e.schlag_id for e in einsaetze] == [A]


def test_echter_wechsel_auf_den_nachbarschlag():
    spur = Spur(90, -4)
    spur.bearbeite(90, 98)
    t_wechsel = spur.t
    spur.bearbeite(110, 120)
    erster, zweiter = auswerten(spur)
    assert (erster.schlag_id, zweiter.schlag_id) == (A, B)
    assert zweiter.start == pytest.approx(t_wechsel, abs=30)
    assert erster.ende <= zweiter.start


def test_hinweis_bei_ungenauem_gps():
    spur = Spur(50, -4, q=1)
    spur.bearbeite(50, 60)
    (e,) = auswerten(spur)
    assert "gps_ungenau" in e.hinweise


def test_rtk_float_gilt_als_genau():
    spur = Spur(50, -4, q=5)
    spur.bearbeite(50, 60)
    (e,) = auswerten(spur)
    assert "gps_ungenau" not in e.hinweise


def test_fahrer_und_geraet_aus_beacons():
    namen = {"aa:01": ("fahrer", "Thomas"), "bb:01": ("geraet", "Mulcher"),
             "bb:02": ("geraet", "Spritze")}
    spur = Spur(50, -4)
    spur.beacons = ("aa:01", "bb:01", "ff:99")  # ff:99 ist unbekannt
    spur.bearbeite(50, 56)
    (e,) = auswerten(spur, beacon_namen=namen)
    assert e.fahrer == "Thomas"
    assert e.geraet == "Mulcher"


def test_nur_kurz_gesehener_beacon_wird_nicht_zugeordnet():
    namen = {"aa:01": ("fahrer", "Thomas")}
    spur = Spur(50, -4)
    spur.beacons = ("aa:01",)
    spur.fahre(50, 10)  # rund 10 s mit Beacon
    spur.beacons = ()
    spur.bearbeite(50, 56)
    (e,) = auswerten(spur, beacon_namen=namen)
    assert e.fahrer is None


def test_unsortierte_und_doppelte_punkte():
    spur = Spur(50, -4)
    spur.bearbeite(50, 56)
    sauber = erkenne_einsaetze(spur.punkte(), beispiel_schlaege())
    punkte = spur.punkte() + spur.punkte()[:50]
    random.Random(1).shuffle(punkte)
    assert erkenne_einsaetze(punkte, beispiel_schlaege()) == sauber


def test_leere_eingaben():
    assert erkenne_einsaetze([], beispiel_schlaege()) == []
    spur = Spur(50, -4)
    spur.bearbeite(50, 56)
    assert erkenne_einsaetze(spur.punkte(), []) == []
    assert erkenne_einsaetze(spur.punkte()[:1], beispiel_schlaege()) == []


def test_nan_koordinaten_werden_ignoriert():
    spur = Spur(50, -4)
    spur.bearbeite(50, 56)
    punkte = spur.punkte()
    punkte.insert(10, Punkt(punkte[10].t - 0.5, float("nan"), float("nan")))
    assert len(erkenne_einsaetze(punkte, beispiel_schlaege())) == 1


def test_parameter_mindestdauer():
    spur = Spur(50, -4)
    spur.fahre(50, 100)  # rund 70 s auf der Fläche
    spur.fahre(-50, 100)
    assert auswerten(spur) == []
    assert len(auswerten(spur, parameter={"min_dauer_s": 30})) == 1


@pytest.mark.parametrize("seed", range(25))
def test_zufallsfahrten_ergeben_stimmige_einsaetze(seed):
    """Egal wie gefahren wird: Einsätze überlappen nie und die Zeiten gehen auf."""
    zufall = random.Random(seed)
    spur = Spur(*HOF, rauschen=zufall.choice([0.0, 0.3, 2.0]), seed=seed)
    for _ in range(zufall.randint(5, 25)):
        wahl = zufall.random()
        if wahl < 0.6:
            spur.fahre(zufall.uniform(-50, 250), zufall.uniform(-50, 250),
                       v=zufall.uniform(0.5, 6))
        elif wahl < 0.8:
            spur.stehe(zufall.randint(5, 400))
        elif wahl < 0.9:
            spur.aus(zufall.uniform(40, 5000))
        else:
            x = zufall.uniform(0, 190)
            spur.bearbeite(x, x + zufall.uniform(2, 10))
    punkte = spur.punkte()
    einsaetze = erkenne_einsaetze(punkte, beispiel_schlaege())
    for e in einsaetze:
        assert punkte[0].t <= e.start < e.ende <= punkte[-1].t
        assert e.brutto_s == pytest.approx(e.ende - e.start)
        assert e.brutto_s >= 120
        assert e.pause_s >= 0 and e.stand_s >= 0
        assert e.pause_s + e.stand_s <= e.brutto_s + 1e-6
        assert e.netto_s == pytest.approx(e.brutto_s - e.pause_s - e.stand_s)
        assert e.schlag_id in (A, B, C)
    for vorher, nachher in zip(einsaetze, einsaetze[1:], strict=False):
        assert vorher.ende <= nachher.start
    for f in erkenne_fahrten(punkte, einsaetze):
        assert punkte[0].t <= f.start < f.ende <= punkte[-1].t
        assert f.fahrzeit_s >= 30 and f.stand_s >= -1e-6 and f.strecke_m >= 0
        assert f.fahrzeit_s + f.stand_s == pytest.approx(f.ende - f.start)
        assert not any(e.start < f.ende and f.start < e.ende for e in einsaetze)


# ------------------------------------------------------------------ Fahrten

def test_ohne_einsatz_ist_alles_fahrt():
    spur = Spur(*HOF)
    spur.fahre(-300, 300, v=5)
    (f,) = erkenne_fahrten(spur.punkte(), [])
    assert f.fahrzeit_s == pytest.approx(120, abs=1) and f.strecke_m == pytest.approx(600, abs=1)


def test_stillstand_am_hof_zaehlt_nicht_zur_fahrt():
    spur = Spur(*HOF)
    spur.stehe(600)  # Warmlaufen
    t_los = spur.t
    spur.fahre(-300, 0, v=5).stehe(90).fahre(-300, 300, v=5).stehe(300)
    (f,) = erkenne_fahrten(spur.punkte(), [])
    assert f.start == pytest.approx(t_los, abs=1)
    assert f.ende == pytest.approx(spur.t - 300, abs=1)
    assert f.stand_s == pytest.approx(90, abs=2)  # Halt unterwegs bleibt sichtbar


def test_logger_aus_trennt_fahrten():
    spur = Spur(*HOF)
    spur.fahre(-300, 0, v=5).aus(600).fahre(-300, 300, v=5)
    assert len(erkenne_fahrten(spur.punkte(), [])) == 2


def test_kurzes_rangieren_ist_keine_fahrt():
    spur = Spur(*HOF)
    spur.fahre(-300, -250, v=5).stehe(60)  # 10 s Bewegung
    assert erkenne_fahrten(spur.punkte(), []) == []
    assert len(erkenne_fahrten(spur.punkte(), [], Parameter(fahrt_min_s=5))) == 1


def test_fahrer_einer_fahrt():
    spur = Spur(*HOF)
    spur.beacons = ("aa:01",)
    spur.fahre(-300, 300, v=5)
    (f,) = erkenne_fahrten(spur.punkte(), [], beacon_namen={"aa:01": ("fahrer", "Thomas")})
    assert f.fahrer == "Thomas" and f.geraet is None

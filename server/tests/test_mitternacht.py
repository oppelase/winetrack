"""Arbeit über Mitternacht: Ein Einsatz gehört ganz zu dem Tag, an dem er beginnt."""

import re

import pytest
import requests

from testhilfen import (
    ADMIN,
    RING_A,
    RING_B,
    RING_C,
    SCHLUESSEL,
    T0,
    Spur,
    starte_server,
    warte_auf_auswertung,
)
from winetrack_server.db import Datenbank
from winetrack_server.dienste import (
    FEST_BIS,
    Einstellungen,
    importiere_schlaege,
    speichere_einsatz_von_hand,
    verarbeite_upload,
    werte_tag_aus,
)
from winetrack_server.shapefile_io import lies_zip, schreibe_zip

KOPF = {"X-Admin-Token": ADMIN}
FLAECHEN = [([RING_A], {"SCHLAGNR": "12", "SCHLAGBEZ": "Am Berg"}),
            ([RING_B], {"SCHLAGNR": "13", "SCHLAGBEZ": "Im Tal"}),
            ([RING_C], {"SCHLAGNR": "20", "SCHLAGBEZ": "Hinterm Wald"})]
SPRITZE, THOMAS = "aa:bb:cc:00:00:09", "aa:bb:cc:00:00:01"
# T0 ist der 12.11.2025, 09:00 Uhr Ortszeit; Mitternacht ist 15 Stunden später
MITTERNACHT = T0 + 15 * 3600
TAG, FOLGETAG = "2025-11-12", "2025-11-13"


def nachtfahrt(start=MITTERNACHT - 15 * 60, beacons=(THOMAS, SPRITZE)) -> Spur:
    """Beginnt um 23:45 Uhr auf Schlag 12 und arbeitet bis etwa 00:11 Uhr."""
    spur = Spur(10, -4, t=start)
    spur.beacons = beacons
    return spur.bearbeite(10, 30)


def stuecke(spur: Spur, grenze: float) -> tuple[bytes, bytes]:
    """Dieselbe Fahrt als zwei Uploads: bis Mitternacht und danach."""
    zeilen = spur.jsonl().decode().splitlines()
    kopf, punkte = zeilen[0], zeilen[1:]
    vor = [z for z in punkte if float(re.search(r'"t": ([\d.]+)', z).group(1)) < grenze]
    nach = punkte[len(vor):]
    assert vor and nach
    return ("\n".join([kopf, *vor]) + "\n").encode(), ("\n".join([kopf, *nach]) + "\n").encode()


@pytest.fixture
def lager(tmp_path):
    db = Datenbank(tmp_path / "w.sqlite")
    cfg = Einstellungen(daten_verzeichnis=tmp_path, geraete_schluessel={}, admin_token="x" * 16)
    importiere_schlaege(db, lies_zip(schreibe_zip(FLAECHEN)), 2025)
    return db, cfg


def zeiten(db, tag=None):
    return [(e["tag"], e["schlag_kennung"], round(e["start"] - MITTERNACHT),
             round(e["ende"] - MITTERNACHT)) for e in db.lade_einsaetze(tag, tag)]


# ------------------------------------------------------------ Auswertung

def test_einsatz_ueber_mitternacht_bleibt_ein_einsatz_am_tag_des_beginns(lager):
    db, cfg = lager
    spur = nachtfahrt()
    assert verarbeite_upload(db, cfg, "s1", spur.jsonl())["tage"] == [TAG, FOLGETAG]
    (e,) = db.lade_einsaetze()
    assert e["tag"] == TAG and e["start"] < MITTERNACHT < e["ende"]
    assert e["brutto_s"] == pytest.approx(spur.daten[-1][0] - spur.daten[0][0], abs=30)
    assert db.lade_einsaetze(FOLGETAG, FOLGETAG) == []
    # jeden Tag einzeln neu auswerten ändert nichts, in keiner Reihenfolge
    vorher = zeiten(db)
    for tag in (FOLGETAG, TAG, FOLGETAG):
        werte_tag_aus(db, cfg, "s1", tag)
    assert zeiten(db) == vorher


def test_upload_in_stuecken_um_mitternacht_ergibt_dasselbe(lager, tmp_path):
    db, cfg = lager
    vor, nach = stuecke(nachtfahrt(), MITTERNACHT)
    verarbeite_upload(db, cfg, "s1", vor)
    assert len(db.lade_einsaetze()) == 1 and db.lade_einsaetze()[0]["ende"] < MITTERNACHT
    # das zweite Stück enthält nur Positionen des Folgetags: der Vortag wird mit ausgewertet
    verarbeite_upload(db, cfg, "s1", nach)
    einzeln = zeiten(db)
    assert len(einzeln) == 1 and einzeln[0][0] == TAG and einzeln[0][3] > 0

    ganz = Datenbank(tmp_path / "ganz.sqlite")
    importiere_schlaege(ganz, lies_zip(schreibe_zip(FLAECHEN)), 2025)
    verarbeite_upload(ganz, cfg, "s1", nachtfahrt().jsonl())
    assert zeiten(ganz) == einzeln


def test_fahrt_ueber_mitternacht_wird_nicht_doppelt_gezaehlt(lager):
    db, cfg = lager
    spur = Spur(-300, -300, t=MITTERNACHT - 120)
    spur.fahre(-300, 900, v=4)  # fünf Minuten auf dem Weg, an keinem Schlag
    verarbeite_upload(db, cfg, "s1", spur.jsonl())
    (fahrt,) = db.lade_fahrten()
    assert fahrt["tag"] == TAG and fahrt["start"] < MITTERNACHT < fahrt["ende"]
    assert fahrt["fahrzeit_s"] == pytest.approx(300, abs=5)


def test_tage_ohne_arbeit_um_mitternacht_bleiben_getrennt(lager):
    db, cfg = lager
    abend = Spur(10, -4, t=MITTERNACHT - 4 * 3600)
    abend.bearbeite(10, 20)
    morgen = Spur(10, -4, t=MITTERNACHT + 7 * 3600)
    morgen.bearbeite(10, 20)
    for spur in (abend, morgen):
        verarbeite_upload(db, cfg, "s1", spur.jsonl())
    assert [z[0] for z in zeiten(db)] == [TAG, FOLGETAG]


# ---------------------------------- gesperrte Nachbartage: nichts doppelt, nichts verloren

def test_festgeschriebener_vortag_alter_art_behaelt_den_folgetag_vollstaendig(lager):
    """Vor dieser Version endete der Einsatz um Mitternacht und ging am Folgetag weiter.
    Ist der Vortag festgeschrieben, bleibt das so: Die Zeit nach Mitternacht zählt weiter
    am Folgetag und geht nicht verloren."""
    db, cfg = lager
    verarbeite_upload(db, cfg, "s1", nachtfahrt().jsonl())
    (e,) = db.lade_einsaetze()
    # den Vortag so herstellen, wie ihn die alte Auswertung hinterlassen hat
    speichere_einsatz_von_hand(db, cfg, device="s1", tag=TAG, schlag_id=e["schlag_id"],
                               start=e["start"], ende=MITTERNACHT - 1, bisher=e["start"] + 1)
    db.setze_tag_manuell("s1", TAG, False)
    db.setze_merker(FEST_BIS, TAG)

    werte_tag_aus(db, cfg, "s1", FOLGETAG)
    vor, nach = zeiten(db)
    assert (vor[0], vor[3]) == (TAG, -1)                    # unverändert bis Mitternacht
    assert nach[0] == FOLGETAG and 0 <= nach[2] <= 2        # der Rest ab Mitternacht
    assert nach[3] == round(e["ende"] - MITTERNACHT)


def test_gesperrter_vortag_neuer_art_wird_am_folgetag_nicht_doppelt_gezaehlt(lager):
    db, cfg = lager
    spur = nachtfahrt()
    spur.fahre(-300, -300, v=4).stehe(600).fahre(1010, -4, v=5).bearbeite(1010, 1020)
    verarbeite_upload(db, cfg, "s1", spur.jsonl())
    vorher = zeiten(db)
    assert [(z[0], z[1]) for z in vorher] == [(TAG, "12"), (FOLGETAG, "20")]
    db.setze_merker(FEST_BIS, TAG)  # der Einsatz bis nach Mitternacht ist festgeschrieben
    werte_tag_aus(db, cfg, "s1", FOLGETAG)
    assert zeiten(db) == vorher
    fahrten = db.lade_fahrten()
    assert all(a["ende"] <= b["start"] for a, b in zip(fahrten, fahrten[1:], strict=False))


def test_von_hand_korrigierter_folgetag_begrenzt_den_vortag(lager):
    db, cfg = lager
    spur = nachtfahrt()
    spur.fahre(-300, -300, v=4).stehe(600).fahre(1010, -4, v=5).bearbeite(1010, 1020)
    verarbeite_upload(db, cfg, "s1", spur.jsonl())
    vorher = zeiten(db)
    db.setze_tag_manuell("s1", FOLGETAG)
    werte_tag_aus(db, cfg, "s1", TAG)
    assert zeiten(db) == vorher  # der Einsatz bis 00:11 Uhr bleibt ganz beim Vortag


# ------------------------------------------------------------- im Büro

@pytest.fixture
def url(tmp_path):
    with starte_server(tmp_path, betriebsart="bio") as adresse:
        shp = schreibe_zip(FLAECHEN)
        assert requests.post(adresse + "/api/v1/schlaege/import", headers=KOPF, timeout=20,
                             files={"datei": ("s.zip", shp)}, data={"antragsjahr": "2025"}).ok
        for beacon in ({"adresse": SPRITZE, "typ": "geraet", "name": "Spritze",
                        "arbeitsgang": "Pflanzenschutz"},
                       {"adresse": THOMAS, "typ": "fahrer", "name": "Thomas"}):
            requests.post(adresse + "/beacons", headers=KOPF, data=beacon, timeout=10)
        antwort = requests.post(adresse + "/api/v1/logs", data=nachtfahrt().jsonl(), timeout=20,
                                headers={"X-Device": "schlepper1",
                                         "X-Api-Key": SCHLUESSEL["schlepper1"]})
        assert antwort.json()["status"] == "ok"
        warte_auf_auswertung(adresse)
        yield adresse


def get(url, pfad, **params):
    return requests.get(url + pfad, headers=KOPF, params=params, timeout=20)


def test_nachtspritzung_ist_ein_einsatz_und_eine_offene_spritzung(url):
    (e,) = get(url, "/api/v1/einsaetze").json()
    assert (e["tag"], e["start_text"]) == (TAG, "23:45") and e["ende_text"].startswith("00:")
    seite = get(url, "/pflanzenschutz", von="2025-01-01", bis="2026-12-31").text
    (schluessel,) = re.findall(r'name="auswahl" value="([^"]+)"', seite)
    assert "Teile" not in seite
    device, zeit = schluessel.split("|")
    formular = get(url, "/pflanzenschutz/eintrag", device=device, zeit=zeit).text
    assert f'name="datum" value="{TAG}"' in formular
    assert 'name="beginn" value="23:45"' in formular and 'name="ende" value="00:' in formular


def test_karte_zeigt_den_nachteinsatz_an_beiden_tagen(url):
    abend = get(url, "/karte", device="schlepper1", tag=TAG).text
    assert "bis 00:" in abend and abend.count("12 Am Berg</td>") == 1  # ganz, bis zum Ende
    morgens = get(url, "/karte", device="schlepper1", tag=FOLGETAG).text
    assert "12 Am Berg</td>" in morgens and "<polyline " in morgens  # der Rest ist zugeordnet


def test_einsatz_ueber_mitternacht_von_hand_aendern(url):
    (e,) = get(url, "/api/v1/einsaetze").json()
    f = {"device": "schlepper1", "bisher": str(int(e["start"]) + 1), "datum": TAG,
         "beginn": "23:50:00", "ende": "00:05:00",
         "schlag_id": str(e["schlag_id"]), "bemerkung": "Anfahrt abgezogen"}
    antwort = requests.post(url + "/einsatz", headers=KOPF, data=f, timeout=10,
                            allow_redirects=False)
    assert antwort.status_code == 303, antwort.text
    (e,) = get(url, "/api/v1/einsaetze").json()
    assert (e["tag"], e["start_text"], e["ende_text"]) == (TAG, "23:50", "00:05")
    assert e["brutto_s"] == 15 * 60
    zu_lang = requests.post(url + "/einsatz", headers=KOPF, timeout=10,
                            data={**f, "bisher": str(int(e["start"]) + 1), "beginn": "10:00:00",
                                  "ende": "09:00:00"})
    assert zu_lang.status_code == 400 and "höchstens 12 Stunden" in zu_lang.text

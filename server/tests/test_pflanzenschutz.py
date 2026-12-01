"""Reine Logik der Pflanzenschutz-Dokumentation: Vorschläge und Prüfungen."""

from datetime import date

import pytest

from winetrack_server.pflanzenschutz import (
    Anwendung,
    BbchEintrag,
    Historie,
    Mittel,
    Posten,
    aufwand_vorschlag,
    bbch_vorschlag,
    faktor_fuer,
    faktoren_text,
    hat_fehler,
    lies_faktoren,
    pruefe,
)

# Bio-Mittel ohne Faktoren: feste Aufwandmenge je ha
KUPFER = Mittel(1, "Kupfermittel", "000000-00", "kg", 0.5, max_anwendungen=6,
                wartezeit_tage=21, bio=True, kupfer_g_je_einheit=200.0)
SCHWEFEL = Mittel(2, "Netzschwefel", "111111-11", "kg", 2.0, max_anwendungen=8,
                  wartezeit_tage=56, bio=True)
# Konventionelles Mittel mit Grundaufwand und Faktoren nach BBCH
KONVENTIONELL = Mittel(3, "Synthetikum", "222222-22", "l", 0.3, [(0, 1.0), (61, 2.0), (71, 3.0)],
                       bio=False, zulassung_bis=date(2026, 6, 30))
MITTEL = {m.id: m for m in (KUPFER, SCHWEFEL, KONVENTIONELL)}


def anwendung(*posten, bbch=65, anwender="Thomas", flaeche=1.5, datum=date(2026, 6, 20)):
    return Anwendung(1, datum, flaeche, anwender, bbch, [Posten(m, a) for m, a in posten])


def texte(meldungen, stufe):
    return [m.text for m in meldungen if m.stufe == stufe]


# ----------------------------------------------------------------- Faktoren

def test_faktoren_lesen_und_schreiben():
    assert lies_faktoren("61:2, 0:1; 71 : 3,5") == [(0, 1.0), (61, 2.0), (71, 3.5)]
    assert lies_faktoren("0:1,61:2,71:2.5") == [(0, 1.0), (61, 2.0), (71, 2.5)]
    assert lies_faktoren("") == []
    assert faktoren_text([(0, 1.0), (61, 2.5)]) == "0:1, 61:2.5"


@pytest.mark.parametrize("text", ["61", "x:1", "61:0", "100:1", "61:1, 61:2", "61:-1", "61:2 x",
                                  "61:2,,71:3"])
def test_ungueltige_faktoren(text):
    with pytest.raises(ValueError):
        lies_faktoren(text)


@pytest.mark.parametrize("bbch, faktor", [(0, 1.0), (60, 1.0), (61, 2.0), (70, 2.0), (71, 3.0),
                                          (89, 3.0)])
def test_faktor_nach_stadium(bbch, faktor):
    assert faktor_fuer(KONVENTIONELL, bbch) == faktor


def test_faktor_vor_der_ersten_stufe_und_ohne_stufen():
    spaet = Mittel(9, "x", faktoren=[(15, 2.0)])
    assert faktor_fuer(spaet, 9) == 2.0
    assert faktor_fuer(Mittel(9, "x"), None) == 1.0
    assert faktor_fuer(KONVENTIONELL, None) is None


def test_ohne_faktoren_gilt_eine_feste_menge():
    assert faktor_fuer(KUPFER, 75) == 1.0 and faktor_fuer(KUPFER, None) == 1.0


def test_bio_mittel_mit_faktoren_wie_in_der_zulassung():
    # Cuprozin progress laut Zulassung: 0,4 l/ha, ab ES 61 0,8, ab ES 71 1,2, ab ES 75 1,6
    cuprozin = Mittel(9, "Cuprozin progress", "006895-00", "l", 0.4,
                      [(0, 1.0), (61, 2.0), (71, 3.0), (75, 4.0)], bio=True,
                      kupfer_g_je_einheit=250.0)
    assert [aufwand_vorschlag(cuprozin, b) for b in (55, 61, 73, 79)] == [0.4, 0.8, 1.2, 1.6]
    assert aufwand_vorschlag(cuprozin, None) is None  # ohne Stadium keine Zahl raten


def test_aufwand_vorschlag():
    assert aufwand_vorschlag(KUPFER, 65) == 0.5
    assert aufwand_vorschlag(KUPFER, None) == 0.5
    assert aufwand_vorschlag(KONVENTIONELL, 65) == 0.6
    assert aufwand_vorschlag(KONVENTIONELL, None) is None
    assert aufwand_vorschlag(Mittel(9, "ohne Angabe"), 65) is None


# --------------------------------------------------------------------- BBCH

EINTRAEGE = [
    BbchEintrag(None, date(2025, 6, 1), 57),
    BbchEintrag(None, date(2025, 6, 15), 65),
    BbchEintrag(1, date(2026, 6, 10), 61),
    BbchEintrag(None, date(2026, 6, 12), 65),
]


def test_eigener_eintrag_des_schlags_geht_vor():
    assert bbch_vorschlag(EINTRAEGE, 1, date(2026, 6, 13))[0] == 61


def test_sonst_eintrag_fuer_den_betrieb():
    bbch, quelle = bbch_vorschlag(EINTRAEGE, 2, date(2026, 6, 13))
    assert bbch == 65 and "Betrieb" in quelle


def test_kein_eintrag_aus_der_zukunft():
    assert bbch_vorschlag(EINTRAEGE, 2, date(2026, 6, 11))[1].startswith("Stand am selben Tag")


def test_alte_eintraege_verfallen_nach_14_tagen():
    bbch, quelle = bbch_vorschlag(EINTRAEGE, 2, date(2026, 6, 27))
    assert (bbch, "Vorjahr" in quelle or "2025" in quelle) == (65, True)


def test_vorjahr_als_ersatz():
    bbch, quelle = bbch_vorschlag(EINTRAEGE, 3, date(2026, 6, 5))
    assert bbch == 57 and "2025" in quelle and "prüfen" in quelle


def test_gar_kein_eintrag():
    assert bbch_vorschlag([], 1, date(2026, 6, 5)) == (None, "kein Eintrag vorhanden")


def test_schaltjahr():
    eintraege = [BbchEintrag(None, date(2027, 2, 20), 0)]
    assert bbch_vorschlag(eintraege, 1, date(2028, 2, 29))[0] == 0


# ---------------------------------------------------------------- Prüfungen

def test_vollstaendige_bio_anwendung_ohne_fehler():
    meldungen = pruefe(anwendung((1, 0.5), (2, 2.0)), MITTEL, "bio", Historie(), 3.0)
    assert not hat_fehler(meldungen)
    assert texte(meldungen, "warnung") == []
    info = " ".join(texte(meldungen, "info"))
    assert "0.100 kg/ha" in info  # 0,5 kg × 200 g Cu/kg
    assert "15.08.2026" in info  # längste Wartezeit: Schwefel 56 Tage


def test_konventionelles_mittel_im_bio_betrieb_ist_fehler():
    meldungen = pruefe(anwendung((3, 0.3)), MITTEL, "bio", Historie(), 3.0)
    assert any("Ökolandbau" in t for t in texte(meldungen, "fehler"))
    meldungen = pruefe(anwendung((3, 0.3), datum=date(2026, 5, 1)), MITTEL, "konventionell",
                       Historie(), 3.0)
    assert not hat_fehler(meldungen)


@pytest.mark.parametrize("aenderung, erwartet", [
    ({"anwender": " "}, "Anwender"),
    ({"flaeche": 0}, "Fläche"),
    ({"bbch": 120}, "BBCH"),
])
def test_pflichtangaben(aenderung, erwartet):
    meldungen = pruefe(anwendung((1, 0.5), **aenderung), MITTEL, "bio", Historie(), None)
    assert any(erwartet in t for t in texte(meldungen, "fehler"))


def test_ohne_mittel_ohne_aufwand_doppelt_und_unbekannt():
    assert texte(pruefe(anwendung(), MITTEL, "bio", Historie(), None), "fehler") == [
        "Es ist kein Mittel eingetragen."]
    fehler = texte(pruefe(anwendung((1, 0)), MITTEL, "bio", Historie(), None), "fehler")
    assert fehler == ["Für Kupfermittel fehlt die Aufwandmenge."]
    fehler = texte(pruefe(anwendung((1, 0.5), (1, 0.5), (99, 1)), MITTEL, "bio", Historie(), None),
                   "fehler")
    assert "Kupfermittel ist doppelt eingetragen." in fehler
    assert "Unbekanntes Mittel (Nr. 99)." in fehler


def test_fehlendes_bbch_ist_nur_warnung():
    meldungen = pruefe(anwendung((2, 1.0), bbch=None), MITTEL, "bio", Historie(), None)
    assert not hat_fehler(meldungen)
    assert "Das BBCH-Stadium fehlt." in texte(meldungen, "warnung")


def test_ueberhoehter_aufwand():
    warnungen = texte(pruefe(anwendung((1, 0.6)), MITTEL, "bio", Historie(), None), "warnung")
    assert any("über der hinterlegten Menge von 0.5" in t for t in warnungen)
    # kleine Rundungsabweichung (unter 5 %) wird nicht gemeldet
    assert texte(pruefe(anwendung((1, 0.52)), MITTEL, "bio", Historie(), None), "warnung") == []


def test_abgelaufene_zulassung_warnt():
    warnungen = texte(pruefe(anwendung((3, 0.3), datum=date(2026, 7, 1)), MITTEL, "konventionell",
                             Historie(), None), "warnung")
    assert any("30.06.2026" in t for t in warnungen)


def test_maximale_anzahl_anwendungen():
    historie = Historie(anwendungen={(1, 1): 6, (1, 2): 9})
    warnungen = texte(pruefe(anwendung((1, 0.5)), MITTEL, "bio", historie, None), "warnung")
    assert any("7. Anwendung" in t and "erlaubt sind 6" in t for t in warnungen)


def test_kupfergrenze_ueber_das_jahr():
    historie = Historie(kupfer_kg_ha={1: 2.95})
    meldungen = pruefe(anwendung((1, 0.5)), MITTEL, "bio", historie, 3.0)
    assert any("3.050 kg/ha" in t and "Grenze von 3" in t for t in texte(meldungen, "warnung"))
    meldungen = pruefe(anwendung((1, 0.5)), MITTEL, "bio", historie, None)
    assert texte(meldungen, "warnung") == []  # ohne eingestellte Grenze nur Info

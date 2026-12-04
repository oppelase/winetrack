"""Import des BVL-Pflanzenschutzmittelverzeichnisses: Aufbereitung, Laden, Mittel-Seite.

Die Tabellen unten folgen dem Aufbau der echten Schnittstelle (Stand November 2026) mit
wenigen echten Mitteln. Für die Tests über den Server läuft ein nachgebauter BVL-Server,
der seitenweise ausliefert; das echte Verzeichnis wird nie abgerufen.
"""

from __future__ import annotations

import http.server
import json
import re
import sqlite3
import threading
import urllib.parse
from contextlib import contextmanager
from datetime import date

import pytest
import requests

from testhilfen import ADMIN, freier_port, starte_server
from winetrack_server import bvl
from winetrack_server.db import Datenbank

KOPF = {"X-Admin-Token": ADMIN}


def _awg(awg_id, max_veg=4, je_befall=None, kategorie="Beruflich", von=8, bis=12,
         stadium=(None, None), kultur_erl=None, generation=None, genehmigung="N"):
    return {"awg_id": awg_id, "kennr": awg_id.split("/")[0], "anwenderkategorie": kategorie,
            "kultur_erl": kultur_erl, "stadium_schadorg_bem": generation,
            "genehmigung": genehmigung,
            "anwendungen_max_je_vegetation": max_veg, "anwendungen_anz_je_befall": je_befall or max_veg,
            "anwendungsbereich": "FX", "aw_abstand_von": von, "aw_abstand_bis": bis,
            "stadium_kultur_von": stadium[0], "stadium_kultur_bis": stadium[1]}


def _aufwand(awg_id, bedingung, menge, einheit, nr, wasser=(None, None)):
    return {"awg_id": awg_id, "aufwandbedingung": bedingung, "sortier_nr": nr,
            "m_aufwand": menge, "m_aufwand_einheit": einheit, "w_aufwand_von": wasser[0],
            "w_aufwand_bis": wasser[1], "w_aufwand_einheit": "LH"}


def _wartezeit(awg_id, tage, erlaeuterung=None, bem=None, kultur="VITVI"):
    return {"awg_id": awg_id, "kultur": kultur, "gesetzt_wartezeit": tage,
            "gesetzt_wartezeit_bem": bem, "erlaeuterung": erlaeuterung}


CUPROZIN, FOLPAN, PRESIDIUM = "006895-00/00-006", "024459-00/01-001", "00B276-60/00-001"
BRENNER, HOBBY, ACKER = "006895-00/04-001", "006895-00/00-099", "999999-00/00-001"
REBSCHULE, FOLPAN_TAFEL, FLOVINE = "006895-00/10-001", "024459-00/01-002", "024459-60/00-001"


def tabellen() -> dict[str, list[dict]]:
    return {
        "stand": [{"datum": "2026-11-04T07:00:48Z"}],
        "mittel": [
            {"kennr": "006895-00", "mittelname": "Cuprozin progress", "formulierung_art": "SC",
             "zul_ende": "2027-09-29T22:00:00Z"},
            {"kennr": "024459-00", "mittelname": "Folpan 80 WDG", "formulierung_art": "WG",
             "zul_ende": "2028-02-14T23:00:00Z"},
            {"kennr": "024459-60", "mittelname": "FLOVINE", "formulierung_art": "WG",
             "zul_ende": "2028-02-14T23:00:00Z"},
            {"kennr": "00B276-60", "mittelname": "Presidium K-Plus", "formulierung_art": "SL",
             "zul_ende": "2030-07-30T22:00:00Z"},
            {"kennr": "999999-00", "mittelname": "Ackerfrei", "formulierung_art": "EC",
             "zul_ende": "2029-01-01T23:00:00Z"},
        ],
        "mittel_abgelaufen": [
            {"kennr": "033401-60", "mittelname": "Altkupfer", "formulierung_art": "WP",
             "zul_ende": "2020-10-30T23:00:00Z", "aufbrauchfrist": "2099-04-29T22:00:00Z"},
            {"kennr": "033402-60", "mittelname": "Uraltmittel", "formulierung_art": "WP",
             "zul_ende": "2001-10-30T23:00:00Z", "aufbrauchfrist": "2002-04-29T22:00:00Z"},
        ],
        "awg": [
            _awg(CUPROZIN, 7, stadium=(11, 81)),
            _awg(BRENNER, 7, 3, von=10, bis=14, generation="bis vor der Blüte", genehmigung="J"),
            _awg(REBSCHULE, 10, kultur_erl="PRSXX"),
            _awg(FOLPAN_TAFEL, 8, 4), _awg(FLOVINE, 8, 4, kultur_erl="NPAWW"),
            _awg(HOBBY, 3, kategorie="Nichtberuflich"),
            _awg(FOLPAN, 8, 4, von=7, bis=12, stadium=(14, 79)),
            _awg(PRESIDIUM, 2, von=8, bis=10, stadium=(14, 79)), _awg(ACKER, 1),
        ],
        "awg_kultur": [
            {"awg_id": i, "kultur": "VITVI", "ausgenommen": "N", "sortier_nr": 1}
            for i in (CUPROZIN, BRENNER, HOBBY, FOLPAN, PRESIDIUM, REBSCHULE, FOLPAN_TAFEL,
                      FLOVINE)
        ] + [{"awg_id": ACKER, "kultur": "TRZAW", "ausgenommen": "N", "sortier_nr": 1}],
        "awg_aufwand": [
            _aufwand(CUPROZIN, "ES61", 0.8, "LH", 1, (None, 800)),
            _aufwand(CUPROZIN, "ES71", 1.2, "LH", 2, (None, 1200)),
            _aufwand(CUPROZIN, "ES75", 1.6, "LH", 3, (None, 1600)),
            _aufwand(CUPROZIN, "BAW", 0.4, "LH", 4, (None, 400)),
            _aufwand(REBSCHULE, " ", 1, "LH", 1, (300, 300)),
            _aufwand(FOLPAN_TAFEL, "BAW", 0.4, "KH", 1), _aufwand(FLOVINE, "BAW", 0.4, "KH", 1),
            _aufwand(BRENNER, "ES61", 5, "LH", 1), _aufwand(BRENNER, "BAW", 2.5, "LH", 2),
            _aufwand(HOBBY, " ", 0.02, "LH", 1),
            _aufwand(FOLPAN, "BAW", 0.4, "KH", 1), _aufwand(FOLPAN, "ES61", 0.8, "KH", 2),
            _aufwand(FOLPAN, "ES71", 1.2, "KH", 3), _aufwand(FOLPAN, "ES75", 1.6, "KH", 4),
            _aufwand(PRESIDIUM, "AMA", 2.5, "LH", 1), _aufwand(PRESIDIUM, "AMK", 5, "LH", 2),
            _aufwand(PRESIDIUM, "LWF", 1.67, "LHL", 3),
            _aufwand(ACKER, " ", 1, "LH", 1),
        ],
        "awg_wartezeit": [
            _wartezeit(CUPROZIN, 21, "EWTK"), _wartezeit(BRENNER, None, "EWTK", "XF"),
            _wartezeit(FOLPAN, 56, "EWT"), _wartezeit(FOLPAN, 35, "EWK"),
            _wartezeit(PRESIDIUM, 28), _wartezeit(ACKER, 30, kultur="TRZAW"),
            _wartezeit(FOLPAN_TAFEL, 56, "EWT"), _wartezeit(FLOVINE, 35, "EWK"),
        ],
        "awg_schadorg": [
            {"awg_id": CUPROZIN, "schadorg": "PLASVI", "ausgenommen": "N", "sortier_nr": 1},
            {"awg_id": BRENNER, "schadorg": "PSEUTR", "ausgenommen": "N", "sortier_nr": 1},
            {"awg_id": FOLPAN, "schadorg": "PLASVI", "ausgenommen": "N", "sortier_nr": 1},
            {"awg_id": FOLPAN, "schadorg": "PHOMVI", "ausgenommen": "N", "sortier_nr": 2},
            {"awg_id": PRESIDIUM, "schadorg": "PLASVI", "ausgenommen": "N", "sortier_nr": 1},
            {"awg_id": REBSCHULE, "schadorg": "PLASVI", "ausgenommen": "N", "sortier_nr": 1},
            {"awg_id": FOLPAN_TAFEL, "schadorg": "PLASVI", "ausgenommen": "N", "sortier_nr": 1},
            {"awg_id": FLOVINE, "schadorg": "PLASVI", "ausgenommen": "N", "sortier_nr": 1},
        ],
        "wirkstoff": [{"wirknr": "0347", "wirkstoffname": "Kupferhydroxid"},
                      {"wirknr": "0300", "wirkstoffname": "Folpet"}],
        "wirkstoff_gehalt": [
            {"kennr": "006895-00", "wirknr": "0347", "gehalt_rein": 0,
             "gehalt_rein_grundstruktur": 383, "gehalt_einheit": "GL"},
            {"kennr": "024459-00", "wirknr": "0300", "gehalt_rein": 0,
             "gehalt_rein_grundstruktur": 800, "gehalt_einheit": "GK"},
        ],
        "kode": [{"kodeliste": k, "kode": c, "sprache": "DE", "kodetext": t} for k, c, t in (
            (25, "LH", "l/ha"), (25, "KH", "kg/ha"), (25, "GL", "g/l"), (25, "GK", "g/kg"),
            (25, "LHL", "l/10.000 m² Laubwandfläche"),
            (28, "BAW", "Basisaufwand:"), (28, "ES61", "ES 61:"), (28, "ES71", "ES 71:"),
            (28, "ES75", "ES 75:"), (28, "AMA", "max. Aufwandmenge pro Behandlung:"),
            (28, "AMK", "max. Aufwandmenge für die Kultur bzw. das Kalenderjahr:"),
            (28, "LWF", "max. laubwandflächenbezogene Aufwandmenge:"),
            (89, "XF", "Die Wartezeit ist durch die Anwendungsbedingungen abgedeckt."),
            (235, "EWTK", "Tafel- und Keltertrauben"), (235, "EWT", "Tafeltrauben"),
            (235, "EWK", "Keltertrauben"),
            (947, "PLASVI", "Falscher Mehltau (Plasmopara viticola)"),
            (947, "PSEUTR", "Roter Brenner (Pseudopezicula tracheiphila)"),
            (947, "PHOMVI", "Phomopsis viticola"), (4, "FX", "Freiland"),
            (35, "NPAWW", "Nutzung als Keltertraube"), (35, "PRSXX", "Rebschulen"),
            (22, "WG", "Wasserdispergierbares Granulat"), (22, "SC", "Suspensionskonzentrat"))],
    }


def katalog() -> dict:
    return bvl.weinbau_katalog(tabellen())


def eintrag(kennr: str) -> dict:
    return next(e for e in katalog()["mittel"] if e["kennr"] == kennr)


# ------------------------------------------------------------ Aufbereitung

def test_katalog_enthaelt_nur_weinbau_fuer_berufliche_anwender():
    k = katalog()
    assert k["stand"] == "2026-11-04"
    aktuell = [e["kennr"] for e in k["mittel"] if not e["abgelaufen"]]
    assert sorted(aktuell) == ["006895-00", "00B276-60", "024459-00", "024459-60"]  # kein Acker
    cuprozin = eintrag("006895-00")
    assert [a["awg_id"] for a in cuprozin["anwendungen"]] == [CUPROZIN, BRENNER, REBSCHULE]
    # Mitternacht deutscher Zeit, als UTC geliefert, ergibt den richtigen Tag
    assert cuprozin["zulassung_bis"] == "2027-09-30"
    assert eintrag("024459-00")["zulassung_bis"] == "2028-02-15"


def test_aufwand_nach_stadium_wird_zu_grundaufwand_und_faktoren():
    a = eintrag("006895-00")["anwendungen"][0]
    assert a["vorschlag"] == {"einheit": "l", "grundaufwand": 0.4,
                              "faktoren": [(0, 1.0), (61, 2.0), (71, 3.0), (75, 4.0)]}
    assert a["aufwand"][0] == "ES 61 0,8 l/ha" and a["aufwand"][3] == "Basisaufwand 0,4 l/ha"
    assert a["schadorganismen"] == ["Falscher Mehltau (Plasmopara viticola)"]
    assert (a["max_anwendungen"], a["abstand"], a["stadium"]) == (7, "8–12 Tage", "BBCH 11–81")


def test_aufwand_nach_laubwand_nimmt_die_hoechstmenge_je_behandlung():
    a = eintrag("00B276-60")["anwendungen"][0]
    assert a["vorschlag"] == {"einheit": "l", "grundaufwand": 2.5, "faktoren": []}
    assert "max. laubwandflächenbezogene Aufwandmenge 1,67 l/10.000 m² Laubwandfläche" in a[
        "aufwand"]
    # nur nach Laubwand angegeben: kein Vorschlag, statt einer falschen Zahl
    assert bvl._vorschlag([{"bedingung": "LWF", "menge": 1.67, "einheit": "LHL"}]) is None


def test_aehnliche_anwendungen_sind_unterscheidbar():
    cuprozin = {a["awg_id"]: a for a in eintrag("006895-00")["anwendungen"]}
    assert cuprozin[CUPROZIN]["wasser"] == "400–1600 l Wasser/ha"
    assert cuprozin[REBSCHULE]["wasser"] == "300 l Wasser/ha"
    assert cuprozin[BRENNER]["hinweis"] == "bis vor der Blüte"
    assert cuprozin[BRENNER]["geringfuegig"] and not cuprozin[CUPROZIN]["geringfuegig"]
    assert cuprozin[REBSCHULE]["nutzung"] == "Rebschulen" and cuprozin[REBSCHULE]["ausgeblendet"]
    assert not cuprozin[CUPROZIN]["ausgeblendet"] and not cuprozin[BRENNER]["ausgeblendet"]
    folpan = {a["awg_id"]: a for a in eintrag("024459-00")["anwendungen"]}
    # Wartezeit nur für Tafeltrauben: für einen Keltertrauben-Betrieb ausgeblendet
    assert folpan[FOLPAN_TAFEL]["nutzung"] == "Nutzung als Tafeltraube"
    assert folpan[FOLPAN_TAFEL]["ausgeblendet"]
    assert not folpan[FOLPAN]["ausgeblendet"]  # Tafel- und Keltertrauben mit eigener Wartezeit
    assert eintrag("024459-60")["anwendungen"][0]["nutzung"] == "Nutzung als Keltertraube"


def test_weitere_handelsnamen_desselben_mittels():
    folpan, flovine = eintrag("024459-00"), eintrag("024459-60")
    assert folpan["formulierung_text"] == "Wasserdispergierbares Granulat"
    assert flovine["vertriebsname_von"] == "Folpan 80 WDG"
    assert flovine["gleiches_mittel"] == ["Folpan 80 WDG (024459-00)"]
    assert folpan["vertriebsname_von"] == "" and folpan["gleiches_mittel"] == [
        "FLOVINE (024459-60)"]
    assert eintrag("006895-00")["gleiches_mittel"] == []


def test_wartezeit_fuer_keltertrauben():
    folpan = eintrag("024459-00")["anwendungen"][0]
    assert folpan["wartezeit_tage"] == 35
    assert folpan["wartezeit_text"] == "35 Tage (Keltertrauben); 56 Tage (Tafeltrauben)"
    brenner = eintrag("006895-00")["anwendungen"][1]
    assert brenner["wartezeit_tage"] is None and "abgedeckt" in brenner["wartezeit_text"]


def test_reinkupfer_aus_wirkstoffgehalt():
    cuprozin = eintrag("006895-00")
    assert (cuprozin["kupfer_g_je_einheit"], cuprozin["kupfer_einheit"]) == (249.5, "l")
    assert eintrag("024459-00")["kupfer_g_je_einheit"] is None
    # Funguran progress: 537 g/kg Kupferhydroxid, laut Etikett 350 g/kg Kupfer
    assert bvl.kupfer_g_je_einheit([{"wirkstoff": "Kupferhydroxid", "gehalt": 537,
                                     "einheit": "GK"}]) == (349.8, "kg")
    # Mischung aus zwei Kupferverbindungen wird zusammengezählt
    assert bvl.kupfer_g_je_einheit([
        {"wirkstoff": "Kupferoxychlorid", "gehalt": 229.79, "einheit": "GL"},
        {"wirkstoff": "Kupferhydroxid", "gehalt": 208.26, "einheit": "GL"}])[0] == 272.4
    # unbekannte Einheit: lieber kein Wert
    assert bvl.kupfer_g_je_einheit([{"wirkstoff": "Kupferhydroxid", "gehalt": 5,
                                     "einheit": "%%"}]) == (None, None)


def test_formular_aus_anwendung():
    cuprozin = eintrag("006895-00")
    werte = bvl.formular_aus_anwendung(cuprozin, cuprozin["anwendungen"][0], "2026-11-04")
    assert werte == {
        "name": "Cuprozin progress", "zulassungsnr": "006895-00", "einheit": "l",
        "grundaufwand_je_ha": "0.4", "faktoren": "0:1, 61:2, 71:3, 75:4",
        "max_anwendungen": "7", "wartezeit_tage": "21", "zulassung_bis": "2027-09-30",
        "kupfer_g_je_einheit": "249.5",
        "bemerkung": "BVL 006895-00/00-006 gegen Falscher Mehltau (Plasmopara viticola), "
                     "Stand 2026-11-04"}
    # Gehalt je l, Aufwand in kg: kein umgerechneter Kupferwert
    anders = dict(cuprozin, kupfer_einheit="kg")
    assert bvl.formular_aus_anwendung(anders, anders["anwendungen"][0], None)[
        "kupfer_g_je_einheit"] == ""


def test_abgleich_eingetragener_mittel():
    heute = date(2026, 11, 22)
    cuprozin, alt, uralt = eintrag("006895-00"), eintrag("033401-60"), eintrag("033402-60")
    assert bvl.abgleich("006895-00", date(2027, 9, 30), cuprozin, heute) is None
    assert bvl.abgleich("006895-00", None, cuprozin, heute) == \
        "laut BVL zugelassen bis 30.09.2027"
    assert bvl.abgleich("033401-60", None, alt, heute) == \
        "Zulassung erloschen, Aufbrauchfrist bis 30.04.2099"
    assert bvl.abgleich("033402-60", None, uralt, heute) == \
        "Zulassung erloschen, Aufbrauchfrist endete 30.04.2002"
    assert bvl.abgleich("123456-00", None, None, heute).startswith("nicht im BVL")
    assert bvl.abgleich("", None, None, heute) is None


# ------------------------------------------------------------------ Laden

def seitenweise(daten: dict[str, list[dict]], seite: int = 2):
    """Holer wie die echte Schnittstelle: höchstens ``seite`` Zeilen je Antwort."""
    abrufe: list[str] = []

    def holer(url: str) -> bytes:
        abrufe.append(url)
        teile = urllib.parse.urlsplit(url)
        name = teile.path.rstrip("/").rsplit("/", 1)[-1]
        q = dict(urllib.parse.parse_qsl(teile.query))
        zeilen = daten[name]
        if name == "kode":
            zeilen = [z for z in zeilen if str(z["kodeliste"]) == q["kodeliste"]]
        anfang = int(q.get("offset", 0))
        stueck = zeilen[anfang:anfang + seite]
        return json.dumps({"items": stueck, "hasMore": anfang + seite < len(zeilen),
                           "limit": seite, "offset": anfang}).encode()

    return holer, abrufe


def test_laden_holt_alle_seiten():
    holer, abrufe = seitenweise(tabellen())
    geladen = bvl.lade_alles("https://bvl.example/api/", holer)
    for name in bvl.TABELLEN:
        assert geladen[name] == tabellen()[name], name
    assert len(geladen["kode"]) == len(tabellen()["kode"])
    assert "https://bvl.example/api/awg_aufwand/?limit=10000&offset=14" in abrufe
    assert bvl.weinbau_katalog(geladen) == katalog()


def test_laden_mit_fehlern():
    def kaputt(url: str) -> bytes:
        raise OSError("Verbindung abgelehnt")

    with pytest.raises(bvl.BvlFehler, match="nicht erreichbar"):
        bvl.lade_tabelle("https://bvl.example/", "mittel", holer=kaputt)
    with pytest.raises(bvl.BvlFehler, match="keine gültigen Daten"):
        bvl.lade_tabelle("https://bvl.example/", "mittel", holer=lambda url: b"<html>")
    with pytest.raises(bvl.BvlFehler, match="keine gültigen Daten"):
        bvl.lade_tabelle("https://bvl.example/", "mittel", holer=lambda url: b'{"a": 1}')
    endlos = json.dumps({"items": [{"x": 1}], "hasMore": True}).encode()
    with pytest.raises(bvl.BvlFehler, match="endet nicht"):
        bvl.lade_tabelle("https://bvl.example/", "mittel", holer=lambda url: endlos)


def test_bestehende_datenbank_bekommt_den_katalog(tmp_path):
    pfad = tmp_path / "winetrack.sqlite"
    Datenbank(pfad)
    with sqlite3.connect(pfad) as con:  # Stand vor dem Import nachstellen
        con.execute("DROP TABLE bvl_katalog")
    db = Datenbank(pfad)
    assert db.bvl_anzahl() == 0 and db.bvl_suche("Cupro") == []
    db.ersetze_bvl_katalog(katalog()["mittel"], "2026-11-04")
    assert db.bvl_anzahl() == 4 and db.merker("bvl_stand") == "2026-11-04"
    assert [e["name"] for e in db.bvl_suche("cupro")] == ["Cuprozin progress"]
    assert [e["name"] for e in db.bvl_suche("024459")] == ["FLOVINE", "Folpan 80 WDG"]
    assert db.bvl_suche("Altkupfer") == []  # abgelaufene nur für den Abgleich
    assert db.bvl_mittel("033401-60")["abgelaufen"] is True
    assert db.bvl_suche("%") == db.bvl_suche("") and len(db.bvl_suche("_")) == 4
    db.ersetze_bvl_katalog(katalog()["mittel"][:1], None)  # ersetzt, nicht ergänzt
    assert len(db.bvl_suche("")) <= 1


# --------------------------------------------------------- Über den Server

class _BvlServer(http.server.BaseHTTPRequestHandler):
    holer = None

    def do_GET(self):  # noqa: N802 (Name von http.server vorgegeben)
        if self.server.ausfall:
            self.send_error(503)
            return
        inhalt = _BvlServer.holer(self.path)
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(inhalt)))
        self.end_headers()
        self.wfile.write(inhalt)

    def log_message(self, *args):
        pass


@contextmanager
def bvl_server():
    _BvlServer.holer, _ = seitenweise(tabellen(), seite=3)
    server = http.server.ThreadingHTTPServer(("127.0.0.1", freier_port()), _BvlServer)
    server.ausfall = False
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield server, f"http://127.0.0.1:{server.server_address[1]}/ords/psm/api-v1/"
    finally:
        server.shutdown()


@pytest.fixture
def url_und_bvl(tmp_path):
    with bvl_server() as (quelle_server, quelle):
        with starte_server(tmp_path, bvl_quelle=quelle) as url:
            yield url, quelle_server


def info(antwort) -> str:
    return urllib.parse.unquote(antwort.headers["location"].split("info=", 1)[1])


def test_verzeichnis_laden_suchen_uebernehmen(url_und_bvl):
    url, _ = url_und_bvl
    seite = requests.get(f"{url}/mittel", headers=KOPF, timeout=10).text
    assert "noch nicht geladen" in seite and "Verzeichnis jetzt laden" in seite

    antwort = requests.post(f"{url}/mittel/bvl", headers=KOPF, timeout=60, allow_redirects=False)
    assert antwort.status_code == 303
    assert info(antwort) == ("BVL-Verzeichnis geladen: 4 zugelassene Mittel mit Anwendung in "
                             "der Weinrebe, Stand 04.11.2026.")

    seite = requests.get(f"{url}/mittel", params={"suche": "cupro"}, headers=KOPF,
                         timeout=10).text
    assert "Cuprozin progress" in seite and "Folpan" not in seite
    assert "Roter Brenner" in seite and "Reinkupfer 249,5 g/l (berechnet)" in seite
    assert "400–1600 l Wasser/ha" in seite and "Genehmigung für geringfügige Verwendung" in seite
    # die Anwendung für Rebschulen (300 l Wasser) steht nur auf Wunsch in der Liste
    assert ">300 l Wasser/ha<" not in seite and "1 weitere Anwendung nur für Tafeltrauben" in seite
    alle = requests.get(f"{url}/mittel", params={"suche": "cupro", "alle": "1"}, headers=KOPF,
                        timeout=10).text
    assert ">300 l Wasser/ha<" in alle and "weitere Anwendung" not in alle
    folpan = requests.get(f"{url}/mittel", params={"suche": "024459"}, headers=KOPF,
                          timeout=10).text
    assert "Weiterer Handelsname von <b>Folpan 80 WDG</b>" in folpan
    assert "Dasselbe Mittel gibt es auch als FLOVINE (024459-60)" in folpan
    assert "bvl=006895-00/00-006" in seite

    seite = requests.get(f"{url}/mittel", params={"bvl": CUPROZIN}, headers=KOPF,
                         timeout=10).text
    assert "Werte aus dem BVL-Verzeichnis eingesetzt" in seite
    felder = dict(re.findall(r'name="(\w+)" value="([^"]*)"', seite))
    assert felder["name"] == "Cuprozin progress" and felder["zulassungsnr"] == "006895-00"
    assert felder["grundaufwand_je_ha"] == "0.4" and felder["faktoren"] == "0:1, 61:2, 71:3, 75:4"
    assert felder["max_anwendungen"] == "7" and felder["wartezeit_tage"] == "21"
    assert felder["zulassung_bis"] == "2027-09-30" and felder["kupfer_g_je_einheit"] == "249.5"

    # gespeichert wird erst mit dem Formular
    assert "Noch keine Mittel eingetragen" in requests.get(f"{url}/mittel", headers=KOPF,
                                                            timeout=10).text
    felder.update(einheit="l", aktiv="1", bio="1")
    assert requests.post(f"{url}/mittel", data=felder, headers=KOPF, timeout=10,
                         allow_redirects=False).status_code == 303
    liste = requests.get(f"{url}/mittel", headers=KOPF, timeout=10).text
    assert "Cuprozin progress" in liste and "laut BVL" not in liste

    # unbekannte Anwendung
    seite = requests.get(f"{url}/mittel", params={"bvl": "123456-00/00-001"}, headers=KOPF,
                         timeout=10)
    assert seite.status_code == 400 and "nicht (mehr) im BVL-Verzeichnis" in seite.text


def test_vorhandenes_mittel_abgleichen_und_aktualisieren(url_und_bvl):
    url, _ = url_und_bvl
    requests.post(f"{url}/mittel/bvl", headers=KOPF, timeout=60)
    for name, nr, bis in (("Cuprozin progress", "006895-00", "2026-12-31"),
                          ("Altkupfer", "033401-60", ""), ("Eigenmischung", "", "")):
        requests.post(f"{url}/mittel", headers=KOPF, timeout=10, data={
            "name": name, "zulassungsnr": nr, "zulassung_bis": bis, "einheit": "l",
            "grundaufwand_je_ha": "0,5", "aktiv": "1", "bemerkung": "eigene Notiz"})
    liste = requests.get(f"{url}/mittel", headers=KOPF, timeout=10).text
    assert "laut BVL zugelassen bis 30.09.2027" in liste
    assert "Zulassung erloschen, Aufbrauchfrist bis 30.04.2099" in liste
    assert liste.count('class="warn"') == 2  # Mittel ohne Zulassungsnummer: kein Hinweis

    mittel_id = re.search(r'/mittel\?id=(\d+)&amp;suche=006895-00', liste).group(1)
    seite = requests.get(f"{url}/mittel", params={"id": mittel_id, "bvl": CUPROZIN},
                         headers=KOPF, timeout=10).text
    felder = dict(re.findall(r'name="(\w+)" value="([^"]*)"', seite))
    assert felder["id"] == mittel_id and felder["zulassung_bis"] == "2027-09-30"
    assert felder["bemerkung"] == "eigene Notiz"  # bleibt beim Aktualisieren
    assert f'href="/mittel?id={mittel_id}&amp;bvl=' in requests.get(
        f"{url}/mittel", params={"id": mittel_id, "suche": "006895"}, headers=KOPF,
        timeout=10).text


def test_ausfall_des_bvl_laesst_den_katalog_stehen(url_und_bvl):
    url, quelle = url_und_bvl
    requests.post(f"{url}/mittel/bvl", headers=KOPF, timeout=60)
    quelle.ausfall = True
    antwort = requests.post(f"{url}/mittel/bvl", headers=KOPF, timeout=60, allow_redirects=False)
    assert info(antwort).startswith("Nicht geladen: Das BVL-Verzeichnis ist nicht erreichbar")
    seite = requests.get(f"{url}/mittel", params={"suche": "Folpan"}, headers=KOPF,
                         timeout=10).text
    assert "Folpan 80 WDG" in seite and "Stand des Verzeichnisses: 04.11.2026" in seite


def test_laden_braucht_anmeldung_und_eigene_herkunft(url_und_bvl):
    url, _ = url_und_bvl
    assert requests.post(f"{url}/mittel/bvl", timeout=10).status_code == 401
    assert requests.post(f"{url}/mittel/bvl", headers={**KOPF, "Origin": "https://boese.example"},
                         timeout=10).status_code == 403

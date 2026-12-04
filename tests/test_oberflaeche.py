"""Verwaltung der Betriebe im Browser: Anmeldung mit Einmalcode, Aufträge, Schutz.

Die Oberfläche läuft wirklich (uvicorn), die Verwaltung dahinter ist ein Ersatz, der sich
die Aufrufe merkt. Was die Verwaltung selbst tut, prüft test_mehrbetrieb.py.
"""

from __future__ import annotations

import base64
import re
import stat
import threading
import time
from contextlib import contextmanager

import pytest
import requests

from mehrbetrieb.oberflaeche import (
    FEHLVERSUCHE_JE_ABSENDER,
    Zugangsdatei,
    einmalcode,
    erzeuge_app,
    main,
    passwort_pruefwert,
    passwort_stimmt,
    pruefe_einmalcode,
)
from mehrbetrieb.verwalten import Fehler, Verwaltung
from testhilfen import freier_port


class Ersatz:
    """Statt Docker: merkt sich, was die Oberfläche von der Verwaltung will."""

    def __init__(self, sicherung) -> None:
        self.aufrufe: list[tuple] = []
        self.aus: dict[str, float | None] = {"mustergut": None, "mueller": 1_700_000_000.0}
        self.sicherung = sicherung

    def basisdomain(self) -> str:
        return "wt.test.de"

    def liste(self) -> list[dict]:
        return [{"betrieb": b, "adresse": f"https://{b}.wt.test.de", "stillgelegt": aus,
                 "laeuft": aus is None, "version": "0.5.1", "schlepper": [],
                 "letzte_sicherung_datei": self.sicherung.name}
                for b, aus in self.aus.items()]

    def anlegen(self, betrieb, schlepper, art, chef, demo=False, passwort=None) -> dict:
        self.aufrufe.append(("anlegen", betrieb, schlepper, art, chef, demo, passwort))
        if betrieb == "kaputt":
            raise Fehler("Bau fehlgeschlagen")
        return {"adresse": f"https://{betrieb}.wt.test.de", "version": "0.5.1",
                "passwort": passwort}

    def passwort_setzen(self, betrieb, name, passwort) -> dict:
        self.aufrufe.append(("passwort", betrieb, name, passwort))
        return {"betrieb": betrieb, "name": name}

    def stillgelegt(self, betrieb):
        return self.aus.get(betrieb)

    def stilllegen(self, betrieb) -> dict:
        self.aufrufe.append(("stilllegen", betrieb))
        return {"sicherung": self.sicherung.name, "hinweis": None}

    def einschalten(self, betrieb) -> dict:
        self.aufrufe.append(("einschalten", betrieb))
        return {"adresse": f"https://{betrieb}.wt.test.de"}

    def loeschen(self, betrieb, bestaetigung) -> dict:
        self.aufrufe.append(("loeschen", betrieb, bestaetigung))
        return {"betrieb": betrieb}

    def sicherungen(self, betrieb):
        return [self.sicherung] if betrieb in self.aus else []


@contextmanager
def oberflaeche(ersatz, zugang):
    import uvicorn

    app = erzeuge_app(ersatz, zugang)
    port = freier_port()
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    while not server.started:
        time.sleep(0.02)
    try:
        yield f"http://127.0.0.1:{port}", app.app.state.auftraege
    finally:
        server.should_exit = True
        thread.join(timeout=10)


@pytest.fixture
def umgebung(tmp_path):
    sicherung = tmp_path / "winetrack_2026-12-03_023000.sqlite.gz"
    sicherung.write_bytes(b"sicherungsdaten")
    ersatz = Ersatz(sicherung)
    zugang = Zugangsdatei(tmp_path / "zugang.json")
    passwort = zugang.neu("admin")
    with oberflaeche(ersatz, zugang) as (url, auftraege):
        yield {"url": url, "ersatz": ersatz, "zugang": zugang, "passwort": passwort,
               "auftraege": auftraege}


def richte_ein(u, neues_passwort="ein-langes-passwort") -> tuple[str, int]:
    """Erste Anmeldung mit dem Einrichtungs-Passwort; liefert Geheimnis und letzten Zähler."""
    s = requests.Session()
    antwort = s.post(f"{u['url']}/anmelden", data={"name": "admin", "passwort": u["passwort"]},
                     allow_redirects=False, timeout=10)
    assert antwort.status_code == 303 and antwort.headers["location"] == "/einrichten"
    seite = s.get(f"{u['url']}/einrichten", timeout=10).text
    geheimnis = re.search(r'class="geheimnis">([A-Z2-7 ]+)<', seite).group(1).replace(" ", "")
    zaehler = int(time.time() // 30)
    antwort = s.post(f"{u['url']}/einrichten", allow_redirects=False, timeout=10, data={
        "passwort": neues_passwort, "wiederholung": neues_passwort,
        "code": einmalcode(geheimnis, zaehler)})
    assert antwort.status_code == 303, antwort.text
    return geheimnis, zaehler


def angemeldet(u) -> requests.Session:
    geheimnis, zaehler = richte_ein(u)
    s = requests.Session()
    antwort = s.post(f"{u['url']}/anmelden", allow_redirects=False, timeout=10, data={
        "name": "admin", "passwort": "ein-langes-passwort",
        "code": einmalcode(geheimnis, zaehler + 1)})
    assert antwort.status_code == 303 and antwort.headers["location"] == "/"
    return s


# ------------------------------------------------------------ Bausteine

def test_einmalcode_nach_rfc_6238():
    geheimnis = base64.b32encode(b"12345678901234567890").decode()
    assert einmalcode(geheimnis, 59 // 30) == "287082"
    assert einmalcode(geheimnis, 1111111109 // 30) == "081804"
    assert pruefe_einmalcode(geheimnis, "081 804", 1111111109.0) == 1111111109 // 30
    # ein Takt Abweichung der Uhr ist erlaubt, mehr nicht; benutzte Codes gelten nicht noch einmal
    assert pruefe_einmalcode(geheimnis, "081804", 1111111109.0 + 30) is not None
    assert pruefe_einmalcode(geheimnis, "081804", 1111111109.0 + 90) is None
    assert pruefe_einmalcode(geheimnis, "081804", 1111111109.0, zuletzt=1111111109 // 30) is None
    assert pruefe_einmalcode(geheimnis, "abcdef", 1111111109.0) is None


def test_passwort_nur_als_pruefwert():
    wert = passwort_pruefwert("geheimes passwort")
    assert "geheimes" not in wert and passwort_stimmt("geheimes passwort", wert)
    assert not passwort_stimmt("anderes passwort", wert)
    assert not passwort_stimmt("egal", "kaputt")


# ----------------------------------------------------------- Anmeldung

def test_ohne_anmeldung_geht_nichts(umgebung):
    url = umgebung["url"]
    antwort = requests.get(f"{url}/", allow_redirects=False, timeout=10)
    assert antwort.status_code == 303 and antwort.headers["location"] == "/anmelden"
    assert requests.post(f"{url}/betrieb", data={"aktion": "anlegen", "betrieb": "x"},
                         timeout=10).status_code == 401
    assert requests.get(f"{url}/sicherung/mustergut", allow_redirects=False,
                        timeout=10).status_code == 303
    assert umgebung["ersatz"].aufrufe == []


def test_einrichten_und_anmelden_mit_einmalcode(umgebung):
    u = umgebung
    # mit dem Einrichtungs-Passwort kommt man nur auf die Seite zum Einrichten
    s = requests.Session()
    s.post(f"{u['url']}/anmelden", data={"name": "admin", "passwort": u["passwort"]}, timeout=10)
    assert s.get(f"{u['url']}/", allow_redirects=False, timeout=10).headers[
        "location"] == "/einrichten"
    falsch = s.post(f"{u['url']}/einrichten", timeout=10, data={
        "passwort": "ein-langes-passwort", "wiederholung": "ein-langes-passwort",
        "code": "000000"})
    assert falsch.status_code == 400 and "Code stimmt nicht" in falsch.text

    geheimnis, zaehler = richte_ein(u)
    daten = u["zugang"].lies()
    assert daten["geheimnis"] == geheimnis and "ein-langes-passwort" not in str(daten)
    assert stat.S_IMODE(u["zugang"].pfad.stat().st_mode) == 0o600
    # das Einrichtungs-Passwort gilt nicht mehr, und ohne Code geht nichts
    for daten in ({"name": "admin", "passwort": u["passwort"]},
                  {"name": "admin", "passwort": "ein-langes-passwort"},
                  {"name": "admin", "passwort": "ein-langes-passwort", "code": "123456"}):
        assert requests.post(f"{u['url']}/anmelden", data=daten, timeout=10,
                             allow_redirects=False).status_code == 401

    code = einmalcode(geheimnis, zaehler + 1)
    s = requests.Session()
    antwort = s.post(f"{u['url']}/anmelden", allow_redirects=False, timeout=10, data={
        "name": "admin", "passwort": "ein-langes-passwort", "code": code})
    assert antwort.status_code == 303
    keks = antwort.headers["set-cookie"].lower()
    assert "httponly" in keks and "samesite=strict" in keks
    seite = s.get(f"{u['url']}/", timeout=10)
    assert "mustergut" in seite.text and "mueller" in seite.text
    assert "03.12.2026 02:30" in seite.text  # Zeitpunkt der Sicherung, deutsch
    assert seite.headers["cache-control"] == "no-store"
    assert "frame-ancestors 'none'" in seite.headers["content-security-policy"]
    # derselbe Code ein zweites Mal: abgelehnt
    assert requests.post(f"{u['url']}/anmelden", allow_redirects=False, timeout=10, data={
        "name": "admin", "passwort": "ein-langes-passwort", "code": code}).status_code == 401

    s.post(f"{u['url']}/abmelden", timeout=10)
    assert s.get(f"{u['url']}/", allow_redirects=False, timeout=10).status_code == 303


def test_fehlversuche_werden_gebremst(umgebung):
    u = umgebung
    for _ in range(FEHLVERSUCHE_JE_ABSENDER):
        assert requests.post(f"{u['url']}/anmelden", timeout=10, data={
            "name": "admin", "passwort": "falsch"}).status_code == 401
    # jetzt auch mit richtigem Passwort gesperrt
    antwort = requests.post(f"{u['url']}/anmelden", timeout=10, allow_redirects=False,
                            data={"name": "admin", "passwort": u["passwort"]})
    assert antwort.status_code == 429


# ------------------------------------------------------------ Betriebe

def test_betrieb_anlegen(umgebung):
    s = angemeldet(umgebung)
    url, ersatz = umgebung["url"], umgebung["ersatz"]
    antwort = s.post(f"{url}/betrieb", allow_redirects=False, timeout=10, data={
        "aktion": "anlegen", "betrieb": "weingut-weber", "betriebsart": "bio",
        "chef": "Hans Weber", "passwort": "start-passwort-1", "demo": "ja"})
    assert antwort.status_code == 303 and "info=" in antwort.headers["location"]
    umgebung["auftraege"].warte()
    assert ersatz.aufrufe == [("anlegen", "weingut-weber", [], "bio", "Hans Weber", True,
                               "start-passwort-1")]
    seite = s.get(f"{url}/", timeout=10).text
    assert "weingut-weber läuft unter https://weingut-weber.wt.test.de" in seite
    # das Start-Passwort steht in keiner Meldung
    assert "start-passwort-1" not in seite


def test_fehler_beim_anlegen_steht_in_der_uebersicht(umgebung):
    s = angemeldet(umgebung)
    s.post(f"{umgebung['url']}/betrieb", timeout=10, data={
        "aktion": "anlegen", "betrieb": "kaputt", "betriebsart": "bio", "chef": "chef",
        "passwort": "start-passwort-1"})
    umgebung["auftraege"].warte()
    assert "Bau fehlgeschlagen" in s.get(f"{umgebung['url']}/", timeout=10).text


def test_ungueltige_eingaben_starten_nichts(umgebung):
    s = angemeldet(umgebung)
    gut = {"aktion": "anlegen", "betrieb": "weber", "betriebsart": "bio", "chef": "chef",
           "passwort": "start-passwort-1"}
    for aenderung in ({"betrieb": "Weber"}, {"betrieb": "verwaltung"}, {"passwort": "kurz"},
                      {"chef": "<b>"}, {"betriebsart": "öko"}, {"aktion": "unsinn"}):
        antwort = s.post(f"{umgebung['url']}/betrieb", data={**gut, **aenderung}, timeout=10,
                         allow_redirects=False)
        assert "fehler=" in antwort.headers["location"], aenderung
    assert umgebung["ersatz"].aufrufe == []


def test_stilllegen_einschalten_loeschen(umgebung):
    s = angemeldet(umgebung)
    url, ersatz = umgebung["url"], umgebung["ersatz"]

    def schicke(**daten):
        antwort = s.post(f"{url}/betrieb", data=daten, timeout=10, allow_redirects=False)
        umgebung["auftraege"].warte()
        return antwort.headers["location"]

    assert "info=" in schicke(aktion="stilllegen", betrieb="mustergut")
    assert "info=" in schicke(aktion="einschalten", betrieb="mueller")
    # löschen nur mit dem Namen zur Bestätigung und nur, wenn stillgelegt
    assert "fehler=" in schicke(aktion="loeschen", betrieb="mueller", bestaetigung="Mueller")
    assert "fehler=" in schicke(aktion="loeschen", betrieb="mustergut", bestaetigung="mustergut")
    assert "info=" in schicke(aktion="loeschen", betrieb="mueller", bestaetigung="mueller")
    assert ersatz.aufrufe == [("stilllegen", "mustergut"), ("einschalten", "mueller"),
                              ("loeschen", "mueller", "mueller")]


def test_nur_von_der_eigenen_seite(umgebung):
    s = angemeldet(umgebung)
    antwort = s.post(f"{umgebung['url']}/betrieb", timeout=10,
                     headers={"Origin": "https://boese.example"},
                     data={"aktion": "stilllegen", "betrieb": "mustergut"})
    assert antwort.status_code == 403 and umgebung["ersatz"].aufrufe == []


def test_sicherung_herunterladen(umgebung):
    s = angemeldet(umgebung)
    antwort = s.get(f"{umgebung['url']}/sicherung/mustergut", timeout=10)
    assert antwort.status_code == 200 and antwort.content == b"sicherungsdaten"
    assert "mustergut_winetrack_2026-12-03" in antwort.headers["content-disposition"]
    for name in ("unbekannt", "..%2F..%2Fetc"):
        assert s.get(f"{umgebung['url']}/sicherung/{name}", timeout=10).status_code == 404


# -------------------------------------------------------- Befehlszeile

def test_zugang_anlegen_und_adresse_freischalten(tmp_path, capsys):
    ordner = tmp_path / "mehrbetrieb"
    ordner.mkdir()
    (ordner / ".env").write_text("WINETRACK_BASISDOMAIN=wt.test.de\nWINETRACK_EINGANG=port\n"
                                 "WINETRACK_CADDY_NEULADEN=systemctl reload caddy\n")
    befehle = []
    v = Verwaltung(ordner, laeufer=lambda b, **k: befehle.append(b) or "")
    zugang = Zugangsdatei(ordner / "zugang.json")
    assert main(["zugang", "admin"], v, zugang) == 0
    ausgabe = capsys.readouterr().out
    passwort = re.search(r"\n\n  (\S+)\n", ausgabe).group(1)
    assert "noch nicht freigeschaltet" in ausgabe and "verwaltung.wt.test.de" not in ausgabe
    befehle.clear()
    assert passwort not in zugang.pfad.read_text()
    assert passwort_stimmt(passwort, zugang.lies()["passwort"])

    assert main(["freischalten"], v, zugang) == 0
    eintrag = (ordner / "eingang" / "verwaltung.caddy").read_text()
    assert "verwaltung.wt.test.de {" in eintrag and "reverse_proxy 127.0.0.1:18000" in eintrag
    assert befehle == [["systemctl", "reload", "caddy"]]
    # Betriebe sieht die Verwaltung darin nicht
    assert v.betriebe() == []

    (ordner / ".env").write_text("WINETRACK_BASISDOMAIN=wt.test.de\n")
    assert main(["freischalten"], v, zugang) == 1
    assert "SSH-Tunnel" in capsys.readouterr().err


def test_nur_im_tailscale_netz(tmp_path, capsys):
    import json

    ordner = tmp_path / "mehrbetrieb"
    (ordner / "eingang").mkdir(parents=True)
    (ordner / ".env").write_text("WINETRACK_BASISDOMAIN=wt.test.de\nWINETRACK_EINGANG=port\n"
                                 "WINETRACK_CADDY_NEULADEN=systemctl reload caddy\n")
    (ordner / "eingang" / "verwaltung.caddy").write_text("verwaltung.wt.test.de {}\n")
    befehle = []

    def laeufer(befehl, **k):
        befehle.append(befehl)
        return json.dumps({"Self": {"DNSName": "winetrack-hetzner.netz.ts.net."}}) if (
            "status" in befehl) else ""

    v = Verwaltung(ordner, laeufer=laeufer)
    assert main(["freischalten", "--tailscale"], v, Zugangsdatei(ordner / "z.json")) == 0
    assert "https://winetrack-hetzner.netz.ts.net:8443" in capsys.readouterr().out
    assert befehle == [
        ["tailscale", "serve", "--bg", "--https=8443", "http://127.0.0.1:18000"],
        ["tailscale", "status", "--json"],
        ["systemctl", "reload", "caddy"],  # die öffentliche Adresse ist wieder weg
    ]
    assert not (ordner / "eingang" / "verwaltung.caddy").exists()


def test_herkunft_hinter_tailscale_serve(umgebung):
    s = angemeldet(umgebung)
    # tailscale serve schreibt den Host um und nennt den echten in X-Forwarded-Host
    kopf = {"Origin": "https://winetrack-hetzner.netz.ts.net:8443",
            "X-Forwarded-Host": "winetrack-hetzner.netz.ts.net:8443"}
    antwort = s.post(f"{umgebung['url']}/betrieb", headers=kopf, allow_redirects=False,
                     timeout=10, data={"aktion": "stilllegen", "betrieb": "mustergut"})
    assert antwort.status_code == 303
    umgebung["auftraege"].warte()
    antwort = s.post(f"{umgebung['url']}/betrieb", allow_redirects=False, timeout=10,
                     headers={**kopf, "Origin": "https://boese.example"},
                     data={"aktion": "einschalten", "betrieb": "mueller"})
    assert antwort.status_code == 403


def test_passwort_eines_betriebs_zuruecksetzen(umgebung, caplog):
    s = angemeldet(umgebung)
    url = umgebung["url"]
    for falsch in ({"konto": ""}, {"passwort": "kurz"}):
        antwort = s.post(f"{url}/betrieb", allow_redirects=False, timeout=10, data={
            "aktion": "passwort", "betrieb": "mustergut", "konto": "chef",
            "passwort": "neues-passwort-1", **falsch})
        assert "fehler=" in antwort.headers["location"]
    with caplog.at_level("INFO", logger="winetrack.verwaltung"):
        s.post(f"{url}/betrieb", timeout=10, data={
            "aktion": "passwort", "betrieb": "mustergut", "konto": "Anna Mustergut",
            "passwort": "neues-passwort-1"})
        umgebung["auftraege"].warte()
    assert umgebung["ersatz"].aufrufe == [("passwort", "mustergut", "Anna Mustergut",
                                           "neues-passwort-1")]
    seite = s.get(f"{url}/", timeout=10).text
    assert "Neues Passwort für Anna Mustergut gesetzt" in seite
    assert "neues-passwort-1" not in seite and "neues-passwort-1" not in caplog.text


def test_abgelehnte_anmeldungen_stehen_mit_grund_im_protokoll(umgebung, caplog):
    u = umgebung
    geheimnis, zaehler = richte_ein(u)
    code = einmalcode(geheimnis, zaehler)  # der Code vom Einrichten
    with caplog.at_level("INFO", logger="winetrack.verwaltung"):
        for daten in ({"name": "jemand", "passwort": "egal"},
                      {"name": "admin", "passwort": "falsch"},
                      {"name": "admin", "passwort": "ein-langes-passwort"},
                      {"name": "admin", "passwort": "ein-langes-passwort", "code": code}):
            antwort = requests.post(f"{u['url']}/anmelden", data=daten, timeout=10)
            assert antwort.status_code == 401
            assert "auf den nächsten Code der App warten" in antwort.text
    for grund in ("unbekannter Name", "falsches Passwort", "Code fehlt", "Code schon benutzt"):
        assert grund in caplog.text
    # weder Passwörter noch Codes im Protokoll
    assert "ein-langes-passwort" not in caplog.text and code not in caplog.text
    hinweis = requests.get(f"{u['url']}/anmelden?eingerichtet=1", timeout=10).text
    assert "gilt kein zweites Mal" in hinweis


def test_zugang_nennt_die_adresse_im_tailscale_netz(tmp_path, capsys):
    ordner = tmp_path / "mehrbetrieb"
    ordner.mkdir()
    (ordner / ".env").write_text("WINETRACK_BASISDOMAIN=wt.test.de\n")
    status = ("https://winetrack-hetzner.netz.ts.net:8443 (tailnet only)\n"
              "|-- / proxy http://127.0.0.1:18000\n")
    v = Verwaltung(ordner, laeufer=lambda b, **k: status if "serve" in b else "")
    assert main(["zugang", "admin"], v, Zugangsdatei(ordner / "z.json")) == 0
    assert ("https://winetrack-hetzner.netz.ts.net:8443 (nur im Tailscale-Netz)"
            in capsys.readouterr().out)

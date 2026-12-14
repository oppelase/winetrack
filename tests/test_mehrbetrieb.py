"""Mehrere Betriebe auf einem Server: das Verwaltungsprogramm, ohne Docker.

Docker-Aufrufe werden mitgeschrieben statt ausgeführt. Die Aufrufe "im Container" laufen
dagegen wirklich, gegen einen echten Testserver – so ist geprüft, dass Chef-Konto und
Sicherung über die Schnittstelle des Servers funktionieren.
"""

from __future__ import annotations

import os
import stat
import subprocess
import sys

import pytest
import requests

from mehrbetrieb.verwalten import (
    Fehler,
    Verwaltung,
    betriebs_env,
    caddy_eintrag,
    lies_env,
    main,
    mit_avv,
    mit_schlepper,
    pruefe_betrieb,
    pruefe_schlepper,
)
from testhilfen import ADMIN, SCHLUESSEL, starte_server, warte_auf_auswertung


class Docker:
    """Ersatz für Docker: merkt sich die Befehle, Aufrufe im Container gehen an ``url``."""

    def __init__(self, url: str | None = None) -> None:
        self.url, self.befehle = url, []

    def __call__(self, befehl, eingabe=None, umgebung=None) -> str:
        self.befehle.append((befehl, umgebung))
        if "exec" in befehl and "python" in befehl:
            if self.url is None:
                raise Fehler("Container läuft nicht")
            port = self.url.rsplit(":", 1)[1]
            return subprocess.run(
                [sys.executable, "-c", befehl[-1]], input=eingabe, capture_output=True,
                text=True, check=True,
                env={**os.environ, "WINETRACK_ADMIN_TOKEN": ADMIN, "WINETRACK_PORT": port},
            ).stdout
        return ""

    def kurz(self) -> list[str]:
        return [" ".join(b[2:6] if b[2] == "-p" else b[2:]) for b, _ in self.befehle
                if "python" not in b]


@pytest.fixture
def ordner(tmp_path):
    ziel = tmp_path / "mehrbetrieb"
    ziel.mkdir()
    (ziel / ".env").write_text("WINETRACK_BASISDOMAIN=wine-track.test.de\n")
    return ziel


@pytest.fixture
def server(tmp_path):
    sicherung = tmp_path / "sicherung"
    sicherung.mkdir()
    with starte_server(tmp_path / "daten", sicherung=sicherung) as url:
        yield url


def verwaltung(ordner, docker) -> Verwaltung:
    return Verwaltung(ordner, laeufer=docker, warte=lambda s: None)


# ------------------------------------------------------------ Bausteine

def test_namen_werden_geprueft():
    assert pruefe_betrieb("weingut-weber2") == "weingut-weber2"
    for schlecht in ("", "Mustergut", "müller", "-mustergut", "mustergut-", "1mustergut", "a.b", "a" * 31,
                     "www", "../etc", "mustergut;rm"):
        with pytest.raises(Fehler):
            pruefe_betrieb(schlecht)
    assert pruefe_schlepper("Schlepper_1") == "Schlepper_1"
    for schlecht in ("", "schlepper 1", "a:b", "a,b"):
        with pytest.raises(Fehler):
            pruefe_schlepper(schlecht)


def test_env_eines_betriebs_passt_zum_server():
    from winetrack_server.asgi import einstellungen_aus_umgebung

    text = betriebs_env("bio", {"schlepper1": "a" * 48, "schlepper2": "b" * 48}, "t" * 48)
    cfg = einstellungen_aus_umgebung(lies_env(text))
    assert cfg.betriebsart == "bio" and cfg.admin_token == "t" * 48
    assert cfg.geraete_schluessel == {"schlepper1": "a" * 48, "schlepper2": "b" * 48}
    # ohne Schlepper darf der Server trotzdem starten
    assert einstellungen_aus_umgebung(lies_env(betriebs_env("bio", {}, "t" * 48))
                                      ).geraete_schluessel == {}


def test_schlepper_ergaenzen_laesst_den_rest_in_ruhe():
    alt = "# Kommentar\nWINETRACK_ADMIN_TOKEN=geheim\nWINETRACK_GERAETE=schlepper1:aaa\nX=1\n"
    neu = mit_schlepper(alt, "schlepper2", "bbb")
    assert neu == ("# Kommentar\nWINETRACK_ADMIN_TOKEN=geheim\n"
                   "WINETRACK_GERAETE=schlepper1:aaa,schlepper2:bbb\nX=1\n")
    with pytest.raises(Fehler):
        mit_schlepper(neu, "schlepper1", "ccc")
    assert mit_schlepper("WINETRACK_GERAETE=\n", "s1", "k") == "WINETRACK_GERAETE=s1:k\n"
    assert mit_schlepper("A=1\n", "s1", "k") == "A=1\nWINETRACK_GERAETE=s1:k\n"


def test_caddy_eintrag():
    assert caddy_eintrag("mustergut", "wine-track.test.de") == (
        "mustergut.wine-track.test.de {\n\timport winetrack\n\treverse_proxy wt-mustergut:8080\n}\n")


# -------------------------------------------------------------- Anlegen

def test_betrieb_anlegen(ordner, server):
    docker = Docker(server)
    e = verwaltung(ordner, docker).anlegen("mustergut", ["schlepper1", "schlepper2"], "bio", "chef")
    assert e["adresse"] == "https://mustergut.wine-track.test.de"
    assert set(e["geraete"]) == {"schlepper1", "schlepper2"}
    assert len(set(e["geraete"].values())) == 2 and len(e["passwort"]) >= 12

    env = ordner / "betriebe" / "mustergut" / ".env"
    assert stat.S_IMODE(env.stat().st_mode) == 0o600
    werte = lies_env(env.read_text())
    assert werte["WINETRACK_BETRIEBSART"] == "bio" and len(werte["WINETRACK_ADMIN_TOKEN"]) == 48
    assert werte["WINETRACK_GERAETE"] == ",".join(f"{n}:{s}" for n, s in e["geraete"].items())
    assert (ordner / "eingang" / "mustergut.caddy").read_text().startswith(
        "mustergut.wine-track.test.de {")

    # erst Eingang, dann einmal bauen, das Image dem Betrieb geben, ihn starten, zuletzt
    # Caddy neu laden
    assert docker.kurz() == [
        "-f docker-compose.yml up -d",
        "--pull -t winetrack-server:neu ../server",
        "winetrack-server:neu winetrack-server:mustergut",
        "-p winetrack-mustergut -f betrieb.yml",
        "-f docker-compose.yml exec -T caddy caddy reload --config /etc/caddy/Caddyfile",
    ]
    befehl, umgebung = docker.befehle[3]
    assert befehl[-2:] == ["up", "-d"] and umgebung == {"BETRIEB": "mustergut"}
    # das Passwort steht in keiner Befehlszeile
    assert not any(e["passwort"] in " ".join(b) for b, _ in docker.befehle)

    # mit dem Start-Passwort kann sich der Chef wirklich anmelden
    antwort = requests.post(f"{server}/anmelden", timeout=10, allow_redirects=False,
                            data={"name": "chef", "passwort": e["passwort"]})
    assert antwort.status_code == 303


def test_anlegen_lehnt_ungueltiges_ab_bevor_etwas_startet(ordner):
    docker = Docker()
    v = verwaltung(ordner, docker)
    for name, schlepper, art in (("Mustergut", ["s1"], "bio"), ("mustergut", ["s 1"], "bio"),
                                 ("mustergut", ["s1", "s1"], "bio"), ("mustergut", ["s1"], "öko")):
        with pytest.raises(Fehler):
            v.anlegen(name, schlepper, art, "chef")
    assert docker.befehle == [] and v.betriebe() == []


def test_anlegen_ueberschreibt_keinen_vorhandenen_betrieb(ordner, server):
    v = verwaltung(ordner, Docker(server))
    v.anlegen("mustergut", ["schlepper1"], "bio", "chef")
    vorher = (ordner / "betriebe" / "mustergut" / ".env").read_text()
    with pytest.raises(Fehler, match="gibt es schon"):
        v.anlegen("mustergut", ["schlepper1"], "bio", "chef")
    assert (ordner / "betriebe" / "mustergut" / ".env").read_text() == vorher
    # auch ein Ordner mit Daten, aber ohne .env, wird nicht angefasst
    (ordner / "betriebe" / "mueller" / "data").mkdir(parents=True)
    with pytest.raises(Fehler, match="gibt es schon"):
        v.anlegen("mueller", ["schlepper1"], "bio", "chef")


def test_ohne_basisdomain_geht_nichts(ordner):
    (ordner / ".env").write_text("WINETRACK_BASISDOMAIN=wine-track.example.de\n")
    with pytest.raises(Fehler, match="WINETRACK_BASISDOMAIN"):
        verwaltung(ordner, Docker()).anlegen("mustergut", [], "bio", "chef")
    (ordner / ".env").unlink()
    with pytest.raises(Fehler, match="WINETRACK_BASISDOMAIN"):
        verwaltung(ordner, Docker()).anlegen("mustergut", [], "bio", "chef")


def test_server_antwortet_nicht(ordner):
    docker = Docker()  # kein Server dahinter
    with pytest.raises(Fehler, match="antwortet nicht"):
        verwaltung(ordner, docker).anlegen("mustergut", ["schlepper1"], "bio", "chef")
    # die Adresse wird erst freigeschaltet, wenn der Betrieb wirklich läuft
    assert not (ordner / "eingang" / "mustergut.caddy").exists()


# --------------------------------------------- Schlepper, Liste, Update

def test_weiteren_schlepper_anlegen(ordner, server):
    docker = Docker(server)
    v = verwaltung(ordner, docker)
    erster = v.anlegen("mustergut", ["schlepper1"], "bio", "chef")
    docker.befehle.clear()
    e = v.schlepper("mustergut", "schlepper2")
    geraete = lies_env((ordner / "betriebe" / "mustergut" / ".env").read_text())["WINETRACK_GERAETE"]
    assert geraete == (f"schlepper1:{erster['geraete']['schlepper1']},"
                       f"schlepper2:{e['geraete']['schlepper2']}")
    # erst sichern, dann Neustart, damit der Schlüssel gilt
    assert docker.kurz() == ["-p winetrack-mustergut -f betrieb.yml"]
    assert "exec" in docker.befehle[0][0] and docker.befehle[1][0][-2:] == ["up", "-d"]
    with pytest.raises(Fehler, match="gibt es in diesem Betrieb schon"):
        v.schlepper("mustergut", "schlepper2")
    with pytest.raises(Fehler, match="gibt es nicht"):
        v.schlepper("mueller", "schlepper1")


def test_liste_zeigt_zustand(ordner, server, capsys):
    docker = Docker(server)
    v = verwaltung(ordner, docker)
    assert main(["liste"], v) == 0 and "Noch kein Betrieb" in capsys.readouterr().out
    v.anlegen("mustergut", ["schlepper1"], "bio", "chef")
    zeile, = v.liste()
    assert zeile["laeuft"] and zeile["schlepper"] == ["schlepper1"]
    assert zeile["auswertung_offen"] == 0 and "version" in zeile
    docker.url = None  # Container steht
    assert v.liste()[0]["laeuft"] is False
    assert main(["liste"], v) == 1
    assert "ANTWORTET NICHT" in capsys.readouterr().out


def test_aktualisieren_sichert_zuerst(ordner, server, tmp_path):
    docker = Docker(server)
    v = verwaltung(ordner, docker)
    v.anlegen("mustergut", ["schlepper1"], "bio", "chef")
    docker.befehle.clear()
    ergebnis, = v.aktualisieren()
    assert ergebnis["ok"] and ergebnis["version"]
    # Die Sicherung gibt es wirklich. Je nach Uhrzeit hat der Server beim Start schon
    # selbst eine angelegt, deshalb nicht auf genau eine Datei prüfen.
    assert list((tmp_path / "sicherung").glob("winetrack_*.sqlite.gz"))
    # einmal bauen, dann sichern, Image übernehmen, neu starten
    assert docker.kurz() == ["--pull -t winetrack-server:neu ../server",
                             "winetrack-server:neu winetrack-server:mustergut",
                             "-p winetrack-mustergut -f betrieb.yml"]
    assert docker.befehle[0][0][:2] == ["docker", "build"] and "exec" in docker.befehle[1][0]
    assert [b for b, _ in docker.befehle if b[-2:] == ["up", "-d"]]
    with pytest.raises(Fehler, match="gibt es nicht"):
        v.aktualisieren("mueller")


def test_ohne_sicherung_kein_update(ordner, tmp_path):
    with starte_server(tmp_path / "daten") as url:  # Server ohne Sicherungsordner
        docker = Docker(url)
        v = verwaltung(ordner, docker)
        v.anlegen("mustergut", ["schlepper1"], "bio", "chef")
        docker.befehle.clear()
        ergebnis, = v.aktualisieren()
        assert not ergebnis["ok"] and "Sicherung fehlgeschlagen" in ergebnis["fehler"]
        # gebaut wird vorab; der Betrieb läuft aber ohne Sicherung nicht mit dem neuen Image
        assert docker.kurz() == ["--pull -t winetrack-server:neu ../server"]
        assert main(["aktualisieren"], v) == 1


def test_befehlszeile_zeigt_zugang_nur_einmal(ordner, server, capsys):
    v = verwaltung(ordner, Docker(server))
    assert main(["anlegen", "mustergut", "--betriebsart", "bio"], v) == 0
    aus = capsys.readouterr().out
    assert "https://mustergut.wine-track.test.de" in aus and "Start-Passwort" in aus
    assert 'api_schluessel = "' in aus and 'device = "schlepper1"' in aus
    assert main(["anlegen", "mustergut"], v) == 1
    assert "gibt es schon" in capsys.readouterr().err


def test_abgebrochenes_anlegen_laesst_sich_fortsetzen(ordner, server, capsys):
    """Beim ersten Versuch startet der Server nicht: derselbe Befehl richtet später fertig ein."""
    v = verwaltung(ordner, Docker())  # kein Server dahinter
    with pytest.raises(Fehler, match="antwortet nicht"):
        v.anlegen("mustergut", ["schlepper1", "schlepper2"], "bio", "chef")
    env = ordner / "betriebe" / "mustergut" / ".env"
    vorher = env.read_text()

    docker = Docker(server)
    e = verwaltung(ordner, docker).anlegen("mustergut", ["anders"], "konventionell", "chef")
    assert e["fortgesetzt"] and env.read_text() == vorher  # Schlüssel des ersten Versuchs
    assert set(e["geraete"]) == {"schlepper1", "schlepper2"}
    assert e["geraete"]["schlepper1"] in vorher and e["passwort"]
    assert (ordner / "eingang" / "mustergut.caddy").exists()
    assert requests.post(f"{server}/anmelden", timeout=10, allow_redirects=False,
                         data={"name": "chef", "passwort": e["passwort"]}).status_code == 303
    # jetzt ist der Betrieb fertig und wird nicht noch einmal angelegt
    with pytest.raises(Fehler, match="gibt es schon"):
        verwaltung(ordner, docker).anlegen("mustergut", ["schlepper1"], "bio", "chef")


def test_fortsetzen_wenn_das_chef_konto_schon_besteht(ordner, server, capsys):
    """Der erste Versuch scheiterte erst beim Freischalten der Adresse."""

    class CaddyKaputt(Docker):
        def __call__(self, befehl, eingabe=None, umgebung=None) -> str:
            if "reload" in befehl:
                raise Fehler("caddy reload … ist fehlgeschlagen")
            return super().__call__(befehl, eingabe, umgebung)

    with pytest.raises(Fehler, match="reload"):
        verwaltung(ordner, CaddyKaputt(server)).anlegen("mustergut", ["schlepper1"], "bio", "chef")
    # Caddy hat die Adresse abgelehnt: Die Datei ist wieder weg, sonst scheiterte jedes
    # weitere Neuladen daran
    assert not (ordner / "eingang" / "mustergut.caddy").exists()
    v = verwaltung(ordner, Docker(server))
    assert main(["anlegen", "mustergut"], v) == 0
    ausgabe = capsys.readouterr().out
    assert "fertig eingerichtet" in ausgabe and "Start-Passwort: (unbekannt)" in ausgabe
    assert "Zugangs-Token anmelden" in ausgabe


def test_schlepper_nur_nach_sicherung(ordner, tmp_path):
    with starte_server(tmp_path / "daten") as url:  # Server ohne Sicherungsordner
        docker = Docker(url)
        v = verwaltung(ordner, docker)
        v.anlegen("mustergut", ["schlepper1"], "bio", "chef")
        env = ordner / "betriebe" / "mustergut" / ".env"
        vorher = env.read_text()
        docker.befehle.clear()
        with pytest.raises(Fehler, match="Sicherung fehlgeschlagen"):
            v.schlepper("mustergut", "schlepper2")
        assert env.read_text() == vorher and docker.kurz() == []  # nichts geändert, kein Neustart


def test_jeder_betrieb_hat_sein_eigenes_image():
    from pathlib import Path
    text = (Path(__file__).parents[1] / "mehrbetrieb" / "betrieb.yml").read_text()
    assert "image: winetrack-server:${BETRIEB}" in text


# ------------------------------------------- Eingang über einen vorhandenen Caddy

def test_caddy_eintrag_fuer_fremden_caddy_ist_vollstaendig():
    text = caddy_eintrag("mustergut", "wt.test.de", "127.0.0.1:18080")
    assert "mustergut.wt.test.de {" in text and "reverse_proxy 127.0.0.1:18080" in text
    # ein fremder Caddy kennt den Baustein "winetrack" nicht: alles steht in der Datei
    assert "import" not in text and "max_size 60MB" in text and "-Server" in text
    assert text.count("{") == text.count("}")


def test_eingang_ueber_vorhandenen_caddy_container(ordner, server):
    (ordner / ".env").write_text("WINETRACK_BASISDOMAIN=wt.test.de\n"
                                 "WINETRACK_EINGANG=docker\nWINETRACK_CADDY_CONTAINER=pms-caddy\n")
    docker = Docker(server)
    e = verwaltung(ordner, docker).anlegen("mustergut", ["schlepper1"], "bio", "chef")
    assert e["adresse"] == "https://mustergut.wt.test.de"
    # kein eigener Caddy; der vorhandene kommt ins gemeinsame Netz und lädt neu
    assert [" ".join(b[1:]) for b, _ in docker.befehle if "python" not in b][:3] == [
        "network inspect winetrack-eingang",
        "inspect -f {{json .NetworkSettings.Networks}} pms-caddy",
        "network connect winetrack-eingang pms-caddy",
    ]
    assert docker.kurz()[3:] == ["--pull -t winetrack-server:neu ../server",
                                 "winetrack-server:neu winetrack-server:mustergut",
                                 "-p winetrack-mustergut -f betrieb.yml",
                                 "pms-caddy caddy reload --config /etc/caddy/Caddyfile"]
    eintrag = (ordner / "eingang" / "mustergut.caddy").read_text()
    assert "reverse_proxy wt-mustergut:8080" in eintrag and "import" not in eintrag


def test_eingang_ueber_caddy_auf_dem_server(ordner, server):
    (ordner / ".env").write_text("WINETRACK_BASISDOMAIN=wt.test.de\nWINETRACK_EINGANG=port\n"
                                 "WINETRACK_CADDY_NEULADEN=sudo systemctl reload caddy\n")
    docker = Docker(server)
    v = verwaltung(ordner, docker)
    v.anlegen("mustergut", ["schlepper1"], "bio", "chef")
    v.anlegen("weingut-weber", ["schlepper1"], "bio", "chef2")  # derselbe Testserver
    # jeder Betrieb hat seinen eigenen Port, nur auf dem Server selbst erreichbar
    assert "reverse_proxy 127.0.0.1:18080" in (ordner / "eingang" / "mustergut.caddy").read_text()
    assert "reverse_proxy 127.0.0.1:18081" in (
        ordner / "eingang" / "weingut-weber.caddy").read_text()
    start = next((b, u) for b, u in docker.befehle if b[-2:] == ["up", "-d"])
    assert start[0][:9] == ["docker", "compose", "-p", "winetrack-mustergut", "-f",
                            "betrieb.yml", "-f", "betrieb-port.yml", "up"]
    assert start[1] == {"BETRIEB": "mustergut", "WINETRACK_EINGANG_PORT": "18080"}
    assert ["sudo", "systemctl", "reload", "caddy"] in [b for b, _ in docker.befehle]
    # auch ein späterer Neustart (Update) behält den Port
    docker.befehle.clear()
    v.aktualisieren("mustergut")
    assert docker.befehle[-1][1]["WINETRACK_EINGANG_PORT"] == "18080"


def test_eingang_falsch_eingestellt(ordner):
    for zusatz, meldung in (("WINETRACK_EINGANG=nginx\n", "eigen, docker oder port"),
                            ("WINETRACK_EINGANG=docker\n", "WINETRACK_CADDY_CONTAINER"),
                            ("WINETRACK_EINGANG=port\n", "WINETRACK_CADDY_NEULADEN")):
        (ordner / ".env").write_text("WINETRACK_BASISDOMAIN=wt.test.de\n" + zusatz)
        docker = Docker()
        with pytest.raises(Fehler, match=meldung):
            verwaltung(ordner, docker).anlegen("mustergut", ["schlepper1"], "bio", "chef")
        assert docker.befehle == [] and not (ordner / "betriebe").exists()


# ------------------------------------------------------------- Demodaten

def test_testbetrieb_mit_demodaten(ordner, server, capsys):
    from mehrbetrieb.verwalten import betriebs_env, demodaten, schreibe_geheim

    # Der Testserver kennt nur die Schlüssel aus den Testhilfen: Der Betrieb wird mit
    # ihnen angelegt, als wäre ein erster Versuch abgebrochen.
    schreibe_geheim(ordner / "betriebe" / "mustergut" / ".env",
                    betriebs_env("bio", dict(SCHLUESSEL), "x" * 48))
    v = Verwaltung(ordner, laeufer=Docker(server), warte=lambda s: None, demo=demodaten)
    assert main(["anlegen", "mustergut", "--demo"], v) == 0
    assert "Demodaten sind eingespielt" in capsys.readouterr().out

    kopf = {"X-Admin-Token": ADMIN}
    schlaege = requests.get(f"{server}/api/v1/schlaege", headers=kopf, timeout=10).json()
    assert sorted(s["name"] for s in schlaege) == ["Am Berg", "Hinterm Wald", "Im Tal"]
    warte_auf_auswertung(server)
    einsaetze = requests.get(f"{server}/api/v1/einsaetze", headers=kopf, timeout=10).json()
    assert len(einsaetze) >= 3


def test_demodaten_ohne_schlepper_legen_ihn_in_der_oberflaeche_an(ordner, tmp_path):
    from mehrbetrieb.verwalten import demodaten

    # ein neuer Betrieb ohne Logger in der .env, wie ihn die Verwaltung im Browser anlegt
    with starte_server(tmp_path / "leer", geraete={}) as url:
        v = Verwaltung(ordner, laeufer=Docker(url), warte=lambda s: None, demo=demodaten)
        v.anlegen("mustergut", [], "bio", "chef", demo=True, passwort="start-passwort-1")
        seite = requests.get(f"{url}/schlepper", headers={"X-Admin-Token": ADMIN}, timeout=10)
        assert "schlepper1" in seite.text and "WINETRACK_GERAETE" not in seite.text
        warte_auf_auswertung(url)
        einsaetze = requests.get(f"{url}/api/v1/einsaetze", timeout=10,
                                 headers={"X-Admin-Token": ADMIN}).json()
        assert {e["device"] for e in einsaetze} == {"schlepper1"}
        # das vorgegebene Passwort gilt
        antwort = requests.post(f"{url}/anmelden", timeout=10, allow_redirects=False,
                                data={"name": "chef", "passwort": "start-passwort-1"})
        assert antwort.status_code == 303
    assert lies_env((ordner / "betriebe" / "mustergut" / ".env").read_text()
                    )["WINETRACK_GERAETE"] == ""


# ------------------------------------------------- Auftragsverarbeitung

def test_angaben_zur_auftragsverarbeitung_gehen_an_jeden_betrieb(ordner, server):
    avv = ("WINETRACK_AVV=ja\nWINETRACK_AVV_ANBIETER=Max Betreiber\n"
           "WINETRACK_AVV_ANSCHRIFT=Weg 1, 12345 Ort\nWINETRACK_AVV_EMAIL=a@example.org\n")
    (ordner / ".env").write_text("WINETRACK_BASISDOMAIN=wt.test.de\n" + avv)
    v = verwaltung(ordner, Docker(server))
    v.anlegen("mustergut", ["schlepper1"], "bio", "chef")
    env = ordner / "betriebe" / "mustergut" / ".env"
    werte = lies_env(env.read_text())
    assert werte["WINETRACK_AVV"] == "ja" and werte["WINETRACK_AVV_ANBIETER"] == "Max Betreiber"
    # die Einstellungen ergeben einen Server, der den Vertrag verlangt
    from winetrack_server.asgi import einstellungen_aus_umgebung
    assert einstellungen_aus_umgebung(werte).avv is not None

    # geänderte Angaben kommen beim Aktualisieren an, der Rest der .env bleibt
    (ordner / ".env").write_text("WINETRACK_BASISDOMAIN=wt.test.de\n"
                                 + avv.replace("Max Betreiber", "Erika Betreiberin"))
    vorher = lies_env(env.read_text())
    assert v.aktualisieren()[0]["ok"]
    nachher = lies_env(env.read_text())
    assert nachher["WINETRACK_AVV_ANBIETER"] == "Erika Betreiberin"
    assert {k: w for k, w in nachher.items() if not k.startswith("WINETRACK_AVV")} == {
        k: w for k, w in vorher.items() if not k.startswith("WINETRACK_AVV")}


def test_ohne_angaben_bleibt_die_env_unveraendert():
    text = "WINETRACK_ADMIN_TOKEN=x\nWINETRACK_AVV=ja\n"
    assert mit_avv(text, {"WINETRACK_BASISDOMAIN": "wt.test.de"}) == text
    assert mit_avv("A=1\n", {"WINETRACK_AVV": "ja"}) == "A=1\nWINETRACK_AVV=ja\n"


def test_bau_fehlgeschlagen_kein_betrieb_wird_angefasst(ordner, server):
    class BauKaputt(Docker):
        def __call__(self, befehl, eingabe=None, umgebung=None) -> str:
            if befehl[:2] == ["docker", "build"] and self.kaputt:
                self.befehle.append((befehl, umgebung))
                raise Fehler("docker build … ist fehlgeschlagen: kein Speicher")
            return super().__call__(befehl, eingabe, umgebung)

    docker = BauKaputt(server)
    docker.kaputt = False
    v = verwaltung(ordner, docker)
    v.anlegen("mustergut", ["schlepper1"], "bio", "chef")
    docker.kaputt = True
    docker.befehle.clear()
    ergebnis, = v.aktualisieren()
    assert not ergebnis["ok"] and "Bau fehlgeschlagen" in ergebnis["fehler"]
    assert docker.kurz() == ["--pull -t winetrack-server:neu ../server"]  # nichts gesichert, getaggt


# ------------------------------------------------- Stilllegen und löschen

def eingerichtet(ordner, name="mustergut"):
    """Ein fertig eingerichteter Betrieb, ohne den Umweg über anlegen()."""
    from mehrbetrieb.verwalten import schreibe_geheim

    schreibe_geheim(ordner / "betriebe" / name / ".env", betriebs_env("bio", {}, "x" * 48))
    (ordner / "betriebe" / name / "data").mkdir()
    (ordner / "eingang").mkdir(exist_ok=True)
    (ordner / "eingang" / f"{name}.caddy").write_text(caddy_eintrag(name, "wt.test.de"))
    sicherung = ordner / "sicherung" / name
    sicherung.mkdir(parents=True)
    (sicherung / "winetrack_2026-12-01_023000.sqlite.gz").write_bytes(b"alt")
    (sicherung / "winetrack_2026-12-02_023000.sqlite.gz").write_bytes(b"neu")


def test_stilllegen_und_wieder_einschalten(ordner, server):
    eingerichtet(ordner)
    docker = Docker(server)
    v = verwaltung(ordner, docker)
    e = v.stilllegen("mustergut")
    assert e["hinweis"] is None and e["sicherung"] == "winetrack_2026-12-02_023000.sqlite.gz"
    # Adresse abgeschaltet, Caddy neu geladen, Container aus; die Daten bleiben
    assert not (ordner / "eingang" / "mustergut.caddy").exists()
    assert (ordner / "eingang" / "mustergut.caddy.aus").exists()
    assert docker.kurz()[-2:] == [
        "-f docker-compose.yml exec -T caddy caddy reload --config /etc/caddy/Caddyfile",
        "-p winetrack-mustergut -f betrieb.yml"]
    assert docker.befehle[-1][0][-1] == "down"
    assert (ordner / "betriebe" / "mustergut" / "data").exists()
    assert v.stillgelegt("mustergut") is not None
    with pytest.raises(Fehler, match="schon stillgelegt"):
        v.stilllegen("mustergut")

    # stillgelegte Betriebe fragt die Liste nicht ab und das Update lässt sie aus
    docker.befehle.clear()
    zeile, = v.liste()
    assert zeile["stillgelegt"] is not None and not zeile["laeuft"]
    assert zeile["letzte_sicherung_datei"] == "winetrack_2026-12-02_023000.sqlite.gz"
    assert v.aktualisieren() == [] and docker.befehle == []

    e = v.einschalten("mustergut")
    assert e["adresse"] == "https://mustergut.wine-track.test.de"
    assert (ordner / "eingang" / "mustergut.caddy").exists()
    assert not (ordner / "eingang" / "mustergut.caddy.aus").exists()
    assert v.stillgelegt("mustergut") is None
    with pytest.raises(Fehler, match="nicht stillgelegt"):
        v.einschalten("mustergut")


def test_stilllegen_auch_wenn_der_betrieb_nicht_mehr_antwortet(ordner):
    eingerichtet(ordner)
    e = verwaltung(ordner, Docker()).stilllegen("mustergut")
    assert "Ohne letzte Sicherung" in e["hinweis"]
    assert verwaltung(ordner, Docker()).stillgelegt("mustergut") is not None


def test_loeschen_nur_stillgelegt_und_mit_namen(ordner, server):
    eingerichtet(ordner)
    eingerichtet(ordner, "mueller")
    docker = Docker(server)
    v = verwaltung(ordner, docker)
    with pytest.raises(Fehler, match="Zuerst stilllegen"):
        v.loeschen("mustergut", "mustergut")
    v.stilllegen("mustergut")
    for falsch in ("", "Mustergut", "mueller"):
        with pytest.raises(Fehler, match="genau den Namen"):
            v.loeschen("mustergut", falsch)
    assert (ordner / "betriebe" / "mustergut" / "data").exists()

    v.loeschen("mustergut", " mustergut ")
    assert v.betriebe() == ["mueller"]
    assert not (ordner / "betriebe" / "mustergut").exists()
    assert not (ordner / "sicherung" / "mustergut").exists()
    assert not (ordner / "eingang" / "mustergut.caddy.aus").exists()
    assert ["docker", "image", "rm", "winetrack-server:mustergut"] in [b for b, _ in docker.befehle]
    # der andere Betrieb bleibt, wie er ist
    assert (ordner / "eingang" / "mueller.caddy").exists()
    assert len(list((ordner / "sicherung" / "mueller").iterdir())) == 2


def test_loeschen_ueber_die_befehlszeile_fragt_nach(ordner, server, monkeypatch):
    eingerichtet(ordner)
    v = verwaltung(ordner, Docker(server))
    assert main(["stilllegen", "mustergut"], v) == 0
    monkeypatch.setattr("builtins.input", lambda text: "falsch")
    assert main(["loeschen", "mustergut"], v) == 1
    assert v.betriebe() == ["mustergut"]
    monkeypatch.setattr("builtins.input", lambda text: "mustergut")
    assert main(["loeschen", "mustergut"], v) == 0
    assert v.betriebe() == []


def test_verwaltung_ist_kein_betriebsname():
    with pytest.raises(Fehler):
        pruefe_betrieb("verwaltung")


def test_passwort_eines_kontos_neu_setzen(ordner, server):
    v = verwaltung(ordner, Docker(server))
    v.anlegen("mustergut", [], "bio", "Anna", passwort="start-passwort-1")
    docker = Docker(server)
    v = verwaltung(ordner, docker)
    v.passwort_setzen("mustergut", "anna", "neues-passwort-1")
    assert not any("neues-passwort-1" in " ".join(b) for b, _ in docker.befehle)
    antwort = requests.post(f"{server}/anmelden", timeout=10, allow_redirects=False,
                            data={"name": "Anna", "passwort": "neues-passwort-1"})
    assert antwort.status_code == 303
    with pytest.raises(Fehler, match="nicht gefunden"):
        v.passwort_setzen("mustergut", "Niemand", "neues-passwort-1")
    with pytest.raises(Fehler, match="mindestens"):
        v.passwort_setzen("mustergut", "Anna", "kurz")
    (ordner / "betriebe" / "mustergut" / "stillgelegt").write_text("1\n")
    with pytest.raises(Fehler, match="stillgelegt"):
        v.passwort_setzen("mustergut", "Anna", "neues-passwort-2")


def test_datum_in_der_verwaltung_deutsch():
    from mehrbetrieb.verwalten import datum_de

    assert datum_de("winetrack_2026-12-04_171026.sqlite.gz") == "04.12.2026 17:10"
    assert datum_de("2026-12-03T20:31:00") == "03.12.2026 20:31"
    assert datum_de("2026-12-03") == "03.12.2026"
    assert datum_de(None) == "" and datum_de("keine") == "keine"



def test_sicherungen_ohne_verknuepfungen(ordner):
    """Der Ordner ist im Container des Betriebs beschreibbar; eine Verknüpfung auf eine
    Datei des Servers darf die Verwaltung (als root) nicht ausliefern."""
    eingerichtet(ordner)
    geheim = ordner / "geheim.txt"
    geheim.write_text("nur für root")
    (ordner / "sicherung" / "mustergut" / "winetrack_2099-01-01_000000.sqlite.gz").symlink_to(geheim)
    namen = [p.name for p in verwaltung(ordner, Docker()).sicherungen("mustergut")]
    assert namen == ["winetrack_2026-12-02_023000.sqlite.gz",
                     "winetrack_2026-12-01_023000.sqlite.gz"]


def test_liste_uebernimmt_vom_betrieb_nur_den_zustand(ordner):
    eingerichtet(ordner)
    antwort = ('{"status": 200, "text": "{\\"version\\": \\"0.5.1\\", '
               '\\"auswertung_offen\\": 2, \\"betrieb\\": \\"fremd\\", '
               '\\"adresse\\": \\"https://boese.example\\"}"}')
    v = Verwaltung(ordner, laeufer=lambda b, **k: antwort if "python" in b else "",
                   warte=lambda s: None)
    zeile, = v.liste()
    assert zeile["laeuft"] and zeile["auswertung_offen"] == 2 and zeile["version"] == "0.5.1"
    assert zeile["betrieb"] == "mustergut"
    assert zeile["adresse"] == "https://mustergut.wine-track.test.de"


def test_adressdatei_ist_fuer_caddy_lesbar_auch_mit_strenger_umask(ordner, server):
    """Der Dienst der Verwaltung läuft mit umask 0077; Caddy (eigener Benutzer) muss die
    Adressdatei trotzdem lesen können, sonst bekommt der Betrieb kein Zertifikat."""
    alt = os.umask(0o077)
    try:
        verwaltung(ordner, Docker(server)).anlegen("mustergut", [], "bio", "chef",
                                                   passwort="start-passwort-1")
    finally:
        os.umask(alt)
    assert stat.S_IMODE((ordner / "eingang").stat().st_mode) == 0o755
    assert stat.S_IMODE((ordner / "eingang" / "mustergut.caddy").stat().st_mode) == 0o644
    # die .env mit den Schlüsseln bleibt nur für den Besitzer lesbar
    assert stat.S_IMODE((ordner / "betriebe" / "mustergut" / ".env").stat().st_mode) == 0o600


def test_jeder_betrieb_hat_grenzen_fuer_speicher_und_prozessor():
    """Ohne Grenzen könnte ein Betrieb den gemeinsamen Server für alle lahmlegen."""
    from pathlib import Path

    text = (Path(__file__).resolve().parents[1] / "mehrbetrieb" / "betrieb.yml").read_text()
    for zeile in ("mem_limit: ${WINETRACK_SPEICHER:-512m}",
                  "memswap_limit: ${WINETRACK_SPEICHER_MIT_AUSLAGERUNG:-768m}",
                  "cpus: ${WINETRACK_CPUS:-0.75}", "pids_limit: 256"):
        assert zeile in text, zeile

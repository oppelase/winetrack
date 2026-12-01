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
    mit_schlepper,
    pruefe_betrieb,
    pruefe_schlepper,
)
from testhilfen import ADMIN, starte_server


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

    # erst Eingang, dann der Betrieb im eigenen Projekt, zuletzt Caddy neu laden
    assert docker.kurz() == [
        "-f docker-compose.yml up -d",
        "-p winetrack-mustergut -f betrieb.yml",
        "-f docker-compose.yml exec -T caddy caddy reload --config /etc/caddy/Caddyfile",
    ]
    befehl, umgebung = docker.befehle[1]
    assert befehl[-3:] == ["up", "-d", "--build"] and umgebung == {"BETRIEB": "mustergut"}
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
    assert docker.kurz() == ["-p winetrack-mustergut -f betrieb.yml"]
    assert docker.befehle[1][0][-3:] == ["up", "-d", "--build"]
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
        assert docker.kurz() == []  # kein Neubau ohne Sicherung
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
    (ordner / "eingang" / "mustergut.caddy").unlink()  # die Adresse war noch nicht freigeschaltet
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

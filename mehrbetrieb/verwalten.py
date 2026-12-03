#!/usr/bin/env python3
"""Mehrere Betriebe auf einem Server verwalten: anlegen, Schlepper ergänzen, aktualisieren.

Jeder Betrieb bekommt ein eigenes Wine-Track mit eigener Datenbank und eigener Adresse
(<name>.<Basisdomain>). Kommt ohne zusätzliche Pakete aus. Aufruf im Ordner mehrbetrieb:

    python3 verwalten.py anlegen mustergut --schlepper schlepper1 [--demo]
    python3 verwalten.py schlepper mustergut schlepper2
    python3 verwalten.py liste
    python3 verwalten.py aktualisieren            (vorher: git pull)

Den Eingang (HTTPS, Adressen) übernimmt ein Caddy. WINETRACK_EINGANG in .env legt fest,
welcher: "eigen" startet den Caddy aus docker-compose.yml, "docker" nutzt einen schon
laufenden Caddy-Container, "port" einen Caddy, der direkt auf dem Server läuft.

Gelöscht wird hier nichts: Pflanzenschutz-Aufzeichnungen sind aufzubewahren. Einen
Betrieb entfernt man bewusst von Hand (README, "Mehrere Betriebe").
"""

from __future__ import annotations

import argparse
import base64
import json
import os
import re
import secrets
import shlex
import subprocess
import sys
import time
from collections.abc import Callable
from pathlib import Path

ORDNER = Path(__file__).resolve().parent
_BETRIEB = re.compile(r"[a-z](?:[a-z0-9-]{0,28}[a-z0-9])?")
_SCHLEPPER = re.compile(r"[A-Za-z0-9_-]{1,40}")
_DOMAIN = re.compile(r"(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,}")
_GESPERRT = {"www", "mail", "admin", "api", "eingang"}
_EINGAENGE = ("eigen", "docker", "port")
_NETZ = "winetrack-eingang"
_ERSTER_PORT = 18080

# Läuft im Container des Betriebs; das Zugangs-Token kommt dort aus der Umgebung und
# erscheint so in keiner Befehlszeile. Eingabe und Ausgabe sind JSON.
_IM_CONTAINER = r'''
import base64, json, os, sys, urllib.error, urllib.parse, urllib.request
auftrag = json.load(sys.stdin)
daten = auftrag.get("daten")
kopf = {"X-Admin-Token": os.environ["WINETRACK_ADMIN_TOKEN"], **auftrag.get("kopf", {})}
if auftrag.get("roh") is not None:
    inhalt = base64.b64decode(auftrag["roh"])
else:
    inhalt = urllib.parse.urlencode(daten).encode() if daten is not None else None
anfrage = urllib.request.Request(
    "http://127.0.0.1:" + os.environ.get("WINETRACK_PORT", "8080") + auftrag["pfad"],
    method=auftrag.get("methode", "GET"), data=inhalt, headers=kopf)
class Bleiben(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *a, **k):
        return None
try:
    antwort = urllib.request.build_opener(Bleiben).open(anfrage, timeout=auftrag.get("frist", 10))
    status, text = antwort.status, antwort.read().decode()
except urllib.error.HTTPError as exc:
    status, text = exc.code, exc.read().decode()
print(json.dumps({"status": status, "text": text[:4000]}))
'''


class Fehler(Exception):
    """Abbruch mit einer Meldung für den Anwender."""


Laeufer = Callable[..., str]


def laufe(befehl: list[str], eingabe: str | None = None, umgebung: dict | None = None) -> str:
    """Führt einen Befehl aus und liefert seine Ausgabe; bricht mit dessen Meldung ab."""
    ergebnis = subprocess.run(befehl, input=eingabe, capture_output=True, text=True,
                              cwd=ORDNER, env={**os.environ, **(umgebung or {})}, check=False)
    if ergebnis.returncode != 0:
        raise Fehler(f"{' '.join(befehl[:4])} … ist fehlgeschlagen:\n{ergebnis.stderr.strip()}")
    return ergebnis.stdout


# ---------------------------------------------------------------- Bausteine

def pruefe_betrieb(name: str) -> str:
    if not _BETRIEB.fullmatch(name) or name in _GESPERRT:
        raise Fehler("Der Name des Betriebs wird Teil der Adresse: 1 bis 30 Zeichen aus "
                     "Kleinbuchstaben, Ziffern und Bindestrich, am Anfang ein Buchstabe "
                     "(z. B. mustergut oder weingut-weber).")
    return name


def pruefe_schlepper(name: str) -> str:
    if not _SCHLEPPER.fullmatch(name):
        raise Fehler("Schleppernamen bestehen aus Buchstaben, Ziffern, - und _ "
                     "(z. B. schlepper1).")
    return name


def lies_env(text: str) -> dict[str, str]:
    werte = {}
    for zeile in text.splitlines():
        zeile = zeile.strip()
        if zeile and not zeile.startswith("#") and "=" in zeile:
            name, _, wert = zeile.partition("=")
            werte[name.strip()] = wert.strip()
    return werte


def betriebs_env(betriebsart: str, geraete: dict[str, str], token: str) -> str:
    return "\n".join([
        "# Von verwalten.py angelegt. Nicht weitergeben: enthält Zugangs-Token und Schlüssel.",
        f"WINETRACK_ADMIN_TOKEN={token}",
        "WINETRACK_GERAETE=" + ",".join(f"{n}:{s}" for n, s in geraete.items()),
        "WINETRACK_ZEITZONE=Europe/Berlin",
        f"WINETRACK_BETRIEBSART={betriebsart}",
        "WINETRACK_KUPFER_MAX_KG_HA=3",
        "WINETRACK_SICHERUNG_UHRZEIT=02:30",
        "WINETRACK_SICHERUNG_TAGE=30",
        "WINETRACK_SICHERUNG_MONATE=36",
        "",
    ])


def mit_schlepper(env_text: str, schlepper: str, schluessel: str) -> str:
    """Ergänzt einen Logger in WINETRACK_GERAETE; alles andere bleibt, wie es ist."""
    zeilen, gefunden = [], False
    for zeile in env_text.splitlines():
        if zeile.startswith("WINETRACK_GERAETE="):
            gefunden = True
            vorhandene = [t for t in zeile.partition("=")[2].split(",") if t.strip()]
            if any(t.partition(":")[0].strip() == schlepper for t in vorhandene):
                raise Fehler(f"Den Schlepper {schlepper} gibt es in diesem Betrieb schon.")
            zeile = "WINETRACK_GERAETE=" + ",".join([*vorhandene, f"{schlepper}:{schluessel}"])
        zeilen.append(zeile)
    if not gefunden:
        zeilen.append(f"WINETRACK_GERAETE={schlepper}:{schluessel}")
    return "\n".join(zeilen) + "\n"


_AVV_SCHLUESSEL = ("WINETRACK_AVV", "WINETRACK_AVV_ANBIETER", "WINETRACK_AVV_ANSCHRIFT",
                   "WINETRACK_AVV_EMAIL", "WINETRACK_AVV_UNTERAUFTRAEGE")


def mit_avv(env_text: str, einstellungen: dict[str, str]) -> str:
    """Übernimmt die Angaben zum Vertrag zur Auftragsverarbeitung in die .env eines Betriebs.

    Steht in der .env des Servers nichts dazu, bleibt die des Betriebs, wie sie ist.
    """
    werte = {k: einstellungen[k] for k in _AVV_SCHLUESSEL if einstellungen.get(k)}
    if not werte:
        return env_text
    zeilen = [z for z in env_text.splitlines()
              if z.partition("=")[0].strip() not in _AVV_SCHLUESSEL]
    return "\n".join([*zeilen, *(f"{k}={v}" for k, v in werte.items())]) + "\n"


def caddy_eintrag(betrieb: str, basisdomain: str, ziel: str | None = None) -> str:
    """Adresse eines Betriebs für Caddy.

    Ohne ``ziel`` für den eigenen Eingang, der den Baustein ``winetrack`` aus dem
    Caddyfile kennt. Mit ``ziel`` für einen fremden Caddy: dann steht alles in der Datei.
    """
    if ziel is None:
        return (f"{betrieb}.{basisdomain} {{\n"
                "\timport winetrack\n"
                f"\treverse_proxy wt-{betrieb}:8080\n"
                "}\n")
    return (f"# Wine-Track, Betrieb {betrieb}. Angelegt von mehrbetrieb/verwalten.py.\n"
            f"{betrieb}.{basisdomain} {{\n"
            "\tencode zstd gzip\n"
            "\trequest_body {\n\t\tmax_size 60MB\n\t}\n"
            "\theader {\n"
            '\t\tStrict-Transport-Security "max-age=31536000"\n'
            '\t\tX-Content-Type-Options "nosniff"\n'
            '\t\tX-Frame-Options "DENY"\n'
            '\t\tReferrer-Policy "same-origin"\n'
            "\t\t-Server\n"
            "\t}\n"
            f"\treverse_proxy {ziel}\n"
            "}\n")


def mehrteilig(felder: dict[str, str], datei: tuple[str, str, bytes]) -> tuple[str, bytes]:
    """Formular mit einer Datei (multipart/form-data); liefert Content-Type und Inhalt."""
    grenze = "wt" + secrets.token_hex(12)
    teile = [f'--{grenze}\r\nContent-Disposition: form-data; name="{n}"\r\n\r\n{w}\r\n'.encode()
             for n, w in felder.items()]
    feld, name, inhalt = datei
    teile.append(f'--{grenze}\r\nContent-Disposition: form-data; name="{feld}"; '
                 f'filename="{name}"\r\nContent-Type: application/zip\r\n\r\n'.encode()
                 + inhalt + b"\r\n")
    return f"multipart/form-data; boundary={grenze}", b"".join(teile) + f"--{grenze}--\r\n".encode()


def demodaten() -> tuple[bytes, bytes]:
    """Drei Testschläge und ein Arbeitstag von gestern, aus tools/demo_daten.py."""
    wurzel = ORDNER.parent
    laufe([sys.executable, str(wurzel / "tools" / "demo_daten.py")])
    return ((wurzel / "demo" / "schlaege.zip").read_bytes(),
            (wurzel / "demo" / "fahrt.jsonl").read_bytes())


def schreibe_geheim(pfad: Path, text: str) -> None:
    """Legt die Datei so an, dass nur der Besitzer sie lesen kann."""
    pfad.parent.mkdir(parents=True, exist_ok=True)
    with os.fdopen(os.open(pfad, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w") as f:
        f.write(text)
    pfad.chmod(0o600)


# ---------------------------------------------------------------- Verwaltung

class Verwaltung:
    def __init__(self, ordner: Path = ORDNER, laeufer: Laeufer = laufe,
                 warte: Callable[[float], None] = time.sleep,
                 demo: Callable[[], tuple[bytes, bytes]] = demodaten) -> None:
        self.ordner, self._laufe, self._warte, self._demodaten = ordner, laeufer, warte, demo

    # Einstellungen und Pfade

    def basisdomain(self) -> str:
        datei = self.ordner / ".env"
        domain = lies_env(datei.read_text()).get("WINETRACK_BASISDOMAIN", "") if (
            datei.exists()) else ""
        if not _DOMAIN.fullmatch(domain) or domain.endswith("example.de"):
            raise Fehler("Bitte zuerst .env.example nach .env kopieren (im Ordner mehrbetrieb) "
                         "und WINETRACK_BASISDOMAIN eintragen.")
        return domain

    def _einstellungen(self) -> dict[str, str]:
        datei = self.ordner / ".env"
        return lies_env(datei.read_text()) if datei.exists() else {}

    def eingang(self) -> str:
        """Welcher Caddy die Adressen bedient (WINETRACK_EINGANG), mit Prüfung der Angaben."""
        werte = self._einstellungen()
        art = werte.get("WINETRACK_EINGANG", "eigen") or "eigen"
        if art not in _EINGAENGE:
            raise Fehler("WINETRACK_EINGANG in .env ist eigen, docker oder port.")
        if art == "docker" and not werte.get("WINETRACK_CADDY_CONTAINER"):
            raise Fehler("Für WINETRACK_EINGANG=docker bitte WINETRACK_CADDY_CONTAINER in .env "
                         "eintragen (Name des laufenden Caddy-Containers).")
        if art == "port" and not werte.get("WINETRACK_CADDY_NEULADEN"):
            raise Fehler("Für WINETRACK_EINGANG=port bitte WINETRACK_CADDY_NEULADEN in .env "
                         "eintragen (z. B. systemctl reload caddy).")
        return art

    def betriebe(self) -> list[str]:
        basis = self.ordner / "betriebe"
        return sorted(p.name for p in basis.iterdir() if (p / ".env").exists()) if (
            basis.exists()) else []

    def _env(self, betrieb: str) -> Path:
        return self.ordner / "betriebe" / betrieb / ".env"

    def _vorhanden(self, betrieb: str) -> str:
        if pruefe_betrieb(betrieb) not in self.betriebe():
            raise Fehler(f"Den Betrieb {betrieb} gibt es nicht. Vorhanden: "
                         f"{', '.join(self.betriebe()) or 'noch keiner'}.")
        return betrieb

    def _port(self, betrieb: str) -> int | None:
        """Der Port eines Betriebs auf dem Server, falls er einen hat (Eingang "port")."""
        wert = lies_env(self._env(betrieb).read_text()).get("WINETRACK_EINGANG_PORT", "")
        return int(wert) if wert.isdigit() else None

    def _naechster_port(self) -> int:
        belegt = {p for b in self.betriebe() if (p := self._port(b)) is not None}
        port = _ERSTER_PORT
        while port in belegt:
            port += 1
        return port

    # Docker

    def _compose(self, betrieb: str, *argumente: str, eingabe: str | None = None) -> str:
        dateien = ["-f", "betrieb.yml"]
        umgebung = {"BETRIEB": betrieb}
        port = self._port(betrieb) if self._env(betrieb).exists() else None
        if port is not None:
            dateien += ["-f", "betrieb-port.yml"]
            umgebung["WINETRACK_EINGANG_PORT"] = str(port)
        return self._laufe(
            ["docker", "compose", "-p", f"winetrack-{betrieb}", *dateien, *argumente],
            eingabe=eingabe, umgebung=umgebung)

    def _netz(self) -> None:
        """Das gemeinsame Netz der Betriebe; beim eigenen Eingang legt Compose es an."""
        try:
            self._laufe(["docker", "network", "inspect", _NETZ])
        except Fehler:
            self._laufe(["docker", "network", "create", _NETZ])

    def _bereite_eingang_vor(self, art: str) -> None:
        if art == "eigen":
            self._eingang("up", "-d")  # legt beim ersten Mal auch das gemeinsame Netz an
            return
        self._netz()
        if art == "docker":
            container = self._einstellungen()["WINETRACK_CADDY_CONTAINER"]
            netze = self._laufe(["docker", "inspect", "-f",
                                 "{{json .NetworkSettings.Networks}}", container])
            if f'"{_NETZ}"' not in netze:
                self._laufe(["docker", "network", "connect", _NETZ, container])

    def _caddy_neu_laden(self, art: str) -> None:
        werte = self._einstellungen()
        if art == "eigen":
            self._eingang("exec", "-T", "caddy", "caddy", "reload", "--config",
                          "/etc/caddy/Caddyfile")
        elif art == "docker":
            self._laufe(["docker", "exec", werte["WINETRACK_CADDY_CONTAINER"], "caddy",
                         "reload", "--config",
                         werte.get("WINETRACK_CADDY_KONFIG") or "/etc/caddy/Caddyfile"])
        else:
            self._laufe(shlex.split(werte["WINETRACK_CADDY_NEULADEN"]))

    def _baue_image(self) -> None:
        """Baut das Image einmal für alle Betriebe (der Bau braucht den meisten Speicher)."""
        self._laufe(["docker", "build", "-t", "winetrack-server:neu", "../server"])

    def _uebernimm_image(self, betrieb: str) -> None:
        """Jeder Betrieb behält sein eigenes Image: Ein Update ändert nicht, womit ein
        anderer Betrieb beim nächsten Neustart läuft."""
        self._laufe(["docker", "tag", "winetrack-server:neu", f"winetrack-server:{betrieb}"])

    def _eingang(self, *argumente: str) -> str:
        return self._laufe(["docker", "compose", "-f", "docker-compose.yml", *argumente])

    def _frage(self, betrieb: str, pfad: str, methode: str = "GET",
               daten: dict | None = None, frist: int = 10, roh: bytes | None = None,
               kopf: dict[str, str] | None = None) -> dict:
        """Ruft den Server des Betriebs von innen auf, angemeldet mit seinem Token."""
        auftrag = {"pfad": pfad, "methode": methode, "daten": daten, "frist": frist,
                   "roh": base64.b64encode(roh).decode() if roh is not None else None,
                   "kopf": kopf or {}}
        ausgabe = self._compose(betrieb, "exec", "-T", "winetrack", "python", "-c",
                                _IM_CONTAINER, eingabe=json.dumps(auftrag))
        return json.loads(ausgabe.strip().splitlines()[-1])

    def _warte_bis_bereit(self, betrieb: str, versuche: int = 30) -> str:
        """Wartet, bis der Server antwortet, und liefert seine Version."""
        for _ in range(versuche):
            try:
                antwort = self._frage(betrieb, "/health")
                if antwort["status"] == 200:
                    return str(json.loads(antwort["text"])["version"])
            except (Fehler, ValueError, KeyError, IndexError):
                pass
            self._warte(2)
        raise Fehler(f"Der Server von {betrieb} antwortet nicht. Nachsehen mit:\n"
                     f"  BETRIEB={betrieb} docker compose -p winetrack-{betrieb} "
                     "-f betrieb.yml logs --tail 50")

    # Befehle

    def _eingerichtet(self, betrieb: str) -> bool:
        """Fertig ist ein Betrieb, wenn seine Adresse am Eingang freigeschaltet ist."""
        return (self.ordner / "eingang" / f"{betrieb}.caddy").exists()

    def _sichere(self, betrieb: str) -> None:
        sicherung = self._frage(betrieb, "/sicherung", "POST", {}, frist=300)
        if sicherung["status"] != 303:
            raise Fehler(f"Sicherung fehlgeschlagen (Antwort {sicherung['status']}: "
                         f"{sicherung['text'][:200]})")

    def _lade_demo(self, betrieb: str, geraete: dict[str, str]) -> None:
        """Testschläge und einen Arbeitstag einspielen, damit man ohne Logger etwas sieht."""
        if not geraete:
            raise Fehler("Für Demodaten braucht der Betrieb mindestens einen Schlepper.")
        schlaege, fahrt = self._demodaten()
        jahr = time.gmtime(time.time() - 86400).tm_year  # die Demofahrt ist von gestern
        typ, inhalt = mehrteilig({"antragsjahr": str(jahr)}, ("datei", "schlaege.zip", schlaege))
        antwort = self._frage(betrieb, "/api/v1/schlaege/import", "POST", roh=inhalt,
                              kopf={"Content-Type": typ}, frist=120)
        if antwort["status"] != 200:
            raise Fehler(f"Demoflächen ließen sich nicht einspielen (Antwort {antwort['status']}: "
                         f"{antwort['text'][:200]})")
        name, schluessel = next(iter(geraete.items()))
        antwort = self._frage(betrieb, "/api/v1/logs", "POST", roh=fahrt, frist=120, kopf={
            "Content-Type": "application/octet-stream", "X-Device": name, "X-Api-Key": schluessel})
        if antwort["status"] != 200:
            raise Fehler(f"Die Demofahrt ließ sich nicht einspielen (Antwort {antwort['status']}: "
                         f"{antwort['text'][:200]})")

    def anlegen(self, betrieb: str, schlepper: list[str], betriebsart: str, chef: str,
                demo: bool = False) -> dict:
        """Richtet einen Betrieb ein und startet ihn.

        Bricht das Einrichten ab (kein Netz beim Bauen, Server startet nicht), kann man
        denselben Befehl einfach noch einmal geben: Ein angefangener Betrieb wird mit
        seinen schon angelegten Schlüsseln fertig eingerichtet, nichts wird überschrieben.
        """
        domain = self.basisdomain()
        art = self.eingang()
        pruefe_betrieb(betrieb)
        angefangen = self._env(betrieb).exists() and not self._eingerichtet(betrieb)
        if not angefangen and (betrieb in self.betriebe()
                               or (self.ordner / "betriebe" / betrieb).exists()):
            raise Fehler(f"Den Betrieb {betrieb} gibt es schon.")
        if angefangen:
            # Schlüssel und Betriebsart stehen schon in der .env des ersten Versuchs
            geraete = dict(t.split(":", 1) for t in lies_env(self._env(betrieb).read_text()).get(
                "WINETRACK_GERAETE", "").split(",") if ":" in t)
        else:
            if betriebsart not in ("bio", "konventionell"):
                raise Fehler("Die Betriebsart ist bio oder konventionell.")
            if len(set(schlepper)) != len(schlepper):
                raise Fehler("Jeder Schlepper braucht einen eigenen Namen.")
            geraete = {pruefe_schlepper(s): secrets.token_hex(24) for s in schlepper}
            text = mit_avv(betriebs_env(betriebsart, geraete, secrets.token_hex(24)),
                           self._einstellungen())
            if art == "port":
                text += f"WINETRACK_EINGANG_PORT={self._naechster_port()}\n"
            schreibe_geheim(self._env(betrieb), text)
        passwort: str | None = secrets.token_urlsafe(12)
        (self.ordner / "eingang").mkdir(exist_ok=True)

        self._bereite_eingang_vor(art)
        self._baue_image()
        self._uebernimm_image(betrieb)
        self._compose(betrieb, "up", "-d")
        version = self._warte_bis_bereit(betrieb)
        antwort = self._frage(betrieb, "/benutzer", "POST", {
            "aktion": "anlegen", "name": chef, "rolle": "chef", "passwort": passwort})
        if angefangen and antwort["status"] == 400 and "gibt es schon" in antwort["text"]:
            passwort = None  # das Konto stammt vom ersten Versuch, sein Passwort kennt niemand
        elif antwort["status"] != 303:
            raise Fehler(f"Das Chef-Konto {chef} ließ sich nicht anlegen (Antwort "
                         f"{antwort['status']}). Der Betrieb läuft; das Konto bitte in der "
                         "Oberfläche mit dem Zugangs-Token anlegen.")
        if demo:
            self._lade_demo(betrieb, geraete)
        port = self._port(betrieb)
        ziel = (None if art == "eigen" else
                f"127.0.0.1:{port}" if art == "port" and port is not None else f"wt-{betrieb}:8080")
        eintrag = self.ordner / "eingang" / f"{betrieb}.caddy"
        eintrag.write_text(caddy_eintrag(betrieb, domain, ziel))
        try:
            self._caddy_neu_laden(art)
        except Fehler:
            # Caddy lehnt die neue Konfiguration ab und läuft mit der alten weiter. Die
            # Datei kommt wieder weg, damit das nächste Neuladen nicht daran scheitert;
            # derselbe Befehl setzt das Anlegen später fort.
            eintrag.unlink()
            raise
        return {"betrieb": betrieb, "adresse": f"https://{betrieb}.{domain}", "version": version,
                "chef": chef, "passwort": passwort, "geraete": geraete,
                "fortgesetzt": angefangen, "demo": demo}

    def schlepper(self, betrieb: str, name: str) -> dict:
        self._vorhanden(betrieb)
        schluessel = secrets.token_hex(24)
        datei = self._env(betrieb)
        neu = mit_schlepper(datei.read_text(), pruefe_schlepper(name), schluessel)
        # Der Neustart kann einen neueren Programmstand mitbringen: vorher sichern, wie
        # beim Aktualisieren. Ohne Sicherung bleibt alles, wie es ist.
        self._sichere(betrieb)
        schreibe_geheim(datei, neu)
        # Neustart, damit der neue Schlüssel gilt; die Logger puffern solange
        self._compose(betrieb, "up", "-d")
        self._warte_bis_bereit(betrieb)
        return {"betrieb": betrieb, "adresse": f"https://{betrieb}.{self.basisdomain()}",
                "geraete": {name: schluessel}}

    def liste(self) -> list[dict]:
        zeilen = []
        for betrieb in self.betriebe():
            zeile: dict = {"betrieb": betrieb, "laeuft": False}
            zeile["schlepper"] = [
                t.partition(":")[0] for t in lies_env(self._env(betrieb).read_text()).get(
                    "WINETRACK_GERAETE", "").split(",") if t.strip()]
            try:
                antwort = self._frage(betrieb, "/api/v1/status")
                zeile["version"] = json.loads(self._frage(betrieb, "/health")["text"])["version"]
                zeile.update(json.loads(antwort["text"]), laeuft=antwort["status"] == 200)
            except (Fehler, ValueError, KeyError, IndexError):
                pass
            zeilen.append(zeile)
        return zeilen

    def aktualisieren(self, nur: str | None = None) -> list[dict]:
        """Sichert jeden Betrieb und spielt dann den aktuellen Programmstand ein.

        Schlägt die Sicherung fehl, bleibt dieser Betrieb auf dem alten Stand.
        """
        ergebnis = []
        betriebe = [self._vorhanden(nur)] if nur else self.betriebe()
        try:
            if betriebe:
                self._baue_image()
        except Fehler as exc:
            return [{"betrieb": b, "ok": False, "fehler": f"Bau fehlgeschlagen: {exc}"}
                    for b in betriebe]
        for betrieb in betriebe:
            try:
                self._sichere(betrieb)
                # geänderte Angaben zur Auftragsverarbeitung gelten nach dem Neustart
                datei = self._env(betrieb)
                neu = mit_avv(datei.read_text(), self._einstellungen())
                if neu != datei.read_text():
                    schreibe_geheim(datei, neu)
                self._uebernimm_image(betrieb)
                self._compose(betrieb, "up", "-d")
                ergebnis.append({"betrieb": betrieb, "ok": True,
                                 "version": self._warte_bis_bereit(betrieb)})
            except Fehler as exc:
                ergebnis.append({"betrieb": betrieb, "ok": False, "fehler": str(exc)})
        return ergebnis


# ------------------------------------------------------------- Befehlszeile

def _zeige_zugang(e: dict) -> None:
    if e.get("fortgesetzt"):
        print(f"\nDer angefangene Betrieb {e['betrieb']} wurde fertig eingerichtet, mit den "
              "Schlüsseln\ndes ersten Versuchs.")
    print(f"\nBetrieb {e['betrieb']} läuft (Version {e['version']}).\n")
    print(f"  Adresse:        {e['adresse']}")
    print(f"  Chef-Konto:     {e['chef']}")
    if e["passwort"] is None:
        print("  Start-Passwort: (unbekannt)")
        print(f"\nDas Konto {e['chef']} stammt vom ersten Versuch; sein Start-Passwort wurde "
              "damals nicht\nangezeigt. Neues Passwort setzen: in der Oberfläche ohne "
              "Benutzernamen mit dem\nZugangs-Token anmelden (WINETRACK_ADMIN_TOKEN in "
              f"betriebe/{e['betrieb']}/.env), dann unter \"Benutzer\".")
    else:
        print(f"  Start-Passwort: {e['passwort']}")
        print("\nDas Start-Passwort wird nur jetzt angezeigt. Der Betrieb ändert es nach der "
              "ersten\nAnmeldung unter \"Mein Konto\" und legt weitere Konten unter "
              "\"Benutzer\" an.")
    if e.get("demo"):
        print("\nDemodaten sind eingespielt: drei Schläge und ein Arbeitstag von gestern. Die "
              "Auswertung\nläuft im Hintergrund und ist nach kurzer Zeit in der Oberfläche zu "
              "sehen.")
    _zeige_geraete(e)


def _zeige_geraete(e: dict) -> None:
    for name, schluessel in e["geraete"].items():
        print(f"\nLogger {name} – in /etc/winetrack/logger.toml eintragen:")
        print(f'  device = "{name}"')
        print(f'  server_url = "{e["adresse"]}"')
        print(f'  api_schluessel = "{schluessel}"')
    if e["geraete"]:
        print("\nAuch die Schlüssel werden nur jetzt angezeigt (sie stehen in der .env des "
              "Betriebs).")


def main(argumente: list[str] | None = None, verwaltung: Verwaltung | None = None) -> int:
    parser = argparse.ArgumentParser(description="Mehrere Betriebe auf einem Server verwalten.")
    befehle = parser.add_subparsers(dest="befehl", required=True)
    p = befehle.add_parser("anlegen", help="neuen Betrieb einrichten und starten")
    p.add_argument("betrieb", help="wird Teil der Adresse, z. B. mustergut")
    p.add_argument("--schlepper", default="schlepper1",
                   help="Namen der Logger, durch Komma getrennt (Standard: schlepper1)")
    p.add_argument("--betriebsart", default="konventionell", choices=["bio", "konventionell"])
    p.add_argument("--chef", default="chef", help="Benutzername des ersten Kontos")
    p.add_argument("--demo", action="store_true",
                   help="Testschläge und einen Arbeitstag einspielen (für Testbetriebe)")
    p = befehle.add_parser("schlepper", help="weiteren Logger für einen Betrieb anlegen")
    p.add_argument("betrieb")
    p.add_argument("name")
    befehle.add_parser("liste", help="alle Betriebe mit Zustand anzeigen")
    p = befehle.add_parser("aktualisieren", help="sichern und neuen Programmstand einspielen")
    p.add_argument("betrieb", nargs="?", help="nur dieser Betrieb (sonst alle)")
    a = parser.parse_args(argumente)
    v = verwaltung or Verwaltung()
    try:
        if a.befehl == "anlegen":
            namen = [s.strip() for s in a.schlepper.split(",") if s.strip()]
            _zeige_zugang(v.anlegen(a.betrieb, namen, a.betriebsart, a.chef, a.demo))
        elif a.befehl == "schlepper":
            ergebnis = v.schlepper(a.betrieb, a.name)
            print(f"Schlepper {a.name} für {a.betrieb} angelegt.")
            _zeige_geraete(ergebnis)
        elif a.befehl == "liste":
            zeilen = v.liste()
            for z in zeilen:
                zustand = (f"läuft, Version {z.get('version', '?')}, letzte Sicherung "
                           f"{z.get('letzte_sicherung') or 'keine'}"
                           + (f", SICHERUNG FEHLGESCHLAGEN ({z['sicherung_fehler']})"
                              if z.get("sicherung_fehler") else "")
                           if z["laeuft"] else "ANTWORTET NICHT")
                print(f"{z['betrieb']:<30} {zustand}; Schlepper: "
                      f"{', '.join(z['schlepper']) or 'keine'}")
            if not zeilen:
                print("Noch kein Betrieb angelegt.")
            return 0 if all(z["laeuft"] and not z.get("sicherung_fehler") for z in zeilen) else 1
        else:
            ergebnisse = v.aktualisieren(a.betrieb)
            for e in ergebnisse:
                print(f"{e['betrieb']:<30} " + (f"aktualisiert, Version {e['version']}"
                                                if e["ok"] else f"NICHT aktualisiert: "
                                                                f"{e['fehler']}"))
            return 0 if all(e["ok"] for e in ergebnisse) else 1
    except Fehler as exc:
        print(f"Fehler: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())

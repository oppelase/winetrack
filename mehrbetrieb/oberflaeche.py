#!/usr/bin/env python3
"""Verwaltung der Betriebe im Browser: anlegen, stilllegen, einschalten, löschen.

Läuft auf dem Server selbst (nicht im Container), weil sie Docker und Caddy steuert, und
hört nur auf 127.0.0.1. Erreichbar ist sie am besten nur im eigenen Tailscale-Netz
(tailscale serve), sonst über Caddy unter verwaltung.<Basisdomain>. Wer sie bedienen
kann, kontrolliert den ganzen Server; deshalb gilt:

- Anmeldung mit Passwort **und** Einmalcode aus einer Authenticator-App (TOTP).
- Fehlversuche werden gebremst, je Absender und insgesamt.
- Formulare werden nur von der eigenen Seite angenommen, das Anmelde-Cookie geht nie an
  fremde Seiten (SameSite=Strict).
- In der Zugangsdatei stehen nur Prüfwerte; sie ist nur für root lesbar.

Aufrufe im Ordner mehrbetrieb (README, "Verwaltung im Browser"):

    .venv/bin/python oberflaeche.py zugang <name>    Zugang anlegen oder zurücksetzen
    .venv/bin/python oberflaeche.py freischalten --tailscale   nur im Tailscale-Netz
    .venv/bin/python oberflaeche.py freischalten     oder: Adresse verwaltung.<Basisdomain>
    .venv/bin/python oberflaeche.py                  starten (macht der systemd-Dienst)
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import hmac
import json
import logging
import os
import re
import secrets
import struct
import sys
import threading
import time
import traceback
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any
from urllib.parse import quote

from starlette.applications import Starlette
from starlette.concurrency import run_in_threadpool
from starlette.requests import Request
from starlette.responses import FileResponse, JSONResponse, RedirectResponse, Response
from starlette.routing import Route
from starlette.templating import Jinja2Templates

if __package__:
    from .verwalten import (
        ORDNER,
        Fehler,
        Verwaltung,
        datum_de,
        pruefe_betrieb,
        schreibe_fuer_caddy,
        schreibe_geheim,
    )
else:  # als Programm gestartet
    from verwalten import (
        ORDNER,
        Fehler,
        Verwaltung,
        datum_de,
        pruefe_betrieb,
        schreibe_fuer_caddy,
        schreibe_geheim,
    )

ZUGANG_DATEI = ORDNER / "verwaltung-zugang.json"
STANDARD_PORT = 18000
KEKS = "wtv_sitzung"
SITZUNG_S = 8 * 3600
PASSWORT_MIN = 12
FEHLVERSUCHE_JE_ABSENDER, FEHLVERSUCHE_GESAMT, SPERRE_S = 5, 20, 900
CHEF_PASSWORT_MIN = 10  # wie im Server des Betriebs (konten.py)
_CHEF_NAME = re.compile(r"[^\W_](?:[\w .-]{0,38}[^\W_])?")
# Im Protokoll des Dienstes (journalctl -u winetrack-verwaltung): Anmeldungen mit Grund
# einer Ablehnung und alle Aufträge. Nie Passwörter, Codes oder Schlüssel.
protokoll = logging.getLogger("winetrack.verwaltung")
VORLAGEN = Jinja2Templates(directory=str(Path(__file__).resolve().parent / "vorlagen"))
VORLAGEN.env.filters["datum"] = datum_de


# ------------------------------------------------------- Passwort und Einmalcode

def passwort_pruefwert(passwort: str) -> str:
    salz = os.urandom(16)
    wert = hashlib.scrypt(passwort.encode(), salt=salz, n=2**14, r=8, p=1, dklen=32)
    return "scrypt$" + base64.b64encode(salz).decode() + "$" + base64.b64encode(wert).decode()


def passwort_stimmt(passwort: str, pruefwert: str) -> bool:
    try:
        art, salz, wert = pruefwert.split("$")
        if art != "scrypt":
            return False
        neu = hashlib.scrypt(passwort.encode(), salt=base64.b64decode(salz), n=2**14, r=8, p=1,
                             dklen=32)
    except ValueError:
        return False
    return hmac.compare_digest(neu, base64.b64decode(wert))


def neues_geheimnis() -> str:
    return base64.b32encode(os.urandom(20)).decode()


def einmalcode(geheimnis: str, zaehler: int) -> str:
    """Einmalcode nach RFC 6238 (30 Sekunden, 6 Ziffern), wie ihn Authenticator-Apps zeigen."""
    schluessel = base64.b32decode(geheimnis)
    digest = hmac.new(schluessel, struct.pack(">Q", zaehler), hashlib.sha1).digest()
    stelle = digest[-1] & 0x0F
    zahl = struct.unpack(">I", digest[stelle:stelle + 4])[0] & 0x7FFFFFFF
    return f"{zahl % 1_000_000:06d}"


def pruefe_einmalcode(geheimnis: str, code: str, jetzt: float, zuletzt: int = -1) -> int | None:
    """Liefert den Zähler des passenden Codes. Ein schon benutzter Code gilt nicht noch einmal."""
    code = "".join(code.split())
    if not re.fullmatch(r"\d{6}", code):
        return None
    aktuell = int(jetzt // 30)
    for zaehler in (aktuell - 1, aktuell, aktuell + 1):  # Uhren gehen nie ganz gleich
        if zaehler > zuletzt and hmac.compare_digest(einmalcode(geheimnis, zaehler), code):
            return zaehler
    return None


def otpauth_adresse(name: str, geheimnis: str, domain: str) -> str:
    bezeichnung = quote(f"Wine-Track Verwaltung ({domain}):{name}")
    return (f"otpauth://totp/{bezeichnung}?secret={geheimnis}"
            f"&issuer={quote('Wine-Track Verwaltung')}")


def geheimnis_lesbar(geheimnis: str) -> str:
    return " ".join(geheimnis[i:i + 4] for i in range(0, len(geheimnis), 4))


# ----------------------------------------------------------------- Zugang

class Zugangsdatei:
    """Name, Prüfwert des Passworts und Geheimnis für die Einmalcodes."""

    def __init__(self, pfad: Path) -> None:
        self.pfad = pfad

    def lies(self) -> dict | None:
        if not self.pfad.exists():
            return None
        return json.loads(self.pfad.read_text())

    def schreibe(self, daten: dict) -> None:
        schreibe_geheim(self.pfad, json.dumps(daten, indent=1) + "\n")

    def neu(self, name: str) -> str:
        """Legt den Zugang an (oder setzt ihn zurück); liefert das Einrichtungs-Passwort."""
        passwort = secrets.token_urlsafe(15)
        self.schreibe({"name": name, "passwort": passwort_pruefwert(passwort),
                       "geheimnis": None, "zuletzt": -1})
        return passwort


class Bremse:
    """Nach mehreren Fehlversuchen ist die Anmeldung eine Viertelstunde gesperrt."""

    def __init__(self) -> None:
        self._fehler: dict[str, list[float]] = {}
        self._sperre = threading.Lock()

    def _aktuell(self, schluessel: str, jetzt: float) -> list[float]:
        liste = [t for t in self._fehler.get(schluessel, []) if t > jetzt - SPERRE_S]
        self._fehler[schluessel] = liste
        return liste

    def gesperrt(self, absender: str) -> bool:
        jetzt = time.time()
        with self._sperre:
            return (len(self._aktuell(absender, jetzt)) >= FEHLVERSUCHE_JE_ABSENDER
                    or len(self._aktuell("", jetzt)) >= FEHLVERSUCHE_GESAMT)

    def melde_fehler(self, absender: str) -> None:
        jetzt = time.time()
        with self._sperre:
            for schluessel in (absender, ""):
                self._aktuell(schluessel, jetzt).append(jetzt)


@dataclass
class Sitzung:
    bis: float
    einrichtung: bool = False      # angemeldet mit dem Einrichtungs-Passwort
    geheimnis_neu: str | None = None


def fremde_herkunft(request: Request) -> bool:
    if request.headers.get("sec-fetch-site") == "cross-site":
        return True
    herkunft = request.headers.get("origin")
    if not herkunft:
        return False
    # Caddy reicht den Host durch; tailscale serve nennt ihn in X-Forwarded-Host. Beide
    # Wege enden auf 127.0.0.1, von außen kommt niemand an diesen Kopfzeilen vorbei.
    eigene = {request.headers.get("host"), request.headers.get("x-forwarded-host")}
    return herkunft.split("://", 1)[-1] not in eigene


# ---------------------------------------------------------------- Aufträge

@dataclass
class Auftrag:
    art: str
    betrieb: str
    beginn: float
    ende: float | None = None
    ok: bool | None = None
    meldung: str = ""


class Auftraege:
    """Lange Arbeiten (Anlegen dauert Minuten) laufen im Hintergrund, eine nach der anderen."""

    def __init__(self) -> None:
        self._sperre = threading.Lock()
        self.laufend: Auftrag | None = None
        self.erledigt: list[Auftrag] = []

    def starte(self, art: str, betrieb: str, arbeit: Callable[[], str]) -> None:
        with self._sperre:
            if self.laufend is not None:
                raise Fehler(f"Es läuft noch: {self.laufend.art} {self.laufend.betrieb}. "
                             "Bitte warten, bis das fertig ist.")
            auftrag = self.laufend = Auftrag(art, betrieb, time.time())
        threading.Thread(target=self._fuehre_aus, args=(auftrag, arbeit), daemon=True).start()

    def _fuehre_aus(self, auftrag: Auftrag, arbeit: Callable[[], str]) -> None:
        protokoll.info("Auftrag begonnen: %s %s", auftrag.art, auftrag.betrieb)
        try:
            auftrag.meldung, auftrag.ok = arbeit(), True
        except Fehler as exc:
            auftrag.meldung, auftrag.ok = str(exc), False
        except Exception as exc:  # noqa: BLE001 - jeder Fehler soll in der Oberfläche stehen
            traceback.print_exc()
            auftrag.meldung, auftrag.ok = f"Unerwarteter Fehler: {exc}", False
        auftrag.ende = time.time()
        protokoll.info("Auftrag %s: %s %s: %s", "fertig" if auftrag.ok else "fehlgeschlagen",
                       auftrag.art, auftrag.betrieb, auftrag.meldung)
        with self._sperre:
            self.erledigt = [auftrag, *self.erledigt][:20]
            self.laufend = None

    def warte(self, frist_s: float = 30.0) -> None:
        """Für Tests: wartet, bis nichts mehr läuft."""
        ende = time.time() + frist_s
        while self.laufend is not None and time.time() < ende:
            time.sleep(0.02)


# --------------------------------------------------------------- Oberfläche

class Kopfzeilen:
    """Schutz-Kopfzeilen für jede Antwort; nichts davon darf zwischengespeichert werden."""

    KOPF = [
        (b"content-security-policy", b"default-src 'self'; style-src 'self' 'unsafe-inline'; "
                                     b"img-src 'self' data:; form-action 'self'; "
                                     b"frame-ancestors 'none'; base-uri 'none'"),
        (b"x-frame-options", b"DENY"),
        (b"x-content-type-options", b"nosniff"),
        (b"referrer-policy", b"same-origin"),
        (b"cache-control", b"no-store"),
    ]

    def __init__(self, app: Any) -> None:
        self.app = app

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        async def mit_kopf(nachricht: dict) -> None:
            if nachricht["type"] == "http.response.start":
                vorhanden = {k.lower() for k, _ in nachricht.get("headers", [])}
                nachricht.setdefault("headers", [])
                nachricht["headers"] = [*nachricht["headers"],
                                        *[(k, v) for k, v in self.KOPF if k not in vorhanden]]
            await send(nachricht)

        await self.app(scope, receive, mit_kopf)


def zeit_text(wert: float | None) -> str:
    return datetime.fromtimestamp(wert).strftime("%d.%m.%Y %H:%M") if wert else ""


def erzeuge_app(verwaltung: Verwaltung, zugang: Zugangsdatei,
                uhr: Callable[[], float] = time.time) -> Any:
    sitzungen: dict[str, Sitzung] = {}
    bremse = Bremse()
    auftraege = Auftraege()
    sperre = threading.Lock()  # Zugangsdatei lesen, prüfen, schreiben

    def domain() -> str:
        try:
            return verwaltung.basisdomain()
        except Fehler:
            return ""

    def seite(request: Request, vorlage: str, werte: dict, status: int = 200) -> Response:
        werte.setdefault("meldung", None)
        werte.setdefault("fehler", None)
        werte["domain"] = domain()
        return VORLAGEN.TemplateResponse(request, vorlage, werte, status_code=status)

    def kennung(wert: str) -> str:
        return hashlib.sha256(wert.encode()).hexdigest()

    def sitzung(request: Request) -> Sitzung | None:
        wert = request.cookies.get(KEKS)
        if not wert:
            return None
        s = sitzungen.get(kennung(wert))
        if s is None or s.bis < uhr():
            return None
        return s

    def melde_an(request: Request, antwort: Response, s: Sitzung) -> Response:
        wert = secrets.token_urlsafe(32)
        jetzt = uhr()
        for k in [k for k, alt in sitzungen.items() if alt.bis < jetzt]:
            del sitzungen[k]
        sitzungen[kennung(wert)] = s
        sicher = (request.url.scheme == "https"
                  or request.headers.get("x-forwarded-proto", "").lower() == "https")
        antwort.set_cookie(KEKS, wert, max_age=SITZUNG_S, httponly=True, samesite="strict",
                           secure=sicher, path="/")
        return antwort

    def absender(request: Request) -> str:
        return request.client.host if request.client else ""

    async def formular(request: Request) -> dict[str, str]:
        async with request.form(max_files=0, max_fields=20) as f:
            return {k: str(v) for k, v in f.items()}

    def geschuetzt(handler: Callable) -> Callable:
        """Nur angemeldet und eingerichtet; Formulare nur von der eigenen Seite."""
        async def pruefe(request: Request) -> Response:
            s = sitzung(request)
            if s is None:
                if request.method == "GET":
                    return RedirectResponse("/anmelden", status_code=303)
                return JSONResponse({"fehler": "Anmeldung erforderlich."}, 401)
            if s.einrichtung:
                return RedirectResponse("/einrichten", status_code=303)
            if request.method != "GET" and fremde_herkunft(request):
                return JSONResponse({"fehler": "Anfrage von fremder Seite abgelehnt."}, 403)
            return await handler(request)
        return pruefe

    # ---------------------------------------------------------- Anmeldung

    async def anmelden(request: Request) -> Response:
        werte: dict = {"name": "", "meldung": None}
        if request.query_params.get("eingerichtet"):
            werte["meldung"] = ("Der Zugang ist eingerichtet. Bitte jetzt mit dem neuen Passwort "
                                "anmelden. Warten Sie dafür, bis die App einen neuen Code "
                                "zeigt: Der Code vom Einrichten gilt kein zweites Mal.")
        if request.method == "GET":
            return seite(request, "anmelden.html", werte)
        if fremde_herkunft(request):
            return JSONResponse({"fehler": "Anfrage von fremder Seite abgelehnt."}, 403)
        f = await formular(request)
        werte["name"] = f.get("name", "")
        wer = absender(request)
        if bremse.gesperrt(wer):
            protokoll.warning("Anmeldung abgelehnt (%s): gesperrt nach Fehlversuchen", wer)
            werte["fehler"] = "Zu viele Fehlversuche. Bitte in einer Viertelstunde noch einmal."
            return seite(request, "anmelden.html", werte, 429)

        def pruefe() -> tuple[Sitzung | None, str]:
            """Liefert die neue Sitzung oder den Grund der Ablehnung (nur fürs Protokoll)."""
            with sperre:
                daten = zugang.lies()
                if daten is None:
                    return None, "kein Zugang eingerichtet"
                name_ok = hmac.compare_digest(f.get("name", "").strip().encode(),
                                              daten["name"].encode())
                pw_ok = passwort_stimmt(f.get("passwort", ""), daten["passwort"])
                if not name_ok:
                    return None, "unbekannter Name"
                if not pw_ok:
                    return None, "falsches Passwort"
                if daten.get("geheimnis") is None:  # noch einzurichten
                    return Sitzung(uhr() + 1800, einrichtung=True), "Einrichtungs-Passwort"
                code = f.get("code", "")
                zaehler = pruefe_einmalcode(daten["geheimnis"], code, uhr(),
                                            daten.get("zuletzt", -1))
                if zaehler is None:
                    if not code.strip():
                        return None, "Code fehlt"
                    if pruefe_einmalcode(daten["geheimnis"], code, uhr()) is not None:
                        return None, "Code schon benutzt"
                    return None, "Code falsch oder Uhr des Handys geht falsch"
                zugang.schreibe({**daten, "zuletzt": zaehler})
                return Sitzung(uhr() + SITZUNG_S), "Passwort und Code"

        s, grund = await run_in_threadpool(pruefe)
        if s is None:
            protokoll.warning("Anmeldung abgelehnt (%s): %s", wer, grund)
            bremse.melde_fehler(wer)
            werte["fehler"] = ("Name, Passwort oder Code stimmt nicht. Ein Code gilt nur einmal; "
                               "nach einem Fehlversuch auf den nächsten Code der App warten.")
            return seite(request, "anmelden.html", werte, 401)
        protokoll.info("Angemeldet (%s) mit %s", wer, grund)
        ziel = "/einrichten" if s.einrichtung else "/"
        return melde_an(request, RedirectResponse(ziel, status_code=303), s)

    async def einrichten(request: Request) -> Response:
        s = sitzung(request)
        if s is None or not s.einrichtung:
            return RedirectResponse("/anmelden", status_code=303)
        if s.geheimnis_neu is None:
            s.geheimnis_neu = neues_geheimnis()
        daten = await run_in_threadpool(zugang.lies) or {}
        werte = {"name": daten.get("name", ""), "geheimnis": geheimnis_lesbar(s.geheimnis_neu),
                 "adresse": otpauth_adresse(daten.get("name", ""), s.geheimnis_neu, domain()),
                 "min": PASSWORT_MIN}
        if request.method == "GET":
            return seite(request, "einrichten.html", werte)
        if fremde_herkunft(request):
            return JSONResponse({"fehler": "Anfrage von fremder Seite abgelehnt."}, 403)
        f = await formular(request)
        neu = f.get("passwort", "")
        if len(neu) < PASSWORT_MIN or len(neu) > 200:
            werte["fehler"] = f"Das Passwort braucht mindestens {PASSWORT_MIN} Zeichen."
        elif neu != f.get("wiederholung", ""):
            werte["fehler"] = "Die beiden Passwörter sind verschieden."
        else:
            zaehler = pruefe_einmalcode(s.geheimnis_neu, f.get("code", ""), uhr())
            if zaehler is None:
                protokoll.warning("Einrichten abgelehnt (%s): Code falsch", absender(request))
                werte["fehler"] = ("Der Code stimmt nicht. Ist der Schlüssel richtig in der App "
                                   "eingetragen und geht die Uhr des Handys richtig?")
            else:
                geheimnis = s.geheimnis_neu

                def speichere() -> None:
                    with sperre:
                        alt = zugang.lies() or {}
                        zugang.schreibe({"name": alt.get("name", ""),
                                         "passwort": passwort_pruefwert(neu),
                                         "geheimnis": geheimnis, "zuletzt": zaehler})

                await run_in_threadpool(speichere)
                protokoll.info("Zugang eingerichtet (%s): neues Passwort und Authenticator-App",
                               absender(request))
                sitzungen.clear()  # alle melden sich mit dem neuen Zugang neu an
                antwort = RedirectResponse("/anmelden?eingerichtet=1", status_code=303)
                antwort.delete_cookie(KEKS, path="/")
                return antwort
        return seite(request, "einrichten.html", werte, 400)

    async def abmelden(request: Request) -> Response:
        if fremde_herkunft(request):
            return JSONResponse({"fehler": "Anfrage von fremder Seite abgelehnt."}, 403)
        wert = request.cookies.get(KEKS)
        if wert:
            sitzungen.pop(kennung(wert), None)
        antwort = RedirectResponse("/anmelden", status_code=303)
        antwort.delete_cookie(KEKS, path="/")
        return antwort

    # ------------------------------------------------------------ Betriebe

    @geschuetzt
    async def uebersicht(request: Request) -> Response:
        fehler = request.query_params.get("fehler")
        try:
            liste = await run_in_threadpool(verwaltung.liste)
        except Fehler as exc:
            liste, fehler = [], str(exc)
        for z in liste:
            z["stillgelegt_text"] = zeit_text(z["stillgelegt"])
        return seite(request, "uebersicht.html", {
            "liste": liste, "laufend": auftraege.laufend, "erledigt": auftraege.erledigt,
            "zeit_text": zeit_text, "vorschlag": secrets.token_urlsafe(9),
            "meldung": request.query_params.get("info"), "fehler": fehler,
            "aktualisieren": auftraege.laufend is not None,
            "chef_min": CHEF_PASSWORT_MIN,
        })

    @geschuetzt
    async def betrieb_aendern(request: Request) -> Response:
        f = await formular(request)
        aktion, name = f.get("aktion", ""), f.get("betrieb", "").strip()
        try:
            pruefe_betrieb(name)
            if aktion == "anlegen":
                chef = " ".join(f.get("chef", "").split())
                passwort = f.get("passwort", "")
                art = f.get("betriebsart", "")
                demo = f.get("demo") == "ja"
                if not _CHEF_NAME.fullmatch(chef):
                    raise Fehler("Der Benutzername des Chefs braucht 1 bis 40 Zeichen: "
                                 "Buchstaben, Ziffern, Leerzeichen, Punkt oder Bindestrich.")
                if not CHEF_PASSWORT_MIN <= len(passwort) <= 200:
                    raise Fehler(f"Das Start-Passwort braucht mindestens {CHEF_PASSWORT_MIN} "
                                 "Zeichen.")
                if art not in ("bio", "konventionell"):
                    raise Fehler("Bitte die Betriebsart wählen.")

                def anlegen() -> str:
                    e = verwaltung.anlegen(name, [], art, chef, demo=demo, passwort=passwort)
                    text = f"{name} läuft unter {e['adresse']} (Version {e['version']})."
                    if e["passwort"] is None:
                        text += (" Das Chef-Konto stammt vom ersten, abgebrochenen Versuch; "
                                 "es gilt dessen Passwort.")
                    if demo:
                        text += " Demodaten sind eingespielt."
                    return text

                auftraege.starte("Anlegen", name, anlegen)
                info = f"{name} wird angelegt. Das dauert ein paar Minuten."
            elif aktion == "passwort":
                konto = " ".join(f.get("konto", "").split())
                passwort = f.get("passwort", "")
                if not _CHEF_NAME.fullmatch(konto):
                    raise Fehler("Bitte den Benutzernamen des Kontos angeben.")
                if not CHEF_PASSWORT_MIN <= len(passwort) <= 200:
                    raise Fehler(f"Das neue Passwort braucht mindestens {CHEF_PASSWORT_MIN} "
                                 "Zeichen.")

                def passwort_setzen() -> str:
                    verwaltung.passwort_setzen(name, konto, passwort)
                    return (f"Neues Passwort für {konto} gesetzt. Das Konto ist überall "
                            "abgemeldet.")
                auftraege.starte("Passwort", name, passwort_setzen)
                info = f"Das Passwort für {konto} in {name} wird neu gesetzt."
            elif aktion == "stilllegen":
                def stilllegen() -> str:
                    e = verwaltung.stilllegen(name)
                    return (f"{name} ist stillgelegt. Letzte Sicherung: "
                            f"{datum_de(e['sicherung']) or 'keine'}." + (f" {e['hinweis']}"
                                                              if e["hinweis"] else ""))
                auftraege.starte("Stilllegen", name, stilllegen)
                info = f"{name} wird stillgelegt."
            elif aktion == "einschalten":
                def einschalten() -> str:
                    e = verwaltung.einschalten(name)
                    return f"{name} läuft wieder unter {e['adresse']}."
                auftraege.starte("Einschalten", name, einschalten)
                info = f"{name} wird eingeschaltet."
            elif aktion == "loeschen":
                bestaetigung = f.get("bestaetigung", "")
                if bestaetigung.strip() != name:  # gleich hier, nicht erst im Hintergrund
                    raise Fehler(f"Zur Bestätigung bitte genau den Namen {name} eingeben.")
                if await run_in_threadpool(verwaltung.stillgelegt, name) is None:
                    raise Fehler(f"{name} läuft noch. Zuerst stilllegen, dann löschen.")

                def loeschen() -> str:
                    verwaltung.loeschen(name, bestaetigung)
                    return f"{name} ist mit allen Daten und Sicherungen gelöscht."
                auftraege.starte("Löschen", name, loeschen)
                info = f"{name} wird gelöscht."
            else:
                raise Fehler("Unbekannte Aktion.")
        except Fehler as exc:
            return RedirectResponse("/?fehler=" + quote(str(exc)), status_code=303)
        return RedirectResponse("/?info=" + quote(info), status_code=303)

    @geschuetzt
    async def sicherung(request: Request) -> Response:
        name = request.path_params["betrieb"]
        try:
            pruefe_betrieb(name)
            dateien = await run_in_threadpool(verwaltung.sicherungen, name)
        except Fehler:
            dateien = []
        if not dateien:
            return JSONResponse({"fehler": "Für diesen Betrieb gibt es keine Sicherung."}, 404)
        datei = dateien[0]
        return FileResponse(datei, filename=f"{name}_{datei.name}",
                            media_type="application/gzip")

    async def gesund(request: Request) -> Response:
        return JSONResponse({"status": "ok"})

    async def stil(request: Request) -> Response:
        return FileResponse(Path(__file__).resolve().parent / "vorlagen" / "stil.css",
                            media_type="text/css")

    app = Starlette(routes=[
        Route("/", uebersicht),
        Route("/anmelden", anmelden, methods=["GET", "POST"]),
        Route("/einrichten", einrichten, methods=["GET", "POST"]),
        Route("/abmelden", abmelden, methods=["POST"]),
        Route("/betrieb", betrieb_aendern, methods=["POST"]),
        Route("/sicherung/{betrieb}", sicherung),
        Route("/health", gesund),
        Route("/stil.css", stil),
    ])
    app.state.auftraege = auftraege
    app.state.sitzungen = sitzungen
    return Kopfzeilen(app)


# ------------------------------------------------------------- Befehlszeile

def verwaltung_caddy_eintrag(domain: str, port: int) -> str:
    return (f"# Wine-Track: Verwaltung der Betriebe. Angelegt von mehrbetrieb/oberflaeche.py.\n"
            f"verwaltung.{domain} {{\n"
            "\theader {\n"
            '\t\tStrict-Transport-Security "max-age=31536000"\n'
            "\t\t-Server\n"
            "\t}\n"
            f"\treverse_proxy 127.0.0.1:{port}\n"
            "}\n")


def adresse_der_verwaltung(v: Verwaltung, port: int) -> str:
    """Wo die Verwaltung erreichbar ist: im Tailscale-Netz, bei Caddy oder noch nirgends."""
    try:
        status = v._laufe(["tailscale", "serve", "status"])
    except (Fehler, OSError):
        status = ""
    if f"127.0.0.1:{port}" in status:
        treffer = re.search(r"https://\S+", status)
        if treffer:
            return treffer.group(0) + " (nur im Tailscale-Netz)"
    if (v.ordner / "eingang" / "verwaltung.caddy").exists():
        try:
            return f"https://verwaltung.{v.basisdomain()}"
        except Fehler:
            pass
    return ("(noch nicht freigeschaltet: oberflaeche.py freischalten --tailscale, "
            f"oder SSH-Tunnel auf Port {port})")


def tailscale_freischalten(v: Verwaltung, port: int, https_port: int) -> str:
    """Macht die Verwaltung nur im Tailscale-Netz erreichbar, mit HTTPS von Tailscale.

    Eine Adresse bei Caddy (verwaltung.<Basisdomain>) wird dabei entfernt: Aus dem
    Internet ist die Verwaltung danach nicht mehr zu erreichen.
    """
    v._laufe(["tailscale", "serve", "--bg", f"--https={https_port}",
              f"http://127.0.0.1:{port}"])
    try:
        name = str(json.loads(v._laufe(["tailscale", "status", "--json"]))["Self"]["DNSName"])
    except (ValueError, KeyError, TypeError) as exc:
        raise Fehler(f"Tailscale meldet keinen Namen für diesen Server ({exc}).") from None
    eintrag = v.ordner / "eingang" / "verwaltung.caddy"
    if eintrag.exists():
        eintrag.unlink()
        v._caddy_neu_laden(v.eingang())
    return f"https://{name.rstrip('.')}" + ("" if https_port == 443 else f":{https_port}")


def main(argumente: list[str] | None = None, verwaltung: Verwaltung | None = None,
         zugang: Zugangsdatei | None = None) -> int:
    parser = argparse.ArgumentParser(description="Verwaltung der Betriebe im Browser.")
    befehle = parser.add_subparsers(dest="befehl")
    p = befehle.add_parser("zugang", help="Zugang anlegen oder zurücksetzen")
    p.add_argument("name", help="Anmeldename, z. B. admin")
    p = befehle.add_parser("freischalten",
                           help="erreichbar machen: über Tailscale oder verwaltung.<Basisdomain>")
    p.add_argument("--tailscale", action="store_true",
                   help="nur im eigenen Tailscale-Netz (tailscale serve), nicht im Internet")
    p.add_argument("--https-port", type=int, default=8443,
                   help="Port im Tailscale-Netz (Standard 8443, 443 belegt oft schon Caddy)")
    a = parser.parse_args(argumente)
    v = verwaltung or Verwaltung()
    z = zugang or Zugangsdatei(ZUGANG_DATEI)
    port = int(os.environ.get("WINETRACK_VERWALTUNG_PORT", STANDARD_PORT))
    try:
        if a.befehl == "zugang":
            if not _CHEF_NAME.fullmatch(a.name):
                raise Fehler("Der Name braucht 1 bis 40 Zeichen aus Buchstaben und Ziffern.")
            passwort = z.neu(a.name)
            print(f"Zugang {a.name} angelegt. Einrichtungs-Passwort (nur jetzt angezeigt):\n\n"
                  f"  {passwort}\n\nDamit anmelden unter {adresse_der_verwaltung(v, port)}\n"
                  "Das Feld für den Code dabei leer lassen; danach ein eigenes Passwort setzen und "
                  "die\nAuthenticator-App einrichten. Bestehende Anmeldungen enden mit dem "
                  "nächsten Neustart\ndes Dienstes (systemctl restart winetrack-verwaltung).")
            return 0
        if a.befehl == "freischalten" and a.tailscale:
            adresse = tailscale_freischalten(v, port, a.https_port)
            print(f"Freigeschaltet, nur im Tailscale-Netz: {adresse}")
            return 0
        if a.befehl == "freischalten":
            if v.eingang() != "port":
                raise Fehler("Die Adresse richtet das Programm nur für WINETRACK_EINGANG=port ein. "
                             "Sonst die Verwaltung über einen SSH-Tunnel öffnen: "
                             f"ssh -L {port}:127.0.0.1:{port} <server>")
            eintrag = v.ordner / "eingang" / "verwaltung.caddy"
            schreibe_fuer_caddy(eintrag, verwaltung_caddy_eintrag(v.basisdomain(), port))
            try:
                v._caddy_neu_laden("port")
            except Fehler:
                eintrag.unlink()
                raise
            print(f"Freigeschaltet: https://verwaltung.{v.basisdomain()}")
            return 0
    except Fehler as exc:
        print(f"Fehler: {exc}", file=sys.stderr)
        return 1
    if z.lies() is None:
        print("Noch kein Zugang. Zuerst: oberflaeche.py zugang <name>", file=sys.stderr)
        return 1
    import uvicorn

    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    uvicorn.run(erzeuge_app(v, z), host="127.0.0.1", port=port, log_level="warning",
                proxy_headers=True, forwarded_allow_ips="127.0.0.1")
    return 0


if __name__ == "__main__":
    sys.exit(main())

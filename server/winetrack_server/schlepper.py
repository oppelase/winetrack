"""Schlepper (Logger) in der Oberfläche anlegen, mit neuem Schlüssel versehen und sperren.

Ein Logger meldet sich beim Upload mit seinem Namen (``X-Device``) und seinem Schlüssel
(``X-Api-Key``) an. Logger kommen aus zwei Quellen:

- ``WINETRACK_GERAETE`` in den Einstellungen des Servers. Diese gelten wie bisher und
  lassen sich in der Oberfläche nicht ändern.
- Die Seite "Schlepper": Der Chef legt einen Logger an und bekommt den Schlüssel genau
  einmal angezeigt. In der Datenbank steht nur dessen Prüfwert. Ein neuer Logger gilt
  sofort, ohne Neustart.

Logger werden nie gelöscht, nur gesperrt, weil Einsätze und Fahrten an ihrem Namen hängen.
"""

from __future__ import annotations

import hashlib
import re
import secrets
import time
from datetime import datetime
from urllib.parse import quote

from starlette.concurrency import run_in_threadpool
from starlette.requests import Request
from starlette.responses import RedirectResponse, Response
from starlette.routing import Route

from . import __version__
from .db import Datenbank
from .dienste import Einstellungen
from .zugang import ROLLEN, VORLAGEN, Zugang, gleich, stunden

# Der Name steht in Dateipfaden und im Kopf jedes Uploads, daher nur einfache Zeichen
LOGGER_NAME = re.compile(r"[A-Za-z0-9_-]{1,40}")


class SchlepperFehler(ValueError):
    """Eingabe auf der Seite Schlepper nicht möglich; der Text ist für den Anwender."""


def neuer_schluessel() -> str:
    return secrets.token_hex(24)


def schluessel_pruefwert(schluessel: str) -> str:
    """Der Schlüssel ist ein langer Zufallswert; ein einfacher Prüfwert genügt."""
    return hashlib.sha256(b"wt-logger:" + schluessel.encode()).hexdigest()


def logger_anmeldung(db: Datenbank, cfg: Einstellungen, name: str, schluessel: str
                     ) -> str | None:
    """Der Name des Loggers, wenn Name und Schlüssel passen, sonst nichts.

    Ein Logger aus den Einstellungen des Servers geht vor einem gleichnamigen in der
    Datenbank; so bleibt eine bestehende Einrichtung, wie sie ist.
    """
    erwartet = cfg.geraete_schluessel.get(name)
    if erwartet is not None:
        return name if gleich(schluessel, erwartet) else None
    if not LOGGER_NAME.fullmatch(name) or not schluessel:
        return None
    eintrag = db.logger_eintrag(name)
    if eintrag is None or not eintrag["aktiv"]:
        return None
    return name if gleich(schluessel_pruefwert(schluessel), eintrag["pruefwert"]) else None


def pruefe_logger_name(name: str) -> str:
    name = name.strip()
    if not LOGGER_NAME.fullmatch(name):
        raise SchlepperFehler(
            "Der Name des Schleppers darf nur Buchstaben ohne Umlaute, Ziffern, - und _ "
            "enthalten, ohne Leerzeichen, höchstens 40 Zeichen (z. B. fendt-209).")
    return name


def logger_toml(name: str, server_url: str, schluessel: str) -> str:
    return (f'device = "{name}"\n'
            f'server_url = "{server_url}"\n'
            f'api_schluessel = "{schluessel}"\n')


def schlepper_routen(db: Datenbank, cfg: Einstellungen, zugang: Zugang) -> list[Route]:

    def zeit_text(wert: float | None) -> str:
        return (datetime.fromtimestamp(wert, cfg.tz).strftime("%d.%m.%Y %H:%M")
                if wert else "noch nie")

    def liste() -> list[dict]:
        eintraege: list[dict] = [{"name": name, "aktiv": True, "aus_einstellungen": True,
                                  "angelegt": None, "schluessel_seit": None}
                                 for name in sorted(cfg.geraete_schluessel, key=str.casefold)]
        for z in db.liste_logger():
            if z["name"] not in cfg.geraete_schluessel:
                eintraege.append({**z, "aus_einstellungen": False})
        for e in eintraege:
            st = db.logger_status(e["name"])
            e["letzter_upload_text"] = zeit_text(st["letzter_upload"])
            e["schluessel_seit_text"] = zeit_text(e["schluessel_seit"])
        return eintraege

    def server_url(request: Request) -> str:
        # Hinter Caddy liefert uvicorn (--proxy-headers) https und den öffentlichen Namen
        return str(request.base_url).rstrip("/")

    async def formular(request: Request) -> dict[str, str]:
        async with request.form(max_files=0, max_fields=10) as f:
            return {k: str(v) for k, v in f.items()}

    @zugang.schutz(nur_chef=True)
    async def schlepper(request: Request) -> Response:
        fehler = neu = None
        if request.method == "POST":
            f = await formular(request)

            def arbeite() -> tuple[str, str | None]:
                """Liefert (Meldung, neuer Schlüssel oder nichts)."""
                aktion = f.get("aktion", "")
                name = pruefe_logger_name(f.get("name", ""))
                if name.casefold() in {n.casefold() for n in cfg.geraete_schluessel}:
                    raise SchlepperFehler(
                        f"{name} steht in den Einstellungen des Servers (WINETRACK_GERAETE) "
                        "und lässt sich nur dort ändern.")
                jetzt = time.time()
                if aktion == "anlegen":
                    schluessel = neuer_schluessel()
                    db.lege_logger_an(name, schluessel_pruefwert(schluessel), jetzt)
                    return f"Schlepper {name} angelegt.", schluessel
                if aktion == "schluessel":
                    schluessel = neuer_schluessel()
                    db.aendere_logger(name, pruefwert=schluessel_pruefwert(schluessel),
                                      zeit=jetzt)
                    return (f"Neuer Schlüssel für {name}. Der bisherige gilt ab sofort nicht "
                            "mehr."), schluessel
                if aktion in ("sperren", "freigeben"):
                    db.aendere_logger(name, aktiv=aktion == "freigeben")
                    return ((f"{name} ist gesperrt. Seine Daten nimmt der Server nicht mehr an; "
                             "der Logger hebt sie auf, bis er wieder freigegeben ist.")
                            if aktion == "sperren" else f"{name} ist wieder freigegeben."), None
                raise SchlepperFehler("Unbekannte Aktion.")

            try:
                meldung, schluessel = await run_in_threadpool(arbeite)
            except ValueError as exc:  # SchlepperFehler und Absagen der Datenbank
                fehler = str(exc)
            else:
                if schluessel is None:
                    return RedirectResponse("/schlepper?info=" + quote(meldung), status_code=303)
                name = pruefe_logger_name(f["name"])
                toml = logger_toml(name, server_url(request), schluessel)
                neu = {"name": name, "toml": toml, "meldung": meldung}
        antwort = VORLAGEN.TemplateResponse(request, "schlepper.html", {
            "seite": "schlepper", "version": __version__, "betriebsart": cfg.betriebsart,
            "stunden": stunden, "rollen": ROLLEN,
            "liste": await run_in_threadpool(liste), "neu": neu, "fehler": fehler,
            "meldung": request.query_params.get("info") if request.method == "GET" else None,
        }, status_code=400 if fehler else 200)
        if neu is not None:  # der Schlüssel soll in keinem Zwischenspeicher landen
            antwort.headers["Cache-Control"] = "no-store"
        return antwort

    return [Route("/schlepper", schlepper, methods=["GET", "POST"])]

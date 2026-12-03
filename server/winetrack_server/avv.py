"""Vertrag zur Auftragsverarbeitung (Art. 28 DSGVO) für Betriebe auf einem fremden Server.

Betreibt jemand Wine-Track für einen anderen Betrieb (Mehrbetrieb, Testbetriebe),
verarbeitet er dessen Daten im Auftrag. Ist ``WINETRACK_AVV`` eingeschaltet, muss ein
Chef des Betriebs dem Vertrag zustimmen, bevor der Betrieb Wine-Track nutzen kann.
Die Zustimmung wird mit dem vollständigen Vertragstext gespeichert und nie geändert.
Auf dem eigenen Server eines Betriebs ist der Vertrag nicht nötig und ausgeschaltet.
"""

from __future__ import annotations

import hashlib
import html
import time
from dataclasses import dataclass, field
from datetime import datetime

from starlette.concurrency import run_in_threadpool
from starlette.requests import Request
from starlette.responses import HTMLResponse, RedirectResponse, Response
from starlette.routing import Route

from . import __version__
from .db import Datenbank
from .zugang import ROLLEN, VORLAGEN, Zugang, stunden

# Bei jeder inhaltlichen Änderung der Vorlage avv_vertrag.html erhöhen: Dann muss jeder
# Betrieb dem neuen Text zustimmen, bevor er weiterarbeitet.
VERSION = "1 (Dezember 2026)"


@dataclass(frozen=True)
class AvvAngaben:
    """Angaben zum Auftragnehmer, also zu dem, der den Server betreibt."""
    anbieter: str
    anschrift: str
    email: str
    unterauftraege: tuple[str, ...] = field(default_factory=tuple)


def vertragstext(angaben: AvvAngaben, auftraggeber: str = "", anschrift: str = "") -> str:
    """Der Vertrag als HTML, mit oder ohne Angaben zum Auftraggeber."""
    vorlage = VORLAGEN.get_template("avv_vertrag.html")
    return vorlage.render(a=angaben, auftraggeber=auftraggeber, anschrift=anschrift,
                          version=VERSION)


def pruefwert(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


class AvvFehler(ValueError):
    """Eingabe zur Zustimmung unvollständig; der Text ist für den Anwender."""


def avv_routen(db: Datenbank, angaben: AvvAngaben, zugang: Zugang, betriebsart: str
               ) -> list[Route]:

    def seite(request: Request, werte: dict, status: int = 200) -> Response:
        werte.update(version=__version__, betriebsart=betriebsart, stunden=stunden,
                     rollen=ROLLEN, seite="avv", avv_version=VERSION)
        return VORLAGEN.TemplateResponse(request, "avv.html", werte, status_code=status)

    async def vertrag(request: Request) -> Response:
        absage = zugang.pruefe(request, ohne_avv=True)
        if absage is not None:
            return absage
        ich = zugang.benutzer(request)
        assert ich is not None
        fehler = None
        if request.method == "POST":
            konto_id = ich.id
            if not zugang.avv_offen():
                return RedirectResponse("/auftragsverarbeitung", status_code=303)
            if not ich.chef or konto_id is None:
                fehler = "Zustimmen kann nur ein Chef mit eigenem Konto."
            else:
                async with request.form(max_files=0, max_fields=10) as f:
                    formular = {k: str(v) for k, v in f.items()}

                def stimme_zu() -> None:
                    betrieb = " ".join(formular.get("auftraggeber", "").split())
                    anschrift = " ".join(formular.get("anschrift", "").split())
                    if not (2 <= len(betrieb) <= 200 and 5 <= len(anschrift) <= 300):
                        raise AvvFehler("Bitte Name und Anschrift des Betriebs angeben.")
                    if formular.get("zustimmung") != "ja":
                        raise AvvFehler("Bitte bestätigen, dass Sie den Vertrag im Namen des "
                                        "Betriebs abschließen.")
                    text = vertragstext(angaben, betrieb, anschrift)
                    db.lege_avv_zustimmung_an(VERSION, text, pruefwert(text), betrieb, anschrift,
                                              konto_id, ich.name, time.time())

                try:
                    await run_in_threadpool(stimme_zu)
                except AvvFehler as exc:
                    fehler = str(exc)
                else:
                    zugang.avv_zugestimmt()
                    return RedirectResponse("/", status_code=303)
        zustimmung = await run_in_threadpool(db.avv_zustimmung, VERSION)
        zeit = (datetime.fromtimestamp(zustimmung["zeit"]).strftime("%d.%m.%Y um %H:%M Uhr")
                if zustimmung else None)
        return seite(request, {
            "zustimmung": zustimmung, "zeit": zeit, "fehler": fehler,
            "text": zustimmung["text"] if zustimmung else vertragstext(angaben),
        }, status=400 if fehler else 200)

    async def herunterladen(request: Request) -> Response:
        absage = zugang.pruefe(request, ohne_avv=True)
        if absage is not None:
            return absage
        zustimmung = await run_in_threadpool(db.avv_zustimmung, VERSION)
        if zustimmung is None:
            return RedirectResponse("/auftragsverarbeitung", status_code=303)
        zeit = datetime.fromtimestamp(zustimmung["zeit"]).strftime("%d.%m.%Y %H:%M")
        seite = ("<!DOCTYPE html><html lang=\"de\"><head><meta charset=\"utf-8\">"
                 "<title>Vertrag zur Auftragsverarbeitung</title></head><body>"
                 f"{zustimmung['text']}<hr><p>Abgeschlossen am {zeit} durch "
                 f"{html.escape(zustimmung['benutzer_name'])} für "
                 f"{html.escape(zustimmung['auftraggeber'])}. "
                 f"Prüfwert des Textes (SHA-256): {zustimmung['pruefwert']}</p></body></html>")
        return HTMLResponse(seite, headers={
            "Content-Disposition": 'attachment; filename="auftragsverarbeitung.html"'})

    return [
        Route("/auftragsverarbeitung", vertrag, methods=["GET", "POST"]),
        Route("/auftragsverarbeitung/vertrag.html", herunterladen),
    ]

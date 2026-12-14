"""Gemeinsame Bausteine der Web-Schnittstelle: Anmeldung, Schutz der Formulare, Vorlagen.

Angemeldet ist, wer eine gültige Sitzung hat (Benutzername und Passwort, siehe
``konten.py``) oder das Zugangs-Token aus der Konfiguration mitschickt. Das Token gilt
als Chef; es ist für Skripte, die Ersteinrichtung und den Notfall gedacht.
"""

from __future__ import annotations

import base64
import functools
import hashlib
import hmac
import re
import time
from dataclasses import dataclass
from datetime import date, datetime
from pathlib import Path
from urllib.parse import quote

from starlette.requests import Request
from starlette.responses import JSONResponse, RedirectResponse, Response
from starlette.templating import Jinja2Templates

from .db import Datenbank

VORLAGEN = Jinja2Templates(directory=str(Path(__file__).parent / "templates"))
# Kennung der Stildatei für ihre Adresse: Ändert sich die Datei, lädt der Browser sie neu,
# statt eine alte Fassung aus seinem Zwischenspeicher zur neuen Seite zu zeigen.
VORLAGEN.env.globals["stil_stand"] = hashlib.sha256(
    (Path(__file__).parent / "static" / "stil.css").read_bytes()).hexdigest()[:10]

_ISO = re.compile(r"(\d{4})-(\d{2})-(\d{2})(?:[T ](\d{2}):(\d{2})(?::\d{2}(?:\.\d+)?)?)?")


def datum_de(wert: object) -> str:
    """Datum für die Anzeige wie in Deutschland üblich: 2026-12-03 wird 03.12.2026,
    2026-12-03T20:31:00 wird 03.12.2026 20:31. Anderes bleibt, wie es ist.

    Nur für die Anzeige: Adressen, Formularfelder, CSV und JSON behalten das ISO-Format.
    """
    if wert is None or wert == "":
        return ""
    if isinstance(wert, datetime):
        return wert.strftime("%d.%m.%Y %H:%M")
    if isinstance(wert, date):
        return wert.strftime("%d.%m.%Y")
    treffer = _ISO.fullmatch(str(wert).strip())
    if treffer is None:
        return str(wert)
    jahr, monat, tag, stunde, minute = treffer.groups()
    return f"{tag}.{monat}.{jahr}" + (f" {stunde}:{minute}" if stunde else "")


VORLAGEN.env.filters["datum"] = datum_de


def komma(wert: object, stellen: int | None = None) -> str:
    """Zahl für die Anzeige mit Dezimalkomma: 2.5 wird 2,5; mit ``stellen`` fest gerundet."""
    if wert is None or wert == "":
        return ""
    try:
        zahl = float(wert)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return str(wert)
    return (f"{zahl:g}" if stellen is None else f"{zahl:.{stellen}f}").replace(".", ",")


VORLAGEN.env.filters["komma"] = komma

CHEF, BUERO = "chef", "buero"
ROLLEN = {CHEF: "Chef", BUERO: "Büro"}
KEKS = "wt_sitzung"
TOKEN_NAME = "Verwaltung"  # Anzeigename bei Anmeldung mit dem Zugangs-Token


def gleich(a: str, b: str) -> bool:
    return hmac.compare_digest(a.encode(), b.encode())


@dataclass(frozen=True)
class Benutzer:
    name: str
    rolle: str
    id: int | None = None  # leer: Anmeldung mit dem Zugangs-Token

    @property
    def chef(self) -> bool:
        return self.rolle == CHEF

    @property
    def rolle_text(self) -> str:
        return ROLLEN[self.rolle]


def sitzungs_kennung(geheimnis: str) -> str:
    """In der Datenbank steht nur der Prüfwert, nicht der Wert aus dem Browser."""
    return hashlib.sha256(geheimnis.encode()).hexdigest()


def fremde_herkunft(request: Request) -> bool:
    """Erkennt Formulare, die eine fremde Webseite im Hintergrund absendet."""
    if request.headers.get("sec-fetch-site") == "cross-site":
        return True
    herkunft = request.headers.get("origin")
    if not herkunft:
        return False
    return herkunft.split("://", 1)[-1] != request.headers.get("host")


class Zugang:
    """Stellt fest, wer eine Anfrage schickt, und weist Unbefugte ab."""

    def __init__(self, db: Datenbank, admin_token: str, avv_version: str | None = None) -> None:
        self._db, self._token = db, admin_token
        # Fassung des Vertrags zur Auftragsverarbeitung, der zugestimmt sein muss (None: keiner)
        self._avv_version, self._avv_ok = avv_version, avv_version is None

    def avv_offen(self) -> bool:
        """Ob der Betrieb dem Vertrag zur Auftragsverarbeitung noch zustimmen muss."""
        if not self._avv_ok and self._avv_version is not None:
            self._avv_ok = self._db.avv_zustimmung(self._avv_version) is not None
        return not self._avv_ok

    def avv_zugestimmt(self) -> None:
        self._avv_ok = True

    def token_passt(self, wert: str) -> bool:
        return gleich(wert, self._token)

    def token_pruefwert(self) -> str:
        """Bindet eine Sitzung an das Zugangs-Token, mit dem sie entstanden ist.

        Wird das Token gewechselt (etwa weil es in falsche Hände kam), passt der Wert
        nicht mehr, und alle Anmeldungen mit dem alten Token enden von selbst.
        """
        return hashlib.sha256(b"wt-token-sitzung:" + self._token.encode()).hexdigest()

    def _mit_token(self, request: Request) -> bool:
        token = request.headers.get("x-admin-token")
        if token is None:
            kopf = request.headers.get("authorization", "")
            if kopf.lower().startswith("basic "):
                try:
                    token = base64.b64decode(kopf[6:]).decode().split(":", 1)[1]
                except (ValueError, IndexError, UnicodeDecodeError):
                    token = None
        return token is not None and self.token_passt(token)

    def benutzer(self, request: Request) -> Benutzer | None:
        """Wer angemeldet ist; das Ergebnis steht danach auch den Vorlagen zur Verfügung."""
        if "benutzer" in request.scope.setdefault("state", {}):
            return request.state.benutzer
        wer: Benutzer | None = None
        if self._mit_token(request):
            wer = Benutzer(TOKEN_NAME, CHEF)
        elif request.cookies.get(KEKS):
            z = self._db.sitzung(sitzungs_kennung(request.cookies[KEKS]), time.time())
            if z is not None and z["id"] is not None:
                wer = Benutzer(z["name"], z["rolle"], z["id"])
            elif z is not None and z["token"] and gleich(z["token"], self.token_pruefwert()):
                wer = Benutzer(TOKEN_NAME, CHEF)
        request.state.benutzer = wer
        return wer

    @staticmethod
    def abweisen(request: Request) -> Response:
        """Browser kommen zur Anmeldeseite, Programme bekommen eine klare Absage."""
        ohne_kopf = not (request.headers.get("x-admin-token")
                         or request.headers.get("authorization"))
        if ohne_kopf and "text/html" in request.headers.get("accept", ""):
            ziel = request.url.path
            if request.method == "GET" and request.url.query:
                ziel += "?" + request.url.query
            if request.method != "GET":
                ziel = "/"
            return RedirectResponse("/anmelden?weiter=" + quote(ziel, safe=""), status_code=303)
        return JSONResponse(
            {"fehler": "Anmeldung erforderlich."}, status_code=401,
            headers={"WWW-Authenticate": 'Basic realm="Wine-Track"'},
        )

    def pruefe(self, request: Request, nur_chef: bool = False,
               ohne_avv: bool = False) -> Response | None:
        """Liefert die Absage, wenn die Anfrage nicht erlaubt ist, sonst nichts.

        Fehlt die Zustimmung zur Auftragsverarbeitung, kommen Konten des Betriebs nur auf
        die Seite mit dem Vertrag (``ohne_avv``). Das Zugangs-Token des Betreibers gilt
        weiter, sonst könnte er den Betrieb nicht einrichten und sichern.
        """
        wer = self.benutzer(request)
        if wer is None:
            return self.abweisen(request)
        if request.method not in ("GET", "HEAD") and fremde_herkunft(request):
            return JSONResponse({"fehler": "Anfrage von fremder Seite abgelehnt."}, 403)
        if not ohne_avv and wer.id is not None and self.avv_offen():
            if request.method in ("GET", "HEAD") and "text/html" in request.headers.get(
                    "accept", ""):
                return RedirectResponse("/auftragsverarbeitung", status_code=303)
            return JSONResponse({"fehler": "Zuerst muss ein Chef dem Vertrag zur "
                                           "Auftragsverarbeitung zustimmen."}, 403)
        if nur_chef and not wer.chef:
            return JSONResponse(
                {"fehler": "Das darf nur ein Konto mit der Rolle Chef."}, 403)
        return None

    def schutz(self, nur_chef: bool = False, chef_aendert: bool = False,
               ohne_avv: bool = False):
        """Für die Verwaltung: Anmeldung nötig, Änderungen nur von der eigenen Seite.

        ``nur_chef``: die ganze Seite ist dem Chef vorbehalten. ``chef_aendert``: ansehen
        dürfen alle, ändern nur der Chef.
        """

        def geschuetzt(handler):
            @functools.wraps(handler)
            async def pruefe(request: Request) -> Response:
                chef = nur_chef or (chef_aendert and request.method not in ("GET", "HEAD"))
                absage = self.pruefe(request, chef, ohne_avv)
                if absage is not None:
                    return absage
                try:
                    return await handler(request)
                except ValueError as exc:  # z. B. falsches Datum in der Adresszeile
                    return JSONResponse({"fehler": f"Ungültige Eingabe: {exc}"}, 400)
            return pruefe

        return geschuetzt


def stunden(sekunden: float) -> str:
    minuten = round(sekunden / 60)
    return f"{minuten // 60}:{minuten % 60:02d}"

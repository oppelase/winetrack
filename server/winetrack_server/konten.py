"""Benutzerkonten: Anmelden, Abmelden, eigenes Passwort, Verwaltung der Konten."""

from __future__ import annotations

import base64
import hashlib
import hmac
import os
import re
import secrets
import threading
import time
from urllib.parse import quote

from starlette.concurrency import run_in_threadpool
from starlette.requests import Request
from starlette.responses import JSONResponse, RedirectResponse, Response
from starlette.routing import Route

from . import __version__
from .db import Datenbank
from .dienste import Einstellungen
from .zugang import (
    BUERO,
    CHEF,
    KEKS,
    ROLLEN,
    VORLAGEN,
    Zugang,
    fremde_herkunft,
    sitzungs_kennung,
    stunden,
)

SITZUNG_TAGE = 30
PASSWORT_MIN, PASSWORT_MAX = 10, 200
FEHLVERSUCHE_MAX = 5   # je Benutzername und Absender
ABSENDER_MAX = 20      # je Absender insgesamt, über alle Namen
SPERRE_S = 300.0
_NAME = re.compile(r"[^\W_](?:[\w .-]{0,38}[^\W_])?")
_N, _R, _P = 2**14, 8, 1  # Aufwand für scrypt


class KontoFehler(ValueError):
    """Eine Eingabe zu einem Konto ist nicht zulässig; der Text ist für den Anwender."""


def passwort_pruefwert(passwort: str) -> str:
    """Macht aus dem Passwort den Wert für die Datenbank (scrypt mit eigenem Salz)."""
    salz = os.urandom(16)
    wert = hashlib.scrypt(passwort.encode(), salt=salz, n=_N, r=_R, p=_P, dklen=32)
    return "$".join(["scrypt", str(_N), str(_R), str(_P),
                     base64.b64encode(salz).decode(), base64.b64encode(wert).decode()])


def passwort_stimmt(passwort: str, pruefwert: str) -> bool:
    try:
        art, n, r, p, salz, wert = pruefwert.split("$")
        if art != "scrypt" or len(passwort) > PASSWORT_MAX:
            return False
        erwartet = base64.b64decode(wert)
        berechnet = hashlib.scrypt(passwort.encode(), salt=base64.b64decode(salz),
                                   n=int(n), r=int(r), p=int(p), dklen=len(erwartet))
    except ValueError:
        return False
    return hmac.compare_digest(berechnet, erwartet)


# Damit die Antwort bei einem unbekannten Namen genauso lange dauert wie bei einem bekannten.
_PLATZHALTER = passwort_pruefwert(secrets.token_urlsafe(16))


def pruefe_name(name: str) -> str:
    name = " ".join(name.split())
    if not _NAME.fullmatch(name):
        raise KontoFehler("Der Benutzername braucht 1 bis 40 Zeichen: Buchstaben, Ziffern, "
                          "Leerzeichen, Punkt oder Bindestrich.")
    return name


def pruefe_passwort(passwort: str, wiederholung: str | None = None) -> str:
    if not PASSWORT_MIN <= len(passwort) <= PASSWORT_MAX:
        raise KontoFehler(f"Das Passwort braucht mindestens {PASSWORT_MIN} Zeichen.")
    if wiederholung is not None and passwort != wiederholung:
        raise KontoFehler("Die beiden Passwörter stimmen nicht überein.")
    return passwort


class Bremse:
    """Bremst das Raten von Passwörtern, ohne den Inhaber eines Kontos auszusperren.

    Gezählt wird je Benutzername und Absender-Adresse: Nach mehreren falschen Passwörtern
    ist dieser Name für diesen Absender einige Minuten gesperrt. Wer von einer anderen
    Adresse kommt, kann sich weiter anmelden. Sonst könnte jeder, der einen Benutzernamen
    kennt, das Konto mit ein paar falschen Versuchen dauerhaft blockieren. Zusätzlich ist
    begrenzt, wie viele Fehlversuche ein Absender insgesamt hat (viele Namen durchprobieren).
    """

    def __init__(self, uhr=time.monotonic) -> None:
        self._uhr = uhr
        self._stand: dict[tuple[str, str], tuple[int, float]] = {}
        self._schloss = threading.Lock()

    def _voll(self, schluessel: tuple[str, str], grenze: int, jetzt: float) -> bool:
        fehler, bis = self._stand.get(schluessel, (0, 0.0))
        return fehler >= grenze and jetzt < bis

    def gesperrt(self, name: str, absender: str) -> bool:
        with self._schloss:
            jetzt = self._uhr()
            return (self._voll((name.casefold(), absender), FEHLVERSUCHE_MAX, jetzt)
                    or self._voll(("", absender), ABSENDER_MAX, jetzt))

    def melde(self, name: str, absender: str, erfolg: bool) -> None:
        schluessel = (name.casefold(), absender)
        with self._schloss:
            if erfolg:
                self._stand.pop(schluessel, None)
                return
            jetzt = self._uhr()
            if len(self._stand) > 2000:  # nicht unbegrenzt wachsen lassen
                self._stand = {k: v for k, v in self._stand.items() if v[1] > jetzt}
            for eintrag in (schluessel, ("", absender)):
                fehler, bis = self._stand.get(eintrag, (0, 0.0))
                if jetzt >= bis:
                    fehler = 0  # der letzte Fehlversuch ist lange her: von vorn zählen
                self._stand[eintrag] = (fehler + 1, jetzt + SPERRE_S)


def _ziel(weiter: str) -> str:
    """Nach der Anmeldung nur auf eine eigene Seite weiterleiten."""
    if weiter.startswith("/") and not weiter.startswith(("//", "/\\")) and "\n" not in weiter:
        return weiter
    return "/"


def konten_routen(db: Datenbank, cfg: Einstellungen, zugang: Zugang) -> list[Route]:
    bremse = Bremse()

    def seite(request: Request, vorlage: str, werte: dict, status: int = 200) -> Response:
        werte.update(version=__version__, betriebsart=cfg.betriebsart, stunden=stunden,
                     rollen=ROLLEN)
        return VORLAGEN.TemplateResponse(request, vorlage, werte, status_code=status)

    async def formular(request: Request) -> dict[str, str]:
        async with request.form(max_files=0, max_fields=20) as f:
            return {k: str(v) for k, v in f.items()}

    def sicher(request: Request) -> bool:
        return (request.url.scheme == "https"
                or request.headers.get("x-forwarded-proto", "").lower() == "https")

    def melde_an(request: Request, antwort: Response, benutzer_id: int | None) -> Response:
        geheimnis = secrets.token_urlsafe(32)
        dauer = SITZUNG_TAGE * 86400
        db.lege_sitzung_an(sitzungs_kennung(geheimnis), benutzer_id, time.time() + dauer,
                           token=zugang.token_pruefwert() if benutzer_id is None else None)
        antwort.set_cookie(KEKS, geheimnis, max_age=dauer, httponly=True, samesite="lax",
                           secure=sicher(request), path="/")
        return antwort

    def pruefe_anmeldung(name: str, passwort: str) -> tuple[bool, int | None]:
        """Liefert (angemeldet, Konto). Ohne Namen gilt das Zugangs-Token als Passwort."""
        if not name:
            return zugang.token_passt(passwort), None
        konto = db.benutzer_nach_name(name)
        stimmt = passwort_stimmt(passwort, konto["passwort"] if konto else _PLATZHALTER)
        if konto is None or not konto["aktiv"] or not stimmt:
            return False, None
        return True, konto["id"]

    # -------------------------------------------------- an- und abmelden

    async def anmelden(request: Request) -> Response:
        leer = not await run_in_threadpool(db.liste_benutzer)
        weiter = _ziel(request.query_params.get("weiter", "/"))
        werte = {"weiter": weiter, "ersteinrichtung": leer, "name": "", "fehler": None}
        if request.method == "GET":
            if zugang.benutzer(request) is not None:
                return RedirectResponse(weiter, status_code=303)
            return seite(request, "anmelden.html", werte)
        if fremde_herkunft(request):
            return JSONResponse({"fehler": "Anfrage von fremder Seite abgelehnt."}, 403)
        f = await formular(request)
        name, passwort = " ".join(f.get("name", "").split()), f.get("passwort", "")
        weiter = _ziel(f.get("weiter", "/"))
        werte.update(weiter=weiter, name=name)
        marke = name or "(token)"
        # hinter Caddy oder Tailscale die Adresse des eigentlichen Absenders (X-Forwarded-For)
        absender = request.client.host if request.client else ""
        if bremse.gesperrt(marke, absender):
            werte["fehler"] = ("Zu viele falsche Versuche. Bitte in fünf Minuten noch "
                               "einmal probieren.")
            return seite(request, "anmelden.html", werte, status=429)
        ok, konto_id = await run_in_threadpool(pruefe_anmeldung, name, passwort)
        bremse.melde(marke, absender, ok)
        if not ok:
            werte["fehler"] = ("Das Zugangs-Token stimmt nicht." if leer else
                               "Benutzername oder Passwort stimmt nicht.")
            return seite(request, "anmelden.html", werte, status=401)
        if konto_id is None and leer:
            weiter = "/benutzer"  # als Erstes das eigene Konto anlegen
        antwort = RedirectResponse(weiter, status_code=303)
        return await run_in_threadpool(melde_an, request, antwort, konto_id)

    async def abmelden(request: Request) -> Response:
        if fremde_herkunft(request):
            return JSONResponse({"fehler": "Anfrage von fremder Seite abgelehnt."}, 403)
        geheimnis = request.cookies.get(KEKS)
        if geheimnis:
            await run_in_threadpool(db.loesche_sitzung, sitzungs_kennung(geheimnis))
        antwort = RedirectResponse("/anmelden", status_code=303)
        antwort.delete_cookie(KEKS, path="/")
        return antwort

    # ---------------------------------------------------- eigenes Konto

    @zugang.schutz(ohne_avv=True)  # Passwort ändern geht auch vor dem Vertrag
    async def konto(request: Request) -> Response:
        ich = zugang.benutzer(request)
        assert ich is not None
        fehler = meldung = None
        if request.method == "POST":
            f = await formular(request)

            def aendere() -> None:
                eintrag = db.benutzer_nach_id(ich.id) if ich.id is not None else None
                if eintrag is None:
                    raise KontoFehler("Mit dem Zugangs-Token gibt es kein eigenes Passwort.")
                if not passwort_stimmt(f.get("bisher", ""), eintrag["passwort"]):
                    raise KontoFehler("Das bisherige Passwort stimmt nicht.")
                neu = pruefe_passwort(f.get("neu", ""), f.get("wiederholung", ""))
                db.aendere_benutzer(eintrag["id"], passwort=passwort_pruefwert(neu))

            try:
                await run_in_threadpool(aendere)
            except KontoFehler as exc:
                fehler = str(exc)
            else:
                # das neue Passwort hat alle Sitzungen beendet: hier gleich neu anmelden
                antwort = RedirectResponse("/konto?geaendert=1", status_code=303)
                return await run_in_threadpool(melde_an, request, antwort, ich.id)
        if request.query_params.get("geaendert"):
            meldung = "Das Passwort ist geändert. Andere Geräte wurden abgemeldet."
        return seite(request, "konto.html", {"seite": "konto", "fehler": fehler,
                                             "meldung": meldung, "min": PASSWORT_MIN},
                     status=400 if fehler else 200)

    # ------------------------------------------------- Konten verwalten

    @zugang.schutz(nur_chef=True)
    async def benutzer(request: Request) -> Response:
        ich = zugang.benutzer(request)
        assert ich is not None
        fehler = None
        if request.method == "POST":
            f = await formular(request)

            def arbeite() -> str:
                aktion = f.get("aktion", "")
                if aktion == "anlegen":
                    rolle = f.get("rolle", "")
                    if rolle not in ROLLEN:
                        raise KontoFehler("Bitte eine Rolle auswählen.")
                    name = pruefe_name(f.get("name", ""))
                    neu = pruefe_passwort(f.get("passwort", ""))
                    if rolle != CHEF and not any(b["rolle"] == CHEF for b in db.liste_benutzer()):
                        raise KontoFehler("Das erste Konto muss die Rolle Chef haben.")
                    db.lege_benutzer_an(name, rolle, passwort_pruefwert(neu))
                    return f"Konto {name} angelegt."
                if f.get("id", "").isdigit():
                    eintrag = db.benutzer_nach_id(int(f["id"]))
                else:  # für Skripte und die Verwaltung der Betriebe: Konto über den Namen
                    eintrag = db.benutzer_nach_name(f["name"]) if f.get("name") else None
                if eintrag is None:
                    raise KontoFehler("Das Konto wurde nicht gefunden.")
                if aktion == "passwort":
                    neu = pruefe_passwort(f.get("passwort", ""))
                    db.aendere_benutzer(eintrag["id"], passwort=passwort_pruefwert(neu))
                    return f"Neues Passwort für {eintrag['name']} gesetzt."
                if aktion == "rolle" and f.get("rolle") in ROLLEN:
                    db.aendere_benutzer(eintrag["id"], rolle=f["rolle"])
                    return f"{eintrag['name']} hat jetzt die Rolle {ROLLEN[f['rolle']]}."
                if aktion in ("sperren", "freigeben"):
                    if aktion == "sperren" and eintrag["id"] == ich.id:
                        raise KontoFehler("Das eigene Konto lässt sich nicht sperren.")
                    db.aendere_benutzer(eintrag["id"], aktiv=aktion == "freigeben")
                    return (f"{eintrag['name']} ist gesperrt und überall abgemeldet."
                            if aktion == "sperren" else f"{eintrag['name']} ist wieder frei.")
                raise KontoFehler("Unbekannte Aktion.")

            try:
                text = await run_in_threadpool(arbeite)
            except ValueError as exc:  # KontoFehler und Absagen der Datenbank
                fehler = str(exc)
            else:
                return RedirectResponse(
                    "/benutzer?info=" + quote(text), status_code=303)
        meldung = request.query_params.get("info")
        return seite(request, "benutzer.html", {
            "seite": "benutzer", "liste": await run_in_threadpool(db.liste_benutzer),
            "fehler": fehler, "meldung": meldung, "min": PASSWORT_MIN,
            "chef": CHEF, "buero": BUERO,
        }, status=400 if fehler else 200)

    return [
        Route("/anmelden", anmelden, methods=["GET", "POST"]),
        Route("/abmelden", abmelden, methods=["POST"]),
        Route("/konto", konto, methods=["GET", "POST"]),
        Route("/benutzer", benutzer, methods=["GET", "POST"]),
    ]

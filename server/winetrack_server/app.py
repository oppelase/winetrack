"""Web-Schnittstelle (Starlette): Upload der Logger, Import, Abfrage, Oberfläche."""

from __future__ import annotations

import csv
import io
import math
import sqlite3
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import date, datetime, timedelta
from pathlib import Path

from starlette.applications import Starlette
from starlette.concurrency import run_in_threadpool
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Mount, Route
from starlette.staticfiles import StaticFiles

from . import __version__
from .avv import VERSION as AVV_VERSION
from .avv import avv_routen
from .buero import ARBEITSGAENGE, buero_routen
from .db import Datenbank
from .dienste import (
    FEST_BIS,
    MAX_UPLOAD,
    EingabeFehler,
    Einstellungen,
    importiere_schlaege,
    raeume_auf,
    verarbeite_upload,
    zeitraum_fuer_antragsjahr,
)
from .feld import feld_routen
from .hintergrund import Hintergrund
from .kartei_seiten import kartei_routen, pacht_hinweise
from .konten import konten_routen
from .schlepper import logger_anmeldung, schlepper_routen
from .shapefile_io import ShapefileFehler, lies_zip
from .zugang import VORLAGEN, Zugang, gleich, stunden

MAX_SHAPEFILE = 50 * 1024 * 1024
STILL_TAGE = 7  # so lange darf ein Logger schweigen, bevor die Übersicht warnt


def _fehler(meldung: str, status: int = 400) -> JSONResponse:
    return JSONResponse({"fehler": meldung}, status_code=status)


def _h(sekunden: float) -> str:
    """Stunden mit Dezimalkomma für Excel."""
    return f"{sekunden / 3600:.2f}".replace(".", ",")


def _sicher(text: str | None) -> str:
    """Verhindert, dass Excel einen Zellinhalt als Formel ausführt."""
    text = text or ""
    return "'" + text if text[:1] in ("=", "+", "-", "@", "\t", "\r") else text


def erzeuge_app(cfg: Einstellungen) -> Starlette:
    cfg.daten_verzeichnis.mkdir(parents=True, exist_ok=True)
    db = Datenbank(cfg.daten_verzeichnis / "winetrack.sqlite")
    hintergrund = Hintergrund(db, cfg)
    if db.neu_auswerten_noetig:  # nach einem Update mit geänderter Auswertung
        hintergrund.plane_zeitraum(None, None)
    raeume_auf(db, cfg)

    @asynccontextmanager
    async def lebenszyklus(app: Starlette) -> AsyncIterator[None]:
        hintergrund.start()
        try:
            yield
        finally:
            await run_in_threadpool(hintergrund.stoppe)

    # ------------------------------------------------------------ Zugang

    zugang = Zugang(db, cfg.admin_token, AVV_VERSION if cfg.avv is not None else None)

    async def logger_bekannt(request: Request) -> str | None:
        return await run_in_threadpool(
            logger_anmeldung, db, cfg, request.headers.get("x-device", ""),
            request.headers.get("x-api-key", ""))

    async def _lies_begrenzt(request: Request, grenze: int) -> bytes | None:
        teile, groesse = [], 0
        async for teil in request.stream():
            groesse += len(teil)
            if groesse > grenze:
                return None
            teile.append(teil)
        return b"".join(teile)

    def _zeitraum(request: Request) -> tuple[str | None, str | None]:
        von, bis = request.query_params.get("von"), request.query_params.get("bis")
        for wert in (von, bis):
            if wert:
                try:
                    date.fromisoformat(wert)
                except ValueError as exc:
                    raise EingabeFehler(f"Ungültiges Datum: {wert} (erwartet JJJJ-MM-TT)") from exc
        return von, bis

    def _aufbereitet(zeilen: list[dict]) -> list[dict]:
        for z in zeilen:
            z["start_text"] = datetime.fromtimestamp(z["start"], cfg.tz).strftime("%H:%M")
            z["ende_text"] = datetime.fromtimestamp(z["ende"], cfg.tz).strftime("%H:%M")
            z["hinweise"] = [h for h in z["hinweise"].split(",") if h]
            # Arbeitszeit = Dauer ohne Pausen. Stillstand im Schlag (Störung beheben,
            # einstellen, nachfüllen) ist Arbeit und wird nur zusätzlich ausgewiesen.
            z["arbeit_s"] = z["brutto_s"] - z["pause_s"]
            z["zeit"] = math.ceil(z["start"])
        return zeilen

    # --------------------------------------------------------------- API

    async def health(request: Request) -> Response:
        return JSONResponse({"status": "ok", "version": __version__})

    async def logs_hochladen(request: Request) -> Response:
        device = await logger_bekannt(request)
        if device is None:
            return _fehler("Unbekannter Logger oder falscher Schlüssel.", 401)
        if await run_in_threadpool(zugang.avv_offen) and not gleich(
                request.headers.get("x-admin-token", ""), cfg.admin_token):
            # 503: Der Logger behält die Datei und sendet später noch einmal
            return _fehler("Der Betrieb hat dem Vertrag zur Auftragsverarbeitung noch nicht "
                           "zugestimmt.", 503)
        roh = await _lies_begrenzt(request, MAX_UPLOAD)
        if roh is None:
            return _fehler("Der Upload ist zu groß.", 413)
        try:
            ergebnis = await run_in_threadpool(verarbeite_upload, db, cfg, device, roh)
        except EingabeFehler as exc:
            return _fehler(str(exc))
        except sqlite3.IntegrityError:  # derselbe Upload kam gleichzeitig zweimal an
            ergebnis = {"status": "duplikat", "punkte": 0, "verworfen": 0, "tage": []}
        return JSONResponse(ergebnis)

    async def logger_beacons(request: Request) -> Response:
        """Die im Büro eingetragenen Beacon-Adressen, damit der Logger sie nicht doppelt braucht."""
        if await logger_bekannt(request) is None:
            return _fehler("Unbekannter Logger oder falscher Schlüssel.", 401)
        return JSONResponse({"adressen": await run_in_threadpool(db.beacon_adressen)})

    async def _import_aus_formular(request: Request) -> dict:
        if int(request.headers.get("content-length") or 0) > MAX_SHAPEFILE:
            raise EingabeFehler("Die Datei ist zu groß.")
        async with request.form(max_files=1, max_fields=20) as formular:
            datei = formular.get("datei")
            if datei is None or isinstance(datei, str):
                raise EingabeFehler("Es wurde keine Datei hochgeladen (Feld 'datei').")
            inhalt = await datei.read()
            try:
                jahr = int(str(formular.get("antragsjahr") or date.today().year))
            except ValueError as exc:
                raise EingabeFehler("Das Antragsjahr muss eine Zahl sein.") from exc
            kennung = str(formular.get("feld_kennung") or "").strip() or None
            name = str(formular.get("feld_name") or "").strip() or None
            vorschau = str(formular.get("vorschau") or "").lower() in ("1", "true", "on", "ja")

        def arbeite() -> dict:
            shp = lies_zip(inhalt)
            ergebnis = importiere_schlaege(db, shp, jahr, kennung, name, vorschau)
            if not vorschau:
                # nur die Tage, die mit den Flächen dieses Antragsjahres ausgewertet werden
                von, bis = zeitraum_fuer_antragsjahr(db, jahr)
                ergebnis["neu_auszuwerten"] = hintergrund.plane_zeitraum(von, bis)
            return ergebnis

        return await run_in_threadpool(arbeite)

    async def schlaege_importieren(request: Request) -> Response:
        absage = zugang.pruefe(request, nur_chef=True)
        if absage is not None:
            return absage
        try:
            return JSONResponse(await _import_aus_formular(request))
        except (EingabeFehler, ShapefileFehler) as exc:
            return _fehler(str(exc))

    async def schlaege_liste(request: Request) -> Response:
        absage = zugang.pruefe(request)
        if absage is not None:
            return absage
        return JSONResponse(await run_in_threadpool(db.liste_schlaege))

    async def einsaetze_json(request: Request) -> Response:
        absage = zugang.pruefe(request)
        if absage is not None:
            return absage
        try:
            von, bis = _zeitraum(request)
        except EingabeFehler as exc:
            return _fehler(str(exc))
        zeilen = await run_in_threadpool(
            db.lade_einsaetze, von, bis, request.query_params.get("device"))
        return JSONResponse(_aufbereitet(zeilen))

    async def einsaetze_csv(request: Request) -> Response:
        absage = zugang.pruefe(request)
        if absage is not None:
            return absage
        try:
            von, bis = _zeitraum(request)
        except EingabeFehler as exc:
            return _fehler(str(exc))
        zeilen = await run_in_threadpool(
            db.lade_einsaetze, von, bis, request.query_params.get("device"))
        puffer = io.StringIO()
        schreiber = csv.writer(puffer, delimiter=";", lineterminator="\r\n")
        schreiber.writerow([
            "Datum", "Schlepper", "Schlag", "Schlagname", "Start", "Ende", "Dauer gesamt (h)",
            "Arbeitszeit (h)", "davon Standzeit (h)", "Pause (h)", "Fahrer",
            "Arbeitsgang", "Anbaugerät", "Hinweise", "Bemerkung",
        ])

        h, sicher = _h, _sicher
        for z in _aufbereitet(zeilen):
            schreiber.writerow([
                z["tag"], sicher(z["device"]), sicher(z["schlag_kennung"]),
                sicher(z["schlag_name"]), z["start_text"], z["ende_text"], h(z["brutto_s"]),
                h(z["arbeit_s"]), h(z["stand_s"]), h(z["pause_s"]),
                sicher(z["fahrer"]), sicher(z["arbeitsgang"]), sicher(z["geraet"]),
                sicher(", ".join(z["hinweise"])), sicher(z["bemerkung"]),
            ])
        return Response(
            "﻿" + puffer.getvalue(), media_type="text/csv; charset=utf-8",
            headers={"Content-Disposition": 'attachment; filename="einsaetze.csv"'},
        )

    def _fahrten(von: str | None, bis: str | None, device: str | None) -> list[dict]:
        zeilen = db.lade_fahrten(von, bis, device)
        for z in zeilen:
            z["start_text"] = datetime.fromtimestamp(z["start"], cfg.tz).strftime("%H:%M")
            z["ende_text"] = datetime.fromtimestamp(z["ende"], cfg.tz).strftime("%H:%M")
        return zeilen

    async def fahrten_json(request: Request) -> Response:
        absage = zugang.pruefe(request)
        if absage is not None:
            return absage
        try:
            von, bis = _zeitraum(request)
        except EingabeFehler as exc:
            return _fehler(str(exc))
        return JSONResponse(await run_in_threadpool(
            _fahrten, von, bis, request.query_params.get("device")))

    async def fahrten_csv(request: Request) -> Response:
        absage = zugang.pruefe(request)
        if absage is not None:
            return absage
        try:
            von, bis = _zeitraum(request)
        except EingabeFehler as exc:
            return _fehler(str(exc))
        zeilen = await run_in_threadpool(_fahrten, von, bis, request.query_params.get("device"))
        puffer = io.StringIO()
        schreiber = csv.writer(puffer, delimiter=";", lineterminator="\r\n")
        schreiber.writerow(["Datum", "Schlepper", "Beginn", "Ende", "Fahrzeit (h)",
                            "Standzeit (h)", "Strecke (km)", "Fahrer", "Anbaugerät"])
        for z in zeilen:
            schreiber.writerow([
                z["tag"], _sicher(z["device"]), z["start_text"], z["ende_text"],
                _h(z["fahrzeit_s"]), _h(z["stand_s"]),
                f"{z['strecke_m'] / 1000:.2f}".replace(".", ","),
                _sicher(z["fahrer"]), _sicher(z["geraet"]),
            ])
        return Response(
            "\ufeff" + puffer.getvalue(), media_type="text/csv; charset=utf-8",
            headers={"Content-Disposition": 'attachment; filename="fahrten.csv"'},
        )

    async def neu_auswerten(request: Request) -> Response:
        absage = zugang.pruefe(request, nur_chef=True)
        if absage is not None:
            return absage
        try:
            von, bis = _zeitraum(request)
        except EingabeFehler as exc:
            return _fehler(str(exc))
        anzahl = await run_in_threadpool(hintergrund.plane_zeitraum, von, bis)
        return JSONResponse({"eingeplant": anzahl})

    async def status(request: Request) -> Response:
        absage = zugang.pruefe(request)
        if absage is not None:
            return absage
        return JSONResponse(await run_in_threadpool(hintergrund.status))

    async def beacons(request: Request) -> Response:
        absage = zugang.pruefe(request, nur_chef=request.method == "PUT")
        if absage is not None:
            return absage
        if request.method == "PUT":
            try:
                daten = await request.json()
                eintraege = [
                    {"adresse": str(b["adresse"]).strip(), "typ": str(b["typ"]),
                     "name": str(b["name"]).strip(),
                     "arbeitsgang": str(b.get("arbeitsgang") or "").strip(),
                     "gueltig_ab": str(b.get("gueltig_ab") or "").strip()}
                    for b in daten
                ]
                if any(b["typ"] not in ("fahrer", "geraet") or not b["adresse"] or not b["name"]
                       for b in eintraege):
                    raise ValueError
                for b in eintraege:
                    if b["gueltig_ab"]:
                        date.fromisoformat(b["gueltig_ab"])
                if len({(b["adresse"].lower(), b["gueltig_ab"]) for b in eintraege}) != len(
                        eintraege):
                    raise ValueError
            except (ValueError, KeyError, TypeError):
                return _fehler(
                    'Erwartet wird eine Liste aus {"adresse", "typ": "fahrer"|"geraet", "name"} '
                    "mit eindeutigen Adressen (je Gültigkeitsdatum)."
                )
            await run_in_threadpool(db.setze_beacons, eintraege)
            await run_in_threadpool(hintergrund.plane_zeitraum, None, None)
        return JSONResponse(await run_in_threadpool(db.liste_beacons))

    # -------------------------------------------------------- Oberfläche

    async def oberflaeche(request: Request) -> Response:
        # ansehen dürfen alle, Flächen importieren (POST) nur der Chef
        absage = zugang.pruefe(request, nur_chef=request.method == "POST")
        if absage is not None:
            return absage
        meldung = fehler = None
        if request.method == "POST":
            try:
                ergebnis = await _import_aus_formular(request)
                art = "Vorschau" if ergebnis["vorschau"] else "Import"
                meldung = (
                    f"{art}: {ergebnis['anzahl']} Schläge für {ergebnis['antragsjahr']}, "
                    f"Koordinatensystem {ergebnis['koordinatensystem']}, "
                    f"Kennung aus Feld {ergebnis['feld_kennung'] or '(Zeilennummer)'}, "
                    f"Name aus Feld {ergebnis['feld_name'] or '(wie Kennung)'}. "
                    f"Vorhandene Felder: {', '.join(ergebnis['felder'])}."
                )
            except (EingabeFehler, ShapefileFehler) as exc:
                fehler = str(exc)
        heute = datetime.now(cfg.tz).date()
        von = request.query_params.get("von") or (heute - timedelta(days=13)).isoformat()
        bis = request.query_params.get("bis") or heute.isoformat()
        zeilen = _aufbereitet(await run_in_threadpool(db.lade_einsaetze, von, bis, None))
        manuell = await run_in_threadpool(db.manuelle_tage)
        summen: dict[tuple[str, str, str], dict] = {}
        for z in zeilen:
            z["tag_manuell"] = (z["device"], z["tag"]) in manuell
            s = summen.setdefault(
                (z["schlag_kennung"], z["schlag_name"], z["arbeitsgang"]),
                {"kennung": z["schlag_kennung"], "name": z["schlag_name"],
                 "arbeitsgang": z["arbeitsgang"], "flaeche_ha": z["schlag_flaeche_ha"],
                 "arbeit_s": 0.0, "brutto_s": 0.0, "anzahl": 0})
            s["arbeit_s"] += z["arbeit_s"]
            s["brutto_s"] += z["brutto_s"]
            s["anzahl"] += 1
        for s in summen.values():
            s["h_je_ha"] = s["arbeit_s"] / 3600 / s["flaeche_ha"] if s["flaeche_ha"] else None
        fahrten = await run_in_threadpool(_fahrten, von, bis, None)
        fahrt_summen: dict[tuple[str, str], dict] = {}
        for f in fahrten:
            s = fahrt_summen.setdefault((f["tag"], f["device"]), {
                "tag": f["tag"], "device": f["device"], "anzahl": 0, "fahrzeit_s": 0.0,
                "strecke_m": 0.0, "fahrer": set()})
            s["anzahl"] += 1
            s["fahrzeit_s"] += f["fahrzeit_s"]
            s["strecke_m"] += f["strecke_m"]
            if f["fahrer"]:
                s["fahrer"].add(f["fahrer"])
        return VORLAGEN.TemplateResponse(request, "index.html", {
            "einsaetze": zeilen,
            "fahrten": fahrten,
            "fahrt_summen": list(fahrt_summen.values()),
            "fahrzeit_gesamt": sum(f["fahrzeit_s"] for f in fahrten),
            "summen": sorted(summen.values(), key=lambda s: (s["kennung"], s["arbeitsgang"])),
            "schlaege": await run_in_threadpool(db.liste_schlaege),
            "von": von, "bis": bis, "meldung": meldung or request.query_params.get("info"),
            "fehler": fehler,
            "stunden": stunden, "jahr": heute.year, "version": __version__,
            "seite": "uebersicht", "betriebsart": cfg.betriebsart,
            "logger": await run_in_threadpool(_logger_status),
            "neue_daten": await run_in_threadpool(db.tage_mit_neuen_daten),
            "fest_bis": await run_in_threadpool(db.merker, FEST_BIS) or "",
            "heute": heute.isoformat(),
            # auslaufende Pachtverträge sieht nur der Chef
            "pacht_hinweise": await run_in_threadpool(pacht_hinweise, db, heute)
            if (wer := zugang.benutzer(request)) is not None and wer.chef else [],
        })

    def _logger_status() -> list[dict]:
        """Lebenszeichen je Schlepper, damit ein stiller Ausfall im Büro auffällt."""
        jetzt = datetime.now(cfg.tz)
        liste = []
        aktive = {z["name"] for z in db.liste_logger() if z["aktiv"]}
        for device in sorted({*cfg.geraete_schluessel, *aktive, *db.devices()}):
            st = db.logger_status(device)
            for feld in ("letzter_upload", "letzter_punkt"):
                wert = st[feld]
                st[feld + "_text"] = (datetime.fromtimestamp(wert, cfg.tz).strftime(
                    "%d.%m.%Y %H:%M") if wert else "noch nie")
            alter = (jetzt.timestamp() - st["letzter_upload"]) / 86400 if st[
                "letzter_upload"] else None
            st["tage_still"] = int(alter) if alter is not None else None
            st["warnung"] = []
            if alter is None:
                st["warnung"].append("hat noch nie Daten geschickt")
            elif alter > STILL_TAGE:
                st["warnung"].append(f"seit {int(alter)} Tagen keine Daten")
            if st["rtk_anteil"] is not None and st["rtk_anteil"] < 0.7:
                st["warnung"].append("zuletzt überwiegend ohne RTK (SAPOS prüfen)")
            liste.append(st)
        return liste

    app = Starlette(lifespan=lebenszyklus, routes=[
        Route("/", oberflaeche, methods=["GET", "POST"], name="oberflaeche"),
        Route("/health", health),
        Route("/api/v1/logs", logs_hochladen, methods=["POST"]),
        Route("/api/v1/logger/beacons", logger_beacons),
        Route("/api/v1/schlaege", schlaege_liste),
        Route("/api/v1/schlaege/import", schlaege_importieren, methods=["POST"]),
        Route("/api/v1/einsaetze", einsaetze_json),
        Route("/api/v1/einsaetze.csv", einsaetze_csv),
        Route("/api/v1/fahrten", fahrten_json),
        Route("/api/v1/fahrten.csv", fahrten_csv),
        Route("/api/v1/auswertung/neu", neu_auswerten, methods=["POST"]),
        Route("/api/v1/beacons", beacons, methods=["GET", "PUT"]),
        Route("/api/v1/status", status),
        # Aussehen und Schriften: ohne Anmeldung, weil die Anmeldeseite sie braucht
        Mount("/static", StaticFiles(directory=Path(__file__).parent / "static"), name="static"),
        *konten_routen(db, cfg, zugang),
        *schlepper_routen(db, cfg, zugang),
        *kartei_routen(db, cfg, zugang),
        *(avv_routen(db, cfg.avv, zugang, cfg.betriebsart) if cfg.avv is not None else []),
        *buero_routen(db, cfg, hintergrund, zugang),
        *feld_routen(db, cfg, hintergrund, ARBEITSGAENGE, zugang),
    ])
    app.state.hintergrund = hintergrund
    app.state.avv = cfg.avv is not None
    return app

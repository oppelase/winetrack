"""Kontrolle und Korrektur der Auswertung: Karte, Einsätze von Hand, Festschreiben."""

from __future__ import annotations

import math
import re
from datetime import date, datetime, time, timedelta
from urllib.parse import quote

from starlette.concurrency import run_in_threadpool
from starlette.requests import Request
from starlette.responses import JSONResponse, RedirectResponse, Response
from starlette.routing import Route

from . import __version__
from .db import HANDARBEIT, Datenbank
from .dienste import (
    FEST_BIS,
    EingabeFehler,
    Einstellungen,
    _grenzen,
    loesche_einsatz_von_hand,
    speichere_einsatz_von_hand,
    wieder_automatisch,
)
from .hintergrund import Hintergrund
from .ps_dienst import NACHT_MAX_H
from .zugang import VORLAGEN, Zugang, datum_de, stunden

FARBEN = ("#1f77b4", "#d62728", "#2ca02c", "#9467bd", "#ff7f0e", "#17becf", "#8c564b", "#e377c2")
MAX_KARTENPUNKTE = 6000
_NAME = re.compile(r"[A-Za-z0-9_-]{1,40}")


def karten_daten(db: Datenbank, cfg: Einstellungen, device: str, tag: str) -> dict:
    """Fahrspur eines Tages und die Schläge ringsum, fertig umgerechnet für die Zeichnung.

    Gezeichnet wird in Metern (UTM) ohne Hintergrundkarte; so funktioniert die
    Ansicht auch ohne Internet.
    """
    von, bis = _grenzen(tag, cfg)
    gestern = (date.fromisoformat(tag) - timedelta(days=1)).isoformat()
    # Einsätze dieses Tages und der des Vortags, der über Mitternacht bis in diesen Tag reicht
    einsaetze = [e for e in db.lade_einsaetze(gestern, tag, device)
                 if e["tag"] == tag or e["ende"] > von]
    # reicht ein Einsatz über Mitternacht hinaus, zeigt die Karte ihn bis zu seinem Ende
    bis = max([bis, *(e["ende"] + 0.001 for e in einsaetze)])
    punkte = db.lade_punkte(device, von, bis)
    jahr = db.antragsjahr_fuer(date.fromisoformat(tag).year)
    schlaege = db.lade_schlaege(jahr) if jahr is not None else []
    if not punkte:
        return {"leer": True, "einsaetze": []}

    rand = 30.0
    x0, x1 = min(p.e for p in punkte) - rand, max(p.e for p in punkte) + rand
    y0, y1 = min(p.n for p in punkte) - rand, max(p.n for p in punkte) + rand

    def xy(e: float, n: float) -> str:
        return f"{e - x0:.1f},{y1 - n:.1f}"

    flaechen = []
    for s in schlaege:
        sx0, sy0, sx1, sy1 = s._bbox
        if sx1 < x0 or sx0 > x1 or sy1 < y0 or sy0 > y1:
            continue
        pfad = ""
        for poly in s.polygone:
            for ring in (poly.aussen, *poly.loecher):
                pfad += "M" + " L".join(xy(e, n) for e, n in ring) + " Z "
        ecken = [p for poly in s.polygone for p in poly.aussen]
        mx = sum(p[0] for p in ecken) / len(ecken)
        my = sum(p[1] for p in ecken) / len(ecken)
        flaechen.append({"pfad": pfad, "kennung": s.kennung, "name": s.name,
                         "x": round(mx - x0, 1), "y": round(y1 - my, 1)})

    # Jeder Punkt gehört zu einem Einsatz (Index) oder zu keinem (Fahrt, None)
    def einsatz_von(t: float) -> int | None:
        for i, e in enumerate(einsaetze):
            if e["start"] <= t <= e["ende"]:
                return i
        return None

    schritt = max(1, len(punkte) // MAX_KARTENPUNKTE)
    linien: list[dict] = []
    aktuell: list[str] = []
    marke: int | None = None
    letzter = None
    for i, p in enumerate(punkte):
        neu = einsatz_von(p.t)
        luecke = letzter is not None and p.t - letzter.t > cfg.parameter.log_luecke_s
        if aktuell and (neu != marke or luecke):
            if not luecke:
                aktuell.append(xy(p.e, p.n))  # Linien schließen aneinander an
            linien.append({"einsatz": marke, "punkte": " ".join(aktuell)})
            aktuell = []
        if not aktuell or i % schritt == 0 or i == len(punkte) - 1:
            aktuell.append(xy(p.e, p.n))
        marke, letzter = neu, p
    if aktuell:
        linien.append({"einsatz": marke, "punkte": " ".join(aktuell)})

    for i, e in enumerate(einsaetze):
        e["farbe"] = FARBEN[i % len(FARBEN)]
        e["start_text"] = datetime.fromtimestamp(e["start"], cfg.tz).strftime("%H:%M")
        e["ende_text"] = datetime.fromtimestamp(e["ende"], cfg.tz).strftime("%H:%M")
        e["zeit"] = math.ceil(e["start"])
    for linie in linien:
        linie["farbe"] = "#888" if linie["einsatz"] is None else FARBEN[
            linie["einsatz"] % len(FARBEN)]
    breite, hoehe = x1 - x0, y1 - y0
    ohne_rtk = sum(p.q not in (4, 5) for p in punkte) / len(punkte)
    return {
        "leer": False, "breite": round(breite, 1), "hoehe": round(hoehe, 1),
        "schrift": round(max(breite, hoehe) / 55, 1), "flaechen": flaechen, "linien": linien,
        "einsaetze": einsaetze, "punkte": len(punkte), "ohne_rtk": ohne_rtk,
        "beginn": datetime.fromtimestamp(punkte[0].t, cfg.tz).strftime("%H:%M"),
        "schluss": datetime.fromtimestamp(punkte[-1].t, cfg.tz).strftime("%H:%M"),
    }


def feld_routen(db: Datenbank, cfg: Einstellungen, hintergrund: Hintergrund,
                arbeitsgaenge: tuple[str, ...], zugang: Zugang) -> list[Route]:
    geschuetzt = zugang.schutz()

    def seite(request: Request, vorlage: str, werte: dict, status: int = 200) -> Response:
        werte.update(version=__version__, betriebsart=cfg.betriebsart, stunden=stunden)
        return VORLAGEN.TemplateResponse(request, vorlage, werte, status_code=status)

    def heute() -> date:
        return datetime.now(cfg.tz).date()

    def schlepper() -> list[str]:
        return sorted({*cfg.geraete_schluessel, *db.devices()})

    async def formular(request: Request) -> dict[str, str]:
        async with request.form(max_files=0, max_fields=100) as f:
            return {k: str(v).strip() for k, v in f.items()}

    # ----------------------------------------------------------- Karte

    @geschuetzt
    async def karte(request: Request) -> Response:
        q = request.query_params
        tag = q.get("tag") or heute().isoformat()
        date.fromisoformat(tag)
        alle = await run_in_threadpool(schlepper)
        device = q.get("device") or (alle[0] if alle else "")
        daten = await run_in_threadpool(karten_daten, db, cfg, device, tag) if device else {
            "leer": True, "einsaetze": []}
        d = date.fromisoformat(tag)
        return seite(request, "karte.html", {
            "seite": "karte", "k": daten, "tag": tag, "device": device, "schlepper": alle,
            "davor": (d - timedelta(days=1)).isoformat(),
            "danach": (d + timedelta(days=1)).isoformat(),
        })

    # ----------------------------------------------- Einsatz von Hand

    def einsatz_werte(f: dict[str, str], fehler: str | None = None) -> dict:
        try:
            jahr = date.fromisoformat(f.get("datum") or "").year
        except ValueError:
            jahr = heute().year
        fest = db.merker(FEST_BIS) or ""
        return {
            "seite": "uebersicht", "f": f, "fehler": fehler, "handarbeit": HANDARBEIT,
            "festgeschrieben": bool(fest) and (f.get("datum") or "") <= fest,
            "fest_bis": fest,
            "schlepper": [*schlepper(), HANDARBEIT], "arbeitsgaenge": arbeitsgaenge,
            "schlaege": db.schlaege_fuer_auswahl(jahr),
        }

    def pruefe_nicht_festgeschrieben(device: str, tag: date, bisher: int | None) -> None:
        """Festgeschriebene Tage ändert nur der Chef: weder Einsätze von Hand noch neu
        auswerten. Bei einem verschobenen Einsatz zählt auch der Tag, an dem er bisher lag."""
        fest = db.merker(FEST_BIS) or ""
        tage = [tag.isoformat()]
        if bisher is not None:
            alt = db.finde_einsatz(device, bisher)
            if alt is not None:
                tage.append(datetime.fromtimestamp(alt["start"], cfg.tz).date().isoformat())
        if fest and any(t <= fest for t in tage):
            raise EingabeFehler(
                f"Bis {datum_de(fest)} ist festgeschrieben. Diese Tage kann nur der Chef "
                "ändern oder neu auswerten lassen.")

    @geschuetzt
    async def einsatz(request: Request) -> Response:
        if request.method == "GET":
            q = request.query_params
            f = {"device": q.get("device") or HANDARBEIT, "datum": q.get("tag") or
                 heute().isoformat(), "bisher": "", "schlag_id": "", "beginn": "", "ende": "",
                 "fahrer": "", "geraet": "", "arbeitsgang": "", "bemerkung": ""}
            if q.get("zeit", "").isdigit():
                alt = await run_in_threadpool(db.finde_einsatz, f["device"], int(q["zeit"]))
                if alt is None:
                    return JSONResponse({"fehler": "Zu dieser Zeit gibt es keinen Einsatz "
                                         "dieses Schleppers."}, 404)
                start = datetime.fromtimestamp(alt["start"], cfg.tz)
                f.update(
                    bisher=q["zeit"], datum=start.date().isoformat(),
                    schlag_id=str(alt["schlag_id"]), beginn=start.strftime("%H:%M:%S"),
                    ende=datetime.fromtimestamp(alt["ende"], cfg.tz).strftime("%H:%M:%S"),
                    fahrer=alt["fahrer"] or "", geraet=alt["geraet"] or "",
                    arbeitsgang=alt["arbeitsgang"], bemerkung=alt["bemerkung"])
            date.fromisoformat(f["datum"])
            return seite(request, "einsatz.html", await run_in_threadpool(einsatz_werte, f))

        f = await formular(request)
        device, aktion = f.get("device", ""), f.get("aktion", "speichern")
        bisher = int(f["bisher"]) if f.get("bisher", "").isdigit() else None
        try:
            if device != HANDARBEIT and device not in await run_in_threadpool(schlepper):
                raise EingabeFehler("Unbekannter Schlepper.")
            try:
                tag = date.fromisoformat(f.get("datum", ""))
            except ValueError:
                raise EingabeFehler("Bitte ein Datum angeben.") from None
            ich = zugang.benutzer(request)
            if aktion != "gesehen" and not (ich is not None and ich.chef):
                await run_in_threadpool(pruefe_nicht_festgeschrieben, device, tag, bisher)
            if aktion == "automatisch":
                await run_in_threadpool(wieder_automatisch, db, cfg, device, tag.isoformat())
            elif aktion == "gesehen":  # Hinweis auf nachgelieferte Daten ausblenden
                await run_in_threadpool(db.vergiss_neue_daten, device, tag.isoformat())
            elif aktion == "loeschen":
                if bisher is None or not await run_in_threadpool(
                        loesche_einsatz_von_hand, db, cfg, device, bisher):
                    raise EingabeFehler("Der Einsatz wurde nicht gefunden.")
            else:
                if not f.get("schlag_id", "").isdigit():
                    raise EingabeFehler("Bitte einen Schlag auswählen.")
                try:
                    beginn = datetime.combine(tag, time.fromisoformat(f.get("beginn", "")), cfg.tz)
                    ende = datetime.combine(tag, time.fromisoformat(f.get("ende", "")), cfg.tz)
                except ValueError:
                    raise EingabeFehler("Bitte Beginn und Ende als Uhrzeit angeben.") from None
                if ende < beginn:  # Arbeit über Mitternacht: das Ende liegt am Folgetag
                    ende = datetime.combine(tag + timedelta(days=1), ende.time(), cfg.tz)
                    if ende - beginn > timedelta(hours=NACHT_MAX_H):
                        raise EingabeFehler(
                            "Das Ende muss nach dem Beginn liegen (über Mitternacht höchstens "
                            f"{NACHT_MAX_H} Stunden).")
                await run_in_threadpool(lambda: speichere_einsatz_von_hand(
                    db, cfg, device=device, tag=tag.isoformat(), schlag_id=int(f["schlag_id"]),
                    start=beginn.timestamp(), ende=ende.timestamp(), fahrer=f.get("fahrer", ""),
                    geraet=f.get("geraet", ""), arbeitsgang=f.get("arbeitsgang", ""),
                    bemerkung=f.get("bemerkung", ""), bisher=bisher))
        except EingabeFehler as exc:
            daten = await run_in_threadpool(einsatz_werte, f, str(exc))
            return seite(request, "einsatz.html", daten, status=400)
        return RedirectResponse(f"/?von={tag.isoformat()}&bis={tag.isoformat()}", status_code=303)

    # ---------------------------------- neu auswerten und festschreiben

    @zugang.schutz(nur_chef=True)
    async def auswertung(request: Request) -> Response:
        f = await formular(request)
        if f.get("aktion") == "festschreiben":
            bis = f.get("bis", "")
            if bis:
                date.fromisoformat(bis)
            await run_in_threadpool(db.setze_merker, FEST_BIS, bis or None)
            text = (f"Bis {datum_de(bis)} festgeschrieben." if bis else
                    "Festschreibung aufgehoben.")
        else:
            von, ende = f.get("von") or None, f.get("bis") or None
            for wert in (von, ende):
                if wert:
                    date.fromisoformat(wert)
            anzahl = await run_in_threadpool(hintergrund.plane_zeitraum, von, ende)
            text = (f"{anzahl} Tage werden im Hintergrund neu ausgewertet. Festgeschriebene "
                    "und von Hand geänderte Tage bleiben unverändert.")
        return RedirectResponse("/?info=" + quote(text), status_code=303)

    return [
        Route("/karte", karte),
        Route("/einsatz", einsatz, methods=["GET", "POST"]),
        Route("/auswertung", auswertung, methods=["POST"]),
    ]

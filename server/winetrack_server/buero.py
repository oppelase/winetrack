"""Büro-Oberfläche: Pflanzenschutz, Mittel, BBCH-Stand, Beacons und Export."""

from __future__ import annotations

import csv
import io
import json
import math
from datetime import date, datetime, timedelta
from urllib.parse import quote

from starlette.concurrency import run_in_threadpool
from starlette.requests import Request
from starlette.responses import JSONResponse, RedirectResponse, Response
from starlette.routing import Route

from . import __version__, bvl
from .db import PFLANZENSCHUTZ, Datenbank, StatusFehler
from .dienste import Einstellungen
from .hintergrund import Hintergrund
from .pflanzenschutz import EINHEITEN, faktoren_text
from .ps_dienst import (
    ZEILEN_MITTEL,
    Bewertung,
    FormFehler,
    aktualisiere_bvl,
    bewerte,
    bvl_auswahl,
    bvl_hinweise,
    export_datensaetze,
    finde_spritzung,
    formular_aus_anwendung,
    formular_aus_einsatz,
    gruppen_schluessel,
    jahresbilanz,
    leeres_formular,
    mit_uhrzeiten,
    mittel_aus_formular,
    sammel_bewertung,
    speichere,
    waehlbare_mittel,
)
from .sicherung import SicherungsFehler
from .zugang import VORLAGEN, Zugang, stunden

ARBEITSGAENGE = (PFLANZENSCHUTZ, "Mulchen", "Laubarbeit", "Bodenbearbeitung", "Rebschnitt",
                 "Heften", "Lese", "Sonstiges")


def _sicher(text: object) -> str:
    """Verhindert, dass Excel einen Zellinhalt als Formel ausführt."""
    text = "" if text is None else str(text)
    return "'" + text if text[:1] in ("=", "+", "-", "@", "\t", "\r") else text


def buero_routen(db: Datenbank, cfg: Einstellungen, hintergrund: Hintergrund,
                 zugang: Zugang) -> list[Route]:

    def seite(request: Request, vorlage: str, werte: dict, status: int = 200) -> Response:
        werte.update(version=__version__, betriebsart=cfg.betriebsart, stunden=stunden)
        return VORLAGEN.TemplateResponse(request, vorlage, werte, status_code=status)

    def zeitraum(request: Request, tage: int = 365) -> tuple[str, str]:
        heute = datetime.now(cfg.tz).date()
        von = request.query_params.get("von") or (heute - timedelta(days=tage)).isoformat()
        bis = request.query_params.get("bis") or heute.isoformat()
        for wert in (von, bis):
            date.fromisoformat(wert)  # ValueError bei falschem Format
        return von, bis

    async def formular(request: Request) -> dict[str, str]:
        async with request.form(max_files=0, max_fields=200) as f:
            return {k: str(v) for k, v in f.items()}

    geschuetzt = zugang.schutz()

    def wer(request: Request) -> str:
        """Name des angemeldeten Kontos, für die Aufzeichnung von Bestätigung und Storno."""
        ich = zugang.benutzer(request)
        return ich.name if ich else ""

    # ------------------------------------------------------- Übersicht

    @geschuetzt
    async def ps_uebersicht(request: Request) -> Response:
        von, bis = zeitraum(request)
        offen = await run_in_threadpool(db.offene_spritzeinsaetze, von, bis)
        for e in offen:
            e["start_text"] = datetime.fromtimestamp(e["start"], cfg.tz).strftime("%d.%m.%Y %H:%M")
            e["schluessel"], e["zeit"] = gruppen_schluessel(e), math.ceil(e["start"])
        anwendungen = mit_uhrzeiten(
            await run_in_threadpool(db.liste_anwendungen, von, bis), cfg)
        einsaetze = await run_in_threadpool(db.lade_einsaetze, von, bis)
        return seite(request, "pflanzenschutz.html", {
            "seite": "pflanzenschutz", "offen": offen, "von": von, "bis": bis,
            "zeilen": range(1, ZEILEN_MITTEL + 1),
            "mittel": await run_in_threadpool(waehlbare_mittel, db, cfg, set()),
            "ohne_geraet": sum("ohne_geraet" in e["hinweise"].split(",") for e in einsaetze),
            "entwuerfe": [a for a in anwendungen if a["status"] == "entwurf"],
            "bestaetigt": [a for a in anwendungen if a["status"] != "entwurf"],
        })

    # ----------------------------------------------------- Eintrag

    def eintrag_werte(werte: dict[str, str], gesperrt: bool = False) -> dict:
        ausgewaehlt = {int(werte[f"mittel_{i}"]) for i in range(1, ZEILEN_MITTEL + 1)
                       if werte.get(f"mittel_{i}", "").isdigit()}
        mittel = waehlbare_mittel(db, cfg, ausgewaehlt)
        try:
            jahr = date.fromisoformat(werte.get("datum") or "").year
        except ValueError:
            jahr = datetime.now(cfg.tz).year
        return {
            "seite": "pflanzenschutz", "f": werte, "zeilen": range(1, ZEILEN_MITTEL + 1),
            "mittel": mittel, "schlaege": db.schlaege_fuer_auswahl(jahr),
            "gesperrt": gesperrt,
            # für die Berechnung im Browser beim Auswählen eines Mittels
            "mittel_json": json.dumps({m.id: {"grund": m.grundaufwand_je_ha,
                                              "faktoren": [] if m.bio else m.faktoren,
                                              "einheit": m.einheit}
                                       for m in mittel}),
        }

    @geschuetzt
    async def eintrag(request: Request) -> Response:
        if request.method == "GET":
            q = request.query_params
            anwendung = None
            if q.get("id", "").isdigit():
                anwendung = await run_in_threadpool(db.lade_anwendung, int(q["id"]))
                if anwendung is None:
                    return JSONResponse({"fehler": "Eintrag nicht gefunden."}, 404)
                mit_uhrzeiten([anwendung], cfg)
                werte = formular_aus_anwendung(anwendung)
            elif q.get("device") and q.get("zeit", "").isdigit():
                einsatz = await run_in_threadpool(finde_spritzung, db, q["device"], int(q["zeit"]))
                if einsatz is None:
                    return JSONResponse({"fehler": "Zu dieser Zeit gibt es keinen Einsatz "
                                         "dieses Schleppers."}, 404)
                werte = await run_in_threadpool(formular_aus_einsatz, db, cfg, einsatz)
            else:
                werte = leeres_formular()
                werte["datum"] = q.get("datum") or datetime.now(cfg.tz).date().isoformat()
            gesperrt = anwendung is not None and anwendung["status"] != "entwurf"
            daten = await run_in_threadpool(eintrag_werte, werte, gesperrt)
            daten["anwendung"] = anwendung
            if werte["schlag_id"] and not gesperrt:
                try:
                    vorab = await run_in_threadpool(bewerte, db, cfg, werte)
                    daten.update(f=vorab.formular, meldungen=vorab.meldungen,
                                 bbch_hinweis=vorab.bbch_hinweis)
                except FormFehler:
                    pass
            return seite(request, "anwendung.html", daten)

        f = await formular(request)
        aktion = f.get("aktion", "pruefen")
        b: Bewertung | None = None
        try:
            b = await run_in_threadpool(bewerte, db, cfg, f)
            if aktion in ("entwurf", "bestaetigen"):
                neu_id = await run_in_threadpool(speichere, db, b, aktion == "bestaetigen",
                                                 wer(request))
                return RedirectResponse(f"/pflanzenschutz?gespeichert={neu_id}", status_code=303)
        except (FormFehler, StatusFehler) as exc:
            werte = leeres_formular()
            werte.update({k: f.get(k, "") for k in werte})
            daten = await run_in_threadpool(eintrag_werte, werte)
            daten["fehler"] = str(exc)
            if b is not None:  # Formular war lesbar, nur das Bestätigen scheiterte
                daten.update(f=b.formular, meldungen=b.meldungen, bbch_hinweis=b.bbch_hinweis)
            return seite(request, "anwendung.html", daten, status=400)
        daten = await run_in_threadpool(eintrag_werte, b.formular)
        daten.update(meldungen=b.meldungen, bbch_hinweis=b.bbch_hinweis)
        return seite(request, "anwendung.html", daten)

    @geschuetzt
    async def stornieren(request: Request) -> Response:
        f = await formular(request)
        if not f.get("id", "").isdigit():
            return JSONResponse({"fehler": "Eintrag fehlt."}, 400)
        grund = f.get("grund", "").strip()
        anwendung = await run_in_threadpool(db.lade_anwendung, int(f["id"]))
        if anwendung is None:
            return JSONResponse({"fehler": "Eintrag nicht gefunden."}, 404)
        if anwendung["status"] == "bestaetigt" and not grund:
            return JSONResponse({"fehler": "Bitte einen Grund für die Stornierung angeben."}, 400)
        await run_in_threadpool(db.storniere_anwendung, int(f["id"]), grund, wer(request))
        return RedirectResponse("/pflanzenschutz", status_code=303)

    # ------------------------------------------------- Sammelerfassung

    @geschuetzt
    async def sammel(request: Request) -> Response:
        """Eine Tankmischung für mehrere offene Spritzungen: erst prüfen, dann bestätigen."""
        async with request.form(max_files=0, max_fields=2000) as roh:
            auswahl = [str(v) for v in roh.getlist("auswahl")]
            f = {k: str(v) for k, v in roh.items() if k != "auswahl"}
        if not auswahl:
            return JSONResponse({"fehler": "Bitte mindestens einen Einsatz ankreuzen."}, 400)
        if not any(f.get(f"mittel_{i}") for i in range(1, ZEILEN_MITTEL + 1)):
            return JSONResponse({"fehler": "Bitte mindestens ein Mittel auswählen."}, 400)
        ergebnis = await run_in_threadpool(sammel_bewertung, db, cfg, auswahl, f)
        zeilen = []
        gespeichert = entwuerfe = 0
        for gruppe, b, fehler in ergebnis:
            zeile = {"gruppe": gruppe, "schluessel": gruppen_schluessel(gruppe), "fehler": fehler,
                     "meldungen": b.meldungen if b else [], "formular": b.formular if b else {},
                     "start_text": datetime.fromtimestamp(gruppe["start"], cfg.tz).strftime(
                         "%d.%m.%Y %H:%M"),
                     "bestaetigbar": bool(b and b.bestaetigbar), "ergebnis": ""}
            if b is not None and f.get("aktion") == "bestaetigen":
                # Was sich nicht bestätigen lässt, bleibt als Entwurf zum Nacharbeiten liegen.
                try:
                    await run_in_threadpool(speichere, db, b, b.bestaetigbar, wer(request))
                    zeile["ergebnis"] = "bestätigt" if b.bestaetigbar else "als Entwurf gespeichert"
                    gespeichert += b.bestaetigbar
                    entwuerfe += not b.bestaetigbar
                except (FormFehler, StatusFehler) as exc:
                    zeile["fehler"] = str(exc)
            zeilen.append(zeile)
        ausgewaehlt = {int(f[f"mittel_{i}"]) for i in range(1, ZEILEN_MITTEL + 1)
                       if f.get(f"mittel_{i}", "").isdigit()}
        return seite(request, "sammel.html", {
            "seite": "pflanzenschutz", "zeilen": zeilen, "f": f,
            "mittel_zeilen": range(1, ZEILEN_MITTEL + 1),
            "mittel": {str(m.id): m for m in await run_in_threadpool(
                waehlbare_mittel, db, cfg, ausgewaehlt)},
            "fertig": f.get("aktion") == "bestaetigen",
            "gespeichert": gespeichert, "entwuerfe": entwuerfe,
        })

    # ------------------------------------------------------- Bilanz

    @geschuetzt
    async def bilanz(request: Request) -> Response:
        jahr = int(request.query_params.get("jahr") or datetime.now(cfg.tz).year)
        if not 2000 <= jahr <= 2100:
            raise ValueError("Jahr")
        zeilen = await run_in_threadpool(jahresbilanz, db, cfg, jahr)
        if request.url.path.endswith(".csv"):
            puffer = io.StringIO()
            w = csv.writer(puffer, delimiter=";", lineterminator="\r\n")
            w.writerow(["Jahr", "Schlag", "Schlagname", "Anwendungen", "Reinkupfer (kg/ha)",
                        "Letzte Anwendung", "Lese frühestens ab", "Mittel"])
            for z in zeilen:
                w.writerow([jahr, _sicher(z["kennung"]), _sicher(z["name"]), z["anwendungen"],
                            f"{z['kupfer_kg_ha']:.3f}".replace(".", ","), z["letzte"],
                            z["lese_ab"].isoformat() if z["lese_ab"] else "",
                            _sicher(z["mittel_text"])])
            return Response("\ufeff" + puffer.getvalue(), media_type="text/csv; charset=utf-8",
                            headers={"Content-Disposition":
                                     f'attachment; filename="bilanz-{jahr}.csv"'})
        return seite(request, "bilanz.html", {
            "seite": "bilanz", "jahr": jahr, "zeilen": zeilen, "grenze": cfg.kupfer_max_kg_ha,
            "heute": datetime.now(cfg.tz).date(),
        })

    # -------------------------------------------------------- Mittel

    @geschuetzt
    async def mittel_seite(request: Request) -> Response:
        fehler = None
        bearbeiten: dict = {"einheit": "l", "aktiv": True, "bio": cfg.betriebsart == "bio"}
        if request.method == "POST":
            f = await formular(request)
            try:
                m = mittel_aus_formular(f)
                await run_in_threadpool(db.speichere_mittel, m)
                return RedirectResponse("/mittel", status_code=303)
            except (FormFehler, KeyError) as exc:
                fehler = str(exc) if isinstance(exc, FormFehler) else "Mittel nicht gefunden."
                bearbeiten = dict(f, bio=f.get("bio") == "1", aktiv=f.get("aktiv") == "1")
        alle = await run_in_threadpool(db.liste_mittel)
        q = request.query_params.get("id", "")
        if request.method == "GET" and q.isdigit():
            treffer = [m for m in alle if m.id == int(q)]
            if treffer:
                m = treffer[0]
                bearbeiten = {**m.__dict__, "faktoren": faktoren_text(m.faktoren),
                              "zulassung_bis": m.zulassung_bis.isoformat()
                              if m.zulassung_bis else ""}
        # Werte aus dem BVL-Verzeichnis ins Formular übernehmen (neues oder vorhandenes
        # Mittel); gespeichert wird erst mit "Speichern".
        stand = await run_in_threadpool(db.merker, "bvl_stand")
        auswahl = None
        awg_id = request.query_params.get("bvl", "").strip()
        if request.method == "GET" and awg_id:
            auswahl = await run_in_threadpool(bvl_auswahl, db, awg_id)
            if auswahl is None:
                fehler = "Diese Anwendung steht nicht (mehr) im BVL-Verzeichnis."
            else:
                werte = bvl.formular_aus_anwendung(*auswahl, stand)
                if bearbeiten.get("id") and bearbeiten.get("bemerkung"):
                    werte["bemerkung"] = bearbeiten["bemerkung"]  # eigene Notiz behalten
                bearbeiten = {**bearbeiten, **werte}
        suche = request.query_params.get("suche", "").strip()
        treffer_bvl = await run_in_threadpool(db.bvl_suche, suche) if len(suche) >= 2 else []
        return seite(request, "mittel.html", {
            "seite": "mittel", "liste": alle, "m": bearbeiten, "fehler": fehler,
            "einheiten": EINHEITEN, "faktoren_text": faktoren_text,
            "meldung": request.query_params.get("info"),
            "bvl_stand": stand, "bvl_anzahl": await run_in_threadpool(db.bvl_anzahl),
            "suche": suche, "treffer_bvl": treffer_bvl, "auswahl": auswahl,
            "alle": request.query_params.get("alle") == "1",
            "hinweise": await run_in_threadpool(bvl_hinweise, db, cfg, alle),
        }, status=400 if fehler else 200)

    @geschuetzt
    async def bvl_laden(request: Request) -> Response:
        try:
            ergebnis = await run_in_threadpool(aktualisiere_bvl, db, cfg)
        except bvl.BvlFehler as exc:
            return RedirectResponse("/mittel?info=" + quote(f"Nicht geladen: {exc}"),
                                    status_code=303)
        stand = date.fromisoformat(ergebnis["stand"]) if ergebnis["stand"] else None
        text = (f"BVL-Verzeichnis geladen: {ergebnis['anzahl']} zugelassene Mittel mit "
                "Anwendung in der Weinrebe" + (f", Stand {stand:%d.%m.%Y}." if stand else "."))
        return RedirectResponse("/mittel?info=" + quote(text), status_code=303)

    # ---------------------------------------------------------- BBCH

    @geschuetzt
    async def bbch_seite(request: Request) -> Response:
        fehler = None
        if request.method == "POST":
            f = await formular(request)
            try:
                if f.get("aktion") == "loeschen" and f.get("id", "").isdigit():
                    await run_in_threadpool(db.loesche_bbch, int(f["id"]))
                else:
                    tag = date.fromisoformat(f.get("datum", ""))
                    wert = int(f.get("bbch", ""))
                    if not 0 <= wert <= 99:
                        raise ValueError
                    schlag = f.get("schlag_id", "")
                    await run_in_threadpool(
                        db.speichere_bbch, int(schlag) if schlag.isdigit() else None, tag, wert)
                return RedirectResponse("/bbch", status_code=303)
            except ValueError:
                fehler = "Bitte Datum und ein BBCH-Stadium zwischen 0 und 99 angeben."
        heute = datetime.now(cfg.tz).date()
        return seite(request, "bbch.html", {
            "seite": "bbch", "liste": await run_in_threadpool(db.liste_bbch),
            "schlaege": await run_in_threadpool(db.schlaege_fuer_auswahl, heute.year),
            "heute": heute.isoformat(), "fehler": fehler,
        }, status=400 if fehler else 200)

    # -------------------------------------------------------- Beacons

    @zugang.schutz(chef_aendert=True)
    async def beacons_seite(request: Request) -> Response:
        fehler = None
        if request.method == "POST":
            f = await formular(request)
            adresse = f.get("adresse", "").strip().lower()
            ab = f.get("gueltig_ab", "").strip()
            if ab:
                date.fromisoformat(ab)
            if f.get("aktion") == "loeschen" and adresse:
                # ohne Datum (alte Formulare, Schnittstelle): alle Zuordnungen der Adresse
                await run_in_threadpool(db.loesche_beacon, adresse,
                                        ab if "gueltig_ab" in f else None)
                await run_in_threadpool(hintergrund.plane_zeitraum, ab or None, None)
                return RedirectResponse("/beacons", status_code=303)
            typ, name = f.get("typ", ""), f.get("name", "").strip()
            arbeitsgang = f.get("arbeitsgang", "").strip()
            if not adresse or not name or typ not in ("fahrer", "geraet"):
                fehler = "Bitte Adresse, Art und Name angeben."
            else:
                await run_in_threadpool(db.speichere_beacon, adresse, typ, name, arbeitsgang, ab)
                # nur ab dem Gültigkeitstag neu auswerten: ältere Einsätze behalten ihre Namen
                await run_in_threadpool(hintergrund.plane_zeitraum, ab or None, None)
                return RedirectResponse("/beacons", status_code=303)
        return seite(request, "beacons.html", {
            "seite": "beacons", "liste": await run_in_threadpool(db.liste_beacons),
            "arbeitsgaenge": ARBEITSGAENGE, "fehler": fehler,
            "heute": datetime.now(cfg.tz).date().isoformat(),
        }, status=400 if fehler else 200)

    # ------------------------------------------------------- Sicherung

    @geschuetzt
    async def sicherung_jetzt(request: Request) -> Response:
        try:
            await run_in_threadpool(hintergrund.sichere_jetzt)
        except SicherungsFehler as exc:
            return JSONResponse({"fehler": f"Sicherung fehlgeschlagen: {exc}"}, 500)
        return RedirectResponse("/?gesichert=1", status_code=303)

    # --------------------------------------------------------- Export

    async def export_json(request: Request) -> Response:
        absage = zugang.pruefe(request)
        if absage is not None:
            return absage
        try:
            von, bis = request.query_params.get("von"), request.query_params.get("bis")
            for wert in (von, bis):
                if wert:
                    date.fromisoformat(wert)
        except ValueError:
            return JSONResponse({"fehler": "Datum im Format JJJJ-MM-TT angeben."}, 400)
        return JSONResponse(await run_in_threadpool(export_datensaetze, db, cfg, von, bis))

    async def export_csv(request: Request) -> Response:
        absage = zugang.pruefe(request)
        if absage is not None:
            return absage
        try:
            von, bis = request.query_params.get("von"), request.query_params.get("bis")
            for wert in (von, bis):
                if wert:
                    date.fromisoformat(wert)
        except ValueError:
            return JSONResponse({"fehler": "Datum im Format JJJJ-MM-TT angeben."}, 400)
        daten = await run_in_threadpool(export_datensaetze, db, cfg, von, bis)
        puffer = io.StringIO()
        w = csv.writer(puffer, delimiter=";", lineterminator="\r\n")
        w.writerow(["Datum", "Beginn", "Ende", "Anwender", "Schlag", "Schlagname", "FLIK",
                    "Kultur", "EPPO-Code", "BBCH", "Behandelte Fläche (ha)", "Mittel",
                    "Zulassungsnummer", "Aufwandmenge je ha", "Einheit", "Gesamtmenge",
                    "Bemerkung", "Bestätigt", "Bestätigt von"])

        def z(wert: float) -> str:
            return f"{wert:g}".replace(".", ",")

        sicher = _sicher

        for a in daten:
            for m in a["mittel"]:
                w.writerow([
                    a["datum"], a["beginn"], a["ende"], sicher(a["anwender"]), sicher(a["schlag"]),
                    sicher(a["schlagname"]), sicher(a["flik"]), a["kultur"], a["eppo_code"],
                    "" if a["bbch"] is None else a["bbch"], z(a["behandelte_flaeche_ha"]),
                    sicher(m["name"]), sicher(m["zulassungsnummer"]), z(m["aufwand_je_ha"]),
                    m["einheit"], z(m["menge_gesamt"]), sicher(a["bemerkung"]), a["bestaetigt"],
                    sicher(a["bestaetigt_von"]),
                ])
        return Response("﻿" + puffer.getvalue(), media_type="text/csv; charset=utf-8",
                        headers={"Content-Disposition":
                                 'attachment; filename="pflanzenschutz.csv"'})

    return [
        Route("/pflanzenschutz", ps_uebersicht),
        Route("/pflanzenschutz/eintrag", eintrag, methods=["GET", "POST"]),
        Route("/pflanzenschutz/stornieren", stornieren, methods=["POST"]),
        Route("/pflanzenschutz/sammel", sammel, methods=["POST"]),
        Route("/bilanz", bilanz),
        Route("/bilanz.csv", bilanz),
        Route("/mittel", mittel_seite, methods=["GET", "POST"]),
        Route("/mittel/bvl", bvl_laden, methods=["POST"]),
        Route("/bbch", bbch_seite, methods=["GET", "POST"]),
        Route("/beacons", beacons_seite, methods=["GET", "POST"]),
        Route("/sicherung", sicherung_jetzt, methods=["POST"]),
        Route("/api/v1/pflanzenschutz.json", export_json),
        Route("/api/v1/pflanzenschutz.csv", export_csv),
    ]

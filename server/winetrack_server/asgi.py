"""Einstiegspunkt für uvicorn: liest die Konfiguration aus Umgebungsvariablen."""

from __future__ import annotations

import os
import re
from dataclasses import fields
from datetime import time as Uhrzeit
from pathlib import Path

from .app import erzeuge_app
from .auswertung import Parameter
from .avv import AvvAngaben
from .bvl import QUELLE as BVL_QUELLE
from .dienste import Einstellungen
from .flurstuecke import QUELLE as FLURSTUECK_QUELLE
from .pflanzenschutz import BETRIEBSARTEN

_NAME = re.compile(r"[A-Za-z0-9_-]{1,40}")


def lies_geraete(text: str) -> dict[str, str]:
    """Liest ``name1:schluessel1,name2:schluessel2``."""
    geraete = {}
    for teil in filter(None, (t.strip() for t in text.split(","))):
        name, trenner, schluessel = teil.partition(":")
        if not trenner or not _NAME.fullmatch(name) or len(schluessel) < 16:
            raise SystemExit(
                "WINETRACK_GERAETE: erwartet 'name:schluessel' je Logger, Name aus Buchstaben, "
                "Ziffern, - und _, Schlüssel mit mindestens 16 Zeichen."
            )
        geraete[name] = schluessel
    return geraete


def lies_parameter(umgebung: dict[str, str]) -> Parameter:
    """Übernimmt z. B. ``WINETRACK_PUFFER_M=10`` in die Auswertungsparameter."""
    werte = {}
    for feld in fields(Parameter):
        roh = umgebung.get(f"WINETRACK_{feld.name.upper()}")
        if roh:
            try:
                werte[feld.name] = float(roh.replace(",", "."))
            except ValueError:
                raise SystemExit(f"WINETRACK_{feld.name.upper()} muss eine Zahl sein.") from None
    return Parameter(**werte)


def lies_avv(env: dict[str, str]) -> AvvAngaben | None:
    """Vertrag zur Auftragsverarbeitung: nur für Betriebe auf einem fremden Server."""
    if env.get("WINETRACK_AVV", "").strip().lower() not in ("ja", "1", "true"):
        return None
    angaben = {k: env.get(f"WINETRACK_AVV_{k.upper()}", "").strip()
               for k in ("anbieter", "anschrift", "email")}
    if not all(angaben.values()):
        raise SystemExit("WINETRACK_AVV ist eingeschaltet: Bitte WINETRACK_AVV_ANBIETER, "
                         "WINETRACK_AVV_ANSCHRIFT und WINETRACK_AVV_EMAIL eintragen.")
    unter = tuple(t.strip() for t in env.get("WINETRACK_AVV_UNTERAUFTRAEGE", "").split("|")
                  if t.strip())
    return AvvAngaben(unterauftraege=unter, **angaben)


def einstellungen_aus_umgebung(umgebung: dict[str, str] | None = None) -> Einstellungen:
    env = dict(os.environ if umgebung is None else umgebung)
    token = env.get("WINETRACK_ADMIN_TOKEN", "")
    if len(token) < 16:
        raise SystemExit("WINETRACK_ADMIN_TOKEN fehlt oder ist kürzer als 16 Zeichen.")
    betriebsart = env.get("WINETRACK_BETRIEBSART", "konventionell").strip().lower()
    if betriebsart not in BETRIEBSARTEN:
        raise SystemExit("WINETRACK_BETRIEBSART muss 'bio' oder 'konventionell' sein.")
    kupfer_text = env.get("WINETRACK_KUPFER_MAX_KG_HA", "3").strip().replace(",", ".")
    try:
        kupfer_max = float(kupfer_text) if kupfer_text else None
    except ValueError:
        raise SystemExit("WINETRACK_KUPFER_MAX_KG_HA muss eine Zahl sein.") from None
    tage_text = env.get("WINETRACK_ROHDATEN_TAGE", "").strip()
    try:
        rohdaten_tage = int(tage_text) if tage_text else None
    except ValueError:
        raise SystemExit("WINETRACK_ROHDATEN_TAGE muss eine ganze Zahl sein.") from None
    if rohdaten_tage is not None and rohdaten_tage < 30:
        raise SystemExit("WINETRACK_ROHDATEN_TAGE muss mindestens 30 sein (leer = nie löschen).")
    sicherung_text = env.get("WINETRACK_SICHERUNG", "/sicherung").strip()
    try:
        sicherung_uhrzeit = Uhrzeit.fromisoformat(env.get("WINETRACK_SICHERUNG_UHRZEIT", "02:30"))
        sicherung_tage = int(env.get("WINETRACK_SICHERUNG_TAGE", "30"))
        sicherung_monate = int(env.get("WINETRACK_SICHERUNG_MONATE", "36"))
        if sicherung_tage < 1 or sicherung_monate < 0:
            raise ValueError
    except ValueError:
        raise SystemExit("WINETRACK_SICHERUNG_UHRZEIT (SS:MM), _TAGE (ab 1) oder _MONATE "
                         "(ab 0) ist ungültig.") from None
    return Einstellungen(
        sicherung_verzeichnis=Path(sicherung_text) if sicherung_text else None,
        sicherung_uhrzeit=sicherung_uhrzeit,
        sicherung_tage=sicherung_tage,
        sicherung_monate=sicherung_monate,
        rohdaten_tage=rohdaten_tage,
        betriebsart=betriebsart,
        kupfer_max_kg_ha=kupfer_max,
        daten_verzeichnis=Path(env.get("WINETRACK_DATEN", "/data")),
        geraete_schluessel=lies_geraete(env.get("WINETRACK_GERAETE", "")),
        admin_token=token,
        zeitzone=env.get("WINETRACK_ZEITZONE", "Europe/Berlin"),
        parameter=lies_parameter(env),
        bvl_quelle=env.get("WINETRACK_BVL_QUELLE", "").strip() or BVL_QUELLE,
        avv=lies_avv(env),
        flurstueck_quelle=env.get("WINETRACK_FLURSTUECK_QUELLE", "").strip() or FLURSTUECK_QUELLE,
    )


def pruefe_schreibrecht(ordner: Path | None) -> None:
    """Bricht mit verständlicher Meldung ab, wenn ein Ordner nicht beschreibbar ist."""
    if ordner is None:
        return
    try:
        ordner.mkdir(parents=True, exist_ok=True)
        probe = ordner / ".schreibprobe"
        probe.write_text("ok")
        probe.unlink()
    except OSError as exc:
        raise SystemExit(
            f"Der Ordner {ordner} ist nicht beschreibbar ({exc}). Auf dem Server einmalig "
            "ausführen:  sudo chown -R 10001 data sicherung") from None


def app():  # uvicorn --factory
    cfg = einstellungen_aus_umgebung()
    pruefe_schreibrecht(cfg.daten_verzeichnis)
    pruefe_schreibrecht(cfg.sicherung_verzeichnis)
    return erzeuge_app(cfg)

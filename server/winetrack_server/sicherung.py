"""Datensicherung der Datenbank.

Die Sicherung nutzt die Sicherungsfunktion von SQLite und ist damit auch bei
laufendem Betrieb in sich stimmig. Jede Kopie wird vor dem Ablegen geprüft
(``PRAGMA integrity_check``) und komprimiert. Behalten werden alle Sicherungen
der letzten Tage und darüber hinaus die erste jedes Monats.

Prüfen einer Sicherungsdatei von Hand::

    python -m winetrack_server.sicherung pruefen /sicherung/winetrack_2026-11-11_023000.sqlite.gz
"""

from __future__ import annotations

import gzip
import logging
import os
import re
import shutil
import sqlite3
import sys
import tempfile
from dataclasses import dataclass
from datetime import date, datetime
from pathlib import Path

log = logging.getLogger(__name__)

_NAME = re.compile(r"^winetrack_(\d{4}-\d{2}-\d{2})_(\d{6})\.sqlite\.gz$")


class SicherungsFehler(RuntimeError):
    pass


@dataclass
class Sicherung:
    pfad: Path
    zeitpunkt: datetime  # Ortszeit laut Dateiname
    groesse: int


def liste(ziel: Path) -> list[Sicherung]:
    """Vorhandene Sicherungen, älteste zuerst."""
    if not ziel.is_dir():
        return []
    ergebnis = []
    for pfad in ziel.iterdir():
        treffer = _NAME.match(pfad.name)
        if treffer and pfad.is_file():
            zeit = datetime.strptime(f"{treffer.group(1)}_{treffer.group(2)}", "%Y-%m-%d_%H%M%S")
            ergebnis.append(Sicherung(pfad, zeit, pfad.stat().st_size))
    return sorted(ergebnis, key=lambda s: s.zeitpunkt)


def letzte(ziel: Path) -> Sicherung | None:
    vorhanden = liste(ziel)
    return vorhanden[-1] if vorhanden else None


def _pruefe_datei(pfad: Path) -> dict[str, int]:
    """Prüft eine unkomprimierte Datenbankdatei und zählt die wichtigsten Inhalte."""
    con = sqlite3.connect(f"file:{pfad}?mode=ro", uri=True)
    try:
        ergebnis = con.execute("PRAGMA integrity_check").fetchone()[0]
        if ergebnis != "ok":
            raise SicherungsFehler(f"Die Sicherung ist beschädigt: {ergebnis}")
        zaehlung = {}
        for tabelle in ("schlaege", "punkte", "ps_anwendungen", "mittel"):
            try:
                zeile = con.execute(f"SELECT COUNT(*) FROM {tabelle}").fetchone()
                zaehlung[tabelle] = int(zeile[0])
            except sqlite3.OperationalError:
                zaehlung[tabelle] = 0
        return zaehlung
    except sqlite3.DatabaseError as exc:
        raise SicherungsFehler(f"Die Sicherung ist keine lesbare Datenbank: {exc}") from exc
    finally:
        con.close()


def erstelle(datenbank: Path, ziel: Path, jetzt: datetime | None = None) -> Sicherung:
    """Sichert die Datenbank nach ``ziel`` und prüft die Kopie."""
    jetzt = jetzt or datetime.now()
    ziel.mkdir(parents=True, exist_ok=True)
    name = f"winetrack_{jetzt:%Y-%m-%d_%H%M%S}.sqlite.gz"
    with tempfile.TemporaryDirectory(dir=ziel, prefix=".arbeit_") as arbeit:
        kopie = Path(arbeit) / "kopie.sqlite"
        quelle = sqlite3.connect(datenbank)
        try:
            ablage = sqlite3.connect(kopie)
            try:
                quelle.backup(ablage)
            finally:
                ablage.close()
        finally:
            quelle.close()
        _pruefe_datei(kopie)
        gepackt = Path(arbeit) / name
        with open(kopie, "rb") as ein, gzip.open(gepackt, "wb", compresslevel=6) as aus:
            shutil.copyfileobj(ein, aus)
        with open(gepackt, "rb") as datei:
            os.fsync(datei.fileno())
        os.replace(gepackt, ziel / name)  # erst die fertige, geprüfte Datei wird sichtbar
    pfad = ziel / name
    log.info("Datensicherung erstellt: %s", pfad)
    return Sicherung(pfad, jetzt.replace(microsecond=0), pfad.stat().st_size)


def pruefe(pfad: Path) -> dict[str, int]:
    """Entpackt eine Sicherung zur Probe und prüft sie."""
    with tempfile.TemporaryDirectory() as arbeit:
        kopie = Path(arbeit) / "pruefung.sqlite"
        try:
            with gzip.open(pfad, "rb") as ein, open(kopie, "wb") as aus:
                shutil.copyfileobj(ein, aus)
        except (OSError, EOFError) as exc:
            raise SicherungsFehler(f"Die Sicherung lässt sich nicht entpacken: {exc}") from exc
        return _pruefe_datei(kopie)


def raeume_auf(ziel: Path, behalten_tage: int, behalten_monate: int,
               heute: date | None = None) -> list[Path]:
    """Löscht alte Sicherungen; die jüngste bleibt in jedem Fall erhalten."""
    heute = heute or date.today()
    vorhanden = liste(ziel)
    if not vorhanden:
        return []
    behalten = {vorhanden[-1].pfad}
    erste_im_monat: dict[tuple[int, int], Sicherung] = {}
    for s in vorhanden:
        if (heute - s.zeitpunkt.date()).days < behalten_tage:
            behalten.add(s.pfad)
        erste_im_monat.setdefault((s.zeitpunkt.year, s.zeitpunkt.month), s)
    for (jahr, monat), s in erste_im_monat.items():
        if (heute.year - jahr) * 12 + (heute.month - monat) < behalten_monate:
            behalten.add(s.pfad)
    geloescht = []
    for s in vorhanden:
        if s.pfad not in behalten:
            s.pfad.unlink()
            geloescht.append(s.pfad)
    return geloescht


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    if len(argv) == 2 and argv[0] == "pruefen":
        try:
            zaehlung = pruefe(Path(argv[1]))
        except SicherungsFehler as exc:
            print(f"FEHLER: {exc}")
            return 1
        print("Sicherung in Ordnung: " + ", ".join(f"{k} {v}" for k, v in zaehlung.items()))
        return 0
    print("Aufruf: python -m winetrack_server.sicherung pruefen <datei.sqlite.gz>")
    return 2


if __name__ == "__main__":
    raise SystemExit(main())

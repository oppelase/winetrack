"""Arbeiten im Hintergrund: Neuauswertung vorgemerkter Tage und nächtliche Sicherung.

Ein einzelner Thread arbeitet die Warteschlange in der Datenbank ab. Weil die
Warteschlange in der Datenbank liegt, geht nach einem Neustart nichts verloren.
"""

from __future__ import annotations

import logging
import sqlite3
import threading
import time
from datetime import datetime
from pathlib import Path

from . import sicherung
from .db import Datenbank
from .dienste import Einstellungen, tage_im_zeitraum, werte_tag_aus

log = logging.getLogger(__name__)


class Hintergrund:
    def __init__(self, db: Datenbank, cfg: Einstellungen, pruef_intervall_s: float = 60.0):
        self._db, self._cfg = db, cfg
        self._intervall = pruef_intervall_s
        self._wecker = threading.Event()
        self._stopp = threading.Event()
        self._sperre_sicherung = threading.Lock()
        self._thread: threading.Thread | None = None
        self.sicherung_fehler: str | None = None

    # --------------------------------------------------------- Steuerung

    def start(self) -> None:
        if self._thread is None:
            self._thread = threading.Thread(target=self._schleife, daemon=True,
                                            name="hintergrund")
            self._thread.start()

    def stoppe(self) -> None:
        self._stopp.set()
        self._wecker.set()
        if self._thread is not None:
            self._thread.join(timeout=60)
            self._thread = None

    def plane(self, auftraege: list[tuple[str, str]]) -> int:
        anzahl = self._db.plane_auswertung(auftraege, time.time())
        self._wecker.set()
        return anzahl

    def plane_zeitraum(self, von: str | None, bis: str | None) -> int:
        return self.plane(tage_im_zeitraum(self._db, self._cfg, von, bis))

    def status(self) -> dict:
        letzte = self.letzte_sicherung()
        return {
            "auswertung_offen": self._db.anzahl_offen(),
            "sicherung_aktiv": self._cfg.sicherung_verzeichnis is not None,
            "letzte_sicherung": letzte.zeitpunkt.isoformat() if letzte else None,
            "sicherung_fehler": self.sicherung_fehler,
            "sicherung_veraltet": self.sicherung_veraltet(),
        }

    # ---------------------------------------------------------- Sicherung

    def letzte_sicherung(self) -> sicherung.Sicherung | None:
        ziel = self._cfg.sicherung_verzeichnis
        return sicherung.letzte(ziel) if ziel else None

    def sicherung_veraltet(self) -> bool:
        """Wahr, wenn die Sicherung eingeschaltet ist, aber älter als zwei Tage."""
        if self._cfg.sicherung_verzeichnis is None:
            return False
        letzte = self.letzte_sicherung()
        alter = self.jetzt() - letzte.zeitpunkt if letzte else None
        return alter is None or alter.total_seconds() > 2 * 86400

    def jetzt(self) -> datetime:
        """Ortszeit ohne Zeitzonenangabe, wie in den Dateinamen der Sicherungen."""
        return datetime.now(self._cfg.tz).replace(tzinfo=None)

    def sichere_jetzt(self) -> sicherung.Sicherung:
        ziel = self._cfg.sicherung_verzeichnis
        if ziel is None:
            raise sicherung.SicherungsFehler("Die Datensicherung ist nicht eingerichtet.")
        with self._sperre_sicherung:
            try:
                jetzt = self.jetzt()
                ergebnis = sicherung.erstelle(Path(self._db.pfad), ziel, jetzt)
                sicherung.raeume_auf(ziel, self._cfg.sicherung_tage, self._cfg.sicherung_monate,
                                     jetzt.date())
            except (OSError, sqlite3.Error, sicherung.SicherungsFehler) as exc:
                self.sicherung_fehler = f"{self.jetzt():%d.%m.%Y %H:%M}: {exc}"
                log.error("Datensicherung fehlgeschlagen: %s", exc)
                raise sicherung.SicherungsFehler(str(exc)) from exc
            self.sicherung_fehler = None
            return ergebnis

    def _sicherung_faellig(self, jetzt: datetime) -> bool:
        if self._cfg.sicherung_verzeichnis is None:
            return False
        if jetzt.time() < self._cfg.sicherung_uhrzeit:
            return False
        letzte = self.letzte_sicherung()
        return letzte is None or letzte.zeitpunkt.date() < jetzt.date()

    # ------------------------------------------------------------ Schleife

    def arbeite_ab(self) -> int:
        """Rechnet alle vorgemerkten Tage; liefert die Anzahl."""
        erledigt = 0
        while not self._stopp.is_set():
            auftrag = self._db.naechster_auftrag()
            if auftrag is None:
                break
            device, tag, eingeplant = auftrag
            try:
                werte_tag_aus(self._db, self._cfg, device, tag)
            except Exception:  # ein defekter Tag darf die Warteschlange nicht blockieren
                log.exception("Auswertung von %s am %s fehlgeschlagen", device, tag)
            self._db.auftrag_erledigt(device, tag, eingeplant)
            erledigt += 1
        return erledigt

    def _schleife(self) -> None:
        while not self._stopp.is_set():
            try:
                self.arbeite_ab()
                if self._sicherung_faellig(self.jetzt()):
                    try:
                        self.sichere_jetzt()
                    except sicherung.SicherungsFehler:
                        pass  # ist in sicherung_fehler vermerkt; nächster Versuch später
            except Exception:
                log.exception("Fehler im Hintergrund")
            self._wecker.wait(self._intervall)
            self._wecker.clear()

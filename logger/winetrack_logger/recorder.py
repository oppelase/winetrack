"""Schreibt Positionen als JSON-Zeilen und übergibt fertige Dateien an den Upload.

Verzeichnisse unter dem Datenordner:
  offen/        Datei, in die gerade geschrieben wird
  fertig/       abgeschlossene Dateien, die auf den Upload warten
  hochgeladen/  bereits übertragene Dateien (werden nach einigen Tagen gelöscht)

Dateien werden regelmäßig abgeschlossen, damit bei einem Stromausfall höchstens
wenige Sekunden verloren gehen und der Upload in kleinen Stücken läuft.
"""

from __future__ import annotations

import json
import os
import time
import uuid
from collections.abc import Callable
from pathlib import Path
from typing import IO

from .nmea import Position


class Recorder:
    def __init__(
        self,
        daten: Path,
        device: str,
        rotation_s: float = 900.0,
        sync_s: float = 5.0,
        uhr: Callable[[], float] = time.monotonic,
    ) -> None:
        self.device = device
        self.offen = daten / "offen"
        self.fertig = daten / "fertig"
        self.offen.mkdir(parents=True, exist_ok=True)
        self.fertig.mkdir(parents=True, exist_ok=True)
        self._rotation_s, self._sync_s, self._uhr = rotation_s, sync_s, uhr
        self._datei: IO[str] | None = None
        self._pfad: Path | None = None
        self._beginn = self._letzter_sync = 0.0
        self._letztes_t = 0.0
        self.geschrieben = 0
        self.uebernehme_reste()

    def uebernehme_reste(self) -> int:
        """Gibt nach einem Absturz liegengebliebene Dateien für den Upload frei."""
        anzahl = 0
        for pfad in sorted(self.offen.glob("*.jsonl")):
            if pfad.stat().st_size == 0:
                pfad.unlink()
                continue
            os.replace(pfad, self.fertig / pfad.name)
            anzahl += 1
        return anzahl

    def schreibe(self, pos: Position, beacons: list[str] | None = None) -> bool:
        """Schreibt eine Position; doppelte oder rückwärts laufende Zeiten werden ausgelassen."""
        if pos.t <= self._letztes_t:
            return False
        jetzt = self._uhr()
        if self._datei is not None and jetzt - self._beginn >= self._rotation_s:
            self.schliesse()
        datei = self._datei or self._oeffne(pos.t, jetzt)
        satz: dict = {"t": round(pos.t, 3), "lat": round(pos.lat, 8), "lon": round(pos.lon, 8),
                      "q": pos.q}
        if pos.v is not None:
            satz["v"] = round(pos.v, 2)
        if pos.sats is not None:
            satz["s"] = pos.sats
        if pos.hdop is not None:
            satz["h"] = pos.hdop
        if beacons:
            satz["b"] = sorted(beacons)
        datei.write(json.dumps(satz, separators=(",", ":")) + "\n")
        self._letztes_t = pos.t
        self.geschrieben += 1
        if jetzt - self._letzter_sync >= self._sync_s:
            self._sync(datei)
            self._letzter_sync = jetzt
        return True

    def schliesse(self) -> None:
        """Schließt die aktuelle Datei ab und gibt sie für den Upload frei."""
        if self._datei is None or self._pfad is None:
            return
        self._sync(self._datei)
        self._datei.close()
        self._datei = None
        os.replace(self._pfad, self.fertig / self._pfad.name)
        self._pfad = None

    def _oeffne(self, t: float, jetzt: float) -> IO[str]:
        stempel = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime(t))
        self._pfad = self.offen / f"{self.device}_{stempel}_{uuid.uuid4().hex[:8]}.jsonl"
        datei = self._datei = open(self._pfad, "w", encoding="utf-8")
        kopf = {"typ": "kopf", "device": self.device, "version": 1, "start": round(t, 3)}
        datei.write(json.dumps(kopf, separators=(",", ":")) + "\n")
        self._beginn = self._letzter_sync = jetzt
        return datei

    @staticmethod
    def _sync(datei: IO[str]) -> None:
        datei.flush()
        os.fsync(datei.fileno())

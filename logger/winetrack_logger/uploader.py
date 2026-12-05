"""Überträgt fertige Log-Dateien an den Server.

Eine Datei gilt erst als übertragen, wenn der Server sie bestätigt hat. Der
Server erkennt doppelte Inhalte, ein wiederholter Versuch ist also gefahrlos.
"""

from __future__ import annotations

import gzip
import json
import logging
import os
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

log = logging.getLogger(__name__)



class _KeineWeiterleitung(urllib.request.HTTPRedirectHandler):
    """Weiterleitungen nicht folgen: Sonst ginge der Schlüssel des Loggers an eine andere
    Adresse mit. Eine Weiterleitung gilt als Fehler, die Datei bleibt und wird später
    noch einmal gesendet."""

    def redirect_request(self, *args, **kwargs):  # type: ignore[no-untyped-def]
        return None


_OHNE_WEITERLEITUNG = urllib.request.build_opener(_KeineWeiterleitung)

class Uploader:
    def __init__(
        self,
        daten: Path,
        server_url: str,
        device: str,
        api_schluessel: str,
        timeout_s: float = 30.0,
        aufbewahren_tage: float = 14.0,
    ) -> None:
        self.fertig = daten / "fertig"
        self.hochgeladen = daten / "hochgeladen"
        self.abgelehnt = daten / "abgelehnt"
        for ordner in (self.fertig, self.hochgeladen, self.abgelehnt):
            ordner.mkdir(parents=True, exist_ok=True)
        self._url = server_url.rstrip("/") + "/api/v1/logs"
        self._beacon_url = server_url.rstrip("/") + "/api/v1/logger/beacons"
        self._sperre = threading.Lock()  # Upload-Thread und Abschluss senden nie gleichzeitig
        self._device, self._schluessel = device, api_schluessel
        self._timeout, self._aufbewahren_s = timeout_s, aufbewahren_tage * 86400

    def wartend(self) -> int:
        return len(list(self.fertig.glob("*.jsonl")))

    def lade_alle(self) -> tuple[int, int]:
        """Versucht alle wartenden Dateien; liefert (übertragen, weiterhin wartend).

        Beim ersten Netz- oder Serverfehler wird abgebrochen und später neu
        versucht. Vom Server endgültig abgelehnte Dateien wandern nach
        ``abgelehnt/``, damit sie die Warteschlange nicht blockieren.
        """
        with self._sperre:
            uebertragen = 0
            for pfad in sorted(self.fertig.glob("*.jsonl")):
                try:
                    self._sende(pfad)
                except urllib.error.HTTPError as exc:
                    if exc.code in (400, 413):
                        log.error("Server lehnt %s ab (%s); Datei beiseitegelegt",
                                  pfad.name, exc.code)
                        os.replace(pfad, self.abgelehnt / pfad.name)
                        continue
                    log.warning("Upload von %s fehlgeschlagen: HTTP %s", pfad.name, exc.code)
                    break
                except (urllib.error.URLError, OSError, ValueError) as exc:
                    log.warning("Upload von %s fehlgeschlagen: %s", pfad.name, exc)
                    break
                os.replace(pfad, self.hochgeladen / pfad.name)
                uebertragen += 1
            self._raeume_auf()
            return uebertragen, self.wartend()

    def hole_beacons(self) -> list[str] | None:
        """Beacon-Adressen, die am Server eingetragen sind; ``None``, wenn nicht erreichbar."""
        anfrage = urllib.request.Request(
            self._beacon_url, headers={"X-Device": self._device, "X-Api-Key": self._schluessel})
        try:
            with _OHNE_WEITERLEITUNG.open(anfrage, timeout=self._timeout) as antwort:
                adressen = json.loads(antwort.read().decode("utf-8"))["adressen"]
            return [str(a).lower() for a in adressen]
        except (urllib.error.URLError, OSError, ValueError, KeyError, TypeError) as exc:
            log.info("Beacon-Liste nicht abrufbar: %s", exc)
            return None

    def _sende(self, pfad: Path) -> None:
        anfrage = urllib.request.Request(
            self._url,
            data=gzip.compress(pfad.read_bytes()),
            method="POST",
            headers={
                "Content-Type": "application/x-ndjson",
                "Content-Encoding": "identity",
                "X-Device": self._device,
                "X-Api-Key": self._schluessel,
            },
        )
        with _OHNE_WEITERLEITUNG.open(anfrage, timeout=self._timeout) as antwort:
            ergebnis = json.loads(antwort.read().decode("utf-8"))
        if ergebnis.get("status") not in ("ok", "duplikat"):
            raise ValueError(f"unerwartete Antwort: {ergebnis}")
        log.info("%s übertragen: %s", pfad.name, ergebnis)

    def _raeume_auf(self) -> None:
        grenze = time.time() - self._aufbewahren_s
        for pfad in self.hochgeladen.glob("*.jsonl"):
            if pfad.stat().st_mtime < grenze:
                pfad.unlink(missing_ok=True)

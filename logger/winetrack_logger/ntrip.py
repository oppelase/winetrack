"""NTRIP-Client (Version 1): holt RTK-Korrekturdaten, z. B. von SAPOS.

Der Dienst liefert RTCM-Daten, die unverändert an den Empfänger weitergereicht
werden. Netzlösungen (VRS) brauchen regelmäßig die eigene Position als GGA.
"""

from __future__ import annotations

import base64
import logging
import socket
import threading
import time
from collections.abc import Callable

log = logging.getLogger(__name__)


class NtripFehler(Exception):
    pass


class NtripClient:
    def __init__(
        self,
        host: str,
        port: int,
        mountpoint: str,
        benutzer: str,
        passwort: str,
        rtcm_senke: Callable[[bytes], object],
        gga_quelle: Callable[[], str | None],
        gga_intervall_s: float = 10.0,
        timeout_s: float = 15.0,
        wartezeit_max_s: float = 60.0,
    ) -> None:
        self.host, self.port, self.mountpoint = host, port, mountpoint.lstrip("/")
        self._anmeldung = base64.b64encode(f"{benutzer}:{passwort}".encode()).decode()
        self._senke, self._gga = rtcm_senke, gga_quelle
        self._gga_intervall, self._timeout = gga_intervall_s, timeout_s
        self._wartezeit_max = wartezeit_max_s
        self._stopp = threading.Event()
        self.bytes_empfangen = 0
        self.verbunden = False

    def stoppe(self) -> None:
        self._stopp.set()

    def laufe(self) -> None:
        """Hält die Verbindung dauerhaft aufrecht (für einen eigenen Thread)."""
        wartezeit = 1.0
        while not self._stopp.is_set():
            try:
                self._sitzung()
                wartezeit = 1.0
            except (OSError, NtripFehler) as exc:
                log.warning("NTRIP unterbrochen: %s; neuer Versuch in %.0f s", exc, wartezeit)
            self.verbunden = False
            if self._stopp.wait(wartezeit):
                break
            wartezeit = min(self._wartezeit_max, wartezeit * 2)

    def _sitzung(self) -> None:
        with socket.create_connection((self.host, self.port), timeout=self._timeout) as sock:
            anfrage = (
                f"GET /{self.mountpoint} HTTP/1.0\r\n"
                f"Host: {self.host}:{self.port}\r\n"
                "User-Agent: NTRIP winetrack-logger/0.2\r\n"
                f"Authorization: Basic {self._anmeldung}\r\n"
                "\r\n"
            )
            sock.sendall(anfrage.encode("ascii"))
            rest = self._lies_kopf(sock)
            self.verbunden = True
            log.info("NTRIP verbunden mit %s:%s/%s", self.host, self.port, self.mountpoint)
            if rest:
                self._weiter(rest)
            letzte_gga = 0.0
            sock.settimeout(min(1.0, self._timeout))
            letzter_empfang = time.monotonic()
            while not self._stopp.is_set():
                jetzt = time.monotonic()
                if jetzt - letzte_gga >= self._gga_intervall:
                    gga = self._gga()
                    if gga:
                        sock.sendall(gga.strip().encode("ascii") + b"\r\n")
                        letzte_gga = jetzt
                try:
                    daten = sock.recv(4096)
                except TimeoutError:
                    if time.monotonic() - letzter_empfang >= self._timeout:
                        raise NtripFehler("keine Korrekturdaten mehr empfangen") from None
                    continue
                if not daten:
                    raise NtripFehler("Verbindung vom Dienst beendet")
                letzter_empfang = time.monotonic()
                self._weiter(daten)

    def _weiter(self, daten: bytes) -> None:
        self.bytes_empfangen += len(daten)
        self._senke(daten)

    def _lies_kopf(self, sock: socket.socket) -> bytes:
        puffer = b""
        while b"\r\n" not in puffer:
            teil = sock.recv(1024)
            if not teil:
                raise NtripFehler("keine Antwort vom Dienst")
            puffer += teil
            if len(puffer) > 8192:
                raise NtripFehler("ungültige Antwort vom Dienst")
        zeile, _, rest = puffer.partition(b"\r\n")
        status = zeile.decode("latin-1")
        if status.startswith("SOURCETABLE"):
            raise NtripFehler(f"Mountpoint '{self.mountpoint}' unbekannt")
        if " 401" in status:
            raise NtripFehler("Anmeldung abgelehnt (Benutzer/Passwort prüfen)")
        if " 200" not in status:
            raise NtripFehler(f"unerwartete Antwort: {status}")
        if status.startswith("HTTP/"):  # weitere Kopfzeilen bis zur Leerzeile überspringen
            while b"\r\n\r\n" not in b"\r\n" + rest:
                teil = sock.recv(1024)
                if not teil:
                    raise NtripFehler("Antwort unvollständig")
                rest += teil
                if len(rest) > 8192:
                    raise NtripFehler("ungültige Antwort vom Dienst")
            rest = (b"\r\n" + rest).split(b"\r\n\r\n", 1)[1]
        return rest

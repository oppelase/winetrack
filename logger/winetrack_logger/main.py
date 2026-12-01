"""Hauptprogramm des Loggers.

Start:  python -m winetrack_logger.main /etc/winetrack/logger.toml
"""

from __future__ import annotations

import json
import logging
import shlex
import signal
import subprocess
import sys
import threading
import time
from collections.abc import Callable
from typing import Protocol, TypeVar

from .config import Konfig, KonfigFehler, lies
from .geraete import BeaconSpeicher, StatusLed, Zuendung, starte_beacon_suche
from .nmea import Zusammensetzer
from .ntrip import NtripClient
from .recorder import Recorder
from .uploader import Uploader

log = logging.getLogger("winetrack_logger")

RTK = (4, 5)


class Seriell(Protocol):
    def readline(self) -> bytes: ...
    def write(self, daten: bytes) -> int | None: ...


class FehlenderEmpfaenger:
    """Platzhalter, solange der Empfänger beim Start nicht angeschlossen ist.

    Jeder Zugriff schlägt fehl wie bei einem abgezogenen USB-Stecker. Die Hauptschleife
    versucht dann regelmäßig, den echten Empfänger zu öffnen, und überwacht in der
    Zwischenzeit weiter die Zündung.
    """

    def __init__(self, grund: str) -> None:
        self.grund = grund

    def readline(self) -> bytes:
        raise OSError(self.grund)

    def write(self, daten: bytes) -> int | None:
        raise OSError(self.grund)

    def close(self) -> None:
        pass


E = TypeVar("E")


def oeffne_empfaenger(oeffne: Callable[[], E]) -> E | FehlenderEmpfaenger:
    """Öffnet den Empfänger; fehlt er, ohne Abbruch mit einem Platzhalter weitermachen."""
    try:
        return oeffne()
    except OSError as exc:
        return FehlenderEmpfaenger(str(exc))


class Aufzeichnung:
    """Verbindet Empfänger, Beacons und Recorder; ohne Hardware testbar."""

    def __init__(
        self,
        recorder: Recorder,
        beacons: Callable[[], list[str]] = lambda: [],
        uhr: Callable[[], float] = time.monotonic,
    ) -> None:
        self.nmea = Zusammensetzer()
        self._recorder, self._beacons, self._uhr = recorder, beacons, uhr
        self._letzte_position = -1e9
        self._letzte_q = 0

    def verarbeite(self, zeile: bytes) -> bool:
        """Verarbeitet eine Zeile vom Empfänger; ``True``, wenn eine Position geschrieben wurde."""
        try:
            text = zeile.decode("ascii")
        except UnicodeDecodeError:
            return False  # Binärdaten (z. B. UBX) zwischen den NMEA-Sätzen
        pos = self.nmea.verarbeite(text)
        if pos is None:
            return False
        self._letzte_position, self._letzte_q = self._uhr(), pos.q
        return self._recorder.schreibe(pos, self._beacons())

    def zustand(self) -> str:
        if self._uhr() - self._letzte_position > 3.0:
            return "keine"
        return "rtk" if self._letzte_q in RTK else "position"


class Nachlauf:
    """Entscheidet, wann nach dem Ausschalten der Zündung beendet wird."""

    def __init__(self, nachlauf_s: float, uhr: Callable[[], float] = time.monotonic) -> None:
        self._nachlauf, self._uhr = nachlauf_s, uhr
        self._aus_seit: float | None = None

    def beenden(self, zuendung_an: bool) -> bool:
        if zuendung_an:
            self._aus_seit = None
            return False
        if self._aus_seit is None:
            self._aus_seit = self._uhr()
        return self._uhr() - self._aus_seit >= self._nachlauf


def laufe(
    cfg: Konfig,
    seriell: Seriell,
    stopp: threading.Event,
    zuendung: Callable[[], bool] | None = None,
    beacons: Callable[[], list[str]] = lambda: [],
    led: Callable[[str], None] = lambda zustand: None,
    abschluss_versuche: int = 5,
    abschluss_pause_s: float = 10.0,
    neu_oeffnen: Callable[[], Seriell] | None = None,
    beacon_liste: Callable[[list[str]], None] | None = None,
    wartezeit_s: float = 2.0,
) -> bool:
    """Zeichnet auf, bis ``stopp`` gesetzt ist oder die Zündung lange genug aus war.

    Liefert ``True``, wenn wegen der Zündung beendet wurde und sie auch nach dem
    letzten Upload noch aus ist (dann darf der Rechner heruntergefahren werden).

    ``neu_oeffnen`` öffnet den Empfänger nach einem Lesefehler neu (Wackelkontakt,
    USB kurz getrennt). ``beacon_liste`` übernimmt die Beacon-Adressen, die im
    Büro am Server eingetragen sind; sie müssen dann nicht zusätzlich in der
    Konfiguration des Loggers stehen.
    """
    empfaenger = [seriell]  # in einer Liste, damit NTRIP nach dem Neuöffnen den neuen nimmt
    recorder = Recorder(cfg.daten, cfg.device, rotation_s=cfg.rotation_s)
    uploader = Uploader(cfg.daten, cfg.server_url, cfg.device, cfg.api_schluessel)
    aufzeichnung = Aufzeichnung(recorder, beacons)
    nachlauf = Nachlauf(cfg.zuendung.nachlauf_s if cfg.zuendung else 0.0)

    ntrip = None
    if cfg.ntrip:
        ntrip = NtripClient(
            cfg.ntrip.host, cfg.ntrip.port, cfg.ntrip.mountpoint, cfg.ntrip.benutzer,
            cfg.ntrip.passwort, rtcm_senke=lambda daten: empfaenger[0].write(daten),
            gga_quelle=lambda: aufzeichnung.nmea.letzte_gga,
        )
        threading.Thread(target=ntrip.laufe, daemon=True, name="ntrip").start()

    merkdatei = cfg.daten / "beacons.json"

    def beacons_uebernehmen(vom_server: list[str]) -> None:
        if beacon_liste is not None:
            beacon_liste(sorted({a.lower() for a in [*cfg.beacons.adressen, *vom_server]}))

    def beacon_abgleich() -> None:
        """Holt die im Büro eingetragenen Beacons; ohne Netz gilt die zuletzt geholte Liste."""
        if beacon_liste is None:
            return
        adressen = uploader.hole_beacons()
        if adressen is None:
            return
        beacons_uebernehmen(adressen)
        try:
            merkdatei.write_text(json.dumps(adressen))
        except OSError as exc:
            log.warning("Beacon-Liste nicht speicherbar: %s", exc)

    try:
        beacons_uebernehmen([str(a) for a in json.loads(merkdatei.read_text())])
    except (OSError, ValueError, TypeError):
        pass

    def upload_schleife() -> None:
        while True:
            try:
                beacon_abgleich()
            except Exception:
                log.exception("Unerwarteter Fehler beim Abgleich der Beacons")
            if stopp.wait(cfg.upload_intervall_s):
                return
            try:
                uploader.lade_alle()
            except Exception:  # der Upload darf die Aufzeichnung nie beenden
                log.exception("Unerwarteter Fehler beim Upload")

    threading.Thread(target=upload_schleife, daemon=True, name="upload").start()

    wegen_zuendung = False
    gestoert = False
    try:
        while not stopp.is_set():
            try:
                zeile = empfaenger[0].readline()
                if gestoert and zeile:
                    log.info("Empfänger liefert wieder Daten.")
                    gestoert = False
            except OSError as exc:
                if not gestoert:  # nur einmal je Störung melden
                    log.error("Empfänger nicht lesbar: %s", exc)
                gestoert = True
                stopp.wait(wartezeit_s)
                zeile = b""
                if neu_oeffnen is not None and not stopp.is_set():
                    schliessen = getattr(empfaenger[0], "close", None)
                    try:
                        if schliessen:
                            schliessen()
                        empfaenger[0] = neu_oeffnen()
                    except OSError:
                        pass  # noch nicht wieder da: beim nächsten Durchlauf erneut versuchen
            if zeile:
                try:
                    aufzeichnung.verarbeite(zeile)
                except OSError as exc:  # z. B. Speicherkarte voll: weiterlaufen, nicht abstürzen
                    log.error("Position nicht speicherbar: %s", exc)
                    stopp.wait(wartezeit_s)
            led(aufzeichnung.zustand())
            if zuendung is not None and nachlauf.beenden(zuendung()):
                log.info("Zündung aus, Nachlauf abgelaufen: Aufzeichnung wird beendet.")
                wegen_zuendung = True
                break
    finally:
        stopp.set()
        if ntrip:
            ntrip.stoppe()
        try:
            recorder.schliesse()
        except OSError as exc:
            log.error("Datei nicht abschließbar: %s", exc)
        led("keine")
        for versuch in range(abschluss_versuche):
            try:
                _, wartend = uploader.lade_alle()
            except Exception:  # darf das Herunterfahren nie verhindern
                log.exception("Unerwarteter Fehler beim letzten Upload")
                break
            if wartend == 0:
                break
            if versuch < abschluss_versuche - 1:
                time.sleep(abschluss_pause_s)
        else:
            log.warning("Es bleiben Dateien für den nächsten Start liegen.")
    if wegen_zuendung and zuendung is not None and zuendung():
        # Während des letzten Uploads wurde wieder gestartet: nicht herunterfahren,
        # der Dienst wird neu gestartet und zeichnet weiter auf.
        log.info("Zündung ist wieder an: kein Herunterfahren.")
        return False
    return wegen_zuendung


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    if len(argv) != 1:
        print("Aufruf: python -m winetrack_logger.main <konfig.toml>", file=sys.stderr)
        return 2
    try:
        cfg = lies(argv[0])
    except (OSError, KonfigFehler) as exc:
        print(f"Konfiguration nicht lesbar: {exc}", file=sys.stderr)
        return 2

    import serial  # pyserial; erst hier, damit Tests ohne Hardware laufen

    stopp = threading.Event()
    signal.signal(signal.SIGTERM, lambda *_: stopp.set())
    signal.signal(signal.SIGINT, lambda *_: stopp.set())

    zuendung = (Zuendung(cfg.zuendung.pin, cfg.zuendung.halte_pin, cfg.zuendung.aktiv_low)
                if cfg.zuendung else None)
    led = StatusLed(cfg.led_pin) if cfg.led_pin is not None else None
    speicher = BeaconSpeicher(cfg.beacons.adressen, cfg.beacons.rssi_min, cfg.beacons.haltezeit_s)
    starte_beacon_suche(speicher)  # die Adressen können auch erst vom Server kommen

    def oeffne():
        return serial.Serial(cfg.gnss_port, cfg.gnss_baud, timeout=1.0, write_timeout=2.0)

    # Fehlt der Empfänger beim Start, nicht abbrechen: Die Zündung (Stromausfall an der
    # USV) muss trotzdem überwacht werden, sonst fährt der Rechner nie herunter.
    seriell = oeffne_empfaenger(oeffne)
    try:
        wegen_zuendung = laufe(
            cfg, seriell, stopp,
            zuendung=zuendung.an if zuendung else None,
            beacons=speicher.aktuelle,
            led=led.setze if led else (lambda zustand: None),
            neu_oeffnen=oeffne,
            beacon_liste=speicher.setze_erlaubt,
        )
    finally:
        seriell.close()
    if wegen_zuendung and cfg.zuendung and cfg.zuendung.herunterfahren:
        subprocess.run(shlex.split(cfg.zuendung.herunterfahren), check=False)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

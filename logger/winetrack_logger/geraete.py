"""Anbindung der Hardware: Beacons (Bluetooth), Zündung und Status-LED (GPIO).

Die Hardware-Bibliotheken (bleak, gpiozero) werden erst bei Bedarf geladen,
damit der Logger auch ohne sie läuft und die Logik ohne Hardware testbar ist.
"""

from __future__ import annotations

import asyncio
import logging
import threading
import time

log = logging.getLogger(__name__)


class BeaconSpeicher:
    """Merkt sich, welche bekannten Beacons zuletzt in der Nähe waren.

    Ein Beacon gilt ``haltezeit_s`` lang als anwesend, nachdem er zuletzt gehört wurde.
    Die Zeit ist bewusst ein Vielfaches seines Sendeabstands (ab Werk meist wenige
    Sekunden): Ein angebautes Gerät bleibt lange am Schlepper, und einzelne verpasste
    Aussendungen dürfen es nicht aus der Aufzeichnung fallen lassen.

    Es werden ausschließlich die in der Konfiguration eingetragenen Adressen
    gespeichert; fremde Bluetooth-Geräte (z. B. Telefone von Passanten) werden
    verworfen.
    """

    def __init__(self, adressen: list[str], rssi_min: int = -85, haltezeit_s: float = 60.0):
        self._erlaubt = {a.lower() for a in adressen}
        self._rssi_min, self._haltezeit = rssi_min, haltezeit_s
        self._gesehen: dict[str, float] = {}
        self._sperre = threading.Lock()

    def setze_erlaubt(self, adressen: list[str]) -> None:
        """Ersetzt die Liste der bekannten Beacons (z. B. nach dem Abgleich mit dem Server)."""
        erlaubt = {a.lower() for a in adressen}
        with self._sperre:
            self._erlaubt = erlaubt
            self._gesehen = {a: t for a, t in self._gesehen.items() if a in erlaubt}

    def melde(self, adresse: str, rssi: int, jetzt: float | None = None) -> None:
        adresse = adresse.lower()
        if rssi < self._rssi_min:
            return
        with self._sperre:
            if adresse in self._erlaubt:
                self._gesehen[adresse] = time.monotonic() if jetzt is None else jetzt

    def aktuelle(self, jetzt: float | None = None) -> list[str]:
        jetzt = time.monotonic() if jetzt is None else jetzt
        with self._sperre:
            return sorted(a for a, t in self._gesehen.items() if jetzt - t <= self._haltezeit)


def starte_beacon_suche(speicher: BeaconSpeicher) -> threading.Thread | None:
    """Startet die Bluetooth-Suche im Hintergrund; ``None``, wenn bleak fehlt."""
    try:
        from bleak import BleakScanner
    except ImportError:
        log.warning("bleak ist nicht installiert; Beacons werden nicht erfasst.")
        return None

    async def suche() -> None:
        def gefunden(geraet, daten) -> None:
            speicher.melde(geraet.address, daten.rssi)

        while True:
            try:
                async with BleakScanner(detection_callback=gefunden):
                    await asyncio.sleep(3600)
            except Exception as exc:  # Bluetooth-Fehler dürfen das Logging nie beenden
                log.warning("Bluetooth-Suche unterbrochen: %s", exc)
                await asyncio.sleep(30)

    thread = threading.Thread(target=lambda: asyncio.run(suche()), daemon=True, name="beacons")
    thread.start()
    return thread


class Zuendung:
    """Liest das Zündsignal und hält optional die eigene Stromversorgung."""

    def __init__(self, pin: int, halte_pin: int | None = None, aktiv_low: bool = False) -> None:
        from gpiozero import DigitalInputDevice, OutputDevice

        if aktiv_low:
            # Der Pin wird von der Platine getrieben; "an" ist der Pegel auf Masse.
            self._eingang = DigitalInputDevice(pin, pull_up=None, active_state=False)
        else:
            self._eingang = DigitalInputDevice(pin, pull_up=False)
        self._halten = OutputDevice(halte_pin, initial_value=True) if halte_pin else None

    def an(self) -> bool:
        return bool(self._eingang.value)


class StatusLed:
    """Dauerlicht = RTK-Lösung, Blinken = Position ohne RTK, aus = keine Position."""

    def __init__(self, pin: int) -> None:
        from gpiozero import LED

        self._led = LED(pin)
        self._zustand = ""

    def setze(self, zustand: str) -> None:
        if zustand == self._zustand:
            return
        self._zustand = zustand
        if zustand == "rtk":
            self._led.on()
        elif zustand == "position":
            self._led.blink(on_time=0.5, off_time=0.5)
        else:
            self._led.off()

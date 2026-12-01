"""Der Logger gegen die echten Hardware-Bibliotheken in den festgeschriebenen Versionen.

Die Pins sind simuliert und es wird kein Bluetooth-Gerät angesprochen. Geprüft ist damit,
dass die Aufrufe des Loggers zu den Bibliotheken passen, nicht die Verdrahtung am Schlepper.
"""

import inspect
import re
from pathlib import Path

import pytest

WURZEL = Path(__file__).parents[2]


def _versionen(datei: Path) -> dict[str, str]:
    return dict(re.findall(r"^([A-Za-z0-9_-]+)==(\S+)", datei.read_text(), re.M))


def test_versionen_sind_festgeschrieben_und_stimmen_ueberein():
    logger = _versionen(WURZEL / "logger" / "requirements.txt")
    assert set(logger) == {"pyserial", "bleak", "gpiozero", "lgpio"}
    assert ">=" not in (WURZEL / "logger" / "requirements.txt").read_text().split("# Nur")[1]
    tests = _versionen(WURZEL / "requirements-dev.txt")
    # getestet wird mit genau den Versionen, die auf dem Pi installiert werden
    assert {n: tests[n] for n in ("bleak", "gpiozero")} == {
        n: logger[n] for n in ("bleak", "gpiozero")}


@pytest.fixture
def pins(monkeypatch):
    gpiozero = pytest.importorskip("gpiozero")
    from gpiozero.pins.mock import MockFactory

    fabrik = MockFactory()
    monkeypatch.setattr(gpiozero.Device, "pin_factory", fabrik)
    yield fabrik
    fabrik.reset()


def test_zuendung_und_haltepin_mit_gpiozero(pins):
    from winetrack_logger.geraete import Zuendung

    normal = Zuendung(12, halte_pin=25)
    assert pins.pin(25).state == 1          # hält die Stromversorgung
    pins.pin(12).drive_high()
    assert normal.an() is True
    pins.pin(12).drive_low()
    assert normal.an() is False

    usv = Zuendung(6, aktiv_low=True)       # z. B. X728: Pin auf Masse = Strom da
    pins.pin(6).drive_low()
    assert usv.an() is True
    pins.pin(6).drive_high()
    assert usv.an() is False


def test_status_led_mit_gpiozero(pins):
    from winetrack_logger.geraete import StatusLed

    led = StatusLed(17)
    led.setze("rtk")
    assert pins.pin(17).state == 1
    led.setze("position")                   # blinkt
    led.setze("keine")
    assert pins.pin(17).state == 0


def test_bluetooth_suche_passt_zu_bleak():
    bleak = pytest.importorskip("bleak")
    from bleak.backends.device import BLEDevice
    from bleak.backends.scanner import AdvertisementData

    assert "detection_callback" in inspect.signature(bleak.BleakScanner.__init__).parameters
    assert hasattr(bleak.BleakScanner, "__aenter__") and hasattr(bleak.BleakScanner, "__aexit__")
    # der Logger liest geraet.address und daten.rssi
    assert "address" in inspect.signature(BLEDevice.__init__).parameters
    assert "rssi" in AdvertisementData._fields

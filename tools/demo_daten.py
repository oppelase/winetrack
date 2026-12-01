"""Erzeugt Demodaten zum Ausprobieren des Servers ohne Hardware.

Aufruf (im Projektordner):  python tools/demo_daten.py
Ergebnis im Ordner demo/: schlaege.zip (drei Flächen) und fahrt.jsonl (ein Arbeitstag).
"""

from __future__ import annotations

import sys
import time
from pathlib import Path

WURZEL = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(WURZEL / "server"), str(WURZEL / "logger"), str(WURZEL)]

from testhilfen import RING_A, RING_B, RING_C, Spur  # noqa: E402
from winetrack_server.shapefile_io import schreibe_zip  # noqa: E402


def main() -> None:
    ziel = WURZEL / "demo"
    ziel.mkdir(exist_ok=True)
    (ziel / "schlaege.zip").write_bytes(schreibe_zip([
        ([RING_A], {"SCHLAGNR": "12", "SCHLAGBEZ": "Am Berg"}),
        ([RING_B], {"SCHLAGNR": "13", "SCHLAGBEZ": "Im Tal"}),
        ([RING_C], {"SCHLAGNR": "20", "SCHLAGBEZ": "Hinterm Wald"}),
    ]))
    # Gestern 07:00 UTC: Anfahrt, Schlag 12 mit Nachfüllen, Mittagspause mit Zündung aus,
    # Wechsel auf den Nachbarschlag 13, danach Schlag 20 und Heimfahrt.
    start = (int(time.time()) // 86400 - 1) * 86400 + 7 * 3600
    spur = Spur(-300, -300, t=float(start))
    spur.beacons = ("aa:bb:cc:00:00:01", "aa:bb:cc:00:00:02")
    spur.fahre(10, -4, v=5).bearbeite(10, 40)
    spur.fahre(40, -60, v=3).stehe(150).fahre(42, -4, v=3).bearbeite(42, 70)
    spur.fahre(70, 100).aus(45 * 60)
    spur.bearbeite(72, 98)
    spur.bearbeite(102, 150)
    spur.fahre(150, -50, v=5).fahre(1010, -50, v=5).bearbeite(1010, 1050)
    spur.fahre(1050, -50, v=5).fahre(-300, -300, v=5)
    (ziel / "fahrt.jsonl").write_bytes(spur.jsonl())
    print(f"Geschrieben: {ziel / 'schlaege.zip'} und {ziel / 'fahrt.jsonl'} "
          f"({len(spur.daten)} Punkte)")


if __name__ == "__main__":
    main()

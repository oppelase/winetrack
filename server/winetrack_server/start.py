"""Start im Container: macht den Datenordner beschreibbar und gibt dann die root-Rechte ab.

Docker legt eingebundene Ordner (``./data``, ``./sicherung``) auf dem Rechner als root an. Der
Server läuft aber bewusst nicht als root und könnte dort nichts schreiben. Deshalb
startet der Container als root, übergibt die Ordner an den Benutzer ``winetrack`` und
wechselt erst dann zu ihm.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

BENUTZER = 10001


def bereite_vor(daten: Path, uid: int = BENUTZER, gid: int = BENUTZER) -> None:
    """Übergibt den Datenordner samt Inhalt an den Benutzer des Servers (nur als root)."""
    daten.mkdir(parents=True, exist_ok=True)
    if os.geteuid() != 0:
        return
    for pfad in (daten, *daten.rglob("*")):
        # Verknüpfungen nie verfolgen: Sonst könnte der Server über eine Verknüpfung im
        # Datenordner beim nächsten Start (als root) eine fremde Datei übernehmen.
        if pfad.is_symlink():
            continue
        if pfad.lstat().st_uid != uid:
            os.chown(pfad, uid, gid, follow_symlinks=False)


def gib_rechte_ab(uid: int = BENUTZER, gid: int = BENUTZER) -> None:
    if os.geteuid() != 0:
        return
    os.setgroups([])
    os.setgid(gid)
    os.setuid(uid)


def main() -> None:
    bereite_vor(Path(os.environ.get("WINETRACK_DATEN", "/data")))
    sicherung = os.environ.get("WINETRACK_SICHERUNG", "/sicherung").strip()
    if sicherung:
        bereite_vor(Path(sicherung))
    gib_rechte_ab()
    # --proxy-headers: Caddy davor reicht die echte Absenderadresse weiter
    os.execvp("uvicorn", ["uvicorn", "winetrack_server.asgi:app", "--factory",
                          "--host", "0.0.0.0", "--port", "8080",
                          "--proxy-headers", "--forwarded-allow-ips", "*", *sys.argv[1:]])


if __name__ == "__main__":
    main()

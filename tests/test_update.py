"""Automatisches Update der Betriebe (mehrbetrieb/update.sh) gegen echte Git-Ablagen."""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path

SKRIPT = Path(__file__).parents[1] / "mehrbetrieb" / "update.sh"


def git(ordner: Path, *argumente: str) -> str:
    return subprocess.run(["git", "-C", str(ordner), *argumente], check=True,
                          capture_output=True, text=True).stdout.strip()


def lege_ablage_an(tmp_path: Path) -> tuple[Path, Path]:
    """Eine Ablage auf GitHub (bare) und ihre Kopie auf dem Server."""
    quelle, ablage, server = tmp_path / "quelle", tmp_path / "ablage.git", tmp_path / "server"
    (quelle / "mehrbetrieb").mkdir(parents=True)
    shutil.copy(SKRIPT, quelle / "mehrbetrieb" / "update.sh")
    (quelle / ".gitignore").write_text("mehrbetrieb/.letztes-update\n")
    git(quelle.parent, "init", "-q", "-b", "main", str(quelle))
    for k, w in (("user.name", "Test"), ("user.email", "test@example.org")):
        git(quelle, "config", k, w)
    git(quelle, "add", "-A")
    git(quelle, "commit", "-q", "-m", "erster Stand")
    subprocess.run(["git", "clone", "-q", "--bare", str(quelle), str(ablage)], check=True)
    subprocess.run(["git", "clone", "-q", str(ablage), str(server)], check=True)
    git(quelle, "remote", "add", "origin", str(ablage))
    return quelle, server


def neuer_stand(quelle: Path, name: str) -> None:
    (quelle / name).write_text(name)
    git(quelle, "add", "-A")
    git(quelle, "commit", "-q", "-m", name)
    git(quelle, "push", "-q", "origin", "main")


def update(server: Path, protokoll: Path, ergebnis: int = 0) -> subprocess.CompletedProcess:
    verwalten = protokoll.parent / "verwalten"  # Ersatz für verwalten.py: schreibt nur mit
    verwalten.write_text(f"#!{sys.executable}\nimport sys\n"
                         f"open({str(protokoll)!r}, 'a').write(' '.join(sys.argv[1:]) + '\\n')\n"
                         f"sys.exit({ergebnis})\n")
    verwalten.chmod(0o755)
    return subprocess.run(["sh", str(server / "mehrbetrieb" / "update.sh")], text=True,
                          capture_output=True,
                          env={**os.environ, "WINETRACK_VERWALTEN": str(verwalten)})


def aufrufe(protokoll: Path) -> int:
    return len(protokoll.read_text().splitlines()) if protokoll.exists() else 0


def test_update_nur_bei_neuem_stand(tmp_path):
    quelle, server = lege_ablage_an(tmp_path)
    protokoll = tmp_path / "aufrufe"
    # beim ersten Lauf gibt es noch keinen eingespielten Stand: einmal aktualisieren
    assert update(server, protokoll).returncode == 0 and aufrufe(protokoll) == 1
    assert "Kein neuer Stand" in update(server, protokoll).stdout and aufrufe(protokoll) == 1

    neuer_stand(quelle, "neu.txt")
    lauf = update(server, protokoll)
    assert lauf.returncode == 0 and "Update fertig" in lauf.stdout
    assert aufrufe(protokoll) == 2 and protokoll.read_text().endswith("aktualisieren\n")
    assert (server / "neu.txt").exists()  # der Code auf dem Server ist auf dem neuen Stand
    assert (server / "mehrbetrieb" / ".letztes-update").read_text().strip() == git(
        quelle, "rev-parse", "HEAD")


def test_fehlgeschlagenes_update_wird_wiederholt(tmp_path):
    quelle, server = lege_ablage_an(tmp_path)
    protokoll = tmp_path / "aufrufe"
    update(server, protokoll)
    neuer_stand(quelle, "neu.txt")
    assert update(server, protokoll, ergebnis=1).returncode != 0
    # der nächste Lauf versucht es noch einmal, obwohl der Code schon da ist
    assert update(server, protokoll).returncode == 0 and aufrufe(protokoll) == 3
    assert "Kein neuer Stand" in update(server, protokoll).stdout and aufrufe(protokoll) == 3


def test_timer_laeuft_nach_der_sicherung():
    ordner = Path(__file__).parents[1] / "mehrbetrieb" / "systemd"
    timer = (ordner / "winetrack-update.timer").read_text()
    assert "OnCalendar=Tue 04:30" in timer and "Persistent=true" in timer
    assert "ExecStart=/opt/wine-track/mehrbetrieb/update.sh" in (
        ordner / "winetrack-update.service").read_text()
    assert os.access(SKRIPT, os.X_OK)

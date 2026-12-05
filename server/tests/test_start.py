"""Start im Container: Der Datenordner gehört danach dem Benutzer des Servers."""

import os

import pytest

from winetrack_server.asgi import einstellungen_aus_umgebung
from winetrack_server.start import bereite_vor


def test_datenordner_wird_angelegt_und_als_root_uebergeben(tmp_path):
    daten = tmp_path / "data"
    (daten / "roh").mkdir(parents=True)
    (daten / "roh" / "x.gz").write_bytes(b"")
    bereite_vor(daten, uid=12345, gid=12345)
    erwartet = 12345 if os.geteuid() == 0 else os.getuid()  # ohne root bleibt alles, wie es ist
    assert {p.stat().st_uid for p in (daten, daten / "roh", daten / "roh" / "x.gz")} == {erwartet}
    bereite_vor(tmp_path / "neu" / "data", uid=12345, gid=12345)
    assert (tmp_path / "neu" / "data").is_dir()


def test_loeschfrist_fuer_rohdaten_aus_umgebung(tmp_path):
    basis = {"WINETRACK_ADMIN_TOKEN": "x" * 16, "WINETRACK_DATEN": str(tmp_path)}
    assert einstellungen_aus_umgebung(basis).rohdaten_tage is None
    assert einstellungen_aus_umgebung({**basis, "WINETRACK_ROHDATEN_TAGE": "730"}).rohdaten_tage == 730
    for falsch in ("7", "viele"):
        with pytest.raises(SystemExit):
            einstellungen_aus_umgebung({**basis, "WINETRACK_ROHDATEN_TAGE": falsch})


@pytest.mark.skipif(os.geteuid() != 0, reason="nur als root sinnvoll")
def test_verknuepfungen_im_datenordner_werden_nicht_verfolgt(tmp_path):
    """Sonst könnte der Server über eine Verknüpfung beim nächsten Start (als root) eine
    fremde Datei übernehmen."""
    fremd = tmp_path / "fremd.txt"
    fremd.write_text("gehört root")
    daten = tmp_path / "data"
    daten.mkdir()
    (daten / "verknuepfung").symlink_to(fremd)
    (daten / "ordner-verknuepfung").symlink_to(tmp_path, target_is_directory=True)
    bereite_vor(daten, uid=12345, gid=12345)
    assert fremd.stat().st_uid == 0 and tmp_path.stat().st_uid == 0
    assert daten.stat().st_uid == 12345

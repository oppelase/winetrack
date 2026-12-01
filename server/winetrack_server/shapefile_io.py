"""Liest Polygon-Shapefiles (z. B. FIONA-Export) ohne Fremdbibliotheken.

Unterstützt werden die Geometrietypen Polygon, PolygonZ und PolygonM sowie die
Koordinatensysteme ETRS89/UTM 32N (EPSG:25832, auch mit Zonenkennung als
EPSG:4647) und geografische Koordinaten (ETRS89/WGS84). Gauß-Krüger wird
bewusst abgelehnt, weil dafür eine Datumsumrechnung nötig wäre.

Die Schreibfunktion dient Tests und Demodaten.
"""

from __future__ import annotations

import io
import re
import struct
import zipfile
from dataclasses import dataclass

from .geo import Polygon, Ring, polygone_aus_ringen, utm_vorwaerts

_POLYGON_TYPEN = {5, 15, 25}
MAX_ENTPACKT = 200 * 1024 * 1024


class ShapefileFehler(ValueError):
    """Das Shapefile ist unvollständig, beschädigt oder nicht unterstützt."""


@dataclass
class Datensatz:
    polygone: list[Polygon]  # in EPSG:25832
    attribute: dict[str, object]


@dataclass
class Shapefile:
    felder: list[str]
    datensaetze: list[Datensatz]
    krs: str


def lies_zip(daten: bytes) -> Shapefile:
    """Liest ein gezipptes Shapefile (.shp, .dbf, optional .prj und .cpg)."""
    try:
        archiv = zipfile.ZipFile(io.BytesIO(daten))
    except zipfile.BadZipFile as exc:
        raise ShapefileFehler("Die Datei ist kein gültiges ZIP-Archiv.") from exc
    teile: dict[str, bytes] = {}
    with archiv:
        if sum(i.file_size for i in archiv.infolist()) > MAX_ENTPACKT:
            raise ShapefileFehler("Das Archiv ist entpackt zu groß.")
        shp_namen = [n for n in archiv.namelist() if n.lower().endswith(".shp")]
        if len(shp_namen) != 1:
            raise ShapefileFehler(
                f"Das Archiv muss genau eine .shp-Datei enthalten (gefunden: {len(shp_namen)})."
            )
        stamm = shp_namen[0][:-4].lower()
        for name in archiv.namelist():
            klein = name.lower()
            if klein[:-4] == stamm and klein[-4:] in (".shp", ".dbf", ".prj", ".cpg"):
                teile[klein[-3:]] = archiv.read(name)
    if "dbf" not in teile:
        raise ShapefileFehler("Im Archiv fehlt die .dbf-Datei mit den Attributen.")
    kodierung = _kodierung(teile.get("cpg"))
    return lies(teile["shp"], teile["dbf"], teile.get("prj", b"").decode("latin-1"), kodierung)


def lies(shp: bytes, dbf: bytes, prj: str = "", kodierung: str = "utf-8") -> Shapefile:
    formen = _lies_shp(shp)
    felder, zeilen = _lies_dbf(dbf, kodierung)
    if len(formen) != len(zeilen):
        raise ShapefileFehler(
            f".shp ({len(formen)} Flächen) und .dbf ({len(zeilen)} Zeilen) passen nicht zusammen."
        )
    beispiel = next((r[0] for ringe in formen for r in ringe if r), None)
    krs, umrechnung = _erkenne_krs(prj, beispiel)
    datensaetze = []
    for ringe, attribute in zip(formen, zeilen, strict=True):
        ringe_utm = [[umrechnung(x, y) for x, y in ring] for ring in ringe]
        datensaetze.append(Datensatz(polygone_aus_ringen(ringe_utm), attribute))
    return Shapefile(felder=felder, datensaetze=datensaetze, krs=krs)


# --------------------------------------------------------------------- .shp

def _lies_shp(daten: bytes) -> list[list[Ring]]:
    if len(daten) < 100 or struct.unpack(">i", daten[:4])[0] != 9994:
        raise ShapefileFehler("Die .shp-Datei hat keinen gültigen Kopf.")
    formen: list[list[Ring]] = []
    pos = 100
    while pos + 8 <= len(daten):
        _, laenge_worte = struct.unpack(">ii", daten[pos:pos + 8])
        inhalt = daten[pos + 8:pos + 8 + 2 * laenge_worte]
        pos += 8 + 2 * laenge_worte
        if len(inhalt) < 4:
            raise ShapefileFehler("Die .shp-Datei ist abgeschnitten.")
        typ = struct.unpack("<i", inhalt[:4])[0]
        if typ == 0:  # Null-Form: Datensatz ohne Geometrie
            formen.append([])
            continue
        if typ not in _POLYGON_TYPEN:
            raise ShapefileFehler(
                f"Geometrietyp {typ} wird nicht unterstützt, erwartet werden Flächen (Polygone)."
            )
        try:
            n_teile, n_punkte = struct.unpack("<ii", inhalt[36:44])
            starts = list(struct.unpack(f"<{n_teile}i", inhalt[44:44 + 4 * n_teile]))
            basis = 44 + 4 * n_teile
            koord = struct.unpack(f"<{2 * n_punkte}d", inhalt[basis:basis + 16 * n_punkte])
        except struct.error as exc:
            raise ShapefileFehler("Die .shp-Datei ist beschädigt.") from exc
        punkte = list(zip(koord[0::2], koord[1::2], strict=True))
        starts.append(n_punkte)
        formen.append([punkte[starts[i]:starts[i + 1]] for i in range(n_teile)])
    return formen


# --------------------------------------------------------------------- .dbf

def _lies_dbf(daten: bytes, kodierung: str) -> tuple[list[str], list[dict[str, object]]]:
    if len(daten) < 32:
        raise ShapefileFehler("Die .dbf-Datei ist zu kurz.")
    n_saetze, kopf_laenge, satz_laenge = struct.unpack("<IHH", daten[4:12])
    felder: list[tuple[str, str, int]] = []
    pos = 32
    while pos + 32 <= len(daten) and daten[pos] != 0x0D:
        name = daten[pos:pos + 11].split(b"\x00")[0].decode("latin-1").strip()
        felder.append((name, chr(daten[pos + 11]), daten[pos + 16]))
        pos += 32
    zeilen: list[dict[str, object]] = []
    for i in range(n_saetze):
        anfang = kopf_laenge + i * satz_laenge
        satz = daten[anfang:anfang + satz_laenge]
        if len(satz) < satz_laenge:
            raise ShapefileFehler("Die .dbf-Datei ist abgeschnitten.")
        werte: dict[str, object] = {}
        offset = 1  # erstes Byte ist die Löschmarkierung
        for name, typ, laenge in felder:
            roh = satz[offset:offset + laenge]
            offset += laenge
            werte[name] = _dbf_wert(roh, typ, kodierung)
        zeilen.append(werte)
    return [f[0] for f in felder], zeilen


def _dbf_wert(roh: bytes, typ: str, kodierung: str) -> object:
    try:
        text = roh.decode(kodierung).strip().strip("\x00")
    except UnicodeDecodeError:
        text = roh.decode("latin-1").strip().strip("\x00")
    if typ in ("N", "F"):
        if not text or set(text) <= {"*"}:
            return None
        try:
            return int(text) if re.fullmatch(r"-?\d+", text) else float(text)
        except ValueError:
            return None
    return text


def _kodierung(cpg: bytes | None) -> str:
    if not cpg:
        return "utf-8"
    name = cpg.decode("ascii", "ignore").strip().lower()
    if name in ("utf-8", "utf8", "65001"):
        return "utf-8"
    if name in ("1252", "ansi 1252", "cp1252", "windows-1252"):
        return "cp1252"
    return "latin-1"


# ---------------------------------------------------------------------- KRS

def _parameter(prj: str, name: str) -> float | None:
    treffer = re.search(rf'PARAMETER\["{name}",\s*([-0-9.eE+]+)\]', prj, re.IGNORECASE)
    return float(treffer.group(1)) if treffer else None


def _erkenne_krs(prj: str, beispiel: tuple[float, float] | None):
    """Liefert (Bezeichnung, Funktion (x, y) -> (Ost, Nord) in EPSG:25832)."""
    gross = prj.upper()
    if "PROJCS" in gross:
        meridian = _parameter(prj, "central_meridian")
        ost0 = _parameter(prj, "false_easting")
        massstab = _parameter(prj, "scale_factor")
        if "TRANSVERSE_MERCATOR" in gross and meridian == 9.0 and massstab == 0.9996:
            if ost0 == 500000.0:
                return "ETRS89 / UTM 32N", lambda x, y: (x, y)
            if ost0 == 32500000.0:
                return "ETRS89 / UTM 32N (mit Zonenkennung)", lambda x, y: (x - 32000000.0, y)
        raise ShapefileFehler(
            "Das Koordinatensystem wird nicht unterstützt. Bitte in FIONA bzw. im GIS als "
            "ETRS89 / UTM Zone 32N (EPSG:25832) exportieren."
        )
    if "GEOGCS" in gross:
        return "geografisch (ETRS89/WGS84)", lambda x, y: utm_vorwaerts(y, x)
    # Ohne .prj: anhand der Wertebereiche erkennen
    if beispiel is None:
        return "unbekannt (keine Geometrie)", lambda x, y: (x, y)
    x, y = beispiel
    if abs(x) <= 180 and abs(y) <= 90:
        return "geografisch (ohne .prj angenommen)", lambda x, y: utm_vorwaerts(y, x)
    if 200000 <= x <= 900000 and 5000000 <= y <= 6200000:
        return "ETRS89 / UTM 32N (ohne .prj angenommen)", lambda x, y: (x, y)
    if 32200000 <= x <= 32900000 and 5000000 <= y <= 6200000:
        return "ETRS89 / UTM 32N mit Zonenkennung (ohne .prj angenommen)", (
            lambda x, y: (x - 32000000.0, y)
        )
    raise ShapefileFehler(
        "Das Koordinatensystem ist nicht erkennbar. Bitte die .prj-Datei mit ins ZIP legen."
    )


# ---------------------------------------------------------------- Schreiben

PRJ_UTM32 = (
    'PROJCS["ETRS_1989_UTM_Zone_32N",GEOGCS["GCS_ETRS_1989",DATUM["D_ETRS_1989",'
    'SPHEROID["GRS_1980",6378137.0,298.257222101]],PRIMEM["Greenwich",0.0],'
    'UNIT["Degree",0.0174532925199433]],PROJECTION["Transverse_Mercator"],'
    'PARAMETER["False_Easting",500000.0],PARAMETER["False_Northing",0.0],'
    'PARAMETER["Central_Meridian",9.0],PARAMETER["Scale_Factor",0.9996],'
    'PARAMETER["Latitude_Of_Origin",0.0],UNIT["Meter",1.0]]'
)
PRJ_WGS84 = (
    'GEOGCS["GCS_WGS_1984",DATUM["D_WGS_1984",SPHEROID["WGS_1984",6378137.0,298.257223563]],'
    'PRIMEM["Greenwich",0.0],UNIT["Degree",0.0174532925199433]]'
)


def schreibe_zip(
    flaechen: list[tuple[list[Ring], dict[str, str]]],
    prj: str | None = PRJ_UTM32,
    name: str = "schlaege",
) -> bytes:
    """Erzeugt ein gezipptes Polygon-Shapefile (nur Textattribute)."""
    feldnamen = list(flaechen[0][1].keys()) if flaechen else []
    breite = 40
    shp = bytearray()
    for nummer, (ringe, _) in enumerate(flaechen, start=1):
        punkte = [p for ring in ringe for p in ring]
        xs, ys = [p[0] for p in punkte], [p[1] for p in punkte]
        inhalt = struct.pack("<i4d2i", 5, min(xs), min(ys), max(xs), max(ys),
                             len(ringe), len(punkte))
        start = 0
        for ring in ringe:
            inhalt += struct.pack("<i", start)
            start += len(ring)
        for x, y in punkte:
            inhalt += struct.pack("<2d", x, y)
        shp += struct.pack(">2i", nummer, len(inhalt) // 2) + inhalt
    kopf = struct.pack(">i5i", 9994, 0, 0, 0, 0, 0) + struct.pack(">i", (100 + len(shp)) // 2)
    kopf += struct.pack("<2i8d", 1000, 5, 0, 0, 0, 0, 0, 0, 0, 0)

    dbf = bytearray(struct.pack("<B3BIHH20x", 3, 126, 1, 1, len(flaechen),
                                32 + 32 * len(feldnamen) + 1, 1 + breite * len(feldnamen)))
    for feld in feldnamen:
        dbf += feld.encode("latin-1")[:10].ljust(11, b"\x00") + b"C" + b"\x00" * 4
        dbf += bytes([breite, 0]) + b"\x00" * 14
    dbf += b"\x0d"
    for _, attribute in flaechen:
        dbf += b" "
        for feld in feldnamen:
            dbf += str(attribute[feld]).encode("utf-8")[:breite].ljust(breite, b" ")
    dbf += b"\x1a"

    puffer = io.BytesIO()
    with zipfile.ZipFile(puffer, "w", zipfile.ZIP_DEFLATED) as archiv:
        archiv.writestr(f"{name}.shp", bytes(kopf + shp))
        archiv.writestr(f"{name}.dbf", bytes(dbf))
        archiv.writestr(f"{name}.cpg", "UTF-8")
        if prj:
            archiv.writestr(f"{name}.prj", prj)
    return puffer.getvalue()

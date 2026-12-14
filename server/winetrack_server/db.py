"""SQLite-Datenhaltung.

SQLite genügt für einen Betrieb mit einigen Schleppern problemlos, braucht
keinen eigenen Datenbank-Container und lässt sich durch Kopieren einer Datei
sichern. Die Geometrie liegt als JSON in der Tabelle, gerechnet wird in Python.
"""

from __future__ import annotations

import json
import re
import sqlite3
import time
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import date
from pathlib import Path

import numpy as np

from .auswertung import Einsatz, Fahrt, Punkt, Schlag
from .geo import Polygon
from .pflanzenschutz import BbchEintrag, Historie, Mittel, kupfer_kg_ha

_SCHEMA = """
CREATE TABLE IF NOT EXISTS schlaege (
    id INTEGER PRIMARY KEY,
    kennung TEXT NOT NULL,
    name TEXT NOT NULL,
    antragsjahr INTEGER NOT NULL,
    flaeche_ha REAL NOT NULL,
    geometrie TEXT NOT NULL,
    attribute TEXT NOT NULL,
    UNIQUE (kennung, antragsjahr)
);
CREATE TABLE IF NOT EXISTS uploads (
    id INTEGER PRIMARY KEY,
    device TEXT NOT NULL,
    sha256 TEXT NOT NULL UNIQUE,
    empfangen REAL NOT NULL,
    n_punkte INTEGER NOT NULL,
    n_verworfen INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS punkte (
    device TEXT NOT NULL,
    t REAL NOT NULL,
    lat REAL NOT NULL,
    lon REAL NOT NULL,
    e REAL NOT NULL,
    n REAL NOT NULL,
    q INTEGER NOT NULL,
    v REAL,
    beacons TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (device, t)
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS einsaetze (
    id INTEGER PRIMARY KEY,
    device TEXT NOT NULL,
    tag TEXT NOT NULL,
    schlag_id INTEGER NOT NULL REFERENCES schlaege(id),
    start REAL NOT NULL,
    ende REAL NOT NULL,
    brutto_s REAL NOT NULL,
    pause_s REAL NOT NULL,
    stand_s REAL NOT NULL,
    netto_s REAL NOT NULL,
    fahrer TEXT,
    geraet TEXT,
    hinweise TEXT NOT NULL,
    n_punkte INTEGER NOT NULL,
    arbeitsgang TEXT NOT NULL DEFAULT '',
    manuell INTEGER NOT NULL DEFAULT 0,
    bemerkung TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS einsaetze_tag ON einsaetze (tag, device);
CREATE TABLE IF NOT EXISTS fahrten (
    id INTEGER PRIMARY KEY,
    device TEXT NOT NULL,
    tag TEXT NOT NULL,
    start REAL NOT NULL,
    ende REAL NOT NULL,
    fahrzeit_s REAL NOT NULL,
    stand_s REAL NOT NULL,
    strecke_m REAL NOT NULL,
    fahrer TEXT,
    geraet TEXT
);
CREATE INDEX IF NOT EXISTS fahrten_tag ON fahrten (tag, device);
CREATE TABLE IF NOT EXISTS auswertung_offen (
    device TEXT NOT NULL,
    tag TEXT NOT NULL,
    eingeplant REAL NOT NULL,
    PRIMARY KEY (device, tag)
);
CREATE TABLE IF NOT EXISTS beacons (
    adresse TEXT NOT NULL,
    typ TEXT NOT NULL CHECK (typ IN ('fahrer', 'geraet')),
    name TEXT NOT NULL,
    arbeitsgang TEXT NOT NULL DEFAULT '',
    gueltig_ab TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (adresse, gueltig_ab)
);
CREATE TABLE IF NOT EXISTS manuelle_tage (
    device TEXT NOT NULL,
    tag TEXT NOT NULL,
    neue_daten REAL,
    PRIMARY KEY (device, tag)
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS merker (
    name TEXT PRIMARY KEY,
    wert TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS mittel (
    id INTEGER PRIMARY KEY,
    name TEXT NOT NULL,
    zulassungsnr TEXT NOT NULL DEFAULT '',
    einheit TEXT NOT NULL CHECK (einheit IN ('l', 'kg')),
    grundaufwand_je_ha REAL,
    faktoren TEXT NOT NULL DEFAULT '[]',
    max_anwendungen INTEGER,
    wartezeit_tage INTEGER,
    zulassung_bis TEXT,
    bio INTEGER NOT NULL DEFAULT 0,
    kupfer_g_je_einheit REAL,
    aktiv INTEGER NOT NULL DEFAULT 1,
    bemerkung TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS bbch (
    id INTEGER PRIMARY KEY,
    schlag_id INTEGER REFERENCES schlaege(id),
    datum TEXT NOT NULL,
    bbch INTEGER NOT NULL CHECK (bbch BETWEEN 0 AND 99)
);
CREATE TABLE IF NOT EXISTS ps_anwendungen (
    id INTEGER PRIMARY KEY,
    device TEXT,
    schlag_id INTEGER NOT NULL REFERENCES schlaege(id),
    datum TEXT NOT NULL,
    start REAL NOT NULL,
    ende REAL NOT NULL,
    flaeche_ha REAL NOT NULL,
    anwender TEXT NOT NULL DEFAULT '',
    bbch INTEGER,
    bemerkung TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL CHECK (status IN ('entwurf', 'bestaetigt', 'storniert')),
    erstellt REAL NOT NULL,
    bestaetigt REAL,
    storno_grund TEXT NOT NULL DEFAULT '',
    bestaetigt_von TEXT NOT NULL DEFAULT '',
    storniert REAL,
    storniert_von TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS ps_anwendungen_datum ON ps_anwendungen (datum);
CREATE TABLE IF NOT EXISTS ps_posten (
    id INTEGER PRIMARY KEY,
    anwendung_id INTEGER NOT NULL REFERENCES ps_anwendungen(id) ON DELETE CASCADE,
    mittel_id INTEGER NOT NULL REFERENCES mittel(id),
    name TEXT NOT NULL,
    zulassungsnr TEXT NOT NULL,
    einheit TEXT NOT NULL,
    aufwand_je_ha REAL NOT NULL,
    menge_gesamt REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS benutzer (
    id INTEGER PRIMARY KEY,
    name TEXT NOT NULL,
    schluessel TEXT NOT NULL UNIQUE,
    rolle TEXT NOT NULL CHECK (rolle IN ('chef', 'buero')),
    passwort TEXT NOT NULL,
    aktiv INTEGER NOT NULL DEFAULT 1,
    angelegt REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS bvl_katalog (
    kennr TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    abgelaufen INTEGER NOT NULL,
    daten TEXT NOT NULL
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS sitzungen (
    kennung TEXT PRIMARY KEY,
    benutzer_id INTEGER REFERENCES benutzer(id) ON DELETE CASCADE,
    gueltig_bis REAL NOT NULL,
    token TEXT
) WITHOUT ROWID;
-- Zustimmungen zum Vertrag zur Auftragsverarbeitung: nur anlegen, nie ändern oder löschen
CREATE TABLE IF NOT EXISTS avv_zustimmungen (
    id INTEGER PRIMARY KEY,
    version TEXT NOT NULL,
    text TEXT NOT NULL,
    pruefwert TEXT NOT NULL,
    auftraggeber TEXT NOT NULL,
    anschrift TEXT NOT NULL,
    benutzer_id INTEGER,
    benutzer_name TEXT NOT NULL,
    zeit REAL NOT NULL
);
CREATE TRIGGER IF NOT EXISTS avv_unveraenderlich BEFORE UPDATE ON avv_zustimmungen
BEGIN SELECT RAISE(ABORT, 'Zustimmungen zur Auftragsverarbeitung sind unveränderlich'); END;
CREATE TRIGGER IF NOT EXISTS avv_unloeschbar BEFORE DELETE ON avv_zustimmungen
BEGIN SELECT RAISE(ABORT, 'Zustimmungen zur Auftragsverarbeitung sind unveränderlich'); END;
-- Schlagkartei: Rebflächen aus der Weinbaukartei (je Position auf einem Flurstück eine
-- Zeile), die Umrisse der Flurstücke aus dem Kataster und die Pachtverträge.
CREATE TABLE IF NOT EXISTS rebflaechen (
    id INTEGER PRIMARY KEY,
    gemarkung_nr INTEGER NOT NULL,
    flur INTEGER NOT NULL,
    zaehler INTEGER NOT NULL,
    nenner INTEGER NOT NULL,
    position INTEGER NOT NULL,
    ort TEXT NOT NULL DEFAULT '',
    kataster_m2 INTEGER NOT NULL DEFAULT 0,
    netto_m2 INTEGER NOT NULL DEFAULT 0,
    besitzform INTEGER NOT NULL DEFAULT 1,
    sorte_schluessel INTEGER,
    sorte TEXT NOT NULL DEFAULT '',
    los_nr TEXT NOT NULL DEFAULT '',
    pflanzjahr INTEGER,
    pflanzdatum TEXT NOT NULL DEFAULT '',
    rodungsdatum TEXT NOT NULL DEFAULT '',
    pflanzrecht_bis TEXT NOT NULL DEFAULT '',
    ohne_pflanzrecht INTEGER NOT NULL DEFAULT 0,
    kartei_jahr INTEGER,
    in_kartei INTEGER NOT NULL DEFAULT 1,   -- 0: stand in der letzten Kartei nicht mehr
    -- eigene Angaben des Betriebs, bleiben beim nächsten Einlesen erhalten
    name TEXT NOT NULL DEFAULT '',
    klon TEXT NOT NULL DEFAULT '',
    unterlage TEXT NOT NULL DEFAULT '',
    zeilenbreite_m REAL,
    stockabstand_m REAL,
    erziehung TEXT NOT NULL DEFAULT '',
    bemerkung TEXT NOT NULL DEFAULT '',
    geometrie TEXT,                          -- Teil des Flurstücks; leer: ganzes Flurstück
    UNIQUE (gemarkung_nr, flur, zaehler, nenner, position)
);
CREATE TABLE IF NOT EXISTS flurstuecke (
    gemarkung_nr INTEGER NOT NULL,
    flur INTEGER NOT NULL,
    zaehler INTEGER NOT NULL,
    nenner INTEGER NOT NULL,
    kennzeichen TEXT NOT NULL DEFAULT '',
    gemarkung TEXT NOT NULL DEFAULT '',
    gemeinde TEXT NOT NULL DEFAULT '',
    amtliche_flaeche_m2 REAL,
    geometrie TEXT,
    geladen REAL,
    fehler TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (gemarkung_nr, flur, zaehler, nenner)
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS pachtvertraege (
    id INTEGER PRIMARY KEY,
    verpaechter TEXT NOT NULL,
    anschrift TEXT NOT NULL DEFAULT '',
    telefon TEXT NOT NULL DEFAULT '',
    email TEXT NOT NULL DEFAULT '',
    beginn TEXT NOT NULL DEFAULT '',
    ende TEXT NOT NULL DEFAULT '',
    kuendigung TEXT NOT NULL DEFAULT '',
    pachtpreis TEXT NOT NULL DEFAULT '',
    bemerkung TEXT NOT NULL DEFAULT '',
    datei_name TEXT NOT NULL DEFAULT '',
    datei BLOB,
    angelegt REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS pacht_flurstuecke (
    vertrag_id INTEGER NOT NULL REFERENCES pachtvertraege(id) ON DELETE CASCADE,
    gemarkung_nr INTEGER NOT NULL,
    flur INTEGER NOT NULL,
    zaehler INTEGER NOT NULL,
    nenner INTEGER NOT NULL,
    PRIMARY KEY (vertrag_id, gemarkung_nr, flur, zaehler, nenner)
) WITHOUT ROWID;
-- Wie sich die Arbeitszeit eines Einsatzes auf die Rebflächen verteilt. Der Einsatz selbst
-- bleibt unberührt; verwiesen wird über Schlepper, Beginn, Ende und Schlag, weil Einsätze
-- bei jeder Auswertung neue Nummern bekommen. "stand" ist die Kennung der Umrisse der
-- Rebflächen, "n_punkte" die Zahl der Positionen des Einsatzes, mit denen gerechnet wurde.
CREATE TABLE IF NOT EXISTS einsatz_rebflaechen (
    device TEXT NOT NULL,
    start REAL NOT NULL,
    ende REAL NOT NULL,
    schlag_id INTEGER NOT NULL,
    rebflaeche_id INTEGER NOT NULL,          -- 0: keiner Rebfläche zuzuordnen
    anteil REAL NOT NULL,                    -- Anteil an der Arbeitszeit, zusammen 1
    art TEXT NOT NULL,                       -- gps, ungeteilt oder geschaetzt
    n_punkte INTEGER NOT NULL,
    stand TEXT NOT NULL,
    PRIMARY KEY (device, start, ende, schlag_id, rebflaeche_id)
) WITHOUT ROWID;
-- Logger, die der Chef in der Oberfläche angelegt hat. Vom Schlüssel steht nur der
-- Prüfwert hier. Logger werden nie gelöscht, nur gesperrt: Einsätze hängen am Namen.
CREATE TABLE IF NOT EXISTS logger (
    name TEXT PRIMARY KEY,
    name_klein TEXT NOT NULL UNIQUE,
    pruefwert TEXT NOT NULL,
    aktiv INTEGER NOT NULL DEFAULT 1,
    angelegt REAL NOT NULL,
    schluessel_seit REAL NOT NULL
) WITHOUT ROWID;
CREATE TRIGGER IF NOT EXISTS logger_unloeschbar BEFORE DELETE ON logger
BEGIN SELECT RAISE(ABORT, 'Logger werden nicht gelöscht, nur gesperrt'); END;
"""

# Spalten, die nach der ersten Version hinzugekommen sind: (Tabelle, Spalte, Definition)
_NACHTRAEGE = [
    ("einsaetze", "arbeitsgang", "TEXT NOT NULL DEFAULT ''"),
    ("einsaetze", "manuell", "INTEGER NOT NULL DEFAULT 0"),
    ("einsaetze", "bemerkung", "TEXT NOT NULL DEFAULT ''"),
    # Prüfwert des Zugangs-Tokens, mit dem eine Sitzung ohne Benutzerkonto entstanden ist
    ("sitzungen", "token", "TEXT"),
    # Welches Konto einen Pflanzenschutz-Eintrag bestätigt bzw. storniert hat
    ("ps_anwendungen", "bestaetigt_von", "TEXT NOT NULL DEFAULT ''"),
    ("ps_anwendungen", "storniert", "REAL"),
    ("ps_anwendungen", "storniert_von", "TEXT NOT NULL DEFAULT ''"),
    # Zeitpunkt, zu dem für einen von Hand korrigierten Tag noch Daten eingegangen sind
    ("manuelle_tage", "neue_daten", "REAL"),
    # Von Hand gewählte Rebfläche eines Einsatzes (sonst entscheidet die Fahrspur)
    ("einsaetze", "rebflaeche_id", "INTEGER"),
    # Rebflächen: ökologisch bewirtschaftet, und seit wann die Umstellung läuft (JJJJ-MM-TT)
    ("rebflaechen", "bio", "INTEGER NOT NULL DEFAULT 0"),
    ("rebflaechen", "umstellung_seit", "TEXT NOT NULL DEFAULT ''"),
]

# Kennungen wie "14.0" aus Shapefiles mit Kommazahl als Schlagnummer (einmalige Umstellung)
_KOMMA_NULL = re.compile(r"\d+\.0+")
_MERKER_KENNUNGEN = "kennungen_ohne_komma_null"
_MERKER_MITTERNACHT = "einsaetze_ueber_mitternacht"

PFLANZENSCHUTZ = "Pflanzenschutz"
HANDARBEIT = "Handarbeit"  # "Schlepper" für Einsätze ohne Logger
# Einsätze desselben Schleppers auf demselben Schlag mit höchstens dieser Lücke gehören
# zu einer Spritzung (Nachfüllen am Hof, Einsatz über Mitternacht).
SPRITZ_LUECKE_S = 3 * 3600.0


class StatusFehler(ValueError):
    """Eine bestätigte oder stornierte Anwendung kann nicht mehr geändert werden."""


class Datenbank:
    def __init__(self, pfad: Path | str):
        self.pfad = str(pfad)
        # wird gesetzt, wenn abgeleitete Daten beim Start neu berechnet werden müssen
        self.neu_auswerten_noetig = False
        with self.verbindung() as con:
            spalten = {z["name"] for z in con.execute("PRAGMA table_info(einsaetze)")}
            if "wege_s" in spalten:
                # Version 0.1 rechnete die Anfahrt dem Einsatz zu. Einsätze sind reine
                # Rechenergebnisse aus den Punkten und werden daher neu erzeugt.
                con.execute("DROP TABLE einsaetze")
                self.neu_auswerten_noetig = True
            beacon_spalten = {z["name"] for z in con.execute("PRAGMA table_info(beacons)")}
            if beacon_spalten and "gueltig_ab" not in beacon_spalten:
                # Beacons bekommen ein Gültigkeitsdatum; dafür ändert sich der Schlüssel.
                con.execute("ALTER TABLE beacons RENAME TO beacons_alt")
            con.executescript(_SCHEMA)
            if beacon_spalten and "gueltig_ab" not in beacon_spalten:
                arbeitsgang = "arbeitsgang" if "arbeitsgang" in beacon_spalten else "''"
                con.execute(
                    "INSERT INTO beacons (adresse, typ, name, arbeitsgang, gueltig_ab) "
                    f"SELECT adresse, typ, name, {arbeitsgang}, '' FROM beacons_alt")
                con.execute("DROP TABLE beacons_alt")
            for tabelle, spalte, definition in _NACHTRAEGE:
                spalten = {z["name"] for z in con.execute(f"PRAGMA table_info({tabelle})")}
                if spalte not in spalten:
                    con.execute(f"ALTER TABLE {tabelle} ADD COLUMN {spalte} {definition}")
                    if spalte == "arbeitsgang":  # wird beim Auswerten gefüllt
                        self.neu_auswerten_noetig = True
            self._kennungen_ohne_komma_null(con)
            if not con.execute("SELECT 1 FROM merker WHERE name = ?",
                               (_MERKER_MITTERNACHT,)).fetchone():
                # Einsätze über Mitternacht gehören seit Version 0.4.0 ganz zum Tag ihres
                # Beginns. Dafür einmal alles neu auswerten (festgeschriebene und von Hand
                # korrigierte Tage bleiben, wie sie sind).
                con.execute("INSERT INTO merker (name, wert) VALUES (?, '1')",
                            (_MERKER_MITTERNACHT,))
                self.neu_auswerten_noetig = True

    @staticmethod
    def _kennungen_ohne_komma_null(con: sqlite3.Connection) -> None:
        """Stellt einmalig Kennungen wie "14.0" auf "14" um.

        Bis Version 0.2.0 wurde eine Schlagnummer, die im Shapefile als Kommazahl steht,
        mit ".0" übernommen. Die Schläge behalten ihre ID; Einsätze und Aufzeichnungen
        hängen an der ID und bleiben damit unverändert am selben Schlag.
        """
        if con.execute("SELECT 1 FROM merker WHERE name = ?", (_MERKER_KENNUNGEN,)).fetchone():
            return
        zeilen = con.execute("SELECT id, kennung, antragsjahr FROM schlaege").fetchall()
        belegt = {(z["kennung"], z["antragsjahr"]) for z in zeilen}
        for z in zeilen:
            if not _KOMMA_NULL.fullmatch(z["kennung"]):
                continue
            neu = z["kennung"].split(".")[0]
            if (neu, z["antragsjahr"]) in belegt:
                continue  # die glatte Kennung gibt es in diesem Jahr schon: nichts anfassen
            con.execute("UPDATE schlaege SET kennung = ? WHERE id = ?", (neu, z["id"]))
            belegt.add((neu, z["antragsjahr"]))
        con.execute("INSERT INTO merker (name, wert) VALUES (?, '1')", (_MERKER_KENNUNGEN,))

    @contextmanager
    def verbindung(self) -> Iterator[sqlite3.Connection]:
        con = sqlite3.connect(self.pfad, timeout=30)
        con.row_factory = sqlite3.Row
        con.execute("PRAGMA journal_mode=WAL")
        con.execute("PRAGMA foreign_keys=ON")
        # Gelöschtes (z. B. ein Pachtvertrag) wird in der Datei überschrieben
        con.execute("PRAGMA secure_delete=ON")
        try:
            with con:  # Transaktion: commit bei Erfolg, rollback bei Fehler
                yield con
        finally:
            con.close()

    # ------------------------------------------------------------ Schläge

    def schreibe_schlaege(self, antragsjahr: int, schlaege: list[dict]) -> dict[str, int]:
        """Legt Schläge eines Antragsjahres an oder aktualisiert sie.

        Bestehende Schläge behalten ihre ID, damit vorhandene Einsätze gültig
        bleiben. Schläge, die im neuen Import fehlen, werden nur entfernt, wenn
        weder Einsatz noch Pflanzenschutz-Eintrag noch BBCH-Eintrag an ihnen hängt.
        """
        neu = geaendert = entfernt = 0
        with self.verbindung() as con:
            vorhanden = {
                z["kennung"]: z["id"]
                for z in con.execute(
                    "SELECT id, kennung FROM schlaege WHERE antragsjahr = ?", (antragsjahr,)
                )
            }
            for s in schlaege:
                werte = (
                    s["name"], s["flaeche_ha"],
                    json.dumps([p.als_json() for p in s["polygone"]]),
                    json.dumps(s["attribute"], ensure_ascii=False, default=str),
                )
                if s["kennung"] in vorhanden:
                    con.execute(
                        "UPDATE schlaege SET name=?, flaeche_ha=?, geometrie=?, attribute=? "
                        "WHERE id=?", (*werte, vorhanden.pop(s["kennung"])),
                    )
                    geaendert += 1
                else:
                    con.execute(
                        "INSERT INTO schlaege (name, flaeche_ha, geometrie, attribute, "
                        "kennung, antragsjahr) VALUES (?,?,?,?,?,?)",
                        (*werte, s["kennung"], antragsjahr),
                    )
                    neu += 1
            for schlag_id in vorhanden.values():
                benutzt = con.execute(
                    "SELECT 1 FROM einsaetze WHERE schlag_id = :s UNION ALL "
                    "SELECT 1 FROM ps_anwendungen WHERE schlag_id = :s UNION ALL "
                    "SELECT 1 FROM bbch WHERE schlag_id = :s LIMIT 1", {"s": schlag_id},
                ).fetchone()
                if not benutzt:
                    con.execute("DELETE FROM schlaege WHERE id = ?", (schlag_id,))
                    entfernt += 1
        return {"neu": neu, "aktualisiert": geaendert, "entfernt": entfernt}

    def antragsjahr_fuer(self, jahr: int) -> int | None:
        """Jüngstes Antragsjahr bis ``jahr``, ersatzweise das älteste vorhandene."""
        with self.verbindung() as con:
            jahre = [z[0] for z in con.execute(
                "SELECT DISTINCT antragsjahr FROM schlaege ORDER BY antragsjahr")]
        if not jahre:
            return None
        passend = [j for j in jahre if j <= jahr]
        return passend[-1] if passend else jahre[0]

    def lade_schlaege(self, antragsjahr: int) -> list[Schlag]:
        with self.verbindung() as con:
            zeilen = con.execute(
                "SELECT id, kennung, name, geometrie FROM schlaege WHERE antragsjahr = ? "
                "ORDER BY kennung", (antragsjahr,),
            ).fetchall()
        schlaege = []
        for z in zeilen:
            polygone = [Polygon.aus_json(p) for p in json.loads(z["geometrie"])]
            if polygone:
                schlaege.append(Schlag(z["id"], z["kennung"], z["name"], polygone))
        return schlaege

    def liste_schlaege(self) -> list[dict]:
        with self.verbindung() as con:
            return [dict(z) for z in con.execute(
                "SELECT id, kennung, name, antragsjahr, flaeche_ha FROM schlaege "
                "ORDER BY antragsjahr DESC, kennung")]

    # ------------------------------------------------------------- Punkte

    def upload_bekannt(self, sha256: str) -> bool:
        with self.verbindung() as con:
            return con.execute(
                "SELECT 1 FROM uploads WHERE sha256 = ?", (sha256,)).fetchone() is not None

    def schreibe_upload(
        self, device: str, sha256: str, empfangen: float, zeilen: list[tuple], n_verworfen: int
    ) -> None:
        with self.verbindung() as con:
            con.execute(
                "INSERT INTO uploads (device, sha256, empfangen, n_punkte, n_verworfen) "
                "VALUES (?,?,?,?,?)", (device, sha256, empfangen, len(zeilen), n_verworfen),
            )
            con.executemany(
                "INSERT OR IGNORE INTO punkte (device, t, lat, lon, e, n, q, v, beacons) "
                "VALUES (?,?,?,?,?,?,?,?,?)", zeilen,
            )

    def lade_punkte(self, device: str, von: float, bis: float) -> list[Punkt]:
        with self.verbindung() as con:
            zeilen = con.execute(
                "SELECT t, e, n, q, v, beacons FROM punkte "
                "WHERE device = ? AND t >= ? AND t < ? ORDER BY t", (device, von, bis),
            ).fetchall()
        return [
            Punkt(z["t"], z["e"], z["n"], z["q"], z["v"],
                  tuple(b for b in z["beacons"].split(",") if b))
            for z in zeilen
        ]

    def lade_spur(self, device: str, von: float, bis: float
                  ) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
        """Zeit, Ostwert und Nordwert der Positionen als Zahlenfelder: braucht auch bei sehr
        vielen Positionen wenig Speicher."""
        with self.verbindung() as con:
            werte = np.fromiter(
                (wert for zeile in con.execute(
                    "SELECT t, e, n FROM punkte WHERE device = ? AND t >= ? AND t < ? "
                    "ORDER BY t", (device, von, bis)) for wert in zeile), dtype=float)
        feld = werte.reshape(-1, 3)
        return feld[:, 0], feld[:, 1], feld[:, 2]

    def hat_punkte(self, device: str, von: float, bis: float) -> bool:
        with self.verbindung() as con:
            return con.execute("SELECT 1 FROM punkte WHERE device = ? AND t >= ? AND t < ? "
                               "LIMIT 1", (device, von, bis)).fetchone() is not None

    def spanne_der_ergebnisse(self, device: str, tag: str) -> tuple[float, float] | None:
        """Frühester Beginn und spätestes Ende der Einsätze und Fahrten eines Tages."""
        with self.verbindung() as con:
            z = con.execute(
                "SELECT MIN(start), MAX(ende) FROM (SELECT start, ende FROM einsaetze "
                "WHERE device = :d AND tag = :t UNION ALL SELECT start, ende FROM fahrten "
                "WHERE device = :d AND tag = :t)", {"d": device, "t": tag}).fetchone()
        return (z[0], z[1]) if z and z[0] is not None else None

    def devices(self) -> list[str]:
        with self.verbindung() as con:
            return [z[0] for z in con.execute("SELECT DISTINCT device FROM punkte ORDER BY 1")]

    def stunden_mit_daten(self, device: str) -> list[int]:
        """Stunden (Unix-Zeit / 3600) mit mindestens einem Punkt, für die Tagesbestimmung."""
        with self.verbindung() as con:
            return [int(z[0]) for z in con.execute(
                "SELECT DISTINCT CAST(t / 3600 AS INTEGER) FROM punkte WHERE device = ?",
                (device,))]

    def zeitraum(self, device: str) -> tuple[float, float] | None:
        with self.verbindung() as con:
            z = con.execute(
                "SELECT MIN(t), MAX(t) FROM punkte WHERE device = ?", (device,)).fetchone()
        return (z[0], z[1]) if z and z[0] is not None else None

    # ----------------------------------------------------------- Einsätze

    def ersetze_ergebnis(
        self, device: str, tag: str, einsaetze: list[Einsatz], fahrten: list[Fahrt]
    ) -> bool:
        """Ersetzt Einsätze und Fahrten eines Loggers für einen Tag.

        Liefert ``False`` und ändert nichts, wenn der Tag inzwischen von Hand korrigiert
        wurde. Die Prüfung läuft mit dem Schreiben in einer Transaktion: Eine Auswertung,
        die schon rechnete, als im Büro eine Korrektur gespeichert wurde, darf diese
        Korrektur nicht überschreiben.
        """
        with self.verbindung() as con:
            con.execute("BEGIN IMMEDIATE")  # erst sperren, dann prüfen
            if con.execute("SELECT 1 FROM manuelle_tage WHERE device = ? AND tag = ?",
                           (device, tag)).fetchone():
                return False
            con.execute("DELETE FROM einsaetze WHERE device = ? AND tag = ?", (device, tag))
            con.execute("DELETE FROM fahrten WHERE device = ? AND tag = ?", (device, tag))
            con.executemany(
                "INSERT INTO einsaetze (device, tag, schlag_id, start, ende, brutto_s, pause_s, "
                "stand_s, netto_s, fahrer, geraet, hinweise, n_punkte, arbeitsgang) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                [(device, tag, e.schlag_id, e.start, e.ende, e.brutto_s, e.pause_s, e.stand_s,
                  e.netto_s, e.fahrer, e.geraet, ",".join(e.hinweise), e.n_punkte, e.arbeitsgang)
                 for e in einsaetze],
            )
            self._schreibe_fahrten(con, device, tag, fahrten)
        return True

    @staticmethod
    def _schreibe_fahrten(
        con: sqlite3.Connection, device: str, tag: str, fahrten: list[Fahrt]
    ) -> None:
        con.executemany(
            "INSERT INTO fahrten (device, tag, start, ende, fahrzeit_s, stand_s, strecke_m, "
            "fahrer, geraet) VALUES (?,?,?,?,?,?,?,?,?)",
            [(device, tag, f.start, f.ende, f.fahrzeit_s, f.stand_s, f.strecke_m, f.fahrer,
              f.geraet) for f in fahrten],
        )

    def ersetze_fahrten(self, device: str, tag: str, fahrten: list[Fahrt]) -> None:
        with self.verbindung() as con:
            con.execute("DELETE FROM fahrten WHERE device = ? AND tag = ?", (device, tag))
            self._schreibe_fahrten(con, device, tag, fahrten)

    # ------------------------------------------- von Hand geführte Tage

    def manuelle_tage(self) -> set[tuple[str, str]]:
        """(Schlepper, Tag), die von Hand korrigiert wurden und nicht mehr neu berechnet werden."""
        with self.verbindung() as con:
            return {(z[0], z[1]) for z in con.execute("SELECT device, tag FROM manuelle_tage")}

    def ist_tag_manuell(self, device: str, tag: str) -> bool:
        with self.verbindung() as con:
            return con.execute("SELECT 1 FROM manuelle_tage WHERE device = ? AND tag = ?",
                               (device, tag)).fetchone() is not None

    def setze_tag_manuell(self, device: str, tag: str, manuell: bool = True) -> None:
        with self.verbindung() as con:
            if manuell:
                con.execute("INSERT OR IGNORE INTO manuelle_tage (device, tag) VALUES (?,?)",
                            (device, tag))
            else:
                con.execute("DELETE FROM manuelle_tage WHERE device = ? AND tag = ?",
                            (device, tag))

    def speichere_einsatz(self, einsatz_id: int | None, device: str, tag: str, e: Einsatz,
                          bemerkung: str = "", rebflaeche_id: int | None = None) -> int:
        """Legt einen Einsatz von Hand an oder ändert ihn. Mit ``rebflaeche_id`` zählt seine
        Arbeitszeit ganz für diese Rebfläche."""
        werte = (device, tag, e.schlag_id, e.start, e.ende, e.brutto_s, e.pause_s, e.stand_s,
                 e.netto_s, e.fahrer, e.geraet, ",".join(e.hinweise), e.n_punkte, e.arbeitsgang,
                 bemerkung, rebflaeche_id)
        with self.verbindung() as con:
            if einsatz_id:
                cur = con.execute(
                    "UPDATE einsaetze SET device=?, tag=?, schlag_id=?, start=?, ende=?, "
                    "brutto_s=?, pause_s=?, stand_s=?, netto_s=?, fahrer=?, geraet=?, hinweise=?, "
                    "n_punkte=?, arbeitsgang=?, bemerkung=?, rebflaeche_id=?, manuell=1 "
                    "WHERE id=?",
                    (*werte, einsatz_id))
                if cur.rowcount == 0:
                    raise KeyError(einsatz_id)
                return einsatz_id
            cur = con.execute(
                "INSERT INTO einsaetze (device, tag, schlag_id, start, ende, brutto_s, pause_s, "
                "stand_s, netto_s, fahrer, geraet, hinweise, n_punkte, arbeitsgang, bemerkung, "
                "rebflaeche_id, manuell) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,1)", werte)
            return int(cur.lastrowid or 0)

    def einsaetze_im_zeitraum(self, device: str, start: float, ende: float) -> list[dict]:
        """Einsätze eines Schleppers, die sich mit dem Zeitraum überschneiden."""
        with self.verbindung() as con:
            return [dict(z) for z in con.execute(
                f"{self._EINSATZ_SQL} WHERE e.device = ? AND e.start < ? AND e.ende > ? "
                "ORDER BY e.start", (device, ende, start))]

    def merke_neue_daten(self, device: str, tag: str, zeit: float) -> None:
        """Vermerkt, dass für einen von Hand korrigierten Tag noch Daten gekommen sind."""
        with self.verbindung() as con:
            con.execute("UPDATE manuelle_tage SET neue_daten = ? WHERE device = ? AND tag = ?",
                        (zeit, device, tag))

    def vergiss_neue_daten(self, device: str, tag: str) -> None:
        with self.verbindung() as con:
            con.execute("UPDATE manuelle_tage SET neue_daten = NULL "
                        "WHERE device = ? AND tag = ?", (device, tag))

    def tage_mit_neuen_daten(self) -> list[dict]:
        with self.verbindung() as con:
            return [dict(z) for z in con.execute(
                "SELECT device, tag, neue_daten FROM manuelle_tage "
                "WHERE neue_daten IS NOT NULL ORDER BY tag, device")]

    def loesche_einsatz(self, einsatz_id: int) -> None:
        with self.verbindung() as con:
            con.execute("DELETE FROM einsaetze WHERE id = ?", (einsatz_id,))

    def finde_einsatz(self, device: str, zeit: float) -> dict | None:
        """Der Einsatz eines Schleppers, der zu einem Zeitpunkt lief.

        Einsätze werden bei jeder Auswertung neu angelegt und bekommen dabei neue
        Nummern. Verweise in der Oberfläche laufen deshalb über Schlepper und Zeit.
        """
        with self.verbindung() as con:
            z = con.execute(
                f"{self._EINSATZ_SQL} WHERE e.device = ? AND e.start <= ? AND e.ende >= ? "
                "ORDER BY e.start LIMIT 1", (device, zeit, zeit)).fetchone()
        return dict(z) if z else None

    # ------------------------------------------------------------ Merker

    def merker(self, name: str) -> str | None:
        with self.verbindung() as con:
            z = con.execute("SELECT wert FROM merker WHERE name = ?", (name,)).fetchone()
        return z[0] if z else None

    def setze_merker(self, name: str, wert: str | None) -> None:
        with self.verbindung() as con:
            if wert is None:
                con.execute("DELETE FROM merker WHERE name = ?", (name,))
            else:
                con.execute("INSERT INTO merker (name, wert) VALUES (?,?) "
                            "ON CONFLICT (name) DO UPDATE SET wert = excluded.wert", (name, wert))

    # ------------------------------------------------ Betrieb und Pflege

    def logger_status(self, device: str) -> dict:
        """Lebenszeichen eines Loggers: letzter Upload, letzte Position, RTK-Anteil."""
        with self.verbindung() as con:
            upload = con.execute("SELECT MAX(empfangen), COUNT(*) FROM uploads WHERE device = ?",
                                 (device,)).fetchone()
            letzter = con.execute("SELECT MAX(t) FROM punkte WHERE device = ?",
                                  (device,)).fetchone()[0]
            rtk = None
            if letzter is not None:
                z = con.execute(
                    "SELECT COUNT(*), SUM(q IN (4, 5)) FROM punkte WHERE device = ? AND t > ?",
                    (device, letzter - 12 * 3600)).fetchone()
                rtk = (z[1] or 0) / z[0] if z[0] else None
        return {"device": device, "letzter_upload": upload[0], "uploads": upload[1],
                "letzter_punkt": letzter, "rtk_anteil": rtk}

    def loesche_punkte_vor(self, zeit: float) -> int:
        """Löscht Rohpositionen vor einem Zeitpunkt; Einsätze und Fahrten bleiben erhalten."""
        with self.verbindung() as con:
            return con.execute("DELETE FROM punkte WHERE t < ?", (zeit,)).rowcount

    # --------------------------------------------- Warteschlange Auswertung

    def plane_auswertung(self, auftraege: list[tuple[str, str]], zeit: float) -> int:
        """Merkt Tage zur Neuauswertung vor; bereits vorgemerkte werden aufgefrischt."""
        with self.verbindung() as con:
            con.executemany(
                "INSERT INTO auswertung_offen (device, tag, eingeplant) VALUES (?,?,?) "
                "ON CONFLICT (device, tag) DO UPDATE SET eingeplant = excluded.eingeplant",
                [(device, tag, zeit) for device, tag in auftraege])
        return len(auftraege)

    def naechster_auftrag(self) -> tuple[str, str, float] | None:
        with self.verbindung() as con:
            z = con.execute("SELECT device, tag, eingeplant FROM auswertung_offen "
                            "ORDER BY tag DESC, device LIMIT 1").fetchone()
        return (z["device"], z["tag"], z["eingeplant"]) if z else None

    def auftrag_erledigt(self, device: str, tag: str, eingeplant: float) -> None:
        """Entfernt den Auftrag, außer er wurde während der Berechnung neu vorgemerkt."""
        with self.verbindung() as con:
            con.execute("DELETE FROM auswertung_offen WHERE device = ? AND tag = ? "
                        "AND eingeplant <= ?", (device, tag, eingeplant))

    def anzahl_offen(self) -> int:
        with self.verbindung() as con:
            return int(con.execute("SELECT COUNT(*) FROM auswertung_offen").fetchone()[0])

    def antragsjahre(self) -> list[int]:
        with self.verbindung() as con:
            return [z[0] for z in con.execute(
                "SELECT DISTINCT antragsjahr FROM schlaege ORDER BY antragsjahr")]

    def lade_fahrten(
        self, von: str | None = None, bis: str | None = None, device: str | None = None
    ) -> list[dict]:
        bedingungen, werte = [], []
        for feld, op, wert in (("tag", ">=", von), ("tag", "<=", bis), ("device", "=", device)):
            if wert:
                bedingungen.append(f"{feld} {op} ?")
                werte.append(wert)
        wo = ("WHERE " + " AND ".join(bedingungen)) if bedingungen else ""
        with self.verbindung() as con:
            return [dict(z) for z in con.execute(
                f"SELECT * FROM fahrten {wo} ORDER BY start, device", werte)]

    def lade_einsaetze(
        self, von: str | None = None, bis: str | None = None, device: str | None = None
    ) -> list[dict]:
        bedingungen, werte = [], []
        if von:
            bedingungen.append("e.tag >= ?")
            werte.append(von)
        if bis:
            bedingungen.append("e.tag <= ?")
            werte.append(bis)
        if device:
            bedingungen.append("e.device = ?")
            werte.append(device)
        wo = ("WHERE " + " AND ".join(bedingungen)) if bedingungen else ""
        with self.verbindung() as con:
            return [dict(z) for z in con.execute(
                f"{self._EINSATZ_SQL} {wo} ORDER BY e.start, e.device", werte)]

    _EINSATZ_SQL = (
        "SELECT e.*, s.kennung AS schlag_kennung, s.name AS schlag_name, "
        "s.flaeche_ha AS schlag_flaeche_ha FROM einsaetze e "
        "JOIN schlaege s ON s.id = e.schlag_id"
    )

    # ------------------------------------------------------------ Beacons

    def setze_beacons(self, beacons: list[dict]) -> None:
        with self.verbindung() as con:
            con.execute("DELETE FROM beacons")
            con.executemany(
                "INSERT INTO beacons (adresse, typ, name, arbeitsgang, gueltig_ab) "
                "VALUES (?,?,?,?,?)",
                [(b["adresse"].lower(), b["typ"], b["name"], b.get("arbeitsgang") or "",
                  b.get("gueltig_ab") or "") for b in beacons],
            )

    def speichere_beacon(self, adresse: str, typ: str, name: str, arbeitsgang: str,
                         gueltig_ab: str = "") -> None:
        """Trägt ein, wem oder was ein Beacon ab einem Tag gehört (leer = von Anfang an).

        Frühere Zuordnungen bleiben stehen: Wechselt ein Beacon den Besitzer, behalten
        die alten Einsätze den alten Namen.
        """
        with self.verbindung() as con:
            con.execute(
                "INSERT INTO beacons (adresse, typ, name, arbeitsgang, gueltig_ab) "
                "VALUES (?,?,?,?,?) ON CONFLICT (adresse, gueltig_ab) DO UPDATE SET "
                "typ=excluded.typ, name=excluded.name, arbeitsgang=excluded.arbeitsgang",
                (adresse.lower(), typ, name, arbeitsgang if typ == "geraet" else "", gueltig_ab),
            )

    def loesche_beacon(self, adresse: str, gueltig_ab: str | None = None) -> None:
        with self.verbindung() as con:
            if gueltig_ab is None:
                con.execute("DELETE FROM beacons WHERE adresse = ?", (adresse.lower(),))
            else:
                con.execute("DELETE FROM beacons WHERE adresse = ? AND gueltig_ab = ?",
                            (adresse.lower(), gueltig_ab))

    def liste_beacons(self) -> list[dict]:
        with self.verbindung() as con:
            return [dict(z) for z in con.execute(
                "SELECT adresse, typ, name, arbeitsgang, gueltig_ab FROM beacons "
                "ORDER BY typ, name, gueltig_ab")]

    def beacon_adressen(self) -> list[str]:
        with self.verbindung() as con:
            return [z[0] for z in con.execute("SELECT DISTINCT adresse FROM beacons ORDER BY 1")]

    def beacons_am(self, tag: str | None = None) -> dict[str, tuple[str, str, str]]:
        """Adresse -> (Art, Name, Arbeitsgang), wie es an einem Tag galt (ohne Tag: heute)."""
        gueltig: dict[str, tuple[str, str, str]] = {}
        with self.verbindung() as con:
            for z in con.execute("SELECT * FROM beacons ORDER BY adresse, gueltig_ab"):
                if tag is None or z["gueltig_ab"] <= tag:  # spätere Zeilen überschreiben frühere
                    gueltig[z["adresse"]] = (z["typ"], z["name"], z["arbeitsgang"])
        return gueltig

    def lade_beacons(self, tag: str | None = None) -> dict[str, tuple[str, str]]:
        return {a: (typ, name) for a, (typ, name, _) in self.beacons_am(tag).items()}

    # ------------------------------------------------------ Pflanzenschutz

    @staticmethod
    def _mittel(z: sqlite3.Row) -> Mittel:
        return Mittel(
            id=z["id"], name=z["name"], zulassungsnr=z["zulassungsnr"], einheit=z["einheit"],
            grundaufwand_je_ha=z["grundaufwand_je_ha"],
            faktoren=[(int(b), float(f)) for b, f in json.loads(z["faktoren"])],
            max_anwendungen=z["max_anwendungen"], wartezeit_tage=z["wartezeit_tage"],
            zulassung_bis=date.fromisoformat(z["zulassung_bis"]) if z["zulassung_bis"] else None,
            bio=bool(z["bio"]), kupfer_g_je_einheit=z["kupfer_g_je_einheit"],
            aktiv=bool(z["aktiv"]), bemerkung=z["bemerkung"],
        )

    def liste_mittel(self, nur_aktive: bool = False) -> list[Mittel]:
        wo = "WHERE aktiv = 1" if nur_aktive else ""
        with self.verbindung() as con:
            return [self._mittel(z) for z in con.execute(
                f"SELECT * FROM mittel {wo} ORDER BY aktiv DESC, name COLLATE NOCASE")]

    def speichere_mittel(self, m: Mittel) -> int:
        werte = (
            m.name, m.zulassungsnr, m.einheit, m.grundaufwand_je_ha, json.dumps(m.faktoren),
            m.max_anwendungen, m.wartezeit_tage,
            m.zulassung_bis.isoformat() if m.zulassung_bis else None, int(m.bio),
            m.kupfer_g_je_einheit, int(m.aktiv), m.bemerkung,
        )
        spalten = ("name, zulassungsnr, einheit, grundaufwand_je_ha, faktoren, max_anwendungen, "
                   "wartezeit_tage, zulassung_bis, bio, kupfer_g_je_einheit, aktiv, bemerkung")
        with self.verbindung() as con:
            if m.id:
                setzen = ", ".join(f"{sp.strip()}=?" for sp in spalten.split(","))
                cur = con.execute(f"UPDATE mittel SET {setzen} WHERE id=?", (*werte, m.id))
                if cur.rowcount == 0:
                    raise KeyError(m.id)
                return m.id
            cur = con.execute(
                f"INSERT INTO mittel ({spalten}) VALUES ({','.join('?' * len(werte))})", werte)
            return int(cur.lastrowid or 0)

    def liste_bbch(self) -> list[dict]:
        with self.verbindung() as con:
            return [dict(z) for z in con.execute(
                "SELECT b.id, b.schlag_id, b.datum, b.bbch, s.kennung, s.name FROM bbch b "
                "LEFT JOIN schlaege s ON s.id = b.schlag_id ORDER BY b.datum DESC, s.kennung")]

    def bbch_eintraege(self, fuer_schlag: int | None = None) -> list[BbchEintrag]:
        """BBCH-Einträge; mit ``fuer_schlag`` zählen auch die desselben Schlags aus anderen
        Antragsjahren (gleiche Kennung) als Einträge für diesen Schlag."""
        with self.verbindung() as con:
            kennung = self._kennung(con, fuer_schlag)
            eintraege = []
            for z in con.execute("SELECT b.schlag_id, b.datum, b.bbch, s.kennung FROM bbch b "
                                 "LEFT JOIN schlaege s ON s.id = b.schlag_id"):
                schlag_id = z["schlag_id"]
                if kennung is not None and z["kennung"] == kennung:
                    schlag_id = fuer_schlag
                eintraege.append(BbchEintrag(schlag_id, date.fromisoformat(z["datum"]), z["bbch"]))
            return eintraege

    @staticmethod
    def _kennung(con: sqlite3.Connection, schlag_id: int | None) -> str | None:
        if schlag_id is None:
            return None
        z = con.execute("SELECT kennung FROM schlaege WHERE id = ?", (schlag_id,)).fetchone()
        return z[0] if z else None

    def schlag(self, schlag_id: int) -> dict | None:
        with self.verbindung() as con:
            z = con.execute("SELECT id, kennung, name, antragsjahr, flaeche_ha FROM schlaege "
                            "WHERE id = ?", (schlag_id,)).fetchone()
        return dict(z) if z else None

    def speichere_bbch(self, schlag_id: int | None, datum: date, bbch: int) -> None:
        """Ein Eintrag je Schlag und Tag; ein neuer ersetzt den alten."""
        with self.verbindung() as con:
            con.execute("DELETE FROM bbch WHERE schlag_id IS ? AND datum = ?",
                        (schlag_id, datum.isoformat()))
            con.execute("INSERT INTO bbch (schlag_id, datum, bbch) VALUES (?,?,?)",
                        (schlag_id, datum.isoformat(), bbch))

    def loesche_bbch(self, eintrag_id: int) -> None:
        with self.verbindung() as con:
            con.execute("DELETE FROM bbch WHERE id = ?", (eintrag_id,))

    def speichere_anwendung(self, daten: dict, posten: list[dict], status: str,
                            wer: str = "") -> int:
        """Legt eine Anwendung an oder ändert einen Entwurf.

        ``wer`` ist das angemeldete Konto; beim Bestätigen wird es mit aufgezeichnet.

        ``posten`` enthält je Mittel ``mittel_id``, ``name``, ``zulassungsnr``,
        ``einheit``, ``aufwand_je_ha`` und ``menge_gesamt``. Name und Nummer
        werden mitgespeichert, damit die Aufzeichnung unverändert bleibt, auch
        wenn das Mittel später bearbeitet wird.
        """
        if status not in ("entwurf", "bestaetigt"):
            raise ValueError(status)
        jetzt = time.time()
        felder = (daten.get("device"), daten["schlag_id"], daten["datum"], daten["start"],
                  daten["ende"], daten["flaeche_ha"], daten["anwender"], daten["bbch"],
                  daten.get("bemerkung", ""), status, jetzt if status == "bestaetigt" else None,
                  wer if status == "bestaetigt" else "")
        with self.verbindung() as con:
            anwendung_id = daten.get("id")
            if anwendung_id:
                alt = con.execute("SELECT status FROM ps_anwendungen WHERE id = ?",
                                  (anwendung_id,)).fetchone()
                if alt is None:
                    raise KeyError(anwendung_id)
                if alt["status"] != "entwurf":
                    raise StatusFehler("Bestätigte oder stornierte Einträge sind gesperrt.")
                con.execute(
                    "UPDATE ps_anwendungen SET device=?, schlag_id=?, datum=?, start=?, ende=?, "
                    "flaeche_ha=?, anwender=?, bbch=?, bemerkung=?, status=?, bestaetigt=?, "
                    "bestaetigt_von=? WHERE id=?", (*felder, anwendung_id))
                con.execute("DELETE FROM ps_posten WHERE anwendung_id = ?", (anwendung_id,))
            else:
                cur = con.execute(
                    "INSERT INTO ps_anwendungen (device, schlag_id, datum, start, ende, "
                    "flaeche_ha, anwender, bbch, bemerkung, status, bestaetigt, bestaetigt_von, "
                    "erstellt) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)", (*felder, jetzt))
                anwendung_id = int(cur.lastrowid or 0)
            con.executemany(
                "INSERT INTO ps_posten (anwendung_id, mittel_id, name, zulassungsnr, einheit, "
                "aufwand_je_ha, menge_gesamt) VALUES (?,?,?,?,?,?,?)",
                [(anwendung_id, p["mittel_id"], p["name"], p["zulassungsnr"], p["einheit"],
                  p["aufwand_je_ha"], p["menge_gesamt"]) for p in posten])
        return anwendung_id

    def storniere_anwendung(self, anwendung_id: int, grund: str, wer: str = "") -> None:
        with self.verbindung() as con:
            alt = con.execute("SELECT status FROM ps_anwendungen WHERE id = ?",
                              (anwendung_id,)).fetchone()
            if alt is None:
                raise KeyError(anwendung_id)
            if alt["status"] == "entwurf":
                con.execute("DELETE FROM ps_anwendungen WHERE id = ?", (anwendung_id,))
            elif alt["status"] == "bestaetigt":
                con.execute("UPDATE ps_anwendungen SET status='storniert', storno_grund=?, "
                            "storniert=?, storniert_von=? WHERE id=?",
                            (grund, time.time(), wer, anwendung_id))

    _ANWENDUNG_SQL = (
        "SELECT a.*, s.kennung AS schlag_kennung, s.name AS schlag_name, "
        "s.attribute AS schlag_attribute FROM ps_anwendungen a "
        "JOIN schlaege s ON s.id = a.schlag_id"
    )

    def _mit_posten(self, con: sqlite3.Connection, zeilen: list[sqlite3.Row]) -> list[dict]:
        ergebnis = []
        for z in zeilen:
            a = dict(z)
            a["posten"] = [dict(p) for p in con.execute(
                "SELECT * FROM ps_posten WHERE anwendung_id = ? ORDER BY id", (a["id"],))]
            ergebnis.append(a)
        return ergebnis

    def lade_anwendung(self, anwendung_id: int) -> dict | None:
        with self.verbindung() as con:
            zeilen = con.execute(f"{self._ANWENDUNG_SQL} WHERE a.id = ?",
                                 (anwendung_id,)).fetchall()
            liste = self._mit_posten(con, zeilen)
        return liste[0] if liste else None

    def liste_anwendungen(
        self, von: str | None = None, bis: str | None = None, nur_bestaetigt: bool = False
    ) -> list[dict]:
        bedingungen, werte = [], []
        if von:
            bedingungen.append("a.datum >= ?")
            werte.append(von)
        if bis:
            bedingungen.append("a.datum <= ?")
            werte.append(bis)
        if nur_bestaetigt:
            bedingungen.append("a.status = 'bestaetigt'")
        wo = ("WHERE " + " AND ".join(bedingungen)) if bedingungen else ""
        with self.verbindung() as con:
            zeilen = con.execute(f"{self._ANWENDUNG_SQL} {wo} ORDER BY a.start, a.id",
                                 werte).fetchall()
            return self._mit_posten(con, zeilen)

    def historie(self, jahr: int, ausser_id: int | None, mittel: dict[int, Mittel],
                 schlag_id: int) -> Historie:
        """Anzahl Anwendungen und Kupfersumme aus bestätigten Einträgen eines Jahres.

        Gezählt wird nach der Kennung des Schlags, nicht nach seiner internen Nummer:
        Mit jedem Antragsjahr wird der Schlag neu angelegt, die Zählung muss aber auch
        über einen Flächenimport mitten in der Saison hinweg stimmen.
        """
        h = Historie()
        with self.verbindung() as con:
            zeilen = con.execute(
                "SELECT p.mittel_id, p.aufwand_je_ha FROM ps_posten p "
                "JOIN ps_anwendungen a ON a.id = p.anwendung_id "
                "JOIN schlaege s ON s.id = a.schlag_id "
                "WHERE a.status = 'bestaetigt' AND a.datum BETWEEN ? AND ? AND a.id IS NOT ? "
                "AND s.kennung = (SELECT kennung FROM schlaege WHERE id = ?)",
                (f"{jahr}-01-01", f"{jahr}-12-31", ausser_id, schlag_id)).fetchall()
        for z in zeilen:
            schluessel = (z["mittel_id"], schlag_id)
            h.anwendungen[schluessel] = h.anwendungen.get(schluessel, 0) + 1
            m = mittel.get(z["mittel_id"])
            if m:
                h.kupfer_kg_ha[schlag_id] = (
                    h.kupfer_kg_ha.get(schlag_id, 0.0) + kupfer_kg_ha(m, z["aufwand_je_ha"]))
        return h

    def offene_spritzeinsaetze(self, von: str | None, bis: str | None) -> list[dict]:
        """Spritzungen, zu denen noch kein Eintrag gehört.

        Mehrere Einsätze desselben Schleppers auf demselben Schlag kurz nacheinander
        (Nachfüllen am Hof, Einsatz über Mitternacht) sind eine Spritzung und ergeben
        einen einzigen offenen Eintrag. Sonst würden Anwendungen und Kupfer doppelt gezählt.
        """
        with self.verbindung() as con:
            erfasst = con.execute(
                "SELECT a.device, a.start, a.ende, s.kennung FROM ps_anwendungen a "
                "JOIN schlaege s ON s.id = a.schlag_id "
                "WHERE a.status != 'storniert' AND a.device IS NOT NULL").fetchall()
        gruppen: list[dict] = []
        letzte: dict[tuple[str, int], dict] = {}
        for e in self.lade_einsaetze(von, bis):
            if PFLANZENSCHUTZ not in e["arbeitsgang"].split(" + "):
                continue
            schluessel = (e["device"], e["schlag_id"])
            g = letzte.get(schluessel)
            if g is not None and e["start"] - g["ende"] <= SPRITZ_LUECKE_S:
                g["ende"] = max(g["ende"], e["ende"])
                g["brutto_s"] += e["brutto_s"]
                g["teile"] += 1
                g["fahrer"] = g["fahrer"] or e["fahrer"]
                continue
            g = dict(e, teile=1)
            letzte[schluessel] = g
            gruppen.append(g)
        # Erfasst ist eine Spritzung nur durch einen Eintrag für denselben Schlag. Die Zeit
        # allein genügt nicht: Ein großzügig eingetragenes Ende würde sonst die Spritzung
        # auf dem nächsten Schlag aus der Liste nehmen, ohne dass sie je aufgezeichnet wurde.
        return [g for g in gruppen
                if not any(a["device"] == g["device"] and a["kennung"] == g["schlag_kennung"]
                           and a["start"] < g["ende"] and g["start"] < a["ende"]
                           for a in erfasst)]

    def schlaege_fuer_auswahl(self, jahr: int) -> list[dict]:
        antragsjahr = self.antragsjahr_fuer(jahr)
        with self.verbindung() as con:
            return [dict(z) for z in con.execute(
                "SELECT id, kennung, name, flaeche_ha FROM schlaege WHERE antragsjahr = ? "
                "ORDER BY kennung", (antragsjahr,))]

    # ---------------------------------------------- Benutzer und Anmeldung

    # ------------------------------------------------- Auftragsverarbeitung

    def lege_avv_zustimmung_an(self, version: str, text: str, pruefwert: str, auftraggeber: str,
                               anschrift: str, benutzer_id: int, benutzer_name: str,
                               zeit: float) -> None:
        with self.verbindung() as con:
            con.execute(
                "INSERT INTO avv_zustimmungen (version, text, pruefwert, auftraggeber, anschrift, "
                "benutzer_id, benutzer_name, zeit) VALUES (?,?,?,?,?,?,?,?)",
                (version, text, pruefwert, auftraggeber, anschrift, benutzer_id, benutzer_name,
                 zeit))

    def avv_zustimmung(self, version: str) -> dict | None:
        """Die erste Zustimmung zu dieser Fassung des Vertrags, falls es eine gibt."""
        with self.verbindung() as con:
            z = con.execute("SELECT * FROM avv_zustimmungen WHERE version = ? ORDER BY id LIMIT 1",
                            (version,)).fetchone()
            return dict(z) if z else None

    # ------------------------------------------------------- Schlagkartei

    _KARTEI_FELDER = ("ort", "kataster_m2", "netto_m2", "besitzform", "sorte_schluessel", "sorte",
                      "los_nr", "pflanzjahr", "pflanzdatum", "rodungsdatum", "pflanzrecht_bis",
                      "ohne_pflanzrecht")
    _EIGENE_FELDER = ("name", "klon", "unterlage", "zeilenbreite_m", "stockabstand_m",
                      "erziehung", "bemerkung", "bio", "umstellung_seit")
    _FS = "gemarkung_nr = ? AND flur = ? AND zaehler = ? AND nenner = ?"
    TEILUNG = "teilung:"  # Merker einer angefangenen Teilung, gefolgt vom Flurstück

    @classmethod
    def teilung_merker(cls, flurstueck: tuple[int, int, int, int]) -> str:
        return cls.TEILUNG + "-".join(map(str, flurstueck))

    def uebernimm_kartei(self, flaechen: list[dict], jahr: int | None,
                         nur_vorschau: bool = False) -> dict:
        """Übernimmt die Zeilen der Weinbaukartei; eigene Angaben bleiben erhalten.

        Was in der neuen Kartei nicht mehr steht, wird nicht gelöscht, sondern als
        "nicht mehr in der Kartei" gekennzeichnet. Kommt an einem Flurstück eine Position
        dazu, fällt eine weg oder ändern sich Sorte oder Fläche einer Position, gilt eine
        frühere Teilung auf der Karte nicht mehr; ``teilung_entfaellt`` nennt diese
        Flurstücke (auch in der Vorschau).
        """
        ergebnis: dict = {"neu": [], "geaendert": [], "entfallen": [], "unveraendert": 0,
                          "teilung_entfaellt": []}
        andere_aufteilung: set[tuple] = set()  # Flurstücke mit neuer oder entfallener Position
        with self.verbindung() as con:
            vorhanden = {(z["gemarkung_nr"], z["flur"], z["zaehler"], z["nenner"], z["position"]):
                         dict(z) for z in con.execute("SELECT * FROM rebflaechen")}
            gesehen = set()
            for f in flaechen:
                schluessel = (f["gemarkung_nr"], f["flur"], f["zaehler"], f["nenner"],
                              f["position"])
                gesehen.add(schluessel)
                werte = {k: (int(f[k]) if isinstance(f[k], bool) else f[k])
                         for k in self._KARTEI_FELDER}
                alt = vorhanden.get(schluessel)
                kurz = {"flurstueck": f"{f['zaehler']}/{f['nenner']}" if f["nenner"] else str(
                    f["zaehler"]), "position": f["position"], "ort": f["ort"],
                    "sorte": f["sorte"]}
                if alt is None or not alt["in_kartei"]:
                    andere_aufteilung.add(schluessel[:4])
                if alt is None:
                    ergebnis["neu"].append(kurz)
                    if not nur_vorschau:
                        spalten = ["gemarkung_nr", "flur", "zaehler", "nenner", "position",
                                   *werte, "kartei_jahr"]
                        con.execute(
                            f"INSERT INTO rebflaechen ({', '.join(spalten)}) "
                            f"VALUES ({', '.join('?' * len(spalten))})",
                            (*schluessel, *werte.values(), jahr))
                    continue
                anders = [k for k in werte if alt[k] != werte[k]]
                if "sorte" in anders or "netto_m2" in anders:
                    andere_aufteilung.add(schluessel[:4])  # die Stücke passen nicht mehr
                if anders or not alt["in_kartei"]:
                    ergebnis["geaendert"].append({
                        **kurz, "felder": anders, "sorte_bisher": alt["sorte"],
                        "eigene_angaben": any(alt[k] for k in self._EIGENE_FELDER)})
                else:
                    ergebnis["unveraendert"] += 1
                if not nur_vorschau:
                    con.execute(
                        f"UPDATE rebflaechen SET {', '.join(k + ' = ?' for k in werte)}, "
                        "kartei_jahr = ?, in_kartei = 1 WHERE id = ?",
                        (*werte.values(), jahr, alt["id"]))
            for schluessel, alt in vorhanden.items():
                if schluessel not in gesehen and alt["in_kartei"]:
                    ergebnis["entfallen"].append({
                        "flurstueck": f"{alt['zaehler']}/{alt['nenner']}" if alt["nenner"]
                        else str(alt["zaehler"]), "position": alt["position"],
                        "ort": alt["ort"], "sorte": alt["sorte"]})
                    andere_aufteilung.add(schluessel[:4])
                    if not nur_vorschau:
                        con.execute("UPDATE rebflaechen SET in_kartei = 0 WHERE id = ?",
                                    (alt["id"],))
            # Teilungen verwerfen, wo die Positionen nicht mehr zur Teilung passen
            for flurstueck in sorted(andere_aufteilung):
                geteilt = con.execute(
                    f"SELECT 1 FROM rebflaechen WHERE {self._FS} AND geometrie IS NOT NULL",
                    flurstueck).fetchone() or con.execute(
                    "SELECT 1 FROM merker WHERE name = ?",
                    (self.teilung_merker(flurstueck),)).fetchone()
                if geteilt:
                    ergebnis["teilung_entfaellt"].append(
                        f"{flurstueck[2]}/{flurstueck[3]}" if flurstueck[3]
                        else str(flurstueck[2]))
                if not nur_vorschau:
                    con.execute(f"UPDATE rebflaechen SET geometrie = NULL WHERE {self._FS}",
                                flurstueck)
                    con.execute("DELETE FROM merker WHERE name = ?",
                                (self.teilung_merker(flurstueck),))
            if not nur_vorschau:
                con.execute(
                    "INSERT OR IGNORE INTO flurstuecke (gemarkung_nr, flur, zaehler, nenner) "
                    "SELECT DISTINCT gemarkung_nr, flur, zaehler, nenner FROM rebflaechen")
        return ergebnis

    def liste_rebflaechen(self) -> list[dict]:
        """Alle Rebflächen mit Angaben zu ihrem Flurstück, sortiert wie in der Kartei."""
        with self.verbindung() as con:
            return [dict(z) for z in con.execute(
                "SELECT r.*, f.gemarkung, f.gemeinde, f.amtliche_flaeche_m2, f.kennzeichen, "
                "f.geometrie AS flurstueck_geometrie, f.fehler AS flurstueck_fehler "
                "FROM rebflaechen r LEFT JOIN flurstuecke f USING "
                "(gemarkung_nr, flur, zaehler, nenner) "
                "ORDER BY r.gemarkung_nr, r.flur, r.zaehler, r.nenner, r.position")]

    def rebflaeche(self, rebflaeche_id: int) -> dict | None:
        return next((z for z in self.liste_rebflaechen() if z["id"] == rebflaeche_id), None)

    def aendere_rebflaeche(self, rebflaeche_id: int, werte: dict) -> None:
        """Speichert die eigenen Angaben; die Angaben aus der Kartei bleiben unberührt."""
        felder = {k: werte[k] for k in self._EIGENE_FELDER if k in werte}
        if not felder:
            return
        with self.verbindung() as con:
            con.execute(
                f"UPDATE rebflaechen SET {', '.join(k + ' = ?' for k in felder)} WHERE id = ?",
                (*felder.values(), rebflaeche_id))

    def setze_bio(self, bio: bool, umstellung_seit: str,
                  flurstueck: tuple[int, int, int, int] | None = None) -> int:
        """Setzt die Bio-Markierung für alle Rebflächen der Kartei oder eines Flurstücks."""
        with self.verbindung() as con:
            wo, werte = ("in_kartei = 1", ()) if flurstueck is None else (self._FS, flurstueck)
            return con.execute(
                f"UPDATE rebflaechen SET bio = ?, umstellung_seit = ? WHERE {wo}",
                (int(bio), umstellung_seit, *werte)).rowcount

    # ---------------------------------- Arbeitszeit je Rebfläche (Verteilung)

    def verteilungen(self, von: float, bis: float
                     ) -> dict[tuple[str, float, float, int], list[dict]]:
        """Gespeicherte Verteilungen der Einsätze, die in der Zeitspanne beginnen, je
        Schlepper, Beginn, Ende und Schlag."""
        ergebnis: dict[tuple[str, float, float, int], list[dict]] = {}
        with self.verbindung() as con:
            for z in con.execute(
                    "SELECT device, start, ende, schlag_id, rebflaeche_id, anteil, art, "
                    "n_punkte, stand FROM einsatz_rebflaechen WHERE start >= ? AND start <= ? "
                    "ORDER BY rebflaeche_id", (von, bis)):
                ergebnis.setdefault((z["device"], z["start"], z["ende"], z["schlag_id"]),
                                    []).append(dict(z))
        return ergebnis

    def speichere_verteilungen(
            self,
            neu: dict[tuple[str, float, float, int], tuple[int, list[tuple[int, float, str]]]],
            stand: str, verwaist: list[tuple[str, float, float, int]] | None = None) -> None:
        """Speichert Verteilungen (je Schlepper, Beginn, Ende und Schlag: Zahl der Positionen
        und die Teile aus Rebfläche, Anteil und Art) und entfernt die von Einsätzen, die es
        nicht mehr gibt."""
        with self.verbindung() as con:
            con.executemany(
                "DELETE FROM einsatz_rebflaechen WHERE device = ? AND start = ? AND ende = ? "
                "AND schlag_id = ?", [*(verwaist or []), *neu])
            con.executemany(
                "INSERT INTO einsatz_rebflaechen (device, start, ende, schlag_id, rebflaeche_id, "
                "anteil, art, n_punkte, stand) VALUES (?,?,?,?,?,?,?,?,?)",
                [(*schluessel, rebflaeche_id, anteil, art, n_punkte, stand)
                 for schluessel, (n_punkte, teile) in neu.items()
                 for rebflaeche_id, anteil, art in teile])

    def schlag_polygone(self, schlag_id: int) -> list[Polygon]:
        with self.verbindung() as con:
            z = con.execute("SELECT geometrie FROM schlaege WHERE id = ?",
                            (schlag_id,)).fetchone()
        return [Polygon.aus_json(p) for p in json.loads(z["geometrie"])] if z else []

    def setze_teilflaechen(self, flurstueck: tuple[int, int, int, int],
                           geometrien: dict[int, str | None]) -> None:
        """Weist den Positionen eines Flurstücks ihre Teile zu (``None``: Teilung aufheben)."""
        with self.verbindung() as con:
            for position, geometrie in geometrien.items():
                con.execute(
                    f"UPDATE rebflaechen SET geometrie = ? WHERE {self._FS} AND position = ?",
                    (geometrie, *flurstueck, position))

    def flurstuecke_ohne_umriss(self) -> list[tuple[int, int, int, int]]:
        with self.verbindung() as con:
            return [(z[0], z[1], z[2], z[3]) for z in con.execute(
                "SELECT gemarkung_nr, flur, zaehler, nenner FROM flurstuecke "
                "WHERE geometrie IS NULL ORDER BY 1, 2, 3, 4")]

    def speichere_flurstueck(self, flurstueck: tuple[int, int, int, int], daten: dict | None,
                             fehler: str = "") -> None:
        with self.verbindung() as con:
            if daten is None:
                con.execute(f"UPDATE flurstuecke SET fehler = ?, geladen = ? WHERE {self._FS}",
                            (fehler, time.time(), *flurstueck))
            else:
                con.execute(
                    "UPDATE flurstuecke SET kennzeichen = ?, gemarkung = ?, gemeinde = ?, "
                    "amtliche_flaeche_m2 = ?, geometrie = ?, geladen = ?, fehler = '' "
                    f"WHERE {self._FS}",
                    (daten["kennzeichen"], daten["gemarkung"], daten["gemeinde"],
                     daten["amtliche_flaeche_m2"],
                     json.dumps([p.als_json() for p in daten["polygone"]]), time.time(),
                     *flurstueck))

    def flurstueck_stand(self) -> dict:
        with self.verbindung() as con:
            z = con.execute("SELECT COUNT(*), SUM(geometrie IS NOT NULL), "
                            "SUM(geometrie IS NULL AND fehler != '') FROM flurstuecke").fetchone()
        return {"gesamt": z[0], "geladen": z[1] or 0, "fehler": z[2] or 0}

    # -------------------------------------------------------- Pachtverträge

    _PACHT_FELDER = ("verpaechter", "anschrift", "telefon", "email", "beginn", "ende",
                     "kuendigung", "pachtpreis", "bemerkung")

    def liste_pachtvertraege(self) -> list[dict]:
        """Alle Verträge ohne die Datei selbst, mit ihren Flurstücken."""
        with self.verbindung() as con:
            vertraege = [dict(z) for z in con.execute(
                "SELECT id, verpaechter, anschrift, telefon, email, beginn, ende, kuendigung, "
                "pachtpreis, bemerkung, datei_name, LENGTH(datei) AS datei_groesse "
                "FROM pachtvertraege ORDER BY CASE WHEN ende = '' THEN 1 ELSE 0 END, ende, "
                "verpaechter COLLATE NOCASE")]
            for v in vertraege:
                v["flurstuecke"] = [(z[0], z[1], z[2], z[3]) for z in con.execute(
                    "SELECT gemarkung_nr, flur, zaehler, nenner FROM pacht_flurstuecke "
                    "WHERE vertrag_id = ? ORDER BY 1, 2, 3, 4", (v["id"],))]
        return vertraege

    def pachtvertrag(self, vertrag_id: int) -> dict | None:
        return next((v for v in self.liste_pachtvertraege() if v["id"] == vertrag_id), None)

    def speichere_pachtvertrag(self, vertrag_id: int | None, werte: dict,
                               flurstuecke: list[tuple[int, int, int, int]],
                               datei: tuple[str, bytes] | None = None) -> int:
        """Legt einen Vertrag an oder ändert ihn. Ohne ``datei`` bleibt die bisherige."""
        felder = {k: werte.get(k, "") for k in self._PACHT_FELDER}
        with self.verbindung() as con:
            if vertrag_id is None:
                vertrag_id = int(con.execute(
                    f"INSERT INTO pachtvertraege ({', '.join(felder)}, angelegt) "
                    f"VALUES ({', '.join('?' * len(felder))}, ?)",
                    (*felder.values(), time.time())).lastrowid or 0)
            else:
                if con.execute(
                        f"UPDATE pachtvertraege SET {', '.join(k + ' = ?' for k in felder)} "
                        "WHERE id = ?", (*felder.values(), vertrag_id)).rowcount == 0:
                    raise ValueError("Der Vertrag wurde nicht gefunden.")
            if datei is not None:
                con.execute("UPDATE pachtvertraege SET datei_name = ?, datei = ? WHERE id = ?",
                            (datei[0], datei[1], vertrag_id))
            con.execute("DELETE FROM pacht_flurstuecke WHERE vertrag_id = ?", (vertrag_id,))
            con.executemany("INSERT OR IGNORE INTO pacht_flurstuecke VALUES (?,?,?,?,?)",
                            [(vertrag_id, *f) for f in flurstuecke])
        return vertrag_id

    def pacht_datei(self, vertrag_id: int) -> tuple[str, bytes] | None:
        with self.verbindung() as con:
            z = con.execute("SELECT datei_name, datei FROM pachtvertraege WHERE id = ?",
                            (vertrag_id,)).fetchone()
        return (z["datei_name"], bytes(z["datei"])) if z and z["datei"] is not None else None

    def loesche_pacht_datei(self, vertrag_id: int) -> None:
        with self.verbindung() as con:
            con.execute("UPDATE pachtvertraege SET datei_name = '', datei = NULL WHERE id = ?",
                        (vertrag_id,))

    def loesche_pachtvertrag(self, vertrag_id: int) -> None:
        with self.verbindung() as con:
            con.execute("DELETE FROM pachtvertraege WHERE id = ?", (vertrag_id,))

    # ------------------------------------------------------------ Logger

    def liste_logger(self) -> list[dict]:
        """Die in der Oberfläche angelegten Logger, ohne Prüfwert des Schlüssels."""
        with self.verbindung() as con:
            return [dict(z) for z in con.execute(
                "SELECT name, aktiv, angelegt, schluessel_seit FROM logger ORDER BY name_klein")]

    def logger_eintrag(self, name: str) -> dict | None:
        """Ein Logger mit dem Prüfwert seines Schlüssels (Groß- und Kleinschreibung zählt)."""
        with self.verbindung() as con:
            z = con.execute("SELECT * FROM logger WHERE name = ?", (name,)).fetchone()
        return dict(z) if z else None

    def lege_logger_an(self, name: str, pruefwert: str, zeit: float) -> None:
        with self.verbindung() as con:
            try:
                con.execute(
                    "INSERT INTO logger (name, name_klein, pruefwert, angelegt, schluessel_seit) "
                    "VALUES (?,?,?,?,?)", (name, name.casefold(), pruefwert, zeit, zeit))
            except sqlite3.IntegrityError:
                raise ValueError(f"Einen Schlepper {name} gibt es schon.") from None

    def aendere_logger(self, name: str, aktiv: bool | None = None,
                       pruefwert: str | None = None, zeit: float | None = None) -> None:
        """Sperrt, gibt frei oder setzt einen neuen Schlüssel; der alte gilt dann nicht mehr."""
        with self.verbindung() as con:
            if con.execute("SELECT 1 FROM logger WHERE name = ?", (name,)).fetchone() is None:
                raise ValueError(f"Den Schlepper {name} gibt es nicht.")
            if aktiv is not None:
                con.execute("UPDATE logger SET aktiv = ? WHERE name = ?", (int(aktiv), name))
            if pruefwert is not None:
                con.execute("UPDATE logger SET pruefwert = ?, schluessel_seit = ? WHERE name = ?",
                            (pruefwert, zeit if zeit is not None else time.time(), name))

    def liste_benutzer(self) -> list[dict]:
        with self.verbindung() as con:
            return [dict(z) for z in con.execute(
                "SELECT id, name, rolle, aktiv, angelegt FROM benutzer ORDER BY schluessel")]

    def benutzer_nach_name(self, name: str) -> dict | None:
        """Sucht ohne Rücksicht auf Groß- und Kleinschreibung; liefert auch das Passwort."""
        with self.verbindung() as con:
            z = con.execute("SELECT * FROM benutzer WHERE schluessel = ?",
                            (name.strip().casefold(),)).fetchone()
        return dict(z) if z else None

    def benutzer_nach_id(self, benutzer_id: int) -> dict | None:
        with self.verbindung() as con:
            z = con.execute("SELECT * FROM benutzer WHERE id = ?", (benutzer_id,)).fetchone()
        return dict(z) if z else None

    def lege_benutzer_an(self, name: str, rolle: str, passwort: str) -> int:
        """``passwort`` ist der fertige Prüfwert, nie das Passwort selbst."""
        with self.verbindung() as con:
            try:
                return int(con.execute(
                    "INSERT INTO benutzer (name, schluessel, rolle, passwort, angelegt) "
                    "VALUES (?,?,?,?,?)",
                    (name.strip(), name.strip().casefold(), rolle, passwort, time.time()),
                ).lastrowid or 0)
            except sqlite3.IntegrityError:
                raise ValueError("Diesen Benutzernamen gibt es schon.") from None

    def aendere_benutzer(self, benutzer_id: int, rolle: str | None = None,
                         aktiv: bool | None = None, passwort: str | None = None) -> None:
        """Ändert Rolle, Sperre oder Passwort. Der letzte aktive Chef bleibt erhalten.

        Wer gesperrt wird oder ein neues Passwort bekommt, wird überall abgemeldet.
        """
        chef_da = "SELECT 1 FROM benutzer WHERE rolle = 'chef' AND aktiv = 1"
        with self.verbindung() as con:
            vorher = con.execute(chef_da).fetchone()
            if rolle is not None:
                con.execute("UPDATE benutzer SET rolle = ? WHERE id = ?", (rolle, benutzer_id))
            if aktiv is not None:
                con.execute("UPDATE benutzer SET aktiv = ? WHERE id = ?",
                            (int(aktiv), benutzer_id))
            if passwort is not None:
                con.execute("UPDATE benutzer SET passwort = ? WHERE id = ?",
                            (passwort, benutzer_id))
            if aktiv is False or passwort is not None:
                con.execute("DELETE FROM sitzungen WHERE benutzer_id = ?", (benutzer_id,))
            if vorher and not con.execute(chef_da).fetchone():
                # die Ausnahme macht alle Änderungen dieser Transaktion rückgängig
                raise ValueError("Es muss mindestens ein Chef-Konto aktiv bleiben.")

    def lege_sitzung_an(self, kennung: str, benutzer_id: int | None, gueltig_bis: float,
                        token: str | None = None) -> None:
        """``token``: Prüfwert des Zugangs-Tokens bei einer Anmeldung ohne Benutzerkonto."""
        with self.verbindung() as con:
            con.execute("DELETE FROM sitzungen WHERE gueltig_bis < ?", (time.time(),))
            con.execute("INSERT INTO sitzungen (kennung, benutzer_id, gueltig_bis, token) "
                        "VALUES (?,?,?,?)", (kennung, benutzer_id, gueltig_bis, token))

    def sitzung(self, kennung: str, jetzt: float) -> dict | None:
        """Die gültige Sitzung samt Benutzer; ``id`` ist leer bei Anmeldung mit dem Token."""
        with self.verbindung() as con:
            z = con.execute(
                "SELECT s.gueltig_bis, s.token, b.id, b.name, b.rolle FROM sitzungen s "
                "LEFT JOIN benutzer b ON b.id = s.benutzer_id "
                "WHERE s.kennung = ? AND s.gueltig_bis >= ? "
                "AND (s.benutzer_id IS NULL OR b.aktiv = 1)", (kennung, jetzt)).fetchone()
        return dict(z) if z else None

    def loesche_sitzung(self, kennung: str) -> None:
        with self.verbindung() as con:
            con.execute("DELETE FROM sitzungen WHERE kennung = ?", (kennung,))

    # ------------------------------------------- BVL-Pflanzenschutzmittelverzeichnis

    def ersetze_bvl_katalog(self, eintraege: list[dict], stand: str | None) -> None:
        """Tauscht den Katalog als Ganzes aus; die eigenen Mittel bleiben unberührt."""
        with self.verbindung() as con:
            con.execute("DELETE FROM bvl_katalog")
            con.executemany(
                "INSERT INTO bvl_katalog (kennr, name, abgelaufen, daten) VALUES (?,?,?,?)",
                [(e["kennr"], e["name"], int(e["abgelaufen"]), json.dumps(e)) for e in eintraege])
            for name, wert in (("bvl_stand", stand or ""), ("bvl_abgerufen", str(time.time()))):
                con.execute("INSERT INTO merker (name, wert) VALUES (?,?) "
                            "ON CONFLICT (name) DO UPDATE SET wert = excluded.wert", (name, wert))

    def bvl_suche(self, text: str, anzahl: int = 30) -> list[dict]:
        """Zugelassene Mittel mit Anwendung in der Weinrebe nach Name oder Zulassungsnummer."""
        muster = "%" + text.strip().replace("\\", "").replace("%", "").replace("_", "") + "%"
        with self.verbindung() as con:
            return [json.loads(z["daten"]) for z in con.execute(
                "SELECT daten FROM bvl_katalog WHERE abgelaufen = 0 "
                "AND (name LIKE ? OR kennr LIKE ?) ORDER BY name COLLATE NOCASE LIMIT ?",
                (muster, muster, anzahl))]

    def bvl_mittel(self, kennr: str) -> dict | None:
        with self.verbindung() as con:
            z = con.execute("SELECT daten FROM bvl_katalog WHERE kennr = ?",
                            (kennr.strip(),)).fetchone()
        return json.loads(z["daten"]) if z else None

    def bvl_anzahl(self) -> int:
        with self.verbindung() as con:
            return int(con.execute(
                "SELECT COUNT(*) FROM bvl_katalog WHERE abgelaufen = 0").fetchone()[0])


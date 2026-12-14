"""Gemeinsame Hilfen für Tests und Demodaten: Testflächen, Fahrspuren, Testserver."""

from __future__ import annotations

import json
import math
import random
import socket
import threading
import time
from contextlib import contextmanager
from pathlib import Path

from winetrack_server.auswertung import Punkt, Schlag
from winetrack_server.geo import Polygon, utm_rueckwaerts

# Ursprung der Testflächen in UTM32 (Raum Stuttgart)
OST0, NORD0 = 513000.0, 5400000.0
# 12.11.2025 08:00 UTC als fester Startzeitpunkt
T0 = 1762934400.0


def rechteck(x0: float, y0: float, x1: float, y1: float) -> list[tuple[float, float]]:
    """Rechteck im Uhrzeigersinn (wie im Shapefile üblich), lokale Meter."""
    return [(OST0 + x0, NORD0 + y0), (OST0 + x0, NORD0 + y1),
            (OST0 + x1, NORD0 + y1), (OST0 + x1, NORD0 + y0)]


# Drei Testschläge: A und B grenzen direkt aneinander, C liegt 1 km entfernt.
RING_A = rechteck(0, 0, 100, 200)
RING_B = rechteck(100, 0, 200, 200)
RING_C = rechteck(1000, 0, 1100, 200)


def beispiel_schlaege() -> list[Schlag]:
    return [
        Schlag(1, "A", "Am Berg", [Polygon(RING_A)]),
        Schlag(2, "B", "Im Tal", [Polygon(RING_B)]),
        Schlag(3, "C", "Hinterm Wald", [Polygon(RING_C)]),
    ]


class Spur:
    """Baut eine Fahrspur mit einem Punkt pro Sekunde in lokalen Metern."""

    def __init__(self, x: float, y: float, t: float = T0, q: int = 4, rauschen: float = 0.0,
                 seed: int = 1) -> None:
        self.x, self.y, self.t, self.q = x, y, t, q
        self.beacons: tuple[str, ...] = ()
        self._rauschen = rauschen
        self._zufall = random.Random(seed)
        self.daten: list[tuple[float, float, float, int, float, tuple[str, ...]]] = []
        self._punkt(0.0)

    def _punkt(self, v: float) -> None:
        dx = self._zufall.gauss(0, self._rauschen) if self._rauschen else 0.0
        dy = self._zufall.gauss(0, self._rauschen) if self._rauschen else 0.0
        self.daten.append((self.t, self.x + dx, self.y + dy, self.q, v, self.beacons))

    def fahre(self, x: float, y: float, v: float = 1.5) -> Spur:
        strecke = math.hypot(x - self.x, y - self.y)
        schritte = max(1, round(strecke / v))
        x_start, y_start = self.x, self.y
        for i in range(1, schritte + 1):
            self.x = x_start + (x - x_start) * i / schritte
            self.y = y_start + (y - y_start) * i / schritte
            self.t += 1.0
            self._punkt(strecke / schritte)
        return self

    def stehe(self, sekunden: int) -> Spur:
        for _ in range(sekunden):
            self.t += 1.0
            self._punkt(0.0)
        return self

    def aus(self, sekunden: float) -> Spur:
        """Logger aus (Zündung aus): Zeit vergeht ohne Punkte."""
        self.t += sekunden
        return self

    def bearbeite(self, x0: float, x1: float, y0: float = 0.0, y1: float = 200.0,
                  abstand: float = 2.0, vorgewende: float = 4.0, v: float = 1.5) -> Spur:
        """Fährt Gassen in y-Richtung ab, gewendet wird außerhalb der Fläche."""
        x, oben = x0, False
        self.fahre(x, y0 - vorgewende, v)
        while x <= x1 + 1e-9:
            ziel = y1 + vorgewende if not oben else y0 - vorgewende
            self.fahre(x, ziel, v)
            oben = not oben
            x += abstand
            if x <= x1 + 1e-9:
                self.fahre(x, ziel, v)
        return self

    def punkte(self) -> list[Punkt]:
        return [Punkt(t, OST0 + x, NORD0 + y, q, v, b) for t, x, y, q, v, b in self.daten]

    def geografisch(self) -> list[dict]:
        zeilen = []
        for t, x, y, q, v, b in self.daten:
            lat, lon = utm_rueckwaerts(OST0 + x, NORD0 + y)
            satz = {"t": t, "lat": round(lat, 8), "lon": round(lon, 8), "q": q, "v": round(v, 2)}
            if b:
                satz["b"] = list(b)
            zeilen.append(satz)
        return zeilen

    def jsonl(self) -> bytes:
        kopf = {"typ": "kopf", "device": "test", "version": 1}
        return ("\n".join(json.dumps(z) for z in [kopf, *self.geografisch()]) + "\n").encode()

    def nmea(self) -> list[bytes]:
        """Dieselbe Spur als NMEA-Sätze (RMC + GGA je Sekunde), wie vom Empfänger."""
        from winetrack_logger.nmea import KNOTEN_IN_MS, pruefsumme

        def satz(inhalt: str) -> bytes:
            return f"${inhalt}*{pruefsumme(inhalt)}\r\n".encode("ascii")

        def grad(wert: float, stellen: int, pos: str, neg: str) -> str:
            richtung = pos if wert >= 0 else neg
            wert = abs(wert)
            g = int(wert)
            return f"{g:0{stellen}d}{(wert - g) * 60:010.7f},{richtung}"

        zeilen = []
        for z in self.geografisch():
            zeit = time.gmtime(z["t"])
            hhmmss = time.strftime("%H%M%S", zeit) + ".00"
            lat, lon = grad(z["lat"], 2, "N", "S"), grad(z["lon"], 3, "E", "W")
            knoten = z["v"] / KNOTEN_IN_MS
            zeilen.append(satz(
                f"GNRMC,{hhmmss},A,{lat},{lon},{knoten:.3f},0.0,{time.strftime('%d%m%y', zeit)},,,R"
            ))
            zeilen.append(satz(f"GNGGA,{hhmmss},{lat},{lon},{z['q']},20,0.6,300.0,M,47.0,M,1.0,0000"))
        return zeilen


def freier_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


ADMIN = "admin-token-fuer-tests-0001"
SCHLUESSEL = {"schlepper1": "geheimer-schluessel-0001", "schlepper2": "geheimer-schluessel-0002"}


@contextmanager
def starte_server(daten: Path, betriebsart: str = "konventionell",
                  sicherung: Path | None = None, zugangs_token: str = ADMIN,
                  bvl_quelle: str | None = None, avv=None,
                  geraete: dict[str, str] | None = None,
                  flurstueck_quelle: str | None = None, **parameter):
    """Startet den echten Server (uvicorn) auf einem freien Port."""
    import uvicorn

    from winetrack_server.app import erzeuge_app
    from winetrack_server.auswertung import Parameter
    from winetrack_server.dienste import Einstellungen

    cfg = Einstellungen(
        daten_verzeichnis=daten, admin_token=zugangs_token,
        geraete_schluessel=dict(SCHLUESSEL if geraete is None else geraete),
        parameter=Parameter(**parameter), betriebsart=betriebsart,
        sicherung_verzeichnis=sicherung,
        # ohne Angabe ins Leere: Tests rufen nie das echte BVL-Verzeichnis ab
        bvl_quelle=bvl_quelle or "http://127.0.0.1:9/",
        avv=avv,
        # ebenso das Kataster: ohne Angabe ins Leere
        flurstueck_quelle=flurstueck_quelle or "http://127.0.0.1:9/",
    )
    port = freier_port()
    server = uvicorn.Server(uvicorn.Config(
        erzeuge_app(cfg), host="127.0.0.1", port=port, log_level="warning"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    frist = time.time() + 10
    while not server.started:
        if time.time() > frist:
            raise RuntimeError("Testserver startet nicht")
        time.sleep(0.02)
    try:
        yield f"http://127.0.0.1:{port}"
    finally:
        server.should_exit = True
        thread.join(timeout=10)


def warte_auf_auswertung(url: str, frist_s: float = 30.0) -> None:
    """Wartet, bis der Server alle vorgemerkten Tage im Hintergrund ausgewertet hat."""
    import requests

    ende = time.time() + frist_s
    while time.time() < ende:
        status = requests.get(f"{url}/api/v1/status", headers={"X-Admin-Token": ADMIN},
                              timeout=5).json()
        if status["auswertung_offen"] == 0:
            return
        time.sleep(0.05)
    raise TimeoutError("Die Auswertung im Hintergrund wurde nicht fertig")


# ------------------------------------------------------------ Schlagkartei

def kartei_pdf(zeilen: list[str], jahr: int = 2026, bestockt: str | None = None) -> bytes:
    """Eine kleine PDF-Datei mit echtem Text, aufgebaut wie die Weinbaukartei.

    ``zeilen``: die Zeilen der Rebflächen. ``bestockt``: die im Anschreiben genannte
    bestockte Rebfläche, z. B. "0 ha 30 a 00 qm".
    """
    text = [f"Aenderungsmeldung zur Fortfuehrung der gemeinschaftlichen Weinbaukartei {jahr}."]
    if bestockt:
        text.append(f"- eine bestockte Rebfläche von {bestockt}")
    text += zeilen

    def roh(zeile: str) -> bytes:
        return (zeile.encode("cp1252").replace(b"\\", b"\\\\").replace(b"(", b"\\(")
                .replace(b")", b"\\)"))

    inhalt = b"BT /F1 9 Tf 40 800 Td 12 TL\n" + b"".join(
        b"(" + roh(z) + b") Tj T*\n" for z in text) + b"ET"
    objekte = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 595 842] /Contents 5 0 R "
        b"/Resources << /Font << /F1 4 0 R >> >> >>",
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica /Encoding /WinAnsiEncoding >>",
        b"<< /Length " + str(len(inhalt)).encode() + b" >>\nstream\n" + inhalt + b"\nendstream",
    ]
    pdf = b"%PDF-1.4\n"
    stellen = []
    for nummer, objekt in enumerate(objekte, 1):
        stellen.append(len(pdf))
        pdf += str(nummer).encode() + b" 0 obj\n" + objekt + b"\nendobj\n"
    xref = len(pdf)
    pdf += b"xref\n0 " + str(len(objekte) + 1).encode() + b"\n0000000000 65535 f \n"
    pdf += b"".join(f"{s:010d} 00000 n \n".encode() for s in stellen)
    pdf += (b"trailer\n<< /Size " + str(len(objekte) + 1).encode() + b" /Root 1 0 R >>\n"
            b"startxref\n" + str(xref).encode() + b"\n%%EOF\n")
    return pdf


@contextmanager
def starte_kataster(flurstuecke: dict[tuple[int, int, int], list[tuple[float, float]]]):
    """Ersatz für das Kataster des LGL: liefert die Umrisse der angegebenen Flurstücke.

    Schlüssel: (Gemarkungsnummer, Zähler, Nenner), Wert: Ecken in UTM. Die Liste
    ``anfragen`` am zurückgegebenen Objekt zählt die Abrufe mit.
    """
    from http.server import BaseHTTPRequestHandler, HTTPServer
    from urllib.parse import parse_qs, urlparse

    anfragen: list[tuple[int, int, int]] = []

    class Behandler(BaseHTTPRequestHandler):
        def do_GET(self):
            q = {k: v[0] for k, v in parse_qs(urlparse(self.path).query).items()}
            schluessel = (int(q["gemarkung_id"]), int(q["zaehler"]), int(q["nenner"]))
            anfragen.append(schluessel)
            ring = flurstuecke.get(schluessel)
            merkmale = [] if ring is None else [{
                "type": "Feature",
                "properties": {
                    "flurstueckskennzeichen": f"08{schluessel[0]:04d}000{schluessel[1]:05d}"
                                              f"{schluessel[2]:04d}00",
                    "gemarkung_id": schluessel[0], "gemarkung_name": "Musterdorf",
                    "gemeinde_name": "Musterdorf", "flurnummer": 0, "zaehler": schluessel[1],
                    "nenner": schluessel[2], "amtliche_flaeche": 1234},
                "geometry": {"type": "Polygon",
                             "coordinates": [[list(p) for p in [*ring, ring[0]]]]}}]
            antwort = json.dumps({"type": "FeatureCollection", "features": merkmale}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/geo+json")
            self.send_header("Content-Length", str(len(antwort)))
            self.end_headers()
            self.wfile.write(antwort)

        def log_message(self, *a):
            pass

    server = HTTPServer(("127.0.0.1", 0), Behandler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        yield type("Kataster", (), {"url": f"http://127.0.0.1:{server.server_port}/items",
                                    "anfragen": anfragen})()
    finally:
        server.shutdown()

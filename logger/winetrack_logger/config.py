"""Liest und prüft die Konfigurationsdatei (TOML)."""

from __future__ import annotations

import re
import tomllib
from dataclasses import dataclass, field
from pathlib import Path


class KonfigFehler(ValueError):
    pass


@dataclass
class Ntrip:
    host: str
    mountpoint: str
    benutzer: str
    passwort: str
    port: int = 2101


@dataclass
class Zuendung:
    pin: int
    halte_pin: int | None = None
    nachlauf_s: float = 600.0
    herunterfahren: str = ""
    aktiv_low: bool = False  # Zündung an = Pin auf Masse (z. B. "Strom weg"-Signal einer USV)


@dataclass
class Beacons:
    adressen: list[str] = field(default_factory=list)
    rssi_min: int = -85
    haltezeit_s: float = 60.0


@dataclass
class Konfig:
    device: str
    daten: Path
    server_url: str
    api_schluessel: str
    gnss_port: str = "/dev/ttyACM0"
    gnss_baud: int = 115200
    upload_intervall_s: float = 120.0
    rotation_s: float = 900.0
    led_pin: int | None = None
    ntrip: Ntrip | None = None
    zuendung: Zuendung | None = None
    beacons: Beacons = field(default_factory=Beacons)


def _pflicht(abschnitt: dict, name: str, wo: str) -> str:
    wert = abschnitt.get(name)
    if not isinstance(wert, str) or not wert.strip():
        raise KonfigFehler(f"[{wo}] {name} fehlt.")
    return wert.strip()


def lies(pfad: Path | str) -> Konfig:
    try:
        with open(pfad, "rb") as datei:
            roh = tomllib.load(datei)
    except tomllib.TOMLDecodeError as exc:
        raise KonfigFehler(f"Konfigurationsdatei ist kein gültiges TOML: {exc}") from exc
    return aus_dict(roh)


def aus_dict(roh: dict) -> Konfig:
    lg = roh.get("logger") or {}
    device = _pflicht(lg, "device", "logger")
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,40}", device):
        raise KonfigFehler("[logger] device darf nur Buchstaben, Ziffern, - und _ enthalten.")
    url = _pflicht(lg, "server_url", "logger")
    if not url.startswith(("http://", "https://")):
        raise KonfigFehler("[logger] server_url muss mit http:// oder https:// beginnen.")
    gnss = roh.get("gnss") or {}
    try:
        cfg = Konfig(
            device=device,
            daten=Path(_pflicht(lg, "daten", "logger")),
            server_url=url,
            api_schluessel=_pflicht(lg, "api_schluessel", "logger"),
            gnss_port=str(gnss.get("port", "/dev/ttyACM0")),
            gnss_baud=int(gnss.get("baud", 115200)),
            upload_intervall_s=float(lg.get("upload_intervall_s", 120)),
            rotation_s=float(lg.get("rotation_s", 900)),
        )
        if "led" in roh:
            cfg.led_pin = int(roh["led"]["pin"])
        if "ntrip" in roh:
            n = roh["ntrip"]
            cfg.ntrip = Ntrip(
                host=_pflicht(n, "host", "ntrip"),
                mountpoint=_pflicht(n, "mountpoint", "ntrip"),
                benutzer=_pflicht(n, "benutzer", "ntrip"),
                passwort=_pflicht(n, "passwort", "ntrip"),
                port=int(n.get("port", 2101)),
            )
        if "zuendung" in roh:
            z = roh["zuendung"]
            aktiv = str(z.get("aktiv", "high")).strip().lower()
            if aktiv not in ("high", "low"):
                raise KonfigFehler('[zuendung] aktiv muss "high" oder "low" sein.')
            cfg.zuendung = Zuendung(
                pin=int(z["pin"]),
                halte_pin=int(z["halte_pin"]) if "halte_pin" in z else None,
                nachlauf_s=float(z.get("nachlauf_s", 600)),
                herunterfahren=str(z.get("herunterfahren", "")),
                aktiv_low=aktiv == "low",
            )
        if "beacons" in roh:
            b = roh["beacons"]
            cfg.beacons = Beacons(
                adressen=[str(a).lower() for a in b.get("adressen", [])],
                rssi_min=int(b.get("rssi_min", -85)),
                haltezeit_s=float(b.get("haltezeit_s", 60)),
            )
    except (KeyError, TypeError, ValueError) as exc:
        if isinstance(exc, KonfigFehler):
            raise
        raise KonfigFehler(f"Ungültiger oder fehlender Wert: {exc}") from exc
    if cfg.rotation_s < 10 or cfg.upload_intervall_s < 5:
        raise KonfigFehler("rotation_s muss mindestens 10, upload_intervall_s mindestens 5 sein.")
    return cfg

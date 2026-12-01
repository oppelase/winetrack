"""Betrieb über Tailscale: Die mitgelieferte Konfiguration passt zum Server."""

import json
import re
from pathlib import Path

WURZEL = Path(__file__).parents[2]


def test_serve_konfiguration_reicht_https_an_den_server_weiter():
    serve = json.loads((WURZEL / "tailscale" / "serve.json").read_text())
    assert serve["TCP"] == {"443": {"HTTPS": True}}
    (name, web), = serve["Web"].items()
    # den Platzhalter ersetzt der Tailscale-Container durch den Namen des Servers im Netz
    assert name == "${TS_CERT_DOMAIN}:443"
    ziel = web["Handlers"]["/"]["Proxy"]
    start = (WURZEL / "server" / "winetrack_server" / "start.py").read_text()
    port = re.search(r'"--port", "(\d+)"', start).group(1)
    assert ziel == f"http://127.0.0.1:{port}"  # Tailscale leitet nur an den eigenen Rechner weiter
    assert not any(serve.get("AllowFunnel", {}).values())  # nie öffentlich ins Internet


def test_server_ist_nur_ueber_tailscale_erreichbar():
    compose = (WURZEL / "docker-compose.tailscale.yml").read_text()
    assert "network_mode: service:tailscale" in compose
    assert not re.search(r"^\s*ports:", compose, re.M)  # kein Anschluss am Rechner oder Router
    assert "TS_SERVE_CONFIG: /config/serve.json" in compose and "./tailscale:/config:ro" in compose

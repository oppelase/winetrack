#!/bin/sh
# Automatisches Update für alle Betriebe auf diesem Server (README, "Mehrere Betriebe").
#
# Holt den neuesten Stand von main. Ist er neuer als der zuletzt erfolgreich eingespielte,
# sichert verwalten.py jeden Betrieb und startet ihn mit dem neuen Stand. Scheitert das
# bei einem Betrieb, bleibt er auf dem alten Stand, und der nächste Lauf versucht es noch
# einmal. Aufruf von Hand oder über den systemd-Timer in systemd/.
set -eu
cd "$(dirname "$0")/.."
merker=mehrbetrieb/.letztes-update

git fetch --quiet origin main
neu=$(git rev-parse origin/main)
if [ -f "$merker" ] && [ "$(cat "$merker")" = "$neu" ]; then
    echo "Kein neuer Stand ($neu)."
    exit 0
fi
git merge --quiet --ff-only origin/main
echo "Neuer Stand $neu, spiele ihn in alle Betriebe ein."
cd mehrbetrieb
${WINETRACK_VERWALTEN:-python3 verwalten.py} aktualisieren
echo "$neu" > .letztes-update
# die Verwaltung im Browser mit dem neuen Stand neu starten, falls sie eingerichtet ist
systemctl try-restart winetrack-verwaltung.service 2>/dev/null || true
echo "Update fertig."

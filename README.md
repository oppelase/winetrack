# Wine-Track

Flächengenaue Arbeitszeiterfassung im Weinbau: Ein Logger auf dem Schlepper
zeichnet RTK-GPS-Positionen auf und schickt sie an einen Server im Betrieb. Der
Server ordnet die Fahrspur nachträglich den Schlägen zu und ermittelt je Einsatz
Start, Ende, Arbeitszeit, Standzeit, Pausen, Fahrer und Anbaugerät. Fahrzeiten
zwischen Hof und Schlägen werden getrennt ausgewiesen und keinem Schlag zugeordnet.
Spritzeinsätze werden im Büro zur Pflanzenschutz-Aufzeichnung ergänzt und
bestätigt; auf dem Schlepper ist dafür kein Handy nötig.

```
Schlepper                                   Betrieb
┌───────────────────────────────┐           ┌─────────────────────────────────┐
│ RTK-Empfänger ──► Logger (Pi) │  HTTPS    │ Server (Docker)                 │
│ SAPOS (NTRIP) ──►   │         │ ────────► │  Upload ► Auswertung ► Einsätze │
│ Beacons, Zündung ──►┘         │           │  FIONA-Import, Oberfläche, CSV  │
└───────────────────────────────┘           └─────────────────────────────────┘
```

## Aufbau

| Ordner | Inhalt |
|---|---|
| `server/` | Server: Auswertung, Shapefile-Import, Web-Schnittstelle, Oberfläche |
| `logger/` | Logger für den Raspberry Pi: NMEA, NTRIP, Aufzeichnung, Upload |
| `tests/`, `*/tests/` | 375 automatisierte Tests |
| `testhilfen/` | Simulierte Fahrten und Testflächen |
| `mehrbetrieb/` | Mehrere Betriebe auf einem Server, je ein eigenes Wine-Track |
| `tools/demo_daten.py` | Demodaten zum Ausprobieren ohne Hardware |

Der Server braucht nur vier kleine Python-Pakete. Geometrie, UTM-Umrechnung und
Shapefile-Lesen sind selbst geschrieben und getestet, die Daten liegen in einer
SQLite-Datei im Ordner `data/`, gesichert wird automatisch jede Nacht.

## Server starten

```bash
cp .env.example .env        # Domain, Admin-Passwort, Logger-Schlüssel, Sicherungsordner
docker compose up -d --build
```

Die Ordner `data/` und `sicherung/` werden beim ersten Start angelegt und dem Benutzer
des Servers übergeben; der Server selbst läuft nicht als root.

Es gibt zwei Wege, den Server erreichbar zu machen: öffentlich über HTTPS (dieser
Abschnitt und der nächste) oder ohne offene Ports über ein privates Netz (Abschnitt
"Tailscale statt offener Ports").

Im Normalfall laufen zwei Container: der Server selbst, nur intern erreichbar, und davor
**Caddy**, der HTTPS übernimmt. Die Oberfläche ist dann unter
`https://<WINETRACK_DOMAIN>/` erreichbar. Beim ersten Aufruf meldet man sich einmalig mit
dem `WINETRACK_ADMIN_TOKEN` an und legt die Benutzerkonten an (Abschnitt "Benutzerkonten").

### HTTPS

Die Logger senden über Mobilfunk, der Server muss also aus dem Internet
erreichbar sein. Dafür:

1. Eine Domain oder Subdomain auf den Internetanschluss des Betriebs zeigen lassen.
   Ohne feste IP-Adresse über einen DynDNS-Dienst (viele Router können das selbst).
2. Im Router die Ports 80 und 443 auf den Server weiterleiten.
3. Die Domain als `WINETRACK_DOMAIN` in die `.env` eintragen.

Caddy holt dann beim Start automatisch ein Zertifikat von Let's Encrypt und
erneuert es selbst. In der Logger-Konfiguration `server_url = "https://<domain>"`
eintragen.

Nur im Hofnetz ohne Domain (z. B. zum Ausprobieren): `WINETRACK_DOMAIN=winetrack.home.arpa`
und den Namen im Router auf den Server zeigen lassen. Caddy stellt dann ein
eigenes Zertifikat aus. Browser und Logger vertrauen ihm erst, wenn das
Stammzertifikat installiert ist:
`docker compose cp caddy:/data/caddy/pki/authorities/local/root.crt .`

### Tailscale statt offener Ports

Wer am Router keinen Port öffnen und den Server nicht ins Internet stellen will, verbindet
Schlepper, Büro und Server über [Tailscale](https://tailscale.com). Das ist ein privates,
verschlüsseltes Netz zwischen den eigenen Geräten. Server und Schlepper bauen ihre
Verbindung von innen nach außen auf, deshalb braucht es weder Portweiterleitung noch
eigene Domain oder DynDNS. Erreichbar ist der Server dann nur für Geräte, die im
eigenen Tailscale-Netz angemeldet sind: Schlepper, Büro-PC, Handy.

**1. Einmalig in der Tailscale-Verwaltung** (login.tailscale.com)

- Konto anlegen. Unter *DNS* müssen *MagicDNS* und *HTTPS Certificates* eingeschaltet sein.
- Unter *Access controls* zwei Tags anlegen und festlegen, wer den Server erreichen darf.
  Beispiel für ein Netz, das nur für Wine-Track genutzt wird (ersetzt die Vorgabe
  "jeder darf alles"; wer Tailscale auch anderweitig nutzt, ergänzt seine Regeln):

  ```json
  {
    "tagOwners": {
      "tag:winetrack-server": ["autogroup:admin"],
      "tag:schlepper":        ["autogroup:admin"]
    },
    "acls": [
      {"action": "accept", "src": ["tag:schlepper", "autogroup:member"],
       "dst": ["tag:winetrack-server:443"]}
    ]
  }
  ```

  Damit erreichen die Schlepper und die eigenen Geräte nur den Server und nur über
  HTTPS; die Schlepper untereinander und der Server in Richtung Schlepper bleiben getrennt.
- Unter *Settings → Keys* je einen *Auth key* erzeugen: einen mit `tag:winetrack-server`
  für den Server, einen mit `tag:schlepper` (wiederverwendbar) für die Schlepper.
  **Die Tags sind wichtig:** Geräte mit Tag laufen nicht ab. Ein Gerät ohne Tag müsste
  nach rund einem halben Jahr neu angemeldet werden, und der Schlepper würde bis dahin
  unbemerkt nichts mehr senden. In der Geräteliste muss bei Server und Schleppern
  "Expiry disabled" stehen.

**2. Server**

In der `.env` `TS_AUTHKEY=tskey-auth-...` eintragen (und bei Bedarf `TS_HOSTNAME`,
Standard `winetrack`); `WINETRACK_DOMAIN` wird nicht gebraucht. Dann statt der
normalen Compose-Datei starten:

```bash
docker compose -f docker-compose.tailscale.yml up -d --build
docker compose -f docker-compose.tailscale.yml logs tailscale     # bei Problemen
```

Der Server erscheint in der Tailscale-Geräteliste und ist unter
`https://winetrack.<name-des-netzes>.ts.net/` erreichbar; den vollen Namen zeigt die
Geräteliste. Das Zertifikat besorgt Tailscale beim ersten Aufruf, der deshalb einige
Sekunden dauern kann: die Seite einmal im Browser öffnen, bevor der erste Schlepper
sendet. Der Auth key wird nur für die erste Anmeldung gebraucht und kann danach aus
der `.env` entfernt werden. Die Aktualisierung des Servers läuft mit denselben
`-f docker-compose.tailscale.yml`-Befehlen.

**3. Büro**

Auf PC oder Handy Tailscale installieren und mit demselben Konto anmelden, dann die
Adresse des Servers im Browser öffnen. Ohne Tailscale ist die Oberfläche nicht
erreichbar, auch nicht im Hofnetz.

**4. Schlepper (Raspberry Pi)**

```bash
curl -fsSL https://tailscale.com/install.sh | sh
sudo tailscale up --auth-key=tskey-auth-... --hostname=schlepper1
tailscale status                                         # Server muss in der Liste stehen
curl https://winetrack.<name-des-netzes>.ts.net/health   # {"status": "ok", ...}
```

In `/etc/winetrack/logger.toml` dann
`server_url = "https://winetrack.<name-des-netzes>.ts.net"` eintragen und den Logger neu
starten (`sudo systemctl restart winetrack-logger`). Tailscale startet nach dem
Einschalten von selbst und meldet sich wieder an; der Logger wartet darauf und sendet,
sobald die Verbindung steht. Die Korrekturdaten von SAPOS laufen weiter direkt über das
Mobilfunknetz, nicht über Tailscale.

Fällt Tailscale am Schlepper aus, sammeln sich die Dateien wie bei einem Funkloch und
gehen später raus; in der Übersicht fällt der Schlepper unter "Schlepper" als still auf.

### Mehrere Betriebe auf einem Server

Sollen mehrere Betriebe Wine-Track nutzen, bekommt jeder ein **eigenes Wine-Track mit
eigener Datenbank**, eigenen Benutzerkonten und eigener Adresse. Die Betriebe sehen
voneinander nichts. Alles dafür liegt im Ordner `mehrbetrieb/`.

Voraussetzungen: ein Server mit Docker und Python 3, der aus dem Internet erreichbar ist
(Ports 80 und 443), und eine Domain, bei der `*.<Basisdomain>` auf diesen Server zeigt
(z. B. `*.wine-track.example.de`).

```bash
cd mehrbetrieb
cp .env.example .env          # WINETRACK_BASISDOMAIN und SICHERUNG_BASIS eintragen

python3 verwalten.py anlegen mustergut --betriebsart bio --schlepper schlepper1
python3 verwalten.py schlepper mustergut schlepper2   # weiterer Logger (geht auch in der Oberfläche)
python3 verwalten.py liste                            # Zustand aller Betriebe
python3 verwalten.py passwort mustergut chef          # vergessenes Passwort neu setzen
```

Bricht `anlegen` ab (kein Netz beim Bauen, Server startet nicht), denselben Befehl einfach
noch einmal geben: Der angefangene Betrieb wird mit seinen Schlüsseln fertig eingerichtet.
`schlepper` sichert den Betrieb, bevor es ihn neu startet; ohne Sicherung bleibt alles,
wie es ist.

`anlegen` richtet den Betrieb ein, startet ihn, legt das erste Chef-Konto an und zeigt
**einmalig** Adresse (`https://mustergut.<Basisdomain>`), Start-Passwort und die Schlüssel
der Logger an. Diese Angaben dem Betrieb auf sicherem Weg geben; das Passwort ändert er
unter "Mein Konto". Das Zugangs-Token jedes Betriebs bleibt beim Betreiber des Servers
(`betriebe/<name>/.env`).

| Wo | Was |
|---|---|
| `betriebe/<name>/.env` | Zugangs-Token, Schlüssel der Logger, Einstellungen des Betriebs |
| `betriebe/<name>/data/` | Datenbank des Betriebs |
| `<SICHERUNG_BASIS>/<name>/` | seine nächtlichen Sicherungen |
| `eingang/<name>.caddy` | seine Adresse im gemeinsamen Eingang (Caddy) |

**Testbetriebe mit Demodaten:** `python3 verwalten.py anlegen mustergut --demo` spielt
nach dem Anlegen drei Testschläge und einen Arbeitstag von gestern ein. So sehen
Testbenutzer sofort Einsätze, auch ohne Logger am Schlepper. Weitere Konten legt der Chef
in der Oberfläche unter "Benutzer" an, weitere Schlepper unter "Schlepper".

**Server mit vorhandenem Caddy.** Läuft auf dem Server schon ein Caddy für ein anderes
Projekt, startet Wine-Track keinen zweiten, sondern nutzt diesen. In `.env`:

- `WINETRACK_EINGANG=docker`, wenn der vorhandene Caddy in Docker läuft. Dazu
  `WINETRACK_CADDY_CONTAINER=<Name des Containers>`. `verwalten.py` hängt ihn an das Netz
  der Betriebe und lädt ihn nach dem Anlegen neu.
- `WINETRACK_EINGANG=port`, wenn Caddy direkt auf dem Server installiert ist. Dazu
  `WINETRACK_CADDY_NEULADEN=sudo systemctl reload caddy` (oder was dort passt). Jeder
  Betrieb bekommt dann einen eigenen Port ab 18080, nur auf dem Server selbst erreichbar.

In beiden Fällen kommt einmalig eine Zeile in das Caddyfile des vorhandenen Caddy, die
die Adressen der Betriebe einbindet:

```
import /pfad/zu/wine-track/mehrbetrieb/eingang/*.caddy
```

Bei einem Caddy in Docker muss dieser Ordner in den Container eingebunden sein; in der
Zeile steht dann der Pfad im Container. Jede Datei dort enthält eine vollständige Adresse
mit HTTPS-Einstellungen, sonst nichts. Lehnt Caddy beim Neuladen eine neue Adresse ab,
läuft er mit der alten Konfiguration weiter, und `verwalten.py` nimmt die Datei wieder
heraus.

**Grenzen je Betrieb:** Jeder Betrieb darf höchstens 512 MB Arbeitsspeicher (768 MB mit
Auslagerung), drei Viertel eines Prozessorkerns und 256 Prozesse belegen. So kann ein
Betrieb, etwa mit vielen großen Uploads, den Server nicht für die anderen lahmlegen. Die
Werte lassen sich in `mehrbetrieb/.env` ändern (`WINETRACK_SPEICHER`,
`WINETRACK_SPEICHER_MIT_AUSLAGERUNG`, `WINETRACK_CPUS`) und gelten ab dem nächsten Start
eines Betriebs.

**Update für alle:** `git pull`, dann `python3 verwalten.py aktualisieren`. Das Image wird
dabei nur einmal gebaut und dann jedem Betrieb zugewiesen, das spart Speicher.

**Automatisch:** `mehrbetrieb/update.sh` holt den neuesten Stand von `main` und spielt ihn
ein, wenn er neuer ist als der zuletzt erfolgreich eingespielte (gemerkt in
`mehrbetrieb/.letztes-update`). Schlägt das Update eines Betriebs fehl, bleibt er auf dem
alten Stand, und der nächste Lauf versucht es noch einmal. Wöchentlich per systemd
(Dienstag 04:30, nach der nächtlichen Sicherung; Pfad in der `.service`-Datei anpassen):

```bash
sudo cp mehrbetrieb/systemd/winetrack-update.* /etc/systemd/system/
sudo systemctl daemon-reload && sudo systemctl enable --now winetrack-update.timer
journalctl -u winetrack-update     # was das letzte Update getan hat
```

Als Quelle eignet sich das öffentliche Repository: Dann kommt bei den Betrieben nur an,
was dort bewusst veröffentlicht wurde. Jeder Betrieb
wird erst gesichert und dann neu gestartet; schlägt die Sicherung fehl, bleibt er auf dem
alten Stand und wird am Ende genannt. `liste` und `aktualisieren` enden mit einem Fehler,
wenn ein Betrieb nicht antwortet oder seine Sicherung fehlschlägt, und eignen sich so für
eine tägliche Prüfung per cron.

**Einen Betrieb beenden** geht in zwei Schritten:

```bash
python3 verwalten.py stilllegen mustergut    # letzte Sicherung, Adresse ab, Container aus
python3 verwalten.py einschalten mustergut   # rückgängig
python3 verwalten.py loeschen mustergut      # nur stillgelegt, fragt nach dem Namen
```

Stilllegen behält Daten, Sicherungen und Einstellungen; das automatische Update lässt
stillgelegte Betriebe aus, ihre Logger heben die Daten auf. Endgültig löschen entfernt
Daten, Sicherungen, Image und Adresse und lässt sich nicht rückgängig machen. Vorher die
letzte Sicherung dem Betrieb geben: Er muss seine Pflanzenschutz-Aufzeichnungen aufbewahren.

**Verwaltung im Browser.** Anlegen, stilllegen, wieder einschalten, löschen und die letzte
Sicherung herunterladen geht auch im Browser. Am sichersten ist sie nur im eigenen
Tailscale-Netz erreichbar (`freischalten --tailscale`, Adresse
`https://<server>.<netz>.ts.net:8443`), aus dem Internet dann gar nicht. Alternativ unter
`https://verwaltung.<Basisdomain>` (nur mit `WINETRACK_EINGANG=port`) oder über einen
SSH-Tunnel auf Port 18000. Wer diese
Seite bedienen kann, steuert Docker und damit den ganzen Server. Deshalb meldet man sich
mit Passwort **und** einem Einmalcode aus einer Authenticator-App an, Fehlversuche werden
gebremst, und in `mehrbetrieb/verwaltung-zugang.json` (nur für root lesbar) stehen nur
Prüfwerte. Die Oberfläche läuft auf dem Server selbst, nicht im Container, und braucht
dieselben Pakete wie der Server von Wine-Track:

```bash
cd /opt/wine-track/mehrbetrieb
sudo apt install python3-venv                     # falls noch nicht vorhanden
python3 -m venv .venv && .venv/bin/pip install -r ../server/requirements.txt
.venv/bin/python oberflaeche.py zugang admin      # zeigt einmal das Einrichtungs-Passwort
sudo tailscale up --hostname=winetrack-hetzner     # Server ins Tailscale-Netz (einmalig)
.venv/bin/python oberflaeche.py freischalten --tailscale   # nur im Tailscale-Netz
sudo cp systemd/winetrack-verwaltung.service /etc/systemd/system/
sudo systemctl daemon-reload && sudo systemctl enable --now winetrack-verwaltung
```

In der Verwaltung lässt sich bei jedem laufenden Betrieb auch das Passwort eines Kontos neu
setzen ("Passwort zurücksetzen"), etwa wenn der Chef es vergessen hat; das Konto wird dabei
überall abgemeldet. Anmeldungen (abgelehnte mit Grund) und alle Aufträge stehen im
Protokoll des Dienstes: `journalctl -u winetrack-verwaltung`. Passwörter und Codes
erscheinen dort nie.

Bei der ersten Anmeldung mit dem Einrichtungs-Passwort das Feld für den Code leer lassen.
Die Oberfläche verlangt dann ein eigenes Passwort und zeigt den Schlüssel für die
Authenticator-App. Geht das Handy verloren: `oberflaeche.py zugang admin` setzt den Zugang
zurück, danach `systemctl restart winetrack-verwaltung`. Neue Betriebe legt die Oberfläche
ohne Logger in der `.env` an; die Schlepper legt der Betrieb selbst unter "Schlepper" an.
Der Name `verwaltung` ist für Betriebe gesperrt.

Wer fremde Betriebe so betreibt, verarbeitet deren Daten im Auftrag (Arbeitszeiten von
Mitarbeitern). Dafür braucht es einen Vertrag zur Auftragsverarbeitung mit jedem Betrieb.
Wine-Track bringt ihn mit: In `mehrbetrieb/.env` `WINETRACK_AVV=ja` setzen und Anbieter,
Anschrift, E-Mail und die Unterauftragsverarbeiter (etwa den Hoster) eintragen (Vorlage in
`.env.example`). Die Angaben gehen beim Anlegen und bei jedem Aktualisieren an alle
Betriebe. Danach kommt jedes Konto eines Betriebs zuerst auf die Seite
**Auftragsverarbeitung**; erst wenn ein Chef dort dem Vertrag zugestimmt hat, ist
Wine-Track freigeschaltet. Bis dahin nimmt der Server auch keine Logger-Daten an (die
Logger behalten sie und senden später). Gespeichert werden der vollständige Vertragstext,
Name und Anschrift des Betriebs, wer zugestimmt hat und wann; die Zustimmung lässt sich
nicht ändern oder löschen und steht dem Betrieb jederzeit zum Herunterladen bereit. Ändert
sich der Vertrag (`VERSION` in `server/winetrack_server/avv.py`), müssen alle Betriebe
neu zustimmen. Der Vertragstext steht in `server/winetrack_server/templates/avv_vertrag.html`
und ist ein Entwurf ohne rechtliche Prüfung.

Im echten Betrieb noch nicht erprobt: Die Abläufe sind gegen einen Testserver geprüft,
das Zusammenspiel mit Docker und Caddy auf einem Mietserver steht noch aus.

### Benutzerkonten

Jede Person meldet sich mit eigenem Benutzernamen und Passwort an. Die Konten legt ein
Chef auf der Seite **Benutzer** an.

| Rolle | darf |
|---|---|
| **Chef** | alles: Konten verwalten, Flächen importieren, Fahrer und Geräte ändern, neu auswerten, festschreiben, Weinbaukartei einlesen, Flurstücke teilen, Pachtverträge |
| **Büro** | Einsätze bearbeiten (festgeschriebene Tage nur der Chef), Pflanzenschutz erfassen, bestätigen und stornieren, Mittel und BBCH-Stand pflegen, alles ansehen und herunterladen, außer Pachtverträgen und Besitzform |

**Ersteinrichtung:** Solange es kein Konto gibt, fragt die Anmeldeseite nach dem
Zugangs-Token (`WINETRACK_ADMIN_TOKEN` aus der `.env`). Danach als Erstes das eigene
Konto mit der Rolle Chef anlegen, abmelden und mit dem neuen Konto anmelden.

- Passwörter brauchen mindestens 10 Zeichen. Jeder ändert sein Passwort unter
  **Mein Konto**; ein Chef kann für andere ein neues setzen (z. B. wenn es vergessen wurde).
- Konten werden nicht gelöscht, sondern gesperrt. Wer gesperrt wird oder ein neues
  Passwort bekommt, ist sofort auf allen Geräten abgemeldet.
- Ein Chef-Konto bleibt immer aktiv: Das letzte lässt sich weder sperren noch herabstufen.
- Nach fünf falschen Passwörtern ist die Anmeldung mit diesem Namen fünf Minuten gesperrt,
  und zwar für den Absender der Fehlversuche. Wer von einem anderen Anschluss kommt, kann
  sich weiter anmelden: So lässt sich ein Konto nicht von Fremden blockieren.
- Bei jedem bestätigten oder stornierten Pflanzenschutz-Eintrag wird festgehalten, welches
  Konto das getan hat.
- Eine Anmeldung gilt 30 Tage auf dem jeweiligen Gerät.
- Gespeichert wird nie das Passwort selbst, nur ein Prüfwert (scrypt).

Wird das Zugangs-Token in der `.env` gewechselt (etwa weil es in falsche Hände kam), enden
alle Anmeldungen, die mit dem alten Token entstanden sind.

Das Zugangs-Token bleibt als Notzugang und für Skripte gültig (`X-Admin-Token`, siehe
"Schnittstelle") und hat die Rechte eines Chefs. Ist kein Chef mehr erreichbar: auf der
Anmeldeseite den Benutzernamen leer lassen und das Token als Passwort eingeben. Das Token
deshalb nicht weitergeben; für den Alltag sind die Konten da.

### Datensicherung

Der Server sichert die Datenbank jede Nacht (`WINETRACK_SICHERUNG_UHRZEIT`,
Standard 02:30) in den Ordner `WINETRACK_SICHERUNG_ORDNER`. Liegt dieser auf
demselben Laufwerk wie `data/`, hilft die Sicherung nicht bei einem
Festplattenschaden: Am besten ein NAS oder zweites Laufwerk einbinden.

- Jede Sicherung wird vor dem Ablegen auf Fehler geprüft.
- Behalten werden alle Sicherungen der letzten 30 Tage und danach die erste jedes
  Monats für 36 Monate (Pflanzenschutz-Aufzeichnungen: mindestens 3 Jahre).
- Am Fuß jeder Seite steht die letzte Sicherung, daneben "Jetzt sichern".
  Ist sie älter als zwei Tage oder schlägt sie fehl, erscheint ein Hinweis oben.
- War der Server zur Sicherungszeit aus, wird die Sicherung beim Start nachgeholt.

Sicherung prüfen und zurückspielen:

```bash
docker compose exec winetrack python -m winetrack_server.sicherung pruefen \
    /sicherung/winetrack_2026-11-11_023000.sqlite.gz
docker compose stop winetrack
gunzip -c sicherung/winetrack_2026-11-11_023000.sqlite.gz > data/winetrack.sqlite
rm -f data/winetrack.sqlite-wal data/winetrack.sqlite-shm
docker compose start winetrack
```

Einmal im Jahr das Zurückspielen auf einem zweiten Rechner üben; eine Sicherung,
die nie zurückgespielt wurde, ist nur eine Hoffnung.

### Ohne Hardware ausprobieren

```bash
python tools/demo_daten.py
TOKEN=...   # aus .env
DOMAIN=...  # WINETRACK_DOMAIN aus .env
curl -H "X-Admin-Token: $TOKEN" -F datei=@demo/schlaege.zip -F antragsjahr=2026 \
     https://$DOMAIN/api/v1/schlaege/import
curl -H "X-Device: schlepper1" -H "X-Api-Key: <Schlüssel aus .env>" \
     --data-binary @demo/fahrt.jsonl https://$DOMAIN/api/v1/logs
```

Danach zeigt die Oberfläche drei Einsätze, einer davon mit Mittagspause.

### FIONA-Flächen importieren

Unter `Stammdaten` ("1. Schläge aus dem Flächenantrag", über der Weinbaukartei) das
Shapefile als ZIP hochladen (`.shp`, `.dbf`, `.prj`),
zuerst mit Haken bei "nur Vorschau". Die Vorschau zeigt die vorhandenen Felder
und aus welchem Feld Kennung und Name genommen werden. Passt die automatische
Wahl nicht, die Feldnamen von Hand eintragen. Unterstützt werden ETRS89/UTM 32N
und geografische Koordinaten; Gauß-Krüger wird mit einer klaren Meldung abgelehnt.

Jeder Import gehört zu einem Antragsjahr. Fahrten werden mit den Flächen des
passenden Jahres ausgewertet, alte Auswertungen bleiben also stimmig. Nach einem
Import werden die Tage, die mit diesen Flächen ausgewertet werden, im Hintergrund
neu berechnet; oben auf jeder Seite steht, wie viele noch offen sind. Dasselbe
gilt nach Änderungen an Fahrern und Geräten und für "neu auswerten".

### Pflanzenschutz-Aufzeichnung

Ablauf im Büro, alles über die Oberfläche:

1. **Fahrer & Geräte** (unter `Stammdaten`): Beacon der Spritze als Gerät mit Arbeitsgang "Pflanzenschutz"
   eintragen, die Fahrer-Beacons mit Namen. Die Logger holen sich die Adressen selbst
   vom Server. Wechselt ein Beacon den Besitzer, dieselbe Adresse mit neuem Namen und
   "gültig ab" eintragen; ältere Einsätze behalten dann den bisherigen Namen.
2. **Mittel:** die eigenen Mittel einmal von Hand anlegen, mit Zulassungsnummer,
   Aufwandmenge je ha, Wartezeit, maximaler Anzahl Anwendungen, Reinkupfergehalt
   und dem Haken "für den Ökolandbau zulässig". Steigt die Aufwandmenge mit dem
   Stadium (auch bei Kupfer), kommen Faktoren nach BBCH dazu (Grundaufwand × Faktor);
   ohne Faktoren gilt der Grundaufwand immer. Die Angaben stehen in der
   Gebrauchsanleitung. Nicht mehr genutzte Mittel auf inaktiv setzen statt löschen.
   Schneller geht es über das **BVL-Verzeichnis** (siehe unten).
3. **BBCH-Stand:** etwa einmal pro Woche das Stadium für den Betrieb eintragen,
   abweichende Lagen einzeln.
4. **Pflanzenschutz:** Jeder Einsatz mit der Spritze erscheint unter "Noch zu
   erfassen". Wurde zwischendurch am Hof nachgefüllt oder über Mitternacht gespritzt,
   zählt das als eine Spritzung (Einsätze desselben Schleppers auf demselben Schlag
   mit höchstens 3 Stunden Abstand).
   - **Sammelerfassung** für die Spritzrunde: alle betroffenen Einsätze ankreuzen,
     die Tankmischung einmal eintragen, "Prüfen". Die Seite zeigt je Schlag Fläche,
     Anwender, BBCH, Aufwand und alle Meldungen; "Alle bestätigen" speichert. Einträge
     mit Fehlern (z. B. kein Fahrer erkannt) bleiben als Entwurf zum Nacharbeiten liegen.
   - **Einzeln** über "Erfassen": Datum, Uhrzeit, Schlag, Fläche, Anwender und BBCH sind
     vorausgefüllt; Mittel auswählen, die hinterlegte Aufwandmenge wird vorgeschlagen.
     "Prüfen" zeigt Fehler und Hinweise, "Bestätigen" speichert endgültig.
5. **Jahresbilanz:** je Schlag die Zahl der Anwendungen, die Reinkupfer-Summe und das
   früheste Lesedatum nach Wartezeit, auch als CSV für die Bio-Kontrolle.
6. **Export:** CSV oder JSON mit allen bestätigten Einträgen, eine Zeile je Mittel.

#### Mittel aus dem BVL-Verzeichnis

Das Bundesamt für Verbraucherschutz und Lebensmittelsicherheit (BVL) veröffentlicht
alle zugelassenen Pflanzenschutzmittel als offene Schnittstelle. Auf der Seite
**Mittel** lädt "Verzeichnis jetzt laden" daraus alle Mittel mit einer Anwendung in der
Weinrebe für berufliche Anwender (dauert etwa eine halbe Minute; neu laden, wenn sich
etwas geändert haben könnte, z. B. vor der Saison).

- **Suchen** nach Name oder Zulassungsnummer zeigt je Mittel die Anwendungen: gegen
  welchen Schaderreger, Aufwand nach Entwicklungsstadium, Wassermenge, Höchstzahl der
  Anwendungen, Abstand, Wartezeit. Hat ein Mittel mehrere ähnliche Anwendungen gegen
  denselben Erreger, unterscheiden sie sich meist in Nutzung (Kelter- oder Tafeltrauben),
  Wassermenge oder Generation; das steht in kleiner Schrift darunter.
- Anwendungen nur für Tafeltrauben, Rebschulen, Muttergärten, Pfropfreben oder
  Gewächshaus sind ausgeblendet; ein Haken bei der Suche zeigt sie mit an.
- Dasselbe Mittel gibt es oft unter mehreren Handelsnamen: gleiche Zulassungsnummer,
  Endung `-60`, `-61` … statt `-00`. Die Suche weist darauf hin. Übernommen wird das
  Mittel, das auf dem Kanister steht, weil dessen Nummer in die Aufzeichnung gehört.
- **Übernehmen** setzt die Werte ins Formular: Name, Zulassungsnummer, Einheit,
  Grundaufwand und Faktoren nach BBCH, Höchstzahl, Wartezeit für Keltertrauben,
  Zulassungsende und bei Kupfermitteln den Reinkupfergehalt. Gespeichert wird erst
  mit "Speichern". Bei einem vorhandenen Mittel ("BVL-Werte") bleiben Bemerkung,
  Bio-Haken und aktiv erhalten.
- Der **Reinkupfergehalt** ist aus dem Wirkstoffgehalt berechnet (z. B. 383 g/l
  Kupferhydroxid ergeben 249,5 g/l Kupfer); bitte einmal mit dem Etikett vergleichen.
- Ist die Aufwandmenge nur nach Laubwandfläche angegeben, wird keine Menge eingesetzt;
  sie steht dann zum Nachlesen im Hinweis über dem Formular.
- In der Liste der eigenen Mittel steht ein Hinweis, wenn die Zulassung laut BVL anders
  endet, erloschen ist (mit Aufbrauchfrist) oder die Zulassungsnummer unbekannt ist.
- Ob ein Mittel im Ökolandbau zulässig ist, steht nicht im BVL-Verzeichnis; den Haken
  setzt man weiter selbst.

Die eigenen Mittel ändern sich durch das Laden nie. Ist das BVL nicht erreichbar,
bleibt der bisherige Stand. Eine andere Adresse lässt sich mit `WINETRACK_BVL_QUELLE`
einstellen (nur für Tests nötig).

Geprüft wird: Anwender, Fläche und Aufwand vorhanden; im Bio-Betrieb nur Bio-Mittel
(blockiert das Bestätigen). Als Hinweis: fehlendes BBCH, abgelaufene Zulassung,
Aufwand über dem hinterlegten Wert, zu viele Anwendungen im Jahr, Reinkupfer-Summe
über der eingestellten Grenze, frühestes Lesedatum nach Wartezeit.

Anwendungen und Kupfer werden je Schlagkennung gezählt. Das stimmt auch dann, wenn
mitten in der Saison die Flächen des neuen Antragsjahres importiert werden; die
Schlagnummern sollten deshalb von Jahr zu Jahr gleich bleiben. Hat ein Einsatz kein
Gerät erkannt (Hinweis `ohne_geraet`, z. B. Batterie des Beacons leer), erscheint er
nicht von selbst als Spritzung; die Seite weist darauf hin, erfasst wird er dann über
"PS" in der Einsatzliste. Liegt das Ende eines Eintrags vor dem Beginn, gilt es für
den Folgetag.

Bestätigte Einträge sind gesperrt und lassen sich nur mit Begründung stornieren.
Name und Zulassungsnummer des Mittels werden mitgespeichert, damit die Aufzeichnung
unverändert bleibt, auch wenn das Mittel später bearbeitet wird. Einträge ohne
GPS-Einsatz (z. B. Rückenspritze) gehen über "Neuer Eintrag ohne GPS".

Der Export enthält Datum, Uhrzeit, Anwender, Schlag mit FLIK, Kultur mit EPPO-Code
(VITVI), BBCH, behandelte Fläche, Mittel mit Zulassungsnummer, Aufwand und
Gesamtmenge. Das genaue Format für die elektronische Pflicht ab 2027 ist noch
nicht festgelegt; der Export lässt sich anpassen, sobald es bekannt ist. Die
Prüfungen sind eine Hilfe, verbindlich bleiben Gebrauchsanleitung und Zulassung.

### Rebflächen (Schlagkartei)

Unter **Rebflächen** stehen die Rebflächen des Betriebs, so wie sie in der
gemeinschaftlichen Weinbaukartei geführt werden: je Flurstück Sorte, Pflanzjahr, Fläche und
Besitzform. Die Schläge aus dem Flächenantrag bleiben daneben unverändert; Arbeitszeit
und Pflanzenschutz werden weiter je Schlag gezählt.

1. **Weinbaukartei einlesen** (Chef, unter `Stammdaten`): die "Änderungsmeldung zur Fortführung der
   gemeinschaftlichen Weinbaukartei" als PDF hochladen, so wie sie vom Weinbauinstitut
   kommt (Baden-Württemberg; nicht eingescannt). Zuerst mit "nur Vorschau": Sie zeigt, wie
   viele Rebflächen gelesen wurden und ob ihre Summe zur im Anschreiben genannten
   bestockten Rebfläche passt. Lässt sich eine Zeile nicht sicher lesen, wird nichts
   übernommen; weicht die Summe ab oder fehlen viele bisherige Rebflächen, verlangt das
   Einlesen eine ausdrückliche Bestätigung. Gespeichert werden nur die gelesenen Zeilen, nicht die
   Datei. Im nächsten Jahr die neue Meldung einlesen: Die Vorschau nennt, was neu ist,
   sich geändert hat oder fehlt. Eigene Angaben bleiben, Entfallenes wird nur
   gekennzeichnet.
2. **Flurstücke:** Nach dem Einlesen holt der Server die Umrisse der Flurstücke aus dem
   Liegenschaftskataster des Landes (LGL Baden-Württemberg, freie Daten, CC BY 4.0), nur
   für die Flurstücke der Kartei. Dafür braucht der Server Zugang zum Internet (andere
   Adresse: `WINETRACK_FLURSTUECK_QUELLE`). Die Karte
   zeigt die Flurstücke nach Sorte eingefärbt, darunter gestrichelt die Schläge; jede
   Rebfläche nennt den Schlag, in dem sie liegt.
3. **Teilen** (Chef): Führt die Kartei auf einem Flurstück mehrere Rebflächen (verschiedene
   Sorten oder Pflanzjahre), steht dort "teilen". Auf der Karte zwei Punkte anklicken,
   zwischen denen die Grenze verläuft; schon beim Bewegen der Maus steht da, wie groß die
   Teile würden, zum Vergleich mit den Flächen der Kartei. Bei drei Rebflächen sind zwei
   Linien nötig; geteilt wird jeweils nur das Stück, in dem die Mitte der Linie liegt,
   so geht auch eine Teilung quer zu einer früheren Linie. Die Linie lässt sich mit
   Pfeilen in kleinen Schritten verschieben (auch auf dem Tablet) und gleichlaufend zur
   vorigen ziehen. Die Stücke werden nach ihrer Größe zugeordnet; die Zuordnung lässt sich
   ändern, die letzte Linie zurücknehmen. Ändern sich in einer neuen Kartei Sorte, Fläche
   oder Zahl der Rebflächen eines Flurstücks, wird seine Teilung aufgehoben; die Vorschau
   nennt die betroffenen Flurstücke.
4. **Eigene Angaben** je Rebfläche (Chef): Name, Klon, Unterlage, Zeilenbreite,
   Stockabstand, Erziehungsart, Bemerkung und die **Bio-Markierung** mit freiwilligem
   Datum "Umstellung begonnen am". Mit Datum gilt die Fläche drei Jahre lang als "in
   Umstellung", danach als Bio; ohne Datum gleich als Bio. Die Angabe lässt sich in einem
   Schritt für alle Rebflächen des Flurstücks oder des Betriebs übernehmen. Liste, Summen
   und CSV zeigen sie. Das ist eine Merkhilfe; maßgeblich ist die Bescheinigung der
   Kontrollstelle. Mit der Betriebsart des Servers (`WINETRACK_BETRIEBSART`, Prüfung der
   Pflanzenschutzmittel) hat die Markierung nichts zu tun.
5. **Pachtverträge** (nur Chef, auch die Besitzform sieht nur er): Verpächter mit
   Anschrift, Telefon und E-Mail, Beginn, Ende, Kündigungsfrist, Pachtpreis, die
   Flurstücke des Vertrags und der Vertrag als PDF (höchstens 15 MB). Die Datei liegt in
   der Datenbank und ist damit in jeder Datensicherung enthalten. Ein halbes Jahr vor dem
   Ende eines Vertrags erscheint ein Hinweis auf der Startseite. Pachtflächen der Kartei
   ohne Vertrag listet die Seite eigens auf.

Die Liste lässt sich durchsuchen, filtern und als CSV laden (`/kartei.csv`; Besitzform und
Verpächter nur für den Chef).

**Arbeitszeit je Sorte und Rebfläche** (`Rebflächen` → "Arbeitszeit je Sorte und
Rebfläche", auch von der Übersicht der Einsätze aus): Die Einsätze bleiben, wie sie je
Schlag erfasst sind; ihre Zeiten ändern sich dadurch nie. Zusätzlich verteilt Wine-Track
ihre Arbeitszeit auf die Rebflächen, die im Schlag des Einsatzes liegen:

- nach der **Fahrspur**: Jede Position zählt für die Rebfläche, in der sie liegt (drei
  Meter Spielraum am Rand). Zeit außerhalb, etwa beim Wenden, zählt anteilig für die
  befahrenen Rebflächen. Ist ein Flurstück mit mehreren Rebflächen noch nicht geteilt,
  kann die Fahrspur sie nicht unterscheiden: Die Zeit im Flurstück wird dann nach der
  Nettofläche aufgeteilt und als geschätzt ausgewiesen.
- **von Hand gewählt**: Beim "Einsatz von Hand" lässt sich die Rebfläche angeben; auf der
  Seite jeder Rebfläche steht dafür ein Knopf, Schlag und Rebfläche sind dann vorbelegt.
  Die Wahl geht einer Fahrspur vor.
- **nach Fläche geschätzt**, wenn es keine Fahrspur gibt (Handarbeit ohne Angabe): nach
  der Fläche, mit der die Rebflächen im Schlag liegen. Unbestockte Flächen bekommen dabei
  nichts, solange es im Schlag bestockte gibt.

Die Seite zeigt je Sorte die Summe und die Arbeitsgänge, mit Stunden je Hektar, darunter
dasselbe je Rebfläche; geschätzte Zeit ist ausgewiesen. Die einzelnen Zeiten gibt es als
CSV. Auf der Seite jeder Rebfläche stehen ihre Arbeitszeit je Jahr und die Einsätze
dahinter. Voraussetzung: Die Umrisse der Flurstücke sind geladen und Flurstücke mit
mehreren Sorten geteilt. Ändern sich die Umrisse (neue Kartei, Teilung) oder kommen Daten
nach, wird neu verteilt. Beim Festschreiben wird die Verteilung für alle Tage bis dahin
berechnet und bleibt dann stehen. Sind die Rohpositionen schon gelöscht, bleibt die
Verteilung aus der Fahrspur. Pflanzenschutz bleibt je Schlag.

Auf einem Server für mehrere Betriebe nennt der Vertrag zur Auftragsverarbeitung die Daten
der Verpächter; nach diesem Update stimmt jeder Betrieb der neuen Fassung einmal zu.

### Schnittstelle

| Aufruf | Zweck |
|---|---|
| `POST /api/v1/logs` | Upload des Loggers (`X-Device`, `X-Api-Key`) |
| `POST /api/v1/schlaege/import` | Shapefile-Import (`datei`, `antragsjahr`, `vorschau`) |
| `GET /api/v1/schlaege` | Liste der Schläge |
| `GET /api/v1/einsaetze?von=&bis=&device=` | Einsätze als JSON |
| `GET /api/v1/einsaetze.csv` | Einsätze für Excel |
| `GET /api/v1/fahrten?von=&bis=` | Fahrten als JSON (`fahrten.csv` für Excel) |
| `PUT /api/v1/beacons` | Beacons Fahrern und Geräten zuordnen (optional `gueltig_ab`) |
| `GET /api/v1/logger/beacons` | Beacon-Adressen für den Logger (`X-Device`, `X-Api-Key`) |
| `POST /api/v1/auswertung/neu?von=&bis=` | Tage zur Neuauswertung im Hintergrund vormerken |
| `GET /api/v1/status` | offene Auswertungen, letzte Datensicherung |
| `GET /bilanz.csv?jahr=` | Jahresbilanz Pflanzenschutz je Schlag |
| `GET /api/v1/pflanzenschutz.csv?von=&bis=` | Pflanzenschutz-Aufzeichnungen für Excel |
| `GET /api/v1/pflanzenschutz.json?von=&bis=` | dieselben als JSON |

Alle außer den beiden Aufrufen des Loggers verlangen eine Anmeldung: im Browser das
eigene Konto, in Skripten das Zugangs-Token im Kopf `X-Admin-Token`. Import,
Neuauswertung und das Ändern der Beacons sind der Rolle Chef vorbehalten. Ändernde
Aufrufe von einer fremden Webseite werden abgelehnt.

## So wird ausgewertet

1. Jeder Punkt gehört zu dem Schlag, in dem er liegt, sonst zum nächstgelegenen
   innerhalb des Puffers (Vorgewende, Weg am Feldrand).
2. An der Grenze zweier eigener Schläge wird erst gewechselt, wenn der andere
   Schlag 20 Sekunden lang besser passt. Das verhindert Flattern.
3. Kurzes Verlassen (Nachfüllen) und Pausen mit Zündung aus unterbrechen den
   Einsatz nicht. Vorbeifahrten sind kein Einsatz. Ob ein Aufenthalt lang genug für
   einen Einsatz war, entscheidet die Zeit auf dem Schlag selbst: Führt der Weg zum
   Nachfüllen kurz über die Ecke eines Nachbarschlags, entsteht dort kein Einsatz.
4. Auffälliges wird markiert statt geraten: `grenzfall` (überwiegend direkt an
   der Grenze zum Nachbarschlag), `gps_ungenau` (überwiegend ohne RTK),
   `mit_pause`, `ohne_geraet` und `ohne_fahrer` (kein Beacon erkannt, obwohl welche
   eingetragen sind), `von_hand` (im Büro geändert).
5. Der Arbeitsgang kommt vom Anbaugerät. Waren zwei Geräte mehr als die halbe Zeit
   gleichzeitig dabei (z. B. Laubschneider und Mulcher), stehen beide im Einsatz.

| Einstellung in `.env` | Standard | Bedeutung |
|---|---|---|
| `WINETRACK_PUFFER_M` | 8 | Rand um den Schlag, der dazuzählt |
| `WINETRACK_MIN_DAUER_S` | 120 | kürzere Aufenthalte sind kein Einsatz |
| `WINETRACK_LUECKE_MAX_S` | 300 | so lange darf die Fläche verlassen werden |
| `WINETRACK_PAUSE_MAX_S` | 3600 | so lange darf der Logger aus sein |
| `WINETRACK_WECHSEL_S` | 20 | Trägheit beim Wechsel zum Nachbarschlag |
| `WINETRACK_STAND_V_MS` | 0.3 | darunter steht der Schlepper |
| `WINETRACK_STAND_MIN_S` | 60 | erst ab hier zählt Stillstand als Standzeit |
| `WINETRACK_FAHRT_MIN_S` | 30 | kürzere Bewegungen außerhalb der Schläge sind keine Fahrt |
| `WINETRACK_KOMBI_ANTEIL` | 0.5 | so oft muss ein zweites Gerät dabei sein, um mitzuzählen |

Nach einer Änderung den Container neu starten und in der Übersicht "neu auswerten"
klicken. Die Neuauswertung läuft im Hintergrund; oben auf jeder Seite steht, wie viele
Tage noch offen sind.

Zeiten je Einsatz: Dauer gesamt = Ende − Start; Arbeitszeit = Dauer − Pause.
Stillstand im Schlag (Störung beheben, einstellen, nachfüllen am Feldrand) ist
Arbeit und wird zusätzlich als "davon Stand" ausgewiesen. Pause ist die Zeit mit
ausgeschaltetem Logger. Die Übersicht summiert je Schlag und Arbeitsgang und rechnet
Stunden je Hektar aus.

### Kontrollieren, korrigieren, festschreiben

- **Schlepper:** Die Übersicht zeigt je Logger, wann zuletzt Daten kamen und wie hoch
  der RTK-Anteil war. Ein Logger, der länger als eine Woche schweigt oder überwiegend
  ohne RTK fährt, wird rot markiert.
- **Karte:** Fahrspur eines Tages über den Schlägen, Einsätze farbig, Fahrten grau.
  Die Karte braucht kein Internet und zeigt keine Luftbilder.
- **Einsatz ändern:** Schlag, Zeiten, Fahrer, Arbeitsgang und Gerät lassen sich von
  Hand ändern, Einsätze löschen oder neu anlegen. Unter dem Schlepper "Handarbeit"
  werden Arbeiten ohne Schlepper eingetragen (Rebschnitt, Heften, Lese), damit sie in
  den Summen je Schlag erscheinen. Ein von Hand geänderter Tag wird für diesen
  Schlepper nicht mehr automatisch ausgewertet, bis man ihn wieder freigibt. Kommen für
  so einen Tag noch Daten nach, steht das oben in der Übersicht; dort entscheidet man, ob
  der Tag neu berechnet wird oder die Korrektur bleibt. Zwei Einsätze desselben Schleppers
  dürfen sich nicht überschneiden (bei "Handarbeit" schon: dort arbeiten mehrere gleichzeitig).
- **Festschreiben:** Bis zum eingetragenen Datum wird nichts mehr neu berechnet, auch
  nicht nach einem Flächenimport, geänderten Beacons oder Einstellungen. Abgerechnete
  Monate so schützen. Kommen für einen festgeschriebenen Tag noch Daten nach (Logger
  war lange ohne Netz), wird nur dieser Tag ausgewertet. Einsätze an festgeschriebenen
  Tagen von Hand ändern, löschen oder den Tag neu auswerten lassen darf nur der Chef.

Arbeit über Mitternacht: Ein Einsatz gehört ganz zu dem Tag, an dem er beginnt, auch
wenn er erst nach Mitternacht endet; dasselbe gilt für Fahrten. Er erscheint einmal, mit
dem Datum des Beginns. Ist ein Nachbartag festgeschrieben oder von Hand korrigiert, bleibt
dort alles, wie es steht, und der andere Tag schließt daran an: Es wird nichts doppelt
gezählt und nichts geht verloren. Nach dem Update auf Version 0.4.0 wertet der Server
dafür einmal alle nicht gesperrten Tage im Hintergrund neu aus.

Fahrten: Jede Bewegung außerhalb der Einsätze (Hof, Wege, Wechsel zwischen
entfernten Schlägen) ist eine Fahrt mit Beginn, Ende, Fahrzeit, Strecke und Fahrer.
Fahrten gehören zu keinem Schlag; die Übersicht zeigt sie je Tag und Schlepper,
`/api/v1/fahrten.csv` liefert jede einzelne. Kurzes Verlassen der Fläche innerhalb
eines Einsatzes (z. B. Nachfüllen am Feldrand, bis `WINETRACK_LUECKE_MAX_S`) bleibt
Teil des Einsatzes.

## Logger auf dem Raspberry Pi

**Schlepper anlegen.** Jeder Logger meldet sich mit einem Namen und einem eigenen
Schlüssel beim Server an. Den legt der Chef in der Oberfläche unter "Schlepper" an:
Name eingeben, "Schlepper anlegen". Wine-Track zeigt dann **einmalig** die drei Zeilen
`device`, `server_url` und `api_schluessel` für die `logger.toml` an. Der Schlepper kann
sofort senden, ein Neustart des Servers ist nicht nötig. Auf derselben Seite bekommt ein
Logger einen neuen Schlüssel (Pi verloren oder getauscht; der alte gilt dann nicht mehr)
oder wird gesperrt. Gelöscht wird ein Schlepper nie, weil seine Einsätze an seinem Namen
hängen. Logger aus `WINETRACK_GERAETE` in der `.env` gelten weiter wie bisher und lassen
sich nur dort ändern.

```bash
sudo useradd --system --groups dialout,gpio,bluetooth winetrack
sudo mkdir -p /opt/winetrack /etc/winetrack /var/lib/winetrack
sudo cp -r logger /opt/winetrack/
sudo python3 -m venv --system-site-packages /opt/winetrack/venv   # nutzt lgpio/gpiozero des Systems
sudo /opt/winetrack/venv/bin/pip install -r /opt/winetrack/logger/requirements.txt
sudo cp logger/config.example.toml /etc/winetrack/logger.toml   # anpassen
sudo chown -R winetrack /var/lib/winetrack /etc/winetrack && sudo chmod 600 /etc/winetrack/logger.toml
sudo cp logger/winetrack-logger.service /etc/systemd/system/
sudo systemctl daemon-reload && sudo systemctl enable --now winetrack-logger
journalctl -u winetrack-logger -f      # Mitlesen
```

Das Paket `lgpio` lässt sich auf aktuellem Raspberry Pi OS nicht per `pip` bauen; das
System bringt es mit (`python3-lgpio`, `python3-gpiozero`), deshalb oben
`--system-site-packages`.

**Zündung über eine USV-Platine (Geekworm X728).** Die Skripte der Platine installieren
(Dienst `x728-pwr`). Sie meldet fehlenden Strom am Pin 6 mit hohem Pegel, deshalb in
`[zuendung]`: `pin = 6`, `aktiv = "low"`, kein `halte_pin`, und
`herunterfahren = "sudo /usr/local/bin/xSoft.sh 0 26"`. Dafür braucht der Benutzer
`winetrack` das Recht, dieses Skript per sudo ohne Passwort aufzurufen.

Der Empfänger muss NMEA-Sätze GGA und RMC mit 1 Hz über USB ausgeben. Als Anschluss
am besten den festen Namen unter `/dev/serial/by-id/` eintragen, dann findet der
Logger den Empfänger auch nach kurzem Abziehen wieder. Für das Herunterfahren braucht
der Benutzer `winetrack` das Recht, `shutdown` per sudo ohne Passwort aufzurufen.

**Beacons einstellen.** Der Logger wertet nur die Bluetooth-Adresse und die
Signalstärke aus; ob der Beacon als iBeacon oder Eddystone sendet, ist gleich.

- Der Beacon muss dauerhaft dieselbe Adresse senden. Handys, Uhren und AirTags
  wechseln ihre Adresse und eignen sich nicht.
- Sendeabstand: die Werkseinstellung von wenigen Sekunden lassen (z. B. 3 Sekunden).
  Kürzer kostet nur Batterie. Länger als etwa 10 Sekunden ist bei Bluetooth Low Energy
  nicht vorgesehen und nützt der Batterie kaum noch.
- Am Logger gilt ein Beacon 60 Sekunden nach dem letzten Empfang noch als anwesend
  (`haltezeit_s`). Das überbrückt verpasste Aussendungen; ein angebautes Gerät bleibt
  ohnehin lange am Schlepper. Die Haltezeit sollte mindestens das Zehnfache des
  Sendeabstands sein. Zu kurz gewählt, hängt der Beacon an zu wenigen Positionen, und
  der Einsatz bekommt den Hinweis `ohne_geraet`.
- Sendeleistung eher niedrig lassen und mit `rssi_min` abgrenzen, damit ein im Hof
  abgestelltes Gerät nicht miterfasst wird. Am besten vor Ort ausprobieren.

Verhalten bei Störungen: Ist der Empfänger nicht lesbar (Wackelkontakt), versucht der
Logger alle zwei Sekunden, ihn neu zu öffnen. Das gilt auch, wenn er schon beim Start
fehlt: Der Logger läuft dann trotzdem und überwacht die Zündung, damit der Rechner bei
Stromausfall herunterfährt. Wird während des letzten Uploads nach
"Zündung aus" wieder gestartet, fährt der Rechner nicht herunter, sondern zeichnet
weiter auf. Die Beacon-Adressen holt der Logger bei jedem Upload vom Server und merkt
sie sich für Fahrten ohne Netz; Adressen in der Konfiguration gelten zusätzlich.

Der Logger schreibt alle 15 Minuten eine neue Datei, sichert alle 5 Sekunden auf
die Karte und überträgt, sobald der Server erreichbar ist. Ohne Netz sammeln
sich die Dateien und gehen später raus. Doppelt gesendete Daten erkennt der Server.

## Tests

```bash
pip install -r requirements-dev.txt
pytest                      # alle 358 Tests, rund eine Minute
ruff check . && mypy server/winetrack_server logger/winetrack_logger
```

| Bereich | Was geprüft wird |
|---|---|
| Geometrie | UTM-Umrechnung gegen eine unabhängige zweite Formel und den Meridianbogen, Hin- und Rückrechnung, Flächen mit Löchern |
| Shapefile | Koordinatensysteme, Umlaute, Löcher, beschädigte und falsche Dateien |
| Auswertung | 25 Szenarien (Vorgewende, Nachfüllen, Pause, Grenzfahrt, Rauschen, Wechsel) plus 25 Zufallsfahrten |
| Schnittstelle | gegen den laufenden Server: Zugangsschutz, Duplikate, Stückel-Upload, defekte Daten, Neuimport |
| Logger | NMEA, NTRIP gegen nachgebauten Dienst, Stromausfall, Serverausfall, Zündungslogik, USB-Störung, voller Speicher |
| Gesamtkette | simulierter Empfänger → Logger → Server → Einsatz, Beacons aus dem Büro |
| Praxisfälle | Nachfüllen, Flächenimport mitten in der Saison, Beacon-Wechsel, Sammelerfassung, Jahresbilanz, Korrektur von Hand, Festschreiben, Karte, Lebenszeichen, Löschfrist |
| Pflanzenschutz | Faktoren, BBCH-Vorschlag, alle Prüfungen; im Büro vom Spritzeinsatz über Entwurf und Bestätigung bis Export und Storno |

## Grenzen dieser Version

- Die Karte zeigt nur die eigenen Schläge und die Fahrspur, kein Luftbild.
- Es gibt die Rollen Chef und Büro. Eine eigene Rolle für Fahrer (nur die eigene
  Spritzung erfassen) fehlt noch, ebenso der Vermerk, wer einen Eintrag bestätigt hat.
- Die Stellschrauben der Auswertung stehen in `.env`, nicht in der Oberfläche.
- Schläge teilen oder zusammenlegen geht nur über das Shapefile.
- Als behandelte Fläche wird die Schlagfläche laut Antrag vorgeschlagen, nicht die
  per GPS tatsächlich befahrene Fläche; bei Teilbehandlung von Hand anpassen.
- Mittel lassen sich aus dem BVL-Verzeichnis übernehmen; ob ein Mittel für den
  Ökolandbau zulässig ist, steht dort nicht. Ein Abgleich mit der
  Betriebsmittelliste fehlt noch.

## Datenschutz

Sobald Mitarbeiter fahren, werden Beschäftigtendaten verarbeitet: Die Fahrer
müssen informiert sein, und Zweck und Aufbewahrung sollten schriftlich geregelt
werden. Der Logger speichert nur die eingetragenen Beacons, keine fremden
Bluetooth-Geräte.

Die sekundengenauen Positionen bleiben ohne weitere Einstellung unbegrenzt
gespeichert. Mit `WINETRACK_ROHDATEN_TAGE=730` in `.env` werden Positionen und
Rohdateien gelöscht, die älter sind als die angegebene Zahl von Tagen (mindestens 30).
Einsätze, Fahrten und Pflanzenschutz-Aufzeichnungen bleiben erhalten; so alte Tage
lassen sich dann aber nicht mehr neu auswerten und auf der Karte nicht mehr ansehen.

## Lizenz

Copyright (C) 2026 Alexander Becker

Wine-Track ist freie Software unter der GNU Affero General Public License, Version 3
oder (nach Ihrer Wahl) jeder späteren Version, siehe `LICENSE`. Sie dürfen das Programm
nutzen, verändern und weitergeben. Wer eine veränderte Fassung weitergibt oder anderen
über ein Netzwerk zur Nutzung anbietet, muss den Quellcode seiner Änderungen unter
derselben Lizenz zugänglich machen. Die Software wird ohne jede Gewährleistung
bereitgestellt.

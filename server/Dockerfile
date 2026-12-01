FROM python:3.13-slim

RUN groupadd --system --gid 10001 winetrack \
    && useradd --system --uid 10001 --gid 10001 --no-create-home winetrack \
    && mkdir /data /sicherung && chown winetrack:winetrack /data /sicherung
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY winetrack_server ./winetrack_server

# Der Start läuft kurz als root, übergibt Daten- und Sicherungsordner an den Benutzer
# winetrack und gibt die Rechte dann ab (winetrack_server/start.py). Der Server selbst
# läuft nie als root. So klappt auch der erste Start mit frisch angelegten Ordnern.
ENV WINETRACK_DATEN=/data WINETRACK_SICHERUNG=/sicherung PYTHONUNBUFFERED=1
VOLUME ["/data", "/sicherung"]
EXPOSE 8080
HEALTHCHECK --interval=30s --timeout=5s --retries=3 CMD \
  python -c "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8080/health', timeout=4).status == 200 else 1)"
CMD ["python", "-m", "winetrack_server.start"]

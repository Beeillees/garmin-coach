# Feste Basis mit Python. Neuere Supervisor-Versionen setzen BUILD_FROM auf ein
# Alpine-Image ohne Python, deshalb wird das Image hier direkt angegeben.
FROM python:3.12-slim-bookworm

# MALLOC_ARENA_MAX: glibc legt sonst je Thread eine eigene Speicher-Arena an (bis 8 × CPU-Kerne) und
# behält freigegebenen Speicher darin; mit Sync-, Hintergrund- und MCP-Threads wuchs der Prozess so
# stufenweise. Zusammen mit memtrim.py bleibt der Speicher nach großen Abfragen nicht hängen (0.15.5).
ENV PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    MALLOC_ARENA_MAX=2

# Zeitzonen-Daten, damit der Zeitplan in lokaler Zeit läuft (TZ setzt Home Assistant)
RUN apt-get update && apt-get install -y --no-install-recommends tzdata \
    && rm -rf /var/lib/apt/lists/*

COPY requirements.txt /app/requirements.txt
RUN pip install -r /app/requirements.txt

COPY app/ /app/
COPY ha_integration/ /app/ha_integration/
WORKDIR /app

CMD ["python", "-u", "/app/main.py"]

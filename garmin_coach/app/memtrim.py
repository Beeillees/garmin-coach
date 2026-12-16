"""Freigegebenen Speicher an das System zurückgeben (ab 0.15.5).

Python gibt Speicher nach großen Auswertungen zwar intern frei, glibc behält die Seiten aber im
Prozess, vor allem in den Arenen der Worker-Threads (MCP-Werkzeuge, HA-Sensoren, Sync). Dadurch
wuchs der belegte Speicher nach jedem vollen Sync und jeder großen Abfrage stufenweise und fiel erst
beim Neustart wieder. malloc_trim(0) gibt die freien Seiten aller Arenen zurück.

request() ist billig und darf überall aufgerufen werden: Ein Hintergrund-Thread räumt auf, sobald
einige Sekunden Ruhe ist, damit mehrere Aufrufe kurz hintereinander nur ein Aufräumen auslösen.
"""

import ctypes
import gc
import logging
import threading

log = logging.getLogger("garmin_coach.memtrim")

QUIET_S = 5.0

try:
    _libc = ctypes.CDLL("libc.so.6")
    _malloc_trim = _libc.malloc_trim
    _malloc_trim.argtypes = [ctypes.c_size_t]
    _malloc_trim.restype = ctypes.c_int
except (OSError, AttributeError):  # kein glibc (z. B. Alpine/musl): nur gc
    _malloc_trim = None

_wake = threading.Event()
_started = False
_start_lock = threading.Lock()


def trim() -> None:
    """Sofort aufräumen (gc + malloc_trim)."""
    gc.collect()
    if _malloc_trim is not None:
        try:
            _malloc_trim(0)
        except Exception as e:  # darf nie stören
            log.debug("malloc_trim fehlgeschlagen: %s", e)


def _worker() -> None:
    while True:
        _wake.wait()
        # warten, bis QUIET_S lang keine neue Anfrage kam
        while True:
            _wake.clear()
            if not _wake.wait(QUIET_S):
                break
        trim()


def request() -> None:
    """Aufräumen anstoßen (nach großen Abfragen, Syncs, Sensor-Abrufen)."""
    global _started
    if not _started:
        with _start_lock:
            if not _started:
                threading.Thread(target=_worker, name="memtrim", daemon=True).start()
                _started = True
    _wake.set()

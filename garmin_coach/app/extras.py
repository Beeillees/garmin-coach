"""Zusatzdaten aus Garmin Connect (ab 0.15): Health Status, Aktivitäts-Details mit Stamina,
Laufleistungs-Schwelle (FTP Running) als Verlauf und Tagesverläufe von Puls und Stress.

Alles wird beim vollen Sync aktualisiert; die Historie wird in Stücken nachgeladen, damit ein
einzelner Sync nicht stundenlang läuft.

Tabellen
  daily_raw (source 'health_status')  Garmins Abgleich von HRV, Ruhepuls, SpO2, Hauttemperatur und
                                      Atmung mit dem persönlichen Basisbereich (ein Eintrag pro Tag)
  activity_detail                     summaryDTO der Aktivitäts-Detailansicht: Stamina (Start, Ende,
                                      Minimum), Workout-Erfüllung, Impact Load, RPE/Gefühl, min. HF ...
  power_history                       FTP Laufen (W) und W/kg je Tag, wie von Garmin berechnet
  intraday_raw                        Rohkurven je Tag: 'hr' (alle 2 min), 'stress' (alle 3 min, mit
                                      Body Battery)
  intraday_day                        daraus abgeleitet: Stundenwerte und Tagesmarker (siehe intraday.py)
"""

import json
import logging
import time
from datetime import date, timedelta

from db import Store, now_iso

log = logging.getLogger("garmin_coach.extras")

PAUSE_S = 0.6

SCHEMA = """
CREATE TABLE IF NOT EXISTS activity_detail (
    activity_id INTEGER PRIMARY KEY,
    fetched_at  TEXT NOT NULL,
    status      TEXT NOT NULL,          -- ok, fehler
    data        TEXT,                   -- summaryDTO als JSON
    error       TEXT
);

CREATE TABLE IF NOT EXISTS power_history (
    day        TEXT PRIMARY KEY,        -- YYYY-MM-DD
    ftp_w      REAL,                    -- Laufleistungs-Schwelle in Watt
    w_kg       REAL,                    -- Garmins Leistung/Gewicht (FTP / Gewicht)
    fetched_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS intraday_raw (
    day        TEXT NOT NULL,
    source     TEXT NOT NULL,           -- hr, stress
    fetched_at TEXT NOT NULL,
    data       TEXT,                    -- JSON, NULL wenn Garmin nichts (mehr) liefert
    PRIMARY KEY (day, source)
);

CREATE TABLE IF NOT EXISTS intraday_day (
    day        TEXT PRIMARY KEY,
    version    INTEGER NOT NULL,
    updated_at TEXT NOT NULL,
    data       TEXT NOT NULL            -- JSON: Stundenwerte und Tagesmarker
);

CREATE TABLE IF NOT EXISTS extras_state (
    key   TEXT PRIMARY KEY,
    value TEXT
);
"""

# Wie viel Historie pro vollem Sync nachgeladen wird
DETAIL_BATCH = 300          # Aktivitäts-Details (ein Abruf je Einheit)
INTRADAY_BATCH_DAYS = 120   # Tage Tagesverlauf (zwei Abrufe je Tag)
# Historie im Hintergrund-Thread: Stückgröße und Pause zwischen den Stücken
BG_DETAIL_BATCH = 40
BG_INTRADAY_DAYS = 15
BG_PAUSE_S = 20
INTRADAY_STOP_EMPTY = 21    # so viele leere Tage am Stück: Garmin hat ab hier nichts mehr
HISTORY_START = date(2022, 1, 1)
HEALTH_CHUNK_DAYS = 28
REFRESH_RECENT_DAYS = 3     # die letzten Tage immer neu holen (Garmin ergänzt nachträglich)


def init(store: Store) -> None:
    store.conn.executescript(SCHEMA)
    store.conn.commit()


def _state(store: Store, key: str, default=None):
    row = store.conn.execute("SELECT value FROM extras_state WHERE key=?", (key,)).fetchone()
    return default if row is None else row[0]


def _set_state(store: Store, key: str, value) -> None:
    store.conn.execute("INSERT OR REPLACE INTO extras_state(key, value) VALUES(?,?)", (key, str(value)))
    store.conn.commit()


def _days(start: date, end: date):
    d = start
    while d <= end:
        yield d
        d += timedelta(days=1)


# --- Health Status ---------------------------------------------------------------

def _save_health(store: Store, entries) -> int:
    n = 0
    for e in entries or []:
        day = (e or {}).get("calendarDate")
        if day:
            store.save_daily(day[:10], "health_status", e)
            n += 1
    return n


def sync_health_status(g, store: Store, days_back: int) -> int:
    """Health Status der letzten Tage; einmalig zusätzlich die Historie (rückwärts in 4-Wochen-
    Stücken, bis Garmin nichts mehr liefert)."""
    today = date.today()
    n = _save_health(store, g.get_health_status_range((today - timedelta(days=max(days_back, 3) - 1)).isoformat(),
                                                      today.isoformat()))
    if _state(store, "health_history_done") != "1":
        end = today - timedelta(days=max(days_back, 3))
        empty = 0
        while end >= HISTORY_START and empty < 3:
            start = end - timedelta(days=HEALTH_CHUNK_DAYS - 1)
            try:
                got = _save_health(store, g.get_health_status_range(start.isoformat(), end.isoformat()))
            except Exception as e:
                log.warning("Health-Status-Historie %s–%s fehlgeschlagen: %s", start, end, e)
                return n
            n += got
            empty = 0 if got else empty + 1
            end = start - timedelta(days=1)
            time.sleep(PAUSE_S)
        _set_state(store, "health_history_done", "1")
        log.info("Health-Status-Historie geladen (bis %s zurück)", end + timedelta(days=1))
    return n


# --- Aktivitäts-Details -----------------------------------------------------------

def _detail_todo(store: Store, limit: int) -> list:
    """Neueste zuerst: Einheiten ohne Details, dazu die der letzten 2 Tage (Garmin rechnet nach)."""
    since = (date.today() - timedelta(days=2)).isoformat()
    return [r[0] for r in store.conn.execute(
        """SELECT a.activity_id FROM activities a LEFT JOIN activity_detail d USING(activity_id)
           WHERE d.activity_id IS NULL OR (d.status='fehler' AND d.fetched_at < ?)
              OR (a.start_local >= ? AND d.fetched_at < ?)
           ORDER BY a.start_local DESC LIMIT ?""",
        ((date.today() - timedelta(days=7)).isoformat(), since, since, limit)).fetchall()]


def sync_activity_details(g, store: Store, limit: int = DETAIL_BATCH) -> int:
    todo = _detail_todo(store, limit)
    n = 0
    for aid in todo:
        try:
            js = g.get_activity(str(aid)) or {}
            dto = js.get("summaryDTO") or {}
            store.conn.execute(
                "INSERT OR REPLACE INTO activity_detail(activity_id, fetched_at, status, data, error) "
                "VALUES(?,?,?,?,NULL)", (aid, now_iso(), "ok", json.dumps(dto, ensure_ascii=False)))
            n += 1
        except Exception as e:
            store.conn.execute(
                "INSERT OR REPLACE INTO activity_detail(activity_id, fetched_at, status, data, error) "
                "VALUES(?,?,?,NULL,?)", (aid, now_iso(), "fehler", repr(e)[:500]))
            log.warning("Details %s fehlgeschlagen: %s", aid, e)
        store.conn.commit()
        time.sleep(PAUSE_S)
    if todo:
        log.info("Aktivitäts-Details: %d gespeichert%s", n,
                 " (weitere folgen beim nächsten Sync)" if len(todo) >= limit else "")
    return n


# --- Laufleistung (FTP Running) ---------------------------------------------------

def _series(data) -> dict:
    out = {}
    for e in data or []:
        d = (e or {}).get("from")
        if d and e.get("value") is not None:
            out[d[:10]] = e["value"]
    return out


def sync_power(g, store: Store) -> int:
    """FTP Laufen und W/kg. Einmalig ab 2022 in Jahresstücken, danach die letzten 60 Tage."""
    today = date.today()
    if _state(store, "power_history_done") == "1":
        chunks = [(today - timedelta(days=60), today)]
    else:
        chunks, s = [], HISTORY_START
        while s <= today:
            e = min(date(s.year, 12, 31), today)
            chunks.append((s, e))
            s = e + timedelta(days=1)
    n = 0
    for s, e in chunks:
        ftp = _series(g.get_functional_threshold_power_range(s.isoformat(), e.isoformat(), sport="RUNNING"))
        time.sleep(PAUSE_S)
        try:
            wkg = _series(g.get_power_to_weight_range(s.isoformat(), e.isoformat(), sport="RUNNING"))
        except Exception as ex:
            log.warning("W/kg %s–%s fehlgeschlagen: %s", s, e, ex)
            wkg = {}
        time.sleep(PAUSE_S)
        for d in sorted(set(ftp) | set(wkg)):
            store.conn.execute(
                "INSERT INTO power_history(day, ftp_w, w_kg, fetched_at) VALUES(?,?,?,?) "
                "ON CONFLICT(day) DO UPDATE SET ftp_w=COALESCE(excluded.ftp_w, power_history.ftp_w), "
                "w_kg=COALESCE(excluded.w_kg, power_history.w_kg), fetched_at=excluded.fetched_at",
                (d, ftp.get(d), wkg.get(d), now_iso()))
            n += 1
        store.conn.commit()
    if _state(store, "power_history_done") != "1":
        _set_state(store, "power_history_done", "1")
        log.info("FTP-Laufen-Historie geladen: %d Tage", n)
    return n


# --- Tagesverlauf Puls und Stress --------------------------------------------------

def _has_values(source: str, data) -> bool:
    if not isinstance(data, dict):
        return False
    key = "heartRateValues" if source == "hr" else "stressValuesArray"
    return bool(data.get(key))


def _fetch_intraday(g, store: Store, day: str) -> bool:
    """Beide Kurven eines Tages holen und speichern. Rückgabe: ob Werte da waren."""
    got = False
    for source, fn in (("hr", g.get_heart_rates), ("stress", g.get_stress_data)):
        data = fn(day)
        ok = _has_values(source, data)
        got = got or ok
        store.conn.execute(
            "INSERT INTO intraday_raw(day, source, fetched_at, data) VALUES(?,?,?,?) "
            "ON CONFLICT(day, source) DO UPDATE SET fetched_at=excluded.fetched_at, "
            "data=COALESCE(excluded.data, intraday_raw.data)",
            (day, source, now_iso(), json.dumps(data, ensure_ascii=False) if ok else None))
        time.sleep(PAUSE_S)
    store.conn.commit()
    return got


def sync_intraday(g, store: Store, days_back: int, history_batch: int = INTRADAY_BATCH_DAYS) -> list:
    """Letzte Tage (immer die jüngsten neu) plus ein Stück Historie rückwärts. Rückgabe: geänderte Tage."""
    today = date.today()
    changed = []
    recent_days = list(_days(today - timedelta(days=days_back - 1), today)) if days_back > 0 else []
    for d in recent_days:
        day = d.isoformat()
        recent = (today - d).days < REFRESH_RECENT_DAYS
        have = store.conn.execute("SELECT COUNT(*) FROM intraday_raw WHERE day=? AND data IS NOT NULL",
                                  (day,)).fetchone()[0]
        if have == 2 and not recent:
            continue
        try:
            if _fetch_intraday(g, store, day):
                changed.append(day)
        except Exception as e:
            log.warning("Tagesverlauf %s fehlgeschlagen: %s", day, e)
    # Historie rückwärts, bis Garmin über mehrere Wochen nichts mehr liefert
    if _state(store, "intraday_history_done") != "1" and history_batch > 0:
        cursor = _state(store, "intraday_cursor")
        d = date.fromisoformat(cursor) if cursor else today - timedelta(days=max(days_back, 1))
        empty = int(_state(store, "intraday_empty", 0) or 0)
        done = 0
        while done < history_batch and d >= HISTORY_START and empty < INTRADAY_STOP_EMPTY:
            day = d.isoformat()
            exists = store.conn.execute("SELECT COUNT(*) FROM intraday_raw WHERE day=? AND data IS NOT NULL",
                                        (day,)).fetchone()[0]
            if exists:
                empty = 0
            else:
                try:
                    if _fetch_intraday(g, store, day):
                        changed.append(day)
                        empty = 0
                    else:
                        empty += 1
                    done += 1
                except Exception as e:
                    log.warning("Tagesverlauf %s fehlgeschlagen: %s (später erneut)", day, e)
                    break
            d -= timedelta(days=1)
        _set_state(store, "intraday_cursor", d.isoformat())
        _set_state(store, "intraday_empty", empty)
        if empty >= INTRADAY_STOP_EMPTY or d < HISTORY_START:
            _set_state(store, "intraday_history_done", "1")
            log.info("Tagesverlauf-Historie vollständig (Garmin liefert bis %s zurück)",
                     d + timedelta(days=empty + 1))
        elif done:
            log.info("Tagesverlauf-Historie: %d Tage geladen, weiter ab %s beim nächsten Sync", done, d)
    return changed


# --- Einstieg aus dem Sammler ------------------------------------------------------

def run(g, store: Store, days_back: int, full: bool) -> dict:
    """full=True: voller Sync (alles inkl. Historie-Stücke); sonst nur heute/neu."""
    out = {}
    steps = [
        ("health_status", lambda: sync_health_status(g, store, days_back if full else 2)),
        ("intraday", lambda: sync_intraday(g, store, days_back if full else 1,
                                           INTRADAY_BATCH_DAYS if full else 0)),
    ]
    if full:
        steps.append(("leistung", lambda: sync_power(g, store)))
    steps.append(("details", lambda: sync_activity_details(g, store, DETAIL_BATCH if full else 10)))
    for name, fn in steps:
        try:
            out[name] = fn()
        except Exception as e:
            log.error("Zusatzdaten %s fehlgeschlagen: %s", name, e)
    return out


def _details_open(store: Store) -> int:
    return store.conn.execute("SELECT COUNT(*) FROM activities a LEFT JOIN activity_detail d USING(activity_id) "
                              "WHERE d.activity_id IS NULL").fetchone()[0]


def backfill_worker(get_client, db_file) -> None:
    """Hintergrund: Historie der Aktivitäts-Details und des Tagesverlaufs nachladen, in kleinen Stücken
    mit Pausen, bis alles da ist. Der volle Sync lädt zusätzlich größere Stücke."""
    import intraday
    import memtrim
    store = Store(db_file)
    init(store)
    while get_client() is None:
        time.sleep(30)
    time.sleep(600)  # erst den Start-Sync durchlaufen lassen
    log.info("Historie Zusatzdaten: Nachladen im Hintergrund gestartet (%d Einheiten ohne Details)",
             _details_open(store))
    while True:
        g = get_client()
        try:
            n_det = sync_activity_details(g, store, BG_DETAIL_BATCH) if _details_open(store) else 0
            changed = []
            if _state(store, "intraday_history_done") != "1":
                changed = sync_intraday(g, store, 0, BG_INTRADAY_DAYS)
                intraday.rebuild(store, changed)
        except Exception as e:
            log.warning("Historie Zusatzdaten: %s (neuer Versuch in 10 min)", e)
            time.sleep(600)
            continue
        memtrim.request()
        if not n_det and _state(store, "intraday_history_done") == "1":
            log.info("Historie Zusatzdaten vollständig")
            return
        time.sleep(BG_PAUSE_S)

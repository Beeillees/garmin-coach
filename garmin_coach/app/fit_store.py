"""Speichert ausgewertete FIT-Dateien in SQLite und arbeitet offene Dateien ab."""

import json
import logging
import time
from pathlib import Path

import dfa
import fit_parse
import memtrim
import metrics
from db import Store, now_iso

log = logging.getLogger("garmin_coach.fit")

# Erhöhen, wenn sich Parser oder Kennzahlen ändern: dann werden alle Dateien neu ausgewertet.
PARSER_VERSION = 2
# Erhöhen, wenn ein Fehler behoben wurde: dann werden nur die fehlerhaften Dateien erneut versucht.
ERROR_RETRY_VERSION = 2

SCHEMA = """
CREATE TABLE IF NOT EXISTS fit_sessions (
    activity_id INTEGER PRIMARY KEY,
    parser_version INTEGER NOT NULL,
    parsed_at TEXT NOT NULL,
    sport TEXT, sub_sport TEXT, start_time TEXT,
    distance_m REAL, timer_s REAL, elapsed_s REAL,
    avg_speed REAL, max_speed REAL,
    avg_hr REAL, max_hr REAL, min_hr REAL,
    avg_cadence REAL, avg_power REAL, normalized_power REAL,
    avg_step_length_mm REAL, avg_gct_ms REAL, avg_vo_mm REAL, avg_vr_pct REAL,
    avg_resp REAL, ascent_m REAL, descent_m REAL, avg_temp REAL, calories REAL,
    te_aerobic REAL, te_anaerobic REAL, training_load REAL, rpe REAL, feel REAL,
    threshold_hr REAL, resting_hr REAL,
    hr_zone_bounds TEXT, time_in_hr_zone TEXT, devices TEXT,
    efficiency REAL, decoupling_pct REAL, speed_cv_pct REAL,
    target_hit_pct REAL, target_laps INTEGER, hr_recovery_60s REAL, hr_samples INTEGER,
    data TEXT
);
CREATE INDEX IF NOT EXISTS idx_fit_sessions_start ON fit_sessions(start_time);
CREATE INDEX IF NOT EXISTS idx_fit_sessions_sport ON fit_sessions(sport, start_time);

CREATE TABLE IF NOT EXISTS fit_laps (
    activity_id INTEGER NOT NULL,
    lap_index INTEGER NOT NULL,
    start_time TEXT, start_t INTEGER,
    intensity TEXT, lap_trigger TEXT, wkt_step_index INTEGER,
    target_speed_low REAL, target_speed_high REAL,
    distance_m REAL, timer_s REAL, elapsed_s REAL,
    avg_speed REAL, max_speed REAL, avg_hr REAL, max_hr REAL,
    avg_cadence REAL, max_cadence REAL,
    avg_step_length_mm REAL, avg_gct_ms REAL, gct_balance_pct REAL,
    avg_vo_mm REAL, avg_vr_pct REAL,
    avg_power REAL, max_power REAL, normalized_power REAL,
    avg_resp REAL, ascent_m REAL, descent_m REAL, avg_temp REAL, calories REAL,
    data TEXT,
    PRIMARY KEY (activity_id, lap_index)
) WITHOUT ROWID;

CREATE TABLE IF NOT EXISTS fit_records (
    activity_id INTEGER NOT NULL,
    t INTEGER NOT NULL,                 -- Sekunden seit Start der Einheit
    hr INTEGER, speed REAL, distance_m REAL, altitude_m REAL,
    cadence REAL, power INTEGER,
    gct_ms REAL, gct_balance_pct REAL, vo_mm REAL, vr_pct REAL, step_length_mm REAL,
    resp REAL, temp REAL,
    PRIMARY KEY (activity_id, t)
) WITHOUT ROWID;

CREATE TABLE IF NOT EXISTS fit_workout_steps (
    activity_id INTEGER NOT NULL,
    step_index INTEGER NOT NULL,
    intensity TEXT, duration_type TEXT, duration_value REAL, target_type TEXT,
    target_speed_low REAL, target_speed_high REAL, target_hr_low REAL, target_hr_high REAL,
    repeat_steps INTEGER, data TEXT,
    PRIMARY KEY (activity_id, step_index)
) WITHOUT ROWID;

CREATE TABLE IF NOT EXISTS fit_lengths (
    activity_id INTEGER NOT NULL,
    length_index INTEGER NOT NULL,
    start_time TEXT, length_type TEXT, swim_stroke TEXT,
    timer_s REAL, strokes INTEGER, cadence REAL, avg_speed REAL,
    PRIMARY KEY (activity_id, length_index)
) WITHOUT ROWID;

CREATE TABLE IF NOT EXISTS fit_sets (
    activity_id INTEGER NOT NULL,
    set_index INTEGER NOT NULL,
    start_time TEXT, set_type TEXT, duration_s REAL, repetitions INTEGER, weight REAL,
    data TEXT,
    PRIMARY KEY (activity_id, set_index)
) WITHOUT ROWID;

-- ab Parser-Version 2
CREATE TABLE IF NOT EXISTS fit_splits (
    activity_id INTEGER NOT NULL,
    split_index INTEGER NOT NULL,
    split_type TEXT, start_time TEXT, start_t INTEGER, timer_s REAL, elapsed_s REAL,
    distance_m REAL, avg_speed REAL, max_speed REAL, ascent_m REAL, descent_m REAL,
    avg_vert_speed REAL, calories REAL,
    PRIMARY KEY (activity_id, split_index)
) WITHOUT ROWID;

-- RR-Intervalle (Herzschlag-Abstände in ms), eine Zeile je Einheit als JSON-Liste
CREATE TABLE IF NOT EXISTS fit_rr (
    activity_id INTEGER PRIMARY KEY,
    beats INTEGER, artifact_pct REAL,
    rr_ms TEXT
);

-- DFA-α1 je 2-min-Fenster (alle 30 s)
CREATE TABLE IF NOT EXISTS fit_dfa (
    activity_id INTEGER NOT NULL,
    t INTEGER NOT NULL,                 -- Mitte des Fensters, Sekunden seit Start
    alpha1 REAL, hr REAL, speed REAL, power REAL, artifact_pct REAL,
    PRIMARY KEY (activity_id, t)
) WITHOUT ROWID;

CREATE TABLE IF NOT EXISTS fit_errors (
    activity_id INTEGER PRIMARY KEY,
    parser_version INTEGER NOT NULL,
    failed_at TEXT NOT NULL,
    error TEXT
);
"""

CHILD_TABLES = ("fit_laps", "fit_records", "fit_workout_steps", "fit_lengths", "fit_sets", "fit_splits",
                "fit_rr", "fit_dfa")

# Spalten, die mit Parser-Version 2 dazukamen: (Tabelle, Spalte, Typ)
MIGRATIONS = [
    ("fit_records", "lat", "REAL"), ("fit_records", "lon", "REAL"), ("fit_records", "perf_cond", "INTEGER"),
    ("fit_records", "stamina_pot", "INTEGER"), ("fit_records", "stamina_avail", "INTEGER"),
    ("fit_laps", "time_in_hr_zone", "TEXT"),
    ("fit_sessions", "stamina_start", "INTEGER"), ("fit_sessions", "stamina_end", "INTEGER"),
    ("fit_sessions", "stamina_min", "INTEGER"), ("fit_sessions", "impact_load", "REAL"),
    ("fit_sessions", "perf_cond_start", "INTEGER"), ("fit_sessions", "perf_cond_end", "INTEGER"),
    ("fit_sessions", "perf_cond_min", "INTEGER"), ("fit_sessions", "perf_cond_max", "INTEGER"),
    ("fit_sessions", "rr_beats", "INTEGER"), ("fit_sessions", "rr_artifact_pct", "REAL"),
    ("fit_sessions", "dfa_windows", "INTEGER"), ("fit_sessions", "dfa_alpha1_median", "REAL"),
    ("fit_sessions", "vt1_hr", "REAL"), ("fit_sessions", "vt1_speed", "REAL"), ("fit_sessions", "vt1_power", "REAL"),
    ("fit_sessions", "vt1_r2", "REAL"), ("fit_sessions", "vt2_hr", "REAL"), ("fit_sessions", "vt2_speed", "REAL"),
    ("fit_sessions", "vt2_power", "REAL"), ("fit_sessions", "gps_points", "INTEGER"),
]


def init(store: Store) -> None:
    store.conn.executescript(SCHEMA)
    for table, col, typ in MIGRATIONS:
        cols = {r[1] for r in store.conn.execute(f"PRAGMA table_info({table})")}
        if col not in cols:
            store.conn.execute(f"ALTER TABLE {table} ADD COLUMN {col} {typ}")
    store.conn.commit()


def _insert(conn, table: str, rows: list, activity_id: int) -> None:
    if not rows:
        return
    cols = ["activity_id"] + list(rows[0].keys())
    sql = f"INSERT OR REPLACE INTO {table} ({','.join(cols)}) VALUES ({','.join('?' * len(cols))})"
    conn.executemany(sql, [
        [activity_id] + [json.dumps(v, ensure_ascii=False) if isinstance(v, (dict, list)) else v
                         for v in r.values()]
        for r in rows
    ])


def save(store: Store, activity_id: int, parsed: dict, m: dict) -> None:
    conn = store.conn
    with conn:  # eine Transaktion pro Datei
        for table in CHILD_TABLES:
            conn.execute(f"DELETE FROM {table} WHERE activity_id=?", (activity_id,))
        session = {"parser_version": PARSER_VERSION, "parsed_at": now_iso(), **parsed["session"],
                   **{k: v for k, v in m.items() if not k.startswith("_")}}
        _insert(conn, "fit_sessions", [session], activity_id)
        _insert(conn, "fit_laps", parsed["laps"], activity_id)
        _insert(conn, "fit_records", parsed["records"], activity_id)
        _insert(conn, "fit_workout_steps", parsed["workout_steps"], activity_id)
        _insert(conn, "fit_lengths", parsed["lengths"], activity_id)
        _insert(conn, "fit_sets", parsed["sets"], activity_id)
        _insert(conn, "fit_splits", parsed.get("splits") or [], activity_id)
        rr = parsed.get("rr") or []
        if rr:
            conn.execute("INSERT OR REPLACE INTO fit_rr(activity_id, beats, artifact_pct, rr_ms) VALUES(?,?,?,?)",
                         (activity_id, len(rr), m.get("rr_artifact_pct"),
                          json.dumps([int(round(x * 1000)) for x in rr])))
        _insert(conn, "fit_dfa", m.pop("_dfa_windows", None) or [], activity_id)
        conn.execute("DELETE FROM fit_errors WHERE activity_id=?", (activity_id,))


def _describe(parsed: dict, m: dict) -> str:
    s = parsed["session"]
    parts = [f"{s['sport']}", f"{(s.get('timer_s') or 0) / 60:.0f} min"]
    if s.get("distance_m"):
        parts.append(f"{s['distance_m'] / 1000:.2f} km")
    if s.get("avg_hr"):
        parts.append(f"HF {s['avg_hr']:.0f}/{s.get('max_hr') or 0:.0f}")
    parts.append(f"{len(parsed['laps'])} Runden")
    parts.append(f"{len(parsed['records'])} Sekundenwerte")
    if m.get("decoupling_pct") is not None:
        parts.append(f"Drift {m['decoupling_pct']:+.1f} %")
    if m.get("target_hit_pct") is not None:
        parts.append(f"Zieltempo {m['target_hit_pct']:.0f} % von {m['target_laps']} Runden")
    if m.get("hr_recovery_60s") is not None:
        parts.append(f"Pulserholung {m['hr_recovery_60s']:.0f}/min")
    if m.get("perf_cond_end") is not None:
        parts.append(f"Leistungszustand {m.get('perf_cond_start') or 0:+d}→{m['perf_cond_end']:+d}")
    if m.get("vt1_hr"):
        parts.append(f"VT1 ~{m['vt1_hr']:.0f} bpm (DFA-α1)")
    elif m.get("rr_beats"):
        parts.append(f"{m['rr_beats']} RR-Schläge")
    return " | ".join(parts)


def process_file(store: Store, activity_id: int, path: Path) -> bool:
    try:
        parsed = fit_parse.parse(str(path))
        m = metrics.compute(parsed)
        save(store, activity_id, parsed, m)
        log.info("  ausgewertet %s: %s", activity_id, _describe(parsed, m))
        return True
    except Exception as e:
        store.conn.execute(
            "INSERT OR REPLACE INTO fit_errors(activity_id, parser_version, failed_at, error) "
            "VALUES(?,?,?,?)", (activity_id, ERROR_RETRY_VERSION, now_iso(), repr(e)[:1000]),
        )
        store.conn.commit()
        log.warning("  FIT %s konnte nicht ausgewertet werden: %s", activity_id, e)
        return False


def process_pending(store: Store, data_dir: Path, only_new: bool = False, limit: int | None = None,
                    pause_s: float = 0.0) -> int:
    """Wertet FIT-Dateien aus, die noch nicht (oder mit alter Version) ausgewertet sind.

    only_new=True: nur Dateien ohne jede Auswertung (neue Einheiten); das Neu-Auswerten nach einem
    Parser-Update übernimmt reparse_worker im Hintergrund, damit der Sync nicht stundenlang wartet."""
    version_cond = "s.activity_id IS NULL" if only_new else "(s.activity_id IS NULL OR s.parser_version < ?)"
    params = () if only_new else (PARSER_VERSION,)
    rows = store.conn.execute(
        f"""
        SELECT a.activity_id, a.fit_path FROM activities a
        LEFT JOIN fit_sessions s ON s.activity_id = a.activity_id
        LEFT JOIN fit_errors e ON e.activity_id = a.activity_id
        WHERE a.fit_path IS NOT NULL
          AND {version_cond}
          AND (e.activity_id IS NULL OR e.parser_version < ?)
        ORDER BY a.start_local DESC
        {"LIMIT " + str(int(limit)) if limit else ""}
        """,
        (*params, ERROR_RETRY_VERSION),
    ).fetchall()
    if not rows:
        return 0
    log.info("FIT-Auswertung: %d Dateien %s", len(rows), "neu" if only_new else "offen")
    done = 0
    started = time.monotonic()
    for i, (aid, rel) in enumerate(rows, 1):
        path = data_dir / rel
        if not path.exists():
            continue
        log.info("[%d/%d] %s", i, len(rows), rel)
        done += process_file(store, aid, path)
        if pause_s:
            time.sleep(pause_s)
    log.info("FIT-Auswertung fertig: %d Dateien in %.0f s", done, time.monotonic() - started)
    return done


def outdated(store: Store) -> int:
    return store.conn.execute(
        "SELECT COUNT(*) FROM fit_sessions WHERE parser_version < ?", (PARSER_VERSION,)).fetchone()[0]


def reparse_worker(db_file: Path, data_dir: Path) -> None:
    """Hintergrund: alle Dateien mit alter Parser-Version neu auswerten (neueste zuerst), in kleinen
    Stücken mit Pausen, damit Sync und MCP-Server flüssig bleiben."""
    store = Store(db_file)
    init(store)
    total = outdated(store)
    if not total:
        return
    log.info("Neu-Auswertung (Parser-Version %d): %d Dateien, läuft im Hintergrund", PARSER_VERSION, total)
    started = time.monotonic()
    while True:
        rows = store.conn.execute(
            """SELECT a.activity_id, a.fit_path FROM fit_sessions s JOIN activities a USING(activity_id)
               WHERE s.parser_version < ? AND a.fit_path IS NOT NULL ORDER BY a.start_local DESC LIMIT 25""",
            (PARSER_VERSION,)).fetchall()
        rows = [(aid, rel) for aid, rel in rows if (data_dir / rel).exists()]
        if not rows:
            break
        for aid, rel in rows:
            if not process_file(store, aid, data_dir / rel):
                # Fehler: Version trotzdem hochsetzen, sonst Endlosschleife; Fehler steht in fit_errors
                store.conn.execute("UPDATE fit_sessions SET parser_version=? WHERE activity_id=?",
                                   (PARSER_VERSION, aid))
                store.conn.commit()
            time.sleep(0.3)
        memtrim.request()
        left = outdated(store)
        log.info("Neu-Auswertung: noch %d von %d Dateien (%.0f min)", left, total,
                 (time.monotonic() - started) / 60)
    log.info("Neu-Auswertung fertig: %d Dateien in %.0f min", total, (time.monotonic() - started) / 60)

"""Werkzeuge zum Erkunden: was steht wirklich in einer FIT-Datei, was liefert ein Garmin-Abruf.

Beides ist rein lesend. Gedacht, um neue Datenquellen zu prüfen, bevor sie fest eingebaut werden.
"""

import json
from collections import Counter, defaultdict
from datetime import date, datetime
from pathlib import Path

import fitdecode

import queries
import workouts

DATA_DIR = Path("/share/garmin-coach")
MAX_JSON_CHARS = 60000


def _val(v):
    if isinstance(v, (datetime, date)):
        return v.isoformat()
    if isinstance(v, tuple):
        return [_val(x) for x in v][:20]
    if isinstance(v, bytes):
        return f"<{len(v)} Bytes>"
    return v


def fit_path(activity_id: int) -> Path:
    conn = queries.connect()
    try:
        row = conn.execute("SELECT fit_path FROM activities WHERE activity_id=?", (activity_id,)).fetchone()
    finally:
        conn.close()
    if not row or not row[0]:
        raise ValueError(f"Keine FIT-Datei zu Aktivität {activity_id}")
    path = DATA_DIR / row[0]
    if not path.exists():
        raise ValueError(f"FIT-Datei fehlt: {row[0]}")
    return path


def fit_inspect(activity_id: int, message: str | None = None, limit: int = 3) -> dict:
    """Nachrichtentypen und Felder einer FIT-Datei. Mit message: die ersten `limit` Nachrichten
    dieses Typs komplett (alle Felder inkl. unknown_* und Entwicklerfelder)."""
    path = fit_path(activity_id)
    counts = Counter()
    fields = defaultdict(dict)      # Nachricht -> Feld -> Beispielwert
    dev_fields = defaultdict(set)
    samples = []
    with fitdecode.FitReader(str(path)) as fr:
        for frame in fr:
            if not isinstance(frame, fitdecode.FitDataMessage):
                continue
            name = frame.name or f"unknown_{frame.global_mesg_num}"
            counts[name] += 1
            for f in frame.fields:
                if f.value is None:
                    continue
                if getattr(f.field_def, "is_dev", False):
                    dev_fields[name].add(f.name)
                if f.name not in fields[name]:
                    fields[name][f.name] = _val(f.value)
            if message and name == message and len(samples) < limit:
                samples.append({f.name: _val(f.value) for f in frame.fields if f.value is not None})
    out = {
        "activity_id": activity_id,
        "datei": str(path.relative_to(DATA_DIR)),
        "nachrichten": dict(counts.most_common()),
    }
    if message:
        out["beispiele"] = samples
        out["felder"] = fields.get(message, {})
    else:
        out["felder"] = {k: sorted(v) for k, v in fields.items()}
        out["unbekannte_felder"] = {k: {f: v for f, v in d.items() if f.startswith("unknown")}
                                    for k, d in fields.items() if any(f.startswith("unknown") for f in d)}
        out["entwicklerfelder"] = {k: sorted(v) for k, v in dev_fields.items()}
    return out


def garmin_probe(method: str, args: dict | None = None) -> dict:
    """Ruft eine lesende Methode der garminconnect-Bibliothek auf (nur get_*) und liefert die
    Rohantwort, gekürzt auf ~60.000 Zeichen."""
    if not method.startswith("get_"):
        raise ValueError("Nur lesende Methoden (get_*) sind erlaubt")
    g = workouts._client
    if g is None:
        raise RuntimeError("Noch nicht bei Garmin angemeldet")
    fn = getattr(g, method, None)
    if not callable(fn):
        raise ValueError(f"Unbekannte Methode {method}")
    with workouts._client_lock:
        data = fn(**(args or {}))
    text = json.dumps(data, ensure_ascii=False, default=str)
    return {
        "methode": method,
        "zeichen": len(text),
        "gekuerzt": len(text) > MAX_JSON_CHARS,
        "daten": json.loads(text) if len(text) <= MAX_JSON_CHARS else text[:MAX_JSON_CHARS],
    }


# --- Erkundungsaufträge beim Start ---------------------------------------------
# Das MCP-Werkzeug ist im Chat nicht immer sofort sichtbar. Deshalb können Erkundungen auch als
# Auftragsliste (probe_jobs.json) mitkommen: Der Sammler arbeitet sie nach dem Login einmal ab und
# legt die Ergebnisse in der Tabelle probe_results ab (lesbar mit query_sql). Erledigte Aufträge
# (gleicher Schlüssel) werden nicht wiederholt.

JOBS_FILE = Path(__file__).with_name("probe_jobs.json")

PROBE_SCHEMA = """
CREATE TABLE IF NOT EXISTS probe_results (
    job        TEXT PRIMARY KEY,
    created_at TEXT NOT NULL,
    ok         INTEGER NOT NULL,
    data       TEXT
);
"""


def run_jobs(store) -> int:
    import logging
    from db import now_iso
    log = logging.getLogger("garmin_coach.probe")
    store.conn.executescript(PROBE_SCHEMA)
    if not JOBS_FILE.exists():
        return 0
    try:
        jobs = json.loads(JOBS_FILE.read_text(encoding="utf-8"))
    except ValueError as e:
        log.warning("probe_jobs.json nicht lesbar: %s", e)
        return 0
    n = 0
    for job in jobs:
        key = job["key"]
        if store.conn.execute("SELECT 1 FROM probe_results WHERE job=? AND ok=1", (key,)).fetchone():
            continue
        try:
            if job.get("fit"):
                data = fit_inspect(int(job["fit"]), job.get("message"), int(job.get("limit", 3)))
            else:
                data = garmin_probe(job["method"], job.get("args"))
            ok = 1
        except Exception as e:
            data, ok = {"fehler": repr(e)}, 0
        store.conn.execute("INSERT OR REPLACE INTO probe_results(job, created_at, ok, data) VALUES(?,?,?,?)",
                           (key, now_iso(), ok, json.dumps(data, ensure_ascii=False, default=str)))
        store.conn.commit()
        log.info("Erkundung %s: %s", key, "ok" if ok else data["fehler"][:200])
        n += 1
    return n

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

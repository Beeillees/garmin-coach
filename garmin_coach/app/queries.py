"""Lese-Abfragen auf garmin.db für den MCP-Server.

Alle Funktionen geben JSON-taugliche Dicts in gut lesbaren Einheiten zurück
(km, min/km, Minuten, Schritte/min). Gelesen wird über schreibgeschützte
Verbindungen; nur die Notizen werden über eine eigene Verbindung geschrieben.
"""

import json
import sqlite3
import time
from contextlib import contextmanager
from datetime import date, datetime, timedelta, timezone
from itertools import groupby
from pathlib import Path

import queries_extra as qx
import sports
from db import zeitpunkt_aus

DB_FILE = Path("/share/garmin-coach/garmin.db")

MAX_ROWS = 2000
QUERY_TIMEOUT_S = 15

NOTE_CATEGORIES = ("krank", "verletzt", "reise", "stress", "sonstiges")


def _sport_group_sql(type_key, fit_sport=None):
    return sports.group(type_key, fit_sport)


def _stair_ascent_sql(data, fit_ascent=None):
    """treppen_hm(a.data [, s.ascent_m]): Höhenmeter aus Stockwerken, sonst NULL."""
    try:
        js = json.loads(data) if data else {}
    except (TypeError, ValueError):
        js = {}
    if not isinstance(js, dict) or not js.get("floorsClimbed"):
        return None
    return sports.stair_ascent(js, fit_ascent)


@contextmanager
def connect(db_file: Path = None, timeout_s: float = None):
    path = Path(db_file or DB_FILE)
    if not path.exists():
        raise FileNotFoundError(f"Datenbank {path} existiert noch nicht")
    conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=10)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA query_only = ON")
    # sport_gruppe(type_key [, fit_sport]) steht auch in query_sql zur Verfügung
    conn.create_function("sport_gruppe", 1, _sport_group_sql, deterministic=True)
    conn.create_function("sport_gruppe", 2, _sport_group_sql, deterministic=True)
    conn.create_function("treppen_hm", 1, _stair_ascent_sql, deterministic=True)
    conn.create_function("treppen_hm", 2, _stair_ascent_sql, deterministic=True)
    deadline = time.monotonic() + (timeout_s or QUERY_TIMEOUT_S)
    conn.set_progress_handler(lambda: 1 if time.monotonic() > deadline else 0, 10000)
    try:
        yield conn
    finally:
        conn.close()


@contextmanager
def connect_rw(db_file: Path = None):
    """Schreibende Verbindung für Notizen, Plan, Wettkämpfe und Berichte."""
    path = Path(db_file or DB_FILE)
    if not path.exists():
        raise FileNotFoundError(f"Datenbank {path} existiert noch nicht")
    conn = sqlite3.connect(str(path), timeout=30)
    conn.row_factory = sqlite3.Row
    try:
        yield conn
        conn.commit()
    finally:
        conn.close()


def _table_exists(c, name: str) -> bool:
    return c.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)).fetchone() is not None


# --- Formatierung -------------------------------------------------------------

def pace(speed):
    """m/s -> 'm:ss' pro km."""
    if not speed or speed <= 0.3:
        return None
    s = int(round(1000 / speed))
    return f"{s // 60}:{s % 60:02d}"


def _r(v, n=1):
    return None if v is None else round(v, n)


def _km(m):
    return None if m is None else round(m / 1000, 2)


def _min(s):
    return None if s is None else round(s / 60, 1)


def _h(minutes):
    return None if minutes is None else round(minutes / 60, 1)


def _loads(v):
    if v is None:
        return None
    try:
        return json.loads(v)
    except (TypeError, ValueError):
        return v


def _clean(d: dict) -> dict:
    return {k: v for k, v in d.items() if v is not None and v != [] and v != {}}


def _first_not_none(*vals):
    for v in vals:
        if v is not None:
            return v
    return None


def _local_clock(ms):
    """Garmins 'Local'-Zeitstempel (ms, lokale Zeit als Epoche) -> 'HH:MM'."""
    if not ms:
        return None
    try:
        return datetime.fromtimestamp(ms / 1000, tz=timezone.utc).strftime("%H:%M")
    except (TypeError, ValueError, OverflowError):
        return None


def _next_day(d: str) -> str:
    return (date.fromisoformat(d[:10]) + timedelta(days=1)).isoformat()


def _iso_week(day: str) -> str:
    y, w, _ = date.fromisoformat(day[:10]).isocalendar()
    return f"{y}-W{w:02d}"


# --- Notizen ------------------------------------------------------------------

def _notes_between(c, start: str, end: str) -> list:
    if not _table_exists(c, "notes"):
        return []
    return [dict(r) for r in c.execute(
        "SELECT id, day_from, day_to, category, text FROM notes "
        "WHERE day_from <= ? AND day_to >= ? ORDER BY day_from, id", (end, start))]


def _note_text(n: dict) -> str:
    return f"{n['category']}: {n['text']}"


def add_note(day_from: str, text: str, category: str = "sonstiges", day_to: str = None, db_file=None) -> dict:
    category = (category or "sonstiges").strip().lower()
    if category not in NOTE_CATEGORIES:
        raise ValueError(f"Kategorie muss eine von {', '.join(NOTE_CATEGORIES)} sein")
    start = date.fromisoformat(day_from[:10]).isoformat()
    end = date.fromisoformat((day_to or day_from)[:10]).isoformat()
    if end < start:
        raise ValueError("day_to liegt vor day_from")
    if not (text or "").strip():
        raise ValueError("Text darf nicht leer sein")
    with connect_rw(db_file) as c:
        cur = c.execute(
            "INSERT INTO notes(day_from, day_to, category, text, created_at) VALUES(?,?,?,?,?)",
            (start, end, category, text.strip()[:2000],
             datetime.now(timezone.utc).isoformat(timespec="seconds")))
        note_id = cur.lastrowid
    return {"id": note_id, "von": start, "bis": end, "kategorie": category, "text": text.strip()}


def list_notes(start_date=None, end_date=None, db_file=None) -> list:
    end = end_date or "9999-12-31"
    start = start_date or "0000-01-01"
    with connect(db_file) as c:
        notes = _notes_between(c, start, end)
    return [{"id": n["id"], "von": n["day_from"], "bis": n["day_to"], "kategorie": n["category"],
             "text": n["text"]} for n in notes]


def delete_note(note_id: int, db_file=None) -> dict:
    with connect_rw(db_file) as c:
        n = c.execute("DELETE FROM notes WHERE id=?", (int(note_id),)).rowcount
    if not n:
        raise ValueError(f"Notiz {note_id} nicht gefunden")
    return {"geloescht": int(note_id)}


# --- Tagebuch -----------------------------------------------------------------

DIARY_FIELDS = ("zeitpunkt", "beine", "energie", "motivation", "infekt_grad", "infekt", "schmerzen",
                "schmerz", "schmerz_staerke", "kontext", "kh_g", "kh_g_pro_h", "fluessigkeit_ml",
                "fluessigkeit_ml_pro_h", "stockwerke_geraet", "text")
JSON_FIELDS = ("schmerzen", "kontext")

ZEITPUNKTE = ("morgens", "nach_einheit", "tagsueber", "abends")
INFEKT_GRADE = {0: "kein Infekt", 1: "leicht", 2: "deutlich", 3: "krank"}

# Feste Körperstellen, damit sich Verläufe (z. B. Achillessehne) auswerten lassen
SCHMERZ_ORTE = (
    "achillessehne", "wade", "schienbein", "sprunggelenk", "fuss", "ferse", "zehen", "knie",
    "oberschenkel_vorne", "hamstrings", "adduktoren", "hueftbeuger", "huefte", "leiste", "gesaess",
    "it_band", "ruecken_unten", "ruecken_oben", "nacken", "schulter", "brust", "bauch", "ellbogen",
    "unterarm", "handgelenk", "hand", "kopf", "sonstiges",
)
SCHMERZ_SEITEN = ("links", "rechts", "beidseits")

# Feste Stichworte für Umstände, die Garmin nicht kennt (Wetter selbst kommt aus activity_weather)
KONTEXT = (
    "sauna", "reise", "spaet_ins_bett", "alkohol", "koffein_spaet", "viel_gegessen", "wenig_gegessen",
    "carb_loading", "stress_arbeit", "stress_privat",
    "kraft_ausgefallen", "kraft_hart", "kungfu_ausgefallen", "kungfu_hart", "dehnen", "massage",
    "nass", "laub", "glatt", "matsch", "trail", "laufband", "winterkleidung",
    "neue_schuhe", "neue_ausruestung", "puls_handgelenk", "puls_oberarm",
)


def _diary_between(c, start: str, end: str) -> list:
    if not _table_exists(c, "diary"):
        return []
    return [dict(r) for r in c.execute(
        "SELECT * FROM diary WHERE day BETWEEN ? AND ? ORDER BY day, id", (start, end))]


def _diary_out(d: dict, original: bool = True) -> dict:
    """original=False lässt den Wortlaut weg (Rückblicke, damit die Antwort klein bleibt)."""
    vals = {k: d.get(k) for k in DIARY_FIELDS}
    for k in JSON_FIELDS:
        vals[k] = _loads(vals[k])
    return _clean({"id": d["id"], "tag": d["day"], "activity_id": d.get("activity_id"), **vals,
                   "original": d.get("original") if original else None})


def _pain_text(p: dict) -> str:
    ort = (p.get("ort") or "").replace("_", " ")
    txt = " ".join(x for x in (ort, p.get("seite")) if x)
    if p.get("staerke") is not None:
        txt += f" {p['staerke']}/10"
    if p.get("art"):
        txt += f" ({p['art']})"
    return txt


def _diary_short(d: dict) -> str:
    """Einzeilige Fassung für Tageswerte und Einheiten."""
    parts = []
    zp = d.get("zeitpunkt")
    if zp:
        parts.append(zp.replace("_", " ").replace("tagsueber", "tagsüber"))
    if d.get("beine") is not None:
        parts.append(f"Beine {d['beine']}/5")
    if d.get("energie") is not None:
        parts.append(f"Energie {d['energie']}/5")
    if d.get("motivation") is not None:
        parts.append(f"Motivation {d['motivation']}/5")
    if d.get("infekt_grad") is not None or d.get("infekt"):
        grad = INFEKT_GRADE.get(d.get("infekt_grad")) if d.get("infekt_grad") is not None else None
        parts.append("Infekt: " + ", ".join(x for x in (grad, d.get("infekt")) if x))
    pains = _loads(d.get("schmerzen")) or []
    if pains:
        parts.append("Schmerz: " + ", ".join(_pain_text(p) for p in pains))
    elif d.get("schmerz"):
        st = f" ({d['schmerz_staerke']}/10)" if d.get("schmerz_staerke") is not None else ""
        parts.append(f"Schmerz: {d['schmerz']}{st}")
    kontext = _loads(d.get("kontext")) or []
    if kontext:
        parts.append("Kontext: " + ", ".join(kontext))
    if d.get("kh_g") is not None:
        parts.append(f"{d['kh_g']:g} g KH" + (f" ({d['kh_g_pro_h']:g} g/h)" if d.get("kh_g_pro_h") is not None else ""))
    elif d.get("kh_g_pro_h") is not None:
        parts.append(f"{d['kh_g_pro_h']:g} g KH/h")
    if d.get("fluessigkeit_ml") is not None:
        parts.append(f"{d['fluessigkeit_ml']:g} ml getrunken"
                     + (f" ({d['fluessigkeit_ml_pro_h']:g} ml/h)" if d.get("fluessigkeit_ml_pro_h") is not None else ""))
    elif d.get("fluessigkeit_ml_pro_h") is not None:
        parts.append(f"{d['fluessigkeit_ml_pro_h']:g} ml/h")
    if d.get("stockwerke_geraet") is not None:
        parts.append(f"{d['stockwerke_geraet']} Stockwerke laut Gerät")
    if d.get("text"):
        parts.append(d["text"])
    return "; ".join(parts)


def _check_range(name, v, lo, hi):
    if v is None:
        return None
    v = int(v)
    if not lo <= v <= hi:
        raise ValueError(f"{name} muss zwischen {lo} und {hi} liegen")
    return v


def _check_pains(pains) -> str | None:
    if pains is None:
        return None
    if isinstance(pains, dict):
        pains = [pains]
    if not isinstance(pains, list):
        raise ValueError("schmerzen muss eine Liste von {ort, seite, staerke, art} sein")
    out = []
    for p in pains:
        if not isinstance(p, dict):
            raise ValueError("schmerzen: jeder Eintrag ist ein Objekt {ort, seite, staerke, art}")
        ort = (p.get("ort") or "").strip().lower().replace(" ", "_").replace("ü", "ue").replace("ä", "ae") \
            .replace("ö", "oe").replace("ß", "ss")
        if ort not in SCHMERZ_ORTE:
            raise ValueError(f"schmerzen.ort '{p.get('ort')}' unbekannt; erlaubt: {', '.join(SCHMERZ_ORTE)}")
        seite = (p.get("seite") or "").strip().lower() or None
        if seite and seite not in SCHMERZ_SEITEN:
            raise ValueError(f"schmerzen.seite muss eine von {', '.join(SCHMERZ_SEITEN)} sein")
        out.append(_clean({"ort": ort, "seite": seite,
                           "staerke": _check_range("schmerzen.staerke", p.get("staerke"), 0, 10),
                           "art": (p.get("art") or "").strip()[:100] or None}))
    return json.dumps(out, ensure_ascii=False)


def _check_kontext(tags) -> str | None:
    if tags is None:
        return None
    if isinstance(tags, str):
        tags = [t for t in tags.replace(";", ",").split(",")]
    out = []
    for t in tags:
        t = (t or "").strip().lower().replace(" ", "_").replace("ü", "ue").replace("ä", "ae").replace("ö", "oe")
        if not t:
            continue
        if t not in KONTEXT:
            raise ValueError(f"kontext '{t}' unbekannt; erlaubt: {', '.join(KONTEXT)} (Rest in text)")
        if t not in out:
            out.append(t)
    return json.dumps(out, ensure_ascii=False)


def _per_hour(total, duration_s):
    if total is None or not duration_s:
        return None
    return round(float(total) / (float(duration_s) / 3600), 1)


def _diary_followups(row: dict, act_minutes=None, act_group=None) -> list:
    """Was der Coach bei Bruno noch nachfragen sollte, damit die Daten vergleichbar bleiben."""
    ask = []
    zp = row.get("zeitpunkt")
    if zp == "morgens":
        for k in ("beine", "energie"):
            if row.get(k) is None:
                ask.append(k)
    for p in _loads(row.get("schmerzen")) or []:
        if p.get("staerke") is None:
            ask.append(f"schmerz_staerke ({_pain_text(p).strip()})")
    if row.get("schmerz") and not row.get("schmerzen"):
        ask.append("schmerzen strukturiert (ort, seite, staerke)")
    if zp == "nach_einheit" and act_minutes and act_minutes >= 120 and act_group in ("laufen", "gehen", "rad") \
            and row.get("kh_g") is None and row.get("kh_g_pro_h") is None:
        ask.append("verpflegung (kh_g, fluessigkeit_ml)")
    return ask


def log_diary(day: str = None, activity_id: int = None, beine: int = None, energie: int = None,
              infekt: str = None, schmerz: str = None, schmerz_staerke: int = None, kh_g_pro_h: float = None,
              fluessigkeit_ml_pro_h: float = None, text: str = None, entry_id: int = None,
              original: str = None, original_anhaengen: bool = True, zeitpunkt: str = None,
              motivation: int = None, infekt_grad: int = None, schmerzen=None, kontext=None,
              kh_g: float = None, fluessigkeit_ml: float = None, stockwerke_geraet: int = None,
              db_file=None) -> dict:
    zp = (zeitpunkt or "").strip().lower().replace("ü", "ue").replace(" ", "_") or None
    if zp and zp not in ZEITPUNKTE:
        raise ValueError(f"zeitpunkt muss einer von {', '.join(ZEITPUNKTE)} sein")
    vals = {
        "zeitpunkt": zp,
        "beine": _check_range("beine", beine, 1, 5),
        "energie": _check_range("energie", energie, 1, 5),
        "motivation": _check_range("motivation", motivation, 1, 5),
        "infekt_grad": _check_range("infekt_grad", infekt_grad, 0, 3),
        "infekt": (infekt or "").strip()[:500] or None,
        "schmerzen": _check_pains(schmerzen),
        "schmerz": (schmerz or "").strip()[:500] or None,
        "schmerz_staerke": _check_range("schmerz_staerke", schmerz_staerke, 0, 10),
        "kontext": _check_kontext(kontext),
        "kh_g": None if kh_g is None else float(kh_g),
        "kh_g_pro_h": None if kh_g_pro_h is None else float(kh_g_pro_h),
        "fluessigkeit_ml": None if fluessigkeit_ml is None else float(fluessigkeit_ml),
        "fluessigkeit_ml_pro_h": None if fluessigkeit_ml_pro_h is None else float(fluessigkeit_ml_pro_h),
        "stockwerke_geraet": None if stockwerke_geraet is None else int(stockwerke_geraet),
        "text": (text or "").strip()[:4000] or None,
    }
    orig = (original or "").strip()[:20000] or None
    now = _now_utc()
    with connect_rw(db_file) as c:
        act = None
        if activity_id:
            act = c.execute("SELECT start_local, duration_s, type_key FROM activities WHERE activity_id=?",
                            (int(activity_id),)).fetchone()
            if not act:
                raise ValueError(f"Aktivität {activity_id} nicht gefunden")
            if not day:
                day = (act["start_local"] or "")[:10] or None
        if entry_id:
            old = c.execute("SELECT * FROM diary WHERE id=?", (int(entry_id),)).fetchone()
            if not old:
                raise ValueError(f"Tagebucheintrag {entry_id} nicht gefunden")
            if act is None and old["activity_id"]:
                act = c.execute("SELECT start_local, duration_s, type_key FROM activities WHERE activity_id=?",
                                (old["activity_id"],)).fetchone()
            changes = {k: v for k, v in vals.items() if v is not None}
            if orig:
                # Wortlaut geht nie verloren: neuer Text wird standardmäßig angehängt
                old_orig = old["original"] if "original" in old.keys() else None
                changes["original"] = (f"{old_orig}\n\n{orig}" if old_orig and original_anhaengen
                                       else orig)
            if day:
                changes["day"] = date.fromisoformat(day[:10]).isoformat()
            if activity_id:
                changes["activity_id"] = int(activity_id)
            if not changes:
                raise ValueError("Keine Änderung angegeben")
        else:
            if all(v is None for k, v in vals.items() if k != "zeitpunkt") and not orig:
                raise ValueError("Leerer Eintrag: mindestens ein Feld angeben")
            d = date.fromisoformat((day or date.today().isoformat())[:10]).isoformat()
            if not vals["zeitpunkt"]:
                vals["zeitpunkt"] = zeitpunkt_aus(d, activity_id, now)
            changes = vals
        # g/h aus der Gesamtmenge und der Dauer der Einheit, wenn nicht ausdrücklich angegeben
        dur = act["duration_s"] if act else None
        if changes.get("kh_g") is not None and vals["kh_g_pro_h"] is None:
            changes["kh_g_pro_h"] = _per_hour(changes["kh_g"], dur)
        if changes.get("fluessigkeit_ml") is not None and vals["fluessigkeit_ml_pro_h"] is None:
            changes["fluessigkeit_ml_pro_h"] = _per_hour(changes["fluessigkeit_ml"], dur)
        if entry_id:
            sets = ", ".join(f"{k}=?" for k in changes)
            c.execute(f"UPDATE diary SET {sets}, updated_at=? WHERE id=?", (*changes.values(), now, int(entry_id)))
            rid = int(entry_id)
        else:
            vals["original"] = orig
            rid = c.execute(
                f"INSERT INTO diary(day, activity_id, {', '.join(vals)}, created_at, updated_at) "
                f"VALUES(?, ?, {', '.join('?' * len(vals))}, ?, ?)",
                (d, int(activity_id) if activity_id else None, *vals.values(), now, now)).lastrowid
        row = dict(c.execute("SELECT * FROM diary WHERE id=?", (rid,)).fetchone())
    out = _diary_out(row)
    ask = _diary_followups(row, _min(act["duration_s"]) if act else None,
                           sports.group(act["type_key"]) if act else None)
    if ask:
        out["nachfragen"] = ask
    return out


def list_diary(start_date=None, end_date=None, db_file=None) -> list:
    end = end_date or date.today().isoformat()
    start = start_date or (date.fromisoformat(end) - timedelta(days=27)).isoformat()
    with connect(db_file) as c:
        return [_diary_out(d) for d in _diary_between(c, start, end)]


def delete_diary(entry_id: int, db_file=None) -> dict:
    with connect_rw(db_file) as c:
        n = c.execute("DELETE FROM diary WHERE id=?", (int(entry_id),)).rowcount
    if not n:
        raise ValueError(f"Tagebucheintrag {entry_id} nicht gefunden")
    return {"geloescht": int(entry_id)}


# --- Überblick ----------------------------------------------------------------

def overview(db_file=None) -> dict:
    with connect(db_file) as c:
        one = lambda sql: c.execute(sql).fetchone()
        daily = one("SELECT MIN(day), MAX(day), COUNT(DISTINCT day) FROM daily_raw WHERE data IS NOT NULL")
        acts = one("SELECT MIN(start_local), MAX(start_local), COUNT(*), SUM(fit_path IS NOT NULL) FROM activities")
        parsed = one("SELECT COUNT(*), MAX(a.start_local) FROM fit_sessions s "
                     "JOIN activities a USING(activity_id)")
        errors = one("SELECT COUNT(*) FROM fit_errors")[0]
        rows = c.execute(
            "SELECT a.type_key, s.sport, COALESCE(s.distance_m, a.distance_m) AS dist, "
            "COALESCE(s.timer_s, a.duration_s) AS dur FROM activities a "
            "LEFT JOIN fit_sessions s USING(activity_id)").fetchall()
        last_sync = one("SELECT started_at, finished_at, status, message FROM sync_log ORDER BY id DESC LIMIT 1")
        n_notes = one("SELECT COUNT(*) FROM notes")[0] if _table_exists(c, "notes") else 0
        snaps = (one("SELECT MAX(day), COUNT(DISTINCT source) FROM garmin_snapshots WHERE data IS NOT NULL")
                 if _table_exists(c, "garmin_snapshots") else (None, 0))
        wx = (one("SELECT COUNT(*), SUM(status='ok'), SUM(status='teilweise'), SUM(status='fehler'), "
                  "MIN(a.start_local) FROM activity_weather w JOIN activities a USING(activity_id)")
              if _table_exists(c, "activity_weather") else None)
        diary_n = (one("SELECT COUNT(*), MIN(day), MAX(day) FROM diary") if _table_exists(c, "diary") else None)
        extra = qx.overview_block(c)
    groups = {}
    for r in rows:
        g = sports.group(r["type_key"], r["sport"])
        e = groups.setdefault(g, {"sport_gruppe": g, "anzahl": 0, "km": 0.0, "stunden": 0.0, "typen": {}})
        e["anzahl"] += 1
        e["km"] += (r["dist"] or 0) / 1000
        e["stunden"] += (r["dur"] or 0) / 3600
        tk = r["type_key"] or r["sport"] or "?"
        e["typen"][tk] = e["typen"].get(tk, 0) + 1
    sport_list = sorted(groups.values(), key=lambda e: -e["anzahl"])
    for e in sport_list:
        e["km"], e["stunden"] = round(e["km"], 1), round(e["stunden"], 1)
    total = acts[2] or 0
    return {
        "tageswerte": {"von": daily[0], "bis": daily[1], "tage": daily[2]},
        "aktivitaeten": {"von": acts[0], "bis": acts[1], "anzahl": total, "mit_fit": acts[3]},
        "fit_auswertung": {
            "ausgewertet": parsed[0], "gesamt": acts[3], "offen": max((acts[3] or 0) - parsed[0] - errors, 0),
            "fehlerhaft": errors, "ausgewertet_bis": parsed[1],
            "fortschritt_pct": round(100 * parsed[0] / acts[3], 1) if acts[3] else None,
        },
        "sportarten": sport_list,
        "hinweis_sportarten": "Über alle Aktivitäten; nicht ausgewertete Einheiten mit Werten aus Garmin Connect.",
        "notizen": n_notes,
        "tagebuch": {"eintraege": diary_n[0], "von": diary_n[1], "bis": diary_n[2]} if diary_n else None,
        "wetter": {"einheiten": wx[0], "ok": wx[1] or 0, "teilweise": wx[2] or 0, "fehler": wx[3] or 0,
                   "zurueck_bis": wx[4],
                   "hinweis": "Nur Einheiten draußen; die Historie wird pro Sync in Stücken nachgeladen."}
        if wx else None,
        "schnappschuesse": {"letzter_tag": snaps[0], "quellen": snaps[1]},
        "letzter_sync": dict(last_sync) if last_sync else None,
        "zusatzdaten": extra,
    }


# --- Aktivitäten --------------------------------------------------------------

def _cadence_from_json(js: dict, group: str):
    if group == "laufen":
        return js.get("averageRunningCadenceInStepsPerMinute")
    if group == "rad":
        return js.get("averageBikingCadenceInRevPerMinute")
    if group == "schwimmen":
        return js.get("averageSwimCadenceInStrokesPerMinute")
    return None


def _zones_from_json(js: dict, prefix: str):
    vals = [js.get(f"{prefix}_{i}") for i in range(1, 6)]
    return None if all(v is None for v in vals) else [_min(v or 0) for v in vals]


def _fit_zones_1_5(raw):
    """FIT speichert [unter Zone 1, Zone 1..5, über Max]; wir geben wie Garmin Zone 1..5 aus."""
    z = _loads(raw)
    if not isinstance(z, list) or not z:
        return None
    zones = z[1:6] if len(z) >= 6 else z
    return [_min(x or 0) for x in zones]


def _merged(r, js: dict) -> dict:
    """Werte einer Einheit: zuerst FIT-Auswertung, sonst Garmin Connect."""
    g = sports.group(r["type_key"], r["sport"])
    has_fit = r["sport"] is not None
    sl_mm = _first_not_none(r["avg_step_length_mm"],
                            js.get("avgStrideLength") and js["avgStrideLength"] * 10)
    vo_mm = _first_not_none(r["avg_vo_mm"],
                            js.get("avgVerticalOscillation") and js["avgVerticalOscillation"] * 10)
    zones = _fit_zones_1_5(r["time_in_hr_zone"]) if has_fit else None
    ascent = _first_not_none(r["ascent_m"], js.get("elevationGain"))
    if g == "treppe":
        ascent = sports.stair_ascent(js, ascent)
    return {
        "group": g, "has_fit": has_fit,
        "distance_m": _first_not_none(r["s_distance_m"], js.get("distance"), r["a_distance_m"]),
        "timer_s": _first_not_none(r["timer_s"], js.get("movingDuration"), js.get("duration"), r["duration_s"]),
        "avg_speed": _first_not_none(r["avg_speed"], js.get("averageSpeed")),
        "gap_speed": js.get("avgGradeAdjustedSpeed"),
        "avg_hr": _first_not_none(r["s_avg_hr"], js.get("averageHR"), r["a_avg_hr"]),
        "max_hr": _first_not_none(r["s_max_hr"], js.get("maxHR"), r["a_max_hr"]),
        "cadence": _first_not_none(r["avg_cadence"], _cadence_from_json(js, g)),
        "power": _first_not_none(r["avg_power"], js.get("avgPower")),
        "np": _first_not_none(r["normalized_power"], js.get("normPower")),
        "ascent": ascent,
        "floors": js.get("floorsClimbed") if g == "treppe" else None,
        "descent": _first_not_none(r["descent_m"], js.get("elevationLoss")),
        "te_aerobic": _first_not_none(r["te_aerobic"], js.get("aerobicTrainingEffect")),
        "te_anaerobic": _first_not_none(r["te_anaerobic"], js.get("anaerobicTrainingEffect")),
        "load": _first_not_none(r["training_load"], js.get("activityTrainingLoad")),
        "gct": _first_not_none(r["avg_gct_ms"], js.get("avgGroundContactTime")),
        "gct_balance": js.get("avgGroundContactBalance"),
        "vo_mm": vo_mm, "vr_pct": _first_not_none(r["avg_vr_pct"], js.get("avgVerticalRatio")),
        "step_length_mm": sl_mm,
        "resp": _first_not_none(r["avg_resp"], js.get("avgRespirationRate")),
        "hr_zones_min": zones or _zones_from_json(js, "hrTimeInZone"),
        "power_zones_min": _zones_from_json(js, "powerTimeInZone"),
    }


def _weather_out(w) -> dict | None:
    if not w:
        return None
    w = dict(w)
    return _clean({
        "temperatur_c": w.get("temp_c"), "temp_min_c": w.get("temp_min_c"), "temp_max_c": w.get("temp_max_c"),
        "gefuehlt_c": w.get("gefuehlt_c"), "luftfeuchte_pct": _r(w.get("feuchte_pct"), 0),
        "wind_kmh": _r(w.get("wind_kmh"), 0), "boeen_kmh": _r(w.get("boeen_kmh"), 0),
        "niederschlag_mm": w.get("niederschlag_mm"), "schnee_cm": w.get("schnee_cm") or None,
        "wetter": w.get("wetter"), "extrem": _loads(w.get("extrem")) or None, "station": w.get("station"),
        "stand": w.get("status") if w.get("status") != "ok" else None,
    })


def _weather_short(w) -> str | None:
    """Kurzform für Listen, z. B. '1 °C (gefühlt -3), Regen 2.1 mm, Wind 18 km/h, Böen 40 | Frost, Regen'."""
    if not w or w["temp_c"] is None and w["niederschlag_mm"] is None:
        return None
    parts = []
    if w["temp_c"] is not None:
        t = f"{w['temp_c']:.0f} °C"
        if w["gefuehlt_c"] is not None and abs(w["gefuehlt_c"] - w["temp_c"]) >= 2:
            t += f" (gefühlt {w['gefuehlt_c']:.0f})"
        parts.append(t)
    if w["wetter"]:
        parts.append(w["wetter"])
    if w["niederschlag_mm"]:
        parts.append(f"{w['niederschlag_mm']:g} mm")
    if w["wind_kmh"] is not None:
        parts.append(f"Wind {w['wind_kmh']:.0f} km/h" + (f", Böen {w['boeen_kmh']:.0f}" if w["boeen_kmh"] else ""))
    ext = _loads(w["extrem"]) or []
    return ", ".join(parts) + (f" | {', '.join(ext)}" if ext else "")


_LIST_COLS = """
    a.activity_id, a.start_local, a.name, a.type_key, a.data AS a_data,
    a.distance_m AS a_distance_m, a.duration_s, a.avg_hr AS a_avg_hr, a.max_hr AS a_max_hr,
    s.sport, s.sub_sport, s.distance_m AS s_distance_m, s.timer_s, s.avg_speed,
    s.avg_hr AS s_avg_hr, s.max_hr AS s_max_hr, s.avg_cadence, s.avg_power, s.normalized_power,
    s.ascent_m, s.descent_m, s.te_aerobic, s.te_anaerobic, s.training_load,
    s.avg_step_length_mm, s.avg_gct_ms, s.avg_vo_mm, s.avg_vr_pct, s.avg_resp, s.time_in_hr_zone,
    s.rpe, s.feel, s.efficiency, s.decoupling_pct, s.speed_cv_pct, s.target_hit_pct, s.hr_recovery_60s,
    s.perf_cond_end, s.stamina_end, s.vt1_hr
"""


def list_activities(start_date=None, end_date=None, sport=None, limit=50, db_file=None) -> list:
    where, args = ["1=1"], []
    if start_date:
        where.append("a.start_local >= ?"); args.append(start_date)
    if end_date:
        where.append("a.start_local < ?"); args.append(_next_day(end_date))
    if sport:
        where.append("(sport_gruppe(a.type_key, s.sport) = ? OR a.type_key = ? OR s.sport = ?)")
        args += [sport.strip().lower()] * 3
    with connect(db_file) as c:
        has_wx = _table_exists(c, "activity_weather")
        wx_cols = ("w.temp_c, w.gefuehlt_c, w.wind_kmh, w.boeen_kmh, w.niederschlag_mm, w.wetter, w.extrem"
                   if has_wx else "NULL AS temp_c")
        wx_join = "LEFT JOIN activity_weather w ON w.activity_id = a.activity_id" if has_wx else ""
        has_rt = _table_exists(c, "activity_rating")
        rt_cols = ", rt.bewertung AS rt_bewertung, rt.schluessel AS rt_schluessel" if has_rt else ""
        rt_join = "LEFT JOIN activity_rating rt ON rt.activity_id = a.activity_id" if has_rt else ""
        sql = f"""SELECT {_LIST_COLS}, {wx_cols}{rt_cols}
            FROM activities a LEFT JOIN fit_sessions s ON s.activity_id = a.activity_id {wx_join} {rt_join}
            WHERE {' AND '.join(where)}
            ORDER BY a.start_local DESC LIMIT ?"""
        args.append(min(int(limit or 50), 500))
        rows = c.execute(sql, args).fetchall()
    out = []
    for r in rows:
        js = _loads(r["a_data"]) or {}
        m = _merged(r, js)
        run = m["group"] == "laufen"
        out.append(_clean({
            "activity_id": r["activity_id"],
            "start": r["start_local"],
            "name": r["name"],
            "sport_gruppe": m["group"],
            "garmin_typ": r["type_key"],
            "sub_sport": r["sub_sport"],
            "quelle": "fit" if m["has_fit"] else "garmin_json",
            "km": _km(m["distance_m"]),
            "minuten": _min(m["timer_s"]),
            "pace": pace(m["avg_speed"]) if run else None,
            "pace_gap": pace(m["gap_speed"]) if run else None,
            "hf_avg": m["avg_hr"], "hf_max": m["max_hr"],
            "kadenz": _r(m["cadence"], 0), "watt": _r(m["power"], 0), "hoehenmeter": _r(m["ascent"], 0),
            "stockwerke": _r(m["floors"], 0),
            "te_aerob": _r(m["te_aerobic"]), "te_anaerob": _r(m["te_anaerobic"]),
            "te_label": js.get("trainingEffectLabel"), "last": _r(m["load"], 0),
            "body_battery_diff": js.get("differenceBodyBattery"),
            "hf_zonen_min": m["hr_zones_min"],
            "bodenkontakt_ms": _r(m["gct"], 0) if run else None,
            "schrittlaenge_m": _r(m["step_length_mm"] and m["step_length_mm"] / 1000, 2) if run else None,
            "rpe": r["rpe"], "gefuehl": r["feel"],
            "effizienz": r["efficiency"], "drift_pct": r["decoupling_pct"], "tempo_cv_pct": r["speed_cv_pct"],
            "zieltempo_treffer_pct": r["target_hit_pct"], "pulserholung_60s": r["hr_recovery_60s"],
            "leistungszustand_ende": r["perf_cond_end"], "stamina_ende_pct": r["stamina_end"],
            "vt1_hf": r["vt1_hr"],
            "bestzeit": True if js.get("pr") or js.get("isPR") else None,
            "wetter": _weather_short(r) if has_wx else None,
            "bewertung": RATING_LABELS.get(r["rt_bewertung"]) if has_rt and r["rt_bewertung"] else None,
            "schluessel": bool(r["rt_schluessel"]) if has_rt and r["rt_bewertung"] else None,
        }))
    return out


_FASTEST = {"1000": "1 km", "1609": "1 Meile", "5000": "5 km", "10000": "10 km",
            "21098": "Halbmarathon", "42195": "Marathon"}


def _garmin_summary(js: dict, group: str) -> dict:
    """Zusatzwerte aus Garmin Connect, die nicht in der FIT-Auswertung stehen."""
    run = group == "laufen"
    fastest = {label: _fmt_duration(js.get(f"fastestSplit_{k}")) for k, label in _FASTEST.items()
               if js.get(f"fastestSplit_{k}")}
    return _clean({
        "km": _km(js.get("distance")), "minuten_bewegung": _min(js.get("movingDuration")),
        "minuten_gesamt": _min(js.get("elapsedDuration") or js.get("duration")),
        "pace": pace(js.get("averageSpeed")) if run else None,
        "pace_gap": pace(js.get("avgGradeAdjustedSpeed")) if run else None,
        "hf_avg": js.get("averageHR"), "hf_max": js.get("maxHR"),
        "kadenz": _r(_cadence_from_json(js, group), 0),
        "watt": js.get("avgPower"), "watt_np": js.get("normPower"), "watt_max": js.get("maxPower"),
        "hoehenmeter_auf": _r(js.get("elevationGain"), 0), "hoehenmeter_ab": _r(js.get("elevationLoss"), 0),
        "te_aerob": js.get("aerobicTrainingEffect"), "te_anaerob": js.get("anaerobicTrainingEffect"),
        "te_label": js.get("trainingEffectLabel"),
        "te_nachricht": js.get("aerobicTrainingEffectMessage"),
        "trainingslast": _r(js.get("activityTrainingLoad"), 0),
        "body_battery_diff": js.get("differenceBodyBattery"),
        "vo2max_schaetzung": js.get("vO2MaxValue"),
        "bodenkontakt_ms": _r(js.get("avgGroundContactTime"), 0) if run else None,
        "gct_balance_links_pct": _r(js.get("avgGroundContactBalance")) if run else None,
        "vert_bewegung_cm": _r(js.get("avgVerticalOscillation")) if run else None,
        "vert_verhaeltnis_pct": _r(js.get("avgVerticalRatio")) if run else None,
        "schrittlaenge_m": _r(js.get("avgStrideLength") and js["avgStrideLength"] / 100, 2) if run else None,
        "atemfrequenz_avg": _r(js.get("avgRespirationRate")),
        "atemfrequenz_min": _r(js.get("minRespirationRate")), "atemfrequenz_max": _r(js.get("maxRespirationRate")),
        "temperatur_min": js.get("minTemperature"), "temperatur_max": js.get("maxTemperature"),
        "schweissverlust_ml": js.get("waterEstimated"),
        "kalorien": js.get("calories"),
        "intensitaetsminuten_moderat": js.get("moderateIntensityMinutes"),
        "intensitaetsminuten_intensiv": js.get("vigorousIntensityMinutes"),
        "hf_zonen_min": _zones_from_json(js, "hrTimeInZone"),
        "leistungszonen_min": _zones_from_json(js, "powerTimeInZone"),
        "schnellste_abschnitte": fastest,
        "bestzeit": True if js.get("pr") or js.get("isPR") else None,
        "ort": js.get("locationName"),
        "saetze": js.get("totalSets"), "wiederholungen": js.get("totalReps"),
        "bahnlaenge_m": _r(js.get("poolLength") and js["poolLength"] / 100, 1) if group == "schwimmen" else None,
    })


def _fmt_duration(s):
    if not s:
        return None
    s = int(round(s))
    h, rest = divmod(s, 3600)
    return f"{h}:{rest // 60:02d}:{rest % 60:02d}" if h else f"{rest // 60}:{rest % 60:02d}"


def get_activity(activity_id: int, db_file=None) -> dict:
    with connect(db_file) as c:
        a = c.execute("SELECT * FROM activities WHERE activity_id=?", (activity_id,)).fetchone()
        s = c.execute("SELECT * FROM fit_sessions WHERE activity_id=?", (activity_id,)).fetchone()
        laps = c.execute("SELECT * FROM fit_laps WHERE activity_id=? ORDER BY lap_index", (activity_id,)).fetchall()
        steps = c.execute("SELECT * FROM fit_workout_steps WHERE activity_id=? ORDER BY step_index", (activity_id,)).fetchall()
        lengths = c.execute("SELECT * FROM fit_lengths WHERE activity_id=? ORDER BY length_index", (activity_id,)).fetchall()
        sets = c.execute("SELECT * FROM fit_sets WHERE activity_id=? ORDER BY set_index", (activity_id,)).fetchall()
        err = c.execute("SELECT error FROM fit_errors WHERE activity_id=?", (activity_id,)).fetchone()
        wx = c.execute("SELECT * FROM activity_weather WHERE activity_id=?", (activity_id,)).fetchone() \
            if _table_exists(c, "activity_weather") else None
        rating = c.execute("SELECT * FROM activity_rating WHERE activity_id=?", (activity_id,)).fetchone() \
            if _table_exists(c, "activity_rating") else None
        notes = _notes_between(c, a["start_local"][:10], a["start_local"][:10]) if a and a["start_local"] else []
        diary = [d for d in _diary_between(c, a["start_local"][:10], a["start_local"][:10])
                 if d["activity_id"] in (None, activity_id)] if a and a["start_local"] else []
    if not a and not s:
        raise ValueError(f"Aktivität {activity_id} nicht gefunden")
    js = (_loads(a["data"]) if a else None) or {}
    group = sports.group(a["type_key"] if a else None, s["sport"] if s else None)
    out = {"activity_id": activity_id, "sport_gruppe": group}
    if a:
        out.update({"name": a["name"], "start_lokal": a["start_local"], "garmin_typ": a["type_key"]})
    if err:
        out["auswertungsfehler"] = err[0]
    if not s:
        out["hinweis"] = "FIT-Datei noch nicht ausgewertet; Werte unter 'garmin' stammen aus Garmin Connect."
    if s:
        out["einheit"] = {
            "sport": s["sport"], "sub_sport": s["sub_sport"], "start_utc": s["start_time"],
            "km": _km(s["distance_m"]), "minuten": _min(s["timer_s"]), "minuten_gesamt": _min(s["elapsed_s"]),
            "pace": pace(s["avg_speed"]), "pace_max": pace(s["max_speed"]),
            "hf_avg": s["avg_hr"], "hf_max": s["max_hr"], "hf_min": s["min_hr"],
            "kadenz": s["avg_cadence"], "watt": s["avg_power"], "watt_np": s["normalized_power"],
            "schrittlaenge_m": _r(s["avg_step_length_mm"] and s["avg_step_length_mm"] / 1000, 2),
            "bodenkontakt_ms": _r(s["avg_gct_ms"], 0), "vert_bewegung_cm": _r(s["avg_vo_mm"] and s["avg_vo_mm"] / 10),
            "vert_verhaeltnis_pct": _r(s["avg_vr_pct"]), "atemfrequenz": _r(s["avg_resp"]),
            "hoehenmeter_auf": sports.stair_ascent(js, s["ascent_m"]) if group == "treppe" else s["ascent_m"],
            "hoehenmeter_ab": s["descent_m"], "temperatur": s["avg_temp"],
            "stockwerke": js.get("floorsClimbed") if group == "treppe" else None,
            "kalorien": s["calories"], "te_aerob": s["te_aerobic"], "te_anaerob": s["te_anaerobic"],
            "trainingslast": _r(s["training_load"], 0), "rpe": s["rpe"], "gefuehl": s["feel"],
            "schwellen_hf": s["threshold_hr"], "ruhe_hf": s["resting_hr"],
            "hf_zonen_obergrenzen": _loads(s["hr_zone_bounds"]),
            "zeit_in_hf_zonen_min": _fit_zones_1_5(s["time_in_hr_zone"]),
            "zeit_unter_zone1_min": _min((_loads(s["time_in_hr_zone"]) or [None])[0]),
            "geraete": _loads(s["devices"]),
            "effizienz": s["efficiency"], "drift_pct": s["decoupling_pct"], "tempo_cv_pct": s["speed_cv_pct"],
            "zieltempo_treffer_pct": s["target_hit_pct"], "zieltempo_runden": s["target_laps"],
            "pulserholung_60s": s["hr_recovery_60s"], "sekundenwerte_puls": s["hr_samples"],
        }
    if js:
        out["garmin"] = _garmin_summary(js, group)
    with connect(db_file) as c2:
        extra = qx.activity_block(c2, activity_id, s)
    if extra:
        out["zusatz"] = extra
    if wx:
        out["wetter"] = _weather_out(wx)
    if rating:
        out["bewertung"] = _rating_out(rating)
    if notes:
        out["notizen"] = [_note_text(n) for n in notes]
    if diary:
        out["tagebuch"] = [_diary_short(d) for d in diary]
    out["runden"] = [{
        "nr": l["lap_index"] + 1, "typ": l["intensity"] or None, "ausloeser": l["lap_trigger"],
        "start_s": l["start_t"], "workout_schritt": l["wkt_step_index"],
        "ziel_pace": (f"{pace(l['target_speed_high'])}-{pace(l['target_speed_low'])}"
                      if l["target_speed_low"] and l["target_speed_high"] else None),
        "km": _km(l["distance_m"]), "sekunden": _r(l["timer_s"], 0), "pace": pace(l["avg_speed"]),
        "hf_avg": l["avg_hr"], "hf_max": l["max_hr"], "kadenz": l["avg_cadence"],
        "schrittlaenge_m": _r(l["avg_step_length_mm"] and l["avg_step_length_mm"] / 1000, 2),
        "bodenkontakt_ms": _r(l["avg_gct_ms"], 0), "gct_balance_links_pct": _r(l["gct_balance_pct"]),
        "vert_bewegung_cm": _r(l["avg_vo_mm"] and l["avg_vo_mm"] / 10), "vert_verhaeltnis_pct": _r(l["avg_vr_pct"]),
        "watt": l["avg_power"], "watt_max": l["max_power"], "watt_np": l["normalized_power"],
        "atemfrequenz": _r(l["avg_resp"]), "hm_auf": l["ascent_m"], "hm_ab": l["descent_m"],
        "temperatur": l["avg_temp"],
    } for l in laps]
    if not laps and js.get("splitSummaries"):
        out["abschnitte_garmin"] = [_clean({
            "typ": sp.get("splitType"), "anzahl": sp.get("noOfSplits"), "km": _km(sp.get("distance")),
            "minuten": _min(sp.get("duration")), "pace": pace(sp.get("averageSpeed")) if group == "laufen" else None,
            "hf_avg": sp.get("averageHR"), "hf_max": sp.get("maxHR"),
        }) for sp in js["splitSummaries"] if isinstance(sp, dict)]
    if steps:
        out["workout_schritte"] = [{
            "index": st["step_index"], "typ": st["intensity"], "dauer_typ": st["duration_type"],
            "dauer_wert": st["duration_value"], "ziel_typ": st["target_type"],
            "ziel_pace": (f"{pace(st['target_speed_high'])}-{pace(st['target_speed_low'])}"
                          if st["target_speed_low"] and st["target_speed_high"] else None),
            "ziel_hf": [st["target_hr_low"], st["target_hr_high"]] if st["target_hr_low"] else None,
            "wiederholungen": st["repeat_steps"],
        } for st in steps]
    if lengths:
        out["bahnen"] = [{
            "nr": ln["length_index"] + 1, "typ": ln["length_type"], "stil": ln["swim_stroke"],
            "sekunden": _r(ln["timer_s"]), "zuege": ln["strokes"], "zugfrequenz": ln["cadence"],
        } for ln in lengths]
    if sets:
        out["saetze"] = [{
            "nr": st["set_index"] + 1, "typ": st["set_type"], "sekunden": _r(st["duration_s"], 0),
            "wiederholungen": st["repetitions"], "gewicht": st["weight"],
        } for st in sets]
    return out


TIMESERIES_FIELDS = {
    "hr": "AVG(hr)", "max_hr": "MAX(hr)", "speed": "AVG(speed)", "distance_m": "MAX(distance_m)",
    "altitude_m": "AVG(altitude_m)", "cadence": "AVG(cadence)", "power": "AVG(power)",
    "gct_ms": "AVG(gct_ms)", "gct_balance_pct": "AVG(gct_balance_pct)", "vo_mm": "AVG(vo_mm)",
    "vr_pct": "AVG(vr_pct)", "step_length_mm": "AVG(step_length_mm)", "resp": "AVG(resp)", "temp": "AVG(temp)",
    "perf_cond": "AVG(perf_cond)", "stamina_pot": "MIN(stamina_pot)", "stamina_avail": "MIN(stamina_avail)",
    "lat": "AVG(lat)", "lon": "AVG(lon)",
}


def timeseries(activity_id: int, resolution_s: int = 10, fields=None, start_s=None, end_s=None,
               db_file=None) -> dict:
    res = max(1, int(resolution_s or 10))
    wanted = [f for f in (fields or ["hr", "speed", "cadence", "power", "altitude_m"]) if f in TIMESERIES_FIELDS]
    if not wanted:
        raise ValueError(f"Unbekannte Felder. Möglich: {', '.join(TIMESERIES_FIELDS)}")
    where, args = ["activity_id = ?"], [activity_id]
    if start_s is not None:
        where.append("t >= ?"); args.append(int(start_s))
    if end_s is not None:
        where.append("t <= ?"); args.append(int(end_s))
    cols = ", ".join(f"{TIMESERIES_FIELDS[f]} AS {f}" for f in wanted)
    sql = (f"SELECT (t / {res}) * {res} AS bucket, {cols} FROM fit_records "
           f"WHERE {' AND '.join(where)} GROUP BY bucket ORDER BY bucket")
    with connect(db_file) as c:
        rows = c.execute(sql, args).fetchall()
    truncated = len(rows) > MAX_ROWS
    rows = rows[:MAX_ROWS]
    data = []
    for r in rows:
        d = {"t": r["bucket"]}
        for f in wanted:
            v = r[f]
            if f == "speed":
                d["pace"] = pace(v); d["speed"] = _r(v, 2)
            else:
                d[f] = _r(v)
        data.append(d)
    out = {"activity_id": activity_id, "aufloesung_s": res, "punkte": len(data),
           "abgeschnitten": truncated, "werte": data,
           "hinweis": "t = Sekunden seit Start. Bei 'abgeschnitten' gröbere Auflösung oder start_s/end_s nutzen."}
    if not data:
        out["hinweis"] = "Keine Sekundenwerte: FIT-Datei dieser Einheit ist noch nicht ausgewertet."
    return out


# --- Tageswerte ---------------------------------------------------------------

def _first(x):
    return x[0] if isinstance(x, list) and x else x


def _dig(d, *path):
    for p in path:
        d = _first(d)
        if not isinstance(d, dict):
            return None
        d = d.get(p)
    return d


def _training_status(ts):
    """Garmin verschachtelt den Trainingsstatus pro Gerät; wir nehmen das erste Gerät."""
    out = {}
    latest = _dig(ts, "mostRecentTrainingStatus", "latestTrainingStatusData")
    dev = next(iter(latest.values()), None) if isinstance(latest, dict) and latest else None
    if isinstance(dev, dict):
        out["status"] = dev.get("trainingStatusFeedbackPhrase") or dev.get("trainingStatus")
        acute = dev.get("acuteTrainingLoadDTO") or {}
        out["akute_last"] = acute.get("dailyTrainingLoadAcute")
        out["chronische_last"] = acute.get("dailyTrainingLoadChronic")
        out["last_verhaeltnis"] = acute.get("dailyAcuteChronicWorkloadRatio")
    bal = _dig(ts, "mostRecentTrainingLoadBalance", "metricsTrainingLoadBalanceDTOMap")
    bal = next(iter(bal.values()), None) if isinstance(bal, dict) and bal else None
    if isinstance(bal, dict):
        out["last_aerob_niedrig"] = _r(bal.get("monthlyLoadAerobicLow"), 0)
        out["last_aerob_hoch"] = _r(bal.get("monthlyLoadAerobicHigh"), 0)
        out["last_anaerob"] = _r(bal.get("monthlyLoadAnaerobic"), 0)
    vo2 = _dig(ts, "mostRecentVO2Max", "generic", "vo2MaxPreciseValue")
    if vo2:
        out["vo2max"] = vo2
    acc = _dig(ts, "mostRecentVO2Max", "heatAltitudeAcclimation") or _dig(ts, "heatAltitudeAcclimationDTO")
    if isinstance(acc, dict):
        out["hitze_akklimatisierung_pct"] = acc.get("heatAcclimationPercentage")
        out["hitze_trend"] = acc.get("heatTrend")
        if acc.get("altitudeAcclimation"):
            out["hoehen_akklimatisierung"] = acc.get("altitudeAcclimation")
            out["hoehen_trend"] = acc.get("altitudeTrend")
    return out


# --- Trainingsbereitschaft ----------------------------------------------------

READINESS_FACTORS = {
    "schlaf": "sleepScoreFactorPercent",
    "erholungszeit": "recoveryTimeFactorPercent",
    "last_verhaeltnis": "acwrFactorPercent",
    "stressverlauf": "stressHistoryFactorPercent",
    "hrv": "hrvFactorPercent",
    "schlafverlauf": "sleepHistoryFactorPercent",
}

READINESS_CONTEXT = {
    "AFTER_WAKEUP_RESET": "aufwachen",
    "AFTER_POST_EXERCISE_RESET": "nach_training",
    "UPDATE_REALTIME_VARIABLES": "zwischenstand",
}


def _readiness_entries(tr) -> list:
    if isinstance(tr, dict):
        tr = [tr]
    if not isinstance(tr, list):
        return []
    entries = [e for e in tr if isinstance(e, dict) and e.get("score") is not None]
    return sorted(entries, key=lambda e: e.get("timestampLocal") or e.get("timestamp") or "")


def _readiness_split(tr):
    """(morgens, abends): morgens = Wert nach dem Aufwachen, abends = letzter Wert des Tages."""
    entries = _readiness_entries(tr)
    if not entries:
        return None, None
    wake = [e for e in entries if e.get("inputContext") == "AFTER_WAKEUP_RESET"]
    morning = wake[0] if wake else entries[0]
    return morning, entries[-1]


def _readiness_factors(e: dict) -> dict:
    return {k: e.get(v) for k, v in READINESS_FACTORS.items() if e.get(v) is not None}


def _readiness_entry_out(e: dict) -> dict:
    return _clean({
        "uhrzeit": (e.get("timestampLocal") or "")[11:16] or None,
        "anlass": READINESS_CONTEXT.get(e.get("inputContext"), e.get("inputContext")),
        "score": e.get("score"), "stufe": e.get("level"),
        "erholungszeit_h": _h(e.get("recoveryTime")),
        "akute_last": e.get("acuteLoad"),
        "hinweis": e.get("feedbackShort"), "hinweis_lang": e.get("feedbackLong"),
        "faktoren_pct": _readiness_factors(e),
        "hrv_7tage": e.get("hrvWeeklyAverage"), "schlafwert": e.get("sleepScore"),
    })


def readiness_detail(day: str = None, db_file=None) -> dict:
    day = (day or date.today().isoformat())[:10]
    with connect(db_file) as c:
        row = c.execute("SELECT data FROM daily_raw WHERE day=? AND source='training_readiness'", (day,)).fetchone()
        acts = c.execute(
            "SELECT a.activity_id, a.start_local, a.name, a.type_key, a.duration_s FROM activities a "
            "WHERE a.start_local >= ? AND a.start_local < ? ORDER BY a.start_local",
            (day, _next_day(day))).fetchall()
    entries = _readiness_entries(_loads(row["data"]) if row else None)
    if not entries:
        return {"tag": day, "hinweis": "Keine Trainingsbereitschaft für diesen Tag gespeichert."}
    morning, evening = _readiness_split(entries)
    return {
        "tag": day,
        "morgens": morning.get("score"), "abends": evening.get("score"),
        "tagesbilanz": evening.get("score") - morning.get("score"),
        "eintraege": [_readiness_entry_out(e) for e in entries],
        "einheiten": [_clean({
            "activity_id": a["activity_id"], "start": (a["start_local"] or "")[11:16], "name": a["name"],
            "sport_gruppe": sports.group(a["type_key"]), "minuten": _min(a["duration_s"]),
        }) for a in acts],
        "hinweis": "Ein Eintrag 'nach_training' folgt kurz auf das Ende einer Einheit.",
    }


# --- Tageswerte ---------------------------------------------------------------

def _valid_disruptions(sleep):
    vals = [x.get("value") for x in (_dig(sleep, "breathingDisruptionData") or []) if isinstance(x, dict)]
    vals = [v for v in vals if isinstance(v, (int, float)) and 0 <= v < 255]
    return max(vals) if vals else None


def _weight_min_g(w):
    """Niedrigster Wert des Tages in Gramm (Brunos Tageswert); ohne Zusammenfassung aus den Einzelwiegungen."""
    v = _dig(w, "minWeight")
    if isinstance(v, (int, float)) and v > 0:
        return v
    lw = _dig(w, "latestWeight")
    metrics = _dig(w, "allWeightMetrics")
    items = (metrics if isinstance(metrics, list) else [metrics] if metrics else []) + ([lw] if lw else [])
    vals = [m.get("weight") for m in items if isinstance(m, dict)]
    vals = [x for x in vals if isinstance(x, (int, float)) and x > 0]
    return min(vals) if vals else None


def _weight_out(w) -> dict:
    """Wiegung eines Tages lesbar machen. Garmin speichert Gewicht in Gramm, Massen ebenfalls in Gramm.

    gewicht_kg ist der niedrigste Wert des Tages; bei mehreren Wiegungen steht der höchste in gewicht_max_kg."""
    lw = _dig(w, "latestWeight") or _first(_dig(w, "allWeightMetrics")) or {}

    def kg(v):
        return _r(v / 1000, 2) if isinstance(v, (int, float)) and v > 0 else None

    low, high = kg(_weight_min_g(w)), kg(_dig(w, "maxWeight"))
    return {
        "gewicht_kg": low,
        "gewicht_max_kg": high if high and low and high > low else None,
        "bmi": _r(lw.get("bmi"), 1) if lw.get("bmi") else None,
        "koerperfett_pct": _r(lw.get("bodyFat"), 1) if lw.get("bodyFat") else None,
        "koerperwasser_pct": _r(lw.get("bodyWater"), 1) if lw.get("bodyWater") else None,
        "muskelmasse_kg": kg(lw.get("muscleMass")),
        "wiegungen": _dig(w, "numOfWeightEntries") if (_dig(w, "numOfWeightEntries") or 0) > 1 else None,
    }


def _weight_days(c, start: str, end: str) -> dict:
    """Tageswerte (niedrigster Wert, kg) {YYYY-MM-DD: kg} im Zeitraum; Tage ohne Wiegung fehlen."""
    out = {}
    for r in c.execute("SELECT day, data FROM daily_raw WHERE source='weight' AND data IS NOT NULL "
                       "AND day BETWEEN ? AND ?", (start, end)):
        kg = _weight_out(_loads(r["data"])).get("gewicht_kg")
        if kg:
            out[r["day"]] = kg
    return out


def _weight_mean7(wmap: dict, day: str):
    """Mittel der Tageswerte der 7 Kalendertage bis einschließlich day; erst ab 3 Werten."""
    d = date.fromisoformat(day)
    vals = [wmap[k] for k in ((d - timedelta(days=i)).isoformat() for i in range(7)) if k in wmap]
    return round(sum(vals) / len(vals), 2) if len(vals) >= 3 else None


def weight_overview(weeks: int = 26, db_file=None) -> dict:
    """Aktueller Gewichtsstand mit 7-Tage-Mittel, Vorwochen-Vergleich und Wochenmitteln (Mo–So)."""
    today = date.today()
    monday = today - timedelta(days=today.weekday())
    first = monday - timedelta(weeks=weeks - 1)
    with connect(db_file) as c:
        wmap = _weight_days(c, (first - timedelta(days=14)).isoformat(), today.isoformat())
    if not wmap:
        return {}
    last_day = max(wmap)
    m7 = _weight_mean7(wmap, today.isoformat())
    m7_prev = _weight_mean7(wmap, (today - timedelta(days=7)).isoformat())
    wochen = []
    for i in range(weeks):
        mon = first + timedelta(weeks=i)
        vals = [wmap[k] for k in ((mon + timedelta(days=j)).isoformat() for j in range(7)) if k in wmap]
        wochen.append([mon.isoformat(), round(sum(vals) / len(vals), 2) if vals else None, len(vals)])
    return _clean({
        "tag": last_day, "kg": wmap[last_day], "mittel_7_tage": m7, "mittel_vorwoche": m7_prev,
        "differenz": round(m7 - m7_prev, 2) if m7 is not None and m7_prev is not None else None,
        "wochen": wochen,
    })


def _daily_row(day: str, src: dict) -> dict:
    hrv, sleep, us = src.get("hrv"), src.get("sleep"), src.get("user_summary")
    tr, mm = src.get("training_readiness"), src.get("max_metrics")
    sleep_dto = _dig(sleep, "dailySleepDTO") or {}
    morning, evening = _readiness_split(tr)
    row = {
        "tag": day,
        "hrv_nacht": _dig(hrv, "hrvSummary", "lastNightAvg"),
        "hrv_7tage": _dig(hrv, "hrvSummary", "weeklyAvg"),
        "hrv_status": _dig(hrv, "hrvSummary", "status"),
        "hrv_basis_von": _dig(hrv, "hrvSummary", "baseline", "balancedLow"),
        "hrv_basis_bis": _dig(hrv, "hrvSummary", "baseline", "balancedUpper"),
        "ruhepuls": _dig(us, "restingHeartRate"),
        "ruhepuls_7tage": _dig(us, "lastSevenDaysAvgRestingHeartRate"),
        "stress_avg": _dig(us, "averageStressLevel"),
        "body_battery_max": _dig(us, "bodyBatteryHighestValue"),
        "body_battery_min": _dig(us, "bodyBatteryLowestValue"),
        "body_battery_aufgeladen": _dig(us, "bodyBatteryChargedValue"),
        "body_battery_aufwachen": _dig(us, "bodyBatteryAtWakeTime"),
        "body_battery_nacht_plus": _dig(sleep, "bodyBatteryChange"),
        "schritte": _dig(us, "totalSteps"),
        "schlaf_h": _r((sleep_dto.get("sleepTimeSeconds") or 0) / 3600, 2) or None,
        "tiefschlaf_h": _r((sleep_dto.get("deepSleepSeconds") or 0) / 3600, 2) or None,
        "rem_h": _r((sleep_dto.get("remSleepSeconds") or 0) / 3600, 2) or None,
        "schlaf_wach_min": _min(sleep_dto.get("awakeSleepSeconds")),
        "schlaf_beginn": _local_clock(sleep_dto.get("sleepStartTimestampLocal")),
        "schlaf_ende": _local_clock(sleep_dto.get("sleepEndTimestampLocal")),
        "nickerchen_min": _min(sleep_dto.get("napTimeSeconds")) or None,
        "schlafbedarf_h": _r((_dig(sleep_dto, "sleepNeed", "actual") or 0) / 60, 2) or None,
        "schlafwert": _dig(sleep_dto, "sleepScores", "overall", "value"),
        "schlaf_unruhe": _dig(sleep, "restlessMomentsCount"),
        "stress_schlaf": sleep_dto.get("avgSleepStress"),
        "atem_schlaf": sleep_dto.get("averageRespirationValue"),
        "atem_wach": _dig(us, "avgWakingRespirationValue"),
        "haut_temp_abweichung": _dig(sleep, "avgSkinTempDeviationC"),
        "spo2_avg": _first_not_none(_dig(us, "averageSpo2"), sleep_dto.get("averageSpO2Value")),
        "spo2_min": _first_not_none(_dig(us, "lowestSpo2"), sleep_dto.get("lowestSpO2Value")),
        "atemaussetzer": _valid_disruptions(sleep),
        "puls_warnungen": _dig(us, "abnormalHeartRateAlertsCount") or None,
        "intensitaetsminuten_moderat": _dig(us, "moderateIntensityMinutes"),
        "intensitaetsminuten_intensiv": _dig(us, "vigorousIntensityMinutes"),
        "stress_hoch_min": _min(_dig(us, "highStressDuration")),
        "stress_mittel_min": _min(_dig(us, "mediumStressDuration")),
        "stress_niedrig_min": _min(_dig(us, "lowStressDuration")),
        "stress_ruhe_min": _min(_dig(us, "restStressDuration")),
        "vo2max": _dig(mm, "generic", "vo2MaxPreciseValue"),
        **_weight_out(src.get("weight")),
    }
    hs = qx.health_compact(src.get("health_status"))
    if hs:
        row["health_status"] = {k: v.get("lage") for k, v in hs["werte"].items()}
        if hs["ausserhalb"]:
            row["health_ausserhalb"] = hs["ausserhalb"]
    if morning:
        row.update({
            "bereitschaft": morning.get("score"),
            "bereitschaft_stufe": morning.get("level"),
            "erholungszeit_morgen_h": _h(morning.get("recoveryTime")),
            "bereitschaft_faktoren_morgen": _readiness_factors(morning) or None,
            "bereitschaft_hinweis": morning.get("feedbackShort"),
        })
    if evening and evening is not morning:
        row.update({
            "bereitschaft_abend": evening.get("score"),
            "bereitschaft_abend_stufe": evening.get("level"),
            "erholungszeit_abend_h": _h(evening.get("recoveryTime")),
            "bereitschaft_delta": evening.get("score") - morning.get("score"),
        })
    row["_abend_score"] = evening.get("score") if evening else None
    row.update({k: v for k, v in _training_status(src.get("training_status")).items() if v is not None})
    return row


def daily_metrics(start_date=None, end_date=None, db_file=None) -> list:
    end = end_date or date.today().isoformat()
    start = start_date or (date.fromisoformat(end) - timedelta(days=27)).isoformat()
    before = (date.fromisoformat(start) - timedelta(days=1)).isoformat()  # für Regeneration über Nacht
    # Tag für Tag auswerten: Bei langen Zeiträumen (Hunderte Tage) lagen sonst alle Roh-JSONs gleichzeitig
    # im Speicher (0.15.5). Längere Abfragezeit, weil das Auswerten jetzt während der Abfrage passiert.
    with connect(db_file, timeout_s=60) as c:
        cur = c.execute(
            "SELECT day, source, data FROM daily_raw WHERE day BETWEEN ? AND ? AND data IS NOT NULL "
            "ORDER BY day", (before, end))
        built = [_daily_row(d, {r["source"]: _loads(r["data"]) for r in grp})
                 for d, grp in groupby(cur, key=lambda r: r["day"])]
        notes = _notes_between(c, start, end)
        diary = _diary_between(c, start, end)
        wmap = _weight_days(c, (date.fromisoformat(start) - timedelta(days=13)).isoformat(), end)
        imap = qx.intraday_map(c, start, end)
    prev_evening, prev_day = None, None
    out = []
    for row in built:
        day = row["tag"]
        evening = row.pop("_abend_score")
        if prev_evening is not None and row.get("bereitschaft") is not None and prev_day == _prev_day(day):
            row["regeneration_nacht"] = row["bereitschaft"] - prev_evening
        prev_evening, prev_day = evening, day
        if day < start:
            continue
        m7 = _weight_mean7(wmap, day)
        if m7 is not None:
            row["gewicht_7tage"] = m7
            m7_prev = _weight_mean7(wmap, (date.fromisoformat(day) - timedelta(days=7)).isoformat())
            if m7_prev is not None:
                row["gewicht_vorwoche_diff"] = round(m7 - m7_prev, 2)
        row.update(qx.intraday_short(imap.get(day)))
        day_notes = [_note_text(n) for n in notes if n["day_from"] <= day <= n["day_to"]]
        if day_notes:
            row["notizen"] = day_notes
        day_diary = [_diary_short(d) for d in diary if d["day"] == day]
        if day_diary:
            row["tagebuch"] = day_diary
        out.append(_clean(row))
    return out[-400:]


def _prev_day(d: str) -> str:
    return (date.fromisoformat(d) - timedelta(days=1)).isoformat()


# --- Wochenumfänge ------------------------------------------------------------

def weekly_summary(weeks: int = 12, sport=None, db_file=None) -> dict:
    weeks = max(1, min(int(weeks or 12), 260))
    today = date.today()
    start = (today - timedelta(days=today.weekday()) - timedelta(weeks=weeks - 1)).isoformat()
    where, args = ["a.start_local >= ?"], [start]
    if sport:
        where.append("(sport_gruppe(a.type_key, s.sport) = ? OR a.type_key = ? OR s.sport = ?)")
        args += [sport.strip().lower()] * 3
    with connect(db_file) as c:
        rows = c.execute(
            f"SELECT {_LIST_COLS} FROM activities a LEFT JOIN fit_sessions s USING(activity_id) "
            f"WHERE {' AND '.join(where)} ORDER BY a.start_local", args).fetchall()
        notes = _notes_between(c, start, today.isoformat())
    explicit = bool(sport)
    week_map = {}
    for r in rows:
        js = _loads(r["a_data"]) or {}
        m = _merged(r, js)
        if m["group"] in sports.NO_TRAINING and not explicit:
            continue
        wk = _iso_week(r["start_local"])
        w = week_map.setdefault(wk, {"groups": {}})
        g = w["groups"].setdefault(m["group"], {"einheiten": 0, "km": 0.0, "s": 0.0, "last": 0.0,
                                                "hm": 0.0, "hr_s": 0.0, "hr_t": 0.0, "run_m": 0.0, "run_t": 0.0})
        dur = m["timer_s"] or 0
        g["einheiten"] += 1
        g["km"] += (m["distance_m"] or 0) / 1000
        g["s"] += dur
        g["last"] += m["load"] or 0
        g["hm"] += m["ascent"] or 0
        if m["avg_hr"] and dur:
            g["hr_s"] += m["avg_hr"] * dur
            g["hr_t"] += dur
        if m["distance_m"] and dur:
            g["run_m"] += m["distance_m"]
            g["run_t"] += dur
    out = []
    for wk in sorted(week_map):
        y, n = wk.split("-W")
        monday = date.fromisocalendar(int(y), int(n), 1)
        groups, total = [], {"einheiten": 0, "stunden": 0.0, "last": 0.0}
        for name, g in sorted(week_map[wk]["groups"].items(), key=lambda kv: -kv[1]["s"]):
            e = _clean({
                "sport_gruppe": name, "einheiten": g["einheiten"],
                "km": round(g["km"], 1) if g["km"] else None, "stunden": round(g["s"] / 3600, 2),
                "last": round(g["last"]) if g["last"] else None,
                "hoehenmeter": round(g["hm"]) if g["hm"] else None,
                "hf_avg": round(g["hr_s"] / g["hr_t"]) if g["hr_t"] else None,
                "pace_avg": pace(g["run_m"] / g["run_t"]) if name == "laufen" and g["run_t"] else None,
            })
            groups.append(e)
            total["einheiten"] += g["einheiten"]
            total["stunden"] += g["s"] / 3600
            total["last"] += g["last"]
        week_notes = [_note_text(nt) for nt in notes
                      if nt["day_from"] <= (monday + timedelta(days=6)).isoformat()
                      and nt["day_to"] >= monday.isoformat()]
        out.append(_clean({
            "woche": wk, "von": monday.isoformat(), "bis": (monday + timedelta(days=6)).isoformat(),
            "gesamt": {"einheiten": total["einheiten"], "stunden": round(total["stunden"], 2),
                       "last": round(total["last"])},
            "sportarten": groups, "notizen": week_notes,
        }))
    return {"wochen": out,
            "hinweis": "ISO-Wochen (Mo–So). Atemübungen o. Ä. zählen nur mit, wenn ausdrücklich gefiltert. "
                       "Nicht ausgewertete Einheiten mit Werten aus Garmin Connect."}


# --- Leistungsprofil (Schnappschüsse) -----------------------------------------

def _lactate_summary(data) -> dict:
    """Laktatschwelle lesbar machen. Garmin liefert das Tempo im latest-Wert in 0,1 m/s
    (0,408 entspricht 4,08 m/s = 4:05 min/km)."""
    sh = (data or {}).get("speed_and_heart_rate") or {}
    pw = (data or {}).get("power") or {}
    speed = sh.get("speed")
    ms = speed * 10 if speed else None
    return _clean({
        "schwelle_hf": sh.get("heartRate"),
        "schwelle_tempo_ms": _r(ms, 2),
        "schwelle_pace": pace(ms),
        "ermittelt_am": (sh.get("calendarDate") or "")[:10] or None,
        "ftp_watt": pw.get("functionalThresholdPower"),
        "watt_pro_kg": _r(pw.get("powerToWeight"), 2),
        "gewicht_kg": pw.get("weight"),
    })


def _history_compact(source: str, chunks: list) -> dict:
    """Verläufe auf das Wesentliche kürzen: Laktatschwelle nur an Änderungen (mit Pace),
    Wettkampfprognosen ein Wert pro Woche. Rohdaten gibt es mit kompakt=False."""
    if source == "lactate_threshold_history":
        out = {}
        for key, conv in (("heart_rate", lambda v: int(v)), ("speed", lambda v: pace(v * 10)),
                          ("power", lambda v: int(v))):
            last, points = None, []
            for ch in chunks:
                for e in (ch.get(key) or []) if isinstance(ch, dict) else []:
                    v = e.get("value")
                    if v is None:
                        continue
                    cv = conv(v)
                    if cv != last:
                        points.append({"ab": (e.get("from") or "")[:10], "wert": cv})
                        last = cv
            out[{"heart_rate": "schwelle_hf", "speed": "schwelle_pace", "power": "ftp_watt"}[key]] = points
        out["hinweis"] = "Nur Änderungen. Pace aus Garmins 0,1-m/s-Rohwert umgerechnet."
        return out
    if source == "race_predictions_history":
        weekly = {}
        for ch in chunks:
            for e in ch if isinstance(ch, list) else []:
                d = (e.get("calendarDate") or e.get("fromCalendarDate") or "")[:10]
                if not d:
                    continue
                y, w, _ = date.fromisoformat(d).isocalendar()
                weekly[f"{y}-W{w:02d}"] = {k: v for k, v in e.items() if k.startswith("time") or k == "calendarDate"}
        if weekly:
            return {"pro_woche": [{"woche": k, **v} for k, v in sorted(weekly.items())],
                    "hinweis": "Letzter Wert je Woche, Zeiten in s."}
    return {"stuecke": chunks}


def garmin_profile(source: str = None, day: str = None, kompakt: bool = True, db_file=None) -> dict:
    with connect(db_file) as c:
        if not _table_exists(c, "garmin_snapshots"):
            return {"hinweis": "Noch keine Schnappschüsse. Sie entstehen beim nächsten Sync."}
        if not source:
            rows = c.execute(
                "SELECT source, MIN(day) AS von, MAX(day) AS bis, COUNT(*) AS tage, "
                "SUM(data IS NOT NULL) AS mit_daten FROM garmin_snapshots GROUP BY source ORDER BY source").fetchall()
            return {"quellen": [dict(r) for r in rows],
                    "hinweis": "Mit source=<quelle> den Inhalt abrufen (neuester Stand oder day=YYYY-MM-DD). "
                               "Verläufe (*_history) liegen in Jahresstücken und kommen ohne day komplett."}
        if source.endswith("_history") and not day:
            rows = c.execute("SELECT day, fetched_at, data FROM garmin_snapshots WHERE source=? AND data IS NOT NULL "
                             "ORDER BY day", (source,)).fetchall()
            if not rows:
                raise ValueError(f"Kein Verlauf für {source}")
            if kompakt:
                return {"quelle": source, **_history_compact(source, [_loads(r["data"]) for r in rows])}
            return {"quelle": source, "stuecke": [{"ab": r["day"], "abgerufen": r["fetched_at"],
                                                   "daten": _loads(r["data"])} for r in rows]}
        if day:
            row = c.execute("SELECT day, fetched_at, data FROM garmin_snapshots WHERE source=? AND day=?",
                            (source, day[:10])).fetchone()
        else:
            row = c.execute("SELECT day, fetched_at, data FROM garmin_snapshots WHERE source=? AND data IS NOT NULL "
                            "ORDER BY day DESC LIMIT 1", (source,)).fetchone()
    if not row:
        raise ValueError(f"Kein Schnappschuss für {source}")
    out = {"quelle": source, "tag": row["day"], "abgerufen": row["fetched_at"]}
    data = _loads(row["data"])
    if source == "lactate_threshold":
        out["auswertung"] = _lactate_summary(data)
    out["daten"] = data
    return out


# --- Trainingsplan, Wettkämpfe, Berichte ---------------------------------------

RACE_STATUS = ("geplant", "abgesagt", "erledigt")
REPORT_KINDS = ("morgen", "training", "abend", "woche", "monat")
PERIOD_KINDS = ("woche", "monat")
WEEKDAYS = ("Montag", "Dienstag", "Mittwoch", "Donnerstag", "Freitag", "Samstag", "Sonntag")


def _now_utc() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _race_out(r) -> dict:
    d = dict(r)
    days = (date.fromisoformat(d["day"]) - date.today()).days
    return _clean({"id": d["id"], "datum": d["day"], "name": d["name"], "sport": d["sport"],
                   "distanz_km": d["distance_km"], "prioritaet": d["priority"], "status": d["status"],
                   "notiz": d["note"], "in_tagen": days, "in_wochen": _r(days / 7, 1)})


def get_plan(db_file=None) -> dict:
    today = date.today()
    with connect(db_file) as c:
        plan = c.execute("SELECT created_at, text FROM coach_plan ORDER BY id DESC LIMIT 1").fetchone() \
            if _table_exists(c, "coach_plan") else None
        races = c.execute("SELECT * FROM races ORDER BY day").fetchall() if _table_exists(c, "races") else []
        brief = _latest_briefing(c)
    upcoming = [_race_out(r) for r in races if r["day"] >= today.isoformat() and r["status"] == "geplant"]
    past_or_off = [_race_out(r) for r in races if not (r["day"] >= today.isoformat() and r["status"] == "geplant")]
    return {
        "heute": today.isoformat(),
        "wochentag": WEEKDAYS[today.weekday()],
        "plan": plan["text"] if plan else None,
        "plan_stand": plan["created_at"] if plan else None,
        "naechste_wettkaempfe": upcoming,
        "weitere_wettkaempfe": past_or_off,
        "briefing": brief["text"] if brief else None,
        "briefing_stand": brief["created_at"] if brief else None,
        "hinweis": None if plan else "Noch kein Plan hinterlegt (set_plan).",
    }


def _latest_briefing(c):
    if not _table_exists(c, "coach_briefing"):
        return None
    return c.execute("SELECT id, created_at, text, grund FROM coach_briefing ORDER BY id DESC LIMIT 1").fetchone()


def get_briefing(versions: int = 10, db_file=None) -> dict:
    """Aktuelles Coach-Briefing plus die letzten Änderungen (Stand, Grund, Länge)."""
    with connect(db_file) as c:
        cur = _latest_briefing(c)
        hist = c.execute("SELECT id, created_at, grund, length(text) AS zeichen FROM coach_briefing "
                         "ORDER BY id DESC LIMIT ?", (max(1, int(versions)),)).fetchall() \
            if _table_exists(c, "coach_briefing") else []
        n = c.execute("SELECT COUNT(*) FROM coach_briefing").fetchone()[0] \
            if _table_exists(c, "coach_briefing") else 0
    return {
        "text": cur["text"] if cur else None,
        "stand": cur["created_at"] if cur else None,
        "version": n,
        "aenderungen": [dict(h) for h in hist],
        "hinweis": None if cur else "Noch kein Briefing hinterlegt (set_briefing).",
    }


def set_briefing(text: str, grund: str = None, db_file=None) -> dict:
    t = (text or "").strip()
    if not t:
        raise ValueError("Briefing darf nicht leer sein")
    with connect_rw(db_file) as c:
        prev = _latest_briefing(c)
        if prev and prev["text"] == t[:30000]:
            return {"id": prev["id"], "unveraendert": True, "zeichen": len(t)}
        cur = c.execute("INSERT INTO coach_briefing(created_at, text, grund) VALUES(?,?,?)",
                        (_now_utc(), t[:30000], (grund or "").strip() or None))
        n = c.execute("SELECT COUNT(*) FROM coach_briefing").fetchone()[0]
    return {"id": cur.lastrowid, "version": n, "zeichen": len(t)}


def set_plan(text: str, db_file=None) -> dict:
    if not (text or "").strip():
        raise ValueError("Plan darf nicht leer sein")
    with connect_rw(db_file) as c:
        cur = c.execute("INSERT INTO coach_plan(created_at, text) VALUES(?,?)", (_now_utc(), text.strip()[:20000]))
        n = c.execute("SELECT COUNT(*) FROM coach_plan").fetchone()[0]
    return {"id": cur.lastrowid, "version": n, "zeichen": len(text.strip())}


def set_race(day: str, name: str, sport: str = None, distance_km: float = None, priority: str = None,
             status: str = "geplant", note: str = None, race_id: int = None, db_file=None) -> dict:
    d = date.fromisoformat(day[:10]).isoformat()
    status = (status or "geplant").strip().lower()
    if status not in RACE_STATUS:
        raise ValueError(f"Status muss einer von {', '.join(RACE_STATUS)} sein")
    if not (name or "").strip():
        raise ValueError("Name fehlt")
    prio = (priority or "").strip().upper() or None
    vals = (d, name.strip(), sport, distance_km, prio, status, note, _now_utc())
    with connect_rw(db_file) as c:
        if race_id:
            n = c.execute("UPDATE races SET day=?, name=?, sport=?, distance_km=?, priority=?, status=?, note=?, "
                          "updated_at=? WHERE id=?", vals + (int(race_id),)).rowcount
            if not n:
                raise ValueError(f"Wettkampf {race_id} nicht gefunden")
            rid = int(race_id)
        else:
            rid = c.execute("INSERT INTO races(day, name, sport, distance_km, priority, status, note, updated_at) "
                            "VALUES(?,?,?,?,?,?,?,?)", vals).lastrowid
        row = c.execute("SELECT * FROM races WHERE id=?", (rid,)).fetchone()
    return _race_out(row)


def delete_race(race_id: int, db_file=None) -> dict:
    with connect_rw(db_file) as c:
        n = c.execute("DELETE FROM races WHERE id=?", (int(race_id),)).rowcount
    if not n:
        raise ValueError(f"Wettkampf {race_id} nicht gefunden")
    return {"geloescht": int(race_id)}


def _period_default(kind: str, today: date = None) -> str:
    """Standard-Zeitraum: Woche = laufende ISO-Woche am Sonntag, sonst die letzte volle Woche;
    Monat = laufender Monat ab dem 28., sonst der Vormonat."""
    today = today or date.today()
    if kind == "woche":
        d = today if today.weekday() == 6 else today - timedelta(days=today.weekday() + 1)
        y, w, _ = d.isocalendar()
        return f"{y}-W{w:02d}"
    if today.day >= 28:
        return today.strftime("%Y-%m")
    return (today.replace(day=1) - timedelta(days=1)).strftime("%Y-%m")


def _period_range(kind: str, period: str = None) -> tuple:
    """(Periode, erster Tag, letzter Tag) für 'woche' ('2026-W44') oder 'monat' ('2026-10')."""
    kind = (kind or "").strip().lower()
    if kind not in PERIOD_KINDS:
        raise ValueError("Art muss 'woche' oder 'monat' sein")
    period = (period or _period_default(kind)).strip()
    try:
        if kind == "woche":
            y, w = period.upper().split("-W")
            start = date.fromisocalendar(int(y), int(w), 1)
            end = start + timedelta(days=6)
            period = f"{int(y)}-W{int(w):02d}"
        else:
            y, m = period.split("-")[:2]
            start = date(int(y), int(m), 1)
            end = (start.replace(day=28) + timedelta(days=4)).replace(day=1) - timedelta(days=1)
            period = f"{int(y)}-{int(m):02d}"
    except (ValueError, TypeError):
        raise ValueError("Zeitraum als '2026-W44' (Woche) bzw. '2026-10' (Monat) angeben")
    return period, start, end


def _same_period_last_year(kind: str, start: date, end: date):
    """(Periode, von, bis) derselben Kalenderwoche bzw. desselben Monats im Vorjahr, sonst None."""
    try:
        if kind == "woche":
            y, w, _ = start.isocalendar()
            s = date.fromisocalendar(y - 1, w, 1)
            return f"{y - 1}-W{w:02d}", s.isoformat(), (s + timedelta(days=6)).isoformat()
        s = start.replace(year=start.year - 1)
        e = (s.replace(day=28) + timedelta(days=4)).replace(day=1) - timedelta(days=1)
        return s.strftime("%Y-%m"), s.isoformat(), e.isoformat()
    except ValueError:  # KW 53 gibt es nicht in jedem Jahr
        return None


def _previous_period(kind: str, start: date) -> str:
    if kind == "woche":
        y, w, _ = (start - timedelta(days=7)).isocalendar()
        return f"{y}-W{w:02d}"
    return (start - timedelta(days=1)).strftime("%Y-%m")


def pending_reports(days: int = 2, db_file=None) -> dict:
    """Einheiten der letzten Tage ohne Trainingsbericht, dazu ob Morgen-/Abendbericht heute fehlt."""
    today = date.today()
    start = (today - timedelta(days=max(1, int(days)) - 1)).isoformat()
    with connect(db_file) as c:
        acts = c.execute(
            "SELECT a.activity_id, a.start_local, a.name, a.type_key, s.sport AS fit_sport, "
            "s.activity_id IS NOT NULL AS ausgewertet FROM activities a "
            "LEFT JOIN fit_sessions s USING(activity_id) "
            "LEFT JOIN coach_reports r ON r.activity_id = a.activity_id "
            "WHERE a.start_local >= ? AND r.id IS NULL ORDER BY a.start_local", (start,)).fetchall()
        done = {r[0] for r in c.execute("SELECT kind FROM coach_reports WHERE day=? AND activity_id IS NULL "
                                        "AND kind IN ('morgen', 'abend')", (today.isoformat(),))}
        periods = {}
        for kind in PERIOD_KINDS:
            per = _period_default(kind, today)
            periods[kind] = (per, c.execute("SELECT 1 FROM coach_reports WHERE kind=? AND period=?",
                                            (kind, per)).fetchone() is not None)
        last_sync = c.execute("SELECT started_at, finished_at, status, message FROM sync_log "
                              "ORDER BY id DESC LIMIT 1").fetchone()
        morning_diary = c.execute("SELECT beine, energie FROM diary WHERE day=? AND zeitpunkt='morgens'",
                                  (today.isoformat(),)).fetchall() if _table_exists(c, "diary") else []
        unrated = c.execute(
            "SELECT r.activity_id, r.day FROM coach_reports r LEFT JOIN activity_rating rt "
            "ON rt.activity_id = r.activity_id WHERE r.kind='training' AND r.activity_id IS NOT NULL "
            "AND r.day >= ? AND r.day >= ? AND rt.id IS NULL ORDER BY r.day",
            (start, RATING_SINCE)).fetchall() if _table_exists(c, "activity_rating") else []
    offen = []
    for a in acts:
        group = sports.group(a["type_key"], a["fit_sport"])
        if group == "kein_sport":
            continue
        offen.append({"activity_id": a["activity_id"], "start": a["start_local"], "name": a["name"],
                      "sport_gruppe": group, "ausgewertet": bool(a["ausgewertet"])})
    return {
        "heute": today.isoformat(),
        "einheiten_ohne_bericht": offen,
        "morgenbericht_fehlt": "morgen" not in done,
        "abendbericht_fehlt": "abend" not in done,
        "tagebuch_morgen": ("fehlt" if not morning_diary else
                            "unvollständig" if not any(r["beine"] is not None for r in morning_diary)
                            or not any(r["energie"] is not None for r in morning_diary) else "ok"),
        "wochenbericht": {"zeitraum": periods["woche"][0], "fehlt": not periods["woche"][1]},
        "monatsbericht": {"zeitraum": periods["monat"][0], "fehlt": not periods["monat"][1]},
        "trainingsberichte_ohne_bewertung": [dict(r) for r in unrated] or None,
        "letzter_sync": dict(last_sync) if last_sync else None,
        "hinweis": "Einheiten mit ausgewertet=false haben noch keine FIT-Auswertung; ggf. sync_now abwarten.",
    }


def save_report(kind: str, summary: str, activity_id: int = None, day: str = None, period: str = None,
                ersetzen: bool = False, bewertung: str = None, schluessel: bool = None,
                bewertung_grund: str = None, ausreisser: bool = None, prognose: str = None,
                prognose_treffer: str = None, db_file=None) -> dict:
    kind = (kind or "").strip().lower()
    if kind not in REPORT_KINDS:
        raise ValueError(f"Art muss eine von {', '.join(REPORT_KINDS)} sein")
    if kind == "training" and not activity_id:
        raise ValueError("Trainingsbericht braucht activity_id")
    d = date.fromisoformat((day or date.today().isoformat())[:10]).isoformat()
    per = None
    if kind in PERIOD_KINDS:
        per, _, _ = _period_range(kind, period)
        activity_id = None
    limit = 12000 if per else 4000
    text = (summary or "").strip()[:limit]
    if bewertung is not None:
        if kind != "training":
            raise ValueError("bewertung gibt es nur für Trainingsberichte")
        _rating_key(bewertung)  # vor dem Schreiben prüfen
        _treffer_key(prognose_treffer)
    with connect_rw(db_file) as c:
        out = _save_report_rows(c, kind, text, activity_id, d, per, ersetzen)
        if bewertung is not None:
            act = c.execute("SELECT start_local FROM activities WHERE activity_id=?",
                            (int(activity_id),)).fetchone()
            rday = ((act["start_local"] if act else None) or d)[:10]
            out["bewertung"] = _upsert_rating(
                c, activity_id, rday, bewertung, schluessel,
                (bewertung_grund or "").strip()[:500] or None, None, "coach", ausreisser, prognose,
                prognose_treffer)
    return out


def _save_report_rows(c, kind, text, activity_id, d, per, ersetzen) -> dict:
    if ersetzen:
        # Vorhandenen Bericht überschreiben (z. B. neu formatiert): Zeitraum, Einheit oder Tag
        if per:
            row = c.execute("SELECT id FROM coach_reports WHERE kind=? AND period=?", (kind, per)).fetchone()
        elif activity_id:
            row = c.execute("SELECT id FROM coach_reports WHERE activity_id=?", (int(activity_id),)).fetchone()
        else:
            row = c.execute("SELECT id FROM coach_reports WHERE kind=? AND day=? ORDER BY id DESC LIMIT 1",
                            (kind, d)).fetchone()
        if row:
            c.execute("UPDATE coach_reports SET summary=? WHERE id=?", (text, row["id"]))
            return _clean({"id": row["id"], "art": kind, "tag": d, "activity_id": activity_id,
                           "zeitraum": per, "ersetzt": True})
    if per and c.execute("SELECT 1 FROM coach_reports WHERE kind=? AND period=?", (kind, per)).fetchone():
        return {"hinweis": f"Für {per} gibt es schon einen {kind}-Bericht", "doppelt": True}
    if activity_id:
        row = c.execute("SELECT start_local FROM activities WHERE activity_id=?", (int(activity_id),)).fetchone()
        if not row:
            raise ValueError(f"Aktivität {activity_id} nicht gefunden")
        d = (row["start_local"] or d)[:10]
        if c.execute("SELECT 1 FROM coach_reports WHERE activity_id=?", (int(activity_id),)).fetchone():
            return {"hinweis": f"Für Aktivität {activity_id} gibt es schon einen Bericht", "doppelt": True}
    rid = c.execute("INSERT INTO coach_reports(kind, day, activity_id, created_at, summary, period) "
                    "VALUES(?,?,?,?,?,?)",
                    (kind, d, int(activity_id) if activity_id else None, _now_utc(),
                     text, per)).lastrowid
    return _clean({"id": rid, "art": kind, "tag": d, "activity_id": activity_id, "zeitraum": per})


def list_reports(days: int = 14, kind: str = None, db_file=None) -> list:
    start = (date.today() - timedelta(days=max(1, int(days)) - 1)).isoformat()
    sql = "SELECT * FROM coach_reports WHERE day >= ?"
    params = [start]
    if kind:
        sql += " AND kind = ?"
        params.append(kind.strip().lower())
    with connect(db_file) as c:
        if not _table_exists(c, "coach_reports"):
            return []
        rows = c.execute(sql + " ORDER BY day DESC, id DESC", params).fetchall()
    return [_clean({"id": r["id"], "art": r["kind"], "tag": r["day"], "activity_id": r["activity_id"],
                    "zeitraum": r["period"] if "period" in r.keys() else None,
                    "erstellt": r["created_at"], "zusammenfassung": r["summary"],
                    "feedback": r["feedback"] if "feedback" in r.keys() else None}) for r in rows]


def report_feedback(text: str, report_id: int = None, activity_id: int = None, kind: str = None,
                    day: str = None, db_file=None) -> dict:
    """Brunos Rückmeldung zu einem Bericht anhängen (was gefallen hat, was fehlt, was falsch war)."""
    text = (text or "").strip()
    if not text:
        raise ValueError("Text darf nicht leer sein")
    with connect_rw(db_file) as c:
        if report_id:
            row = c.execute("SELECT * FROM coach_reports WHERE id=?", (int(report_id),)).fetchone()
        elif activity_id:
            row = c.execute("SELECT * FROM coach_reports WHERE activity_id=?", (int(activity_id),)).fetchone()
        else:
            d = date.fromisoformat((day or date.today().isoformat())[:10]).isoformat()
            sql, args = "SELECT * FROM coach_reports WHERE day=?", [d]
            if kind:
                sql += " AND kind=?"
                args.append(kind.strip().lower())
            row = c.execute(sql + " ORDER BY id DESC LIMIT 1", args).fetchone()
        if not row:
            raise ValueError("Bericht nicht gefunden (report_id, activity_id oder kind/day angeben)")
        stamp = datetime.now().strftime("%d.%m. %H:%M")
        old = row["feedback"] if "feedback" in row.keys() else None
        fb = f"{old}\n[{stamp}] {text}" if old else f"[{stamp}] {text}"
        c.execute("UPDATE coach_reports SET feedback=? WHERE id=?", (fb[:8000], row["id"]))
    return {"id": row["id"], "art": row["kind"], "tag": row["day"], "activity_id": row["activity_id"],
            "feedback": fb}


# --- Bewertung je Einheit (Brunos 30/40/30-Regel) ------------------------------

RATING_LABELS = {
    "uebererfuellt": "⏫ genailt",
    "erfuellt": "✅ erfüllt",
    "gekuerzt": "◐ gescheit gekürzt",
    "verfehlt": "❌ verfehlt",
}
_RATING_ALIASES = {
    "⏫": "uebererfuellt", "übererfüllt": "uebererfuellt", "uebererfuellt": "uebererfuellt", "ueber": "uebererfuellt",
    "✅": "erfuellt", "erfüllt": "erfuellt", "erfuellt": "erfuellt",
    "◐": "gekuerzt", "gekürzt": "gekuerzt", "gekuerzt": "gekuerzt", "gescheit gekürzt": "gekuerzt",
    "abgebrochen": "gekuerzt", "teilweise": "gekuerzt",
    "❌": "verfehlt", "verfehlt": "verfehlt", "ausgefallen": "verfehlt",
}
# Brunos Zielverhältnis über einen Monat: übererfüllt / erfüllt / nicht geschafft (gekürzt + verfehlt)
RATING_TARGET = {"uebererfuellt": 30, "erfuellt": 40, "nicht_geschafft": 30}
# Ab hier gibt es Vorgaben (Morgenberichte), gegen die bewertet werden kann; ältere Einheiten bleiben leer.
RATING_SINCE = "2026-11-01"
# Abgleich der Preis-Prognose aus dem Morgen-/Abendbericht mit dem, was wirklich kam
PROGNOSE_TREFFER = {"getroffen": "🎯 getroffen", "unterschaetzt": "⬆️ Bruno unterschätzt",
                    "ueberschaetzt": "⬇️ Bruno überschätzt"}
_TREFFER_ALIASES = {"getroffen": "getroffen", "passt": "getroffen", "unterschaetzt": "unterschaetzt",
                    "unterschätzt": "unterschaetzt", "ueberschaetzt": "ueberschaetzt", "überschätzt": "ueberschaetzt"}


def _treffer_key(v):
    if v is None:
        return None
    k = _TREFFER_ALIASES.get(str(v).strip().lower())
    if not k:
        raise ValueError("prognose_treffer muss getroffen, unterschaetzt (Bruno konnte mehr) oder "
                         "ueberschaetzt (es hat mehr gekostet) sein")
    return k


def _rating_key(v) -> str:
    key = _RATING_ALIASES.get(str(v or "").strip().lower()) or _RATING_ALIASES.get(str(v or "").strip())
    if not key:
        raise ValueError("bewertung muss eine von uebererfuellt (⏫), erfuellt (✅), gekuerzt (◐), "
                         "verfehlt (❌) sein")
    return key


def _rating_out(r) -> dict | None:
    if not r:
        return None
    keys = r.keys()
    return _clean({"bewertung": RATING_LABELS.get(r["bewertung"], r["bewertung"]),
                   "schluessel": bool(r["schluessel"]), "grund": r["grund"], "quelle": r["quelle"],
                   "ausreisser": True if "ausreisser" in keys and r["ausreisser"] else None,
                   "prognose": r["prognose"] if "prognose" in keys else None,
                   "prognose_treffer": PROGNOSE_TREFFER.get(r["prognose_treffer"]) if "prognose_treffer" in keys
                   and r["prognose_treffer"] else None})


def _upsert_rating(c, activity_id, day: str, bewertung: str | None, schluessel=None, grund=None,
                   einheit=None, quelle: str = "coach", ausreisser=None, prognose=None,
                   prognose_treffer=None) -> dict:
    now = _now_utc()
    if activity_id:
        row = c.execute("SELECT * FROM activity_rating WHERE activity_id=?", (int(activity_id),)).fetchone()
    else:
        row = c.execute("SELECT * FROM activity_rating WHERE activity_id IS NULL AND day=? AND einheit=?",
                        (day, einheit)).fetchone()
    if bewertung is None and not row:
        raise ValueError("Für eine neue Bewertung braucht es bewertung")
    key = _rating_key(bewertung) if bewertung is not None else row["bewertung"]
    tk = _treffer_key(prognose_treffer)
    prognose = (prognose or "").strip()[:300] or None
    sk = (1 if schluessel else 0) if schluessel is not None else (row["schluessel"] if row else 1)
    ar = (1 if ausreisser else 0) if ausreisser is not None else (row["ausreisser"] if row else 0)
    if row:
        c.execute("UPDATE activity_rating SET bewertung=?, schluessel=?, grund=COALESCE(?, grund), "
                  "einheit=COALESCE(?, einheit), quelle=?, ausreisser=?, prognose=COALESCE(?, prognose), "
                  "prognose_treffer=COALESCE(?, prognose_treffer), updated_at=? WHERE id=?",
                  (key, sk, grund, einheit, quelle, ar, prognose, tk, now, row["id"]))
        rid = row["id"]
    else:
        rid = c.execute("INSERT INTO activity_rating(activity_id, day, einheit, bewertung, schluessel, grund, "
                        "quelle, ausreisser, prognose, prognose_treffer, created_at, updated_at) "
                        "VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                        (int(activity_id) if activity_id else None, day, einheit, key, sk, grund, quelle,
                         ar, prognose, tk, now, now)).lastrowid
    out = _rating_out(c.execute("SELECT * FROM activity_rating WHERE id=?", (rid,)).fetchone())
    return _clean({"id": rid, "activity_id": activity_id, "tag": day, "einheit": einheit, **out})


def set_rating(bewertung: str = None, activity_id: int = None, day: str = None, einheit: str = None,
               schluessel: bool = None, grund: str = None, quelle: str = "coach", loeschen: bool = False,
               ausreisser: bool = None, prognose: str = None, prognose_treffer: str = None,
               db_file=None) -> dict:
    """Bewertung einer Einheit setzen, korrigieren oder löschen. Ohne activity_id: ausgefallene
    Schlüsseleinheit an day mit Namen einheit."""
    quelle = (quelle or "coach").strip().lower()
    if quelle not in ("coach", "bruno", "nachtrag"):
        raise ValueError("quelle muss coach, bruno oder nachtrag sein")
    with connect_rw(db_file) as c:
        if activity_id:
            a = c.execute("SELECT start_local FROM activities WHERE activity_id=?", (int(activity_id),)).fetchone()
            if not a:
                raise ValueError(f"Aktivität {activity_id} nicht gefunden")
            d = (a["start_local"] or "")[:10]
        else:
            if not day or not einheit:
                raise ValueError("Ohne activity_id braucht es day und einheit (ausgefallene Einheit)")
            d = date.fromisoformat(day[:10]).isoformat()
        if loeschen:
            if activity_id:
                n = c.execute("DELETE FROM activity_rating WHERE activity_id=?", (int(activity_id),)).rowcount
            else:
                n = c.execute("DELETE FROM activity_rating WHERE activity_id IS NULL AND day=? AND einheit=?",
                              (d, einheit)).rowcount
            return {"geloescht": bool(n), "activity_id": activity_id, "tag": d, "einheit": einheit}
        return _upsert_rating(c, activity_id, d, bewertung, schluessel, (grund or "").strip()[:500] or None,
                              (einheit or "").strip()[:80] or None, quelle, ausreisser, prognose,
                              prognose_treffer)


def rating_quote(start: str, end: str, db_file=None, c=None) -> dict | None:
    """Erfüllungsquote der Schlüsseleinheiten im Zeitraum gegen Brunos Ziel 30/40/30."""
    def run(conn):
        if not _table_exists(conn, "activity_rating"):
            return None
        rows = conn.execute("SELECT r.*, a.name FROM activity_rating r LEFT JOIN activities a USING(activity_id) "
                            "WHERE r.day BETWEEN ? AND ? ORDER BY r.day, r.id", (start, end)).fetchall()
        if not rows:
            return None
        key = [r for r in rows if r["schluessel"]]
        n = len(key)
        cnt = {k: sum(1 for r in key if r["bewertung"] == k) for k in RATING_LABELS}
        ng = cnt["gekuerzt"] + cnt["verfehlt"]
        pct = (lambda x: round(100 * x / n) if n else None)
        warn = None
        if n >= 8:
            if ng * 3 > n:
                warn = "Mehr als ein Drittel nicht geschafft – Plan oder Erholung prüfen"
            elif ng * 10 < n:
                warn = "Fast nichts gescheitert – Plan vermutlich zu leicht, steigern"
        return _clean({
            "von": start, "bis": end, "schluesseleinheiten": n,
            "anzahl": {RATING_LABELS[k]: v for k, v in cnt.items()},
            "prozent": {"uebererfuellt": pct(cnt["uebererfuellt"]), "erfuellt": pct(cnt["erfuellt"]),
                        "nicht_geschafft": pct(ng)},
            "ziel_prozent": RATING_TARGET,
            "hinweis": warn,
            "ausreisser": [_clean({"tag": r["day"], "einheit": r["einheit"] or r["name"], "grund": r["grund"]})
                           for r in rows if "ausreisser" in r.keys() and r["ausreisser"]] or None,
            "prognose_abgleich": ({PROGNOSE_TREFFER[k]: sum(1 for r in rows if r["prognose_treffer"] == k)
                                   for k in PROGNOSE_TREFFER}
                                  if any("prognose_treffer" in r.keys() and r["prognose_treffer"] for r in rows)
                                  else None),
            "einheiten": [_clean({"tag": r["day"], "activity_id": r["activity_id"],
                                  "einheit": r["einheit"] or r["name"],
                                  "bewertung": RATING_LABELS.get(r["bewertung"], r["bewertung"]),
                                  "schluessel": bool(r["schluessel"]), "grund": r["grund"],
                                  "ausreisser": True if "ausreisser" in r.keys() and r["ausreisser"] else None,
                                  "prognose_treffer": PROGNOSE_TREFFER.get(r["prognose_treffer"])
                                  if "prognose_treffer" in r.keys() and r["prognose_treffer"] else None})
                           for r in rows],
        })
    if c is not None:
        return run(c)
    with connect(db_file) as conn:
        return run(conn)


# --- Wochen- und Monatsrückblick ----------------------------------------------

def _mean(vals, n=1):
    v = [x for x in vals if isinstance(x, (int, float))]
    return round(sum(v) / len(v), n) if v else None


def _volume(acts: list) -> dict:
    groups, total = {}, {"einheiten": 0, "stunden": 0.0, "last": 0.0}
    for a in acts:
        if a.get("sport_gruppe") in sports.NO_TRAINING:
            continue
        g = groups.setdefault(a["sport_gruppe"], {"einheiten": 0, "km": 0.0, "stunden": 0.0, "last": 0.0,
                                                  "hoehenmeter": 0.0})
        g["einheiten"] += 1
        g["km"] += a.get("km") or 0
        g["stunden"] += (a.get("minuten") or 0) / 60
        g["last"] += a.get("last") or 0
        g["hoehenmeter"] += a.get("hoehenmeter") or 0
        total["einheiten"] += 1
        total["stunden"] += (a.get("minuten") or 0) / 60
        total["last"] += a.get("last") or 0
    out = {name: _clean({"einheiten": g["einheiten"], "km": round(g["km"], 1) or None,
                         "stunden": round(g["stunden"], 1), "last": round(g["last"]) or None,
                         "hoehenmeter": round(g["hoehenmeter"]) or None})
           for name, g in sorted(groups.items(), key=lambda kv: -kv[1]["stunden"])}
    return {"gesamt": {"einheiten": total["einheiten"], "stunden": round(total["stunden"], 1),
                       "last": round(total["last"])}, "sportarten": out}


def _vertical(acts: list) -> dict | None:
    """Höhenmeter über alle Einheiten, die bergauf gehen: Laufen, Gehen und Treppe."""
    hm = {g: 0.0 for g in ("laufen", "gehen", "treppe")}
    run_km = 0.0
    for a in acts:
        g = a.get("sport_gruppe")
        if g in hm:
            hm[g] += a.get("hoehenmeter") or 0
        if g == "laufen":
            run_km += a.get("km") or 0
    total = sum(hm.values())
    if not total:
        return None
    return _clean({
        "hoehenmeter_gesamt": round(total),
        "laufen": round(hm["laufen"]) or None, "gehen": round(hm["gehen"]) or None,
        "treppe": round(hm["treppe"]) or None,
        "lauf_hm_pro_km": round(hm["laufen"] / run_km, 1) if run_km else None,
        "hinweis": "Treppe = Stockwerke × 3,048 m (Garmin-Schätzung); Laufband ohne Höhenmeter.",
    })


def _recovery(days: list) -> dict:
    sleep = [d.get("schlaf_h") for d in days if d.get("schlaf_h")]
    last = days[-1] if days else {}
    return _clean({
        "bereitschaft_morgens_avg": _mean([d.get("bereitschaft") for d in days], 0),
        "bereitschaft_morgens_min": min([d["bereitschaft"] for d in days if d.get("bereitschaft") is not None],
                                        default=None),
        "tage_bereitschaft_unter_25": sum(1 for d in days if (d.get("bereitschaft") or 100) < 25) or None,
        "hrv_nacht_avg": _mean([d.get("hrv_nacht") for d in days], 0),
        "hrv_basis": (f"{last.get('hrv_basis_von')}-{last.get('hrv_basis_bis')}"
                      if last.get("hrv_basis_von") else None),
        "tage_hrv_unter_basis": sum(1 for d in days if d.get("hrv_nacht") and d.get("hrv_basis_von")
                                    and d["hrv_nacht"] < d["hrv_basis_von"]) or None,
        "ruhepuls_avg": _mean([d.get("ruhepuls") for d in days], 1),
        "ruhepuls_max": max([d["ruhepuls"] for d in days if d.get("ruhepuls")], default=None),
        "schlaf_h_avg": _mean(sleep, 2),
        "naechte_unter_7h": sum(1 for x in sleep if x < 7) or None,
        "schlafwert_avg": _mean([d.get("schlafwert") for d in days], 0),
        "body_battery_aufwachen_avg": _mean([d.get("body_battery_aufwachen") for d in days], 0),
        "akute_last_ende": last.get("akute_last"), "chronische_last_ende": last.get("chronische_last"),
        "trainingsstatus_ende": last.get("status"),
        "vo2max_anfang": next((d["vo2max"] for d in days if d.get("vo2max")), None),
        "vo2max_ende": next((d["vo2max"] for d in reversed(days) if d.get("vo2max")), None),
        "gewicht_kg_avg": _mean([d.get("gewicht_kg") for d in days], 2),
        "gewicht_kg_anfang": next((d["gewicht_kg"] for d in days if d.get("gewicht_kg")), None),
        "gewicht_kg_ende": next((d["gewicht_kg"] for d in reversed(days) if d.get("gewicht_kg")), None),
    })


def _weight_compare(days: list, prev_days: list) -> dict:
    """Gewicht im Zeitraum gegen die Vorperiode: Mittel der Tageswerte (niedrigster Wert des Tages)."""
    cur = [d["gewicht_kg"] for d in days if d.get("gewicht_kg")]
    prev = [d["gewicht_kg"] for d in prev_days if d.get("gewicht_kg")]
    m, pm = _mean(cur, 2), _mean(prev, 2)
    return _clean({
        "mittel_kg": m, "mittel_vorperiode_kg": pm,
        "differenz_kg": round(m - pm, 2) if m is not None and pm is not None else None,
        "min_kg": min(cur, default=None), "max_kg": max(cur, default=None),
        "tage_mit_wiegung": len(cur) or None, "tage_mit_wiegung_vorperiode": len(prev) or None,
        "hinweis": "Tageswert = niedrigster Wert des Tages. Einzelwerte schwanken um ±1–2 kg (Wasser, Essen); "
                   "Trends nur über Mittel bewerten.",
    }) if cur else {}


def review_data(kind: str = "woche", period: str = None, db_file=None) -> dict:
    """Alles für einen Wochen- oder Monatsrückblick in einem Abruf."""
    kind = (kind or "woche").strip().lower()
    per, start, end = _period_range(kind, period)
    prev, pstart, pend = _period_range(kind, _previous_period(kind, start))
    s, e, ps, pe = start.isoformat(), end.isoformat(), pstart.isoformat(), pend.isoformat()
    acts = list_activities(s, e, limit=500, db_file=db_file)
    prev_acts = list_activities(ps, pe, limit=500, db_file=db_file)
    days = daily_metrics(s, e, db_file=db_file)
    prev_days = daily_metrics(ps, pe, db_file=db_file)
    with connect(db_file) as c:
        diary = [_diary_out(d, original=False) for d in _diary_between(c, s, e)]
        notes = _notes_between(c, s, e)
        reps = c.execute("SELECT * FROM coach_reports WHERE day BETWEEN ? AND ? ORDER BY day, id",
                         (s, e)).fetchall() if _table_exists(c, "coach_reports") else []
        last_same = c.execute("SELECT * FROM coach_reports WHERE kind=? AND period < ? ORDER BY period DESC LIMIT 1",
                              (kind, per)).fetchone() if _table_exists(c, "coach_reports") else None
        plan = c.execute("SELECT created_at, text FROM coach_plan ORDER BY id DESC LIMIT 1").fetchone() \
            if _table_exists(c, "coach_plan") else None
        races = c.execute("SELECT * FROM races WHERE day >= ? ORDER BY day", (s,)).fetchall() \
            if _table_exists(c, "races") else []
        extra_period = qx.period_block(c, s, e)
    acts = sorted(acts, key=lambda a: a.get("start") or "")
    runs = [a for a in acts if a.get("sport_gruppe") == "laufen"]
    quote = rating_quote(s, e, db_file=db_file)
    quote4 = rating_quote((end - timedelta(days=27)).isoformat(), e, db_file=db_file)
    if quote4:
        quote4 = {k: v for k, v in quote4.items() if k != "einheiten"}
    key_sessions = []
    for a in acts:
        lang = (a.get("km") or 0) >= 25 or (a.get("minuten") or 0) >= 150
        hart = (a.get("te_aerob") or 0) >= 3.5 or (a.get("te_anaerob") or 0) >= 2.0 or (a.get("last") or 0) >= 200
        if lang or hart:
            key_sessions.append(_clean({
                "activity_id": a["activity_id"], "start": a.get("start"), "name": a.get("name"),
                "sport_gruppe": a.get("sport_gruppe"), "art": "lang" if lang else "hart",
                "km": a.get("km"), "minuten": a.get("minuten"), "pace": a.get("pace"), "hf_avg": a.get("hf_avg"),
                "hoehenmeter": a.get("hoehenmeter"), "last": a.get("last"), "te_aerob": a.get("te_aerob"),
                "te_anaerob": a.get("te_anaerob"), "rpe": a.get("rpe"), "gefuehl": a.get("gefuehl"),
                "drift_pct": a.get("drift_pct"), "zieltempo_treffer_pct": a.get("zieltempo_treffer_pct"),
                "wetter": a.get("wetter"), "bewertung": a.get("bewertung"),
            }))
    per_day = []
    acts_by_day = {}
    for a in acts:
        acts_by_day.setdefault((a.get("start") or "")[:10], []).append(a)
    for d in days:
        da = acts_by_day.get(d["tag"], [])
        per_day.append(_clean({
            "tag": d["tag"], "wochentag": WEEKDAYS[date.fromisoformat(d["tag"]).weekday()],
            "einheiten": [f"{a.get('name')} ({a.get('sport_gruppe')}, {a.get('minuten')} min"
                          + (f", {a['km']} km" if a.get("km") else "") + ")" for a in da] or None,
            "last": round(sum(a.get("last") or 0 for a in da)) or None,
            "bereitschaft": d.get("bereitschaft"), "bereitschaft_abend": d.get("bereitschaft_abend"),
            "hrv": d.get("hrv_nacht"), "ruhepuls": d.get("ruhepuls"), "schlaf_h": d.get("schlaf_h"),
            "gewicht_kg": d.get("gewicht_kg"),
            "tagebuch": d.get("tagebuch"), "notizen": d.get("notizen"),
        }))
    reports = [_clean({"art": r["kind"], "tag": r["day"], "activity_id": r["activity_id"],
                       "zusammenfassung": r["summary"]}) for r in reps
               if kind == "woche" or r["kind"] in ("woche", "training")]
    ly = _same_period_last_year(kind, start, end)
    ly_acts = list_activities(ly[1], ly[2], limit=500, db_file=db_file) if ly else []
    ly_days = daily_metrics(ly[1], ly[2], db_file=db_file) if ly else []
    out = {
        "zeitraum": {"art": kind, "periode": per, "von": s, "bis": e,
                     "tage_mit_daten": len(days), "vorperiode": prev,
                     "vorjahr": ly[0] if ly else None},
        "umfang": _volume(acts),
        "umfang_vorperiode": _volume(prev_acts),
        "laufen": _clean({
            "km": round(sum(a.get("km") or 0 for a in runs), 1), "laeufe": len(runs),
            "laengster_km": max([a.get("km") or 0 for a in runs], default=None),
            "hoehenmeter": round(sum(a.get("hoehenmeter") or 0 for a in runs)) or None,
        }),
        "vertikal": _vertical(acts),
        "schluesseleinheiten": key_sessions,
        "erfuellung": quote,
        "erfuellung_4_wochen": quote4 if kind == "woche" else None,
        "erholung": _recovery(days),
        "erholung_vorperiode": _recovery(prev_days),
        "vorjahr": _clean({
            "periode": ly[0], "umfang": _volume(ly_acts),
            "laufen_km": round(sum(a.get("km") or 0 for a in ly_acts if a.get("sport_gruppe") == "laufen"), 1),
            "erholung": _recovery(ly_days),
        }) if ly and (ly_acts or ly_days) else None,
        "gewicht": _weight_compare(days, prev_days) or None,
        "zusatz": extra_period or None,
        "tagebuch": diary,
        "notizen": [_note_text(n) for n in notes],
        "berichte_im_zeitraum": reports,
        "letzter_rueckblick": _clean({"zeitraum": last_same["period"], "zusammenfassung": last_same["summary"]})
        if last_same else None,
        "plan": plan["text"] if plan else None,
        "wettkaempfe": [_race_out(r) for r in races if r["status"] == "geplant"],
    }
    if kind == "woche":
        out["tage"] = per_day
    else:
        weeks = {}
        for d in per_day:
            wk = _iso_week(d["tag"])
            weeks.setdefault(wk, []).append(d)
        out["wochen"] = [{
            "woche": wk, "last": round(sum(d.get("last") or 0 for d in ds)),
            "laufen_km": round(sum(a.get("km") or 0 for a in runs if _iso_week(a["start"]) == wk), 1),
            "bereitschaft_avg": _mean([d.get("bereitschaft") for d in ds], 0),
            "hrv_avg": _mean([d.get("hrv") for d in ds], 0),
            "schlaf_h_avg": _mean([d.get("schlaf_h") for d in ds], 2),
            "gewicht_kg_avg": _mean([d.get("gewicht_kg") for d in ds], 2),
        } for wk, ds in sorted(weeks.items())]
    return out


# --- Zusatzdaten (0.15) ---------------------------------------------------------

def tagesverlauf(day=None, days: int = 1, db_file=None) -> dict:
    with connect(db_file) as c:
        return qx.tagesverlauf(c, day, days)


def schwellen_verlauf(wochen: int = 26, db_file=None) -> dict:
    with connect(db_file) as c:
        return qx.schwellen_verlauf(c, wochen)


# --- Freie Abfrage ------------------------------------------------------------

def schema(db_file=None) -> dict:
    with connect(db_file) as c:
        tables = [r[0] for r in c.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name")]
        out = {t: [f"{col[1]} {col[2]}".strip() for col in c.execute(f"PRAGMA table_info({t})")] for t in tables}
    out["_funktionen"] = ["sport_gruppe(type_key [, fit_sport]) -> laufen | rad | schwimmen | kraft_hiit | "
                          "treppe | gehen | kein_sport | sonstiges",
                          "treppen_hm(activities.data [, fit_sessions.ascent_m]) -> Höhenmeter einer "
                          "Treppen-Einheit (Stockwerke × 3,048 m), sonst NULL"]
    return out


def run_sql(sql: str, db_file=None) -> dict:
    stripped = sql.strip().rstrip(";").strip()
    head = stripped.split(None, 1)[0].lower() if stripped else ""
    if head not in ("select", "with"):
        raise ValueError("Nur SELECT- oder WITH-Abfragen sind erlaubt")
    if ";" in stripped:
        raise ValueError("Bitte nur eine Abfrage ohne ';'")
    with connect(db_file) as c:
        cur = c.execute(stripped)
        cols = [d[0] for d in cur.description]
        rows = cur.fetchmany(MAX_ROWS + 1)
    truncated = len(rows) > MAX_ROWS
    return {"spalten": cols, "zeilen": [list(r) for r in rows[:MAX_ROWS]],
            "anzahl": min(len(rows), MAX_ROWS), "abgeschnitten": truncated}

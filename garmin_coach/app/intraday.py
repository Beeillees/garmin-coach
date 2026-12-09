"""Tagesverlauf von Puls und Stress auswerten (Rohkurven aus intraday_raw).

Ergebnis je Tag in intraday_day.data (JSON):
  stunden          [[stunde, hf_avg, hf_min, hf_max, stress_avg, stress_max, body_battery], ...]
                   lokale Stunde 0–23; Stress nur gemessene Werte (Garmin meldet -1/-2 bei Bewegung)
  wach             hf_min, hf_avg, stress_avg, stress_hoch_min (Stress >= 51), stress_ruhe_min (<= 25)
                   über die Wachzeit ohne Training (je 10 min Puffer um jede Einheit)
  schlaf           hf_min, hf_avg in der Nacht, die an diesem Morgen endet
  abend            hf_avg, stress_avg in den 2 h vor dem Einschlafen am Abend dieses Tages
  erholung         je Einheit: HF 30/60/120 min nach dem Ende (Mittel ±5 min), Stress-Mittel
                   30–120 min danach, dazu die Wach-Ruhe-HF des Tages zum Vergleich
  body_battery     hoch, tief (aus der Stress-Kurve, falls Garmin sie mitliefert)

Garmin zeichnet den Puls alle 2 min und den Stress alle 3 min auf. Werte sind Kontext für den Coach
(was war an dem Tag los?), keine Trainingsvorgabe.
"""

import json
import logging
from datetime import date, datetime, timedelta, timezone
from statistics import mean

from db import Store, now_iso

log = logging.getLogger("garmin_coach.intraday")

VERSION = 1
BUFFER_MS = 10 * 60 * 1000
EVENING_MS = 2 * 3600 * 1000
STRESS_HIGH = 51
STRESS_REST = 25


def _loads(v):
    try:
        return json.loads(v) if v else None
    except ValueError:
        return None


def _r(v, n=0):
    if v is None:
        return None
    return int(round(v)) if n == 0 else round(v, n)


def _avg(vals):
    vals = [v for v in vals if v is not None]
    return mean(vals) if vals else None


def _local_hour(ms: int) -> int:
    return datetime.fromtimestamp(ms / 1000).hour


def _gmt_ms(s):
    """'2026-12-08 05:48:12' bzw. ISO (GMT) -> ms."""
    if not s:
        return None
    try:
        return int(datetime.fromisoformat(str(s).replace(" ", "T")[:19]).replace(tzinfo=timezone.utc).timestamp() * 1000)
    except ValueError:
        return None


def _hr_series(data) -> list:
    return [(int(t), int(v)) for t, v in (data or {}).get("heartRateValues") or []
            if t is not None and v is not None and v > 0]


def _stress_series(data) -> list:
    return [(int(t), int(v)) for t, v in (data or {}).get("stressValuesArray") or []
            if t is not None and v is not None and v >= 0]


def _bb_series(data) -> list:
    """bodyBatteryValuesArray: [ts, status, level, version] (Format je nach Version)."""
    out = []
    for e in (data or {}).get("bodyBatteryValuesArray") or []:
        if isinstance(e, list) and len(e) >= 3 and e[0] is not None and isinstance(e[2], (int, float)):
            out.append((int(e[0]), int(e[2])))
    return out


def _sleep_window(sleep) -> tuple | None:
    dto = (sleep or {}).get("dailySleepDTO") or {}
    s, e = dto.get("sleepStartTimestampGMT"), dto.get("sleepEndTimestampGMT")
    return (int(s), int(e)) if isinstance(s, (int, float)) and isinstance(e, (int, float)) and e > s else None


def _in(t, windows) -> bool:
    return any(a <= t <= b for a, b in windows)


def _window_avg(series, t0, t1):
    return _avg([v for t, v in series if t0 <= t <= t1])


def analyse(day: str, hr_raw, stress_raw, sleep_today, sleep_next, activities: list) -> dict:
    """activities: [(activity_id, start_ms, end_ms, name)] dieses Tages (GMT-ms)."""
    hr, stress = _hr_series(hr_raw), _stress_series(stress_raw)
    bb = _bb_series(stress_raw)
    night = _sleep_window(sleep_today)          # Nacht, die heute früh endet
    evening = _sleep_window(sleep_next)         # Nacht, die heute Abend beginnt
    sleeps = [w for w in (night, evening) if w]
    acts = [(a, s - BUFFER_MS, e + BUFFER_MS) for a, s, e, _ in activities if s and e]
    busy = [(s, e) for _, s, e in acts]

    hours = []
    for h in range(24):
        hv = [v for t, v in hr if _local_hour(t) == h]
        sv = [v for t, v in stress if _local_hour(t) == h]
        bv = [v for t, v in bb if _local_hour(t) == h]
        if hv or sv or bv:
            hours.append([h, _r(_avg(hv)), min(hv) if hv else None, max(hv) if hv else None,
                          _r(_avg(sv)), max(sv) if sv else None, bv[-1] if bv else None])

    awake_hr = [v for t, v in hr if not _in(t, sleeps) and not _in(t, busy)]
    awake_st = [v for t, v in stress if not _in(t, sleeps) and not _in(t, busy)]
    out = {
        "stunden": hours,
        "wach": {
            "hf_min": min(awake_hr) if awake_hr else None,
            "hf_avg": _r(_avg(awake_hr)),
            "stress_avg": _r(_avg(awake_st)),
            "stress_hoch_min": sum(3 for v in awake_st if v >= STRESS_HIGH) if awake_st else None,
            "stress_ruhe_min": sum(3 for v in awake_st if v <= STRESS_REST) if awake_st else None,
        },
    }
    if night:
        sh = [v for t, v in hr if night[0] <= t <= night[1]]
        out["schlaf"] = {"hf_min": min(sh) if sh else None, "hf_avg": _r(_avg(sh), 1)}
    if evening:
        t1 = evening[0]
        out["abend"] = {"hf_avg": _r(_window_avg(hr, t1 - EVENING_MS, t1)),
                        "stress_avg": _r(_window_avg(stress, t1 - EVENING_MS, t1)),
                        "einschlafen": datetime.fromtimestamp(t1 / 1000).strftime("%H:%M")}
    rec = []
    for aid, s, e, name in activities:
        if not e:
            continue
        m = 60 * 1000
        rec.append({
            "activity_id": aid, "name": name,
            "ende": datetime.fromtimestamp(e / 1000).strftime("%H:%M"),
            "hf_30": _r(_window_avg(hr, e + 25 * m, e + 35 * m)),
            "hf_60": _r(_window_avg(hr, e + 55 * m, e + 65 * m)),
            "hf_120": _r(_window_avg(hr, e + 115 * m, e + 125 * m)),
            "stress_30_120": _r(_window_avg(stress, e + 30 * m, e + 120 * m)),
        })
    if rec:
        out["erholung"] = rec
    if bb:
        vals = [v for _, v in bb]
        out["body_battery"] = {"hoch": max(vals), "tief": min(vals)}
    return out


def _activities(store: Store, day: str) -> list:
    rows = store.conn.execute(
        "SELECT activity_id, name, duration_s, json_extract(data, '$.startTimeGMT'), "
        "json_extract(data, '$.elapsedDuration') FROM activities WHERE substr(start_local, 1, 10) = ? "
        "ORDER BY start_local", (day,)).fetchall()
    out = []
    for aid, name, dur, start_gmt, elapsed in rows:
        s = _gmt_ms(start_gmt)
        d = elapsed or dur
        out.append((aid, s, s + int(d * 1000) if s and d else None, name))
    return out


def _raw(store: Store, table: str, day: str, source: str):
    row = store.conn.execute(f"SELECT data FROM {table} WHERE day=? AND source=?", (day, source)).fetchone()
    return _loads(row[0]) if row else None


def rebuild_day(store: Store, day: str) -> bool:
    hr, st = _raw(store, "intraday_raw", day, "hr"), _raw(store, "intraday_raw", day, "stress")
    if not hr and not st:
        return False
    nxt = (date.fromisoformat(day) + timedelta(days=1)).isoformat()
    data = analyse(day, hr, st, _raw(store, "daily_raw", day, "sleep"), _raw(store, "daily_raw", nxt, "sleep"),
                   _activities(store, day))
    store.conn.execute("INSERT OR REPLACE INTO intraday_day(day, version, updated_at, data) VALUES(?,?,?,?)",
                       (day, VERSION, now_iso(), json.dumps(data, ensure_ascii=False)))
    return True


def rebuild(store: Store, days=None) -> int:
    """Tage neu auswerten: die übergebenen (plus Vortag, wegen der Abend-Nacht), alle mit alter Version
    und die letzten 3 Tage."""
    todo = set(days or [])
    for d in list(todo):
        todo.add((date.fromisoformat(d) - timedelta(days=1)).isoformat())
    todo |= {r[0] for r in store.conn.execute(
        "SELECT DISTINCT r.day FROM intraday_raw r LEFT JOIN intraday_day d USING(day) "
        "WHERE r.data IS NOT NULL AND (d.day IS NULL OR d.version < ?)", (VERSION,))}
    today = date.today()
    todo |= {(today - timedelta(days=i)).isoformat() for i in range(3)}
    n = sum(rebuild_day(store, d) for d in sorted(todo))
    store.conn.commit()
    if n:
        log.info("Tagesverlauf ausgewertet: %d Tage", n)
    return n

"""Abfragen für die Zusatzdaten ab 0.15: Health Status, Tagesverlauf, Stamina, Leistungszustand,
DFA-α1/VT1 und FTP Laufen. Wird von queries.py, ha_state.py und dem MCP-Server genutzt."""

import json
from datetime import date, timedelta
from statistics import median

HS_TYPES = {"HRV": "hrv", "HR": "ruhepuls", "SPO2": "spo2", "SKIN_TEMP_C": "hauttemperatur",
            "RESPIRATION": "atmung"}
HS_STATUS = {"IN_RANGE": "im_bereich", "ABOVE": "darueber", "BELOW": "darunter",
             "ABOVE_RANGE": "darueber", "BELOW_RANGE": "darunter", "HIGH": "darueber", "LOW": "darunter",
             "UNKNOWN": None}


def _loads(v):
    try:
        return json.loads(v) if v else None
    except (TypeError, ValueError):
        return None


def _exists(c, name: str) -> bool:
    return c.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)).fetchone() is not None


def _pace(speed):
    if not speed or speed <= 0:
        return None
    s = 1000 / speed
    return f"{int(s // 60)}:{int(round(s % 60)):02d}"


def _clean(d: dict) -> dict:
    return {k: v for k, v in d.items() if v not in (None, [], {}, "")}


# --- Health Status ---------------------------------------------------------------

def health_compact(hs) -> dict:
    """Garmins Health Status eines Tages: je Wert Messung, Basisbereich und Lage."""
    if not isinstance(hs, dict):
        return {}
    out, outside = {}, []
    for m in hs.get("metrics") or []:
        if m.get("type") not in HS_TYPES:  # z. B. SKIN_TEMP_F (dasselbe in °F)
            continue
        key = HS_TYPES[m["type"]]
        st = HS_STATUS.get(m.get("status"), (m.get("status") or "").lower() or None)
        if m.get("value") is None or not st:  # nicht gemessen (z. B. SpO2 aus)
            continue
        out[key] = _clean({"wert": m.get("value"), "basis": [m.get("baselineLowerLimit"), m.get("baselineUpperLimit")]
                           if m.get("baselineUpperLimit") else None, "lage": st})
        if st in ("darueber", "darunter"):
            outside.append(f"{key} {st}")
    if not out:
        return {}
    return {"werte": out, "ausserhalb": outside, "ausreisser": hs.get("outliersCount")}


# --- Tagesverlauf ------------------------------------------------------------------

def intraday_day(c, day: str):
    if not _exists(c, "intraday_day"):
        return None
    row = c.execute("SELECT data FROM intraday_day WHERE day=?", (day,)).fetchone()
    return _loads(row[0]) if row else None


def intraday_short(d) -> dict:
    """Tagesmarker für daily_metrics (ohne Stundenwerte)."""
    if not d:
        return {}
    w, a, s = d.get("wach") or {}, d.get("abend") or {}, d.get("schlaf") or {}
    return _clean({
        "tag_hf_min_wach": w.get("hf_min"), "tag_hf_avg_wach": w.get("hf_avg"),
        "tag_stress_wach": w.get("stress_avg"), "tag_stress_hoch_min": w.get("stress_hoch_min"),
        "tag_stress_ruhe_min": w.get("stress_ruhe_min"),
        "abend_hf": a.get("hf_avg"), "abend_stress": a.get("stress_avg"), "einschlafen": a.get("einschlafen"),
        "schlaf_hf_min": s.get("hf_min"), "schlaf_hf_avg": s.get("hf_avg"),
    })


def intraday_map(c, start: str, end: str) -> dict:
    if not _exists(c, "intraday_day"):
        return {}
    return {r[0]: _loads(r[1]) for r in c.execute("SELECT day, data FROM intraday_day WHERE day BETWEEN ? AND ?",
                                                     (start, end))}


def tagesverlauf(c, day: str | None = None, days: int = 1) -> dict:
    """Stundenwerte und Marker für einen oder mehrere Tage (neueste zuletzt)."""
    end = day or date.today().isoformat()
    start = (date.fromisoformat(end) - timedelta(days=max(1, min(days, 31)) - 1)).isoformat()
    m = intraday_map(c, start, end)
    cols = ["stunde", "hf_avg", "hf_min", "hf_max", "stress_avg", "stress_max", "body_battery"]
    out = []
    for d in sorted(m):
        v = m[d] or {}
        out.append(_clean({"tag": d, "stunden_spalten": cols, "stunden": v.get("stunden"),
                           "wach": v.get("wach"), "schlaf": v.get("schlaf"), "abend": v.get("abend"),
                           "erholung_nach_einheiten": v.get("erholung"), "body_battery": v.get("body_battery")}))
    raw = c.execute("SELECT MIN(day), MAX(day), COUNT(DISTINCT day) FROM intraday_raw WHERE data IS NOT NULL").fetchone() \
        if _exists(c, "intraday_raw") else (None, None, 0)
    return {"tage": out, "verfuegbar": {"von": raw[0], "bis": raw[1], "tage": raw[2]},
            "hinweis": "Puls alle 2 min, Stress alle 3 min (Garmin). 'wach' ohne Schlaf und ohne Einheiten "
                       "(±10 min). 'abend' = 2 h vor dem Einschlafen. Kontext, keine Trainingsvorgabe."}


# --- Einheit -----------------------------------------------------------------------

def _row_get(r, k):
    try:
        return r[k]
    except (IndexError, KeyError):
        return None


def activity_block(c, activity_id: int, s) -> dict:
    """Zusatzblock für get_activity: Stamina, Leistungszustand, DFA/VT1, Impact Load, Workout-Erfüllung,
    Erholung nach der Einheit (Tagesverlauf), Garmin-Abschnitte."""
    det = {}
    if _exists(c, "activity_detail"):
        row = c.execute("SELECT data FROM activity_detail WHERE activity_id=? AND status='ok'", (activity_id,)).fetchone()
        det = (_loads(row[0]) if row else None) or {}
    g = lambda k: _row_get(s, k) if s is not None else None
    out = {
        "stamina": _clean({
            "start_pct": det.get("beginPotentialStamina") or g("stamina_start"),
            "ende_pct": det.get("endPotentialStamina") or g("stamina_end"),
            "minimum_verfuegbar_pct": det.get("minAvailableStamina") or g("stamina_min"),
        }),
        "leistungszustand": _clean({"start": g("perf_cond_start"), "ende": g("perf_cond_end"),
                                    "min": g("perf_cond_min"), "max": g("perf_cond_max")}),
        "impact_load": det.get("impactLoad") or g("impact_load"),
        "workout_erfuellung_pct": det.get("directWorkoutComplianceScore"),
        "rpe_connect": (det.get("directWorkoutRpe") or 0) / 10 or None,
        "gefuehl_connect": det.get("directWorkoutFeel"),
        "hf_min": det.get("minHR"),
    }
    if g("rr_beats"):
        out["hrv_rr"] = _clean({
            "schlaege": g("rr_beats"), "artefakte_pct": g("rr_artifact_pct"), "fenster": g("dfa_windows"),
            "alpha1_median": g("dfa_alpha1_median"),
            "vt1": _clean({"hf": g("vt1_hr"), "pace": _pace(g("vt1_speed")), "watt": g("vt1_power"),
                           "r2": g("vt1_r2")}),
            "vt2": _clean({"hf": g("vt2_hr"), "pace": _pace(g("vt2_speed")), "watt": g("vt2_power")}),
            "hinweis": "DFA-α1 aus RR-Intervallen (Brustgurt). VT1 bei α1 0,75, VT2 bei 0,50; Schätzung, "
                       "am besten bei Läufen mit steigender Intensität.",
        })
    if _exists(c, "fit_splits"):
        sp = c.execute("SELECT split_type, COUNT(*) n, SUM(timer_s) t, SUM(distance_m) d, SUM(ascent_m) up "
                       "FROM fit_splits WHERE activity_id=? GROUP BY split_type", (activity_id,)).fetchall()
        if sp:
            out["abschnitte_uhr"] = [_clean({"typ": r[0], "anzahl": r[1], "minuten": round((r[2] or 0) / 60, 1),
                                             "km": round((r[3] or 0) / 1000, 2) or None, "hm_auf": r[4]}) for r in sp]
    start = c.execute("SELECT substr(start_local,1,10) FROM activities WHERE activity_id=?", (activity_id,)).fetchone()
    if start:
        d = intraday_day(c, start[0]) or {}
        rec = next((e for e in d.get("erholung") or [] if e.get("activity_id") == activity_id), None)
        if rec:
            out["erholung_danach"] = _clean({k: rec.get(k) for k in ("ende", "hf_30", "hf_60", "hf_120",
                                                                     "stress_30_120")}
                                            | {"hf_ruhe_tag": (d.get("wach") or {}).get("hf_min")})
    return _clean(out)


# --- Schwellen- und Leistungsverlauf -------------------------------------------------

def _monday(d: str) -> str:
    x = date.fromisoformat(d[:10])
    return (x - timedelta(days=x.weekday())).isoformat()


def schwellen_verlauf(c, wochen: int = 26) -> dict:
    """Je Woche: FTP Laufen und W/kg (Garmin), DFA-VT1 (Median der Einheiten), Leistungszustand am Ende
    der Läufe, Laktatschwellen-HF (Garmin-Schnappschuss)."""
    start = (date.today() - timedelta(weeks=max(1, min(wochen, 260)))).isoformat()
    weeks = {}

    def wk(d):
        return weeks.setdefault(_monday(d), {"woche": _monday(d)})

    if _exists(c, "power_history"):
        for day, ftp, wkg in c.execute("SELECT day, ftp_w, w_kg FROM power_history WHERE day >= ? ORDER BY day",
                                       (start,)):
            w = wk(day)
            if ftp:
                w["ftp_w"] = ftp
            if wkg:
                w["w_kg"] = round(wkg, 2)
    rows = c.execute(
        """SELECT a.start_local, s.vt1_hr, s.vt1_speed, s.vt1_power, s.vt2_hr, s.perf_cond_end, s.vt1_r2
           FROM fit_sessions s JOIN activities a USING(activity_id)
           WHERE a.start_local >= ? AND sport_gruppe(a.type_key, s.sport) = 'laufen'""", (start,)).fetchall()
    tmp = {}
    for r in rows:
        t = tmp.setdefault(_monday(r[0]), {"vt1": [], "vt1p": [], "vt1w": [], "vt2": [], "pc": []})
        if r[1] and (r[6] or 0) >= 0.3:
            t["vt1"].append(r[1])
            if r[2]:
                t["vt1p"].append(r[2])
            if r[3]:
                t["vt1w"].append(r[3])
        if r[4]:
            t["vt2"].append(r[4])
        if r[5] is not None:
            t["pc"].append(r[5])
    for m, t in tmp.items():
        w = wk(m)
        if t["vt1"]:
            w["vt1_hf"] = round(median(t["vt1"]))
            w["vt1_einheiten"] = len(t["vt1"])
        if t["vt1p"]:
            w["vt1_pace"] = _pace(median(t["vt1p"]))
        if t["vt1w"]:
            w["vt1_watt"] = round(median(t["vt1w"]))
        if t["vt2"]:
            w["vt2_hf"] = round(median(t["vt2"]))
        if t["pc"]:
            w["leistungszustand_ende"] = round(sum(t["pc"]) / len(t["pc"]), 1)
    for day, data in c.execute("SELECT day, data FROM garmin_snapshots WHERE source='lactate_threshold' "
                               "AND day >= ? AND data IS NOT NULL", (start,)):
        js = _loads(data) or {}
        hr = (js.get("speed_and_heart_rate") or {}).get("heartRate")
        if hr:
            wk(day)["laktat_hf_garmin"] = hr
    out = [_clean(w) for _, w in sorted(weeks.items())]
    last_vt1 = c.execute(
        """SELECT a.start_local, a.activity_id, s.vt1_hr, s.vt1_speed, s.vt1_power, s.vt1_r2 FROM fit_sessions s
           JOIN activities a USING(activity_id) WHERE s.vt1_hr IS NOT NULL ORDER BY a.start_local DESC LIMIT 1""").fetchone()
    rr_runs = c.execute("SELECT COUNT(*), MAX(a.start_local) FROM fit_sessions s JOIN activities a USING(activity_id) "
                        "WHERE s.rr_beats > 0").fetchone()
    return {
        "wochen": out,
        "letzte_vt1": _clean({"start": last_vt1[0], "activity_id": last_vt1[1], "hf": last_vt1[2],
                              "pace": _pace(last_vt1[3]), "watt": last_vt1[4], "r2": last_vt1[5]}) if last_vt1 else None,
        "einheiten_mit_rr": rr_runs[0], "letzte_mit_rr": rr_runs[1],
        "hinweis": "FTP/W/kg von Garmin (Laufleistung). VT1/VT2 aus DFA-α1 nur bei Einheiten mit RR-Intervallen "
                   "(Brustgurt + 'HFV aufzeichnen' auf der Uhr). Leistungszustand = Garmins Performance Condition "
                   "am Ende der Läufe (Mittel der Woche).",
    }


def power_latest(c):
    if not _exists(c, "power_history"):
        return None
    return c.execute("SELECT day, ftp_w, w_kg FROM power_history WHERE ftp_w IS NOT NULL ORDER BY day DESC LIMIT 1"
                     ).fetchone()


# --- Überblick ----------------------------------------------------------------------

def overview_block(c) -> dict:
    def one(sql):
        return c.execute(sql).fetchone()
    out = {}
    hs = one("SELECT MIN(day), MAX(day), COUNT(*) FROM daily_raw WHERE source='health_status' AND data IS NOT NULL")
    out["health_status"] = {"von": hs[0], "bis": hs[1], "tage": hs[2]}
    if _exists(c, "intraday_raw"):
        r = one("SELECT MIN(day), MAX(day), COUNT(DISTINCT day) FROM intraday_raw WHERE data IS NOT NULL")
        out["tagesverlauf"] = {"von": r[0], "bis": r[1], "tage": r[2]}
    if _exists(c, "activity_detail"):
        r = one("SELECT COUNT(*), SUM(status='ok') FROM activity_detail")
        n = one("SELECT COUNT(*) FROM activities")[0]
        out["aktivitaets_details"] = {"geladen": r[1] or 0, "von": n}
    if _exists(c, "power_history"):
        r = one("SELECT MIN(day), MAX(day), COUNT(*) FROM power_history")
        out["ftp_laufen"] = {"von": r[0], "bis": r[1], "tage": r[2]}
    r = one("SELECT SUM(parser_version >= 2), COUNT(*), SUM(rr_beats > 0), SUM(vt1_hr IS NOT NULL), "
            "SUM(perf_cond_end IS NOT NULL) FROM fit_sessions")
    out["fit_v2"] = {"neu_ausgewertet": r[0] or 0, "gesamt": r[1], "mit_rr": r[2] or 0, "mit_vt1": r[3] or 0,
                     "mit_leistungszustand": r[4] or 0}
    return out


def period_block(c, start: str, end: str) -> dict:
    """Für review_data: Health-Status-Abweichungen, Tagesverlauf-Mittel, VT1/Leistungszustand im Zeitraum."""
    out = {}
    hs_out = []
    for day, data in c.execute("SELECT day, data FROM daily_raw WHERE source='health_status' AND day BETWEEN ? AND ? "
                               "AND data IS NOT NULL ORDER BY day", (start, end)):
        h = health_compact(_loads(data))
        if h.get("ausserhalb"):
            hs_out.append({"tag": day, "ausserhalb": h["ausserhalb"]})
    out["health_status_abweichungen"] = hs_out
    m = intraday_map(c, start, end)
    vals = lambda k1, k2: [((v or {}).get(k1) or {}).get(k2) for v in m.values() if ((v or {}).get(k1) or {}).get(k2) is not None]
    mean = lambda xs: round(sum(xs) / len(xs), 1) if xs else None
    if m:
        out["tagesverlauf"] = _clean({
            "tage": len(m), "stress_wach_avg": mean(vals("wach", "stress_avg")),
            "stress_hoch_min_avg": mean(vals("wach", "stress_hoch_min")),
            "hf_min_wach_avg": mean(vals("wach", "hf_min")), "abend_stress_avg": mean(vals("abend", "stress_avg")),
            "abend_hf_avg": mean(vals("abend", "hf_avg")), "schlaf_hf_min_avg": mean(vals("schlaf", "hf_min")),
        })
    r = c.execute(
        """SELECT COUNT(s.vt1_hr), AVG(s.vt1_hr), AVG(s.perf_cond_end), COUNT(s.perf_cond_end)
           FROM fit_sessions s JOIN activities a USING(activity_id)
           WHERE a.start_local >= ? AND a.start_local < date(?, '+1 day')
             AND sport_gruppe(a.type_key, s.sport) = 'laufen'""", (start, end)).fetchone()
    out["laufen_extra"] = _clean({"vt1_einheiten": r[0] or None, "vt1_hf_avg": round(r[1], 1) if r[1] else None,
                                  "leistungszustand_ende_avg": round(r[2], 1) if r[2] is not None else None,
                                  "laeufe_mit_leistungszustand": r[3] or None})
    p = c.execute("SELECT ftp_w, w_kg FROM power_history WHERE day <= ? AND ftp_w IS NOT NULL ORDER BY day DESC LIMIT 1",
                  (end,)).fetchone() if _exists(c, "power_history") else None
    if p:
        out["ftp_laufen_w"] = p[0]
        out["w_kg"] = round(p[1], 2) if p[1] else None
    return _clean(out)


# --- Herz und Stress: Tageswerte über lange Zeiträume ------------------------------

HERZ_SPALTEN = ["tag", "ruhepuls", "hf_min_tag", "hf_max_tag", "schlaf_hf_min", "schlaf_hf_avg", "wach_hf_min",
                "abend_hf", "stress_tag", "stress_schlaf", "stress_wach", "stress_abend", "stress_hoch_min",
                "stress_ruhe_min", "bb_max", "bb_min", "hrv_nacht"]


_HERZ_US_SQL = """
SELECT day, json_extract(data, '$.restingHeartRate'), json_extract(data, '$.minHeartRate'),
       json_extract(data, '$.maxHeartRate'), json_extract(data, '$.averageStressLevel'),
       json_extract(data, '$.highStressDuration'), json_extract(data, '$.restStressDuration'),
       json_extract(data, '$.bodyBatteryHighestValue'), json_extract(data, '$.bodyBatteryLowestValue')
FROM daily_raw WHERE source = 'user_summary' AND day BETWEEN ? AND ? AND data IS NOT NULL
  AND json_valid(data) AND json_type(data) = 'object'
"""

# Schlaf: Ø-HF und Stress der Nacht, dazu die niedrigste HF aus sleepHeartRate (nur Werte > 0)
_HERZ_SLEEP_SQL = """
SELECT day, json_extract(data, '$.dailySleepDTO.avgHeartRate'), json_extract(data, '$.dailySleepDTO.avgSleepStress'),
       (SELECT MIN(json_extract(e.value, '$.value')) FROM json_each(data, '$.sleepHeartRate') e
        WHERE e.type = 'object' AND json_type(e.value, '$.value') IN ('integer', 'real')
          AND json_extract(e.value, '$.value') > 0)
FROM daily_raw WHERE source = 'sleep' AND day BETWEEN ? AND ? AND data IS NOT NULL
  AND json_valid(data) AND json_type(data) = 'object'
"""

_HERZ_HRV_SQL = """
SELECT day, json_extract(data, '$.hrvSummary.lastNightAvg')
FROM daily_raw WHERE source = 'hrv' AND day BETWEEN ? AND ? AND data IS NOT NULL
  AND json_valid(data) AND json_type(data) = 'object'
"""


def herz_verlauf(c, start: str, end: str) -> list:
    """Eine Zeile je Tag (Spalten HERZ_SPALTEN). Garmins Tageswerte reichen bis 2022 zurück; Werte aus
    dem Tagesverlauf (wach, Abend) erst, seit Garmin die Minutenwerte liefert (rund 4 Monate rückwirkend)."""
    # Die HA-Integration fragt das alle 10 Minuten für 400 Tage ab. Deshalb liest SQLite nur die wenigen
    # Felder aus dem JSON (json_extract); das komplette Schlaf-JSON (~14 KB je Nacht) in Python zu laden,
    # kostete bei jedem Abruf 50–100 MB, die der Prozess danach nicht mehr hergab (0.15.5).
    raw = {}
    for day, *vals in c.execute(_HERZ_US_SQL, (start, end)):
        raw.setdefault(day, {})["us"] = vals
    for day, *vals in c.execute(_HERZ_SLEEP_SQL, (start, end)):
        raw.setdefault(day, {})["sl"] = vals
    for day, hrv in c.execute(_HERZ_HRV_SQL, (start, end)):
        raw.setdefault(day, {})["hv"] = hrv
    intr = intraday_map(c, start, end)
    rows = []
    none8 = [None] * 8
    for day in sorted(set(raw) | set(intr)):
        r = raw.get(day, {})
        (ruhe, hf_min, hf_max, stress, hoch_s, ruhe_s, bb_hi, bb_lo) = r.get("us") or none8
        sl_avg_hr, sl_stress, sl_hr_min = r.get("sl") or (None, None, None)
        i = intr.get(day) or {}
        w, ab, sch = i.get("wach") or {}, i.get("abend") or {}, i.get("schlaf") or {}
        mins = lambda s: round(s / 60) if isinstance(s, (int, float)) and s >= 0 else None
        row = [day, ruhe, hf_min, hf_max,
               sch.get("hf_min") or sl_hr_min, sl_avg_hr or sch.get("hf_avg"),
               w.get("hf_min"), ab.get("hf_avg"),
               stress if isinstance(stress, (int, float)) and stress >= 0 else None, sl_stress,
               w.get("stress_avg"), ab.get("stress_avg"), mins(hoch_s),
               mins(ruhe_s), bb_hi, bb_lo, r.get("hv")]
        row = [round(x, 1) if isinstance(x, float) else x for x in row]
        if any(x is not None for x in row[1:]):
            rows.append(row)
    return rows


def prognosen_verlauf(c, start: str) -> list:
    """[tag, 5k_s, 10k_s, hm_s, m_s] je Tag aus dem Garmin-Verlauf (Jahresstücke) plus den täglichen
    Schnappschüssen."""
    out = {}
    for data, in c.execute("SELECT data FROM garmin_snapshots WHERE source='race_predictions_history' "
                           "AND data IS NOT NULL"):
        for e in _loads(data) or []:
            d = (e.get("calendarDate") or e.get("fromCalendarDate") or "")[:10]
            if d and d >= start:
                out[d] = [e.get("time5K"), e.get("time10K"), e.get("timeHalfMarathon"), e.get("timeMarathon")]
    for day, data in c.execute("SELECT day, data FROM garmin_snapshots WHERE source='race_predictions' "
                               "AND data IS NOT NULL AND day >= ?", (start,)):
        e = _loads(data) or {}
        if e.get("time5K"):
            out[day] = [e.get("time5K"), e.get("time10K"), e.get("timeHalfMarathon"), e.get("timeMarathon")]
    return [[d, *v] for d, v in sorted(out.items()) if any(v)]

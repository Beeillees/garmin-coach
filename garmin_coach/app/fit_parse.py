"""FIT-Dateien auslesen: Gesamtwerte, Runden, Sekundenwerte und Zusatzdaten.

Einheiten wie in der FIT-Spezifikation, nur wo nötig umgerechnet:
- Tempo in m/s, Distanz in m, Zeiten in s
- Kadenz beim Laufen/Gehen in Schritten pro Minute (FIT speichert pro Fuß)
- Schrittlänge und vertikale Bewegung in mm, Bodenkontaktzeit in ms
- GPS in Grad (FIT speichert Semicircles)

Ab Parser-Version 2 zusätzlich (Fenix 8, von Garmin nicht dokumentiert, Feldnummern aus den
Dateien abgeglichen mit Garmin Connect):
- record unknown_90  = Leistungszustand (Performance Condition, z. B. +3)
- record unknown_137 = Stamina potenziell in %, unknown_138 = Stamina verfügbar in %
  (Startwert stimmt mit beginPotentialStamina aus Connect überein)
- hrv-Nachrichten: RR-Intervalle (nur wenn auf der Uhr "HFV aufzeichnen" an ist, sinnvoll nur mit Brustgurt)
- split-Nachrichten (Lauf/Geh/Steig-Abschnitte, Intervalle), Pulszonen je Runde
"""

from datetime import datetime

import fitdecode

# Sportarten, bei denen FIT die Kadenz pro Fuß speichert
STEP_SPORTS = {"running", "walking", "hiking", "trail_running", "floor_climbing"}


def _iso(v):
    return v.isoformat() if isinstance(v, datetime) else v


def _jsonable(d: dict) -> dict:
    out = {}
    for k, v in d.items():
        if k.startswith("unknown"):
            continue
        if isinstance(v, datetime):
            v = v.isoformat()
        elif isinstance(v, tuple):
            v = [x.isoformat() if isinstance(x, datetime) else x for x in v]
        out[k] = v
    return out


def _deg(semicircles):
    if not isinstance(semicircles, (int, float)):
        return None
    v = semicircles * 180.0 / 2 ** 31
    return round(v, 6) if -180 <= v <= 180 and v != 0 else None


def _signed8(v):
    """Leistungszustand: als sint8 gespeichert, fitdecode liefert ohne Profil ggf. 0..255."""
    if not isinstance(v, int):
        return None
    if v > 127:
        v -= 256
    return v if -40 <= v <= 40 else None


def _pct(v):
    return v if isinstance(v, int) and 0 <= v <= 100 else None


def _spm(whole, fractional, is_steps: bool):
    if whole is None:
        return None
    val = whole + (fractional or 0)
    return round(val * 2, 1) if is_steps else round(val, 1)


def parse(path: str) -> dict:
    """Liest eine FIT-Datei und liefert alle relevanten Nachrichten als Dicts."""
    msgs = {
        "session": [], "lap": [], "record": [], "time_in_zone": [],
        "workout_step": [], "length": [], "set": [], "device_info": [], "split": [], "hrv": [],
    }
    with fitdecode.FitReader(path) as fr:
        for frame in fr:
            if not isinstance(frame, fitdecode.FitDataMessage) or frame.name not in msgs:
                continue
            if frame.name == "hrv":  # nur die RR-Zeiten, als Liste in Sekunden
                for f in frame.fields:
                    if f.name == "time" and f.value is not None:
                        v = f.value if isinstance(f.value, (tuple, list)) else (f.value,)
                        msgs["hrv"].extend(x for x in v if isinstance(x, (int, float)) and 0.2 < x < 3.0)
                continue
            msgs[frame.name].append(
                {f.name: f.value for f in frame.fields if f.value is not None}
            )

    if not msgs["session"]:
        raise ValueError("keine Session in der FIT-Datei")
    s = msgs["session"][0]
    sport = str(s.get("sport") or "")
    is_steps = sport in STEP_SPORTS
    start = s.get("start_time")

    # Pulszonen der gesamten Einheit
    tiz = next((z for z in msgs["time_in_zone"] if z.get("reference_mesg") == "session"), {})
    lap_tiz = {z.get("reference_index"): z.get("time_in_hr_zone") for z in msgs["time_in_zone"]
               if z.get("reference_mesg") == "lap" and z.get("time_in_hr_zone")}

    devices = sorted({
        f"{d.get('manufacturer')}:{d.get('garmin_product') or d.get('product')}"
        for d in msgs["device_info"] if d.get("manufacturer")
    })

    session = {
        "sport": sport,
        "sub_sport": str(s.get("sub_sport") or ""),
        "start_time": _iso(start),
        "distance_m": s.get("total_distance"),
        "timer_s": s.get("total_timer_time"),
        "elapsed_s": s.get("total_elapsed_time"),
        "avg_speed": s.get("enhanced_avg_speed") or s.get("avg_speed"),
        "max_speed": s.get("enhanced_max_speed") or s.get("max_speed"),
        "avg_hr": s.get("avg_heart_rate"),
        "max_hr": s.get("max_heart_rate"),
        "min_hr": s.get("min_heart_rate"),
        "avg_cadence": _spm(s.get("avg_running_cadence") or s.get("avg_cadence"),
                            s.get("avg_fractional_cadence"), is_steps),
        "avg_power": s.get("avg_power"),
        "normalized_power": s.get("normalized_power"),
        "avg_step_length_mm": s.get("avg_step_length"),
        "avg_gct_ms": s.get("avg_stance_time"),
        "avg_vo_mm": s.get("avg_vertical_oscillation"),
        "avg_vr_pct": s.get("avg_vertical_ratio"),
        "avg_resp": s.get("enhanced_avg_respiration_rate"),
        "ascent_m": s.get("total_ascent"),
        "descent_m": s.get("total_descent"),
        "avg_temp": s.get("avg_temperature"),
        "calories": s.get("total_calories"),
        "te_aerobic": s.get("total_training_effect"),
        "te_anaerobic": s.get("total_anaerobic_training_effect"),
        "training_load": s.get("training_load_peak"),
        "rpe": s.get("workout_rpe"),
        "feel": s.get("workout_feel"),
        "threshold_hr": tiz.get("threshold_heart_rate"),
        "resting_hr": tiz.get("resting_heart_rate"),
        "hr_zone_bounds": list(tiz.get("hr_zone_high_boundary") or []) or None,
        "time_in_hr_zone": [None if x is None else round(x, 1)
                            for x in (tiz.get("time_in_hr_zone") or [])] or None,
        "devices": devices,
        "stamina_start": _pct(s.get("unknown_205")),
        "stamina_end": _pct(s.get("unknown_206")),
        "stamina_min": _pct(s.get("unknown_207")),
        "impact_load": s.get("unknown_221"),
        "data": _jsonable(s),
    }

    steps = []
    for st in msgs["workout_step"]:
        steps.append({
            "step_index": st.get("message_index", len(steps)),
            "intensity": str(st.get("intensity") or ""),
            "duration_type": str(st.get("duration_type") or ""),
            "duration_value": st.get("duration_time") or st.get("duration_distance")
                              or st.get("duration_step"),
            "target_type": str(st.get("target_type") or ""),
            "target_speed_low": st.get("custom_target_speed_low"),
            "target_speed_high": st.get("custom_target_speed_high"),
            "target_hr_low": st.get("custom_target_heart_rate_low"),
            "target_hr_high": st.get("custom_target_heart_rate_high"),
            "repeat_steps": st.get("repeat_steps"),
            "data": _jsonable(st),
        })
    step_by_idx = {st["step_index"]: st for st in steps}

    laps = []
    for i, lp in enumerate(msgs["lap"]):
        step = step_by_idx.get(lp.get("wkt_step_index"))
        lap_start = lp.get("start_time")
        laps.append({
            "lap_index": i,
            "start_time": _iso(lap_start),
            "start_t": int((lap_start - start).total_seconds()) if lap_start and start else None,
            "intensity": str(lp.get("intensity") or ""),
            "lap_trigger": str(lp.get("lap_trigger") or ""),
            "wkt_step_index": lp.get("wkt_step_index"),
            "target_speed_low": step and step["target_speed_low"],
            "target_speed_high": step and step["target_speed_high"],
            "distance_m": lp.get("total_distance"),
            "timer_s": lp.get("total_timer_time"),
            "elapsed_s": lp.get("total_elapsed_time"),
            "avg_speed": lp.get("enhanced_avg_speed") or lp.get("avg_speed"),
            "max_speed": lp.get("enhanced_max_speed") or lp.get("max_speed"),
            "avg_hr": lp.get("avg_heart_rate"),
            "max_hr": lp.get("max_heart_rate"),
            "avg_cadence": _spm(lp.get("avg_running_cadence") or lp.get("avg_cadence"),
                                lp.get("avg_fractional_cadence"), is_steps),
            "max_cadence": _spm(lp.get("max_running_cadence") or lp.get("max_cadence"),
                                lp.get("max_fractional_cadence"), is_steps),
            "avg_step_length_mm": lp.get("avg_step_length"),
            "avg_gct_ms": lp.get("avg_stance_time"),
            "gct_balance_pct": lp.get("avg_stance_time_balance"),
            "avg_vo_mm": lp.get("avg_vertical_oscillation"),
            "avg_vr_pct": lp.get("avg_vertical_ratio"),
            "avg_power": lp.get("avg_power"),
            "max_power": lp.get("max_power"),
            "normalized_power": lp.get("normalized_power"),
            "avg_resp": lp.get("enhanced_avg_respiration_rate"),
            "ascent_m": lp.get("total_ascent"),
            "descent_m": lp.get("total_descent"),
            "avg_temp": lp.get("avg_temperature"),
            "calories": lp.get("total_calories"),
            "time_in_hr_zone": [None if x is None else round(x, 1) for x in lap_tiz.get(lp.get("message_index", i)) or []]
                               or None,
            "data": _jsonable(lp),
        })

    # Sekundenwerte relativ zum Start der Einheit
    records = {}
    t0 = start or (msgs["record"][0].get("timestamp") if msgs["record"] else None)
    for r in msgs["record"]:
        ts = r.get("timestamp")
        if ts is None or t0 is None:
            continue
        t = int((ts - t0).total_seconds())
        records[t] = {
            "t": t,
            "hr": r.get("heart_rate"),
            "speed": r.get("enhanced_speed") or r.get("speed"),
            "distance_m": r.get("distance"),
            "altitude_m": r.get("enhanced_altitude") or r.get("altitude"),
            "cadence": _spm(r.get("cadence"), r.get("fractional_cadence"), is_steps),
            "power": r.get("power"),
            "gct_ms": r.get("stance_time"),
            "gct_balance_pct": r.get("stance_time_balance"),
            "vo_mm": r.get("vertical_oscillation"),
            "vr_pct": r.get("vertical_ratio"),
            "step_length_mm": r.get("step_length"),
            "resp": r.get("enhanced_respiration_rate") or r.get("respiration_rate"),
            "temp": r.get("temperature"),
            "lat": _deg(r.get("position_lat")),
            "lon": _deg(r.get("position_long")),
            "perf_cond": _signed8(r.get("unknown_90")),
            "stamina_pot": _pct(r.get("unknown_137")),
            "stamina_avail": _pct(r.get("unknown_138")),
        }

    lengths = [{
        "length_index": ln.get("message_index", i),
        "start_time": _iso(ln.get("start_time")),
        "length_type": str(ln.get("length_type") or ""),
        "swim_stroke": str(ln.get("swim_stroke") or ""),
        "timer_s": ln.get("total_timer_time"),
        "strokes": ln.get("total_strokes"),
        "cadence": ln.get("avg_swimming_cadence"),
        "avg_speed": ln.get("avg_speed"),
    } for i, ln in enumerate(msgs["length"])]

    sets = [{
        "set_index": st.get("message_index", i),
        "start_time": _iso(st.get("start_time")),
        "set_type": str(st.get("set_type") or ""),
        "duration_s": st.get("duration"),
        "repetitions": st.get("repetitions"),
        "weight": st.get("weight"),
        "data": _jsonable(st),
    } for i, st in enumerate(msgs["set"])]

    splits = [{
        "split_index": sp.get("message_index", i),
        "split_type": str(sp.get("split_type") or ""),
        "start_time": _iso(sp.get("start_time")),
        "start_t": int((sp["start_time"] - start).total_seconds())
                   if isinstance(sp.get("start_time"), datetime) and start else None,
        "timer_s": sp.get("total_timer_time"),
        "elapsed_s": sp.get("total_elapsed_time"),
        "distance_m": sp.get("total_distance"),
        "avg_speed": sp.get("avg_speed"),
        "max_speed": sp.get("max_speed"),
        "ascent_m": sp.get("total_ascent"),
        "descent_m": sp.get("total_descent"),
        "avg_vert_speed": sp.get("avg_vert_speed"),
        "calories": sp.get("total_calories"),
    } for i, sp in enumerate(msgs["split"])]

    return {
        "session": session,
        "splits": splits,
        "rr": msgs["hrv"],
        "laps": laps,
        "records": [records[t] for t in sorted(records)],
        "workout_steps": steps,
        "lengths": lengths,
        "sets": sets,
    }

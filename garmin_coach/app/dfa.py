"""DFA-α1 aus RR-Intervallen und Schätzung der aeroben Schwelle (VT1).

Verfahren (Rogers/Gronwald, wie in HRV-Logger/Runalyze/AI Endurance):
- RR-Intervalle in Sekunden (aus den hrv-Nachrichten der FIT-Datei, nur mit Brustgurt sinnvoll)
- Artefakte: Werte außerhalb 0,25–2,0 s und Sprünge > 20 % zum lokalen Median (Fenster 11 Schläge)
  werden entfernt; der Anteil wird je Fenster gezählt
- Fenster von 2 Minuten, alle 30 s neu; DFA-α1 über die Skalen 4–16 Schläge
- Fenster mit > 5 % Artefakten werden verworfen
- VT1 (aerobe Schwelle) liegt bei α1 = 0,75, VT2 bei etwa 0,50. Über alle gültigen Fenster einer
  Einheit wird α1 gegen die Herzfrequenz linear angepasst (nur Fenster mit α1 zwischen 0,3 und 1,3);
  die HF bei α1 = 0,75 ist die geschätzte VT1-HF. Pace/Watt bei VT1 kommen aus den Fenstern nahe
  dieser HF.

Nur Schätzung: Sie ist am besten bei Läufen mit langsam steigender Intensität (Stufentest, lockerer
Lauf mit Steigerung). Bei Einheiten, die fast nur unterhalb oder oberhalb der Schwelle liegen, wird
keine VT1 berechnet (zu wenig Spannweite).
"""

import math
from statistics import median

WINDOW_S = 120
STEP_S = 30
MAX_ARTIFACT_PCT = 5.0
SCALES = range(4, 17)
MIN_WINDOWS_FIT = 8
MIN_HR_SPAN = 10          # bpm Spannweite der gültigen Fenster für eine VT1-Schätzung


def clean_rr(rr: list) -> tuple[list, list]:
    """Rückgabe: (Liste (zeit_s, rr_s) der guten Schläge, Liste der Zeitpunkte der Artefakte)."""
    out, bad = [], []
    t = 0.0
    n = len(rr)
    for i, x in enumerate(rr):
        t += x
        if not (0.25 <= x <= 2.0):
            bad.append(t)
            continue
        lo, hi = max(0, i - 5), min(n, i + 6)
        med = median(v for v in rr[lo:hi] if 0.25 <= v <= 2.0) if hi > lo else x
        if med and abs(x - med) / med > 0.20:
            bad.append(t)
            continue
        out.append((t, x))
    return out, bad


def alpha1(rr: list) -> float | None:
    """DFA-α1 (Skalen 4–16) einer RR-Folge in Sekunden."""
    n = len(rr)
    if n < 50:
        return None
    mean = sum(rr) / n
    y, acc = [], 0.0
    for x in rr:
        acc += x - mean
        y.append(acc)
    logs_n, logs_f = [], []
    for s in SCALES:
        segs = n // s
        if segs < 2:
            continue
        f2 = 0.0
        # Mittelwert der Zeitindizes 0..s-1 ist fest, die lineare Regression je Segment geschlossen
        xm = (s - 1) / 2
        sxx = sum((k - xm) ** 2 for k in range(s))
        for j in range(segs):
            seg = y[j * s:(j + 1) * s]
            ym = sum(seg) / s
            sxy = sum((k - xm) * (seg[k] - ym) for k in range(s))
            b = sxy / sxx
            f2 += sum((seg[k] - (ym + b * (k - xm))) ** 2 for k in range(s))
        f = math.sqrt(f2 / (segs * s))
        if f > 0:
            logs_n.append(math.log(s))
            logs_f.append(math.log(f))
    if len(logs_n) < 5:
        return None
    mx, my = sum(logs_n) / len(logs_n), sum(logs_f) / len(logs_f)
    num = sum((a - mx) * (b - my) for a, b in zip(logs_n, logs_f))
    den = sum((a - mx) ** 2 for a in logs_n)
    return num / den if den else None


def windows(rr: list, records: list) -> tuple[list, float]:
    """α1 je 2-min-Fenster. records: Sekundenwerte (t, hr, speed, power). Rückgabe: (Fenster, Artefakt-%)."""
    good, bad = clean_rr(rr)
    if not good:
        return [], 100.0
    total_pct = len(bad) / (len(good) + len(bad)) * 100
    by_t = {r["t"]: r for r in records}
    end = good[-1][0]
    out = []
    w0 = 0.0
    gi = 0
    while w0 + WINDOW_S <= end:
        w1 = w0 + WINDOW_S
        while gi < len(good) and good[gi][0] < w0:
            gi += 1
        seg = []
        j = gi
        while j < len(good) and good[j][0] < w1:
            seg.append(good[j][1])
            j += 1
        nbad = sum(1 for b in bad if w0 <= b < w1)
        pct = nbad / (len(seg) + nbad) * 100 if seg or nbad else 100.0
        if seg and pct <= MAX_ARTIFACT_PCT:
            a = alpha1(seg)
            if a is not None:
                recs = [by_t[t] for t in range(int(w0), int(w1)) if t in by_t]
                hrs = [r["hr"] for r in recs if r.get("hr")]
                spd = [r["speed"] for r in recs if r.get("speed")]
                pw = [r["power"] for r in recs if r.get("power")]
                out.append({
                    "t": int(w0 + WINDOW_S / 2),
                    "alpha1": round(a, 3),
                    "hr": round(sum(hrs) / len(hrs), 1) if hrs else round(60 / (sum(seg) / len(seg)), 1),
                    "speed": round(sum(spd) / len(spd), 3) if spd else None,
                    "power": round(sum(pw) / len(pw), 1) if pw else None,
                    "artifact_pct": round(pct, 2),
                })
        w0 += STEP_S
    return out, round(total_pct, 2)


def _linfit(xs, ys):
    n = len(xs)
    mx, my = sum(xs) / n, sum(ys) / n
    sxx = sum((x - mx) ** 2 for x in xs)
    if not sxx:
        return None, None, None
    b = sum((x - mx) * (y - my) for x, y in zip(xs, ys)) / sxx
    a = my - b * mx
    ss_tot = sum((y - my) ** 2 for y in ys)
    ss_res = sum((y - (a + b * x)) ** 2 for x, y in zip(xs, ys))
    r2 = 1 - ss_res / ss_tot if ss_tot else None
    return a, b, r2


def threshold(wins: list, level: float = 0.75) -> dict | None:
    """HF (und Tempo/Watt) bei α1 = level aus der linearen Anpassung α1 ~ HF."""
    use = [w for w in wins if 0.3 <= w["alpha1"] <= 1.3 and w.get("hr")]
    if len(use) < MIN_WINDOWS_FIT:
        return None
    hrs = [w["hr"] for w in use]
    if max(hrs) - min(hrs) < MIN_HR_SPAN:
        return None
    a, b, r2 = _linfit(hrs, [w["alpha1"] for w in use])
    if b is None or b >= 0:  # α1 muss mit steigender HF fallen
        return None
    hr = (level - a) / b
    if not (min(hrs) - 5 <= hr <= max(hrs) + 5):  # nur innerhalb der gemessenen Spanne (+5)
        return None
    near = [w for w in use if abs(w["hr"] - hr) <= 3]
    spd = [w["speed"] for w in near if w.get("speed")]
    pw = [w["power"] for w in near if w.get("power")]
    return {
        "hr": round(hr, 1),
        "speed": round(sum(spd) / len(spd), 3) if spd else None,
        "power": round(sum(pw) / len(pw), 1) if pw else None,
        "r2": round(r2, 2) if r2 is not None else None,
        "windows": len(use),
    }


def analyse(rr: list, records: list) -> dict | None:
    if len(rr) < 600:  # weniger als ~5 min Schläge
        return None
    wins, art = windows(rr, records)
    if not wins:
        return {"windows": [], "artifact_pct": art}
    vt1 = threshold(wins, 0.75)
    vt2 = threshold(wins, 0.50)
    return {"windows": wins, "artifact_pct": art, "vt1": vt1, "vt2": vt2,
            "alpha1_median": round(median(w["alpha1"] for w in wins), 3)}

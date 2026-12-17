"""MCP-Server: macht garmin.db für Claude zugänglich.

Schreibend sind Notizen, Tagebuch, Trainingsplan, Wettkämpfe und Coach-Berichte. In Garmin Connect
schreiben nur die Workout-Werkzeuge (create_workout, delete_workout), und nur Trainings mit der
Markierung [garmin-coach] in der Beschreibung, sowie set_floors (Stockwerke einer Treppen-Einheit) –
alles andere in Garmin bleibt unangetastet. Jeder Werkzeugaufruf wird mit Dauer,
Ergebnisgröße und Status protokolliert, im Add-on-Protokoll und in der Tabelle mcp_log.
"""

import asyncio
import json
import logging
import sqlite3
import threading
import time
from datetime import datetime, timedelta, timezone
from typing import Any

from mcp.server.mcpserver import MCPServer
from mcp.server.transport_security import TransportSecuritySettings
from mcp.types import ToolAnnotations

import history
import memtrim
import probe
import queries
import scheduler
import stepmill
import workouts

log = logging.getLogger("garmin_coach.mcp")

PORT = 8099
PATH = "/mcp"
STATE_PATH = "/ha/state"
VERSION = "0.17.0"

READ_ONLY = ToolAnnotations(read_only_hint=True, destructive_hint=False, idempotent_hint=True,
                            open_world_hint=False)
WRITE = ToolAnnotations(read_only_hint=False, destructive_hint=False, idempotent_hint=False,
                        open_world_hint=False)
DELETE = ToolAnnotations(read_only_hint=False, destructive_hint=True, idempotent_hint=True,
                         open_world_hint=False)

LOG_PARAM_CHARS = 300      # SQL/Parameter im INFO-Protokoll kürzen
SLOW_MS = 2000             # langsame Aufrufe als Warnung markieren
LOG_RETENTION_DAYS = 90

INSTRUCTIONS = """\
Garmin Coach: lokale Trainings- und Gesundheitsdaten von Bruno (Garmin Fenix 8 + HRM Pro Plus).

Empfohlener Einstieg: data_overview, dann list_activities bzw. daily_metrics.
- Einheiten in den Antworten: km, Minuten, Pace in min/km, Kadenz in Schritten/min (Laufen).
- In der Datenbank (für query_sql): Tempo in m/s, Distanz in m, Zeiten in s,
  Schrittlänge/vertikale Bewegung in mm, Bodenkontakt in ms.
- Sportarten: Feld sport_gruppe (laufen, rad, schwimmen, kraft_hiit, treppe, gehen, kein_sport,
  sonstiges); in query_sql als Funktion sport_gruppe(type_key, fit_sport).
- Treppe (floor_climbing) ist eine eigene Gruppe und zählt als Höhenmeter-Training: hoehenmeter =
  Stockwerke × 3,048 m (Garmins Schätzung, die FIT-Datei enthält dort keine Höhenmeter). In query_sql
  steht dafür treppen_hm(a.data) bereit; fit_sessions.ascent_m ist bei Treppe nicht brauchbar.
  Laufband-Einheiten haben keine Höhenmeter. Für TGC zählt Vertikal = Laufen + Gehen + Treppe
  (review_data: Block 'vertikal').
- Einheiten ohne FIT-Auswertung haben Werte aus Garmin Connect (quelle = garmin_json).
- Drift (Pa:HR) ist nur bei gleichmäßigen Läufen aussagekräftig (tempo_cv_pct klein, etwa < 8 %).
- Trainingsbereitschaft: 'bereitschaft' = Wert nach dem Aufwachen, 'bereitschaft_abend' = letzter
  Wert des Tages, 'regeneration_nacht' = Morgenwert minus Abendwert des Vortags.
- Frühwarnzeichen Infekt: hrv_nacht unter Basisbereich, ruhepuls und atem_schlaf erhöht,
  haut_temp_abweichung positiv, stress_schlaf hoch.
- Notizen (add_note) halten Krankheit, Verletzung, Reise, Stress fest und erscheinen bei den Tagen.
- Tageswerte stammen aus Garmin Connect, Einheiten aus den Original-FIT-Dateien.
- Gewicht: Bruno wiegt sich täglich und trägt es in Garmin ein; gewicht_kg in daily_metrics ist der
  niedrigste Wert des Tages (Tage ohne Wiegung fehlen), gewicht_7tage das Mittel der letzten 7 Tage.
  Einzelwerte schwanken um ±1–2 kg; Trends nur über gewicht_7tage bzw. die Wochenmittel in review_data
  bewerten. Für W/kg, Trends und Flüssigkeitsverlust bei langen Einheiten.
- Running Tolerance (Fenix 8): garmin_profile(source="running_tolerance"), Verlauf in
  running_tolerance_history; zeigt, wie viel Laufbelastung der Bewegungsapparat gerade verträgt.
- Coaching: get_plan liefert Brunos Trainingsplan und Wettkämpfe. Neue Einheiten ohne Bericht zeigt
  pending_reports; nach einem Bericht save_report aufrufen, damit nichts doppelt ausgewertet wird.
  Die Kurzfassung (summary) erscheint im HA-Dashboard: schlankes Markdown ohne Tabellen, Aufbau siehe save_report.
- Tagebuch (log_diary): was Garmin nicht misst. Eintragen, wenn Bruno so etwas im Chat erzählt;
  erscheint in daily_metrics und get_activity. Immer original = Brunos Nachricht im Wortlaut, text =
  deine Zusammenfassung. Strukturierte Felder haben Vorrang vor Freitext, damit Verläufe auswertbar sind:
  zeitpunkt (morgens | nach_einheit | tagsueber | abends) – Beine/Energie morgens und nach einer Einheit
  sind verschiedene Messungen; beine 1–5, energie 1–5, motivation 1–5 (Lust/Antrieb, nicht Energie);
  infekt_grad 0–3; schmerzen als Liste {ort, seite, staerke 0–10, art} mit festen Körperstellen;
  kontext mit festen Stichworten (sauna, reise, nass, laub, kraft_ausgefallen …); Verpflegung als
  Gesamtmenge kh_g / fluessigkeit_ml (g/h rechnet der Server aus der Dauer).
  Pflichtfragen: Morgens immer Beine und Energie; jede Schmerzangabe mit Stärke. Fehlt etwas, steht es
  in der Antwort unter 'nachfragen' – dann kurz bei Bruno nachfragen und mit entry_id ergänzen, nichts
  schätzen. Sagt Bruno ausdrücklich, es ist nichts (kein Infekt, nichts zwickt), infekt_grad=0 bzw.
  schmerzen=[] eintragen; leer heißt "nicht gefragt". pending_reports zeigt tagebuch_morgen.
- Rückmeldung zu Berichten (Lob, Kritik, Wünsche zur Auswertung) gehört nicht ins Tagebuch, sondern
  per report_feedback an den Bericht; list_reports zeigt sie, damit künftige Berichte sie beachten.
- Wetter je Einheit draußen (Block 'wetter' in get_activity, Kurzform in list_activities und
  review_data): Temperatur, gefühlt, Luftfeuchte, Wind, Böen, Niederschlag, Schnee, Wetterlage und
  'extrem' (Frost, Hitze, Regen, Starkregen, Schnee, starker Wind, Sturmböen, Gewitter, schwül).
  Quelle: Open-Meteo (Stundenwerte über die Dauer) plus Garmin-Wetterstation; Tabelle activity_weather.
  Die 'temperatur' aus FIT bzw. Garmin (temperatur_min/max) misst die Uhr am Handgelenk und ist
  körperwarm – nie als Außentemperatur verwenden. Bei Vergleichen (Puls im Winter, Bergsprints)
  das Wetter mit einbeziehen.
- Bewertung je Einheit (Brunos 30/40/30-Regel): Jeder Trainingsbericht setzt per save_report(...,
  bewertung=uebererfuellt|erfuellt|gekuerzt|verfehlt, schluessel=True/False) die Bewertung gegen die
  Vorgabe des Tages nach Brunos Logik verfehlt / Mitte / genailt: ⏫ genailt (Bruno empfindet es so
  oder klar über der Referenz bei gleicher oder niedrigerer HF), ✅ solide Mitte, ◐ gescheit gekürzt
  oder HF-Band/Pace knapp verfehlt, ❌ verfehlt/ausgefallen. Mehr oder härter als vorgegeben ist KEIN
  ⏫, sondern ausreisser=True (Bewertung nach Qualität). Schlüsseleinheiten für die Quote sind nur die
  Qualitätseinheiten: Schwelle, Berg, Long Run, Hyrox und der Samstagsblock als EINE Einheit (die
  Treppen-/Laufstunden des Blocks und Freitags-Treppe, Z2, Regeneration mit schluessel=False).
  Preis-Prognose: Der Morgen-/Abendbericht sagt den Preis einer Schlüsseleinheit vorher; die
  Trainingsauswertung speichert sie als prognose und gleicht ab (prognose_treffer = getroffen,
  unterschaetzt = Bruno konnte mehr, ueberschaetzt = es hat mehr gekostet). Ziel über einen Monat:
  ~30 % genailt, ~40 % Mitte, ~30 % nicht geschafft. set_bewertung korrigiert (quelle=bruno, wenn Bruno es sagt) und
  trägt ausgefallene Schlüsseleinheiten ohne Aufzeichnung ein (day + einheit). review_data liefert
  'erfuellung' (Zeitraum) und bei der Woche 'erfuellung_4_wochen'. Bewertet wird erst ab 01.11.2026
  (vorher keine Vorgaben); ältere Einheiten bleiben bewusst leer – nicht nachträglich schätzen.
- Schlaf: nickerchen_min (Mittagsschlaf, von Garmin erkannt) und schlafbedarf_h stehen in daily_metrics.
- Rückblicke: review_data(kind=woche|monat) liefert alles für einen Wochen-/Monatsrückblick in
  einem Abruf; danach save_report(kind=woche|monat, period=…). pending_reports zeigt, ob sie fehlen.
  Block 'vorjahr' = dieselbe Kalenderwoche bzw. derselbe Monat im Vorjahr (Umfang, Laufen, Erholung).
- Jahresvergleich: jahres_historie(jahr) liefert Wochenwerte seit 2022 (Recovery, Schlaf, Laufen,
  HF-Zonen, VO2max, Formmarker) mit Jahresbilanz und Vorjahr bis zur gleichen Kalenderwoche.
  Dieselben Zahlen zeigt das HA-Dashboard 'Garmin History'.
- Aktuelle Daten: sync_now (schnell = nur neue Aktivitäten, voll = alles). Sonst läuft der Sync
  zu festen Zeiten plus Schnellprüfung tagsüber.
- Trainings auf die Uhr: create_workout legt eine strukturierte Laufeinheit (Schritte mit Pace-/HF-Ziel)
  in Garmin Connect an und plant sie auf ein Datum; die Uhr lädt sie beim nächsten Sync. Erst mit
  vorschau=True prüfen, wenn unsicher. list_workouts zeigt geplante Trainings (auch fremde Apps),
  delete_workout löscht nur Trainings des Coaches.
- Ab 0.15: Health Status in daily_metrics (health_ausserhalb = Werte außerhalb von Garmins
  Basisbereich, gute Ergänzung zur Infekt-Frühwarnung). Tagesverlauf (tagesverlauf): Puls/Stress je
  Stunde, Wach-Ruhepuls, Abend vor dem Schlafen, Erholung nach Einheiten – nur Kontext ("was war an dem
  Tag los?"), Bruno will Garmins Stress-/Energiewerte nicht als Trainingsampel. Je Einheit (get_activity
  'zusatz'): Stamina, Leistungszustand (Performance Condition), Impact Load; mit Brustgurt und
  "HFV aufzeichnen" RR-Intervalle mit DFA-α1 und VT1-Schätzung (aerobe Schwelle).
  schwellen_verlauf: FTP Laufen, W/kg, VT1 und Leistungszustand je Woche.
- StepMill: Brunos Connect-IQ-App zählt Stockwerke über die Schritte (Entwicklerfeld `stockwerke`);
  der Sync trägt sie automatisch als Garmin-Stockwerke ein, dazu `hm_gesamt` als Höhenmeter (Anstieg).
  set_floors korrigiert eine Einheit (Stockwerke, oder mit hoehenmeter / nur_hoehenmeter=True die Höhenmeter).
"""

server = MCPServer(name="garmin-coach", title="Garmin Coach", instructions=INSTRUCTIONS, version=VERSION)


# --- Protokoll ----------------------------------------------------------------

_log_lock = threading.Lock()
_log_conn = None
_log_count = 0


def _log_db():
    global _log_conn
    if _log_conn is None:
        _log_conn = sqlite3.connect(str(queries.DB_FILE), timeout=10, check_same_thread=False)
        _prune_log(_log_conn)
    return _log_conn


def _prune_log(conn) -> None:
    cutoff = (datetime.now(timezone.utc) - timedelta(days=LOG_RETENTION_DAYS)).isoformat(timespec="seconds")
    conn.execute("DELETE FROM mcp_log WHERE at < ?", (cutoff,))
    conn.commit()


def _write_log(tool: str, params: str, ms: int, rows, status: str, error: str | None) -> None:
    global _log_count
    try:
        with _log_lock:
            conn = _log_db()
            conn.execute(
                "INSERT INTO mcp_log(at, tool, params, duration_ms, result_rows, status, error) "
                "VALUES(?,?,?,?,?,?,?)",
                (datetime.now(timezone.utc).isoformat(timespec="seconds"), tool, params[:4000], ms, rows,
                 status, error and error[:2000]))
            conn.commit()
            _log_count += 1
            if _log_count % 500 == 0:
                _prune_log(conn)
    except Exception as e:  # Protokoll darf die Abfrage nie stören
        log.debug("mcp_log nicht geschrieben: %s", e)


def _result_size(result) -> tuple[int | None, bool]:
    """(Anzahl Zeilen/Einträge, abgeschnitten)."""
    if isinstance(result, list):
        return len(result), False
    if isinstance(result, dict):
        for key in ("zeilen", "werte", "wochen", "eintraege", "quellen", "tage"):
            if isinstance(result.get(key), list):
                return len(result[key]), bool(result.get("abgeschnitten"))
        return 1, bool(result.get("abgeschnitten"))
    return None, False


def _empty(result) -> bool:
    if isinstance(result, list):
        return not result
    if isinstance(result, dict):
        for key in ("zeilen", "werte", "wochen", "eintraege"):
            if key in result:
                return not result[key]
    return False


def _fmt_params(params: dict) -> str:
    parts = []
    for k, v in params.items():
        if v is None:
            continue
        s = v if isinstance(v, str) else json.dumps(v, ensure_ascii=False)
        parts.append(f"{k}={' '.join(s.split())}")
    return ", ".join(parts)


WRITE_TOOLS_NOTIFY = {"save_report", "log_diary", "delete_diary"}


def _notify_ha(tool: str) -> None:
    """Nach Berichten und Tagebuch die HA-Sensoren sofort auffrischen (im Hintergrund)."""
    def run():
        import ha_setup  # spät importieren: ha_setup importiert dieses Modul
        ha_setup.notify_update(tool)
    threading.Thread(target=run, name="notify_ha", daemon=True).start()


def _call(tool: str, fn, **params) -> Any:
    full = _fmt_params(params)
    short = full if len(full) <= LOG_PARAM_CHARS else full[:LOG_PARAM_CHARS] + " …"
    log.debug("MCP %s | Start | %s", tool, full)
    t0 = time.monotonic()
    try:
        result = fn(**params)
    except Exception as e:  # dem Modell eine verständliche Fehlermeldung geben statt eines Stacktrace
        ms = int((time.monotonic() - t0) * 1000)
        log.warning("MCP %s | Fehler | %d ms | %s | %s", tool, ms, e, full)
        _write_log(tool, full, ms, None, "fehler", str(e))
        return {"fehler": str(e)}
    finally:
        memtrim.request()  # Speicher der Abfrage an das System zurückgeben, sobald Ruhe ist
    ms = int((time.monotonic() - t0) * 1000)
    rows, truncated = _result_size(result)
    status = "abgeschnitten" if truncated else ("leer" if _empty(result) else "ok")
    level = logging.WARNING if ms > SLOW_MS else logging.INFO
    log.log(level, "MCP %s | %s Zeilen | %d ms%s | %s%s", tool, "?" if rows is None else rows, ms,
            " (langsam)" if ms > SLOW_MS else "", status, f" | {short}" if short else "")
    _write_log(tool, full, ms, rows, status, None)
    if tool in WRITE_TOOLS_NOTIFY and not (isinstance(result, dict) and result.get("doppelt")):
        _notify_ha(tool)
    return result


# --- Werkzeuge ----------------------------------------------------------------

@server.tool(annotations=READ_ONLY)
def data_overview() -> dict:
    """Überblick über den Datenstand: Zeiträume, Anzahl Aktivitäten/Tage, Fortschritt der
    FIT-Auswertung, Sportart-Gruppen über alle Aktivitäten, Notizen, Schnappschüsse, letzter Sync."""
    return _call("data_overview", queries.overview)


@server.tool(annotations=READ_ONLY)
def list_activities(start_date: str | None = None, end_date: str | None = None,
                    sport: str | None = None, limit: int = 50) -> list | dict:
    """Aktivitäten mit Kernwerten, neueste zuerst. Auch nicht ausgewertete Einheiten haben
    Pace, Last, Trainingseffekt, Pulszonen usw. (aus Garmin Connect, quelle = garmin_json).

    start_date/end_date im Format YYYY-MM-DD (lokales Datum, beide inklusive).
    sport: Gruppe (laufen, rad, schwimmen, kraft_hiit, treppe, gehen, kein_sport, sonstiges) oder
    Garmin-Typ (z. B. treadmill_running, hiit). limit max. 500.
    Leere Werte werden weggelassen.
    """
    return _call("list_activities", queries.list_activities, start_date=start_date, end_date=end_date,
                 sport=sport, limit=limit)


@server.tool(annotations=READ_ONLY)
def get_activity(activity_id: int) -> dict:
    """Alle Details einer Einheit: Gesamtwerte, Pulszonen, jede Runde (Pace, Puls, Kadenz,
    Schrittlänge, Bodenkontakt, vertikale Bewegung, Watt, Atmung), Workout-Schritte mit
    Zielvorgaben, Schwimmbahnen und Sätze. Block 'garmin' mit Zusatzwerten aus Garmin Connect:
    steigungsbereinigte Pace, Body-Battery-Verbrauch, Trainingseffekt-Label, schnellste
    Abschnitte, Bestzeit, Schweißverlust, Atemfrequenz, Leistungszonen. Dazu Notizen des Tages.
    Block 'zusatz': Stamina (Start/Ende/Minimum), Leistungszustand (Start/Ende/Min/Max), Impact Load,
    Workout-Erfüllung, bei RR-Daten DFA-α1 mit VT1/VT2-Schätzung, Abschnitte der Uhr (Lauf/Geh/Steig) und
    'erholung_danach' (Puls 30/60/120 min nach dem Ende, Stress danach) aus dem Tagesverlauf."""
    return _call("get_activity", queries.get_activity, activity_id=activity_id)


@server.tool(annotations=READ_ONLY)
def get_activity_timeseries(activity_id: int, resolution_s: int = 10, fields: list[str] | None = None,
                            start_s: int | None = None, end_s: int | None = None) -> dict:
    """Verlauf einer Einheit (z. B. Pulskurve), gemittelt über resolution_s Sekunden.

    fields aus: hr, max_hr, speed, distance_m, altitude_m, cadence, power, gct_ms,
    gct_balance_pct, vo_mm, vr_pct, step_length_mm, resp, temp, perf_cond (Leistungszustand),
    stamina_pot, stamina_avail (Stamina in %), lat, lon (GPS in Grad).
    Standard: hr, speed, cadence, power, altitude_m. start_s/end_s schneiden einen Abschnitt aus.
    Max. 2000 Punkte; für lange Einheiten resolution_s erhöhen. Nur für ausgewertete FIT-Dateien.
    """
    return _call("get_activity_timeseries", queries.timeseries, activity_id=activity_id,
                 resolution_s=resolution_s, fields=fields, start_s=start_s, end_s=end_s)


@server.tool(annotations=READ_ONLY)
def daily_metrics(start_date: str | None = None, end_date: str | None = None) -> list | dict:
    """Tageswerte. Standard: letzte 28 Tage. Datum im Format YYYY-MM-DD.

    HRV (Nacht, 7 Tage, Status, Basisbereich), Ruhepuls, Schlaf (Dauer, Tief, REM, Wachzeit,
    Beginn/Ende, Schlafwert, Unruhe, Stress im Schlaf), Atmung (Schlaf, wach), Hauttemperatur-
    Abweichung, SpO2, Atemaussetzer, Body Battery (max, min, aufgeladen, beim Aufwachen, über Nacht),
    Stress (Schnitt, Minuten je Stufe), Intensitätsminuten, Schritte,
    Trainingsbereitschaft morgens und abends mit Erholungszeit, Tagesbilanz, Regeneration über
    Nacht und Faktoren, Trainingsstatus mit akuter/chronischer Last, VO2max, Hitze-/Höhen-
    akklimatisierung, Gewicht (niedrigster Wert des Tages in kg, 7-Tage-Mittel, Differenz zur Vorwoche,
    BMI, ggf. Körperfett/-wasser, Muskelmasse), Notizen. Health Status (Garmins Abgleich von HRV,
    Ruhepuls, SpO2, Hauttemperatur, Atmung mit dem Basisbereich; health_ausserhalb listet Abweichungen).
    Aus dem Tagesverlauf: tag_hf_min_wach, tag_stress_wach, tag_stress_hoch_min, abend_hf/abend_stress
    (2 h vor dem Einschlafen), schlaf_hf_min. Stundenwerte liefert tagesverlauf."""
    return _call("daily_metrics", queries.daily_metrics, start_date=start_date, end_date=end_date)


@server.tool(annotations=READ_ONLY)
def readiness_detail(day: str | None = None) -> dict:
    """Alle Einträge der Trainingsbereitschaft eines Tages (Standard: heute) mit Uhrzeit, Anlass
    (aufwachen, nach_training, zwischenstand), Score, Erholungszeit, akuter Last und Faktoren,
    dazu die Einheiten des Tages. Zeigt, was welche Einheit gekostet hat."""
    return _call("readiness_detail", queries.readiness_detail, day=day)


@server.tool(annotations=READ_ONLY)
def weekly_summary(weeks: int = 12, sport: str | None = None) -> dict:
    """Wochenumfänge (ISO-Wochen) pro Sportart-Gruppe: Einheiten, km, Stunden, Trainingslast,
    Höhenmeter, Schnitt-Puls, Pace beim Laufen, dazu Wochensumme und Notizen.
    sport: Gruppe oder Garmin-Typ wie bei list_activities."""
    return _call("weekly_summary", queries.weekly_summary, weeks=weeks, sport=sport)


@server.tool(annotations=READ_ONLY)
def garmin_profile(source: str | None = None, day: str | None = None, kompakt: bool = True) -> dict:
    """Leistungsprofil aus Garmin Connect als Schnappschuss (einer pro Tag, daraus entsteht die Historie).

    Ohne source: Liste der Quellen. Quellen: lactate_threshold, race_predictions, personal_records,
    heart_rate_zones, endurance_score, hill_score, scheduled_workouts, training_plans,
    running_tolerance (letzte 8 Wochen, täglich) sowie die einmalig geladenen Verläufe
    lactate_threshold_history, race_predictions_history, endurance_score_history,
    running_tolerance_history (wöchentlich). Verläufe kommen standardmäßig verdichtet (Laktatschwelle nur Änderungen
    mit Pace, Prognosen ein Wert pro Woche); kompakt=False liefert die Rohdaten (sehr groß).
    Rohdaten von Garmin (Zeiten in s).
    lactate_threshold hat zusätzlich 'auswertung' mit Schwellen-HF, -Pace und FTP; Achtung, im
    Rohwert steht das Tempo in 0,1 m/s."""
    return _call("garmin_profile", queries.garmin_profile, source=source, day=day, kompakt=kompakt)


@server.tool(annotations=READ_ONLY)
def list_notes(start_date: str | None = None, end_date: str | None = None) -> list | dict:
    """Notizen (Krankheit, Verletzung, Reise, Stress, Sonstiges), optional für einen Zeitraum."""
    return _call("list_notes", queries.list_notes, start_date=start_date, end_date=end_date)


@server.tool(annotations=WRITE)
def add_note(day_from: str, text: str, category: str = "sonstiges", day_to: str | None = None) -> dict:
    """Notiz anlegen, damit Ausreißer in den Daten eingeordnet werden können.

    day_from/day_to im Format YYYY-MM-DD (day_to optional, sonst ein Tag).
    category: krank, verletzt, reise, stress oder sonstiges. Nur anlegen, wenn Bruno es sagt
    oder bestätigt."""
    return _call("add_note", queries.add_note, day_from=day_from, text=text, category=category, day_to=day_to)


@server.tool(annotations=DELETE)
def delete_note(note_id: int) -> dict:
    """Notiz löschen (z. B. bei Tippfehler). Nur auf Brunos Wunsch."""
    return _call("delete_note", queries.delete_note, note_id=note_id)


# --- Tagebuch -----------------------------------------------------------------

@server.tool(annotations=WRITE)
def log_diary(day: str | None = None, activity_id: int | None = None, beine: int | None = None,
              energie: int | None = None, infekt: str | None = None, schmerz: str | None = None,
              schmerz_staerke: int | None = None, kh_g_pro_h: float | None = None,
              fluessigkeit_ml_pro_h: float | None = None, text: str | None = None,
              entry_id: int | None = None, original: str | None = None,
              original_anhaengen: bool = True, zeitpunkt: str | None = None, motivation: int | None = None,
              infekt_grad: int | None = None, schmerzen: list[dict] | None = None,
              kontext: list[str] | None = None, kh_g: float | None = None,
              fluessigkeit_ml: float | None = None, stockwerke_geraet: int | None = None) -> dict:
    """Tagebucheintrag zu dem, was Garmin nicht misst. Eintragen, wenn Bruno es im Chat erzählt.

    original: IMMER mitgeben – Brunos Nachricht(en) dazu im Wortlaut, unverändert und ungekürzt
    (auch Tippfehler, Diktierfehler, Umgangssprache). text ist deine Zusammenfassung, original
    das Rohmaterial. Beim Ergänzen mit entry_id wird original an den vorhandenen Wortlaut
    angehängt (original_anhaengen=False ersetzt ihn, nur zum Korrigieren auf Brunos Wunsch).

    day YYYY-MM-DD (Standard heute; bei activity_id der Tag der Einheit). Mehrere Einträge pro Tag.
    zeitpunkt: morgens | nach_einheit | tagsueber | abends – worauf sich Beine/Energie beziehen.
      Ohne Angabe: mit activity_id nach_einheit, sonst aus der Uhrzeit (bis 10 Uhr morgens, ab 18 Uhr
      abends). Ein Morgengefühl, das Bruno erst nach dem Lauf erzählt, ist zeitpunkt=morgens ohne
      activity_id; das Gefühl nach dem Lauf ein eigener Eintrag mit activity_id.
    beine 1 (frisch) … 5 (sehr schwer); energie 1 (leer) … 5 (top); motivation 1 (null Bock) … 5
      (heiß drauf) – getrennt von Energie, z. B. "fit, aber keine Lust" = energie 4, motivation 2.
    infekt_grad 0 kein, 1 leicht, 2 deutlich, 3 krank; infekt: Symptome als Text.
    schmerzen: Liste [{ort, seite, staerke, art}] – ort aus achillessehne, wade, schienbein,
      sprunggelenk, fuss, ferse, zehen, knie, oberschenkel_vorne, hamstrings, adduktoren, hueftbeuger,
      huefte, leiste, gesaess, it_band, ruecken_unten, ruecken_oben, nacken, schulter, brust, bauch,
      ellbogen, unterarm, handgelenk, hand, kopf, sonstiges; seite links | rechts | beidseits;
      staerke 0–10 (Pflicht, sonst nachfragen; nicht aus "leicht" raten); art kurz (steif, ziehend,
      stechend, Muskelkater, verspannt). schmerz/schmerz_staerke (Freitext) nur noch für Altes.
    kontext: feste Stichworte – sauna, reise, spaet_ins_bett, alkohol, koffein_spaet, viel_gegessen,
      wenig_gegessen, carb_loading, stress_arbeit, stress_privat, kraft_ausgefallen, kraft_hart,
      kungfu_ausgefallen, kungfu_hart, dehnen, massage, nass, laub, glatt, matsch, trail, laufband,
      winterkleidung, neue_schuhe, neue_ausruestung, puls_handgelenk, puls_oberarm. Wetter nicht
      eintragen (kommt automatisch); Untergrund (nass, laub, glatt) schon.
    kh_g / fluessigkeit_ml: Gesamtmenge während der Einheit; g/h bzw. ml/h rechnet der Server aus der
      Dauer. kh_g_pro_h / fluessigkeit_ml_pro_h nur, wenn Bruno selbst pro Stunde angibt.
    stockwerke_geraet: Treppe im Studio, Stockwerke laut Gerät (zum Abgleich mit Garmins Schätzung).
    text: alles Weitere. Mit entry_id wird ein Eintrag ergänzt bzw. geändert (nur angegebene Felder;
    schmerzen und kontext werden dabei ersetzt, nicht ergänzt).
    Die Antwort enthält 'nachfragen', wenn Pflichtangaben fehlen. Lob oder Kritik zu Berichten:
    report_feedback statt Tagebuch."""
    return _call("log_diary", queries.log_diary, day=day, activity_id=activity_id, beine=beine,
                 energie=energie, infekt=infekt, schmerz=schmerz, schmerz_staerke=schmerz_staerke,
                 kh_g_pro_h=kh_g_pro_h, fluessigkeit_ml_pro_h=fluessigkeit_ml_pro_h, text=text,
                 entry_id=entry_id, original=original, original_anhaengen=original_anhaengen,
                 zeitpunkt=zeitpunkt, motivation=motivation, infekt_grad=infekt_grad, schmerzen=schmerzen,
                 kontext=kontext, kh_g=kh_g, fluessigkeit_ml=fluessigkeit_ml,
                 stockwerke_geraet=stockwerke_geraet)


@server.tool(annotations=READ_ONLY)
def list_diary(start_date: str | None = None, end_date: str | None = None) -> list | dict:
    """Tagebucheinträge eines Zeitraums (Standard: letzte 28 Tage), mit Brunos Wortlaut (original)."""
    return _call("list_diary", queries.list_diary, start_date=start_date, end_date=end_date)


@server.tool(annotations=DELETE)
def delete_diary(entry_id: int) -> dict:
    """Tagebucheintrag löschen (z. B. Fehleintrag). Nur auf Brunos Wunsch."""
    return _call("delete_diary", queries.delete_diary, entry_id=entry_id)


# --- Coaching -----------------------------------------------------------------

@server.tool(annotations=READ_ONLY)
def get_plan() -> dict:
    """Brunos aktueller Trainingsplan (Text, neueste Version), heutiger Wochentag und Wettkämpfe
    mit Abstand in Tagen/Wochen, dazu das Coach-Briefing (Feld 'briefing': Persönlichkeit, roter
    Faden, Trainingsphilosophie, Bewertung, Grundsätze). Vor jedem Bericht lesen; das Briefing gilt
    für alle Coach-Aufgaben und geht abweichenden Formulierungen im Plan vor."""
    return _call("get_plan", queries.get_plan)


@server.tool(annotations=READ_ONLY)
def get_briefing(versions: int = 10) -> dict:
    """Coach-Briefing (gemeinsam für alle Coach-Aufgaben) mit Stand, Version und den letzten
    Änderungen samt Grund. Der Text steht auch in get_plan (Feld 'briefing')."""
    return _call("get_briefing", queries.get_briefing, versions=versions)


@server.tool(annotations=WRITE)
def set_briefing(text: str, grund: str | None = None) -> dict:
    """Coach-Briefing als Markdown speichern (vollständiger Text, ersetzt das bisherige; alte
    Versionen bleiben in coach_briefing erhalten). grund: kurz, warum (z. B. "Supervision 13.01.").
    Erscheint im HA-Dashboard im Coach-Tab. Nur auf Brunos Wunsch oder nach seiner Bestätigung,
    typischerweise in der monatlichen Coach-Supervision."""
    return _call("set_briefing", queries.set_briefing, text=text, grund=grund)


@server.tool(annotations=WRITE)
def set_plan(text: str) -> dict:
    """Trainingsplan als Text speichern (Markdown). Ersetzt den bisherigen Plan; alte Versionen
    bleiben in der Tabelle coach_plan erhalten. Immer den vollständigen Plan schicken, nicht nur
    die Änderung. Nur auf Brunos Wunsch oder nach seiner Bestätigung."""
    return _call("set_plan", queries.set_plan, text=text)


@server.tool(annotations=WRITE)
def set_race(day: str, name: str, sport: str | None = None, distance_km: float | None = None,
             priority: str | None = None, status: str = "geplant", note: str | None = None,
             race_id: int | None = None) -> dict:
    """Wettkampf anlegen oder (mit race_id) ändern. day im Format YYYY-MM-DD.
    priority: A (Hauptziel), B, C. status: geplant, abgesagt, erledigt."""
    return _call("set_race", queries.set_race, day=day, name=name, sport=sport, distance_km=distance_km,
                 priority=priority, status=status, note=note, race_id=race_id)


@server.tool(annotations=DELETE)
def delete_race(race_id: int) -> dict:
    """Wettkampf löschen (bei Fehleintrag). Abgesagte Rennen lieber mit status=abgesagt behalten."""
    return _call("delete_race", queries.delete_race, race_id=race_id)


@server.tool(annotations=READ_ONLY)
def pending_reports(days: int = 2) -> dict:
    """Was ist noch nicht besprochen: Einheiten der letzten `days` Tage ohne Trainingsbericht
    (Atemübungen ausgenommen), ob Morgen- und Abendbericht für heute fehlen, ob der Wochen- und
    Monatsrückblick für den fälligen Zeitraum fehlt, letzter Sync."""
    return _call("pending_reports", queries.pending_reports, days=days)


@server.tool(annotations=WRITE)
def save_report(kind: str, summary: str, activity_id: int | None = None, day: str | None = None,
                period: str | None = None, ersetzen: bool = False, bewertung: str | None = None,
                schluessel: bool | None = None, bewertung_grund: str | None = None,
                ausreisser: bool | None = None, prognose: str | None = None,
                prognose_treffer: str | None = None) -> dict:
    """Bericht vermerken. kind: morgen, training (braucht activity_id), abend, woche oder monat.
    period: '2026-W44' bzw. '2026-10' (Standard: der fällige Zeitraum wie in pending_reports).
    Pro Aktivität bzw. Zeitraum nur einmal; ersetzen=True überschreibt den vorhandenen Bericht
    (Zeitraum, Einheit bzw. letzter Bericht der Art an diesem Tag).

    summary erscheint im Home-Assistant-Dashboard (Markdown-Karte). Die Kennzahlen (Bereitschaft,
    HRV, Ruhepuls, Schlaf, Body Battery) zeigt die Karte selbst live aus den Sensoren – deshalb
    KEINE Tabelle und keine Zahlenkolonnen, nur die Einschätzung. Immer schlankes Markdown, auf
    Deutsch, keine englischen Codes (LOW, STRAINED_4):
      morgen/abend:
        ### <Ampel 🟢/🟡/🟠/🔴> <Kernaussage in wenigen Worten>
        **Einordnung:** 1–2 Sätze, warum (Zahlen nur, wenn sie die Aussage tragen).
        **Heute** (abends: **Morgen**) – 2–4 Stichpunkte mit konkreten Vorgaben (Dauer, HF, Pace)
        optional **Ausblick** – 1–2 Stichpunkte
      training:
        ### <Emoji> <Einheit – Bewertung in wenigen Worten>
        **Bewertung:** 1–2 Sätze. **Mitnehmen** – 1–3 Stichpunkte.
      woche/monat:
        ### <Ampel> <Zeitraum – Kernaussage>
        Abschnitte als Stichpunkte: **Umfang & Last** (Kernzahlen gegen Vorperiode, knapp),
        **Erholung**, **Highlights**, **Probleme**, **Plan gegen Ist**, **Fokus nächste Woche bzw.
        nächster Monat**, **Beim nächsten Rückblick prüfen**. Ausführlich genug, dass der nächste
        Rückblick darauf aufbaut (bis ca. 2000 Zeichen).

    Nur bei kind=training: bewertung = uebererfuellt (⏫ genailt), erfuellt (✅ solide Mitte),
    gekuerzt (◐ gescheit gekürzt/abgebrochen oder HF-Band bzw. Pace knapp verfehlt) oder verfehlt (❌);
    mehr/härter als vorgegeben ist kein ⏫, sondern ausreisser=True. schluessel = True nur für
    Qualitätseinheiten (Schwelle, Berg, Long Run, Hyrox, Samstagsblock als eine Einheit – bei mehreren
    Teilen nur den letzten Teil), sonst False; bewertung_grund = ein kurzer Satz gegen die Vorgabe.
    prognose = die Preis-Prognose aus dem Morgen-/Abendbericht (kurz), prognose_treffer = getroffen,
    unterschaetzt (Bruno konnte mehr) oder ueberschaetzt (es hat mehr gekostet). Immer mitgeben."""
    return _call("save_report", queries.save_report, kind=kind, summary=summary, activity_id=activity_id,
                 day=day, period=period, ersetzen=ersetzen, bewertung=bewertung, schluessel=schluessel,
                 bewertung_grund=bewertung_grund, ausreisser=ausreisser, prognose=prognose,
                 prognose_treffer=prognose_treffer)


@server.tool(annotations=WRITE)
def set_bewertung(bewertung: str | None = None, activity_id: int | None = None, day: str | None = None,
                  einheit: str | None = None, schluessel: bool | None = None, grund: str | None = None,
                  quelle: str = "coach", loeschen: bool = False, ausreisser: bool | None = None,
                  prognose: str | None = None, prognose_treffer: str | None = None) -> dict:
    """Bewertung einer Einheit gegen die Vorgabe setzen oder korrigieren (Brunos 30/40/30-Regel).
    bewertung: uebererfuellt (⏫ genailt), erfuellt (✅ solide Mitte), gekuerzt (◐ gescheit gekürzt/
    abgebrochen oder Band/Pace knapp verfehlt), verfehlt (❌); bei einer bestehenden Bewertung optional,
    dann ändern sich nur die übrigen Felder. ausreisser: mehr/härter als vorgegeben. prognose /
    prognose_treffer (getroffen, unterschaetzt, ueberschaetzt): Preis-Prognose und Abgleich. Mit activity_id für eine aufgezeichnete Einheit; ohne activity_id mit day + einheit
    für eine ausgefallene Schlüsseleinheit (z. B. Parkrun ausgelassen). schluessel: zählt für die Quote.
    quelle: coach, oder bruno, wenn Bruno die Bewertung selbst nennt oder korrigiert. loeschen=True
    entfernt die Bewertung. Nur Einheiten ab 01.11.2026 bewerten (vorher gab es keine Vorgaben)."""
    return _call("set_bewertung", queries.set_rating, bewertung=bewertung, activity_id=activity_id, day=day,
                 einheit=einheit, schluessel=schluessel, grund=grund, quelle=quelle, loeschen=loeschen,
                 ausreisser=ausreisser, prognose=prognose, prognose_treffer=prognose_treffer)


@server.tool(annotations=READ_ONLY)
def review_data(kind: str = "woche", period: str | None = None) -> dict:
    """Alles für einen Rückblick in einem Abruf. kind: woche oder monat; period: '2026-W44' bzw.
    '2026-10' (Standard: am Sonntag die laufende Woche, sonst die letzte; Monat ab dem 28. der
    laufende, sonst der Vormonat).
    Enthält: Umfang je Sportart mit Vorperiode, Laufen (km, längster Lauf, Höhenmeter),
    Schlüsseleinheiten (hart/lang mit Pace, Puls, Last, RPE), Erholung (Bereitschaft, HRV gegen
    Basis, Ruhepuls, Schlaf, Last, VO2max) mit Vorperiode, Tagebuch, Notizen, Berichte des
    Zeitraums, letzter Rückblick derselben Art, Trainingsplan und kommende Wettkämpfe.
    Woche: Tagesübersicht; Monat: Übersicht je Woche."""
    return _call("review_data", queries.review_data, kind=kind, period=period)


@server.tool(annotations=READ_ONLY)
def jahres_historie(jahr: int | None = None, bis_kw: int | None = None) -> dict:
    """Wochenwerte eines Jahres (Standard: laufendes Jahr) für Jahresvergleiche, Daten ab 2022.
    Je Kalenderwoche: HRV mit Basisbereich, Ruhepuls, Gewicht, Bereitschaft, Body Battery, VO2max,
    Schlaf pro Nacht (Dauer, Bedarf, Phasen, Schlafwert), Laufen (km, Stunden, Pace, längster Lauf,
    Höhenmeter Lauf und Treppe, Formmarker Pace bei HF 138) und HF-Zonen-Minuten je Sportgruppe.
    Dazu die Jahresbilanz bis bis_kw (Standard: letzte Woche mit Daten), das Vorjahr bis zur gleichen
    Kalenderwoche und das ganze Vorjahr. Berechnet nach jedem vollen Sync."""
    return _call("jahres_historie", history.year_report, jahr=jahr, bis_kw=bis_kw)


@server.tool(annotations=WRITE)
def report_feedback(text: str, report_id: int | None = None, activity_id: int | None = None,
                    kind: str | None = None, day: str | None = None) -> dict:
    """Brunos Rückmeldung zu einem Coach-Bericht speichern (was gefallen hat, was fehlt, was falsch
    war, Wünsche zur Auswertung). Gehört nicht ins Tagebuch. Bericht über report_id, activity_id
    (Trainingsbericht) oder kind + day (Standard heute, neuester Bericht). Mehrere Rückmeldungen
    werden mit Zeitstempel angehängt; list_reports zeigt sie."""
    return _call("report_feedback", queries.report_feedback, text=text, report_id=report_id,
                 activity_id=activity_id, kind=kind, day=day)


@server.tool(annotations=READ_ONLY)
def list_reports(days: int = 14, kind: str | None = None) -> list | dict:
    """Frühere Coach-Berichte (Kurzfassung) der letzten `days` Tage, optional nur eine Art."""
    return _call("list_reports", queries.list_reports, days=days, kind=kind)


def _sync_now(mode: str) -> dict:
    mode = (mode or "schnell").strip().lower()
    if mode not in ("schnell", "voll"):
        raise ValueError("mode muss 'schnell' oder 'voll' sein")
    if not scheduler.worker_ready.is_set():
        raise RuntimeError("Sammler läuft noch nicht (Anmeldung bei Garmin oder Backfill läuft)")
    result = scheduler.request(mode, timeout_s=150 if mode == "voll" else 90)
    if result is None:
        return {"status": "läuft noch", "hinweis": "Ergebnis kam nicht rechtzeitig; data_overview zeigt den Stand."}
    return {"status": "fehler" if "fehler" in result else "ok", **result}


@server.tool(annotations=WRITE)
async def sync_now(mode: str = "schnell") -> dict:
    """Daten sofort von Garmin holen und warten, bis sie da sind.
    mode=schnell: nur neue Aktivitäten (plus FIT-Auswertung und Tageswerte von heute), wenige Sekunden.
    mode=voll: alle Tageswerte der letzten Tage, Aktivitäten und Profil-Schnappschüsse, ca. 1 min.
    Nur nutzen, wenn eine erwartete Einheit oder heutige Werte fehlen."""
    return await asyncio.to_thread(_call, "sync_now", _sync_now, mode=mode)


@server.tool(annotations=READ_ONLY)
def describe_schema() -> dict:
    """Tabellen und Spalten der Datenbank, als Grundlage für query_sql."""
    return _call("describe_schema", queries.schema)


@server.tool(annotations=READ_ONLY)
def query_sql(sql: str) -> dict:
    """Freie, rein lesende SQL-Abfrage (SQLite, nur SELECT/WITH, max. 2000 Zeilen, 15 s).

    Wichtige Tabellen: fit_sessions (pro Einheit), fit_laps (pro Runde), fit_records
    (Sekundenwerte, t = Sekunden seit Start), activities (data = Garmin-JSON), daily_raw
    (Tageswerte als JSON, mit json_extract auslesbar; source 'health_status' = Garmin Health Status),
    garmin_snapshots, notes, coach_plan, coach_briefing, races, coach_reports, sync_log, mcp_log.
    Ab 0.15: activity_detail (Garmin-Detailwerte je Einheit als JSON, z. B. beginPotentialStamina,
    impactLoad, directWorkoutComplianceScore), power_history (ftp_w, w_kg je Tag), intraday_raw
    (Rohkurven hr/stress), intraday_day (Stundenwerte und Marker als JSON), fit_splits, fit_rr
    (RR-Intervalle in ms), fit_dfa (DFA-α1 je 2-min-Fenster); fit_records hat lat, lon, perf_cond,
    stamina_pot, stamina_avail; fit_sessions vt1_hr/vt1_speed/vt1_power, perf_cond_*, stamina_*.
    Funktionen sport_gruppe(type_key, fit_sport) und treppen_hm(a.data) (Höhenmeter einer
    Treppen-Einheit). Erst describe_schema aufrufen, wenn Spalten unklar sind.
    """
    return _call("query_sql", queries.run_sql, sql=sql)


# --- Zusatzdaten (0.15) ---------------------------------------------------------

@server.tool(annotations=READ_ONLY)
def tagesverlauf(day: str | None = None, days: int = 1) -> dict:
    """Tagesverlauf von Puls und Stress (Standard: heute; days bis 31, endet an `day`).
    Je Tag Stundenwerte [stunde, hf_avg, hf_min, hf_max, stress_avg, stress_max, body_battery] und Marker:
    wach (HF-Minimum, Stress-Schnitt, Minuten hoher Stress/Ruhe ohne Schlaf und Einheiten), schlaf (HF),
    abend (2 h vor dem Einschlafen) und erholung_nach_einheiten (HF 30/60/120 min nach dem Ende).
    Für Fragen wie "Wie war der Tag, wie hat mein Puls reagiert?" – Kontext, keine Trainingsvorgabe;
    Garmins Stresswert nicht überbewerten."""
    return _call("tagesverlauf", queries.tagesverlauf, day=day, days=days)


@server.tool(annotations=READ_ONLY)
def schwellen_verlauf(wochen: int = 26) -> dict:
    """Schwellen und Laufleistung je Woche: FTP Laufen und W/kg (Garmin), VT1/VT2 aus DFA-α1
    (Median der Läufe mit RR-Intervallen), Leistungszustand am Ende der Läufe, Laktatschwellen-HF
    (Garmin). Für Trends der aeroben Schwelle und der Laufleistung."""
    return _call("schwellen_verlauf", queries.schwellen_verlauf, wochen=wochen)


# --- Erkunden ------------------------------------------------------------------

@server.tool(annotations=READ_ONLY)
def fit_inspect(activity_id: int, message: str | None = None, limit: int = 3) -> dict:
    """Was steht wirklich in einer FIT-Datei? Ohne message: alle Nachrichtentypen mit Anzahl,
    Feldnamen, unbekannte Felder (unknown_*, mit Beispielwert) und Entwicklerfelder (Connect IQ).
    Mit message (z. B. 'hrv', 'record', 'session', 'split'): die ersten `limit` Nachrichten komplett.
    Zum Prüfen neuer Datenquellen; die Auswertung selbst steht in fit_sessions/fit_laps/fit_records."""
    return _call("fit_inspect", probe.fit_inspect, activity_id=activity_id, message=message,
                 limit=max(1, min(limit, 20)))


@server.tool(annotations=READ_ONLY)
async def garmin_probe(method: str, args: dict | None = None) -> dict:
    """Rohabruf aus Garmin Connect über die garminconnect-Bibliothek, nur lesende Methoden (get_*),
    z. B. method='get_health_status_range', args={'start': '2026-12-01', 'end': '2026-12-09'}.
    Zum Erkunden neuer Datenquellen; nichts wird gespeichert."""
    return await asyncio.to_thread(_call, "garmin_probe", probe.garmin_probe, method=method, args=args)


# --- StepMill ------------------------------------------------------------------

class _Conn:
    def __init__(self, conn):
        self.conn = conn


def _set_floors(activity_id: int, stockwerke: int | None = None, hoehenmeter: float | None = None,
                nur_hoehenmeter: bool = False) -> dict:
    with workouts._client_lock:
        conn = sqlite3.connect(str(queries.DB_FILE), timeout=30)
        try:
            store = _Conn(conn)
            stepmill.init(store)
            g = workouts._garmin()
            if nur_hoehenmeter or hoehenmeter is not None:
                if stockwerke is not None:
                    raise ValueError("Entweder Stockwerke oder Höhenmeter, nicht beides in einem Aufruf")
                return stepmill.set_elevation_manual(g, store, activity_id, hoehenmeter)
            return stepmill.set_floors_manual(g, store, activity_id, stockwerke)
        finally:
            conn.close()


@server.tool(annotations=WRITE)
async def set_floors(activity_id: int, stockwerke: int | None = None, hoehenmeter: float | None = None,
                     nur_hoehenmeter: bool = False) -> dict:
    """Stockwerke ODER Höhenmeter einer Treppen-Einheit in Garmin Connect eintragen (wie Brunos Bearbeiten
    von Hand). Stockwerke: Für Einheiten der StepMill-App passiert das nach jedem Sync automatisch (nur wenn
    Connect 0 hat, ab 28.11.2026 13:00); dieses Werkzeug ist zum Korrigieren und überschreibt auch vorhandene
    Werte. Ohne `stockwerke` gilt der Wert aus der FIT-Datei (Entwicklerfeld `stockwerke`).
    Höhenmeter (Anstieg, elevationGain): `hoehenmeter` in Metern angeben, oder `nur_hoehenmeter=True` für
    `hm_gesamt` aus der FIT-Datei. Stockwerke bleiben dabei unberührt. Auch das macht der Sync automatisch
    (gleiche Regeln wie bei den Stockwerken); von Hand nur zum Korrigieren.
    Ergebnis: status ok | nicht_uebernommen, vorher, nachher. Nur nach Brunos Zustimmung."""
    return await asyncio.to_thread(_call, "set_floors", _set_floors, activity_id=activity_id,
                                   stockwerke=stockwerke, hoehenmeter=hoehenmeter,
                                   nur_hoehenmeter=nur_hoehenmeter)


# --- Trainings auf die Uhr ------------------------------------------------------

@server.tool(annotations=WRITE)
async def create_workout(day: str, name: str, schritte: list[dict], beschreibung: str | None = None,
                         vorschau: bool = False, ersetzen: bool = False) -> dict:
    """Strukturiertes Lauftraining in Garmin Connect anlegen und auf `day` (YYYY-MM-DD, heute bis
    +60 Tage) einplanen. Die Uhr lädt es beim nächsten Sync; Bruno sieht dann Schritte, Pace- und
    HF-Alarme. Name kurz und sprechend, z. B. "Schwelle 4×10" (wird so angezeigt); die Beschreibung
    bekommt automatisch die Markierung [garmin-coach].

    Brunos Vorlieben: Ein- und Auslaufen als bis_taste (er läuft ~15 min nach Gefühl und drückt
    die Runden-Taste), Pace-Bereich mit Spielraum (Schwelle 3:55-4:15 statt 4:00-4:10), KEIN
    HF-Ziel (die HF-Warnungen stören ihn), Trabpausen ohne Ziel. Nur Qualitätseinheiten schicken,
    keine lockeren Läufe, und nur nach Brunos Zustimmung.

    schritte: Liste von Schritten, jeder mit
      typ: aufwaermen | lauf | intervall | erholung | pause | abwaermen
      genau eins von: dauer_min (Zahl) | distanz_km (Zahl) | bis_taste (true)
      optional: pace "4:00-4:10" (min/km, Bereich oder Einzelwert ±5 s), hf "150-160" (bpm)
                oder hf_zone 1–5, hinweis (kurzer Text, erscheint auf der Uhr)
      Mit pace und hf zugleich: Pace ist Hauptziel, HF Zweitziel.
    Wiederholung: {"wiederholen": 4, "schritte": [...], "letzte_pause_weglassen": true}
    Beispiel Schwelle: [{"typ":"aufwaermen","bis_taste":true,"hinweis":"ca. 15 min locker"},
      {"wiederholen":4,"schritte":[{"typ":"intervall","dauer_min":10,"pace":"3:55-4:15"},
                                   {"typ":"erholung","dauer_min":2}]},
      {"typ":"abwaermen","bis_taste":true,"hinweis":"ca. 15 min locker"}]

    vorschau=True: nur prüfen und anzeigen, nichts an Garmin senden.
    Gleicher Name am selben Tag schon geplant: Status schon_vorhanden; ersetzen=True löscht das alte
    Coach-Training und legt es neu an. Vorgaben aus dem Morgenbericht übernehmen, nicht erfinden."""
    return await asyncio.to_thread(_call, "create_workout", workouts.create, day=day, name=name,
                                   schritte=schritte, beschreibung=beschreibung, vorschau=vorschau,
                                   ersetzen=ersetzen)


@server.tool(annotations=READ_ONLY)
async def list_workouts(start_date: str | None = None, end_date: str | None = None) -> dict:
    """Geplante Trainings im Garmin-Kalender (Standard: heute bis +13 Tage), live von Garmin.
    Enthält auch Trainings von Bruno oder anderen Apps (von_coach=false), mit Schritten als Text."""
    return await asyncio.to_thread(_call, "list_workouts", workouts.list_scheduled,
                                   start_date=start_date, end_date=end_date)


@server.tool(annotations=DELETE)
async def delete_workout(workout_id: int) -> dict:
    """Training des Coaches aus Garmin Connect löschen (Vorlage und Termin). Trainings ohne
    Markierung [garmin-coach] (Brunos eigene, andere Apps) werden abgelehnt."""
    return await asyncio.to_thread(_call, "delete_workout", workouts.delete, workout_id=workout_id)


async def serve() -> None:
    import uvicorn

    logging.getLogger("mcp").setLevel(logging.WARNING)
    app = server.streamable_http_app(
        streamable_http_path=PATH,
        json_response=True,
        stateless_http=True,
        # Zugriff kommt nur über das interne HA-Netz bzw. den Webhook; Host-Prüfung würde
        # die interne Adresse des Add-ons ablehnen.
        transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False),
        host="0.0.0.0",
    )
    # Sensoren für die HA-Integration (nur intern erreichbar, nicht über den Webhook)
    from starlette.responses import JSONResponse
    from starlette.routing import Route

    import ha_state

    async def ha_state_endpoint(request):
        try:
            data = await asyncio.to_thread(ha_state.build)
            data["version"] = VERSION
            return JSONResponse(data)
        except Exception as e:  # HA soll eine klare Meldung bekommen statt eines Abbruchs
            log.exception("Sensoren für HA nicht erzeugt")
            return JSONResponse({"fehler": str(e)}, status_code=500)
        finally:
            memtrim.request()  # HA fragt alle 10 min ab

    app.router.routes.append(Route(STATE_PATH, ha_state_endpoint, methods=["GET"]))
    log.info("MCP-Server %s startet auf Port %d (Pfad %s, Sensoren %s)", VERSION, PORT, PATH, STATE_PATH)
    # Kein Zugriffsprotokoll pro Anfrage; die Werkzeugaufrufe protokollieren wir selbst.
    config = uvicorn.Config(app, host="0.0.0.0", port=PORT, access_log=False, log_level="warning")
    await uvicorn.Server(config).serve()

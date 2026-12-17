# Garmin Coach

Speichert deine Garmin-Daten lokal auf deinem Home Assistant:

- alle Aktivitäten als Original-**FIT-Dateien**
- tägliche Health-Werte: HRV, Ruhepuls, Schlaf, Body Battery, Stress, Trainingsbereitschaft, Trainingsstatus, VO2max

## Speicherort

```
/share/garmin-coach/
├── garmin.db          SQLite-Datenbank (Tageswerte, Aktivitäten, Sync-Protokoll)
└── fit/<Jahr>/…fit    FIT-Dateien, nach Jahr sortiert
```

Die Daten werden nie gelöscht. Der Ordner liegt im Backup von Home Assistant, wenn du "Share" mitsicherst.

## Tabellen in `garmin.db`

| Tabelle | Inhalt |
|---|---|
| `daily_raw` | Tageswerte von Garmin als Rohdaten (HRV, Schlaf, Ruhepuls, Body Battery, Stress, Trainingsbereitschaft, Trainingsstatus, VO2max, Gewicht als Quelle `weight`) |
| `activities` | Aktivitätsliste von Garmin mit Pfad zur FIT-Datei |
| `fit_sessions` | Gesamtwerte pro Einheit aus der FIT-Datei plus berechnete Werte |
| `fit_laps` | Werte pro Runde, inklusive Rundentyp, Workout-Schritt und Zieltempo |
| `fit_records` | Sekundenwerte: Puls, Tempo, Distanz, Höhe, Kadenz, Leistung, Laufdynamik, Atmung, Temperatur |
| `fit_workout_steps` | Schritte eines geplanten Trainings mit Zielvorgaben |
| `fit_lengths` | Schwimmbahnen |
| `fit_sets` | Sätze (Kraft, HIIT) |
| `fit_errors` | FIT-Dateien, die sich nicht auswerten ließen |
| `garmin_snapshots` | Täglicher Schnappschuss: Laktatschwelle, Wettkampfprognosen, Bestzeiten, Pulszonen, Endurance-/Hill-Score, Running Tolerance, geplante Trainings, Trainingspläne |
| `notes` | Notizen zu Krankheit, Verletzung, Reise, Stress |
| `coach_plan` | Trainingsplan als Text, jede Änderung eine neue Version |
| `races` | Wettkämpfe mit Datum, Distanz, Priorität, Status |
| `coach_reports` | Berichte des Coaches (Morgen, Training, Abend, Woche, Monat) mit Kurzfassung, Zeitraum und Brunos Rückmeldung (`feedback`) |
| `diary` | Trainingstagebuch: Zeitpunkt (morgens, nach_einheit, tagsueber, abends), Beine, Energie, Motivation, Infekt (Grad 0–3 und Text), Schmerzen als JSON-Liste mit fester Körperstelle, Seite und Stärke, Kontext-Stichworte, Verpflegung (Gesamtmenge und pro Stunde), Treppen-Stockwerke laut Gerät, Zusammenfassung (`text`) und Brunos Eingabe im Wortlaut (`original`) |
| `activity_weather` | Wetter je Einheit draußen: Temperatur (Mittel, Spanne, gefühlt), Luftfeuchte, Wind, Böen, Niederschlag, Schnee, Wetterlage, Extremwetter; aus Open-Meteo-Stundenwerten und der Garmin-Wetterstation, Rohdaten in `garmin`/`openmeteo` |
| `activity_detail` | Ab 0.15: Detailwerte je Einheit aus Garmin Connect (summaryDTO als JSON): Stamina Start/Ende/Minimum, Impact Load, Workout-Erfüllung, RPE/Gefühl, min. HF |
| `power_history` | Ab 0.15: FTP Laufen (W) und W/kg je Tag seit 2022 |
| `intraday_raw` | Ab 0.15: Tagesverlauf als Rohdaten: `hr` (Puls alle 2 min), `stress` (alle 3 min, mit Body Battery) |
| `intraday_day` | Ab 0.15: daraus je Tag Stundenwerte und Marker (wach, Schlaf, Abend, Erholung nach Einheiten) |
| `fit_splits` | Ab 0.15: Abschnitte der Uhr (Lauf/Geh/Steig, Intervalle) |
| `fit_rr`, `fit_dfa` | Ab 0.15: RR-Intervalle (ms) und DFA-α1 je 2-min-Fenster (nur mit Brustgurt und „HFV aufzeichnen“) |
| `probe_results` | Ergebnisse der Erkundungsaufträge (`probe_jobs.json`) |
| `mcp_log` | Protokoll der Abfragen von Claude (90 Tage) |
| `sync_log` | Protokoll der Sync-Läufe (`kind`: voll oder schnell) |

### Einheiten

- Tempo in m/s, Distanz in m, Zeiten in s
- Kadenz beim Laufen in Schritten pro Minute, beim Radfahren in Umdrehungen pro Minute
- Schrittlänge und vertikale Bewegung in mm, Bodenkontaktzeit in ms

### Berechnete Werte (`fit_sessions`)

| Spalte | Bedeutung |
|---|---|
| `efficiency` | Meter pro Minute je Herzschlag, nur Bewegungszeit |
| `decoupling_pct` | Pa:HR-Drift: Effizienzverlust von der ersten zur zweiten Hälfte. Unter ~5 % gilt als gute aerobe Ausdauer. Nur bei gleichmäßigen Läufen aussagekräftig. |
| `speed_cv_pct` | Tempo-Schwankung. Hoch bei Intervallen, dann ist die Drift nicht aussagekräftig. |
| `target_hit_pct`, `target_laps` | Anteil der Belastungsrunden im Zieltempo-Bereich eines geplanten Trainings |
| `hr_recovery_60s` | Mittlerer Pulsabfall in den ersten 60 s der Trabpausen |
| `perf_cond_start/end/min/max` | Ab 0.15: Leistungszustand (Performance Condition) der Fenix, erster/letzter/kleinster/größter Wert |
| `stamina_start/end/min`, `impact_load` | Ab 0.15: Stamina in % und Impact Load aus der FIT-Datei |
| `rr_beats`, `rr_artifact_pct`, `dfa_windows`, `dfa_alpha1_median` | Ab 0.15: RR-Intervalle und DFA-α1 |
| `vt1_hr/speed/power`, `vt2_hr/speed/power`, `vt1_r2` | Ab 0.15: geschätzte aerobe (α1 = 0,75) und anaerobe Schwelle (α1 = 0,50), Güte der Anpassung |

Ab Parser-Version 2 hat `fit_records` zusätzlich `lat`, `lon` (Grad), `perf_cond`, `stamina_pot`,
`stamina_avail`. Nach dem Update werden alle FIT-Dateien im Hintergrund neu ausgewertet (neueste zuerst).

**RR-Intervalle aufzeichnen:** Die Fenix speichert Herzschlag-Abstände nur, wenn in den Einstellungen
der Uhr die HFV-Aufzeichnung („HFV aufzeichnen“ bzw. „Log HRV“) aktiviert ist, und brauchbar nur mit
Brustgurt (HRM Pro Plus). Mit optischem Sensor am Arm wird DFA-α1 nicht berechnet.

## Trainings auf die Uhr (ab 0.9.0)

Claude kann über `create_workout` strukturierte Laufeinheiten in Garmin Connect anlegen und
einplanen. Die Fenix lädt sie beim nächsten Sync (Garmin-Connect-App am Handy). Trainings des Coaches
tragen `[garmin-coach]` in der Beschreibung; nur diese darf er löschen oder ersetzen. `list_workouts` zeigt alle geplanten
Trainings im Garmin-Kalender.

## Claude anbinden (MCP)

Ab Version 0.3.0 kann Claude deine Daten direkt abfragen, nur lesend.

1. Add-on auf 0.3.0 aktualisieren und starten.
2. Im Protokoll erscheint der Hinweis, Home Assistant **einmal komplett neu zu starten**
   (Einstellungen → System → oben rechts → Neu starten). Das ist nötig, damit HA die
   Integration "Garmin Coach MCP" lädt.
3. Nach dem Neustart richtet das Add-on die Integration selbst ein. Nach spätestens zwei
   Minuten steht im Protokoll die **URL für den Claude-Connector**:
   `https://<deine-ha-adresse>/api/webhook/garmin_coach_...`
4. Auf claude.ai unter **Anpassen → Konnektoren → + → Benutzerdefinierten Konnektor
   hinzufügen** einen Connector "Garmin Coach" mit dieser URL anlegen und verbinden.

Unter Einstellungen → Geräte & Dienste erscheint die Integration "Garmin Coach MCP".
Die Warnung im HA-Protokoll, dass eine benutzerdefinierte Integration nicht getestet ist,
ist normal.

**Die URL ist geheim.** Wer sie kennt, kann deine Trainings- und Gesundheitsdaten lesen.

### Werkzeuge für Claude

| Werkzeug | Inhalt |
|---|---|
| `data_overview` | Datenstand, Zeiträume, Sportarten, letzter Sync |
| `list_activities` | Einheiten mit Kernwerten, filterbar nach Zeitraum und Sportart |
| `get_activity` | Alle Details einer Einheit inkl. Runden, Workout-Schritten, Bahnen, Sätzen, Zusatzwerten aus Garmin Connect |
| `get_activity_timeseries` | Verläufe (z. B. Pulskurve) in wählbarer Auflösung |
| `daily_metrics` | HRV, Ruhepuls, Schlaf (mit Nickerchen und Schlafbedarf), Hauttemperatur, Body Battery, Stress, Bereitschaft morgens/abends, Trainingsstatus, VO2max, Notizen |
| `readiness_detail` | Alle Bereitschafts-Einträge eines Tages mit Anlass und Einheiten |
| `weekly_summary` | Wochenumfänge pro Sportart-Gruppe mit Wochensumme und Notizen |
| `garmin_profile` | Laktatschwelle, Wettkampfprognosen, Bestzeiten, Pulszonen, geplante Trainings |
| `add_note`, `list_notes`, `delete_note` | Notizen anlegen, anzeigen, löschen |
| `log_diary`, `list_diary`, `delete_diary` | Trainingstagebuch: eintragen bzw. ergänzen, anzeigen, löschen |
| `get_plan`, `set_plan` | Trainingsplan lesen und speichern, mit Wochentag, Wettkämpfen und Coach-Briefing |
| `get_briefing`, `set_briefing` | Coach-Briefing (Persönlichkeit, Philosophie, Regeln) für alle Coach-Aufgaben lesen und versioniert speichern |
| `set_race`, `delete_race` | Wettkämpfe anlegen, ändern, löschen |
| `pending_reports`, `save_report`, `list_reports` | Welche Einheiten und Rückblicke noch keinen Bericht haben (dazu, ob das Morgen-Tagebuch fehlt); Berichte (auch Woche/Monat) vermerken und anzeigen |
| `report_feedback` | Brunos Rückmeldung zu einem Bericht speichern |
| `set_bewertung` | Bewertung einer Einheit gegen die Vorgabe setzen oder korrigieren (⏫/✅/◐/❌), auch für ausgefallene Einheiten |
| `review_data` | Alle Daten für einen Wochen- oder Monatsrückblick in einem Abruf |
| `sync_now` | Sofort-Sync (`schnell` oder `voll`) und auf das Ergebnis warten |
| `tagesverlauf` | Ab 0.15: Puls und Stress je Stunde, Wach-Ruhepuls, Abend vor dem Schlafen, Erholung nach Einheiten |
| `schwellen_verlauf` | Ab 0.15: FTP Laufen, W/kg, VT1/VT2 (DFA-α1), Leistungszustand und Laktat-HF je Woche |
| `fit_inspect`, `garmin_probe` | Erkunden: Inhalt einer FIT-Datei bzw. Rohantwort einer Garmin-Abfrage (nur lesend) |
| `describe_schema`, `query_sql` | Freie, schreibgeschützte SQL-Abfragen |

## Sensoren in Home Assistant

Ab 0.8.0 legt die Integration "Garmin Coach" Sensoren `sensor.garmin_coach_*` an, gespeist aus
`garmin.db`. Damit braucht es die HA-Integration Garmin Connect nicht mehr.

- **Heute:** Trainingsbereitschaft (aktuell und am Morgen), Erholungszeit, HRV (Nacht, 7 Tage,
  Status), Ruhepuls (heute, 7 Tage), Body Battery (aktuell, Höchstwert, aufgeladen), Stress,
  Schlaf (Wert, Dauer, Tief, leicht, REM, wach, Bedarf, eingeschlafen, aufgewacht, empfohlene
  Schlafenszeit), Atemfrequenz, Hauttemperatur, SpO2, Schritte, Intensitätsminuten.
- **Leistung:** Trainingsstatus, akute Last, VO2max, Laktatschwelle (HF, Pace), FTP,
  Endurance und Hill Score, Wettkampfprognosen, Running Tolerance, Gewicht.
- **Ab 0.15:** Health Status (Abweichungen vom Basisbereich, 28 Tage), Tagesverlauf heute/gestern
  (Stundenwerte), Tagesmarker (90 Tage), Laufleistung (FTP/W/kg/VT1 je Woche, 52 Wochen), aerobe
  Schwelle (VT1), Datenstand der Zusatzdaten. Dashboard-Tab „Neue Daten“.
- **Sonstiges:** letzte Aktivität (Werte aus der FIT-Auswertung als Attribute), letzter
  Tagebucheintrag, letzter Sync.
- **Berichte des Coaches:** letzter Morgen-, Abend-, Trainings-, Wochen- und Monatsbericht
  (`sensor.garmin_coach_bericht_*`, Text im Attribut `text`).

Tageswerte gelten für heute; fehlt ein Wert für heute noch (z. B. kurz nach Mitternacht), ist
der Sensor "unbekannt". Das Attribut `tag` zeigt, worauf sich ein Wert bezieht.
Aktualisiert wird nach jedem Sync sofort (Ereignis `garmin_coach_updated`) und sonst alle
10 Minuten. Welche Sensoren es gibt, bestimmt das Add-on; neue kommen mit einem Add-on-Update
ohne HA-Neustart dazu. Nach dem Update auf 0.8.0 ist **einmal ein HA-Neustart** nötig.

## Einstellungen

| Option | Bedeutung |
|---|---|
| `email`, `password` | Garmin-Connect-Zugang. Nach dem ersten Login werden Tokens gespeichert. |
| `mfa_code` | Nur falls Garmin beim ersten Login einen Code verlangt. |
| `days_back` | Wie viele Tage bei jedem Sync geprüft werden (Standard 30). |
| `backfill_days` | Nachladen alter Daten, z. B. `730` für zwei Jahre, `1500` für vier. Läuft einmal pro Wert; wird die Zahl später erhöht, werden nur die älteren Tage nachgeladen. |
| `sync_times` | Uhrzeiten für den vollen Sync in lokaler Zeit (Standard `05:15`, `19:45`). |
| `activity_check_minutes` | Abstand der Schnellprüfung auf neue Aktivitäten in Minuten (Standard 20, `0` = aus). |
| `activity_check_window` | Zeitfenster der Schnellprüfung (Standard `06:00-22:00`). |
| `live_minutes` | Abstand, in dem während der Schnellprüfung die Werte von heute (Body Battery, Stress, Schritte, Bereitschaft) aufgefrischt werden, in Minuten (Standard 30, `0` = aus). |
| `mcp_enabled` | MCP-Server für Claude an/aus (Standard: an). |
| `log_level` | `info` (Standard) oder `debug` (vollständige Parameter jeder Abfrage). |

## MFA

Verlangt Garmin einen Bestätigungscode, steht das im Protokoll. Dann entweder den Code
in die Option `mfa_code` eintragen und neu starten, oder ihn innerhalb von 10 Minuten
in die Datei `/share/garmin-coach/mfa_code.txt` schreiben.

## Protokoll

Pro Tag erscheint eine Zeile mit den wichtigsten Kennzahlen, pro neuer Aktivität eine
Zeile mit Datum, Sportart, Distanz und Dauer. Einzelne fehlende Werte (z. B. Tage ohne
Uhr) erscheinen als Warnung und stoppen den Sync nicht.

Jede Abfrage von Claude erscheint als eine Zeile, z. B.
`MCP query_sql | 7 Zeilen | 42 ms | ok | sql=SELECT ...`. Status ist `ok`, `leer`,
`abgeschnitten` oder `Fehler`; Abfragen über 2 Sekunden erscheinen als Warnung.

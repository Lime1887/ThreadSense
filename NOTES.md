# Review-Notizen zu 0.10.1

Stand: 2026-12-08. Geprüft: Away-Modus (manuell + Auto-Aktivierung via Away-Entity), Sidebar-Panel, restliche Test-Suite.

## Away-Modus — warum er "oft an" ging

Drei Ursachen im Koordinator (`custom_components/threadsense/coordinator.py`, `_sync_away_entity`):

1. **`binary_sensor` "off" galt als Abwesenheit.**
   Der dokumentierte Hinweis schlug sogar „einen motion/occupancy binary_sensor, der off ist" vor.
   Problem: Ein Bewegungssensor ist `off`, solange niemand *detektiert* wird — das ist der Normalzustand, während Personen zu Hause sind.
   Jede `binary_sensor`-Entität mit State `off` (Tür zu, keine Bewegung, etc.) hat den Away-Modus also permanent als „Niemand zu Hause" deklariert.
   **Fix:** Domain-spezifische Abwesenheits-States; `binary_sensor` ist nicht mehr erlaubt und wird vom Koordinator ignoriert.

2. **Keine Debounce — ein einziger Poll reichte.**
   Sobald die konfigurierte Entität einmal `not_home`/`away`/`off` meldete, schaltete der Away-Modus sofort ein.
   Tracker-Flacker (GPS-Drift, Zone-Handover, Neuverbinden) startete damit das Baseline-Lernen mitten im Alltag.
   **Fix:** `AWAY_ENTITY_DEBOUNCE_SECONDS = 30.0` — der Abwesenheits-State muss ~30 s durchgehend anliegen.
   Jeder Presence-State schaltet die Entity-Hälfte sofort wieder ab; `unknown`/`unavailable` brechen die Debounce-Serie ab, ohne den aktiven Modus anzufassen.

3. **Nebenbei:** Bei Optionswechsel wurde der Entity-Flag bereits korrekt zurückgesetzt; das bleibt so.
   Der manuelle Schalter und das Restart-Restore (`async_added_to_hass`) sind unverändert.

### Was Away-Modus *nicht* macht (unverändert, Design-Invarianten)

- Lernt nur aus frischen, qualifizierten Messwerten (`sample_eligible`), nie aus eigenen Vorhersagen.
- `unassigned`-Bucket und laufende Capture-Sessions sind ausgenommen.
- Drift-Guard (`baseline_drift_suspect`) fängt falsch deklarierte Fenster ab.

## Sidebar-Panel (`www/panel.js`)

- **„Dinge klappen ein":** Das Panel baut alle 5 s das komplette Shadow-DOM neu (`innerHTML = ...`).
  Dabei wurden aufgeklappte `<details>` (Entscheidungs-Erklärung, Stärkste Links, Zuverlässigkeits-Analyse) geschlossen und der Tastaturfokus samt Cursorposition aus den Einstellungsfeldern geworfen.
  **Fix:** `_captureUiState()`/`_restoreUiState()` merken sich offene Details (über neue `data-detail`-Keys pro Raum) und den fokussierten `data-setting`-Input samt Selection und stellen beides nach dem Rendern wieder her.
- **Schmale Ansicht:** `.settings-grid` mit `minmax(250px, 1fr)` konnte in der ~300-px-Seitenleiste überlaufen; Gauge mit 100 px + Score-Info wurde eng.
  **Fix:** `minmax(min(240px, 100%), 1fr)` und Media-Query ≤560 px (Gauge 72 px, kleinere Paddings/Schrift).

## Weitere geprüfte Punkte

- `auto_baseline`: startet nur bei `model.state == "learning"` und bricht ab, sobald `capturing` — kein Dauer-Reset der Capture-Session. Unkritisch.
- `set_options` → `async_update_entry` → Reload: bekannter, dokumentierter Effekt (Entitäten kurz unavailable).
- Testsuite vorher: 277/277 grün; nach den Änderungen: 280/280 grün (`.venv/bin/python -m pytest tests -x -q`).

## Geänderte Dateien

- `coordinator.py` — Debounce + domain-spezifische Abwesenheits-States.
- `config_flow.py`, `strings.json`, `translations/en.json` — `binary_sensor` aus `_AWAY_ENTITY_DOMAINS` entfernt, Hinweise korrigiert.
- `panel.js` — UI-State-Erhalt über Re-Renders, schmales Layout.
- `manifest.json` — Version 0.10.0 → 0.10.1.
- `docs/SETUP.md` — Away-Entity-Beschreibung aktualisiert.
- `tests/test_integration.py` — Debounce-/Domain-Tests ergänzt.
- `changelog.d/away-entity-debounce.md` — Fragment für den Changelog-Workflow.

## Kalibrierung läuft sehr lange — Befund (0.10.1)

Die Capture-Session hat drei gestaffelte Gates (`_maybe_complete_capture`):

1. **Mindestdauer 600 s** (`CAPTURE_MIN_SECONDS`) — by design, nicht verkürzbar ohne Produktentscheidung.
2. **`min_baseline` = 30 eligible Samples** — ein Sample zählt nur, wenn mindestens ein Link des Raums einen *neuen Frame* gemeldet hat (`no_new_frame` liefert kein Feature → `RoomState.probability = None` → nicht eligible).
   In ruhigen Räumen und bei schlafenden Thread-Batteriegeräten sind frische Frames selten → der Buffer füllt sich nur langsam.
3. **Link-Coverage ≥ 80 %** — die Raum-Links müssen während der Session ihren `updates`-Zähler erhöhen (Fingerprint-Änderung).

Erst danach wird committed; **maximal `CAPTURE_MAX_SECONDS` = 3600 s**.
Wird die Coverage nicht erreicht, endet die Session nach 60 min mit `*_capture_complete_partial_coverage`; kommt der Buffer nicht auf 30 Samples, bricht sie mit `capture_timeout_insufficient_samples` ab — also Worst Case: **1 Stunde, dann ggf. Fehlschlag**.

### Gefixter Fehler

`_capture_coverage` zählte Links, die **mitten in der Session verschwunden** waren (Zeilen aus der Neighbor Table weg, Grace-Period abgelaufen → aus `self.links` entfernt), weiterhin im Nenner `total` — sie konnten nie `covered` werden und blockierten die 80-%-Hürde zwingend bis zur vollen Stunde.
**Fix:** Links, die nicht mehr in `self.links` getrackt sind, werden aus der Coverage ausgenommen.
Links, die noch getrackt sind, aber keine frischen Werte liefern (sleepy, `stale`-Flag), bleiben im Nenner — sie *könnten* noch aufwachen und sind ehrlich messbar.

### Was die lange Laufzeit sonst erklärt

- **10-Minuten-Untergrenze** ist gewollt: Kurzzeit-Aufzeichnungen wären nicht repräsentativ.
- **Frische-Frame-Pflicht** ist die Datenintegrität: Ein nur erneut ausgelesener Cache-Wert ist keine neue Messung.
- Der Scan-Intervall (`scan_interval`, Standard 5 s) beeinflusst die Sample-Rate: bei z. B. 60 s braucht allein das Füllen des Buffers 30 min.
- Panel zeigt live `capture_elapsed_seconds`, `capture_links_covered/total` und `capture_samples` — daran ist ablesbar, welches Gate bremst.

281/281 Tests grün (inkl. neuem Test `test_capture_coverage_ignores_links_dropped_mid_session`).

## Hinweis für bestehende Installationen

Wer `binary_sensor.*` als Away-Entity konfiguriert hat, muss die Option auf `person.*`/`device_tracker.*` oder einen `switch`/`input_boolean`-Helper umstellen — der Sensor wird jetzt ignoriert (Away-Modus bleibt aus, bis eine gültige Entität greift).

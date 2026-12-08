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

## Hinweis für bestehende Installationen

Wer `binary_sensor.*` als Away-Entity konfiguriert hat, muss die Option auf `person.*`/`device_tracker.*` oder einen `switch`/`input_boolean`-Helper umstellen — der Sensor wird jetzt ignoriert (Away-Modus bleibt aus, bis eine gültige Entität greift).

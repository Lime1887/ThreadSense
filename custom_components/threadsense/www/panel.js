/* ThreadSense calibration panel.
 *
 * Vanilla custom element registered as `threadsense-panel` through
 * panel_custom (embed_iframe=False). It only reads existing entities —
 * sensor.threadsense_*_{state,score,calibration}, the per-room button.*
 * commissioning controls and the away-mode switch — so it works without any
 * backend changes and stays honest about what the model can and cannot know.
 */

const LABELS = {
  unknown: "Unbekannt",
  clear: "Wahrscheinlich frei",
  occupied: "Wahrscheinlich belegt",
};

const CONFIDENCE = {
  heuristic: "heuristische Schätzung",
  model_v2_heuristic: "heuristische Schätzung",
  low: "niedrig — begrenzte Link-Abdeckung",
  unavailable: "nicht verfügbar",
};

const KIND_TEXT = {
  empty: "Leerer Raum",
  occupied: "Belegt",
};

const CAPTURE_KIND_GUIDE = {
  empty: "Der Raum muss während der gesamten Aufzeichnung leer bleiben. Normale Hintergrundgeräusche sind okay.",
  occupied: "Eine Person sollte sich während der gesamten Aufzeichnung im Raum aufhalten und zwischen verschiedenen Stellen wechseln — auch Sitzen ist okay, aber Bewegung verbessert die Messung.",
};

function esc(value) {
  return String(value ?? "")
    .replaceAll("&", "&amp;")
    .replaceAll("<", "&lt;")
    .replaceAll(">", "&gt;")
    .replaceAll('"', "&quot;");
}

function fmtSeconds(seconds) {
  if (seconds === null || seconds === undefined) return "–";
  const s = Math.round(seconds);
  return `${Math.floor(s / 60)}:${String(s % 60).padStart(2, "0")}`;
}

function fmtMinutes(seconds) {
  if (seconds === null || seconds === undefined) return "–";
  const m = Math.round(seconds / 60);
  return m >= 60 ? `${Math.floor(m / 60)} Std. ${m % 60} Min.` : `${m} Min.`;
}

function entitiesByRoom(hass) {
  const rooms = new Map();
  const buttons = [];
  let quality = null;
  let away = null;
  for (const state of Object.values(hass.states)) {
    const attrs = state.attributes || {};
    const entityId = state.entity_id;
    if (entityId.startsWith("sensor.") && entityId.endsWith("_calibration") && attrs.room) {
      const room = rooms.get(attrs.room) || {};
      room.calibration = state;
      rooms.set(attrs.room, room);
    } else if (entityId.startsWith("sensor.") && entityId.endsWith("_state") && attrs.room) {
      const room = rooms.get(attrs.room) || {};
      room.stateSensor = state;
      rooms.set(attrs.room, room);
    } else if (entityId.startsWith("sensor.") && entityId.endsWith("_score") && attrs.room) {
      const room = rooms.get(attrs.room) || {};
      room.scoreSensor = state;
      rooms.set(attrs.room, room);
    } else if (entityId.startsWith("button.") && attrs.room && attrs.calibration) {
      buttons.push(state);
    } else if (entityId.startsWith("switch.") && "rooms_learning" in attrs) {
      away = state;
    } else if (entityId.startsWith("sensor.") && attrs.source && attrs.diagnostic
               && entityId.includes("quality")) {
      quality = state;
    }
  }
  for (const button of buttons) {
    const room = rooms.get(button.attributes.room) || {};
    (room.buttons ||= []).push(button);
    rooms.set(button.attributes.room, room);
  }
  return { rooms, quality, away };
}

function roomLabel(room, fallback) {
  const name = room.calibration?.attributes?.friendly_name || "";
  const stripped = name.replace(/\s*(calibration|kalibrierung)\s*$/i, "");
  return stripped || fallback;
}

function roomStatus(room) {
  const cal = room.calibration?.attributes || {};
  const st = room.stateSensor?.attributes || {};
  const modelState = cal.model_state || st.model_state || "learning";
  const baseline = cal.baseline_samples ?? st.baseline_samples ?? 0;
  const minBaseline = cal.min_baseline ?? st.min_baseline ?? 30;
  const occupied = cal.occupied_samples ?? st.occupied_samples ?? 0;
  const nextStep = cal.next_step ?? st.next_step;
  const reason = String(cal.last_reason || st.last_reason || "");

  if (modelState === "capturing") {
    return { key: "capturing", kind: cal.capture_kind || "empty" };
  }
  if (modelState === "stale") {
    return { key: "stale" };
  }
  if (nextStep === "empty_capture_required" || (baseline === 0 && occupied > 0)) {
    return { key: "needs_empty" };
  }
  if (baseline >= minBaseline && minBaseline > 0) {
    return { key: "calibrated", hasOccupied: occupied > 0 };
  }
  if (/recalibrat|version_changed|weights_updated/.test(reason)) {
    return { key: "recalibrate" };
  }
  return { key: "needs_calibration" };
}

function statusBadge(status) {
  const map = {
    capturing: ["Kalibrierung läuft", "warn"],
    calibrated: ["Kalibriert", "ok"],
    needs_empty: ["Kalibrierung unvollständig", "warn"],
    needs_calibration: ["Kalibrierung erforderlich", "warn"],
    recalibrate: ["Neuberechnung nötig", "warn"],
    stale: ["Veraltet", "error"],
  };
  const [text, tone] = map[status.key] || ["Unbekannt", ""];
  return `<span class="badge ${tone}">${esc(text)}</span>`;
}

function statusGuide(room, status) {
  const cal = room.calibration?.attributes || {};
  const away = cal.away_learning;
  switch (status.key) {
    case "capturing": {
      const kind = status.kind === "occupied" ? "occupied" : "empty";
      const parts = [
        `Laufende Kalibrierung (${KIND_TEXT[kind]}).`,
        CAPTURE_KIND_GUIDE[kind],
      ];
      const elapsed = cal.capture_elapsed_seconds;
      const minSeconds = cal.capture_min_seconds;
      const covered = cal.capture_links_covered;
      const total = cal.capture_links_total;
      const bits = [];
      if (elapsed !== null && elapsed !== undefined && minSeconds) {
        bits.push(`Zeit ${fmtSeconds(elapsed)} / min. ${fmtMinutes(minSeconds)}`);
      }
      if (covered !== null && covered !== undefined && total) {
        bits.push(`Links mit frischen Daten: ${covered}/${total}`);
      }
      if (cal.capture_samples !== null && cal.capture_samples !== undefined) {
        bits.push(`Samples: ${cal.capture_samples}`);
      }
      if (bits.length) parts.push(bits.join(" · "));
      parts.push("Du kannst die Aufzeichnung jederzeit abbrechen — eine bereits vorhandene Kalibrierung bleibt erhalten.");
      return parts.join(" ");
    }
    case "calibrated": {
      const parts = ["Der leere Referenzzustand ist gespeichert."];
      if (!status.hasOccupied) {
        parts.push("Optional empfohlen: die belegt-Kalibrierung (jemand bewegt sich im Raum) verbessert die Trennung zwischen leer und belegt.");
      } else {
        parts.push("Belegt-Referenz vorhanden — die beste verfügbare Kalibrierung.");
      }
      if (away) parts.push("Away-Modus aktiv: Der leere Referenzzustand wird gerade weitergelernt.");
      return parts.join(" ");
    }
    case "needs_empty":
      return "Für diesen Raum existiert eine Belegt-Referenz, aber noch keine Leer-Referenz. Zuerst „Leeren Raum kalibrieren“ starten.";
    case "needs_calibration":
      return "Noch keine Kalibrierung. Start: „Leeren Raum kalibrieren“ bei leerem Raum (~10 Minuten).";
    case "recalibrate":
      return "Das Modell wurde zurückgesetzt (unter anderem nach einem Integrations-Update). Leeren und danach optional belegt Kalibrierung wiederholen.";
    case "stale":
      return "Zu wenig frische Thread-Diagnosedaten. Bitte prüfen, ob die Thread-Geräte des Raums erreichbar sind.";
    default:
      return "";
  }
}

function evidenceText(room) {
  const st = room.stateSensor?.attributes || {};
  const flags = (st.evidence || []).filter((e) => typeof e === "string");
  const map = {
    no_intra_room_links: "keine raum-internen Links — nur Grenz-Signale",
    weak_link_corroboration: "wenige Links bestätigen die Änderung",
    no_usable_signal_features: "keine verwertbaren Link-Messungen",
    no_links_assigned: "keine Links zugeordnet",
    stale_no_eligible_samples: "zu lange keine frischen Daten",
    baseline_incomplete: "Baseline unvollständig",
    capture_in_progress: "Kalibrierung läuft",
    occupied_reference: "Belegt-Referenz aktiv",
    weak_reference_separation: "schwache Trennung leer/belegt",
    inverted_occupied_reference: "invertierte Belegt-Referenz",
    no_score_headroom: "kein Bewertungs-Spielraum",
    model_state_ready: "",
    model_state_learning: "",
    model_state_capturing: "",
    model_state_stale: "",
  };
  return flags
    .map((f) => map[f])
    .filter(Boolean)
    .join("; ");
}

function roomCard(hass, room, roomId) {
  const label = roomId === "unassigned" ? "Nicht zugeordnete Links" : roomLabel(room, roomId);
  const status = roomStatus(room);
  const st = room.stateSensor?.attributes || {};
  const score = room.scoreSensor;
  const scoreValue = score?.state !== null && score?.state !== undefined && score.state !== "unknown" && score.state !== "unavailable"
    ? Number(score.state) : null;
  const labelText = LABELS[st.label] || st.label || LABELS.unknown;
  const confidence = CONFIDENCE[st.confidence] || st.confidence || "";
  const linkCount = st.link_count ?? 0;
  const ev = evidenceText(room);
  const buttons = (room.buttons || []).slice().sort((a, b) =>
    ["empty", "occupied", "abort", "weights", "reset"].indexOf(a.attributes.calibration)
    - ["empty", "occupied", "abort", "weights", "reset"].indexOf(b.attributes.calibration));

  const buttonHtml = buttons.map((b) => {
    const kind = b.attributes.calibration;
    const battrs = b.attributes || {};
    const disabled = b.state === "unavailable"
      || (kind === "abort" && status.key !== "capturing")
      || (kind === "weights" && !battrs.link_weights_pending);
    const text = {
      empty: "Leeren Raum kalibrieren",
      occupied: "Belegte Kalibrierung (optional)",
      abort: "Abbrechen",
      weights: "Link-Gewichte anwenden",
      reset: "Modell zurücksetzen",
    }[kind] || kind;
    const title = kind === "weights" && !battrs.link_weights_pending
      ? "Erst beide Kalibrierungen (leer + belegt) abschließen"
      : "";
    return `<button class="action ${kind}" data-action="press" data-entity="${esc(b.entity_id)}"
      ${disabled ? "disabled" : ""} title="${esc(title)}">${esc(text)}</button>`;
  }).join("");

  const guide = roomId === "unassigned"
    ? "Links, die keinem Raum zugeordnet werden konnten. Sie werden bewusst nicht kalibriert und nicht als Raum-Belegung gewertet."
    : statusGuide(room, status);

  const scoreHtml = scoreValue !== null
    ? `<div class="score"><span class="score-num">${scoreValue.toFixed(0)}&nbsp;%</span>
       <span class="score-label">${esc(labelText)}</span></div>`
    : `<div class="score"><span class="score-label">${esc(labelText)}</span></div>`;

  const details = [
    linkCount ? `Links: ${linkCount}` : "",
    st.stale_links ? `davon veraltet: ${st.stale_links}` : "",
    st.median_seconds_since_change !== null && st.median_seconds_since_change !== undefined
      ? `median. Änderungsintervall: ${fmtSeconds(st.median_seconds_since_change)}` : "",
    confidence ? `Konfidenz: ${esc(confidence)}` : "",
    st.last_reason ? `Grund: ${esc(st.last_reason)}` : "",
  ].filter(Boolean).join(" · ");

  const topLinks = (st.top_links || []).slice(0, 5)
    .map((l) => `${esc(String(l.link || l[0])).slice(0, 24)} (${(l.weight ?? l[1] ?? 0).toFixed(2)})`)
    .join(", ");

  return `<section class="card room">
    <header class="room-head">
      <h2>${esc(label)}</h2>
      ${statusBadge(status)}
    </header>
    ${scoreHtml}
    <p class="guide">${esc(guide)}</p>
    ${ev ? `<p class="evidence">${esc(ev)}</p>` : ""}
    <p class="meta">${esc(details)}</p>
    ${topLinks ? `<details class="tech"><summary>Stärkste Links</summary><p class="mono">${topLinks}</p></details>` : ""}
    <div class="actions">${buttonHtml}</div>
  </section>`;
}

function infoCard() {
  return `<section class="card">
    <h2>Was bedeutet „belegt“?</h2>
    <ul>
      <li><strong>„Belegt“ heißt:</strong> Wahrscheinlich ist mindestens eine Person im Bereich. Es wird <em>niemals</em> erkannt, wer die Person ist, wie viele es sind oder was sie tut.</li>
      <li><strong>Sitzen bleibt oft unbemerkt:</strong> ThreadSense reagiert auf <em>Veränderungen</em> des Funkbilds. Eine reglose, sitzende Person verändert das Funkbild kaum — der Bereich kann dann „wahrscheinlich frei“ anzeigen, obwohl jemand da ist.</li>
      <li><strong>Herumlaufen ist der stärkste Auslöser.</strong> In Übergangsräumen (z. B. Flur) kann Bewegung im Nachbarraum den Bereich „belegt“ erscheinen lassen, weil geteilte Funkstrecken mitgemessen werden.</li>
      <li><strong>„Unbekannt“ ist ein ehrlicher Zustand</strong> bei fehlenden oder unzureichenden Daten — kein Fehler, sondern die korrekte Antwort statt einer Vermutung.</li>
      <li>Der Score ist eine <strong>heuristische Schätzung</strong>, keine kalibrierte Wahrscheinlichkeit. Je mehr Kalibrierungsdaten (leer + belegt) ein Raum hat, desto zuverlässiger die Trennung.</li>
    </ul>
  </section>`;
}

function qualityCard(quality) {
  if (!quality) return "";
  const pct = quality.state !== "unknown" && quality.state !== "unavailable"
    ? `${Number(quality.state).toFixed(0)} %` : quality.state;
  const attrs = quality.attributes || {};
  return `<section class="card">
    <h2>Datengrundlage</h2>
    <p>Qualität: <strong>${esc(pct)}</strong> · Quelle: ${esc(attrs.source || "–")}</p>
    ${attrs.status ? `<p>Status: ${esc(attrs.status)}${attrs.diagnostic ? ` — ${esc(attrs.diagnostic)}` : ""}</p>` : ""}
    ${attrs.simulated ? `<p class="warn-text">Simulierte Daten sind aktiv — keine echten Messungen.</p>` : ""}
  </section>`;
}

function awayCard(hass, away) {
  if (!away) return "";
  const on = away.state === "on";
  const attrs = away.attributes || {};
  const rooms = attrs.rooms_learning || 0;
  return `<section class="card">
    <h2>Away-Modus <span class="badge ${on ? "warn" : ""}">${on ? "aktiv" : "aus"}</span></h2>
    <p>Schaltet das System in den deklarierten Leer-Modus: Alle Räume lernen ihren Leer-Zustand weiter, solange der Modus an ist.</p>
    <p class="guide">Nur einschalten, wenn wirklich <strong>kein</strong> überwachter Bereich belegt ist (z. B. alle Personen außer Haus). Beim Ausschalten normal weiterlaufen lassen.</p>
    ${rooms ? `<p class="meta">Räume im Leer-Lernmodus: ${rooms}</p>` : ""}
    <button class="action" data-action="away">${on ? "Away-Modus ausschalten" : "Away-Modus einschalten"}</button>
  </section>`;
}

function settingsCard(quality, draft, status, saving) {
  const attrs = quality?.attributes || {};
  const val = (key, fallback = "") =>
    (draft[key] !== undefined ? draft[key] : (attrs[key] ?? fallback));
  const threshold = val("occupied_threshold", "0.55");
  const interval = val("scan_interval", "5");
  const autoBaseline = Boolean(val("auto_baseline", false));
  const adaptiveBaseline = Boolean(val("adaptive_baseline", false));
  const awayEntity = val("away_entity", "");
  const feedUrl = val("diagnostics_url", "");
  const linkRooms = val("link_rooms", "");
  const isFeed = attrs.source === "thread_neighbor_feed";
  const areas = Array.isArray(attrs.room_areas) ? attrs.room_areas : [];
  const areasText = areas.length ? areas.join(", ") : "–";
  const statusHtml = status && (Date.now() - status.ts < 60000)
    ? `<p class="${status.ok ? "guide" : "warn-text"}">${esc(status.text)}</p>` : "";
  return `<section class="card" id="ts-settings">
    <h2>Einstellungen</h2>
    ${quality ? "" : '<p class="meta">Optionen können gerade nicht gelesen werden — evtl. lädt die Integration neu.</p>'}
    <p class="guide">Speichern schreibt die Optionen in den Konfigurationseintrag; die Integration wird danach neu geladen — Entitäten sind kurz nicht verfügbar. Die Raumauswahl bleibt in den HA-Integrationsoptionen.</p>
    <div class="fields">
      <label class="field"><span>Belegungs-Schwelle (0,3–0,9)</span>
        <input type="number" min="0.3" max="0.9" step="0.05" inputmode="decimal"
          data-setting="occupied_threshold" value="${esc(threshold)}"></label>
      <label class="field"><span>Abfrageintervall (Sekunden, 2–3600)</span>
        <input type="number" min="2" max="3600" step="1" inputmode="numeric"
          data-setting="scan_interval" value="${esc(interval)}"></label>
      <label class="field check"><input type="checkbox" data-setting="auto_baseline" ${autoBaseline ? "checked" : ""}>
        <span>Auto-Baseline: Leer kalibrieren, wenn learning</span></label>
      <label class="field check"><input type="checkbox" data-setting="adaptive_baseline" ${adaptiveBaseline ? "checked" : ""}>
        <span>Adaptive Baseline: Leer-Referenz driftet langsam mit (nur In-Band-Samples)</span></label>
      <label class="field"><span>Away-Entity <span class="meta-inline">(optional, z. B. person.x oder binary_sensor.y)</span></span>
        <input type="text" data-setting="away_entity" value="${esc(awayEntity)}"
          placeholder="person.max"></label>
      ${isFeed ? `<label class="field"><span>Diagnostics-Feed-URL</span>
        <input type="text" data-setting="diagnostics_url" value="${esc(feedUrl)}"
          placeholder="http://…/feed.json"></label>` : ""}
      <label class="field"><span>Link→Raum-Zuordnung <span class="meta-inline">(eine Zeile: <span class="mono">link_id = raum</span>)</span></span>
        <textarea rows="4" data-setting="link_rooms">${esc(linkRooms)}</textarea></label>
      <div class="field"><span>Räume (schreibgeschützt)</span>
        <p class="meta mono">${esc(areasText)}</p>
        <p class="meta">Die Auswahl der überwachten Bereiche bleibt in den HA-Integrationsoptionen.</p></div>
    </div>
    <div class="actions"><button class="action" data-action="save-settings" ${saving ? "disabled" : ""}>${saving ? "Speichern …" : "Speichern"}</button></div>
    ${statusHtml}
  </section>`;
}

class ThreadsensePanel extends HTMLElement {
  constructor() {
    super();
    this.attachShadow({ mode: "open" });
    this._hass = null;
    this._timer = null;
    this._settingsDraft = {};
    this._settingsStatus = null;
    this._savingSettings = false;
  }

  set hass(hass) {
    this._hass = hass;
    this._render();
  }

  connectedCallback() {
    // Progress timers and score changes need periodic refresh even when the
    // frontend does not reassign `hass`. Input values live in _settingsDraft
    // so the 5 s re-render does not wipe what the user is typing.
    this._timer = setInterval(() => this._render(), 5000);
    if (this._listenersAttached) return;
    this._listenersAttached = true;
    this.shadowRoot.addEventListener("click", (ev) => this._onClick(ev));
    this.shadowRoot.addEventListener("input", (ev) => this._onInput(ev));
  }

  disconnectedCallback() {
    if (this._timer) clearInterval(this._timer);
    this._timer = null;
  }

  async _press(entityId) {
    try {
      await this._hass.callService("button", "press", { entity_id: entityId });
    } catch (err) {
      // eslint-disable-next-line no-console
      console.warn("ThreadSense panel: button press failed", entityId, err);
    }
  }

  async _toggleAway(entityId, turnOn) {
    try {
      await this._hass.callService("switch", turnOn ? "turn_on" : "turn_off",
        { entity_id: entityId });
    } catch (err) {
      // eslint-disable-next-line no-console
      console.warn("ThreadSense panel: away switch failed", entityId, err);
    }
  }

  _setSettingsStatus(ok, text) {
    this._settingsStatus = { ok, text, ts: Date.now() };
  }

  _onInput(ev) {
    const el = ev.target.closest("[data-setting]");
    if (!el) return;
    this._settingsDraft[el.dataset.setting] =
      el.type === "checkbox" ? el.checked : el.value;
    this._settingsStatus = null;
  }

  _onClick(ev) {
    const btn = ev.target.closest("button[data-action]");
    if (!btn) return;
    const { away } = entitiesByRoom(this._hass);
    if (btn.dataset.action === "press") {
      const entityId = btn.dataset.entity;
      if (entityId?.includes("reset") || btn.classList.contains("reset")) {
        if (!window.confirm("Modell wirklich zurücksetzen? Alle Kalibrierungen des Raums gehen verloren.")) return;
      }
      this._press(entityId);
    } else if (btn.dataset.action === "away" && away) {
      this._toggleAway(away.entity_id, away.state !== "on");
    } else if (btn.dataset.action === "save-settings") {
      this._saveSettings();
    }
  }

  _settingValue(key, fallback = "") {
    const el = this.shadowRoot.querySelector(`[data-setting="${key}"]`);
    if (!el) return this._settingsDraft[key] ?? fallback;
    return el.type === "checkbox" ? el.checked : el.value;
  }

  async _saveSettings() {
    if (this._savingSettings || !this._hass) return;
    const threshold = Number(this._settingValue("occupied_threshold"));
    const interval = Number(this._settingValue("scan_interval"));
    if (!Number.isFinite(threshold) || threshold < 0.3 || threshold > 0.9) {
      this._setSettingsStatus(false, "Ungültige Belegungs-Schwelle — bitte einen Wert zwischen 0,3 und 0,9 eingeben.");
      this._render();
      return;
    }
    if (!Number.isInteger(interval) || interval < 2 || interval > 3600) {
      this._setSettingsStatus(false, "Ungültiges Abfrageintervall — bitte eine ganze Zahl zwischen 2 und 3600 eingeben.");
      this._render();
      return;
    }
    const { quality } = entitiesByRoom(this._hass);
    const isFeed = quality?.attributes?.source === "thread_neighbor_feed";
    const payload = {
      occupied_threshold: threshold,
      scan_interval: interval,
      auto_baseline: Boolean(this._settingValue("auto_baseline", false)),
      adaptive_baseline: Boolean(this._settingValue("adaptive_baseline", false)),
      away_entity: String(this._settingValue("away_entity", "")).trim(),
      link_rooms: String(this._settingValue("link_rooms", "")),
    };
    // Only meaningful for the feed source; writing "" would shadow a stored
    // value for feed users whose sensor attributes are briefly unavailable.
    if (isFeed || this._settingsDraft.diagnostics_url !== undefined) {
      payload.diagnostics_url = String(this._settingValue("diagnostics_url", "")).trim();
    }
    this._savingSettings = true;
    this._render();
    try {
      await this._hass.callService("threadsense", "set_options", payload);
      this._settingsDraft = {};
      this._setSettingsStatus(true,
        "Gespeichert. Die Integration wird neu geladen — Entitäten sind kurz nicht verfügbar.");
    } catch (err) {
      // eslint-disable-next-line no-console
      console.warn("ThreadSense panel: set_options failed", err);
      this._setSettingsStatus(false, "Speichern fehlgeschlagen — Details in der Browser-Konsole.");
    } finally {
      this._savingSettings = false;
      this._render();
    }
  }

  _render() {
    if (!this._hass) return;
    const { rooms, quality, away } = entitiesByRoom(this._hass);
    const roomIds = [...rooms.keys()].sort((a, b) =>
      roomLabel(rooms.get(a), a).localeCompare(roomLabel(rooms.get(b), b)));

    const roomHtml = roomIds.map((id) => roomCard(this._hass, rooms.get(id), id)).join("");

    this.shadowRoot.innerHTML = `
      <style>
        :host { display: block; padding: 16px; max-width: 960px; color: var(--primary-text-color, #ddd); }
        h1 { font-size: 1.4rem; margin: 0 0 4px; }
        .sub { color: var(--secondary-text-color, #999); margin-bottom: 16px; }
        .grid { display: grid; gap: 16px; }
        .card {
          background: var(--card-background-color, #1c2128);
          border: 1px solid var(--divider-color, #333);
          border-radius: var(--ha-card-border-radius, 12px);
          padding: 16px;
        }
        .card h2 { font-size: 1.05rem; margin: 0 0 8px; }
        .card ul { margin: 8px 0; padding-left: 20px; }
        .card li { margin-bottom: 6px; }
        .room-head { display: flex; align-items: center; justify-content: space-between; gap: 12px; flex-wrap: wrap; }
        .room-head h2 { margin: 0; }
        .badge {
          display: inline-block; padding: 2px 10px; border-radius: 999px;
          font-size: 0.78rem; background: var(--badge-color, #444); color: #fff;
        }
        .badge.ok { background: var(--success-color, #43a047); }
        .badge.warn { background: var(--warning-color, #ef6c00); }
        .badge.error { background: var(--error-color, #c62828); }
        .score { display: flex; align-items: baseline; gap: 10px; margin: 8px 0 4px; }
        .score-num { font-size: 1.6rem; font-weight: 600; }
        .score-label { font-size: 1rem; }
        .guide { color: var(--secondary-text-color, #bbb); margin: 6px 0; }
        .evidence { color: var(--warning-color, #ef6c00); font-size: 0.9rem; margin: 4px 0; }
        .meta { color: var(--secondary-text-color, #999); font-size: 0.85rem; margin: 4px 0; }
        .mono { font-family: var(--code-font-family, monospace); font-size: 0.8rem; word-break: break-all; }
        .actions { display: flex; flex-wrap: wrap; gap: 8px; margin-top: 10px; }
        .action {
          background: var(--primary-color, #03a9f4); color: #fff; border: 0;
          border-radius: var(--ha-button-border-radius, 8px); padding: 8px 14px;
          font-size: 0.9rem; cursor: pointer;
        }
        .action.occupied, .action.weights { background: var(--warning-color, #ef6c00); }
        .action.abort, .action.reset { background: var(--error-color, #c62828); }
        .action:disabled { opacity: 0.45; cursor: default; }
        details.tech { margin-top: 8px; font-size: 0.85rem; }
        .warn-text { color: var(--warning-color, #ef6c00); }
        .empty { color: var(--secondary-text-color, #999); padding: 24px; text-align: center; }
        .fields { display: grid; gap: 12px; margin: 10px 0; }
        .field > span { display: block; font-size: 0.85rem; color: var(--secondary-text-color, #bbb); margin-bottom: 4px; }
        .field input[type="number"], .field input[type="text"], .field textarea {
          width: 100%; box-sizing: border-box; padding: 8px; border-radius: 8px;
          border: 1px solid var(--divider-color, #444);
          background: var(--card-background-color, #111); color: inherit; font: inherit;
        }
        .field.check { display: flex; align-items: center; gap: 8px; }
        .field.check > span { margin: 0; }
        .meta-inline { font-size: 0.8rem; color: var(--secondary-text-color, #999); }
      </style>
      <h1>ThreadSense</h1>
      <p class="sub">Kalibrierung und Status der bereichsbezogenen Belegungs-Erkennung.</p>
      <div class="grid">
        ${infoCard()}
        ${awayCard(this._hass, away)}
        ${settingsCard(quality, this._settingsDraft, this._settingsStatus, this._savingSettings)}
        ${qualityCard(quality)}
        ${roomHtml || '<p class="empty">Keine ThreadSense-Räume konfiguriert.</p>'}
      </div>`;
  }
}

if (!customElements.get("threadsense-panel")) {
  customElements.define("threadsense-panel", ThreadsensePanel);
}

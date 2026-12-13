/* ThreadSense Lovelace dashboard cards.
 *
 * Three card types, registered via window.customCards:
 *
 *   threadsense-summary      - overview: occupied/clear/unknown counts,
 *                              data quality and one chip per room.
 *   threadsense-room         - one room: presence badge, score bar,
 *                              calibration status and action buttons.
 *   threadsense-calibration  - commissioning view for one room: the
 *                              calibration sensor's instruction, live
 *                              capture progress and all capture controls.
 *
 * The cards only read existing entities (sensor.*_{state,score,
 * calibration}, button.* commissioning controls, the away switch) — the
 * same contract as the sidebar panel. Nothing is persisted client-side.
 *
 * Usage: add a Lovelace resource once per dashboard (or in
 * configuration.yaml `lovelace.resources`):
 *
 *   - url: /threadsense_static/card.js
 *     type: module
 *
 * then pick the card type in the card picker or write e.g.
 *
 *   type: custom:threadsense-room
 *   room: kitchen            # room_id (attributes.room) or any entity_id
 *   actions: true            # show capture/teach buttons (default true)
 */

const TS_LABELS = {
  unknown: "Unbekannt",
  clear: "Wahrscheinlich frei",
  occupied: "Wahrscheinlich belegt",
};

const TS_COLORS = {
  clear: "#43a047",
  occupied: "#fb8c00",
  unknown: "#90a4ae",
};

const TS_MODEL_BADGE = {
  ready: ["Modell bereit", "ok"],
  capturing: ["Kalibrierung läuft", "warn"],
  stale: ["Veraltet", "error"],
  learning: ["Lernt", ""],
};

const TS_ACTION_ORDER = ["empty", "occupied", "abort", "weights", "reset"];

const TS_ACTION_TEXT = {
  empty: "Leer kalibrieren",
  occupied: "Belegt kalibrieren",
  abort: "Abbrechen",
  weights: "Gewichte anwenden",
  reset: "Modell zurücksetzen",
};

const TS_ACTION_INFO = {
  empty: "Aufzeichnung mit leerem Raum (~10 Min.)",
  occupied: "Optionale Aufzeichnung mit anwesender Person",
  abort: "Laufende Aufzeichnung abbrechen",
  weights: "Link-Gewicht-Vorschlag anwenden (setzt Modell zurück)",
  reset: "Alle Kalibrierungen des Raums zurücksetzen",
};

const TS_KINDS = {
  empty: "Leerer Raum",
  occupied: "Belegt",
};

function tsEsc(value) {
  return String(value ?? "")
    .replaceAll("&", "&amp;")
    .replaceAll("<", "&lt;")
    .replaceAll(">", "&gt;")
    .replaceAll('"', "&quot;");
}

function tsIsNum(v) {
  return typeof v === "number" && Number.isFinite(v);
}

function tsFmtSeconds(seconds) {
  if (!tsIsNum(seconds)) return "–";
  const s = Math.round(seconds);
  return `${Math.floor(s / 60)}:${String(s % 60).padStart(2, "0")}`;
}

function tsTimeAgo(iso) {
  if (!iso) return "";
  const then = new Date(iso).getTime();
  if (Number.isNaN(then)) return "";
  const s = Math.max(0, Math.round((Date.now() - then) / 1000));
  if (s < 60) return `vor ${s} s`;
  const m = Math.floor(s / 60);
  if (m < 60) return `vor ${m} Min.`;
  const h = Math.floor(m / 60);
  if (h < 24) return `vor ${h} Std.`;
  return `vor ${Math.floor(h / 24)} Tagen`;
}

// ---------------------------------------------------------------------------
// Entity discovery (same contract as the sidebar panel)
// ---------------------------------------------------------------------------

function tsEntitiesByRoom(hass) {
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

// `room` config may be a room_id (the attributes.room value) or any
// ThreadSense entity_id — the room is then taken from its attributes.
function tsResolveRoom(hass, roomRef, rooms) {
  if (!roomRef) return null;
  const ref = String(roomRef).trim();
  if (rooms.has(ref)) return ref;
  const direct = hass.states[ref];
  const viaEntity = direct?.attributes?.room;
  if (viaEntity && rooms.has(viaEntity)) return viaEntity;
  return null;
}

function tsRoomLabel(room, fallback) {
  const name = room.calibration?.attributes?.friendly_name || "";
  const stripped = name.replace(/\s*(calibration|kalibrierung)\s*$/i, "");
  return stripped || fallback;
}

function tsPresence(room) {
  const st = room.stateSensor;
  if (st && ["occupied", "clear", "unknown"].includes(st.state)) return st.state;
  const l = room.scoreSensor?.attributes?.label;
  return ["occupied", "clear", "unknown"].includes(l) ? l : "unknown";
}

function tsScore(room) {
  const score = room.scoreSensor;
  const raw = score?.state;
  if (raw === null || raw === undefined || raw === "unknown" || raw === "unavailable") {
    const p = room.stateSensor?.attributes?.probability;
    return tsIsNum(p) ? p * 100 : null;
  }
  const v = Number(raw);
  return Number.isFinite(v) ? v : null;
}

function tsModelState(room) {
  return room.calibration?.attributes?.model_state
    || room.stateSensor?.attributes?.model_state || "learning";
}

// ---------------------------------------------------------------------------
// Card base
// ---------------------------------------------------------------------------

const TS_CARD_CSS = `
  :host { display: block; }
  .ts-card {
    background: var(--card-background-color, #1c2128);
    border: 1px solid var(--divider-color, #333);
    border-radius: var(--ha-card-border-radius, 16px);
    padding: 16px;
    color: var(--primary-text-color, #e3e6ea);
    font-size: 0.9rem;
    height: 100%;
    box-sizing: border-box;
  }
  .ts-head { display: flex; align-items: center; justify-content: space-between;
    gap: 10px; flex-wrap: wrap; margin-bottom: 10px; }
  .ts-title { font-size: 1rem; font-weight: 600; display: flex; align-items: center; gap: 8px; }
  .ts-dot { width: 11px; height: 11px; border-radius: 50%; flex-shrink: 0; }
  .ts-badges { display: flex; gap: 6px; flex-wrap: wrap; }
  .ts-badge { display: inline-flex; align-items: center; padding: 2px 10px;
    border-radius: 999px; font-size: 0.72rem; font-weight: 600;
    background: var(--secondary-background-color, #161b22);
    border: 1px solid var(--divider-color, #333);
    color: var(--secondary-text-color, #9aa4b0); white-space: nowrap; }
  .ts-badge.ok { color: var(--success-color, #43a047);
    background: color-mix(in srgb, var(--success-color, #43a047) 16%, transparent); border-color: transparent; }
  .ts-badge.warn { color: var(--warning-color, #ef6c00);
    background: color-mix(in srgb, var(--warning-color, #ef6c00) 16%, transparent); border-color: transparent; }
  .ts-badge.error { color: var(--error-color, #c62828);
    background: color-mix(in srgb, var(--error-color, #c62828) 16%, transparent); border-color: transparent; }
  .ts-badge.presence-occupied { color: #fb8c00;
    background: color-mix(in srgb, #fb8c00 16%, transparent); border-color: transparent; }
  .ts-badge.presence-clear { color: #43a047;
    background: color-mix(in srgb, #43a047 16%, transparent); border-color: transparent; }
  .ts-badge.presence-unknown { color: var(--secondary-text-color, #9aa4b0); }
  .ts-score-row { display: flex; align-items: baseline; gap: 10px; margin: 6px 0 10px; }
  .ts-score { font-size: 1.9rem; font-weight: 700; font-variant-numeric: tabular-nums; }
  .ts-score-sub { color: var(--secondary-text-color, #9aa4b0); font-size: 0.82rem; }
  .ts-bar { height: 8px; border-radius: 4px; background: var(--secondary-background-color, #161b22);
    overflow: hidden; margin: 4px 0 10px; }
  .ts-bar i { display: block; height: 100%; border-radius: 4px;
    background: linear-gradient(90deg, #43a047, #f9a825, #ef6c00, #c62828);
    transition: width 0.4s ease; }
  .ts-meta { color: var(--secondary-text-color, #9aa4b0); font-size: 0.78rem; margin: 4px 0; }
  .ts-instruction { font-size: 0.82rem; color: var(--secondary-text-color, #b9c0ca);
    background: var(--secondary-background-color, #161b22); border-radius: 10px;
    padding: 8px 10px; margin: 8px 0; }
  .ts-progress { margin: 6px 0; }
  .ts-progress-row { display: grid; grid-template-columns: 44px 1fr auto; align-items: center;
    gap: 8px; font-size: 0.74rem; color: var(--secondary-text-color, #b9c0ca); margin: 3px 0; }
  .ts-progress-bar { height: 7px; border-radius: 4px; background: rgba(0,0,0,0.25); overflow: hidden; }
  .ts-progress-bar i { display: block; height: 100%; background: var(--warning-color, #ef6c00); }
  .ts-progress-bar i.links { background: var(--primary-color, #03a9f4); }
  .ts-actions { display: flex; flex-wrap: wrap; gap: 6px; margin-top: 10px; }
  .ts-btn { display: inline-flex; align-items: center; gap: 6px;
    background: var(--secondary-background-color, #161b22);
    color: var(--primary-text-color, #e3e6ea);
    border: 1px solid var(--divider-color, #333); border-radius: 10px;
    padding: 7px 12px; font-size: 0.8rem; font-weight: 600; cursor: pointer;
    font-family: inherit; }
  .ts-btn:hover:not(:disabled) { border-color: var(--primary-color, #03a9f4); }
  .ts-btn:disabled { opacity: 0.4; cursor: default; }
  .ts-btn.warn { border-color: color-mix(in srgb, var(--warning-color, #ef6c00) 55%, transparent);
    color: var(--warning-color, #ef6c00); }
  .ts-btn.danger { border-color: color-mix(in srgb, var(--error-color, #c62828) 55%, transparent);
    color: var(--error-color, #c62828); }
  .ts-btn.teach { border-style: dashed; }
  .ts-note { font-size: 0.76rem; color: var(--secondary-text-color, #8a93a0); margin-top: 8px; }
  .ts-empty { color: var(--secondary-text-color, #9aa4b0); font-size: 0.85rem; padding: 12px 0; }
  .ts-rooms { display: grid; gap: 6px; margin-top: 8px; }
  .ts-room-row { display: flex; align-items: center; gap: 10px; padding: 7px 10px;
    border-radius: 10px; background: var(--secondary-background-color, #161b22); }
  .ts-room-row .ts-room-name { flex: 1; min-width: 0; overflow: hidden;
    text-overflow: ellipsis; white-space: nowrap; }
  .ts-room-row .ts-room-score { font-variant-numeric: tabular-nums; font-weight: 600; }
  .ts-summary-line { display: flex; gap: 8px; flex-wrap: wrap; margin-bottom: 6px; }
  .ts-stat { display: inline-flex; align-items: center; gap: 6px;
    background: var(--secondary-background-color, #161b22);
    border: 1px solid var(--divider-color, #333); border-radius: 999px;
    padding: 4px 12px; font-size: 0.8rem; }
`;

class ThreadSenseCardBase extends HTMLElement {
  constructor() {
    super();
    this.attachShadow({ mode: "open" });
    this._hass = null;
    this._config = {};
    this._busy = new Set();   // entity_ids / action keys with an in-flight call
  }

  setConfig(config) {
    this._config = config || {};
    this._render();
  }

  set hass(hass) {
    this._hass = hass;
    this._render();
  }

  get _roomRef() {
    return this._config.room;
  }

  _cfgBool(key, fallback) {
    const v = this._config[key];
    return v === undefined ? fallback : Boolean(v);
  }

  _roomData() {
    if (!this._hass) return { roomId: null, room: null };
    const data = tsEntitiesByRoom(this._hass);
    const roomId = tsResolveRoom(this._hass, this._roomRef, data.rooms);
    if (!roomId) return { roomId: null, room: null };
    return { roomId, room: data.rooms.get(roomId) || {} };
  }

  _callService(domain, service, data, busyKey) {
    if (!this._hass || this._busy.has(busyKey)) return;
    this._busy.add(busyKey);
    this._render();
    this._hass.callService(domain, service, data)
      .catch((err) => {
        // eslint-disable-next-line no-console
        console.warn("ThreadSense card: service call failed", service, err);
      })
      .finally(() => {
        // Keep the busy mark briefly so the UI reflects the round-trip even
        // when the state update arrives a moment later.
        setTimeout(() => {
          this._busy.delete(busyKey);
          this._render();
        }, 1500);
      });
  }

  _pressButton(entityId) {
    this._callService("button", "press", { entity_id: entityId }, `press:${entityId}`);
  }

  _teach(roomId, kind) {
    this._callService("threadsense", "teach_room",
      { room_id: roomId, label: kind }, `teach:${roomId}:${kind}`);
  }

  _shell(inner) {
    this.shadowRoot.innerHTML = `<style>${TS_CARD_CSS}</style><div class="ts-card">${inner}</div>`;
  }

  _presenceBadge(presence) {
    const cls = { occupied: "presence-occupied", clear: "presence-clear", unknown: "presence-unknown" }[presence];
    const label = { occupied: "Belegt", clear: "Frei", unknown: "Unbekannt" }[presence];
    return `<span class="ts-badge ${cls}" title="Area-level Anwesenheit — niemals Personenidentität">${label}</span>`;
  }

  _modelBadge(room) {
    const state = tsModelState(room);
    const [text, tone] = TS_MODEL_BADGE[state] || [state, ""];
    return `<span class="ts-badge ${tone}">${tsEsc(text)}</span>`;
  }

  _scoreBar(score) {
    if (!tsIsNum(score)) return "";
    const pct = Math.max(0, Math.min(100, score));
    return `<div class="ts-bar" title="Heuristischer Belegungs-Score (keine kalibrierte Wahrscheinlichkeit)">
      <i style="width:${pct.toFixed(1)}%"></i></div>`;
  }

  _buttonsHtml(roomId, room) {
    const showActions = this._cfgBool("actions", true);
    const showTeach = this._cfgBool("teach", true);
    if (!showActions && !showTeach) return "";
    const parts = [];
    if (showTeach) {
      for (const kind of ["occupied", "empty"]) {
        const busy = this._busy.has(`teach:${roomId}:${kind}`);
        const label = kind === "occupied" ? "Jetzt belegt" : "Jetzt frei";
        parts.push(`<button class="ts-btn teach" data-ts-teach="${tsEsc(kind)}" ${busy ? "disabled" : ""}
          title="Sofort-Kalibrierung: die letzten ~15 Minuten werden als ${kind === "occupied" ? "Belegt" : "Leer"}-Referenz übernommen">${label}</button>`);
      }
    }
    if (showActions) {
      const statusKey = room.calibration?.attributes?.model_state || "learning";
      const capturing = statusKey === "capturing";
      const buttons = (room.buttons || []).slice().sort((a, b) =>
        TS_ACTION_ORDER.indexOf(a.attributes.calibration) - TS_ACTION_ORDER.indexOf(b.attributes.calibration));
      for (const b of buttons) {
        const kind = b.attributes.calibration;
        const busyKey = `press:${b.entity_id}`;
        const busy = this._busy.has(busyKey);
        const disabled = busy || b.state === "unavailable"
          || (kind === "abort" && !capturing)
          || (kind === "weights" && !b.attributes.link_weights_pending);
        const cls = kind === "abort" || kind === "reset" ? "danger" : kind === "weights" ? "warn" : "";
        const title = TS_ACTION_INFO[kind] || "";
        parts.push(`<button class="ts-btn ${cls}" data-ts-press="${tsEsc(b.entity_id)}"
          ${disabled ? "disabled" : ""} title="${tsEsc(title)}">${tsEsc(TS_ACTION_TEXT[kind] || kind)}</button>`);
      }
    }
    if (!parts.length) return "";
    return `<div class="ts-actions">${parts.join("")}</div>`;
  }

  _onCardClick(ev) {
    const press = ev.target.closest("[data-ts-press]");
    if (press) {
      const entityId = press.dataset.tsPress;
      if (entityId && entityId.includes("reset") && !window.confirm(
        "Modell wirklich zurücksetzen? Alle Kalibrierungen des Raums gehen verloren.")) return;
      this._pressButton(entityId);
      return;
    }
    const teach = ev.target.closest("[data-ts-teach]");
    if (teach) {
      const { roomId } = this._roomData();
      if (roomId) this._teach(roomId, teach.dataset.tsTeach);
    }
  }

  connectedCallback() {
    this.addEventListener("click", (ev) => this._onCardClick(ev));
  }
}

// ---------------------------------------------------------------------------
// threadsense-summary
// ---------------------------------------------------------------------------

class ThreadSenseSummaryCard extends ThreadSenseCardBase {
  _render() {
    if (!this._hass) return;
    const { rooms, quality } = tsEntitiesByRoom(this._hass);
    const roomIds = [...rooms.keys()]
      .filter((id) => id !== "unassigned")
      .sort((a, b) => tsRoomLabel(rooms.get(a), a).localeCompare(tsRoomLabel(rooms.get(b), b)));
    const summary = { occupied: 0, clear: 0, unknown: 0 };
    for (const id of roomIds) summary[tsPresence(rooms.get(id))] += 1;

    const stat = (color, count, label) =>
      `<span class="ts-stat"><i class="ts-dot" style="background:${color}"></i><strong>${count}</strong>&nbsp;${label}</span>`;
    const qualityPct = quality && quality.state !== "unknown" && quality.state !== "unavailable"
      ? `${Number(quality.state).toFixed(0)} %` : null;

    const rows = roomIds.map((id) => {
      const room = rooms.get(id);
      const presence = tsPresence(room);
      const score = tsScore(room);
      const label = tsRoomLabel(room, id);
      return `<div class="ts-room-row">
        <i class="ts-dot" style="background:${TS_COLORS[presence] || TS_COLORS.unknown}"></i>
        <span class="ts-room-name" title="${tsEsc(id)}">${tsEsc(label)}</span>
        ${this._modelBadge(room)}
        <span class="ts-room-score">${tsIsNum(score) ? `${Math.round(score)}%` : "–"}</span>
      </div>`;
    }).join("");

    this._shell(`
      <div class="ts-head">
        <span class="ts-title">ThreadSense</span>
      </div>
      <div class="ts-summary-line">
        ${stat(TS_COLORS.occupied, summary.occupied, "belegt")}
        ${stat(TS_COLORS.clear, summary.clear, "frei")}
        ${stat(TS_COLORS.unknown, summary.unknown, "unbekannt")}
        ${qualityPct ? `<span class="ts-stat" title="Anteil verwertbarer Thread-Diagnose-Messungen">Datenqualität <strong>${tsEsc(qualityPct)}</strong></span>` : ""}
      </div>
      ${roomIds.length ? `<div class="ts-rooms">${rows}</div>`
        : '<div class="ts-empty">Keine ThreadSense-Räume konfiguriert.</div>'}
      <p class="ts-note">Area-level Anwesenheit — niemals Personenidentität. „Unbekannt" ist ein ehrlicher Zustand bei unzureichenden Daten.</p>`);
  }
}

// ---------------------------------------------------------------------------
// threadsense-room
// ---------------------------------------------------------------------------

class ThreadSenseRoomCard extends ThreadSenseCardBase {
  _render() {
    if (!this._hass) return;
    const { roomId, room } = this._roomData();
    if (!roomId || !room.stateSensor) {
      this._shell(`<div class="ts-empty">ThreadSense-Raum „${tsEsc(this._roomRef || "?")}“ nicht gefunden — prüfen, ob die Integration Räume konfiguriert hat.</div>`);
      return;
    }
    const presence = tsPresence(room);
    const score = tsScore(room);
    const label = tsRoomLabel(room, roomId);
    const confidence = room.stateSensor.attributes?.confidence;
    const st = room.stateSensor.attributes || {};
    const cal = room.calibration?.attributes || {};
    const linkCount = st.link_count ?? room.scoreSensor?.attributes?.link_count ?? 0;
    const updated = tsTimeAgo(room.stateSensor.last_updated || room.calibration?.last_updated);
    const instruction = cal.instruction || st.capture_instruction || "";
    const capturing = tsModelState(room) === "capturing";

    const metaBits = [
      linkCount ? `${linkCount} Links` : "",
      confidence ? `Konfidenz: ${confidence}` : "",
      updated ? `Aktualisiert ${updated}` : "",
    ].filter(Boolean).join(" · ");

    const captureHtml = capturing ? this._captureProgressHtml(cal, st) : "";
    const scoreBlock = this._cfgBool("show_score", true) ? `
      <div class="ts-score-row">
        <span class="ts-score">${tsIsNum(score) ? `${Math.round(score)}%` : "–"}</span>
        <span class="ts-score-sub">${tsEsc(TS_LABELS[presence] || TS_LABELS.unknown)}<br>${tsEsc(confidence || "")}</span>
      </div>
      ${this._scoreBar(score)}` : "";

    this._shell(`
      <div class="ts-head">
        <span class="ts-title"><i class="ts-dot" style="background:${TS_COLORS[presence] || TS_COLORS.unknown}"></i>${tsEsc(label)}</span>
        <span class="ts-badges">${this._presenceBadge(presence)}${this._modelBadge(room)}</span>
      </div>
      ${scoreBlock}
      ${instruction ? `<div class="ts-instruction">${tsEsc(instruction)}</div>` : ""}
      ${captureHtml}
      ${metaBits ? `<p class="ts-meta">${tsEsc(metaBits)}</p>` : ""}
      ${this._buttonsHtml(roomId, room)}`);
  }

  _captureProgressHtml(cal, st) {
    const src = { ...st, ...cal };
    const elapsed = src.capture_elapsed_seconds;
    const minSeconds = src.capture_min_seconds;
    const covered = src.capture_links_covered;
    const total = src.capture_links_total;
    if (!tsIsNum(elapsed)) return "";
    const timePct = tsIsNum(minSeconds) && minSeconds > 0
      ? Math.min(100, (elapsed / minSeconds) * 100) : null;
    const linkPct = tsIsNum(covered) && tsIsNum(total) && total > 0
      ? Math.min(100, (covered / total) * 100) : null;
    const kind = src.capture_kind === "occupied" ? "belegt" : "leer";
    const rows = [];
    if (timePct !== null) {
      rows.push(`<div class="ts-progress-row"><span>Zeit</span>
        <span class="ts-progress-bar"><i style="width:${timePct.toFixed(1)}%"></i></span>
        <span>${tsFmtSeconds(elapsed)} / ${tsFmtSeconds(minSeconds)}</span></div>`);
    }
    if (linkPct !== null) {
      rows.push(`<div class="ts-progress-row"><span>Links</span>
        <span class="ts-progress-bar"><i class="links" style="width:${linkPct.toFixed(1)}%"></i></span>
        <span>${covered}/${total}</span></div>`);
    }
    return `<div class="ts-progress">
      <div class="ts-meta"><strong>Aufzeichnung (${tsEsc(kind)}) läuft</strong></div>
      ${rows.join("")}</div>`;
  }
}

// ---------------------------------------------------------------------------
// threadsense-calibration
// ---------------------------------------------------------------------------

class ThreadSenseCalibrationCard extends ThreadSenseRoomCard {
  _render() {
    if (!this._hass) return;
    const { roomId, room } = this._roomData();
    if (!roomId || !room.calibration) {
      this._shell(`<div class="ts-empty">Kein Kalibrierungs-Sensor für „${tsEsc(this._roomRef || "?")}“ gefunden.</div>`);
      return;
    }
    const cal = room.calibration.attributes || {};
    const st = room.stateSensor?.attributes || {};
    const src = { ...st, ...cal };
    const label = tsRoomLabel(room, roomId);
    const baseline = src.baseline_samples;
    const minBaseline = src.min_baseline;
    const occupied = src.occupied_samples;
    const hasOccupiedRef = src.occupied_reference;
    const statusText = room.calibration.state;
    const nextStep = src.next_step;
    const reason = src.calibration_reason || src.last_reason || "";

    const bar = (barLabel, value, max, suffix = "") => {
      if (!tsIsNum(value) || !tsIsNum(max) || max <= 0) return "";
      const pct = Math.min(100, (value / max) * 100);
      return `<div class="ts-progress-row"><span>${tsEsc(barLabel)}</span>
        <span class="ts-progress-bar"><i style="width:${pct.toFixed(1)}%"></i></span>
        <span>${value}/${max}${tsEsc(suffix)}</span></div>`;
    };

    this._shell(`
      <div class="ts-head">
        <span class="ts-title">Kalibrierung — ${tsEsc(label)}</span>
        <span class="ts-badges">${this._modelBadge(room)}</span>
      </div>
      ${statusText ? `<p class="ts-meta"><strong>${tsEsc(statusText)}</strong></p>` : ""}
      ${cal.instruction ? `<div class="ts-instruction">${tsEsc(cal.instruction)}</div>` : ""}
      ${cal.detail ? `<p class="ts-meta">${tsEsc(cal.detail)}</p>` : ""}
      <div class="ts-progress">
        ${bar("Leer-Referenz", baseline, minBaseline, " Samples")}
        ${bar("Belegt-Referenz", hasOccupiedRef ? occupied : null, minBaseline, " Samples")}
      </div>
      ${this._captureProgressHtml(cal, st)}
      ${nextStep ? `<p class="ts-meta">Nächster Schritt: ${tsEsc(nextStep)}</p>` : ""}
      ${reason ? `<p class="ts-meta">${tsEsc(reason)}</p>` : ""}
      ${cal.last_capture_result ? `<p class="ts-note">Letztes Ergebnis: ${tsEsc(cal.last_capture_result)}</p>` : ""}
      ${this._buttonsHtml(roomId, room)}`);
  }
}

// ---------------------------------------------------------------------------
// Registration
// ---------------------------------------------------------------------------

window.customCards = window.customCards || [];
window.customCards.push(
  {
    type: "threadsense-summary",
    name: "ThreadSense Übersicht",
    description: "Area-level Belegungsübersicht: belegt/frei/unbekannt je Raum, Datenqualität und Raumstatus. Nie Personenidentität.",
    preview: false,
  },
  {
    type: "threadsense-room",
    name: "ThreadSense Raum",
    description: "Ein ThreadSense-Raum: Presence-Status, heuristischer Score, Kalibrierungsstatus und optional die Kalibrierungs-Buttons. Konfiguration: room (room_id oder entity_id), actions, teach, show_score.",
    preview: false,
  },
  {
    type: "threadsense-calibration",
    name: "ThreadSense Kalibrierung",
    description: "Kalibrierierungs-Ansicht für einen Raum: Status, Anleitung, Referenz-Fortschritt, Session-Fortschritt und alle Capture-/Teach-Buttons. Konfiguration: room (room_id oder entity_id).",
    preview: false,
  },
);

customElements.define("threadsense-summary-card", ThreadSenseSummaryCard);
customElements.define("threadsense-room-card", ThreadSenseRoomCard);
customElements.define("threadsense-calibration-card", ThreadSenseCalibrationCard);

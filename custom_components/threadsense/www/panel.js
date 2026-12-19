/* ThreadSense calibration panel.
 *
 * Vanilla custom element registered as `threadsense-panel` through
 * panel_custom (embed_iframe=False). It only reads existing entities —
 * sensor.threadsense_*_{state,score,calibration}, the per-room button.*
 * commissioning controls and the away-mode switch — so it works without any
 * backend changes and stays honest about what the model can and cannot know.
 *
 * On top of the entity state it keeps a small client-side ring buffer per
 * room (score + label samples) to draw longer trend charts and an occupancy
 * timeline than the 20-point `history` attribute alone allows. Nothing is
 * persisted; buffers live only for the lifetime of the panel element.
 */

const LABELS = {
  unknown: "Unbekannt",
  clear: "Wahrscheinlich frei",
  occupied: "Wahrscheinlich belegt",
};

const LABEL_SHORT = {
  unknown: "unbekannt",
  clear: "frei",
  occupied: "belegt",
};

// Semantic colors for the three honest states. CSS variables on :host allow
// theme overrides; the fallbacks match Home Assistant's light/dark palettes.
const LABEL_VARS = {
  clear: "var(--ts-clear, #43a047)",
  occupied: "var(--ts-occupied, #fb8c00)",
  unknown: "var(--ts-unknown, #90a4ae)",
};

const CONFIDENCE = {
  heuristic: "heuristische Schätzung",
  low: "niedrig — begrenzte Link-Abdeckung",
  unavailable: "nicht verfügbar",
};

function confidenceLabel(confidence) {
  // Handle both legacy "model_v2_heuristic" and new "heuristic_room-presence-v8" formats
  if (confidence && confidence.startsWith("heuristic_")) {
    return CONFIDENCE.heuristic;
  }
  return CONFIDENCE[confidence] || confidence || "unbekannt";
}

const KIND_TEXT = {
  empty: "Leerer Raum",
  occupied: "Belegt",
};

const CAPTURE_KIND_GUIDE = {
  empty: "Der Raum muss während der gesamten Aufzeichnung leer bleiben. Normale Hintergrundgeräusche sind okay.",
  occupied: "Eine Person sollte sich während der gesamten Aufzeichnung im Raum aufhalten und zwischen verschiedenen Stellen wechseln — auch Sitzen ist okay, aber Bewegung verbessert die Messung.",
};

const CAPTURE_RESULT = {
  recalibration_required: "Neuberechnung erforderlich",
  capture_finished_partial_coverage: "Aufzeichnung beendet — nur Teilabdeckung",
  capture_finished_with_warning: "Aufzeichnung beendet (mit Warnung)",
  capture_finished: "Aufzeichnung abgeschlossen",
  capture_aborted: "Aufzeichnung abgebrochen",
  capture_started: "Aufzeichnung gestartet",
  model_reset: "Modell zurückgesetzt",
};

const ACTION_TEXT = {
  empty: "Leeren Raum kalibrieren",
  occupied: "Belegte Kalibrierung (optional)",
  abort: "Aufzeichnung abbrechen",
  weights: "Link-Gewichte anwenden",
  reset: "Modell zurücksetzen",
};

const TEACH_TEXT = {
  occupied: "Jetzt belegt",
  empty: "Jetzt frei",
};

const TOAST_ICON = { ok: "✓", error: "✕", warn: "!", info: "→" };

const EVIDENCE_MAP = {
  no_intra_room_links: "keine raum-internen Links — nur Grenz-Signale",
  weak_link_corroboration: "wenige Links bestätigen die Änderung",
  no_usable_signal_features: "keine verwertbaren Link-Messungen",
  no_links_assigned: "keine Links zugeordnet",
  stale_no_eligible_samples: "zu lange keine frische Daten",
  baseline_incomplete: "Baseline unvollständig",
  capture_in_progress: "Kalibrierung läuft",
  occupied_reference: "Belegt-Referenz aktiv",
  weak_reference_separation: "schwache Trennung leer/belegt",
  inverted_occupied_reference: "invertierte Belegt-Referenz",
  inverted_occupied_reference_ignored: "invertierte Belegt-Referenz ignoriert",
  occupied_label_suppressed_no_reference: "Belegt-Label unterdrückt (keine Referenz)",
  no_score_headroom: "kein Bewertungs-Spielraum",
};

// ---------------------------------------------------------------------------
// Small formatting helpers
// ---------------------------------------------------------------------------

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

function fmtNum(value, digits = 2) {
  if (value === null || value === undefined || Number.isNaN(Number(value))) return "–";
  return Number(value).toFixed(digits);
}

function fmtClock(ts) {
  return new Date(ts).toLocaleTimeString([], { hour: "2-digit", minute: "2-digit", second: "2-digit" });
}

function actionErrorText(err) {
  const msg = err?.message || err?.error?.message || String(err || "unbekannter Fehler");
  return String(msg).slice(0, 160);
}

function timeAgo(iso) {
  if (!iso) return "";
  const then = new Date(iso).getTime();
  if (Number.isNaN(then)) return "";
  const s = Math.max(0, Math.round((Date.now() - then) / 1000));
  if (s < 10) return "gerade eben";
  if (s < 60) return `vor ${s} s`;
  const m = Math.floor(s / 60);
  if (m < 60) return `vor ${m} Min.`;
  const h = Math.floor(m / 60);
  if (h < 24) return `vor ${h} Std.`;
  return `vor ${Math.floor(h / 24)} Tagen`;
}

// ---------------------------------------------------------------------------
// Entity discovery (unchanged contract)
// ---------------------------------------------------------------------------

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

function roomPresenceLabel(room) {
  const st = room.stateSensor;
  if (st && ["occupied", "clear", "unknown"].includes(st.state)) return st.state;
  const l = room.scoreSensor?.attributes?.label;
  return ["occupied", "clear", "unknown"].includes(l) ? l : "unknown";
}

function roomScoreValue(room) {
  const score = room.scoreSensor;
  const raw = score?.state;
  if (raw === null || raw === undefined || raw === "unknown" || raw === "unavailable") {
    const p = room.stateSensor?.attributes?.probability;
    return typeof p === "number" ? p * 100 : null;
  }
  const v = Number(raw);
  return Number.isFinite(v) ? v : null;
}

// ---------------------------------------------------------------------------
// Room status / guides (kept semantics, restyled output)
// ---------------------------------------------------------------------------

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

// Lower sorts first: rooms that need attention surface at the top.
const STATUS_ORDER = {
  capturing: 0,
  needs_empty: 1,
  needs_calibration: 2,
  recalibrate: 3,
  stale: 4,
  calibrated: 5,
};

const STATUS_INFO = {
  capturing: "Eine Kalibrierungs-Aufzeichnung läuft gerade — der Raumstatus wird live mitgelernt.",
  calibrated: "Der Leer-Referenzzustand ist gespeichert; optional liegt auch eine Belegt-Referenz vor.",
  needs_empty: "Eine Belegt-Referenz existiert, aber die Leer-Referenz fehlt — zuerst „Leeren Raum kalibrieren“.",
  needs_calibration: "Für diesen Raum wurde noch keine Kalibrierung aufgezeichnet.",
  recalibrate: "Das Modell wurde zurückgesetzt (z. B. nach Integrations-Update oder angewendeten Link-Gewichten) — Aufzeichnungen wiederholen.",
  stale: "Zu wenig frische Thread-Diagnosedaten — die Raumgeräte sind vermutlich nicht erreichbar.",
};

function statusBadge(status) {
  const map = {
    capturing: ["Kalibrierung läuft", "warn", "live"],
    calibrated: ["Kalibriert", "ok", ""],
    needs_empty: ["Kalibrierung unvollständig", "warn", ""],
    needs_calibration: ["Kalibrierung erforderlich", "warn", ""],
    recalibrate: ["Neuberechnung nötig", "warn", ""],
    stale: ["Veraltet", "error", ""],
  };
  const [text, tone, extra] = map[status.key] || ["Unbekannt", "", ""];
  const info = STATUS_INFO[status.key] || "";
  return `<span class="badge ${tone} ${extra}" title="${esc(info)}">${esc(text)}</span>`;
}

const PRESENCE_INFO = {
  occupied: "Wahrscheinlich ist mindestens eine Person im Bereich. Erkannt wird nie wer, wie viele oder was — nur area-level Anwesenheit.",
  clear: "Wahrscheinlich ist der Bereich frei — basierend auf der Kalibrierung und aktuellen Link-Messungen.",
  unknown: "Keine verlässliche Aussage möglich: fehlende oder unzureichende Daten. Ein ehrlicher Zustand, keine Vermutung.",
};

function presenceBadge(label) {
  const map = {
    occupied: ["Belegt", "occupied"],
    clear: ["Frei", "clear"],
    unknown: ["Unbekannt", "unknown"],
  };
  const [text, cls] = map[label] || map.unknown;
  const info = PRESENCE_INFO[label] || PRESENCE_INFO.unknown;
  return `<span class="badge presence ${cls}" title="${esc(info)}">${esc(text)}</span>`;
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

// ---------------------------------------------------------------------------
// Reliability scoring (unchanged algorithm, restyled markup)
// ---------------------------------------------------------------------------

function reliabilityScore(room) {
  const cal = room.calibration?.attributes || {};
  const st = room.stateSensor?.attributes || {};
  const modelState = cal.model_state || st.model_state || "learning";
  const baseline = cal.baseline_samples ?? st.baseline_samples ?? 0;
  const minBaseline = cal.min_baseline ?? st.min_baseline ?? 30;
  const occupied = cal.occupied_samples ?? st.occupied_samples ?? 0;
  const hasOccupiedRef = cal.occupied_reference ?? st.occupied_reference ?? false;
  const evalData = cal.eval || st.eval || {};
  const referenceStatus = evalData.occupied_reference_status;
  const separation = evalData.reference_separation;

  let score = 0;
  const factors = [];

  if (baseline >= minBaseline) {
    score += 40;
    factors.push({ label: "Baseline vollständig", points: 40, max: 40 });
  } else if (baseline > 0) {
    const points = Math.round(40 * (baseline / minBaseline));
    score += points;
    factors.push({ label: `Baseline ${baseline}/${minBaseline}`, points, max: 40 });
  } else {
    factors.push({ label: "Keine Baseline", points: 0, max: 40 });
  }

  if (hasOccupiedRef && occupied >= minBaseline) {
    score += 30;
    factors.push({ label: "Belegt-Referenz vorhanden", points: 30, max: 30 });
  } else if (hasOccupiedRef) {
    const points = Math.round(30 * (occupied / minBaseline));
    score += points;
    factors.push({ label: `Belegt-Referenz ${occupied}/${minBaseline}`, points, max: 30 });
  } else {
    factors.push({ label: "Keine Belegt-Referenz", points: 0, max: 30 });
  }

  if (referenceStatus === "usable" && separation >= 2.0) {
    score += 20;
    factors.push({ label: "Gute Referenz-Trennung", points: 20, max: 20 });
  } else if (referenceStatus === "weak") {
    score += 10;
    factors.push({ label: "Schwache Referenz-Trennung", points: 10, max: 20 });
  } else if (referenceStatus === "inverted") {
    factors.push({ label: "Invertierte Referenz", points: 0, max: 20 });
  } else {
    factors.push({ label: "Keine Referenz-Evaluierung", points: 0, max: 20 });
  }

  if (modelState === "ready") {
    score += 10;
    factors.push({ label: "Modell bereit", points: 10, max: 10 });
  } else if (modelState === "stale") {
    score += 5;
    factors.push({ label: "Modell veraltet", points: 5, max: 10 });
  } else {
    factors.push({ label: "Modell nicht bereit", points: 0, max: 10 });
  }

  const hasWarning = cal.capture_quality_warning || st.capture_quality_warning;
  if (hasWarning) {
    score = Math.max(0, score - 15);
    factors.push({ label: "Qualitätswarnung", points: -15, max: 0 });
  }

  return {
    score: Math.min(100, Math.max(0, score)),
    factors,
    level: score >= 80 ? "excellent" : score >= 60 ? "good" : score >= 40 ? "fair" : score >= 20 ? "poor" : "unreliable",
    label: score >= 80 ? "Hoch zuverlässig" : score >= 60 ? "Zuverlässig" : score >= 40 ? "Mäßig" : score >= 20 ? "Unzuverlässig" : "Sehr unzuverlässig"
  };
}

const REL_INFO =
  "Zuverlässigkeits-Score (0–100) aus Baseline-Vollständigkeit, Belegt-Referenz, Referenz-Trennung und Modellzustand — je mehr Kalibrierungsdaten, desto höher.";

function reliabilityBadge(reliability) {
  return `<span class="badge rel-${esc(reliability.level)}" title="${esc(REL_INFO)}">${esc(reliability.label)}</span>`;
}

function reliabilityBar(reliability) {
  const percentage = reliability.score;
  const cls = reliability.level === "excellent" || reliability.level === "good" ? "good"
    : reliability.level === "fair" || reliability.level === "poor" ? "warn" : "bad";
  return `<div class="reliability" title="Zuverlässigkeit: ${percentage}/100">
    <div class="reliability-track"><div class="reliability-fill ${cls}" style="width:${percentage}%"></div></div>
    <span class="reliability-text num">${percentage}</span>
  </div>`;
}

function reliabilityDetails(reliability, detailKey) {
  return `<details class="details" data-detail="${esc(detailKey)}">
    <summary>Zuverlässigkeits-Faktoren</summary>
    <div class="factor-list">
      ${reliability.factors.map((f) => `
        <div class="factor ${f.points < 0 ? "neg" : ""}">
          <span>${esc(f.label)}</span>
          <span class="num">${f.points > 0 ? "+" : ""}${f.points}/${f.max}</span>
        </div>`).join("")}
    </div>
  </details>`;
}

// ---------------------------------------------------------------------------
// Charts and data trends (client-side ring buffer per room)
// ---------------------------------------------------------------------------

const BUFFER_MAX = 360;      // ~30 min at the default 5 s scan interval
const SAMPLE_MIN_GAP_MS = 2500;

function isNum(v) {
  return typeof v === "number" && Number.isFinite(v);
}

// Builds {t, v, l} samples for one room. Seeds once from the sensor's own
// 20-point history attribute, then appends live samples throttled to avoid
// duplicate points when `hass` updates faster than the scan interval.
function sampleRoom(buf, room, now) {
  const st = room.stateSensor?.attributes || {};
  const score = roomScoreValue(room);
  const label = roomPresenceLabel(room);

  if (!buf.seeded) {
    buf.seeded = true;
    const hist = room.scoreSensor?.attributes?.history;
    if (Array.isArray(hist)) {
      const base = now - hist.length * SAMPLE_MIN_GAP_MS;
      hist.forEach((v, i) => {
        if (isNum(v)) buf.pts.push({ t: base + i * SAMPLE_MIN_GAP_MS, v, l: label });
      });
    }
  }

  const last = buf.pts[buf.pts.length - 1];
  // Sub-second duplicate renders carry no information.
  if (last && now - last.t < 500 && last.v === score && last.l === label) return;
  const fresh = !last || now - last.t >= SAMPLE_MIN_GAP_MS;
  const changed = !last || last.v !== score || last.l !== label;
  if (!fresh && !changed) return;
  buf.pts.push({ t: now, v: score, l: label });
  if (buf.pts.length > BUFFER_MAX) buf.pts.splice(0, buf.pts.length - BUFFER_MAX);
}

function scoreChart(pts, threshold, opts = {}) {
  const W = opts.w || 640, H = opts.h || 150, P = opts.pad || 10;
  const AXH = opts.timeAxis ? 20 : 0;   // extra bottom space for time labels
  const numeric = pts.map((p, i) => ({ i, v: p.v })).filter((p) => isNum(p.v));
  if (numeric.length < 2) {
    return `<div class="chart-empty">Trend erscheint nach dem zweiten Messwert.</div>`;
  }
  let lo = Math.min(...numeric.map((p) => p.v));
  let hi = Math.max(...numeric.map((p) => p.v));
  if (isNum(threshold)) {
    lo = Math.min(lo, threshold);
    hi = Math.max(hi, threshold);
  }
  if (hi - lo < 8) { const mid = (hi + lo) / 2; lo = mid - 4; hi = mid + 4; }
  const pad = (hi - lo) * 0.08;
  lo -= pad; hi += pad;

  const n = pts.length;
  const x = (i) => P + (n === 1 ? 0 : (i / (n - 1)) * (W - 2 * P));
  const plotH = H - 2 * P - AXH;
  const y = (v) => H - P - AXH - ((v - lo) / (hi - lo)) * plotH;

  // Segmented line colored by the presence label of each sample; each run
  // also gets a soft area fill in the same label color.
  let lines = "";
  let areas = "";
  let runLabel = null;
  let run = [];
  const flush = () => {
    if (run.length >= 2) {
      const d = run.map((p) => `${p.first ? "M" : "L"}${x(p.i).toFixed(1)},${y(p.v).toFixed(1)}`).join(" ");
      lines += `<path class="chart-line seg-${esc(runLabel)}" d="${d}"/>`;
      const baseY = (H - P - AXH).toFixed(1);
      areas += `<path class="chart-area-fill fill-${esc(runLabel)}" d="${d} L${x(run[run.length - 1].i).toFixed(1)},${baseY} L${x(run[0].i).toFixed(1)},${baseY} Z"/>`;
    } else if (run.length === 1) {
      const p = run[0];
      lines += `<circle class="chart-dot seg-${esc(runLabel)}" cx="${x(p.i).toFixed(1)}" cy="${y(p.v).toFixed(1)}" r="2.5"/>`;
    }
    run = [];
  };
  pts.forEach((p, i) => {
    const l = LABEL_VARS[p.l] ? p.l : "unknown";
    if (!isNum(p.v)) { flush(); runLabel = null; return; }
    if (l !== runLabel) { flush(); runLabel = l; }
    run.push({ i, v: p.v, first: run.length === 0 });
  });
  flush();

  // Horizontal grid + threshold.
  const grid = [0, 0.5, 1].map((f) => {
    const gy = P + f * plotH;
    const gv = hi - f * (hi - lo);
    return `<line class="chart-grid" x1="${P}" y1="${gy.toFixed(1)}" x2="${W - P}" y2="${gy.toFixed(1)}"/>
      <text class="chart-tick" x="${W - P - 4}" y="${(gy + 3).toFixed(1)}" text-anchor="end">${Math.round(gv)}</text>`;
  }).join("");
  const thresholdLine = isNum(threshold)
    ? `<line class="chart-threshold" x1="${P}" y1="${y(threshold).toFixed(1)}" x2="${W - P}" y2="${y(threshold).toFixed(1)}"/>` : "";

  let axis = "";
  if (opts.timeAxis && pts.length > 1) {
    const fmtT = (t) => new Date(t).toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" });
    for (let k = 0; k <= 5; k += 1) {
      const idx = Math.round((k / 5) * (pts.length - 1));
      const p = pts[idx];
      if (p && p.t) {
        axis += `<text class="chart-tick axis" x="${x(idx).toFixed(1)}" y="${H - 5}" text-anchor="middle">${fmtT(p.t)}</text>`;
      }
    }
  }

  // Highlight the most recent numeric sample.
  let nowDot = "";
  for (let i = pts.length - 1; i >= 0; i -= 1) {
    if (isNum(pts[i].v)) {
      const nl = LABEL_VARS[pts[i].l] ? pts[i].l : "unknown";
      nowDot = `<circle class="chart-now seg-${esc(nl)}" cx="${x(i).toFixed(1)}" cy="${y(pts[i].v).toFixed(1)}" r="3.2"/>`;
      break;
    }
  }

  return `<svg class="chart" viewBox="0 0 ${W} ${H}" role="img"
      aria-label="Score-Verlauf der letzten Minuten">
    ${grid}${thresholdLine}${axis}
    ${areas}
    <g>${lines}</g>
    ${nowDot}
  </svg>
  <div class="chart-legend">
    <span class="legend-item" title="Abschnitte, in denen der Raum als frei bewertet wurde"><i class="dot seg-clear"></i>frei</span>
    <span class="legend-item" title="Abschnitte, in denen der Raum als belegt bewertet wurde"><i class="dot seg-occupied"></i>belegt</span>
    <span class="legend-item" title="Abschnitte ohne verlässliche Aussage"><i class="dot seg-unknown"></i>unbekannt</span>
    ${isNum(threshold) ? `<span class="legend-item threshold" title="Konfigurierte Belegungs-Schwelle (occupied_threshold)">Schwellwert ${Math.round(threshold)}%</span>` : ""}
    <span class="legend-item muted num" title="Minimum und Maximum des angezeigten Score-Bereichs">${Math.round(lo)}–${Math.round(hi)}</span>
  </div>`;
}

function occupancyTimeline(pts) {
  if (pts.length < 2) return "";
  // Collapse consecutive equal labels into runs.
  const runs = [];
  for (const p of pts) {
    const l = LABEL_VARS[p.l] ? p.l : "unknown";
    const last = runs[runs.length - 1];
    if (last && last.l === l) last.n += 1;
    else runs.push({ l, n: 1, t0: p.t, t1: p.t });
    if (runs.length) runs[runs.length - 1].t1 = p.t;
  }
  const fmtT = (t) => new Date(t).toLocaleTimeString([], { hour: "2-digit", minute: "2-digit", second: "2-digit" });
  const bars = runs.map((r) =>
    `<div class="tl-seg tl-${r.l}" style="flex:${r.n}" title="${esc(LABEL_SHORT[r.l] || r.l)} · ${fmtT(r.t0)}–${fmtT(r.t1)}"></div>`
  ).join("");
  return `<div class="timeline" aria-label="Belegungsverlauf"
      title="Belegungsstatus über die letzten ~30 Minuten — jede Farbe ein zusammenhängender Zeitabschnitt">${bars}</div>
    <div class="timeline-axis"><span>vor ${Math.max(1, Math.round((Date.now() - pts[0].t) / 60000))} Min.</span><span>jetzt</span></div>`;
}

// Compact activity summary derived from the client-side sample buffer:
// time-weighted label shares over the buffered window (~30 min), how long
// the current label has been stable and score min/max/mean. Display-only —
// nothing here is persisted or fed back into the model.
function roomActivity(pts, now = Date.now()) {
  if (!pts || pts.length < 2) return null;
  const spans = { clear: 0, occupied: 0, unknown: 0 };
  const vals = [];
  for (let i = 0; i < pts.length; i += 1) {
    const p = pts[i];
    const l = LABEL_VARS[p.l] ? p.l : "unknown";
    const next = pts[i + 1];
    spans[l] += Math.max(0, (next ? next.t : now) - p.t);
    if (isNum(p.v)) vals.push(p.v);
  }
  const total = spans.clear + spans.occupied + spans.unknown;
  if (total <= 0) return null;
  const share = (k) => Math.round((spans[k] / total) * 100);

  const norm = (l) => (LABEL_VARS[l] ? l : "unknown");
  const lastLabel = norm(pts[pts.length - 1].l);
  let stableSince = pts[0].t;
  for (let i = pts.length - 1; i >= 0; i -= 1) {
    if (norm(pts[i].l) !== lastLabel) { stableSince = pts[i + 1].t; break; }
    stableSince = pts[i].t;
  }

  return {
    shares: { clear: share("clear"), occupied: share("occupied"), unknown: share("unknown") },
    sinceSec: Math.max(0, Math.round((now - stableSince) / 1000)),
    scoreMin: vals.length ? Math.min(...vals) : null,
    scoreMax: vals.length ? Math.max(...vals) : null,
    scoreAvg: vals.length ? vals.reduce((a, b) => a + b, 0) / vals.length : null,
  };
}

function activityHtml(act) {
  if (!act) return "";
  const seg = (k) => (act.shares[k] > 0
    ? `<i class="act-seg act-${k}" style="width:${act.shares[k]}%"></i>` : "");
  const bits = [
    `frei ${act.shares.clear} %`,
    `belegt ${act.shares.occupied} %`,
    `unbekannt ${act.shares.unknown} %`,
    `Status seit ${fmtMinutes(act.sinceSec)}`,
  ];
  if (act.scoreAvg !== null) {
    bits.push(`Score Ø ${Math.round(act.scoreAvg)} · ${Math.round(act.scoreMin)}–${Math.round(act.scoreMax)}`);
  }
  return `<div class="activity" title="Zeitgewichtete Status-Verteilung über den gepufferten Zeitraum (ca. 30 Min.) — wie viel Zeit der Raum in welchem Zustand war">
    <div class="act-bar">${seg("clear")}${seg("occupied")}${seg("unknown")}</div>
    <div class="act-meta num">${esc(bits.join(" · "))}</div>
  </div>`;
}

function decisionMeter(room, opts = {}) {
  const st = room.stateSensor?.attributes || {};
  const ev = st.eval || {};
  const value = ev.value;
  const median = ev.baseline_median;
  const boundary = ev.decision_boundary;
  const spread = isNum(ev.baseline_spread) ? ev.baseline_spread : null;
  if (!isNum(value) && !isNum(boundary)) return "";

  const W = opts.w || 320, H = opts.h || 64;
  const u = H / 64;                    // scale unit: all offsets derive from H
  const AX = 8 * u, AW = W - 16 * u, AY = 30 * u;
  const fs = Math.round(9 * u);
  const nums = [value, median, boundary].filter(isNum);
  if (!nums.length) return "";
  let lo = Math.min(...nums);
  let hi = Math.max(...nums);
  if (spread !== null && isNum(median)) {
    lo = Math.min(lo, median - spread);
    hi = Math.max(hi, median + spread);
  }
  if (hi - lo < 1e-6) { lo -= 0.5; hi += 0.5; }
  const pad = (hi - lo) * 0.12;
  lo -= pad; hi += pad;
  const px = (v) => AX + ((v - lo) / (hi - lo)) * AW;

  let inner = "";
  if (isNum(median) && spread !== null) {
    const x0 = px(median - spread), x1 = px(median + spread);
    inner += `<rect class="dm-band" x="${x0.toFixed(1)}" y="${(AY - 9 * u).toFixed(1)}" width="${(x1 - x0).toFixed(1)}" height="${(18 * u).toFixed(1)}" rx="${(4 * u).toFixed(1)}"/>`;
    inner += `<line class="dm-median" x1="${px(median).toFixed(1)}" y1="${(AY - 13 * u).toFixed(1)}" x2="${px(median).toFixed(1)}" y2="${(AY + 13 * u).toFixed(1)}"/>`;
  }
  if (isNum(boundary)) {
    inner += `<line class="dm-boundary" x1="${px(boundary).toFixed(1)}" y1="${(AY - 15 * u).toFixed(1)}" x2="${px(boundary).toFixed(1)}" y2="${(AY + 15 * u).toFixed(1)}"/>`;
  }
  if (isNum(value)) {
    inner += `<line class="dm-stem" x1="${px(value).toFixed(1)}" y1="${(AY + 2 * u).toFixed(1)}" x2="${px(value).toFixed(1)}" y2="${(AY + 14 * u).toFixed(1)}"/>
      <circle class="dm-value" cx="${px(value).toFixed(1)}" cy="${(AY - 4 * u).toFixed(1)}" r="${Math.max(3, 4 * u).toFixed(1)}"/>`;
  }
  inner += `<text class="dm-label" x="${AX}" y="${H - 6 * u}" font-size="${fs}">${lo.toFixed(2)}</text>
    <text class="dm-label right" x="${W - AX}" y="${H - 6 * u}" font-size="${fs}">${hi.toFixed(2)}</text>`;

  return `<div class="decision">
    <div class="decision-head"><span>Entscheidungsraum</span>
      <span class="legend-item"><i class="swatch band"></i>Baseline ± Streuung</span>
      <span class="legend-item"><i class="swatch boundary"></i>Grenze</span>
      <span class="legend-item"><i class="swatch value"></i>Messwert</span></div>
    <svg class="decision-meter" viewBox="0 0 ${W} ${H}" role="img"
      aria-label="Entscheidungsraum: Messwert im Verhältnis zu Baseline und Grenze"
      title="Der Messwert (Punkt) im Verhältnis zur Baseline-Streuung (Band), dem Baseline-Median (Linie) und der Entscheidungsgrenze (rot).">${inner}</svg>
  </div>`;
}

function topLinksViz(room, limit = 6) {
  const links = (room.stateSensor?.attributes?.top_links || room.scoreSensor?.attributes?.top_links || []).slice(0, limit);
  if (!links.length) return "";
  const max = Math.max(...links.map((l) => Math.abs(l.weight ?? l[1] ?? 0)), 1e-9);
  const rows = links.map((l) => {
    const id = String(l.link ?? l[0] ?? "?");
    const w = l.weight ?? l[1] ?? 0;
    const pct = Math.min(100, (Math.abs(w) / max) * 100);
    return `<div class="link-row" title="${esc(id)}">
      <span class="link-id mono">${esc(id.length > 22 ? `${id.slice(0, 21)}…` : id)}</span>
      <span class="link-bar"><i style="width:${pct.toFixed(1)}%"></i></span>
      <span class="link-w num">${fmtNum(w)}</span>
    </div>`;
  }).join("");
  return `<div class="link-list">${rows}</div>`;
}

// Radial link-structure graph: the room in the center, one node per Thread
// observer (the part before ":" in a link id), edge width = summed |weight|.
// The layout is structural only — Thread diagnostics carry no positions, so
// nothing here pretends to be a floor plan.
function networkGraph(room, roomTitle) {
  const st = room.stateSensor?.attributes || {};
  const scoreAttrs = room.scoreSensor?.attributes || {};
  const rawLinks = st.top_links || scoreAttrs.top_links || [];
  const links = rawLinks
    .map((l) => ({ id: String(l.link ?? l[0] ?? ""), w: Number(l.weight ?? l[1] ?? 0) }))
    .filter((l) => l.id && Number.isFinite(l.w));
  const linkCount = st.link_count ?? scoreAttrs.link_count ?? links.length;
  if (!links.length) {
    return `<div class="chart-empty">Keine Link-Daten für die Netzansicht.</div>`;
  }

  const groups = new Map();
  for (const l of links) {
    const obs = l.id.includes(":") ? l.id.split(":", 1)[0] : l.id;
    const g = groups.get(obs) || { obs, n: 0, w: 0 };
    g.n += 1;
    g.w += l.w;
    groups.set(obs, g);
  }
  const observers = [...groups.values()].sort((a, b) => Math.abs(b.w) - Math.abs(a.w));
  const shown = observers.slice(0, 8);
  const hidden = observers.length - shown.length;

  const W = 560, H = 330, CX = W / 2, CY = H / 2 + 6, RX = 208, RY = 118;
  const maxW = Math.max(...shown.map((g) => Math.abs(g.w)), 1e-9);
  const maxN = Math.max(...shown.map((g) => g.n), 1);
  const short = (s, n = 12) => (s.length > n ? `${s.slice(0, n - 1)}…` : s);

  let edges = "";
  let nodes = "";
  shown.forEach((g, i) => {
    const ang = -Math.PI / 2 + (i * 2 * Math.PI) / Math.max(shown.length, 1);
    const x = CX + RX * Math.cos(ang);
    const y = CY + RY * Math.sin(ang);
    g._x = x; g._y = y;
    const wdt = 1 + 5 * (Math.abs(g.w) / maxW);
    edges += `<line class="net-edge" x1="${CX}" y1="${CY}" x2="${x.toFixed(1)}" y2="${y.toFixed(1)}"
      stroke-width="${wdt.toFixed(1)}"><title>${esc(g.obs)} — ${g.n} Link(s), Σ Gewicht ${fmtNum(g.w)}</title></line>`;
  });
  shown.forEach((g) => {
    const r = 8 + 8 * Math.sqrt(g.n / maxN);
    const lx = g._x, ly = g._y;
    const below = ly > CY + 10;
    nodes += `<g class="net-obs">
      <circle cx="${lx.toFixed(1)}" cy="${ly.toFixed(1)}" r="${r.toFixed(1)}">
        <title>${esc(g.obs)} — ${g.n} Link(s), Σ Gewicht ${fmtNum(g.w)}</title></circle>
      <text class="net-label" x="${lx.toFixed(1)}" y="${(ly + (below ? r + 14 : -r - 5)).toFixed(1)}" text-anchor="middle">${esc(short(g.obs))}</text>
      <text class="net-count num" x="${lx.toFixed(1)}" y="${(ly + (below ? r + 25 : -r + 7)).toFixed(1)}" text-anchor="middle">${g.n}</text>
    </g>`;
  });

  const title = short(roomTitle, 16);
  const bw = Math.min(160, Math.max(88, title.length * 8 + 20));
  const bh = 40;
  const roomNode = `<g class="net-room">
    <rect x="${(CX - bw / 2).toFixed(1)}" y="${(CY - bh / 2).toFixed(1)}" width="${bw.toFixed(1)}" height="${bh}" rx="10">
      <title>${esc(roomTitle)} — ${linkCount} Link(s) insgesamt</title></rect>
    <text class="net-room-label" x="${CX}" y="${CY - 2}" text-anchor="middle">${esc(title)}</text>
    <text class="net-room-sub num" x="${CX}" y="${CY + 14}" text-anchor="middle">${linkCount} Links</text>
  </g>`;

  return `<svg class="net" viewBox="0 0 ${W} ${H}" role="img"
      aria-label="Link-Struktur des Raums ${esc(roomTitle)}">
    ${edges}${nodes}${roomNode}
  </svg>
  <p class="net-note">Knoten = Thread-Beobachter, Kanten = diagnostische Links; Linienstärke = kumuliertes Modellgewicht. Die Anordnung ist strukturell — Thread-Diagnosen liefern keine Positionen.</p>
  ${hidden > 0 ? `<p class="net-note">+${hidden} weitere Beobachter nur in der Link-Liste.</p>` : ""}`;
}

function captureProgress(room) {
  const cal = room.calibration?.attributes || {};
  const st = room.stateSensor?.attributes || {};
  const src = { ...st, ...cal };
  const elapsed = src.capture_elapsed_seconds;
  const minSeconds = src.capture_min_seconds;
  const covered = src.capture_links_covered;
  const total = src.capture_links_total;
  const samples = src.capture_samples;
  if (elapsed === null || elapsed === undefined) return "";

  const timePct = isNum(minSeconds) && minSeconds > 0
    ? Math.min(100, (elapsed / minSeconds) * 100) : null;
  const linkPct = isNum(covered) && isNum(total) && total > 0
    ? Math.min(100, (covered / total) * 100) : null;

  const bars = [];
  if (timePct !== null) {
    bars.push(`<div class="progress-row"><span>Zeit</span>
      <span class="progress"><i style="width:${timePct.toFixed(1)}%"></i></span>
      <span class="num">${fmtSeconds(elapsed)} / ${fmtMinutes(minSeconds)}</span></div>`);
  }
  if (linkPct !== null) {
    bars.push(`<div class="progress-row"><span>Links</span>
      <span class="progress"><i class="links" style="width:${linkPct.toFixed(1)}%"></i></span>
      <span class="num">${covered}/${total}</span></div>`);
  }
  const meta = [];
  if (isNum(samples)) meta.push(`Samples: ${samples}`);
  const kind = src.capture_kind === "occupied" ? "belegt" : "leer";
  return `<div class="capture">
    <div class="capture-title">Aufzeichnung (${esc(kind)}) läuft</div>
    ${bars.join("")}
    ${meta.length ? `<div class="capture-meta num">${meta.join(" · ")}</div>` : ""}
  </div>`;
}

function metricTile(label, value, sub = "") {
  if (value === null || value === undefined || value === "") return "";
  return `<div class="metric" title="${esc(label)}${sub ? ` — ${esc(sub)}` : ""}">
    <span class="metric-label">${esc(label)}</span>
    <span class="metric-value num">${esc(value)}</span>
    ${sub ? `<span class="metric-sub">${esc(sub)}</span>` : ""}
  </div>`;
}

function scoreGauge(scoreValue, labelText) {
  if (scoreValue === null) return `<div class="gauge-fallback"><span class="score-num num">–</span></div>`;
  const pct = Math.max(0, Math.min(100, scoreValue));
  const r = 42;
  const c = Math.PI * r; // half circumference
  const offset = c * (1 - pct / 100);
  const color = pct >= 70 ? "var(--ts-gauge-high, #c62828)"
    : pct >= 50 ? "var(--ts-gauge-mid, #ef6c00)"
    : pct >= 30 ? "var(--ts-gauge-low, #f9a825)"
    : "var(--ts-gauge-ok, #43a047)";
  const arc = `M 8 56 A ${r} ${r} 0 0 1 92 56`;
  return `<div class="gauge-wrap">
    <svg class="gauge" viewBox="0 0 100 62" role="img" aria-label="Score ${Math.round(pct)} Prozent"
      title="Heuristischer Belegungs-Score: 0 = wahrscheinlich frei, 100 = wahrscheinlich belegt. Keine kalibrierte Wahrscheinlichkeit.">
      <path class="gauge-track" d="${arc}"/>
      <path class="gauge-fill" d="${arc}"
        stroke="${color}" stroke-dasharray="${c.toFixed(1)}" stroke-dashoffset="${offset.toFixed(1)}"/>
      <text class="gauge-num num" x="50" y="46">${Math.round(pct)}</text>
      <text class="gauge-pct" x="50" y="57">%</text>
    </svg>
    <div class="gauge-label">${esc(labelText)}</div>
  </div>`;
}

// ---------------------------------------------------------------------------
// Room card
// ---------------------------------------------------------------------------

function evidenceChips(room) {
  const st = room.stateSensor?.attributes || {};
  const flags = (st.evidence || []).filter((e) => typeof e === "string" && EVIDENCE_MAP[e]);
  if (!flags.length) return "";
  return `<div class="chips">${flags.map((f) =>
    `<span class="chip warn-chip" title="${esc(f)}">${esc(EVIDENCE_MAP[f])}</span>`).join("")}</div>`;
}

function decisionExplanation(room) {
  const st = room.stateSensor?.attributes || {};
  const cal = room.calibration?.attributes || {};
  const evalData = st.eval || {};
  if (!evalData.value && !cal.baseline_samples) return "";

  const parts = [];
  if (evalData.value !== undefined) parts.push(`Messwert: ${fmtNum(evalData.value, 3)}`);
  if (evalData.baseline_median !== undefined) {
    parts.push(`Baseline-Median: ${fmtNum(evalData.baseline_median, 3)}`);
    if (evalData.baseline_spread !== undefined) {
      parts.push(`Baseline-Streuung: ±${fmtNum(evalData.baseline_spread, 3)}`);
    }
  }
  if (evalData.decision_boundary !== undefined) {
    parts.push(`Entscheidungsgrenze: ${fmtNum(evalData.decision_boundary, 3)}`);
  }
  if (evalData.occupied_reference_status) {
    const statusMap = { usable: "verwendbar", weak: "schwach", inverted: "invertiert", missing: "fehlend" };
    parts.push(`Referenz-Status: ${statusMap[evalData.occupied_reference_status] || evalData.occupied_reference_status}`);
  }
  if (evalData.reference_separation !== undefined && evalData.reference_separation !== null) {
    parts.push(`Referenz-Trennung: ${fmtNum(evalData.reference_separation)}σ`);
  }
  if (evalData.score_logit !== undefined) {
    parts.push(`Score-Logit: ${fmtNum(evalData.score_logit)}`);
  }
  if (evalData.candidate_label) {
    parts.push(`Kandidaten-Label: ${LABEL_SHORT[evalData.candidate_label] || evalData.candidate_label}`);
  }
  if (evalData.baseline_links !== undefined || evalData.evidence_links !== undefined) {
    parts.push(`Links: ${evalData.evidence_links || 0}/${evalData.baseline_links || 0}`);
  }
  return parts.join(" · ");
}

// Shared per-room derivations used by both the overview card and the
// full-room detail view.
function roomBasics(room, roomId) {
  const label = roomId === "unassigned" ? "Nicht zugeordnete Links" : roomLabel(room, roomId);
  const status = roomStatus(room);
  const st = room.stateSensor?.attributes || {};
  const cal = room.calibration?.attributes || {};
  const scoreValue = roomScoreValue(room);
  const presence = roomPresenceLabel(room);
  const labelText = LABELS[st.label] || LABELS[presence] || LABELS.unknown;
  const confidence = confidenceLabel(st.confidence ?? room.scoreSensor?.attributes?.confidence);
  const linkCount = st.link_count ?? room.scoreSensor?.attributes?.link_count ?? 0;
  const staleLinks = st.stale_links ?? 0;
  const ev = st.eval || {};
  const reliability = reliabilityScore(room);
  const explanation = decisionExplanation(room);
  const guide = roomId === "unassigned"
    ? "Links, die nenhum Raum zugeordnet werden konnten. Sie werden bewusst nicht kalibriert und nicht als Raum-Belegung gewertet."
    : statusGuide(room, status);

  const calState = room.calibration?.state;
  const updated = timeAgo(room.stateSensor?.last_updated || room.calibration?.last_updated);
  const subBits = [];
  if (calState && !["unavailable", "unknown"].includes(calState)) subBits.push(esc(calState));
  if (updated) subBits.push(`Aktualisiert ${updated}`);

  const lastResult = CAPTURE_RESULT[cal.last_capture_result];
  const captureNote = lastResult
    ? `<div class="notice">${esc(lastResult)}</div>` : "";

  const buttons = (room.buttons || []).slice().sort((a, b) =>
    ["empty", "occupied", "abort", "weights", "reset"].indexOf(a.attributes.calibration)
    - ["empty", "occupied", "abort", "weights", "reset"].indexOf(b.attributes.calibration));

  const metaBits = [
    confidence ? `Konfidenz: ${esc(confidence)}` : "",
    st.last_reason ? `Grund: ${esc(st.last_reason)}` : "",
  ].filter(Boolean).join(" · ");

  return {
    label, status, st, cal, scoreValue, presence, labelText, confidence,
    linkCount, staleLinks, ev, reliability, explanation, guide,
    subBits, captureNote, buttons, metaBits,
  };
}

function roomHeaderHtml(b) {
  return `<header class="room-head">
    <div class="room-title">
      <span class="presence-dot pres-${esc(b.presence)}" style="background:${LABEL_VARS[b.presence] || LABEL_VARS.unknown}"
        title="${esc(PRESENCE_INFO[b.presence] || PRESENCE_INFO.unknown)}"></span>
      <div>
        <h2>${esc(b.label)}</h2>
        ${b.subBits.length ? `<div class="room-sub">${b.subBits.join(" · ")}</div>` : ""}
      </div>
    </div>
    <div class="badges">
      ${presenceBadge(b.presence)}
      ${statusBadge(b.status)}
      ${reliabilityBadge(b.reliability)}
    </div>
  </header>`;
}

const ACTION_INFO = {
  empty: "Startet eine Aufzeichnung mit leerem Raum (~10 Min.). Der Leer-Referenzzustand wird als Baseline gespeichert — der Raum muss währenddessen leer bleiben.",
  occupied: "Optionale Aufzeichnung mit anwesender, sich bewegender Person. Ermöglicht die Trennung leer/belegt und ist Voraussetzung für Link-Gewicht-Vorschläge.",
  abort: "Bricht die laufende Aufzeichnung sofort ab. Eine bereits vorhandene Kalibrierung bleibt erhalten.",
  weights: "Übernimmt den Link-Gewicht-Vorschlag aus den paarigen Leer-/Belegt-Aufzeichnungen: Links, die den Raumzustand tatsächlich unterscheiden, behalten Gewicht; tote oder gleichermaßen rauschende Links werden gedämpft. ACHTUNG: Setzt das Modell zurück (link_weights_updated_recalibrate) — beide Aufzeichnungen müssen danach wiederholt werden.",
  reset: "Setzt alle gelernten Kalibrierungen und Referenzen des Raums zurück. Muss mit „Ja“ bestätigt werden.",
};

// Pending service calls get a visible busy state: the button is disabled
// and its tooltip shows how long the request has been in flight. The state
// is part of the rendered HTML so the 5 s refresh keeps it in sync.
function pendingAttrs(pending, key) {
  const p = pending instanceof Map ? pending.get(key) : null;
  if (!p) return { cls: "", disabled: false, title: "" };
  const secs = Math.max(0, Math.round((Date.now() - p.since) / 1000));
  return { cls: " pending", disabled: true,
           title: `Anfrage läuft seit ${secs} s` };
}

function roomButtonsHtml(buttons, status, pending) {
  return buttons.map((b) => {
    const kind = b.attributes.calibration;
    const battrs = b.attributes || {};
    const pend = pendingAttrs(pending, `press:${b.entity_id}`);
    const disabled = pend.disabled || b.state === "unavailable"
      || (kind === "abort" && status.key !== "capturing")
      || (kind === "weights" && !battrs.link_weights_pending);
    const text = ACTION_TEXT[kind] || kind;
    const baseTitle = ACTION_INFO[kind] || "";
    const info = kind === "weights" && !battrs.link_weights_pending
      ? "Erst beide Kalibrierungen (leer + belegt) abschließen — erst dann liegt ein Gewichtungs-Vorschlag vor."
      : kind === "abort" && status.key !== "capturing"
        ? "Nur während einer laufenden Aufzeichnung aktiv."
        : baseTitle;
    const title = pend.title ? `${info} — ${pend.title}` : info;
    const icon = { empty: "◌", occupied: "●", abort: "■", weights: "⚖", reset: "↺" }[kind] || "";
    return `<button class="action ${kind}${pend.cls}" data-action="press" data-entity="${esc(b.entity_id)}"
      ${disabled ? "disabled" : ""} title="${esc(title)}"><span class="action-icon">${icon}</span>${esc(text)}</button>`;
  }).join("");
}

const TEACH_INFO = {
  empty: "Sofort-Kalibrierung: die letzten ~15 Minuten werden als Leer-Referenz übernommen. Der Raum muss in diesem Zeitraum wirklich leer gewesen sein.",
  occupied: "Sofort-Kalibrierung: die letzten ~15 Minuten werden als Belegt-Referenz übernommen. Jemand muss sich in diesem Zeitraum im Raum bewegt haben.",
};

function teachButtonsHtml(roomId, status, pending) {
  const capturing = status.key === "capturing";
  const mk = (kind, label, icon) => {
    const pend = pendingAttrs(pending, `teach:${roomId}:${kind}`);
    const info = capturing
      ? "Während einer laufenden Aufzeichnung nicht verfügbar."
      : TEACH_INFO[kind];
    const title = pend.title ? `${info} — ${pend.title}` : info;
    return `<button class="action teach-${kind}${pend.cls}" data-action="teach"
      data-room="${esc(roomId)}" data-label="${kind}"
      ${capturing || pend.disabled ? "disabled" : ""} title="${esc(title)}"><span class="action-icon">${icon}</span>${esc(label)}</button>`;
  };
  return mk("occupied", TEACH_TEXT.occupied, "●") + mk("empty", TEACH_TEXT.empty, "◌");
}

function roomMetricsHtml(room, act) {
  const st = room.stateSensor?.attributes || {};
  const cal = room.calibration?.attributes || {};
  const scoreAttrs = room.scoreSensor?.attributes || {};
  const ev = st.eval || {};
  const linkCount = st.link_count ?? scoreAttrs.link_count ?? 0;
  const staleLinks = st.stale_links ?? 0;
  const totalLinks = st.links ?? scoreAttrs.links ?? null;
  const refStatusMap = { usable: "verwendbar", weak: "schwach", inverted: "invertiert", missing: "fehlend" };
  return [
    metricTile("Messwert", isNum(ev.value) ? fmtNum(ev.value, 3) : null,
      isNum(ev.score_logit) ? `Logit ${fmtNum(ev.score_logit)}` : ""),
    metricTile("Roh-Messwert", isNum(ev.raw_value) ? fmtNum(ev.raw_value, 3) : null,
      isNum(ev.value) && isNum(ev.raw_value) && Math.abs(ev.raw_value - ev.value) > 0.0005
        ? "vor Glättung" : ""),
    metricTile("Baseline-Median", isNum(ev.baseline_median) ? fmtNum(ev.baseline_median, 3) : null,
      isNum(ev.baseline_spread) ? `±${fmtNum(ev.baseline_spread, 3)}` : ""),
    metricTile("Baseline-Rang", isNum(ev.baseline_percentile)
      ? `${fmtNum(ev.baseline_percentile, 0)} %` : null,
      "Messwert innerhalb der Baseline-Verteilung"),
    metricTile("Belegt-Rang", isNum(ev.occupied_percentile)
      ? `${fmtNum(ev.occupied_percentile, 0)} %` : null,
      "Messwert innerhalb der Belegt-Referenz"),
    metricTile("Entscheidungsgrenze", isNum(ev.decision_boundary) ? fmtNum(ev.decision_boundary, 3) : null),
    metricTile("Links", linkCount ? `${linkCount}` : null,
      [staleLinks ? `${staleLinks} veraltet` : "",
       isNum(ev.evidence_links) && isNum(ev.baseline_links) && ev.baseline_links
         ? `Abdeckung ${ev.evidence_links}/${ev.baseline_links}` : ""].filter(Boolean).join(" · ")),
    metricTile("Links gesamt", isNum(totalLinks) && totalLinks ? `${totalLinks}` : null,
      "gemessene Thread-Links"),
    metricTile("Δt median", isNum(st.median_seconds_since_change)
      ? fmtSeconds(st.median_seconds_since_change) : null, "Änderungsintervall"),
    metricTile("Trennung", isNum(ev.reference_separation) ? `${fmtNum(ev.reference_separation)}σ` : null,
      ev.occupied_reference_status ? `Referenz: ${refStatusMap[ev.occupied_reference_status] || ev.occupied_reference_status}` : ""),
    metricTile("Baseline", isNum(cal.baseline_samples) || isNum(st.baseline_samples)
      ? `${cal.baseline_samples ?? st.baseline_samples}${isNum(cal.min_baseline ?? st.min_baseline) ? `/${cal.min_baseline ?? st.min_baseline}` : ""}` : null, "leere Samples"),
    metricTile("Belegt-Ref.", isNum(cal.occupied_samples) || isNum(st.occupied_samples)
      ? `${cal.occupied_samples ?? st.occupied_samples}` : null, "belegte Samples"),
    act && act.scoreAvg !== null
      ? metricTile("Score Ø", `${Math.round(act.scoreAvg)}`,
          `min ${Math.round(act.scoreMin)} · max ${Math.round(act.scoreMax)} · ~30 Min.`)
      : "",
  ].join("");
}

function scoreBlockHtml(b) {
  return `<div class="score-block">
    ${scoreGauge(b.scoreValue, b.labelText)}
    <div class="score-side">
      <div class="score-big num pres-${esc(b.presence)}">${b.scoreValue !== null ? `${Math.round(b.scoreValue)}%` : "–"}</div>
      <div class="score-sub">${esc(b.labelText)}</div>
      <div class="score-conf">${esc(b.confidence)}</div>
    </div>
  </div>`;
}

function roomCard(hass, room, roomId, pts, qualityThreshold, pending) {
  const b = roomBasics(room, roomId);
  const qThreshold = Number(qualityThreshold);
  const threshold = Number.isFinite(qThreshold) ? qThreshold * 100 : null;
  const buttonHtml = roomButtonsHtml(b.buttons, b.status, pending);
  const act = roomActivity(pts);
  const metrics = roomMetricsHtml(room, act);

  return `<section class="card room room-${esc(b.status.key)} pres-${esc(b.presence)}">
    ${roomHeaderHtml(b)}

    <div class="room-main">
      ${scoreBlockHtml(b)}
      <div class="viz-stack">
        ${captureProgress(room)}
        ${decisionMeter(room)}
        <div class="chart-wrap">
          <div class="chart-title-row">
            <span class="chart-title" title="Heuristischer Score der letzten ~30 Minuten — Segmentfarbe = Belegungsstatus, gestrichelt = Schwellwert">Score-Verlauf</span>
            <button class="enlarge-btn" data-action="enlarge" data-modal="score" data-room="${esc(roomId)}"
              title="Score-Verlauf vergrößert öffnen (Esc schließt)">⤢</button>
          </div>
          ${scoreChart(pts, threshold)}
        </div>
        ${occupancyTimeline(pts)}
      </div>
    </div>

    ${activityHtml(act)}
    ${metrics ? `<div class="metrics">${metrics}</div>` : ""}

    <div class="reliability-row">
      <span class="reliability-label">Zuverlässigkeit</span>
      ${reliabilityBar(b.reliability)}
    </div>

    <p class="guide">${esc(b.guide)}</p>
    ${b.captureNote}
    ${evidenceChips(room)}
    ${b.metaBits ? `<p class="meta">${b.metaBits}</p>` : ""}

    <details class="details" data-detail="${esc(roomId)}:tech">
      <summary>Details & Links</summary>
      <div class="details-body">
        ${b.explanation ? `<p class="mono-line">${esc(b.explanation)}</p>` : ""}
        ${topLinksViz(room)}
        ${reliabilityDetails(b.reliability, `${roomId}:reliability`)}
      </div>
    </details>

    <div class="actions">
      <button class="action ghost open" data-action="open-room" data-room="${esc(roomId)}"
        title="Vollständige Raumansicht öffnen: großes Diagramm, Netzwerk-Graph, Kalibrierungsdetails"><span class="action-icon">›</span>Raum-Details</button>
      ${teachButtonsHtml(roomId, b.status, pending)}
      ${buttonHtml}
    </div>
  </section>`;
}

// ---------------------------------------------------------------------------
// Full-room detail view
// ---------------------------------------------------------------------------

const CAL_LIGHT = {
  maturing: ["Selbst-Kalibrierung: reift", "warn"],
  ready: ["Selbst-Kalibrierung: bereit", "ok"],
  quiet_indistinguishable: ["Selbst-Kalibrierung: leise Anwesenheit nicht trennbar", "warn"],
};

function calibrationCard(room) {
  const st = room.stateSensor?.attributes || {};
  const cal = room.calibration?.attributes || {};
  const src = { ...st, ...cal };
  const baseline = src.baseline_samples;
  const minBaseline = src.min_baseline;
  const occupied = src.occupied_samples;
  const hasOccupiedRef = src.occupied_reference;
  const light = CAL_LIGHT[src.calibration_light];

  const bar = (label, value, max, suffix = "") => {
    if (!isNum(value) || !isNum(max) || max <= 0) return "";
    const pct = Math.min(100, (value / max) * 100);
    return `<div class="progress-row"><span>${esc(label)}</span>
      <span class="progress"><i style="width:${pct.toFixed(1)}%"></i></span>
      <span class="num">${value}/${max}${esc(suffix)}</span></div>`;
  };

  const rows = [
    bar("Leer-Referenz", baseline, minBaseline, " Samples"),
    bar("Belegt-Referenz", hasOccupiedRef ? occupied : null, minBaseline, " Samples"),
  ].join("");
  if (!rows && !light && !src.model_state && !src.capture_status) return "";

  const remaining = isNum(src.capture_remaining) && src.capture_remaining > 0
    ? `<span class="chip warn-chip" title="Verbleibende Samples bis die laufende Aufzeichnung Enough Material hat">noch ${src.capture_remaining} Samples</span>` : "";

  return `<section class="card">
    <h2>Kalibrierung</h2>
    <div class="cal-head">
      ${src.model_state ? `<span class="badge ${modelTone(src.model_state)}">${esc(src.model_state)}</span>` : ""}
      ${src.capture_status ? `<span class="badge" title="${esc(src.capture_instruction || "")}">${esc(src.capture_status)}</span>` : ""}
      ${light ? `<span class="badge ${light[1]}">${esc(light[0])}</span>` : ""}
      ${src.capture_kind ? `<span class="chip">${esc(KIND_TEXT[src.capture_kind] || src.capture_kind)}</span>` : ""}
      ${src.away_learning ? `<span class="chip warn-chip">Away-Lernen aktiv</span>` : ""}
      ${remaining}
    </div>
    ${src.capture_instruction && src.model_state === "capturing"
      ? `<p class="guide">${esc(src.capture_instruction)}</p>` : ""}
    ${rows}
    ${src.next_step ? `<p class="meta">Nächster Schritt: ${esc(src.next_step)}</p>` : ""}
    ${src.calibration_reason ? `<p class="meta mono-line-inline">${esc(src.calibration_reason)}</p>` : ""}
  </section>`;
}

function modelTone(modelState) {
  return { ready: "ok", capturing: "warn live", stale: "error" }[modelState] || "";
}

function roomDetail(room, roomId, pts, qualityThreshold, pending) {
  const b = roomBasics(room, roomId);
  const qThreshold = Number(qualityThreshold);
  const threshold = Number.isFinite(qThreshold) ? qThreshold * 100 : null;
  const buttonHtml = roomButtonsHtml(b.buttons, b.status, pending);
  const act = roomActivity(pts);
  const metrics = roomMetricsHtml(room, act);
  const linksAll = topLinksViz(room, 12);

  return `
    <div class="detail-bar">
      <button class="action ghost" data-action="close-room"><span class="action-icon">‹</span>Zur Übersicht</button>
      <span class="detail-room-id mono">${esc(roomId)}</span>
    </div>

    <section class="card room-hero room-${esc(b.status.key)} pres-${esc(b.presence)}">
      ${roomHeaderHtml(b)}
      <div class="detail-hero-grid">
        <div class="detail-score">
          ${scoreBlockHtml(b)}
        </div>
        <div class="detail-side">
          ${captureProgress(room)}
          ${activityHtml(act)}
          <p class="guide">${esc(b.guide)}</p>
          ${b.captureNote}
          ${evidenceChips(room)}
          ${b.metaBits ? `<p class="meta">${b.metaBits}</p>` : ""}
        </div>
      </div>
      ${b.explanation ? `<details class="details" data-detail="${esc(roomId)}:explanation"><summary>Entscheidungs-Erklärung</summary><p class="mono-line">${esc(b.explanation)}</p></details>` : ""}
      <div class="actions">${teachButtonsHtml(roomId, b.status, pending)}${buttonHtml}</div>
    </section>

    <div class="detail-grid">
      <section class="card span-all">
        <div class="chart-title-row">
          <h2 title="Heuristischer Score der letzten ~30 Minuten — Segmentfarbe = Belegungsstatus, Zeitachse unten">Score-Verlauf</h2>
          <button class="enlarge-btn" data-action="enlarge" data-modal="score" data-room="${esc(roomId)}"
            title="Score-Verlauf vergrößert öffnen (Esc schließt)">⤢</button>
        </div>
        ${scoreChart(pts, threshold, { w: 1100, h: 300, timeAxis: true })}
        ${occupancyTimeline(pts)}
      </section>

      <section class="card">
        <div class="chart-title-row">
          <h2>Entscheidungsraum</h2>
          <button class="enlarge-btn" data-action="enlarge" data-modal="decision" data-room="${esc(roomId)}"
            title="Entscheidungsraum vergrößert öffnen (Esc schließt)">⤢</button>
        </div>
        ${decisionMeter(room, { w: 640, h: 120 })}
        ${metrics ? `<div class="metrics detail-metrics">${metrics}</div>` : ""}
      </section>

      <section class="card">
        <h2>Netzwerk</h2>
        ${networkGraph(room, b.label)}
        ${linksAll}
      </section>

      ${calibrationCard(room)}

      <section class="card">
        <h2>Zuverlässigkeit</h2>
        <div class="reliability-row">
          <span class="reliability-label">Score</span>
          ${reliabilityBar(b.reliability)}
        </div>
        ${reliabilityDetails(b.reliability, `${roomId}:reliability`)}
      </section>
    </div>`;
}

// ---------------------------------------------------------------------------
// Overview cards
// ---------------------------------------------------------------------------

function infoCard() {
  return `<section class="card info">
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

function qualityCard(quality, qualityPts) {
  if (!quality) return "";
  const pct = quality.state !== "unknown" && quality.state !== "unavailable"
    ? `${Number(quality.state).toFixed(0)} %` : quality.state;
  const attrs = quality.attributes || {};
  const spark = qualitySparkline(qualityPts);
  const optBits = [
    isNum(Number(attrs.scan_interval)) ? `Intervall ${attrs.scan_interval} s` : "",
    attrs.occupied_threshold !== undefined && attrs.occupied_threshold !== null && attrs.occupied_threshold !== ""
      ? `Schwelle ${attrs.auto_threshold ? "auto" : Number(attrs.occupied_threshold).toFixed(2)}` : "",
    attrs.record_raw ? "Rohdatenaufzeichnung an" : "",
  ].filter(Boolean).join(" · ");
  return `<section class="card">
    <h2>Datengrundlage</h2>
    <div class="quality-head">
      <span class="quality-value num" title="Anteil verwertbarer Thread-Diagnose-Messungen (0–100 %)">${esc(pct)}</span>
      <div class="quality-meta">
        <span>Quelle: <strong>${esc(attrs.source || "–")}</strong></span>
        ${attrs.status ? `<span>Status: ${esc(attrs.status)}${attrs.diagnostic ? ` — ${esc(attrs.diagnostic)}` : ""}</span>` : ""}
      </div>
    </div>
    ${spark}
    ${optBits ? `<p class="meta">${esc(optBits)}</p>` : ""}
    ${attrs.simulated ? `<p class="warn-text">Simulierte Daten sind aktiv — keine echten Messungen.</p>` : ""}
  </section>`;
}

function qualitySparkline(pts) {
  const vals = pts.map((p) => p.v).filter(isNum);
  if (vals.length < 2) return "";
  const W = 300, H = 36, P = 3;
  const lo = Math.min(...vals), hi = Math.max(...vals);
  const span = hi - lo || 1;
  const d = vals.map((v, i) =>
    `${i === 0 ? "M" : "L"}${(P + (i / (vals.length - 1)) * (W - 2 * P)).toFixed(1)},${(H - P - ((v - lo) / span) * (H - 2 * P)).toFixed(1)}`
  ).join(" ");
  return `<svg class="spark" viewBox="0 0 ${W} ${H}" aria-label="Datenqualität im Zeitverlauf">
    <path d="${d}" fill="none" stroke="var(--ts-accent, #03a9f4)" stroke-width="1.5" vector-effect="non-scaling-stroke"/>
  </svg>`;
}

function awayCard(hass, away, pending) {
  if (!away) return "";
  const on = away.state === "on";
  const attrs = away.attributes || {};
  const rooms = attrs.rooms_learning || 0;
  const pend = pendingAttrs(pending, "away");
  const switchInfo = "Deklarierter Leer-Modus: Solange aktiv, lernen alle Räume ihren Leer-Zustand aus frischen Daten weiter. Nur bei wirklich leerem Zuhause einschalten.";
  const btnInfo = `Away-Modus ${on ? "ausschalten" : "einschalten"} — deklariert alle Bereiche als leer, damit die Baselines weiterlernern`;
  const withPend = (info) => (pend.title ? `${info} — ${pend.title}` : info);
  return `<section class="card away">
    <div class="away-head">
      <h2>Away-Modus</h2>
      <label class="switch${pend.cls}" title="${esc(withPend(switchInfo))}">
        <input type="checkbox" data-action="away-toggle" ${on ? "checked" : ""}
          ${pend.disabled ? "disabled" : ""}
          aria-label="Away-Modus umschalten">
        <span class="slider"></span>
      </label>
    </div>
    <p>Schaltet das System in den deklarierten Leer-Modus: Alle Räume lernen ihren Leer-Zustand weiter, solange der Modus an ist.</p>
    <p class="guide">Nur einschalten, wenn wirklich <strong>kein</strong> überwachter Bereich belegt ist (z. B. alle Personen außer Haus). Beim Ausschalten normal weiterlaufen lassen.</p>
    ${rooms ? `<p class="meta">Räume im Leer-Lernmodus: ${rooms}</p>` : ""}
    <button class="action ghost${pend.cls}" data-action="away"
      ${pend.disabled ? "disabled" : ""}
      title="${esc(withPend(btnInfo))}">${on ? "Away-Modus ausschalten" : "Away-Modus einschalten"}</button>
  </section>`;
}

function settingsCard(quality, draft, status, saving, exporting) {
  const attrs = quality?.attributes || {};
  const val = (key, fallback = "") =>
    (draft[key] !== undefined ? draft[key] : (attrs[key] ?? fallback));
  const threshold = val("occupied_threshold", "0.55");
  const autoThreshold = Boolean(val("auto_threshold", true));
  const interval = val("scan_interval", "5");
  const autoBaseline = Boolean(val("auto_baseline", false));
  const adaptiveBaseline = Boolean(val("adaptive_baseline", false));
  const recordRaw = Boolean(val("record_raw", false));
  const awayEntity = val("away_entity", "");
  const feedUrl = val("diagnostics_url", "");
  const feedTokenSet = Boolean(attrs.feed_token_set);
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

    <div class="settings-grid">
      <div class="settings-section">
        <h3>Erkennung</h3>
        <div class="fields">
          <label class="field"><span>Belegungs-Schwelle (0,3–0,9)</span>
            <input type="number" min="0.3" max="0.9" step="0.05" inputmode="decimal"
              data-setting="occupied_threshold" value="${esc(threshold)}"></label>
          <label class="field"><span>Abfrageintervall (Sekunden, 2–3600)</span>
            <input type="number" min="2" max="3600" step="1" inputmode="numeric"
              data-setting="scan_interval" value="${esc(interval)}"></label>
          <label class="field check"><input type="checkbox" data-setting="auto_threshold" ${autoThreshold ? "checked" : ""}>
            <span>Automatischer Threshold <span class="meta-inline">(Grenze aus Leer-/Belegt-Referenz ableiten)</span></span></label>
        </div>
      </div>

      <div class="settings-section">
        <h3>Baseline-Lernen</h3>
        <div class="fields">
          <label class="field check"><input type="checkbox" data-setting="auto_baseline" ${autoBaseline ? "checked" : ""}>
            <span>Auto-Baseline: Leer kalibrieren, wenn learning</span></label>
          <label class="field check"><input type="checkbox" data-setting="adaptive_baseline" ${adaptiveBaseline ? "checked" : ""}>
            <span>Adaptive Baseline: Leer-Referenz driftet langsam mit (nur In-Band-Samples)</span></label>
          <label class="field check"><input type="checkbox" data-setting="record_raw" ${recordRaw ? "checked" : ""}>
            <span>Rohdatenaufzeichnung <span class="meta-inline">(Debug: threadsense.export_raw_samples)</span></span></label>
          <div class="field"><span>Rohdaten-Export</span>
            <button class="action" data-action="export-raw" ${exporting ? "disabled" : ""}
              title="Schreibt den Rohdatenpuffer als JSONL und lädt die Datei herunter">${exporting ? "Export läuft …" : "Rohdaten herunterladen"}</button>
            <p class="meta">Enthält die gepufferten Link-Messungen (max. 100.000 Datensätze, nur im Arbeitsspeicher). Die JSONL bleibt auf dem HA-Host unter www/exports/ — nach der Auswertung löschen.</p></div>
        </div>
      </div>

      <div class="settings-section">
        <h3>Kontext</h3>
        <div class="fields">
          <label class="field"><span>Away-Entity <span class="meta-inline">(optional, z. B. person.x oder switch.y)</span></span>
            <input type="text" data-setting="away_entity" value="${esc(awayEntity)}"
              placeholder="person.max"></label>
          ${isFeed ? `<label class="field"><span>Diagnostics-Feed-URL <span class="meta-inline">(hinterlegt — nicht angezeigt; eingeben zum Ändern)</span></span>
            <input type="text" data-setting="diagnostics_url" value="${esc(feedUrl)}"
              placeholder="http://…/feed.json"></label>
          <label class="field"><span>Feed-Zugriffstoken <span class="meta-inline">(optional${feedTokenSet ? ", hinterlegt" : ""})</span></span>
            <input type="password" data-setting="feed_token" autocomplete="off"
              placeholder="${feedTokenSet ? "hinterlegt — leer lassen zum Behalten" : "optional"}"></label>` : ""}
        </div>
      </div>

      <div class="settings-section">
        <h3>Raum-Zuordnung</h3>
        <div class="fields">
          <label class="field"><span>Link→Raum-Zuordnung <span class="meta-inline">(eine Zeile: <span class="mono">link_id = raum</span>)</span></span>
            <textarea rows="4" data-setting="link_rooms">${esc(linkRooms)}</textarea></label>
          <div class="field"><span>Räume (schreibgeschützt)</span>
            <p class="meta mono">${esc(areasText)}</p>
            <p class="meta">Die Auswahl der überwachten Bereiche bleibt in den HA-Integrationsoptionen.</p></div>
        </div>
      </div>
    </div>

    <div class="actions"><button class="action primary" data-action="save-settings" ${saving ? "disabled" : ""}
      title="Schreibt die Optionen in den Konfigurationseintrag und lädt die Integration neu — Entitäten sind kurz nicht verfügbar">${saving ? "Speichern …" : "Speichern"}</button></div>
    ${statusHtml}
  </section>`;
}

// Action feedback toasts. They live in element state (not the DOM) so the
// periodic re-render cannot wipe them; expired entries are filtered out on
// each render and the 5 s timer removes them without extra scheduling.
function toastsHtml(toasts) {
  if (!toasts.length) return "";
  const items = toasts.map((t) => `
    <div class="toast ${esc(t.kind)}" role="status">
      <span class="toast-icon" aria-hidden="true">${TOAST_ICON[t.kind] || TOAST_ICON.info}</span>
      <div class="toast-body">
        <strong>${esc(t.title)}</strong>
        ${t.text ? `<span>${esc(t.text)}</span>` : ""}
      </div>
      <button class="toast-close" data-action="toast-close" data-toast="${t.id}"
        title="Hinweis schließen" aria-label="Hinweis schließen">✕</button>
    </div>`).join("");
  return `<div class="toasts" aria-live="polite">${items}</div>`;
}

// Stable CSS selector for the focused element, so a re-render can hand
// keyboard focus back to the same control (buttons, teach actions, the
// away switch, settings inputs, open <summary> elements).
function uiFocusSelector(el) {
  if (!el || !el.dataset) return null;
  const escSel = (v) => (window.CSS && CSS.escape ? CSS.escape(String(v)) : String(v));
  if (el.dataset.setting !== undefined) {
    return `[data-setting="${escSel(el.dataset.setting)}"]`;
  }
  if (el.tagName === "SUMMARY") {
    const d = el.closest("details[data-detail]");
    if (d) return `details[data-detail="${escSel(d.dataset.detail)}"] > summary`;
  }
  const attrs = [];
  for (const name of ["action", "room", "entity", "label", "modal", "toast"]) {
    const v = el.dataset[name];
    if (v !== undefined) attrs.push(`[data-${name}="${escSel(v)}"]`);
  }
  if (!attrs.length) return null;
  return `${el.tagName.toLowerCase()}${attrs.join("")}`;
}

// ---------------------------------------------------------------------------
// Panel element
// ---------------------------------------------------------------------------

class ThreadsensePanel extends HTMLElement {
  constructor() {
    super();
    this.attachShadow({ mode: "open" });
    this._hass = null;
    this._timer = null;
    this._settingsDraft = {};
    this._settingsStatus = null;
    this._savingSettings = false;
    this._buffers = new Map();   // roomId -> { seeded, pts: [{t,v,l}] }
    this._qualityPts = [];      // global data-quality samples [{t,v}]
    this._viewRoom = null;      // roomId of the open detail view, or null
    this._modal = null;         // { kind: "score"|"decision", room: roomId }
    this._toasts = [];          // action feedback [{id,kind,title,text,ts,ttl}]
    this._toastSeq = 0;
    this._pending = new Map();  // actionKey -> { label, since } in-flight service calls
    this._renderTimer = null;   // debounce for hass-driven renders
    this._lastHtml = null;      // last rendered shadow DOM; identical HTML is not re-applied
    // Esc closes the modal first, then leaves the room detail view. Bound on
    // document so it also works when focus sits outside the shadow root.
    this._onKeydown = (ev) => {
      if (ev.key !== "Escape") return;
      if (this._modal) { this._modal = null; this._render(); }
      else if (this._viewRoom) { this._viewRoom = null; this._render(); }
    };
  }

  set hass(hass) {
    this._hass = hass;
    // Coalesce bursts of state updates into a single render; the 5 s
    // interval still refreshes progress timers and expiring toasts.
    if (this._renderTimer) return;
    this._renderTimer = setTimeout(() => {
      this._renderTimer = null;
      this._render();
    }, 400);
  }

  connectedCallback() {
    // Progress timers and score changes need periodic refresh even when the
    // frontend does not reassign `hass`. Input values live in _settingsDraft
    // so the 5 s re-render does not wipe what the user is typing.
    this._timer = setInterval(() => this._render(), 5000);
    document.addEventListener("keydown", this._onKeydown);
    if (this._listenersAttached) return;
    this._listenersAttached = true;
    this.shadowRoot.addEventListener("click", (ev) => this._onClick(ev));
    this.shadowRoot.addEventListener("change", (ev) => this._onChange(ev));
    this.shadowRoot.addEventListener("input", (ev) => this._onInput(ev));
  }

  disconnectedCallback() {
    if (this._timer) clearInterval(this._timer);
    this._timer = null;
    if (this._renderTimer) clearTimeout(this._renderTimer);
    this._renderTimer = null;
    document.removeEventListener("keydown", this._onKeydown);
  }

  // Toast feedback: every user action gets "sent -> confirmed/failed"
  // with timestamps, so it is visible whether Home Assistant actually
  // accepted the request — not just that the click happened.
  _notify(kind, title, text = "", ttl = 9000) {
    this._toastSeq += 1;
    this._toasts.unshift({ id: this._toastSeq, kind, title, text, ts: Date.now(), ttl });
    if (this._toasts.length > 4) this._toasts.splice(4);
    this._render();
  }

  async _press(entityId) {
    const key = `press:${entityId}`;
    if (!this._hass || this._pending.has(key)) return;
    const attrs = this._hass.states[entityId]?.attributes || {};
    const label = ACTION_TEXT[attrs.calibration] || attrs.friendly_name || "Aktion";
    const sent = Date.now();
    this._pending.set(key, { label, since: sent });
    this._notify("info", label, `Anfrage gesendet · ${fmtClock(sent)}`);
    try {
      await this._hass.callService("button", "press", { entity_id: entityId });
      this._notify("ok", `${label} — bestätigt`,
        `Gesendet ${fmtClock(sent)} · bestätigt ${fmtClock(Date.now())}`);
    } catch (err) {
      // eslint-disable-next-line no-console
      console.warn("ThreadSense panel: button press failed", entityId, err);
      this._notify("error", `${label} fehlgeschlagen`, actionErrorText(err));
    } finally {
      this._pending.delete(key);
      this._render();
    }
  }

  async _teach(roomId, label) {
    const key = `teach:${roomId}:${label}`;
    if (!this._hass || this._pending.has(key)) return;
    const { rooms } = entitiesByRoom(this._hass);
    const roomName = roomLabel(rooms.get(roomId) || {}, roomId);
    const text = TEACH_TEXT[label] || label;
    const title = `${text} — ${roomName}`;
    const sent = Date.now();
    this._pending.set(key, { label: title, since: sent });
    this._notify("info", title, `Anfrage gesendet · ${fmtClock(sent)}`);
    try {
      await this._hass.callService("threadsense", "teach_room",
        { room_id: roomId, label });
      this._notify("ok", `${title} — bestätigt`,
        `Gesendet ${fmtClock(sent)} · bestätigt ${fmtClock(Date.now())}`);
    } catch (err) {
      // eslint-disable-next-line no-console
      console.warn("ThreadSense panel: teach failed", roomId, label, err);
      this._notify("error", `${title} fehlgeschlagen`, actionErrorText(err));
    } finally {
      this._pending.delete(key);
      this._render();
    }
  }

  async _toggleAway(entityId, turnOn) {
    const key = "away";
    if (!this._hass || this._pending.has(key)) return;
    const label = turnOn ? "Away-Modus einschalten" : "Away-Modus ausschalten";
    const sent = Date.now();
    this._pending.set(key, { label, since: sent });
    this._notify("info", label, `Anfrage gesendet · ${fmtClock(sent)}`);
    try {
      await this._hass.callService("switch", turnOn ? "turn_on" : "turn_off",
        { entity_id: entityId });
      this._notify("ok", `${label} — bestätigt`,
        `Gesendet ${fmtClock(sent)} · bestätigt ${fmtClock(Date.now())}`);
    } catch (err) {
      // eslint-disable-next-line no-console
      console.warn("ThreadSense panel: away switch failed", entityId, err);
      this._notify("error", `${label} fehlgeschlagen`, actionErrorText(err));
    } finally {
      this._pending.delete(key);
      this._render();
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

  _onChange(ev) {
    // The away switch is a real checkbox now; route it through the same path
    // as the button so both controls stay in sync after the next state update.
    if (ev.target?.dataset?.action === "away-toggle") {
      const { away } = entitiesByRoom(this._hass);
      if (away) this._toggleAway(away.entity_id, ev.target.checked);
    }
  }

  _onClick(ev) {
    const el = ev.target.closest("[data-action]");
    if (!el) return;
    const action = el.dataset.action;
    if (action === "toast-close") {
      this._toasts = this._toasts.filter((t) => t.id !== Number(el.dataset.toast));
      this._render();
      return;
    }
    // The backdrop covers the whole modal; only a click on the backdrop
    // element itself may close — inner clicks bubble up to it as well.
    if (action === "modal-backdrop") {
      if (ev.target === el) { this._modal = null; this._render(); }
      return;
    }
    if (action === "modal-close") {
      this._modal = null;
      this._render();
      return;
    }
    if (action === "enlarge") {
      this._modal = { kind: el.dataset.modal, room: el.dataset.room };
      this._render();
      return;
    }
    if (action === "open-room") {
      this._viewRoom = el.dataset.room;
      this._modal = null;
      this._render();
      return;
    }
    if (action === "close-room") {
      this._viewRoom = null;
      this._render();
      return;
    }
    const { away } = entitiesByRoom(this._hass);
    if (action === "press") {
      const entityId = el.dataset.entity;
      if (entityId?.includes("reset") || el.classList.contains("reset")) {
        if (!window.confirm("Modell wirklich zurücksetzen? Alle Kalibrierungen des Raums gehen verloren.")) return;
      }
      this._press(entityId);
    } else if (action === "away" && away) {
      this._toggleAway(away.entity_id, away.state !== "on");
    } else if (action === "teach") {
      this._teach(el.dataset.room, el.dataset.label);
    } else if (action === "save-settings") {
      this._saveSettings();
    } else if (action === "export-raw") {
      this._exportRaw();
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
      auto_threshold: Boolean(this._settingValue("auto_threshold", true)),
      scan_interval: interval,
      auto_baseline: Boolean(this._settingValue("auto_baseline", false)),
      adaptive_baseline: Boolean(this._settingValue("adaptive_baseline", false)),
      record_raw: Boolean(this._settingValue("record_raw", false)),
      away_entity: String(this._settingValue("away_entity", "")).trim(),
      link_rooms: String(this._settingValue("link_rooms", "")),
    };
    // diagnostics_url is deliberately not an entity attribute anymore (it
    // would disclose the internal endpoint), so the field cannot be
    // prefilled. Only send it when the user actually edited the field —
    // an untouched empty field must not silently clear the stored URL.
    if (this._settingsDraft.diagnostics_url !== undefined) {
      payload.diagnostics_url = String(this._settingValue("diagnostics_url", "")).trim();
    }
    // The token is write-only here: an empty field keeps the stored value so
    // it is never echoed back into the DOM. Clearing works via the HA
    // integration options instead.
    const feedToken = String(this._settingValue("feed_token", "")).trim();
    if (isFeed && feedToken) {
      payload.feed_token = feedToken;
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

  async _exportRaw() {
    if (this._exporting || !this._hass) return;
    this._exporting = true;
    this._render();
    try {
      const res = await this._hass.callWS({
        type: "call_service",
        domain: "threadsense",
        service: "export_raw_samples",
        service_data: {},
        return_response: true,
      });
      const response = res?.response || res || {};
      const files = response.files || [];
      const errors = response.errors || [];
      let downloaded = 0;
      const failedFetches = [];
      for (const file of files) {
        // Each export is written to every available target; try the URLs
        // in order so one broken static route cannot block the download.
        const urls = (Array.isArray(file.urls) && file.urls.length
          ? file.urls : [file.url]).filter(Boolean);
        let blob = null;
        let lastStatus = "keine URL";
        for (const url of urls) {
          try {
            const resp = await fetch(url);
            if (resp.ok) {
              blob = await resp.blob();
              break;
            }
            lastStatus = `HTTP ${resp.status}`;
          } catch (err) {
            lastStatus = err && err.message ? err.message : "Netzwerkfehler";
          }
        }
        if (!blob) {
          failedFetches.push(`${file.entry_id || "entry"}: ${lastStatus}`);
          continue;
        }
        const href = URL.createObjectURL(blob);
        const link = document.createElement("a");
        link.href = href;
        link.download = (urls[0].split("/").pop()) || "threadsense_raw.jsonl";
        document.body.appendChild(link);
        link.click();
        link.remove();
        setTimeout(() => URL.revokeObjectURL(href), 1000);
        downloaded += 1;
      }
      if (downloaded > 0 && failedFetches.length === 0) {
        // Export files sit on HA's unauthenticated static routes; remove
        // them as soon as the panel holds the bytes. Best-effort only:
        // non-admin sessions and older integrations skip it, and the
        // server-side TTL still bounds how long files can linger.
        try {
          await this._hass.callService("threadsense", "purge_raw_exports", {});
        } catch (_purgeErr) { /* purge is best-effort */ }
      }
      const records = files.reduce((n, f) => n + (f.records || 0), 0);
      const warnings = files.flatMap((f) => f.warnings || []);
      const problems = [...errors.map((e) => `${e.entry_id}: ${e.error}`),
                        ...failedFetches, ...warnings];
      if (downloaded > 0 && problems.length === 0) {
        this._setSettingsStatus(true,
          `Export erfolgreich — ${records} Datensätze in ${downloaded} Datei(en) heruntergeladen.` +
          (records === 0 ? " Hinweis: record_raw ist deaktiviert — der Export enthält nur Metadaten." : ""));
      } else if (downloaded > 0) {
        this._setSettingsStatus(true,
          `Export heruntergeladen (${records} Datensätze), aber mit Problemen: ${problems.join("; ")}`);
      } else {
        const detail = problems.length ? ` — ${problems.join("; ")}` : "";
        this._setSettingsStatus(false,
          `Export fehlgeschlagen${detail}. Details stehen in den HA-Logs (ThreadSense).`);
      }
    } catch (err) {
      // eslint-disable-next-line no-console
      console.warn("ThreadSense panel: raw export failed", err);
      const detail = err && err.message ? ` (${err.message})` : "";
      this._setSettingsStatus(false,
        `Export fehlgeschlagen${detail} — Details in der Browser-Konsole.`);
    } finally {
      this._exporting = false;
      this._render();
    }
  }

  // The panel re-renders its whole shadow DOM. Without this, every refresh
  // would collapse open <details> sections, drop keyboard focus and reset
  // scroll positions — which is what made the sidebar view look like it
  // "folded up" on its own. Focus is restored via a stable selector so it
  // works for buttons and switches, not only settings inputs.
  _captureUiState() {
    const open = new Set();
    this.shadowRoot.querySelectorAll("details[data-detail][open]")
      .forEach((d) => open.add(d.dataset.detail));
    const active = this.shadowRoot.activeElement;
    let focus = null;
    if (active) {
      const sel = uiFocusSelector(active);
      if (sel) {
        focus = { sel,
                  start: typeof active.selectionStart === "number" ? active.selectionStart : null,
                  end: typeof active.selectionEnd === "number" ? active.selectionEnd : null };
      }
    }
    const modal = this.shadowRoot.querySelector(".modal");
    return { open, focus, modalScroll: modal ? modal.scrollTop : 0 };
  }

  _restoreUiState(ui) {
    if (!ui) return;
    this.shadowRoot.querySelectorAll("details[data-detail]").forEach((d) => {
      if (ui.open.has(d.dataset.detail)) d.open = true;
    });
    if (ui.focus) {
      const el = this.shadowRoot.querySelector(ui.focus.sel);
      if (el) {
        el.focus({ preventScroll: true });
        if (ui.focus.start !== null && ui.focus.end !== null && el.setSelectionRange) {
          try { el.setSelectionRange(ui.focus.start, ui.focus.end); } catch { /* not selectable */ }
        }
      }
    }
    const modal = this.shadowRoot.querySelector(".modal");
    if (modal && ui.modalScroll) modal.scrollTop = ui.modalScroll;
  }

  _sampleAll(rooms, quality) {
    const now = Date.now();
    for (const [roomId, room] of rooms) {
      let buf = this._buffers.get(roomId);
      if (!buf) {
        buf = { seeded: false, pts: [] };
        this._buffers.set(roomId, buf);
      }
      sampleRoom(buf, room, now);
    }
    for (const roomId of [...this._buffers.keys()]) {
      if (!rooms.has(roomId)) this._buffers.delete(roomId);
    }
    if (quality) {
      const v = quality.state !== "unknown" && quality.state !== "unavailable"
        ? Number(quality.state) : null;
      const last = this._qualityPts[this._qualityPts.length - 1];
      if ((!last || now - last.t >= SAMPLE_MIN_GAP_MS || last.v !== v)
          && (!last || now - last.t >= 500)) {
        this._qualityPts.push({ t: now, v: isNum(v) ? v : null });
        if (this._qualityPts.length > BUFFER_MAX) {
          this._qualityPts.splice(0, this._qualityPts.length - BUFFER_MAX);
        }
      }
    }
  }

  _modalHtml(rooms, qualityThreshold) {
    if (!this._modal) return "";
    const room = rooms.get(this._modal.room);
    if (!room) { this._modal = null; return ""; }
    const pts = this._buffers.get(this._modal.room)?.pts || [];
    const q = Number(qualityThreshold);
    const threshold = Number.isFinite(q) ? q * 100 : null;
    const isScore = this._modal.kind === "score";
    const title = isScore ? "Score-Verlauf" : "Entscheidungsraum";
    const body = isScore
      ? scoreChart(pts, threshold, { w: 1200, h: 340, timeAxis: true })
      : decisionMeter(room, { w: 1000, h: 200 });
    return `<div class="modal-backdrop" data-action="modal-backdrop">
      <div class="modal" role="dialog" aria-modal="true" aria-label="${esc(title)}">
        <div class="modal-head">
          <h3>${esc(title)}</h3>
          <button class="modal-close" data-action="modal-close" title="Schließen (Esc)">✕</button>
        </div>
        ${body}
      </div>
    </div>`;
  }

  _render() {
    if (!this._hass) return;
    const ui = this._captureUiState();
    const { rooms, quality, away } = entitiesByRoom(this._hass);
    const roomIds = [...rooms.keys()].sort((a, b) => {
      const ra = rooms.get(a), rb = rooms.get(b);
      const oa = STATUS_ORDER[roomStatus(ra).key] ?? 9;
      const ob = STATUS_ORDER[roomStatus(rb).key] ?? 9;
      if (oa !== ob) return oa - ob;
      return roomLabel(ra, a).localeCompare(roomLabel(rb, b));
    });

    this._sampleAll(rooms, quality);
    const qualityThreshold = quality?.attributes?.occupied_threshold;

    const summary = { occupied: 0, clear: 0, unknown: 0 };
    let capturing = 0;
    let attention = 0;
    let relSum = 0;
    let relN = 0;
    for (const id of roomIds) {
      if (id === "unassigned") continue;
      const room = rooms.get(id);
      const p = roomPresenceLabel(room);
      summary[p] = (summary[p] || 0) + 1;
      const s = roomStatus(room).key;
      if (s === "capturing") capturing += 1;
      if (["needs_empty", "needs_calibration", "recalibrate", "stale"].includes(s)) attention += 1;
      relSum += reliabilityScore(room).score;
      relN += 1;
    }
    const avgRel = relN ? Math.round(relSum / relN) : null;
    const qualityPct = quality && quality.state !== "unknown" && quality.state !== "unavailable"
      ? `${Number(quality.state).toFixed(0)}%` : null;
    const updatedAgo = timeAgo(quality?.last_updated);

    const detailRoom = this._viewRoom && rooms.has(this._viewRoom) ? this._viewRoom : null;
    if (this._viewRoom && !detailRoom) this._viewRoom = null;
    const pending = this._pending;
    const roomHtml = detailRoom ? "" : roomIds.map((id) =>
      roomCard(this._hass, rooms.get(id), id, this._buffers.get(id)?.pts || [],
               qualityThreshold, pending)).join("");

    const pageHtml = detailRoom
      ? roomDetail(rooms.get(detailRoom), detailRoom,
          this._buffers.get(detailRoom)?.pts || [], qualityThreshold, pending)
      : `<header class="hero">
        <div>
          <div class="hero-title">
            <svg class="hero-icon" viewBox="0 0 24 24" fill="none" stroke="var(--ts-accent)"
              stroke-width="1.8" stroke-linecap="round" aria-hidden="true">
              <circle cx="12" cy="12" r="1.6" fill="var(--ts-accent)" stroke="none"/>
              <path d="M8.6 8.6a4.8 4.8 0 0 0 0 6.8"/>
              <path d="M15.4 8.6a4.8 4.8 0 0 1 0 6.8"/>
              <path d="M5.8 5.8a9 9 0 0 0 0 12.4"/>
              <path d="M18.2 5.8a9 9 0 0 1 0 12.4"/>
            </svg>
            <h1>ThreadSense</h1>
          </div>
          <p class="sub">Bereichsbezogene Belegungs-Erkennung auf Basis bestehender Thread-Diagnosen — anonym, area-level, ohne Identität.</p>
        </div>
        <div class="hero-stats">
          <span class="stat-chip" title="Räume mit Status „wahrscheinlich belegt“"><i class="dot" style="background:var(--ts-occupied)"></i><strong>${summary.occupied}</strong>&nbsp;belegt</span>
          <span class="stat-chip" title="Räume mit Status „wahrscheinlich frei“"><i class="dot" style="background:var(--ts-clear)"></i><strong>${summary.clear}</strong>&nbsp;frei</span>
          <span class="stat-chip" title="Räume ohne verlässliche Aussage (fehlende oder unzureichende Daten)"><i class="dot" style="background:var(--ts-unknown)"></i><strong>${summary.unknown}</strong>&nbsp;unbekannt</span>
          ${capturing ? `<span class="stat-chip warn" title="Räume mit laufender Kalibrierungs-Aufzeichnung"><i class="dot live"></i><strong>${capturing}</strong>&nbsp;Aufzeichnung${capturing === 1 ? "" : "en"}</span>` : ""}
          ${attention ? `<span class="stat-chip warn" title="Räume, die kalibriert oder neu berechnet werden sollten"><strong>${attention}</strong>&nbsp;Kalibrierung nötig</span>` : ""}
          ${avgRel !== null ? `<span class="stat-chip" title="Durchschnittlicher Zuverlässigkeits-Score über alle Räume (0–100)">Ø Zuverlässigkeit <strong>${avgRel}</strong></span>` : ""}
          ${qualityPct ? `<span class="stat-chip muted" title="Aktuelle Qualität der Thread-Diagnosedaten (Anteil verwertbarer Messungen)">Datenqualität <strong>${esc(qualityPct)}</strong></span>` : ""}
          ${updatedAgo ? `<span class="stat-chip muted" title="Zeitpunkt der letzten Datenaktualisierung">Aktualisiert ${esc(updatedAgo)}</span>` : ""}
        </div>
      </header>
      <div class="grid">
        <div class="rooms">
          ${roomHtml || '<p class="empty">Keine ThreadSense-Räume konfiguriert.</p>'}
        </div>
        <div class="overview">
          ${awayCard(this._hass, away, pending)}
          ${qualityCard(quality, this._qualityPts)}
          ${infoCard()}
        </div>
        ${settingsCard(quality, this._settingsDraft, this._settingsStatus, this._savingSettings, this._exporting)}
      </div>`;

    const now = Date.now();
    this._toasts = this._toasts.filter((t) => now - t.ts < t.ttl);
    const html = `
      <style>
        :host {
          display: block; padding: 24px 20px 56px; max-width: 1360px; margin: 0 auto;
          color: var(--primary-text-color, #e3e6ea);
          --ts-clear: #43a047; --ts-occupied: #fb8c00; --ts-unknown: #90a4ae;
          --ts-accent: var(--primary-color, #03a9f4);
          --ts-card: var(--card-background-color, #1c2128);
          --ts-card-2: var(--secondary-background-color, #161b22);
          --ts-border: var(--divider-color, #333);
          --ts-radius: var(--ha-card-border-radius, 16px);
          --ts-good: var(--success-color, #43a047);
          --ts-warn: var(--warning-color, #ef6c00);
          --ts-bad: var(--error-color, #c62828);
          font-variant-numeric: tabular-nums;
        }
        * { box-sizing: border-box; }
        h1 { font-size: 1.5rem; margin: 0; letter-spacing: -0.01em; }
        h2 { font-size: 1.02rem; margin: 0; }
        h3 { font-size: 0.82rem; margin: 0 0 10px; text-transform: uppercase;
             letter-spacing: 0.06em; color: var(--secondary-text-color, #9aa4b0); }
        p { margin: 6px 0; line-height: 1.5; }
        .num { font-variant-numeric: tabular-nums; font-feature-settings: "tnum"; }
        .mono { font-family: var(--code-font-family, ui-monospace, monospace); font-size: 0.8rem; }

        /* ---------- Header ---------- */
        .hero { display: flex; align-items: flex-end; justify-content: space-between;
                gap: 16px; flex-wrap: wrap; margin-bottom: 18px; }
        .hero-title { display: flex; align-items: center; gap: 10px; }
        .hero-icon { width: 26px; height: 26px; flex-shrink: 0;
          filter: drop-shadow(0 0 6px color-mix(in srgb, var(--ts-accent) 45%, transparent)); }
        .hero .sub { color: var(--secondary-text-color, #9aa4b0); margin: 4px 0 0; font-size: 0.92rem; }
        .hero-stats { display: flex; gap: 8px; flex-wrap: wrap; align-items: center; }
        .stat-chip { display: inline-flex; align-items: center; gap: 7px;
          background: var(--ts-card); border: 1px solid var(--ts-border);
          border-radius: 999px; padding: 6px 13px; font-size: 0.82rem;
          transition: border-color 0.2s ease, box-shadow 0.2s ease; }
        .stat-chip:hover { border-color: color-mix(in srgb, var(--ts-accent) 40%, var(--ts-border)); }
        .stat-chip.warn { border-color: color-mix(in srgb, var(--ts-warn) 50%, var(--ts-border));
          color: var(--ts-warn); }
        .stat-chip .dot { width: 9px; height: 9px; border-radius: 50%; }
        .stat-chip .dot.live { animation: pulse 1.4s ease-in-out infinite; }
        .stat-chip strong { font-weight: 600; }
        .stat-chip.muted { color: var(--secondary-text-color, #9aa4b0); }

        .grid { display: grid; gap: 16px; }
        .rooms { display: grid; gap: 16px;
          grid-template-columns: repeat(auto-fill, minmax(min(460px, 100%), 1fr)); }
        .overview { display: grid; gap: 16px;
          grid-template-columns: repeat(auto-fit, minmax(min(320px, 100%), 1fr)); }

        /* ---------- Cards ---------- */
        .card {
          background: var(--ts-card);
          border: 1px solid var(--ts-border);
          border-radius: var(--ts-radius);
          padding: 18px;
          box-shadow: 0 1px 3px rgba(0, 0, 0, 0.14);
          transition: border-color 0.2s ease, transform 0.2s ease, box-shadow 0.2s ease;
        }
        .card:hover { border-color: color-mix(in srgb, var(--ts-accent) 35%, var(--ts-border));
          box-shadow: 0 4px 16px rgba(0, 0, 0, 0.22); }
        .card h2 { display: flex; align-items: center; gap: 8px; }
        .card ul { margin: 10px 0 0; padding-left: 20px; }
        .card li { margin-bottom: 8px; line-height: 1.5; }

        /* ---------- Badges & chips ---------- */
        .badge { display: inline-flex; align-items: center; gap: 5px;
          padding: 3px 11px; border-radius: 999px; font-size: 0.74rem; font-weight: 600;
          background: var(--ts-card-2); color: var(--secondary-text-color, #9aa4b0);
          border: 1px solid var(--ts-border); white-space: nowrap; }
        .badge.ok, .badge.rel-excellent, .badge.rel-good { background: color-mix(in srgb, var(--ts-good) 18%, transparent); color: var(--ts-good); border-color: transparent; }
        .badge.warn, .badge.rel-fair, .badge.rel-poor { background: color-mix(in srgb, var(--ts-warn) 16%, transparent); color: var(--ts-warn); border-color: transparent; }
        .badge.error, .badge.rel-unreliable { background: color-mix(in srgb, var(--ts-bad) 16%, transparent); color: var(--ts-bad); border-color: transparent; }
        .badge.live::before { content: ""; width: 7px; height: 7px; border-radius: 50%;
          background: currentColor; animation: pulse 1.4s ease-in-out infinite; }
        @keyframes pulse { 0%,100% { opacity: 1; } 50% { opacity: 0.35; } }
        .badge.presence.occupied { background: color-mix(in srgb, var(--ts-occupied) 16%, transparent); color: var(--ts-occupied); border-color: transparent; }
        .badge.presence.clear { background: color-mix(in srgb, var(--ts-clear) 16%, transparent); color: var(--ts-clear); border-color: transparent; }
        .badge.presence.unknown { background: var(--ts-card-2); color: var(--secondary-text-color, #9aa4b0); }

        .badges { display: flex; gap: 6px; flex-wrap: wrap; justify-content: flex-end; }
        .chips { display: flex; flex-wrap: wrap; gap: 6px; margin-top: 8px; }
        .chip { font-size: 0.74rem; padding: 3px 10px; border-radius: 999px;
          background: var(--ts-card-2); border: 1px solid var(--ts-border); color: var(--secondary-text-color, #9aa4b0); }
        .warn-chip { color: var(--ts-warn); border-color: color-mix(in srgb, var(--ts-warn) 40%, transparent); }

        /* ---------- Room card layout ---------- */
        .room-head { display: flex; align-items: flex-start; justify-content: space-between;
          gap: 12px; flex-wrap: wrap; margin-bottom: 14px; }
        .room-title { display: flex; align-items: center; gap: 12px; min-width: 0; }
        .presence-dot { width: 12px; height: 12px; border-radius: 50%; flex-shrink: 0;
          transition: box-shadow 0.3s ease; }
        .presence-dot.pres-clear { box-shadow: 0 0 0 4px color-mix(in srgb, var(--ts-clear) 16%, transparent); }
        .presence-dot.pres-occupied { box-shadow: 0 0 0 4px color-mix(in srgb, var(--ts-occupied) 18%, transparent);
          animation: pulse-dot 1.8s ease-in-out infinite; }
        .presence-dot.pres-unknown { box-shadow: 0 0 0 4px rgba(128, 128, 128, 0.14); }
        @keyframes pulse-dot {
          0%, 100% { box-shadow: 0 0 0 4px color-mix(in srgb, var(--ts-occupied) 20%, transparent); }
          50% { box-shadow: 0 0 0 8px color-mix(in srgb, var(--ts-occupied) 5%, transparent); }
        }
        .room.pres-clear, .room-hero.pres-clear { border-left: 3px solid var(--ts-clear); }
        .room.pres-occupied, .room-hero.pres-occupied { border-left: 3px solid var(--ts-occupied); }
        .room.pres-unknown, .room-hero.pres-unknown { border-left: 3px solid var(--ts-unknown); }
        .room-sub { font-size: 0.76rem; color: var(--secondary-text-color, #9aa4b0); margin-top: 2px; }
        .room-capturing { border-color: color-mix(in srgb, var(--ts-warn) 45%, var(--ts-border)); }

        .room-main { display: grid; gap: 16px;
          grid-template-columns: auto minmax(0, 1fr); align-items: start; }
        @media (max-width: 640px) { .room-main { grid-template-columns: 1fr; } }

        .score-block { display: flex; align-items: center; gap: 14px; }
        .gauge { width: 108px; height: auto; display: block; }
        .gauge-track { fill: none; stroke: var(--ts-border); stroke-width: 9; stroke-linecap: round; }
        .gauge-fill { fill: none; stroke-width: 9; stroke-linecap: round;
          transition: stroke-dashoffset 0.6s ease, stroke 0.4s ease;
          filter: drop-shadow(0 0 3px rgba(0, 0, 0, 0.35)); }
        .gauge-num { font-size: 21px; font-weight: 700; fill: var(--primary-text-color, #e3e6ea); text-anchor: middle; }
        .gauge-pct { font-size: 10px; fill: var(--secondary-text-color, #9aa4b0); text-anchor: middle; }
        .gauge-label { font-size: 0.78rem; color: var(--secondary-text-color, #9aa4b0);
          text-align: center; margin-top: 2px; max-width: 108px; }
        .gauge-wrap { display: flex; flex-direction: column; align-items: center; }
        .gauge-fallback { width: 108px; text-align: center; }
        .score-big { font-size: 1.9rem; font-weight: 700; line-height: 1; transition: color 0.3s ease; }
        .score-big.pres-clear { color: var(--ts-clear); }
        .score-big.pres-occupied { color: var(--ts-occupied); }
        .score-big.pres-unknown { color: var(--secondary-text-color, #9aa4b0); }
        .score-sub { font-size: 0.95rem; font-weight: 600; margin-top: 4px; }
        .score-conf { font-size: 0.76rem; color: var(--secondary-text-color, #9aa4b0); margin-top: 2px; }

        .viz-stack { display: grid; gap: 12px; min-width: 0; }

        /* ---------- Charts ---------- */
        .chart-wrap { background: var(--ts-card-2); border-radius: 12px; padding: 10px 12px 6px; }
        .chart-title { font-size: 0.72rem; text-transform: uppercase; letter-spacing: 0.06em;
          color: var(--secondary-text-color, #9aa4b0); margin-bottom: 4px; }
        .chart { width: 100%; height: auto; display: block; }
        .chart-area-fill { opacity: 0.10; }
        .fill-clear { fill: var(--ts-clear); }
        .fill-occupied { fill: var(--ts-occupied); }
        .fill-unknown { fill: var(--ts-unknown); }
        .chart-grid { stroke: var(--ts-border); stroke-width: 1; opacity: 0.5; }
        .chart-tick { font-size: 9px; fill: var(--secondary-text-color, #9aa4b0); }
        .chart-line { fill: none; stroke-width: 2; stroke-linecap: round; stroke-linejoin: round; }
        .chart-dot { stroke: none; fill: var(--primary-text-color, #e3e6ea); }
        .chart-now { fill: var(--primary-text-color, #e3e6ea); stroke: var(--ts-card); stroke-width: 1.4; }
        .seg-clear { stroke: var(--ts-clear); } .seg-occupied { stroke: var(--ts-occupied); }
        .seg-unknown { stroke: var(--ts-unknown); }
        .chart-threshold { stroke: var(--ts-warn); stroke-width: 1.2; stroke-dasharray: 5 4; opacity: 0.8; }
        .chart-legend { display: flex; gap: 14px; flex-wrap: wrap; padding: 4px 2px 0;
          font-size: 0.72rem; color: var(--secondary-text-color, #9aa4b0); }
        .legend-item { display: inline-flex; align-items: center; gap: 5px; }
        .legend-item.muted { margin-left: auto; }
        .legend-item.threshold { color: var(--ts-warn); }
        .dot { width: 8px; height: 3px; border-radius: 2px; display: inline-block; }
        .dot.seg-clear { background: var(--ts-clear); } .dot.seg-occupied { background: var(--ts-occupied); }
        .dot.seg-unknown { background: var(--ts-unknown); }
        .chart-empty { color: var(--secondary-text-color, #9aa4b0); font-size: 0.8rem; padding: 30px 0; text-align: center; }
        .spark { width: 100%; height: auto; display: block; margin-top: 8px; }

        /* Occupancy timeline */
        .timeline { display: flex; gap: 2px; height: 12px; margin-top: 2px; }
        .tl-seg { border-radius: 3px; min-width: 3px; opacity: 0.85; }
        .tl-seg:hover { opacity: 1; }
        .tl-clear { background: var(--ts-clear); }
        .tl-occupied { background: var(--ts-occupied); }
        .tl-unknown { background: var(--ts-unknown); }
        .timeline-axis { display: flex; justify-content: space-between;
          font-size: 0.68rem; color: var(--secondary-text-color, #9aa4b0); margin-top: 3px; }

        /* Activity strip (buffer-derived label shares) */
        .activity { margin-top: 12px; }
        .act-bar { display: flex; height: 10px; border-radius: 5px; overflow: hidden;
          background: var(--ts-card-2); border: 1px solid var(--ts-border); }
        .act-seg { display: block; height: 100%; transition: width 0.5s ease; }
        .act-clear { background: var(--ts-clear); }
        .act-occupied { background: var(--ts-occupied); }
        .act-unknown { background: var(--ts-unknown); opacity: 0.55; }
        .act-meta { font-size: 0.72rem; color: var(--secondary-text-color, #9aa4b0); margin-top: 4px; }

        /* Decision meter */
        .decision { background: var(--ts-card-2); border-radius: 12px; padding: 10px 12px 4px; }
        .decision-head { display: flex; align-items: center; gap: 14px; flex-wrap: wrap;
          font-size: 0.72rem; color: var(--secondary-text-color, #9aa4b0); margin-bottom: 2px; }
        .decision-head > span:first-child { text-transform: uppercase; letter-spacing: 0.06em; font-size: 0.7rem; }
        .decision-meter { width: 100%; height: auto; display: block; }
        .dm-band { fill: color-mix(in srgb, var(--ts-accent) 18%, transparent); }
        .dm-median { stroke: var(--ts-accent); stroke-width: 1.4; }
        .dm-boundary { stroke: var(--ts-bad); stroke-width: 1.6; }
        .dm-stem { stroke: var(--primary-text-color, #e3e6ea); stroke-width: 1; opacity: 0.6; }
        .dm-value { fill: var(--primary-text-color, #e3e6ea); stroke: var(--ts-card-2); stroke-width: 1.5; }
        .dm-label { font-size: 9px; fill: var(--secondary-text-color, #9aa4b0); }
        .dm-label.right { text-anchor: end; }
        .swatch { width: 10px; height: 8px; border-radius: 2px; display: inline-block; }
        .swatch.band { background: color-mix(in srgb, var(--ts-accent) 40%, transparent); }
        .swatch.boundary { background: var(--ts-bad); }
        .swatch.value { background: var(--primary-text-color, #e3e6ea); border-radius: 50%; width: 8px; height: 8px; }

        /* ---------- Metrics ---------- */
        .metrics { display: grid; gap: 1px; margin-top: 14px;
          grid-template-columns: repeat(auto-fit, minmax(96px, 1fr));
          background: var(--ts-border); border: 1px solid var(--ts-border); border-radius: 12px; overflow: hidden; }
        .metric { background: var(--ts-card); padding: 10px 12px; display: flex;
          flex-direction: column; gap: 2px; min-width: 0; }
        .metric-label { font-size: 0.68rem; text-transform: uppercase; letter-spacing: 0.05em;
          color: var(--secondary-text-color, #9aa4b0); }
        .metric-value { font-size: 0.95rem; font-weight: 600; }
        .metric-sub { font-size: 0.7rem; color: var(--secondary-text-color, #9aa4b0); }

        /* ---------- Reliability ---------- */
        .reliability-row { display: flex; align-items: center; gap: 12px; margin-top: 14px; }
        .reliability-label { font-size: 0.78rem; color: var(--secondary-text-color, #9aa4b0); flex-shrink: 0; }
        .reliability { position: relative; flex: 1; height: 20px; }
        .reliability-track { position: absolute; inset: 0; background: var(--ts-card-2);
          border-radius: 999px; overflow: hidden; border: 1px solid var(--ts-border); }
        .reliability-fill { height: 100%; border-radius: 999px; transition: width 0.4s ease; }
        .reliability-fill.good { background: linear-gradient(90deg, var(--ts-good), color-mix(in srgb, var(--ts-good) 70%, #fff)); }
        .reliability-fill.warn { background: linear-gradient(90deg, var(--ts-warn), color-mix(in srgb, var(--ts-warn) 70%, #fff)); }
        .reliability-fill.bad { background: linear-gradient(90deg, var(--ts-bad), color-mix(in srgb, var(--ts-bad) 70%, #fff)); }
        .reliability-text { position: absolute; right: 10px; top: 50%; transform: translateY(-50%);
          font-size: 0.72rem; font-weight: 700; color: var(--primary-text-color, #fff);
          text-shadow: 0 1px 2px rgba(0,0,0,0.6); }

        /* ---------- Text & details ---------- */
        .guide { color: var(--secondary-text-color, #b9c0ca); font-size: 0.88rem; margin-top: 10px; }
        .meta { color: var(--secondary-text-color, #8a93a0); font-size: 0.78rem; margin-top: 6px; }
        .mono-line { font-family: var(--code-font-family, ui-monospace, monospace);
          font-size: 0.76rem; color: var(--secondary-text-color, #9aa4b0);
          background: var(--ts-card-2); border-radius: 8px; padding: 8px 10px; margin: 8px 0; }
        .warn-text { color: var(--ts-warn); }
        .notice { font-size: 0.8rem; color: var(--ts-accent); background: color-mix(in srgb, var(--ts-accent) 10%, transparent);
          border: 1px solid color-mix(in srgb, var(--ts-accent) 30%, transparent);
          border-radius: 8px; padding: 6px 10px; margin-top: 8px; }
        .empty { color: var(--secondary-text-color, #9aa4b0); padding: 40px; text-align: center; }

        details.details { margin-top: 10px; font-size: 0.85rem; }
        details.details summary { cursor: pointer; color: var(--ts-accent); user-select: none;
          font-size: 0.82rem; font-weight: 600; }
        details.details summary:hover { text-decoration: underline; }
        details.details summary::marker { color: var(--ts-accent); }
        .details-body { margin-top: 8px; }

        /* Top links */
        .link-list { display: grid; gap: 5px; margin-top: 6px; }
        .link-row { display: grid; grid-template-columns: minmax(90px, 1.2fr) 2fr auto;
          align-items: center; gap: 10px; font-size: 0.76rem; }
        .link-id { color: var(--secondary-text-color, #9aa4b0); overflow: hidden;
          text-overflow: ellipsis; white-space: nowrap; }
        .link-bar { height: 7px; background: var(--ts-card-2); border-radius: 4px; overflow: hidden; }
        .link-bar i { display: block; height: 100%; border-radius: 4px;
          background: linear-gradient(90deg, var(--ts-accent), color-mix(in srgb, var(--ts-accent) 60%, #fff)); }
        .link-w { color: var(--secondary-text-color, #9aa4b0); min-width: 44px; text-align: right; }

        /* Reliability factors */
        .factor-list { margin-top: 6px; }
        .factor { display: flex; justify-content: space-between; padding: 4px 0;
          border-bottom: 1px solid var(--ts-border); font-size: 0.8rem; }
        .factor span:first-child { color: var(--secondary-text-color, #b9c0ca); }
        .factor .num { font-weight: 600; }
        .factor.neg .num { color: var(--ts-bad); }

        /* Capture progress */
        .capture { background: color-mix(in srgb, var(--ts-warn) 8%, var(--ts-card-2));
          border: 1px solid color-mix(in srgb, var(--ts-warn) 35%, transparent);
          border-radius: 12px; padding: 10px 12px; }
        .capture-title { font-size: 0.78rem; font-weight: 700; color: var(--ts-warn); margin-bottom: 6px; }
        .progress-row { display: grid; grid-template-columns: 40px 1fr auto; align-items: center;
          gap: 10px; font-size: 0.76rem; color: var(--secondary-text-color, #b9c0ca); margin: 4px 0; }
        .progress { height: 8px; background: rgba(0,0,0,0.25); border-radius: 4px; overflow: hidden; }
        .progress i { display: block; height: 100%; border-radius: 4px;
          background: var(--ts-warn); transition: width 0.5s ease; }
        .progress i.links { background: var(--ts-accent); }
        .capture-meta { font-size: 0.72rem; color: var(--secondary-text-color, #9aa4b0); margin-top: 4px; }

        /* ---------- Actions ---------- */
        .actions { display: flex; flex-wrap: wrap; gap: 8px; margin-top: 14px; }
        .action {
          display: inline-flex; align-items: center; gap: 7px;
          background: var(--ts-card-2); color: var(--primary-text-color, #e3e6ea);
          border: 1px solid var(--ts-border); border-radius: 10px;
          padding: 8px 14px; font-size: 0.85rem; font-weight: 600; cursor: pointer;
          transition: transform 0.15s ease, box-shadow 0.15s ease, background 0.15s ease, border-color 0.15s ease;
        }
        .action:hover:not(:disabled) { transform: translateY(-1px);
          border-color: var(--ts-accent); box-shadow: 0 3px 10px rgba(0,0,0,0.25); }
        .action:active:not(:disabled) { transform: translateY(0); }
        .action-icon { font-size: 0.8rem; opacity: 0.8; }
        .action.primary { background: linear-gradient(135deg, var(--ts-accent),
          color-mix(in srgb, var(--ts-accent) 72%, #000)); border-color: transparent; color: #fff; }
        .action.occupied { border-color: color-mix(in srgb, var(--ts-occupied) 55%, transparent); color: var(--ts-occupied); }
        .action.occupied:hover:not(:disabled) { background: color-mix(in srgb, var(--ts-occupied) 14%, transparent); }
        .action.weights { border-color: color-mix(in srgb, var(--ts-warn) 55%, transparent); color: var(--ts-warn); }
        .action.weights:hover:not(:disabled) { background: color-mix(in srgb, var(--ts-warn) 12%, transparent); }
        .action.abort, .action.reset { border-color: color-mix(in srgb, var(--ts-bad) 55%, transparent); color: var(--ts-bad); }
        .action.abort:hover:not(:disabled), .action.reset:hover:not(:disabled) {
          background: color-mix(in srgb, var(--ts-bad) 12%, transparent); }
        .action.ghost { background: transparent; }
        .action:disabled { opacity: 0.4; cursor: default; }
        button:focus-visible, summary:focus-visible, input:focus-visible, textarea:focus-visible {
          outline: 2px solid var(--ts-accent); outline-offset: 2px; }

        /* ---------- Away card ---------- */
        .away-head { display: flex; align-items: center; justify-content: space-between; gap: 10px; }
        .switch { position: relative; display: inline-block; width: 44px; height: 24px; flex-shrink: 0; }
        .switch input { opacity: 0; width: 0; height: 0; }
        .slider { position: absolute; inset: 0; cursor: pointer; border-radius: 999px;
          background: var(--ts-card-2); border: 1px solid var(--ts-border); transition: 0.2s; }
        .slider::before { content: ""; position: absolute; height: 16px; width: 16px;
          left: 3px; top: 3px; border-radius: 50%; background: var(--secondary-text-color, #9aa4b0);
          transition: 0.2s; }
        .switch input:checked + .slider { background: color-mix(in srgb, var(--ts-warn) 35%, var(--ts-card-2));
          border-color: var(--ts-warn); }
        .switch input:checked + .slider::before { transform: translateX(20px); background: var(--ts-warn); }
        .switch input:focus-visible + .slider { outline: 2px solid var(--ts-accent); outline-offset: 2px; }

        /* ---------- Overview cards ---------- */
        .quality-head { display: flex; align-items: baseline; gap: 14px; flex-wrap: wrap; }
        .quality-value { font-size: 1.7rem; font-weight: 700; }
        .quality-meta { display: grid; gap: 2px; font-size: 0.82rem; color: var(--secondary-text-color, #9aa4b0); }
        .info h2 { margin-bottom: 4px; }

        /* ---------- Settings ---------- */
        .settings-grid { display: grid; gap: 14px; margin: 14px 0;
          grid-template-columns: repeat(auto-fit, minmax(min(240px, 100%), 1fr)); }
        .settings-section { background: var(--ts-card-2); border-radius: 12px; padding: 14px; }
        .fields { display: grid; gap: 12px; }
        .field > span { display: block; font-size: 0.78rem; color: var(--secondary-text-color, #b9c0ca); margin-bottom: 5px; }
        .field input[type="number"], .field input[type="text"], .field input[type="password"], .field textarea {
          width: 100%; box-sizing: border-box; padding: 9px 11px; border-radius: 10px;
          border: 1px solid var(--ts-border);
          background: var(--ts-card); color: inherit; font: inherit; font-size: 0.9rem;
          transition: border-color 0.15s ease, box-shadow 0.15s ease; }
        .field input:focus, .field textarea:focus { border-color: var(--ts-accent);
          box-shadow: 0 0 0 3px color-mix(in srgb, var(--ts-accent) 20%, transparent); outline: none; }
        .field.check { display: flex; align-items: flex-start; gap: 10px; cursor: pointer; }
        .field.check > span { margin: 0; line-height: 1.4; }
        .field.check input { margin-top: 3px; accent-color: var(--ts-accent); width: 16px; height: 16px; }
        .meta-inline { font-size: 0.74rem; color: var(--secondary-text-color, #8a93a0); }

        /* ---------- Detail view ---------- */
        .detail-bar { display: flex; align-items: center; gap: 14px; margin-bottom: 14px; }
        .detail-room-id { color: var(--secondary-text-color, #8a93a0); font-size: 0.8rem; }
        .room-hero { margin-bottom: 16px; }
        .room-hero.room-capturing { border-color: color-mix(in srgb, var(--ts-warn) 45%, var(--ts-border)); }
        .detail-hero-grid { display: grid; gap: 18px; margin-top: 10px;
          grid-template-columns: auto minmax(0, 1fr); align-items: start; }
        @media (max-width: 720px) { .detail-hero-grid { grid-template-columns: 1fr; } }
        .detail-score { display: flex; justify-content: center; padding: 6px 0; }
        .detail-score .gauge { width: 150px; }
        .detail-score .score-big { font-size: 2.4rem; }
        .detail-grid { display: grid; gap: 16px;
          grid-template-columns: repeat(auto-fit, minmax(min(380px, 100%), 1fr)); }
        .detail-grid .span-all { grid-column: 1 / -1; }
        .chart-title-row { display: flex; align-items: center; justify-content: space-between; gap: 10px; }
        .chart-title-row h2 { margin: 0; }
        .enlarge-btn {
          background: var(--ts-card-2); color: var(--secondary-text-color, #9aa4b0);
          border: 1px solid var(--ts-border); border-radius: 8px;
          width: 30px; height: 30px; font-size: 0.95rem; cursor: pointer; line-height: 1;
          transition: color 0.15s ease, border-color 0.15s ease, transform 0.15s ease;
        }
        .enlarge-btn:hover { color: var(--ts-accent); border-color: var(--ts-accent); transform: scale(1.06); }
        .detail-metrics { margin-top: 14px; }
        .cal-head { display: flex; gap: 8px; flex-wrap: wrap; margin-bottom: 10px; }
        .mono-line-inline { font-family: var(--code-font-family, ui-monospace, monospace);
          font-size: 0.76rem; color: var(--secondary-text-color, #9aa4b0);
          background: var(--ts-card-2); border-radius: 8px; padding: 6px 10px; margin: 8px 0 0; }
        .action.open { border-style: dashed; }

        /* ---------- Network graph ---------- */
        .net { width: 100%; height: auto; display: block; }
        .net-edge { stroke: var(--ts-accent); opacity: 0.4; stroke-linecap: round; }
        .net-obs circle { fill: var(--ts-card); stroke: var(--ts-accent); stroke-width: 1.6; opacity: 0.95; }
        .net-obs text { fill: var(--secondary-text-color, #9aa4b0); }
        .net-label { font-size: 11px; }
        .net-count { font-size: 10px; font-weight: 700; fill: var(--ts-accent); }
        .net-room rect { fill: color-mix(in srgb, var(--ts-accent) 22%, var(--ts-card-2));
          stroke: var(--ts-accent); stroke-width: 1.6; }
        .net-room-label { font-size: 12px; font-weight: 700; fill: var(--primary-text-color, #e3e6ea); }
        .net-room-sub { font-size: 10px; fill: var(--secondary-text-color, #9aa4b0); }
        .net-note { font-size: 0.74rem; color: var(--secondary-text-color, #8a93a0); margin: 8px 2px 0; }

        /* ---------- Modal (vergrößerte Grafiken) ---------- */
        .modal-backdrop {
          position: fixed; inset: 0; z-index: 100;
          background: rgba(0, 0, 0, 0.55);
          display: flex; align-items: center; justify-content: center;
          padding: 24px; backdrop-filter: blur(2px);
        }
        .modal {
          background: var(--ts-card); border: 1px solid var(--ts-border);
          border-radius: var(--ts-radius); padding: 18px 20px;
          width: min(1180px, 100%); max-height: calc(100vh - 48px);
          overflow: auto; box-shadow: 0 18px 60px rgba(0,0,0,0.5);
          animation: modal-in 0.18s ease;
        }
        @keyframes modal-in { from { opacity: 0; transform: translateY(10px) scale(0.98); } to { opacity: 1; transform: none; } }
        .modal-head { display: flex; align-items: center; justify-content: space-between; margin-bottom: 10px; }
        .modal-head h3 { margin: 0; font-size: 1rem; }
        .modal-close {
          background: var(--ts-card-2); color: var(--secondary-text-color, #9aa4b0);
          border: 1px solid var(--ts-border); border-radius: 8px;
          width: 32px; height: 32px; font-size: 0.95rem; cursor: pointer; line-height: 1;
        }
        .modal-close:hover { color: var(--primary-text-color, #fff); border-color: var(--ts-accent); }
        .modal .chart { height: auto; }
        .modal .chart-tick { font-size: 12px; }
        .modal .decision-meter { max-width: 1000px; }
        .modal::-webkit-scrollbar { width: 8px; }
        .modal::-webkit-scrollbar-thumb { background: var(--ts-border); border-radius: 4px; }
        .modal::-webkit-scrollbar-track { background: transparent; }

        /* ---------- Action toasts ---------- */
        .toasts { position: fixed; right: 18px; bottom: 18px; z-index: 300;
          display: grid; gap: 8px; max-width: min(390px, calc(100vw - 36px)); }
        .toast { display: flex; align-items: flex-start; gap: 10px;
          background: var(--ts-card); border: 1px solid var(--ts-border);
          border-left: 3px solid var(--ts-accent); border-radius: 12px;
          padding: 10px 12px; box-shadow: 0 8px 28px rgba(0,0,0,0.35);
          font-size: 0.82rem; animation: toast-in 0.18s ease; }
        .toast.ok { border-left-color: var(--ts-good); }
        .toast.error { border-left-color: var(--ts-bad); }
        .toast.warn { border-left-color: var(--ts-warn); }
        .toast-icon { font-weight: 700; flex-shrink: 0; line-height: 1.3; }
        .toast.ok .toast-icon { color: var(--ts-good); }
        .toast.error .toast-icon { color: var(--ts-bad); }
        .toast.warn .toast-icon { color: var(--ts-warn); }
        .toast.info .toast-icon { color: var(--ts-accent); }
        .toast-body { display: grid; gap: 1px; min-width: 0; flex: 1; }
        .toast-body strong { font-size: 0.85rem; }
        .toast-body span { color: var(--secondary-text-color, #9aa4b0); font-size: 0.76rem; }
        .toast-close { background: none; border: none; padding: 0 2px; flex-shrink: 0;
          color: var(--secondary-text-color, #9aa4b0); cursor: pointer; font-size: 0.8rem; line-height: 1.3; }
        .toast-close:hover { color: var(--primary-text-color, #fff); }
        @keyframes toast-in { from { opacity: 0; transform: translateY(8px); } to { opacity: 1; transform: none; } }

        /* In-flight service calls: disabled + ellipsis marker. */
        .action.pending, .switch.pending { opacity: 0.55; }
        .action.pending::after { content: "…"; }

        @media (max-width: 560px) {
          :host { padding: 14px 12px 48px; }
          .toasts { left: 12px; right: 12px; max-width: none; bottom: 12px; }
          .card { padding: 14px; }
          .score-big { font-size: 1.5rem; }
          .gauge { width: 88px; }
          .badges { justify-content: flex-start; }
        }
        @media (prefers-reduced-motion: reduce) {
          *, *::before, *::after { animation: none !important; transition: none !important; }
        }
      </style>

      ${pageHtml}
      ${toastsHtml(this._toasts)}
      ${this._modalHtml(rooms, qualityThreshold)}`;
    // Skip the DOM rebuild entirely when nothing visible changed: this is
    // what keeps hover states, focus and scroll positions perfectly stable
    // between the 5 s refreshes.
    if (html !== this._lastHtml) {
      this._lastHtml = html;
      this.shadowRoot.innerHTML = html;
      this._restoreUiState(ui);
    }
  }
}

if (!customElements.get("threadsense-panel")) {
  customElements.define("threadsense-panel", ThreadsensePanel);
}

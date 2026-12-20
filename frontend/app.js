const params = new URLSearchParams(window.location.search);
const CACHE_KEY = "fogline_cached_state_v1";
if (params.has("demo_key")) {
  sessionStorage.setItem("fogline_demo_key", params.get("demo_key") || "");
  params.delete("demo_key");
  const cleanQs = params.toString();
  window.history.replaceState({}, "", `${window.location.pathname}${cleanQs ? `?${cleanQs}` : ""}`);
}

const state = {
  apiBase: localStorage.getItem("fogline_api_base") || "",
  demoKey: sessionStorage.getItem("fogline_demo_key") || "",
  trips: [],
  escalationSteps: [],
  selectedTripId: params.get("trip") || null,
  shareToken: params.get("token") || null,
  alerts: [],
  replayTimer: null,
  debounceTimer: null,
  offlineCached: false,
  wizStep: 1,
};

const apiUrl = (path) => `${state.apiBase}${path}`;

function escapeHtml(raw) {
  return String(raw ?? "")
    .replaceAll("&", "&amp;")
    .replaceAll("<", "&lt;")
    .replaceAll(">", "&gt;")
    .replaceAll('"', "&quot;")
    .replaceAll("'", "&#39;");
}

async function apiFetch(path, options = {}) {
  const hdrs = { "Content-Type": "application/json", ...(options.headers || {}) };
  if (state.demoKey) hdrs["X-Demo-Key"] = state.demoKey;
  const res = await fetch(apiUrl(path), {
    headers: hdrs,
    ...options,
  });
  const data = await res.json();
  if (!res.ok) throw new Error(data.error || `HTTP ${res.status}`);
  return data;
}

function registerPwa() {
  if ("serviceWorker" in navigator) {
    navigator.serviceWorker.register("sw.js").catch(() => {});
  }
}

function saveOfflineCache() {
  try {
    localStorage.setItem(CACHE_KEY, JSON.stringify({ trips: state.trips, alerts: state.alerts }));
  } catch (_) {}
}

function loadOfflineCache() {
  try {
    const raw = localStorage.getItem(CACHE_KEY);
    if (!raw) return false;
    const parsed = JSON.parse(raw);
    state.trips = parsed.trips || [];
    state.alerts = parsed.alerts || [];
    state.offlineCached = true;
    return state.trips.length > 0;
  } catch (_) {
    return false;
  }
}

async function loadHealth() {
  const pill = document.getElementById("health-pill");
  try {
    const h = await apiFetch("/api/health");
    const backendLabel = h.storage_backend === "aws" ? "AWS Cloud" : `AWS ${h.storage_backend.toUpperCase()}`;
    pill.textContent = `${backendLabel} · ${h.region}`;
    state.offlineCached = false;
  } catch (_) {
    pill.textContent = "Cached Offline";
    state.offlineCached = true;
  }
}

async function loadAll() {
  try {
    const [tripsData, alertsData] = await Promise.all([apiFetch("/api/trips"), apiFetch("/api/alerts")]);
    const priorityOrder = { "trip-del-cnb-01": 0, "trip-umb-klk-02": 1, "trip-hwh-asn-03": 2, "trip-clear-04": 3 };
    state.trips = (tripsData.trips || []).slice().sort((a, b) => (priorityOrder[a.trip_id] ?? 9) - (priorityOrder[b.trip_id] ?? 9));
    state.escalationSteps = tripsData.escalation_steps || [];
    state.alerts = alertsData.alerts || [];
    state.offlineCached = false;

    if (state.selectedTripId && !state.trips.some((t) => t.trip_id === state.selectedTripId)) {
      try {
        const q = state.shareToken ? `?token=${encodeURIComponent(state.shareToken)}` : "";
        const single = await apiFetch(`/api/trips/${encodeURIComponent(state.selectedTripId)}${q}`);
        if (single.trip) state.trips.unshift(single.trip);
      } catch (_) {
        state.selectedTripId = state.trips[0]?.trip_id || null;
      }
    }
    saveOfflineCache();
  } catch (_) {
    loadOfflineCache();
  }

  if (!state.selectedTripId || !state.trips.some((t) => t.trip_id === state.selectedTripId)) {
    state.selectedTripId = state.trips[0]?.trip_id || null;
  }
  renderTripPills();
  renderCurrentTrip();
  renderAlerts();
}

function currentTrip() {
  return state.trips.find((t) => t.trip_id === state.selectedTripId) || null;
}

function renderTripPills() {
  const box = document.getElementById("trip-pills");
  box.innerHTML = "";
  state.trips.forEach((t) => {
    const btn = document.createElement("button");
    btn.className = `trip-pill ${t.trip_id === state.selectedTripId ? "active" : ""}`;
    const orig = t.leg1_origin.split("(")[0].trim();
    const dest = t.destination.split("(")[0].trim();
    btn.textContent = `${orig} -> ${dest} (${t.assessment.catch_pct}%)`;
    btn.onclick = () => {
      state.selectedTripId = t.trip_id;
      renderTripPills();
      renderCurrentTrip();
    };
    box.appendChild(btn);
  });
}

function renderCurrentTrip() {
  const t = currentTrip();
  if (!t) return;
  const a = t.assessment;
  const pf = t.filter_diagnostics || {};
  const missPct = 100 - a.catch_pct;

  const chip = document.getElementById("hero-status-chip");
  chip.className = `hero-status-chip sev-${a.decision_state}`;
  const icons = {
    SAFE: "✓",
    WATCH_PATCHY: "◔",
    ALERT_HEADS_UP: "⚠",
    ALERT_SWITCH_NOW: "✕",
    ALERT_CANCELLED: "✕",
  };
  const labels = {
    SAFE: "CONNECTION SAFE",
    WATCH_PATCHY: "WATCHING PATCHY UPDATES",
    ALERT_HEADS_UP: "CONNECTION AT RISK",
    ALERT_SWITCH_NOW: "SWITCH TRAIN NOW",
    ALERT_CANCELLED: "CONNECTING TRAIN CANCELLED",
  };
  document.getElementById("hero-icon").textContent = icons[a.decision_state] || "●";
  document.getElementById("hero-status-text").textContent = labels[a.decision_state] || a.decision_state;

  const age = Math.round(t.ping_age_min);
  const staleTag = state.offlineCached ? " · Offline cache" : age >= 25 ? " · Stale" : "";
  document.getElementById("staleness-pill").textContent = `Updated ${age}m ago${staleTag}`;
  document.getElementById("deadline-pill").textContent = `Decide within ${a.latest_decision_min ?? 0}m`;

  const bestOption = selectTravelerOptions(t)[0];
  let headline;
  if (t.leg2_status === "CANCELLED") {
    headline = `${t.leg2_train} cancelled. ${bestOption ? `Take ${bestOption.headline}` : "Check station desk."}`;
  } else if (a.decision_state === "SAFE") {
    headline = `${a.catch_pct}% chance to catch ${t.leg2_train} at ${t.junction}.`;
  } else {
    headline = `${missPct}% chance of missing ${t.leg2_train}. ${bestOption ? `Take ${bestOption.headline}` : "See backup below."}`;
  }
  document.getElementById("hero-headline").textContent = headline;

  const speedCap = pf.fog_speed_cap_kmh || 65;
  document.getElementById("hero-subline").textContent =
    `${t.leg1_train} ~+${a.expected_delay_min}m late (reported +${Math.round(t.reported_delay_min)}m, ${age}m ago) · ` +
    `${Math.round(t.visibility_m)}m visibility caps speed at ${speedCap} km/h`;

  const repDelay = Math.round(t.reported_delay_min);
  const layMin = Math.round(t.scheduled_layover_min);
  const naiveStatus = repDelay < layMin ? "OK" : "Delayed";
  document.getElementById("hook-naive-text").textContent =
    `+${repDelay}m delay · ${layMin}m buffer -> ${naiveStatus}`;
  document.getElementById("hook-fogline-text").textContent =
    a.decision_state === "SAFE"
      ? `${a.catch_pct}% catch odds -> Keep ${t.leg2_train}`
      : `${missPct}% miss risk -> ${bestOption ? bestOption.headline : "Switch"}`;

  drawTimelineSvg(t);

  const rVal = Number(t.regret_ratio || a.regret_ratio || 3.5);
  document.getElementById("in-regret").value = rVal;
  document.getElementById("sens-label").textContent =
    `${rVal >= 4.5 ? "Earlier" : rVal <= 2.5 ? "Fewer alerts" : "Balanced"} · ${a.optimal_miss_threshold_pct ?? 22}% threshold`;
  document.getElementById("sens-explain").textContent =
    `Alerts when miss risk exceeds ${a.optimal_miss_threshold_pct ?? 22}%.`;

  renderTravelerRecoveryCards(t);

  syncDemoControls(t);
  drawCorridorSvg(t);
  document.getElementById("sensitivity-note").textContent = a.sensitivity_note || "";
  document.getElementById("pf-meta").textContent =
    `${pf.particle_count || 400} particles · ESS ${pf.effective_sample_size || "-"} · Speed ${pf.speed_mean_kmh || "-"} / Cap ${speedCap} km/h · EVSI ${pf.evsi_wait_value ?? 0}`;

  const cedar = t.briefing?.cedar_decision;
  const activeNodes = ["pipe-eb", "pipe-sqs", "pipe-lambda", "pipe-ddb"];
  if (a.decision_state.startsWith("ALERT_")) activeNodes.push("pipe-sns");
  ["pipe-eb", "pipe-sqs", "pipe-lambda", "pipe-ddb", "pipe-sns"].forEach((id) => {
    document.getElementById(id)?.classList.toggle("active", activeNodes.includes(id));
  });
  document.getElementById("pipe-eb-val").textContent = `5m GSI · v${t.version || 1}`;
  document.getElementById("pipe-sqs-val").textContent = t.train_date_key || "Batched";
  document.getElementById("pipe-lambda-val").textContent = `${a.catch_pct}% catch · ESS ${pf.effective_sample_size || 400}`;
  document.getElementById("pipe-ddb-val").textContent = cedar ? `Cedar ${cedar.decision} (${cedar.determining_policies[0] || "deny"})` : "Cedar decides";
  document.getElementById("pipe-sns-val").textContent = `Strands brief · ${state.alerts.length} SNS sent`;
}

function selectTravelerOptions(t) {
  const routes = (t.pareto_routes || []).filter((r) => r.catch_pct >= 20);
  if (!routes.length) {
    return (t.assessment.rescue_options || [])
      .filter((r) => r.viable)
      .slice(0, 3)
      .map((r, i) => ({
        tag: i === 0 ? "Best Option" : "Backup Option",
        headline: `${r.service_number} ${r.service_name} (+${r.departs_in_offset_min}m, ${r.platform})`,
        detail: `${r.catch_pct}% catch · Walk ${r.transfer_mean_min}m · ${r.availability}`,
      }));
  }

  const best = routes[0];
  const fastest = routes.slice().sort((a, b) => a.expected_dest_arrival_min - b.expected_dest_arrival_min)[0];
  const safest = routes.slice().sort((a, b) => b.catch_pct - a.catch_pct)[0];

  const picked = [];
  const seen = new Set();
  const add = (tag, r) => {
    if (!r || seen.has(r.route_id)) return;
    seen.add(r.route_id);
    const firstLeg = r.legs[0] || {};
    picked.push({
      tag,
      headline: `${r.route_id} (${firstLeg.platform || "Station"}, ${r.catch_pct}% catch)`,
      detail: `${r.summary} · ${r.hops}-hop · Arrives +${r.expected_dest_arrival_min}m`,
    });
  };
  add("Best Option", best);
  add("Fastest Option", fastest);
  add("Safest Option", safest);
  return picked;
}

function renderTravelerRecoveryCards(t) {
  const grid = document.getElementById("recovery-grid");
  const opts = selectTravelerOptions(t);
  if (!opts.length) {
    grid.innerHTML = `<div class="recovery-card"><span class="recovery-tag">No Viable Backup</span><div class="recovery-title">No backup service &ge; 20% catch</div><div class="recovery-meta">Speak to the station enquiry desk for next-day rebooking.</div></div>`;
    return;
  }
  grid.innerHTML = opts
    .map(
      (o) => `
    <div class="recovery-card">
      <span class="recovery-tag">${escapeHtml(o.tag)}</span>
      <div class="recovery-title">${escapeHtml(o.headline)}</div>
      <div class="recovery-meta">${escapeHtml(o.detail)}</div>
    </div>`
    )
    .join("");
}

function drawTimelineSvg(t) {
  const svg = document.getElementById("timeline-svg");
  const a = t.assessment;
  const layover = Number(t.scheduled_layover_min || 40);
  const leg2Time = layover + (t.leg2_status === "DELAYED" ? Number(t.leg2_delay_min || 0) : 0);
  const backup = (t.pareto_routes || [])[0];
  const backupDep = backup ? Number(backup.first_departure_min) : leg2Time + 35;

  const minT = 0;
  const maxT = Math.max(leg2Time + 25, a.p90_delay_min + a.transfer_mean_min + 12, backupDep + 15);
  const w = 720;
  const padL = 28;
  const padR = 28;
  const toX = (m) => padL + (Math.min(maxT, Math.max(minT, m)) / maxT) * (w - padL - padR);

  const xP10 = toX(a.p10_delay_min);
  const xP50 = toX(a.p50_delay_min);
  const xP90 = toX(a.p90_delay_min);
  const xWalkEnd = toX(a.p50_delay_min + a.transfer_mean_min);
  const xLeg2 = toX(leg2Time);
  const xBackup = toX(backupDep);

  document.getElementById("timeline-summary").textContent =
    `Train 1 arrival ${a.p10_delay_min}–${a.p90_delay_min}m late + ${a.transfer_mean_min}m walk vs Train 2 at +${leg2Time}m`;

  svg.innerHTML = `
    <line x1="${padL}" y1="54" x2="${w - padR}" y2="54" stroke="#e4e4e7" stroke-width="4" stroke-linecap="round" />
    <rect x="${xP10.toFixed(1)}" y="44" width="${Math.max(10, xP90 - xP10).toFixed(1)}" height="20" rx="5" fill="#ffedd5" stroke="#ea580c" stroke-width="1.5" />
    <rect x="${xP50.toFixed(1)}" y="49" width="${Math.max(8, xWalkEnd - xP50).toFixed(1)}" height="10" rx="3" fill="#ea580c" />
    <circle cx="${xP50.toFixed(1)}" cy="54" r="5.5" fill="#18181b" stroke="#ffffff" stroke-width="1.5" />
    <line x1="${xLeg2.toFixed(1)}" y1="20" x2="${xLeg2.toFixed(1)}" y2="73" stroke="${t.leg2_status === "CANCELLED" ? "#b91c1c" : "#18181b"}" stroke-width="2" stroke-dasharray="4 3" />
    <text x="${xLeg2.toFixed(1)}" y="14" text-anchor="middle" fill="#18181b" font-size="10.5" font-weight="700">Train 2 (+${leg2Time}m)</text>
    <line x1="${xBackup.toFixed(1)}" y1="28" x2="${xBackup.toFixed(1)}" y2="76" stroke="#15803d" stroke-width="2" />
    <text x="${Math.min(w - 60, xBackup).toFixed(1)}" y="96" text-anchor="middle" fill="#15803d" font-size="10" font-weight="700">Backup (+${backupDep}m)</text>
    <text x="${xP50.toFixed(1)}" y="88" text-anchor="middle" fill="#52525b" font-size="10">Median +${a.p50_delay_min}m · ${a.transfer_mean_min}m walk</text>
  `;
}

function drawCorridorSvg(t) {
  const svg = document.getElementById("corridor-svg");
  const blocks = t.block_stations || [];
  const totalKm = Math.max(1, Number(t.total_km || 440));
  const pf = t.filter_diagnostics || {};
  const p10 = Number(pf.pos_p10_km ?? totalKm * 0.55);
  const p90 = Number(pf.pos_p90_km ?? totalKm * 0.68);
  const meanKm = Number(pf.pos_mean_km ?? totalKm * 0.62);
  const w = 680;
  const padL = 28;
  const padR = 28;
  const lineY = 38;
  const toX = (km) => padL + (Math.min(totalKm, Math.max(0, km)) / totalKm) * (w - padL - padR);
  const x10 = toX(p10);
  const x90 = toX(p90);
  const xMean = toX(meanKm);

  let lastLabelX = -100;
  const nodes = blocks
    .map((b, i) => {
      const bx = toX(b.km);
      const passed = b.km <= meanKm;
      const showLabel = i === 0 || i === blocks.length - 1 || bx - lastLabelX >= 48;
      if (showLabel) lastLabelX = bx;
      const anchor = i === 0 ? "start" : i === blocks.length - 1 ? "end" : "middle";
      return `
        <circle cx="${bx.toFixed(1)}" cy="${lineY}" r="5" fill="${passed ? "#18181b" : "#ffffff"}" stroke="${passed ? "#18181b" : "#a1a1aa"}" stroke-width="2" />
        ${showLabel ? `<text x="${bx.toFixed(1)}" y="${lineY + 20}" text-anchor="${anchor}" fill="#18181b" font-size="10.5" font-weight="600">${escapeHtml(b.code)}</text><text x="${bx.toFixed(1)}" y="${lineY + 33}" text-anchor="${anchor}" fill="#71717a" font-size="9">${b.km}km</text>` : ""}
      `;
    })
    .join("");
  const labelX = Math.max(105, Math.min(w - 105, xMean));
  svg.innerHTML = `
    <line x1="${padL}" y1="${lineY}" x2="${w - padR}" y2="${lineY}" stroke="#e4e4e7" stroke-width="4" stroke-linecap="round" />
    <line x1="${padL}" y1="${lineY}" x2="${xMean.toFixed(1)}" y2="${lineY}" stroke="#18181b" stroke-width="4" stroke-linecap="round" />
    <rect x="${x10.toFixed(1)}" y="${lineY - 9}" width="${Math.max(10, x90 - x10).toFixed(1)}" height="18" rx="9" fill="#ffedd5" stroke="#ea580c" stroke-width="1.5" />
    <circle cx="${xMean.toFixed(1)}" cy="${lineY}" r="6.5" fill="#ea580c" stroke="#ffffff" stroke-width="1.5" />
    <text x="${labelX.toFixed(1)}" y="15" text-anchor="middle" fill="#9a3412" font-size="10.5" font-weight="700">Est: ${meanKm.toFixed(0)}km (P10-P90: ${p10.toFixed(0)}-${p90.toFixed(0)}km)</text>
    ${nodes}
  `;
}

function syncDemoControls(t) {
  document.getElementById("in-delay").value = Math.round(t.reported_delay_min);
  document.getElementById("v-delay").textContent = `${Math.round(t.reported_delay_min)} min`;
  document.getElementById("in-age").value = Math.round(t.ping_age_min);
  document.getElementById("v-age").textContent = `${Math.round(t.ping_age_min)} min old`;
  document.getElementById("in-vis").value = Math.round(t.visibility_m);
  document.getElementById("v-vis").textContent = `${Math.round(t.visibility_m)} m`;
  document.getElementById("in-layover").value = Math.round(t.scheduled_layover_min);
  document.getElementById("v-layover").textContent = `${Math.round(t.scheduled_layover_min)} min`;
  document.getElementById("in-platform").value = t.platform_change;
  document.getElementById("in-mobility").value = t.mobility_profile;
  document.getElementById("in-leg2-status").value = t.leg2_status || "ON_TIME";
  document.getElementById("in-leg2-delay").value = Math.round(t.leg2_delay_min || 0);
  document.getElementById("v-leg2-delay").textContent = `${Math.round(t.leg2_delay_min || 0)} min`;
}

function renderAlerts() {
  const box = document.getElementById("alert-list");
  document.getElementById("alert-count").textContent = `${state.alerts.length} dispatched`;
  if (!state.alerts.length) {
    box.innerHTML = `<p class="muted">No SNS alerts dispatched yet. Trigger Fog-Day Replay or +10m Blackout.</p>`;
    return;
  }
  box.innerHTML = state.alerts
    .map(
      (al) => `
    <div class="alert-item">
      <div><strong>${escapeHtml(al.decision_state)}</strong> &middot; <span class="muted">${escapeHtml(al.source)}</span></div>
      <div style="margin-top:3px;">${escapeHtml(al.message)}</div>
    </div>`
    )
    .join("");
}

async function evaluateFromControls(extra = {}) {
  const t = currentTrip();
  if (!t) return;
  const payload = {
    trip_id: t.trip_id,
    reported_delay_min: Number(document.getElementById("in-delay").value),
    ping_age_min: Number(document.getElementById("in-age").value),
    visibility_m: Number(document.getElementById("in-vis").value),
    platform_change: document.getElementById("in-platform").value,
    mobility_profile: document.getElementById("in-mobility").value,
    scheduled_layover_min: Number(document.getElementById("in-layover").value),
    leg2_status: document.getElementById("in-leg2-status").value,
    leg2_delay_min: Number(document.getElementById("in-leg2-delay").value),
    regret_ratio: Number(document.getElementById("in-regret").value),
    source: "LIVE_CONTROLS",
    ...extra,
  };
  const res = await apiFetch("/api/trips/evaluate", { method: "POST", body: JSON.stringify(payload) });
  const idx = state.trips.findIndex((x) => x.trip_id === res.trip.trip_id);
  if (idx >= 0) state.trips[idx] = res.trip;
  await loadAll();
}

function scheduleEvaluate(extra = {}) {
  clearTimeout(state.debounceTimer);
  state.debounceTimer = setTimeout(() => evaluateFromControls(extra), 130);
}

function speakBrief(lang) {
  const t = currentTrip();
  if (!t || !("speechSynthesis" in window)) return;
  const text = lang === "hi-IN" ? t.briefing?.voice_brief_hi : t.briefing?.voice_brief;
  if (!text) return;
  window.speechSynthesis.cancel();
  const utter = new SpeechSynthesisUtterance(text);
  utter.lang = lang;
  utter.rate = 0.96;
  window.speechSynthesis.speak(utter);
}

async function runFogReplay() {
  const btn = document.getElementById("replay-btn");
  const bar = document.getElementById("replay-bar");
  const lbl = document.getElementById("replay-step-label");
  if (state.replayTimer) {
    clearInterval(state.replayTimer);
    state.replayTimer = null;
    btn.textContent = "Play Fog-Day Replay";
    bar.classList.add("hidden");
    return;
  }
  const t = currentTrip();
  if (!t || !state.escalationSteps.length) return;
  let idx = 0;
  btn.textContent = "Stop Replay";
  bar.classList.remove("hidden");

  const stepFn = async () => {
    const step = state.escalationSteps[idx];
    lbl.textContent = `Historical-Style Fog-Day Replay (${idx + 1}/${state.escalationSteps.length}): ${step.step_label}`;
    await apiFetch(`/api/trips/${encodeURIComponent(t.trip_id)}/tick`, {
      method: "POST",
      body: JSON.stringify({ step_index: idx }),
    });
    await loadAll();
    idx += 1;
    if (idx >= state.escalationSteps.length) {
      clearInterval(state.replayTimer);
      state.replayTimer = null;
      btn.textContent = "Play Fog-Day Replay";
    }
  };
  await stepFn();
  state.replayTimer = setInterval(stepFn, 1600);
}

async function loadAudit() {
  const box = document.getElementById("verify-body");
  box.textContent = "Running 25,000-sample independent Monte Carlo check...";
  const [v, m] = await Promise.all([apiFetch("/api/verify"), apiFetch("/api/metrics")]);
  const met = m.metrics || {};
  const rows = (v.checks || [])
    .map(
      (c) => `
    <tr>
      <td>${escapeHtml(c.trip_id)}</td>
      <td>${(c.quadrature_prob * 100).toFixed(2)}%</td>
      <td>${(c.monte_carlo_prob * 100).toFixed(2)}%</td>
      <td>${(c.abs_error * 100).toFixed(2)} pp</td>
      <td>${c.passed ? "PASS" : "FAIL"}</td>
    </tr>`
    )
    .join("");
  box.innerHTML = `
    <div><strong>Max Error:</strong> ${(v.max_abs_error * 100).toFixed(2)} pp &middot; Events: ${met.events_processed ?? 0} &middot; P95: ${met.p95_eval_latency_ms ?? 0} ms &middot; DLQ: ${met.dlq_depth ?? 0}</div>
    <table class="verify-table">
      <thead><tr><th>Trip</th><th>Quadrature</th><th>MC Check</th><th>Error</th><th>Status</th></tr></thead>
      <tbody>${rows}</tbody>
    </table>
  `;
}

function renderCalibration(cal) {
  if (!cal) return;
  document.getElementById("calibration-label").textContent =
    `Predicted vs. observed catch % across ${cal.total_outcomes} journeys (${cal.baseline_samples} baseline + ${cal.live_user_taps} live taps).`;
  const rows = (cal.bins || [])
    .map(
      (b) => `
    <div class="cal-row">
      <span>${escapeHtml(b.label)}</span>
      <div class="cal-bar-wrap" title="Predicted ${b.predicted_avg_pct}% vs Observed ${b.observed_caught_pct}%">
        <div class="cal-bar-obs" style="width:${Math.max(4, b.observed_caught_pct)}%"></div>
      </div>
      <span>${b.observed_caught_pct}% caught (n=${b.count})</span>
    </div>`
    )
    .join("");
  document.getElementById("calibration-body").innerHTML = rows;
}

async function loadBacktestAndCalibration() {
  try {
    const [bt, cal] = await Promise.all([apiFetch("/api/backtest"), apiFetch("/api/calibration")]);
    document.getElementById("backtest-label").textContent = bt.dataset_label || "Synthetic fog-day replay";
    const t = bt.tuned_heuristic || bt.naive;
    document.getElementById("backtest-body").innerHTML = `
      <table class="verify-table">
        <thead><tr><th>Metric</th><th>Naive (&ge; buffer)</th><th>Tuned (&ge; buffer-15m)</th><th>FogLine</th></tr></thead>
        <tbody>
          <tr><td>Missed warned in time</td><td>${bt.naive.warned_in_time}/${bt.missed_connections} (${bt.naive.warned_in_time_pct}%)</td><td>${t.warned_in_time}/${bt.missed_connections} (${t.warned_in_time_pct}%)</td><td><strong>${bt.fogline.warned_in_time}/${bt.missed_connections} (${bt.fogline.warned_in_time_pct}%)</strong></td></tr>
          <tr><td>False alarms</td><td>${bt.naive.false_alarms}/${bt.caught_connections}</td><td>${t.false_alarms}/${bt.caught_connections}</td><td>${bt.fogline.false_alarms}/${bt.caught_connections}</td></tr>
          <tr><td>Avg warning lead</td><td>${bt.naive.avg_lead_min}m</td><td>${t.avg_lead_min}m</td><td><strong>${bt.fogline.avg_lead_min}m (+${bt.lead_time_gain_vs_tuned_min ?? bt.lead_time_gain_min}m)</strong></td></tr>
        </tbody>
      </table>
    `;
    renderCalibration(cal);
  } catch (_) {}
}

function wireWizard() {
  const dlg = document.getElementById("wizard-dialog");
  const setStep = (s) => {
    state.wizStep = s;
    document.getElementById("wiz-step-num").textContent = `Step ${s} of 3`;
    [1, 2, 3].forEach((n) => document.getElementById(`wiz-step-${n}`).classList.toggle("hidden", n !== s));
    document.getElementById("wiz-back-btn").classList.toggle("hidden", s === 1);
    document.getElementById("wiz-next-btn").classList.toggle("hidden", s === 3);
    document.getElementById("wiz-submit-btn").classList.toggle("hidden", s !== 3);
  };
  document.getElementById("open-wizard-btn").onclick = () => {
    setStep(1);
    dlg.showModal();
  };
  document.getElementById("wiz-cancel-btn").onclick = () => dlg.close();
  document.getElementById("wiz-back-btn").onclick = () => setStep(Math.max(1, state.wizStep - 1));
  document.getElementById("wiz-next-btn").onclick = () => setStep(Math.min(3, state.wizStep + 1));
  document.getElementById("wizard-form").onsubmit = async (e) => {
    e.preventDefault();
    const submitBtn = document.getElementById("wiz-submit-btn");
    const origBtnText = submitBtn.textContent;
    submitBtn.disabled = true;
    submitBtn.textContent = "Checking...";
    try {
      const originVal = document.getElementById("w-origin").value.trim();
      const destVal = document.getElementById("w-dest").value.trim();
      const payload = {
        leg1_train: document.getElementById("w-leg1").value.trim() || "12004 Shatabdi Express",
        junction: document.getElementById("w-junction").value.trim() || "Kanpur Central (CNB)",
        leg2_train: document.getElementById("w-leg2").value.trim() || "12180 Intercity",
        scheduled_layover_min: Number(document.getElementById("w-layover").value || 40),
        reported_delay_min: Number(document.getElementById("w-delay").value || 18),
        mobility_profile: document.getElementById("w-mobility").value,
        platform_change: document.getElementById("w-platform").value,
        ping_age_min: 22,
        visibility_m: 180,
      };
      if (originVal) payload.leg1_origin = originVal;
      if (destVal) payload.destination = destVal;
      const res = await apiFetch("/api/trips/evaluate", {
        method: "POST",
        body: JSON.stringify(payload),
      });
      state.selectedTripId = res.trip.trip_id;
      state.shareToken = res.trip.share_token;
      state.trips.unshift(res.trip);
      window.history.replaceState(
        {},
        "",
        `${window.location.pathname}?trip=${encodeURIComponent(state.selectedTripId)}&token=${encodeURIComponent(state.shareToken)}`
      );
      dlg.close();
      await loadAll();
    } catch (err) {
      document.getElementById("health-pill").textContent = `Error: ${err.message}`;
    } finally {
      submitBtn.disabled = false;
      submitBtn.textContent = origBtnText;
    }
  };
}

async function runSafe(fn) {
  try {
    await fn();
  } catch (err) {
    document.getElementById("health-pill").textContent = `Notice: ${err.message}`;
  }
}

function wireEvents() {
  document.getElementById("mode-traveler-btn").onclick = () => {
    document.getElementById("mode-traveler-btn").classList.add("active");
    document.getElementById("mode-demo-btn").classList.remove("active");
    document.getElementById("demo-drawer").classList.add("hidden");
  };
  document.getElementById("mode-demo-btn").onclick = () => {
    document.getElementById("mode-demo-btn").classList.add("active");
    document.getElementById("mode-traveler-btn").classList.remove("active");
    document.getElementById("demo-drawer").classList.remove("hidden");
  };

  document.getElementById("try-demo-btn").onclick = () => {
    state.selectedTripId = "trip-del-cnb-01";
    renderTripPills();
    renderCurrentTrip();
  };

  document.getElementById("in-regret").oninput = () => scheduleEvaluate({ source: "SENSITIVITY_PREFERENCE" });
  [
    ["in-delay", "v-delay", " min"],
    ["in-age", "v-age", " min old"],
    ["in-vis", "v-vis", " m"],
    ["in-layover", "v-layover", " min"],
    ["in-leg2-delay", "v-leg2-delay", " min"],
  ].forEach(([inId, valId, unit]) => {
    document.getElementById(inId).oninput = (e) => {
      document.getElementById(valId).textContent = `${e.target.value}${unit}`;
      scheduleEvaluate();
    };
  });
  ["in-platform", "in-mobility", "in-leg2-status"].forEach((id) => {
    document.getElementById(id).onchange = () => evaluateFromControls();
  });

  document.getElementById("speak-en-btn").onclick = () => speakBrief("en-IN");
  document.getElementById("speak-hi-btn").onclick = () => speakBrief("hi-IN");

  document.getElementById("whatsapp-btn").onclick = async () => {
    const t = currentTrip();
    const txt = t?.briefing?.whatsapp_text || document.getElementById("hero-headline").textContent;
    await navigator.clipboard?.writeText(txt).catch(() => {});
    const btn = document.getElementById("whatsapp-btn");
    btn.textContent = "Copied";
    setTimeout(() => { btn.textContent = "WhatsApp text"; }, 1600);
  };

  document.getElementById("blackout-btn").onclick = () => runSafe(async () => {
    const t = currentTrip();
    if (!t) return;
    await apiFetch(`/api/trips/${encodeURIComponent(t.trip_id)}/tick`, {
      method: "POST",
      body: JSON.stringify({ delta_min: 10 }),
    });
    await loadAll();
  });

  document.getElementById("ping-btn").onclick = () => runSafe(async () => {
    const t = currentTrip();
    if (!t) return;
    const pf = t.filter_diagnostics || {};
    const nextKm = Math.min(Number(t.total_km || 440), Number(pf.pos_mean_km || 200) + 18);
    await apiFetch(`/api/trips/${encodeURIComponent(t.trip_id)}/ping`, {
      method: "POST",
      body: JSON.stringify({ observed_km: nextKm }),
    });
    await loadAll();
  });

  document.getElementById("weather-btn").onclick = () => runSafe(async () => {
    const t = currentTrip();
    if (!t) return;
    const { weather } = await apiFetch(`/api/weather/${encodeURIComponent(t.junction_code || "CNB")}`);
    await apiFetch("/api/trips/evaluate", {
      method: "POST",
      body: JSON.stringify({ trip_id: t.trip_id, visibility_m: weather.visibility_m, source: `WEATHER:${weather.source}` }),
    });
    document.getElementById("weather-btn").textContent = `${weather.visibility_m}m (${weather.temperature_c}°C)`;
    await loadAll();
  });

  document.getElementById("sweep-btn").onclick = () => runSafe(async () => {
    await apiFetch("/api/eventbridge/sweep", { method: "POST" });
    await loadAll();
  });

  document.getElementById("replay-btn").onclick = () => runSafe(runFogReplay);
  document.getElementById("refresh-audit-btn").onclick = () => runSafe(loadAudit);

  const submitFeedback = async (caught) => {
    const t = currentTrip();
    if (!t) return;
    try {
      const res = await apiFetch(`/api/trips/${encodeURIComponent(t.trip_id)}/feedback`, {
        method: "POST",
        body: JSON.stringify({ caught }),
      });
      renderCalibration(res.calibration);
      document.getElementById("feedback-status").textContent =
        `Saved (${caught ? "Caught" : "Missed"}) to DynamoDB · ${res.calibration.total_outcomes} total calibrated journeys.`;
    } catch (err) {
      document.getElementById("feedback-status").textContent = `Could not save online: ${err.message}`;
    }
  };
  document.getElementById("fb-yes-btn").onclick = () => submitFeedback(true);
  document.getElementById("fb-no-btn").onclick = () => submitFeedback(false);

  const shareDlg = document.getElementById("share-dialog");
  document.getElementById("share-btn").onclick = () => {
    const t = currentTrip();
    if (!t) return;
    document.getElementById("share-card-body").textContent = t.briefing?.whatsapp_text || document.getElementById("hero-headline").textContent;
    shareDlg.showModal();
  };
  document.getElementById("close-share-btn").onclick = () => shareDlg.close();
  document.getElementById("copy-wa-modal-btn").onclick = async () => {
    const t = currentTrip();
    await navigator.clipboard?.writeText(t?.briefing?.whatsapp_text || "").catch(() => {});
  };
  document.getElementById("copy-share-btn").onclick = async () => {
    const t = currentTrip();
    const tok = t?.share_token ? `&token=${encodeURIComponent(t.share_token)}` : "";
    const shareUrl = `${window.location.origin}${window.location.pathname}?trip=${encodeURIComponent(state.selectedTripId)}${tok}`;
    await navigator.clipboard?.writeText(shareUrl).catch(() => {});
    const btn = document.getElementById("copy-share-btn");
    btn.textContent = "Copied";
    setTimeout(() => { btn.textContent = "Copy Link"; }, 1400);
  };

  const apiDlg = document.getElementById("api-dialog");
  document.getElementById("api-config-btn").onclick = () => {
    document.getElementById("api-base-input").value = state.apiBase;
    apiDlg.showModal();
  };
  document.getElementById("api-reset-btn").onclick = () => {
    localStorage.removeItem("fogline_api_base");
    state.apiBase = "";
    apiDlg.close();
    boot();
  };
  document.getElementById("api-dialog-form").onsubmit = () => {
    const val = document.getElementById("api-base-input").value.trim().replace(/\/$/, "");
    state.apiBase = val;
    if (val) localStorage.setItem("fogline_api_base", val);
    else localStorage.removeItem("fogline_api_base");
    boot();
  };

  wireWizard();
}

async function loadRuntimeConfig() {
  if (localStorage.getItem("fogline_api_base")) return;
  try {
    const res = await fetch("config.json", { cache: "no-store" });
    if (res.ok) {
      const cfg = await res.json();
      if (cfg && typeof cfg.apiBase === "string" && cfg.apiBase.trim()) {
        state.apiBase = cfg.apiBase.trim().replace(/\/$/, "");
      }
    }
  } catch (_) {}
}

async function boot() {
  registerPwa();
  await loadRuntimeConfig();
  await loadHealth();
  await loadAll();
  loadBacktestAndCalibration();
}

wireEvents();
boot();

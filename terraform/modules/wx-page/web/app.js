// wx-page front end — "Instrument at night".
//
// Live weather readout for wx.rg2.io. This module owns data fetching, the
// null-safe formatting rules, the temperature-driven accent, and the DOM
// render for the zones this build fills: hero, wind, the four metric tiles,
// and the station-health footer. map / goes / forecast / charts are styled
// shells that later builds wire up.
//
// Contract: payloads match wx.py's build_now()/map_statistics() output exactly
// (see mock/*.json). ?mock=1 swaps the API for the local fixtures so the page
// runs off `python3 -m http.server` with no backend.
//
// The map panel (radar animation + GOES underlay) has no mock fixture: in
// ?mock=1 (no backend at all) its fetches simply fail and the panel shows a
// quiet offline note instead of throwing — see initMapPanel().

import {
  loadManifest, buildTimeline, radarTemplate, coverageTemplate,
  goesIndexUrl, parseGoesIndex, frameAtOrBefore, Timeline,
  latestPastIndex, newestPastTime, nearestIndex,
} from "./radar.js";

const PARAMS = new URLSearchParams(location.search);
const MOCK = PARAMS.get("mock") === "1";
const REFRESH_MS = 15000;

const NOW_URL = MOCK ? "mock/now.json" : "/api/now";
const historyUrl = (span) => (MOCK ? `mock/history-${span}.json` : `/api/history?span=${span}`);

// ---- live state ---------------------------------------------------------
//
// The last full payload rendered by renderNow(). SSE ticks (or, in mock mode,
// the jitter interval) merge raw field deltas into this object's `live` map
// and re-render only the DOM the changed field owns; the 15 s poll replaces
// this wholesale via a fresh renderNow() call.
let lastPayload = null;

// Cumulative wind-needle rotation in degrees. Not mod-360: we track a running
// total so each new reading adds the shortest-path delta rather than jumping
// to the raw compass angle, which is what makes 359 -> 1 spin +2deg instead
// of snapping back -358deg the long way around.
let needleCumulativeDeg = null;

const LIVE_URL = "/api/live";
const RECONNECT_BASE_MS = 1000;
const RECONNECT_CAP_MS = 30000;
const QUICK_FAIL_THRESHOLD = 3;

let liveSource = null; // current EventSource (SSE mode only)
let reconnectTimer = null;
let reconnectBackoffMs = RECONNECT_BASE_MS;
let consecutiveErrors = 0;
let mockLiveTimer = null;

// ---- formatting -------------------------------------------------------------

// Null-safe number/string formatter — the one rule for every missing field.
// A non-finite or null/undefined value renders as an em dash, never "NaN".
export function fmt(v, digits = 0, unit = "") {
  if (v === null || v === undefined) return "—";
  if (typeof v === "number") {
    if (!Number.isFinite(v)) return "—";
    return v.toFixed(digits) + unit;
  }
  return String(v) + unit;
}

// Compact "time since" for stale badges: 12s, 4m, 2h, 1d.
function fmtAge(secs) {
  if (secs === null || secs === undefined || !Number.isFinite(secs)) return "";
  if (secs < 60) return `${Math.round(secs)}s`;
  if (secs < 3600) return `${Math.round(secs / 60)}m`;
  if (secs < 86400) return `${Math.round(secs / 3600)}h`;
  return `${Math.round(secs / 86400)}d`;
}

// Local HH:MM from unix seconds, null-safe.
function fmtClock(unix) {
  if (unix === null || unix === undefined || !Number.isFinite(unix)) return "—";
  return new Date(unix * 1000).toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" });
}

// HA condition slug -> a human word. Unknown slugs fall back to title-cased
// text so a new upstream condition still reads cleanly.
const CONDITION_LABELS = {
  "clear-night": "Clear",
  sunny: "Sunny",
  partlycloudy: "Partly Cloudy",
  cloudy: "Cloudy",
  fog: "Fog",
  hail: "Hail",
  lightning: "Thunder",
  "lightning-rainy": "Thunderstorms",
  pouring: "Pouring",
  rainy: "Rain",
  snowy: "Snow",
  "snowy-rainy": "Wintry Mix",
  windy: "Windy",
  "windy-variant": "Windy",
  exceptional: "Severe",
};

function conditionWord(cond) {
  if (!cond) return "—";
  if (CONDITION_LABELS[cond]) return CONDITION_LABELS[cond];
  return cond.replace(/[-_]+/g, " ").replace(/\b\w/g, (c) => c.toUpperCase());
}

// Dewpoint comfort band (°F). Thresholds from the design brief.
function comfortWord(dew) {
  if (dew === null || dew === undefined || !Number.isFinite(dew)) return "";
  if (dew <= 55) return "Dry";
  if (dew <= 62) return "Comfortable";
  if (dew <= 68) return "Sticky";
  return "Oppressive";
}

// ---- accent -----------------------------------------------------------------

// The page's single live color: derived from the current temperature, then
// bent by the sky condition. Cold reads deep blue, hot reads warm amber; rain
// pulls toward cyan, snow toward pale ice, fog/cloud desaturates. alpha < 1
// returns an hsla() for glows and tints.
export function accentHsl(tempF, cond, alpha = 1) {
  let h;
  let s = 65;
  let l = 68;
  if (tempF === null || tempF === undefined || !Number.isFinite(tempF)) {
    h = 210;
    s = 22;
    l = 62; // neutral slate when temperature is unknown
  } else {
    const f = Math.min(1, Math.max(0, (tempF - 10) / 85));
    h = 225 - f * 213;
  }
  const c = (cond || "").toLowerCase();
  if (/(pour|rain|lightning)/.test(c)) {
    h = 205;
    s = 70;
  } else if (/snow/.test(c)) {
    h = 210;
    s = 30;
    l = 80;
  } else if (/(fog|cloud)/.test(c)) {
    s = 25;
  }
  const hr = h.toFixed(1);
  return alpha >= 1 ? `hsl(${hr} ${s}% ${l}%)` : `hsla(${hr}, ${s}%, ${l}%, ${alpha})`;
}

// ---- data -------------------------------------------------------------------

export async function fetchNow() {
  const res = await fetch(NOW_URL, { cache: "no-store" });
  if (!res.ok) throw new Error(`GET ${NOW_URL} -> ${res.status}`);
  return res.json();
}

export async function fetchHistory(span = "24h") {
  const url = historyUrl(span);
  const res = await fetch(url, { cache: "no-store" });
  if (!res.ok) throw new Error(`GET ${url} -> ${res.status}`);
  return res.json();
}

// ---- DOM helpers ------------------------------------------------------------

const $ = (id) => document.getElementById(id);

function setText(id, text) {
  const el = $(id);
  if (el) el.textContent = text;
}

// Read a raw value / {v,age} entry out of a payload's live map. Shared by the
// full renderNow() pass and the targeted SSE/mock-jitter update path so both
// agree on what "the current value of a field" means.
function liveValue(payload, field) {
  const live = (payload && payload.live) || {};
  return live[field] ? live[field].v : null;
}

function liveEntry(payload, field) {
  const live = (payload && payload.live) || {};
  return live[field] || null;
}

function currentCond(payload) {
  const forecast = (payload && payload.forecast) || {};
  const hourly0 = (forecast.hourly && forecast.hourly[0]) || {};
  const daily0 = (forecast.daily && forecast.daily[0]) || {};
  return hourly0.cond || daily0.cond || null;
}

// Shortest-path cumulative rotation. `prev` is a running total (can exceed
// +/-360, that's the point); `deg` is the new raw compass angle in [0, 360).
// Returns the next running total such that the visual step from prev is the
// shortest of the two ways around the circle (never more than 180deg), so a
// needle reading 350 then 10 rotates +20, not -340.
export function nextCumulativeRotation(prev, deg) {
  if (deg === null || deg === undefined || !Number.isFinite(deg)) return prev;
  if (prev === null || prev === undefined) return deg;
  const prevMod = ((prev % 360) + 360) % 360;
  const delta = ((deg - prevMod + 540) % 360) - 180;
  return prev + delta;
}

// Render one live field into a target element, honoring staleness: a field
// whose value has gone null but still carries an age reads as an em dash,
// greyed, with an age badge — the reading is old, not gone.
function setLive(id, entry, digits, unit) {
  const el = $(id);
  if (!el) return;
  const v = entry ? entry.v : null;
  const age = entry ? entry.age : null;
  const stale = v === null && age !== null && age !== undefined;
  el.classList.toggle("is-stale", stale);
  if (stale) {
    el.innerHTML = `—<span class="age-badge">${fmtAge(age)}</span>`;
  } else {
    el.textContent = fmt(v, digits, unit);
  }
}

// ---- SVG bits ---------------------------------------------------------------

// Pressure tendency mark: rising / falling / steady, matched by substring
// against HA's free-text trend ("Rising Slowly" etc). Unknown -> a dot.
function trendArrowSvg(trend) {
  const t = (trend || "").toLowerCase();
  let d;
  if (t.includes("rising")) d = "M11 17 L11 5 M6 10 L11 5 L16 10";
  else if (t.includes("falling")) d = "M11 5 L11 17 M6 12 L11 17 L16 12";
  else if (t.includes("steady")) d = "M4 11 L18 11 M13 6 L18 11 L13 16";
  else return `<svg viewBox="0 0 22 22" class="trend" aria-hidden="true"><circle cx="11" cy="11" r="2"/></svg>`;
  return `<svg viewBox="0 0 22 22" class="trend" aria-hidden="true"><path d="${d}"/></svg>`;
}

// ---- render -----------------------------------------------------------------

export function renderNow(payload) {
  lastPayload = payload;

  const forecast = payload.forecast || {};
  const daily0 = (forecast.daily && forecast.daily[0]) || {};
  const cond = currentCond(payload);

  // Hero — temp/accent and wind needle go through the same updaters the SSE
  // live-tick path uses, so a full poll and a live tick never disagree about
  // how a temperature or a bearing turns into pixels.
  updateHeroTemp(payload);
  setText("hero-cond", conditionWord(cond));
  updateHeroFeels(payload);
  setText("hero-hilo", `${fmt(daily0.hi, 0, "°")} / ${fmt(daily0.lo, 0, "°")}`);
  updateSunrise(payload);
  updateSunset(payload);

  // Wind.
  updateWindSpeed(payload);
  updateWindGust(payload);
  updateWindCardinal(payload);
  updateNeedle(payload);

  // Rain tile.
  updateRainRate(payload);
  updateRainToday(payload);
  updateRainTotal(payload);

  // Pressure tile.
  updatePressure(payload);
  updatePressureDeriv(payload);
  updatePressureTrend(payload);

  // Humidity tile.
  updateHumidity(payload);
  updateDewpoint(payload);

  // UV + solar tile.
  updateUv(payload);
  updateSolar(payload);

  renderAlert(payload);
  renderStation(payload);

  const stampEl = $("footer-stamp");
  if (stampEl) stampEl.textContent = `Updated ${fmtClock(payload.generated_at)}`;
}

// ---- targeted field updaters -------------------------------------------
//
// Each function updates exactly the DOM a single live field owns. Used both
// by renderNow() (every field, every 15 s) and by the SSE/mock-jitter merge
// path (only the field(s) that just arrived, every tick).

function updateHeroTemp(payload) {
  const temp = liveValue(payload, "temperature_f");
  const cond = currentCond(payload);
  setText("hero-temp", fmt(temp, 1, "°"));
  const root = document.documentElement;
  root.style.setProperty("--accent", accentHsl(temp, cond, 1));
  root.style.setProperty("--accent-glow", accentHsl(temp, cond, 0.28));
  root.style.setProperty("--accent-dim", accentHsl(temp, cond, 0.14));
}

function updateHeroFeels(payload) {
  setLive("hero-feels", liveEntry(payload, "feels_like"), 0, "°");
}

function updateSunrise(payload) {
  setText("hero-sunrise", fmtClock(liveValue(payload, "sun_rise")));
}

function updateSunset(payload) {
  setText("hero-sunset", fmtClock(liveValue(payload, "sun_set")));
}

function updateWindSpeed(payload) {
  setLive("wind-speed", liveEntry(payload, "wind_speed_mph"), 1);
  updateGustPulse(payload);
}

function updateWindGust(payload) {
  setLive("wind-gust", liveEntry(payload, "wind_gust_mph"), 0, " mph");
  updateGustPulse(payload);
}

// Gust has no direction of its own, so it doesn't get a second needle — just
// a numeric readout plus a subtle pulse when gust is meaningfully ahead of
// sustained speed (a squall, not just gusty steady wind).
function updateGustPulse(payload) {
  const el = $("wind-gust");
  if (!el) return;
  const gust = liveValue(payload, "wind_gust_mph");
  const speed = liveValue(payload, "wind_speed_mph");
  const pulse = Number.isFinite(gust) && Number.isFinite(speed) && gust > speed + 8;
  el.classList.toggle("gust-pulse", pulse);
}

function updateWindCardinal(payload) {
  setLive("wind-cardinal", liveEntry(payload, "wind_cardinal"), 0);
}

function updateNeedle(payload) {
  const dir = liveValue(payload, "wind_dir_deg");
  const needle = $("wind-needle");
  if (!needle) return;
  if (dir === null || dir === undefined || !Number.isFinite(dir)) {
    needle.style.opacity = "0.25";
    return;
  }
  needle.style.opacity = "1";
  needleCumulativeDeg = nextCumulativeRotation(needleCumulativeDeg, dir);
  needle.style.transform = `rotate(${needleCumulativeDeg.toFixed(2)}deg)`;
}

function updateRainRate(payload) {
  setLive("rain-rate", liveEntry(payload, "rain_rate_in_hr"), 2);
}

function updateRainToday(payload) {
  setLive("rain-today", liveEntry(payload, "rain_today"), 2, " in");
}

function updateRainTotal(payload) {
  setLive("rain-total", liveEntry(payload, "rain_total"), 2, " in");
}

function updatePressure(payload) {
  setLive("pressure-value", liveEntry(payload, "pressure"), 2);
}

function updatePressureDeriv(payload) {
  setText("pressure-deriv", `${fmt(liveValue(payload, "pressure_deriv"), 2)} in/3h`);
}

function updatePressureTrend(payload) {
  const trend = liveValue(payload, "pressure_trend");
  setText("pressure-trend", trend || "—");
  const arrowSlot = $("pressure-arrow");
  if (arrowSlot) arrowSlot.innerHTML = trendArrowSvg(trend);
}

function updateHumidity(payload) {
  setLive("humidity-value", liveEntry(payload, "humidity"), 0, "%");
}

function updateDewpoint(payload) {
  setLive("dew-value", liveEntry(payload, "dewpoint"), 0, "°");
  setText("dew-comfort", comfortWord(liveValue(payload, "dewpoint")) || "—");
}

function updateUv(payload) {
  setLive("uv-value", liveEntry(payload, "uv_index"), 1);
}

function updateSolar(payload) {
  setLive("solar-value", liveEntry(payload, "solar_wm2"), 0, " W/m²");
  const solar = liveValue(payload, "solar_wm2");
  const ring = $("uv-ring");
  if (ring) {
    const frac = solar === null || solar === undefined ? 0 : Math.min(1, Math.max(0, solar / 1000));
    ring.style.setProperty("--deg", `${(frac * 360).toFixed(1)}deg`);
  }
}

// Station-health chips are a single small innerHTML rebuild — cheap enough
// that any of their five fields arriving just redraws the whole chip row.
function updateStationChips(payload) {
  renderStation(payload);
}

// field name (as it arrives, raw, off SSE or the mock jitter) -> updater.
// Anything not in this table is still captured in payload.live (so the next
// full renderNow() picks it up) but has no dedicated tile to touch live.
const LIVE_FIELD_HANDLERS = {
  temperature_f: updateHeroTemp,
  feels_like: updateHeroFeels,
  sun_rise: updateSunrise,
  sun_set: updateSunset,
  wind_speed_mph: updateWindSpeed,
  wind_gust_mph: updateWindGust,
  wind_cardinal: updateWindCardinal,
  wind_dir_deg: updateNeedle,
  rain_rate_in_hr: updateRainRate,
  rain_today: updateRainToday,
  rain_total: updateRainTotal,
  pressure: updatePressure,
  pressure_deriv: updatePressureDeriv,
  pressure_trend: updatePressureTrend,
  humidity: updateHumidity,
  dewpoint: updateDewpoint,
  uv_index: updateUv,
  solar_wm2: updateSolar,
  packets_per_min: updateStationChips,
  missed_ratio: updateStationChips,
  fhss_locked: updateStationChips,
  battery_low: updateStationChips,
  last_packet_epoch: updateStationChips,
};

// Merge a dict of raw field -> value (an SSE tick's payload, or a mock jitter
// step) into lastPayload.live as fresh {v, age: 0} entries, then re-render
// only the DOM each touched field owns. Ignored until the first renderNow()
// has established a base payload to merge into.
function mergeLive(fields) {
  if (!lastPayload) return;
  if (!lastPayload.live) lastPayload.live = {};
  const touched = Object.keys(fields);
  for (const key of touched) {
    lastPayload.live[key] = { v: fields[key], age: 0 };
  }
  for (const key of touched) {
    const handler = LIVE_FIELD_HANDLERS[key];
    if (handler) handler(lastPayload);
  }
}

function renderAlert(payload) {
  const ribbon = $("alert-ribbon");
  if (!ribbon) return;
  const alert = payload.alert;
  ribbon.textContent = ""; // clear previous render
  if (alert && typeof alert === "object") {
    ribbon.classList.remove("hidden");
    // Upstream alert text is external input — build nodes and assign via
    // textContent so it can never be parsed as HTML.
    const event = document.createElement("span");
    event.className = "alert-ribbon__event";
    event.textContent = alert.event || "Weather Alert";
    ribbon.appendChild(event);
    if (alert.text) {
      const text = document.createElement("span");
      text.className = "alert-ribbon__text";
      text.textContent = alert.text;
      ribbon.appendChild(text);
    }
  } else {
    ribbon.classList.add("hidden");
  }
}

// Station-health chips. Each chip is ok (grey) or alert (amber) by the same
// thresholds as the Lovelace build; a stale reading greys out with an age.
function renderStation(payload) {
  const wrap = $("station-chips");
  if (!wrap) return;
  const live = payload.live || {};
  const get = (f) => live[f] || { v: null, age: null };

  const chips = [];

  // Packets per minute — starved link below 15.
  const pkts = get("packets_per_min");
  chips.push(chip("Packets", pktsLabel(pkts), pkts.v !== null && pkts.v < 15, pkts));

  // Missed ratio — noisy link above 5%.
  const missed = get("missed_ratio");
  const missedPct = missed.v === null ? null : missed.v * 100;
  chips.push(
    chip("Missed", missed.v === null ? "—" : `${missedPct.toFixed(1)}%`, missedPct !== null && missedPct > 5, missed)
  );

  // FHSS radio lock.
  const fhss = get("fhss_locked");
  chips.push(chip("FHSS", fhss.v === null ? "—" : fhss.v ? "Locked" : "Unlocked", fhss.v === false, fhss));

  // Battery: off=OK, on=low, missing=unknown (both non-OK states alert).
  const bat = get("battery_low");
  let batText;
  let batAlert;
  if (bat.v === true) {
    batText = "Battery low";
    batAlert = true;
  } else if (bat.v === false) {
    batText = "Battery OK";
    batAlert = false;
  } else {
    batText = "Battery —";
    batAlert = true;
  }
  chips.push(chip("Power", batText, batAlert, bat, /*hideLabel=*/ true));

  // Packet age — derived from last_packet_epoch vs generated_at.
  const lastPkt = get("last_packet_epoch");
  let ageSec = null;
  if (lastPkt.v !== null && lastPkt.v !== undefined && Number.isFinite(payload.generated_at)) {
    ageSec = payload.generated_at - lastPkt.v;
  }
  chips.push(chip("Last packet", ageSec === null ? "—" : fmtAge(ageSec), ageSec !== null && ageSec > 300, lastPkt));

  wrap.innerHTML = chips.join("");
}

function pktsLabel(entry) {
  if (entry.v === null || entry.v === undefined) return "—";
  return `${entry.v}/min`;
}

function chip(label, value, isAlert, entry, hideLabel = false) {
  const stale = entry && entry.v === null && entry.age !== null && entry.age !== undefined;
  const cls = ["chip"];
  if (stale) cls.push("chip--stale");
  else if (isAlert) cls.push("chip--alert");
  const badge = stale ? `<span class="age-badge">${fmtAge(entry.age)}</span>` : "";
  const labelHtml = hideLabel ? "" : `<span class="chip__label">${label}</span>`;
  return `<span class="${cls.join(" ")}">${labelHtml}<span class="chip__value">${value}</span>${badge}</span>`;
}

// ---- live wiring -------------------------------------------------------
//
// Real mode: a persistent EventSource against /api/live. The browser's own
// auto-reconnect handles an isolated blip, but a run of errors without an
// intervening successful open means the endpoint is actually down — that's
// the "terminal failure" case we take over: close the source ourselves and
// reconnect on a jittered exponential backoff (1 s -> 30 s cap), so we don't
// hammer a downed server on the browser's fixed retry cadence. Backoff and
// the failure count both reset the moment a connection actually opens.
//
// Mock mode: no network at all — a 2 s interval jitters a few fields through
// the exact same mergeLive() path so the live behavior is exercised locally.

function scheduleReconnect() {
  if (reconnectTimer !== null) return;
  const jitter = reconnectBackoffMs * (Math.random() * 0.3);
  const delay = Math.min(reconnectBackoffMs, RECONNECT_CAP_MS) + jitter;
  reconnectTimer = setTimeout(() => {
    reconnectTimer = null;
    connectLive();
  }, delay);
  reconnectBackoffMs = Math.min(reconnectBackoffMs * 2, RECONNECT_CAP_MS);
}

function connectLive() {
  if (liveSource) {
    liveSource.close();
    liveSource = null;
  }
  const source = new EventSource(LIVE_URL);
  liveSource = source;

  source.onopen = () => {
    consecutiveErrors = 0;
    reconnectBackoffMs = RECONNECT_BASE_MS;
  };

  source.onmessage = (evt) => {
    try {
      mergeLive(JSON.parse(evt.data));
    } catch (err) {
      console.error("wx: bad /api/live payload", err);
    }
  };

  source.onerror = () => {
    consecutiveErrors += 1;
    if (consecutiveErrors >= QUICK_FAIL_THRESHOLD) {
      consecutiveErrors = 0;
      if (liveSource === source) {
        source.close();
        liveSource = null;
      }
      scheduleReconnect();
    }
    // Below the threshold: an isolated blip. Let the EventSource's own
    // auto-reconnect take its shot before we intervene.
  };
}

function startMockLive() {
  let temp = liveValue(lastPayload, "temperature_f");
  if (!Number.isFinite(temp)) temp = 70;
  let dir = liveValue(lastPayload, "wind_dir_deg");
  if (!Number.isFinite(dir)) dir = 0;

  mockLiveTimer = setInterval(() => {
    temp += Math.random() * 0.6 - 0.3;
    dir = (((dir + (Math.random() * 30 - 15)) % 360) + 360) % 360;
    const speed = Math.random() * 6;
    mergeLive({
      temperature_f: Number(temp.toFixed(1)),
      wind_dir_deg: Number(dir.toFixed(1)),
      wind_speed_mph: Number(speed.toFixed(1)),
    });
  }, 2000);
}

export function startLive() {
  if (MOCK) {
    startMockLive();
    return;
  }
  connectLive();
}

// ---- map panel: radar animation + local GOES underlay -----------------------
//
// STATION is the map's fixed center (no basemap tiles offline — the coverage
// tile layer + the GOES underlay carry the geography, over the --sky token).
// Radar/GOES tile+overlay layers are all created once per frame with opacity
// 0 and only ever have their opacity toggled per animation tick (the LibreWXR
// clients' preload pattern — avoids the tile flash a create/destroy cycle
// causes). radar.js (imported above) owns the data model; this module only
// owns the DOM/Leaflet wiring and the small pieces of pure logic below.

const STATION = [37.3, -89.52];
const RADAR_ZOOM = 8;
const PAST_FRAME_COUNT = 6;
const FRAME_CADENCE_MS = 500;
const MAP_REFRESH_MS = 60000; // manifest + GOES index re-pull cadence
const RADAR_OPACITY = 0.85;
const GOES_OPACITY = 0.75;
const COVERAGE_OPACITY = 0.35;

// Last N observed frames + every nowcast frame, in time order (buildTimeline()
// already returns past+nowcast merged and sorted, so past/nowcast frames are
// pulled out and recombined rather than re-sorted).
export function selectRadarFrames(timeline, pastCount = PAST_FRAME_COUNT) {
  const frames = timeline || [];
  const past = frames.filter((f) => f.kind === "past");
  const nowcast = frames.filter((f) => f.kind === "nowcast");
  return [...past.slice(-pastCount), ...nowcast];
}

// The GOES index's frame urls arrive as bare `/api/goes/...` paths (same as
// the goes-archive host serves them); our nginx only proxies them same-origin
// under `/goes/`, so the client has to add that prefix itself.
export function prefixGoesUrl(url) {
  if (!url) return url;
  return url.startsWith("/goes") ? url : `/goes${url}`;
}

// The GOES frame that should render under the current radar frame: newest
// frame at-or-before the radar time (radar.js's frameAtOrBefore) — thin
// re-export so this module's own logic (and its tests) has one name for "the
// nearest GOES frame for this radar time" without duplicating the algorithm.
export function nearestGoesFrame(frames, radarTime) {
  return frameAtOrBefore(frames, radarTime);
}

// HH:MM local for an observed frame; "+N min" for a nowcast frame, relative to
// the newest observed (past) frame's time — the nowcast tail has no clock
// time of its own, only an offset from "now". A nowcast frame with no observed
// reference (a nowcast-only manifest) reads "+? min", never a fake clock time.
export function radarFrameLabel(frame, latestPastTime) {
  if (!frame) return "—";
  if (frame.kind === "nowcast") {
    if (!Number.isFinite(latestPastTime)) return "+? min";
    const mins = Math.round((frame.time - latestPastTime) / 60);
    return `+${mins} min`;
  }
  return new Date(frame.time * 1000).toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" });
}

// Where the scrubber lands after a manifest refresh: the frame nearest the
// user's previous spot (indices shift as old frames age out — match by time,
// not index), falling back to the newest observed frame on a fresh start.
export function scrubIndexAfterRefresh(frames, wasTime) {
  if (wasTime !== null && wasTime !== undefined) {
    const i = nearestIndex(frames, wasTime);
    if (i >= 0) return i;
  }
  return latestPastIndex(frames);
}

let map = null;
let mapTimeline = null; // Timeline over selectRadarFrames() output
let mapPlaying = false;
let mapTimer = null;
let radarLayersByTime = null; // frame.time -> L.TileLayer
let goesOverlaysByKey = null; // "layerId:frameTime" -> L.ImageOverlay
let goesIndex = { bounds: null, layers: [] };
let goesLayerId = "";

function setMapNote(msg) {
  const note = $("map-note");
  if (!note) return;
  if (msg) {
    note.textContent = msg;
    note.classList.remove("hidden");
  } else {
    note.textContent = "";
    note.classList.add("hidden");
  }
}

function buildMap() {
  if (typeof L === "undefined") return null;
  const canvas = $("map-canvas");
  if (!canvas) return null;
  const coarsePointer = typeof window !== "undefined" && typeof window.matchMedia === "function"
    && window.matchMedia("(pointer: coarse)").matches;
  const m = L.map(canvas, {
    center: STATION,
    zoom: RADAR_ZOOM,
    // Zoom is deliberately locked to a 3-step band: every radar frame keeps a
    // preloaded tile layer alive (the anti-flash pattern above), so each zoom
    // level change refetches tiles for ~10-12 layers at once. Bounding zoom to
    // RADAR_ZOOM±1 caps that amplification while keeping a little
    // pinch/scroll interactivity.
    minZoom: RADAR_ZOOM - 1,
    maxZoom: RADAR_ZOOM + 1,
    zoomControl: false,
    attributionControl: false,
  });
  if (!coarsePointer) L.control.zoom({ position: "topright" }).addTo(m);
  m.createPane("cov");
  m.getPane("cov").style.zIndex = 330;
  m.createPane("goes");
  m.getPane("goes").style.zIndex = 345; // under radar
  m.createPane("radar");
  m.getPane("radar").style.zIndex = 350;
  L.tileLayer(coverageTemplate(), { pane: "cov", opacity: COVERAGE_OPACITY }).addTo(m);
  return m;
}

function radarLayerFor(frame) {
  if (radarLayersByTime.has(frame.time)) return radarLayersByTime.get(frame.time);
  const layer = L.tileLayer(radarTemplate(frame.time, { size: 256 }), {
    pane: "radar",
    opacity: 0,
    tileSize: 256,
  });
  layer.addTo(map);
  radarLayersByTime.set(frame.time, layer);
  return layer;
}

function goesOverlayFor(frame) {
  const key = `${goesLayerId}:${frame.t}`;
  if (goesOverlaysByKey.has(key)) return goesOverlaysByKey.get(key);
  const overlay = L.imageOverlay(prefixGoesUrl(frame.url), goesIndex.bounds, {
    pane: "goes",
    opacity: 0,
    interactive: false,
  });
  overlay.addTo(map);
  goesOverlaysByKey.set(key, overlay);
  return overlay;
}

function clearGoesOverlays() {
  goesOverlaysByKey.forEach((ov) => {
    if (map.hasLayer(ov)) map.removeLayer(ov);
  });
  goesOverlaysByKey.clear();
}

function updateGoesForTime(radarTime) {
  const spec = goesIndex.layers.find((l) => l.id === goesLayerId);
  if (!spec || !goesIndex.bounds) return;
  const best = nearestGoesFrame(spec.frames, radarTime);
  spec.frames.forEach((f) => {
    const overlay = goesOverlayFor(f);
    overlay.setOpacity(best && f.t === best.t ? GOES_OPACITY : 0);
  });
}

function renderMapFrame() {
  if (!mapTimeline) return;
  const cur = mapTimeline.current;
  if (!cur) return;
  mapTimeline.frames.forEach((f) => {
    radarLayerFor(f).setOpacity(f.time === cur.time ? RADAR_OPACITY : 0);
  });
  const scrub = $("map-scrub");
  if (scrub) scrub.value = String(mapTimeline.i);
  setText("map-time", radarFrameLabel(cur, newestPastTime(mapTimeline.frames)));
  if (goesLayerId) updateGoesForTime(cur.time);
}

function stepFrame(i) {
  if (!mapTimeline) return;
  mapTimeline.setIndex(i);
  renderMapFrame();
}

function pauseMap() {
  mapPlaying = false;
  clearInterval(mapTimer);
  mapTimer = null;
  const btn = $("map-play");
  if (btn) {
    btn.textContent = "▶"; // ▶
    btn.setAttribute("aria-label", "Play radar animation");
  }
}

function playMap() {
  if (!mapTimeline || !mapTimeline.frames.length) return;
  mapPlaying = true;
  const btn = $("map-play");
  if (btn) {
    btn.textContent = "❚❚"; // ❚❚
    btn.setAttribute("aria-label", "Pause radar animation");
  }
  clearInterval(mapTimer);
  mapTimer = setInterval(() => {
    stepFrame((mapTimeline.i + 1) % mapTimeline.frames.length);
  }, FRAME_CADENCE_MS);
}

function rebuildGoesSelect() {
  const sel = $("map-goes");
  if (!sel) return;
  sel.textContent = "";
  const off = document.createElement("option");
  off.value = "";
  off.textContent = "GOES: Off";
  sel.appendChild(off);
  goesIndex.layers.forEach((l) => {
    const opt = document.createElement("option");
    opt.value = l.id;
    opt.textContent = l.label;
    sel.appendChild(opt);
  });
  sel.value = goesLayerId;
}

// Initial load and the 60 s refresh share this: pull the manifest, rebuild the
// timeline when it actually changed, dispose the replaced tile layers (so
// refreshes never accumulate layers), and land the scrubber on the frame
// nearest the user's previous spot. A running animation keeps running — the
// play interval reads mapTimeline afresh each tick.
async function loadRadarFrames() {
  const manifest = await loadManifest();
  const frames = selectRadarFrames(buildTimeline(manifest));
  if (!frames.length) {
    if (!mapTimeline) throw new Error("radar manifest has no frames");
    return; // keep the old frames rather than blanking a working map
  }
  const old = mapTimeline ? mapTimeline.frames : [];
  const changed = !old.length
    || frames.length !== old.length
    || frames[frames.length - 1].time !== old[old.length - 1].time
    || newestPastTime(frames) !== newestPastTime(old);
  if (!changed) return;
  const wasTime = mapTimeline && mapTimeline.current ? mapTimeline.current.time : null;
  radarLayersByTime.forEach((layer) => {
    if (map.hasLayer(layer)) map.removeLayer(layer);
  });
  radarLayersByTime.clear();
  mapTimeline = new Timeline(frames);
  const scrub = $("map-scrub");
  if (scrub) scrub.max = String(frames.length - 1);
  mapTimeline.setIndex(scrubIndexAfterRefresh(frames, wasTime));
  renderMapFrame();
}

async function loadGoesIndex() {
  const res = await fetch(goesIndexUrl({ base: "/goes" }), { cache: "no-store" });
  if (!res.ok) throw new Error(`goes index ${res.status}`);
  goesIndex = parseGoesIndex(await res.json());
  // Drop overlays for frames that aged out of the new index so periodic
  // refreshes don't accumulate dead image layers on the map.
  const valid = new Set();
  goesIndex.layers.forEach((l) => l.frames.forEach((f) => valid.add(`${l.id}:${f.t}`)));
  goesOverlaysByKey.forEach((ov, key) => {
    if (!valid.has(key)) {
      if (map.hasLayer(ov)) map.removeLayer(ov);
      goesOverlaysByKey.delete(key);
    }
  });
  if (goesLayerId && !goesIndex.layers.some((l) => l.id === goesLayerId)) goesLayerId = "";
  rebuildGoesSelect();
  if (goesLayerId && mapTimeline && mapTimeline.current) updateGoesForTime(mapTimeline.current.time);
}

async function initMapPanel() {
  map = buildMap();
  if (!map) return;
  radarLayersByTime = new Map();
  goesOverlaysByKey = new Map();

  const playBtn = $("map-play");
  if (playBtn) playBtn.onclick = () => (mapPlaying ? pauseMap() : playMap());

  const scrub = $("map-scrub");
  if (scrub) {
    scrub.oninput = (e) => {
      pauseMap();
      stepFrame(+e.target.value);
    };
  }

  const goesSel = $("map-goes");
  if (goesSel) {
    goesSel.onchange = (e) => {
      goesLayerId = e.target.value;
      clearGoesOverlays();
      if (goesLayerId && mapTimeline && mapTimeline.current) updateGoesForTime(mapTimeline.current.time);
    };
  }

  try {
    await loadRadarFrames();
    setMapNote(null);
  } catch (err) {
    console.error("wx: radar manifest failed", err);
    setMapNote("Sources offline locally.");
  }

  // GOES is a best-effort underlay: its own failure doesn't block the radar
  // animation and only surfaces the shared note if radar has nothing either.
  try {
    await loadGoesIndex();
  } catch (err) {
    console.error("wx: GOES index failed", err);
    if (!mapTimeline) setMapNote("Sources offline locally.");
  }

  // 60 s refresh, mirroring the reference radar client: new frames slide in
  // as old ones age out, the scrub/play position is preserved by time (not
  // index), and a failed pull just keeps what's already on screen. Also how
  // the panel recovers if the very first load failed.
  setInterval(async () => {
    try {
      await loadRadarFrames();
      if (mapTimeline) setMapNote(null);
    } catch (err) {
      /* keep the old frames */
    }
    try {
      await loadGoesIndex();
    } catch (err) {
      /* keep the previous index */
    }
  }, MAP_REFRESH_MS);
}

// ---- boot -------------------------------------------------------------------

async function tick() {
  try {
    const payload = await fetchNow();
    renderNow(payload);
    document.body.classList.remove("is-offline");
  } catch (err) {
    console.error("wx: /api/now failed", err);
    document.body.classList.add("is-offline");
  }
}

if (typeof document !== "undefined") {
  window.addEventListener("DOMContentLoaded", () => {
    tick();
    setInterval(tick, REFRESH_MS);
    startLive();
    initMapPanel();
  });
}

// wx-page front end — "Instrument at night".
//
// Live weather readout for wx.rg2.io. This module owns data fetching, the
// null-safe formatting rules, the temperature-driven accent, and the DOM
// render for the zones this build fills: hero, wind, the four metric tiles,
// the station-health footer, the radar/GOES map, the 12h/7d forecast strip,
// and the hand-rolled SVG history charts. goes (satellite card) is still a
// styled shell a later build wires up.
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

// HA condition slug -> one of the sprite's 8 glyph ids (see the <symbol>
// set in index.html). Anything not listed here — an unrecognized slug, or
// no condition at all — falls back to "cloudy", never a broken <use> ref.
const CONDITION_GLYPH = {
  sunny: "sunny",
  "clear-night": "clear-night",
  partlycloudy: "partly",
  cloudy: "cloudy",
  fog: "fog",
  hail: "pouring",
  lightning: "lightning",
  "lightning-rainy": "lightning",
  pouring: "pouring",
  rainy: "rainy",
  snowy: "snowy",
  "snowy-rainy": "snowy",
  windy: "cloudy",
  "windy-variant": "cloudy",
  exceptional: "cloudy",
};

export function conditionGlyphId(cond) {
  return CONDITION_GLYPH[cond] || "cloudy";
}

// Small inline <svg><use> referencing the sprite defined once in
// index.html. Built as a string (not a DOM node) because both the hourly
// and daily strips are assembled through innerHTML, matching the rest of
// this file's chip/station-row rendering.
function glyphSvg(cond, extraClass) {
  return (
    `<svg class="glyph ${extraClass}" viewBox="0 0 24 24" aria-hidden="true">` +
    `<use href="#icon-${conditionGlyphId(cond)}"/></svg>`
  );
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

// ---- forecast strip ----------------------------------------------------

const WEEKDAY_ABBR = ["Sun", "Mon", "Tue", "Wed", "Thu", "Fri", "Sat"];
const HOURLY_COLS = 12;
const DAILY_ROWS = 7;

// "3p" / "12a" — a compact local hour label for the hourly strip. Written
// by hand rather than via toLocaleTimeString/Intl so it's deterministic
// under Node's test harness and reads at a glance in the strip's narrow
// columns.
function fmtHourLabel(unix) {
  if (unix === null || unix === undefined || !Number.isFinite(unix)) return "—";
  const d = new Date(unix * 1000);
  let h = d.getHours();
  const suffix = h >= 12 ? "p" : "a";
  h %= 12;
  if (h === 0) h = 12;
  return `${h}${suffix}`;
}

function fmtWeekday(unix) {
  if (unix === null || unix === undefined || !Number.isFinite(unix)) return "—";
  return WEEKDAY_ABBR[new Date(unix * 1000).getDay()];
}

// The 12-hour strip: hour label, condition glyph, temp, precip% (rain-cyan
// above 0, faint otherwise). Always renders exactly HOURLY_COLS cells —
// missing entries (a short or absent forecast.hourly) render as em-dash
// placeholders rather than shrinking the strip.
function renderHourly(hourly) {
  const wrap = $("forecast-hourly");
  if (!wrap) return;
  const cells = [];
  for (let i = 0; i < HOURLY_COLS; i += 1) {
    const h = hourly[i] || {};
    const precip = Number.isFinite(h.precip_pct) ? h.precip_pct : null;
    const wet = precip !== null && precip > 0;
    cells.push(
      `<div class="hourly__cell">` +
        `<span class="hourly__hour">${fmtHourLabel(h.t)}</span>` +
        glyphSvg(h.cond, "hourly__glyph") +
        `<span class="hourly__temp">${fmt(h.temp, 0, "°")}</span>` +
        `<span class="hourly__precip ${wet ? "is-wet" : "faint"}">${precip === null ? "—" : precip.toFixed(0) + "%"}</span>` +
        `</div>`
    );
  }
  wrap.innerHTML = cells.join("");
}

// The 7-day row: weekday, glyph, a mini vertical hi/lo range bar sharing one
// scale across all 7 days (so a cool day's bar visibly sits lower than a hot
// day's, not just a same-size bar with different numbers next to it), and
// the hi/lo numerals. A degenerate week (every hi/lo identical, or fewer
// than two data points) draws a full-height bar rather than dividing by a
// zero span.
function renderDaily(daily) {
  const wrap = $("forecast-daily");
  if (!wrap) return;
  const his = daily.map((d) => d && d.hi).filter((v) => Number.isFinite(v));
  const los = daily.map((d) => d && d.lo).filter((v) => Number.isFinite(v));
  const weekMax = his.length ? Math.max(...his) : null;
  const weekMin = los.length ? Math.min(...los) : null;
  const span = weekMax !== null && weekMin !== null ? weekMax - weekMin : 0;

  const cells = [];
  for (let i = 0; i < DAILY_ROWS; i += 1) {
    const d = daily[i] || {};
    const hi = Number.isFinite(d.hi) ? d.hi : null;
    const lo = Number.isFinite(d.lo) ? d.lo : null;
    let top = 0;
    let height = 0;
    if (hi !== null && lo !== null) {
      if (weekMax !== null && weekMin !== null && span > 0) {
        top = ((weekMax - hi) / span) * 100;
        height = ((hi - lo) / span) * 100;
      } else {
        height = 100;
      }
    }
    cells.push(
      `<div class="daily__cell">` +
        `<span class="daily__day">${fmtWeekday(d.t)}</span>` +
        glyphSvg(d.cond, "daily__glyph") +
        `<span class="daily__bar-track"><span class="daily__bar" style="top:${top.toFixed(1)}%;height:${height.toFixed(1)}%"></span></span>` +
        `<span class="daily__hi">${fmt(hi, 0, "°")}</span>` +
        `<span class="daily__lo faint">${fmt(lo, 0, "°")}</span>` +
        `</div>`
    );
  }
  wrap.innerHTML = cells.join("");
}

// payload.forecast may be entirely absent (both renderHourly/renderDaily
// default to [] and render placeholder cells) or any individual field
// within an entry may be null — every formatter above is already null-safe.
export function renderForecast(fc) {
  const forecast = fc || {};
  renderHourly(forecast.hourly || []);
  renderDaily(forecast.daily || []);
}

// ---- render -----------------------------------------------------------------

export function renderNow(payload) {
  lastPayload = payload;

  const forecast = payload.forecast || {};
  const daily0 = (forecast.daily && forecast.daily[0]) || {};
  const cond = currentCond(payload);

  renderForecast(forecast);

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
  renderGoes(payload);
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

// ---- GOES card ----------------------------------------------------------
//
// `payload.goes` is `{age_sec: int|None, url: str|None}`: metadata for the
// latest self-received full-disk image, served through the same nginx
// `/goes/` proxy the map underlay uses. The url may arrive as a bare service
// path (prefix `/goes`, same as the map's wxlayer frames) or already
// absolute (`https://goes.rg2.io/...`, used verbatim).

const GOES_REFRESH_MS = 300000; // force a re-pull every 5 min even if the url is unchanged
let goesImgUrl = null; // last prefixed url handed to the <img> (sans cache-bust)
let goesBustAt = 0; // Date.now() of the last cache-bust

// Resolve a raw goes url to something the <img> can load: absolute http(s)
// urls pass through; a bare service path gets the `/goes` proxy prefix,
// never doubled. Falsy input -> null (no image available).
export function goesCardUrl(url) {
  if (!url) return null;
  if (/^https?:\/\//i.test(url)) return url;
  return url.startsWith("/goes") ? url : `/goes${url}`;
}

// Append a cache-busting `t=` param so a fresh poll (or the 5 min refresh)
// re-fetches an image the service overwrote at the same path.
function withCacheBust(url, t) {
  return `${url}${url.includes("?") ? "&" : "?"}t=${t}`;
}

// Wires the <img>'s load/error handlers once at boot: a failed load swaps to
// the quiet placeholder rather than showing the browser's broken-image icon.
export function initGoesCard() {
  const img = $("goes-img");
  const placeholder = $("goes-placeholder");
  if (!img) return;
  img.onload = () => {
    img.classList.remove("hidden");
    if (placeholder) placeholder.classList.add("hidden");
  };
  img.onerror = () => {
    img.classList.add("hidden");
    if (placeholder) placeholder.classList.remove("hidden");
  };
}

export function renderGoes(payload) {
  const caption = $("goes-caption");
  const img = $("goes-img");
  const placeholder = $("goes-placeholder");
  const goes = (payload && payload.goes) || null;
  const age = goes ? goes.age_sec : null;
  const url = goes ? goesCardUrl(goes.url) : null;

  if (caption) {
    const ageStr = fmtAge(age);
    caption.textContent = ageStr ? `GOES-19 · ${ageStr} old` : "GOES-19";
  }

  if (!img) return;
  if (!url) {
    img.removeAttribute("src");
    img.classList.add("hidden");
    if (placeholder) placeholder.classList.remove("hidden");
    goesImgUrl = null;
    return;
  }

  // Re-fetch when the url changes, or on the periodic refresh (renderNow runs
  // every 15 s, so a >=5 min gap since the last bust triggers a fresh pull).
  const now = Date.now();
  if (url !== goesImgUrl || now - goesBustAt >= GOES_REFRESH_MS) {
    goesImgUrl = url;
    goesBustAt = now;
    img.src = withCacheBust(url, now);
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

// Whether the ribbon was visible on the previous render — drives the
// "pulse once on first appearance" behavior: the entrance animation is
// re-armed only on a hidden -> shown transition, never on a re-render that
// leaves an already-visible alert in place.
let alertVisible = false;

// An /api/now `alert` can be non-null yet carry no usable content (upstream
// noise): a null/empty event AND null/empty text is suppressed entirely — an
// empty red banner reads as a false alarm. Event-only or text-only renders.
export function renderAlert(payload) {
  const ribbon = $("alert-ribbon");
  if (!ribbon) return;
  const alert = payload.alert;
  const event = alert && typeof alert === "object" && alert.event ? String(alert.event).trim() : "";
  const text = alert && typeof alert === "object" && alert.text ? String(alert.text).trim() : "";

  ribbon.textContent = ""; // clear previous render

  if (!event && !text) {
    ribbon.classList.add("hidden");
    ribbon.classList.remove("alert-ribbon--enter");
    ribbon.removeAttribute("title");
    alertVisible = false;
    return;
  }

  const wasVisible = alertVisible;
  ribbon.classList.remove("hidden");
  // Full text lives in the title attr; the visible text is single-line
  // ellipsis (CSS), so the whole message is still reachable on hover.
  if (text) ribbon.setAttribute("title", text);
  else ribbon.removeAttribute("title");

  // Upstream alert text is external input — build nodes and assign via
  // textContent so it can never be parsed as HTML.
  if (event) {
    const eventEl = document.createElement("span");
    eventEl.className = "alert-ribbon__event";
    eventEl.textContent = event;
    ribbon.appendChild(eventEl);
  }
  if (text) {
    const textEl = document.createElement("span");
    textEl.className = "alert-ribbon__text";
    textEl.textContent = text;
    ribbon.appendChild(textEl);
  }

  // Re-arm the entrance pulse only when the ribbon first appears.
  ribbon.classList.toggle("alert-ribbon--enter", !wasVisible);
  alertVisible = true;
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

  // FHSS radio lock: locked=OK, unlocked=alert, missing=unknown. Both non-OK
  // states alert amber — same missing-is-amber rule as the battery chip.
  const fhss = get("fhss_locked");
  let fhssText;
  let fhssAlert;
  if (fhss.v === true) {
    fhssText = "Locked";
    fhssAlert = false;
  } else if (fhss.v === false) {
    fhssText = "Unlocked";
    fhssAlert = true;
  } else {
    fhssText = "—";
    fhssAlert = true;
  }
  chips.push(chip("FHSS", fhssText, fhssAlert, fhss));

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
    // SSE can push last_packet_epoch fresher than the cached generated_at;
    // clamp so the chip never reads a negative age.
    ageSec = Math.max(0, payload.generated_at - lastPkt.v);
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

// ---- history charts -----------------------------------------------------
//
// svgLine() hand-rolls a small multiples chart's *plot only*: viewBox
// 0 0 100 36, preserveAspectRatio="none" so CSS can size the rendered box to
// any aspect ratio, every coordinate computed straight from the data — no
// charting library. It draws paths ONLY, never <text>: a nested SVG's
// <text> stretches non-uniformly under preserveAspectRatio="none" (the box
// is wide and short), which is what read to the operator as huge,
// overlapping axis labels — a rendering-geometry bug the DOM shim can't
// see, since it doesn't model SVG scaling at all. Axis labels are HTML
// instead: buildChartCard() composes the bare svg with an absolutely-
// positioned y max/min pair (in the plot's wrapper) and an HTML x-label
// strip below it, both positioned from the same timeDomain/xFor math the
// plotted paths use — real pixels, no scaling, so a label is exactly the
// size CSS says it is.

const SVG_NS = "http://www.w3.org/2000/svg";
const CHART_VB_W = 100;
const CHART_VB_H = 36; // plot-area height: paths/autorange map into y 0..36
const CHART_PAD_FRAC = 0.08; // 8% headroom top/bottom so the line never hugs an edge

// [min, max] over a series' non-null values, expanded by CHART_PAD_FRAC on
// each side. A collapsed range (a single point, or every value identical)
// gets a synthetic band instead of dividing by zero. Returns null for a
// series with no finite values at all (the "no data yet" case).
export function autorange(series) {
  const vals = (series || []).map((p) => p && p[1]).filter((v) => Number.isFinite(v));
  if (!vals.length) return null;
  let min = Math.min(...vals);
  let max = Math.max(...vals);
  if (min === max) {
    const bump = Math.abs(min) > 0 ? Math.abs(min) * 0.1 : 1;
    min -= bump;
    max += bump;
  }
  const pad = (max - min) * CHART_PAD_FRAC;
  return { min: min - pad, max: max + pad };
}

// The raw (unpadded) data extremes — what the y-axis min/max labels show.
// Padding above is a plotting concern only; the axis should read the actual
// data bounds.
function dataMinMax(series) {
  const vals = (series || []).map((p) => p && p[1]).filter((v) => Number.isFinite(v));
  if (!vals.length) return null;
  return { min: Math.min(...vals), max: Math.max(...vals) };
}

// Shared x (time) domain across one or more series: min..max over every
// finite timestamp. This — not array index — is what x positions map
// against: the API does not guarantee the primary and overlay series have
// equal lengths, and index-positioning would stretch a shorter overlay to
// the full width, misaligning it in time. Returns null when no series has a
// finite timestamp.
export function timeDomain(...seriesList) {
  let min = Infinity;
  let max = -Infinity;
  seriesList.forEach((s) => {
    (s || []).forEach((p) => {
      if (p && Number.isFinite(p[0])) {
        if (p[0] < min) min = p[0];
        if (p[0] > max) max = p[0];
      }
    });
  });
  if (min === Infinity) return null;
  return { min, max };
}

// [t, v] -> x in [0, w] against `domain`. A degenerate domain (single
// timestamp) centers the point rather than dividing by zero.
function xFor(t, domain, w) {
  const span = domain.max - domain.min;
  if (span <= 0) return w / 2;
  return ((t - domain.min) / span) * w;
}

// series -> an SVG path `d` string over [0,width]x[0,height]: x scaled to
// the time `domain`, y scaled to `range`. A null/missing value — or a point
// with no usable timestamp — breaks the path rather than interpolating
// across it: each contiguous run of plottable values gets its own
// "M ... L ..." segment, so a gap in the data reads as a gap on the chart.
export function pathFor(series, range, domain, opts = {}) {
  const pts = series || [];
  if (!pts.length || !range || !domain) return "";
  const w = opts.width ?? CHART_VB_W;
  const h = opts.height ?? CHART_VB_H;
  const { min, max } = range;
  const span = max - min || 1;
  let d = "";
  let open = false;
  pts.forEach((p) => {
    const t = p ? p[0] : null;
    const v = p ? p[1] : null;
    if (!Number.isFinite(t) || v === null || v === undefined || !Number.isFinite(v)) {
      open = false;
      return;
    }
    const x = xFor(t, domain, w);
    const y = h - ((v - min) / span) * h;
    d += open ? ` L${x.toFixed(2)} ${y.toFixed(2)}` : `${d ? " " : ""}M${x.toFixed(2)} ${y.toFixed(2)}`;
    open = true;
  });
  return d;
}

// Area fill for the `area: true` option: closes each contiguous run of
// plottable values down to the baseline (plot bottom, y = height) rather
// than bridging gaps, matching pathFor()'s gap behavior.
export function areaPathFor(series, range, domain, opts = {}) {
  const pts = series || [];
  if (!pts.length || !range || !domain) return "";
  const w = opts.width ?? CHART_VB_W;
  const h = opts.height ?? CHART_VB_H;
  const { min, max } = range;
  const span = max - min || 1;
  const segments = [];
  let cur = [];
  pts.forEach((p) => {
    const t = p ? p[0] : null;
    const v = p ? p[1] : null;
    if (!Number.isFinite(t) || v === null || v === undefined || !Number.isFinite(v)) {
      if (cur.length) segments.push(cur);
      cur = [];
      return;
    }
    cur.push([xFor(t, domain, w), h - ((v - min) / span) * h]);
  });
  if (cur.length) segments.push(cur);
  return segments
    .map((seg) => {
      if (seg.length === 1) {
        const [x, y] = seg[0];
        return `M${x.toFixed(2)} ${h} L${x.toFixed(2)} ${y.toFixed(2)} Z`;
      }
      const line = seg.map(([x, y], idx) => `${idx === 0 ? "M" : "L"}${x.toFixed(2)} ${y.toFixed(2)}`).join(" ");
      const first = seg[0];
      const last = seg[seg.length - 1];
      return `${line} L${last[0].toFixed(2)} ${h.toFixed(2)} L${first[0].toFixed(2)} ${h.toFixed(2)} Z`;
    })
    .join(" ");
}

// True when there's at least one finite value across the primary + (if
// present) overlay series — the shared "is there anything to plot at all"
// check svgLine() and buildChartCard() must agree on, so the svg and its
// HTML labels never disagree about whether a chart has data.
function hasPlottableData(series, overlaySeries) {
  const combined = (series || []).concat(overlaySeries || []);
  return combined.some((p) => p && Number.isFinite(p[1]));
}

// Builds one chart's plot only: an optional area fill, the primary line, and
// an optional faint overlay line sharing the primary's scale (temp+dew,
// wind+gust). No text of any kind — see the section comment above. An
// all-null series (both the primary and, if present, the overlay) returns
// an empty <svg> (zero children); buildChartCard supplies the "no data yet"
// HTML note in that case.
export function svgLine(series, opts = {}) {
  const {
    width = CHART_VB_W,
    height = CHART_VB_H,
    color = "var(--accent)",
    overlay = null, // { series, color }
    area = false,
    className = "chart-line",
  } = opts;

  const svg = document.createElementNS(SVG_NS, "svg");
  svg.setAttribute("viewBox", `0 0 ${width} ${height}`);
  svg.setAttribute("preserveAspectRatio", "none");
  svg.setAttribute("class", className);

  const overlaySeries = overlay && overlay.series ? overlay.series : null;
  if (!hasPlottableData(series, overlaySeries)) return svg;

  const combined = (series || []).concat(overlaySeries || []);
  const range = autorange(combined);
  // One time domain across primary + overlay so both plot on the same time
  // axis regardless of series length. Fall back to an index-like synthetic
  // domain only if no point carries a timestamp at all.
  const domain = timeDomain(series, overlaySeries) || { min: 0, max: 1 };

  if (overlaySeries) {
    const overlayD = pathFor(overlaySeries, range, domain, { width, height });
    if (overlayD) {
      const overlayPath = document.createElementNS(SVG_NS, "path");
      overlayPath.setAttribute("d", overlayD);
      overlayPath.setAttribute("class", "chart-line__overlay");
      overlayPath.setAttribute("stroke", overlay.color || "var(--text-faint)");
      svg.appendChild(overlayPath);
    }
  }

  if (area) {
    const areaD = areaPathFor(series, range, domain, { width, height });
    if (areaD) {
      const areaPath = document.createElementNS(SVG_NS, "path");
      areaPath.setAttribute("d", areaD);
      areaPath.setAttribute("class", "chart-line__area");
      areaPath.setAttribute("fill", color);
      svg.appendChild(areaPath);
    }
  }

  const lineD = pathFor(series, range, domain, { width, height });
  if (lineD) {
    const line = document.createElementNS(SVG_NS, "path");
    line.setAttribute("d", lineD);
    line.setAttribute("class", "chart-line__stroke");
    line.setAttribute("stroke", color);
    svg.appendChild(line);
  }

  return svg;
}

// The CSS strip centers each label on its left% (translateX(-50%)), so a
// label at 0%/100% would bleed half its own width (~15px for an HH:MM
// label) past the strip's edges — clamp the ends inward instead.
const X_LABEL_MIN_PCT = 4;
const X_LABEL_MAX_PCT = 96;

// 3-4 sparse tick labels (first, ~1/3, ~2/3, last), deduped by index for
// short series. `left` is a percentage along the chart's shared time
// `domain` — the plot's viewBox is exactly 100 units wide, so the same
// xFor() math the plotted paths use doubles as the label's CSS left% with
// no extra scaling — clamped to [X_LABEL_MIN_PCT, X_LABEL_MAX_PCT] (see
// above). `span` picks the label format: HH:MM for the 24h view, weekday
// abbreviation for the 7d view.
function sparseXLabels(series, span, domain) {
  const pts = series || [];
  if (!pts.length || !domain) return [];
  const last = pts.length - 1;
  const idxs = [...new Set([0, Math.round(last / 3), Math.round((2 * last) / 3), last])];
  return idxs
    .map((i) => {
      const p = pts[i];
      if (!p || !Number.isFinite(p[0])) return null;
      const left = Math.min(X_LABEL_MAX_PCT, Math.max(X_LABEL_MIN_PCT, xFor(p[0], domain, CHART_VB_W)));
      return { left, text: fmtAxisTime(p[0], span) };
    })
    .filter(Boolean);
}

function fmtAxisTime(unix, span) {
  if (!Number.isFinite(unix)) return "";
  const d = new Date(unix * 1000);
  if (span === "7d") return WEEKDAY_ABBR[d.getDay()];
  return d.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" });
}

// The four charts the spec calls for. Solar/UV is deliberately not a fifth
// card here: the grid below is a clean 2x2 and a fifth chart would either
// crowd it or force an uneven third row — solar/uv data stays available in
// the history payload for a later build to pick up.
const CHART_SPECS = [
  { key: "temp", overlayKey: "dew", title: "Temp / Dew", color: "var(--accent)", area: false },
  { key: "wind", overlayKey: "gust", title: "Wind / Gust", color: "var(--accent)", area: false },
  { key: "rain", overlayKey: null, title: "Rain", color: "var(--rain)", area: true },
  { key: "pressure", overlayKey: null, title: "Pressure", color: "var(--accent)", area: false },
];

// One chart card: title, a "plot" wrapper (the bare svg plus, HTML now, the
// y max/min labels or the "no data yet" note), and an x-label strip below
// it. The wrapper and strip are both position:relative in CSS; each label
// is an absolutely-positioned span so it can sit at the exact time/left%
// its data point owns, rather than an even flex spacing that would only
// match a uniform time domain.
function buildChartCard(spec, series, span) {
  const card = document.createElement("div");
  card.className = "chart-card";

  const title = document.createElement("div");
  title.className = "chart-card__title";
  title.textContent = spec.title;
  card.appendChild(title);

  const primary = series[spec.key] || [];
  const overlaySeries = spec.overlayKey ? series[spec.overlayKey] || [] : null;
  const combined = primary.concat(overlaySeries || []);
  const hasData = hasPlottableData(primary, overlaySeries);
  const forLabels = primary.length ? primary : overlaySeries || [];
  // Same combined domain svgLine() derives internally, so label left%
  // positions and plotted-point x positions can never disagree.
  const domain = timeDomain(primary, overlaySeries);

  const svg = svgLine(primary, {
    color: spec.color,
    overlay: overlaySeries && overlaySeries.length ? { series: overlaySeries, color: "var(--text-faint)" } : null,
    area: spec.area,
  });

  const plot = document.createElement("div");
  plot.className = "chart-plot";
  plot.appendChild(svg);

  if (hasData) {
    const labelRange = dataMinMax(combined);
    if (labelRange) {
      const yMax = document.createElement("span");
      yMax.className = "chart-y chart-y--max";
      yMax.textContent = fmt(labelRange.max, 0);
      plot.appendChild(yMax);

      const yMin = document.createElement("span");
      yMin.className = "chart-y chart-y--min";
      yMin.textContent = fmt(labelRange.min, 0);
      plot.appendChild(yMin);
    }
  } else {
    const note = document.createElement("span");
    note.className = "chart-note";
    note.textContent = "no data yet";
    plot.appendChild(note);
  }
  card.appendChild(plot);

  const xStrip = document.createElement("div");
  xStrip.className = "chart-x";
  if (hasData) {
    sparseXLabels(forLabels, span, domain).forEach(({ left, text }) => {
      const label = document.createElement("span");
      label.className = "chart-x__label";
      label.style.left = `${left.toFixed(1)}%`;
      label.textContent = text;
      xStrip.appendChild(label);
    });
  }
  card.appendChild(xStrip);

  return card;
}

// Rebuilds the 4-card chart grid from a fetchHistory() payload. Null-safe
// at every level: a missing series key, an empty series, and an all-null
// series each degrade to that one card's own "no data yet" frame rather
// than throwing or blanking the whole grid.
export function renderCharts(hist) {
  const grid = $("charts-grid");
  if (!grid) return;
  const series = (hist && hist.series) || {};
  const span = (hist && hist.span) || "24h";
  grid.innerHTML = "";
  CHART_SPECS.forEach((spec) => {
    grid.appendChild(buildChartCard(spec, series, span));
  });
}

async function loadHistory(span) {
  try {
    const hist = await fetchHistory(span);
    renderCharts(hist);
  } catch (err) {
    console.error("wx: history fetch failed", err);
    renderCharts({ span, series: {} });
  }
}

function setActiveChartTab(span) {
  const tab24 = $("chart-tab-24h");
  const tab7 = $("chart-tab-7d");
  if (tab24) {
    tab24.classList.toggle("is-active", span === "24h");
    tab24.setAttribute("aria-selected", String(span === "24h"));
  }
  if (tab7) {
    tab7.classList.toggle("is-active", span === "7d");
    tab7.setAttribute("aria-selected", String(span === "7d"));
  }
}

// Wires the 24h/7d tabs and kicks off the initial 24h load. Exported (not
// just called from the DOMContentLoaded boot below) so tests can invoke it
// directly against the DOM shim, which never fires real DOM events.
export function initHistoryPanel() {
  const tab24 = $("chart-tab-24h");
  const tab7 = $("chart-tab-7d");
  if (tab24) {
    tab24.onclick = () => {
      setActiveChartTab("24h");
      loadHistory("24h");
    };
  }
  if (tab7) {
    tab7.onclick = () => {
      setActiveChartTab("7d");
      loadHistory("7d");
    };
  }
  setActiveChartTab("24h");
  return loadHistory("24h");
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
// Landscape scope view. z7 (~0.97 km/px at this latitude) frames the full
// three-ring / eight-city reference region in the wide panel; z8 would crop
// the 100/150-mi rings and most cities out of the short vertical dimension —
// defeating the scale reference. Zoom is locked to RADAR_ZOOM±1 (see buildMap).
const RADAR_ZOOM = 7;
const PAST_FRAME_COUNT = 6;
const FRAME_CADENCE_MS = 500;
const MAP_REFRESH_MS = 60000; // manifest + GOES index re-pull cadence
const RADAR_OPACITY = 0.85;
const GOES_OPACITY = 0.75;
const COVERAGE_OPACITY = 0.35;

// Vendored US state outlines (89 KB, served from web/geo/). A faint
// non-interactive base layer so the radar/GOES has real geography under it.
const GEOJSON_URL = "geo/us_states.geojson";

// Concentric range rings centered on the station — the panel's scale
// reference. Radii in meters (50/100/150 statute miles) with the label the
// tiny divIcon carries at each ring's north edge.
export const RANGE_RINGS = [
  { meters: 80467, label: "50 mi" },
  { meters: 160934, label: "100 mi" },
  { meters: 241402, label: "150 mi" },
];

// Reference towns around the station, faint dot + label. Cape Girardeau is
// the station itself (STATION above) so it is deliberately not relabeled.
export const CITY_LABELS = [
  { lat: 38.627, lng: -90.199, name: "St. Louis" },
  { lat: 35.149, lng: -90.049, name: "Memphis" },
  { lat: 37.083, lng: -88.6, name: "Paducah" },
  { lat: 37.971, lng: -87.571, name: "Evansville" },
  { lat: 37.727, lng: -89.217, name: "Carbondale" },
  { lat: 36.757, lng: -90.393, name: "Poplar Bluff" },
  { lat: 35.842, lng: -90.704, name: "Jonesboro" },
];

// A ring's label anchor: due north of the station by `meters`. One degree of
// latitude is ~111,320 m everywhere, so a north offset is a plain scalar — no
// projection needed for a label a few tenths of a degree away. Exported so the
// coordinate math is unit-testable without Leaflet.
export function ringLabelPoint(station, meters) {
  return [station[0] + meters / 111320, station[1]];
}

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
// The GOES underlay defaults ON (geocolor) once, on the first index that
// carries it — but only once, so a user who switches it Off isn't overridden
// by the next 60 s refresh.
let goesAutoSelectDone = false;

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
  // Pane stack, bottom to top: coverage mask, state outlines (geography),
  // GOES underlay, radar, then the scope overlay (rings + station + labels)
  // on top so the scale reference and place names stay legible over radar.
  m.createPane("cov");
  m.getPane("cov").style.zIndex = 330;
  m.createPane("geo");
  m.getPane("geo").style.zIndex = 340; // geography: under goes(345)/radar(350)
  m.createPane("goes");
  m.getPane("goes").style.zIndex = 345; // under radar
  m.createPane("radar");
  m.getPane("radar").style.zIndex = 350;
  m.createPane("scope");
  m.getPane("scope").style.zIndex = 360; // rings + station + labels, over radar
  L.tileLayer(coverageTemplate(), { pane: "cov", opacity: COVERAGE_OPACITY }).addTo(m);
  addScope(m);
  addGeography(m);
  return m;
}

// Faint US state outlines under the radar/GOES, from the vendored geojson.
// Best-effort and non-interactive: a failed fetch just leaves the scope
// rings/labels to carry the geography, never throws into initMapPanel().
async function addGeography(m) {
  try {
    const res = await fetch(GEOJSON_URL, { cache: "force-cache" });
    if (!res.ok) throw new Error(`geojson ${res.status}`);
    const geo = await res.json();
    L.geoJSON(geo, {
      pane: "geo",
      interactive: false,
      style: {
        color: "rgba(150, 175, 225, 0.22)", // --glass-border, a touch stronger
        weight: 0.8,
        fill: false,
        opacity: 1,
      },
    }).addTo(m);
  } catch (err) {
    console.error("wx: state outlines failed", err);
  }
}

// The scope furniture: concentric range rings (the scale reference), a glowing
// station reticle at center, and faint city labels — all non-interactive, all
// on the "scope" pane above the radar. Pure Leaflet vector/divIcon markers, so
// they cost nothing per animation tick (unlike the per-frame tile layers).
function addScope(m) {
  // Range rings + a tiny "50 mi"-style label at each ring's north edge.
  RANGE_RINGS.forEach(({ meters, label }) => {
    L.circle(STATION, {
      pane: "scope",
      radius: meters,
      interactive: false,
      color: "rgba(150, 175, 225, 0.28)", // --glass-border, dashed
      weight: 1,
      dashArray: "3 5",
      fill: false,
      opacity: 1,
    }).addTo(m);
    L.marker(ringLabelPoint(STATION, meters), {
      pane: "scope",
      interactive: false,
      keyboard: false,
      icon: L.divIcon({
        className: "scope-ring-label",
        html: label,
        iconSize: null,
      }),
    }).addTo(m);
  });

  // City reference dots + labels.
  CITY_LABELS.forEach(({ lat, lng, name }) => {
    L.circleMarker([lat, lng], {
      pane: "scope",
      radius: 2.5,
      interactive: false,
      color: "transparent",
      weight: 0,
      fillColor: "rgba(238, 242, 250, 0.52)", // --text-lo
      fillOpacity: 1,
    }).addTo(m);
    L.marker([lat, lng], {
      pane: "scope",
      interactive: false,
      keyboard: false,
      icon: L.divIcon({
        className: "scope-city-label",
        html: name,
        iconSize: null,
      }),
    }).addTo(m);
  });

  // Station reticle: an accent dot with a soft glow (CSS) at STATION.
  L.circleMarker(STATION, {
    pane: "scope",
    radius: 4,
    interactive: false,
    className: "scope-station",
    color: "var(--accent)",
    weight: 1.5,
    fillColor: "var(--accent)",
    fillOpacity: 0.9,
  }).addTo(m);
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
  const autoSelected = autoSelectGoes();
  rebuildGoesSelect();
  if (goesLayerId && mapTimeline && mapTimeline.current) {
    updateGoesForTime(mapTimeline.current.time);
    // Only the automatic default is second-guessed on a load failure — a
    // user's own selection is left as chosen even if a frame 404s.
    if (autoSelected) guardGoesFrame(goesLayerId);
  }
}

// Preselect the `geocolor` GOES layer the first time an index carries it, so
// the underlay is ON by default (real geography under the radar) rather than
// Off. The latch only sets once geocolor is actually FOUND — a cold-start or
// transient index with no geocolor layer keeps retrying on each 60 s refresh
// instead of permanently disabling the default for the session. (A user's own
// selection — including Off — latches too, via the <select> onchange, so a
// later retry can never override the user.) Returns true only when it
// actually flipped the underlay on this call. Exported for the verify
// harness; `index` defaults to the module's live goesIndex.
export function autoSelectGoes(index = goesIndex) {
  if (goesAutoSelectDone || goesLayerId) return false;
  const layers = (index && index.layers) || [];
  const geo = layers.find((l) => l.id === "geocolor")
    || layers.find((l) => /geocolor/i.test(l.id) || /geocolor/i.test(l.label || ""));
  if (!geo) return false;
  goesAutoSelectDone = true;
  goesLayerId = geo.id;
  return true;
}

// If the auto-selected underlay's visible frame fails to load, degrade
// silently to Off (drop the layer, reset the <select>) rather than leaving a
// broken image over the radar.
function guardGoesFrame(layerId) {
  const spec = goesIndex.layers.find((l) => l.id === layerId);
  if (!spec || !mapTimeline || !mapTimeline.current) return;
  const best = nearestGoesFrame(spec.frames, mapTimeline.current.time);
  if (!best) return;
  const overlay = goesOverlaysByKey.get(`${layerId}:${best.t}`);
  if (!overlay || typeof overlay.once !== "function") return;
  overlay.once("error", () => {
    if (goesLayerId !== layerId) return; // user has since changed it
    goesLayerId = "";
    clearGoesOverlays();
    rebuildGoesSelect();
  });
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
      // Any manual choice — including Off — ends the auto-select window, so
      // a later refresh that first finds geocolor can't override the user.
      goesAutoSelectDone = true;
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

// Boot-time display modes, read once from the query string:
//   ?kiosk=1 — unattended wall-display mode (no scrollbars, no text
//              selection, larger tile/hero type, no map zoom control).
//   ?blur=0  — swap the glass backdrop-filter for an opaque fill, the same
//              escape hatch the Lovelace build offers for low-power panels.
// Both set a class on <html>; the CSS tokens stay put, the class overrides.
export function applyModes() {
  const root = document.documentElement;
  if (!root) return;
  if (PARAMS.get("kiosk") === "1") root.classList.add("kiosk");
  if (PARAMS.get("blur") === "0") root.classList.add("no-blur");
}

if (typeof document !== "undefined") {
  window.addEventListener("DOMContentLoaded", () => {
    applyModes();
    initGoesCard();
    tick();
    setInterval(tick, REFRESH_MS);
    startLive();
    initMapPanel();
    initHistoryPanel();
  });
}

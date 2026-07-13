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

const PARAMS = new URLSearchParams(location.search);
const MOCK = PARAMS.get("mock") === "1";
const REFRESH_MS = 15000;

const NOW_URL = MOCK ? "mock/now.json" : "/api/now";
const historyUrl = (span) => (MOCK ? `mock/history-${span}.json` : `/api/history?span=${span}`);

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
  const live = payload.live || {};
  const lv = (f) => (live[f] ? live[f].v : null);
  const entry = (f) => live[f] || null;

  const forecast = payload.forecast || {};
  const hourly0 = (forecast.hourly && forecast.hourly[0]) || {};
  const daily0 = (forecast.daily && forecast.daily[0]) || {};
  const cond = hourly0.cond || daily0.cond || null;

  const temp = lv("temperature_f");

  // The live accent drives the whole palette.
  const root = document.documentElement;
  root.style.setProperty("--accent", accentHsl(temp, cond, 1));
  root.style.setProperty("--accent-glow", accentHsl(temp, cond, 0.28));
  root.style.setProperty("--accent-dim", accentHsl(temp, cond, 0.14));

  // Hero.
  setText("hero-temp", fmt(temp, 1, "°"));
  setText("hero-cond", conditionWord(cond));
  setLive("hero-feels", entry("feels_like"), 0, "°");
  setText("hero-hilo", `${fmt(daily0.hi, 0, "°")} / ${fmt(daily0.lo, 0, "°")}`);
  setText("hero-sunrise", fmtClock(lv("sun_rise")));
  setText("hero-sunset", fmtClock(lv("sun_set")));

  // Wind.
  setLive("wind-speed", entry("wind_speed_mph"), 1);
  setLive("wind-gust", entry("wind_gust_mph"), 0, " mph");
  setLive("wind-cardinal", entry("wind_cardinal"), 0);
  const dir = lv("wind_dir_deg");
  const needle = $("wind-needle");
  if (needle) {
    if (dir === null || dir === undefined) {
      needle.style.opacity = "0.25";
    } else {
      needle.style.opacity = "1";
      needle.style.transform = `rotate(${dir}deg)`;
    }
  }

  // Rain tile.
  setLive("rain-rate", entry("rain_rate_in_hr"), 2);
  setLive("rain-today", entry("rain_today"), 2, " in");
  setLive("rain-total", entry("rain_total"), 2, " in");

  // Pressure tile.
  setLive("pressure-value", entry("pressure"), 2);
  const deriv = lv("pressure_deriv");
  setText("pressure-deriv", `${fmt(deriv, 2)} in/3h`);
  const trend = lv("pressure_trend");
  setText("pressure-trend", trend || "—");
  const arrowSlot = $("pressure-arrow");
  if (arrowSlot) arrowSlot.innerHTML = trendArrowSvg(trend);

  // Humidity tile.
  setLive("humidity-value", entry("humidity"), 0, "%");
  setLive("dew-value", entry("dewpoint"), 0, "°");
  setText("dew-comfort", comfortWord(lv("dewpoint")) || "—");

  // UV + solar tile.
  setLive("uv-value", entry("uv_index"), 1);
  setLive("solar-value", entry("solar_wm2"), 0, " W/m²");
  const solar = lv("solar_wm2");
  const ring = $("uv-ring");
  if (ring) {
    const frac = solar === null || solar === undefined ? 0 : Math.min(1, Math.max(0, solar / 1000));
    ring.style.setProperty("--deg", `${(frac * 360).toFixed(1)}deg`);
  }

  renderAlert(payload);
  renderStation(payload);

  const stampEl = $("footer-stamp");
  if (stampEl) stampEl.textContent = `Updated ${fmtClock(payload.generated_at)}`;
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
  });
}

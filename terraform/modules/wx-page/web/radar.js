/**
 * librewxr-core.js — framework-agnostic data layer for the LibreWXR radar
 * clients (Leaflet, MapLibre, React all import this). Pure functions + small
 * stateless helpers so the logic is unit-testable under node:test; the map
 * libraries fill the {z}/{x}/{y} placeholders in the returned templates.
 *
 * All endpoints are same-origin by default (the nginx on the client LXC
 * reverse-proxies /v2, /public, /health to the LibreWXR upstream), which is what
 * lets an HTTPS page load the otherwise-plain-HTTP tiles without mixed-content.
 */

export const API_BASE = ""; // same-origin; override via opts.base for cross-origin dev

// ---- tile-URL templates (return XYZ templates for Leaflet/MapLibre) ---------
export function radarTemplate(time, o = {}) {
  const { size = 512, color = 2, smooth = 1, snow = 0, ext = "webp",
          arrows = null, base = API_BASE } = o;
  const q = arrows ? `?arrows=${arrows}` : "";
  return `${base}/v2/radar/${time}/${size}/{z}/{x}/{y}/${color}/${smooth}_${snow}.${ext}${q}`;
}

export function satelliteTemplate(time, o = {}) {
  const { size = 512, ext = "webp", base = API_BASE } = o;
  return `${base}/v2/satellite/${time}/${size}/{z}/{x}/{y}/0/0_0.${ext}`;
}

export function coverageTemplate(o = {}) {
  const { size = 256, base = API_BASE } = o;
  return `${base}/v2/coverage/0/${size}/{z}/{x}/{y}/0/0_0.png`;
}

// ---- manifest → model -------------------------------------------------------
function _frames(list, kind) {
  return (list || []).map((f) => ({ time: f.time, path: f.path, kind }));
}

/** past + nowcast merged, time-ordered, each tagged kind: "past" | "nowcast". */
export function buildTimeline(manifest) {
  const r = manifest && manifest.radar ? manifest.radar : {};
  return [..._frames(r.past, "past"), ..._frames(r.nowcast, "nowcast")]
    .sort((a, b) => a.time - b.time);
}

export function satelliteFrames(manifest) {
  const s = manifest && manifest.satellite ? manifest.satellite : {};
  return _frames(s.infrared, "satellite").sort((a, b) => a.time - b.time);
}

/** Color palettes come from the server (13 on this instance) — never hardcode. */
export function palettes(manifest) {
  const r = manifest && manifest.radar ? manifest.radar : {};
  return (r.colorSchemes || []).map((c) => ({ id: c.id, name: c.name }));
}

export async function loadManifest({ base = API_BASE, fetchImpl = fetch } = {}) {
  const res = await fetchImpl(`${base}/public/weather-maps.json`);
  if (!res.ok) throw new Error(`manifest ${res.status}`);
  return res.json();
}

// ---- alerts -----------------------------------------------------------------
/** bbox = [west, south, east, north] (viewport). */
export function alertsUrl(bbox, o = {}) {
  const { simplify = 1000, base = API_BASE } = o;
  const [w, s, e, n] = bbox;
  return `${base}/v2/alerts?bbox=${w},${s},${e},${n}&simplify=${simplify}`;
}

const SEVERITY_COLORS = {
  Extreme: "#b91c1c",
  Severe: "#ea580c",
  Moderate: "#f59e0b",
  Minor: "#eab308",
  Unknown: "#6b7280",
};

export function alertColor(severity) {
  return SEVERITY_COLORS[severity] || SEVERITY_COLORS.Unknown;
}

// ---- animation controller (DOM-free, so it's testable) ----------------------
export class Timeline {
  constructor(frames = []) {
    this.frames = frames;
    this.i = frames.length ? frames.length - 1 : 0; // newest frame first
  }
  get current() {
    return this.frames[this.i];
  }
  step(d) {
    if (!this.frames.length) return undefined;
    this.i = (this.i + d + this.frames.length) % this.frames.length;
    return this.current;
  }
  setIndex(i) {
    if (!this.frames.length) return undefined;
    this.i = Math.max(0, Math.min(this.frames.length - 1, i));
    return this.current;
  }
  isForecast() {
    return !!this.current && this.current.kind === "nowcast";
  }
}

// ---- local GOES overlay (self-received imagery from the goes-archive) --------
export function goesIndexUrl(o = {}) {
  const { base = API_BASE } = o;
  return `${base}/api/goes/wxlayer/index`;
}

/** Normalize the wxlayer index: constant mercator-window bounds + layers with
 * time-ascending frames. Empty layers (or an unavailable upstream) drop out. */
export function parseGoesIndex(json) {
  if (!json || !json.available || !Array.isArray(json.layers)) {
    return { bounds: null, layers: [] };
  }
  const layers = json.layers
    .filter((l) => l && l.id && Array.isArray(l.frames) && l.frames.length)
    .map((l) => ({
      id: String(l.id),
      label: String(l.label || l.id),
      frames: [...l.frames].sort((a, b) => a.t - b.t),
    }));
  return { bounds: json.bounds || null, layers };
}

/** Newest frame with time <= t; the oldest frame when t precedes them all;
 * the newest when t runs past the end (nowcast tail holds the last image);
 * null when empty. */
export function frameAtOrBefore(frames, t) {
  if (!frames || !frames.length) return null;
  let best = frames[0];
  for (const f of frames) if (f.t <= t) best = f;
  return best;
}

// ---- live-follow helpers -----------------------------------------------------
/** Index of the newest OBSERVED (kind "past") frame — the "live" radar. The
 * timeline's last frames are nowcast forecasts, so `length-1` is NOT live.
 * Falls back to the last frame when nothing is tagged past; -1 when empty. */
export function latestPastIndex(frames) {
  for (let i = frames.length - 1; i >= 0; i--) {
    if (frames[i].kind === "past") return i;
  }
  return frames.length - 1;
}

/** Time of the newest observed frame, or null (drives "new data?" checks). */
export function newestPastTime(frames) {
  const i = latestPastIndex(frames);
  return i >= 0 && frames[i].kind === "past" ? frames[i].time : null;
}

/** Index of the frame nearest `time` — preserves the user's scrub position
 * across a manifest refresh (indices shift as old frames age out). */
export function nearestIndex(frames, time) {
  let best = -1, bd = Infinity;
  frames.forEach((f, i) => {
    const d = Math.abs(f.time - time);
    if (d < bd) { bd = d; best = i; }
  });
  return best;
}

// ---- permalink state (URL hash) --------------------------------------------
export function encodeState(s = {}) {
  const p = new URLSearchParams();
  if (s.lat != null) p.set("lat", (+s.lat).toFixed(4));
  if (s.lon != null) p.set("lon", (+s.lon).toFixed(4));
  if (s.z != null) p.set("z", String(s.z));
  if (s.color != null) p.set("c", String(s.color));
  if (s.sat) p.set("sat", "1");
  if (s.arrows) p.set("arr", "1");
  if (s.coverage) p.set("cov", "1");
  if (s.goes) p.set("g", String(s.goes));
  return "#" + p.toString();
}

export function decodeState(hash) {
  const p = new URLSearchParams(String(hash || "").replace(/^#/, ""));
  const out = {};
  if (p.has("lat")) out.lat = parseFloat(p.get("lat"));
  if (p.has("lon")) out.lon = parseFloat(p.get("lon"));
  if (p.has("z")) out.z = parseInt(p.get("z"), 10);
  if (p.has("c")) out.color = parseInt(p.get("c"), 10);
  if (p.has("sat")) out.sat = p.get("sat") === "1";
  if (p.has("arr")) out.arrows = p.get("arr") === "1";
  if (p.has("cov")) out.coverage = p.get("cov") === "1";
  if (p.has("g")) out.goes = p.get("g");
  return out;
}

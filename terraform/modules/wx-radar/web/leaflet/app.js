import {
  loadManifest, buildTimeline, satelliteFrames, palettes,
  radarTemplate, satelliteTemplate, coverageTemplate,
  alertsUrl, alertColor, Timeline, encodeState, decodeState,
  latestPastIndex, newestPastTime, nearestIndex,
  goesIndexUrl, parseGoesIndex, frameAtOrBefore,
} from "/shared/librewxr-core.js";

/* global L */
const $ = (id) => document.getElementById(id);
const HOME = { lat: 37.3012, lon: -89.5182, z: 7 }; // Cape Girardeau
const SAVED = JSON.parse(localStorage.getItem("wxr.settings") || "{}");
const init = { ...HOME, color: 2, arrows: false, sat: false, coverage: false,
               smooth: 1, snow: 0, goes: "", ...SAVED, ...decodeState(location.hash) };
// Embed mode (?embed) — minimal chrome + auto-loop, for the weewx radar card.
const EMBED = new URLSearchParams(location.search).has("embed");
if (EMBED) document.body.classList.add("embed");

// ---- base maps --------------------------------------------------------------
// CARTO basemaps require a key since 2026-09 (watermarked without one).
const CARTO_KEY = "cb1_2xl8_1_d4f92c2f7a58fa2ca3198ad5";
const BASES = {
  dark: () => L.tileLayer(`https://{s}.basemaps.cartocdn.com/dark_all/{z}/{x}/{y}{r}.png?key=${CARTO_KEY}`,
    { subdomains: "abcd", maxZoom: 19, attribution: "© OSM © CARTO" }),
  light: () => L.tileLayer(`https://{s}.basemaps.cartocdn.com/light_all/{z}/{x}/{y}{r}.png?key=${CARTO_KEY}`,
    { subdomains: "abcd", maxZoom: 19, attribution: "© OSM © CARTO" }),
  sat: () => L.tileLayer("https://server.arcgisonline.com/ArcGIS/rest/services/World_Imagery/MapServer/tile/{z}/{y}/{x}",
    { maxZoom: 19, attribution: "© Esri" }),
};
const labels = () => L.tileLayer(`https://{s}.basemaps.cartocdn.com/dark_only_labels/{z}/{x}/{y}{r}.png?key=${CARTO_KEY}`,
  { subdomains: "abcd", pane: "labels" });

const map = L.map("map", { zoomControl: false, attributionControl: true, minZoom: 2 })
  .setView([init.lat, init.lon], init.z);
L.control.zoom({ position: "topright" }).addTo(map);
map.createPane("radar"); map.getPane("radar").style.zIndex = 350;
map.createPane("goes");  map.getPane("goes").style.zIndex = 345;  // local GOES under radar
map.createPane("sat");   map.getPane("sat").style.zIndex = 340;
map.createPane("cov");   map.getPane("cov").style.zIndex = 330;
map.createPane("labels"); map.getPane("labels").style.zIndex = 360; map.getPane("labels").style.pointerEvents = "none";
map.createPane("alerts"); map.getPane("alerts").style.zIndex = 400;

let baseLayer = BASES[$("basemap").value = init.basemap || "dark"]().addTo(map);
let labelLayer = null;
function setBase(kind) {
  map.removeLayer(baseLayer);
  baseLayer = BASES[kind]().addTo(map);
  baseLayer.bringToBack();
  if (labelLayer) map.removeLayer(labelLayer);
  labelLayer = kind === "sat" ? labels().addTo(map) : null;
  updateArrowsForBase();
  persist();
}

// ---- state ------------------------------------------------------------------
let manifest = null, timeline = [], satFrames = [], tl = null, satTl = null;
let color = init.color, smooth = init.smooth, snow = init.snow;
let arrows = init.arrows, showSat = init.sat, showCov = init.coverage;
let playing = false, timer = null, speed = 500;
// Live-follow: when on, the map pins to the newest OBSERVED frame and each
// manifest refresh advances it automatically. Scrubbing/stepping/playing
// disengages; the LIVE button re-engages. On for every fresh load.
let live = true;
const radarLayers = new Map();   // frameTime -> TileLayer
const satLayers = new Map();
let covLayer = null;

function radarLayer(frame) {
  if (radarLayers.has(frame.time)) return radarLayers.get(frame.time);
  const url = radarTemplate(frame.time, {
    size: 256, color, smooth, snow, ext: "webp",
    arrows: arrows ? ($("basemap").value === "light" ? "dark" : "light") : null,
  });
  const layer = L.tileLayer(url, { pane: "radar", opacity: 0, tileSize: 256, updateWhenIdle: false, keepBuffer: 2 });
  radarLayers.set(frame.time, layer);
  return layer;
}
function satLayer(frame) {
  if (satLayers.has(frame.time)) return satLayers.get(frame.time);
  const layer = L.tileLayer(satelliteTemplate(frame.time, { size: 256, ext: "webp" }),
    { pane: "sat", opacity: 0, tileSize: 256 });
  satLayers.set(frame.time, layer);
  return layer;
}

function rebuildRadar() {                 // palette/smooth/snow/arrows changed
  radarLayers.forEach((l) => map.removeLayer(l));
  radarLayers.clear();
  showFrame(tl ? tl.i : 0, true);
}

const radarOpacity = () => ($("opacity").value / 100);
function showFrame(i, force) {
  if (!tl) return;
  tl.setIndex(i);
  const cur = tl.current;
  timeline.forEach((f) => {
    const l = radarLayer(f);
    if (f.time === cur.time) {
      if (!map.hasLayer(l)) l.addTo(map);
      l.setOpacity(radarOpacity());
    } else if (map.hasLayer(l)) {
      l.setOpacity(0);
    }
  });
  // preload the next frame so play is smooth
  const nxt = timeline[(tl.i + 1) % timeline.length];
  if (nxt) { const nl = radarLayer(nxt); if (!map.hasLayer(nl)) { nl.setOpacity(0); nl.addTo(map); } }
  $("scrub").value = tl.i;
  const d = new Date(cur.time * 1000);
  const lbl = d.toLocaleString([], { month: "short", day: "numeric", hour: "2-digit", minute: "2-digit" })
    + (cur.kind === "nowcast" ? ' <span class="chip forecast">FORECAST</span>' : "");
  $("timeLabel").innerHTML = lbl;
  const st = document.getElementById("stamp"); if (st) st.innerHTML = lbl;
  if (showSat) showSatForTime(cur.time);
  if (goesId) showGoesForTime(cur.time);
  persistHash();
}

function showSatForTime(t) {
  if (!satFrames.length) return;
  // nearest satellite frame at/under t
  let best = satFrames[0];
  for (const f of satFrames) if (f.time <= t) best = f;
  satFrames.forEach((f) => {
    const l = satLayer(f);
    if (f.time === best.time) { if (!map.hasLayer(l)) l.addTo(map); l.setOpacity(0.7); }
    else if (map.hasLayer(l)) l.setOpacity(0);
  });
}

// ---- local GOES overlay (self-received imagery, warped server-side) ----------
let goesId = init.goes || "";           // selected layer id ("" = off)
let goesData = { bounds: null, layers: [] };
const goesOverlays = new Map();         // "layerId:t" -> L.imageOverlay

function goesLayerSpec() { return goesData.layers.find((l) => l.id === goesId) || null; }

function goesOverlay(frame) {
  const key = goesId + ":" + frame.t;
  if (goesOverlays.has(key)) return goesOverlays.get(key);
  const ov = L.imageOverlay(frame.url, goesData.bounds,
    { pane: "goes", opacity: 0, interactive: false });
  // A cold warp can 404/stall for a few seconds right after the gallery
  // rebuilds its cache (e.g. a deploy) — retry a few times instead of
  // leaving the layer silently blank.
  let retries = 0;
  ov.on("error", () => {
    if (retries++ < 3) setTimeout(() => { if (map.hasLayer(ov)) ov.setUrl(frame.url); }, 5000);
  });
  goesOverlays.set(key, ov);
  return ov;
}

function showGoesForTime(t) {
  const spec = goesLayerSpec();
  if (!spec || !goesData.bounds) return;
  const best = frameAtOrBefore(spec.frames, t);
  spec.frames.forEach((f) => {
    const ov = goesOverlay(f);
    if (best && f.t === best.t) { if (!map.hasLayer(ov)) ov.addTo(map); ov.setOpacity(0.7); }
    else if (map.hasLayer(ov)) ov.setOpacity(0);
  });
}

function clearGoes() {
  goesOverlays.forEach((ov) => { if (map.hasLayer(ov)) map.removeLayer(ov); });
  goesOverlays.clear();
}

async function loadGoesIndex() {
  try {
    const d = parseGoesIndex(await (await fetch(goesIndexUrl(), { cache: "no-store" })).json());
    goesData = d;
    const sel = $("goesSel");
    sel.innerHTML = '<option value="">GOES off</option>'
      + d.layers.map((l) => `<option value="${l.id}"${l.id === goesId ? " selected" : ""}>${l.label}</option>`).join("");
    sel.style.display = d.layers.length ? "" : "none";
    if (goesId && !goesLayerSpec()) { goesId = ""; clearGoes(); persist(); }
    // pick up a fresh 30-min frame even when the radar manifest didn't change
    if (goesId && tl && tl.current) showGoesForTime(tl.current.time);
  } catch (e) { /* keep the previous index */ }
}

// ---- animation --------------------------------------------------------------
function play() { dropLive(); playing = true; $("playBtn").textContent = "❚❚"; clearInterval(timer);
  timer = setInterval(() => showFrame((tl.i + 1) % timeline.length), speed); }
function pause() { playing = false; $("playBtn").textContent = "▶︎"; clearInterval(timer); }
function togglePlay() { playing ? pause() : play(); }

// ---- live-follow --------------------------------------------------------------
function liveUI(on) { ["liveBtn", "embedLive"].forEach((id) => $(id).classList.toggle("active", on)); }
function dropLive() { live = false; liveUI(false); }
function goLive() {
  live = true; liveUI(true);
  pause();
  if (tl) showFrame(latestPastIndex(timeline));
}

// ---- palette selector + legend ---------------------------------------------
function fillPalettes() {
  const sel = $("palette");
  sel.innerHTML = "";
  palettes(manifest).forEach((p) => {
    const o = document.createElement("option");
    o.value = p.id; o.textContent = p.name; if (p.id === color) o.selected = true;
    sel.appendChild(o);
  });
  updateLegend();
}
function updateLegend() {
  const name = (palettes(manifest).find((p) => p.id === color) || {}).name || "";
  $("paletteName").textContent = name;
  // generic reflectivity ramp (LibreWXR has no per-palette legend endpoint)
  $("legendBar").style.background =
    "linear-gradient(90deg,#04e60422,#04e604,#e6e604,#e68a04,#e60404,#a004a0)";
}

// ---- coverage ---------------------------------------------------------------
function setCoverage(on) {
  showCov = on; $("covBtn").classList.toggle("active", on);
  if (on && !covLayer) covLayer = L.tileLayer(coverageTemplate({ size: 256 }),
    { pane: "cov", opacity: 0.35, tileSize: 256 });
  if (on) covLayer.addTo(map); else if (covLayer) map.removeLayer(covLayer);
  persist();
}

// ---- alerts -----------------------------------------------------------------
let alertsGeo = L.geoJSON(null, {
  pane: "alerts",
  style: (f) => {
    const c = alertColor(f.properties && f.properties.severity);
    return { color: c, weight: 1.5, fillColor: c, fillOpacity: 0.12 };
  },
  onEachFeature: (f, layer) => {
    const p = f.properties || {};
    const ev = p.event || p.eventType || p.cap_event || "Weather alert";
    const sev = p.severity || "Unknown";
    const head = p.headline || p.description || "";
    const exp = p.expires || p.ends || "";
    layer.bindPopup(
      `<div class="alert-pop"><b>${escapeHtml(ev)}</b>` +
      `<span class="sev" style="color:${alertColor(sev)}">${escapeHtml(sev)}</span>` +
      (head ? `<div style="margin-top:.3rem">${escapeHtml(String(head).slice(0, 240))}</div>` : "") +
      (exp ? `<div class="dim" style="margin-top:.3rem">until ${escapeHtml(String(exp))}</div>` : "") +
      `</div>`, { maxWidth: 300 });
  },
}).addTo(map);
let alertTimer = null;
function refreshAlerts() {
  clearTimeout(alertTimer);
  alertTimer = setTimeout(async () => {
    const b = map.getBounds();
    try {
      const r = await fetch(alertsUrl([b.getWest(), b.getSouth(), b.getEast(), b.getNorth()]));
      if (!r.ok) return;
      const gj = await r.json();
      alertsGeo.clearLayers();
      alertsGeo.addData(gj);
    } catch (e) { /* best-effort */ }
  }, 400);
}

// ---- helpers ----------------------------------------------------------------
function escapeHtml(s) { return String(s).replace(/[&<>"]/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;" }[c])); }
function updateArrowsForBase() { $("arrBtn").classList.toggle("active", arrows); if (arrows) rebuildRadar(); }
function persist() {
  localStorage.setItem("wxr.settings", JSON.stringify({
    color, arrows, sat: showSat, coverage: showCov, smooth, snow, goes: goesId,
    basemap: $("basemap").value,
  }));
  persistHash();
}
let hashTimer = null;
function persistHash() {
  clearTimeout(hashTimer);
  hashTimer = setTimeout(() => {
    const c = map.getCenter();
    history.replaceState(null, "", encodeState({
      lat: c.lat, lon: c.lng, z: map.getZoom(), color, sat: showSat, arrows, coverage: showCov,
      goes: goesId,
    }));
  }, 300);
}

// ---- wire the controls ------------------------------------------------------
$("playBtn").onclick = togglePlay;
$("liveBtn").onclick = goLive;
$("embedLive").onclick = () => (live ? play() : goLive());   // card: loop <-> live
$("scrub").oninput = (e) => { pause(); dropLive(); showFrame(+e.target.value); };
$("palette").onchange = (e) => { color = +e.target.value; updateLegend(); rebuildRadar(); persist(); };
$("opacity").oninput = () => showFrame(tl ? tl.i : 0);
$("basemap").onchange = (e) => setBase(e.target.value);
$("satBtn").onclick = () => { showSat = !showSat; $("satBtn").classList.toggle("active", showSat);
  if (showSat) showSatForTime(tl.current.time); else satLayers.forEach((l) => map.removeLayer(l)); persist(); };
$("covBtn").onclick = () => setCoverage(!showCov);
$("goesSel").onchange = (e) => {
  goesId = e.target.value;
  clearGoes();
  if (goesId && tl && tl.current) showGoesForTime(tl.current.time);
  persist();
};
$("arrBtn").onclick = () => { arrows = !arrows; updateArrowsForBase(); persist(); };
$("smoothBtn").onclick = () => { smooth = smooth ? 0 : 1; $("smoothBtn").classList.toggle("active", !!smooth); rebuildRadar(); persist(); };
$("snowBtn").onclick = () => { snow = snow ? 0 : 1; $("snowBtn").classList.toggle("active", !!snow); rebuildRadar(); persist(); };
$("geoBtn").onclick = () => navigator.geolocation.getCurrentPosition(
  (pos) => map.setView([pos.coords.latitude, pos.coords.longitude], 9),
  () => alert("Location unavailable"));
$("shareBtn").onclick = () => { navigator.clipboard.writeText(location.href); $("shareBtn").textContent = "✓"; setTimeout(() => $("shareBtn").textContent = "🔗", 1200); };
$("searchForm").onsubmit = async (e) => {
  e.preventDefault();
  const q = $("searchInput").value.trim(); if (!q) return;
  try {
    const r = await fetch(`https://nominatim.openstreetmap.org/search?format=json&limit=1&q=${encodeURIComponent(q)}`);
    const j = await r.json();
    if (j[0]) map.setView([+j[0].lat, +j[0].lon], 9);
  } catch (e) { /* ignore */ }
};
document.addEventListener("keydown", (e) => {
  if (e.target.tagName === "INPUT") return;
  if (e.code === "Space") { e.preventDefault(); togglePlay(); }
  if (e.code === "ArrowRight") { pause(); dropLive(); showFrame((tl.i + 1) % timeline.length); }
  if (e.code === "ArrowLeft") { pause(); dropLive(); showFrame((tl.i - 1 + timeline.length) % timeline.length); }
  if (e.code === "KeyL") goLive();
});
map.on("moveend", () => { refreshAlerts(); persistHash(); });

// ---- boot -------------------------------------------------------------------
async function boot() {
  manifest = await loadManifest();
  timeline = buildTimeline(manifest);
  satFrames = satelliteFrames(manifest);
  tl = new Timeline(timeline);
  satTl = new Timeline(satFrames);
  $("scrub").max = String(timeline.length - 1);
  fillPalettes();
  [["arrBtn", arrows], ["satBtn", showSat], ["smoothBtn", !!smooth], ["snowBtn", !!snow]]
    .forEach(([id, on]) => $(id).classList.toggle("active", on));
  if (showCov) setCoverage(true);
  liveUI(true);
  showFrame(latestPastIndex(timeline), true);   // live radar, not the nowcast tail
  refreshAlerts();
  if (EMBED) play();                 // auto-loop the radar in the weewx card
  $("speed").textContent = "· " + timeline.length + " frames";
  loadGoesIndex();                   // best-effort; must not block radar boot
  setInterval(async () => {                 // auto-refresh: pull new frames
    loadGoesIndex();
    try {
      const m = await loadManifest();
      const t2 = buildTimeline(m);
      if (!t2.length) return;
      const changed = t2.length !== timeline.length
        || t2[t2.length - 1].time !== timeline[timeline.length - 1].time
        || newestPastTime(t2) !== newestPastTime(timeline);
      if (!changed) return;
      const wasTime = tl && tl.current ? tl.current.time : null;
      manifest = m; timeline = t2; satFrames = satelliteFrames(m);
      tl = new Timeline(timeline); $("scrub").max = String(timeline.length - 1);
      radarLayers.forEach((l) => map.removeLayer(l)); radarLayers.clear();
      $("speed").textContent = "· " + timeline.length + " frames";
      // Live follows the newest observed frame; otherwise keep the user's spot
      // (indices shift as frames age out — match by time, not index).
      if (live) showFrame(latestPastIndex(timeline), true);
      else showFrame(wasTime != null ? nearestIndex(timeline, wasTime) : tl.i, true);
    } catch (e) { /* keep old frames */ }
  }, 60000);
}
// PWA: installable standalone app (Android "Add to Home screen"). The service
// worker only caches the static shell — radar data is always network-fresh.
if (!EMBED && "serviceWorker" in navigator) {
  navigator.serviceWorker.register("/leaflet/sw.js").catch(() => {});
}

boot().catch((e) => {
  document.body.insertAdjacentHTML("beforeend",
    `<div class="panel" style="position:fixed;top:50%;left:50%;transform:translate(-50%,-50%);padding:1rem;z-index:2000">Failed to load radar data: ${escapeHtml(e.message)}</div>`);
});

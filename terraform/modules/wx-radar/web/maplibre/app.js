import {
  loadManifest, buildTimeline, satelliteFrames, palettes,
  radarTemplate, satelliteTemplate, coverageTemplate,
  alertsUrl, alertColor, Timeline, encodeState, decodeState,
  latestPastIndex, newestPastTime, nearestIndex,
} from "/shared/librewxr-core.js";

/* global maplibregl */
const $ = (id) => document.getElementById(id);
const HOME = { lat: 37.3012, lon: -89.5182, z: 6 };
const SAVED = JSON.parse(localStorage.getItem("wxr.settings") || "{}");
const init = { ...HOME, color: 2, arrows: false, sat: false, coverage: false, smooth: 1, snow: 0, ...SAVED, ...decodeState(location.hash) };

// CARTO basemaps require a key since 2026-09 (watermarked without one).
const CARTO_KEY = "cb1_2xl8_1_d4f92c2f7a58fa2ca3198ad5";
const CARTO = (name) => [`https://a.basemaps.cartocdn.com/${name}/{z}/{x}/{y}.png?key=${CARTO_KEY}`,
  `https://b.basemaps.cartocdn.com/${name}/{z}/{x}/{y}.png?key=${CARTO_KEY}`, `https://c.basemaps.cartocdn.com/${name}/{z}/{x}/{y}.png?key=${CARTO_KEY}`];
const BASE_TILES = {
  dark: CARTO("dark_all"), light: CARTO("light_all"),
  sat: ["https://server.arcgisonline.com/ArcGIS/rest/services/World_Imagery/MapServer/tile/{z}/{y}/{x}"],
};
$("basemap").value = init.basemap || "dark";

const map = new maplibregl.Map({
  container: "map",
  style: {
    version: 8,
    sources: {
      base: { type: "raster", tiles: BASE_TILES[$("basemap").value], tileSize: 256, attribution: "© OSM © CARTO/Esri" },
      labels: { type: "raster", tiles: CARTO("dark_only_labels"), tileSize: 256 },
    },
    layers: [
      { id: "base", type: "raster", source: "base" },
      { id: "labels", type: "raster", source: "labels", layout: { visibility: "none" } },
    ],
  },
  center: [init.lon, init.lat], zoom: init.z, attributionControl: true,
});
map.addControl(new maplibregl.NavigationControl({ showCompass: false }), "top-right");

let manifest, timeline = [], satFrames = [], tl, color = init.color, smooth = init.smooth, snow = init.snow;
let arrows = init.arrows, showSat = init.sat, showCov = init.coverage, playing = false, timer = null, speed = 500;
let live = true;   // follow the newest observed frame; scrub/step/play disengages
const opacity = () => $("opacity").value / 100;

function radarSrc(t) { return `radar-${t}`; }
function ensureRadar(f) {
  const id = radarSrc(f.time);
  if (map.getSource(id)) return;
  const url = radarTemplate(f.time, { size: 256, color, smooth, snow, ext: "webp",
    arrows: arrows ? ($("basemap").value === "light" ? "dark" : "light") : null });
  map.addSource(id, { type: "raster", tiles: [url], tileSize: 256 });
  map.addLayer({ id, type: "raster", source: id, paint: { "raster-opacity": 0, "raster-opacity-transition": { duration: 220 } } });
  if (map.getLayer("alerts-fill")) { map.moveLayer("alerts-fill"); map.moveLayer("alerts-line"); }
}
function ensureSat(f) {
  const id = `sat-${f.time}`;
  if (map.getSource(id)) return id;
  map.addSource(id, { type: "raster", tiles: [satelliteTemplate(f.time, { size: 256, ext: "webp" })], tileSize: 256 });
  map.addLayer({ id, type: "raster", source: id, paint: { "raster-opacity": 0 } }, firstRadarLayer());
  return id;
}
function firstRadarLayer() {
  const l = map.getStyle().layers.find((x) => x.id.startsWith("radar-"));
  return l ? l.id : undefined;
}
function rebuildRadar() {
  map.getStyle().layers.filter((l) => l.id.startsWith("radar-")).forEach((l) => { map.removeLayer(l.id); map.removeSource(l.id); });
  showFrame(tl ? tl.i : 0);
}
function showFrame(i) {
  if (!tl) return;
  tl.setIndex(i);
  const cur = tl.current;
  timeline.forEach((f) => { ensureRadar(f); map.setPaintProperty(radarSrc(f.time), "raster-opacity", f.time === cur.time ? opacity() : 0); });
  const nxt = timeline[(tl.i + 1) % timeline.length]; if (nxt) ensureRadar(nxt);
  $("scrub").value = tl.i;
  const d = new Date(cur.time * 1000);
  $("timeLabel").innerHTML = d.toLocaleString([], { month: "short", day: "numeric", hour: "2-digit", minute: "2-digit" })
    + (cur.kind === "nowcast" ? ' <span class="chip forecast">FORECAST</span>' : "");
  if (showSat) showSatFor(cur.time);
  persistHash();
}
function showSatFor(t) {
  if (!satFrames.length) return;
  let best = satFrames[0]; for (const f of satFrames) if (f.time <= t) best = f;
  satFrames.forEach((f) => { const id = ensureSat(f); map.setPaintProperty(id, "raster-opacity", f.time === best.time ? 0.7 : 0); });
}
function play() { dropLive(); playing = true; $("playBtn").textContent = "❚❚"; clearInterval(timer); timer = setInterval(() => showFrame((tl.i + 1) % timeline.length), speed); }
function pause() { playing = false; $("playBtn").textContent = "▶︎"; clearInterval(timer); }
function dropLive() { live = false; $("liveBtn").classList.remove("active"); }
function goLive() { live = true; $("liveBtn").classList.add("active"); pause(); if (tl) showFrame(latestPastIndex(timeline)); }

function fillPalettes() {
  const sel = $("palette"); sel.innerHTML = "";
  palettes(manifest).forEach((p) => { const o = document.createElement("option"); o.value = p.id; o.textContent = p.name; if (p.id === color) o.selected = true; sel.appendChild(o); });
  updateLegend();
}
function updateLegend() {
  $("paletteName").textContent = (palettes(manifest).find((p) => p.id === color) || {}).name || "";
  $("legendBar").style.background = "linear-gradient(90deg,#04e60422,#04e604,#e6e604,#e68a04,#e60404,#a004a0)";
}
function setBase(kind) {
  map.getSource("base").setTiles(BASE_TILES[kind]);
  map.setLayoutProperty("labels", "visibility", kind === "sat" ? "visible" : "none");
  if (arrows) rebuildRadar();
  persist();
}
function setCoverage(on) {
  showCov = on; $("covBtn").classList.toggle("active", on);
  if (on && !map.getSource("coverage")) {
    map.addSource("coverage", { type: "raster", tiles: [coverageTemplate({ size: 256 })], tileSize: 256 });
    map.addLayer({ id: "coverage", type: "raster", source: "coverage", paint: { "raster-opacity": 0.35 } }, firstRadarLayer());
  } else if (map.getLayer("coverage")) {
    map.setLayoutProperty("coverage", "visibility", on ? "visible" : "none");
  }
  persist();
}

// ---- alerts -----------------------------------------------------------------
let alertTimer = null;
function ensureAlertLayers() {
  if (map.getSource("alerts")) return;
  map.addSource("alerts", { type: "geojson", data: { type: "FeatureCollection", features: [] } });
  map.addLayer({ id: "alerts-fill", type: "fill", source: "alerts",
    paint: { "fill-color": ["match", ["get", "severity"], "Extreme", "#b91c1c", "Severe", "#ea580c", "Moderate", "#f59e0b", "Minor", "#eab308", "#6b7280"], "fill-opacity": 0.12 } });
  map.addLayer({ id: "alerts-line", type: "line", source: "alerts",
    paint: { "line-color": ["match", ["get", "severity"], "Extreme", "#b91c1c", "Severe", "#ea580c", "Moderate", "#f59e0b", "Minor", "#eab308", "#6b7280"], "line-width": 1.5 } });
  map.on("click", "alerts-fill", (e) => {
    const p = e.features[0].properties || {};
    const ev = p.event || p.eventType || "Weather alert", sev = p.severity || "Unknown", head = p.headline || p.description || "";
    new maplibregl.Popup({ maxWidth: "300px" }).setLngLat(e.lngLat)
      .setHTML(`<div class="alert-pop"><b>${esc(ev)}</b><span class="sev" style="color:${alertColor(sev)}">${esc(sev)}</span>${head ? `<div style="margin-top:.3rem">${esc(String(head).slice(0, 240))}</div>` : ""}</div>`).addTo(map);
  });
  map.on("mouseenter", "alerts-fill", () => map.getCanvas().style.cursor = "pointer");
  map.on("mouseleave", "alerts-fill", () => map.getCanvas().style.cursor = "");
}
function refreshAlerts() {
  clearTimeout(alertTimer);
  alertTimer = setTimeout(async () => {
    const b = map.getBounds();
    try {
      const r = await fetch(alertsUrl([b.getWest(), b.getSouth(), b.getEast(), b.getNorth()]));
      if (!r.ok) return;
      ensureAlertLayers();
      map.getSource("alerts").setData(await r.json());
    } catch (e) { /* best-effort */ }
  }, 400);
}

const esc = (s) => String(s).replace(/[&<>"]/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;" }[c]));
function persist() {
  localStorage.setItem("wxr.settings", JSON.stringify({ color, arrows, sat: showSat, coverage: showCov, smooth, snow, basemap: $("basemap").value }));
  persistHash();
}
let hashTimer = null;
function persistHash() {
  clearTimeout(hashTimer);
  hashTimer = setTimeout(() => { const c = map.getCenter(); history.replaceState(null, "", encodeState({ lat: c.lat, lon: c.lng, z: map.getZoom(), color, sat: showSat, arrows, coverage: showCov })); }, 300);
}

// ---- controls ---------------------------------------------------------------
$("playBtn").onclick = () => (playing ? pause() : play());
$("liveBtn").onclick = goLive;
$("scrub").oninput = (e) => { pause(); dropLive(); showFrame(+e.target.value); };
$("palette").onchange = (e) => { color = +e.target.value; updateLegend(); rebuildRadar(); persist(); };
$("opacity").oninput = () => showFrame(tl ? tl.i : 0);
$("basemap").onchange = (e) => setBase(e.target.value);
$("satBtn").onclick = () => { showSat = !showSat; $("satBtn").classList.toggle("active", showSat); if (showSat) showSatFor(tl.current.time); else satFrames.forEach((f) => map.getLayer(`sat-${f.time}`) && map.setPaintProperty(`sat-${f.time}`, "raster-opacity", 0)); persist(); };
$("covBtn").onclick = () => setCoverage(!showCov);
$("arrBtn").onclick = () => { arrows = !arrows; $("arrBtn").classList.toggle("active", arrows); rebuildRadar(); persist(); };
$("smoothBtn").onclick = () => { smooth = smooth ? 0 : 1; $("smoothBtn").classList.toggle("active", !!smooth); rebuildRadar(); persist(); };
$("snowBtn").onclick = () => { snow = snow ? 0 : 1; $("snowBtn").classList.toggle("active", !!snow); rebuildRadar(); persist(); };
$("geoBtn").onclick = () => navigator.geolocation.getCurrentPosition((p) => map.flyTo({ center: [p.coords.longitude, p.coords.latitude], zoom: 8 }), () => alert("Location unavailable"));
$("shareBtn").onclick = () => { navigator.clipboard.writeText(location.href); $("shareBtn").textContent = "✓"; setTimeout(() => $("shareBtn").textContent = "🔗", 1200); };
$("searchForm").onsubmit = async (e) => { e.preventDefault(); const q = $("searchInput").value.trim(); if (!q) return; try { const j = await (await fetch(`https://nominatim.openstreetmap.org/search?format=json&limit=1&q=${encodeURIComponent(q)}`)).json(); if (j[0]) map.flyTo({ center: [+j[0].lon, +j[0].lat], zoom: 8 }); } catch (e) { } };
document.addEventListener("keydown", (e) => {
  if (e.target.tagName === "INPUT") return;
  if (e.code === "Space") { e.preventDefault(); playing ? pause() : play(); }
  if (e.code === "ArrowRight") { pause(); dropLive(); showFrame((tl.i + 1) % timeline.length); }
  if (e.code === "ArrowLeft") { pause(); dropLive(); showFrame((tl.i - 1 + timeline.length) % timeline.length); }
  if (e.code === "KeyL") goLive();
});
map.on("moveend", () => { refreshAlerts(); persistHash(); });

map.on("load", async () => {
  try {
    manifest = await loadManifest();
    timeline = buildTimeline(manifest); satFrames = satelliteFrames(manifest); tl = new Timeline(timeline);
    $("scrub").max = String(timeline.length - 1); $("frames").textContent = "· " + timeline.length + " frames";
    fillPalettes();
    [["arrBtn", arrows], ["satBtn", showSat], ["smoothBtn", !!smooth], ["snowBtn", !!snow]].forEach(([id, on]) => $(id).classList.toggle("active", on));
    $("liveBtn").classList.add("active");
    showFrame(latestPastIndex(timeline));       // live radar, not the nowcast tail
    if (showCov) setCoverage(true);
    refreshAlerts();
    setInterval(async () => {                   // auto-refresh: pull new frames
      try {
        const m2 = await loadManifest();
        const t2 = buildTimeline(m2);
        if (!t2.length) return;
        const changed = t2.length !== timeline.length
          || t2[t2.length - 1].time !== timeline[timeline.length - 1].time
          || newestPastTime(t2) !== newestPastTime(timeline);
        if (!changed) return;
        const wasTime = tl && tl.current ? tl.current.time : null;
        manifest = m2; timeline = t2; satFrames = satelliteFrames(m2);
        tl = new Timeline(timeline);
        $("scrub").max = String(timeline.length - 1);
        $("frames").textContent = "· " + timeline.length + " frames";
        map.getStyle().layers.filter((l) => l.id.startsWith("radar-")).forEach((l) => { map.removeLayer(l.id); map.removeSource(l.id); });
        if (live) showFrame(latestPastIndex(timeline));
        else showFrame(wasTime != null ? nearestIndex(timeline, wasTime) : tl.i);
      } catch (e) { /* keep old frames */ }
    }, 60000);
  } catch (e) {
    document.body.insertAdjacentHTML("beforeend", `<div class="panel" style="position:fixed;top:50%;left:50%;transform:translate(-50%,-50%);padding:1rem;z-index:2000">Failed to load radar data: ${esc(e.message)}</div>`);
  }
});

import React, { useEffect, useMemo, useRef, useState } from "react";
import { MapContainer, TileLayer, GeoJSON, useMap, useMapEvents } from "react-leaflet";
import {
  loadManifest, buildTimeline, satelliteFrames, palettes,
  radarTemplate, satelliteTemplate, coverageTemplate,
  alertsUrl, alertColor, encodeState, decodeState,
  latestPastIndex, newestPastTime, nearestIndex,
} from "../../web/shared/librewxr-core.js";

const HOME = { lat: 37.3012, lon: -89.5182, z: 7 };
const SAVED = JSON.parse(localStorage.getItem("wxr.settings") || "{}");
const INIT = { ...HOME, color: 2, arrows: false, sat: false, coverage: false, smooth: 1, snow: 0, basemap: "dark", ...SAVED, ...decodeState(location.hash) };
// CARTO basemaps require a key since 2026-09 (watermarked without one).
const CARTO_KEY = "cb1_2xl8_1_d4f92c2f7a58fa2ca3198ad5";
const BASE_URL = {
  dark: `https://{s}.basemaps.cartocdn.com/dark_all/{z}/{x}/{y}.png?key=${CARTO_KEY}`,
  light: `https://{s}.basemaps.cartocdn.com/light_all/{z}/{x}/{y}.png?key=${CARTO_KEY}`,
  sat: "https://server.arcgisonline.com/ArcGIS/rest/services/World_Imagery/MapServer/tile/{z}/{y}/{x}",
};
const esc = (s) => String(s);

function AlertsLayer() {
  const [gj, setGj] = useState(null);
  const [n, setN] = useState(0);
  const map = useMap();
  const load = () => {
    const b = map.getBounds();
    fetch(alertsUrl([b.getWest(), b.getSouth(), b.getEast(), b.getNorth()]))
      .then((r) => (r.ok ? r.json() : null)).then((d) => { if (d) { setGj(d); setN((x) => x + 1); } }).catch(() => {});
  };
  useEffect(() => { load(); }, []);
  useMapEvents({ moveend: load });
  if (!gj) return null;
  return (
    <GeoJSON key={n} data={gj} pane="alerts"
      style={(f) => { const c = alertColor(f.properties && f.properties.severity); return { color: c, weight: 1.5, fillColor: c, fillOpacity: 0.12 }; }}
      onEachFeature={(f, layer) => {
        const p = f.properties || {};
        const ev = p.event || p.eventType || "Weather alert", sev = p.severity || "Unknown", head = p.headline || p.description || "";
        layer.bindPopup(`<div style="min-width:180px"><b>${esc(ev)}</b><div style="color:${alertColor(sev)};font-size:.72rem;text-transform:uppercase">${esc(sev)}</div>${head ? `<div style="margin-top:.3rem">${esc(String(head).slice(0, 240))}</div>` : ""}</div>`);
      }} />
  );
}

function MapRefs({ onMap }) { const map = useMap(); useEffect(() => onMap(map), [map]); useMapEvents({ moveend: () => onMap(map, true) }); return null; }

export default function App() {
  const [m, setM] = useState(null);
  const [idx, setIdx] = useState(0);
  const [playing, setPlaying] = useState(false);
  // Live-follow: pin to the newest OBSERVED frame; each manifest refresh
  // advances it. Scrubbing/playing disengages; the LIVE button re-engages.
  const [live, setLive] = useState(true);
  const [s, setS] = useState({ color: INIT.color, smooth: INIT.smooth, snow: INIT.snow, arrows: INIT.arrows, sat: INIT.sat, coverage: INIT.coverage, opacity: 0.85, basemap: INIT.basemap });
  const mapRef = useRef(null);
  const curTimeRef = useRef(null);

  useEffect(() => { loadManifest().then(setM).catch((e) => setM({ error: e.message })); }, []);
  useEffect(() => {                       // auto-refresh: pull new frames
    const t = setInterval(() => loadManifest().then((m2) =>
      setM((old) => {
        if (!old || old.error) return m2;
        const a = buildTimeline(old), b = buildTimeline(m2);
        const changed = a.length !== b.length
          || (b.length && a.length && b[b.length - 1].time !== a[a.length - 1].time)
          || newestPastTime(b) !== newestPastTime(a);
        return changed ? m2 : old;
      })).catch(() => {}), 60000);
    return () => clearInterval(t);
  }, []);
  const timeline = useMemo(() => (m && !m.error ? buildTimeline(m) : []), [m]);
  const satF = useMemo(() => (m && !m.error ? satelliteFrames(m) : []), [m]);
  const pals = useMemo(() => (m && !m.error ? palettes(m) : []), [m]);
  useEffect(() => {                       // timeline swapped: live → newest observed,
    if (!timeline.length) return;         // else stay on the same moment by time
    if (live) setIdx(latestPastIndex(timeline));
    else if (curTimeRef.current != null) setIdx(Math.max(0, nearestIndex(timeline, curTimeRef.current)));
  }, [timeline]);   // eslint-disable-line react-hooks/exhaustive-deps

  useEffect(() => {
    if (!playing || !timeline.length) return;
    const t = setInterval(() => setIdx((i) => (i + 1) % timeline.length), 500);
    return () => clearInterval(t);
  }, [playing, timeline.length]);

  const cur = timeline[idx];
  useEffect(() => { curTimeRef.current = cur ? cur.time : null; }, [cur]);
  const goLive = () => { setPlaying(false); setLive(true); if (timeline.length) setIdx(latestPastIndex(timeline)); };
  const set = (patch) => setS((p) => { const nx = { ...p, ...patch }; localStorage.setItem("wxr.settings", JSON.stringify(nx)); return nx; });
  const satForCur = useMemo(() => { if (!s.sat || !satF.length || !cur) return null; let b = satF[0]; for (const f of satF) if (f.time <= cur.time) b = f; return b; }, [s.sat, satF, cur]);

  const persistHash = (map) => { const c = map.getCenter(); history.replaceState(null, "", encodeState({ lat: c.lat, lon: c.lng, z: map.getZoom(), color: s.color, sat: s.sat, arrows: s.arrows, coverage: s.coverage })); };
  const onMap = (map, moved) => { mapRef.current = map; if (moved) persistHash(map); };

  if (m && m.error) return <div className="panel" style={center}>Failed to load radar: {m.error}</div>;
  if (!m) return <div className="panel" style={center}>Loading radar…</div>;

  const geo = () => navigator.geolocation.getCurrentPosition((p) => mapRef.current.setView([p.coords.latitude, p.coords.longitude], 9));
  const share = (e) => { navigator.clipboard.writeText(location.href); e.target.textContent = "✓"; setTimeout(() => (e.target.textContent = "🔗"), 1200); };
  const search = async (e) => { e.preventDefault(); const q = e.target.q.value.trim(); if (!q) return; try { const j = await (await fetch(`https://nominatim.openstreetmap.org/search?format=json&limit=1&q=${encodeURIComponent(q)}`)).json(); if (j[0]) mapRef.current.setView([+j[0].lat, +j[0].lon], 9); } catch {} };
  const arrowsVal = s.arrows ? (s.basemap === "light" ? "dark" : "light") : null;

  return (
    <>
      <MapContainer center={[INIT.lat, INIT.lon]} zoom={INIT.z} zoomControl={false} minZoom={2} style={{ position: "fixed", inset: 0, background: "#05060a" }}>
        <MapRefs onMap={onMap} />
        <Pane name="radar" z={350} /><Pane name="sat" z={340} /><Pane name="cov" z={330} /><Pane name="alerts" z={400} />
        <TileLayer url={BASE_URL[s.basemap]} subdomains="abcd" attribution="© OSM © CARTO/Esri" />
        {s.coverage && <TileLayer pane="cov" url={coverageTemplate({ size: 256 })} opacity={0.35} />}
        {satForCur && <TileLayer key={"sat" + satForCur.time} pane="sat" url={satelliteTemplate(satForCur.time, { size: 256, ext: "webp" })} opacity={0.7} />}
        {timeline.map((f) => (
          <TileLayer key={f.time} pane="radar" tileSize={256}
            url={radarTemplate(f.time, { size: 256, color: s.color, smooth: s.smooth, snow: s.snow, ext: "webp", arrows: arrowsVal })}
            opacity={cur && f.time === cur.time ? s.opacity : 0} />
        ))}
        <AlertsLayer />
      </MapContainer>

      <div className="topbar">
        <span className="brand panel">🌧️ Radar <span className="chip">react</span></span>
        <form className="search" onSubmit={search}><input name="q" placeholder="Search place…" autoComplete="off" /><button className="btn" type="submit">🔍</button></form>
        <div className="spacer" />
        <button className="btn" onClick={geo} title="My location">📍</button>
        <button className="btn" onClick={share} title="Copy link">🔗</button>
      </div>

      <div className="controls panel">
        <div className="row">
          <button className="btn" onClick={() => { setLive(false); setPlaying((p) => !p); }}>{playing ? "❚❚" : "▶︎"}</button>
          <input type="range" id="scrub" min={0} max={Math.max(0, timeline.length - 1)} value={idx} onChange={(e) => { setPlaying(false); setLive(false); setIdx(+e.target.value); }} />
          <button className={"btn live" + (live ? " active" : "")} onClick={goLive} title="Follow the latest radar"><span className="dot" />LIVE</button>
          <span className="time">{cur ? new Date(cur.time * 1000).toLocaleString([], { month: "short", day: "numeric", hour: "2-digit", minute: "2-digit" }) : "—"}{cur && cur.kind === "nowcast" ? <span className="chip forecast" style={{ marginLeft: 6 }}>FORECAST</span> : null}</span>
        </div>
        <div className="row toggles">
          <select value={s.color} onChange={(e) => set({ color: +e.target.value })}>{pals.map((p) => <option key={p.id} value={p.id}>{p.name}</option>)}</select>
          <button className={"btn" + (s.sat ? " active" : "")} onClick={() => set({ sat: !s.sat })}>🛰️ Sat</button>
          <button className={"btn" + (s.coverage ? " active" : "")} onClick={() => set({ coverage: !s.coverage })}>📡 Cov</button>
          <button className={"btn" + (s.arrows ? " active" : "")} onClick={() => set({ arrows: !s.arrows })}>➤ Arrows</button>
          <button className={"btn" + (s.smooth ? " active" : "")} onClick={() => set({ smooth: s.smooth ? 0 : 1 })}>Smooth</button>
          <button className={"btn" + (s.snow ? " active" : "")} onClick={() => set({ snow: s.snow ? 0 : 1 })}>Snow</button>
          <select value={s.basemap} onChange={(e) => set({ basemap: e.target.value })}><option value="dark">Dark</option><option value="light">Light</option><option value="sat">Satellite</option></select>
          <span className="grow" />
          <label className="legend" title="Radar opacity">◐<input type="range" min={0} max={100} value={s.opacity * 100} onChange={(e) => set({ opacity: e.target.value / 100 })} style={{ width: 90 }} /></label>
        </div>
        <div className="legend"><span className="mono">{(pals.find((p) => p.id === s.color) || {}).name || ""}</span><span className="bar" style={{ height: 10, flex: 1, borderRadius: 5, background: "linear-gradient(90deg,#04e60422,#04e604,#e6e604,#e68a04,#e60404,#a004a0)" }} /><span className="dim">· {timeline.length} frames</span></div>
      </div>
      <style>{controlsCss}</style>
    </>
  );
}

// react-leaflet Pane helper (v4 exposes <Pane>, but define a thin one via useMap for safety)
function Pane({ name, z }) { const map = useMap(); useEffect(() => { if (!map.getPane(name)) { const p = map.createPane(name); p.style.zIndex = z; if (name === "alerts") p.style.pointerEvents = "auto"; } }, [map]); return null; }

const center = { position: "fixed", top: "50%", left: "50%", transform: "translate(-50%,-50%)", padding: "1rem", zIndex: 2000 };
const controlsCss = `
.controls{position:fixed;left:12px;right:12px;bottom:12px;z-index:1000;padding:.7rem .8rem;display:flex;flex-direction:column;gap:.6rem}
@media(min-width:720px){.controls{right:auto;width:560px;max-width:calc(100vw - 24px)}}
.row{display:flex;align-items:center;gap:.5rem;flex-wrap:wrap}.grow{flex:1}#scrub{flex:1;min-width:120px}
.time{font-variant-numeric:tabular-nums;font-size:.82rem;min-width:7.5em;text-align:right}
.toggles{gap:.35rem}.toggles .btn{padding:.35rem .55rem;font-size:.78rem}
.legend{display:flex;align-items:center;gap:.5rem;font-size:.72rem;color:var(--dim)}.legend .bar{height:10px;flex:1;border-radius:5px}
.topbar{position:fixed;top:12px;left:12px;right:12px;z-index:1000;display:flex;gap:.5rem;align-items:center;pointer-events:none}.topbar>*{pointer-events:auto}
.brand{font-weight:650;font-size:.95rem;padding:.4rem .7rem}.search{flex:1;max-width:340px;display:flex;gap:.35rem}
.search input{flex:1;background:#1b2433cc;color:var(--text);border:1px solid var(--line);border-radius:8px;padding:.4rem .6rem;font:inherit;font-size:.85rem}
.spacer{flex:1}.leaflet-container{background:#05060a}
.leaflet-popup-content-wrapper,.leaflet-popup-tip{background:var(--panel-solid);color:var(--text);border:1px solid var(--line)}`;

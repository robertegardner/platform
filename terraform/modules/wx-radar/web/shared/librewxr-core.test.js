import { test } from "node:test";
import assert from "node:assert/strict";
import {
  radarTemplate, satelliteTemplate, coverageTemplate,
  buildTimeline, satelliteFrames, palettes,
  alertsUrl, alertColor, loadManifest, Timeline,
  encodeState, decodeState,
} from "./librewxr-core.js";

const MANIFEST = {
  version: "2.0",
  radar: {
    past: [
      { time: 100, path: "/v2/radar/100" },
      { time: 200, path: "/v2/radar/200" },
    ],
    nowcast: [
      { time: 300, path: "/v2/radar/300" },
      { time: 400, path: "/v2/radar/400" },
    ],
    colorSchemes: [
      { id: 0, name: "Black and White" },
      { id: 11, name: "MRMS CREF" },
    ],
  },
  satellite: { infrared: [{ time: 90, path: "/v2/satellite/90" }] },
};

test("radarTemplate builds a same-origin XYZ template with defaults (webp/512)", () => {
  assert.equal(
    radarTemplate(1783232400, { color: 11 }),
    "/v2/radar/1783232400/512/{z}/{x}/{y}/11/1_0.webp"
  );
});

test("radarTemplate honors size/smooth/snow/ext and appends arrows query", () => {
  assert.equal(
    radarTemplate(50, { size: 256, color: 2, smooth: 0, snow: 1, ext: "png", arrows: "light" }),
    "/v2/radar/50/256/{z}/{x}/{y}/2/0_1.png?arrows=light"
  );
});

test("satelliteTemplate and coverageTemplate", () => {
  assert.equal(satelliteTemplate(90), "/v2/satellite/90/512/{z}/{x}/{y}/0/0_0.webp");
  assert.equal(coverageTemplate(), "/v2/coverage/0/256/{z}/{x}/{y}/0/0_0.png");
});

test("templates accept a base override (cross-origin dev)", () => {
  assert.equal(
    radarTemplate(1, { base: "http://rtx-ai.srvr:8080", color: 0 }),
    "http://rtx-ai.srvr:8080/v2/radar/1/512/{z}/{x}/{y}/0/1_0.webp"
  );
});

test("buildTimeline concatenates past+nowcast in time order, tagging kind", () => {
  const t = buildTimeline(MANIFEST);
  assert.deepEqual(t.map((f) => f.time), [100, 200, 300, 400]);
  assert.deepEqual(t.map((f) => f.kind), ["past", "past", "nowcast", "nowcast"]);
});

test("buildTimeline tolerates a missing/empty manifest", () => {
  assert.deepEqual(buildTimeline(undefined), []);
  assert.deepEqual(buildTimeline({ radar: {} }), []);
});

test("palettes and satelliteFrames read from the manifest", () => {
  assert.deepEqual(palettes(MANIFEST), [
    { id: 0, name: "Black and White" },
    { id: 11, name: "MRMS CREF" },
  ]);
  assert.equal(satelliteFrames(MANIFEST)[0].kind, "satellite");
});

test("alertsUrl builds a bbox query [W,S,E,N]", () => {
  assert.equal(
    alertsUrl([-95, 35, -85, 42]),
    "/v2/alerts?bbox=-95,35,-85,42&simplify=1000"
  );
});

test("alertColor maps CAP severity, falling back to Unknown", () => {
  assert.equal(alertColor("Extreme"), alertColor("Extreme"));
  assert.notEqual(alertColor("Extreme"), alertColor("Minor"));
  assert.equal(alertColor("nonsense"), alertColor("Unknown"));
});

test("loadManifest fetches the same-origin manifest (injected fetch)", async () => {
  let called;
  const fetchImpl = async (u) => {
    called = u;
    return { ok: true, json: async () => MANIFEST };
  };
  const m = await loadManifest({ fetchImpl });
  assert.equal(called, "/public/weather-maps.json");
  assert.equal(m.version, "2.0");
});

test("loadManifest throws on non-ok response (best-effort caller decides)", async () => {
  const fetchImpl = async () => ({ ok: false, status: 503 });
  await assert.rejects(() => loadManifest({ fetchImpl }), /503/);
});

test("Timeline steps and wraps, starting at the newest frame", () => {
  const tl = new Timeline(buildTimeline(MANIFEST));
  assert.equal(tl.current.time, 400);       // starts at latest
  assert.equal(tl.isForecast(), true);       // 400 is nowcast
  assert.equal(tl.step(1).time, 100);        // wraps to oldest
  assert.equal(tl.isForecast(), false);
  assert.equal(tl.step(-1).time, 400);       // wraps backward
  assert.equal(tl.setIndex(0).time, 100);
});

test("encode/decode state round-trips through a URL hash", () => {
  const s = { lat: 37.3012, lon: -89.5182, z: 7, color: 11, sat: true, arrows: true };
  const hash = encodeState(s);
  assert.match(hash, /^#/);
  const back = decodeState(hash);
  assert.equal(back.lat, 37.3012);
  assert.equal(back.lon, -89.5182);
  assert.equal(back.z, 7);
  assert.equal(back.color, 11);
  assert.equal(back.sat, true);
  assert.equal(back.arrows, true);
});

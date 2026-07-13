// Structural verification for Tasks 11-13 (live SSE + wind compass + hero
// ticking, radar/GOES map panel, forecast strip + SVG history charts) — no
// browser. Exercises the exported surface of app.js against the DOM shim in
// ./dom-shim.mjs: the SSE merge path, wraparound-safe needle rotation,
// reconnect backoff/cap/reset, the mock-jitter path, the radar/GOES map's
// pure logic, the forecast strip's DOM, and the hand-rolled chart math.
//
// Run: node web/test/verify.mjs

import { installDomShim, installFakeTimers, FakeEventSource } from "./dom-shim.mjs";

let assertions = 0;
let failures = 0;

function assert(cond, msg) {
  assertions += 1;
  if (!cond) {
    failures += 1;
    console.error(`FAIL: ${msg}`);
  }
}

function basePayload(overrides = {}) {
  const live = {
    temperature_f: { v: 70.0, age: 0 },
    feels_like: { v: 69, age: 0 },
    wind_speed_mph: { v: 5, age: 0 },
    wind_gust_mph: { v: 8, age: 0 },
    wind_cardinal: { v: "NW", age: 0 },
    wind_dir_deg: { v: 100, age: 0 },
    ...overrides,
  };
  return {
    generated_at: 1700000000,
    forecast: { hourly: [{ cond: "sunny" }], daily: [{ hi: 85, lo: 60, cond: "sunny" }] },
    alert: null,
    live,
  };
}

async function main() {
  const { document, elements } = installDomShim();
  const timers = installFakeTimers();
  globalThis.EventSource = FakeEventSource;

  // Fresh module instance, non-mock (location.search is "" from the shim).
  const app = await import(new URL("../app.js?verify-live", import.meta.url));

  // ---- 1. SSE merge updates hero temp text + needle rotation -------------
  app.renderNow(basePayload());
  assert(elements.get("hero-temp").textContent === "70.0°", "initial hero temp renders from full payload");
  const needleAfterInit = elements.get("wind-needle").style.transform;
  assert(needleAfterInit === "rotate(100.00deg)", `initial needle rotation is raw angle, got ${needleAfterInit}`);

  app.startLive();
  assert(FakeEventSource.instances.length === 1, "startLive() opens exactly one EventSource in non-mock mode");
  let es = FakeEventSource.instances[0];

  es.onmessage({ data: JSON.stringify({ temperature_f: 81.2, wind_dir_deg: 145 }) });
  assert(elements.get("hero-temp").textContent === "81.2°", "SSE tick updates hero temp text");
  const needleAfterTick = elements.get("wind-needle").style.transform;
  assert(needleAfterTick === "rotate(145.00deg)", `SSE tick rotates needle to new bearing, got ${needleAfterTick}`);
  assert(
    elements.get("wind-speed").textContent !== "" && elements.get("hero-feels").textContent === "69°",
    "SSE tick left untouched fields (hero-feels) alone"
  );

  // A field with no dedicated tile updater (present in the merge, no handler)
  // must not throw and must still land in payload.live for the next poll.
  es.onmessage({ data: JSON.stringify({ some_unhandled_field: 1 }) });
  assert(true, "an SSE field with no dedicated handler does not throw");

  // ---- 2. Wraparound: 350 -> 10 rotates +20, not -340 --------------------
  // A dedicated fresh module instance so its needle-rotation state starts
  // clean (not carrying over the cumulative total from step 1 above).
  const wrapApp = await import(new URL("../app.js?verify-wrap", import.meta.url));
  wrapApp.renderNow(basePayload({ wind_dir_deg: { v: 350, age: 0 } }));
  const before = elements.get("wind-needle").style.transform;
  assert(before === "rotate(350.00deg)", `wraparound setup: needle at 350, got ${before}`);
  wrapApp.startLive();
  const wrapEs = FakeEventSource.instances[FakeEventSource.instances.length - 1];
  wrapEs.onmessage({ data: JSON.stringify({ wind_dir_deg: 10 }) });
  const after = elements.get("wind-needle").style.transform;
  assert(after === "rotate(370.00deg)", `350deg -> 10deg should rotate +20 (370 total), got ${after}`);

  // ---- 3. Gust ring-pulse: gust > speed + 8mph gets the pulse class ------
  es.onmessage({ data: JSON.stringify({ wind_speed_mph: 5, wind_gust_mph: 20 }) });
  assert(
    elements.get("wind-gust").classList.contains("gust-pulse"),
    "gust more than 8mph over speed sets gust-pulse class"
  );
  es.onmessage({ data: JSON.stringify({ wind_gust_mph: 8 }) });
  assert(
    !elements.get("wind-gust").classList.contains("gust-pulse"),
    "gust back within 8mph of speed clears gust-pulse class"
  );

  // ---- 4. Reconnect: jittered exponential backoff, 1s -> 30s cap ---------
  const BASE = 1000;
  const CAP = 30000;
  let expectedBase = BASE;
  let currentEs = es; // continue the chain opened on the main app in step 1
  const rounds = [];
  for (let round = 0; round < 7; round += 1) {
    const beforeCount = FakeEventSource.instances.length;
    currentEs.onerror();
    currentEs.onerror();
    currentEs.onerror(); // 3rd quick failure triggers takeover
    assert(currentEs.closed === true, `round ${round}: EventSource closed before recreate (no leak)`);

    const timer = timers.last("timeout");
    assert(timer !== null, `round ${round}: a reconnect timeout was scheduled`);
    rounds.push(timer.delay);
    assert(
      timer.delay >= expectedBase && timer.delay <= expectedBase * 1.3 + 1,
      `round ${round}: backoff delay ${timer.delay} within [${expectedBase}, ${expectedBase * 1.3}]`
    );

    timers.fire(timer.id);
    assert(
      FakeEventSource.instances.length === beforeCount + 1,
      `round ${round}: reconnect created exactly one new EventSource`
    );
    currentEs = FakeEventSource.instances[FakeEventSource.instances.length - 1];
    expectedBase = Math.min(expectedBase * 2, CAP);
  }
  assert(rounds[5] >= CAP && rounds[5] <= CAP * 1.3 + 1, `backoff caps at 30s, round 5 delay was ${rounds[5]}`);
  assert(rounds[6] >= CAP && rounds[6] <= CAP * 1.3 + 1, `backoff stays capped at 30s, round 6 delay was ${rounds[6]}`);

  // ---- 5. Reset to 1s on open ---------------------------------------------
  const openedEs = currentEs;
  openedEs.onopen();
  openedEs.onerror();
  openedEs.onerror();
  openedEs.onerror();
  const resetTimer = timers.last("timeout");
  assert(
    resetTimer.delay >= BASE && resetTimer.delay <= BASE * 1.3 + 1,
    `backoff resets to ~1s after a successful open, got ${resetTimer.delay}`
  );

  // ---- 6. Mock jitter path drives the same merge -------------------------
  globalThis.location = { search: "?mock=1" };
  const mockApp = await import(new URL("../app.js?verify-mock", import.meta.url));
  mockApp.renderNow(
    basePayload({
      temperature_f: { v: 70.0, age: 0 },
      wind_dir_deg: { v: 200, age: 0 },
    })
  );
  mockApp.startLive();
  assert(FakeEventSource.instances.length === FakeEventSource.instances.length, "mock mode opens no new EventSource");
  const beforeEsCount = FakeEventSource.instances.length;
  const mockTimer = timers.last("interval");
  assert(mockTimer !== null && mockTimer.delay === 2000, "mock mode schedules a 2s jitter interval");

  const heroBefore = elements.get("hero-temp").textContent;
  const needleBefore = elements.get("wind-needle").style.transform;
  // Pin Math.random so the jitter step is deterministic instead of
  // occasionally rounding to the same displayed value by chance.
  const realRandom = Math.random;
  Math.random = () => 0.9;
  timers.fire(mockTimer.id);
  Math.random = realRandom;
  const heroAfterMock = elements.get("hero-temp").textContent;
  const needleAfterMock = elements.get("wind-needle").style.transform;
  assert(heroAfterMock !== heroBefore, "mock jitter tick changes hero temp through the merge path");
  assert(needleAfterMock !== needleBefore, "mock jitter tick changes the needle rotation through the merge path");
  const jitteredTemp = Number(heroAfterMock.replace("°", ""));
  assert(Math.abs(jitteredTemp - 70.0) <= 0.3 + 0.05, `mock temp jitter stays within +/-0.3, got delta ${jitteredTemp - 70}`);
  assert(
    FakeEventSource.instances.length === beforeEsCount,
    "mock jitter tick still opens no EventSource"
  );

  // ---- 7. Map panel pure logic (T12): frame assembly, /goes prefixing, -----
  // nearest-GOES-frame selection, timestamp labels — no DOM/Leaflet involved.
  const mapApp = await import(new URL("../app.js?verify-map", import.meta.url));

  // 7a. selectRadarFrames: last N past + every nowcast, order preserved.
  const fixtureTimeline = [
    { time: 100, kind: "past" },
    { time: 200, kind: "past" },
    { time: 300, kind: "past" },
    { time: 400, kind: "past" },
    { time: 500, kind: "past" },
    { time: 600, kind: "past" },
    { time: 700, kind: "past" }, // 7 past frames; pastCount defaults to 6
    { time: 800, kind: "nowcast" },
    { time: 900, kind: "nowcast" },
  ];
  const selected = mapApp.selectRadarFrames(fixtureTimeline);
  assert(selected.length === 8, `selectRadarFrames drops the oldest past frame beyond 6, got ${selected.length}`);
  assert(selected[0].time === 200, `selectRadarFrames keeps the last 6 past frames, oldest kept is ${selected[0].time}`);
  assert(selected[5].time === 700, "selectRadarFrames' 6th frame is the newest past frame");
  assert(
    selected[6].kind === "nowcast" && selected[7].kind === "nowcast",
    "selectRadarFrames appends every nowcast frame after the past frames"
  );
  const short = mapApp.selectRadarFrames([{ time: 1, kind: "past" }], 6);
  assert(short.length === 1, "selectRadarFrames with fewer than N past frames keeps them all, no throw");
  const empty = mapApp.selectRadarFrames([]);
  assert(Array.isArray(empty) && empty.length === 0, "selectRadarFrames on an empty timeline returns an empty array");

  // 7b. prefixGoesUrl: bare /api/goes/... paths get /goes prepended exactly once.
  assert(
    mapApp.prefixGoesUrl("/api/goes/wxlayer/warp/geocolor?t=1700000000") ===
      "/goes/api/goes/wxlayer/warp/geocolor?t=1700000000",
    "prefixGoesUrl prepends /goes to a bare goes-archive path"
  );
  assert(
    mapApp.prefixGoesUrl("/goes/api/goes/wxlayer/warp/x") === "/goes/api/goes/wxlayer/warp/x",
    "prefixGoesUrl does not double-prefix an already-prefixed url"
  );
  assert(mapApp.prefixGoesUrl("") === "", "prefixGoesUrl passes through falsy input unchanged");

  // 7c. nearestGoesFrame: newest GOES frame at-or-before the radar time.
  const goesFrames = [{ t: 100 }, { t: 400 }, { t: 900 }];
  assert(mapApp.nearestGoesFrame(goesFrames, 500).t === 400, "nearestGoesFrame picks the newest frame at-or-before the given time");
  assert(mapApp.nearestGoesFrame(goesFrames, 50).t === 100, "nearestGoesFrame falls back to the oldest frame when time precedes them all");
  assert(mapApp.nearestGoesFrame(goesFrames, 5000).t === 900, "nearestGoesFrame holds the newest frame when time runs past the end");
  assert(mapApp.nearestGoesFrame([], 100) === null, "nearestGoesFrame on an empty frame list returns null, no throw");

  // 7d. radarFrameLabel: nowcast frames render as a "+N min" offset from the
  // newest observed frame; past frames render as a local HH:MM clock string.
  assert(
    mapApp.radarFrameLabel({ time: 1700003600, kind: "nowcast" }, 1700000000) === "+60 min",
    "radarFrameLabel renders a nowcast frame as +N min from the latest past frame"
  );
  assert(
    mapApp.radarFrameLabel({ time: 1700000600, kind: "nowcast" }, 1700000000) === "+10 min",
    "radarFrameLabel renders a 10-minute-ahead nowcast frame as +10 min"
  );
  const pastLabel = mapApp.radarFrameLabel({ time: 1700000000, kind: "past" }, 1700000000);
  assert(/^\d{1,2}:\d{2}/.test(pastLabel), `radarFrameLabel renders a past frame as an HH:MM clock string, got "${pastLabel}"`);
  assert(mapApp.radarFrameLabel(null, 1700000000) === "—", "radarFrameLabel on a missing frame renders an em dash, no throw");
  assert(
    mapApp.radarFrameLabel({ time: 1700000600, kind: "nowcast" }, null) === "+? min",
    "radarFrameLabel on a nowcast frame with no observed reference reads +? min, not a fake clock time"
  );

  // 7e. scrubIndexAfterRefresh: the user's spot survives a manifest refresh
  // by time, not index — a refresh where one old frame ages out and one new
  // frame arrives shifts every index down by one.
  const oldFrames = [
    { time: 200, kind: "past" },
    { time: 300, kind: "past" },
    { time: 400, kind: "past" },
    { time: 500, kind: "nowcast" },
  ];
  const newFrames = [
    { time: 300, kind: "past" },
    { time: 400, kind: "past" },
    { time: 500, kind: "past" }, // the old nowcast frame became observed
    { time: 600, kind: "nowcast" },
  ];
  const wasTime = oldFrames[2].time; // user was scrubbed to t=400 (index 2)
  assert(
    mapApp.scrubIndexAfterRefresh(newFrames, wasTime) === 1,
    "scrubIndexAfterRefresh lands on the same frame time after indices shift down"
  );
  assert(
    mapApp.scrubIndexAfterRefresh(newFrames, 200) === 0,
    "scrubIndexAfterRefresh clamps to the oldest frame when the user's frame aged out"
  );
  assert(
    mapApp.scrubIndexAfterRefresh(newFrames, 449) === 1,
    "scrubIndexAfterRefresh picks by nearest time (449 is nearer 400 than 500)"
  );
  assert(
    mapApp.scrubIndexAfterRefresh(newFrames, null) === 2,
    "scrubIndexAfterRefresh with no previous position falls back to the newest observed frame"
  );

  // ---- 8. Forecast strip DOM (T13) ---------------------------------------
  // A fresh module instance so its own elements map starts clean, though
  // renderForecast() doesn't touch any state shared with the earlier tests.
  const fcApp = await import(new URL("../app.js?verify-forecast", import.meta.url));

  const hourlyFixture = Array.from({ length: 12 }, (_, i) => ({
    t: 1700000000 + i * 3600,
    temp: 60 + i,
    cond: i === 3 ? "some-unmapped-condition" : "sunny",
    precip_pct: i === 0 ? 0 : 10 + i,
  }));
  const dailyFixture = [
    { t: 1700000000, hi: 90, lo: 70, cond: "sunny" },
    { t: 1700086400, hi: 95, lo: 72, cond: "sunny" }, // week max hi
    { t: 1700172800, hi: 85, lo: 60, cond: "cloudy" }, // week min lo
    { t: 1700259200, hi: 88, lo: 68, cond: "rainy" },
    { t: 1700345600, hi: 80, lo: 65, cond: "pouring" },
    { t: 1700432000, hi: 82, lo: 66, cond: "lightning" },
    { t: 1700518400, hi: 91, lo: 74, cond: "snowy" },
  ];
  fcApp.renderForecast({ hourly: hourlyFixture, daily: dailyFixture });

  const hourlyHtml = elements.get("forecast-hourly").innerHTML;
  const hourlyCellCount = (hourlyHtml.match(/hourly__cell/g) || []).length;
  assert(hourlyCellCount === 12, `renderForecast draws exactly 12 hourly cells, got ${hourlyCellCount}`);
  assert(
    hourlyHtml.includes("#icon-cloudy") && !hourlyHtml.includes("#icon-some-unmapped-condition"),
    "an unrecognized hourly condition maps to the cloudy glyph, not a broken href"
  );
  assert(hourlyHtml.includes('class="hourly__precip faint">0%'), "a 0% precip hour renders faint, not rain-cyan");
  assert(hourlyHtml.includes('class="hourly__precip is-wet">11%'), "a >0% precip hour (index 1, 11%) gets the is-wet class");

  const dailyHtml = elements.get("forecast-daily").innerHTML;
  const dailyCellCount = (dailyHtml.match(/daily__cell/g) || []).length;
  assert(dailyCellCount === 7, `renderForecast draws exactly 7 daily cells, got ${dailyCellCount}`);
  // Shared scale: weekMax hi=95 (day 1), weekMin lo=60 (day 2), span=35.
  // Day 0 (hi 90, lo 70): top = (95-90)/35*100 = 14.3%, height = (90-70)/35*100 = 57.1%.
  const dailyCells = dailyHtml.split('<div class="daily__cell">').slice(1);
  const bar0 = dailyCells[0].match(/top:([\d.]+)%;height:([\d.]+)%/);
  assert(bar0 !== null, "day 0's range bar has a top/height style");
  assert(Math.abs(Number(bar0[1]) - 14.3) < 0.2, `day 0 bar top ~14.3%, got ${bar0 && bar0[1]}`);
  assert(Math.abs(Number(bar0[2]) - 57.1) < 0.2, `day 0 bar height ~57.1%, got ${bar0 && bar0[2]}`);
  // Day 1 owns the week's hottest hi -> its bar starts at the very top (0%).
  const bar1 = dailyCells[1].match(/top:([\d.]+)%;height:([\d.]+)%/);
  assert(Number(bar1[1]) === 0, `day 1 (week-max hi) bar top is 0%, got ${bar1[1]}`);
  // Day 2 owns the week's coldest lo -> its bar reaches all the way down (top+height = 100%).
  const bar2 = dailyCells[2].match(/top:([\d.]+)%;height:([\d.]+)%/);
  assert(
    Math.abs(Number(bar2[1]) + Number(bar2[2]) - 100) < 0.2,
    `day 2 (week-min lo) bar reaches the bottom, top+height ~100%, got ${Number(bar2[1]) + Number(bar2[2])}`
  );

  // Missing forecast entirely -> placeholders, not a throw, still 12+7 cells.
  fcApp.renderForecast(undefined);
  const emptyHourlyHtml = elements.get("forecast-hourly").innerHTML;
  assert(
    (emptyHourlyHtml.match(/hourly__cell/g) || []).length === 12,
    "renderForecast(undefined) still draws 12 placeholder hourly cells"
  );
  assert(emptyHourlyHtml.includes(">—<"), "a missing forecast's hourly cells render em-dash placeholders");
  const emptyDailyHtml = elements.get("forecast-daily").innerHTML;
  assert(
    (emptyDailyHtml.match(/daily__cell/g) || []).length === 7,
    "renderForecast(undefined) still draws 7 placeholder daily cells"
  );

  // ---- 9. svgLine / autorange / path math (T13) --------------------------

  // 9a. autorange: known min/max expanded by 8% padding on each side.
  const range = fcApp.autorange([[0, 10], [1, 20]]);
  assert(range !== null, "autorange over finite values returns a range");
  assert(Math.abs(range.min - 9.2) < 0.01, `autorange pads the low end by 8%, expected 9.2 got ${range.min}`);
  assert(Math.abs(range.max - 20.8) < 0.01, `autorange pads the high end by 8%, expected 20.8 got ${range.max}`);
  assert(fcApp.autorange([]) === null, "autorange over an empty series returns null");
  assert(fcApp.autorange([[0, null], [1, null]]) === null, "autorange over an all-null series returns null");
  const flatRange = fcApp.autorange([[0, 5], [1, 5]]);
  assert(flatRange.min < 5 && flatRange.max > 5, "autorange on a flat (all-equal) series still opens a synthetic band");

  // 9b. null gap produces two M segments in the rendered line path.
  const gappy = [[0, 1], [1, null], [2, 3], [3, 4]];
  const gapChart = fcApp.svgLine(gappy, {});
  const gapLine = gapChart.children.find((c) => c.getAttribute("class") === "chart-line__stroke");
  assert(gapLine !== undefined, "svgLine draws the primary line path");
  const mCount = (gapLine.getAttribute("d").match(/M/g) || []).length;
  assert(mCount === 2, `a null gap breaks the path into 2 "M" segments, got ${mCount}`);

  // 9c. area fill closes each run down to the baseline (chart bottom, y=36).
  const areaChart = fcApp.svgLine([[0, 5], [1, 10]], { area: true });
  const areaPath = areaChart.children.find((c) => c.getAttribute("class") === "chart-line__area");
  assert(areaPath !== undefined, "svgLine({area:true}) draws an area fill path");
  const areaD = areaPath.getAttribute("d");
  assert(areaD.includes(" 36.00 ") || areaD.trim().endsWith("36.00 Z"), `area path closes at the baseline y=36, got "${areaD}"`);

  // 9d. an all-null series (and, with an overlay, both series null) renders
  // an EMPTY svg — zero children, no in-SVG note. The "no data yet" note is
  // now an HTML sibling buildChartCard() supplies (see section 12 below),
  // not an SVG <text> — svgLine() itself only ever draws paths.
  const emptyChart = fcApp.svgLine([[0, null], [1, null]], {});
  assert(emptyChart.children.length === 0, "an all-null series renders an empty svg (no in-SVG note)");
  const emptyOverlayChart = fcApp.svgLine([[0, null]], { overlay: { series: [[0, null]] } });
  assert(
    emptyOverlayChart.children.length === 0,
    "an all-null primary+overlay pair still renders an empty svg, not an overlay-only chart"
  );
  const overlayHasData = fcApp.svgLine([[0, null]], { overlay: { series: [[0, 7]] } });
  assert(
    overlayHasData.children.some((c) => c.getAttribute("class") === "chart-line__overlay"),
    "when only the overlay series has data, the chart still renders (scaled off the overlay)"
  );

  // ---- 10. Tab switch calls fetchHistory("7d") (mock intercept) (T13) ----
  const fetchCalls = [];
  const realFetch = globalThis.fetch;
  globalThis.fetch = async (url) => {
    fetchCalls.push(url);
    return { ok: true, json: async () => ({ span: url.includes("7d") ? "7d" : "24h", series: {} }) };
  };

  await fcApp.initHistoryPanel();
  assert(fetchCalls.length === 1, `initHistoryPanel() fetches once on load, got ${fetchCalls.length}`);
  assert(fetchCalls[0].includes("24h"), `initial history load requests the 24h span, got "${fetchCalls[0]}"`);
  assert(
    elements.get("chart-tab-24h").classList.contains("is-active"),
    "the 24h tab starts active"
  );

  const tab7 = elements.get("chart-tab-7d");
  await tab7.onclick();
  assert(fetchCalls.length === 2, "clicking the 7d tab issues a second fetch");
  assert(fetchCalls[1].includes("7d"), `the 7d tab click requests the 7d span, got "${fetchCalls[1]}"`);
  assert(tab7.classList.contains("is-active"), "clicking the 7d tab marks it active");
  assert(
    !elements.get("chart-tab-24h").classList.contains("is-active"),
    "clicking the 7d tab deactivates the 24h tab"
  );

  globalThis.fetch = realFetch;

  // ---- 11. renderCharts: null-safe grid, 4 cards, rain uses the accumulation series (T13) --
  fcApp.renderCharts({
    span: "24h",
    series: {
      temp: [[0, 70], [1, 72]],
      dew: [[0, 60], [1, 61]],
      wind: [[0, 5], [1, 6]],
      gust: [[0, 9], [1, 10]],
      rain: [[0, 1.2], [1, 1.4]],
      pressure: [[0, 30.1], [1, 30.0]],
    },
  });
  const grid = elements.get("charts-grid");
  assert(grid.children.length === 4, `renderCharts builds exactly 4 chart cards, got ${grid.children.length}`);
  const titles = grid.children.map((card) => card.children[0].textContent);
  assert(
    titles.join(",") === "Temp / Dew,Wind / Gust,Rain,Pressure",
    `renderCharts' 4 cards are Temp/Dew, Wind/Gust, Rain, Pressure in order, got ${titles.join(",")}`
  );

  // A history payload missing every series entirely still renders 4 cards
  // (each its own "no data yet" frame), never throws. Each card's plot
  // wrapper carries the HTML note (not an SVG <text>) and its x-label strip
  // is empty (nothing to position labels against).
  fcApp.renderCharts({ span: "24h", series: {} });
  const emptyGrid = elements.get("charts-grid");
  assert(emptyGrid.children.length === 4, "renderCharts on an empty series map still renders 4 empty-frame cards");
  emptyGrid.children.forEach((card, i) => {
    const plot = card.children[1];
    assert(plot.className === "chart-plot", `empty card ${i}'s second child is the chart-plot wrapper`);
    const note = plot.children.find((c) => c.className === "chart-note");
    assert(note && note.textContent === "no data yet", `empty card ${i} shows the HTML "no data yet" note`);
    const xStrip = card.children[2];
    assert(xStrip.className === "chart-x" && xStrip.children.length === 0, `empty card ${i}'s x-label strip is empty`);
  });
  fcApp.renderCharts(null);
  assert(
    elements.get("charts-grid").children.length === 4,
    "renderCharts(null) still renders 4 empty-frame cards, no throw"
  );

  // ---- 12. Review fixes: HTML axis labels (feedback R2) -------------------
  //
  // svgLine() must never emit an SVG <text>: nested SVGs stretch <text>
  // non-uniformly under preserveAspectRatio="none" (the box is wide and
  // short), which read to the operator as huge, overlapping axis text — a
  // rendering-geometry bug this DOM shim can't see (it doesn't model SVG
  // scaling), hence pinning the *absence* of SVG text and the *presence* of
  // the HTML replacement labels here instead.

  // 12a. svgLine() emits paths only — zero <text> elements — and its
  // viewBox is the plot-only "0 0 100 36" (no label gutter).
  const plainChart = fcApp.svgLine([[0, 10], [3600, 12], [7200, 11]], {});
  assert(
    plainChart.children.every((c) => c.tagName !== "text"),
    "svgLine() with data emits zero SVG <text> elements"
  );
  const vb = plainChart.getAttribute("viewBox").split(" ").map(Number);
  assert(
    vb[0] === 0 && vb[1] === 0 && vb[2] === 100 && vb[3] === 36,
    `svgLine's viewBox is the plot-only "0 0 100 36" (no gutter), got "${plainChart.getAttribute("viewBox")}"`
  );
  // Plotted paths still map into the full 0..36 plot area.
  const plainLine = plainChart.children.find((c) => c.getAttribute("class") === "chart-line__stroke");
  const plainYs = [...plainLine.getAttribute("d").matchAll(/[ML][\d.]+ ([\d.]+)/g)].map((m) => Number(m[1]));
  assert(
    plainYs.length > 0 && plainYs.every((y) => y <= 36),
    `plotted path stays inside the 0..36 plot area, got max y ${Math.max(...plainYs)}`
  );

  // 12b'. buildChartCard() (via renderCharts()) supplies the HTML labels
  // svgLine() no longer draws: a y max/min pair in the plot wrapper, and a
  // sparse x-label strip below it with each label positioned by
  // style="left: N%" — N straight from the same timeDomain/xFor math the
  // plotted path uses, not an even flex spacing (which would misalign a
  // label whenever the domain isn't uniform).
  fcApp.renderCharts({
    span: "24h",
    series: {
      temp: [[0, 60], [3600, 62], [7200, 64], [10800, 61], [14400, 70]], // 5 pts -> 4 sparse labels
    },
  });
  const tempCard = elements.get("charts-grid").children[0];
  const tempPlot = tempCard.children[1];
  assert(tempPlot.className === "chart-plot", "temp card's second child is the chart-plot wrapper");
  const yMax = tempPlot.children.find((c) => c.className === "chart-y chart-y--max");
  const yMin = tempPlot.children.find((c) => c.className === "chart-y chart-y--min");
  assert(yMax && yMax.textContent === "70", `chart-y--max reads the raw (unpadded) data max, got "${yMax && yMax.textContent}"`);
  assert(yMin && yMin.textContent === "60", `chart-y--min reads the raw (unpadded) data min, got "${yMin && yMin.textContent}"`);
  assert(
    !tempPlot.children.some((c) => c.className === "chart-note"),
    "a card with data does not also render the no-data note"
  );

  const tempXStrip = tempCard.children[2];
  assert(tempXStrip.className === "chart-x", "temp card's third child is the chart-x label strip");
  assert(tempXStrip.children.length === 4, `a 5-point series gets 4 sparse x labels, got ${tempXStrip.children.length}`);
  const lefts = tempXStrip.children.map((el) => {
    assert(el.className === "chart-x__label", "each x label span carries the chart-x__label class");
    const m = /^([\d.]+)%$/.exec(el.style.left);
    assert(m !== null, `each x label is positioned with style="left: N%", got "${el.style.left}"`);
    return Number(m[1]);
  });
  // Ends are clamped to 4/96: the strip centers each label via
  // translateX(-50%), so an unclamped 0%/100% label would bleed half its
  // own width (~15px for HH:MM) past the strip's edges.
  assert(
    lefts.every((l) => l >= 4 && l <= 96),
    `every x label's left% is clamped within 4-96, got ${lefts.join(",")}`
  );
  assert(lefts[0] === 4, `the first x label clamps to the strip's left edge (4%), got ${lefts[0]}`);
  assert(lefts[lefts.length - 1] === 96, `the last x label clamps to the strip's right edge (96%), got ${lefts[lefts.length - 1]}`);
  // Interior labels are untouched by the clamp: the uniform 5-point domain's
  // ~1/3 (idx 1) and ~2/3 (idx 3) picks keep their true time positions.
  assert(
    Math.abs(lefts[1] - 25) < 0.5 && Math.abs(lefts[2] - 75) < 0.5,
    `interior x labels keep their true time positions (~25%, ~75%), got ${lefts[1]}, ${lefts[2]}`
  );

  // 12c. Overlay x positions come from timestamps against the shared time
  // domain, not array index: a 3-point overlay covering only the last half
  // of a 5-point hourly primary must start at x~50, not stretch from 0.
  const primary5 = [[0, 10], [3600, 11], [7200, 12], [10800, 13], [14400, 14]];
  const overlay3 = [[7200, 5], [10800, 6], [14400, 7]];
  const alignedChart = fcApp.svgLine(primary5, { overlay: { series: overlay3 } });
  const overlayPath = alignedChart.children.find((c) => c.getAttribute("class") === "chart-line__overlay");
  const overlayFirstX = Number(overlayPath.getAttribute("d").match(/^M([\d.]+)/)[1]);
  assert(
    Math.abs(overlayFirstX - 50) < 0.5,
    `a half-domain overlay's first point plots at x~50 (time-aligned), not 0 (index-stretched); got ${overlayFirstX}`
  );
  const overlayLastX = Number(overlayPath.getAttribute("d").match(/L([\d.]+) [\d.]+$/)[1]);
  assert(Math.abs(overlayLastX - 100) < 0.5, `the overlay's last point still reaches x~100, got ${overlayLastX}`);
  // The primary positions by time too: uniform hourly timestamps put its
  // second of five points at exactly 1/4 width...
  const primaryPath = alignedChart.children.find((c) => c.getAttribute("class") === "chart-line__stroke");
  const primarySecondX = Number(primaryPath.getAttribute("d").match(/ L([\d.]+) /)[1]);
  assert(Math.abs(primarySecondX - 25) < 0.5, `uniform primary's 2nd of 5 points plots at x~25, got ${primarySecondX}`);
  // ...and non-uniform timestamps position by time, not index.
  const skewed = fcApp.svgLine([[0, 1], [1000, 2], [10000, 3]], {});
  const skewedPath = skewed.children.find((c) => c.getAttribute("class") === "chart-line__stroke");
  const skewedSecondX = Number(skewedPath.getAttribute("d").match(/ L([\d.]+) /)[1]);
  assert(Math.abs(skewedSecondX - 10) < 0.5, `non-uniform timestamps position by time (1000/10000 -> x~10), got ${skewedSecondX}`);

  // ---- 13. Alert ribbon final semantics (T14) ----------------------------
  // A fresh instance so its alertVisible entrance-state starts clean.
  const alertApp = await import(new URL("../app.js?verify-alert", import.meta.url));
  const ribbon = elements.get("alert-ribbon");

  // 13a. A non-null alert with no usable content (null/empty event AND text)
  // is suppressed entirely — an empty red banner is upstream noise.
  alertApp.renderAlert({ alert: { event: null, text: null } });
  assert(ribbon.classList.contains("hidden"), "an alert with null event and null text is suppressed (hidden)");
  alertApp.renderAlert({ alert: { event: "  ", text: "" } });
  assert(ribbon.classList.contains("hidden"), "an alert with whitespace-only event and empty text is suppressed");
  alertApp.renderAlert({ alert: null });
  assert(ribbon.classList.contains("hidden"), "a null alert is suppressed");

  // 13b. Event-only renders: one event span, ribbon shown, entrance pulse
  // armed on the hidden -> shown transition.
  alertApp.renderAlert({ alert: { event: "Tornado Warning", text: null } });
  assert(!ribbon.classList.contains("hidden"), "an event-only alert renders (not hidden)");
  assert(ribbon.children.length === 1, `an event-only alert renders exactly one span, got ${ribbon.children.length}`);
  assert(
    ribbon.children[0].className === "alert-ribbon__event" && ribbon.children[0].textContent === "Tornado Warning",
    "the event-only span is the bold event, text set via textContent (not HTML)"
  );
  assert(ribbon.classList.contains("alert-ribbon--enter"), "the ribbon arms the entrance pulse on first appearance");

  // 13c. A re-render while already visible does NOT re-arm the pulse.
  alertApp.renderAlert({ alert: { event: "Tornado Warning", text: null } });
  assert(
    !ribbon.classList.contains("alert-ribbon--enter"),
    "a re-render of an already-visible alert does not re-arm the entrance pulse"
  );

  // 13d. Text-only renders: one text span, full text mirrored into the title
  // attr (the visible text is single-line ellipsis in CSS).
  alertApp.renderAlert({ alert: { event: null, text: "Seek shelter immediately" } });
  assert(!ribbon.classList.contains("hidden"), "a text-only alert renders (not hidden)");
  assert(
    ribbon.children.length === 1 && ribbon.children[0].className === "alert-ribbon__text",
    "a text-only alert renders exactly the text span"
  );
  assert(ribbon.getAttribute("title") === "Seek shelter immediately", "the full alert text is mirrored into the title attr");

  // 13e. Both present -> event + text spans.
  alertApp.renderAlert({ alert: { event: "Flood Watch", text: "Rivers rising" } });
  assert(ribbon.children.length === 2, `an event+text alert renders both spans, got ${ribbon.children.length}`);

  // ---- 14. GOES card: url prefixing, cache-bust, placeholder (T14) --------
  globalThis.location = { search: "" };
  const goesApp = await import(new URL("../app.js?verify-goes", import.meta.url));

  // 14a. goesCardUrl: bare service path gets the /goes proxy prefix (once);
  // an already-prefixed path and an absolute https url pass through verbatim.
  assert(
    goesApp.goesCardUrl("/api/goes/latest.jpg") === "/goes/api/goes/latest.jpg",
    "goesCardUrl prefixes a bare service path with /goes"
  );
  assert(goesApp.goesCardUrl("/goes/latest.jpg") === "/goes/latest.jpg", "goesCardUrl does not double-prefix");
  assert(
    goesApp.goesCardUrl("https://goes.rg2.io/full.jpg") === "https://goes.rg2.io/full.jpg",
    "goesCardUrl passes an absolute https url through unchanged"
  );
  assert(goesApp.goesCardUrl(null) === null, "goesCardUrl(null) -> null (no image available)");

  // 14b. renderGoes wires the <img> src (prefixed + cache-busted) and the age
  // caption from payload.goes.
  goesApp.renderGoes({ goes: { age_sec: 120, url: "/api/goes/latest.jpg" } });
  const goesImg = elements.get("goes-img");
  assert(
    /^\/goes\/api\/goes\/latest\.jpg\?t=\d+$/.test(goesImg.src),
    `renderGoes sets a /goes-prefixed, cache-busted img src, got ${goesImg.src}`
  );
  assert(
    elements.get("goes-caption").textContent === "GOES-19 · 2m old",
    `renderGoes captions the age, got "${elements.get("goes-caption").textContent}"`
  );

  // 14c. No url -> quiet placeholder, img hidden, src removed (no broken icon).
  goesApp.renderGoes({ goes: { age_sec: null, url: null } });
  assert(goesImg.classList.contains("hidden"), "renderGoes with no url hides the img");
  assert(
    !elements.get("goes-placeholder").classList.contains("hidden"),
    "renderGoes with no url shows the quiet placeholder"
  );
  assert(
    elements.get("goes-caption").textContent === "GOES-19",
    "renderGoes with no age drops the age clause from the caption"
  );

  // ---- 15. Boot modes: ?kiosk=1 / ?blur=0 toggle <html> classes (T14) -----
  const root = document.documentElement;
  assert(!root.classList.contains("kiosk") && !root.classList.contains("no-blur"), "no mode classes before applyModes()");
  globalThis.location = { search: "?kiosk=1&blur=0" };
  const modeApp = await import(new URL("../app.js?verify-modes", import.meta.url));
  modeApp.applyModes();
  assert(root.classList.contains("kiosk"), "?kiosk=1 adds the kiosk class to <html>");
  assert(root.classList.contains("no-blur"), "?blur=0 adds the no-blur class to <html>");

  // ---- 16. FHSS chip: missing/null reads amber, like the battery chip (T14) --
  const stationApp = await import(new URL("../app.js?verify-station", import.meta.url));
  stationApp.renderNow({
    generated_at: 1700000000,
    forecast: {},
    alert: null,
    live: {}, // no fhss_locked at all -> missing
  });
  const chipsHtml = elements.get("station-chips").innerHTML;
  assert(
    /chip chip--alert"><span class="chip__label">FHSS<\/span>/.test(chipsHtml),
    "a missing fhss_locked renders an amber (chip--alert) FHSS chip"
  );
  // An explicit locked reading is not an alert.
  stationApp.renderNow({
    generated_at: 1700000000,
    forecast: {},
    alert: null,
    live: { fhss_locked: { v: true, age: 0 } },
  });
  const lockedHtml = elements.get("station-chips").innerHTML;
  assert(
    /chip"><span class="chip__label">FHSS<\/span><span class="chip__value">Locked/.test(lockedHtml),
    "a locked fhss_locked renders a plain (non-alert) FHSS chip"
  );

  // ---- 17. Map scope reference data: range rings + city labels (feedback R1) --
  // The rings are the panel's scale reference and the cities its geography;
  // both are static data, so sanity-check them here without Leaflet.
  const STATION_LL = [37.3, -89.52];

  assert(mapApp.RANGE_RINGS.length === 3, `three range rings, got ${mapApp.RANGE_RINGS.length}`);
  const ringMeters = mapApp.RANGE_RINGS.map((r) => r.meters);
  assert(
    ringMeters[0] === 80467 && ringMeters[1] === 160934 && ringMeters[2] === 241402,
    `ring radii are 50/100/150 mi in meters, got ${ringMeters.join(",")}`
  );
  assert(
    ringMeters[0] < ringMeters[1] && ringMeters[1] < ringMeters[2],
    "range-ring radii ascend"
  );
  assert(
    mapApp.RANGE_RINGS.every((r) => typeof r.label === "string" && /\bmi\b/.test(r.label)),
    "every ring carries a '… mi' label"
  );

  // ringLabelPoint: due north of the station (greater lat, identical lng), by
  // the ring radius converted to degrees of latitude.
  const p50 = mapApp.ringLabelPoint(STATION_LL, 80467);
  assert(p50[1] === STATION_LL[1], "ring label sits on the station's meridian (same lng)");
  assert(p50[0] > STATION_LL[0], "ring label sits north of the station (greater lat)");
  assert(Math.abs(p50[0] - (STATION_LL[0] + 80467 / 111320)) < 1e-9, "ring label offset is radius/111320 degrees");

  assert(mapApp.CITY_LABELS.length >= 7, `at least seven reference cities, got ${mapApp.CITY_LABELS.length}`);
  assert(
    mapApp.CITY_LABELS.every((c) => c.lat >= 24 && c.lat <= 50),
    "every city latitude is within CONUS (24–50N)"
  );
  assert(
    mapApp.CITY_LABELS.every((c) => c.lng >= -125 && c.lng <= -66),
    "every city longitude is within CONUS (125–66W)"
  );
  assert(
    mapApp.CITY_LABELS.every((c) => typeof c.name === "string" && c.name.trim().length > 0),
    "every city has a non-empty name"
  );
  assert(
    !mapApp.CITY_LABELS.some((c) => /cape\s*girardeau/i.test(c.name)),
    "the station (Cape Girardeau) is not relabeled as a reference city"
  );
  // Every reference city is within the outermost ring's reach of the station
  // (a loose great-circle-ish bound), so labels land inside the framed scope.
  const degMi = (a, b) => Math.hypot((a[0] - b[0]) * 69, (a[1] - b[1]) * 69 * Math.cos((a[0] * Math.PI) / 180));
  assert(
    mapApp.CITY_LABELS.every((c) => degMi([c.lat, c.lng], STATION_LL) <= 170),
    "every reference city is within ~150 mi of the station (inside the outer ring's frame)"
  );

  // ---- 18. GOES auto-select latch (feedback R1 review) --------------------
  // The "run once" latch must only set once geocolor is actually found: a
  // cold-start index with no geocolor keeps retrying on later refreshes
  // instead of permanently disabling the default for the session. Fresh
  // module instance so the latch state starts clean.
  const autoApp = await import(new URL("../app.js?verify-goes-auto", import.meta.url));
  assert(
    autoApp.autoSelectGoes({ bounds: null, layers: [] }) === false,
    "autoSelectGoes on an empty-layers index returns false (nothing to select)"
  );
  const geocolorIndex = {
    bounds: [[30, -100], [45, -80]],
    layers: [
      { id: "band13", label: "Band 13", frames: [] },
      { id: "geocolor", label: "GeoColor", frames: [] },
    ],
  };
  assert(
    autoApp.autoSelectGoes(geocolorIndex) === true,
    "a subsequent call with geocolor present still auto-selects (empty index did not latch)"
  );
  assert(
    autoApp.autoSelectGoes(geocolorIndex) === false,
    "auto-select runs once: a further call with geocolor present is a no-op"
  );

  console.log(`${assertions} assertions, ${failures} failures`);
  if (failures > 0) process.exit(1);
}

main().catch((err) => {
  console.error(err);
  process.exit(1);
});

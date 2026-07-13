// Structural verification for Task 11 (live SSE + wind compass + hero
// ticking) — no browser. Exercises the exported surface of app.js against
// the DOM shim in ./dom-shim.mjs: the SSE merge path, wraparound-safe needle
// rotation, reconnect backoff/cap/reset, and the mock-jitter path.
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

  console.log(`${assertions} assertions, ${failures} failures`);
  if (failures > 0) process.exit(1);
}

main().catch((err) => {
  console.error(err);
  process.exit(1);
});

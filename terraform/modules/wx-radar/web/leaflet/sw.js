/* sw.js — minimal PWA service worker for the Leaflet radar client.
 *
 * Caches ONLY the static app shell (cache-first, version-keyed): the page,
 * app code, shared core/design, and the Leaflet vendor files. Everything
 * else — the manifest poll, radar/satellite tiles, alerts — goes straight
 * to the network so a "live" display is never served stale data. Bump
 * VERSION whenever a shell file changes; the provisioner re-pushes the web
 * root and the new worker retires the old cache on activate.
 */
const VERSION = "wxr-shell-v1";
const SHELL = [
  "/leaflet/",
  "/leaflet/app.js",
  "/leaflet/manifest.json",
  "/shared/librewxr-core.js",
  "/shared/design.css",
  "https://unpkg.com/leaflet@1.9.4/dist/leaflet.css",
  "https://unpkg.com/leaflet@1.9.4/dist/leaflet.js",
];

self.addEventListener("install", (e) => {
  e.waitUntil(caches.open(VERSION).then((c) => c.addAll(SHELL)).then(() => self.skipWaiting()));
});

self.addEventListener("activate", (e) => {
  e.waitUntil(
    caches.keys()
      .then((keys) => Promise.all(keys.filter((k) => k !== VERSION).map((k) => caches.delete(k))))
      .then(() => self.clients.claim()),
  );
});

self.addEventListener("fetch", (e) => {
  const url = new URL(e.request.url);
  const key = url.origin === location.origin ? url.pathname : e.request.url;
  if (!SHELL.includes(key)) return;                    // data/tiles: network only
  e.respondWith(
    caches.match(e.request).then((hit) =>
      hit ||
      fetch(e.request).then((res) => {
        const copy = res.clone();
        caches.open(VERSION).then((c) => c.put(e.request, copy));
        return res;
      }),
    ),
  );
});

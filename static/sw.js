// PayDay's service worker: makes PayDay installable and shows a friendly page when there is no internet.
// It never stores invoices or any signed-in page, so nothing private stays on a shared phone or computer.
const OFFLINE = "/static/offline.html";
const CACHE = "payday-offline-v1";

self.addEventListener("install", (event) => {
  event.waitUntil(caches.open(CACHE).then((cache) => cache.add(OFFLINE)).then(() => self.skipWaiting()));
});

self.addEventListener("activate", (event) => {
  event.waitUntil(
    caches.keys()
      .then((keys) => Promise.all(keys.filter((k) => k !== CACHE).map((k) => caches.delete(k))))
      .then(() => self.clients.claim())
  );
});

self.addEventListener("fetch", (event) => {
  // Only page loads, only when the network fails. Everything else (forms, files, styles) goes straight through.
  // A form post is a "navigate" too: the browser handles it, so a failed save is not reported as being offline.
  if (event.request.mode !== "navigate" || event.request.method !== "GET") return;
  event.respondWith(fetch(event.request).catch(() => caches.match(OFFLINE)));
});

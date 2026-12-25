const CACHE = "gw-shell-v36";
self.addEventListener("install", e => {
  e.waitUntil(caches.open(CACHE).then(c =>
    c.addAll(["/dashboard", "/manifest.webmanifest", "/icon-192.png",
              "/brand/pocketcrew-symbol.svg", "/brand/pocketcrew-wordmark-dark.svg"])));
  self.skipWaiting();
});
self.addEventListener("activate", e => e.waitUntil(
  caches.keys()
    .then(keys => Promise.all(keys.filter(k => k !== CACHE).map(k => caches.delete(k))))
    .then(() => clients.claim())));
self.addEventListener("fetch", e => {
  const url = new URL(e.request.url);
  if (e.request.method !== "GET" ||
      ["/agents", "/jobs", "/collab", "/rooms", "/chat", "/search", "/whoami", "/files", "/updates", "/export", "/svc", "/session", "/links", "/graph", "/pair", "/admin"]
        .some(p => url.pathname.startsWith(p))) return;
  const req = (url.pathname === "/" || url.pathname === "/dashboard" || url.pathname === "/sw.js")
    ? new Request(e.request, {cache: "no-store"}) : e.request;
  e.respondWith(fetch(req).then(r => {
    const copy = r.clone();
    caches.open(CACHE).then(c => c.put(e.request, copy));
    return r;
  }).catch(() => caches.match(e.request)));
});

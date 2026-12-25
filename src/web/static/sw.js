/* BeRich Service Worker
 * Strategy:
 *   - Static assets (/static/*, manifest, icons)  → cache-first
 *   - HTML navigations                            → network-first, offline fallback
 *   - /api/*, /ws, websockets                     → bypass (always network)
 *   - /login, /logout, /oauth2/* (Google login)   → bypass (auth-sensitive)
 */
const CACHE_VERSION = "berich-v20";
const STATIC_CACHE = `${CACHE_VERSION}-static`;
const HTML_CACHE = `${CACHE_VERSION}-html`;

// The pages' style.css / script.js are intentionally absent: their ?v=
// cache-buster is derived from mtime at render time, so a pinned URL here
// would only precache a dead entry. The fetch handler caches them on first
// request instead (the chart library too, now that it carries a ?v=). The
// plain /static/style.css is the offline page's copy.
const PRECACHE_URLS = [
    "/static/style.css",
    "/static/fonts/inter-latin.woff2?v=21",
    "/static/icons/icon-192.png",
    "/static/icons/icon-512.png",
    "/static/icons/icon-maskable-512.png",
    "/static/icons/apple-touch-icon-180.png",
    "/static/manifest.webmanifest",
    "/static/offline.html",
];

self.addEventListener("install", (event) => {
    event.waitUntil(
        caches.open(STATIC_CACHE).then((cache) =>
            // Use addAll with allSettled-style fallback so one 404 doesn't kill install
            Promise.all(
                PRECACHE_URLS.map((url) =>
                    // "reload": straight from the server. Files without a
                    // ?v= stay fresh in the HTTP cache for a day, and a new
                    // worker version would otherwise pin yesterday's copy.
                    cache.add(new Request(url, { cache: "reload" })).catch((err) =>
                        console.warn("[sw] precache skip", url, err.message)
                    )
                )
            )
        )
    );
    self.skipWaiting();
});

self.addEventListener("activate", (event) => {
    event.waitUntil(
        caches.keys().then((keys) =>
            Promise.all(
                keys
                    .filter((k) => !k.startsWith(CACHE_VERSION))
                    .map((k) => caches.delete(k))
            )
        )
    );
    self.clients.claim();
});

function isBypassed(url) {
    return (
        url.pathname.startsWith("/api/") ||
        url.pathname.startsWith("/ws") ||
        url.pathname.startsWith("/oauth2/") ||
        url.pathname === "/trades.csv" ||   // a file to keep, not a page
        url.pathname === "/login" ||
        url.pathname === "/logout"
    );
}

// The page as it was last seen, else the "can't connect" page. An open page
// says by itself that it is not live and from when its numbers are.
function lastGoodPage(req) {
    return caches.match(req).then((hit) => hit || caches.match("/static/offline.html"));
}

self.addEventListener("fetch", (event) => {
    const req = event.request;
    if (req.method !== "GET") return;

    const url = new URL(req.url);
    if (url.origin !== self.location.origin) return;
    if (isBypassed(url)) return; // let the network handle it

    // Static assets: cache-first
    if (url.pathname.startsWith("/static/")) {
        event.respondWith(
            caches.match(req).then((hit) => {
                if (hit) return hit;
                return fetch(req).then((resp) => {
                    if (resp.ok) {
                        const clone = resp.clone();
                        caches.open(STATIC_CACHE).then((c) => c.put(req, clone));
                    }
                    return resp;
                });
            })
        );
        return;
    }

    // HTML navigations: network-first, fall back to last good HTML, then offline page
    if (req.mode === "navigate" || req.headers.get("accept")?.includes("text/html")) {
        event.respondWith(
            fetch(req)
                .then((resp) => {
                    if (resp.ok) {
                        const clone = resp.clone();
                        caches.open(HTML_CACHE).then((c) => c.put(req, clone));
                    }
                    // The proxy answers for a server that is not there (every
                    // deploy stops the old one before the new one starts):
                    // the last good page beats its "502 Bad Gateway"
                    if (resp.status >= 502 && resp.status <= 504) {
                        return lastGoodPage(req).then((page) => page || resp);
                    }
                    return resp;
                })
                .catch(() => lastGoodPage(req))
        );
    }
});

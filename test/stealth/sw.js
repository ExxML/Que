"use strict";
self.addEventListener("install", event => event.waitUntil(self.skipWaiting()));
self.addEventListener("activate", event => event.waitUntil(self.clients.claim()));
self.addEventListener("fetch", event => {
    const url = new URL(event.request.url);
    if (url.origin === self.location.origin && url.pathname === "/api/ping" && url.searchParams.has("observation")) {
        event.waitUntil(self.clients.get(event.clientId).then(client => {
            client?.postMessage({type: "owned-fetch", url: event.request.url, wall_ms: Date.now()});
        }));
    }
});
